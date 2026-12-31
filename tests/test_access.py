"""Who may use the HTTP interface, and for what: S4 to S9 in docs/security.md."""

import base64
import datetime as dt
import hashlib
import http.client
import json
import os
import signal
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid

import mqtt as m
import psycopg
import pytest
import tokens
from conftest import ACCESS, TOKEN, Gateway, Raw, wait_for
from pki import certificate

BODY = json.dumps([{"client": "nobody", "topic": "cmd", "payload": "x"}]).encode()
CALLS = [       # every path and method there is, and the right for it. Or several: any of them will do
    ("GET", "/stats", None, "observe"), ("GET", "/clients/x", None, "observe register configure"), ("GET", "/messages/x", None, "read"),
    ("GET", "/inbox", None, "read register configure observe"), ("POST", "/firmware/questions", b"", "firmware"), ("GET", "/decisions", None, "audit"),
    ("PUT", "/released/x", None, "release"), ("DELETE", "/released/x", None, "restrict"),
    ("PUT", "/blocked/x", None, "restrict"), ("DELETE", "/blocked/x", None, "release"),
    ("POST", "/release", b"[]", "release"), ("POST", "/hold", b"[]", "restrict"), ("POST", "/shut-out", b"[]", "restrict"),
    ("POST", "/let-in", b"[]", "release"), ("PUT", "/kind/x/default", None, "release"), ("GET", "/alarms", None, "observe"),
    ("POST", "/alarms/close", b"[]", "release"),
    ("POST", "/publish", BODY, "command"), ("POST", "/internal/deliver", b"[]", "node"), ("POST", "/internal/taken-over", b"[]", "node"),
]
TOPICS = {"register/ack": "register", "cfg/change": "configure", "config/x": "configure", "fw/1/A/0": "firmware", "maint": "maintain",
          "maint/x": "maintain", "cmd": "command", "check/ack": "command"}


def status(node, method, path, body=None, authorization=None, context=None):
    headers = {"Authorization": authorization} if authorization else {}
    url = f"http{'s' if context else ''}://127.0.0.1:{node.http}{path}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, body, headers, method=method), timeout=5, context=context) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


@pytest.mark.parametrize("method, path, body, right", CALLS, ids=lambda x: x if isinstance(x, str) else "")
def test_each_call_needs_its_right(nodes, method, path, body, right):
    for name in [*tokens.RIGHTS, "node"]:
        assert status(nodes[0], method, path, body, f"Bearer {TOKEN[name]}") == (200 if name in right.split() else 403), name


@pytest.mark.parametrize("method, path, body, right", CALLS, ids=lambda x: x if isinstance(x, str) else "")
def test_no_call_without_a_valid_token(nodes, method, path, body, right):
    good = TOKEN[right.split()[0]]
    for wrong in (None, "Bearer ", "Bearer", good, f"Basic {base64.b64encode(good.encode()).decode()}", f"Bearer {good[:-1]}", f"Bearer {good}x",
                  f"Bearer {good.swapcase()}", f"Bearer {hashlib.sha256(good.encode()).hexdigest()}", "Bearer " + "x" * 5000):
        assert status(nodes[0], method, path, body, wrong) == 401, wrong
    assert status(nodes[0], method, f"{path}?token={good}&access_token={good}", body) == 401       # a URL ends up in logs


def test_only_ready_is_open(nodes):
    assert status(nodes[0], "GET", "/ready") == 200


def test_a_topic_needs_its_right(nodes, name):
    d = Raw(nodes[0].mqtt, name)
    for topic, right in TOPICS.items():
        for who in tokens.RIGHTS:
            body = json.dumps([{"client": name, "topic": topic, "payload": who}]).encode()
            assert status(nodes[1], "POST", "/publish", body, f"Bearer {TOKEN[who]}") == (200 if who == right else 403), (topic, who)
        assert d.read()[2] == m.string(f"c2d/{name}/{topic}") + b"\0" + right.encode()


def test_one_forbidden_message_stops_the_batch(nodes, name):
    d = Raw(nodes[0].mqtt, name)
    body = json.dumps([{"client": name, "topic": t, "payload": "x"} for t in ("cmd", "maint")]).encode()
    assert status(nodes[0], "POST", "/publish", body, f"Bearer {TOKEN['command']}") == 403
    d.s.sendall(b"\xc0\0")
    assert d.read()[0] == m.PINGRESP                                # and nothing before it


