"""Certificates for the tests."""

import datetime as dt
import ipaddress

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.name import _ASN1Type
from cryptography.x509.oid import NameOID


def certificate(home, file, issuer=None, serials=(), together=False, address=None, dns=None, expired=False):
    """Writes home/file.pem and .key, and returns what can sign others. Without an issuer it is a CA.
    The common name is never the serial number, so that no test takes one for the other."""
    now = dt.datetime.now(dt.UTC)
    key = ec.generate_private_key(ec.SECP256R1())
    names = [x509.NameAttribute(NameOID.SERIAL_NUMBER, s, _ASN1Type.UTF8String) for s in serials]
    names = [x509.RelativeDistinguishedName(names)] if together else [x509.RelativeDistinguishedName([n]) for n in names]
    subject = x509.Name([x509.RelativeDistinguishedName([x509.NameAttribute(NameOID.COMMON_NAME, f"name of {file}"[:64])]), *names])
    signer, parent = issuer or (key, subject)
    builder = (x509.CertificateBuilder().subject_name(subject).issuer_name(parent).public_key(key.public_key())
               .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=2))
               .not_valid_after(now + dt.timedelta(days=-1 if expired else 1))
               .add_extension(x509.BasicConstraints(issuer is None, None), True)
               .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
               .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(signer.public_key()), False)
               .add_extension(x509.KeyUsage(issuer is not None, False, False, False, False, issuer is None, False, False, False), True))
    others = ([x509.IPAddress(ipaddress.ip_address(address))] if address else []) + ([x509.DNSName(dns)] if dns else [])
    if others:
        builder = builder.add_extension(x509.SubjectAlternativeName(others), False)
    cert = builder.sign(signer, hashes.SHA256())
    (home / f"{file}.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (home / f"{file}.key").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return key, subject
