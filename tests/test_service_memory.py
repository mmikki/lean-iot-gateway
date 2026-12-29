"""How much of a node's memory one service may take: docs/request-memory.md. More waits for its turn."""

import base64
import json
import threading
import time
import urllib.error
import uuid
from concurrent.futures import ThreadPoolExecutor

import mqtt as m
import pytest
from conftest import Raw, wait_for
from secure import answer, ask, call, device, is_closed, request, stats, tls

MB = 1 << 20


def batch(clients, size):
    return json.dumps([{"client": c, "topic": "cmd", "payload": "x" * size} for c in clients]).encode()


def store(db, client, size, n):
    """n messages of this size, each beginning with its number: 1 is the oldest."""
    db.execute("INSERT INTO message (client_id, topic, payload, received_at) "
               "SELECT %s, 'd2c/x/x', int4send(i) || decode(repeat('00', %s - 4), 'hex'), now() FROM generate_series(1, %s) i ORDER BY i",
               (client, size, n))


@pytest.fixture(scope="module")
def g(start):
    return start(10)


@pytest.fixture
def client():
    return f"mem-{uuid.uuid4().hex[:8]}"


@pytest.mark.parametrize("header", [b"", b"Expect: 100-continue\r\n"], ids=["", "that asks first"])
def test_too_large_a_request_is_refused_before_it_is_sent(g, header):
    with tls(g) as s:
        s.sendall(request("POST", "/publish", "command", length=8 * MB + 1).replace(b"Host: x\r\n", b"Host: x\r\n" + header))   # and nothing follows
        assert answer(s) == (413, b"8388608 bytes at most")


def test_a_request_that_does_not_say_its_length(g):
    head = request("POST", "/publish", "command").replace(b"Content-Length: 0", b"Transfer-Encoding: chunked")
    with tls(g) as s:
        s.sendall(head + b"2\r\n[]\r\n0\r\n\r\n")
        assert answer(s) == (200, b"[]")
        s.sendall(head + (b"100000\r\n" + b" " * MB + b"\r\n") * 8 + b"1\r\n")
        s.sendall(b" ")
        assert answer(s)[0] == 413


def test_who_sends_it_anyway_can_read_why(nodes):
    for _ in range(5):
        with pytest.raises(urllib.error.HTTPError) as e:            # and no broken connection
            nodes[0].call("POST", "/publish", batch(["a"] * 900, 10_000))
        assert e.value.code == 413


def test_the_connection_can_be_used_again(g):
    with tls(g) as s:
        s.sendall(request("POST", "/publish", "command", b"x" * MB, length=9 * MB))     # in one thread: Python can't read and write TLS in two
        assert answer(s)[0] == 413                                  # before the rest of the body is sent
        s.sendall(b"x" * 8 * MB)
        wait_for(lambda: stats(g)["http_connections"] == 2, what="end of the other connections")
        assert ask(s, "POST", "/publish", "command", b"[]") == (200, b"[]")


def test_a_thousand_messages_at_most(nodes, name):
    d = Raw(nodes[0].mqtt, name)
    with pytest.raises(urllib.error.HTTPError) as e:
        nodes[0].call("POST", "/publish", batch([name] * 1001, 1))
    assert e.value.code == 400 and b"1000 at most" in e.value.read()
    d.s.sendall(b"\xc0\0")
    assert d.read()[0] == m.PINGRESP                                # and nothing before it
    assert nodes[0].call("POST", "/publish", batch([name] * 1000, 1)) == ["sent"] * 1000


