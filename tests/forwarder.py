"""The real client as a forwarder: a program on a Linux device talks to the device's own broker, and lean-c-iot-client's reference
application passes its messages on, both ways. scripts/check.sh real-client runs it. What MQTT 5 says about a message must arrive too
(FWD-13 there, M12 in docs/compatibility.md)."""

import base64
import json
import queue
import sys
import time
import urllib.request
from pathlib import Path

import paho.mqtt.client as paho
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties

API, SERIAL, LOCAL = "http://127.0.0.1:8080", "DEMO-0001", 1884
TOKEN = {"Authorization": "Bearer " + Path("/keys/access/everything").read_text().strip()}


def ask(path, method="GET", body=None):
    with urllib.request.urlopen(urllib.request.Request(API + path, body, TOKEN, method=method), timeout=5) as r:
        return r.read()


def check(ok, what):
    print("OK:" if ok else "NOT OK:", what, flush=True)
    if not ok:
        sys.exit(1)


def wait_for(look, what, seconds=30):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            if got := look():
                check(True, what)
                return got
        except OSError:                                 # not up yet
            pass
        time.sleep(0.2)
    check(False, what)


def properties(**said):
    p = Properties(PacketTypes.PUBLISH)
    for name, value in said.items():
        setattr(p, name, value)
    return p


def arrived(topic, n=1):
    """What the gateway stored on it, the oldest first."""
    got = [x for x in json.loads(ask(f"/messages/{SERIAL}?limit=1000"))[::-1] if x["topic"] == f"d2c/{SERIAL}/fwd/{topic}"]
    return len(got) >= n and got


wait_for(lambda: ask("/ready") == b"" or True, "the gateway is up")
ask(f"/released/{SERIAL}", "PUT")
wait_for(lambda: json.loads(ask("/stats"))["devices"] == 1, "the device is connected")
seen = queue.Queue()
program = paho.Client(paho.CallbackAPIVersion.VERSION2, "program", protocol=paho.MQTTv5)
program.on_connect = lambda c, *_: c.subscribe("cloud/in/#")
program.on_message = lambda c, u, message: seen.put(message)
program.connect("127.0.0.1", LOCAL)
program.loop_start()


def forwards():
    program.publish("cloud/out/sensors/hello/data", "hello", 1)
    return arrived("telemetry/hello")


wait_for(forwards, "the forwarder passes a message on")
wait_for(lambda: json.loads(ask("/publish", "POST", json.dumps(
    [{"client": SERIAL, "topic": "fwd/cmd/hello", "payload": "hello"}]).encode())) == ["sent"] and not seen.empty(), "and one down")
while not seen.empty():
    seen.get()

said = {"ContentType": "application/json", "PayloadFormatIndicator": 1, "MessageExpiryInterval": 600, "UserProperty": ("k", "v")}
program.publish("cloud/out/sensors/t1/data", '{"t": 21.5}', 1, properties=properties(**said))
[one] = wait_for(lambda: arrived("telemetry/t1"), "a program's message is stored")
check(base64.b64decode(one["payload_b64"]) == b'{"t": 21.5}' and one["content_type"] == "application/json" and one["text"] is True,
      "with its type, and that it is text")
check(590 < one["expires_s"] <= 600, f"and with what is left of its time: {one['expires_s']} s")
program.publish("cloud/out/sensors/t1/data", b"\xff", 1)
[_, plain] = wait_for(lambda: arrived("telemetry/t1", 2), "one that says nothing is stored")
check(set(plain) == {"id", "topic", "payload_b64", "at"}, "and nothing is made up about it")

order = {"client": SERIAL, "topic": "fwd/cmd/valve", "payload": "open", "content_type": "text/plain", "text": True, "expires_s": 600}
check(json.loads(ask("/publish", "POST", json.dumps([order]).encode())) == ["sent"], "a service sends a message to the program")
while (got := seen.get(timeout=10)).topic != "cloud/in/actuators/valve":        # a late hello
    pass
p = got.properties
check((got.payload, p.ContentType, p.PayloadFormatIndicator) == (b"open", "text/plain", 1), "it arrives with its type")
check(590 < p.MessageExpiryInterval <= 600, f"and with what is left of its time: {p.MessageExpiryInterval} s")
program.disconnect()
