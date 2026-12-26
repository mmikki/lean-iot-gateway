"""The first milestone's test (docs/compatibility.md): one life of a real device, on two gateway nodes behind a load balancer that
passes the TLS through. This is the back end, which reads the view `inbox` and calls either node. scripts/check.sh real-client runs it.

The device's log says what it believes: each acknowledgement, and how long it waits. The database says what is true."""

import base64
import json
import os
import re
import signal
import socket
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

import psycopg

SERIAL, KEYS = "DEMO-0001", Path("/keys")
TOKEN = {"Authorization": "Bearer " + (KEYS / "access/everything").read_text().strip()}
STARTED = time.monotonic()


def check(ok, what):
    print(f"{time.monotonic() - STARTED:6.1f}  {'OK:' if ok else 'NOT OK:'} {what}", flush=True)
    if not ok:
        raise SystemExit(1)


def wait_for(look, what, seconds=20):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if found := look():
            return found
        time.sleep(0.05)
    check(False, f"{what}, within {seconds} s")


# The parts of the system

class Node:
    def __init__(self, i):
        self.mqtt, self.http = 18883 + i, 8080 + i
        self.start()

    def start(self):
        env = {"DB": os.environ["NODE_DB"], "INSECURE": "yes", "MAX_QOS": "1", "MQTT_PORT": str(self.mqtt), "HTTP_PORT": str(self.http),
               "TLS_CERT": f"{KEYS}/emqx/broker.pem", "TLS_KEY": f"{KEYS}/emqx/broker.key", "TLS_CLIENT_CA": f"{KEYS}/emqx/manufacturer-ca.pem",
               "TOKENS": f"{KEYS}/access/tokens", "NODE_TOKEN": f"{KEYS}/access/node"}
        self.p = subprocess.Popen(["lean-iot-gateway"], env={**os.environ, **env})

    def ask(self, method, path, body=None):
        request = urllib.request.Request(f"http://127.0.0.1:{self.http}{path}", body, TOKEN, method=method)
        with urllib.request.urlopen(request, timeout=5) as r:
            return json.load(r)

    def devices(self):
        try:
            return self.ask("GET", "/stats")["devices"]
        except OSError:
            return None


def balance(nodes):
    """Passes each connection to the first node that takes it, and ends it when that node is gone."""
    def pump(a, b):
        try:
            while data := a.recv(65536):
                b.sendall(data)
        except OSError:
            pass
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def serve(server):
        while True:
            device, _ = server.accept()
            for n in nodes:
                try:
                    node = socket.create_connection(("127.0.0.1", n.mqtt), 1)
                except OSError:
                    continue
                node.settimeout(None)
                for pair in ((device, node), (node, device)):
                    threading.Thread(target=pump, args=pair, daemon=True).start()
                break
            else:
                device.close()
    threading.Thread(target=serve, args=(socket.create_server(("127.0.0.1", 8883)),), daemon=True).start()


def processes(name):
    """In the whole pod: in this scenario its containers share their processes."""
    found = []
    for p in Path("/proc").glob("[0-9]*/comm"):
        try:
            if name in p.read_text():
                found.append(int(p.parent.name))
        except OSError:                                             # it ended just now
            pass
    return found


# The configuration's messages are deterministic CBOR. This is as much of it as they need.

def cbor(x):
    def head(kind, n):
        size = next(s for s in (0, 1, 2, 4, 8) if n < (24 if s == 0 else 256 ** s))
        return bytes([kind << 5 | n]) if size == 0 else bytes([kind << 5 | {1: 24, 2: 25, 4: 26, 8: 27}[size]]) + n.to_bytes(size)
    if isinstance(x, bool):
        return b"\xf5" if x else b"\xf4"
    if isinstance(x, int):
        return head(0, x)
    if isinstance(x, bytes):
        return head(2, len(x)) + x
    if isinstance(x, str):
        return head(3, len(x.encode())) + x.encode()
    if isinstance(x, list):
        return head(4, len(x)) + b"".join(map(cbor, x))
    return head(5, len(x)) + b"".join(k + v for k, v in sorted((cbor(k), cbor(v)) for k, v in x.items()))


def from_cbor(data):
    def one(at):
        kind, n = data[at] >> 5, data[at] & 31
        at += 1
        if kind == 7:
            return {20: False, 21: True, 22: None}[n], at
        if n > 23:
            size = 1 << n - 24
            n, at = int.from_bytes(data[at:at + size]), at + size
        if kind == 0:
            return n, at
        if kind in (2, 3):
            return (data[at:at + n] if kind == 2 else data[at:at + n].decode()), at + n
        items = []
        for _ in range(n * (kind - 3)):
            item, at = one(at)
            items.append(item)
        return (items if kind == 4 else dict(zip(items[::2], items[1::2], strict=True))), at
    return one(0)[0]


