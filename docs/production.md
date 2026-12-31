# What a real system needs around the gateway

**For whoever builds a real service with it,** above all one with an SLA. [security.md](security.md) says who may do what. This page says what must stand around the gateway, because the gateway can't do it.

**Status:** guidance, of 28 December 2026. The architecture for AWS comes from the providers' own pages, read that day. **We haven't built it or attacked it.** The gateway itself [isn't ready for production](../README.md).

## In short

- **The services' network must be a safe place,** closed and watched. The gateway's own protection there is the second line. An attacker inside is a serious breach, even if every token still holds.
- **The devices' port is open to the world,** so anything can come. The gateway can protect the devices that are already connected, and recover by itself. **It can't win against a large attack:** whoever fills the line before it has already won.
- **With an SLA, plan the protection from the provider from the start.** In AWS: Global Accelerator, a private load balancer, and Shield Advanced.
- **No service that we found promises to stop a flood of TLS handshakes here,** because the gateway opens the TLS itself. That part needs spare capacity, and a talk with the provider.

## The services' network

The port for services (`HTTP_PORT`) needs a token, checks its rights, and [limits its connections](https-port.md). That buys time if somebody gets in. **It isn't a reason to let the network be open.** From inside, an attacker can try the database,
the secrets and the other services too, and wait there for a token.

### Closed

| | Rule | Why |
|---|---|---|
| **1** | Only the services and the other nodes reach `HTTP_PORT`. Name them, not a whole network | Each other machine that reaches it is one more way in |
| **2** | Never from the internet, an office or a VPN. People use the back end's portal | A laptop is broken into more easily than a server |
| **3** | Nothing else runs in that network: no tests, no company website | Their faults would become yours |
| **4** | The nodes have no way out to the internet, only to the database and each other | A program that was broken into can't fetch tools or send data out |
| **5** | The database takes connections only from the nodes. Services [read through them](service-access.md) | Whoever can write there [needs no token](security.md#if-one-part-is-broken-into) |
| **6** | Administrators come in through the platform's own access, for a limited time, and recorded | An open SSH port is the usual way in |
| **7** | If services must call from outside that network, tokens aren't enough: [use certificates](security.md#why-tokens-and-where-not) | |

### Watched

**In this network almost nothing unexpected should happen, so each surprise is worth a look.** That makes watching easy, compared with the devices' side.

| What | Where to see it | What it may mean |
|---|---|---|
| A connection to `HTTP_PORT` or the database that the network refused | The network's own log, such as [VPC flow logs](https://docs.aws.amazon.com/vpc/latest/userguide/flow-logs.html) | **Somebody is looking around. Wake a person** |
| A call without a valid token, even one | `http_unauthenticated` in `/stats`. The log says from which address | A service with an old token, or somebody trying |
| A call without the right for it | `http_forbidden`, and the log | A service that does what isn't its work: a bug, or it is broken into |
| Connections that never show a token | `http_no_token` in `/stats` | Somebody tries the port, or tries to fill it |
| A service with too many connections | `http_too_many` in `/stats` | It forgets to close them: a bug |
| A service that sends or asks for too much at once | `http_waited` in `/stats`. `http_waited_in_vain`: calls that failed for it | [Large batches one after another](request-memory.md), or a bug |
| A service that sends too many commands, orders or changes of the configuration | The [alarms](limits.md#when-a-service-sends-too-much) with a `service`, and `down_too_many` in `/stats` | A bug, or it is broken into. Or the fleet has grown, and the numbers haven't |
| Much that waits for devices | `down_waiting_bytes` and `down_congested` in `/stats` | [Many devices don't read](slow-devices.md): a network that is away. Or a service that sends without waiting for replies |
| Many releases or holds, or at an odd hour | [The record](running.md#who-decided-what) | A stolen token at work |
| `these database users can stop the gateway` | A node's log, at its start | Somebody has made a database user [who shouldn't be there](service-access.md) |
| A node that tries to reach the internet | The network's log | It has probably been broken into |
| Strange behaviour of a machine or an account | A service made for it, such as [GuardDuty](https://docs.aws.amazon.com/guardduty/latest/ug/what-is-guardduty.html) | |

**Decide beforehand who is woken, and what they may do alone:** hold the fleet, remove a token, cut a service off. Try it twice a year.

## The devices' port

### Who can stop what

| Attack | What it does | The gateway | Who can stop it |
|---|---|---|---|
| **More traffic than the line takes** | Nothing gets through | Nothing: it never sees it | Only the provider |
| **SYN flood:** connections begun and never finished | Fills the tables of half-open connections | Nothing: that is before it | The provider's edge. In AWS, [Global Accelerator](https://docs.aws.amazon.com/waf/latest/developerguide/ddos-event-mitigation-features.html), not the load balancer |
| **Connections that then say nothing** | Use up open files and memory | Ends each after 10 s, and allows [10,000 at once](device-port.md). The address with the most loses its oldest | The gateway |
| **TLS handshakes, one after another** | Each costs the attacker little, and the gateway [a third of a millisecond or more](https-port.md#what-it-doesnt-do) of processor time | `HANDSHAKES` limits them for each second, and [each address gets its turn](device-port.md). From a few addresses, devices hardly notice. **From thousands, the connected ones go on, but new ones hardly get in** | The gateway against few. See below for many |
| **Real devices, stolen or broken into** | Send without end, or take no answers | [Slows them, then holds them](limits.md). One that takes no answers [isn't read any further](slow-devices.md): `answers_not_taken` in `/stats` | The gateway, and whoever watches the alarms |

### The TLS handshake is the hard one

- **To everybody on the way it looks like a real device:** a proper connection from a real address, to the right port. Only who opens the TLS can tell more, and here [that is the gateway](security.md#what-is-built-and-what-isnt) (S13).
  It gives the strongest identity, and this is its price.
- **A load balancer doesn't take it off you.** AWS says of one that passes TCP on, as here: [what reaches it on a valid port "will be routed to your targets, not absorbed"](https://docs.aws.amazon.com/whitepapers/latest/aws-best-practices-ddos-resiliency/elastic-load-balancing-bp6.html).
- **A web application firewall doesn't help either.** It reads HTTP, not MQTT inside TLS.

**What helps, together:** `HANDSHAKES`, which has a good default, so that connected devices keep their share of the processor. More nodes than a normal day needs. Limits for each address or country at the edge, if your devices allow them. And people at the provider who can write a filter while it happens.

### What to expect in an attack

- **The aim is to degrade, not to break:** connected devices go on, no acknowledged message is lost, and when it ends everything comes back without anybody's help.
- **A device must do its work without the cloud,** for hours. This is the cheapest protection there is, and must be designed in from the start.
- **Afterwards all devices come back at once.** Measure that before the first attack does. It is the same as after a failure of the network.

## A reference architecture in AWS

```mermaid
flowchart LR
    D([Devices]) --> GA["<b>Global Accelerator</b><br/>public addresses,<br/>stops SYN floods"]
    S["<b>Shield Advanced</b>"] -.protects.-> GA
    subgraph vpc [Your VPC, no other public address]
        NLB["<b>Network Load Balancer</b><br/>internal, passes TCP on"] --> N1["Node, zone A"] & N2["Node, zone B"]
        N1 & N2 --> DB[("PostgreSQL,<br/>two zones")]
        SV["Services"] -->|HTTPS and token| N1 & N2
        SV --> DB
    end
    GA --> NLB
```

| Part | How | Why |
|---|---|---|
| **Global Accelerator** | The only public address, port 8883 only, and [443](running.md#port-443) if devices need it | AWS [recommends it before a load balancer that passes TCP on](https://docs.aws.amazon.com/whitepapers/latest/aws-best-practices-ddos-resiliency/elastic-load-balancing-bp6.html), because it stops SYN floods. The load balancer itself doesn't |
| **Network Load Balancer** | [Internal](https://docs.aws.amazon.com/global-accelerator/latest/dg/about-endpoints-caveats.html), with a TCP listener. Give it a security group when you make it: [later isn't possible](https://docs.aws.amazon.com/elasticloadbalancing/latest/network/load-balancer-security-groups.html). **Keep the devices' addresses** (`preserve_client_ip.enabled`): for targets given by IP address it is off by default | The gateway [shares by address](device-port.md#what-must-be-right-around-it). Nobody can go round the accelerator. The nodes take traffic only from it |
| **Nodes** | In private networks, in at least two zones, more than a normal day needs, with [many open files](running.md#open-files) | One zone may fail. Spare capacity is the answer to handshakes |
| **Shield Advanced** | Turned on [for the accelerator](https://docs.aws.amazon.com/waf/latest/developerguide/ddos-advanced-summary-protected-resources.html): it protects nothing by itself. With a health check | See below |
| **Flow logs, GuardDuty, alarms** | From the first day | [Watched](#watched) |

**Mind the keep-alive.** Global Accelerator forgets a silent connection after [340 seconds, which can't be changed](https://docs.aws.amazon.com/global-accelerator/latest/dg/introduction-how-it-works.html). lean-c-iot-client's applications ping every 300 s, which fits. [A longer one](health.md#2-the-keep-alive) doesn't work there.

### Shield Standard or Advanced

| | Standard | Advanced |
|---|---|---|
| **Price** | [None](https://docs.aws.amazon.com/waf/latest/developerguide/ddos-standard-summary.html), always on | [From $3,000 a month, for a year at least](https://aws.amazon.com/shield/pricing/), and a price for data sent out |
| **Against** | The common attacks on the network and transport layers | The same, fitted to your traffic and [your health check](https://docs.aws.amazon.com/waf/latest/developerguide/ddos-advanced-summary-capabilities.html) |
| **People who help while it happens** | No | [AWS's response team](https://docs.aws.amazon.com/waf/latest/developerguide/ddos-advanced-summary-capabilities.html), which also calls you. Needs Business or Enterprise Support, which has its own price |
| **What the attack adds to your bill** | You pay | Partly given back |

**We recommend Advanced to whoever promises an SLA to customers,** mostly for the people and the bill. It is no promise that an attack isn't felt.

**Ask AWS before you rely on it:** what do Shield and its response team do about TLS handshakes from real addresses, when the application opens the TLS? We found no page that answers it.

### How much is enough

| | At least |
|---|---|
| **A pilot** | The closed network, many open files. One zone may be enough |
| **A product, without promises** | Also two zones, Global Accelerator with Shield Standard, and monitoring that wakes somebody |
| **An SLA, or harm if it is away** | Also Shield Advanced with the support plan, spare capacity that was measured, and a practised plan |

## Other providers

The same question goes to each: does it work for a TCP service that isn't a website, **without opening the TLS?** Whoever opens it would need the server's key, and the gateway would no longer see the device's certificate.

| | What it says | Mind |
|---|---|---|
| **Azure DDoS Protection** | [Layers 3 and 4, for public addresses](https://learn.microsoft.com/en-us/azure/ddos-protection/ddos-protection-overview) | Rapid response and cost protection only [in the larger plan](https://learn.microsoft.com/en-us/azure/ddos-protection/ddos-protection-sku-comparison) |
| **Google Cloud Armor** | [Load balancers that pass TCP on, and machines with a public address](https://docs.cloud.google.com/armor/docs/advanced-network-ddos) | Advanced protection needs Cloud Armor Enterprise |
| **Cloudflare Spectrum** | [Any TCP port, with the TLS passed through](https://developers.cloudflare.com/spectrum/reference/configuration-options/). Works before any provider | Other protocols than its own list need an Enterprise plan. The gateway then sees Cloudflare's addresses, not the devices', and [can't share by address](device-port.md#what-must-be-right-around-it) |

## Before you sign an SLA

1. **What do you promise during an attack?** Many contracts leave it out. Say so, or pay for the protection.
2. **How many new devices a second can your nodes take,** and how long does the whole fleet need to come back? Measure it, and set `HANDSHAKES` to fit.
3. **How long can a device work alone,** and do your customers know?
4. **Who is called at night,** at your company and at the provider?
5. **Has it been tried?** In AWS, [only partners that it has approved](https://aws.amazon.com/security/ddos-simulation-testing/) may play such an attack, and only against what Shield Advanced protects. Never do it without permission. What you can measure yourself, in a network of your own, is how many handshakes your nodes take.
