# When a device goes crazy

The gateway's part, layers 2 to 5, is built and tested. Layer 1, the device's own report, isn't. It is S11 in [security.md](security.md#what-is-built-and-what-isnt).

## Why

In a big fleet of complex devices, some will go crazy: a fault in their software makes them send without end. The gateway stores all of it. One device that sends
10 Mbit a second writes over 100 GB a day, until the database's disk is full, and then **no** device can store anything.

No single defence is enough. The device's own report may be missing or wrong, just because the device is broken. A limit alone hides the fault. An alarm alone comes too late at night.

## The layers

| | Layer | What it does | Where |
|---|---|---|---|
| **1** | **The device watches itself** | Reports how it performs, against what it expects of itself. **Not built** | Device |
| **2** | **Slow down** | However fast a device sends, the gateway takes only so much. Protects the others from the first second | Gateway |
| **3** | **Alarm** | The device is clearly out of bounds. It goes on working, and somebody looks at it | Gateway |
| **4** | **Hold, and alarm** | The device is far beyond anything expected. The gateway holds it at once, by itself | Gateway |
| **5** | **Fleet alarm** | Many are held in a short time, or the database grows too fast: probably one bad release, not many bad devices | Gateway |
| **6** | **Repair** | A person or a service finds the cause, repairs the device, and releases it | Operations |

Layers 2 to 5 use only what the gateway itself sees. They work also when the device lies or says nothing.

### 1. The device watches itself: not built

The device would send a small report to `d2c/{serial}/health`, for example every 15 minutes and after each start:

| | From |
|---|---|
| Messages published and received, connections, failed connections, time connected, the longest step | Already counted by lean-c-iot-client: `iotc_stats()` |
| Messages it *expected* to publish, and those it couldn't | The application |
| Time since the start, why it started, free memory, version of the software | The application |

