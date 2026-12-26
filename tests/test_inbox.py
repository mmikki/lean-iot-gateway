"""How services read what the devices sent, and how old messages go: docs/messages.md."""

import datetime as dt
import json
import os
import subprocess
import time

import psycopg
import pytest
from conftest import DB, Gateway, Raw, wait_for

# As in docs/messages.md
READ = """SELECT txid::text, id, client_id, payload FROM inbox WHERE (txid, id) > (%s::xid8, %s) ORDER BY txid, id LIMIT %s"""
MISSED = "SELECT (lost_txid, lost_id) > (%s::xid8, %s) FROM retention"
STORE = "INSERT INTO message (client_id, topic, payload, received_at) VALUES (%s, 'd2c/x/t', %s, now()) RETURNING txid::text, id"
TODAY = dt.datetime.now(dt.UTC).date()


class Service:
    def __init__(self, start):
        self.db = psycopg.connect(os.environ["NODE_DB"].replace("node1", "service1"), autocommit=True)
        self.position = start

    def read(self, limit=1000):
        rows = self.db.execute(READ, (*self.position, limit)).fetchall()
        if rows:
            self.position = rows[-1][:2]
        return [bytes(r[3]) for r in rows]

    def missed(self):
        return self.db.execute(MISSED, self.position).fetchone()[0]


@pytest.fixture
def service(nodes, db):
    s = Service(db.execute(STORE, ("start", b"")).fetchone())
    yield s
    s.db.close()


def days(db):
    return {r[0] for r in db.execute("SELECT inhrelid::regclass::text FROM pg_inherits WHERE inhparent = 'message'::regclass")}


def part(day):
    return f"message_{day:%Y%m%d}"


def old_day(db, ago, *payloads):
    """A day in the past, with messages, as if they had been stored then."""
    day = TODAY - dt.timedelta(days=ago)
    db.execute(f"CREATE TABLE {part(day)} PARTITION OF message FOR VALUES FROM ('{day} 00:00Z') TO ('{day + dt.timedelta(days=1)} 00:00Z')")
    for p in payloads:
        last = db.execute("INSERT INTO message (client_id, topic, payload, received_at, stored_at) VALUES ('old', 'd2c/old/t', %s, now(), %s) "
                          "RETURNING txid::text, id", (p, f"{day} 12:00Z")).fetchone()
    return part(day), last if payloads else None


def test_a_service_sees_each_message_soon_and_once(nodes, service, name):
    d = Raw(nodes[0].mqtt, name)
    slowest = 0
    for i in range(20):
        d.publish(f"d2c/{name}/x", b"%d" % i)
        start = time.monotonic()
        assert wait_for(service.read, 2, "message") == [b"%d" % i]
        slowest = max(slowest, time.monotonic() - start)
    assert slowest < 0.5
    assert service.read() == []


def test_nothing_appears_behind_a_reader(service, db):
    """The first of two is committed last. Whoever read by ID would pass over it."""
    with psycopg.connect(DB) as slow:
        first = slow.execute(STORE, ("x", b"first")).fetchone()
        second = db.execute(STORE, ("x", b"second")).fetchone()
        assert first[1] < second[1]
        assert service.read() == []                                 # it waits, rather than miss one
        slow.commit()
    assert service.read() == [b"first", b"second"]


def test_a_service_goes_on_where_it_was(service, db):
    for i in range(10):
        db.execute(STORE, ("x", b"%d" % i))
    got = service.read(4)
    again = Service(service.position)                               # restarted
    while more := again.read(4):
        got += more
    assert got == [b"%d" % i for i in range(10)]


