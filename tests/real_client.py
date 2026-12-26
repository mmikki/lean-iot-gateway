"""Plays the cloud for one real device, lean-c-iot-client's reference
application: answers its registration, sends it a command, waits for the
reply. scripts/check.sh real-client runs it."""

import base64
import json
import sys
import time
import urllib.request

API, SERIAL = "http://127.0.0.1:8080", "DEMO-0001"


def get(path):
    with urllib.request.urlopen(API + path, timeout=5) as r:
        return json.load(r)


def publish(topic, message):
    body = json.dumps([{"client": SERIAL, "topic": topic, "payload": json.dumps(message)}]).encode()
    with urllib.request.urlopen(f"{API}/publish", body, timeout=5) as r:
        return json.load(r)[0]


answered, commanded, seen, end = set(), 0.0, 0, time.monotonic() + 20
while time.monotonic() < end:
    time.sleep(0.2)
    try:
        messages = get(f"/messages/{SERIAL}?limit=100")[::-1]
    except OSError:
        continue
    for x in messages:
        if x["id"] <= seen:
            continue
        seen, payload = x["id"], base64.b64decode(x["payload_b64"])
        print("device ->", x["topic"], payload[:150], flush=True)
        if x["topic"].endswith("/register"):
            req = json.loads(payload)["req"]
            print("cloud  -> register/ack stored:", publish("register/ack", {"v": 1, "req": req, "result": "stored"}), flush=True)
            answered.add(req)
        elif x["topic"].endswith("/reply"):
            print("OK: registered, commanded, and it replied")
            urllib.request.urlopen(urllib.request.Request(f"{API}/blocked/{SERIAL}", method="PUT"), timeout=5).close()
            time.sleep(6)
            stats = get("/stats")
            ok = stats["devices"] == 0 and stats.get("blocked", 0) == 2      # ended, then refused once; now it waits
            print("OK: blocked, came back once and now backs off" if ok else "NOT OK: blocked", stats)
            sys.exit(not ok)
    if answered and time.monotonic() - commanded > 5:
        commanded = time.monotonic()
        print("cloud  -> cmd ping:", publish("cmd", {"do": "ping", "id": 1}), flush=True)
print("no reply; stats:", get("/stats"))
sys.exit(1)
