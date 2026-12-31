"""The will when a gateway node ends, with a device or without it."""

import signal
import time

import mqtt as m
import psycopg
import pytest
from conftest import DB, Gateway, Raw, wait_for
from wills import GOODBYE, connect, is_gone, messages


@pytest.fixture
def c(nodes):
    """A node for the test to stop."""
    g = Gateway(18835, 18085)
    yield g
    if g.p.poll() is None:
        g.stop(signal.SIGKILL)


def silent(db):
    """As if the killed node had been silent for longer than the others wait. A moment later: its last heartbeat may still be on its
    way to the database, and would undo this."""
    time.sleep(0.5)
    db.execute("UPDATE node SET seen_at = now() - interval '35 seconds' WHERE url LIKE '%18085'")


def test_a_killed_node(c, nodes, db, name):
    """Another node says it, once. Not of a device that is back, nor of one that has had a will before, but none any more."""
    db.execute("INSERT INTO released VALUES (%s)", (name + "c",))
    earlier = connect(c, name + "c")
    without = Raw(c.mqtt, name + "c")
    assert earlier.closed_with() == 0x8E
    gone, back, held = connect(c, name), connect(c, name + "a"), connect(c, name + "b")
    db.execute("DELETE FROM released WHERE client_id = %s", (name + "b",))
    c.stop(signal.SIGKILL)
    assert gone.read() is None and back.read() is None and held.read() is None and without.read() is None
    again = connect(nodes[0], name + "a")
    again.publish(f"d2c/{name}a/x", b"here")
    before = sum(n.get("/stats").get("wills_stored", 0) for n in nodes)
    silent(db)
    is_gone(db, name, 25)                               # a node that has just started gives nobody up for 10 s
    is_gone(db, name + "b")
    is_gone(db, name + "c")
    time.sleep(2.5)                                     # both nodes have looked again
    assert messages(db, name) == [("status", b"offline")] and messages(db, name + "a") == [("x", b"here")]
    assert not messages(db, name + "b") and not messages(db, name + "c")
    again.s.sendall(GOODBYE)
    assert sum(n.get("/stats").get("wills_stored", 0) for n in nodes) == before + 1


def test_a_device_is_back_while_its_node_is_given_up(c, nodes, db, name):
    d = connect(c, name)
    c.stop(signal.SIGKILL)
    assert d.read() is None
    with psycopg.connect(DB) as other:                  # as registering does
        other.execute("UPDATE session SET epoch = gen_random_uuid(), node_id = (SELECT node_id FROM node WHERE url LIKE '%%18080') "
                      "WHERE client_id = %s", (name,))
        silent(db)
        wait_for(lambda: db.execute("SELECT 1 FROM pg_locks WHERE NOT granted").fetchone(), 25, "node that wants to store it")
    wait_for(lambda: not db.execute("SELECT 1 FROM node WHERE url LIKE '%18085'").fetchone(), 25, "end of the node")
    assert not messages(db, name) and db.execute("DELETE FROM session WHERE client_id = %s RETURNING 1", (name,)).fetchone()


def test_a_node_is_given_up_while_it_registers_a_device(c, db, name):
    """The node sends the device away before it has a row. Then none may stay behind, or it would seem to be there for ever."""
    with db.transaction(), psycopg.connect(DB, autocommit=True) as other:
        db.execute("LOCK TABLE device_kind IN ACCESS EXCLUSIVE MODE")
        d = Raw(c.mqtt, connect=False)
        d.s.sendall(Raw.connect_packet(name, will=m.will(f"d2c/{name}/status")))
        wait_for(lambda: db.execute("SELECT 1 FROM pg_locks WHERE NOT granted").fetchone(), what="node that registers it")
        other.execute("DELETE FROM node WHERE url LIKE '%18085'")
        assert d.read(20) is None                       # it wasn't told that it is connected
        time.sleep(1.5)                                 # the node waits a second for what the device may still say
    wait_for(lambda: Raw(c.mqtt, name + "a").code == 0, what="another device")
    time.sleep(1)
    is_gone(db, name)
    assert not messages(db, name)


def test_a_killed_node_while_the_database_takes_no_message(c, nodes, db, name):
    """The others wait with the will, not with their heartbeats, and not for ever: a dead node's devices would seem to be there."""
    d = connect(c, name)
    c.stop(signal.SIGKILL)
    assert d.read() is None
    alive = "SELECT count(*) FROM node WHERE url NOT LIKE '%%18085' AND seen_at > clock_timestamp() - interval '4 seconds'"
    others = len(nodes)
    wait_for(lambda: db.execute(alive).fetchone()[0] == others, what="nodes")    # the test before may have held up their heartbeats
    silent(db)
    with db.transaction():
        db.execute("LOCK TABLE message IN ACCESS EXCLUSIVE MODE")
        for _ in range(16):
            time.sleep(0.5)
            assert db.execute(alive).fetchone()[0] == others
        assert db.execute("SELECT 1 FROM session WHERE client_id = %s", (name,)).fetchone()
    is_gone(db, name, 25)
    assert messages(db, name) == [("status", b"offline")]
    d = connect(nodes[0], name)
    db.execute("INSERT INTO node VALUES (gen_random_uuid(), 'http://127.0.0.1:18085', now() - interval '65 seconds')")
    db.execute("UPDATE session SET node_id = (SELECT node_id FROM node WHERE url LIKE '%%18085') WHERE client_id = %s", (name,))
    with db.transaction():
        db.execute("LOCK TABLE message IN ACCESS EXCLUSIVE MODE")
        wait_for(lambda: not db.execute("SELECT 1 FROM session WHERE client_id = %s", (name,)).fetchone(), 20, "end without a will")


def test_a_stopped_node(c, db, name):
    """It sends its devices away itself, and they come back. But it still says it of one that was lost before."""
    lost, sent_away = connect(c, name), connect(c, name + "a")
    with db.transaction():
        db.execute("LOCK TABLE message IN ACCESS EXCLUSIVE MODE")
        lost.publish(f"d2c/{name}/x", b"last")
        lost.s.close()
        wait_for(lambda: c.get("/stats")["wills_waiting"] == 1, what="will")
        c.p.send_signal(signal.SIGTERM)
        assert sent_away.closed_with() == 0x8B
        sent_away.s.close()
        time.sleep(1)
        assert c.p.poll() is None
    c.p.wait(10)
    assert messages(db, name) == [("x", b"last"), ("status", b"offline")] and not messages(db, name + "a")
