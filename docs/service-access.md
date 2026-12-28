# Services without a database user

**Status: a proposal, of 28 December 2026. Nothing of it is built.** It is S18 in [security.md](security.md#what-is-built-and-what-isnt).

## In short

- **Today services read from the gateway's database, with users that "may only read".** That isn't a small right. PostgreSQL lets every user do much more than read, and all users share one server.
- **So whoever breaks into one service can stop the whole system:** no message is stored, and no device can be held or shut out. One query is enough. Measured with each of the three kinds of user that services have.
- **The proposal: only the nodes have a database user.** Services read through the gateway, over HTTPS, with the token that they have already.
- **It is fast enough:** one connection read 345,000 messages a second.

## What an attacker can do today

**Who:** somebody who has broken into a service, or found its database password, and can reach the database. The firmware service is the likeliest way in: [it meets the most hostile input](security.md#programs). **With what:** a user in `lean_backend`, `lean_firmware` or `lean_auditor`. All three gave the same results, on a laptop on 28 December 2026.

| | What the user does | What happens | How long |
|---|---|---|---|
| **1** | Takes as many advisory locks as it can, with one query | **The gateway stores nothing.** Devices get no acknowledgement. Holding a device fails with `500` | As long as the user stays connected |
| **2** | Takes the lock that the gateway uses for one device | **That device can't be held, released or shut out:** `500` after 5 s. So a stolen device can protect itself, if its thief also has a service | The same |
| **3** | Takes the lock for the days' tables | No new days are made. They are there for a week ahead. **After that nothing can be stored,** and nobody is warned: the gateway takes it for another node at work | The same |
| **4** | Begins a transaction, and asks for a transaction number | **No service sees new messages.** Nothing is lost | As long as the transaction is open |
| **5** | Connects 193 times, where the database allows 200 | A node can't connect any more | As long as the user stays connected |
| **6** | Makes temporary tables, or large objects | The disk fills: 293 MB in half a second. **Large objects stay for ever** | Until somebody cleans up |

**The first two take away the brake,** which is what protects the devices when everything else fails. By the [rules of the design](security.md#in-short), breaking into one part mustn't be enough for that.

**Why it was missed:** our tests check that these users can't read or change other tables, and that is true. They didn't ask what the users can do to the server.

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

## The proposal

| Service | Reads today | Then |
|---|---|---|
| All that read messages | The view `inbox` | `GET /inbox?after=PLACE&limit=1000` |
| Firmware | Takes rows from `firmware_question` | `POST /firmware/questions`: takes them, and gets them as the answer |
| Device service | `released`, `blocked`, `device_kind` | `GET /clients/{client}` says these too |
| Monitoring | `alarm`, a view for `health` | `GET /alarms`, as now, and `GET /inbox` |
| Auditor | `decision` | `GET /decisions?after=ID`, with a new right `audit` |

**`GET /inbox` keeps what is good in the view.** The order is the same, and so are the rules: keep your place, expect a message twice, nothing can appear before what you have read. The answer has the messages, the place to go on from, and whether some were deleted before you came. At most 1,000 messages and 4 MB, as for [`/messages`](request-memory.md).

**Each right reads the answers to what it sends.** Today a service that reads `inbox` reads everything, unless somebody makes a view for it.

| Right | Reads |
|---|---|
| `register`, `configure` | `register`, `cfg/...` |
| `observe` | `health` |
| `firmware` | The questions for firmware |
| `read` | Everything. A service of your own needs it, for its own topics |

**The three roles go away,** and the database takes connections from the nodes only. Nothing is released yet, so nobody has to move.

### What an attacker can do then

| Has | Can | Can't |
|---|---|---|
| **A service's token** | Read what this service reads, and send what it sends. Ask without end, [within its share](request-memory.md) | Stop storing. Prevent a hold. Hide messages from others. Fill the disk by reading |
| **A stranger in the services' network** | [Little](https-port.md) | Reach the database at all |
| **A node** | As today: [nearly everything](security.md#if-one-part-is-broken-into) | |

A service that asked without end on 100 connections didn't stop the gateway from storing:

| Meanwhile | Half of a device's messages stored within | 99% | The slowest |
|---|---|---|---|
| Nothing | 0.5 ms | 0.9 ms | 3 ms |
| 24,600 calls a second to `/clients/x` | 4.2 ms | 14 ms | 24 ms |
| 775 calls a second for 1,000 messages each | 1.3 ms | 6.2 ms | 9 ms |

## What it costs

- **Services change:** HTTPS and JSON instead of SQL. The payload is in base64, so a third larger.
- **A node reads more:** 47% of a processor core at 345,000 messages a second. A fleet of 100,000 devices that send once a minute makes 1,700 a second, for each service that reads.
- **The nodes become more important.** If no node runs, services can't read what is stored either. But then nothing new comes in.
- **A node can read the table `decision`.** Until now it could only add to it. It still can't change it.
- **Work here:** three new calls, one that says more, a right, and the documents and tests that use the view. The demo in lean-iot-cloud-demo doesn't use it.

## The other ways

| | For | Against |
|---|---|---|
| **Make the database's users safer,** with the remedies above | Services stay as they are | The list is never complete, and the worst attack needs a superuser to prevent it |
| **Services read from a copy of the database** that follows the first | They can use all of SQL, and hurt only the copy | A second database to pay for and to watch. The firmware service must write. Not tested |
| **Trust the network and the services** | Nothing to build | It is what we have. One service broken into is then enough |
| **A message queue between them** | Made for it | One more system that everything depends on |

**A copy is still the right place for reports and large queries.** It can be added at any time, and is then nothing that the gateway depends on.

## What it doesn't do

- **It doesn't protect the database from a node,** or from the tables' owner and other administrators. There must be few of them.
- **It doesn't stop a service with a token from filling tables that it may write to,** such as `decision`. That is a separate matter.
- **It doesn't replace the network's rules.** The database must still be reachable [from the nodes only](production.md#the-services-network). A stranger who reaches it can use up its connections without any password: 450 silent ones were enough, where the database allows 200.

## How it would be tested

1. The tests of the view, against `/inbox`: nothing lost or in the wrong order, with two nodes that store at the same time and one that is slow.
2. Each right reads its own topics, and nothing else.
3. Firmware questions: two services take none twice, and an update with the emulated board works.
4. A service that asks without end holds up neither storing nor a hold.
5. After `create-tables`, no role is left but the nodes'. An older database loses the rights of the three roles.
6. The real client in all its scenarios, with the back end of the tests reading through the gateway.

## To decide

1. **Services read through the gateway,** and only nodes have a database user.
2. **Each right reads the answers to what it sends,** and `read` everything.
3. **The view and the three roles go away now,** as nothing is released yet. Keeping both would keep the way in.
