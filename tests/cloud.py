"""The parts of the tests that play a whole cloud for a real device: gateway nodes, a load balancer, a back end, and the device's log.
For tests/milestone.py, tests/health.py and tests/firmware.py."""

import base64
import json
import os
import re
import socket
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

SERIAL, KEYS = os.environ.get("SERIAL", "DEMO-0001"), Path("/keys")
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

    def ask(self, method, path, body=None, token=TOKEN):
        request = urllib.request.Request(f"http://127.0.0.1:{self.http}{path}", body, token, method=method)
        with urllib.request.urlopen(request, timeout=5) as r:
            return json.load(r)

    def publish(self, topic, data, token=TOKEN):
        message = {"client": SERIAL, "topic": topic, "payload_b64": base64.b64encode(data).decode()}
        return self.ask("POST", "/publish", json.dumps([message]).encode(), token)[0]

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
        self.place, self.got, self.domains = "", [], {}
        self.answers = True                                         # each registration
        self.want = {}                                              # each domain's configuration

    def send(self, topic, message):
        data = cbor(message) if topic.startswith("cfg/") else json.dumps(message).encode()
        return self.node.publish(topic, data)

    def read(self):
        """Handles what is new. Every answer that the device needs is sent from here, as from a real service."""
        more = True
        while more:
            try:
                answer = self.node.ask("GET", f"/inbox?after={self.place}")
            except OSError:
                return                                              # the node or its database is away: next time
            self.place, more = answer["next"], answer["more"]
            self.handle(answer["messages"])

    def handle(self, messages):
        for x in messages:
            kind, payload = x["topic"].removeprefix(f"d2c/{SERIAL}/"), base64.b64decode(x["payload_b64"])
            self.got.append((kind, payload))
            if kind == "register":
                self.registration = json.loads(payload)
                if self.answers:
                    self.answer()
            elif kind == "cfg/state":
                state = from_cbor(payload)
                self.domains.update(state["domains"])
                self.send("cfg/state/ack", {"v": 1, "seq": state["seq"], "life": state["life"]})
                self.configure()

    def answer(self, result=None):
        self.result = result or self.result
        return self.send("register/ack", {"v": 1, "req": self.registration["req"], "result": self.result})

    def configure(self, content=None, domain="telemetry"):
        if content:
            self.want[domain] = content
        for name, wanted in self.want.items():
            now = self.domains[name]
            if now["n"] == 0:
                self.send("cfg/change", {"v": 1, "domain": name, "schema": 1, "n": 1, "expect": [now["n"], now["e"]], "content": cbor(wanted)})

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
