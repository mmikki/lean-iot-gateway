# Services without a database user

**Status: built and tested, on 28 December 2026.** It is S18 in [security.md](security.md#what-is-built-and-what-isnt).

## In short

- **Only the nodes have a database user.** Services read through the gateway, over HTTPS, with the token that they have already.
- **Before, services read from the database, with users that "may only read".** That isn't a small right. PostgreSQL lets every user do much more than read, and all users share one server.
- **So whoever broke into one service could stop the whole system:** no message was stored, and no device could be held or shut out. One query was enough. Measured with each of the three kinds of user that services had.
- **It is fast enough:** one connection reads 90,000 messages a second.
- **It is for the whole database server, not for one database.** Another user on it, of anything, can do the same. So [give the gateway a server of its own](running.md#1-the-database-and-its-users).

## What an attacker could do

**Who:** somebody who has broken into a service, or found its database password, and can reach the database. The firmware service is the likeliest way in: [it meets the most hostile input](security.md#programs). **With what:** a user in one of the three roles that services had, `lean_backend`, `lean_firmware` or `lean_auditor`. All three gave the same results, on a laptop on 28 December 2026.

| | What the user did | What happened | How long |
|---|---|---|---|
| **1** | Took as many advisory locks as it could, with one query | **The gateway stored nothing.** Devices got no acknowledgement. Holding a device failed with `500` | As long as the user stayed connected |
| **2** | Took the lock that the gateway uses for one device | **That device couldn't be held, released or shut out:** `500` after 5 s. So a stolen device could protect itself, if its thief also had a service | The same |
| **3** | Took the lock for the days' tables | No new days were made. They are there for a week ahead. **After that nothing could have been stored,** and nobody was warned: the gateway took it for another node at work | The same |
| **4** | Began a transaction, and asked for a transaction number | **No service saw new messages.** Nothing was lost | As long as the transaction was open |
| **5** | Connected 193 times, where the database allowed 200 | A node couldn't connect any more | As long as the user stayed connected |
| **6** | Made temporary tables, or large objects | The disk filled: 293 MB in half a second. **Large objects stay for ever** | Until somebody cleans up |

**The first two took away the brake,** which is what protects the devices when everything else fails. By the [rules of the design](security.md#in-short), breaking into one part mustn't be enough for that.

**Why it was missed:** our tests checked that these users couldn't read or change other tables, and that was true. They didn't ask what the users can do to the server.

**1 and 4 work from another database on the same server too,** as locks and transaction numbers are the whole server's. A user that couldn't connect to the gateway's database, but to another one, stopped the nodes all the same. Seen while this was built. So it isn't enough to shut a user out of one database.

### Can't the database forbid it?

Only in part. We tried:

| Remedy | Result |
|---|---|
| **A limit on connections** for each user | Works, against 5 |
| **Time limits** for transactions | Don't work: the user may change its own |
| **Take the functions away** from everybody: locks, transaction numbers, large objects | Works for those that we found. Another one (`pg_logical_emit_message`) still gave a transaction number. And it takes a superuser, which databases run by a cloud provider usually don't give |
| **A rule for `inbox` that ignores transactions of users who can't write messages** | Works, against 4. Reading 1,000 rows took twice as long, and the rule is hard to understand |
| **Locks that only the gateway can take** | Would work against 2 and 3, not against 1 |

And whoever may send any query can also use up the processor and the memory. **PostgreSQL protects data from its users. It doesn't protect the users from each other.**

## What there is now

| Service | Read before | Now |
|---|---|---|
| All that read messages | The view `inbox` | [`GET /inbox?after=PLACE&limit=1000`](messages.md) |
| Firmware | Took rows from `firmware_question` | [`POST /firmware/questions`](firmware.md#the-table-for-questions): takes them, and gets them as the answer |
| Device service | `released`, `blocked`, `device_kind` | `GET /clients/{client}` says these too |
| Monitoring | `alarm`, a view for `health` | `GET /alarms`, and `GET /inbox` |
| Auditor | `decision` | [`GET /decisions?after=ID`](running.md#who-decided-what), with a right of its own, `audit` |

**`GET /inbox` keeps what was good in the view.** The order is the same, and so are the rules: keep your place, expect a message twice, nothing can appear before what you have read. The answer has the messages, the place to go on from, and whether some were deleted before you came. At most 1,000 messages and 4 MB, as for [`/messages`](request-memory.md).

**Each right reads the answers to what it sends** ([the table](messages.md#which-messages-you-get)). Before, a service that read `inbox` read everything, unless somebody made a view for it.

**The view and the three roles are gone.** `create-tables` takes them away from an older database, and lets only the nodes connect to it. Users that were in these roles are still there, without rights: remove them. The gateway names them in its log at each start.

### What an attacker can do now

| Has | Can | Can't |
|---|---|---|
| **A service's token** | Read what this service reads, and send what it sends. Ask without end, [within its share](request-memory.md) | Stop storing. Prevent a hold. Hide messages from others. Fill the disk by reading |
| **The firmware service's token** | Also take the questions, and not answer: updates wait | Read or stop anything else |
| **A stranger in the services' network** | [Little](https-port.md) | Reach the database at all |
| **A node** | As before: [nearly everything](security.md#if-one-part-is-broken-into) | |

A service that asked without end on 100 connections didn't stop the gateway from storing:

| Meanwhile | Half of a device's messages acknowledged within | 99% | The slowest |
|---|---|---|---|
| Nothing | 1.8 ms | 2.7 ms | 5 ms |
| 240 calls a second for 1,000 messages each | 2.0 ms | 13 ms | 16 ms |
| 5,800 calls a second to `/clients/x` | 16 ms | 64 ms | 102 ms |

One Python program did both, asking and measuring, so part of the delay is its own. A hold took at most 0.03 s meanwhile.

### Two traps on the way

**A question for few messages can be as much work as one for many.** Whoever may read only `health` makes the database look at up to 10,000 messages to find one. On 100 connections that delayed a hold by 0.4 s. So such a question now takes as much of the service's share as a large answer, and the longest hold took 0.01 s.

**The database guessed wrong about a service that was far behind.** It believed that hardly anything followed, read all of it and sorted it, for each call: 9,000 messages a second instead of 90,000, just when there is most to catch up with. The view had the same fault. The nodes now tell the database to read in the index's order.

## What it costs

- **Services use HTTPS and JSON instead of SQL.** The payload is in base64, so a third larger.
- **A node reads more:** a third of a processor core at 90,000 messages a second. A fleet of 100,000 devices that send once a minute makes 1,700 a second, for each service that reads.
- **The nodes become more important.** If no node runs, services can't read what is stored either. But then nothing new comes in.
- **A node can read the table `decision`.** Until now it could only add to it. It still can't change it.

## The other ways

| | For | Against |
|---|---|---|
| **Make the database's users safer,** with the remedies above | Services stay as they are | The list is never complete, and the worst attack needs a superuser to prevent it |
| **Services read from a copy of the database** that follows the first | They can use all of SQL, and hurt only the copy | A second database to pay for and to watch. The firmware service must write. Not tested |
| **Trust the network and the services** | Nothing to build | It is what there was. One service broken into is then enough |
| **A message queue between them** | Made for it | One more system that everything depends on |

**A copy is still the right place for reports and large queries.** It can be added at any time, and is then nothing that the gateway depends on.

## What it doesn't do

- **It doesn't protect the database from a node,** or from the tables' owner and other administrators. There must be few of them.
- **It doesn't stop a service with a token from filling tables that it may write to,** such as `decision`. That is a separate matter.
- **It doesn't replace the network's rules.** The database must still be reachable [from the nodes only](production.md#the-services-network). A stranger who reaches it can use up its connections without any password: 450 silent ones were enough, where the database allows 200.

## How it is tested

| | Where |
|---|---|
| Nothing lost or in the wrong order, with two nodes that store at the same time and one that is slow. A service that was away learns what it missed | [test_inbox.py](../tests/test_inbox.py) |
| It takes no longer with many messages, also far behind. A place from another database is refused | The same |
| Each call needs its right, and each right reads its own topics | [test_access.py](../tests/test_access.py) |
| An older database loses the roles and the view. Their users can't connect to it, and the gateway names them | The same |
| Two services take no firmware question twice | [test_firmware.py](../tests/test_firmware.py) |
| A service that reads all it can holds up neither storing nor a hold | [test_service_memory.py](../tests/test_service_memory.py) |
| The real client in all its scenarios, with a back end that reads through the gateway | `scripts/check.sh real-client health firmware`, on a developer's computer, and on GitHub every week |

**Not tried:** a database run by a cloud provider, where `create-tables` may not be allowed to close the database. Then it says so, and the gateway's warning at the start tells who can connect.

## Decided

On 28 December 2026:

1. **Services read through the gateway,** and only nodes have a database user.
2. **Each right reads the answers to what it sends,** and `read` everything.
3. **The view and the three roles went away at once,** as nothing was released yet. Keeping both would have kept the way in.
