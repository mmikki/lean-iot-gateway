# Reading what the devices sent

For whoever writes a service of the back end. The gateway stores each message in its database, and only then acknowledges it to the device.
Services read them from any node with `GET /inbox`, with [the token](running.md#3-the-tokens) that they have already. **No service connects to the database:** [why](service-access.md).

## How to read

Keep the place that the last answer gave you, and ask for what comes after it:

```sh
curl --cacert internal-ca.pem -H @header "https://node1.internal:8080/inbox?after=81234-5678&limit=1000"
```

```json
{"messages": [{"place": "81240-5679", "client": "SN-1", "topic": "d2c/SN-1/register", "payload_b64": "eyJyZXEiOi4uLn0=", "at": "2026-12-28T12:00:00.123456Z"}],
 "next": "81240-5679", "more": false, "missed": false}
```

| | |
|---|---|
| `after` | The place to go on from. Without it: from the oldest message that is kept. `end`: from now on, gives no messages but the place |
| `limit` | 1 to 1,000, usually 1,000. An answer has at most 4 MB of messages, but always one if there is one. So it may have fewer than you asked for |
| `next` | **Store this, and ask with it the next time.** It moves on also when no message was for you |
| `more` | Ask again at once |
| `missed` | [You were away for too long](#if-a-service-was-away-for-long) |
| `client` | The device, from its certificate. The gateway has checked it |
| `payload_b64` | Any bytes, in base64. **Not checked:** a broken or hostile device can send anything |
| `at` | When the gateway got it, by that node's clock. Don't sort by it |
| `content_type`, `text`, `expires_s` | [What the device said about it](#type-text-and-time), only if it did |

- **Ask again at once** if `more` is true. Otherwise wait a little: 20 to 500 ms, as fast as you need to answer. An empty answer costs next to nothing.
- **Store `next` together with your work,** in one transaction of your own database. Then a crash loses nothing and repeats nothing.
- **A place is text.** Don't calculate with it, and don't compare two. It is the same on every node.
- **The order is right for good.** A message is given only when nothing can appear before it any more, also with several nodes that store at the same time.
- **Expect the same message twice.** A device sends it again if the connection broke before the acknowledgement. The gateway stores it again if the database's answer was lost. Registrations have `req` and
  replies their command's ID to tell.
- **Don't let one bad message stop you.** Write down what you can't handle, and go on.
- **One reader for each service.** Two with the same place do everything twice. For more speed, share the devices between them.

**How fast:** 90,000 messages a second of 200 bytes on one connection, on a laptop on 28 December 2026. The node used a third of a processor core for it.

## Type, text and time

MQTT 5 lets the sender say three things about a message. The gateway passes them on, both ways, and doesn't judge them. A device with MQTT 3.1.1 can't say or hear them.

| | Means |
|---|---|
| `content_type` | What it is, such as `application/cbor`. At most 64 bytes, as in the client. A device's longer one is left out and counted (`up_type_dropped`), and the message is stored |
| `text` | `true`: the sender says that the payload is UTF-8. **Not checked** |
| `expires_s` | From a device: it was good for so many seconds after `at` |

- **A message that has expired is still given to you.** If the gateway hid it, nobody would know that it was lost. Compare `at` and `expires_s` with your clock, and decide.
- **To send them,** put the same three in the message for `/publish`: `{"client": "SN-1", "topic": "cmd", "payload": "{}", "content_type": "application/json", "text": true, "expires_s": 60}`. What can't be is refused with `400`, and nothing of the call is sent.
- **On the way down, the time counts from when the device gets it.** The gateway keeps no message for an absent device. But one can be on its way for minutes if the connection stands still, and then it still says `60`. So if a command must not come late, put the time itself in it.
- **What else MQTT 5 can say,** such as user properties, is dropped.

## When a device is gone

A device can leave a will when it connects: a message that the gateway stores for it once it is gone without a goodbye. With lean-c-iot-client the application sets it (`iotc_will_t`). It comes to you as any other message on its topic, such as
`d2c/{serial}/status` with `offline`, after the last message that the gateway got from the device. **Nothing marks it as a will,** so the content must say it.

| What happens | The will |
|---|---|
| The connection breaks | Stored at once |
| The device falls silent | Stored after 1.5 times its keep-alive, so after 30 minutes at most |
| Its node dies, and it doesn't come back | Stored by another node, after about half a minute |
| It says goodbye, as the client does when it is stopped | Not stored |
| It is back on a new connection before that | Not stored: it isn't gone |
| Its node is stopped on purpose | Not stored: the node sends its devices away, and they come back |
| It is held or shut out | Only stored on [a topic that a held device may use](compatibility.md#what-a-device-may-do), such as `health` |

- **A later `register` means that it is back.** Every device sends one after it connects.
- **No will is no proof that the device is there.** It may have set none, or its node was stopped and it never came back. Ask when you need to know: `GET /clients/{client}` says `"node": null` for a device that isn't connected.
- **With its topic it may have 1 KB,** and it can only be on the device's own topics. Another one is left out and counted (`wills_refused`), and the device connects all the same.
- **What a device sent before it closed still counts,** its goodbye too, also if it didn't wait for the answers. If the device is [slowed down](limits.md), the gateway reads that for
  30 seconds at most. Until then `GET /clients/{client}` still names its node, but messages for it are refused as `offline`. What isn't read by then wasn't acknowledged either, and the will is stored.
- **It counts for [the device's limits](limits.md)** each time it connects.
- **Its type, whether it is text and its time** are passed on as for every message. The time counts from `at`, when the gateway noticed.

`/stats` has `wills_stored`, `wills_held` for those of held devices that weren't stored, and `wills_waiting` for those that wait for the database.

## Which messages you get

**Each right reads the answers to what it sends,** and nothing else. A token with several rights gets all of theirs.

| Right | Gets |
|---|---|
| `register`, `configure` | `d2c/{serial}/register`, `cfg/...` and `config/...` |
| `observe` | `health`: [the devices' reports](health.md) |
| `read` | Everything. A service for topics of your own needs it, and so does whoever waits for the replies to commands |

**Questions for firmware** (`fw/get`) aren't here. They have [a call of their own](firmware.md).

## If a service was away for long

Messages are kept for whole days: 7, and today. A service that comes back after that has missed some. Then `missed` is true, in the answer to its old place. Say so loudly, and go on from `next`.

| Answer | Means |
|---|---|
| `400` | `after` isn't a place, or `limit` isn't from 1 to 1,000 |
| `409` | **The place is from another database.** Somebody has restored an old one, or moved it. Begin at a new place |
| `503` | You have [too much under way](request-memory.md). Ask again later |

## Only the health reports

Monitoring needs [the devices' reports](health.md), and nothing else that they send. A token with the right `observe` gets just these.

The payload may be anything, so check it before use. A device that is connected but has sent no report for two of its `interval_s`, by default two hours, and a keep-alive is worth a look too.
A device whose application doesn't send the report at all never sends one: look at those that have sent one before.

## What to know about the database

For whoever runs it:

- **Give the gateway a database server of its own.** A long transaction that writes, in any database on the same server, holds back all readers. Nothing is lost, but nothing new is seen until it ends.
- **A long query on old messages** keeps their day from being deleted. The gateway tries again each minute, and says so in its log.
- **After a restore from `pg_dump`,** or a move to a new server by logical replication, the places begin from a lower number. Services get `409` until they begin at a new place.
  Once the new numbers have reached the old ones there is no `409` any more, so set all places again at once. A restored snapshot and `pg_upgrade` keep the numbers.