def test_reading_doesnt_get_slower(service, db):
    """It starts in the index where it was, however many messages there are."""
    db.execute("INSERT INTO message (client_id, topic, payload, received_at) SELECT 'many', 'd2c/many/t', 'x', now() FROM generate_series(1, 200000)")
    db.execute("ANALYZE message")
    last = Service(db.execute(STORE, ("x", b"")).fetchone())
    db.execute(STORE, ("x", b"new"))
    # Of its view, but as the owner: the plan is the same, and EXPLAIN needs no more rights.
    plan = db.execute("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + READ, (*last.position, 1000)).fetchone()[0][0]["Plan"]
    assert plan["Actual Rows"] == 1 and "Seq Scan on message_" + f"{TODAY:%Y%m%d}" not in json.dumps(plan)
    assert plan["Shared Hit Blocks"] + plan["Shared Read Blocks"] < 100, plan


def test_a_part_for_each_day_ahead(nodes, db):
    assert {part(TODAY + dt.timedelta(days=i)) for i in range(8)} <= days(db)
    gone = part(TODAY + dt.timedelta(days=7))
    db.execute(f"DROP TABLE {gone}")
    db.execute("SELECT message_days()")
    assert gone in days(db)


def test_old_days_go_and_a_late_service_learns_it(nodes, db):
    kept, last_kept = old_day(db, 7, b"kept 1", b"kept 2")
    old, last_old = old_day(db, 8, b"old 1", b"old 2")
    before, at_the_end, after = Service(("0", 0)), Service(last_old), Service(last_kept)
    between = Service((last_old[0], last_old[1] - 1))
    with psycopg.connect(os.environ["NODE_DB"], autocommit=True) as node:                   # with a node's few rights
        assert node.execute("SELECT message_days()").fetchone() == (0,)
    assert old not in days(db) and kept in days(db)
    assert between.missed() and before.missed()
    assert not at_the_end.missed()                                  # it had read all of the old day
    after.position = db.execute(STORE, ("x", b"")).fetchone()
    assert not after.missed()
    db.execute(f"DROP TABLE {kept}")


def test_the_owner_decides_how_long(nodes, db):
    three, _ = old_day(db, 3, b"x")
    db.execute("UPDATE retention SET days = 2")
    try:
        db.execute("SELECT message_days()")
        assert three not in days(db) and part(TODAY) in days(db)
        with pytest.raises(psycopg.errors.CheckViolation):
            db.execute("UPDATE retention SET days = 0")
    finally:
        db.execute("UPDATE retention SET days = 7")


def test_a_long_reader_holds_up_nobody(nodes, db, name, stored):
    """A day that somebody still reads can't go. The rest goes on meanwhile, and the next try takes it."""
    old, _ = old_day(db, 9, b"x")
    d = Raw(nodes[0].mqtt, name)
    with psycopg.connect(DB) as reader:
        reader.execute(f"SELECT count(*) FROM {old}").fetchone()
        start = time.monotonic()
        assert db.execute("SELECT message_days()").fetchone() == (1,)
        assert time.monotonic() - start < 2
        d.publish(f"d2c/{name}/x", b"meanwhile")
        stored(name, 1)
    assert old in days(db)
    assert db.execute("SELECT message_days()").fetchone() == (0,)
    assert old not in days(db)


def test_a_node_does_it_by_itself(nodes, db):
    old, _ = old_day(db, 10, b"x")
    g = Gateway(18839, 18089)
    try:
        wait_for(lambda: old not in days(db), what="end of the old day")
    finally:
        g.stop()


def test_a_table_of_an_older_version_is_not_touched(nodes, db):
    db.execute("DROP DATABASE IF EXISTS older")
    db.execute("CREATE DATABASE older")
    older = DB.replace("dbname=postgres", "dbname=older")
    with psycopg.connect(older, autocommit=True) as c:
        c.execute("CREATE TABLE message (id int)")
        r = subprocess.run(["lean-iot-gateway", "create-tables"], env={**os.environ, "DB": older}, capture_output=True, text=True, timeout=10)
        assert r.returncode != 0 and "from an older version" in r.stderr, r.stderr
        assert c.execute("SELECT to_regclass('session')").fetchone() == (None,)
    db.execute("DROP DATABASE older")
