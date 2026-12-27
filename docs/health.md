# The health report

What a device tells of its own condition, how often, and what that costs. It must work with any cloud, not only with this gateway. So its contract will belong to lean-c-iot-client; until it is there, this page is the design.

**Status:** designed and decided on 27 December 2026. **No device sends it yet.** The gateway takes the topic `d2c/{serial}/health`, also from a held device.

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
- **What is measured:** the ping. The reports are calculated, as no client sends them yet. The same formula gives exactly what was measured for a ping, a message of about 10 bytes (215) and a registration of 298 bytes.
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
| 60 s, as the reference application has today | 7.82 MB | 8.52 MB | $2,570 |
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
device (domain `mqtt`, 30 to 1,200 s), so a product can start at 300 and try longer. The 60 s are in lean-c-iot-client's two reference applications and its cloud guide, which must change.
**The report shows whether it was too long:** `ended.ping_timeout` rises, while the modem's part shows nothing wrong. This is the best example of a number that pays for itself.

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

At the top, the numbers of the fields are: `v` 0, `uptime_s` 1, `interval_s` 2, `client` 3, `platform` 4, `app` 5, `problems` 6, `link` 7, `cellular` 8, `wifi` 9.

### `client`: the client by itself, the same in every product

| No. | | Question | Today |
|---|---|---|---|
| 0, 1, 3 | `connects`, `connect_failures`, `connected_s` | Is the connection stable? | Counted |
| 2 | `ended`: how often for each reason, only those that happened. Their numbers are the client's own (`iotc_reason_t`) | Network, certificate, server or keep-alive? | **Missing.** Only the last reason is known, though requirement LOG-5 names it as an example |
| 4, 6, 7, 8 | `published`, `received`, `dropped`, `gated` | Do messages get lost? The cloud can compare them with its own | Counted |
| 5 | `not_published` | How many were given up? | **Missing** |
| 9, 10 | `rtt_min_ms`, `rtt_max_ms`: from a ping to its answer | How slow is the network? The gateway answers a ping at once, so this is the network alone. Absent if no ping was needed | **Missing** |
| 11 | `ack_max_ms`: longest wait for a message's acknowledgement | Far above `rtt_max_ms`: the cloud is slow, not the network | **Missing** |
| 12 | `longest_step_us` | Does something block the loop? | Counted, but from the start |

### `platform`: as far as the platform knows it

`free_memory_min` 0 (does it leak?), `battery_pct` 1, `temperature_c` 2, `storage_writes` 3 (does the flash wear out?). All are optional, but the **names and units are fixed**, so that one dashboard fits every product.

### `app`: every system must provide this

Numbers: `expected` 0, `done` 1.

- **`expected` and `done`:** how much work the application should have done by now, and how much it did. What a unit of work is, the product says: a reading, a delivery, a cycle.
  **This is the most important pair in the report.** Only the application knows it. And it finds the worst failure: **the client answers pings while the application is dead.** The connection looks healthy, but `done` stands still.
- **Not the same as `published`:** the client also counts its own messages there, such as registrations and these reports. My first draft compared the two, and that was wrong.
- **More numbers of its own** in a section of its own, with a schema of its own, as in the registration.

### `problems`: what is wrong now

Counters show a stall only once it has ended (issue 14 of lean-c-iot-client). So this list says **what is wrong at this moment, and for how long**. At most 8, each with a short fixed code. The client adds its own, such as
`fwd_stall` or `storage`; the application adds `sensor_read` or what it needs. An empty list means: I looked, and found nothing.
Numbers: `code` 0, `since_s` 1, `count` 2.

### Rules for the numbers