# The back end

class BackEnd:
    def __init__(self, node):
        self.node, self.ids, self.result = node, 0, "hold"
        self.db = psycopg.connect(os.environ["NODE_DB"].replace("node1", "service1"), autocommit=True)
        self.place, self.got, self.domains = ("0", 0), [], {}
        self.want = None                                            # the telemetry's configuration

    def send(self, topic, message):
        data = cbor(message) if topic.startswith("cfg/") else json.dumps(message).encode()
        payload = {"payload_b64": base64.b64encode(data).decode()}
        return self.node.ask("POST", "/publish", json.dumps([{"client": SERIAL, "topic": topic, **payload}]).encode())[0]

    def read(self):
        """Handles what is new. Every answer that the device needs is sent from here, as from a real service."""
        rows = self.db.execute("SELECT txid::text, id, topic, payload FROM inbox WHERE (txid, id) > (%s::xid8, %s) ORDER BY txid, id", self.place)
        for txid, ident, topic, payload in rows.fetchall():
            self.place, kind = (txid, ident), topic.removeprefix(f"d2c/{SERIAL}/")
            self.got.append((kind, payload))
            if kind == "register":
                self.registration = json.loads(payload)
                self.answer()
            elif kind == "cfg/state":
                state = from_cbor(payload)
                self.domains.update(state["domains"])
                self.send("cfg/state/ack", {"v": 1, "seq": state["seq"], "life": state["life"]})
                self.configure()

    def answer(self, result=None):
        self.result = result or self.result
        return self.send("register/ack", {"v": 1, "req": self.registration["req"], "result": self.result})

    def configure(self, content=None):
        self.want = content or self.want
        now = self.domains["telemetry"]
        if self.want and now["n"] == 0:
            self.send("cfg/change", {"v": 1, "domain": "telemetry", "schema": 1, "n": 1, "expect": [now["n"], now["e"]], "content": cbor(self.want)})

    def count(self, kind):
        self.read()
        return sum(k == kind for k, _ in self.got)

    def new(self, kind, seconds=20):
        """Waits for one more of this kind."""
        before = self.count(kind)
        wait_for(lambda: self.count(kind) > before, f"a new {kind}", seconds)

    def ping(self):
        self.ids += 1
        return self.send("cmd", {"do": "ping", "id": self.ids})

    def replied(self):
        self.read()
        return {json.loads(p)["id"] for k, p in self.got if k == "reply"}

    def decide(self, method, what):
        self.node.ask(method, f"/{what}/{SERIAL}")


class Log:
    """What the device itself says."""

    def __init__(self):
        self.file = KEYS / "device.log"

    def events(self, name, after=0):
        found = []
        for line in self.file.read_text().splitlines()[after:]:
            if m := re.match(rf"{SERIAL} (\{{.*\}})$", line):
                event = json.loads(m[1])
                if event["event"] == name:
                    found.append(event)
        return found

    def now(self):
        return len(self.file.read_text().splitlines())

    def nothing_lost(self, cloud, since):
        """All that the device holds for delivered is stored, and it gave nothing up. 1: acknowledged. 2 to 4: refused, failed, expired."""
        ended = self.events("app.published", since)
        acknowledged = sum(e["result"] == 1 for e in ended)
        unsent = sum(e["topic"].endswith("/telemetry") for e in self.events("app.not_published", since))

        def stored():
            cloud.read()
            return {(k, p) for k, p in cloud.got if k in ("telemetry", "reply", "event")}      # all that it sends with QoS 1
        wait_for(lambda: len(stored()) >= acknowledged, f"{acknowledged} acknowledged messages, of which {len(stored())} are stored", 3)
        check(acknowledged > 0 and not [e for e in ended if e["result"] > 1], f"{acknowledged} messages acknowledged and stored, none given up")
        numbers = {json.loads(p)["seq"] for k, p in stored() if k == "telemetry"}
        missing = set(range(min(numbers), max(numbers))) - numbers
        check(len(missing) <= unsent, f"telemetry {min(numbers)} to {max(numbers)}: {len(missing)} missing, and it says that it didn't send {unsent}")


log = Log()
a, b = nodes = Node(0), Node(1)
wait_for(lambda: all(n.devices() is not None for n in nodes), "two nodes")
balance(nodes)
cloud = BackEnd(b)                      # it asks the node that doesn't have the device