def test_let_in_again_it_is_limited(nodes, db, name):
    """Whoever shut it out had a reason. That it may work again is another decision."""
    d = Raw(nodes[0].mqtt, name)
    assert nodes[0].publish((name, "cmd", "x")) == ["sent"]
    nodes[0].call("PUT", f"/blocked/{name}")
    wait_for(lambda: d.read()[0] == m.DISCONNECT, what="end")
    assert nodes[0].publish((name, "cmd", "x")) == ["offline"]       # at once, and not `held`
    # Already now, in case somebody lets it in by hand in the database.
    assert not db.execute("SELECT 1 FROM released WHERE client_id = %s", (name,)).fetchall()
    nodes[0].call("PUT", f"/released/{name}")                       # a release meanwhile doesn't count either
    nodes[0].call("DELETE", f"/blocked/{name}")
    d = Raw(nodes[0].mqtt, name)
    assert d.code == 0 and nodes[0].publish((name, "cmd", "x")) == ["held"]


def test_each_decision_is_recorded(nodes, db, name):
    for method, path, who in (("PUT", "released", "release"), ("DELETE", "released", "restrict"), ("PUT", "blocked", "restrict"),
                              ("DELETE", "blocked", "release")):
        nodes[0].call(method, f"/{path}/{name}", token=who)
        assert status(nodes[0], method, f"/{path}/{name}", None, f"Bearer {TOKEN['command']}") == 403          # not recorded
    rows = db.execute("SELECT caller, what FROM decision WHERE client_id = %s AND at > now() - interval '1 minute' ORDER BY id", (name,))
    assert rows.fetchall() == [("release", "release"), ("restrict", "hold"), ("restrict", "shut out"), ("release", "let in")]


READS = ["SELECT 1 FROM kind", "SELECT 1 FROM fleet", "SELECT 1 FROM device_kind", "SELECT 1 FROM sending_limit",
         "SELECT 1 FROM configure_limit"]


@pytest.mark.parametrize("user, allowed", [
    ("node1", {"SELECT 1 FROM message", "SELECT 1 FROM firmware_question", "SELECT 1 FROM released", "SELECT message_days()", *READS,
               "SELECT 1 FROM alarm", "SELECT 1 FROM decision", "SELECT 1 FROM retention", "DELETE FROM firmware_question"}),
])
def test_what_a_database_user_may_not_do(nodes, user, allowed):
    with psycopg.connect(os.environ["NODE_DB"].replace("node1", user), autocommit=True) as c:
        today = f"message_{dt.datetime.now(dt.UTC):%Y%m%d}"
        statements = ["SELECT 1 FROM retention", "UPDATE retention SET days = 1", "SELECT message_days()",
                      f"DROP TABLE {today}", f"DELETE FROM {today}", "TRUNCATE message", "SELECT 1 FROM message",
                      "SELECT 1 FROM released", "SELECT 1 FROM decision", "UPDATE decision SET caller = 'x'",
                      "DELETE FROM decision", "DELETE FROM message", "UPDATE message SET topic = 'x'", "DROP TABLE message",
                      "ALTER TABLE released ADD x int", "CREATE TABLE x (x int)",
                      *READS, "SELECT 1 FROM alarm", "UPDATE kind SET hold_s = 1e9", "UPDATE fleet SET held = 1", "DELETE FROM alarm",
                      "UPDATE sending_limit SET one_at_once = 1e9", "DELETE FROM sending_limit", "INSERT INTO sending_limit VALUES ('x', 'command')",
                      "UPDATE configure_limit SET one_at_once = 1e9", "DELETE FROM configure_limit", "INSERT INTO configure_limit VALUES ('x')",
                      "UPDATE alarm SET held = false", "SELECT 1 FROM firmware_question", "DELETE FROM firmware_question",
                      "TRUNCATE firmware_question", "CREATE TEMP TABLE x (x int)"]
        for sql in statements:
            if sql in allowed:
                c.execute(sql)
            else:
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    c.execute(sql)


