"""What the tests about crazy devices share."""

import json
import threading
import time
import urllib.error

import pytest

FLOOD = {"slow_messages": 50, "hold_s": 2}


def flood(d, topic, seconds=60.0, body=b"x" * 100):
    """As fast as it can, in a thread, until the gateway or the test ends it."""
    def run():
        end = time.monotonic() + seconds
        try:
            while time.monotonic() < end:
                d.publish(topic, body)
        except OSError:
            pass
    d.s.settimeout(60)
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def alarms(node, name):
    """Its open ones, the oldest first."""
    return [a for a in node.get("/alarms") if a["client"] == name][::-1]


def causes(node, name):
    return [a["cause"] for a in alarms(node, name)]


def post(node, path, what, token="everything"):
    return node.call("POST", path, json.dumps(what).encode(), token)


def is_released(db, name):
    return bool(db.execute("SELECT 1 FROM released WHERE client_id = %s", (name,)).fetchall())


def conflict(node, name):
    with pytest.raises(urllib.error.HTTPError) as e:
        node.call("PUT", f"/released/{name}")
    return e.value.code == 409


def count(db, name, topic="%"):
    return db.execute("SELECT count(*) FROM message WHERE client_id = %s AND topic LIKE %s", (name, topic)).fetchone()[0]
