# Security policy

**Not ready for production.** There is no release yet. What is built and what is missing is listed openly in
[docs/security.md](docs/security.md#what-is-built-and-what-isnt); a gap that stands there is no secret.

## Reporting a vulnerability

Please report vulnerabilities privately, through GitHub's private vulnerability reporting: on the repository's **Security** tab,
choose **Report a vulnerability**. Don't open a public issue for one.

Say which commit is affected, how to reproduce it, and what an attacker gains. You'll get an answer within 14 days. Once a fix is in,
the advisory is published with credit to you, unless you'd rather not be named.

A fault in the client in the device belongs to
[lean-c-iot-client](https://github.com/mmikki/lean-c-iot-client/security). If you aren't sure which of the two it is, report it here.

## What is supported

Only the latest commit of the default branch. Fixes go there.

## The packages it uses

Their versions and checksums are fixed: [Cargo.lock](Cargo.lock), [tests/requirements.txt](tests/requirements.txt) and the images in
the [Containerfile](Containerfile). Each change is checked for known faults (`scripts/check.sh vulnerabilities`), and Dependabot
proposes updates once a week.
