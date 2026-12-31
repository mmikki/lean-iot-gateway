"""How much a service may send to the devices: docs/limits.md. The tokens `command`, `maintain` and `configure` have the numbers that everybody
gets."""

import json
import time
import urllib.error
import uuid

import mqtt as m
import pytest
from conftest import Gateway, Raw, wait_for
from crazy import post

MANY = 1e9
COLUMNS = "one_at_once, one_every_s, all_at_once, all_every_s"
SIX = COLUMNS + ", any_at_once, any_every_s"


def order(node, *messages, token="command", topic="cmd", **more):
    body = [{"client": c, "topic": topic, "payload": "x", **more} for c in messages]
    return node.call("POST", "/publish", json.dumps(body).encode(), token)


def change(node, clients, payloads, token="configure", topic="cfg/change"):
    """Each payload to each device."""
    body = [{"client": c, "topic": topic, "payload": str(x)} for x in payloads for c in clients]
    return node.call("POST", "/publish", json.dumps(body).encode(), token)


def arrived(d, wait=0.3):
    """How many messages, until none comes any more."""
    n = 0
    while True:
        try:
            assert d.read(wait)[0] == m.PUBLISH
        except TimeoutError:
            return n
        n += 1


def of(node, service):
    """The open alarms about it."""
    return [a for a in node.get("/alarms") if a.get("service") == service]


def alarm_about(node, service):
    [alarm] = wait_for(lambda: of(node, service), what="alarm")
    return alarm


@pytest.fixture
def numbers(nodes, db):
    """numbers(service, what, ...): numbers of its own, for this test. For `configure` there are six."""
    made = []

    def give(service, what, *its):
        if what == "configure":
            db.execute(f"INSERT INTO configure_limit (service, {SIX}) VALUES (%s, %s, %s, %s, %s, %s, %s)", (service, *its))
        else:
            db.execute(f"INSERT INTO sending_limit (service, what, {COLUMNS}) VALUES (%s, %s, %s, %s, %s, %s)", (service, what, *its))
        made.append((service, what))
        time.sleep(2.3)                 # the nodes read them every 2 s
    yield give
    for service, what in made:
        if what == "configure":
            db.execute("DELETE FROM configure_limit WHERE service = %s", (service,))
        else:
            db.execute("DELETE FROM sending_limit WHERE service = %s AND what = %s", (service, what))
    time.sleep(2.3)


@pytest.fixture
def fresh(nodes):
    """Two nodes that haven't counted anything yet, nor raised an alarm, which they do again only after a while. And none is open."""
    pair = Gateway(18835, 18085), Gateway(18836, 18086)
    post(pair[0], "/alarms/close", [a["id"] for a in pair[0].get("/alarms")])
    yield pair
    for g in pair:
        g.stop()


def test_one_device_gets_so_many_commands(nodes, name):
    """Counted where the device is, whichever node was asked."""
    a, b = Raw(nodes[0].mqtt, name + "a"), Raw(nodes[0].mqtt, name + "b")
    start = time.monotonic()
    assert order(nodes[0], *[name + "a"] * 6) == ["sent"] * 6
    got = order(nodes[1], *[name + "a"] * 8, name + "b")
    if time.monotonic() - start < 0.9:                      # or one more is due
        assert got == ["sent"] * 4 + ["too_many"] * 4 + ["sent"]
    assert arrived(a) == [*got[:8]].count("sent") + 6 and arrived(b) == 1
    wait_for(lambda: order(nodes[1], name + "a") == ["sent"], 2, "room for one more")


def test_one_device_gets_few_orders(nodes, name, db):
    """Also a held one, and it doesn't help to connect again: a restart does just that."""
    db.execute("DELETE FROM released WHERE client_id = %s", (name,))
    d = Raw(nodes[0].mqtt, name)
    assert order(nodes[1], *[name] * 4, token="maintain", topic="maint") == ["sent"] * 4 and arrived(d) == 4
    d = Raw(nodes[0].mqtt, name)
    assert order(nodes[0], *[name] * 4, token="maintain", topic="maint") == ["sent"] * 2 + ["too_many"] * 2 and arrived(d) == 2


