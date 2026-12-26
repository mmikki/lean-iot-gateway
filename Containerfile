# For the checks (scripts/check.sh). Every image has a version and its checksum, so that this builds the same later.

FROM docker.io/library/rust:1.100.1-bookworm@sha256:ee8a3230f0354f37138a93947f3e75893448215e160623e125340aa2da114b1d AS rust
RUN rustup component add rustfmt clippy
WORKDIR /src
COPY Cargo.toml Cargo.lock rustfmt.toml schema.sql ./
COPY src/ src/
COPY tests/packets.json tests/
RUN --mount=type=cache,target=/usr/local/cargo/registry --mount=type=cache,target=/target \
    export CARGO_TARGET_DIR=/target && cargo build --release --locked && mkdir /out && cp /target/release/lean-iot-gateway /out/ && \
    cp "$(cargo test --release --locked --no-run 2>&1 | sed -n 's/.*Executable.*(\(.*\))/\1/p')" /unit-tests

# The gateway and the tests from outside.
FROM docker.io/library/python:3.13.18-slim-trixie@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f AS tests
COPY tests/requirements.txt /tmp/
RUN pip install --no-cache-dir --root-user-action=ignore -r /tmp/requirements.txt
# For tests/test_protocol.py: version 0.19.1, by its commit.
RUN pip install --no-cache-dir --root-user-action=ignore --no-deps \
    https://github.com/mmikki/tiny-test-harness/archive/4a28edbb7ef4ba12206110b07fd120b58ca94ad18d47541fd5bf05828122b6f1.tar.gz && \
    pip uninstall -y -q --root-user-action=ignore pip       # nothing here needs it, and it has faults of its own to keep updated
WORKDIR /app
COPY --from=rust /out/ /usr/local/bin/
COPY tests/ tests/
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
CMD ["lean-iot-gateway"]
