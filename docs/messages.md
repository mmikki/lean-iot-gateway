# Reading what the devices sent

For whoever writes a service of the back end. The gateway stores each message in PostgreSQL, and only then acknowledges it to the device.
Services read them there, in the view `inbox`, each with [its own database user](running.md#1-the-database-and-its-users).

**The view is the interface.** Its columns stay. The table behind it, `message`, may change, and services have no right to read it.

| Column | |
|---|---|
| `txid`, `id` | Together, the message's place in the order |
| `client_id` | The device, from its certificate. The gateway has checked it |
| `topic` | `d2c/{client_id}/...`, in full |
| `payload` | Any bytes. **Not checked:** a broken or hostile device can send anything |
| `received_at` | When the gateway got it, by that node's clock. Don't sort by it |

## How to read

Keep the place of the last message that you have handled, and ask for what comes after it:

```sql
SELECT txid::text, id, client_id, topic, payload FROM inbox
WHERE (txid, id) > ($1::xid8, $2) ORDER BY txid, id LIMIT 1000;
```

- **Ask again at once** if you got as many as you asked for. Otherwise wait a little: 20 to 500 ms, as fast as you need to answer. An empty answer
  costs the database next to nothing.
- **Store your place together with your work,** in one transaction if both are in the same database. Then a crash loses nothing and repeats nothing.
- **Begin** at `('0', 0)` for everything that is kept, or for new messages only at
  `SELECT txid::text, id FROM inbox ORDER BY txid DESC, id DESC LIMIT 1`.
- **Never use `id` alone, or the time.** A message with a lower ID can appear after one with a higher ID. The view shows a message only when
  nothing can appear before it any more.
- **Expect the same message twice.** A device sends it again if the connection broke before the acknowledgement. Registrations have `req` and
  replies their command's ID to tell.
- **Don't let one bad message stop you.** Write down what you can't handle, and go on.
- **One reader for each service.** Two with the same place do everything twice. For more speed, share the devices between them.

**Questions for firmware** (`fw/get`) aren't here. They have [a table of their own](firmware.md).

## If a service was away for long

Messages are kept for whole days: 7, and today. A service that comes back after that has missed some. It should ask at its start, and say so loudly:

```sql
SELECT (lost_txid, lost_id) > ($1::xid8, $2) AS missed FROM retention;
```

## Only the health reports

Monitoring needs [the devices' reports](health.md), and nothing else that they send. So give it a view of its own, not the role `lean_backend`:

```sql
CREATE VIEW health AS SELECT * FROM inbox WHERE topic LIKE 'd2c/%/health';
CREATE ROLE monitoring LOGIN PASSWORD '...';
GRANT SELECT ON health, alarm, kind, device_kind, retention TO monitoring;
```

The payload may be anything, so check it before use. A device that is connected but has sent no report for two of its `interval_s`, by default two hours, and a keep-alive is worth a look too.
A device whose application doesn't send the report at all never sends one: look at those that have sent one before.

## What to know about the database

- **A long transaction that writes, anywhere on the same database server, holds back all readers.** Nothing is lost, but nothing new is seen until it ends.
  So keep large jobs on another server.
- **A long query on old messages** keeps their day from being deleted. The gateway tries again each minute, and says so in its log.
- **After a restore from `pg_dump`,** or a move to a new server by logical replication, `txid` begins from a lower number, and services would wait for messages
  that they never see. Set their places again. A restored snapshot and `pg_upgrade` keep the numbers.
- **To let a service see only a part,** such as registrations, make it a view of its own, and don't put it in `lean_backend`:

```sql
CREATE VIEW registrations AS SELECT * FROM inbox WHERE topic LIKE 'd2c/%/register';
CREATE ROLE device_service LOGIN PASSWORD '...';
GRANT SELECT ON registrations, retention TO device_service;
```
