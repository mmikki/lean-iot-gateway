"""How much a service may send to the devices: docs/limits.md. The tokens `command` and `maintain` have the numbers that everybody gets."""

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


def order(node, *messages, token="command", topic="cmd", **more):
    body = [{"client": c, "topic": topic, "payload": "x", **more} for c in messages]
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
    """numbers(service, what, ...): numbers of its own, for this test."""
    made = []

    def give(service, what, *four):
        db.execute(f"INSERT INTO sending_limit (service, what, {COLUMNS}) VALUES (%s, %s, %s, %s, %s, %s)", (service, what, *four))
        made.append((service, what))
        time.sleep(2.3)                 # the nodes read them every 2 s
    yield give
    for row in made:
        db.execute("DELETE FROM sending_limit WHERE service = %s AND what = %s", row)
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
    for topic, right in (("cfg/change", "configure"), ("register/ack", "register"), ("fw/1/A/0", "firmware")):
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
