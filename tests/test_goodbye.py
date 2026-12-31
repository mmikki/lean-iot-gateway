"""What a device sent before it closed counts, also when it didn't wait for our answers (compatibility.md, M13)."""

import fcntl
import socket
import ssl
import struct
import termios
import time

import mqtt as m
import pytest
from conftest import Raw, wait_for
from test_slow_devices import slow, subscribe
from wills import GOODBYE, connect, is_gone, messages

SENT = [("x", str(i).encode()) for i in range(12)]
OFFLINE = ("status", b"offline")


def dial(home, node, name):
    context = ssl.create_default_context(cafile=f"{home}/ca.pem")
    context.check_hostname = False
    context.load_cert_chain(f"{home}/{name}.pem", f"{home}/{name}.key")
    return context.wrap_socket(socket.create_connection(("127.0.0.1", node.mqtt), 5))


def unsent(s):
    """Bytes that the other side hasn't confirmed."""
    return struct.unpack("i", fcntl.ioctl(s.fileno(), termios.TIOCOUTQ, bytes(4)))[0]


def burst(d, name, last=GOODBYE, sent=SENT):
    """More than it may send in a second. It closes while it is slowed down, with answers on their way to it."""
    for i, (topic, payload) in enumerate(sent):
        d.publish(f"d2c/{name}/{topic}", payload, 1, i + 1)
    d.s.sendall(last)
    wait_for(lambda: not unsent(d.s), what="arrival")       # closing throws away what this computer hasn't sent yet
    d.s.close()


@pytest.mark.parametrize("version", [m.V311, m.V5])
@pytest.mark.parametrize("last, wills", [(GOODBYE, []), (b"", [OFFLINE])], ids=["goodbye", "lost"])
def test_what_arrived_counts(qos1, device, db, version, last, wills):
    """Every message is stored. A will comes only without a goodbye, and then after them."""
    name = device({"slow_messages": 5})
    burst(connect(qos1, name, version=version), name, last)
    is_gone(db, name)
    assert messages(db, name) == SENT + wills


def tls(home, node, name):
    return Raw(node.mqtt, name, dial=lambda: dial(home, node, name), will=m.will(f"d2c/{name}/status"))


def test_over_tls(home, start, device, db):
    node = start(9, MAX_QOS="1")
    name = device({"slow_messages": 5}, "PORT-1")
    burst(tls(home, node, name), name)
    is_gone(db, name)
    assert messages(db, name) == SENT


def test_with_many_answers_left(qos1, device, db):
    """What we would answer isn't kept for a device that is gone, or it would have to wait for that too."""
    name = device({"slow_messages": 1000})
    sent = [("x", b"%d" % i) for i in range(5000)]
    burst(connect(qos1, name), name, sent=sent)
    is_gone(db, name, 15)
    assert messages(db, name) == sent


def test_one_that_took_no_answers(qos1, db, name):
    """We don't read on until it takes them. Once it has closed, we do."""
    d = slow(qos1, name, will=m.will(f"d2c/{name}/status"))
    for _ in range(300):
        d.s.sendall(subscribe(1, 40_000))
        time.sleep(0.02)
        if qos1.get("/stats")["down_waiting_bytes"]:
            time.sleep(0.5)                                 # does it stay?
            if qos1.get("/stats")["down_waiting_bytes"]:
                break
    else:
        raise AssertionError("it never had to wait")
    burst(d, name, sent=SENT[:1])
    is_gone(db, name)
    assert messages(db, name) == SENT[:1]
    wait_for(lambda: qos1.get("/stats")["down_waiting_bytes"] == 0, what="end of what waited")


def test_not_for_ever(qos1, device, db):
    """Whoever sends much and closes would keep its connection here for as long as it is slowed down."""
    name = device({"slow_messages": 0.2})
    began = time.monotonic()
    burst(connect(qos1, name), name)                    # a minute's worth
    is_gone(db, name, 45)
    assert 25 < time.monotonic() - began < 40
    got = messages(db, name)
    assert got[-1] == OFFLINE and 3 < len(got) < 12 and got[:-1] == SENT[:len(got) - 1]


def test_a_newer_connection_ends_it(qos1, device, db):
    """The device is back, and sends again what wasn't acknowledged. The old connection adds nothing after that, and goes at once."""
    name = device({"slow_messages": 0.2})                                   # each pause takes five seconds
    burst(connect(qos1, name), name)
    wait_for(lambda: len(messages(db, name)) == 2, 20, "second message")    # its answer is the first that can't be written
    time.sleep(0.5)
    sockets = qos1.get("/stats")["sockets"]
    newer = connect(qos1, name, payload=b"second")
    wait_for(lambda: qos1.get("/stats")["sockets"] == sockets, 2, "end of the old connection")
    time.sleep(5)
    assert messages(db, name) == SENT[:2]
    newer.s.close()
    is_gone(db, name, 45)
    assert messages(db, name) == [*SENT[:2], ("status", b"second")]
