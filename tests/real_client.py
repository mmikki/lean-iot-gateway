"""Plays the cloud for one real device, lean-c-iot-client's reference
application. scripts/check.sh real-client runs both:
real_client.py limits     it is held, released, commanded, held again and shut out
real_client.py outage     the database takes nothing for a minute
real_client.py clean      as outage, but it asks for no kept session. On port 443, with the AWS profile
real_client.py full       as outage, while another device has filled the gateway's buffer
real_client.py crazy      it sends more than its kind may, is held, repaired and released
real_client.py records    built with a buffer of 4 KB for what it gets, it is sent much at once"""

import base64
import json
import os
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from itertools import count
from pathlib import Path

import mqtt as m
import psycopg
from conftest import Raw

API, SERIAL = "http://127.0.0.1:8080", "DEMO-0001"
TOKEN = {"Authorization": "Bearer " + Path("/keys/access/everything").read_text().strip()}


def get(path):
    with urllib.request.urlopen(urllib.request.Request(API + path, headers=TOKEN), timeout=5) as r:
        return json.load(r)


def publish(topic, message):
    body = json.dumps([{"client": SERIAL, "topic": topic, "payload": json.dumps(message)}]).encode()
    with urllib.request.urlopen(urllib.request.Request(f"{API}/publish", body, TOKEN), timeout=5) as r:
        return json.load(r)[0]


def put(what, method="PUT", client=SERIAL):
    urllib.request.urlopen(urllib.request.Request(f"{API}/{what}/{client}", headers=TOKEN, method=method), timeout=5).close()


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


def new_registration():
    """The device may have sent the first one twice."""
    while (again := json.loads(device_says("register", 60))["req"]) == req:
        pass
    return again


def answer(result):
    return publish("register/ack", {"v": 1, "req": req, "result": result})


def events(name):
    """What the device's own log says."""
    lines = [x.removeprefix(SERIAL) for x in Path("/keys/device.log").read_text().splitlines() if x.startswith(SERIAL + " {") and x.endswith("}")]
    return [e for e in map(json.loads, lines) if e["event"] == name]


def wait_for(look, what, seconds=20):
    end = time.monotonic() + seconds
    while not look():
        if time.monotonic() > end:
            check(False, what)
        time.sleep(0.1)
    check(True, what)


def results():
    """Of its messages with QoS 1. 1: acknowledged, 2: refused, 3: not known to have arrived, 4: expired"""
    return [e["result"] for e in events("app.published") if e["result"] != 0]


def back_again(look, what, seconds=90):
    """Answers its newest registration, as a real back end does, until `look`. Since client 0.8.0 its unacknowledged messages wait for
    that. Before, they came first."""
    end, answered = time.monotonic() + seconds, req
    while answered == req or not look():
        if time.monotonic() > end:
            check(False, what)
        newest = next(json.loads(base64.b64decode(x["payload_b64"]))["req"] for x in get(f"/messages/{SERIAL}?limit=100")
                      if x["topic"] == f"d2c/{SERIAL}/register")
        if newest != answered and publish("register/ack", {"v": 1, "req": newest, "result": "stored"}) == "sent":
            answered = newest
        time.sleep(0.1)
    check(True, what)


def replies(c):
    """The commands whose replies are stored, each as often as it is."""
    rows = c.execute("SELECT payload FROM message WHERE topic = %s ORDER BY id", (f"d2c/{SERIAL}/reply",))
    return sorted(json.loads(p)["id"] for p, in rows)


def released():
    put("released")
    check(answer("stored") == "sent", "registered and released")
    time.sleep(3)                                       # its node knows by then, and won't ask the database


device_says.seen = 0
ids = count(1)


def ping():
    return publish("cmd", {"do": "ping", "id": next(ids)})


def drops_the_third():
    """Since client 0.10.0, at most two replies wait for their acknowledgement. It drops the third command, and says so in its log."""
    wait_for(lambda: len(events("app.command")) == 2 and events("app.commands_refused"), "it takes two, and drops the third")


