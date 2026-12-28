"""Devices that send far too much are held: docs/limits.md. The rules themselves are tested in src/tests.rs, where time passes faster."""

import statistics
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor

import mqtt as m
import pytest
from conftest import Raw, wait_for
from crazy import FLOOD, alarms, causes, conflict, count, flood, is_released, post


def test_a_crazy_device_is_held_and_nobody_else_notices(qos1, db, device, name):
    crazy, other = device(FLOOD), Raw(qos1.mqtt, name + "a")
    d = Raw(qos1.mqtt, crazy)
    start = time.monotonic()
    flood(d, f"d2c/{crazy}/telemetry")
    waits = []
    while not (found := alarms(qos1, crazy)):
        sent, n = time.monotonic(), len(waits) + 1
        other.publish(f"d2c/{name}a/x", b"x", 1, n)
        assert other.read() == (m.PUBACK, 0, n.to_bytes(2))
        waits.append(time.monotonic() - sent)
        assert time.monotonic() - start < 10
        time.sleep(0.02)
    assert statistics.median(waits) < 0.05                          # about 1 ms, as without the crazy one. A busy computer has its moments
    [a] = found
    assert (a["cause"], a["held"], a["topic"], a["allowed"]) == ("flood", True, f"d2c/{crazy}/telemetry", 2) and a["seen"] >= 2
    assert not is_released(db, crazy)
    assert db.execute("SELECT caller, what FROM decision WHERE client_id = %s", (crazy,)).fetchall() == [("(gateway)", "hold: flood")]
    # It is still there and goes on, but nothing more is stored. It can be repaired: settings reach it, a command doesn't.
    time.sleep(0.5)
    before = count(db, crazy)
    assert before < 50 * (time.monotonic() - start) + 60
    assert qos1.publish((crazy, "cmd", "x"), (crazy, "cfg/change", "x"), (crazy, "maint", "x")) == ["held", "sent", "sent"]
    assert d.read()[2] == m.string(f"c2d/{crazy}/cfg/change") + b"\0x"
    time.sleep(4)                                                   # long enough to be held a second time
    assert count(db, crazy) == before and causes(qos1, crazy) == ["flood"]


def test_the_hold_stays_until_the_alarm_is_closed(nodes, qos1, db, device, stored):
    name = device(FLOOD)
    d = Raw(qos1.mqtt, name)
    flood(d, f"d2c/{name}/x")
    [a] = wait_for(lambda: alarms(qos1, name), what="alarm")
    d.s.close()
    # It starts again and registers, at another node. The back end releases every device that it knows.
    d = Raw(nodes[0].mqtt, name)
    assert conflict(nodes[1], name) and post(nodes[0], "/release", [name, name + "a"]) == ["alarm", "done"]
    assert nodes[0].publish((name, "cmd", "x")) == ["held"]
    assert post(nodes[0], "/alarms/close", [a["id"], 0, a["id"]], "release") == [True, False, True]
    assert post(nodes[0], "/alarms/close", [a["id"]]) == [False]
    assert db.execute("SELECT closed_by FROM alarm WHERE id = %s", (a["id"],)).fetchone() == ("release",)
    record = db.execute("SELECT caller, what FROM decision WHERE client_id = %s ORDER BY id DESC LIMIT 1", (name,))
    assert record.fetchone() == ("release", "close: flood")
    assert nodes[0].publish((name, "cmd", "x")) == ["held"] and alarms(nodes[0], name) == []       # closing releases nobody
    nodes[0].call("PUT", f"/released/{name}")
    assert nodes[0].publish((name, "cmd", "x")) == ["sent"]
    before = count(db, name)
    d.publish(f"d2c/{name}/x", b"works again")
    assert stored(name, before + 1)[-1][1] == b"works again"
    # Not repaired after all.
    d = Raw(qos1.mqtt, name)
    flood(d, f"d2c/{name}/x")
    wait_for(lambda: causes(qos1, name) == ["flood"], what="second alarm")


def test_connecting_again_does_not_help_it(qos1, device):
    name = device({"slow_messages": 50, "hold_s": 3})
    end = time.monotonic() + 15
    while not alarms(qos1, name):
        assert time.monotonic() < end
        d = Raw(qos1.mqtt, name)
        flood(d, f"d2c/{name}/x", 0.8)
        time.sleep(0.8)
        d.s.close()
    assert causes(qos1, name) == ["flood"]


def test_many_at_once(nodes, db, name):
    names = [name, name + "a", name + "b"]
    devices = [Raw(nodes[1].mqtt, n) for n in names]
    commands = [(n, "cmd", "x") for n in names]
    assert post(nodes[0], "/hold", names, "restrict") == ["done"] * 3
    wait_for(lambda: nodes[0].publish(*commands) == ["held"] * 3, 4, "hold")
    assert post(nodes[0], "/release", names) == ["done"] * 3 and nodes[0].publish(*commands) == ["sent"] * 3
    assert post(nodes[0], "/shut-out", [*names, name]) == ["done"] * 4
    for d in devices:
        wait_for(lambda d=d: d.read()[0] == m.DISCONNECT, 5, "end")
    assert Raw(nodes[0].mqtt, name).code == 0x87
    assert post(nodes[0], "/let-in", names) == ["done"] * 3
    assert Raw(nodes[0].mqtt, name).code == 0 and not is_released(db, name)
    whats = [r[0] for r in db.execute("SELECT what FROM decision WHERE client_id = %s ORDER BY id", (name + "a",))]
    assert whats == ["hold", "release", "shut out", "let in"]
    for bad in ({"x": 1}, [1], [""], ["a/b"], ["x"] * 1001):
        with pytest.raises(urllib.error.HTTPError) as e:
            post(nodes[0], "/release", bad)
        assert e.value.code == 400
    assert post(nodes[0], "/release", []) == []


def test_a_release_and_an_alarm_at_the_same_moment(nodes, qos1, db, device, name):
    """Whoever is first: a device with such an alarm is never released. Often, as it is about moments."""
    device({"hold_day": 1_000})
    answers = set()
    for i in range(60):
        n = f"{name}-{i}"
        db.execute("INSERT INTO device_kind SELECT %s, kind FROM device_kind WHERE client_id = %s", (n, name))
        db.execute("INSERT INTO released VALUES (%s)", (n,))
        d = Raw(qos1.mqtt, n)
        with ThreadPoolExecutor(8) as pool:
            calls = [pool.submit(post, nodes[k % 2], "/release", [n]) for k in range(4)]
            time.sleep(i % 10 / 2000)
            d.publish(f"d2c/{n}/x", b"x" * 1500, 1, 1)
            calls += [pool.submit(post, nodes[k % 2], "/release", [n]) for k in range(4)]
            answers |= {c.result()[0] for c in calls}
        wait_for(lambda n=n: causes(qos1, n) == ["day_flood"], what="hold")
        assert not is_released(db, n)
    assert answers == {"done", "alarm"}                             # both orders have happened


def test_the_database_is_away(qos1, db, device):
    """It is held as soon as that can be stored. Until then it is slowed down."""
    name = device(FLOOD)
    d = Raw(qos1.mqtt, name)
    with db.transaction():
        db.execute("LOCK TABLE alarm IN ACCESS EXCLUSIVE MODE")
        flood(d, f"d2c/{name}/x")
        time.sleep(7)                                               # a statement ends after 5 s
        assert count(db, name) < 50 * 7 + 60
    wait_for(lambda: causes(qos1, name) == ["flood"], what="alarm")
    assert not is_released(db, name)
