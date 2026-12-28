"""Who may hold a connection to the port for services, and for how long: docs/https-port.md. With certificates, as in real life."""

import json
import resource
import socket
import ssl
import time

import pytest
from conftest import TOKEN, Gateway, Raw, wait_for
from pki import certificate

HALF = b"POST /publish HTTP/1.1\r\nHost: x\r\n"


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    home = tmp_path_factory.mktemp("port")
    ca = certificate(home, "ca")
    certificate(home, "devices", ca)
    certificate(home, "services", ca, address="127.0.0.1")
    for serial in ("PORT-1", "PORT-2"):
        certificate(home, serial, ca, [serial])
    return home


@pytest.fixture(scope="module")
def start(home):
    """start(N, open files): a gateway that may have so many open."""
    made = []

    def start(n, files=None):
        before = resource.getrlimit(resource.RLIMIT_NOFILE)
        resource.setrlimit(resource.RLIMIT_NOFILE, (files or before[0], before[1]))
        with (home / f"log{n}").open("w") as log:
            made.append(Gateway(18850 + n, 18100 + n, stderr=log, INSECURE="", NODE_URL=f"https://127.0.0.1:{18100 + n}",
                                TLS_CERT=f"{home}/devices.pem", TLS_KEY=f"{home}/devices.key", TLS_CLIENT_CA=f"{home}/ca.pem",
                                HTTP_CERT=f"{home}/services.pem", HTTP_KEY=f"{home}/services.key", HTTP_CA=f"{home}/ca.pem"))
        resource.setrlimit(resource.RLIMIT_NOFILE, before)
        made[-1].context = ssl.create_default_context(cafile=f"{home}/ca.pem")
        return made[-1]
    yield start
    for g in made:
        g.stop()


@pytest.fixture(scope="module")
def g(start):
    return start(0)


def tls(g, **options):
    s = socket.socket()
    for option, value in options.items():
        s.setsockopt(socket.SOL_SOCKET, getattr(socket, option), value)
    s.settimeout(5)
    s.connect(("127.0.0.1", g.http))
    return g.context.wrap_socket(s, server_hostname="127.0.0.1")


def request(method, path, token=None, body=b"", length=None):
    who = f"Authorization: Bearer {TOKEN[token]}\r\n" if token else ""
    return f"{method} {path} HTTP/1.1\r\nHost: x\r\n{who}Content-Length: {len(body) if length is None else length}\r\n\r\n".encode() + body


def answer(s):
    """The status and the body of one answer. The connection stays."""
    got = b""
    while b"\r\n\r\n" not in got:
        part = s.recv(65536)
        assert part, "closed without an answer"
        got += part
    head, body = got.split(b"\r\n\r\n", 1)
    length = next((int(x.split(b":")[1]) for x in head.split(b"\r\n") if x.lower().startswith(b"content-length:")), 0)
    while len(body) < length:
        body += s.recv(65536)
    return int(head.split()[1]), body


def ask(s, *what, **more):
    s.sendall(request(*what, **more))
    return answer(s)


def call(g, *what, **more):
    with tls(g) as s:
        return ask(s, *what, **more)


def stats(g):
    return json.loads(call(g, "GET", "/stats", "observe")[1])


def device(home, g, serial):
    def dial():
        context = ssl.create_default_context(cafile=f"{home}/ca.pem")
        context.check_hostname = False
        context.load_cert_chain(f"{home}/{serial}.pem", f"{home}/{serial}.key")
        return context.wrap_socket(socket.create_connection(("127.0.0.1", g.mqtt), 5))
    return Raw(g.mqtt, serial, dial=dial)


def is_closed(s):
    s.setblocking(False)
    try:
        while s.recv(65536):
            pass
        return True
    except (ssl.SSLWantReadError, BlockingIOError):
        return False
    except OSError:
        return True


def is_let_go(s):
    """Whether the gateway has closed it, without reading from it: what the system says of the gateway's end."""
    ports = [f"{port:04X}" for port in (s.getpeername()[1], s.getsockname()[1])]
    with open("/proc/net/tcp") as f:
        lines = [line.split() for line in f]
    return not [x for x in lines if [x[1][-4:], x[2][-4:], x[3]] == [*ports, "01"]]         # 01: established


def test_a_stranger_shuts_nobody_out(home, start):
    g = start(1, files=1024)
    strangers = []
    for _ in range(1100):
        s = tls(g)
        s.sendall(HALF)
        strangers.append(s)
    assert device(home, g, "PORT-1").code == 0
    assert call(g, "DELETE", "/released/PORT-1", "restrict")[0] == 200
    gone = [is_closed(s) for s in strangers]
    assert gone.count(False) <= 500 and all(gone[:500]) and not any(gone[-400:])                # the oldest went
    now = stats(g)
    assert now["http_connections"] <= 501 and now["http_no_token"] >= 600
    for s in strangers:
        s.close()
    wait_for(lambda: stats(g)["http_connections"] == 1, what="end of all connections but this one")
    assert "may open only 1024 files" in (home / "log1").read_text()


