"""Strangers at the devices' port, which is open to the internet: docs/device-port.md. Each address is a stranger or a device of its own."""

import socket
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial

import pytest
from conftest import wait_for
from pki import certificate
from secure import call, device, is_closed, stats

STRANGER, HOME = "127.0.0.66", "127.0.0.7"


@pytest.fixture(scope="module")
def slow(start):
    """Takes 50 handshakes a second."""
    return start(4, HANDSHAKES="50")


def dial(g):
    return socket.create_connection(("127.0.0.1", g.mqtt), 1, (STRANGER, 0))


def hello():
    """The first message of a handshake: all that a stranger needs."""
    out = ssl.MemoryBIO()
    context = ssl.create_default_context()
    context.check_hostname = False
    tls = context.wrap_bio(ssl.MemoryBIO(), out)
    with pytest.raises(ssl.SSLWantReadError):
        tls.do_handshake()
    return out.read()


@contextmanager
def flood(g, says):
    """Opens connections without end from one address, each with these bytes, and keeps the last 1,000."""
    stop, held = threading.Event(), []

    def run():
        while not stop.is_set():
            try:
                held.append(dial(g))
                held[-1].sendall(says)
            except OSError:
                pass
            if len(held) > 1000:
                held.pop(0).close()
    thread = threading.Thread(target=run)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()
        for s in held:
            s.close()


def test_silent_strangers_shut_nobody_out(home, start):
    g = start(5, files=1024)
    silent = [dial(g) for _ in range(1100)]
    assert device(home, g, "PORT-1", HOME).code == 0
    assert call(g, "DELETE", "/released/PORT-1", "restrict")[0] == 200
    now = stats(g)
    assert now["unfinished"] <= 256 and now["unfinished_closed"] >= 800                         # a quarter of the files
    for s in silent:
        s.close()


def test_a_stranger_has_only_its_turn(home, slow):
    with flood(slow, hello()):
        time.sleep(3)
        start = time.monotonic()
        assert device(home, slow, "PORT-1", HOME).code == 0
        assert time.monotonic() - start < 1
        # Many devices behind one address, as a mobile operator has it
        for i in range(20):
            certificate(home, f"NAT-{i}", home_ca(home), [f"NAT-{i}"])
        start = time.monotonic()
        with ThreadPoolExecutor(20) as pool:
            assert {d.code for d in pool.map(lambda i: device(home, slow, f"NAT-{i}", HOME), range(20))} == {0}
        assert time.monotonic() - start < 3
        wait_for(lambda: stats(slow)["handshakes_refused"] > 0, what="end of the line")         # 8 seconds long


def home_ca(home):
    """What signs more devices: the CA in this directory."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    return (serialization.load_pem_private_key((home / "ca.key").read_bytes(), None),
            x509.load_pem_x509_certificate((home / "ca.pem").read_bytes()).subject)


def test_all_come_back_at_once(home, slow):
    """After a failure, each from its own address. The line has room for 400."""
    ca = home_ca(home)
    for i in range(300):
        certificate(home, f"BACK-{i}", ca, [f"BACK-{i}"])
    start = time.monotonic()
    with ThreadPoolExecutor(300) as pool:
        back = partial(device, home, slow, patience=10)
        devices = list(pool.map(lambda i: back(f"BACK-{i}", f"127.0.{i // 200 + 1}.{i % 200 + 1}"), range(300)))
    assert {d.code for d in devices} == {0}
    assert 5 < time.monotonic() - start < 9                                                     # at 50 a second
    for d in devices:
        d.s.close()


def test_a_certificate_alone_does_not_finish(home, start):
    """Nor does it get more time. And nothing is left when all are gone."""
    g = start(6)
    context = ssl.create_default_context(cafile=f"{home}/ca.pem")
    context.check_hostname = False
    context.load_cert_chain(f"{home}/PORT-2.pem", f"{home}/PORT-2.key")
    silent = [context.wrap_socket(dial(g)) for _ in range(5)] + [dial(g) for _ in range(5)]
    d = device(home, g, "PORT-1", HOME)
    assert stats(g)["unfinished"] == 10
    assert not any(is_closed(s) for s in silent)
    for s in silent:
        s.close()
    wait_for(lambda: stats(g)["unfinished"] == 0, what="end of all the unfinished")
    assert not is_closed(d.s) and stats(g)["devices"] == 1
