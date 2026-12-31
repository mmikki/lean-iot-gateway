"""Nodes and the database fail."""

import signal
import time

import mqtt as m
import pytest
from conftest import Gateway, Raw, wait_for


@pytest.fixture
def c(nodes):
    """A node for the test to stop. If the test fails before that, it ends here, or the next one couldn't have its ports."""
    g = Gateway(18833, 18083)
    yield g
    if g.p.poll() is None:
        g.stop(signal.SIGKILL)


def test_a_killed_node(c, nodes, name):
    d = Raw(c.mqtt, name)
    assert nodes[0].publish((name, "t", "x")) == ["sent"]
    assert d.read()[0] == m.PUBLISH         # before the kill: "sent" is only on its way, and dies with the node
    c.stop(signal.SIGKILL)
    assert nodes[0].publish((name, "t", "x")) == ["unknown"]    # not "offline": it can't know
    assert d.read() is None
    d = Raw(nodes[1].mqtt, name)                                 # comes back elsewhere, at once
    assert nodes[0].publish((name, "t", "x")) == ["sent"]
    assert d.read()[0] == m.PUBLISH


def test_a_stopped_node_loses_nothing_it_took(c, db, name):
    d = Raw(c.mqtt, name)
    for i in range(5000):
        d.publish(f"d2c/{name}/x", str(i).encode())
    wait_for(lambda: c.get("/stats").get("up_stored", 0) + c.get("/stats")["waiting"] >= 5000, what="arrival")
    c.stop()
    assert d.closed_with() == 0x8B
    assert db.execute("SELECT count(*) FROM message WHERE client_id = %s", (name,)).fetchone() == (5000,)
    assert not db.execute("SELECT 1 FROM session WHERE client_id = %s", (name,)).fetchone()


def test_a_stopping_node_waits_for_a_slow_database(c, db, name):
    d = Raw(c.mqtt, name)
    db.execute("BEGIN")
    db.execute("LOCK TABLE message IN ACCESS EXCLUSIVE MODE")
    for i in range(100):
        d.publish(f"d2c/{name}/x", str(i).encode())
    wait_for(lambda: c.get("/stats")["waiting"] >= 100, what="arrival")
    c.p.send_signal(signal.SIGTERM)
    assert d.closed_with() == 0x8B
    time.sleep(1)
    assert c.p.poll() is None
    db.execute("COMMIT")
    c.p.wait(10)
    assert db.execute("SELECT count(*) FROM message WHERE client_id = %s", (name,)).fetchone() == (100,)


def test_a_frozen_node_gives_its_devices_up(c, nodes, db, name):
    d = Raw(c.mqtt, name)
    c.p.send_signal(signal.SIGSTOP)

    def removed():
        # As if it had been silent for a minute: another node removes it soon. Its last heartbeat may still be on its way to the
        # database when it freezes, and undo this once. So not only at first.
        db.execute("UPDATE node SET seen_at = now() - interval '1 minute' WHERE url LIKE '%18083' AND seen_at > now() - interval '30 seconds'")
        return not db.execute("SELECT 1 FROM session WHERE client_id = %s", (name,)).fetchone()
    wait_for(removed, 30, "reaping")
    c.p.send_signal(signal.SIGCONT)
    assert d.closed_with() == 0x8B       # connected, but unreachable: so it must connect again
    d = Raw(c.mqtt, name)
    assert nodes[0].publish((name, "t", "x")) == ["sent"]
    assert d.read()[0] == m.PUBLISH
    c.stop()


def end_connections(db):
    """As a database does that is stopped, or hands over to another."""
    db.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE pid <> pg_backend_pid() AND datname IS NOT NULL")


def test_acknowledged_is_stored_when_the_database_ends_connections(qos1, db, name):
    """At the worst moment: a message is written, but not committed. It isn't hit each time, so this tries several times."""
    d = Raw(qos1.mqtt, name)
    for i in range(1, 17):
        with db.transaction():
            db.execute("LOCK TABLE message IN ACCESS EXCLUSIVE MODE")
            d.publish(f"d2c/{name}/x", str(i).encode(), 1, i)
            wait_for(lambda: db.execute("SELECT 1 FROM pg_locks WHERE NOT granted").fetchone(), what="node that wants to store it")
        end_connections(db)
        assert d.read(15) == (m.PUBACK, 0, i.to_bytes(2))
        assert db.execute("SELECT 1 FROM message WHERE client_id = %s AND payload = %s", (name, str(i).encode())).fetchone(), f"message {i}"


def test_the_database_away_for_a_while(nodes, db, stored, name):
    d = Raw(nodes[0].mqtt, name)
    db.execute("BEGIN")
    db.execute("LOCK TABLE message IN ACCESS EXCLUSIVE MODE")
    for i in range(1000):
        d.publish(f"d2c/{name}/x", str(i).encode())
    d.s.sendall(b"\xc0\0")
    assert d.read()[0] == m.PINGRESP                             # storing is stuck, the devices aren't
    assert nodes[0].publish((name, "t", "x")) == ["sent"]
    db.execute("COMMIT")
    end_connections(db)
    # Each at least once: what was committed when the node lost its connection, it stores again.
    wait_for(lambda: len({p for _, p in stored(name, 1000)}) == 1000, what="all of them")
    assert list(dict.fromkeys(p for _, p in stored(name, 1000))) == [str(i).encode() for i in range(1000)]
    time.sleep(1)
    Raw(nodes[1].mqtt, name + "2")                               # the pools recover


def test_many_devices_leave_at_once(nodes, db, name):
    """As when a mobile network fails, with very many others connected. What takes the database longer than 5 seconds is ended and tried
    again, for ever, and nobody gets in meanwhile."""
    others = name + "-other-"
    db.execute("INSERT INTO session (client_id, node_id, epoch) SELECT %s || i, (SELECT node_id FROM node LIMIT 1), gen_random_uuid() "
               "FROM generate_series(1, 100000) AS i", (others,))
    try:
        devices = [Raw(nodes[0].mqtt, f"{name}-{i}") for i in range(800)]
        for d in devices:
            d.s.close()
        time.sleep(0.5)
        assert Raw(nodes[0].mqtt, name).code == 0
        left = "SELECT count(*) FROM session WHERE client_id LIKE %s AND client_id NOT LIKE %s"
        wait_for(lambda: db.execute(left, (name + "-%", others + "%")).fetchone() == (0,), what="end of the 800")
    finally:
        db.execute("DELETE FROM session WHERE client_id LIKE %s", (others + "%",))
