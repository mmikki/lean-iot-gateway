"""The will: what a device wants to be said when it is gone without a goodbye (compatibility.md, M13)."""

import base64
import time

import mqtt as m
import pytest
from conftest import Raw, wait_for
from crazy import alarms, count
from wills import GOODBYE, connect, is_gone, messages


@pytest.mark.parametrize("version", [m.V311, m.V5])
@pytest.mark.parametrize("last", [b"", b"\xf1\0", b"\x30\1\0"])      # nothing, or a broken packet
def test_a_lost_device(nodes, db, name, version, last):
    """Exactly once, and to services on every node."""
    start, before = nodes[1].get("/inbox?after=end")["next"], nodes[0].get("/stats").get("wills_stored", 0)
    d = connect(nodes[0], name, version=version)
    d.s.sendall(last)
    d.s.close()
    is_gone(db, name)
    assert messages(db, name) == [("status", b"offline")]
    [one] = wait_for(lambda: [x for x in nodes[1].get(f"/inbox?after={start}")["messages"] if x["client"] == name], what="message")
    assert (one["topic"], base64.b64decode(one["payload_b64"])) == (f"d2c/{name}/status", b"offline")
    assert "content_type" not in one and "text" not in one and "expires_s" not in one
    wait_for(lambda: nodes[0].get("/stats").get("wills_stored", 0) == before + 1, what="count")


@pytest.mark.parametrize("version, last, stored", [
    (m.V311, GOODBYE, 0), (m.V5, GOODBYE, 0), (m.V5, m.packet(m.DISCONNECT, b"\0"), 0), (m.V5, m.packet(m.DISCONNECT, b"\0\0"), 0),
    (m.V5, m.packet(m.DISCONNECT, b"\4"), 1), (m.V5, m.packet(m.DISCONNECT, b"\x80\0"), 1)])
def test_a_goodbye(nodes, db, name, version, last, stored):
    """Only the usual one takes the will back. With MQTT 5 a device can also say that it wants it to be sent."""
    d = connect(nodes[0], name, version=version)
    d.s.sendall(last)
    assert d.read() is None
    is_gone(db, name)
    assert len(messages(db, name)) == stored


def test_silence(nodes, db, name):
    d = connect(nodes[0], name, keepalive=1)
    assert d.closed_with() == 0x8D
    is_gone(db, name)
    assert messages(db, name) == [("status", b"offline")]


def test_it_comes_after_the_last_messages(nodes, db, name):
    d = connect(nodes[0], name)
    with db.transaction():
        db.execute("LOCK TABLE message IN ACCESS EXCLUSIVE MODE")
        for i in range(100):
            d.publish(f"d2c/{name}/x", str(i).encode())
        wait_for(lambda: nodes[0].get("/stats")["waiting"] >= 100, what="arrival")
        d.s.close()
        wait_for(lambda: nodes[0].get("/stats")["wills_waiting"] == 1, what="will")
    is_gone(db, name)
    assert messages(db, name) == [("x", str(i).encode()) for i in range(100)] + [("status", b"offline")]


@pytest.mark.parametrize("node", [0, 1])
def test_a_newer_connection(nodes, db, name, node):
    """The device is there, so its older connection says nothing. The newer one has a will of its own, or none."""
    d = connect(nodes[0], name, payload=b"first")
    newer = connect(nodes[node], name, payload=b"second")
    assert d.closed_with() == 0x8E
    newer.publish(f"d2c/{name}/x", b"here")
    wait_for(lambda: messages(db, name), what="message")
    time.sleep(0.5)
    assert messages(db, name) == [("x", b"here")]
    newer.s.close()
    is_gone(db, name)
    assert messages(db, name) == [("x", b"here"), ("status", b"second")]
    d = connect(nodes[0], name, payload=b"third")
    without = Raw(nodes[node].mqtt, name)
    assert d.closed_with() == 0x8E
    without.s.close()
    is_gone(db, name)
    assert len(messages(db, name)) == 2


