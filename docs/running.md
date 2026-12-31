# Running the gateway

What to prepare, in this order. [security.md](security.md) says why. The gateway refuses to start if something that protects it is missing,
and says what. [production.md](production.md) says what a real system needs around it: a closed network, monitoring, and protection against large attacks.

## 1. The database and its users

PostgreSQL 18. The user that owns the tables makes them, before the first start and after each update:

```sh
DB="host=db.internal user=owner password=... dbname=iot sslmode=verify-full sslrootcert=/etc/gateway/db-ca.pem" lean-iot-gateway create-tables
```

This user needs the right to make roles (`CREATEROLE`) the first time, and should own the database. Then make the nodes' user:

```sql
CREATE ROLE node1 LOGIN PASSWORD '...' IN ROLE lean_gateway;           -- the nodes. Not the owner: the gateway refuses that
```

**Nobody else gets a user, also not one that may only read.** Any of them could [stop the whole gateway](service-access.md). Services read [through the gateway](messages.md), with their token.

- **Give the gateway a database server of its own.** A user of another database on the same server can stop it too.
- **The gateway warns** in its log at each start, and after `create-tables`, if somebody else can connect: `these database users can stop the gateway`. Remove them with `DROP ROLE`.
- **`create-tables` closes the database to everybody but the nodes and its owner,** if the user that runs it owns the database. Somebody else who must get in, such as for a backup, needs `GRANT CONNECT ON DATABASE iot TO ...`, and then the gateway names them too.
- **For reports and large queries,** use a copy of the database that follows the first.

**From a version before 28 December 2026:** services had users in the roles `lean_backend`, `lean_firmware` and `lean_auditor`, and read a view `inbox`. Change the services first, then run `create-tables`: it takes the
view and the roles away. If somebody has made a view of `inbox`, it stops and says so: drop that view first. Then remove the services' users.

**From a version before 30 December 2026:** run `create-tables` first, and then update the nodes. It adds three columns to the table `message`, which takes a moment and changes no message. A new node with old tables takes no devices: it says
`its tables are from an older version`, waits a minute for `create-tables`, and ends. An older node works with the new tables. While old and new nodes run together, an old one can't pass on [a message with a type or a time](messages.md#type-text-and-time)
to a device: its sender is told `unknown`.

