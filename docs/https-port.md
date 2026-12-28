# A limit on connections to the HTTPS port

**Status: decided and built on 28 December 2026.** It is S14 in [security.md](security.md#what-is-built-and-what-isnt). Services and other nodes use this port, never devices.

## In short

- **A connection must show a valid token within 10 seconds.** At most 500 may still owe it, and when there are more, the oldest goes. So the port never fills up.
- **Before, a stranger on the services' network could stop the whole gateway, without a token.** With 1,010 connections, left half finished, no device and no service could connect.
- **A service that has shown its token** gets 100 connections of its own, so a fault in one can't shut out the others.
- **The devices' port has a similar hole,** which this doesn't close. It needs [a proposal of its own](#the-devices-port), next.

## What a stranger could do before

Measured on a laptop on 28 December 2026, before the change, with certificates on both ports as in real use.

**Each connection takes one of the files that the process may have open, and both ports share that number.** Under systemd it is
[1,024 unless one sets another](https://www.freedesktop.org/software/systemd/man/latest/systemd-system.conf.html#DefaultLimitCPU=). In the containers of our tests it is 524,288. With 1,024:

| | A device connects | A service calls |
|---|---|---|
| Before | Yes | Yes, in 4 ms |
| **A stranger holds 1,010 connections, each with half a request and no token** | **No** | **No** |
| After the stranger has left | Yes | Yes |

That is the worst moment for it: **nobody could hold a device then** (P6 in [security.md](security.md#what-is-protected)). The gateway also wrote some 20 lines a second to its log, all the same.

**A higher number only makes it take longer:** each idle connection also takes 33 KB of memory, so 100,000 of them take 3.3 GB.

**Nothing ended them.** The HTTP library sets no time limit by itself:

| A connection that | Ended |
|---|---|
| Never begins its TLS handshake | After 10 s |
| Sends a body, but no token | At once |
| **Does the handshake, then nothing** | Not within 45 s, and no limit is set |
| **Sends half a header, or a byte every 5 s** | The same |
| **Has a token, and sends half a body** | The same |
| **Got its answer, and stays** | The same |

**It needed no attacker.** A service that forgets to close its connections would have done the same, by mistake.

## The rules

| | A connection | At most | When there are more | Time |
|---|---|---|---|---|
| **1** | **Without a valid token so far,** also before and in its handshake | 500 | **The oldest is closed,** and the new one gets its place | 10 s from connecting, for all of it |
| **2** | **Of a service** that has shown its token | 100 for each name in `TOKENS` | The new one's request is answered `503`, and it is closed. The others go on | See 4 |
| **3** | **Of another node** | No limit | | See 4 |
| **4** | **Every one with a token** | | | A request must be complete within 30 s. An answer that nobody reads is given up after 30 s. Idle, it is closed after 120 s |

**Why the oldest goes, and not the new one waits.** If new ones waited for a place, 50 connections a second would keep all 500 taken, and the services out. That would protect the devices, but not the brake.
An honest caller needs its place only for a moment: half of the calls took less than 1.3 ms in all, the slowest of 100 took 4.1 ms. So the faster the stranger, the less time it leaves the honest ones, but
it must be very fast to matter. **Measured with the limits built,** on the same laptop, with 1,024 open files, while strangers did nothing but open new connections:

| Strangers | New connections a second | Calls of a service that failed | Half within | 99% within | A device |
|---|---|---|---|---|---|
| None | | 0 of 271 | 4.7 ms | 5.6 ms | Connects |
| One, no handshake | 17,754 | 0 of 392 | 2.0 ms | 6.3 ms | Connects |
| Four, no handshake | 8,370 | 0 of 419 | 4.6 ms | 5.5 ms | Connects |
| Four, handshake and half a request | 2,223 | 0 of 443 | 3.2 ms | 6.1 ms | Connects |

One call took 1.1 s, probably because its first packet was dropped and sent again. At 17,754 a second the oldest goes after 28 ms, calculated. Between far-away computers that could be too short.

**Why nodes have no limit.** They all share one name, and one that is refused can't deliver to devices. Whoever has their token can do far worse.

**Why 120 s.** A node keeps an idle connection for 90 s. If the gateway closed it first, a request could be lost on its way.

**`/ready` needs no token,** so a load balancer's checks fall under rule 1. They take milliseconds. One that keeps its connection must open a new one after 10 s.

## What else changed

- **The log says from which address a refused call came,** or whoever must find it has nothing to go by.
- **Three numbers in `/stats`,** for an alarm in monitoring: `http_connections` now, `http_no_token` for those closed without having shown one, and `http_too_many` for calls refused because the service had too many connections.
- **"Too many open files" is logged once a second** at most, with how often it happened.
- **At its start the gateway warns** if it may open fewer than 4,096 files. [running.md](running.md#open-files) has the rule.
- **No new setting.** The numbers are fixed, like the 10 s for a device's handshake, until somebody needs others.

## The other ways

| | For | Against |
|---|---|---|
| **One limit for all, and new ones wait** | The least code | 50 connections a second shut the services out |
| **A limit for each address** | Stops one computer | Services in containers often share an address. A broken service has the same one as the honest ones |
| **Client certificates for services** | A stranger gets no further than the handshake | The time before that needs the same limit. And each service needs a certificate, which was [put off](security.md#why-tokens-and-where-not) |
| **A proxy before the port** | HAProxy and nginx do this well | One more part to run, which sees every token. Whoever forgets it has no protection |
| **Only the network** | Nothing to build | It is there already, and is [never enough alone](security.md#in-short) |

## What it doesn't do

- **It doesn't make the network safe.** An attacker in there is a serious breach, whatever this port withstands. The network must be [closed and watched](production.md#the-services-network): these limits are the second line.
- **It doesn't stop a flood of handshakes.** Each took 0.35 ms of processor time, so some 3,000 a second keep one core busy. Only the network can stop that.
- **A service with a token can still fill the memory.** A request may have 64 MB: 20 unfinished ones of 20 MB took 400 MB. The 30 seconds end them, but 100 connections are enough for 6 GB. It takes a stolen token or a bad fault.
  A smaller limit needs a look at what services really send.
- **A token that was removed doesn't end its connections.** Each call is refused from then on, and the connection goes once it is idle for two minutes.
- **It doesn't help the devices' port.**

## The devices' port

**The same hole is there, and that port is open to the internet.** 1,100 connections that never began a handshake kept the services out too. There they end after 10 s, but a stranger can open new ones: with 1,024 files, about 100 a second are enough.
After the handshake, a device needs its certificate, so nobody else gets further.

"The oldest goes" doesn't fit there as it is: a device on a poor mobile network may need seconds for its handshake, and thousands come back at once after a failure. So it needs its own numbers and its own tests.

**No limit in the gateway stops a large attack from the internet.** [production.md](production.md#the-devices-port) says what does.

**Until then:** allow the gateway many open files, such as 524,288. That much takes 52,000 new connections a second.

## How it is tested

| | Where |
|---|---|
| With 1,024 open files, a stranger opens 1,100 connections with half a request. A device connects, a service holds a device, and the oldest are gone | [test_https_port.py](../tests/test_https_port.py) |
| Without a token, a connection ends after 10 s: with no handshake, silent, with half a header, with a byte each second, and after `/ready` | The same |
| With one, half a request ends after 30 s, and an answer that nobody reads too | The same |
| A service's 101st connection gets `503`. Another service and another node are served | The same |
| A connection that is used again after a minute works, also between nodes | The same |
| An idle one ends after 120 s, and the other limits | [tests.rs](../src/tests.rs), with a clock that jumps |

Nine of the eleven tests in `test_https_port.py` failed before the change. The other two are about what must go on working.

## Decided

By the owner, on 28 December 2026:

1. **The oldest without a token goes,** at 500, after 10 s at the latest.
2. **100 connections for each service,** and none refused between nodes.
3. **The time limits with a token:** 30 s for a request, 30 s for an unread answer, 120 s idle.
4. **The devices' port next,** as a proposal of its own.
5. **Say clearly where the gateway's protection ends.** The services' network must be safe and watched, and a real service with an SLA needs the provider's protection too: [production.md](production.md).
