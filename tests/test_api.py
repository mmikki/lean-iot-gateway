"""The HTTP API at its edges. A wrong call is the caller's fault (400), never a crash (500), and never half done."""

import base64
import json
import urllib.error
import urllib.request

import pytest
import mqtt as m
from conftest import TOKEN, Raw, wait_for


def ask(node, path, body=None, method=None):
    token = TOKEN["node" if path.startswith("/internal/") else "everything"]
    request = urllib.request.Request(f"http://127.0.0.1:{node.http}{path}", body, {"Authorization": f"Bearer {token}"}, method=method)
    try:
        with urllib.request.urlopen(request, timeout=10) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


GOOD = {"client": "a", "topic": "t", "payload": "x"}


@pytest.mark.parametrize("body", [
    b"", b"{", b"null", b"1", b"{}", b"[1]", b"[[]]", b"\xff",
    [{}], [{"client": "a", "topic": "t"}], [{"client": "a", "payload": "x"}], [{"topic": "t", "payload": "x"}],
    [GOOD | {"client": ""}], [GOOD | {"client": "a/b"}], [GOOD | {"client": 1}], [GOOD | {"client": None}], [GOOD | {"client": "a+"}],
    [GOOD | {"topic": "#"}], [GOOD | {"topic": "a/+/b"}], [GOOD | {"topic": "a\0"}], [GOOD | {"topic": "x" * 65536}], [GOOD | {"topic": ""}],
    [GOOD | {"payload": 1}], [{"client": "a", "topic": "t", "payload_b64": "not base64!"}],
], ids=lambda b: (b if isinstance(b, bytes) else json.dumps(b).encode())[:60].decode("latin-1"))
def test_a_wrong_order_is_the_callers_fault(nodes, body):
    status, why = ask(nodes[0], "/publish", body if isinstance(body, bytes) else json.dumps(body).encode())
    assert status == 400, why


def test_one_wrong_message_stops_the_whole_batch(nodes, name):
    d = Raw(nodes[0].mqtt, name)
    good = {"client": name, "topic": "t", "payload": "x"}
    assert ask(nodes[0], "/publish", json.dumps([good, good | {"topic": "#"}]).encode())[0] == 400
    d.s.sendall(b"\xc0\0")
    assert d.read()[0] == m.PINGRESP                # and nothing before it


def test_any_bytes_can_be_sent(nodes, name):
    d, payload = Raw(nodes[1].mqtt, name), bytes(range(256))
    body = json.dumps([{"client": name, "topic": "t/ä", "payload_b64": base64.b64encode(payload).decode()}]).encode()
    for node in nodes:                              # directly, and through the other node
        assert ask(node, "/publish", body) == (200, ["sent"])
        assert d.read() == (m.PUBLISH, 0, m.string(f"c2d/{name}/t/ä") + b"\0" + payload)
    assert ask(nodes[0], "/publish", b"[]") == (200, [])


def test_stored_messages_can_be_read(nodes, stored, name):
    d = Raw(nodes[0].mqtt, name)
    for i in range(3):
        d.publish(f"d2c/{name}/x", bytes([i, 255]))
    stored(name, 3)
    status, newest_first = ask(nodes[1], f"/messages/{name}?limit=2")
    assert status == 200 and [base64.b64decode(x["payload_b64"]) for x in newest_first] == [b"\2\xff", b"\1\xff"]
    assert all(x["topic"] == f"d2c/{name}/x" and set(x) == {"id", "topic", "payload_b64", "at"} for x in newest_first)
    import datetime as dt
    assert abs((dt.datetime.now(dt.UTC) - dt.datetime.fromisoformat(newest_first[0]["at"])).total_seconds()) < 60
    assert ask(nodes[0], f"/messages/{name}none") == (200, [])


@pytest.mark.parametrize("limit", ["x", "-1", "0", "1001", "99999999999999999999"])
def test_a_wrong_limit(nodes, limit):
    assert ask(nodes[0], f"/messages/a?limit={limit}")[0] == 400


def test_who_has_a_device(nodes, name):
    known = {"client": name, "released": True, "blocked": False, "kind": "default"}
    assert ask(nodes[0], f"/clients/{name}") == (200, {**known, "node": None})
    d = Raw(nodes[1].mqtt, name)
    assert ask(nodes[0], f"/clients/{name}") == (200, {**known, "node": f"http://127.0.0.1:{nodes[1].http}"})
    d.s.sendall(b"\xe0\0")                           # DISCONNECT
    wait_for(lambda: ask(nodes[0], f"/clients/{name}")[1]["node"] is None, what="goodbye")


@pytest.mark.parametrize("body", [b"{", b'[["a","t","not hex"]]', b'[["a"]]'])
def test_a_wrong_order_from_another_node(nodes, body):
    assert ask(nodes[0], "/internal/deliver", body)[0] == 400
    assert ask(nodes[0], "/internal/taken-over", b'["no uuid"]')[0] == 400


def test_unknown_paths_and_methods(nodes):
    assert ask(nodes[0], "/nothing")[0] == 404
    assert ask(nodes[0], "/publish", method="GET")[0] == 405
    assert ask(nodes[0], "/ready") == (200, None)
