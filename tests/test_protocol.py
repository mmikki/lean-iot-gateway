"""The conversation between a real MQTT library and the gateway, seen by a third party: tiny-test-harness's proxy stands
between them, decodes every packet with its own decoder, and can lose or hold single ones.

    paho --> MqttProxy --> gateway

It matters that the judge isn't ours. The other tests build and read packets with tests/mqtt.py, so a mistake
in how we understood the standard could be on both sides, and stay hidden."""

import socket
import threading

import paho.mqtt.client as paho
import pytest
import mqtt as m
from conftest import Raw, wait_for
from tiny_test_harness.mqtt_proxy import MqttProxy


@pytest.fixture
def wire(journal, qos1):
    with MqttProxy(journal, "127.0.0.1", qos1.mqtt) as proxy:
        yield proxy


@pytest.fixture(params=[paho.MQTTv311, paho.MQTTv5], ids=["3.1.1", "5"])
def client(request, wire, name):
    c = paho.Client(paho.CallbackAPIVersion.VERSION2, name, protocol=request.param)
    c.got, c.up = [], threading.Event()
    c.on_message = lambda _c, _u, x: c.got.append(x.payload)
    c.on_connect = lambda *_: c.up.set()
    c.reconnect_delay_set(1, 1)
    c.connect("127.0.0.1", wire.port, keepalive=2)
    c.loop_start()
    assert c.up.wait(5)
    yield c
    c.disconnect()
    c.loop_stop()


def faultless(wire):
    wrong = [(p.type, p.violations) for p in wire.packets(sender="server") if p.violations]
    assert not wrong, wrong


def test_a_whole_conversation_by_the_standard(wire, client, qos1, name):
    client.subscribe([(f"c2d/{name}/#", 1), ("c2d/another/#", 0)])
    wire.wait_for_packet("SUBACK", sender="server")
    client.publish(f"d2c/{name}/x", b"zero", qos=0)
    client.publish(f"d2c/{name}/x", b"one", qos=1).wait_for_publish(5)
    assert qos1.publish((name, "cmd", "hello"), (name, "cmd", ""), (name, "cmd", "x" * 20_000)) == ["sent"] * 3
    wait_for(lambda: len(client.got) == 3, what="messages")
    client.unsubscribe(f"c2d/{name}/#")
    wire.wait_for_packet("UNSUBACK", sender="server")
    wire.wait_for_packet("PINGRESP", sender="server")
    assert {p.type for p in wire.packets(sender="server")} == {"CONNACK", "SUBACK", "PUBACK", "PUBLISH", "UNSUBACK", "PINGRESP"}
    faultless(wire)


def test_goodbyes_and_refusals_by_the_standard(wire, name):
    for provoke in (lambda d: d.publish("x", b"", qos=2), lambda d: d.publish("x", b"", retain=1), lambda d: d.s.sendall(b"\0\0"),
                    lambda d: d.publish("d2c/another/x", b"", qos=1), lambda d: Raw(wire.port, name)):
        d = Raw(wire.port, name)
        provoke(d)
        assert d.read()[0] in (m.DISCONNECT, m.PUBACK)
    for version in (m.V311, m.V5):
        assert Raw(wire.port, "a/b", version=version).code
    faultless(wire)


def test_a_lost_acknowledgement_means_the_message_twice(wire, client, stored, name):
    """QoS 1 says "at least once". Whoever reads the table must expect the same message again."""
    lost = wire.intercept("PUBACK", sender="server")
    sent = client.publish(f"d2c/{name}/x", b"once", qos=1)
    lost.wait().drop()
    assert not sent.is_published()
    wire.drop_connections()
    sent.wait_for_publish(10)
    again = wire.packets("PUBLISH", sender="client")
    assert [p["dup"] for p in again] == [False, True]
    assert stored(name, 2) == [(f"d2c/{name}/x", b"once")] * 2


def test_a_line_that_goes_dead_is_noticed_and_replaced(wire, client, qos1, name):
    """Nothing says goodbye when a mobile network loses a device. Its keepalive is 2 seconds."""
    client.up.clear()
    before = qos1.get("/stats").get("timed_out", 0)
    dead = wire.stall("client", after=0)
    wait_for(lambda: qos1.get("/stats").get("timed_out", 0) > before, what="timeout in the gateway")
    dead.cancel()
    assert client.up.wait(10)
    wait_for(lambda: qos1.publish((name, "cmd", "back")) == ["sent"], what="way to the device")
    wait_for(lambda: client.got == [b"back"], what="message")


def test_the_judge_can_see_a_fault(journal, name):
    """A check that never fails proves nothing. Here a server breaks the standard, and it must be found."""
    with socket.create_server(("127.0.0.1", 0)) as server, MqttProxy(journal, "127.0.0.1", server.getsockname()[1]) as wire:
        d = Raw(wire.port, connect=False)
        d.s.sendall(Raw.connect_packet(name))
        s, _ = server.accept()
        s.sendall(m.packet(m.CONNACK, b"\0\0\0") + m.write_publish("a/#", b"", m.V5))
        wire.wait_for_packet("PUBLISH", sender="server")
        with pytest.raises(AssertionError, match="wildcard"):
            faultless(wire)
        s.close()
