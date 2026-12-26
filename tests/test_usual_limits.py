"""The limits as everybody gets them, with nothing made shorter. Alone, as it takes a minute."""

import time

from conftest import Raw, wait_for
from crazy import causes, count, flood


def test_the_usual_limits(qos1, db, name):
    """As everybody gets them, with nothing made shorter."""
    db.execute("INSERT INTO device_kind VALUES (%s, 'usual')", (name,))
    d = Raw(qos1.mqtt, name)
    start = time.monotonic()
    flood(d, f"d2c/{name}/x", 90)
    wait_for(lambda: causes(qos1, name) == ["flood"], 75, "hold")
    assert time.monotonic() - start > 55 and count(db, name) < 3_700
