# Running the gateway

What to prepare, in this order. [security.md](security.md) says why. The gateway refuses to start if something that protects it is missing,
and says what.

## 1. The database and its users

PostgreSQL 18. The user that owns the tables makes them, before the first start and after each update:

```sh
DB="host=db.internal user=owner password=... dbname=iot sslmode=verify-full sslrootcert=/etc/gateway/db-ca.pem" lean-iot-gateway create-tables
```

This user needs the right to make roles (`CREATEROLE`) the first time. Then make the other users, each in one role:

```sql
CREATE ROLE node1 LOGIN PASSWORD '...' IN ROLE lean_gateway;           -- the nodes. Not the owner: the gateway refuses that
CREATE ROLE device_service LOGIN PASSWORD '...' IN ROLE lean_backend;  -- a service. Reads messages, and who is released
CREATE ROLE audit LOGIN PASSWORD '...' IN ROLE lean_auditor;           -- reads who decided what, and nothing else
```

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
monitoring       5d02...                                                           observe,restrict
release-service  a7c3...                                                           release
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

## 4. Changing a token or a certificate

Nothing stops, and no device is disconnected. After each change of a file, send the gateway the signal `SIGHUP`. If the file has a mistake, the
gateway keeps the old one and writes why to its log.

- **A service's token:** add a second line with the same name and rights, on every node. Give the service its new token. Remove the old line.
- **The nodes' token:** the same three steps. In the second, change `NODE_TOKEN` on every node.
- **A token that leaked:** remove its line on every node at once, before anything else. Whoever had it gets `401` from then on. Then look in the table
  `decision` and in the log for what it did.

## Settings

All are environment variables.

| | Without it | |
|---|---|---|
| `DB` | — | As above. `sslrootcert` checks the database's certificate, and always encrypts. Only a database on the same computer may do without it |
| `TLS_CERT`, `TLS_KEY`, `TLS_CLIENT_CA` | Doesn't start | See 2 |
| `HTTP_CERT`, `HTTP_KEY`, `HTTP_CA` | Doesn't start | See 2 |
| `TOKENS`, `NODE_TOKEN` | Doesn't start | See 3 |
| `NODE_URL` | `https://127.0.0.1:HTTP_PORT` | Where the other nodes find this one. Its name must be in `HTTP_CERT` |
| `MQTT_PORT`, `HTTP_PORT` | 1883, 8080 | Use 8883 for devices. Only that one may be open to the internet |
| `MAX_QOS` | 0 | 1 for lean-c-iot-client: its messages are acknowledged once they are stored |
| `BUFFER_MB` | 64 | For messages that wait for the database |
| `HANDSHAKES` | No limit | New TLS connections a second |
| `PROXY_FROM` | None | Don't use: [S13](security.md#what-is-built-and-what-isnt) |
| `INSECURE` | — | `yes` lets it start without certificates and with the tables' owner. **For tests on one computer only** |
