import queue
import threading
import time

import paho.mqtt.client as paho
import pytest
import mqtt as m
from conftest import Raw, wait_for


# The use case, with an ordinary client library

@pytest.mark.parametrize("version", [paho.MQTTv311, paho.MQTTv5])
def test_paho_both_ways(nodes, stored, name, version):
    got, up = queue.Queue(), threading.Event()
    c = paho.Client(paho.CallbackAPIVersion.VERSION2, name, protocol=version)
    c.on_connect = lambda c, *_: c.subscribe(f"c2d/{name}/#")
    c.on_subscribe = lambda *_: up.set()
    c.on_message = lambda c, u, msg: got.put((msg.topic, msg.payload))
    c.connect("127.0.0.1", nodes[0].mqtt)
    c.loop_start()
    assert up.wait(5)
    for i in range(100):
        c.publish(f"d2c/{name}/telemetry", str(i))
    assert [p for _, p in stored(name, 100)] == [str(i).encode() for i in range(100)]      # in order
    assert nodes[0].publish((name, "cmd", "local")) == ["sent"]
    assert nodes[1].publish((name, "cmd", "from the other node")) == ["sent"]
    assert got.get(timeout=5) == (f"c2d/{name}/cmd", b"local")
    assert got.get(timeout=5) == (f"c2d/{name}/cmd", b"from the other node")
    c.disconnect()
    c.loop_stop()


@pytest.mark.parametrize("version", [paho.MQTTv311, paho.MQTTv5])
def test_paho_takes_messages_without_subscribing(nodes, name, version):
    got, up = queue.Queue(), threading.Event()
    c = paho.Client(paho.CallbackAPIVersion.VERSION2, name, protocol=version)
    c.on_connect = lambda *_: up.set()
    c.on_message = lambda c, u, msg: got.put(msg.payload)
    c.connect("127.0.0.1", nodes[0].mqtt)
    c.loop_start()
    assert up.wait(5)
    nodes[0].publish((name, "cmd", "x"))
    assert got.get(timeout=5) == b"x"
    c.disconnect()
    c.loop_stop()


def test_a_batch_reaches_devices_on_both_nodes(nodes, name):
    a, b = Raw(nodes[0].mqtt, name + "a"), Raw(nodes[1].mqtt, name + "b")
    assert nodes[0].publish((name + "a", "t", "1"), (name + "none", "t", "2"), (name + "b", "t", "3")) == ["sent", "offline", "sent"]
    assert a.read()[2].endswith(b"1")
    assert b.read()[2].endswith(b"3")


def test_every_character_is_stored_as_it_was(nodes, stored, db, name):
    odd = name + "\\\t\n\r\\N\\.é"                 # what COPY gives a meaning
    db.execute("INSERT INTO released (client_id) VALUES (%s)", (odd,))
    d, payload = Raw(nodes[0].mqtt, odd), bytes(range(256))
    d.publish(f"d2c/{odd}/\\x\t\\.\r\n€", payload)
    d.publish(f"d2c/{odd}/", b"")
    assert stored(odd, 2) == [(f"d2c/{odd}/\\x\t\\.\r\n€", payload), (f"d2c/{odd}/", b"")]


# What makes it no broker

def test_devices_cannot_reach_each_other(nodes, stored, name):
    a, b = Raw(nodes[0].mqtt, name + "a"), Raw(nodes[0].mqtt, name + "b")
    b.s.sendall(m.packet(m.SUBSCRIBE, b"\0\1\0" + m.string(f"d2c/{name}a/#") + b"\0" + m.string(f"c2d/{name}b/#") + b"\0", 2))
    assert b.read() == (m.SUBACK, 0, b"\0\1\0\x87\0")
    a.publish(f"c2d/{name}b/cmd", b"spoof")          # not its own topic: dropped
    a.publish(f"d2c/{name}a/x", b"mine")
    assert stored(name + "a", 1) == [(f"d2c/{name}a/x", b"mine")]
    b.s.sendall(b"\xc0\0")
    assert b.read()[0] == m.PINGRESP                  # and nothing before it