def test_what_isnt_a_command_or_an_order_has_no_limit(nodes, name):
    """And what makes safer has none: the brake works, whatever was sent before."""
    d = Raw(nodes[0].mqtt, name)
    assert "too_many" in order(nodes[0], *[name] * 20)
    for topic, right in (("register/ack", "register"), ("fw/1/A/0", "firmware")):
        assert order(nodes[1], *[name] * 1000, token=right, topic=topic) == ["sent"] * 1000
        while d.read()[2][2:].startswith(f"c2d/{name}/cmd".encode()):
            pass
        assert arrived(d) == 999
    for _ in range(30):
        nodes[0].call("DELETE", f"/released/{name}", token="restrict")
    wait_for(lambda: order(nodes[0], name) == ["held"], 4, "hold")
    nodes[0].call("PUT", f"/blocked/{name}", token="restrict")
    while d.read()[0] != m.DISCONNECT:
        pass


def test_a_service_sends_so_many_to_all(fresh, name, numbers):
    """What doesn't reach a device doesn't count: neither those that are away nor the held ones."""
    nodes = fresh
    numbers("command", "command", MANY, 1, 5, 1000)
    a, b = Raw(nodes[0].mqtt, name + "a"), Raw(nodes[1].mqtt, name + "b")
    held = Raw(nodes[1].mqtt, name + "-new")
    assert held.code == 0
    for _ in range(3):
        assert order(nodes[0], *[name + "-away", name + "-new"] * 2) == ["offline", "held"] * 2
    assert order(nodes[0], *[name + "a", name + "b"] * 4) == ["sent"] * 5 + ["too_many"] * 3
    assert (arrived(a), arrived(b)) == (3, 2)
    assert order(nodes[0], name + "a", name + "-away") == ["too_many"] * 2          # not even looked for
    assert order(nodes[1], name + "a") == ["sent"]                                  # each node counts by itself
    alarm = alarm_about(nodes[0], "command")
    assert (alarm["cause"], alarm["seen"], alarm["allowed"], alarm["topic"]) == ("commands", 8, 5, f"c2d/{name}b/cmd")


def test_what_may_have_arrived_counts(fresh, db, name, numbers):
    """Its node doesn't answer."""
    nodes = fresh
    numbers("command", "command", MANY, 1, 2, 1000)
    node = uuid.uuid4()
    db.execute("INSERT INTO node (node_id, url) VALUES (%s, 'http://127.0.0.1:9')", (node,))
    db.execute("INSERT INTO session (client_id, node_id, epoch) VALUES (%s, %s, %s)", (name, node, uuid.uuid4()))
    try:
        assert order(nodes[0], *[name] * 3) == ["unknown"] * 2 + ["too_many"]
        assert order(nodes[0], name) == ["too_many"]
    finally:
        db.execute("DELETE FROM node WHERE node_id = %s", (node,))


def test_what_a_device_cant_take_doesnt_count(nodes, name):
    d = Raw(nodes[0].mqtt, name, props=b"\x27\0\0\0\x64")
    for node in nodes:
        assert order(node, *[name] * 10, token="maintain", topic="maint", payload="x" * 100) == ["too_large"] * 10
    assert order(nodes[1], *[name] * 7, token="maintain", topic="maint") == ["sent"] * 6 + ["too_many"] and arrived(d) == 6


def test_a_call_that_failed_doesnt_count(fresh, db, name, numbers):
    """The database is away, so nobody knows where the devices are. A service that tries again isn't one that sends too much."""
    nodes = fresh
    numbers("command", "command", MANY, 1, 2, 1000)
    d = Raw(nodes[0].mqtt, name)
    with db.transaction():
        db.execute("LOCK TABLE session IN ACCESS EXCLUSIVE MODE")
        with pytest.raises(urllib.error.HTTPError) as e:
            order(nodes[0], *[name + "-away"] * 2)
        assert e.value.code == 500
    wait_for(lambda: order(nodes[0], name, name) == ["sent"] * 2, what="both")
    assert order(nodes[0], name) == ["too_many"] and arrived(d) == 2


