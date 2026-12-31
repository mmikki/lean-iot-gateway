"""What MQTT 5 says about a message, both ways: its type, whether it is text, and how long it is good (compatibility.md, M12)."""

import base64
import json
import os
import subprocess
import threading
import time
import urllib.error
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer

import mqtt as m
import psycopg
import pytest
from conftest import ACCESS, DB, Gateway, Raw, wait_for

ALL = {"content_type": "application/cbor", "text": True, "expires_s": 3600}
WRITTEN = b"\1\1\2\0\0\x0e\x10\3" + m.string("application/cbor")
BEFORE_CONFIGURING = "DROP TABLE configure_limit;"
BEFORE_SENDING = (BEFORE_CONFIGURING + "DROP TABLE sending_limit; ALTER TABLE alarm DROP COLUMN service; "
                  "CREATE UNIQUE INDEX alarm_open ON alarm (client_id, cause) WHERE closed_at IS NULL;")
WILL = ("topic", "payload", "content_type", "is_text", "expires_s", "always")
BEFORE_WILLS = BEFORE_SENDING + "".join(f"ALTER TABLE session DROP COLUMN will_{c};" for c in WILL)
BEFORE_PROPERTIES = BEFORE_WILLS + "ALTER TABLE message DROP COLUMN content_type, DROP COLUMN is_text, DROP COLUMN expires_s"


def said(message):
    return {k: message[k] for k in ALL if k in message}


def send(device, topic, properties, payload=b"x"):
    device.s.sendall(m.packet(m.PUBLISH, m.string(topic) + m.varint(len(properties)) + properties + payload))


def order(node, client, topic="cmd", **about):
    return node.call("POST", "/publish", json.dumps([{"client": client, "topic": topic, "payload": "x", **about}]).encode())


def messages(node, client, n):
    return wait_for(lambda: len(got := node.get(f"/messages/{client}")) >= n and got[::-1], what=f"{n} messages of {client}")


@pytest.mark.parametrize("properties, about", [
    (WRITTEN, ALL), (b"", {}), (b"\1\0", {}), (b"\2\0\0\0\0", {"expires_s": 0}), (b"\2\xff\xff\xff\xff", {"expires_s": 2**32 - 1}),
    (b"\3" + m.string("ü" * 32), {"content_type": "ü" * 32}), (b"\3" + m.string("x" * 65) + b"\1\1", {"text": True}),
    (b"\x26" + m.string("k") + m.string("v") + b"\x08" + m.string("reply/here") + b"\3" + m.string("a\\\"b"), {"content_type": "a\\\"b"})])
def test_up(nodes, name, properties, about):
    """To both ways of reading, on the other node. Only what the device said."""
    start = nodes[1].get("/inbox?after=end")["next"]
    d = Raw(nodes[0].mqtt, name)
    send(d, f"d2c/{name}/x", properties)
    [one] = messages(nodes[1], name, 1)
    assert said(one) == about and base64.b64decode(one["payload_b64"]) == b"x"
    inbox = wait_for(lambda: [x for x in nodes[1].get(f"/inbox?after={start}")["messages"] if x["client"] == name], what="message")
    assert [said(x) for x in inbox] == [about]


def test_a_type_too_long_is_counted(nodes, name):
    before = nodes[0].get("/stats").get("up_type_dropped", 0)
    send(Raw(nodes[0].mqtt, name), f"d2c/{name}/x", b"\3" + m.string("x" * 60_000))
    messages(nodes[0], name, 1)
    assert nodes[0].get("/stats")["up_type_dropped"] == before + 1


def test_a_hostile_type_holds_up_nobody_else(nodes, name):
    """One that PostgreSQL refuses would stop the whole batch, and the gateway would try it for ever."""
    good, bad = Raw(nodes[0].mqtt, name + "a"), Raw(nodes[0].mqtt, name + "b")
    send(bad, f"d2c/{name}b/x", b"\3" + m.string("a\0b"))
    assert bad.closed_with() == 0x81
    good.publish(f"d2c/{name}a/x", b"x")
    messages(nodes[0], name + "a", 1)


@pytest.mark.parametrize("node", [0, 1])
def test_down(nodes, name, node):
    """Also when the device is on another node."""
    d = Raw(nodes[0].mqtt, name)
    topic = m.string(f"c2d/{name}/cmd")
    for about, written in [(ALL, WRITTEN), ({}, b""), ({"expires_s": 1}, b"\2\0\0\0\1"), ({"text": False}, b"")]:
        assert order(nodes[node], name, **about) == ["sent"]
        assert d.read() == (m.PUBLISH, 0, topic + bytes([len(written)]) + written + b"x")


def test_down_to_311(nodes, name):
    d = Raw(nodes[0].mqtt, name, version=m.V311)
    assert order(nodes[1], name, **ALL) == ["sent"]
    assert d.read() == (m.PUBLISH, 0, m.string(f"c2d/{name}/cmd") + b"x")


def test_they_count_for_the_largest_packet(nodes, name):
    d = Raw(nodes[0].mqtt, name, props=b"\x27\0\0\0\x40")       # 64 bytes
    assert order(nodes[0], name, content_type="x" * 64) == ["too_large"]
    assert order(nodes[0], name) == ["sent"] and d.read()[0] == m.PUBLISH


@pytest.mark.parametrize("wrong", [{"content_type": "x" * 65}, {"content_type": "ü" * 33}, {"content_type": "a\0b"}, {"expires_s": 0},
                                   {"expires_s": -1}, {"expires_s": 2**32}, {"expires_s": 1.5}, {"text": "yes"}, {"content_type": 7}])
