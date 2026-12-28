"""What is slowed down, and what is an alarm: docs/limits.md."""

import time
import urllib.error

import mqtt as m
import pytest
from conftest import Gateway, Raw, wait_for
from crazy import FLOOD, alarms, causes, count, is_released, post


def test_too_much_in_a_day(qos1, db, device):
    """Slowly, so that only the sum shows it."""
    name = device({"alarm_day": 5_000, "hold_day": 20_000})
    d = Raw(qos1.mqtt, name)

    def send(n):
        for i in range(1, n + 1):
            d.publish(f"d2c/{name}/x", b"x" * 800, 1, i)            # about 1,040 bytes each, as they are counted
            assert d.read()[0] == m.PUBACK
    send(4)
    assert alarms(qos1, name) == []
    send(3)
    [a] = wait_for(lambda: alarms(qos1, name), what="alarm")
    assert (a["cause"], a["held"], a["allowed"]) == ("day", False, 5_000) and is_released(db, name)
    send(20)
    wait_for(lambda: causes(qos1, name) == ["day", "day_flood"], what="hold")
    assert not is_released(db, name) and count(db, name) <= 27
    # Repaired and released on the same day, it isn't held again for what it sent before. Not even by a node that hasn't heard yet.
    post(qos1, "/alarms/close", [a["id"] for a in alarms(qos1, name)])
    before = count(db, name)
    qos1.call("PUT", f"/released/{name}")
    send(4)
    time.sleep(2.5)
    send(4)
    assert is_released(db, name) and count(db, name) == before + 8
    send(20)                                                        # not repaired after all
    wait_for(lambda: "day_flood" in causes(qos1, name) and not is_released(db, name), what="second hold")


def test_out_of_bounds_is_an_alarm_and_no_hold(qos1, db, device):
    name = device({"alarm_messages": 20, "alarm_s": 3})
    d = Raw(qos1.mqtt, name)
    for _ in range(3):                                              # catching up is no reason
        for _ in range(100):
            d.publish(f"d2c/{name}/x", b"")
        time.sleep(1)
        d.publish(f"d2c/{name}/x", b"")
        time.sleep(0.4)
    for _ in range(100):                                            # nor is a software update
        d.publish(f"d2c/{name}/fw/get", b"")
        time.sleep(0.02)
    assert alarms(qos1, name) == []
    end = time.monotonic() + 8
    while not (found := alarms(qos1, name)) and time.monotonic() < end:
        d.publish(f"d2c/{name}/x", b"")
        time.sleep(0.02)
    assert [(a["cause"], a["held"], a["allowed"]) for a in found] == [("rate", False, 20)] and 20 < found[0]["seen"] < 60
    assert is_released(db, name) and qos1.publish((name, "cmd", "x")) == ["sent"]


@pytest.mark.parametrize("topic", ["register", "cfg/state", "fw/get", "health"])
def test_a_held_device_cannot_flood_what_it_may_send(qos1, db, device, topic):
    name = device({"held_day": 5_000})
    qos1.call("DELETE", f"/released/{name}")
    d = Raw(qos1.mqtt, name)
    for i in range(1, 11):
        d.publish(f"d2c/{name}/{topic}", f"{i:750}".encode(), 1, i)
        assert d.read() == (m.PUBACK, 0, i.to_bytes(2))
    if topic == "fw/get":                                           # only the newest is kept, and the later ones were dropped
        time.sleep(0.5)
        assert int(db.execute("SELECT question FROM firmware_question WHERE client_id = %s", (name,)).fetchone()[0]) in (4, 5)
    else:
        assert count(db, name) in (4, 5)
    wait_for(lambda: causes(qos1, name) == ["held_flood"], what="alarm")
    assert qos1.publish((name, "maint", "x")) == ["sent"]           # still in reach
    assert d.read()[0] == m.PUBLISH
    if topic != "health":                                           # and it can still say how it is
        d.publish(f"d2c/{name}/health", b"{}", 1, 11)
        assert d.read() == (m.PUBACK, 0, b"\0\x0b") and count(db, name, "%/health") == 1


def test_connecting_again_and_again(qos1, db, device):
    name = device({"reconnects": 5})
    for _ in range(4):
        Raw(qos1.mqtt, name)
    time.sleep(0.3)
    assert alarms(qos1, name) == []
    for _ in range(4):
        d = Raw(qos1.mqtt, name)
    [a] = wait_for(lambda: alarms(qos1, name), what="alarm")
    assert (a["cause"], a["held"], a["seen"]) == ("reconnects", False, 5)
    assert is_released(db, name) and qos1.publish((name, "cmd", "x")) == ["sent"] and d.read()[0] == m.PUBLISH


def test_what_is_not_a_message_is_slowed_down_too(qos1, device):
    name = device({"slow_messages": 50})
    d = Raw(qos1.mqtt, name)
    start = time.monotonic()
    d.s.sendall(b"\xc0\0" * 150)
    for _ in range(150):
        assert d.read()[0] == m.PINGRESP
    assert 1.8 < time.monotonic() - start < 4                       # the first 50 at once
    new = Raw(qos1.mqtt, name)                                      # and a device that waits can be replaced at once
    d.s.sendall(b"\xc0\0" * 150)
    assert new.code == 0


