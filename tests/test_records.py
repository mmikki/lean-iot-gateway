"""The devices' port sends TLS records of at most 2 KB (T8 in docs/compatibility.md): a small device has room for no more."""

import json
import socket
import ssl

import mqtt as m
import pytest
from conftest import Gateway, Raw
from pki import certificate

PORT = 18893
MOST = 2048
SEALED = {"1.2": 24, "1.3": 17}         # what AES-GCM adds to a record: the nonce's part and the tag, or the kind and the tag
VERSIONS = {"1.2": ssl.TLSVersion.TLSv1_2, "1.3": ssl.TLSVersion.TLSv1_3}


@pytest.fixture(scope="module")
def cloud(tmp_path_factory):
    """Two gateways: one with a short certificate, and one that sends more certificates than fit in a record."""
    home = tmp_path_factory.mktemp("records")
    ca = certificate(home, "ca")
    certificate(home, "short", ca)
    certificate(home, "REC-1", ca, ["REC-1"])
    (home / "long.pem").write_text((home / "short.pem").read_text() + (home / "ca.pem").read_text() * 6)
    nodes = {chain: Gateway(PORT + i, 18095 + i, TLS_CERT=f"{home}/{chain}.pem", TLS_KEY=f"{home}/short.key", TLS_CLIENT_CA=f"{home}/ca.pem")
             for i, chain in enumerate(("short", "long"))}
    nodes["short"].call("PUT", "/released/REC-1")
    yield home, nodes
    for g in nodes.values():
        g.stop()


class Wire:
    """TLS by hand, to see each record that the gateway sends: `records` has their lengths, without the header."""

    def __init__(self, home, port, version):
        context = ssl.create_default_context(cafile=f"{home}/ca.pem")
        context.check_hostname = False
        context.minimum_version = context.maximum_version = VERSIONS[version]
        context.load_cert_chain(f"{home}/REC-1.pem", f"{home}/REC-1.key")
        self.incoming, self.outgoing, self.part, self.records = ssl.MemoryBIO(), ssl.MemoryBIO(), b"", []
        self.tls = context.wrap_bio(self.incoming, self.outgoing)
        self.s = socket.create_connection(("127.0.0.1", port), 5)
        self.settimeout, self.close = self.s.settimeout, self.s.close
        self.until_done(self.tls.do_handshake)

    def until_done(self, step, *what):
        while True:
            try:
                return step(*what)
            except ssl.SSLWantReadError:
                self.s.sendall(self.outgoing.read())
                data = self.s.recv(65536)
                assert data, "the gateway closed the connection"
                self.incoming.write(data)
                self.part += data
                while len(self.part) >= 5 and len(self.part) >= (end := 5 + int.from_bytes(self.part[3:5])):
                    self.records.append(end - 5)
                    self.part = self.part[end:]

    def sendall(self, data):
        self.tls.write(data)
        self.s.sendall(self.outgoing.read())

    def recv(self, size):
        return self.until_done(self.tls.read, size)


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("chain", ["short", "long"])
def test_no_record_is_larger(cloud, chain, version):
    home, nodes = cloud
    d = Raw(PORT, "REC-1", dial=lambda: Wire(home, nodes[chain].mqtt, version))
    assert d.code == 0
    handshake, largest = d.s.records[:], MOST + SEALED[version]
    assert max(handshake) <= largest, handshake
    if chain == "long":
        assert sum(handshake) > MOST * 1.5, handshake               # or it would prove nothing
    d.s.records.clear()

    # Small ones that wait are sent together, and that was one record.
    many = [f"{i:03}" + "x" * 700 for i in range(30)]
    assert nodes[chain].publish(*(("REC-1", "t", x) for x in many)) == ["sent"] * len(many)
    assert [d.read()[2][-703:] for _ in many] == [x.encode() for x in many]
    large = json.dumps(list(range(3000)))                           # about 17 KB: more than any record can have
    assert nodes[chain].publish(("REC-1", "t", large)) == ["sent"]
    kind, _, body = d.read()
    assert kind == m.PUBLISH and body.endswith(large.encode())
    assert max(d.s.records) == largest, d.s.records                 # full ones, so there are no more than needed
    d.s.close()
