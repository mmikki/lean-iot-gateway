# How much memory a service may take

**Status: a proposal, of 28 December 2026. Nothing of it is built.** It is S16 in [security.md](security.md#what-is-built-and-what-isnt), and about services that have a valid token.

## In short

- **Today a single service can take gigabytes of a node's memory,** by mistake. When there is no more, the system stops the gateway, and **all its devices lose their connection.**
- **The proposal:** a request may have 8 MB and 1,000 messages, an answer 4 MB of messages, and each service 16 MB at once. What is more waits for its turn. So a service only slows down itself.
- **It also fixes a bug:** a large batch fails when its devices are on another node.

## What happens today

Measured on a laptop on 28 December 2026. Repeated, the figures differ by about a tenth. The devices of the sent messages were not connected: one that is can take 256 KB more, until it has read them.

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
- **The number of connections isn't enough as a limit:** [100 for each service](https-port.md#the-rules), with 64 MB each, are 6 GB.

### The bug

A batch goes on to another node if its devices are connected there. On that way it takes twice the space, as its bytes are written in hexadecimal. But the other node also takes 64 MB at most:

| A batch of | To the node that has the devices | To another node |
|---|---|---|
| 30 MB | All `sent` | All `sent` |
| **35 MB** | All `sent` | **All `unknown`.** The other node answered `413`, so nothing was sent |

`unknown` is meant for "it may have arrived". Here it surely didn't, and never will, however often the service tries again. Nobody has met this, as real batches are far smaller.

## The rules

| | | At most | What is more |
|---|---|---|---|
| **1** | **A request** | 8 MB, and 1,000 messages in `/publish` | `413`, before it is read. `400` for too many messages, and none of them is sent |
| **2** | **An answer of `/messages`** | 4 MB of messages, but always one | Only the newest that fit |
| **3** | **All that one service has under way** | 16 MB, answers too | It waits, for as long as [a request may take](https-port.md#the-rules), 30 s |
| **4** | **What another node passes on** | 20 MB for each request, 128 MB for all nodes together | As above |

**Why 8 MB and 1,000.** 1,000 pieces of firmware of 4 KB fit in, the largest thing that we know a use for. The other lists, such as `/release`, take 1,000 already.

**Why each service has its own 16 MB.** One limit for all would be simpler. But then one service could use it up, and nobody could hold a device meanwhile. It is the same reason as for [the connections](https-port.md#in-short).

**Why it waits, and gets no error.** A service with many small calls at once doesn't notice it. One with a few large ones gets slower, which is what it should do anyway.

**Why nodes have more.** A request of 8 MB can take up to 16 MB on its way to another node, and a bit for the names. So rules 1 and 4 together fix the bug: what one node takes, the next takes too.

**What a node needs then,** calculated from the measurements above: up to about 60 MB for each service that uses all it may, and about 250 MB for the other nodes. Today there is no such number.

## What changes for a service

- **More than 8 MB or 1,000 messages in one request fail.** Send several requests. With 1,000 commands in each it is still fast: one took under 0.1 s, to devices that weren't connected.
- **`/messages` may give fewer than asked,** if they are large. It is meant for a quick look at one device. Whoever needs all reads [the view `inbox`](messages.md), which has no such limit.
- **A request must say its length** (`Content-Length`), as every usual library does by itself. Without it, it counts as 8 MB.

## The other ways

| | For | Against |
|---|---|---|
| **Only smaller requests** (rules 1 and 2) | The least code, and fixes the bug | 100 connections with 8 MB each are still over 1 GB |
| **A limit from the system,** such as a container's memory | Nothing to build. Have one anyway | It stops the whole gateway, with all its devices |
| **Read and send piece by piece,** and never hold it all | The least memory | "All or nothing" for a batch needs the whole batch. Much more code |
| **Take `/messages` away** | The worst case is gone | Small systems and the tests use it |

## What it doesn't do

- **It isn't exact.** The limits count the bytes of the requests and answers. What the gateway makes of them takes up to about 3.5 times as much.
- **It doesn't limit how often a service calls.** One that calls without end takes processor time.

## How it would be tested

The first four must fail with today's gateway:

1. A request of 9 MB gets `413` at once, before its body is sent, and one with 1,001 messages gets `400`, with nothing sent.
2. The largest batch that is allowed reaches devices on another node.
3. `/messages` gives the newest 4 MB of large messages, and all 1,000 small ones.
4. One service sends and asks for all it can, on 100 connections. The memory stays below a limit, and another service holds a device within a second.
5. Many small calls at once are as fast as before.
6. The real client, in all its scenarios.

Then the table above is measured again.

## To decide

1. **8 MB and 1,000 messages for each request,** 4 MB for an answer of `/messages`.
2. **16 MB for each service at once,** and what is more waits.
3. **Fix the bug with it,** by letting nodes pass on up to 20 MB.
