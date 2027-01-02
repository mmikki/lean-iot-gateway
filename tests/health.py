"""A real device's health reports, through the gateway to whoever monitors: docs/health.md. scripts/check.sh health runs them all:
health.py held       it is held, and tells how it is all the same. The cloud sets its interval, and the next report comes by that
health.py trouble    nothing before its registration is answered. Then its failing sensor and its modem's troubles
health.py flood      a service sends it changes of its configuration without end: docs/limits.md"""

import base64
import datetime as dt
import json
import sys
import threading
import time
from pathlib import Path

from cloud import KEYS, SERIAL, BackEnd, Log, Node, balance, cbor, check, wait_for
from jsonschema import Draft7Validator
from referencing import Registry, Resource

SCHEMAS = [json.loads(p.read_text()) for p in Path("/client").glob("*.schema.json")]
FIRST_S = 60 + 10               # a report goes within a random minute after the registration's answer
KEEP_ALIVE_S = 60               # what scripts/check.sh gives the device in `held`


class Monitoring:
    """Reads the reports as docs/messages.md says, and nothing else that the devices send."""

    def __init__(self):
        self.token = {"Authorization": "Bearer " + (KEYS / "access/observe").read_text().strip()}
        self.place, self.got = "", []
        registry = Registry().with_resources((s["$id"], Resource.from_contents(s)) for s in SCHEMAS)
        self.schema = Draft7Validator(next(s for s in SCHEMAS if s["title"] == "Health report"), registry=registry)

    def reports(self):
        more = True
        while more:
            answer = node.ask("GET", f"/inbox?after={self.place}", token=self.token)
            self.place, more = answer["next"], answer["more"]
            self.got += [(x["client"], x["topic"], base64.b64decode(x["payload_b64"]), dt.datetime.fromisoformat(x["at"])) for x in answer["messages"]]
        return self.got

    def new(self, seconds, what):
        """Waits for one more. The report, and when the gateway got it."""
        before = len(self.reports())
        wait_for(lambda: cloud.read() or len(self.reports()) > before, what, seconds)
        client, topic, payload, at = self.reports()[before]
        report = json.loads(payload)
        print("        ", bytes(payload).decode(), flush=True)
        faults = [e.message for e in self.schema.iter_errors(report)]
        check(client == SERIAL and topic == f"d2c/{SERIAL}/health" and not faults and len(payload) <= 1200,
              f"{what}: {len(payload)} bytes, as the client's schema says {faults or ''}")
        return report, at


def sees_nothing_else():
    return {topic for _, topic, _, _ in monitoring.reports()} == {f"d2c/{SERIAL}/health"} and cloud.count("register")


def held():
    check(cloud.answer("hold") == "sent", "registered, and held")
    wait_for(lambda: cloud.count("cfg/state"), "its configuration")
    check("health" in cloud.domains, "it has the domain `health`")
    first, at = monitoring.new(FIRST_S, "a held device's report")
    check(first["interval_s"] == 3600 and first["problems"] == [] and "app" not in first, "hourly, no problem, and no work, as its telemetry is off")
    check(sees_nothing_else(), "monitoring reads the reports, and can't read the other messages")

    cloud.configure({"interval_s": 300}, "health")
    wait_for(lambda: cloud.count("cfg/state") and cloud.domains["health"]["n"] == 1, "changed interval")
    check(cloud.ping() == "held", "held, it takes a new interval, but no command")
    cloud.decide("PUT", "released")
    check(cloud.answer("stored") == "sent", "released")
    cloud.configure({"enabled": True, "interval_s": 1})   # only now: a held device's client refuses its readings

    second, then = monitoring.new(300 + KEEP_ALIVE_S, "the next report")
    passed = (then - at).total_seconds()
    # It goes with a message as soon as it is due, or in place of a ping, up to half a keep-alive early or late.
    check(abs(passed - 300) <= KEEP_ALIVE_S / 2 + 5, f"{passed:.0f} s after the first, by the new interval")
    check(second["interval_s"] == 300 and second["uptime_s"] - first["uptime_s"] in range(int(passed) - 2, int(passed) + 3), "and it says so")
    telemetry = cloud.count("telemetry")
    check(second["app"]["done"] == second["app"]["expected"] and 0 <= telemetry - second["app"]["done"] <= 3,
          f"all its work is done: {second['app']}, and {telemetry} messages are stored")
    check(second["client"]["connects"] == first["client"]["connects"] and second["client"]["not_published"] == 0,
          "on one connection, and nothing was given up")