def test_only_nodes_have_a_way_into_the_database(nodes, db, tmp_path):
    """Until 28 December 2026 services had users of their own, who may only read. Each could stop the gateway: docs/service-access.md."""
    db.execute("CREATE DATABASE before")
    older = os.environ["DB"].replace("dbname=postgres", "dbname=before")

    def make():
        return subprocess.run(["lean-iot-gateway", "create-tables"], env={**os.environ, "DB": older}, check=True, timeout=20,
                              capture_output=True, text=True).stderr
    with psycopg.connect(older, autocommit=True) as c:
        make()
        c.execute("CREATE VIEW inbox AS SELECT * FROM message; CREATE ROLE lean_backend; CREATE ROLE lean_firmware; CREATE ROLE lean_auditor; "
                  "GRANT SELECT ON inbox, released TO lean_backend; GRANT SELECT, UPDATE (asked_at) ON firmware_question TO lean_firmware; "
                  "GRANT SELECT ON decision TO lean_auditor; CREATE ROLE service1 LOGIN IN ROLE lean_backend; "
                  "GRANT CONNECT, TEMP ON DATABASE before TO PUBLIC")
        psycopg.connect(older.replace("user=postgres", "user=service1")).close()
        assert "service1" in make()
        assert c.execute("SELECT to_regclass('inbox')").fetchone() == (None,)
    assert db.execute("SELECT rolname FROM pg_roles WHERE rolname LIKE 'lean%'").fetchall() == [("lean_gateway",)]
    with pytest.raises(psycopg.OperationalError, match="permission denied for database"):
        psycopg.connect(older.replace("user=postgres", "user=service1"))
    # From another database on the same server it can still take the locks and the transaction numbers. So the gateway says who is there.
    psycopg.connect(older.replace("user=postgres", "user=service1").replace("dbname=before", "dbname=template1")).close()

    def warnings():
        with (tmp_path / "log").open("w") as log:
            Gateway(18833, 18083, DB=older.replace("user=postgres", "user=node1"), stderr=log).stop()
        return [line for line in (tmp_path / "log").read_text().splitlines() if "can stop the gateway" in line]
    assert len(warnings()) == 1 and "service1" in warnings()[0]
    db.execute("DROP ROLE service1")
    assert warnings() == []
    db.execute("DROP DATABASE before")


def test_a_service_reads_the_answers_to_what_it_sends(nodes, name, stored):
    d = Raw(nodes[0].mqtt, name)
    start = nodes[0].call("GET", "/inbox?after=end")["next"]
    for topic in ("register", "cfg/state", "health", "telemetry", "x/health", "healthy"):
        d.publish(f"d2c/{name}/{topic}", b"x")
    stored(name, 6)
    asks = {"register": ["register", "cfg/state"], "configure": ["register", "cfg/state"], "observe": ["health"],
            "read": ["register", "cfg/state", "health", "telemetry", "x/health", "healthy"]}

    def read(right):
        got = nodes[1].call("GET", f"/inbox?after={start}", token=right)
        return [x["topic"].removeprefix(f"d2c/{name}/") for x in got["messages"] if x["client"] == name]
    wait_for(lambda: len(read("read")) == 6, what="messages")
    assert {right: read(right) for right in asks} == asks


def test_what_is_known_of_a_device(nodes, name):
    def known(who):
        return nodes[0].call("GET", f"/clients/{name}", token=who)
    assert known("register") == {"client": name, "node": None, "released": True, "blocked": False, "kind": "default"}
    nodes[0].call("PUT", f"/blocked/{name}")
    nodes[0].call("PUT", f"/kind/{name}/usual")
    assert known("observe") == {"client": name, "node": None, "released": False, "blocked": True, "kind": "usual"}


def test_the_record_can_be_read(nodes, db, name):
    """What is new comes after ten seconds: then no earlier one can still appear."""
    last = db.execute("SELECT coalesce(max(id), 0) FROM decision").fetchone()[0]
    nodes[0].call("DELETE", f"/released/{name}", token="restrict")
    nodes[0].call("PUT", f"/released/{name}", token="release")

    def read():
        return nodes[1].call("GET", f"/decisions?after={last}", token="audit")
    assert read() == []
    db.execute("UPDATE decision SET at = at - interval '11 seconds' WHERE client_id = %s", (name,))
    got = read()
    assert [(r["caller"], r["what"], r["client"]) for r in got] == [("restrict", "hold", name), ("release", "release", name)]
    assert got[0]["id"] < got[1]["id"] and got[0]["at"] <= got[1]["at"]
    assert nodes[1].call("GET", f"/decisions?after={last}&limit=1", token="audit") == got[:1]
    assert nodes[1].call("GET", f"/decisions?after={got[1]['id']}", token="audit") == []


# Tokens change

@pytest.fixture
def own_files(nodes, tmp_path):
    mine = tokens.make(tmp_path)
    log = (tmp_path / "log").open("w")
    g = Gateway(18837, 18089, TOKENS=f"{tmp_path}/tokens", NODE_TOKEN=f"{tmp_path}/node", stderr=log)
    yield g, mine, tmp_path
    if g.p.poll() is None:
        g.stop()