def test_it_is_back_before_its_will_is_stored(nodes, db, name):
    """While the database takes no message. Then "offline" would come when it has long been there again."""
    d = connect(nodes[0], name, payload=b"first")
    with db.transaction():
        db.execute("LOCK TABLE message IN ACCESS EXCLUSIVE MODE")
        d.publish(f"d2c/{name}/x", b"last")
        d.s.close()
        wait_for(lambda: nodes[0].get("/stats")["wills_waiting"] == 1, what="will")
        newer = connect(nodes[1], name, payload=b"second")
    wait_for(lambda: nodes[0].get("/stats")["wills_waiting"] == 0 and messages(db, name), what="end")
    assert messages(db, name) == [("x", b"last")]
    newer.s.sendall(GOODBYE)


def test_it_is_back_while_its_will_is_stored(nodes, db, name):
    """Its new connection has the row first, and the older one's will isn't said."""
    d = connect(nodes[0], name)
    with db.transaction():
        db.execute("UPDATE session SET epoch = gen_random_uuid() WHERE client_id = %s", (name,))       # as registering does
        d.s.close()
        wait_for(lambda: db.execute("SELECT 1 FROM pg_locks WHERE NOT granted").fetchone(), what="node that wants to store it")
    wait_for(lambda: nodes[0].get("/stats")["wills_waiting"] == 0, what="end")
    assert not messages(db, name) and db.execute("DELETE FROM session WHERE client_id = %s RETURNING 1", (name,)).fetchone()


def test_a_will_that_waits_holds_up_nobody(nodes, db, name):
    """While the database takes no message, devices still connect, the one that is lost too. Here only today's part is locked, as somebody
    does who makes an index."""
    today = db.execute("SELECT 'message_' || to_char(now() AT TIME ZONE 'UTC', 'YYYYMMDD')").fetchone()[0]
    d = connect(nodes[0], name)
    with db.transaction():
        db.execute(f"LOCK TABLE {today} IN SHARE MODE")
        d.s.close()
        wait_for(lambda: nodes[0].get("/stats")["wills_waiting"] == 1, what="will")
        time.sleep(0.5)                                 # it is asking the database
        start = time.monotonic()
        here = [Raw(nodes[0].mqtt, other) for other in (name + "a", name)]
        assert [d.code for d in here] == [0, 0] and time.monotonic() - start < 2
        assert nodes[1].publish((name + "a", "t", "x"), (name, "t", "x")) == ["sent", "sent"]
    assert not messages(db, name)


def test_many_at_once_among_very_many(nodes, db, name):
    """As when a mobile network fails. Whatever takes the database longer than 5 seconds never ends, as it is tried again."""
    db.execute("INSERT INTO session (client_id, node_id, epoch) SELECT %s || i, (SELECT node_id FROM node LIMIT 1), gen_random_uuid() "
               "FROM generate_series(1, 100000) AS i", (name + "-other-",))
    names = [f"{name}-{i}" for i in range(400)]
    try:
        db.execute("INSERT INTO released SELECT unnest(%s::text[])", (names,))
        for d in [connect(nodes[0], n) for n in names]:
            d.s.close()
        wait_for(lambda: db.execute("SELECT count(*) FROM message WHERE client_id = ANY(%s)", (names,)).fetchone() == (400,), what="400 wills")
    finally:
        db.execute("DELETE FROM session WHERE client_id LIKE %s", (name + "-other-%",))


@pytest.mark.parametrize("topic, stored", [("status", 0), ("health", 1), ("register", 1), ("cfg/state", 1)])
@pytest.mark.parametrize("how", ["never released", "held later", "shut out"])
def test_a_held_device(nodes, db, name, topic, stored, how):
    """Its will is worth as much as what it could send itself. The database's word counts, when it goes."""
    if how == "never released":
        db.execute("DELETE FROM released WHERE client_id = %s", (name,))
    d = connect(nodes[0], name, topic)
    if how == "shut out":
        nodes[1].call("PUT", f"/blocked/{name}")
        assert d.closed_with() == 0x98
    else:
        if how == "held later":
            nodes[1].call("DELETE", f"/released/{name}")
        d.s.close()
    is_gone(db, name)
    assert len(messages(db, name)) == stored


def test_released_later(nodes, db, name):
    db.execute("DELETE FROM released WHERE client_id = %s", (name,))
    d = connect(nodes[0], name)
    nodes[1].call("PUT", f"/released/{name}")
    d.s.close()
    is_gone(db, name)
    assert len(messages(db, name)) == 1


