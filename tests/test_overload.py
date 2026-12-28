"""More comes than the database takes: M8 in docs/compatibility.md. The gateway then stops reading, and refuses nothing."""

import threading
import time

import mqtt as m
import psycopg
import pytest
from conftest import DB, Gateway, Raw, wait_for

MB = 1 << 20


@pytest.fixture
def small(nodes):
    """A node that keeps only 1 MB for the database."""
    g = Gateway(18835, 18087, MAX_QOS="1", BUFFER_MB="1")
    yield g
    g.stop()


@pytest.fixture
def usual(nodes):
    g = Gateway(18836, 18088)
    yield g
    g.stop()


@pytest.fixture
def stuck():
    """The database takes no messages until it is told to go on."""
    with psycopg.connect(DB) as c:
        c.execute("LOCK TABLE message IN ACCESS EXCLUSIVE MODE")
        yield c


def sending(d, *messages):
    """In a thread, as it gets stuck when the gateway stops reading."""
    d.s.settimeout(60)
    t = threading.Thread(target=lambda: [d.publish(*x) for x in messages], daemon=True)
    t.start()
    return t


def count(db, name):
    return db.execute("SELECT count(*), count(DISTINCT payload) FROM message WHERE client_id = %s", (name,)).fetchone()


def test_nothing_is_refused_and_nothing_lost(small, stuck, db, name):
    devices = {n: Raw(small.mqtt, n) for n in (name, name + "a", name + "b")}
    body = b"x" * 1000
    threads = [sending(d, *((f"d2c/{n}/x", str(i).encode() + body, 1, i) for i in range(1, 1501))) for n, d in devices.items()]
    wait_for(lambda: small.get("/stats").get("up_waited", 0) >= 3, what="full buffer")
    stats = small.get("/stats")
    assert stats["waiting_bytes"] <= MB and 0 < stats["waiting"] * 1000 <= MB       # those being stored count too
    assert small.publish(*((n, "cmd", "x") for n in devices)) == ["sent"] * 3
    for d in devices.values():
        assert d.read()[0] == m.PUBLISH                 # the way down is open, and nothing was acknowledged or refused
    stuck.rollback()
    for n, d in devices.items():
        for i in range(1, 1501):
            assert d.read() == (m.PUBACK, 0, i.to_bytes(2))
        assert count(db, n) == (1500, 1500)
    assert not any(t.is_alive() for t in threads)
    wait_for(lambda: small.get("/stats")["waiting_bytes"] == 0, what="empty buffer")


def test_large_messages_do_not_fill_the_memory(small, stuck, db, name):
    names = (name, name + "a", name + "b")
    devices = [Raw(small.mqtt, n) for n in names]
    before = small.get("/stats")["rss"]
    for n, d in zip(names, devices, strict=True):
        sending(d, *((f"d2c/{n}/x", str(i).encode() + b"x" * 100_000) for i in range(300)))         # 90 MB
    wait_for(lambda: small.get("/stats").get("up_waited", 0) >= 3, what="full buffer")
    time.sleep(1)
    assert small.get("/stats")["rss"] - before < 10 * MB
    stuck.rollback()
    for n in names:
        wait_for(lambda n=n: count(db, n) == (300, 300), 30, "all messages")


def test_small_messages_cost_what_we_count(usual, stuck, name):
    """A short message must not keep the whole block that it was read into."""
    d = [Raw(usual.mqtt, f"{name}-{i}") for i in range(100)]
    before = usual.get("/stats")["rss"]
    for n in range(1, 101):
        for i, x in enumerate(d):
            x.publish(f"d2c/{name}-{i}/cfg/x", b"x")
        wait_for(lambda n=n: usual.get("/stats")["waiting"] == 100 * n, what="arrival")     # so that each is read alone
    stats = usual.get("/stats")
    stuck.rollback()
    assert stats["rss"] - before < 1.5 * stats["waiting_bytes"] + 5 * MB, stats


def test_the_wait_is_not_the_devices_silence(small, stuck, db, name):
    """While the gateway doesn't read, it can't hear the device. So it must not blame it."""
    d = Raw(small.mqtt, name, keepalive=1)
    sending(d, *((f"d2c/{name}/x", str(i).encode() + b"x" * 100_000) for i in range(100)))
    wait_for(lambda: small.get("/stats").get("up_waited", 0) >= 1, what="full buffer")
    time.sleep(3)
    stuck.rollback()
    wait_for(lambda: count(db, name) == (100, 100), what="all messages")
    d.s.sendall(b"\xc0\0")
    assert d.read()[0] == m.PINGRESP


def test_a_waiting_connection_can_be_replaced(small, stuck, db, name):
    old = Raw(small.mqtt, name)
    sending(old, *((f"d2c/{name}/x", b"x" * 100_000) for _ in range(20)))
    wait_for(lambda: small.get("/stats").get("up_waited", 0) >= 1, what="full buffer")
    time.sleep(0.5)                                     # until all of it is on its way
    new = Raw(small.mqtt, name)
    assert new.code == 0 and old.closed_with() == 0x8E
    stuck.rollback()
    new.publish(f"d2c/{name}/x", b"new", 1, 7)
    assert new.read() == (m.PUBACK, 0, b"\0\7")


@pytest.mark.parametrize("kind", [m.PUBLISH, m.PINGREQ])
def test_a_device_within_its_limits_never_waits(usual, name, kind):
    """A pause after each packet, even the shortest there is, 1 ms, would make this 5 s."""
    d = Raw(usual.mqtt, name)
    packet = m.packet(m.PUBLISH, m.string(f"d2c/{name}/x") + b"\0x") if kind == m.PUBLISH else m.packet(m.PINGREQ, b"")
    start = time.monotonic()
    d.s.sendall(packet * 5000 + m.packet(m.PINGREQ, b""))
    for _ in range(5001 if kind == m.PINGREQ else 1):
        assert d.read(30)[0] == m.PINGRESP
    assert time.monotonic() - start < 2.5