def test_what_one_node_takes_the_next_takes_too(nodes, db):
    """On the way its bytes take twice the space. Today's answer was `unknown`, though nothing had been sent."""
    names = [f"mem-{uuid.uuid4().hex[:8]}" for _ in range(400)]
    db.cursor().executemany("INSERT INTO released VALUES (%s)", [(n,) for n in names])
    devices = [Raw(nodes[1].mqtt, n) for n in names]
    for size in (8 * MB // len(names) - 100, 100_000):              # the largest batch that is allowed, and 40 MB
        try:
            result = nodes[0].call("POST", "/publish", batch(names, size))
        except urllib.error.HTTPError as e:
            assert e.code == 413 and size == 100_000
        else:
            assert set(result) == {"sent"}, size
    for d in devices:
        d.s.close()


def numbers(result):
    return [int.from_bytes(base64.b64decode(x["payload_b64"])[:4]) for x in result]


def test_an_answer_has_the_newest_that_fit(nodes, db, client):
    store(db, client, 100_000, 100)
    assert numbers(nodes[0].get(f"/messages/{client}?limit=1000")) == list(range(100, 100 - 41, -1))        # 4 MB
    assert numbers(nodes[0].get(f"/messages/{client}?limit=3")) == [100, 99, 98]


def test_an_answer_has_all_the_small_ones(nodes, db, client):
    store(db, client, 200, 1001)
    assert numbers(nodes[0].get(f"/messages/{client}?limit=1000")) == list(range(1001, 1, -1))


def test_an_answer_has_at_least_one(nodes, db, client):
    store(db, client, 5_000_000, 2)
    assert numbers(nodes[0].get(f"/messages/{client}?limit=2")) == [2]


def test_more_than_its_share_waits(g):
    half = [tls(g), tls(g)]
    for s in half:
        s.sendall(request("POST", "/publish", "command", b"[", length=8 * MB))      # these two have all of it
    time.sleep(0.3)
    waits = tls(g)
    waits.sendall(request("POST", "/publish", "command", b"[]"))
    time.sleep(1)
    assert not is_closed(waits) and stats(g)["http_waited"] == 1                    # another service isn't concerned
    assert call(g, "GET", "/stats", "command")[0] == 403                            # nor a call that has no body
    waits.settimeout(5)
    half[0].close()
    assert answer(waits) == (200, b"[]")
    half[1].close()


def test_who_waits_in_vain_is_told(start, db, client):
    g = start(13)
    store(db, client, 125_000, 40)
    unread = []
    for _ in range(2):          # four that never read have all the memory for 30 s. Then the next four have it, before those that came later
        for _ in range(4):
            unread.append(tls(g, SO_RCVBUF=4096))
            unread[-1].sendall(request("GET", f"/messages/{client}?limit=40", "everything"))
        time.sleep(5)
    began = time.monotonic()
    with tls(g) as s:
        s.settimeout(60)
        got = ask(s, "POST", "/publish", "everything", b" " * (8 * MB - 2) + b"[]")
    assert got == (503, b"this service has too much under way. Nothing of this call was done") and 29 < time.monotonic() - began < 33
    assert stats(g)["http_waited_in_vain"] == 1


def peak(g):
    with open(f"/proc/{g.p.pid}/status") as f:
        return next(int(line.split()[1]) for line in f if line.startswith("VmHWM")) / 1024


def test_a_service_that_takes_all_it_can(start, db, client):
    """On all its connections it sends the largest batches, or asks for the largest answers, and some of these it never reads."""
    g = start(11)
    store(db, client, 125_000, 1000)
    before, largest = peak(g), batch(["nobody"] * 1000, 8 * MB // 1000 - 100)
    end, done, held = time.monotonic() + 8, [], []

    def greedy(i):
        with tls(g) as s:
            s.settimeout(60)
            while time.monotonic() < end:
                if i % 4 == 0:
                    s.sendall(request("GET", f"/messages/{client}?limit=1000", "everything"))
                    time.sleep(8 if i % 8 else 0.5)                 # reads it late
                    done.append(answer(s)[0])
                else:
                    done.append(ask(s, "POST", "/publish", "everything", largest)[0])

    threads = [threading.Thread(target=greedy, args=(i,), daemon=True) for i in range(100)]
    for t in threads:
        t.start()
    while time.monotonic() < end:
        began = time.monotonic()
        assert call(g, "DELETE", f"/released/{client}", "restrict")[0] == 200
        held.append(time.monotonic() - began)
        time.sleep(0.2)
    took = peak(g) - before
    for t in threads:
        t.join(60)
    print(f"{took:.0f} MB, {len(done)} calls, the slowest hold {max(held):.2f} s")
    assert took < 400 and max(held) < 1                             # 60 to 220 MB on a laptop. Without the limits: 4 GB
    assert set(done) <= {200, 503} and done.count(200) > 20


@pytest.mark.parametrize("right, limit", [("read", 1000), ("observe", 1)], ids=["all of it", "what it may see of it"])
def test_a_service_that_reads_all_it_can(start, home, db, stored, right, limit):
    """On all its connections it reads the inbox from the beginning, again and again. Until services read through the gateway, one with a
    database user could stop the gateway with less: docs/service-access.md."""
    g, serial = start(14), f"mem-{uuid.uuid4().hex[:8]}"
    store(db, "many", 200, 100_000)
    end, done, slow = time.monotonic() + 8, [], {"hold": [], "store": []}

    def greedy(_):
        with tls(g) as s:
            s.settimeout(60)
            while time.monotonic() < end:
                done.append(ask(s, "GET", f"/inbox?limit={limit}", right)[0])

    threads = [threading.Thread(target=greedy, args=(i,), daemon=True) for i in range(100)]
    for t in threads:
        t.start()
    assert call(g, "PUT", "/released/PORT-1", "release")[0] == 200
    d, n = device(home, g, "PORT-1"), 0
    before = db.execute("SELECT count(*) FROM message WHERE client_id = 'PORT-1'").fetchone()[0]
    while time.monotonic() < end:
        began = time.monotonic()
        assert call(g, "DELETE", f"/released/{serial}", "restrict")[0] == 200
        slow["hold"].append(time.monotonic() - began)
        began, n = time.monotonic(), n + 1
        d.publish("d2c/PORT-1/x", b"x")
        stored("PORT-1", before + n)
        slow["store"].append(time.monotonic() - began)
        time.sleep(0.2)
    for t in threads:
        t.join(60)
    print(f"{len(done)} calls, the slowest hold {max(slow['hold']):.2f} s, the slowest store {max(slow['store']):.2f} s")
    assert max(slow["hold"]) < 1 and max(slow["store"]) < 1
    assert set(done) <= {200, 503} and done.count(200) > 20


def test_many_small_calls_wait_for_nothing(start):
    g = start(12)
    order = batch(["nobody"] * 10, 200)

    def calls(_):
        with tls(g) as s:
            return {ask(s, "POST", "/publish", "command", order) for _ in range(20)}
    with ThreadPoolExecutor(50) as pool:
        assert {x[0] for answers in pool.map(calls, range(50)) for x in answers} == {200}
    assert "http_waited" not in stats(g)
    wait_for(lambda: stats(g)["http_connections"] == 1, what="end of the connections")
