"""The real client's will, on two gateway nodes: a service learns that the device is gone, and only then. scripts/check.sh real-client runs
it (MQTT-9 there, M13 in docs/compatibility.md)."""

import os
import signal
import time
from pathlib import Path

from cloud import BackEnd, Node, balance, check, processes, wait_for

a, b = nodes = Node(0), Node(1)
wait_for(lambda: all(n.devices() is not None for n in nodes), "two nodes")
balance(nodes)
cloud = BackEnd(b)
cloud.result = "stored"


def ends(sig):
    [p] = processes("iotc-ref")
    os.kill(p, sig)
    return p


def said():
    """What came, in order, as far as it is about coming and going."""
    cloud.read()
    return [k for k, _ in cloud.got if k in ("register", "status")]


wait_for(lambda: cloud.count("register"), "registration", 40)
cloud.decide("PUT", "released")
check(said() == ["register"] and a.devices() == 1, "it registered on the first node")

ends(signal.SIGKILL)
killed = time.monotonic()
cloud.new("status", 5)
check(cloud.got[-1] == ("status", b"offline"), f"killed: a service knows it after {time.monotonic() - killed:.1f} s")
cloud.new("register")
check(said() == ["register", "status", "register"], "and then that it is back")

ends(signal.SIGTERM)
wait_for(lambda: a.devices() == 0, "goodbye")
cloud.new("register")
check(said() == ["register", "status", "register", "register"], "stopped, it says goodbye, and no will is sent")

[p] = processes("iotc-ref")
starter = int(Path(f"/proc/{p}/stat").read_text().rsplit(")", 1)[1].split()[1])
os.kill(starter, signal.SIGSTOP)                        # or it would start it again
a.p.kill()
ends(signal.SIGKILL)
killed = time.monotonic()
cloud.new("status", 60)
check(cloud.got[-1] == ("status", b"offline"), f"gone together with its node: the other says it after {time.monotonic() - killed:.0f} s")
a.start()
wait_for(lambda: a.devices() is not None, "the first node again")
os.kill(starter, signal.SIGCONT)
cloud.new("register")
time.sleep(3)
check(said()[4:] == ["status", "register"], "and only once")
for n in nodes:
    n.p.terminate()
