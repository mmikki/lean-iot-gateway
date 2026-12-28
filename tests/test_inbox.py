"""How services read what the devices sent, and how old messages go: docs/messages.md."""

import base64
import datetime as dt
import os
import subprocess
import time
import urllib.error

import psycopg
import pytest
from conftest import DB, Gateway, Raw, wait_for

STORE = "INSERT INTO message (client_id, topic, payload, received_at) VALUES (%s, 'd2c/x/t', %s, now()) RETURNING txid || '-' || id"
TODAY = dt.datetime.now(dt.UTC).date()


class Service:
    """As docs/messages.md says."""

    def __init__(self, node, start, token="read"):
        self.node, self.position, self.token = node, start, token

    def ask(self, limit=1000):
        return self.node.call("GET", f"/inbox?after={self.position}&limit={limit}", token=self.token)

    def read(self, limit=1000):
        got = self.ask(limit)
        self.position = got["next"]
        return [base64.b64decode(x["payload_b64"]) for x in got["messages"]]

    def missed(self):
        return self.ask()["missed"]


@pytest.fixture
def service(nodes, db):
    return Service(nodes[1], db.execute(STORE, ("start", b"")).fetchone()[0])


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
                          "RETURNING txid || '-' || id", (p, f"{day} 12:00Z")).fetchone()[0]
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
        first = slow.execute(STORE, ("x", b"first")).fetchone()[0]
        second = db.execute(STORE, ("x", b"second")).fetchone()[0]
        assert int(first.split("-")[1]) < int(second.split("-")[1])
        assert service.read() == []                                 # it waits, rather than miss one
        slow.commit()
    assert service.read() == [b"first", b"second"]


def test_a_service_goes_on_where_it_was(service, db):
    for i in range(10):
        db.execute(STORE, ("x", b"%d" % i))
    got = service.read(4)
    again = Service(service.node, service.position)                 # restarted
    while more := again.read(4):
        got += more
    assert got == [b"%d" % i for i in range(10)]


def test_an_answer_says_whether_there_is_more(service, db):
    for i in range(5):
        db.execute(STORE, ("x", b"%d" % i))
    db.execute(STORE, ("x", b"x" * 5_000_000))                      # larger than an answer may be, and still there
    db.execute(STORE, ("x", b"last"))
    more = []
    while True:
        got = service.ask(4)
        more.append((len(got["messages"]), got["more"]))
        service.position = got["next"]
        if not got["more"]:
            break
    assert more == [(4, True), (1, True), (1, True), (1, False)]
    assert service.ask() == {"messages": [], "next": service.position, "more": False, "missed": False}


def test_from_the_beginning_or_the_end(nodes, service, db):
    first = nodes[0].call("GET", "/inbox?limit=1", token="read")
    assert len(first["messages"]) == 1 and first["more"] and not first["missed"]
    last = db.execute(STORE, ("x", b"x")).fetchone()[0]
    end = nodes[0].call("GET", "/inbox?after=end", token="read")
    assert end == {"messages": [], "next": last, "more": False, "missed": False}


@pytest.mark.parametrize("after", ["x", "1", "1-", "-1", "1-x", "1-2-3", "-1-1", "99999999999999999999-1"])
def test_a_wrong_place(nodes, after):
    with pytest.raises(urllib.error.HTTPError) as e:
        nodes[0].call("GET", f"/inbox?after={after}", token="read")
    assert e.value.code == 400


def test_a_place_from_another_database(nodes):
    """After a restore the numbers may begin again. A service would wait for years, and not know why."""
    with pytest.raises(urllib.error.HTTPError) as e:
        nodes[0].call("GET", "/inbox?after=999999999999-1", token="read")
    assert e.value.code == 409


def test_one_that_reads_little_gets_past_the_rest(service, db):
    """What it may not see doesn't stop it, nor make it look at the same messages again and again."""
    monitoring = Service(service.node, service.position, "observe")
    db.execute("INSERT INTO message (client_id, topic, payload, received_at) SELECT 'x', 'd2c/x/t', '', now() FROM generate_series(1, 25000)")
    db.execute(STORE.replace("d2c/x/t", "d2c/x/health"), ("x", b"well"))
    got = [monitoring.ask()]
    while got[-1]["more"]:
        monitoring.position = got[-1]["next"]
        got.append(monitoring.ask())
    assert [len(x["messages"]) for x in got] == [0, 0, 1] and got[-1]["messages"][0]["topic"] == "d2c/x/health"


@pytest.mark.parametrize("behind", [False, True], ids=["at the end", "far behind"])
def test_reading_doesnt_get_slower(service, db, behind):
    """It starts in the index where it was, and stops when it has enough, however many messages there are. Those of one transaction make
    the database believe that hardly anything follows. Then it is tempted to read all of it and sort it, for each call."""
    db.execute("INSERT INTO message (client_id, topic, payload, received_at) SELECT 'many', 'd2c/many/t', 'x', now() FROM generate_series(1, 200000)")
    db.execute("ANALYZE message")
    if behind:
        service.read(10)                                            # its place is within that transaction
    else:
        service.position = db.execute(STORE, ("x", b"")).fetchone()[0]
        db.execute(STORE, ("x", b"new"))
    reads = 10 if behind else 1
    assert len(service.ask(10)["messages"]) == reads

    def blocks():
        return db.execute("SELECT sum(heap_blks_hit + heap_blks_read) FROM pg_statio_user_tables WHERE relname LIKE 'message%'").fetchone()[0]
    db.execute("SELECT pg_stat_force_next_flush()")                 # or it counts the many only after `before`
    time.sleep(1.5)
    before = blocks()
    for _ in range(10):                                             # more than five: from then on it keeps a plan
        assert len(service.ask(10)["messages"]) == reads
    time.sleep(1.5)
    assert blocks() - before < 1000                                 # all of them would be 200,000 for each call


def test_a_part_for_each_day_ahead(nodes, db):
    assert {part(TODAY + dt.timedelta(days=i)) for i in range(8)} <= days(db)
    gone = part(TODAY + dt.timedelta(days=7))
    db.execute(f"DROP TABLE {gone}")
    db.execute("SELECT message_days()")
    assert gone in days(db)


def test_old_days_go_and_a_late_service_learns_it(nodes, db):
    kept, last_kept = old_day(db, 7, b"kept 1", b"kept 2")
    old, last_old = old_day(db, 8, b"old 1", b"old 2")
    before, at_the_end, after = Service(nodes[0], "0-1"), Service(nodes[0], last_old), Service(nodes[0], last_kept)
    txid, ident = last_old.split("-")
    between = Service(nodes[0], f"{txid}-{int(ident) - 1}")
    with psycopg.connect(os.environ["NODE_DB"], autocommit=True) as node:                   # with a node's few rights
        assert node.execute("SELECT message_days()").fetchone() == (0,)
    assert old not in days(db) and kept in days(db)
    assert between.missed() and before.missed()
    assert not at_the_end.missed()                                  # it had read all of the old day
    after.position = db.execute(STORE, ("x", b"")).fetchone()[0]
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
