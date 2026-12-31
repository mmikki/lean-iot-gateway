"""What waits for devices that don't read, by accident or as an attack: docs/slow-devices.md."""

import resource
import socket
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import mqtt as m
import pytest
from conftest import Gateway, Raw, wait_for

MB = 1 << 20
PING, PONG = b"\xc0\0", (m.PINGRESP, 0, b"")


@pytest.fixture(scope="module")
def g(nodes):
    before = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (min(before[1], 20_000), before[1]))
    g = Gateway(18870, 18120, MAX_QOS="1")
    yield g
    g.stop()
    resource.setrlimit(resource.RLIMIT_NOFILE, before)


def memory(g):
    with open(f"/proc/{g.p.pid}/status") as f:
        return next(int(line.split()[1]) for line in f if line.startswith("VmRSS")) / 1024


def slow(g, name, **more):
    """A device that takes little at once, in packets like those of a real network."""
    def dial():
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_MAXSEG, 1400)
        s.settimeout(10)
        s.connect(("127.0.0.1", g.mqtt))
        return s
    return Raw(g.mqtt, name, dial=dial, **more)


def subscribe(packet_id, topics):
    body = packet_id.to_bytes(2) + b"\0" + b"\0\0\0" * topics
    return bytes([m.SUBSCRIBE << 4 | 2]) + m.varint(len(body)) + body


def test_a_service_cannot_fill_the_memory_with_them(g, db):
    names = [f"slow-{uuid.uuid4().hex[:8]}" for _ in range(1000)]
    db.execute("INSERT INTO released SELECT unnest(%s::text[])", (names,))
    before = memory(g)
    with ThreadPoolExecutor(16) as pool:
        devices = list(pool.map(lambda n: slow(g, n), names))
    for _ in range(45):
        last = g.publish(*((n, "cmd", "x" * 8000) for n in names))
    took = memory(g) - before
    print(f"{took:.0f} MB")
    # It varies: 135 to 206 MB in about 70 runs, and 314 to 354 without the limit for all. The count below is exact.
    assert set(last) == {"congested"} and took < 260
    stats = g.get("/stats")
    assert 60 * MB < stats["down_waiting_bytes"] <= 64 * MB and stats["down_congested"] >= 1000

    # Another device is as well off as ever, with messages that aren't large.
    name = f"slow-{uuid.uuid4().hex[:8]}"
    db.execute("INSERT INTO released VALUES (%s)", (name,))
    d = Raw(g.mqtt, name)
    for _ in range(20):
        assert g.publish((name, "cmd", "x" * 1000)) == ["sent"] and d.read()[0] == m.PUBLISH
    d.s.sendall(PING)
    assert d.read() == PONG
    assert g.publish((name, "cmd", "x" * 100_000)) == ["congested"]

    # Room comes back when they read on, and when they leave.
    for s in devices[:300]:
        s.s.settimeout(0.2)
    with ThreadPoolExecutor(16) as pool:
        def read_all(s):
            n = 0
            try:
                while part := s.s.recv(65536):
                    n += len(part)
            except TimeoutError:
                return n
        assert min(pool.map(read_all, devices[:300])) > 8000
    assert g.get("/stats")["down_waiting_bytes"] < stats["down_waiting_bytes"]
    assert g.publish((name, "cmd", "x" * 100_000)) == ["sent"] and len(d.read()[2]) > 100_000
    for s in devices:
        s.s.close()
    wait_for(lambda: g.get("/stats")["down_waiting_bytes"] == 0, 20, "end of what waited")


@pytest.mark.parametrize("what", ["pings", "subscriptions", "messages"])
def test_a_device_cannot_fill_it_with_answers(g, db, what):
    """An attacker with one device's certificate, held or not: it asks and asks, and takes no answer."""
    d = slow(g, f"evil-{uuid.uuid4().hex[:8]}", keepalive=2)
    name = "x"                                                                      # not its own topic: refused, and answered
    data = {"pings": PING * 5000, "subscriptions": subscribe(1, 40_000),
            "messages": m.packet(m.PUBLISH, m.string(name) + b"\0\1\0", 2) * 1000}[what]
    before, start, most, ended = memory(g), time.monotonic(), 0, None
    d.s.settimeout(1)
    at = 0
    while (now := time.monotonic() - start) < 14 and ended is None:
        try:
            at = (at + d.s.send(memoryview(data)[at:])) % len(data)
        except TimeoutError:
            pass
        except OSError:
            ended = now
        most = max(most, memory(g) - before)
    print(f"{what}: {most:.1f} MB, ended after {ended}")
    assert most < 5
    assert ended and ended > 3                                                      # 1.5 times its keep-alive, and a little for last words


def test_one_that_reads_late_gets_all_its_answers(g):
    d = slow(g, f"late-{uuid.uuid4().hex[:8]}")
    d.s.settimeout(30)
    t = threading.Thread(target=lambda: d.s.sendall(b"".join(subscribe(i, 1000) for i in range(1, 501)) + PING), daemon=True)
    t.start()
    time.sleep(2)
    for i in range(1, 501):
        kind, _, body = d.read()
        assert kind == m.SUBACK and body[:2] == i.to_bytes(2) and len(body) == 1003
    assert d.read() == PONG
    t.join(5)
