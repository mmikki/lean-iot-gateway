"""What the tests need to write and read MQTT packets by hand."""

CONNECT, CONNACK, PUBLISH, PUBACK = 1, 2, 3, 4
SUBSCRIBE, SUBACK, UNSUBSCRIBE, UNSUBACK = 8, 9, 10, 11
PINGREQ, PINGRESP, DISCONNECT = 12, 13, 14
V311, V5 = 4, 5


def varint(n: int) -> bytes:
    out = bytearray()
    while True:
        n, low = divmod(n, 128)
        out.append(low | (128 if n else 0))
        if not n:
            return bytes(out)


def read_varint(data, at: int) -> tuple[int, int] | None:
    """The number at `at` and where it ends, or None if more bytes are needed."""
    value = 0
    for i in range(4):
        if at + i >= len(data):
            return None
        byte = data[at + i]
        value |= (byte & 127) << (7 * i)
        if byte < 128:
            return value, at + i + 1
    raise ValueError("length")


def string(s: str) -> bytes:
    b = s.encode()
    return len(b).to_bytes(2) + b


def packet(kind: int, body: bytes = b"", flags: int = 0) -> bytes:
    return bytes([kind << 4 | flags]) + varint(len(body)) + body


def write_publish(topic: str, payload: bytes, version: int) -> bytes:
    return packet(PUBLISH, string(topic) + (b"\0" if version == V5 else b"") + payload)