def answered_when_sent_again(number):
    """Sends a command until its reply is stored, as a back end must: with the same ID. The device drops it while two replies wait."""
    def look():
        with psycopg.connect(os.environ["DB"]) as c:
            if number in replies(c):
                return True
        publish("cmd", {"do": "ping", "id": number})
        time.sleep(1)
        return False
    wait_for(look, f"command {number}, sent again with the same ID, is answered")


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
    released()
    with psycopg.connect(os.environ["DB"]) as c:
        c.execute("LOCK TABLE message, session, node, released, blocked IN ACCESS EXCLUSIVE MODE")
        start = time.monotonic()
        # Its replies are QoS 1. After 30 seconds without an acknowledgement it takes the connection as lost.
        check([ping() for _ in range(3)] == ["sent"] * 3, "three commands while the database takes nothing")
        drops_the_third()
        time.sleep(60 - (time.monotonic() - start))
        c.rollback()
    back = time.monotonic()
    missing = {1, 2}
    while missing:
        missing.discard(json.loads(device_says("reply", 60))["id"])
    check(True, f"both replies are stored, {time.monotonic() - back:.1f} s after the database came back")
    again = new_registration()
    publish("register/ack", {"v": 1, "req": again, "result": "stored"})
    answered_when_sent_again(3)
    check(ping() == "sent", f"registered again, {time.monotonic() - back:.1f} s after")
    while json.loads(device_says("reply"))["id"] != 4:              # the first two come twice
        pass
    check(True, "and it answers a command")


def clean():
    """Without a session it can't send again what wasn't acknowledged. It must say so, and go on."""
    check(events("mqtt.connect_sent")[0]["clean_session"], "it asked for a clean session")
    released()
    with psycopg.connect(os.environ["DB"]) as c:
        c.execute("LOCK TABLE message IN ACCESS EXCLUSIVE MODE")
        check([ping() for _ in range(3)] == ["sent"] * 3, "three commands while the database takes no messages")
        drops_the_third()
        wait_for(lambda: results() == [3, 3], "it gives the connection up, and reports that "
                 "both replies may not have arrived", 50)
    again = new_registration()
    check(publish("register/ack", {"v": 1, "req": again, "result": "stored"}) == "sent" and ping() == "sent", "registered again")
    wait_for(lambda: results() == [3, 3, 1], "it answers a command, and gets the acknowledgement")
    with psycopg.connect(os.environ["DB"]) as c:
        check(replies(c) == [1, 2, 4], "the first two were stored after all, and nothing was sent twice")
    answered_when_sent_again(3)


def full():
    """The device isn't to blame for the full buffer, and must lose nothing."""
    released()
    context = ssl.create_default_context(cafile="/keys/emqx/platform-ca.pem")
    context.check_hostname = False
    context.load_cert_chain("/keys/model/model.pem", "/keys/model/model.key")
    with psycopg.connect(os.environ["DB"]) as c:        # or it would be slowed down
        c.execute("INSERT INTO kind (kind, slow_messages, slow_bytes) VALUES ('large', 1e9, 1e9)")
        c.execute("INSERT INTO device_kind VALUES ('MODEL-0001', 'large')")
    put("released", client="MODEL-0001")
    other = Raw(8883, "MODEL-0001", dial=lambda: context.wrap_socket(socket.create_connection(("127.0.0.1", 8883), 5)))
    other.s.settimeout(120)
    with psycopg.connect(os.environ["DB"]) as c:
        c.execute("LOCK TABLE message IN ACCESS EXCLUSIVE MODE")
        start = time.monotonic()
        sender = threading.Thread(target=lambda: [other.publish("d2c/MODEL-0001/x", b"x" * 100_000, 1, i) for i in range(1, 101)], daemon=True)
        sender.start()
        wait_for(lambda: get("/stats").get("up_waited", 0) >= 1, "another device has filled the buffer")
        check([ping() for _ in range(3)] == ["sent"] * 3, "three commands reach the device")
        drops_the_third()
        wait_for(lambda: get("/stats")["up_waited"] >= 2, "it replies, and the gateway doesn't read that")
        wait_for(lambda: events("conn.failed"), "without an acknowledgement, it gives the connection up", 50)
        time.sleep(max(0, 60 - (time.monotonic() - start)))
        stats = get("/stats")
        check(stats["waiting_bytes"] <= 1 << 20 and results() == [], f"after a minute {stats['waiting_bytes']} bytes wait, and it was told nothing")
    back = time.monotonic()
    sender.join(60)                                     # a TLS connection in Python isn't for two threads at once
    check([other.read(60) for _ in range(100)] == [(m.PUBACK, 0, i.to_bytes(2)) for i in range(1, 101)], "the other device's 100 messages are stored")
    back_again(lambda: results() == [1, 1], "registered again, its two replies are acknowledged, none refused or given up")
    print(f"{time.monotonic() - back:.1f} s after the database came back")
    check(ping() == "sent", "registered again")
    wait_for(lambda: results() == [1] * 3, "and it answers a command")
    answered_when_sent_again(3)
    with psycopg.connect(os.environ["DB"]) as c:
        check(set(replies(c)) == {1, 2, 3, 4}, "all replies are stored")
    check(not [e for e in events("conn.failed") if e["refusals"]], "it was never refused")


