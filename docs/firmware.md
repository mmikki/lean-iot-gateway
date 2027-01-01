# Firmware in pieces

**Status:** decided and built on 28 December 2026, and tried with the client's reference firmware on an emulated board. It is about need
[B6](compatibility.md#the-back-ends-interface): what the gateway does with a device's questions for its new software.

## In short

- **A question waits in a small table of its own,** with one row for each device. The firmware service takes the row away and answers. Nothing piles up.
- **Before, every question was stored for a week,** like telemetry, and nobody needs it after a second. Updating 100,000 devices would have left 39 million of them.
- **A held device can be updated too.** The update may be its repair.
- **A fast update is slowed down, but no longer [taken for a flood](#a-fast-update-is-no-flood).**

## What a device asks

lean-c-iot-client's reference firmware reads an update over its MQTT connection, one piece at a time
([its design](https://github.com/mmikki/lean-c-iot-client/blob/v0.12.0/docs/api-design.md), section 40.4). Its Linux application uses HTTPS instead, and never asks the gateway.

```text
d2c/{serial}/fw/get               {"version":"1.3.0","place":"B","at":65536,"len":512}
c2d/{serial}/fw/1.3.0/B/65536     the bytes, and nothing else
```

Three of its rules make this easy:

- **One question at a time.** So for each device only the newest matters.
- **No answer? It asks again,** after 5 seconds, then after twice as long each time, up to a minute. So a lost question does no harm.
- **The signature decides** whether the software is right. So a wrong piece wastes time, but can't be installed.

## What it cost to store them

Until this change, the service that has the files found the questions among [all other messages](messages.md), and answered with `POST /publish`.
Measured on a laptop on 28 December 2026, with simulated devices and a simple service that looks every 20 ms:

| Devices at once, 20 questions a second each | Answers a second | Half within | 99% within |
|---|---|---|---|
| 1 | 20 | 13 ms | 22 ms |
| 50 | 1,000 | 10 ms | 22 ms |
| 150 | 2,991 | 10 ms | 23 ms |

**Speed was no problem. Space was one,** at about 250 bytes in the table and 360 in the database's log for each question. Calculated from that, for software of 200 KB,
which is 391 questions:

| Devices updated | Questions stored | In the table, for a week | In the log |
|---|---|---|---|
| 1,000 | 0.4 million | 0.1 GB | 0.1 GB |
| 100,000 | 39 million | 10 GB | 14 GB |

- **For a quiet fleet that is a lot.** Devices that send one message an hour need 16 days to send as many as one update does.
- **It would have set off a false alarm.** The gateway warns when a day's messages take twice as much as on the largest day before, and more than 1 GB ([`growth`](limits.md#5-many-at-once)).
  Updating 100,000 devices in a few days does that. An alarm that comes with every update is soon ignored.
- **Every other service read past them,** as all read the same messages.
- **The firmware service could read everything** that devices send, though it is the one that [meets the most hostile input](security.md#programs).

## The table for questions

```mermaid
sequenceDiagram
    participant D as Device
    participant G as Gateway
    participant Q as Table firmware_question
    participant F as Firmware service
    D->>G: fw/get: 1.3.0, B, from 512
    G->>Q: this device's row, new or replaced
    F->>G: POST /firmware/questions
    G->>Q: take the waiting rows away
    G->>F: the questions
    F->>F: may this device have it? read the piece
    F->>G: POST /publish: fw/1.3.0/B/512
    G->>D: 512 bytes
```

**A table `firmware_question`,** with the device, the question and the time. The gateway writes `fw/get` there, and not into `message`.

- **One row for each device.** A newer question replaces an older one. So the table can never have more rows than there are devices, also when the service is away for a week.
- **Not in the database's log** (`UNLOGGED`). If the database crashes the table is empty, and the devices ask again. Neither a replica nor a backup has its content.
- **Measured like before,** with 150 devices and 2,991 questions a second: half of the answers within 9 ms and 99% within 22 ms, 1.7 MB for the table after 27,000 questions,
  and 35 bytes of log for each instead of 360.
- **The table alone,** without the gateway, with 1,000 devices and 20,000 questions a second for 15 seconds: 38 MB at most.
- **Apart from the messages.** If the service holds up this table, telemetry is stored all the same.
- **The gateway doesn't read the question.** It only drops one of more than 1,024 bytes, ten times what the reference firmware sends.

**The service takes questions** with `POST /firmware/questions?limit=1000`, from any node. Then they are gone from the table. Several services can do so at the same time, and none gets one that another has:

```json
[{"client": "SN-1", "question_b64": "eyJ2ZXJzaW9uIjouLi59", "at": "2026-12-28T12:00:00.123456Z"}]
```

`at` is when the gateway got it, by that node's clock. If the service crashes before it answers, the device asks again. It answers with `POST /publish`.

**An older question never replaces a newer one,** also when the device has moved to another node and the first still has one to write. The two are compared by their nodes'
clocks. If those differ by more than the time between the two questions, the wrong one can win. Then the device gets a piece that it doesn't want, and asks again.

**A right of its own,** `firmware`, for both calls and nothing else. The service then sees no telemetry and no registrations. Until 28 December 2026 it took them from the database with a user of its own:
[why that has changed](service-access.md).

**What stays the same:** a held device may ask, as its update may be the repair. What it asks counts for its limits of the day.
The reference firmware asks at QoS 0. A question at QoS 1 is acknowledged in its turn among the device's messages, as MQTT wants it. **That doesn't say that it is in the
table yet,** unlike for a message. If it is lost, the device asks again.

## A fast update is no flood

**A device that always has more to send for a minute is held,** as if it had [gone crazy](limits.md#2-to-4-what-the-gateway-does). A device that updates over a cable does just
that: it asks for the next piece as soon as it has one, faster than the 50 times a second that the gateway takes. Before this change, a healthy device was held after 72 seconds
and 1.9 MB of its update. Smaller software was read before that, and over a mobile network the answers take too long for it.

**So questions are slowed down to 50 a second, but that doesn't count towards the hold.** That is safe only together with the table: a device that
asks without end fills nothing. The limits of the day still find it: an alarm after 50 MB, the hold after 200 MB. At 50 questions a second that is about one hour and four hours.

## What the firmware service must do

It isn't part of the gateway. lean-iot-cloud-demo has one to copy (`piece()` in
[demo/maintenance.py](https://github.com/mmikki/lean-iot-cloud-demo/blob/main/demo/maintenance.py)), which reads from a broker.

- **Give a file only to a device that was ordered to take it.** It is signed, but not encrypted.
- **Take the question as a stranger's input:** at most 256 bytes, the version and the place from a list, never a path, and a limit on `len`.
- **Use a token** with the right `firmware` alone ([how](running.md#3-the-tokens)).
- **Look again at once** after taking some, and every 20 ms or so when there are none.
- **Leave out questions older than a minute.** The device has asked again since.
- **Update in waves,** a few devices first. 1,000 at once ask up to 20,000 times a second.

## What we considered instead

| | For | Why not |
|---|---|---|
| **Store them like any message,** as before | Nothing to build. It worked | The space, the false alarm, and a service that can read everything. Good enough for a small fleet |
| **The gateway asks the service over HTTP** | No database between them | A new way out of the part that faces the internet, with an address, a certificate and a secret of its own, and a rule for when the service is slow. The answers are quick enough without it |
| **The gateway has the files and answers itself** | The fewest steps | It would have to read hostile questions and know who was ordered what. It should [do little and know little](security.md#if-one-part-is-broken-into) |
| **The gateway asks a file server** for that part of the file | No service to write | The same, and a file server doesn't know who was ordered what |
| **`LISTEN` and `NOTIFY` in PostgreSQL** | No waiting between two looks | A question of any size doesn't fit, and the service must still look after a restart. It can be added later as a mere wake-up |
| **Only HTTPS downloads** | Cheapest for large files, and made for it | The device needs a second connection and the memory for it. It is the device's choice, and needs nothing from the gateway. **Better for many megabytes** |

## What it doesn't do

- **It makes no update faster.** The device waits for each answer. Larger pieces do: 4,096 bytes instead of 512 are an eighth of the questions, but the device needs a larger buffer.
- **No record of who asked for what.** The service's list of orders has that.
- **If the database is away, updates wait,** as registrations do.

## How it is tested

| | Where |
|---|---|
| A question reaches the service, from either of two nodes, and the answer the device, also a held one. Nothing of it is in `message` | [test_firmware.py](../tests/test_firmware.py) |
| Only a device's newest question is there. Two services answer none twice | The same |
| Somebody holds up the table: messages are stored and acknowledged all the same, in their order | The same |
| The right `firmware` allows nothing else | [test_access.py](../tests/test_access.py) |
| A fast update isn't a flood. Questions without end still end in an alarm and a hold, and a few of them don't hide a flood | [tests.rs](../src/tests.rs) |
| **The real firmware updates itself through the gateway** | [firmware.py](../tests/firmware.py), run by `scripts/check.sh firmware`, on a developer's computer, and on GitHub every week |

**With the real firmware,** of client 0.7.0, on an emulated board, on 28 December 2026: while it was held, it read 214 KB with 419 questions, started the new version on trial, and was
sure of it 15 seconds after the order. Then it was released and took another version, while the service was away for 9 seconds. It asked again by itself, and lost nothing.
With client 0.8.0 it passed again the next day, with 0.11.0 on 31 December, and with 0.12.0 on 1 January 2027.
**Not tried:** a real board, a mobile network, and many real devices at once.

## Decided

On 28 December 2026:

1. **A table of its own.** It is little to build, and what services read is easier to change now, before anybody reads it for this.
2. **Slowed questions don't count towards the hold,** together with the table.
3. **A role of its own in the database for the service.** The same day it became [a right](service-access.md) instead. Both keep private data from the service that meets strangers.
4. **The test with the real firmware comes now,** as the last step. "Never tried" is the weakest point of this need, and an update is how a broken device is repaired.