def test_what_is_missing_is_announced(nodes, name):
    d = Raw(nodes[0].mqtt, connect=False)
    d.s.sendall(Raw.connect_packet(name, props=b"\x11\0\0\x0e\x10"))      # wants a session of an hour
    props = d.read()[2][3:]
    assert props.startswith(b"\x11\0\0\0\0\x24\0\x25\0")   # session expiry 0, maximum QoS 0, no retain


@pytest.mark.parametrize("extra, code", [({"qos": 1}, 0x9B), ({"qos": 2}, 0x9B), ({"retain": 1}, 0x9A)])
def test_what_is_missing_is_refused(nodes, name, extra, code):
    d = Raw(nodes[0].mqtt, name)
    d.publish(f"d2c/{name}/x", b"x", **extra)
    assert d.closed_with() == code
    d = Raw(nodes[0].mqtt, name, version=m.V311)            # can't be told; retain is ignored
    d.publish(f"d2c/{name}/x", b"x", **extra)
    if "qos" in extra:
        assert d.closed_with() is None


def test_offline_means_lost(nodes, name):
    assert nodes[0].publish((name, "cmd", "x")) == ["offline"]
    d = Raw(nodes[0].mqtt, name)
    d.s.sendall(b"\xc0\0")
    assert d.read()[0] == m.PINGRESP


# QoS 1 from the device

def test_qos1_is_acknowledged_once_stored(qos1, db, name):
    d = Raw(qos1.mqtt, name)
    d.publish(f"d2c/{name}/x", b"x", qos=1, packet_id=7)
    assert d.read() == (m.PUBACK, 0, b"\0\7")
    assert db.execute("SELECT count(*) FROM message WHERE client_id = %s", (name,)).fetchone() == (1,)
    d.publish("d2c/another/x", b"x", qos=1, packet_id=8)
    assert d.read() == (m.PUBACK, 0, b"\0\x08\x87")


# One device, one connection

@pytest.mark.parametrize("second", [0, 1])
def test_a_new_connection_takes_over(nodes, name, second):
    old = Raw(nodes[0].mqtt, name)
    new = Raw(nodes[second].mqtt, name)
    assert old.closed_with() == 0x8E
    for n in nodes:
        assert n.publish((name, "t", "x")) == ["sent"]
        assert new.read()[0] == m.PUBLISH


def test_racing_connections_leave_exactly_one(nodes, db, name):
    for _ in range(20):
        devices = []
        for i in range(10):
            d = Raw(nodes[i % 2].mqtt, connect=False)
            d.s.sendall(Raw.connect_packet(name))
            devices.append(d)
        ended = set()

        def one_left():
            for d in devices:
                try:
                    if d not in ended and d.read(0.01) is None:
                        ended.add(d)
                except TimeoutError:
                    pass
            assert len(ended) < 10, "none survived"
            return len(ended) == 9
        wait_for(one_left, what="single survivor")
        survivor = next(d for d in devices if d not in ended)
        for n in nodes:
            wait_for(lambda n=n: n.publish((name, "t", "x")) == ["sent"], 2, "way to the survivor")
            while survivor.read()[0] != m.PUBLISH:      # its CONNACK
                pass
        for d in devices:
            d.s.close()
        wait_for(lambda: not db.execute("SELECT 1 FROM session WHERE client_id = %s", (name,)).fetchone(), what="empty directory")


# Hostile and unlucky devices

def test_garbage_and_silence(nodes, name):
    port = nodes[0].mqtt
    for data in (b"GET / HTTP/1.1\r\n\r\n", b"\x10\xff\xff\xff\xff\xff", b"\x10\x05\0\4MQT", b"\xc0\0", b"\x30\x03\0\1x",
                 b"\x10\xff\xff\xff\x7f"):
        d = Raw(port, connect=False)
        d.s.sendall(data)
        d.s.shutdown(1)
        while d.read():
            pass
    d = Raw(port, name)
    d.s.sendall(Raw.connect_packet(name))
    assert d.closed_with() == 0x82
    for bad in ("", "a/b", "#", "x" * 129):
        assert Raw(port, bad).code == 0x85


