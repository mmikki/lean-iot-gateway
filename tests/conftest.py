"""Starts real gateway processes against a real PostgreSQL: scripts/check.sh component."""

import json
import os
import resource
import signal
import socket
import ssl
import subprocess
import tempfile
import time
import urllib.request
import uuid
from pathlib import Path

import mqtt as m
import psycopg
import pytest
import tokens
from pki import certificate

DB = os.environ["DB"]               # as the tables' owner. The gateway uses NODE_DB, with fewer rights
ACCESS = Path(tempfile.mkdtemp())
TOKEN = tokens.make(ACCESS)
NO_LIMIT = "1e12, 1e12, 600, 1e15, 1e12, 1e12, 1e12, 1e15, 1e15, 1e12"

# Most tests send as fast as they can. The limits as they are for real users are the kind `usual` here: tests/test_usual_limits.py.
with psycopg.connect(DB) as c:
    columns = "alarm_messages, alarm_bytes, alarm_s, alarm_day, slow_messages, slow_bytes, hold_s, hold_day, held_day, reconnects"
    c.execute(f"INSERT INTO kind SELECT 'usual', {columns} FROM kind WHERE kind = 'default'")
    c.execute(f"UPDATE kind SET ({columns}) = ({NO_LIMIT}) WHERE kind = 'default'")
    # The same for the service `everything`. The others have what everybody gets: tests/test_sending.py.
    c.execute("INSERT INTO sending_limit SELECT 'everything', what, 1e12, 1e-9, 1e12, 1e-9 FROM sending_limit")
    c.execute("INSERT INTO configure_limit VALUES ('everything', 1e12, 1e-9, 1e12, 1e-9, 1e12, 1e-9)")


def wait_for(check, seconds=10, what="condition"):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = check()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError(f"no {what} within {seconds} s")


class Gateway:
    def __init__(self, mqtt: int, http: int, **env):
        self.mqtt, self.http = mqtt, http
        self.p = subprocess.Popen(["lean-iot-gateway"], stderr=env.pop("stderr", None), env={
            **os.environ, "DB": os.environ["NODE_DB"], "MQTT_PORT": str(mqtt), "HTTP_PORT": str(http), "INSECURE": "yes",
            "TOKENS": f"{ACCESS}/tokens", "NODE_TOKEN": f"{ACCESS}/node", **env})
        wait_for(self.up, what="gateway")

    def up(self):
        assert self.p.poll() is None, "the gateway ended"
        try:
            socket.create_connection(("127.0.0.1", self.mqtt), 1).close()
            return True
        except OSError:
            return False

    def call(self, method, path, body=None, token="everything"):
        request = urllib.request.Request(f"http://127.0.0.1:{self.http}{path}", body, {"Authorization": f"Bearer {TOKEN[token]}"}, method=method)
        with urllib.request.urlopen(request, timeout=10) as r:
            return json.load(r)

    def get(self, path):
        return self.call("GET", path)

    def publish(self, *messages):
        return self.call("POST", "/publish", json.dumps([{"client": c, "topic": t, "payload": p} for c, t, p in messages]).encode())

    def stop(self, sig=signal.SIGTERM):
        self.p.send_signal(signal.SIGCONT)
        self.p.send_signal(sig)
        self.p.wait(15)


class Raw:
    """A device that sends exactly the bytes a test says."""

    def __init__(self, port, client_id="", version=m.V5, keepalive=60, props=b"", connect=True, dial=None, will=None):
        self.s = dial() if dial else socket.create_connection(("127.0.0.1", port), 5)
        self.version, self.buffer = version, b""
        if connect:
            self.s.sendall(self.connect_packet(client_id, version, keepalive, props, will))
            kind, _, body = self.read()
            assert kind == m.CONNACK
            self.code = body[1]

    @staticmethod
    def connect_packet(client_id, version=m.V5, keepalive=60, props=b"", will=None):
        """`will`: what m.will() makes."""
        flags, last = (will[0], will[1](version)) if will else (0, b"")
        return m.packet(m.CONNECT, m.string("MQTT") + bytes([version, 2 | flags]) + keepalive.to_bytes(2)
                        + (m.varint(len(props)) + props if version == m.V5 else b"") + m.string(client_id) + last)

    def publish(self, topic, payload, qos=0, packet_id=1, retain=0):
        self.s.sendall(m.packet(m.PUBLISH, m.string(topic) + (packet_id.to_bytes(2) if qos else b"")
                                + (b"\0" if self.version == m.V5 else b"") + payload, qos << 1 | retain))

    def read(self, timeout=5):
        """(kind, flags, body), or None once the server has closed."""
        self.s.settimeout(timeout)
        while True:
            if len(self.buffer) > 1:
                got = m.read_varint(self.buffer, 1)
                if got and len(self.buffer) >= sum(got):
                    size, at = got
                    first, body = self.buffer[0], self.buffer[at:at + size]
                    self.buffer = self.buffer[at + size:]
                    return first >> 4, first & 15, body
            try:
                data = self.s.recv(65536)
            except ConnectionResetError:
                return None
            if not data:
                return None
            self.buffer += data

    def closed_with(self):
        """The reason code of the DISCONNECT, or None if it only closed."""
        got = self.read()
        if got is None:
            return None
        assert got[0] == m.DISCONNECT, got
        assert self.read() is None
        return got[2][0]