def test_a_token_is_changed_without_a_gap(own_files):
    g, mine, home = own_files
    old, new = mine["observe"], "n" * 43
    good = (home / "tokens").read_text()

    def works(token):
        return status(g, "GET", "/stats", None, f"Bearer {token}") == 200

    def write(text):
        (home / "tokens").write_text(text)
        g.p.send_signal(signal.SIGHUP)
    assert works(old) and not works(new)
    write(good + tokens.line("observe", new, "observe"))
    wait_for(lambda: works(new), what="new token")
    assert works(old)                                               # both, while the service changes over
    write(good.replace(tokens.line("observe", old, "observe"), tokens.line("observe", new, "observe")))
    wait_for(lambda: not works(old), what="end of the old token")
    assert works(new)
    write("half a fi")                                              # a mistake locks nobody out
    wait_for(lambda: "keeping the old tokens" in (home / "log").read_text(), what="complaint")
    assert works(new)


def test_no_token_in_the_log(own_files, name):
    g, mine, home = own_files
    for token in (mine["observe"], mine["observe"] + "x", "short"):
        for method, path, body, _ in CALLS:
            status(g, method, path, body, f"Bearer {token}")
    status(g, "PUT", "/released/x%0Arefused:%20a%20false%20line", None, f"Bearer {mine['observe']}")
    g.stop()
    log = (home / "log").read_text()
    assert "refused: observe has no right to release" in log and "refused: a call without a valid token" in log
    assert log.count("without a valid token") <= 3                  # not one line for each: a stranger could fill the disk
    assert "false line" not in log
    assert not [t for t in mine.values() if t[:20] in log]


# As in real life: nothing is open

@pytest.fixture(scope="module")
def secure(nodes, tmp_path_factory):
    """Two nodes with everything that they ask for."""
    home = tmp_path_factory.mktemp("secure")
    ca, strangers = certificate(home, "ca"), certificate(home, "strangers-ca")
    certificate(home, "devices", ca)
    certificate(home, "services", ca, address="127.0.0.1")
    certificate(home, "stranger", strangers, address="127.0.0.1")
    for serial in ("SEC-1", "SEC-2"):
        certificate(home, serial, ca, [serial])
    env = {"INSECURE": "", "TLS_CERT": f"{home}/devices.pem", "TLS_KEY": f"{home}/devices.key", "TLS_CLIENT_CA": f"{home}/ca.pem",
           "HTTP_CERT": f"{home}/services.pem", "HTTP_KEY": f"{home}/services.key", "HTTP_CA": f"{home}/ca.pem"}
    both = [Gateway(18840 + i, 18090 + i, NODE_URL=f"https://127.0.0.1:{18090 + i}", **env) for i in (0, 1)]
    both[0].ca = ca
    yield both, home, env
    for g in both:
        g.stop()


def https(home, node, method, path, body=None, token="everything"):
    context = ssl.create_default_context(cafile=f"{home}/ca.pem")
    request = urllib.request.Request(f"https://127.0.0.1:{node.http}{path}", body, {"Authorization": f"Bearer {TOKEN[token]}"}, method=method)
    with urllib.request.urlopen(request, timeout=5, context=context) as r:
        return json.load(r)


def device(home, node, serial):
    def dial():
        context = ssl.create_default_context(cafile=f"{home}/ca.pem")
        context.check_hostname = False
        context.load_cert_chain(f"{home}/{serial}.pem", f"{home}/{serial}.key")
        return context.wrap_socket(socket.create_connection(("127.0.0.1", node.mqtt), 5))
    return Raw(node.mqtt, serial, dial=dial)


def send(client, topic="cmd"):
    return json.dumps([{"client": client, "topic": topic, "payload": "x"}]).encode()


def test_two_secure_nodes_work_together(secure):
    (a, b), home, _ = secure
    https(home, a, "PUT", "/released/SEC-1", token="release")
    d = device(home, b, "SEC-1")
    assert https(home, a, "POST", "/publish", send("SEC-1")) == ["sent"]                    # by way of b
    assert d.read()[2] == m.string("c2d/SEC-1/cmd") + b"\0x"
    new = device(home, a, "SEC-1")
    assert new.code == 0 and d.closed_with() == 0x8E                                        # a told b


def test_no_plain_http(secure):
    (a, _), home, _ = secure
    with pytest.raises((OSError, http.client.HTTPException)):
        status(a, "GET", "/ready")
    assert https(home, a, "GET", "/stats")["devices"] >= 0


def test_a_silent_caller_holds_up_nobody(secure):
    (a, _), home, _ = secure
    silent = [socket.create_connection(("127.0.0.1", a.http)) for _ in range(50)]
    start = time.monotonic()
    https(home, a, "GET", "/stats")
    assert time.monotonic() - start < 1
    for s in silent:
        s.close()


