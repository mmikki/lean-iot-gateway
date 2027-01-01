# What lean-c-iot-client needs from this gateway

**A draft, of 1 January 2027,** for client **0.12.0**. It lists what the client needs from a server, what the
gateway does today, and which test must prove it. The gateway began as the proof of concept's
(`mqtt-server-poc`, commit `cf1cd0a`, which isn't public), unchanged.

**Sources:** the client's [cloud guide](https://github.com/mmikki/lean-c-iot-client/blob/v0.12.0/docs/cloud-guide.md),
[requirements](https://github.com/mmikki/lean-c-iot-client/blob/v0.12.0/docs/requirements.md) (names such as CONN-9),
[interoperability notes](https://github.com/mmikki/lean-c-iot-client/blob/v0.12.0/docs/cloud-interop.md) and its code. If they
disagree with this page, they are right.

## In short

**The basics work.** The real client registered with the Rust gateway over TLS 1.3, sent its first configuration
report, answered a command, and backed off as it should when it was blocked and when its certificate was refused.

**No big gap is left that we know of.** The tables below have the smaller ones, and what was never tried.

**Done since the proof of concept:**

- The identity is the certificate's serial number, no longer its common name ([T3](#tls-and-identity)).
- Every device is limited until the back end releases it ([A2 to A5](#what-a-device-may-do)).
- An overloaded gateway makes devices wait. It no longer refuses their messages, which lost them ([M8](#mqtt)).
- Each caller of the HTTP interface proves who it is, and has its own rights ([B5](#the-back-ends-interface)).

## How to read the tables

| Need | |
|---|---|
| **Must** | The first milestone: the client doesn't work, or isn't safe, without it |
| **Should** | An optional part of the client needs it, or it makes operation much easier |
| **No** | Left out on purpose. The reason is given |

| Today | What is known about the gateway |
|---|---|
| **Real client** | Seen with the real client: with 0.12.0 on 1 January 2027 in the scenarios of `scripts/check.sh`, and what they leave out, such as a refused certificate, with 0.6.0 on 26 December |
| **Tested** | It has an automatic test, with another client |
| **In code** | The code does it, or should. No test |
| **Partly**, **missing** | As it says |

| Test | The level that must prove it |
|---|---|
| **U** | Unit: Rust code alone, no network |
| **C** | Component: one real gateway and PostgreSQL, tested from outside |
| **A** | Application: the real client, several nodes, and faults |

## TLS and identity

| | The client needs | Need | Today | Test |
|---|---|---|---|---|
| T1 | TLS 1.2 and 1.3, ECDHE with AES-GCM (TLS-2, 3, 6) | Must | Real client: 1.3 in its usual build, 1.2 in the one with small records | C, A |
| T2 | A client certificate is required, and its chain checked against the manufacturers' CAs, several at once | Must | Tested, with three makers' CAs at once | C |
| T3 | **The identity is the subject's `serialNumber`:** 1 to 64 characters of `A-Z a-z 0-9 . _ : -`. Refuse a certificate with none or more than one (REG-2) | Must | Real client, with a common name that differs. Refused with an alert (`access_denied`) | U, C, A |
| T4 | Device certificates as IEEE 802.1AR allows (ID-5, 7): keys P-256, P-384 and RSA-2048, no expiry (`99991231235959Z`), a hardware module name in `subjectAltName`, no extended key usage | Must | Tested: each kind of key, signed by each kind of CA, with TLS 1.2 and 1.3. Real client: P-256 only | C |
| T5 | Intermediate CA certificates sent by the device are used (ID-6). Without them, or if another device signed the certificate, it is refused | Must | Tested, with up to two. The client itself doesn't yet promise to send them | C |
| T6 | A refused certificate gets a TLS alert, never only a closed connection. Then the device waits minutes, not seconds: 5 to 10 at first, and longer each time (CONN-10) | Must | Real client. Only alerts that the client takes for a refusal: tested, for ten kinds of bad certificate chain | C, A |
| T7 | A new server certificate and key without ending connections. The client doesn't check revocation, so they should live for weeks (TLS-11) | Must | Tested | C |
| T8 | Small TLS records, if the client was built to ask for them (TLS-9, off by default, TLS 1.2) | Should | Every device gets records of at most 2 KB, whether it asks or not. Real client, built so: 14 KB sent at once. The records' lengths: tested, with 1.2 and 1.3. [The certificates must be small too](running.md#2-the-certificates) | C, A |
| T9 | A device that asks for an ALPN name on port 443 gets a connection (CONN-7) | Should | Real client, with its AWS profile: no other asks. Any name is ignored, and the answer has none: tested, with 1.2 and 1.3. [How to use port 443](running.md#port-443) | C, A |
| T10 | TLS session resumption | No | The client doesn't resume (TLS-10) | |

## What a device may do

| | The client needs | Need | Today | Test |
|---|---|---|---|---|
| A1 | The client ID must be the certificate's identity, or the connection is refused (0x87) | Must | Tested | C |
| A2 | **A device is limited until released** (CLOUD-7). Limited, it may publish only `register`, `cfg/...`, `fw/get` and `health` below `d2c/{serial}/`. `health` is [new in client 0.7.0](#decided). Anything else is acknowledged, dropped and counted, not refused ([why](#decided)) | Must | Real client. That anything else is dropped: tested | U, C, A |
| A3 | A limited device receives only `register/ack`, `cfg/...`, `maint` and `fw/...` below `c2d/{serial}/`. Another message isn't sent, and its sender is told `held` | Must | Real client: the registration's answer, and `held`. The rest: tested | U, C, A |
| A4 | It may subscribe to everything below `c2d/{serial}/` in both states, so its release needs no new subscription | Must | Real client | C |
| A5 | Release and hold apply to a connected device, on whichever node, without ending the connection. A release counts from the moment the back end has its answer, a hold within about 2 seconds | Must | Real client on one node. On another node: tested | C, A |
| A6 | Released, it may use everything below its own `d2c/{serial}/` and `c2d/{serial}/`, and nothing else: refused with 0x87 | Must | Tested | C |
| A7 | Shut out: refused at CONNACK (0x87). If connected, ended with 0x98, which the client doesn't take as a refusal (CONN-9) | Must | Real client. Ending the connection takes up to about 2 seconds | C, A |
| A8 | Many devices held, released or shut out in batches, so that they don't all come back in the same second | Should | Up to 1,000 in one call: tested. The caller chooses the groups and the time between them | C, A |
| A9 | Revocation lists (CRL, OCSP) | No | Shutting out does the same, and can be undone. The cloud guide wants revocation only for stolen keys | |

## MQTT

| | The client needs | Need | Today | Test |
|---|---|---|---|---|
| M1 | MQTT 5: CONNECT, PUBLISH, SUBSCRIBE, UNSUBSCRIBE, PINGREQ and DISCONNECT, with reason codes | Must | Real client. UNSUBSCRIBE: tested | U, C, A |
| M2 | MQTT 3.1.1, which the client has as a build option (MQTT-2) | Should | Tested with paho. That build of the client: never tried | C, A |
| M3 | CONNACK announces what is missing: no retained messages, no shared subscriptions, session expiry 0, the largest packet | Must | Tested | C |
| M4 | **QoS 1 up:** PUBACK only once the message is stored | Must | Real client | C, A |
| M5 | A kept session may be asked for, and the answer is always "no session". The client then subscribes again, and sends its unacknowledged messages again (MQTT-6), since release 0.8.0 only after `stored` (REG-8). With a clean session, it reports them as lost | Must | Real client: two replies under way are sent again. With a clean session it reports them as perhaps lost, and goes on | C, A |
| M6 | QoS 1 subscriptions are granted QoS 0. The client accepts that | Must | Real client | C, A |
| M7 | The keep-alive the client asks for, at most 20 minutes. The gateway only ever shortens it, and since release 0.12.0 the client takes nothing else (CONN-2). Silence for 1.5 times that ends the connection (0x8D) | Must | Tested | C |
| M8 | **When overloaded, no final answer to a message.** 0x97 loses it. Hold back the PUBACK and read less, or end the connection with "server busy" (0x89), after which the client soon tries again | Must | It stops reading while its buffer is full ([how](#decided)): tested. Real client: the database takes nothing for a minute, and nothing is lost, also when another device has filled the buffer | U, C, A |
| M9 | A shutdown or a lost node says 0x8B where it can, so devices return at their normal pace | Must | Tested | C, A |
| M10 | A newer connection of the same device ends the older one (0x8E), also on another node | Must | Tested | C, A |
| M11 | Nothing larger than the device's Maximum Packet Size (1,024 bytes by default) is sent. The sender is told `too_large` | Must | Tested | U, C |
| M12 | Message expiry, content type and payload format are passed on in both directions ([how](messages.md#type-text-and-time)). The forwarder uses them (FWD-13) | Should | Real client, as a forwarder with a broker of its own. Hostile ones: tested | U, C, A |
| M13 | The will (MQTT-9) becomes a message when the device is gone without a goodbye ([when, and when not](messages.md#when-a-device-is-gone)) | Should | Real client: killed, stopped, and lost together with its node. Hostile ones, and a goodbye that doesn't wait for our answers: tested | U, C, A |
| M14 | Retained messages | No | Announced in CONNACK. The forwarder then holds retained QoS 1 messages back, so its rules mustn't ask for retain | |
| M15 | Stored sessions, and QoS 1 to the device | No | The cloud guide says to expect a reply to each command and send again, and to send none before `stored`. So a queue isn't needed | |
| M16 | QoS 2, topic aliases, shared subscriptions, moving a device to another server | No | The client never uses them, and never follows a server reference (CONN-11) | |

## The back end's interface

The client talks to a back end *through* the gateway. The gateway must carry all of this, but not understand it.

| | The back end needs | Need | Today | Test |
|---|---|---|---|---|
| B1 | Every stored message, with the topic's checked serial number and any bytes: registrations are JSON, configuration is CBOR | Must | Real client: both arrived. [The interface](messages.md) is `GET /inbox`: tested | C, A |
| B2 | To learn of new messages in well under a second, miss none after a restart, and not get slower as messages pile up | Must | Tested: soon, in order, after a restart, among 200,000 messages, and a service that was away too long learns it | C, A |
| B3 | To send to a device, and be told `sent`, `offline`, `too_large`, `congested` or `unknown`. `sent` doesn't mean that it arrived | Must | `held` too: A3. And `too_many`: B8. Real client: `sent` and `held`. The others: tested | C |
| B4 | To hold, release, shut out and let in a device: `PUT` and `DELETE` on `/released/{client}` and `/blocked/{client}`. Let in again, it is limited until it is released | Must | Real client, but not letting it in again. That: tested | C |
| B5 | **Different authority** for sending configuration, sending maintenance and releasing a device. So authentication, with separate rights for each: [the design](security.md#who-may-do-what) | Must | Tested: eleven rights, a token for each caller ([how](running.md#3-the-tokens)) | U, C |
| B6 | Firmware in pieces: about 20 questions a second from each device, 512 bytes each (`fw/get`). They needn't be stored | Should | The client's real firmware, on an emulated board, also while it is held. They wait in [a table of their own](firmware.md) | U, C, A |
| B7 | What monitoring needs: refused publishes, taken-over connections, frequent reconnects, for each device (CLOUD-6) | Should | Devices that send too much or connect again and again: an alarm for each, tested ([how](limits.md)). Refused publishes: totals only, for each node | C |
| B8 | A limit on how many commands and orders each service sends, to one device and to all of them. New in client 0.10.0's [cloud guide](https://github.com/mmikki/lean-c-iot-client/blob/v0.12.0/docs/cloud-guide.md). On changes of the configuration too: the guide asks for that since release 0.12.0 | Must | Tested ([how](limits.md#when-a-service-sends-too-much)), with an alarm that names the service. Real client, flooded with changes: it says so, and the right one arrives by itself. A limit for each user is the service's own work | U, C, A |

## What the back end must do itself

Not the gateway's work, but nothing works without it. The first milestone needs a small one for the tests. lean-iot-cloud-demo has
a whole one, and a [list of these duties](https://github.com/mmikki/lean-iot-cloud-demo/blob/main/docs/duties.md) with its tests.

- **Registration:** store, then answer `stored`, `hold` or `refused`, with the same `req`. The device asks again until `stored`.
  Release the device in the gateway first, and only then answer `stored`.
- **Configuration:** store reports, acknowledge them, and send what differs, within the limits the device announced. Change a domain only so often, and show your operator
  what a device hasn't taken yet: since release 0.11.0 it takes 20 changes of a domain at once and then one each 10 minutes, and drops one too many without an answer.
  Its health report then has the problem `config_waits`. [The gateway's limit](limits.md#changes-of-the-configuration) is higher, as it can't tell the domains apart.
- **Commands:** only after `stored`, each with an ID and an expiry, and again with the same ID if no reply comes. Send one device at most two at a time: since release 0.10.0
  the reference applications drop a third without an answer while two replies wait for their acknowledgement, also just after a reconnect. Limit what each user can send, and
  raise an alarm when a device refuses some as too many (`too_often`, or `commands_refused` in its health report): the gateway doesn't read the replies.
- **Maintenance, firmware pieces,** and the answer to devices that ask whether they are still heard (`check`).

## The first milestone's test

**Passed on 26 December 2026** with client 0.6.0, on 31 December with 0.11.0, and on 1 January 2027 with 0.12.0: [tests/milestone.py](../tests/milestone.py), run by `scripts/check.sh real-client`. In step 7 the device is
turned off and on, instead of waiting for those minutes.

One run with the real client, on two gateway nodes, with certificates whose common name and serial number **differ**:

1. A new device connects, registers, and is held. It takes its configuration and an order to restart, but no command, and can't publish telemetry.
2. It is released. Telemetry flows, and it answers a command.
3. Its node is killed, with messages that it hasn't stored yet. It connects to the other node, registers again, and no acknowledged message is lost.
4. The database is away for a minute. No QoS 1 message is lost, and no device waits longer than its normal retry.
5. Its node is killed again, with messages that aren't acknowledged, and it is held before it is back. It keeps them, and sends them after its release. New in client 0.8.0.
6. It is held again while connected, and stops at once. Then it is shut out, and waits minutes before it tries again.
7. It is let in again, limited. It is released, and works.

Every "must" above has its own test besides. The client's version is pinned in `scripts/check.sh`, by its commit. A new client
release moves the pin together with this page. Every week GitHub tests
with its latest code too ([weekly.yml](../.github/workflows/weekly.yml)), and opens an issue if that fails.

## Decided

- **An old message from a held device** (26 December 2026) is acknowledged, dropped and counted (`up_held`). A client up to release 0.7.0 sends a QoS 1
  message that was under way when its connection broke again *before* the cloud has answered the new registration, when the device may already be held. The message is lost,
  and the device believes that it arrived. Refusing it (0x87) would lose it too, and could make the
  client wait for minutes at its next disconnection. The gateway can't tell an old message from a new one, so this goes for all of them.
  **Since release 0.8.0 the client waits for `stored`,** and nothing is lost this way. What was on its way at the moment of the hold still is.
- **A limited device may also publish `health`** (26 December 2026), [a report on how it is](health.md). It was this project's addition. The client's
  [cloud guide](https://github.com/mmikki/lean-c-iot-client/blob/v0.12.0/docs/cloud-guide.md) allows it since release 0.7.0, which also sends the report.
  With a broker set up by the guide of 0.6.0, that report is refused while the device is held. This gateway takes it, [tested with the real client](health.md#11-what-is-next).
- **The back end reads messages from the database** (26 December 2026), in [a view](messages.md) whose columns stay. The gateway must store each message
  before it acknowledges it anyway, so another interface would cost more and save nothing. It ties the back end to PostgreSQL.
- **The gateway ends the TLS itself** (26 December 2026). Behind a load balancer that ends it, the identity came in a header with the common name,
  not the serial number (T3), and whoever reached the gateway past the load balancer could claim any. The proof of concept still has that way.
- **A hold may take about 2 seconds** (26 December 2026), as shutting out does. Each node asks the database that often. A release can't
  wait: the back end then answers `stored`, and the device sends at once. So a node asks the database before it drops or holds back anything.

- **When overloaded, the gateway stops reading** (26 December 2026). Messages wait for the database in a buffer, `BUFFER_MB`, 64 MB for each
  node. When it is full, a node doesn't read from a device that has sent another message until there is room. The way down stays open. If it
  lasts, the device gets no answer to its keep-alive or its messages, connects again and sends them again. Disconnecting them (0x89) would
  bring thousands back at the worst moment. Besides the buffer, each waiting connection holds at most about one message, 128 KB.
- **Where the will differs from MQTT** (30 December 2026). A device that is back on a new connection before the gateway has said that it is gone is not gone: its older connection's will isn't stored, though MQTT asks for it. "Offline" could
  otherwise be the last word about a device that is there. And a will that the gateway can't take never keeps a device out: one for a topic that isn't its own, or of more than 1 KB, is left out and counted. One with a higher QoS than `MAX_QOS`, or
  retained, is stored like any other, though MQTT asks for a refusal: a refused device might stay away for hours, and services get the message the same way in any case.

## Questions to decide

1. **MQTT 3.1.1** (M2): it can't say why something is refused, which complicates every rule here.
   **Suggestion:** keep the code, but leave it out of the first milestone.
2. **The simple configuration model,** kept for teaching. It needs `config/...` topics in A2 and A3 too.
   **Suggestion:** leave it out.