@pytest.fixture(scope="session")
def nodes():
    a, b = Gateway(18830, 18080), Gateway(18831, 18081)
    yield a, b
    a.stop()
    b.stop()


@pytest.fixture(scope="session")
def qos1():
    g = Gateway(18832, 18082, MAX_QOS="1")
    yield g
    g.stop()


@pytest.fixture
def name(nodes, db):
    """A released device. NAMEa and NAMEb are released too. tests/test_limits.py is about the others."""
    name = f"dev-{uuid.uuid4().hex[:8]}"
    db.execute("INSERT INTO released (client_id) VALUES (%s), (%s), (%s)", (name, name + "a", name + "b"))  # `nodes` made the table
    return name


@pytest.fixture
def db():
    with psycopg.connect(DB, autocommit=True) as c:
        yield c


@pytest.fixture
def stored(db):
    def count(client, n):
        return wait_for(lambda: (rows := db.execute(
            "SELECT topic, payload FROM message WHERE client_id = %s ORDER BY id", (client,)).fetchall())
            and len(rows) >= n and rows, what=f"{n} messages of {client}")
    return count


WIDE = {"alarm_messages": 1e12, "alarm_bytes": 1e12, "alarm_s": 600, "alarm_day": 1e15, "slow_messages": 1e12, "slow_bytes": 1e12,
        "hold_s": 1e12, "hold_day": 1e15, "held_day": 1e15, "reconnects": 1e12}


@pytest.fixture
def device(qos1, db, name):
    """device(limits, ...) makes a kind with these limits, and a released device of it. Returns its name."""
    def make(limits, name=name):
        kind = f"kind-{uuid.uuid4().hex[:8]}"
        all_limits = WIDE | limits
        db.execute(f"INSERT INTO kind (kind, {', '.join(all_limits)}) VALUES (%s{', %s' * len(all_limits)})", (kind, *all_limits.values()))
        db.execute("INSERT INTO device_kind VALUES (%s, %s)", (name, kind))
        db.execute("INSERT INTO released VALUES (%s) ON CONFLICT DO NOTHING", (name,))
        time.sleep(2.3)                 # the nodes read the kinds every 2 s
        return name
    return make


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    """Certificates for both ports, and for the devices PORT-1 and PORT-2. home.ca signs more."""
    home = tmp_path_factory.mktemp("port")
    ca = certificate(home, "ca")
    certificate(home, "devices", ca)
    certificate(home, "services", ca, address="127.0.0.1")
    for serial in ("PORT-1", "PORT-2"):
        certificate(home, serial, ca, [serial])
    return home


@pytest.fixture(scope="module")
def start(home):
    """start(N, open files, ...): a gateway with everything it asks for, that may have so many files open."""
    made = []

    def start(n, files=None, **more):
        before = resource.getrlimit(resource.RLIMIT_NOFILE)
        resource.setrlimit(resource.RLIMIT_NOFILE, (files or before[0], before[1]))
        with (home / f"log{n}").open("w") as log:
            made.append(Gateway(18850 + n, 18100 + n, stderr=log, INSECURE="", NODE_URL=f"https://127.0.0.1:{18100 + n}",
                                TLS_CERT=f"{home}/devices.pem", TLS_KEY=f"{home}/devices.key", TLS_CLIENT_CA=f"{home}/ca.pem",
                                HTTP_CERT=f"{home}/services.pem", HTTP_KEY=f"{home}/services.key", HTTP_CA=f"{home}/ca.pem", **more))
        resource.setrlimit(resource.RLIMIT_NOFILE, before)
        made[-1].context = ssl.create_default_context(cafile=f"{home}/ca.pem")
        return made[-1]
    yield start
    for g in made:
        g.stop()
