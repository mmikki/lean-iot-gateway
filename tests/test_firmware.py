"""Questions for new software, and the service that answers them: docs/firmware.md."""

import json
import os
import time

import mqtt as m
import psycopg
import pytest
from conftest import DB, Raw, wait_for
from crazy import causes, count, is_released

# As in docs/firmware.md
TAKE = """DELETE FROM firmware_question WHERE client_id IN (
    SELECT client_id FROM firmware_question ORDER BY asked_at LIMIT 1000 FOR UPDATE SKIP LOCKED)
RETURNING client_id, question, asked_at"""
LOOK = "SELECT client_id, question FROM firmware_question ORDER BY client_id"
FILE = os.urandom(2_000)


class Service:
    def __init__(self, node):
        self.node = node
        self.db = psycopg.connect(os.environ["NODE_DB"].replace("node1", "firmware1"), autocommit=True)

    def take(self):
        return [(client, bytes(question)) for client, question, _ in self.db.execute(TAKE).fetchall()]

    def waiting(self):
        """Without taking them: from where each device wants the next piece."""
        return {client: json.loads(question)["at"] for client, question in self.db.execute(LOOK).fetchall()}

    def answer(self, taken):
        def piece(client, question):
            q = json.loads(question)
            return client, f"fw/{q['version']}/{q['place']}/{q['at']}", FILE[q["at"]:q["at"] + q["len"]].hex()
        return self.node.publish(*(piece(*t) for t in taken))


@pytest.fixture
def service(nodes, db):
    db.execute("DELETE FROM firmware_question")
    s = Service(nodes[0])
    yield s
    s.db.close()


@pytest.fixture
def stuck(service):
    """Somebody holds the questions' table, and for long."""
    with psycopg.connect(DB) as c:
        c.execute("LOCK TABLE firmware_question IN ACCESS EXCLUSIVE MODE")
        yield c


def ask(d, name, at, qos=0, packet_id=1):
    d.publish(f"d2c/{name}/fw/get", json.dumps({"version": "1.3.0", "place": "B", "at": at, "len": 512}).encode(), qos, packet_id)


@pytest.mark.parametrize("node", [0, 1])
def test_a_file_piece_by_piece(nodes, service, db, name, node):
    """The service's node isn't always the device's. And the device may be held: the update may be its repair."""
    nodes[0].call("DELETE", f"/released/{name}")
    d, got = Raw(nodes[node].mqtt, name), ""
    while len(got) % 1024 == 0:                                     # a short piece is the last
        ask(d, name, len(got) // 2)
        assert service.answer(wait_for(service.take, what="question")) == ["sent"]
        kind, _, body = d.read()
        topic = f"c2d/{name}/fw/1.3.0/B/{len(got) // 2}".encode()
        assert kind == m.PUBLISH and body[2:].startswith(topic + b"\0")
        got += body[2 + len(topic) + 1:].decode()
    assert got == FILE.hex()
    assert count(db, name) == 0 and service.take() == []


def test_only_the_newest_question_counts(nodes, qos1, service, name):
    """However long the service is away: a row for each device, and no more."""
    devices = {name: Raw(qos1.mqtt, name), name + "a": Raw(qos1.mqtt, name + "a")}
    for at in range(100):
        for n, d in devices.items():
            ask(d, n, at, 1, at + 1)
    for d in devices.values():
        assert [d.read()[2] for _ in range(100)] == [i.to_bytes(2) for i in range(1, 101)]
    again = Raw(nodes[0].mqtt, name)                                # on another node: still the same device
    ask(again, name, 100)
    wait_for(lambda: service.waiting() == {name: 100, name + "a": 99}, what="newest questions")
    assert len(service.take()) == 2 and service.waiting() == {}


def test_two_services_answer_nothing_twice(nodes, service, name):
    other = Service(nodes[1])
    for n in (name, name + "a", name + "b"):
        ask(Raw(nodes[0].mqtt, n), n, 0)
    wait_for(lambda: len(service.waiting()) == 3, what="questions")
    with service.db.transaction():
        assert len(service.take()) == 3
        assert other.take() == []                                   # and it doesn't wait for the first
    assert other.take() == []


def test_a_slow_service_holds_up_no_messages(qos1, service, stuck, db, name):
    d = Raw(qos1.mqtt, name)
    ask(d, name, 0, 1, 7)
    d.publish(f"d2c/{name}/x", b"x", 1, 8)
    assert [d.read()[2], d.read()[2]] == [b"\0\x07", b"\0\x08"] and count(db, name) == 1       # in their order
    time.sleep(6)                                                   # longer than the gateway waits for the database at once
    ask(d, name, 512)
    d.publish(f"d2c/{name}/x", b"x", 1, 9)
    assert d.read() == (m.PUBACK, 0, b"\0\x09") and count(db, name) == 2
    stuck.rollback()
    wait_for(lambda: service.waiting() == {name: 512}, what="newest question")


def test_what_is_too_large_is_no_question(qos1, service, name):
    d = Raw(qos1.mqtt, name)
    d.publish(f"d2c/{name}/fw/get", b"x" * 1025, 1, 1)
    assert d.read() == (m.PUBACK, 0, b"\0\1")                       # nothing that the client would send again
    d.publish(f"d2c/{name}/fw/get", b"x" * 1024, 1, 2)
    assert d.read() == (m.PUBACK, 0, b"\0\2")
    assert wait_for(service.take, what="question") == [(name, b"x" * 1024)]


def test_a_fast_update_is_no_flood(qos1, service, db, device):
    name = device({"slow_messages": 50, "hold_s": 2})
    d, end, n = Raw(qos1.mqtt, name), time.monotonic() + 8, 0
    while time.monotonic() < end:
        ask(d, name, n, 1, 1 + n % 60_000)
        assert d.read()[0] == m.PUBACK
        n += 1
    assert 350 < n < 480                                            # slowed down all the same
    assert causes(qos1, name) == [] and is_released(db, name)