@pytest.mark.parametrize("scheme", ["https", "http"])
def test_a_false_node_gets_no_token(secure, db, scheme):
    """Whoever can write to the database can name a computer of their own as a node."""
    (a, _), home, _ = secure
    heard = []
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(f"{home}/stranger.pem", f"{home}/stranger.key")

    def listen(server):
        s, _ = server.accept()
        s.settimeout(3)
        try:
            heard.append("connected")
            heard.append((context.wrap_socket(s, server_side=True) if scheme == "https" else s).recv(5000))
        except OSError as e:
            heard.append(type(e))
    with socket.create_server(("127.0.0.1", 0)) as server:
        thread = threading.Thread(target=listen, args=(server,), daemon=True)
        thread.start()
        node, client = uuid.uuid4(), f"false-{scheme}"
        db.execute("INSERT INTO node (node_id, url) VALUES (%s, %s)", (node, f"{scheme}://127.0.0.1:{server.getsockname()[1]}"))
        db.execute("INSERT INTO session (client_id, node_id, epoch) VALUES (%s, %s, %s)", (client, node, uuid.uuid4()))
        assert https(home, a, "POST", "/publish", send(client)) == ["unknown"]
        if scheme == "https":
            thread.join(5)
            assert heard[0] == "connected"                          # it was asked, but showed the wrong certificate
        db.execute("DELETE FROM node WHERE node_id = %s", (node,))
    assert not [x for x in heard if isinstance(x, bytes) and x], heard


def test_the_services_certificate_is_changed_too(secure):
    (a, _), home, _ = secure

    def serial():
        context = ssl.create_default_context(cafile=f"{home}/ca.pem")
        with context.wrap_socket(socket.create_connection(("127.0.0.1", a.http), 5), server_hostname="127.0.0.1") as s:
            return s.getpeercert()["serialNumber"]
    before = serial()
    certificate(home, "services", a.ca, address="127.0.0.1")
    a.p.send_signal(signal.SIGHUP)
    wait_for(lambda: serial() != before, what="new certificate")


@pytest.mark.parametrize("change, why", [
    ({"TLS_CERT": ""}, "TLS_CERT is missing"),
    ({"HTTP_CERT": ""}, "HTTP_CERT is missing"),
    ({"HTTP_CA": ""}, "HTTP_CA is missing"),
    ({"NODE_URL": "http://127.0.0.1:18099"}, "NODE_URL must begin with https"),
    ({"DB": os.environ["DB"]}, "owns the tables"),
    ({"TOKENS": ""}, "TOKENS"),
    ({"TOKENS": "", "INSECURE": "yes"}, "TOKENS"),                  # also for tests
    ({"NODE_TOKEN": ""}, "NODE_TOKEN"),
    ({"NODE_TOKEN": f"{ACCESS}/everything"}, "NODE_TOKEN isn't among the tokens with the right `node`"),
    ({"INSECURE": "true", "HTTP_CERT": ""}, "HTTP_CERT is missing"),                        # only `yes` counts
], ids=str)
def test_it_does_not_start_open(secure, change, why):
    _, _, env = secure
    everything = {**os.environ, "DB": os.environ["NODE_DB"], "MQTT_PORT": "18849", "HTTP_PORT": "18099", "TOKENS": f"{ACCESS}/tokens",
                  "NODE_TOKEN": f"{ACCESS}/node", **env, **change}
    r = subprocess.run(["lean-iot-gateway"], env=everything, capture_output=True, text=True, timeout=10)
    assert r.returncode != 0 and why in r.stderr, r.stderr


@pytest.mark.parametrize("db, why", [
    ("host=192.0.2.1 user=x", "isn't encrypted"),
    ("host=127.0.0.1,192.0.2.1 user=x", "isn't encrypted"),
    ("host=localhost hostaddr=192.0.2.1 user=x", "isn't encrypted"),
    ("host=192.0.2.1 user=x sslmode=require", "give sslrootcert"),
    ("host=127.0.0.1 user=postgres dbname=postgres sslrootcert=CA", "TLS"),                 # this database has none
    ("host=127.0.0.1 user=postgres dbname=postgres sslrootcert=CA sslmode=prefer", "TLS"),
])
def test_no_open_way_to_the_database(secure, db, why):
    _, home, _ = secure
    r = subprocess.run(["lean-iot-gateway", "create-tables"], env={**os.environ, "DB": db.replace("CA", f"{home}/ca.pem"), "INSECURE": ""},
                       capture_output=True, text=True, timeout=10)
    assert r.returncode != 0 and why in r.stderr, r.stderr
