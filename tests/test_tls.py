"""Mutual TLS: the certificate says who the device is."""

import datetime as dt
import shutil
import signal
import socket
import ssl
import time

import mqtt as m
import pytest
from conftest import Gateway, Raw, wait_for

LONGEST = "AZaz09._:-" * 6 + "ABCD"           # 64 characters, all that are allowed
WRONG = {"none": [], "two": ["SN-1", "SN-2"], "twice the same": ["SN-1", "SN-1"], "65 characters": [LONGEST + "E"], "a slash": ["SN/1"],
         "a wildcard": ["SN+1"], "a space": ["SN 1"], "not ASCII": ["SN-é"]}


@pytest.fixture(scope="session")
def pki(tmp_path_factory):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.name import _ASN1Type
    from cryptography.x509.oid import NameOID
    home, now = tmp_path_factory.mktemp("pki"), dt.datetime.now(dt.UTC)

    def make(file, issuer=None, serials=(), together=False):
        """The common name is never the serial number, so that no test takes one for the other."""
        key = ec.generate_private_key(ec.SECP256R1())
        names = [x509.NameAttribute(NameOID.SERIAL_NUMBER, s, _ASN1Type.UTF8String) for s in serials]
        names = [x509.RelativeDistinguishedName(names)] if together else [x509.RelativeDistinguishedName([n]) for n in names]
        subject = x509.Name([x509.RelativeDistinguishedName([x509.NameAttribute(NameOID.COMMON_NAME, f"name of {file}"[:64])]), *names])
        signer, parent = issuer or (key, subject)
        cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(parent).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(hours=1))
                .not_valid_after(now + dt.timedelta(days=1))
                .add_extension(x509.BasicConstraints(issuer is None, None), True)
                .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
                .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(signer.public_key()), False)
                .add_extension(x509.KeyUsage(issuer is not None, False, False, False, False, issuer is None, False, False, False), True)
                .sign(signer, hashes.SHA256()))
        (home / f"{file}.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        (home / f"{file}.key").write_bytes(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        return key, subject
    ca = make("ca")
    make("server", ca)
    make("SN-1", ca, ["SN-1"])
    make("SN-3", ca, ["SN-3"])
    make("longest", ca, [LONGEST])
    for why, serials in WRONG.items():
        make(why, ca, serials)
    make("two together", ca, ["SN-1", "SN-2"], together=True)
    make("server2", ca)
    make("stranger", serials=["SN-1"])
    return home


PORT = 18890


@pytest.fixture(scope="module")
def cloud(pki, tmp_path_factory):
    home = tmp_path_factory.mktemp("tls")
    for kind in ("pem", "key"):
        shutil.copy(pki / f"server.{kind}", home)
    nodes = [Gateway(p, 18084 + i, TLS_CERT=f"{home}/server.pem", TLS_KEY=f"{home}/server.key", TLS_CLIENT_CA=f"{pki}/ca.pem")
             for i, p in enumerate((PORT, PORT + 1))]
    for serial in ("SN-1", "SN-3"):
        nodes[0].call("PUT", f"/released/{serial}")
    yield nodes, home
    for g in nodes:
        g.stop()


def dial(pki, cert, version=None):
    ctx = ssl.create_default_context(cafile=f"{pki}/ca.pem")
    ctx.check_hostname = False
    if version:
        ctx.maximum_version = version
    if cert:
        ctx.load_cert_chain(f"{pki}/{cert}.pem", f"{pki}/{cert}.key")
    return ctx.wrap_socket(socket.create_connection(("127.0.0.1", PORT), 5))


def device(pki, client_id, cert="SN-1"):
    d = Raw(PORT, connect=False, dial=lambda: dial(pki, cert))
    d.s.sendall(Raw.connect_packet(client_id))
    d.code = d.read()[2][1]
    return d


def test_the_certificate_is_the_identity(pki, cloud, stored):
    d = device(pki, "SN-1")
    assert d.code == 0
    d.publish("d2c/SN-1/x", b"x")
    stored("SN-1", 1)
    for g in cloud[0]:
        assert g.publish(("SN-1", "t", "x")) == ["sent"] and d.read()[0] == m.PUBLISH
    assert device(pki, "SN-2").code == 0x87              # another's name
    assert device(pki, "name of SN-1").code == 0x87      # its own common name, which isn't the identity
    assert device(pki, "").code == 0                     # none: the certificate's
    assert device(pki, LONGEST, "longest").code == 0


@pytest.mark.parametrize("version", [ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3], ids=["1.2", "1.3"])
@pytest.mark.parametrize("cert", [*WRONG, "two together"])
def test_a_certificate_without_one_good_serial_number_is_refused(pki, cloud, cert, version):
    """By an alert that says so: the real client then waits for minutes, not seconds."""
    with pytest.raises(ssl.SSLError, match="ALERT_ACCESS_DENIED"):
        s = dial(pki, cert, version)
        s.settimeout(1)
        s.recv(1)


@pytest.mark.parametrize("cert", [None, "stranger"])
def test_a_refused_certificate_is_told_so(pki, cloud, cert):
    with pytest.raises(ssl.SSLError, match="ALERT"):
        dial(pki, cert).recv(1)


def test_the_alert_reaches_a_slow_client(pki, cloud):
    """The real client writes its certificate, the proof of it and the rest one by one. The gateway refuses it after
    the first. Closing at once would reset the connection, and the client would take it for a bad network."""
    ctx = ssl.create_default_context(cafile=f"{pki}/ca.pem")
    ctx.check_hostname = False
    ctx.load_cert_chain(f"{pki}/stranger.pem", f"{pki}/stranger.key")
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    tls = ctx.wrap_bio(incoming, outgoing)
    with socket.create_connection(("127.0.0.1", PORT), 5) as s:
        while True:
            try:
                tls.do_handshake()
                break
            except ssl.SSLWantReadError:
                s.sendall(outgoing.read())
                incoming.write(s.recv(65536))
        rest = outgoing.read()
        while rest:                                                 # record by record
            size = 5 + int.from_bytes(rest[3:5])
            s.sendall(rest[:size])
            rest = rest[size:]
            time.sleep(0.05)
        incoming.write(s.recv(65536))
        with pytest.raises(ssl.SSLError, match="ALERT"):
            tls.read(1)


SIGNATURE = b"\r\n\r\n\0\r\nQUIT\n"


def header(name=b"SN-1", tls=7, verify=0, signature=SIGNATURE, command=0x21):
    ssl_part = bytes([tls]) + verify.to_bytes(4) + b"\x22" + len(name).to_bytes(2) + name
    rest = bytes(12) + b"\x20" + len(ssl_part).to_bytes(2) + ssl_part
    return signature + bytes([command, 0x11]) + len(rest).to_bytes(2) + rest


def test_the_identity_header():
    """Behind a load balancer that ends the TLS, its header is the identity."""
    g = Gateway(18834, 18086, PROXY_FROM="127.0.0.1")

    def answer(first, source="127.0.0.1"):
        d = Raw(g.mqtt, connect=False, dial=lambda: socket.create_connection(("127.0.0.1", g.mqtt), 5, (source, 0)))
        try:
            d.s.sendall(first + Raw.connect_packet("SN-1"))
        except OSError:
            return None
        got = d.read()
        return got and got[2][1]
    assert answer(header()) == 0                                    # as HAProxy writes it
    assert answer(header(), source="127.0.0.2") is None             # the same from elsewhere
    assert answer(b"") is None                                      # none
    for forged in (header(tls=1), header(tls=6), header(verify=20), header(name=b""), header(name=b"\xff"),
                   header(command=0x20), header(signature=b"x" * 12), header()[:40] + b"\xff" * 30):
        assert answer(forged) is None, forged
    g.stop()


def test_a_blocked_device(pki, cloud):
    a, b = cloud[0]
    d = device(pki, "SN-3", "SN-3")
    a.call("PUT", "/blocked/SN-3")
    start = time.monotonic()
    assert d.closed_with() == 0x98
    assert time.monotonic() - start < 4
    assert device(pki, "SN-3", "SN-3").code == 0x87                 # refused at CONNECT, not by TLS
    assert b.publish(("SN-3", "t", "x")) == ["offline"]
    b.call("DELETE", "/blocked/SN-3")
    assert device(pki, "SN-3", "SN-3").code == 0


def test_a_new_server_certificate_disconnects_nobody(pki, cloud):
    nodes, home = cloud
    old = device(pki, "SN-1")
    before = old.s.getpeercert()["serialNumber"]

    def serial():
        return device(pki, "SN-3", "SN-3").s.getpeercert()["serialNumber"]

    def replace(kind):
        shutil.copy(pki / f"server2.{kind}", home / f"server.{kind}")
        nodes[0].p.send_signal(signal.SIGHUP)
    replace("key")
    time.sleep(0.3)
    assert serial() == before                                       # half replaced: the old one stays
    replace("pem")
    wait_for(lambda: serial() != before, what="new certificate")
    assert nodes[0].publish(("SN-1", "t", "x")) == ["sent"] and old.read()[0] == m.PUBLISH


def test_silence_is_cut_off(cloud):
    s = socket.create_connection(("127.0.0.1", PORT), 5)            # never starts TLS
    s.settimeout(15)
    assert s.recv(1) == b""