def test_the_alarm_names_the_service(fresh, db, name):
    """One for each service and cause, however many devices and calls. It doesn't touch the device."""
    nodes = fresh
    a, b, c = Raw(nodes[0].mqtt, name + "a"), Raw(nodes[0].mqtt, name + "b"), Raw(nodes[1].mqtt, name)
    for _ in range(2):
        order(nodes[1], *[name + "a", name + "b"] * 9, token="maintain", topic="maint")
        order(nodes[0], *[name] * 9, token="maintain", topic="maint")
    alarm = alarm_about(nodes[0], "maintain")
    ident = alarm.pop("id")
    assert alarm.pop("at")
    assert alarm.pop("topic") in (f"c2d/{name}a/maint", f"c2d/{name}/maint")
    assert alarm == {"client": None, "kind": None, "service": "maintain", "cause": "orders_to_one", "held": False, "seen": 9, "allowed": 6}
    assert nodes[0].get("/stats")["down_too_many"] == 6 + 18
    assert db.execute("SELECT count(*) FROM released WHERE client_id LIKE %s", (name + "%",)).fetchone() == (3,)
    assert arrived(a) == arrived(b) == arrived(c) == 6

    assert post(nodes[0], "/alarms/close", [ident], "release") == [True] and of(nodes[0], "maintain") == []
    assert db.execute("SELECT caller, what, client_id FROM decision ORDER BY id DESC LIMIT 1").fetchone() == (
        "release", "close: orders_to_one of maintain", "")

    def goes_on():
        order(nodes[0], name + "a", token="maintain", topic="maint")
        return of(nodes[0], "maintain")
    wait_for(goes_on, 15, "new alarm, as it goes on")


def test_one_service_cant_use_up_anothers(nodes, name, numbers):
    """So a service of its own can always stop the devices, whatever the others send."""
    numbers("maintain", "maintain", 2, 1000, 2, 1000)           # here the others are the ones with numbers of their own
    d = Raw(nodes[0].mqtt, name)
    assert order(nodes[1], *[name] * 3, token="maintain", topic="maint") == ["sent"] * 2 + ["too_many"]
    assert order(nodes[1], name, token="everything", topic="maint") == ["sent"]
    assert "too_many" in order(nodes[0], *[name] * 20) and order(nodes[0], name, token="everything") == ["sent"]
    assert arrived(d) >= 14


def test_new_numbers_are_followed(nodes, db, name, numbers):
    d = Raw(nodes[0].mqtt, name)
    numbers("command", "command", 1, 1000, MANY, 1)
    assert order(nodes[1], name, name) == ["sent", "too_many"]
    db.execute("UPDATE sending_limit SET one_at_once = 3, one_every_s = 0.001 WHERE service = 'command'")
    time.sleep(2.3)
    assert order(nodes[1], *[name] * 3) == ["sent"] * 3
    assert arrived(d) == 4


def test_without_a_number_nothing_is_sent(fresh, db, name):
    """Somebody has deleted a row by mistake. It is noticed at once, and is no way round the limits."""
    nodes = fresh
    d = Raw(nodes[0].mqtt, name)
    with db.transaction():
        row = db.execute(f"DELETE FROM sending_limit WHERE service = '' AND what = 'maintain' RETURNING {COLUMNS}").fetchone()
    try:
        time.sleep(2.3)
        assert order(nodes[0], name, token="maintain", topic="maint") == ["too_many"] and order(nodes[0], name) == ["sent"]
        assert alarm_about(nodes[0], "maintain")["cause"] == "orders" and arrived(d) == 1
    finally:
        db.execute(f"INSERT INTO sending_limit (service, what, {COLUMNS}) VALUES ('', 'maintain', %s, %s, %s, %s)", row)
        time.sleep(2.3)