def test_a_service_is_told_what_cannot_be(nodes, name, wrong):
    d = Raw(nodes[0].mqtt, name)
    with pytest.raises(urllib.error.HTTPError) as e:
        order(nodes[0], name, **wrong)
    assert e.value.code == 400
    d.s.sendall(b"\xc0\0")
    assert d.read()[0] == m.PINGRESP                # nothing came before it


def test_a_node_from_before(nodes, name):
    """It passes on a message as three things, and takes no more than that."""
    d = Raw(nodes[0].mqtt, name)
    passed = [[name, f"c2d/{name}/cmd", b"x".hex()], [name, f"c2d/{name}/cmd", b"y".hex(), ALL]]
    assert nodes[0].call("POST", "/internal/deliver", json.dumps(passed).encode(), token="node") == ["sent", "sent"]
    assert d.read()[2].endswith(b"\0x") and d.read()[2].endswith(WRITTEN + b"y")
    passed[1][3] = {"content_type": "x" * 65}
    with pytest.raises(urllib.error.HTTPError) as e:
        nodes[0].call("POST", "/internal/deliver", json.dumps(passed).encode(), token="node")
    assert e.value.code == 400


def test_to_a_node_from_before(nodes, db):
    """A message that says nothing goes to it as it always did. One that it can't read fails, and its sender learns that."""
    came = []

    class Before(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            came.append(body)
            answer = json.dumps(["sent"] * len(body)).encode()
            self.send_response(200 if all(len(x) == 3 for x in body) else 400)
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, *_):
            pass

    server, node, client = HTTPServer(("127.0.0.1", 0), Before), uuid.uuid4(), f"dev-{uuid.uuid4().hex[:8]}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    db.execute("INSERT INTO node (node_id, url) VALUES (%s, %s)", (node, f"http://127.0.0.1:{server.server_port}"))
    db.execute("INSERT INTO session (client_id, node_id, epoch) VALUES (%s, %s, %s)", (client, node, uuid.uuid4()))
    try:
        assert order(nodes[0], client) == ["sent"]
        assert order(nodes[0], client, expires_s=60) == ["unknown"]
        assert order(nodes[0], client) == ["sent"]              # and it isn't avoided for that
        plain = [client, f"c2d/{client}/cmd", b"x".hex()]
        assert came == [[plain], [[*plain, {"expires_s": 60}]], [plain]]
    finally:
        db.execute("DELETE FROM node WHERE node_id = %s", (node,))
        server.shutdown()


@pytest.mark.parametrize("old", [BEFORE_PROPERTIES, BEFORE_WILLS, BEFORE_SENDING, BEFORE_CONFIGURING])
def test_tables_from_before(nodes, tmp_path, old):
    """A node waits for them to be updated, and takes no device meanwhile. Nothing that was stored is lost, and an open alarm stays."""
    admin = psycopg.connect(DB, autocommit=True)
    admin.execute("DROP DATABASE IF EXISTS earlier")
    admin.execute("CREATE DATABASE earlier")
    earlier = DB.replace("dbname=postgres", "dbname=earlier")

    def create_tables():
        subprocess.run(["lean-iot-gateway", "create-tables"], env={**os.environ, "DB": earlier}, check=True, timeout=20)
    create_tables()
    with psycopg.connect(earlier, autocommit=True) as db:
        db.execute(old)
        db.execute("INSERT INTO message (client_id, topic, payload, received_at) VALUES ('before', 'd2c/before/x', 'x', now())")
        db.execute("INSERT INTO released (client_id) VALUES ('after')")
        alarm = "INSERT INTO alarm (client_id, kind, cause, held, seen, allowed, topic) VALUES ('before', 'default', 'rate', false, 1, 1, '')"
        db.execute(alarm)
        env = {**os.environ, "DB": os.environ["NODE_DB"].replace("dbname=postgres", "dbname=earlier"), "MQTT_PORT": "18834", "HTTP_PORT": "18084",
               "INSECURE": "yes", "TOKENS": f"{ACCESS}/tokens", "NODE_TOKEN": f"{ACCESS}/node"}
        with (tmp_path / "log").open("w+") as log:
            p = subprocess.Popen(["lean-iot-gateway"], env=env, stderr=log)
            try:
                wait_for(lambda: "older version" in (tmp_path / "log").read_text(), what="word about the tables")
                time.sleep(1.5)
                with pytest.raises(OSError):
                    Raw(18834, "after")
                create_tables()
                g = Gateway.__new__(Gateway)
                g.mqtt, g.http, g.p = 18834, 18084, p
                wait_for(g.up, what="gateway")
                send(Raw(18834, "after"), "d2c/after/x", WRITTEN)
                got = wait_for(lambda: len(x := g.get("/inbox")["messages"]) == 2 and x, what="both messages")
                assert [(x["client"], said(x)) for x in got] == [("before", {}), ("after", ALL)]
                assert [(a["client"], a["service"]) for a in g.get("/alarms")] == [("before", None)]
                with pytest.raises(psycopg.errors.UniqueViolation):
                    db.execute(alarm)                       # as a node from before does it: still one for each cause
                for service in ("one", "another"):              # and one for each service
                    db.execute("INSERT INTO alarm (client_id, kind, cause, held, seen, allowed, topic, service) "
                               "VALUES ('', '', 'commands', false, 1, 1, '', %s)", (service,))
            finally:
                p.terminate()
                p.wait(15)
        # Again on the new tables, while somebody reads for long: it has nothing to add, so it waits for nobody. And the owner's numbers stay.
        limits = ("sending_limit", "configure_limit")
        for table in limits:
            db.execute(f"UPDATE {table} SET one_at_once = 7")
        with psycopg.connect(earlier) as reader:
            reader.execute("SELECT count(*) FROM message")
            create_tables()
        assert [db.execute(f"SELECT DISTINCT one_at_once FROM {table}").fetchall() for table in limits] == [[(7,)]] * 2
    admin.close()
