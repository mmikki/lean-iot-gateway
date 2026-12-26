"""Plays the cloud for one real device, lean-c-iot-client's reference
application. scripts/check.sh real-client runs both:
real_client.py limits     it is held, released, commanded, held again and shut out
real_client.py outage     the database takes nothing for a minute"""

import base64
import json
import os
import sys
import time
import urllib.request
from itertools import count
from pathlib import Path

import psycopg

API, SERIAL = "http://127.0.0.1:8080", "DEMO-0001"
TOKEN = {"Authorization": "Bearer " + Path("/keys/access/everything").read_text().strip()}


def get(path):
    with urllib.request.urlopen(urllib.request.Request(API + path, headers=TOKEN), timeout=5) as r:
        return json.load(r)


def publish(topic, message):
    body = json.dumps([{"client": SERIAL, "topic": topic, "payload": json.dumps(message)}]).encode()
    with urllib.request.urlopen(urllib.request.Request(f"{API}/publish", body, TOKEN), timeout=5) as r:
        return json.load(r)[0]


def put(what, method="PUT"):
    urllib.request.urlopen(urllib.request.Request(f"{API}/{what}/{SERIAL}", headers=TOKEN, method=method), timeout=5).close()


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


def limits():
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


def outage():
    put("released")
    check(answer("stored") == "sent", "registered and released")
    time.sleep(3)                                       # its node knows by then, and won't ask the database
    with psycopg.connect(os.environ["DB"]) as c:
        c.execute("LOCK TABLE message, session, node, released, blocked IN ACCESS EXCLUSIVE MODE")
        start = time.monotonic()
        # Its replies are QoS 1. After 30 seconds without an acknowledgement it takes the connection as lost.
        check([ping() for _ in range(3)] == ["sent"] * 3, "three commands while the database takes nothing")
        time.sleep(60 - (time.monotonic() - start))
        c.rollback()
    back = time.monotonic()
    missing = {1, 2, 3}
    while missing:
        missing.discard(json.loads(device_says("reply", 60))["id"])
    check(True, f"all three replies are stored, {time.monotonic() - back:.1f} s after the database came back")
    again = json.loads(device_says("register", 60))["req"]
    publish("register/ack", {"v": 1, "req": again, "result": "stored"})
    check(ping() == "sent", f"registered again, {time.monotonic() - back:.1f} s after")
    while json.loads(device_says("reply"))["id"] != 4:              # the first three come twice
        pass
    check(True, "and it answers a command")


req = json.loads(device_says("register"))["req"]
{"limits": limits, "outage": outage}[sys.argv[1]]()
