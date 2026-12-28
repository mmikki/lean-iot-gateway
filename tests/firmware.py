"""The client's real reference firmware, on an emulated board, updates itself through the gateway: docs/firmware.md. scripts/check.sh firmware
runs it. Once while it is held, as its update may be its repair. Then released, and the service that answers goes away in the middle."""

import json
import os
import threading
import time

import psycopg
from cloud import KEYS, SERIAL, BackEnd, Log, Node, balance, check, wait_for

UPDATE_S = 120                  # to read it, restart, and be sure of it


class Service:
    """Answers the questions as docs/firmware.md says, with a database user and a right for that alone."""

    def __init__(self, node):
        self.node, self.away, self.asked, self.refused = node, False, [], 0
        self.ordered = None                                         # the version that the device shall take
        self.db = psycopg.connect(os.environ["NODE_DB"].replace("node1", "firmware1"), autocommit=True)
        self.token = {"Authorization": "Bearer " + (KEYS / "access/firmware").read_text().strip()}
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            taken = [] if self.away else self.db.execute("""DELETE FROM firmware_question WHERE client_id IN (
                SELECT client_id FROM firmware_question ORDER BY asked_at LIMIT 1000 FOR UPDATE SKIP LOCKED)
                RETURNING client_id, question""").fetchall()
            for client, question in taken:
                self.answer(client, json.loads(question))
            if not taken:
                time.sleep(0.02)

    def answer(self, client, q):
        if (client, q["version"]) != (SERIAL, self.ordered):
            self.refused += 1
            return
        piece = self.file(q["place"])[q["at"]:q["at"] + min(q["len"], 4096)]
        self.asked.append((q["place"], q["at"]))
        self.node.publish(f"fw/{q['version']}/{q['place']}/{q['at']}", piece, self.token)

    def file(self, place):
        return (KEYS / "releases" / self.ordered / {"A": "A.bin", "B": "B.bin"}[place]).read_bytes()


def update(version, ident, while_it_reads=lambda: None):
    """Orders it, and waits until the device says that it is sure of it."""
    service.ordered, service.asked = version, []
    started = time.monotonic()
    check(cloud.send("maint", {"op": "update", "id": ident, "version": version}) == "sent", f"ordered to take {version}")
    wait_for(lambda: len(service.asked) > 50, "its questions")
    while_it_reads()
    results = []

    def says():
        cloud.read()
        said = cloud.registration.get("app", {}).get("update", {})
        if said.get("id") == ident and said["result"] not in results:
            results.append(said["result"])
            print("        ", json.dumps(cloud.registration["app"]), flush=True)
        return "installed" in results
    wait_for(says, f"{version} installed", UPDATE_S)
    check(results[-2:] == ["trial", "installed"] and {*results[:-2]} <= {"installing"},
          f"on trial, then installed, in {time.monotonic() - started:.0f} s")
    places = {place for place, _ in service.asked}
    size = len(service.file(*places))
    check({at for _, at in service.asked} == set(range(0, size + 1, 512)),
          f"it read all {size} bytes for place {places}, with {len(service.asked)} questions")


def away():
    service.away = True
    time.sleep(1)
    before = len(service.asked)
    time.sleep(8)
    waiting = service.db.execute("SELECT count(*) FROM firmware_question").fetchone()[0]
    check(len(service.asked) == before and waiting == 1, "the service is away. The device asks again, and one question waits")
    service.away = False


log, node = Log(), Node(0)
wait_for(lambda: node.devices() is not None, "a node")
balance([node])
cloud, service = BackEnd(node), Service(node)
wait_for(lambda: cloud.count("register"), "registration", 60)
check(cloud.result == "hold", "registered, and held")

update("1.1.0", "u-1")
check(cloud.ping() == "held", "it is still held")

cloud.decide("PUT", "released")
check(cloud.answer("stored") == "sent", "released")
update("1.2.0", "u-2", away)

cloud.read()
kinds = {k for k, _ in cloud.got}
check("fw/get" not in kinds and "register" in kinds, f"no question is among the messages: {sorted(kinds)}")
check(node.ask("GET", "/alarms") == [] and service.refused == 0, "no alarm, and no question for anything else")
check(not [e for e in log.events("conn.failed") if e["refusals"]], "it was never refused")
node.p.terminate()