print("1. New, held", flush=True)
wait_for(lambda: cloud.count("register") and cloud.count("cfg/state"), "registration and configuration", 40)
check(a.devices() == 1 and b.devices() == 0, "it registered and reported its configuration, on the first node")
wait_for(lambda: log.events("app.registration_held"), "hold")
cloud.configure({"enabled": True, "interval_s": 1})
wait_for(lambda: cloud.count("cfg/state") and cloud.domains["telemetry"]["n"] == 1, "changed configuration")
check(cloud.ping() == "held", "held, it takes a new configuration, but no command")
check(cloud.send("maint", {"op": "restart", "id": "r-1"}) == "sent", "ordered to restart")
cloud.new("register")
check(cloud.registration["app"]["last_order"] == "r-1", "it restarted, and says so")
time.sleep(3)
check(cloud.count("telemetry") == 0, "still held: no telemetry, although it is turned on")

print("2. Released", flush=True)
since = log.now()
cloud.decide("PUT", "released")
check(cloud.answer("stored") == "sent", "told that it is released")
cloud.new("telemetry")
check(cloud.ping() == "sent" and wait_for(lambda: cloud.ids in cloud.replied(), "reply"), "telemetry flows, and it answers a command")

print("3. Its node is killed, with messages that aren't stored yet", flush=True)
time.sleep(3)
with psycopg.connect(os.environ["DB"]) as c:
    c.execute("LOCK TABLE message IN ACCESS EXCLUSIVE MODE")
    unsure = log.now()
    check(cloud.ping() == "sent" and wait_for(lambda: log.events("app.command", unsure), "command"), "the table takes nothing, and it replies")
    time.sleep(2)
    check(not [e for e in log.events("app.published", unsure) if e["result"] == 1], "its reply and its telemetry aren't acknowledged")
    killed = time.monotonic()
    a.p.kill()
    a.p.wait()
cloud.new("register")
wait_for(lambda: cloud.ids in cloud.replied(), "the reply, sent again")
cloud.new("telemetry")
check(b.devices() == 1, f"it registered on the other node, and its telemetry flows, {time.monotonic() - killed:.1f} s after")
check(cloud.ping() == "sent" and wait_for(lambda: cloud.ids in cloud.replied(), "reply"), "it answers a command there")
a.start()
wait_for(lambda: a.devices() is not None, "the first node again")
log.nothing_lost(cloud, since)

print("4. The database stops for a minute", flush=True)
before, frozen = log.now(), processes("postgres")
check(len(frozen) > 5, f"{len(frozen)} processes of the database stopped")
for p in frozen:
    os.kill(p, signal.SIGSTOP)
time.sleep(60)
for p in frozen:
    os.kill(p, signal.SIGCONT)
back = time.monotonic()
cloud.new("telemetry", 90)
wait_for(lambda: cloud.ping() == "sent" and time.sleep(1) is None and cloud.ids in cloud.replied(), "answer to a command", 90)
print(f"        a command is answered {time.monotonic() - back:.1f} s after", flush=True)
time.sleep(3)
log.nothing_lost(cloud, since)
waits = [e["delay_ms"] for e in log.events("conn.failed", before)]
check(all(w <= 60_000 for w in waits) and not [e for e in log.events("conn.failed", before) if e["refusals"]],
      f"it lost its connection {len(waits)} times, waited at most {max(waits, default=0) / 1000:.1f} s, and was never refused")

print("5. Held again, then shut out", flush=True)
cloud.decide("DELETE", "released")
check(cloud.answer("hold") == "sent", "held while connected")
time.sleep(3)
quiet = cloud.count("telemetry")
time.sleep(4)
check(cloud.count("telemetry") == quiet and cloud.ping() == "held" and a.devices() + b.devices() == 1, "no telemetry and no command, still connected")
before = log.now()
cloud.decide("PUT", "blocked")
wait_for(lambda: [e for e in log.events("conn.failed", before) if e["reason_code"] == 0x98], "end of its connection", 5)
check(a.devices() + b.devices() == 0, "shut out: its connection is ended")
# After an outage it waits a random time, up to a minute, before it tries again. Only then it is refused.
refused = wait_for(lambda: [e for e in log.events("conn.failed", before) if e["refusals"]], "refusal", 70)[0]
check(refused["reason_code"] == 0x87 and refused["delay_ms"] >= 300_000, f"refused, it waits {refused['delay_ms'] / 60_000:.0f} minutes")

print("6. Let in again", flush=True)
cloud.decide("DELETE", "blocked")
for p in processes("iotc-ref"):         # as somebody who turns it off and on, instead of waiting those minutes
    os.kill(p, signal.SIGKILL)
cloud.new("register")
time.sleep(2)
check(cloud.ping() == "held", "it registered, limited: letting in doesn't release")
cloud.decide("PUT", "released")
cloud.answer("stored")
cloud.new("telemetry")
check(cloud.ping() == "sent" and wait_for(lambda: cloud.ids in cloud.replied(), "reply"), "released, it works as before")
for n in nodes:
    n.p.terminate()
