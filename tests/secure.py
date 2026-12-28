"""Talks to a gateway that has everything it asks for, from outside: the fixture `start` in conftest.py makes one."""

import json
import socket
import ssl

from conftest import TOKEN, Raw

HALF = b"POST /publish HTTP/1.1\r\nHost: x\r\n"


def tls(g, **options):
    s = socket.socket()
    for option, value in options.items():
        s.setsockopt(socket.SOL_SOCKET, getattr(socket, option), value)
    s.settimeout(5)
    s.connect(("127.0.0.1", g.http))
    return g.context.wrap_socket(s, server_hostname="127.0.0.1")


def request(method, path, token=None, body=b"", length=None):
    who = f"Authorization: Bearer {TOKEN[token]}\r\n" if token else ""
    return f"{method} {path} HTTP/1.1\r\nHost: x\r\n{who}Content-Length: {len(body) if length is None else length}\r\n\r\n".encode() + body


def answer(s):
    """The status and the body of one answer. The connection stays."""
    got = b""
    while b"\r\n\r\n" not in got:
        part = s.recv(65536)
        assert part, "closed without an answer"
        got += part
    head, body = got.split(b"\r\n\r\n", 1)
    length = next((int(x.split(b":")[1]) for x in head.split(b"\r\n") if x.lower().startswith(b"content-length:")), 0)
    while len(body) < length:
        body += s.recv(65536)
    return int(head.split()[1]), body


def ask(s, *what, **more):
    s.sendall(request(*what, **more))
    return answer(s)


def call(g, *what, **more):
    with tls(g) as s:
        return ask(s, *what, **more)


def stats(g):
    return json.loads(call(g, "GET", "/stats", "observe")[1])


def device(home, g, serial, address="127.0.0.1", patience=5):
    """From this address: all of 127.x.x.x is this computer."""
    def dial():
        context = ssl.create_default_context(cafile=f"{home}/ca.pem")
        context.check_hostname = False
        context.load_cert_chain(f"{home}/{serial}.pem", f"{home}/{serial}.key")
        return context.wrap_socket(socket.create_connection(("127.0.0.1", g.mqtt), patience, (address, 0)))
    return Raw(g.mqtt, serial, dial=dial)


def is_closed(s):
    s.setblocking(False)
    try:
        while s.recv(65536):
            pass
        return True
    except (ssl.SSLWantReadError, BlockingIOError):
        return False
    except OSError:
        return True