- **Counters run from the device's start.** A lost report loses nothing, as the next one says it all. The cloud takes the difference. If `uptime_s` got smaller, the device has restarted.
- **Peaks** (`rtt_...`, `ack_max_ms`, `longest_step_us`, `sinr_min_db`) run from the last acknowledged report. From the start, one old peak would hide all new ones.
- **No clock needed.** The cloud knows when a report came, and `uptime_s` does the rest.
- **At most 1,200 bytes.** So it fits in one packet, also on a mobile network, and is one message everywhere: AWS counts in 5 KB, Azure in 4 KB.
- **What isn't known is left out.** 0 means none, and a missing field means that nobody knows. Many modems can't tell everything.
- **A number belongs to its field for ever,** and is never used again. Today they are only written down here and later in the schema; JSON doesn't have them. A product's own sections keep their names in CBOR too, so no product needs a table of its own.
- **Fields may be added, never changed.** Whoever reads ignores what they don't know. `v` changes only when that isn't enough.
- **Not in it:** versions and the reason for the last start, as the registration has them; logs; and anything about people or places ([the modem's part](#what-stays-out) has more).

## 4. The connection, and the modem

In many IoT systems the wireless connection is the most common trouble. And it is the easiest to misjudge: everything looks like "the device is offline". So the report must tell **which layer failed**:

```mermaid
flowchart LR
    A["Radio<br/>strength, noise"] --> B["Network<br/>registration, roaming"] --> C["PDP context<br/>the data connection"] --> D["TCP and TLS<br/>resent, round trip"] --> E["MQTT<br/>keep-alive"] --> F["Application<br/>work done"]
```

The first three only a modem has. So they are a part of their own.

### `link`: every device

| No. | | Question |
|---|---|---|
| 0 | `type`: `ethernet` 0, `cellular` 1, `wifi` 2, `other` 3 | What does it use **now**? |
| 1, 2 | `downs`, `down_s` | How often and for how long was there no network at all? |
| 3, 4 | `segments`, `resent`: TCP segments sent, and sent again | **The error rate** as the device feels it, the same for every kind of connection. Here 6%. Linux tells it; a small network stack may not |
| 5 | `switches` | How often did a device with two connections change between them? |

### `cellular`: every device with a modem

| No. | | Question |
|---|---|---|
| 0, 1 | `tech`, and `tech_s`: seconds with each | 2G, 4G, LTE-M? **How long did it fall back to 2G?** `gsm` 0, `lte_m` 1, `nb_iot` 2, `lte` 3, `umts` 4, `nr` 5 |
| 2, 3, 4 | `operator` (its code), `roaming`, `band` | Is it one operator, or one band? |
| 5, 6 | `rsrp_dbm`, `rsrq_db` | How **strong** is the signal, and how much of it is useful? |
| 7, 8 | **`sinr_db`, `sinr_min_db`** | How **clean** is it: the signal against noise and interference |
| 9, 10 | `registrations_lost`, `rejects`: how often for each cause | Coverage, or did the operator refuse the SIM? |
| 11, 12, 13 | `pdp_drops`, `pdp_failures`, `pdp_causes` | Does the operator end the data connection? |
| 14 | `pdp_address`: `public` 0, `private` 1, `ipv6` 2 | `private`: the operator's NAT is between them, and it forgets silent connections |
| 15 | `cell_changes` | A device that stands still but changes cells all the time is at the edge of several |
| 16 | `modem_resets` | How often did the device have to restart its modem? |
| 17, 18 | `tx_kb`, `rx_kb`, as the modem counts | **Does the operator's bill fit?** And how much does the rest of the device use beside MQTT? |
| 19 | `last_loss` | How were things **at the moment** when the connection was lost? |
| 20, 21 | `rssi_dbm`, `ber_class` (0 to 7) | Strength and errors in 2G, which has no RSRP or SINR |
| 22 | `repeat_level` | LTE-M and NB-IoT repeat each message when reception is bad, up to very many times. Costs battery without any other sign |

In `last_loss`: `layer` 0 (`radio` 0, `network` 1, `pdp` 2), `cause` 1, `lasted_s` 2, `down_s` 3, `rsrp_dbm` 4, `sinr_db` 5. `lasted_s` is how long the connection had lasted.
The causes are 3GPP's own numbers (TS 24.301, annexes A and B; 2G has mostly the same). "PDP context" means the same in 4G, where it is called PDN connection.

**Strong isn't good.** The example shows it: −84 dBm is a strong signal, but `sinr_db` −2 means that noise and interference are stronger than it. A dashboard that shows only dBm calls this device healthy.
So a report with `rsrp_dbm` must have `sinr_db` too, if the modem knows it. LwM2M also [keeps the two apart](https://github.com/OpenMobileAlliance/lwm2m-registry/blob/prod/4.xml).

**A device can't report while it is offline.** That is why `last_loss` keeps the moment, and the counters go on. The next report tells what happened. While it is offline, only the cloud can notice.

### What the pattern says

Nothing of this has been tried with a real modem yet. It is a starting point for a pilot to correct.

| What one sees | Probably | What helps |
|---|---|---|
| `rsrp_dbm` low | Bad coverage | Another place or a better antenna |
| **`rsrp_dbm` good, `sinr_db` low** | **Noise or interference,** perhaps from the product's own power supply, or several cells equally strong | The antenna's place, shielding, another band. **A stronger antenna doesn't help** |
| Signal good, `rejects` rise | The SIM: no contract, blocked, or no roaming | The operator, with the cause |
| Signal good, `pdp_failures` rise | Wrong access point name (cause 27), or the contract | The settings |
| `pdp_drops` rise, and `lasted_s` is always the same, such as 86,400 | The operator ends each connection after a day | Nothing is broken. Reconnect calmly, and not all at once |
| Nothing wrong here, but `ended.ping_timeout` rises | Something forgets silent connections | A shorter keep-alive |
| `rtt_max_ms` high, `tech_s.gsm` grows | Fallen back to 2G | Coverage, or the modem's settings |
| `resent` high, signal good | A full cell, or a bad path behind it | Compare with others at the same operator |
| `ack_max_ms` high, `rtt_max_ms` not | **The cloud** is slow | Not the device |
| `tx_kb` far above what MQTT sent | Something else in the device uses the SIM | Find it, before the bill does |
| `modem_resets` rise | The modem's firmware, or its power supply | The modem's maker |

### A mixed fleet

- **A part is there if the hardware is.** No `cellular` means no modem. So nobody needs a list of who has one.
- **`link.type` is what is used now.** A device with Ethernet and a modem in reserve sends both parts. So one learns that the reserve is dead **before** it is needed.
- **Compare like with like.** 2 seconds for a round trip is normal with NB-IoT and a fault with Ethernet. So group by `link.type` first, then by `tech` and `operator`. And give the kinds thresholds of their own.
- **Wi-Fi** has the same problem with noise: `wifi` with `rssi_dbm` 0, `snr_db` 1, `disconnects` 2 and `roams` 3. **Ethernet** needs nothing beside `link`.

### How the numbers are taken

- **While the radio is on anyway,** just before or after a message. Never wake it only to measure. Many modems know the SINR only while they are connected.
- **Reading must not block.** A question to the modem can take seconds, and the client's loop never waits. So the modem's driver keeps its last values, and the report takes those.
- **What a modem tells differs** by maker, and even the same name may mean something slightly different. Write down for each model which command gives which field. Without that, a mixed fleet compares apples with oranges.

### What stays out

- **The cell's number.** It tells where the device is, and with that perhaps where a person lives. It would help to find a bad cell, so a product may add it in a section of its own after deciding about that. Number 23 is kept for it.
- **Numbers of the SIM and the modem** (ICCID, IMSI, IMEI), the telephone number and passwords. They belong in the company's own records.
- **The modem's model and firmware** belong in the registration, as they seldom change. They are needed there: a bad modem firmware shows only when one compares by it.

## 5. When it is sent

1. **Every hour.** The cloud can set it from 5 minutes to 24 hours for each device, in a new configuration domain `health`: often while somebody examines a device, seldom on a costly link. Memfault, a service for just this, also has
   [one hour](https://docs.memfault.com/docs/mcu/metrics-api) as its default. AWS asked for [at least 5 minutes](https://docs.aws.amazon.com/iot-device-defender/latest/devguide/detect-device-side-metrics.html) for its own.
2. **Not to the second.** When the hour is over, it goes **with the next message, or in place of the next ping.** So it waits at most one keep-alive longer, and never wakes the radio for itself alone.
3. **At once when a problem begins or ends,** but at least 5 minutes after the last. So the interval needn't be short to notice things early.
4. **After a restart,** within a random minute of the registration. **Not after each reconnection:** when a whole fleet comes back after an outage, that would be the worst moment.
5. **QoS 1.** Only that replaces a ping. And the acknowledgement tells the client from when to count the peaks.
6. **Never in the way:** the device's own data goes first. If there is no room, the report waits, and only the newest is sent.

**What the cloud concludes from silence:** connected, but no report for two intervals and a keep-alive, means that something in the device is broken. The gateway knows who is connected, and `interval_s` says how long to wait.

## 6. The API

An optional module, attached like registration. Whoever doesn't want it pays nothing. Names are examples:

```c
/* The application must: */
void iotc_health_work(iotc_health_t *h, uint32_t expected, uint32_t done);     /* add to both */
void iotc_health_problem(iotc_health_t *h, const char *code, bool active);     /* begins, or ends */

/* It may: sections of its own, with registration's type */
iotc_health_config_t cfg = { .sections = my_sections, .n_sections = 1, .interval_s = 3600 };
iotc_health_init(&health, &client, &cfg);

/* The platform may, beside pal_device_info(): */
iotc_status_t pal_health(iotc_pal_t *p, iotc_json_writer_t *w);

/* Whoever has the modem should, when it has new values: */
iotc_health_cellular_t now = IOTC_HEALTH_CELLULAR_UNKNOWN;                     /* every field: not known */
now.tech = IOTC_TECH_LTE_M; now.rsrp_dbm = -84; now.sinr_db = -2;
void iotc_health_cellular(iotc_health_t *h, const iotc_health_cellular_t *now);
void iotc_health_link_lost(iotc_health_t *h, iotc_layer_t layer, uint16_t cause);   /* keeps last_loss */
```

- **The client decides when, the application only what.** So timing, cost and passing a hold are right in every product, and not reinvented in each.
- **Any task may call them.** They only store numbers.
- **A structure for the modem, not free text:** so the names and units are the same in every product. The module keeps the minimum and the seconds with each technology; the driver only says what it sees.
- **A product without a modem** leaves that part out when it is built.
- **If the application never calls `iotc_health_work()`,** `app` is missing from the report, and the cloud sees that it is.
- **The schema** goes beside the registration's, and tests check it from both sides in the same way.
- **Size: not measured.** My guess is 1 to 2 KB of flash and under 1 KB of RAM. The JSON writer is there already.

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
- **Why numbers, if JSON doesn't use them:** giving them now costs nothing. Later, with devices in the field and several dashboards, it would be a project. With them, a translator is only a table.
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
- **What stays of the idea:** a report that is due anyway takes the place of the next ping.

### Work expected and done, and problems, from every system

- **For it:** the client can't know whether the device does its job. Without this, a dead application behind a living connection looks healthy.
- **Against it:** each product must decide what its work is, and that takes thought. It is two calls in the code.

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

1. **In lean-c-iot-client:** the contract with its schema and numbers, `health` in the cloud guide, and 300 s in place of 60 s.
2. The missing counters, the module, and the report in the reference application.
3. A test of all of it against this gateway, with a simulated modem. Then a real one.
