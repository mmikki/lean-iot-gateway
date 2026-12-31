# When a device goes crazy

This is about devices that send too much. [The last part](#when-a-service-sends-too-much) is about services that do.

The gateway's part is built and tested. Layer 1 is in lean-c-iot-client: the device's own report since release 0.7.0, and its own limit since 0.8.0. This is S11 in [security.md](security.md#what-is-built-and-what-isnt).

## Why

In a big fleet of complex devices, some will go crazy: a fault in their software makes them send without end. The gateway stores all of it. One device that sends
10 Mbit a second writes over 100 GB a day, until the database's disk is full, and then **no** device can store anything.

No single defence is enough. The device's own report may be missing or wrong, just because the device is broken. A limit alone hides the fault. An alarm alone comes too late at night.

## The layers

| | Layer | What it does | Where |
|---|---|---|---|
| **1** | **The device watches itself** | Reports how it performs, against what it expects of itself: in the client since 0.7.0, for applications that turn it on. Limits what its application publishes: since 0.8.0, on by default | Device |
| **2** | **Slow down** | However fast a device sends, the gateway takes only so much. Protects the others from the first second | Gateway |
| **3** | **Alarm** | The device is clearly out of bounds. It goes on working, and somebody looks at it | Gateway |
| **4** | **Hold, and alarm** | The device is far beyond anything expected. The gateway holds it at once, by itself | Gateway |
| **5** | **Fleet alarm** | Many are held in a short time, or the database grows too fast: probably one bad release, not many bad devices | Gateway |
| **6** | **Repair** | A person or a service finds the cause, repairs the device, and releases it | Operations |

Layers 2 to 5 use only what the gateway itself sees. They work also when the device lies or says nothing.

### 1. The device watches itself

The device sends a small report to `d2c/{serial}/health` every hour, and at once when a problem begins or ends. [health.md](health.md) has its contents, its cost and the reasons. The client has it since release 0.7.0, of 28 December 2026.

- **Work expected against work done** shows a fault long before it is an emergency. Far too much is a device going crazy. Far too little is one that has gone quiet, which no limit finds.
- **The gateway accepts it from every device, also from a held one:** operations would be blind just when they need it. It stores it like any message and doesn't read it. Monitoring does
  ([how](messages.md#only-the-health-reports)), and must not believe it blindly: the device may be broken or hostile.
- **It is no way around a hold.** A held device can send 5 MB of it in a day, counted apart from what else it may send. So a flood of registrations can't silence it.
- **The client also limits itself,** since release 0.8.0: 10 messages and 32 KB a second by default, and at most a minute's worth of them at once. A loop in the application gets
  an error instead of a connection full of messages, and the report names the problem `publish_limit`.

**How the client's limit fits the gateway's:**

| A device of release 0.8.0, with the defaults on both sides | The gateway |
|---|---|
| Its application is in a loop: 10 small messages a second go on | Raises the alarm `rate` after 10 minutes, and `day` after about 5 hours. It never slows the device down. The hold at 200 MB in a day would take most of a day |
| It sends its whole reserve at once: 600 messages, 2 MB | Slows it down for less than half a minute. The hold comes after 60 seconds of that |
| Its loop sends large messages: 32 KB a second go on | The same alarms, and the hold at 200 MB after less than two hours |

- **So a person has hours to react,** where a device without the limit is held after a minute. It stays released meanwhile, but its application's other messages
  share the limit with the loop's.
- **It replaces nothing here.** Older devices don't have it, a restart brings a new reserve, and changed software can go round it.
- **A device with a higher limit needs a kind with higher limits** ([below](#expected-of-whom)), or a healthy one is held. The client's forwarder has no default: whoever builds
  the device chooses both rates. Choose them together with its kind.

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
  the 5 messages a second, as an update asks 20 times a second. They are slowed down like everything else, but that doesn't count
  towards the 60 seconds: [a fast update is no flood](firmware.md#a-fast-update-is-no-flood). They count for the limits of a day.
- **A will counts** as a message each time the device connects, whether it is needed or not.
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
| `held_flood` | Held, and it floods what a held device may send, its health included | It was already |
| `fleet` | Many devices held within an hour | |
| `growth` | The messages take much more space than on any day before | |
| `commands`, `commands_to_one`, `orders`, `orders_to_one` | [A service](#when-a-service-sends-too-much) sends more than it may, to all devices or to one | |

### The alarm

- **Hold and alarm are stored together,** in one transaction. There is never a hold without its alarm.
- It says which device and kind, or [which service](#when-a-service-sends-too-much), the cause, how much was seen and allowed, the topic of the message that was too much, when, and whether the device is held.
- **One for each device or service and cause** until somebody closes it, not one for each message. Who closed it is recorded.
- Services read alarms in the table `alarm`, or with `GET /alarms` (`observe`). They are also in the log, and counted in the statistics.
- **The gateway doesn't call anybody.** The company's own alarm system does that, and should also notice when the gateway itself says nothing.
- **The device should be told** that it is held (`register/ack` with `hold`): it then shuts its own gate, and its application goes to a safe state. The back end does it when it sees the alarm.

## When a service sends too much

A service with a bug, or one that is broken into, can send commands without end. A restart every minute stops a device as well as a hold does, and nobody sees a decision
in the record. A device should limit [what it obeys](https://github.com/mmikki/lean-c-iot-client/blob/v0.11.0/docs/command-guide.md), as the client's reference applications do since release 0.10.0.
But a flood to the whole fleet can only be stopped before it leaves. So since 31 December 2026 the gateway limits what each service sends with three rights:

| | To one device | To all devices together |
|---|---|---|
| **Commands** (`command`) | 10 at once, then one each second | 1,000 at once, then 100 each second |
| **Orders for maintenance** (`maintain`): restarts, updates | 6 at once, then one each hour | 100 at once, then 10 each minute |
| **New changes of the configuration,** and questions for it (`configure`) | 100 at once, then one each minute | 1,000 at once, then 10 each second |
| **Everything with the right `configure`,** repeats and acknowledgements too | 100 at once, then one each second | No limit |

- **What is too much isn't sent,** and `/publish` answers `too_many` for that message. The others of the call go on. Send it later, not at once.
- **Somebody is told:** an open alarm names the service, and says which topic was the first to be refused. The causes are `commands`, `orders` and `changes`, and with `_to_one` when it was too
  much for one device. `configuration_to_one` is about everything with the right `configure`. `seen` is how many the service would have needed at once, `allowed` how many it has. `down_too_many` in `/stats` counts the refused messages of each node.
- **Each service has its own share,** also of what one device gets. So one that sends without end can't use up another's.
- **What reaches no device doesn't count:** `offline`, `held`, `too_large` and `congested`. `unknown` does, as it may have arrived. A command sent again because no reply came counts too. [A change doesn't](#changes-of-the-configuration).
  But of a call, the gateway tries only as many as the service may still send to all, before it knows which devices are there.
- **Holding, shutting out and closing alarms have no limit.** The brakes always work.
- **It holds no device and stops no service.** That is for a person: hold the fleet, or change the token.

**An urgent stop needs a service of its own,** with its own token and numbers. It must reach every device at once, also when the usual service is the one that has gone wrong.
[running.md](running.md#5-how-much-services-may-send) says how to give a service other numbers.

**What has no limit:**

| | Why |
|---|---|
| Acknowledgements of the configuration, to all devices together (`configure`) | After an outage every device reports at once, and reports again until it is answered |
| Answers to registrations (`register`) | After an outage every device registers at once, and none may work before its answer |
| Pieces of new software (`firmware`) | Each device asks for about 20 a second during an update |

### Changes of the configuration

Each change is written to the device's flash. At 10 a second, one page of it is worn out in [about a day](https://github.com/mmikki/lean-c-iot-client/blob/v0.11.0/docs/api-design.md)
(section 62.1). And somebody who may change the configuration can give the whole fleet a wrong one.

- **The device protects itself since release 0.11.0:** it takes 20 changes of a domain at once, and then one each 10 minutes. [What a back end must do about that](compatibility.md#what-the-back-end-must-do-itself).
  An older one stores all it gets. With one change a minute, its page lasts for about 1 to 1.7 years.
- **To one device, the numbers are those of a site's gateway** in the client: it may get a change for each of its devices, one after the other. The gateway can't tell a device's domains
  apart, so it can't keep to the lower numbers of the others.
- **To all of them, it buys time.** A wrong change reaches 1,000 devices at once, and 100,000 in 2 hours and 45 minutes. Somebody can take the service's token away meanwhile.
  1,000 new devices with 5 changes each take 7 minutes. For a change to a large fleet, [raise the number first](running.md#5-how-much-services-may-send).
- **The same change again isn't a new one.** A back end sends it again until the device has reported it, and the device stores it only once, as it is made for one state of the domain. So the gateway
  keeps a hash of each change that it passes on, until it hasn't been sent for 10 minutes. It compares, and doesn't read.
- **What costs only data has a limit too,** to one device: one message a second, as for commands.
- **Nothing is lost.** Keep what gets `too_many`, and send it again later.
- **A domain that is switched off is a change like any other,** as the gateway doesn't read it. When a service has used up a device's share, that waits for a minute at most.
  A service for an urgent stop has a share of its own.

**What it doesn't do:**

- **It doesn't know the people.** Each service must limit its users itself, as must the back end's portal.
- **Each node counts by itself, in memory.** Through n nodes, a service can send up to n times as much to all devices. What one device gets is counted where it is connected, so the
  other nodes give nothing more. But a restarted device may come back to another node, which counts from the beginning, and so does a restarted node. That is why the device has to count too.
- **It doesn't look at the content.** Ten commands to open a valve are ten commands. And one wrong change for each device of a small fleet isn't too many.

**Why in the gateway,** and not only in each service: a service that is broken into would leave out its own limit. The numbers are in a table that no node and no service can change.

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

## Decided

On 26 December 2026: the layers and that the gateway holds a device by itself; kinds of devices from the beginning; and that it goes on holding when that hits the whole fleet.
The other way was to only slow down then, which risks the disk. **The numbers are a first guess.** Compare them with what your devices really send.

On 30 December 2026: the limits for services, and their numbers. On 31 December 2026: those for the configuration.