def test_each_service_has_its_own(home, start):
    g = start(2)
    of_one = [tls(g) for _ in range(100)]
    assert {ask(s, "GET", "/stats", "observe")[0] for s in of_one} == {200}
    late = tls(g)
    assert ask(late, "GET", "/stats", "observe")[0] == 503
    assert wait_for(lambda: is_closed(late))
    assert call(g, "GET", "/messages/x", "read")[0] == 200                                      # another service
    nodes = [tls(g) for _ in range(120)]
    assert {ask(s, "POST", "/internal/deliver", "node", b"[]")[0] for s in nodes} == {200}      # and another node
    assert ask(of_one[0], "GET", "/stats", "observe")[0] == 200                                 # its others go on
    of_one.pop().close()
    now = wait_for(lambda: (r := call(g, "GET", "/stats", "observe"))[0] == 200 and json.loads(r[1]), what="room for one more")
    assert now["http_too_many"] >= 1 and now["http_connections"] == 99 + 120 + 1


def test_the_log_says_where_a_refused_call_came_from(home, g):
    assert call(g, "GET", "/stats")[0] == 401
    assert call(g, "GET", "/stats", "read")[0] == 403
    log = (home / "log0").read_text()
    assert "refused: a call without a valid token, from 127.0.0.1" in log
    assert "refused: read has no right to observe, from 127.0.0.1" in log
    assert "files" not in log                                                                   # it may open enough


@pytest.fixture(scope="module")
def seen(home, g, start):
    """When the gateway closed each of these, in seconds. All at the same time, as each takes long."""
    import psycopg
    from conftest import DB
    with psycopg.connect(DB, autocommit=True) as db:
        db.execute("INSERT INTO released VALUES ('PORT-2')")
        db.execute("INSERT INTO message (client_id, topic, payload, received_at) SELECT 'big', 'd2c/big/x', decode(repeat('00', 60000), 'hex'), now() "
                   "FROM generate_series(1, 1000)")
    other = start(3)
    d = device(home, other, "PORT-2")
    order = json.dumps([{"client": "PORT-2", "topic": "cmd", "payload": "x"}]).encode()
    assert call(g, "POST", "/publish", "command", order) == (200, b'["sent"]')                  # from g to the other node
    s = {what: tls(g) for what in ("silent", "half a header", "slow header", "ready", "half a body", "idle", "used again")}
    s["unread"] = tls(g, SO_RCVBUF=4096)
    s["no handshake"] = socket.create_connection(("127.0.0.1", g.http))
    begin, ended = time.monotonic(), {}
    s["half a header"].sendall(HALF)
    s["slow header"].sendall(HALF)
    assert ask(s["ready"], "GET", "/ready")[0] == 200
    s["half a body"].sendall(request("POST", "/publish", "command", b"[", length=1000))
    s["unread"].sendall(request("GET", "/messages/big?limit=1000", "read"))
    for what in ("idle", "used again"):
        assert ask(s[what], "GET", "/stats", "observe")[0] == 200
    ticks = 0
    while (now := time.monotonic() - begin) < 60:
        for what in s.keys() - ended.keys():
            if is_let_go(s[what]) if what == "unread" else is_closed(s[what]):
                ended[what] = now
        if now > ticks:
            ticks += 1
            try:
                s["slow header"].sendall(b"x")
            except OSError:
                pass
        time.sleep(0.1)
    s["used again"].settimeout(5)
    ended["the answer after a minute"] = ask(s["used again"], "GET", "/stats", "observe")[0]
    ended["the other node after a minute"] = call(g, "POST", "/publish", "command", order)
    d.s.close()
    return ended


@pytest.mark.parametrize("what", ["no handshake", "silent", "half a header", "slow header", "ready"])
def test_ten_seconds_without_a_token(seen, what):
    assert 9 < seen.get(what, 999) < 12


@pytest.mark.parametrize("what", ["half a body", "unread"])
def test_thirty_seconds_with_one(seen, what):
    assert 28 < seen.get(what, 999) < 34


def test_a_connection_can_be_used_again(seen):
    """How long an idle one stays is tested in src/tests.rs, where two minutes take no time."""
    assert "idle" not in seen and seen["the answer after a minute"] == 200
    assert seen["the other node after a minute"] == (200, b'["sent"]')
