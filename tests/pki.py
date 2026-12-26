"""Certificates for the tests."""

import datetime as dt
import ipaddress

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.name import _ASN1Type
from cryptography.x509.oid import NameOID, ObjectIdentifier

KEYS = {"P-256": lambda: ec.generate_private_key(ec.SECP256R1()), "P-384": lambda: ec.generate_private_key(ec.SECP384R1()),
        "RSA-2048": lambda: rsa.generate_private_key(65537, 2048)}
NEVER = dt.datetime(9999, 12, 31, 23, 59, 59, tzinfo=dt.UTC)
# HardwareModuleName (RFC 4108): the maker's type 1.3.6.1.4.1.55555.1.1 and the serial number "HW-1"
HARDWARE = x509.OtherName(ObjectIdentifier("1.3.6.1.5.5.7.8.4"), bytes.fromhex("3012" "060a2b0601040183b2030101" "0404") + b"HW-1")


def certificate(home, file, issuer=None, serials=(), together=False, address=None, dns=None, expired=False, key="P-256", ca=None,
                factory=False, subject=None, digest=None):
    """Writes home/file.pem and .key, and returns what can sign others. Without an issuer it is a CA.
    The common name is never the serial number, so that no test takes one for the other.
    factory: as IEEE 802.1AR says that a maker does it, with no expiry and the hardware's name."""
    ca = issuer is None if ca is None else ca
    now = dt.datetime.now(dt.UTC)
    key = KEYS[key]()
    names = [x509.NameAttribute(NameOID.SERIAL_NUMBER, s, _ASN1Type.UTF8String) for s in serials]
    names = [x509.RelativeDistinguishedName(names)] if together else [x509.RelativeDistinguishedName([n]) for n in names]
    subject = subject or x509.Name(
        [x509.RelativeDistinguishedName([x509.NameAttribute(NameOID.COMMON_NAME, f"name of {file}"[:64])]), *names])
    signer, parent = issuer or (key, subject)
    until = NEVER if factory else now + dt.timedelta(days=-1 if expired else 1)
    builder = (x509.CertificateBuilder().subject_name(subject).issuer_name(parent).public_key(key.public_key())
               .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=2)).not_valid_after(until)
               .add_extension(x509.BasicConstraints(ca, None), True)
               .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
               .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(signer.public_key()), False)
               .add_extension(x509.KeyUsage(not ca, False, False, False, False, ca, False, False, False), True))
    others = ([x509.IPAddress(ipaddress.ip_address(address))] if address else []) + ([x509.DNSName(dns)] if dns else [])
    others += [HARDWARE] if factory and not ca else []
    if others:
        builder = builder.add_extension(x509.SubjectAlternativeName(others), False)
    p384 = isinstance(signer, ec.EllipticCurvePrivateKey) and signer.key_size == 384
    cert = builder.sign(signer, digest or (hashes.SHA384() if p384 else hashes.SHA256()))
    (home / f"{file}.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (home / f"{file}.key").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return key, subject