def test_a_node_that_doesnt_say_for_whom(nodes, name):
    """One from before. What it passes on is limited too, as for a service without numbers of its own."""
    d = Raw(nodes[0].mqtt, name)

    def deliver(n, path="/internal/deliver"):
        return post(nodes[0], path, [[name, f"c2d/{name}/maint", b"x".hex()]] * n, "node")
    assert deliver(8) == ["sent"] * 6 + ["too_many"] * 2
    assert deliver(1, "/internal/deliver?service=another") == ["sent"] and arrived(d) == 7


@pytest.mark.parametrize("row", ["('x', 'configure', 1, 1, 1, 1)", "('', 'command', 1, 1, 1, 1)", *(f"('x', 'command', {four})" for four in (
    "0, 1, 1, 1", "1, 0, 1, 1", "1, 1, 0.5, 1", "1, 1, 1, -1", "'NaN', 1, 1, 1", "1, 'NaN', 1, 1", "1, 1, 'NaN', 1", "1, 1, 1, 'NaN'"))])
def test_a_number_that_means_nothing(nodes, db, row):
    with pytest.raises(Exception, match="violates (check|unique) constraint"):
        db.execute(f"INSERT INTO sending_limit (service, what, {COLUMNS}) VALUES {row}")


# What needs the right `configure`

def test_one_device_gets_so_many_changes(fresh, name, db):
    """Also a held one, on whichever node it is asked for, and it doesn't help to connect again. Another device isn't touched."""
    nodes = fresh
    db.execute("DELETE FROM released WHERE client_id = %s", (name + "a",))
    a, b = Raw(nodes[0].mqtt, name + "a"), Raw(nodes[1].mqtt, name + "b")
    start = time.monotonic()
    assert change(nodes[0], [name + "a"], range(60)) == ["sent"] * 60 and arrived(a) == 60
    a = Raw(nodes[0].mqtt, name + "a")
    got = change(nodes[1], [name + "a"], range(60, 110))
    assert got == ["sent"] * 40 + ["too_many"] * 10 and arrived(a) == 40
    assert change(nodes[1], [name + "a"], ["question"], topic="cfg/fetch") == ["too_many"]          # it asks as much of the device
    assert time.monotonic() - start < 50                                                            # or one more would be due
    assert change(nodes[0], [name + "b"], range(3)) == ["sent"] * 3 and arrived(b) == 3
    alarm = alarm_about(nodes[0], "configure")
    assert (alarm["cause"], alarm["allowed"], alarm["topic"]) == ("changes_to_one", 100, f"c2d/{name}a/cfg/change")
    assert not alarm["held"] and alarm["seen"] >= 110


def test_a_change_sent_again_isnt_a_new_one(fresh, name, numbers):
    """So a back end can send it until the device has it, by either node, and the acknowledgements go on."""
    nodes = fresh
    numbers("configure", "configure", 2, 1000, 3, 1000, MANY, 1)
    a, b = Raw(nodes[0].mqtt, name + "a"), Raw(nodes[0].mqtt, name + "b")
    for _ in range(20):
        assert change(nodes[0], [name + "a"], ["one", "two"]) == ["sent"] * 2
        assert change(nodes[1], [name + "a"], ["one"]) == ["sent"]
    assert change(nodes[1], [name + "a"], ["three", "two", "one"]) == ["too_many", "sent", "sent"]
    assert change(nodes[0], [name + "b"], ["one"]) == ["sent"]                      # the same words, for another device: the third of all
    assert change(nodes[0], [name + "b", name + "a"], ["two", "one"]) == ["too_many", "sent", "sent", "sent"]
    for topic in ("cfg/state/ack", "cfg/audit/ack"):
        assert change(nodes[0], [name + "a"], range(200), topic=topic) == ["sent"] * 200
    assert arrived(a) == 60 + 2 + 2 + 400 and arrived(b) == 2


