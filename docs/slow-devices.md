# What waits for slow devices

**Status: a proposal, of 28 December 2026. Nothing of it is built.** It is S17 in [security.md](security.md#what-is-built-and-what-isnt).

## In short

- **A device that doesn't read makes the gateway keep what it should get.** That is usual: a device in a tunnel doesn't read either.
- **Today that has two gaps.** A service can fill 400 KB for each device that doesn't read: 4 GB for 10,000 devices. And **a single broken device can fill the memory with answers to itself,** without any limit.
- **The proposal:** each device always has 8 KB of its own. All together share 64 MB for more. And whoever doesn't take its answers isn't read any further.
- **Nothing changes for a usual device or service.** The client takes messages of [1 KB](https://github.com/mmikki/lean-c-iot-client/blob/v0.7.0/docs/cloud-guide.md), unless its application is built for more.

## What happens today

Measured on a laptop on 28 December 2026, with packets of the size that real networks have.

### What services send

Each device may have 256 KB waiting. More gets `congested`, and is dropped. Nothing limits all devices together.

| Sent to each device, and none reads | Memory for each | With TLS | 10,000 devices with TLS, calculated |
|---|---|---|---|
| A command of 200 bytes | 1 KB | 1 KB | 10 MB |
| 8 more of 1 KB | 9 KB | 16 KB | 160 MB |
| **As much as it can** | **298 KB** | **406 KB** | **4 GB** |

- **It is quick:** a service filled 2,000 devices in 2 seconds. [The limits for each service](request-memory.md) don't stop it, as each call ends at once.
- **It takes a mistake in a service,** such as a loop that sends a command again and again until the device answers.
- **It takes more than 256 KB,** because the buffers grow in steps, and TLS keeps a part of its own.
- **The operating system** keeps up to 70 KB more for each device.

### What the gateway answers: a bug

The gateway answers what a device sends: each message with QoS 1, each ping, each subscription. **These answers have no limit.** So a device that sends and never reads makes the gateway grow until it ends, or the device goes.

| A device that never reads, and sends | Its limits | In | The gateway took |
|---|---|---|---|
| Pings | The usual ones | 85 s | 0.1 MB |
| **Subscriptions to 40,000 topics each** | The usual ones | 85 s | **6.8 MB, and more all the time** |
| Pings | None | 12 s | 127 MB |
| Subscriptions to 40,000 topics each | None | 12 s | 279 MB |

- **[The usual limits](limits.md) make it slow, but don't stop it.** After a minute it was held, with an alarm, and went on. At 128 KB a second it gets about 43 KB of answers a second: 150 MB in an hour, 3.7 GB in a day, calculated.
- **It takes a device with a valid certificate,** and one that is broken in an odd way, or stolen. Nobody has met this.

## The rules

| | | At most | What is more |
|---|---|---|---|
| **1** | **Each device's own** | 8 KB, always | Comes from the 64 MB |
| **2** | **All devices of a node together** | 64 MB | `congested`, as today |
| **3** | **Each device** | 256 KB, as today | `congested`, as today |
| **4** | **Answers to a device** | 8 KB, and the one that is too many | It isn't read until it has taken them. If that takes 1.5 times its keep-alive, the connection ends |

**Why 8 KB of its own.** If all shared one limit, some 250 devices that don't read could use it up, and no other device would get a command. With 8 KB each, every device can still get eight of the largest messages that the client usually takes.

**Why 64 MB for the rest.** It is as much as for [the messages that wait for the database](compatibility.md#decided). It is enough for 1,000 slow devices with 64 KB each at once.

**Why `congested`.** Services know it already, and it says the truth: the message wasn't sent, so try later. No service must change.

**Why the device isn't read.** The gateway does the same when [the database is slow](compatibility.md#decided). A device that is only slow loses nothing, and one that never reads stops itself.

**What a node needs then,** calculated: 8 KB for each device and 64 MB, times 1.6 for what the buffers and TLS add. For 10,000 devices that is about 230 MB, instead of 4 GB. That is if all of them stop reading at once.

## What changes

- **While many devices are slow,** a message above 8 KB may get `congested` although its device has nothing waiting. The service sends it again later.
- **Two more numbers in `/stats`:** `down_waiting_bytes` now, and `down_congested` for messages that were dropped for it.
- **No new setting.** The numbers are fixed until somebody needs others.

## The other ways

| | For | Against |
|---|---|---|
| **A smaller limit for each device,** 32 KB | One number to change | Still 500 MB for 10,000 devices. And larger messages could never be sent |
| **End the connection of a device that takes nothing for a minute** | Its memory is free at once | A device in a tunnel must connect again, with a new TLS handshake. That costs it more data and battery than waiting. One that is really gone is noticed after 1.5 times its keep-alive already |
| **Drop the oldest message for the new one** | The newest command counts most | The service was told `sent` for the old one |
| **Keep them in the database** | No limit | Then the gateway is a message broker. [It was decided](compatibility.md#mqtt) that services send again (M15) |
| **Refuse subscriptions to many topics** | Closes the worst case of the bug | Pings and messages remain |

## What it doesn't do

- **It doesn't say which service sends too much.** `congested` is in its answers, so its own monitoring should count them.
- **It doesn't make a slow device faster.** A service should wait for a reply before it sends the next command.
- **It doesn't count what the operating system keeps,** up to 70 KB for each device.

## How it would be tested

The first three must fail with today's gateway:

1. A service sends 1,000 devices that don't read all it can. The memory stays below a limit.
2. A device sends subscriptions and pings, and never reads. The memory stays below a limit, and the connection ends after 1.5 times the keep-alive.
3. The same device begins to read before that, and gets all its answers.
4. While the 64 MB are used up, another device gets a command, and an answer to its ping.
5. When the slow devices leave or read on, a large message gets through again. So no room is ever lost.
6. The real client in all its scenarios, and the firmware update.

## To decide

1. **8 KB for each device, and 64 MB for all together.** More gets `congested`.
2. **The bug:** a device that doesn't take its answers isn't read any further, and its connection ends after 1.5 times its keep-alive.
3. **A device that only takes nothing stays connected,** as today.
