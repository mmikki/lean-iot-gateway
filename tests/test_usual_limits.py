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
    wait_for(lambda: causes(qos1, name) == ["flood"], 85, "hold")
    took = time.monotonic() - start
    # 50 a second and one second's worth saved up, however late the hold comes on a busy computer. And 1 % for the clocks.
    assert took > 55 and count(db, name) <= 50 * (took + 1) * 1.01