def trouble():
    """The device keeps its telemetry's configuration. So after a restart its work is due from the start."""
    cloud.decide("PUT", "released")
    check(cloud.answer("stored") == "sent", "registered and released")
    wait_for(lambda: cloud.count("cfg/state"), "its configuration")
    cloud.configure({"enabled": True, "interval_s": 1})
    wait_for(lambda: cloud.count("cfg/state") and cloud.domains["telemetry"]["n"] == 1, "changed configuration")
    cloud.answers = False
    check(cloud.send("maint", {"op": "restart", "id": "r-1"}) == "sent", "ordered to restart")
    cloud.new("register")
    before = len(monitoring.reports())
    end = time.monotonic() + FIRST_S
    while time.monotonic() < end:
        cloud.read()
        time.sleep(0.2)
    check(len(monitoring.reports()) == before and node.devices() == 1, f"it is connected, and without an answer it sends no report in {FIRST_S} s")

    cloud.answers = True
    check(cloud.answer("stored") == "sent", "its registration is answered")
    told, _ = monitoring.new(FIRST_S, "the report")
    check(told["uptime_s"] < 2 * FIRST_S + 10, "of the device that started again")
    # The report may go right after the answer. A client after 0.12.0 expects no work of itself before that.
    work = told.get("app", {"expected": 0, "done": 0})
    check([p["code"] for p in told["problems"]] == ["sensor_read"] and (0 < work["done"] < work["expected"] or work["expected"] < 3),
          f"its sensor fails, so not all its work is done: {work}")
    link, modem = told["link"], told["cellular"]
    check((link["type"], link["downs"]) == ("cellular", 3), "the network was lost three times")
    check((modem["registrations_lost"], modem["rejects"], modem["pdp_drops"], modem["modem_resets"]) == (1, {"15": 1}, 2, 1),
          "the network let it go once and refused it with cause 15, the data connection ended twice, and the modem started anew once")
    check(modem["last_loss"]["layer"] == "modem", "the last loss was the modem's own")


def flood():
    """The gateway passes 100 changes on, and the device takes 20 of those, since client 0.11.0. Here it takes the next after a minute."""
    cloud.decide("PUT", "released")
    check(cloud.answer("stored") == "sent", "registered and released")
    wait_for(lambda: cloud.count("cfg/state"), "its configuration")
    check((cloud.domains["telemetry"]["n"], cloud.domains["telemetry"]["e"]) == (0, 0), "never configured")
    service = {"Authorization": "Bearer " + (KEYS / "access/configure").read_text().strip()}

    def change(n, every_s, token):
        """Made for the state that the one before it leaves."""
        content = cbor({"enabled": True, "interval_s": every_s})
        message = {"v": 1, "domain": "telemetry", "schema": 1, "n": n, "expect": [n - 1, 0], "content": content}
        return node.publish("cfg/change", cbor(message), token)

    answers = [change(n, n % 2 + 4, service) for n in range(1, 131)]
    sent = answers.count("sent")
    check(sent in (100, 101) and answers == ["sent"] * 100 + answers[100:], f"of 130 changes, the gateway passes {sent} on")
    [alarm] = wait_for(lambda: node.ask("GET", "/alarms"), "an alarm")
    check((alarm["service"], alarm["cause"], alarm["held"]) == ("configure", "changes_to_one", False), f"and it says whose they are: {alarm}")
    wait_for(lambda: [e for e in log.events("recon.ignored") if e["recon_why"] == "too_often"], "the device drops some")

    done, told = threading.Event(), set()

    def ours():
        """As a back end does: the same again, until the device has it."""
        while not done.wait(2):
            told.add(change(21, 1, {"Authorization": "Bearer " + (KEYS / "access/everything").read_text().strip()}))
    threading.Thread(target=ours, daemon=True).start()
    report, _ = monitoring.new(FIRST_S, "the report")
    if not report["problems"]:                          # it went before the flood, and the next one goes 5 minutes after it
        report, _ = monitoring.new(330, "the next report")
    check([p["code"] for p in report["problems"]] == ["config_waits"], "it says that it takes no more changes")
    wait_for(lambda: cloud.count("cfg/state") and cloud.domains["telemetry"]["n"] == 21, "the right change", 100)
    done.set()
    check(told == {"sent"} and log.events("app.recon_applied")[-1]["every_ms"] == 1000, "which was sent again until it was taken")


log, node = Log(), Node(0)
wait_for(lambda: node.devices() is not None, "a node")
monitoring = Monitoring()
balance([node])
cloud = BackEnd(node)
cloud.answers = False                   # until the scenario does
wait_for(lambda: cloud.count("register"), "registration", 40)
cloud.answers = True
{"held": held, "trouble": trouble, "flood": flood}[sys.argv[1]]()
wait_for(lambda: log.events("health.sent"), "the device knows that its report arrived", 5)
check(not [e for e in log.events("conn.failed") if e["refusals"]], "it was never refused")
node.p.terminate()