def test_a_large_message_makes_it_wait(qos1, device, stored):
    name = device({"slow_bytes": 50_000})
    d = Raw(qos1.mqtt, name)
    start = time.monotonic()
    for i in range(1, 4):
        d.publish(f"d2c/{name}/x", b"x" * 100_000, 1, i)            # larger than it may send in a second
    for _ in range(3):
        assert d.read(10)[0] == m.PUBACK
    assert 2.5 < time.monotonic() - start < 6


def test_the_kind_of_a_connected_device_is_changed(qos1, db, device, name):
    device(FLOOD, name + "b")                                       # makes the kind
    [(slow,)] = db.execute("SELECT kind FROM device_kind WHERE client_id = %s", (name + "b",))
    d = Raw(qos1.mqtt, name)

    def pings(n):
        start = time.monotonic()
        d.s.sendall(b"\xc0\0" * n)
        for _ in range(n):
            assert d.read()[0] == m.PINGRESP
        return time.monotonic() - start
    assert pings(100) < 0.5
    assert qos1.call("PUT", f"/kind/{name}/{slow}", token="release") == {"kind": slow}
    time.sleep(2.5)
    assert pings(100) > 0.8
    qos1.call("PUT", f"/kind/{name}/default")
    time.sleep(2.5)
    assert pings(100) < 0.5
    with pytest.raises(urllib.error.HTTPError) as e:
        qos1.call("PUT", f"/kind/{name}/nonsense")
    assert e.value.code == 404
    rows = db.execute("SELECT caller, what FROM decision WHERE client_id = %s ORDER BY id", (name,)).fetchall()
    assert rows == [("release", f"kind {slow}"), ("everything", "kind default")]


def test_many_crazy_devices_are_one_alarm_for_the_fleet(qos1, db, device, name):
    def fleet():
        return [a for a in qos1.get("/alarms") if a["client"] is None and a["cause"] == "fleet"]

    def go_crazy(names):
        for n in names:
            d = Raw(qos1.mqtt, n)
            d.publish(f"d2c/{n}/x", b"x" * 100, 1, 1)
            assert d.read()[0] == m.PUBACK
        wait_for(lambda: all(alarms(qos1, n) for n in names), what="holds")
        time.sleep(0.3)
    names = [f"{name}-{i}" for i in range(8)]
    device({"hold_day": 100}, names[0])                             # makes the kind
    for n in names[1:]:
        db.execute("INSERT INTO device_kind SELECT %s, kind FROM device_kind WHERE client_id = %s", (n, names[0]))
        db.execute("INSERT INTO released VALUES (%s)", (n,))
    db.execute("INSERT INTO alarm (client_id, kind, cause, held, seen, allowed, topic, closed_at) VALUES ('', '', 'fleet', false, 0, 0, '', now())")
    db.execute("UPDATE fleet SET held = 3")                         # those of the other tests don't count: that one was closed
    try:
        go_crazy(names[:2])
        assert fleet() == []
        go_crazy(names[2:5])
        [a] = fleet()                                               # one, not three
        assert (a["seen"], a["allowed"], a["held"]) == (3, 3, False) and qos1.get("/alarms")[0] == a      # before all others
        assert not any(is_released(db, n) for n in names[:5])       # they are held all the same
        post(qos1, "/alarms/close", [a["id"]])
        go_crazy(names[5:7])
        assert fleet() == []                                        # it counts from zero
        go_crazy(names[7:8])
        assert len(fleet()) == 1
    finally:
        db.execute("UPDATE fleet SET held = 20")


def test_messages_that_grow_too_fast_are_an_alarm(nodes, db):
    db.execute("CREATE TABLE message_20200101 (LIKE message INCLUDING DEFAULTS)")
    db.execute("INSERT INTO retention DEFAULT VALUES ON CONFLICT (one) DO UPDATE SET days = 3650")
    db.execute("ALTER TABLE message ATTACH PARTITION message_20200101 FOR VALUES FROM ('2020-01-01 00:00+00') TO ('2020-01-02 00:00+00')")
    db.execute("INSERT INTO message (client_id, topic, payload, received_at)"
               " SELECT 'x', 'x', repeat('x', 1000)::bytea, now() FROM generate_series(1, 5000)")

    def growth():                                                   # a node looks when it starts, and each minute
        g = Gateway(18838, 18090)
        time.sleep(0.5)
        found = [a for a in g.get("/alarms") if a["cause"] == "growth"]
        g.stop()
        return found
    try:
        assert growth() == []                                       # under a gigabyte, nobody cares
        db.execute("UPDATE fleet SET growth_bytes = 1e6")
        [a] = growth()
        assert a["client"] is None and a["seen"] > 5e6 and a["allowed"] == 1e6
        db.execute("UPDATE alarm SET closed_at = now() WHERE id = %s", (a["id"],))
        assert growth() == []                                       # it is known, for today
    finally:
        db.execute("UPDATE fleet SET growth_bytes = 1e9")
        db.execute("UPDATE retention SET days = 7")