def test_one_that_was_never_let_in(nodes, db, name):
    nodes[0].call("PUT", f"/blocked/{name}")
    d = Raw(nodes[0].mqtt, name, will=m.will(f"d2c/{name}/health"))
    assert d.code == 0x87 and d.read() is None
    bad = Raw(nodes[0].mqtt, "a/b", will=m.will("d2c/a/b/health"))
    assert bad.code == 0x85 and bad.read() is None
    time.sleep(0.5)
    assert not messages(db, name) and not messages(db, "a/b") and not messages(db, "a")


@pytest.mark.parametrize("topic, payload", [
    ("d2c/{}a/status", b"x"), ("c2d/{}/cmd", b"x"), ("d2c/{}", b"x"), ("d2c/{}/#", b"x"), ("d2c/{}/+/x", b"x"), ("", b"x"),
    ("d2c/{}/fw/get", b"x"), ("d2c/{}/status", b"x" * 1024), ("d2c/{}/" + "t" * 1024, b"")])
def test_one_that_cannot_be(nodes, db, name, topic, payload):
    """It is left out and counted, and the device connects all the same: refused, it might stay away for hours."""
    before = nodes[0].get("/stats").get("wills_refused", 0)
    d = Raw(nodes[0].mqtt, name, will=m.will(topic.format(name), payload))
    assert d.code == 0
    d.publish(f"d2c/{name}/x", b"good")
    d.s.close()
    is_gone(db, name)
    wait_for(lambda: messages(db, name), what="message")
    assert messages(db, name) == [("x", b"good")] and not messages(db, name + "a")
    assert nodes[0].get("/stats")["wills_refused"] == before + 1


@pytest.mark.parametrize("about", [{"payload": b""}, {"payload": bytes(range(256))}, {"qos": 0}, {"qos": 2}, {"retain": 1}, {"topic": "a/b/ü"}])
def test_ones_that_can_be(nodes, db, name, about):
    """QoS and retain say how to pass it on, and nobody gets it over MQTT."""
    connect(nodes[0], name, **about).s.close()
    is_gone(db, name)
    assert messages(db, name) == [(about.get("topic", "status"), about.get("payload", b"offline"))]


def test_the_largest(nodes, db, name):
    payload = b"x" * (1024 - len(f"d2c/{name}/status"))
    for p in (payload, payload + b"x"):
        connect(nodes[0], name, payload=p).s.close()
        is_gone(db, name)
        assert messages(db, name) == [("status", payload)]


@pytest.mark.parametrize("props, about", [
    (b"\1\1\2\0\0\x0e\x10\3" + m.string("text/plain"), ("text/plain", True, 3600)),
    (b"\x18\0\0\0\5\x26" + m.string("k") + m.string("v") + b"\x08" + m.string("reply"), (None, None, None)),
    (b"\3" + m.string("x" * 65) + b"\1\1", (None, True, None))])
def test_what_it_says_about_itself(nodes, db, name, props, about):
    """As for every message. A delay means nothing here: it ends with the session at the latest, and that with the connection."""
    connect(nodes[0], name, props=props).s.close()
    is_gone(db, name)
    assert db.execute("SELECT content_type, is_text, expires_s FROM message WHERE client_id = %s", (name,)).fetchall() == [about]


def test_many_wills_are_too_much_too(qos1, device, db):
    """They count like messages, when the device connects. Otherwise connecting again and again would cost it nothing."""
    name = device({"hold_day": 3000})
    for _ in range(5):                                  # 200 and more for each
        connect(qos1, name, payload=b"x" * 900).s.close()
        is_gone(db, name)
    wait_for(lambda: [a["cause"] for a in alarms(qos1, name)] == ["day_flood"], what="alarm")
    assert count(db, name) < 5
    db.execute("DELETE FROM released WHERE client_id = %s", (name,))
    connect(qos1, name).s.close()
    is_gone(db, name)
    assert count(db, name) < 5


def test_a_held_device_has_no_more_wills_than_messages(qos1, device, db):
    name = device({"held_day": 3000})
    db.execute("DELETE FROM released WHERE client_id = %s", (name,))
    for _ in range(5):
        connect(qos1, name, "health", payload=b"x" * 900).s.close()
        is_gone(db, name)
    assert count(db, name) == 2
