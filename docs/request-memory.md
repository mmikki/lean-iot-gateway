# How much memory a service may take

**Status: built and tested, 28 December 2026.** It is S16 in [security.md](security.md#what-is-built-and-what-isnt), and about services that have a valid token.

## In short

- **Without limits a single service could take gigabytes of a node's memory,** by mistake. When there is no more, the system stops the gateway, and **all its devices lose their connection.**
- **Now** a request may have 8 MB and 1,000 messages, an answer 4 MB of messages, and each service 16 MB at once. What is more waits for its turn. So a service only slows down itself.
- **One service that sent and asked for all it could** took 4,110 MB before, and 60 MB now, in the same test.
- **It also fixed a bug:** a large batch failed when its devices were on another node.

## What happened before

Measured on a laptop on 28 December 2026. Repeated, the figures differ by about a tenth. The devices of the sent messages were not connected: for those that are, see [below](#what-it-doesnt-do).

| What a service does | Size | Memory at the peak, one | Eight at once |
|---|---|---|---|
| Sends 1,000 commands of 200 bytes | 0.25 MB | 1 MB | 4 MB |
| Sends 1,000 pieces of firmware of 4 KB | 4.2 MB | 8 MB | 59 MB |
| **Sends 60 MB,** in messages of 100 KB | 60 MB | 115 MB | **732 MB** |
| **Sends a million messages of 1 byte** | 62 MB | 285 MB, for 3.5 s | **2,151 MB, and all failed** |
| Asks for a device's last 1,000 messages, small ones | 0.35 MB | 2 MB | 7 MB |
| **Asks for the last 1,000, of 125 KB each** | 167 MB | **434 MB** | **1,853 MB,** with six |

- **What services really need is small.** lean-c-iot-client takes packets of [1 KB](https://github.com/mmikki/lean-c-iot-client/blob/v0.7.0/docs/cloud-guide.md) unless its application is built for more.
- **Answers are worse than requests.** It takes only the right `read`, and nothing in the request looks large.
- **Many small messages are worse than a few large ones.** With eight such batches the node lost a connection to the database, and couldn't give its sign of life for a moment.
- **The number of connections isn't enough as a limit:** [100 for each service](https-port.md#the-rules), with 64 MB each, were 6 GB.

### The bug

A batch goes on to another node if its devices are connected there. On that way it takes twice the space, as its bytes are written in hexadecimal. But the other node also took 64 MB at most:

| A batch of | To the node that has the devices | To another node |
|---|---|---|
| 30 MB | All `sent` | All `sent` |
| **35 MB** | All `sent` | **All `unknown`.** The other node answered `413`, so nothing was sent |

`unknown` is meant for "it may have arrived". Here it surely hadn't, and never would, however often the service tried again. Nobody has met this, as real batches are far smaller.

## The rules

| | | At most | What is more |
|---|---|---|---|
| **1** | **A request** | 8 MB, and 1,000 messages in `/publish` | `413`, before it is read. `400` for too many messages, and none of them is sent |
| **2** | **An answer of `/messages`** | 4 MB of messages, but always one | Only the newest that fit |
| **3** | **All that one service has under way** | 16 MB, answers too, until they are read | It waits up to 30 s. Then `503`, and nothing of the call was done |
| **4** | **What another node passes on** | 20 MB for each request, 128 MB for all nodes together | It waits 1 s, as the other node gives up then |

**Why 8 MB and 1,000.** 1,000 pieces of firmware of 4 KB fit in, the largest thing that we know a use for. The other lists, such as `/release`, take 1,000 already.

**Why each service has its own 16 MB.** One limit for all would be simpler. But then one service could use it up, and nobody could hold a device meanwhile. It is the same reason as for [the connections](https-port.md#in-short).

**Why it waits, and gets no error.** A service with many small calls at once doesn't notice it. One with a few large ones gets slower, which is what it should do anyway.

**A call without a body never waits,** so a service can always hold a device with `DELETE /released/{client}`, whatever else it has under way. The exception is `/messages`, for its answer.

**Why nodes have more.** A request of 8 MB can take up to 16 MB on its way to another node, and a bit for the names. So rules 1 and 4 together fix the bug: what one node takes, the next takes too.

## What it takes now

Measured like the table above.

| What a service does | One | Eight at once | All it can, on 90 connections |
|---|---|---|---|
| Sends 1,000 pieces of firmware of 4 KB | 8 MB | 38 MB | |
| Sends the largest batch, 8 MB | 17 MB | 67 MB | 103 MB |
| Sends 60 MB, or a million messages | 1 MB, and `413` | 1 MB | |
| Asks for the last 1,000 messages, of 125 KB each | 10 MB | 49 MB | 140 MB |
| Both | | | 148 to 218 MB |
| Asks 50 times, and reads none of the answers | | | 13 MB |

**These are more than the 60 MB that the proposal had calculated.** The gateway really uses about 75 MB. The rest is freed memory that the system's allocator keeps for each of its threads, one for each core: this laptop has eight. With two threads the same service took 72 MB. It keeps that memory for the next call, so it doesn't grow with each one.

**So plan about 250 MB of a node's memory for services,** on eight cores, and less on fewer. Two services at their limit at the same time weren't measured.

A batch of 8 MB for 1,000 devices on another node took 100 MB on the node that passed it on.

## What changes for a service

- **More than 8 MB or 1,000 messages in one request fail.** Send several requests. With 1,000 commands in each it is still fast: one took under 0.1 s, to devices that weren't connected.
- **`/messages` may give fewer than asked,** if they are large. It is meant for a quick look at one device. Whoever needs all reads [the view `inbox`](messages.md), which has no such limit.
- **A request should say its length** (`Content-Length`), as every usual library does by itself. Without it, it counts as 8 MB.
- **`503` can now also mean "too much under way".** Nothing was done, so the service may try again.
- **Two more numbers in `/stats`:** `http_waited` for calls that had to wait, and `http_waited_in_vain` for those that got `503`. A few waits are fine. Many mean that a service sends more than it should.

## The other ways

| | For | Against |
|---|---|---|
| **Only smaller requests** (rules 1 and 2) | The least code, and fixes the bug | 100 connections with 8 MB each are still over 1 GB |
| **A limit from the system,** such as a container's memory | Nothing to build. Have one anyway | It stops the whole gateway, with all its devices |
| **Read and send piece by piece,** and never hold it all | The least memory | "All or nothing" for a batch needs the whole batch. Much more code |
| **Take `/messages` away** | The worst case is gone | Small systems and the tests use it |

## What it doesn't do

- **It isn't exact.** The limits count the bytes of the requests and answers. What the gateway makes of them takes several times as much.
- **It doesn't count what waits for slow devices.** Each connected device can have 256 KB waiting, until it has read them. A service that sends as fast as it can to 1,000 connected devices took 263 MB in that way. With 10,000 that don't read it would be 2.5 GB, calculated. More for the same device gets `congested`.
- **It doesn't limit how often a service calls.** One that calls without end takes processor time.
- **While nodes with and without these limits run side by side,** a batch above 8 MB that an old one passes on can still get `unknown`.

## How it is tested

[test_service_memory.py](../tests/test_service_memory.py). Eight of its tests failed before the change.

1. A request that is too large gets `413` before its body is sent. Whoever sends it anyway can read the answer. One with 1,001 messages gets `400`, and nothing is sent.
2. The largest batch that is allowed reaches 400 devices on another node.
3. `/messages` gives the newest 4 MB of large messages, all 1,000 small ones, and one that is larger than 4 MB.
4. A service that has all its memory under way waits. Others don't, and neither does a call without a body.
5. One service sends and asks for all it can, on 100 connections. The memory stays below a limit, and another service holds a device within a second.
6. A thousand small calls on 50 connections: none has to wait.
7. A call that waited 30 seconds in vain gets its `503`, though it sent 8 MB that nobody took.

The order of those that wait, and the second that nodes have, are tested in [src/tests.rs](../src/tests.rs), where time costs nothing.
