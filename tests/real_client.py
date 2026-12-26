"""Plays the cloud for one real device, lean-c-iot-client's reference
application: holds it, releases it, sends it a command, holds it again
and shuts it out. scripts/check.sh real-client runs it."""

import base64
import json
import sys
import time
import urllib.request
from itertools import count

API, SERIAL = "http://127.0.0.1:8080", "DEMO-0001"


def get(path):
    with urllib.request.urlopen(API + path, timeout=5) as r:
        return json.load(r)


def publish(topic, message):
    body = json.dumps([{"client": SERIAL, "topic": topic, "payload": json.dumps(message)}]).encode()
    with urllib.request.urlopen(f"{API}/publish", body, timeout=5) as r:
        return json.load(r)[0]


def put(what, method="PUT"):
    urllib.request.urlopen(urllib.request.Request(f"{API}/{what}/{SERIAL}", method=method), timeout=5).close()


def check(ok, what):
    print("OK:" if ok else "NOT OK:", what, "" if ok else get("/stats"), flush=True)
    if not ok:
        sys.exit(1)


def device_says(kind, seconds=20):
    """The next message of this kind. The others are only shown."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            messages = [x for x in get(f"/messages/{SERIAL}?limit=100")[::-1] if x["id"] > device_says.seen]
        except OSError:                                 # not up yet
            messages = []
        for x in messages:
            device_says.seen, payload = x["id"], base64.b64decode(x["payload_b64"])
            print("device ->", x["topic"], payload[:150], flush=True)
            if x["topic"] == f"d2c/{SERIAL}/{kind}":
                return payload
        time.sleep(0.1)
    check(False, f"no {kind} from the device")


def answer(result):
    return publish("register/ack", {"v": 1, "req": req, "result": result})


device_says.seen = 0
ids = count(1)


def ping():
    return publish("cmd", {"do": "ping", "id": next(ids)})


req = json.loads(device_says("register"))["req"]
check(answer("hold") == "sent", "it registered, and is told that it is held")
device_says("cfg/state")
check(ping() == "held", "held, it reports its configuration, and gets no command")
put("released")
check(answer("stored") == "sent" and ping() == "sent", "released, and told so")
device_says("reply")
check(True, "it answered the command, on the same connection")
put("released", "DELETE")
check(answer("hold") == "sent", "held again")
time.sleep(3)
check(ping() == "held" and get("/stats")["devices"] == 1, "no command reaches it, and it is still connected")
put("blocked")
time.sleep(6)
stats = get("/stats")
check(stats["devices"] == 0 and stats.get("blocked", 0) == 2, "shut out, it came back once and now waits")
