# A limit on unfinished connections to the devices' port

**Status: decided and built on 28 December 2026.** It is S15 in [security.md](security.md#what-is-built-and-what-isnt). This port is open to the internet.

## In short

- **Places and handshakes are shared by address.** Who has the most unfinished connections loses one first, and handshakes go to each address in turn. So one stranger, or a hundred, only gets in their own way.
- **Before, one stranger without a certificate could keep every new device out.** The devices already connected went on, but slower.
- **It doesn't stop a large attack.** From thousands of addresses, the connected devices go on, but [new ones hardly get in](#what-it-doesnt-do). [Only the provider can stop that](production.md#the-devices-port).

## What a stranger could do before

Measured on a laptop on 28 December 2026, before the change.

### Use up the open files

A connection has 10 seconds for its handshake and 10 more for its CONNECT. How many there may be at once wasn't limited. With 1,024 open files, 1,100 connections that said nothing kept out the services as well, and so [everybody](https-port.md#what-a-stranger-could-do-before).
About 100 new ones a second kept it so. With 524,288 it takes 52,000 a second.

### Use up the processor

| What a connection does | Processor time in the gateway | Memory while it waits |
|---|---|---|
| Nothing | 0.03 ms | 12 KB |
| **Only the first message of the handshake.** The stranger needs no certificate, and can send the same bytes each time | **0.28 ms** | 15 KB |
| All that a real device does until it is connected | 1.3 ms | |

So the stranger pays nearly nothing, and we pay for a signature. With the gateway on one core, and four processes on the same laptop that did only this:

| | Flood | A message is acknowledged, half within | 99% within | A new device connects, half within | The slowest |
|---|---|---|---|---|---|
| **Quiet** | | 1 ms | 4 ms | 0.04 s | 0.05 s |
| **`HANDSHAKES` not set,** which was the default | 3,100 a second | **55 ms** | 108 ms | **4.7 s** | 9.7 s |
| **`HANDSHAKES=300`** | All that were let in | 1 ms | 4 ms | **8.0 s** | 8.6 s |

- **The connected devices were safe with `HANDSHAKES`.**
- **New devices paid for it.** They stood in one line with the stranger's connections. lean-c-iot-client [gives up a handshake after 10 seconds](https://github.com/mmikki/lean-c-iot-client/blob/v0.12.0/include/iotc/iotc_config.h),
  so with a real network in between, many wouldn't have got in at all. Only 5 new devices were tried here.

## What it does now

The same laptop and one core, with strangers that send the first message of the handshake again and again, as fast as they can:

| The flood comes from | How fast | A message is acknowledged, half within | 99% within | New devices |
|---|---|---|---|---|
| **One address, before,** with `HANDSHAKES=300` | 407 a second: more weren't let in | 2 ms | 3 ms | 3 of 4 got in, after 8.1 s |
| **One address, now,** with the default | 43,000 a second | 4 ms | 7 ms | **195 of 196 got in, half within 0.16 s,** the slowest after 0.18 s |
| **40,000 addresses, now** | 10,500 a second | 2 ms | 17 ms | **None of 548 tries in 8 s** |

The gateway took 120 MB of memory meanwhile.

## The rules

**1. At most 10,000 unfinished connections, and never more than a quarter of the open files.** Unfinished means until the gateway has accepted the CONNECT. When there are more, **the address with the most of them loses its oldest.** If all have the same number, the oldest of all goes.

**2. Handshakes take turns by address.** A connection joins the line when its first message has come, so a silent one costs no turn. The next turn goes to the address that has waited longest since its last one.
The line is as long as 8 seconds' work, or devices would give up just when their turn comes. When it is full, the address with the most in it loses its newest.

**3. `HANDSHAKES` gets a default: 300 a second for each core,** so 1,200 on a node with 4 cores. One real device takes 1.3 ms, so that is at most some 40% of the processor, and leaves the rest for those that are connected.
Rule 2 needs it: without a limit there is no line, and so no turns. A server's core may be slower than the laptop's: measure it, and set your own number. 0 means no limit, as before.

### Why by address

What a stranger needs to keep out a device whose handshake takes 3 seconds, as on a poor mobile network. Calculated for 10,000 places:

| When all places are taken | From one address | From very many |
|---|---|---|
| **New ones wait** | 1,000 connections a second | The same |
| **The oldest goes,** as on [the HTTPS port](https-port.md#the-rules) | 3,300 a second | The same |
| **The address with the most loses its oldest** | **Can't: it only closes its own** | 3,300 a second, from 10,000 addresses |

**Many devices behind one address,** as mobile operators often have it, are safe too, as long as the stranger has more unfinished connections than they have. No address is ever blocked, so nobody must maintain a list, and nobody honest gets onto one.

### Why the oldest there, and the newest here

- **Among the unfinished (rule 1) we wait for them.** An honest device is soon done, so the oldest is the least likely to be one.
- **In the line (rule 2) they wait for us.** The oldest is next, and closing it would waste its whole wait.

### What it costs honest devices

- **When a whole fleet comes back at once,** after a failure, the line is full of honest devices. Those who don't fit are closed and try again after their own pause, up to 60 seconds.
  With 300 a second for each core, a node with 4 cores takes 100,000 devices in 83 seconds at best. Without a limit it would be about 33 seconds, with no processor time left for anything else.
- **10,000 unfinished connections take 150 MB.**

## What must be right around it

**The gateway must see the devices' own addresses.** If a load balancer puts its own in their place, all are one address, and rule 1 becomes "the oldest goes". Nothing breaks, but the protection is weaker.
A Network Load Balancer in AWS [keeps them, but not by default for targets given by IP address](https://docs.aws.amazon.com/elasticloadbalancing/latest/network/load-balancer-target-groups.html), and
[Global Accelerator keeps them if the load balancer has a security group](https://docs.aws.amazon.com/global-accelerator/latest/dg/about-endpoints-caveats.html). Cloudflare Spectrum doesn't.

## What else changed

- **Three numbers in `/stats`:** `unfinished` connections now, `unfinished_closed` because there were too many, and `handshakes_refused` because the line was full. If the second or third rises, wake somebody: it is an attack, or the whole fleet is coming back.
- **The gateway takes every connection at once,** and lets it wait inside. Before, the operating system kept them in a line of its own, where nobody can tell one address from another.

## The other ways

| | For | Against |
|---|---|---|
| **Only a limit, and the oldest goes** | Half the code. The open files are safe | New devices still stand in line behind the stranger |
| **Block an address that opens many** | Simple to explain | Behind one address can be a thousand honest devices. And what blocks can be made to block the wrong one |
| **Make the stranger pay first:** a puzzle before the handshake | Hits exactly this attack | No TLS client has it, nor does ours |
| **Leave it to the provider** | Nothing to build | We found [no provider that promises to stop this kind](production.md#the-tls-handshake-is-the-hard-one). One laptop may be too little for them to notice |
| **Answer with a cheaper signature** | Less work for each | The server's key can be P-256 already, one of the cheapest |

## What it doesn't do

- **Against thousands of addresses, new devices hardly get in.** The connected ones go on. With 10,500 handshakes asked for each second and time for 300, a device has a chance of some 3% with each try, and pauses up to a minute between them.
  Before the change, 3 of 4 got in after 8 s in the same measurement. But that was because these strangers waited politely in the same line, 407 a second. A real one needn't, and then the chance is the same. This is where [the provider and spare capacity](production.md#the-devices-port) come in.
  A later step could prefer addresses from which a device has connected lately. It isn't planned.
- **It doesn't help against traffic that fills the line,** or SYN floods. The gateway never sees them.
- **A stolen device with a real certificate** gets past it. [Its limits](limits.md) come after that.

## How it is tested

| | Where |
|---|---|
| With 1,024 open files, one address opens 1,100 silent connections. A device from another address connects, and a service calls | [test_device_port.py](../tests/test_device_port.py) |
| One address sends first messages without end, and the gateway takes 50 handshakes a second. A device from another connects within a second, and 20 behind one address within three | The same |
| A device with a certificate that never sends its CONNECT counts as unfinished. When all have left, none is | The same |
| 300 devices, each from its own address, come back at once. All get in with their first try, at the pace that was set | The same |
| Who loses a place, whose turn it is, and what happens when all have the same | [tests.rs](../src/tests.rs) |
| The real client, in all its scenarios | `scripts/check.sh real-client health firmware`, on a developer's computer, and on GitHub every week |

The first two failed before the change, as the device's handshake took too long.

## Decided

By the owner, on 28 December 2026:

1. **At most 10,000 unfinished connections,** or a quarter of the open files. The address with the most loses its oldest.
2. **Handshakes by address in turn,** in a line of 8 seconds.
3. **`HANDSHAKES` by default 300 for each core.** 0 still means no limit.
