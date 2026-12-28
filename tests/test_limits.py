"""Every device is limited until the back end releases it: A2 to A5 in docs/compatibility.md."""

import uuid

import mqtt as m
import pytest
from conftest import Raw, wait_for

UP = ["register", "cfg/state", "cfg/audit", "fw/get", "health"]
UP_NOT = ["telemetry", "reply", "", "register/x", "registers", "cfg", "config/x", "fw/got", "fw/get/x", "maint", "x/register", "health/x", "healthy"]
DOWN = ["register/ack", "cfg/change", "cfg/state/ack", "maint", "fw/piece/1"]
DOWN_NOT = ["cmd", "register", "register/ack/x", "cfg", "config/x", "maint/x", "fw", "x/maint"]


@pytest.fixture
def new():
    """A device that nobody has released."""
    return f"new-{uuid.uuid4().hex[:8]}"


def release(node, name):
    assert node.call("PUT", f"/released/{name}") == {"released": True}


def hold(node, name):
    assert node.call("DELETE", f"/released/{name}") == {"released": False}


def alive(d):
    """And nothing else has come."""
    d.s.sendall(b"\xc0\0")
    assert d.read()[0] == m.PINGRESP


@pytest.mark.parametrize("version", [m.V311, m.V5])
def test_a_new_device_may_send_little(qos1, stored, db, new, version):
    """What it may not send is acknowledged and dropped. A refusal could keep the real client away for minutes, for a message
    that it sent before it was held."""
    before = qos1.get("/stats").get("up_held", 0)
    d = Raw(qos1.mqtt, new, version=version)
    for i, topic in enumerate(UP_NOT + UP, 1):
        d.publish(f"d2c/{new}/{topic}", topic.encode(), qos=1, packet_id=i)
    for i in range(1, len(UP_NOT + UP) + 1):                        # in the order they were sent, as the standard asks
        assert d.read() == (m.PUBACK, 0, i.to_bytes(2))
    kept = [t for t in UP if t != "fw/get"]                         # that goes to a table of its own
    assert [t for t, _ in stored(new, len(kept))] == [f"d2c/{new}/{t}" for t in kept]
    wait_for(lambda: db.execute("SELECT question FROM firmware_question WHERE client_id = %s", (new,)).fetchall() == [(b"fw/get",)], what="question")
    assert qos1.get("/stats")["up_held"] - before == len(UP_NOT)


def test_a_new_device_may_receive_little(nodes, new):
    d = Raw(nodes[0].mqtt, new)
    for node in nodes:                                              # directly, and through the other node
        assert node.publish(*((new, t, "x") for t in DOWN_NOT + DOWN)) == ["held"] * len(DOWN_NOT) + ["sent"] * len(DOWN)
        assert [d.read()[2] for _ in DOWN] == [m.string(f"c2d/{new}/{t}") + b"\0x" for t in DOWN]
    alive(d)
    assert nodes[0].publish((new + "x", "cmd", "x")) == ["offline"]             # that comes first


def test_a_new_device_may_subscribe_to_all_its_topics(nodes, new):
    """So that its release needs no new subscription."""
    d = Raw(nodes[0].mqtt, new)
    d.s.sendall(m.packet(m.SUBSCRIBE, b"\0\1\0" + m.string(f"c2d/{new}/#") + b"\0" + m.string(f"c2d/{new}/cmd") + b"\0", 2))
    assert d.read() == (m.SUBACK, 0, b"\0\1\0\0\0")


def test_another_devices_topics_stay_refused(qos1, new):
    d = Raw(qos1.mqtt, new)
    d.publish("d2c/another/register", b"x", qos=1)
    assert d.read() == (m.PUBACK, 0, b"\0\1\x87")


def test_a_release_counts_from_its_answer(nodes, qos1, stored, new):
    """The back end releases a device and then tells it `stored`. What the device sends next must not be lost, though
    its node, another one than the back end asked, hasn't heard of the release. Often, as it is about moments."""
    for i in range(20):
        name = f"{new}-{i}"
        d = Raw(qos1.mqtt, name)
        release(nodes[0], name)
        d.publish(f"d2c/{name}/telemetry", b"x", qos=1)
        assert nodes[1].publish((name, "cmd", "x")) == ["sent"]
        assert {d.read()[0], d.read()[0]} == {m.PUBACK, m.PUBLISH}              # on the same connection
        stored(name, 1)


def test_a_hold_reaches_a_connected_device(nodes, stored, db, new):
    release(nodes[0], new)
    d = Raw(nodes[1].mqtt, new)
    assert nodes[0].publish((new, "cmd", "x")) == ["sent"] and d.read()[0] == m.PUBLISH
    hold(nodes[0], new)
    wait_for(lambda: nodes[0].publish((new, "cmd", "x")) == ["held"], 4, "hold")
    d.publish(f"d2c/{new}/telemetry", b"x")
    d.publish(f"d2c/{new}/cfg/state", b"x")
    assert stored(new, 1) == [(f"d2c/{new}/cfg/state", b"x")]
    d.s.sendall(b"\xc0\0")
    while d.read()[0] != m.PINGRESP:                                # it is still connected
        pass


def test_a_new_connection_keeps_what_was_decided(nodes, new):
    release(nodes[0], new)
    release(nodes[1], new)                                          # twice does no harm
    for node in nodes:
        d = Raw(node.mqtt, new)
        assert node.publish((new, "cmd", "x")) == ["sent"] and d.read()[0] == m.PUBLISH
    hold(nodes[0], new)
    hold(nodes[1], new)
    for node in nodes:
        d = Raw(node.mqtt, new)
        assert node.publish((new, "cmd", "x")) == ["held"]
        alive(d)


def test_released_isnt_let_in(nodes, new):
    """Shutting a device out is another thing, and stronger."""
    release(nodes[0], new)
    nodes[0].call("PUT", f"/blocked/{new}")
    assert Raw(nodes[0].mqtt, new).code == 0x87