def crazy():
    """Its kind may send so little that answering three commands a second is far too much."""
    with psycopg.connect(os.environ["DB"]) as c:
        c.execute("INSERT INTO kind (kind, slow_messages, hold_s) VALUES ('quiet', 1, 15)")
    put(f"kind/{SERIAL}", client="quiet")
    released()
    start = time.monotonic()
    while not get("/alarms"):
        if time.monotonic() - start > 60:
            check(False, "it is held")
        ping()
        time.sleep(0.3)
    [alarm] = get("/alarms")
    check(alarm["cause"] == "flood" and alarm["held"] and alarm["client"] == SERIAL, f"held after {time.monotonic() - start:.0f} s: {alarm}")
    check(ping() == "held" and get("/stats")["devices"] == 1, "no command reaches it, and it is still connected")
    check(answer("hold") == "sent", "it is told that it is held")
    time.sleep(5)                                       # what was on its way is acknowledged and dropped
    try:
        put("released")
        check(False, "it isn't released while the alarm is open")
    except urllib.error.HTTPError as e:
        check(e.code == 409, "it isn't released while the alarm is open")
    put(f"kind/{SERIAL}", client="default")             # the repair
    body = json.dumps([alarm["id"]]).encode()
    urllib.request.urlopen(urllib.request.Request(f"{API}/alarms/close", body, TOKEN), timeout=5).close()
    put("released")
    check(answer("stored") == "sent" and ping() == "sent", "the alarm is closed, and it is released")
    device_says("reply")
    check(not events("conn.failed") and len(events("mqtt.connect_sent")) == 1, "it answers, on the same connection as in the beginning")
    check(set(results()) == {1} and get("/alarms") == [], "it was never refused, and there is no new alarm")


def records():
    released()
    commands = [{"client": SERIAL, "topic": "cmd", "payload": json.dumps({"do": "ping", "id": next(ids), "x": "y" * 700})} for _ in range(20)]
    with urllib.request.urlopen(urllib.request.Request(f"{API}/publish", json.dumps(commands).encode(), TOKEN), timeout=5) as r:
        check(json.load(r) == ["sent"] * 20, "20 commands of 700 bytes are sent at once")
    device_says("reply")                                # to some: it has room for a few answers only
    time.sleep(3)
    last = next(ids)
    check(publish("cmd", {"do": "ping", "id": last}) == "sent", "and one more")
    while json.loads(device_says("reply"))["id"] != last:
        pass
    check(not events("conn.failed") and len(events("mqtt.connect_sent")) == 1, "it answers, on the same connection as in the beginning")


req = json.loads(device_says("register"))["req"]
{"limits": limits, "outage": outage, "clean": clean, "full": full, "crazy": crazy, "records": records}[sys.argv[1]]()
