"""What the tests about the will share."""

import mqtt as m
from conftest import Raw, wait_for

GOODBYE = m.packet(m.DISCONNECT)


def connect(node, name, topic="status", version=m.V5, keepalive=60, **about):
    d = Raw(node.mqtt, name, version, keepalive, will=m.will(f"d2c/{name}/{topic}", **about))
    assert d.code == 0
    return d


def is_gone(db, name, seconds=10):
    """Its row goes in the same transaction in which its will is stored. So whatever isn't there then, never comes."""
    wait_for(lambda: not db.execute("SELECT 1 FROM session WHERE client_id = %s", (name,)).fetchone(), seconds, f"end of {name}")


def messages(db, name):
    """In the order in which services get them."""
    rows = db.execute("SELECT topic, payload FROM message WHERE client_id = %s ORDER BY txid, id", (name,)).fetchall()
    return [(t.removeprefix(f"d2c/{name}/"), p) for t, p in rows]