def test_a_service_changes_so_many_devices(fresh, name, numbers):
    """To all of them together. What reaches no device doesn't count, and is as new as before."""
    nodes = fresh
    numbers("configure", "configure", MANY, 1, 5, 1000, MANY, 1)
    devices = [Raw(nodes[i % 2].mqtt, f"{name}-{i}") for i in range(8)]
    for _ in range(3):
        assert change(nodes[0], [name + "-away"], "xyz") == ["offline"] * 3
    assert change(nodes[0], [f"{name}-{i}" for i in range(8)], ["wrong"]) == ["sent"] * 5 + ["too_many"] * 3
    assert [arrived(d, 0.1) for d in devices] == [1] * 5 + [0] * 3
    assert change(nodes[0], [name + "-0", name + "-7"], ["x"], topic="cfg/state/ack") == ["sent"] * 2     # those have no limit to all
    alarm = alarm_about(nodes[0], "configure")
    assert (alarm["cause"], alarm["seen"], alarm["allowed"], alarm["topic"]) == ("changes", 8, 5, f"c2d/{name}-5/cfg/change")


def test_what_isnt_new_has_a_limit_too(fresh, name):
    """Each message costs the device data, also one that it has already."""
    nodes = fresh
    a, b = Raw(nodes[0].mqtt, name + "a"), Raw(nodes[0].mqtt, name + "b")
    start = time.monotonic()
    got = change(nodes[1], [name + "a"], ["again"] * 300)
    assert got[:100] == ["sent"] * 100 and got.count("sent") <= 101 + (time.monotonic() - start)
    got = change(nodes[1], [name + "b"], range(300), topic="cfg/state/ack")
    assert got[:100] == ["sent"] * 100 and got.count("sent") <= 101 + (time.monotonic() - start)
    alarm = alarm_about(nodes[0], "configure")
    assert (alarm["cause"], alarm["allowed"]) == ("configuration_to_one", 100)
    wait_for(lambda: change(nodes[1], [name + "a"], ["again"]) == ["sent"], 3, "room for one more")
    assert arrived(a) >= 101 and arrived(b) >= 100


def test_configuration_without_a_number(fresh, db, name):
    """Nothing is sent, and it is noticed. New numbers are followed."""
    nodes = fresh
    d = Raw(nodes[0].mqtt, name)
    with db.transaction():
        row = db.execute(f"DELETE FROM configure_limit WHERE service = '' RETURNING {SIX}").fetchone()
    try:
        time.sleep(2.3)
        assert change(nodes[0], [name], ["x"]) == ["too_many"] and change(nodes[0], [name], ["x"], topic="cfg/state/ack") == ["too_many"]
        both = wait_for(lambda: len(x := of(nodes[0], "configure")) == 2 and x, what="both alarms")
        assert {a["cause"] for a in both} == {"changes", "configuration_to_one"}
        assert change(nodes[0], [name], ["x"], token="everything") == ["sent"] and order(nodes[0], name) == ["sent"]
    finally:
        db.execute(f"INSERT INTO configure_limit (service, {SIX}) VALUES ('', %s, %s, %s, %s, %s, %s)", row)
        time.sleep(2.3)
    assert row == (100, 60, 1000, 0.1, 100, 1)
    assert change(nodes[0], [name], ["x"]) == ["sent"] and arrived(d) == 3


@pytest.mark.parametrize("row", ["('', 1, 1, 1, 1, 1, 1)", *(f"('x', {six})" for six in (
    "0, 1, 1, 1, 1, 1", "1, 0, 1, 1, 1, 1", "1, 1, 0.5, 1, 1, 1", "1, 1, 1, -1, 1, 1", "1, 1, 1, 1, 0, 1", "1, 1, 1, 1, 1, 0",
    "'NaN', 1, 1, 1, 1, 1", "1, 'NaN', 1, 1, 1, 1", "1, 1, 'NaN', 1, 1, 1", "1, 1, 1, 'NaN', 1, 1", "1, 1, 1, 1, 'NaN', 1", "1, 1, 1, 1, 1, 'NaN'"))])
def test_a_number_for_configuration_that_means_nothing(nodes, db, row):
    with pytest.raises(Exception, match="violates (check|unique) constraint"):
        db.execute(f"INSERT INTO configure_limit (service, {SIX}) VALUES {row}")