- **Expected against real** shows a fault long before it is an emergency, also the opposite one: a device that has gone quiet.
- **A held device must be able to send it,** or operations are blind just when they need it. Today a held device may send only `register`, `cfg/...` and `fw/get`. So `health`
  is a **change to the contract** ([A2](compatibility.md#what-a-device-may-do)), and to lean-c-iot-client's cloud guide with its policies.
- The client could also limit itself, so that a loop in the application gets an error instead of a connection full of messages. Today only its forwarder does that. A
  suggestion for the client's project.

### 2 to 4. What the gateway does

| | Default | Compared with one small message each second |
|---|---|---|
| **Alarm** | Over 5 messages or 16 KB a second in each of 10 minutes in a row. Or 50 MB in a day | 5 times as many |
| **Slow down** | At 50 messages or 128 KB a second | 50 times as many |
| **Hold** | Slowed down for 60 seconds, with hardly a pause. Or 200 MB in a day | 50 times as many, and it doesn't stop |

- **Why the hold is tied to slowing down:** once the gateway reads more slowly, it can't see how fast the device *would* send. But it sees that the device always has more.
  Each second without slowing down takes one of the 60 away again. Breaking the connection doesn't help the device.
- **A device that catches up after an outage isn't crazy.** It may send some 3,000 saved messages within the 60 seconds: 50 minutes with one each second, or two days with
  one each minute. A device that saves more must send it more slowly, or needs limits of its own.
- **A crazy device stores at most about 8 MB** before it is held.
- Sizes are content, topic and 200 bytes for each message, about what the database needs. A day is a UTC day. Firmware questions (`fw/get`) don't count for
  the 5 messages a second, as an update asks 20 times a second. They count for everything else.
- **Connecting again and again** (30 times in 10 minutes) gives an alarm, not a hold: a hold wouldn't stop it, and the cause may be the network.

**What a hold does** exists already. The device stays connected. What it sends is acknowledged and dropped, and it gets no commands. Settings, maintenance and new software
still reach it, so it can be repaired from afar. The gateway goes on reading slowly from it.

- **`register` and `cfg/...` pass a hold,** so a crazy device can flood those too. After 5 MB in a day they are dropped as well, with an alarm of its own.
  `fw/get` is among them: 5 MB are enough questions for about 8 MB of new software. If yours is larger, raise `held_day`, or a held device can't finish its update. Then only shutting it out is left,
  and a person decides that, as nobody can repair a device that is shut out.
- **The hold stays.** A back end may release each known device when it registers, and a crazy device that restarts would be free again.
  So a release is refused (`409`) until somebody with the right `release` closes the alarm. Closing it releases nobody: that is the next step. Its day then begins anew.
- **Nobody is ever released automatically.** Making safer is easy, giving more takes a decision ([security.md](security.md)).

### Expected of whom?

A sensor and a gateway that sends for fifty machines differ a hundredfold. With one limit for all, it is too high for the sensor or too low for the other. So a device can belong
to a **kind** with limits of its own; the others are of the kind `default`. [running.md](running.md#4-how-much-devices-may-send) says how to make one.

### 5. Many at once

One bad release can make thousands crazy in the same hour. Each is still held: together they would fill the disk soonest. But a hundred alarms hide the one that matters.
So when 20 devices, or 1% of those connected if that is more, are held within an hour, there is **one** alarm for the whole fleet, at the top of the list: stop the rollout.
The devices are held all the same.

A wrong limit could also hold a healthy fleet. Its messages from that time are lost, but every device stays connected and can be released again. Up to 1,000 with one call.

10,000 devices just below the hold are 2 TB a day. So there is an alarm too when today's messages take twice as much as those of the largest day that is kept, and more than 1 GB.
It can't know how large the disk is: watch that as well.

### The causes

| Cause | | Held |
|---|---|---|
| `rate` | More than expected, for 10 minutes | |
| `day` | More than expected in a day | |
| `reconnects` | It connects again and again | |
| `flood` | Slowed down, and it doesn't stop | Yes |
| `day_flood` | Far too much in a day | Yes |
| `held_flood` | Held, and it floods what a held device may send | It was already |
| `fleet` | Many devices held within an hour | |
| `growth` | The messages take much more space than on any day before | |

### The alarm

- **Hold and alarm are stored together,** in one transaction. There is never a hold without its alarm.
- It says which device and kind, the cause, how much was seen and allowed, the topic of the message that was too much, when, and whether the device is held.
- **One for each device and cause** until somebody closes it, not one for each message. Who closed it is recorded.
- Services read alarms in the table `alarm`, or with `GET /alarms` (`observe`). They are also in the log, and counted in the statistics.
- **The gateway doesn't call anybody.** The company's own alarm system does that, and should also notice when the gateway itself says nothing.
- **The device should be told** that it is held (`register/ack` with `hold`): it then shuts its own gate, and its application goes to a safe state. The back end does it when it sees the alarm.

## What we considered instead

| | Why not |
|---|---|
| **Refuse messages** with "quota exceeded" (0x97), | A hold does the same without refusing. After a refusal, the client may stay away for 5 to 10 minutes, where nobody can repair it. And MQTT 3.1.1 can't refuse |
| **End the connection, or shut out** | Can't be repaired from afar |
| **Let monitoring decide each hold** | It takes longer, and fails when monitoring does. It can still hold devices for reasons of its own |
| **Learn by itself what is normal** | Hard to explain at night, and a fault that grows slowly becomes normal. Later, for alarms only |

## What it doesn't do

- **Each node counts by itself,** in memory. A device that changes nodes begins again, so a day's limits can be exceeded. The hold itself is in the database and counts everywhere.
- **The last seconds before a hold** may still be stored, and on another node about 2 seconds more.
- **It looks at how much, not at what.** Wrong values at a normal rate are for the services that read them.

## What is next

1. **Contract:** `health`, also when held. In this repository first, then as a suggestion to lean-c-iot-client.
2. **Device:** the report in the reference application, and the client's own limit. In lean-c-iot-client.
3. **Firmware questions** are still stored ([B6](compatibility.md#the-back-ends-interface)): that is how the service that answers them learns of them. It needs another way first.

## Decided

On 26 December 2026: the layers and that the gateway holds a device by itself; kinds of devices from the beginning; and that it goes on holding when that hits the whole fleet.
The other way was to only slow down then, which risks the disk. **The numbers are a first guess.** Compare them with what your devices really send.
