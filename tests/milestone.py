"""The first milestone's test (docs/compatibility.md): one life of a real device, on two gateway nodes behind a load balancer that
passes the TLS through. This is the back end, which reads and calls through either node. scripts/check.sh real-client runs it.

The device's log says what it believes: each acknowledgement, and how long it waits. The database says what is true."""

import os
import signal
import time

import psycopg
from cloud import BackEnd, Log, Node, balance, check, processes, wait_for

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

print("5. Held while it is away, with messages that aren't acknowledged", flush=True)
its, other = (a, b) if a.devices() else (b, a)
cloud.node, dropped = other, other.ask("GET", "/stats").get("up_held", 0)
with psycopg.connect(os.environ["DB"]) as c:
    c.execute("LOCK TABLE message IN ACCESS EXCLUSIVE MODE")
    unsure = log.now()
    check(cloud.ping() == "sent" and wait_for(lambda: log.events("app.command", unsure), "command"), "the table takes nothing, and it replies")
    time.sleep(2)
    check(not [e for e in log.events("app.published", unsure) if e["result"] == 1], "its reply and its telemetry aren't acknowledged")
    cloud.result = "hold"
    cloud.decide("DELETE", "released")
    its.p.kill()
    its.p.wait()
wait_for(lambda: cloud.read() or log.events("app.registration_held", unsure), "it registers on the other node, and is held", 60)
time.sleep(3)
told = sum(e["result"] == 1 for e in log.events("app.published", unsure))
dropped = other.ask("GET", "/stats").get("up_held", 0) - dropped
check(told == dropped == 0, f"it keeps them for itself: {told} acknowledged, {dropped} dropped")
cloud.decide("PUT", "released")
check(cloud.answer("stored") == "sent", "released")
wait_for(lambda: cloud.ids in cloud.replied(), "the reply from before, now")
cloud.new("telemetry")
its.start()
wait_for(lambda: its.devices() is not None, "the killed node again")
time.sleep(3)
log.nothing_lost(cloud, since)

print("6. Held again, then shut out", flush=True)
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

print("7. Let in again", flush=True)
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
