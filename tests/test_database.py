"""The gateway talks only to the real database: S10 in docs/security.md. Whoever could pose as it would say who is released.
The database of this file has TLS, and changes its certificate."""

import os
import socket
import ssl
import subprocess
import urllib.error

import pytest
from conftest import Gateway, wait_for
from pki import certificate

NAME = "db.internal"        # what the gateway calls it. It listens on 127.0.0.1


@pytest.fixture(scope="module")
def home(tmp_path_factory):
    home = tmp_path_factory.mktemp("database")
    ca, strangers = certificate(home, "ca"), certificate(home, "strangers-ca")
    certificate(home, "good", ca, dns=NAME)
    certificate(home, "renewed", ca, dns=NAME)
    certificate(home, "stranger", strangers, dns=NAME)
    certificate(home, "other-name", ca, dns="other.internal")
    certificate(home, "address-only", ca, address="127.0.0.1")
    certificate(home, "no-name", ca)
    certificate(home, "expired", ca, dns=NAME, expired=True)
    return home


@pytest.fixture
def show(db, home):
    """show(NAME): from now on the database has this certificate. It writes the files itself, as they are in another container."""
    def seen():
        context = ssl._create_unverified_context()
        context.set_alpn_protocols(["postgresql"])
        try:
            with socket.create_connection(("127.0.0.1", 5432), 5) as s, context.wrap_socket(s) as t:
                return ssl.DER_cert_to_PEM_cert(t.getpeercert(True))
        except OSError:
            return None

    def show(name):
        for end in ("pem", "key"):
            text = (home / f"{name}.{end}").read_text().strip()
            db.execute(f"COPY (SELECT unnest(string_to_array('{text}', E'\\n'))) TO PROGRAM 'umask 077; cat > server.{end}'")
        for setting, value in (("ssl_cert_file", "server.pem"), ("ssl_key_file", "server.key"), ("ssl", "on")):
            db.execute(f"ALTER SYSTEM SET {setting} = '{value}'")
        db.execute("SELECT pg_reload_conf()")
        wait_for(lambda: seen() == (home / f"{name}.pem").read_text(), what="new certificate")
    return show


def dsn(home, user="postgres"):
    return f"host={NAME} hostaddr=127.0.0.1 user={user} dbname=postgres sslmode=verify-full sslrootcert={home}/ca.pem"


@pytest.mark.parametrize("insecure", ["", "yes"])       # tests may do without encryption, but no setting accepts a wrong certificate
@pytest.mark.parametrize("shown, why", [        # each wrong one differs from `good` in one way only
    ("good", None),
    ("stranger", "UnknownIssuer"),
    ("other-name", "not valid for name"),
    ("address-only", "not valid for name"),     # `host` counts, not where it connects to
    ("no-name", "not valid for name"),          # a common name isn't enough
    ("expired", "expired"),
])
def test_the_databases_certificate(show, home, shown, why, insecure):
    show(shown)
    r = subprocess.run(["lean-iot-gateway", "create-tables"], env={**os.environ, "DB": dsn(home), "INSECURE": insecure},
                       capture_output=True, text=True, timeout=10)
    if why is None:
        assert r.returncode == 0, r.stderr
    else:
        assert r.returncode != 0 and why in r.stderr, r.stderr
        assert r.stderr.count(why) == 1 and r.stderr.count("\n") == 1, r.stderr       # said once, on one line


@pytest.mark.parametrize("bad", ["password=se cret=1", "password='secret", "password=secret port=x", "password=secret secret"])
def test_no_password_in_an_error(bad):
    r = subprocess.run(["lean-iot-gateway", "create-tables"], env={**os.environ, "DB": f"host=127.0.0.1 user=x {bad}"},
                       capture_output=True, text=True, timeout=10)
    assert r.returncode != 0 and "cret" not in r.stderr, r.stderr


def test_a_false_database_later(show, home, db):
    """Each new connection is checked, not only the first. The right database is taken again without a restart, also with a new certificate."""
    show("good")
    g = Gateway(18838, 18088, DB=dsn(home, "node1"))
    mine = "FROM pg_stat_activity JOIN pg_stat_ssl USING (pid) WHERE usename = 'node1'"

    def answers():
        try:
            return g.get("/clients/x") == {"client": "x", "node": None}
        except urllib.error.HTTPError as e:
            assert e.code == 500
            return False

    try:
        assert answers()
        assert db.execute(f"SELECT bool_and(ssl) {mine}").fetchone() == (True,)
        show("stranger")
        db.execute(f"SELECT pg_terminate_backend(pid) {mine}")
        wait_for(lambda: not answers(), what="refusal")
        assert not any(answers() for _ in range(20))
        assert db.execute(f"SELECT count(*) {mine}").fetchone() == (0,)
        show("renewed")
        wait_for(answers, what="database")
    finally:
        g.stop()