**From a version before 31 December 2026:** the same order. This time `create-tables` adds six columns to the table `session`, for [the devices' wills](messages.md#when-a-device-is-gone). An older node works with them, but says no wills, neither of its own devices nor
of a dead node that it removes.

**How long messages are kept:** 7 whole days, and today. To change it, as the tables' owner:

```sql
UPDATE retention SET days = 30;
```

The nodes delete older days by themselves, within an hour. They can't change the number. Count on about 0.6 GB for each million small messages
(200 bytes), and as much again and more for the database's log and backups. [messages.md](messages.md) says how services read them.

## 2. The certificates

| Files | For | Signed by |
|---|---|---|
| `TLS_CERT`, `TLS_KEY` | Devices, port `MQTT_PORT` | A CA that the devices know |
| `TLS_CLIENT_CA` | The CAs that sign the devices' certificates | The makers' |
| `HTTP_CERT`, `HTTP_KEY` | Services and other nodes, port `HTTP_PORT`. Another key than the devices' | A CA for your own computers |
| `HTTP_CA` | To check the other nodes | That same CA, and no public one |

**Keep what devices must read small.** `TLS_CERT` holds the server's certificate and the CAs between it and the root, not the root itself:

- **Over 2 KB,** the gateway sends them in two pieces or more. TLS allows that, but some older libraries can't join them, such as
  Mbed TLS before 3.6.3. lean-c-iot-client can.
- **Over 4 KB,** a device built with small TLS records (`IOTC_TLS_SMALL_RECORDS`) can't connect. The same goes for the names of
  the CAs in `TLS_CLIENT_CA`, which the gateway sends to every device: at about 100 bytes each, there is room for 40.

## 3. The tokens

One for each service, and one that the nodes share. Make it where it will be used, and give the gateway only its hash:

```sh
openssl rand -base64 32 | tr -d '\n' > commands.token          # for the service alone
sha256sum < commands.token                                     # for the gateway
```

`TOKENS` is a file with a line for each: a name, the hash, and [the rights](security.md#who-may-do-what). Every node needs the same.

```text
# name           SHA-256 of the token                                              rights
device-service   0c4b...64 digits...                                               register,configure
commands         91fe...                                                           command
firmware         b7e2...                                                           firmware
monitoring       5d02...                                                           observe,restrict
release-service  a7c3...                                                           release
audit            c60f...                                                           audit
nodes            e810...                                                           node
```

`NODE_TOKEN` is a file with the nodes' own token itself, readable by the gateway only. A service sends its token in each request:

```sh
curl --cacert internal-ca.pem -H @header https://node1.internal:8080/stats     # header: a file with "Authorization: Bearer ..."
```

| Answer | Means |
|---|---|
| `401` | No token, or one that the gateway doesn't know |
| `403` | The token lacks the right that the answer names. Of a batch, nothing was sent |
| `503` | The service has 100 connections open already. Use them again, or close them |
| Closed without an answer | [Too slow](https-port.md#the-rules): 10 s to show a token, 30 s for a whole request, 120 s idle |

## 4. How much devices may send

[limits.md](limits.md) says what happens to a device that sends far too much. The numbers are in the table `kind`, and each has its meaning in
[schema.sql](../schema.sql). Only the tables' owner can change them. The nodes follow within seconds:

```sql
UPDATE kind SET alarm_messages = 10 WHERE kind = 'default';                                         -- for all that have no other kind
INSERT INTO kind (kind, alarm_messages, alarm_bytes, slow_messages, slow_bytes, alarm_day, hold_day)
    VALUES ('machine-gateway', 60, 200e3, 200, 1e6, 1e9, 3e9);                                             -- the rest as in the beginning
```

| | Needs | |
|---|---|---|
| `PUT /kind/{client}/{kind}` | `release` | Gives a device another kind. `default` takes it away again |
| `GET /alarms` | `observe` | The open alarms, at most 1,000, those for the whole fleet first |
| `POST /alarms/close` with `[12, 13]` | `release` | Closes them. It releases nobody |
| `POST /release`, `/let-in` with `["SN-1", "SN-2"]` | `release` | For many devices, at most 1,000. The answers, in their order, are `done` or `alarm`: it has one that must be closed first |
| `POST /hold`, `/shut-out`, the same way | `restrict` | |

**After an alarm with `held`:** find the cause, repair the device with settings, maintenance or new software, close its alarms, release it, and tell it `stored`.

**Release many in groups,** with some time between them. Otherwise everything that they saved up comes at once.

### Who decided what

Each release, hold, shutting out and letting in is recorded, and each alarm that somebody closed. With the right `audit`:

```sh
curl --cacert internal-ca.pem -H @header "https://node1.internal:8080/decisions?after=0&limit=1000"
```

```json
[{"id": 12, "at": "2026-12-28T12:00:00.123456Z", "caller": "monitoring", "what": "hold", "client": "SN-1"}]
```

The oldest come first. Go on after the last `id`. **What is new appears after 10 seconds:** then nothing with a lower `id` can still come. Copy the record to a place that the nodes can't write to.
Whoever breaks into a node can't change it, but can add to it.

## 5. How much services may send

[limits.md](limits.md#when-a-service-sends-too-much) says what happens to a service that sends too many commands, orders or changes of the configuration. The numbers are in the table `sending_limit`: so many at once,
and one more every so many seconds, to one device and to all of them. The row with an empty name is for each service without one of its own. Only the tables' owner can change them, and the
nodes follow within seconds. **Look at them before the first start,** and compare them with what your services send on their busiest day:

```sql
UPDATE sending_limit SET all_at_once = 5000, all_every_s = 0.002 WHERE service = '' AND what = 'command';       -- 500 each second to all devices
INSERT INTO sending_limit (service, what, one_at_once, one_every_s, all_at_once, all_every_s)
    VALUES ('urgent-stop', 'command', 10, 1, 'Infinity', 1);                        -- by its name in the file of tokens. To all of them: no limit
```

Those for the right `configure` are in a table of their own, `configure_limit`, with one row for each service: `one_` and `all_` are for new changes, and `any_` for everything with this right to one
device. **Before you change the configuration of a large fleet,** see how long it takes, and raise the number for that time:

```sql
UPDATE configure_limit SET all_every_s = 0.01 WHERE service = '';                   -- 100 each second: 100,000 devices in 17 minutes
```

**Give an urgent stop a service and a token of its own,** kept away from the usual one. Whoever has that token can command the whole fleet at once. So let its service do nothing else, and
tell somebody each time it is used: the gateway doesn't.

`POST /publish` answers for each message, in their order:

| Answer | Means |
|---|---|
| `sent` | It is on its way. That doesn't say that it arrived: expect a reply |
| `offline` | The device isn't connected |
| `held` | The device isn't released, and this isn't for a held one |
| `too_many` | The service has sent its share. Send it again later, more slowly |
| `congested` | Too much waits for [this device](slow-devices.md) already |
| `too_large` | The device doesn't take messages of this size |
| `unknown` | Its node didn't answer, so it may have arrived |

## 6. Changing a token or a certificate

Nothing stops, and no device is disconnected. After each change of a file, send the gateway the signal `SIGHUP`. If the file has a mistake, the
gateway keeps the old one and writes why to its log.

- **A service's token:** add a second line with the same name and rights, on every node. Give the service its new token. Remove the old line.
- **The nodes' token:** the same three steps. In the second, change `NODE_TOKEN` on every node.
- **A token that leaked:** remove its line on every node at once, before anything else. Whoever had it gets `401` from then on. Then look in
  [the record](#who-decided-what) and in the log for what it did.

## Port 443

Some networks let out nothing but HTTPS. The devices there can use port 443: set it in the device, and let the load balancer pass 443 on
to the same `MQTT_PORT`, with the TLS unopened. 8883 can stay open beside it. For the gateway nothing changes.

- **Give the devices a server name of their own.** If a website shares the address, that name is what tells the two apart. The protocol's
  name (ALPN) isn't enough: lean-c-iot-client 0.11.0 sends one only with its AWS profile, `x-amzn-mqtt-ca`. The gateway ignores it.
- **The services' port isn't for 443 on the internet.** It [stays inside](production.md#the-services-network).
- **A network that opens the TLS to look inside** still stops the device: it trusts only the CAs that it was given, and so it should.

## Open files

Each connection takes one of the files that the process may have open. **Allow one for each device, and 2,000 more,** better the most that the system gives. Under systemd that is `LimitNOFILE=524288` in the service; without it, there are
1,024. When they run out, no device can connect. The gateway warns at its start if there are fewer than 4,096.

## Settings

All are environment variables.

| | Without it | |
|---|---|---|
| `DB` | — | As above. `sslrootcert` checks the database's certificate, and always encrypts. Only a database on the same computer may do without it |
| `TLS_CERT`, `TLS_KEY`, `TLS_CLIENT_CA` | Doesn't start | See 2 |
| `HTTP_CERT`, `HTTP_KEY`, `HTTP_CA` | Doesn't start | See 2 |
| `TOKENS`, `NODE_TOKEN` | Doesn't start | See 3 |
| `NODE_URL` | `https://127.0.0.1:HTTP_PORT` | Where the other nodes find this one. Its name must be in `HTTP_CERT` |
| `MQTT_PORT`, `HTTP_PORT` | 1883, 8080 | Use 8883 for devices, or [443](#port-443). Only the devices' port may be open to the internet. A load balancer before it must pass the TLS through unopened |
| `MAX_QOS` | 0 | 1 for lean-c-iot-client: its messages are acknowledged once they are stored |
| `BUFFER_MB` | 64 | For messages that wait for the database |
| `HANDSHAKES` | 300 for each core | New TLS connections from devices a second. More wait, up to 8 seconds, and [each address gets its turn](device-port.md). 0: no limit, and no protection for the connected devices |
| `INSECURE` | — | `yes` lets it start without certificates and with the tables' owner. **For tests on one computer only** |
