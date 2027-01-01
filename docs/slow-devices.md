# What waits for slow devices

**Status: built and tested, 28 December 2026.** It is S17 in [security.md](security.md#what-is-built-and-what-isnt).

## In short

- **A device that doesn't read makes the gateway keep what it should get.** That is usual: a device in a tunnel doesn't read either.
- **It was also a way to attack.** Whoever had the certificate of one device could fill a node's memory with answers to that device, even while it was held. And a service, broken or broken into, could fill 400 KB for each device that didn't read: 4 GB for 10,000.
- **Now** each device always has 8 KB of its own, and all together share 64 MB for more. Whoever doesn't take its answers isn't read any further.
- **Nothing changes for a usual device or service.** The client takes messages of [1 KB](https://github.com/mmikki/lean-c-iot-client/blob/v0.12.0/docs/cloud-guide.md), unless its application is built for more.

## Who could use it, and what they need

| Who | Needs | Could take, before | Now |
|---|---|---|---|
| **A stranger** | Nothing | Nothing here: without a certificate there is no connection. [The port's own limits](device-port.md) are for them | The same |
| **Somebody with one device's certificate,** also of a held device | The device, or its key | **All memory, in days** with the usual limits for a device | About 180 KB |
| **Somebody with many certificates** | Many devices, or their keys | The same, faster | That for each of them |
| **Somebody with a service's token** | The token, and devices that don't read just then | 400 KB for each such device, 4 GB for 10,000 | About 320 MB for 10,000 |

"Now" is calculated for the last three: a packet of 128 KB that is being read, 8 KB of answers, and the largest single answer, 43 KB.

## What happened before

Measured on a laptop on 28 December 2026, with packets of the size that real networks have.

### What services send

Each device could have 256 KB waiting. More got `congested`, and was dropped. Nothing limited all devices together.

| Sent to each device, and none reads | Memory for each | With TLS | 10,000 devices with TLS, calculated |
|---|---|---|---|
| A command of 200 bytes | 1 KB | 1 KB | 10 MB |
| 8 more of 1 KB | 9 KB | 16 KB | 160 MB |
| **As much as it can** | **298 KB** | **406 KB** | **4 GB** |

- **It is quick:** a service filled 2,000 devices in 2 seconds. [The limits for each service](request-memory.md) didn't stop it, as each call ends at once.
- **A mistake in a service is enough,** such as a loop that sends a command again and again until the device answers.
- **It took more than 256 KB,** because the buffers grow in steps, and TLS keeps a part of its own.
- **The operating system** keeps up to 70 KB more for each device.

### What the gateway answers: a bug

The gateway answers what a device sends: each message with QoS 1, each ping, each subscription. **These answers had no limit.** So a device that sent and never read made the gateway grow until it ended, or the device went.

| A device that never reads, and sends | Its limits | In | The gateway took |
|---|---|---|---|
| Pings | The usual ones | 85 s | 0.1 MB |
| **Subscriptions to 40,000 topics each** | The usual ones | 85 s | **6.8 MB, and more all the time** |
| Pings | None | 12 s | 127 MB |
| Subscriptions to 40,000 topics each | None | 12 s | 279 MB |

- **[The usual limits](limits.md) made it slow, but didn't stop it.** After a minute the device was held, with an alarm, and went on. At 128 KB a second it got about 43 KB of answers a second: 150 MB in an hour, 3.7 GB in a day, calculated.
- **Holding it wasn't enough. Shutting it out was,** as that ends the connection.

## The rules

| | | At most | What is more |
|---|---|---|---|
| **1** | **Each device's own** | 8 KB, always | Comes from the 64 MB |
| **2** | **All devices of a node together** | 64 MB | `congested`, as today |
| **3** | **Each device** | 256 KB, as today | `congested`, as today |
| **4** | **Answers to a device** | 8 KB, and the one that is too many | It isn't read until it has taken them. If that takes 1.5 times its keep-alive, the connection ends (0x8D) |

**Why 8 KB of its own.** If all shared one limit, some 250 devices that don't read could use it up, and no other device would get a command. With 8 KB each, every device can still get eight of the largest messages that the client usually takes.

**Why 64 MB for the rest.** It is as much as for [the messages that wait for the database](compatibility.md#decided). It is enough for 1,000 slow devices with 64 KB each at once.

**Why `congested`.** Services know it already, and it says the truth: the message wasn't sent, so try later. No service must change.

**Why the device isn't read.** The gateway does the same when [the database is slow](compatibility.md#decided). A device that is only slow loses nothing, and one that never reads stops itself.

## What it takes now

Measured with the tests' limits for a device, which allow it nearly everything.

| | Before | Now |
|---|---|---|
| A service sends 1,000 devices that don't read all it can | 284 MB | About 160 MB. It varies: 135 to 206 |
| One device sends pings for 14 s, and takes no answer | 148 MB | Nothing that could be measured. The connection ended after 9 s |
| The same with subscriptions | 206 MB | The same |
| The same with messages | 149 MB | The same |

**What a node needs,** calculated: 8 KB for each device and 64 MB, times 2.2 for what the buffers add, as measured above without TLS. For 10,000 devices that is about 320 MB, instead of 4 GB. That is if all of them stop reading at once.

## What changes

- **While many devices are slow,** a message above 8 KB may get `congested` although its device has nothing waiting. The service sends it again later.
- **Three more numbers in `/stats`:** `down_waiting_bytes` is how much of the 64 MB is used now, `down_congested` counts messages that were dropped, and `answers_not_taken` counts devices whose connection ended for rule 4. **The last one should be 0.** Anything else is a broken device or an attack.
- **No new setting.** The numbers are fixed until somebody needs others.

## The other ways

| | For | Against |
|---|---|---|
| **A smaller limit for each device,** 32 KB | One number to change | Still 500 MB for 10,000 devices. And larger messages could never be sent |
| **End the connection of a device that takes nothing for a minute** | Its memory is free at once | A device in a tunnel must connect again, with a new TLS handshake. That costs it more data and battery than waiting. One that is really gone is noticed after 1.5 times its keep-alive already |
| **Drop the oldest message for the new one** | The newest command counts most | The service was told `sent` for the old one |
| **Keep them in the database** | No limit | Then the gateway is a message broker. [It was decided](compatibility.md#mqtt) that services send again (M15) |
| **Refuse subscriptions to many topics** | Closes the worst case of the bug | Pings and messages remained |

## What it doesn't do

- **It doesn't say which service sends too much.** `congested` is in its answers, so its own monitoring should count them.
- **It doesn't make a slow device faster.** A service should wait for a reply before it sends the next command.
- **It doesn't count what the operating system keeps,** up to 70 KB for each device.

## How it is tested

[test_slow_devices.py](../tests/test_slow_devices.py). Four of its five tests failed before the change.

1. A service sends 1,000 devices that don't read all it can. The memory stays below a limit.
2. Meanwhile another device gets its commands, and an answer to its ping. Only a message of 100 KB gets `congested`.
3. When the slow devices read on or leave, that message gets through, and in the end no room is lost.
4. An attacker with one device's certificate sends pings, subscriptions or messages without end, and takes no answer. The memory stays below a limit, and the connection ends.
5. A device that sends 500 subscriptions at once, and reads only later, gets all 500 answers in their order.
