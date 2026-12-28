# Firmware in pieces

**Status:** decided on 28 December 2026, and not built yet. It is about need [B6](compatibility.md#the-back-ends-interface): what the gateway does
with a device's questions for its new software.

## In short

- **It works today,** and quickly: with 150 simulated devices at once, half of the answers came within 10 ms.
- **But every question is stored for a week,** like telemetry, and nobody needs it after a second. Updating 100,000 devices leaves 39 million of them.
- **Decided: a small table of its own,** with one row for each device that is waiting for an answer. The service takes the row away and answers. Nothing piles up.
- **One bug was found on the way:** a healthy device that reads a large update over a fast link is [taken for a crazy one, and held](#a-bug-a-fast-update-looks-like-a-flood).

## What a device asks

lean-c-iot-client's reference firmware reads an update over its MQTT connection, one piece at a time
([its design](https://github.com/mmikki/lean-c-iot-client/blob/v0.7.0/docs/api-design.md), section 40.4). Its Linux application uses HTTPS instead, and never asks the gateway.

```text
d2c/{serial}/fw/get               {"version":"1.3.0","place":"B","at":65536,"len":512}
c2d/{serial}/fw/1.3.0/B/65536     the bytes, and nothing else
```

Three of its rules make this easy:

- **One question at a time.** So for each device only the newest matters.
- **No answer? It asks again,** after 5 seconds, then after twice as long each time, up to a minute. So a lost question does no harm.
- **The signature decides** whether the software is right. So a wrong piece wastes time, but can't be installed.

## What it costs today

The service that has the files finds the questions among all other messages in the view [`inbox`](messages.md), and answers with `POST /publish`.
Measured on a laptop on 28 December 2026, with simulated devices and a simple service that looks every 20 ms:

| Devices at once, 20 questions a second each | Answers a second | Half within | 99% within |
|---|---|---|---|
| 1 | 20 | 13 ms | 22 ms |
| 50 | 1,000 | 10 ms | 22 ms |
| 150 | 2,991 | 10 ms | 23 ms |

**Speed is no problem. Space is one,** at about 250 bytes in the table and 360 in the database's log for each question. Calculated from that, for software of 200 KB,
which is 391 questions:

| Devices updated | Questions stored | In the table, for a week | In the log |
|---|---|---|---|
| 1,000 | 0.4 million | 0.1 GB | 0.1 GB |
| 100,000 | 39 million | 10 GB | 14 GB |

- **For a quiet fleet that is a lot.** Devices that send one message an hour need 16 days to send as many as one update does.
- **It would set off a false alarm.** The gateway warns when a day's messages take twice as much as on the largest day before, and more than 1 GB ([`growth`](limits.md#5-many-at-once)).
  Updating 100,000 devices in a few days does that. An alarm that comes with every update is soon ignored.
- **Every other service reads past them,** as all read the same view.
- **The firmware service can read everything** that devices send, though it is the one that [meets the most hostile input](security.md#programs).

## The table for questions

```mermaid
sequenceDiagram
    participant D as Device
    participant G as Gateway
    participant Q as Table firmware_question
    participant F as Firmware service
    D->>G: fw/get: 1.3.0, B, from 512
    G->>Q: this device's row, new or replaced
    F->>Q: take the waiting rows away
    F->>F: may this device have it? read the piece
    F->>G: POST /publish: fw/1.3.0/B/512
    G->>D: 512 bytes
```

**A table `firmware_question`,** with the device, the question and the time. The gateway writes `fw/get` there, and no longer into `message`.

- **One row for each device.** A newer question replaces an older one. So the table can never have more rows than there are devices, also when the service is away for a week.
- **Not in the database's log** (`UNLOGGED`). If the database crashes the table is empty, and the devices ask again. Neither a replica nor a backup has its content.
- **Tried alone, without the gateway:** 1,000 devices, 20,000 questions a second for 15 seconds. The table grew to 38 MB at most, and the log by about 1 byte for each question.
- **Still in batches,** together with the messages. The gateway still doesn't read the question.

**The service takes questions** and deletes them in one step. Several services can do so at the same time:

```sql
DELETE FROM firmware_question WHERE client_id IN (
    SELECT client_id FROM firmware_question ORDER BY asked_at LIMIT 1000 FOR UPDATE SKIP LOCKED)
RETURNING client_id, question, asked_at;
```

If it crashes before it answers, the device asks again. It answers as today, with the right `firmware`.

**A database role of its own,** `lean_firmware`, which can read these questions and take them away, and nothing else. The service then sees no telemetry and no registrations.

**What stays the same:** a held device may ask, as its update may be the repair. What it asks counts for its limits of the day. With `MAX_QOS=1`, a question
sent at QoS 1 is acknowledged once it is in the table. The reference firmware asks at QoS 0.

## A bug: a fast update looks like a flood

**A device that asks more than 50 times a second for a minute is held,** as if it had [gone crazy](limits.md#2-to-4-what-the-gateway-does). A device that gets its answers within
20 ms does just that. Tried on 28 December 2026 with the usual limits: held after 72 seconds and 1.9 MB, with nothing wrong with it.

| | Is it held? |
|---|---|
| Software of 200 KB | No: it takes 8 seconds at that speed |
| More than about 1.5 MB, over a cable or in the same building | **Yes.** The update still ends, but somebody must release the device |
| The same over a mobile network | Hardly: its answers take longer than 20 ms |
| A device that waits 20 ms from one question to the next, as with the client's profile for AWS | No, but it is close to the limit |

**Decided:** questions are still slowed down to 50 a second, but that no longer counts towards the hold. That is safe only together with the new table: a device that
asks without end then fills nothing. The limits of the day still find it: an alarm after 50 MB, the hold after 200 MB. At 50 questions a second that is about one hour and four hours.

## What the firmware service must do

It isn't part of the gateway. lean-iot-cloud-demo has one to copy (`piece()` in
[demo/maintenance.py](https://github.com/mmikki/lean-iot-cloud-demo/blob/main/demo/maintenance.py)), which reads from a broker.

- **Give a file only to a device that was ordered to take it.** It is signed, but not encrypted.
- **Take the question as a stranger's input:** at most 256 bytes, the version and the place from a list, never a path, and a limit on `len`.
- **Leave out questions older than a minute.** The device has asked again since.
- **Update in waves,** a few devices first. 1,000 at once ask up to 20,000 times a second.

## What we considered instead

| | For | Why not |
|---|---|---|
| **Leave it as it is** | Nothing to build. It works | The space, the false alarm, and a service that can read everything. **Good enough** for a small fleet |
| **The gateway asks the service over HTTP** | No database between them | A new way out of the part that faces the internet, with an address, a certificate and a secret of its own, and a rule for when the service is slow. The answers are quick enough without it |
| **The gateway has the files and answers itself** | The fewest steps | It would have to read hostile questions and know who was ordered what. It should [do little and know little](security.md#if-one-part-is-broken-into) |
| **The gateway asks a file server** for that part of the file | No service to write | The same, and a file server doesn't know who was ordered what |
| **`LISTEN` and `NOTIFY` in PostgreSQL** | No waiting between two looks | A question of any size doesn't fit, and the service must still look after a restart. It can be added later as a mere wake-up |
| **Only HTTPS downloads** | Cheapest for large files, and made for it | The device needs a second connection and the memory for it. It is the device's choice, and needs nothing from the gateway. **Better for many megabytes** |

## What it doesn't do

- **It makes no update faster.** The device waits for each answer. Larger pieces do: 4,096 bytes instead of 512 are an eighth of the questions, but the device needs a larger buffer.
- **No record of who asked for what.** The service's list of orders has that.
- **If the database is away, updates wait,** as registrations do.

## How it would be tested

| | Test |
|---|---|
| A question reaches the service, from either of two nodes, and the answer the device. Nothing of it is in `message` | Component |
| Two questions from one device: only the newer is there. Two services: none is answered twice | Component |
| The service away: no more rows than devices, and the update goes on when it is back | Component |
| The role `lean_firmware` can read nothing else | Component |
| **A fast update of 2 MB isn't a flood.** The test from above, which fails today | Unit, component |
| Questions without end still end in an alarm and a hold | Unit |
| **The real firmware updates itself through the gateway,** also while it is held: on an emulated board, as lean-iot-cloud-demo runs it | Application, on a developer's computer only |

## Decided

On 28 December 2026:

1. **A table of its own.** It is little to build, and `inbox` is easier to change now, before anybody reads it for this.
2. **Slowed questions don't count towards the hold,** together with the table.
3. **A role of its own for the service.** It costs a line for whoever sets up the database, and keeps private data from the service that meets strangers.
4. **The test with the real firmware comes now,** as the last step. "Never tried" is the weakest point of this need, and an update is how a broken device is repaired.
