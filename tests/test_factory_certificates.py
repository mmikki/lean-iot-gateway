"""Certificates as makers put them into devices (IEEE 802.1AR): T2, T4 and T5 in docs/compatibility.md."""

import socket
import ssl
import subprocess
from functools import partial

import pytest
from conftest import Gateway, Raw
from cryptography.hazmat.primitives import hashes
from pki import KEYS, certificate

PORT = 18892
VERSIONS = {"1.2": ssl.TLSVersion.TLSv1_2, "1.3": ssl.TLSVersion.TLSv1_3}
GOOD = {        # which certificates the device sends, its own first
    "one CA between": ("below", "ca"),
    "two CAs between": ("below2", "ca2", "ca"),
    "in the wrong order": ("below2", "ca", "ca2"),
    "with the root": ("below", "ca", "P-256"),
    "with one that has nothing to do with it": ("below", "strangers-ca", "ca"),
    "only the CA between is trusted": ("trusted-below",),
}
# The alerts that the client takes for a refusal, and then waits for minutes (iotc_transport_alert_refuses in 0.11.0).
REFUSED = "ALERT_(HANDSHAKE_FAILURE|BAD_CERTIFICATE|UNSUPPORTED_CERT|CERTIFICATE_(REVOKED|EXPIRED|UNKNOWN)|UNKNOWN_CA|ACCESS_DENIED)"
BAD = {
    "the CA between is missing": (("below",), "UNKNOWN_CA"),
    "one of two is missing": (("below2", "ca2"), "UNKNOWN_CA"),
    "another maker's": (("strange", "strangers-ca"), "UNKNOWN_CA"),
    "another maker's with its root": (("strange", "strangers-ca", "strangers"), "UNKNOWN_CA"),
    "a CA of the same name with another key": (("forged", "false-ca"), REFUSED),
    "the same, sent with the real CA": (("forged", "ca"), REFUSED),
    "a kind of signature that the gateway doesn't know": (("odd",), REFUSED),
    "the CA between has expired": (("below-old", "old-ca"), "EXPIRED"),
    "signed by another device": (("by-device", "below"), REFUSED),            # or each device could make more devices
    "signed by another device, sent with the CA": (("by-device", "below", "ca"), REFUSED),
}


@pytest.fixture(scope="module")
def home(nodes, tmp_path_factory):
    home = tmp_path_factory.mktemp("factory")
    make = partial(certificate, home, factory=True)
    roots = {kind: make(kind, key=kind) for kind in KEYS}
    for kind in KEYS:
        for root in KEYS:
            make(f"{kind}-by-{root}", roots[root], [f"{kind}-by-{root}"], key=kind)
    root, strangers = roots["P-256"], make("strangers")
    ca = make("ca", root, ca=True)
    ca2 = make("ca2", ca, ca=True, key="P-384")
    device = make("below", ca, ["below"])
    make("below2", ca2, ["below2"])
    make("strange", make("strangers-ca", strangers, ca=True), ["strange"])
    make("forged", make("false-ca", strangers, ca=True, subject=ca[1]), ["forged"])
    make("below-old", certificate(home, "old-ca", root, ca=True, expired=True), ["below-old"])
    make("odd", root, ["odd"], digest=hashes.SHA224())
    make("by-device", device, ["by-device"])
    make("trusted-below", make("trusted-ca", strangers, ca=True), ["trusted-below"])
    certificate(home, "server", root)
    (home / "makers.pem").write_text("".join((home / f"{x}.pem").read_text() for x in [*KEYS, "trusted-ca"]))
    g = Gateway(PORT, 18094, TLS_CERT=f"{home}/server.pem", TLS_KEY=f"{home}/server.key", TLS_CLIENT_CA=f"{home}/makers.pem")
    yield home
    g.stop()


def dial(home, chain, version):
    context = ssl.create_default_context(cafile=f"{home}/P-256.pem")
    context.check_hostname = False
    context.minimum_version = context.maximum_version = VERSIONS[version]
    file = home / f"{'+'.join(chain)}.chain"
    file.write_text("".join((home / f"{x}.pem").read_text() for x in chain))
    context.load_cert_chain(file, home / f"{chain[0]}.key")
    return context.wrap_socket(socket.create_connection(("127.0.0.1", PORT), 5))


def connects(home, chain, version):
    """With the certificate's serial number as its client ID, and no other."""
    codes = []
    for client in (chain[0], "somebody-else"):
        d = Raw(PORT, client, dial=lambda: dial(home, chain, version))
        assert d.s.version() == f"TLSv{version}"
        codes.append(d.code)
        d.s.close()
    return codes == [0, 0x87]


def test_the_certificates_are_what_they_should_be(home):
    """Or the others would prove nothing."""
    text = subprocess.run(["openssl", "x509", "-in", home / "RSA-2048-by-P-384.pem", "-noout", "-text"], capture_output=True, text=True).stdout
    for part in ("Not After : Dec 31 23:59:59 9999 GMT", "rsaEncryption", "2048 bit", "ecdsa-with-SHA384", "Subject Alternative Name",
                 "serialNumber=RSA-2048-by-P-384", "Digital Signature"):
        assert part in text, (part, text)
    assert "Extended Key Usage" not in text
    der = ssl.PEM_cert_to_DER_cert((home / "RSA-2048-by-P-384.pem").read_text())
    assert bytes.fromhex("06082b06010505070804") in der and b"\x04\x04HW-1" in der         # the hardware's name


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("root", KEYS)
@pytest.mark.parametrize("kind", KEYS)
def test_each_kind_of_key(home, kind, root, version):
    """The device's and its maker's. Three makers are trusted at once."""
    assert connects(home, [f"{kind}-by-{root}"], version)


def test_the_older_rsa_signature(home):
    """With TLS 1.2 a device may sign as PKCS #1 v1.5 says. Python's own client never does."""
    name = home / "RSA-2048-by-RSA-2048"
    r = subprocess.run(["openssl", "s_client", "-connect", f"127.0.0.1:{PORT}", "-tls1_2", "-cert", f"{name}.pem", "-key", f"{name}.key",
                        "-sigalgs", "RSA+SHA256:ECDSA+SHA256", "-state"],
                       input="", capture_output=True, text=True, timeout=10)
    assert "TLS write certificate verify" in r.stderr and "TLS read finished" in r.stderr, r.stderr
    assert "alert read" not in r.stderr, r.stderr


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("chain", GOOD)
def test_a_chain(home, chain, version):
    assert connects(home, GOOD[chain], version)


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("chain", BAD)
def test_a_bad_chain_is_told_so(home, chain, version):
    """By an alert that the real client takes for a refusal: it then waits for minutes, not seconds."""
    names, why = BAD[chain]
    with pytest.raises(ssl.SSLError, match=why):
        s = dial(home, names, version)
        s.settimeout(2)
        s.recv(1)
