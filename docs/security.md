# Security architecture

**Decided on 26 December 2026** ([the four decisions](#decided)). It says what is protected, from whom, and why, in the whole
system and not only in the gateway. [What is built](#what-is-built-and-what-isnt) is less than what is described.

**For** whoever builds, deploys or reviews a system with this gateway. The device's side is
[lean-c-iot-client](https://github.com/mmikki/lean-c-iot-client)'s, and its
[cloud guide](https://github.com/mmikki/lean-c-iot-client/blob/v0.12.0/docs/cloud-guide.md) is where the rules here come from.

## In short

**The worst that can happen isn't that somebody reads a temperature. It is that somebody else commands the whole fleet:** opens valves,
changes the software, or makes every device useless. So the design follows four rules:

1. **Assume that each part will be broken into one day,** also the back end, and make sure that it isn't enough alone.
2. **Making a device safer is easy. Giving it more takes more.** One alarm may hold a device. Releasing it takes another service
   and two people.
3. **Nothing done remotely is irreversible.** What an attacker can do must be what we can undo.
4. **What isn't allowed is refused,** also when a part is missing, wrong or doesn't answer.

## The system

![Five zones: the makers with their offline keys, the field and the internet, the edge with the gateway nodes, the private network with the database and six services, and operations with its people. Seven numbered links join them.](images/security-system.svg)

Trust changes at each border between two colours. Everything that crosses one is checked on the inner side. In real life a load balancer
stands before the nodes. It passes the TLS through unopened, so it needs no trust and isn't drawn.

| Link | Who proves what to whom | Why this way |
|---|---|---|
| **1** Maker → device | The maker's CA signs the device's certificate, once, in the factory | It is the root of everything: who has this CA's key can make devices |
| **2** Device ↔ gateway | Mutual TLS. Both have certificates | A device has no person to type a password, and its key can stay inside a chip |
| **3** Gateway ↔ gateway | HTTPS and a token for nodes only | A node asks another to send to a device. The other must know that a node asks |
| **4** Gateway → database | TLS, checking the database's certificate, and the gateway's own database user | The database says who is released. Who can write there needs no token at all, and [who can only read there could stop everything](service-access.md). So nobody else connects to it |
| **5** Service → gateway | HTTPS and the service's own token, with only its rights | [The main question of this page](#why-tokens-and-where-not) |
| **6** Person → service | Sign-on with a second factor, and roles | The gateway doesn't know people. [Who decides](#who-may-do-what) is settled before it |
| **7** Administrator → nodes | The platform's own access control | This person can change anything, so there are few, and what they do is recorded |

## What is protected

| | What | If it is lost |
|---|---|---|
| **P1** | **Control of the devices:** commands, settings, software | Harm to people and property. Thousands of devices at once |
| **P2** | **The decision which devices are trusted:** release, hold, shut out | The brake is gone: whoever sent the bad command also undoes the hold |
| **P3** | **The device CA's key** | Anyone can make devices. They can't be told from real ones |
| **P4** | **The server's private key** | Somebody can pose as the cloud, until the certificate expires |
| **P5** | **What the devices tell** | Privacy, and often the law. Telemetry shows when people are at home |
| **P6** | **Being there:** devices can connect and be reached | The service stops. And nobody can hold or update devices when it is needed most |
| **P7** | **The record of who did what** | Nobody can tell what happened, or what must be undone |

P1 and P2 come first. Where they conflict with P6, they win: if the gateway can't find out whether a device is released, it doesn't let its
message through.

## The actors

### People

| Actor | In real life | May | Must never be able to |
|---|---|---|---|
| **Operator** | Runs the devices daily | Send settings and commands, hold a device | Release a device, order an update |
| **Maintainer** | Responsible for the devices' software. Few people | Order updates and restarts | Sign software, release a device |
| **Releaser** | Vouches that a device is right. Two people together | Release, let in again | Change what they release |
| **Security** | On call | Hold and shut out, at any hour and alone | Release alone what they held |
| **Platform administrator** | Runs the nodes, the database and the secrets | All of it: so few people, for a limited time, and recorded | Reach the makers' keys |
| **Installer** | Puts the device in its place | Touch the device | Reach the cloud |
| **Customer** | Owns or uses the device | See and command their own, through the product's app | See another's. The gateway doesn't know customers: the app's back end must check |
| **Device maker** | Factory, often another company | Give a device its identity | Release it. A new device is limited until somebody here releases it |
| **Firmware maker** | Developers and their signing key | Sign software | Send it to devices |
| **Auditor** | Checks afterwards | Read the record | Change it |

**In a small company one person has many of these roles.** That is common, and works, if each role still has its own sign-on and its own
token. Then a stolen laptop or token opens one of them, not all. But two people should always be needed for a release after an incident.

### Programs

| Actor | Its work | Its rights in the gateway |
|---|---|---|
| **Device** | Talks about itself, and only itself | By certificate. Limited until released |
| **Gateway node** | Carries messages and enforces the rules. Decides nothing | `node` |
| **Device service** | Answers registrations, compares and sends settings | `register`, `configure` |
| **Commands** | Sends commands, waits for replies | `command` |
| **Maintenance** | Orders updates and restarts | `maintain` |
| **Firmware** | Gives out pieces of signed files. Devices ask it directly, so it meets the most hostile input | `firmware` |
| **Monitoring** | Watches, and stops what looks wrong by itself | `observe`, `restrict` |
| **Release service** | Checks that two people agreed, then releases | `release` |

**Why so many services?** Because a right protects nothing if one program has all of them. They can share code and even a computer, but should
be separate processes with separate secrets. **At the very least, keep the release service apart.** It is small, changes seldom, and is the
one that must still be trusted when another is broken.

### Attackers

| Who | Has | Wants or can | What stands in the way |
|---|---|---|---|
| **A stranger on the internet** | An address and a port | To get in, or to flood | No certificate, no connection. Limits on new connections. The code that reads strangers' bytes is Rust without `unsafe`, and is tested with random input |
| **Somebody on the way** | The network near a device | To listen, change, or pose as the cloud | TLS both ways |
| **A device's owner, or a thief** | A real device, its chip and time | Its key. Then to act as that device | It can only be *that* device: its own topics, only its own data. Security shuts it out |
| **A copy of a device** | The same key twice | To hide behind the real one | The two push each other off, which monitoring sees |
| **An insider** | One role | More than that role | Separate roles, two people, the record |
| **Whoever breaks into a service** | Its token, and what it can read | The fleet | [Its rights end where its work ends](#if-one-part-is-broken-into) |
| **Whoever breaks into a node** | Everything on that node | The fleet | Little: see below |
| **A supplier's mistake, or worse** | A package that we build in | Anything the program can | Few packages, fixed versions, a look for known faults at each change |

## Who may do what

![Five rows from what makes a device safer, which one person or an alarm may do, to what gives it full rights, which takes two people and a service of its own.](images/security-authority.svg)

**The gateway knows services, not people.** A token says "the maintenance service", never "Anna". So each service must check the person, and
write down who asked. The gateway writes down which token did what. The two records together answer "who?".

| Right | Allows in the gateway | Why it is separate |
|---|---|---|
| `observe` | The statistics, the alarms, what is known of a device, and the health reports | Monitoring needs no private data |
| `read` | All stored messages | Private data. Few services need all of it |
| `register` | Send `register/ack`. Read registrations and settings | False answers could stop a fleet. They can't release anything: the gateway keeps that itself |
| `configure` | Send `cfg/...`. Read the same | Reaches held devices, but the device sets limits to what settings can do |
| `command` | Send anything that no other right covers | Acts on the world. Never reaches a held device |
| `firmware` | Send `fw/...`. Take the questions for it | Pieces of a file that the device checks by its signature |
| `maintain` | Send `maint` | Changes the device's software, and reaches held devices |
| `restrict` | Hold and shut out | Automatic alarms need it. It can stop the service, but that can be undone |
| `release` | Release and let in again | Undoes every brake |
| `audit` | Read who decided what | Whoever decides shouldn't be the one that checks |
| `node` | What nodes ask of each other | It can send anything to any device, so no service gets it |

### A new device's way to its rights

![A device connects, registers and is told to wait. The device service passes it on, two people agree, the release service releases it in the gateway, and only then the device is told that it may work.](images/security-release.svg)

**No single service can bring a device to work.** The device service can say `stored`, but the gateway still drops what the device sends. The release
service can release, but not send. For thousands of new devices, the two people approve a batch, such as a delivery from the factory, and
not each device.

## Why tokens, and where not

A **token** is a long random secret that the caller sends with each request. A **client certificate** proves that the caller has a private key,
without sending it.

| | Only the network | Token | Client certificate | Signed short-lived token |
|---|---|---|---|---|
| **How** | "Only our services can reach the port" | Secret in each request | Mutual TLS | An identity provider or the cloud gives one that expires in minutes |
| **Tells the services apart** | No | Yes | Yes | Yes |
| **If a log or a backup leaks** | — | **The token works for whoever finds it** | Nothing secret was sent | Useless soon |
| **To run it** | Nothing | Give out and change secrets | A CA of your own, and renewal that never fails | An identity provider that is always there |
| **If the upkeep is forgotten** | — | It works, but the secret gets old | **Everything stops when it expires** | Everything stops when the provider does |
| **Can be tried on a laptop** | Yes | Yes | With some work | Hardly |

**Devices: certificates, always.** There are thousands, they are in strangers' hands, and the client is built for it.

**Services: tokens first.** There are few, six in the picture, in one private network, and their secrets are kept where the database's password already is. The
token's weakness, that whoever finds it can use it, is real. These measures keep it small:

- HTTPS always, so that nobody on the network sees it.
- The port is reachable only from the services' network. **Both are needed:** the network and the token.
- Few rights each. A found token opens one door.
- The gateway stores only hashes. Its file, its backups and its logs contain no token.
- Made by a machine, 256 random bits. Nobody chooses one, so nobody can guess one.
- Two valid at the same time for each service, so that changing one stops nothing. So it can be done every few months, and gets practised.

**Certificates later, without changing anything else.** The gateway first finds out who calls, then looks up what they may do. Only the first step
differs. So whoever already has a CA for services, or a service mesh, can have certificates added. [RFC 8705](https://www.rfc-editor.org/rfc/rfc8705)
describes a token that works only together with its owner's certificate.

**When tokens aren't enough:** if services call from outside the private network, if several companies run them, or if a rule
that you must follow says so. Then use certificates from the start.

**Between nodes: a token too, but with care.** A node learns another's address from the database. Whoever can write there could name their own computer, and
be sent the token. So a node sends it only over HTTPS, to a computer with a certificate from the nodes' own CA. That certificate isn't the
one that devices see: a different name, a different key.

## If one part is broken into

The honest test of the design: the attacker has everything that this part has.

| Broken | The attacker can | But not | We then |
|---|---|---|---|
| **One device** | Lie about its own state | Be, read or command another | Shut it out |
| **Device service** | Send wrong settings to the fleet, [to 1,000 devices at once and then 10 each second](limits.md#changes-of-the-configuration), read registrations and settings | Send commands or updates, release | Hold the fleet, change the token, send the right settings, release in batches |
| **Commands** | Command every released device, [so many at once and then slowly](limits.md#when-a-service-sends-too-much) | Reach a held one, change settings or software | **Hold the fleet: it stops at once** (within about 2 seconds) |
| **Maintenance** | Restart devices and order updates, [a few each](limits.md#when-a-service-sends-too-much), and 100 devices at once and then 10 each minute | Install software that isn't signed | Change the token |
| **Monitoring** | Hold or shut out the whole fleet | Make a device do anything | Change the token, release in batches |
| **Release service** | Undo holds | Command, or change anything | Change the token, hold again |
| **Portal** | Act as any person who may use it | Get round the second person, if the release service checks the two sign-ons itself | Close it. The services go on |
| **Database, writing** | Release and let in everyone, read and forge messages | Command devices directly | Restore. **It gets round the gateway's rights,** so few may write |
| **A gateway node** | **Nearly everything:** send any message to its devices, read theirs, release, pose as the cloud | Install unsigned software, make a change that can't be undone | Stop it, change its secrets and the server's certificate |
| **The device CA** | Make devices that look real | Get them released | Shut out, find out which are real. Months of work |

**The gateway node is the most valuable target, and faces the internet.** That can't be avoided: it must read what devices send, to say who may send what.
So it does little and knows little, its file system is read-only, it has no way out to the internet, and what a device accepts has limits of its own:
signed software, settings within bounds, always a way back. **That is why the device's own protection matters as much as the cloud's.**

## What is built, and what isn't

| | Rule | Today |
|---|---|---|
| **S1** | A device proves itself with a certificate, and is only itself | Built and tested, also with the real client |
| **S2** | Limited until released, enforced by the gateway | Built and tested, also with the real client |
| **S3** | Shut out within about 2 seconds, without revoking anything | Built and tested, also with the real client |
| **S4** | Callers prove who they are, and each has its own rights | Built and tested |
| **S5** | HTTPS on that port, with a certificate of its own | Built and tested |
| **S6** | The gateway refuses to start without S4 and S5, unless told that it is a test | Built and tested |
| **S7** | Who is let in again is limited first, and released separately | Built and tested |
| **S8** | Each release, hold, shutting out and letting in is recorded, with the caller's name | Built and tested. The right `audit` [reads it](running.md#who-decided-what). Refused calls are only in the log |
| **S9** | Separate database users: one makes the tables, the nodes use them, and nobody else connects | Built and tested. The gateway refuses to start as the tables' owner, and warns if somebody else can connect |
| **S10** | The database's certificate is checked | Built and tested: another CA, another name, or an expired certificate is refused, also later while the gateway runs. So is a database on another computer without encryption |
| **S11** | Limits for each device. One that sends far too much is held at once, with an alarm ([how](limits.md)) | Built and tested, also with the real client. The gateway passes the device's own report on, tested with the real client, which has it since 0.7.0. Since 0.8.0 the device limits itself too |
| **S12** | Old messages are deleted | Built and tested. After 7 days, or as the tables' owner decides. A node can't delete more than that |
| **S13** | The gateway itself checks each device's certificate, so nothing before it needs trust | Built and tested. A load balancer passes the TLS through. One that ends it can't be used |
| **S14** | A limit on connections to the HTTPS port | Built and tested ([how](https-port.md)). Without a token a connection has 10 seconds, and the oldest goes when there are too many. Each service has 100. A flood of TLS handshakes is [the network's to stop](production.md#the-services-network) |
| **S15** | A limit on unfinished connections to the devices' port | Built and tested ([how](device-port.md)). Places and handshakes are shared by address, so one stranger can't keep devices out. Thousands of addresses can: that is [the provider's to stop](production.md#the-devices-port) |
| **S16** | A limit on the memory that a service's requests and answers take | Built and tested ([how](request-memory.md)). Each service has 16 MB at once, and what is more waits. What waits for slow devices is S17 |
| **S17** | A limit on the memory for what waits for devices that don't read | Built and tested ([how](slow-devices.md)). Each device has 8 KB of its own, and all share 64 MB for more. One that takes no answers isn't read any further, so one stolen certificate can't fill a node |
| **S18** | A service that is broken into can't stop the others, or the gateway | Built and tested ([how](service-access.md)). Services have no database user, as even one that may only read could stop everything. Each reads through the gateway what its rights allow |
| **S19** | A limit on the commands, orders and changes of the configuration that each service sends, to one device and to all | Built and tested ([how](limits.md#when-a-service-sends-too-much)). An alarm names the service. Each node counts by itself |

[running.md](running.md) says how to make the tokens, the certificates and the nodes' database user.

## What the gateway can't do for you

Whoever deploys it must do these. Without them the system isn't safe, however good the gateway is.

- **Keep the device CA offline,** and let each device make its own key, in a chip that doesn't give it out.
- **Sign the firmware,** and let the device check it before it runs.
- **Separate the networks:** only the devices' port, 8883 or [443](running.md#port-443), is open to the internet, and only for the nodes. The services' network must be [closed and watched](production.md#the-services-network): the tokens are the second line there, not the first.
- **Protect the devices' port against large attacks.** The gateway can't: [what the provider must do](production.md#the-devices-port), with an architecture for AWS.
- **Keep secrets in a store made for them,** not in files in a repository, images or chat.
- **Watch:** refused devices, refused callers, two connections with one identity, a sudden number of holds or releases, and the open [alarms](limits.md#the-alarm). An alarm that reaches nobody is none.
- **Practise:** change a token, renew a certificate, hold a hundred devices and release them, restore the database. The first time shouldn't be the real one.
- **Know the law that applies.** Telemetry about people is personal data. In the EU, whoever sells products with digital elements has had to report
  exploited weaknesses since 11 September 2026, and must meet the rest of the Cyber Resilience Act from 11 December 2027
  ([overview](https://ncsc.gov.ie/cra/)).

## Decided

1. **Tokens for services and nodes first,** certificates when somebody needs them, for the reasons [above](#why-tokens-and-where-not).
2. **Eleven rights, with `restrict` apart from `release`.** An alarm may then hold a device by itself, but not release it. Fewer rights would be easier to
   explain, but each one here is held by a different service.
3. **Letting a device in again leaves it limited** (S7). A device that was stolen or copied deserves a new decision.
4. **Separate database users** (S9) in the same step as the tokens, which protect little if every service can write to the database. Since 28 December 2026 services have none at all ([why](service-access.md)).

Not decided here: how people sign on, and how two people agree. That is the back end's, and each company has its own way.
