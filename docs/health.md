# The health report

What a device tells of its own condition, how often, and what that costs. It works with any cloud, not only with this gateway.

**The contract is lean-c-iot-client's,** and if this page disagrees with it, the contract is right:

| | |
|---|---|
| [health-report.md](https://github.com/mmikki/lean-c-iot-client/blob/v0.12.0/docs/health-report.md) | What each part is for, when it is sent, what a modem's trouble looks like, and the client's API |
| [health.schema.json](https://github.com/mmikki/lean-c-iot-client/blob/v0.12.0/api/schemas/health.schema.json) | Every field, with its number |
| [The domain `health`](https://github.com/mmikki/lean-c-iot-client/blob/v0.12.0/api/schemas/recon/domains/health.schema.json) | How the cloud sets the interval |
| [cloud-guide.md](https://github.com/mmikki/lean-c-iot-client/blob/v0.12.0/docs/cloud-guide.md), section 5 | What a cloud does with the reports |

This page has what a cloud's builder needs first, the whole calculation of the cost, and why it was decided so.

**Status:** decided on 27 December 2026. **In the client since release 0.7.0,** of 28 December, also in its reference firmware: an optional module, which an application must turn on. The modem's part was tried with a simulated modem only.
**The gateway passes real reports on,** also from a held device. That was tested on 28 December 2026 with that release ([section 11](#11-what-is-next)).

## The decisions in short

| | Decided | Mainly because |
|---|---|---|
| **Format** | **JSON,** and each field also has a fixed number | People and tools read it as it is, in a crisis too. The numbers keep the way to CBOR open |
| **How often** | **Every hour,** and at once when a problem begins or ends | Hourly costs little, and what is urgent doesn't wait for the hour |
| **Keep-alive** | **300 s as the default** | 60 s costs 5 times as much, more than any report |
| **Every system must provide** | Work **expected and done**, and its **problems now** | Only the application knows whether the device does its job |
| **The connection** | A part of its own: `link` for every device, and `cellular` if it has a modem | Wireless is often the main trouble, and many fleets are mixed |

[Section 9](#9-why-it-was-decided-so) has the whole reasoning, what speaks against it, and when to think again.

## 1. What it costs

Measured on 27 December 2026 between the real client 0.6.0 and this gateway: MQTT 5, TLS 1.3, IPv4.

### Every byte of one exchange

The two reports are the example in [section 3](#3-what-is-reported), without and with the part about the modem. Each exchange is three packets: the message, its answer, and TCP's acknowledgement of the answer. All three are counted.

| Bytes | Ping | Fixed connection, CBOR | Fixed connection, JSON | With modem, CBOR | With modem, JSON |
|---|---|---|---|---|---|
| **The report itself** | 0 | **112** | **510** | **203** | **959** |
| MQTT | 4 | 32 | 32 | 32 | 32 |
| TLS | 57 | 47 | 49 | 52 | 48 |
| TCP | 60 | 60 | 60 | 60 | 60 |
| IP | 60 | 60 | 60 | 60 | 60 |
| **Together** | **181** | **311** | **711** | **407** | **1,159** |
| Compared with a ping | | 1.7 times | 3.9 times | 2.2 times | 6.4 times |
| CBOR saves | | **56%** | | **65%** | |

- **CBOR** here means numbers for the names. With the same names as JSON it saves only about 20%.
- **About 200 bytes are the same whatever the report says.** So CBOR makes the report itself 78% smaller, but the exchange 56 to 65%.
- **MQTT:** 20 of its bytes are the topic, `d2c/DEMO-0001/health`. 4 are the answer.
- **TLS:** 22 bytes for each record, and the client fills its own up to a multiple of 16. That is why the TLS row isn't the same everywhere.
- **More on some networks:** 12 bytes a packet with TCP timestamps, as on Linux, and 20 with IPv6. What the radio adds isn't counted, and operators normally don't charge for it.
- **What is measured:** the ping. The reports are calculated, as no client sent them yet. The same formula gives exactly what was measured for a ping, a message of about 10 bytes (215) and a registration of 298 bytes.
- **Connecting again** takes about 3,200 bytes with TLS, without the registration. A cloud's longer certificates make it more.

**When the client pings:** when it has sent nothing, **or received nothing**, for a whole keep-alive. The second rule finds a dead connection. It has a surprising result, also measured:

- **A QoS 1 message replaces a ping,** as its acknowledgement comes back.
- **A QoS 0 message doesn't.** The client that sent only QoS 0 pinged all the same. A rare QoS 0 message and a ping cost 370 bytes, a QoS 1 message 215. So for a device that sends seldom, **QoS 1 is the cheaper one.**

### A month with a keep-alive of 300 s

One device with a modem that sends nothing else, pings included. Without any report it is 1.56 MB.

| Report | CBOR | JSON | CBOR saves |
|---|---|---|---|
| Every 300 s, so **in place of every ping** | 3.52 MB | 10.01 MB | 65% |
| Every 15 minutes | 2.21 MB | 4.38 MB | 49% |
| **Every hour** | **1.73 MB** | **2.27 MB** | **24%** |
| Every day | 1.57 MB | 1.59 MB | 1% |

**CBOR every 15 minutes takes the same data as JSON every hour.** That is the best argument for CBOR.

The same for 10,000 devices, in money:

| Report | CBOR | JSON | CBOR saves |
|---|---|---|---|
| Every 300 s | $1,190 | $3,140 | $1,950 |
| Every 15 minutes | $710 | $1,360 | $650 |
| **Every hour** | **$530** | **$690** | **$160** |
| None | $470 | $470 | |

So with JSON the hourly report costs **about 2 cents per device and month**, and CBOR would save 1.6 of them. On a fixed connection the data is normally free, and only the messages cost: $11 for all 10,000.

Mobile data at $0.03 per MB, one provider's [list price](https://www.hologram.io/pricing/); its older price list says [3 to 7 times as much](https://docs.hologram.io/guides/troubleshooting/2023-sim-and-data-pricing), and CBOR then saves
that much more. Included are AWS IoT Core's [prices](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AWSIoT/current/eu-north-1/index.json) in Stockholm: $1.20 per million messages, and $0.36 for one rule with one action.
Not included are its connections: $41, the same everywhere.

### What the keep-alive does

| Keep-alive | Pings only | With JSON every hour | 10,000 devices |
|---|---|---|---|
| 60 s, as the client's reference applications had until 0.6.0 | 7.82 MB | 8.52 MB | $2,570 |
| **300 s** | **1.56 MB** | **2.27 MB** | **$690** |
| 1,200 s, the most AWS allows | 0.39 MB | 1.10 MB | $340 |

### What the clouds charge for

- **Pings are free of charge at** [AWS](https://aws.amazon.com/iot-core/pricing/additional-details/) and [Azure](https://learn.microsoft.com/en-us/azure/iot-hub/iot-hub-devguide-pricing). Every report is a message with a price, the same for JSON and CBOR.
  So a ping is expensive in mobile data only. On Ethernet or Wi-Fi it costs next to nothing.
- **Azure IoT Hub** sells [400,000 messages a day](https://azure.microsoft.com/en-us/pricing/details/iot-hub/) as one S1 unit for [$25 a month](https://prices.azure.com/api/retail/prices?$filter=serviceName%20eq%20%27IoT%20Hub%27).
  For 10,000 devices the hourly report takes 0.6 units, one every 300 s 7.2.
- **With AWS,** [Basic Ingest](https://aws.amazon.com/iot-core/pricing/) avoids the price of the message, but needs a topic of its own (`$aws/rules/...`). For $9 a month it isn't worth a second contract.
- **With this gateway** a message has no price. The hourly report as JSON with the modem's part takes about 0.3 GB a day in the database for 10,000 devices.

### On a battery

Not measured. After each exchange the network keeps the radio on for a while, and the device can't choose how long: [20 to 30 seconds](https://www.gsma.com/iot/wp-content/uploads/2022/03/MWC22-5G-IoT-Summit_05_Sony_5G-IoT-Energy-Efficiency.pdf),
in some networks [over a minute](https://developer.nordicsemi.com/nRF_Connect_SDK/doc/2.2.99-dev3/nrf/app_power_opt.html). So a ping probably costs nearly as much as a report, and CBOR hardly less than JSON. **What counts is how often the radio wakes,
not how many bytes it sends.** A report that goes together with another message is then nearly free.

## 2. The keep-alive

It decides more about cost than everything in the report. But it can't be as long as one likes: whatever is between the device and the cloud forgets a silent connection.

| Between them | Forgets after |
|---|---|
| AWS Network Load Balancer | [350 s](https://docs.aws.amazon.com/elasticloadbalancing/latest/network/update-idle-timeout.html). Can be set from 60 to 6,000 s if the gateway ends the TLS, as this one does |
| Mobile networks | It varies: [under 10 minutes](https://web.eecs.umich.edu/~zmao/Papers/netpiculet.pdf) at 11 operators in an older study, [30 minutes](https://developer.att.com/technical-library/network-technologies/network-timers) at AT&T |
| AWS IoT Core | Allows at most 1,200 s |

**A longer one gives up:**

- **Commands.** Once the path is forgotten, no command arrives until the device sends something. If a command must arrive within a minute, the keep-alive must be about a minute.
- **Noticing.** A dead connection is found after up to one keep-alive. The cloud waits 1.5 times that.
- **Too long costs more than it saves:** each lost connection takes as much data as about 18 pings, plus the registration.

**300 s is the default** (the owner, 27 December 2026: the most realistic for most integrators, as 60 s is very aggressive). It is just below the load balancer's 350 s, and below the 10 minutes. The cloud can already change it for each
device (domain `mqtt`, 30 to 1,200 s), so a product can start at 300 and try longer. The client's reference applications and its cloud guide have it since release 0.7.0; 0.6.0 had 60 s.
**The report shows whether it was too long:** `ended.ping_timeout` rises, while the modem's part shows nothing wrong. This is the best example of a number that pays for itself.

**Look for a second keep-alive below it.** The device's network stack may have one of its own, for TCP. The client's reference board had: on an idle connection it took 80 bytes every 23 s, about 9 MB a month, more than all the pings and reports together. It is off now.
The price: a dead idle connection is found after up to 305 s, where that one took 87 s ([the client's page](https://github.com/mmikki/lean-c-iot-client/blob/v0.12.0/docs/health-report.md), section 7).

## 3. What is reported

Each number must answer a question that somebody acts on. Otherwise it stays out.

```json
{
  "v": 1, "uptime_s": 864000, "interval_s": 3600,
  "client": {
    "connects": 4, "connect_failures": 1, "ended": {"resolve": 1, "ping_timeout": 2}, "connected_s": 863120,
    "published": 14402, "not_published": 2, "received": 37, "dropped": 0, "gated": 0,
    "rtt_min_ms": 95, "rtt_max_ms": 2310, "ack_max_ms": 2840, "longest_step_us": 1800
  },
  "platform": {"free_memory_min": 41200},
  "app": {"expected": 14400, "done": 14393},
  "problems": [{"code": "sensor_read", "since_s": 5400, "count": 118}],
  "link": {"type": "cellular", "downs": 3, "down_s": 512, "segments": 31200, "resent": 1870},
  "cellular": {
    "tech": "lte_m", "tech_s": {"lte_m": 861200, "gsm": 2288}, "operator": "24405", "roaming": false, "band": 20,
    "rsrp_dbm": -84, "rsrq_db": -17, "sinr_db": -2, "sinr_min_db": -6,
    "registrations_lost": 1, "rejects": {"15": 2},
    "pdp_drops": 2, "pdp_failures": 0, "pdp_causes": {"36": 2}, "pdp_address": "private",
    "cell_changes": 57, "modem_resets": 0, "tx_kb": 3710, "rx_kb": 940,
    "last_loss": {"layer": "pdp", "cause": 36, "lasted_s": 86400, "down_s": 190, "rsrp_dbm": -86, "sinr_db": -5}
  }
}
```

| Part | Written by | What it is for |
|---|---|---|
| `client` | The client, the same in every product | Is the connection stable, why does it end, do messages get lost, is the network or the cloud slow? |
| `platform` | The platform, as far as it knows | Does memory leak, is the battery low, does the flash wear out? |
| `app` | **Every application** | Does the device do its job? |
| `problems` | The client and the application | What is wrong now, and for how long? |
| `link` | The application, or the modem's driver. How much was sent again: the platform | What is it connected with, and how well does that work? |
| `cellular`, `wifi` | The modem's or the Wi-Fi's driver. Nothing writes `wifi` yet | Why does the wireless connection fail? |
| Any other name | The application | The product's own numbers, with a schema of its own |

**`app` is the most important part.** `expected` is how much work the application should have done by now, and `done` how much it did. What a unit of work is, the product says: a reading, a delivery, a cycle.
Only the application knows it. And it finds the worst failure: **the client answers pings while the application is dead.** The connection looks healthy, but `done` stands still.
Don't compare it with `client.published`, which counts the client's own messages too.

**`problems` says what is wrong at this moment,** as a counter may show a stall only once it has ended. An empty list means: I looked, and found nothing. **With `ended_s` a problem is over:** it says how long ago it ended, and stays in the reports until one arrives.
So a fault that comes and goes shows too: `{"code": "door_open", "since_s": 900, "ended_s": 610}`.

**For whoever reads the numbers:**

- **Counters run from the device's start.** A lost report loses nothing, as the next one says it all. Take the difference of two. After a restart, begin again from 0. A smaller `uptime_s` shows one, but not every one: the client's [cloud guide](https://github.com/mmikki/lean-c-iot-client/blob/v0.12.0/docs/cloud-guide.md), section 5, has the full rule.
- **Peaks** (`rtt_...`, `ack_max_ms`, `longest_step_us`, `sinr_min_db`) run from the last acknowledged report.
- **What isn't there isn't 0.** It isn't known, or not new: the modem's levels are told once. And a modem in much trouble leaves out its longest lists when the report gets too long, `tech_s` first. They count on, and come back later.
- **Ignore what you don't know.** Fields may be added, never changed.
- **At most 1,200 bytes.** So it fits in one packet, also on a mobile network, and is one message everywhere: AWS counts in 5 KB, Azure in 4 KB.
- **Not in it:** versions and the reason for the last start, as the registration has them; logs; the cell's number, and the numbers of the SIM and the modem; and anything else about people or places.

## 4. The connection, and the modem

In many IoT systems the wireless connection is the most common trouble. And it is the easiest to misjudge: everything looks like "the device is offline". So the report tells **which layer failed**:

```mermaid
flowchart LR
    A["Radio<br/>strength, noise"] --> B["Network<br/>registration, roaming"] --> C["PDP context<br/>the data connection"] --> D["TCP and TLS<br/>resent, round trip"] --> E["MQTT<br/>keep-alive"] --> F["Application<br/>work done"]
```

The first three only a modem has. So they are a part of their own, `cellular`.

- **`last_loss` keeps the moment** when the mobile connection was lost, as a device can't report while it is offline. Its `layer` is the lowest one that failed: `radio`, `network` or `pdp`.
  **Or `modem`: the modem itself started anew.** That counts in `modem_resets` alone, not as a loss of the network, so the operator isn't blamed for it.
- **Strong isn't good.** The example shows it: −84 dBm is a strong signal, but `sinr_db` −2 means that noise and interference are stronger than it. A dashboard that shows only dBm calls this device healthy.
- **`resent` divided by `segments`** is the error rate as the device feels it, the same for every kind of connection. In the example it is 6%.
- **What the pattern probably means,** such as a good signal with rising `rejects`: a table in [the client's page](https://github.com/mmikki/lean-c-iot-client/blob/v0.12.0/docs/health-report.md), section 3. A pilot with real modems should correct it.

### A mixed fleet

- **A part is there if the hardware is.** No `cellular` means no modem. So nobody needs a list of who has one.
- **`link.type` is what is used now.** A device with Ethernet and a modem in reserve sends both parts. So one learns that the reserve is dead **before** it is needed.
- **Compare like with like.** 2 seconds for a round trip is normal with NB-IoT and a fault with Ethernet. So group by `link.type` first, then by `tech` and `operator`. And give the kinds thresholds of their own.

## 5. When it is sent

1. **Every hour,** unless the product or the cloud says otherwise. Memfault, a service for just this, also has
   [one hour](https://docs.memfault.com/docs/mcu/metrics-api) as its default. AWS asked for [at least 5 minutes](https://docs.aws.amazon.com/iot-device-defender/latest/devguide/detect-device-side-metrics.html) for its own.
2. **Not to the second.** It takes the place of the ping nearest to its time, **up to half a keep-alive early or late,** or follows the next message once it is due. So it never wakes the radio for itself alone.
   (The first design was only later. That saves nothing: on a quiet device the ping goes just before.)
3. **At once when a problem begins or ends,** but not within 5 minutes of the last report. **That wait doubles with each such report in a row,** up to the interval: a loose contact would otherwise cost 288 reports a day.
4. **After a restart,** within a random minute of the registration's answer, `stored` or `hold`. **So if the back end doesn't answer a device's registration, the device sends no report.** A product without registration doesn't wait. Not after each reconnection, but one that fell due during an outage goes in the same way: the whole fleet comes back at once.
5. **At QoS 1.** Only that replaces a ping. And the acknowledgement tells the client from when to count the peaks.
6. **Never in the way:** the device's own data goes first. If there is no room, the report waits, and only the newest is sent.
7. **Without an acknowledgement it isn't sent again.** The next report says it all: 5 minutes later, then after twice as long each time, up to a day.

## 6. What the cloud does with it

- **The gateway** stores a report like any message, and doesn't read it. A held device may send 5 MB of them in a day, counted apart from the rest ([limits.md](limits.md#1-the-device-watches-itself)).
- **Monitoring reads them** [with the right `observe`](messages.md#only-the-health-reports), and sees nothing else that the devices send. It answers nothing.
- **Alarm on few things first:** `app.done` that stands still while `expected` rises; anything in `problems`; and silence. Collect the rest until you know what is normal.
- **Silence:** a device that is connected but has sent no report for two of its `interval_s` and a keep-alive is broken inside.
- **The interval** is set for each device with a change of the reconciled configuration, `{"interval_s": 900}` in the domain `health`: from 300 to 86,400 s. Often while somebody examines a device, seldom on a costly link. `{}` gives the product's own back.
  It applies at once, and counts from the last report. A device has the domain only if its application gives it: look for it in its `cfg/state`. The gateway carries all of this without knowing it.

## 7. JSON or CBOR

[Section 1](#every-byte-of-one-exchange) has the bytes. CBOR with the same names saves too little to be worth it. So the choice was between JSON and **CBOR with a number for each name**. For a device with a modem:

| | JSON | CBOR with numbers |
|---|---|---|
| **One report on the wire** | 1,159 bytes | 407 |
| **A month, hourly** | 2.27 MB | 1.73 |
| **A month, every 15 minutes** | 4.38 MB | 2.21 |
| **Reading it by hand** | With anything | Only with a decoder and the table of numbers |
| **PostgreSQL** | In a query | Needs a function, or a service that translates |
| **AWS rules** | Directly | I found [only JSON and Protobuf](https://docs.aws.amazon.com/iot/latest/developerguide/binary-payloads.html), so a function of its own, which costs too |
| **In the client** | The writer is there, as the registration is JSON | The writer is there if the product has the reconciled configuration |

**Decided: JSON.** [Section 9](#json-with-a-number-for-each-field) says why, and when CBOR would be right.

## 8. What we considered instead

| | Why not |
|---|---|
| **A report instead of each ping** | With 300 s, 10 MB a month as JSON or 3.5 as CBOR, in place of 2.3 with an hourly one. And it makes something free into something with a price. What it finds sooner, a report at once with each problem finds too |
| **In the registration** | Would save a message. But a stable device may register only once in weeks, and nothing would tell how it is in between |
| **As part of the device's own messages** | Cheapest of all. But each product's messages look different, and a held device's are dropped |
| **Only what the cloud sees by itself** | Costs nothing, and the gateway already does it. But it can't see memory, signal, failed attempts, or that the application is dead |
| **Differences instead of totals** | One lost report would leave a hole |
| **A finished product,** such as Memfault | Good, and a company may choose it. But the basics shouldn't depend on one |

## 9. Why it was decided so

By the owner on 27 December 2026. Each with what speaks against it, so that it can be judged again when something changes.

### JSON, with a number for each field

- **For it:** the report is read when something is wrong, often by hand, with whatever tool is there. PostgreSQL and AWS rules read it without anything added. The registration is JSON too, so the client has all it needs.
- **Against it:** CBOR would save 56 to 65% of each report's bytes. For 10,000 devices with modems that is about $160 a month at $0.03 per MB, or 1.6 cents a device. We pay that for not needing a decoder everywhere.
- **It cost less when it was decided:** the report had no part about the modem then, and the saving was $70. The part about the modem doubles the report. The reasons still hold, but the margin is smaller.
- **Why numbers, if JSON doesn't use them** (they are in the schema): giving them now costs nothing. Later, with devices in the field and several dashboards, it would be a project. With them, a translator is only a table.
- **Think again when** a product reports every 15 minutes or more often, pays much more than $0.03 per MB, or has a link that is paid by the kilobyte, such as satellite. It needs no new topic: JSON begins with `{`, which no CBOR map does.
  So a cloud can tell them apart, and one fleet can have both.

### Every hour, and at once with a problem

- **For it:** the counters run on, so an hour loses nothing. What is urgent comes at once. Whether a device is connected the gateway knows by itself. And it is 2 cents a month, where every 15 minutes is 9 with JSON.
- **Against it:** a slow change shows up to an hour late, and a device that dies within the hour takes its last numbers with it.
- **Think again when** a pilot shows faults that an hourly report was too late for. The cloud can change it for a single device at any time.

### 300 s for the keep-alive

- **For it:** the owner judged 60 s very aggressive, and 300 s the most realistic for most integrators. It saves 80% of the pings' data, and stays below the 350 s of AWS's load balancer.
- **Against it:** a dead connection is noticed only after 5 minutes, and a command may wait as long if the path was forgotten.
- **Think again when** commands must arrive within a minute (shorter), or `ended.ping_timeout` stays at zero in the field (longer).

### No report in place of each ping

- **For it:** the idea was right that pings are expensive. But a ping is 181 bytes and free at the clouds, a report 311 to 1,159 bytes and has a price.
- **What stays of the idea:** a report that is due anyway takes the place of the nearest ping.

### Work expected and done, and problems, from every system

- **For it:** the client can't know whether the device does its job. Without this, a dead application behind a living connection looks healthy.
- **Against it:** each product must decide what its work is, and that takes thought. It is two calls in the code, `iotc_health_work()` and `iotc_health_problem()`.

### A part of its own for the connection and the modem

- **For it:** the owner's experience: wireless problems dominate in many IoT systems, a strong signal misleads in a noisy place, and fleets are mixed. With its own part, a device without a modem sends nothing useless, and the same dashboard serves both.
- **Against it:** it doubles the report, and each modem model needs work in its driver. It is optional, but whoever has a modem should do it.

## 10. What we probably don't know yet

- **The last hour before a crash** is lost, and it is the most interesting one. Memory that survives a restart could keep the numbers. Best as a second step.
- **What is normal.** Thresholds need data from real devices. So collect first, and raise alarms on few things: `done` standing still, silence, and problems.
- **A fault of a whole fleet** shows only when one compares devices by software version. That needs the registration too.
- **Whether anybody reads it.** After the first pilot, remove every number that nobody used.

**A pilot should measure:** the data per device on the operator's bill, how often connections end at keep-alives of 300, 600 and 1,200 s, the battery with and without the report, which fields each modem really knows, and how many of the faults
that happened were visible in the report beforehand. **Test with real modems in bad places too:** a laboratory has a good signal.

## 11. What is next

Done in lean-c-iot-client on 27 and 28 December 2026: the contract, 300 s for the keep-alive, the missing counters, the module with its domain, the parts for the connection and the modem, and the report in both reference applications.
**It takes 4.4 KB of flash and 1.5 KB of RAM** on a Cortex-M4, and the modem's part 3.0 and 0.3 KB more. The guess here was 1 to 2 KB and under 1 KB.

**Real reports through this gateway** passed on 28 December 2026: [tests/health.py](../tests/health.py), run by `scripts/check.sh health`, with the client's reference application of release 0.7.0, again the next day with 0.8.0, on 31 December with 0.11.0, and on 1 January 2027 with 0.12.0. Each report was read as monitoring reads it, with the view and the user of [messages.md](messages.md#only-the-health-reports), and checked with the client's schema.

- **A held device** sent its report. The cloud set its interval to 300 s through the domain `health`, and the next report came 300 s after the first.
- **A device whose registration nobody answered** sent none in 70 s, and one soon after the answer. In it were a sensor that failed, and what a simulated modem had gone through: refused by the network, its data connection ended, and started anew.

**Next: a pilot with real modems.**