def test_bytes_one_at_a_time_and_all_at_once(nodes, stored, name):
    topic = f"d2c/{name}/x"
    publish = m.packet(m.PUBLISH, m.string(topic) + b"\0hello")
    d = Raw(nodes[0].mqtt, connect=False)
    for byte in Raw.connect_packet(name) + publish:
        d.s.sendall(bytes([byte]))
    stored(name, 1)
    d = Raw(nodes[0].mqtt, connect=False)
    d.s.sendall(Raw.connect_packet(name) + publish * 3)      # without waiting for CONNACK
    assert stored(name, 4) == [(topic, b"hello")] * 4


def test_a_silent_device_is_let_go(nodes, name):
    d = Raw(nodes[0].mqtt, name, keepalive=1)
    start = time.monotonic()
    assert d.closed_with() == 0x8D
    assert 1.4 < time.monotonic() - start < 4
    wait_for(lambda: nodes[1].publish((name, "t", "x")) == ["offline"], what="offline")


def test_a_device_that_does_not_read_costs_little(nodes, name):
    d = Raw(nodes[0].mqtt, name)
    big = "x" * 100_000
    results = [nodes[0].publish((name, "t", big))[0] for _ in range(200)]
    assert results[0] == "sent" and results[-1] == "congested"
    d.s.close()


def test_a_small_device_gets_no_large_packet(nodes, name):
    d = Raw(nodes[0].mqtt, name, props=b"\x27\0\0\0\x64")
    assert nodes[0].publish((name, "t", "x" * 100), (name, "t", "ok")) == ["too_large", "sent"]
    assert d.read()[2].endswith(b"ok")


# What the standard asks for, and the tests above don't need

def test_a_version_we_do_not_speak(nodes, name):
    d = Raw(nodes[0].mqtt, connect=False)
    d.s.sendall(m.packet(m.CONNECT, m.string("MQTT") + b"\6\2\0\x3c\0" + m.string(name)))
    assert d.read() == (m.CONNACK, 0, b"\0\1") and d.read() is None


def test_311_is_refused_with_its_own_codes(nodes):
    d = Raw(nodes[0].mqtt, "a/b", version=m.V311)
    assert d.code == 2 and d.read() is None


@pytest.mark.parametrize("version, answer", [(m.V5, b"\0\1\0\0\0"), (m.V311, b"\0\1")])
def test_unsubscribing_is_a_formality_too(nodes, name, version, answer):
    d = Raw(nodes[0].mqtt, name, version=version)
    d.s.sendall(m.packet(m.UNSUBSCRIBE, b"\0\1" + (b"\0" if version == m.V5 else b"") + m.string("a") + m.string("b"), 2))
    assert d.read() == (m.UNSUBACK, 0, answer)


def test_311_learns_of_a_refused_subscription(nodes, name):
    d = Raw(nodes[0].mqtt, name, version=m.V311)
    d.s.sendall(m.packet(m.SUBSCRIBE, b"\0\1" + m.string("c2d/another/#") + b"\0" + m.string(f"c2d/{name}/#") + b"\1", 2))
    assert d.read() == (m.SUBACK, 0, b"\0\1\x80\0")


@pytest.mark.parametrize("what, reason", [
    (m.packet(5, b"\0\1"), 0x82),                   # PUBREC: we never start QoS 2
    (m.packet(0), 0x82), (m.packet(m.CONNACK, b"\0\0\0"), 0x82),
    (m.packet(m.SUBSCRIBE, b"\0\1\0", 2), 0x81),    # no filter
    (m.packet(m.PUBLISH, b"\0\x09a"), 0x81),
    (b"\x30\xff\xff\xff\xff\1", 0x81),              # a length of five bytes
    (b"\x30\xff\xff\xff\x7f", 0x95),                # 256 MB, refused before they come
])
def test_a_broken_packet_ends_the_connection_and_says_why(nodes, name, what, reason):
    d = Raw(nodes[0].mqtt, name)
    d.s.sendall(what)
    assert d.closed_with() == reason


def test_a_refused_topic_in_311_is_not_acknowledged(qos1, stored, name):
    d = Raw(qos1.mqtt, name, version=m.V311)
    d.publish("d2c/another/x", b"x", qos=1)
    assert d.closed_with() is None
