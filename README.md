# lean-iot-gateway

A small MQTT server for devices that use
[lean-c-iot-client](https://github.com/mmikki/lean-c-iot-client). Devices talk to the cloud and the cloud
talks to devices, over mutual TLS. Devices never talk to each other, so it needs no message broker.

> **Status: early, and not for production.** The first milestone is reached: the real client 0.12.0 works with it through a whole
> life on two nodes, also when a node or the database fails. [docs/compatibility.md](docs/compatibility.md) says what was never tried,
> and [docs/security.md](docs/security.md#what-is-built-and-what-isnt) what is missing. For real devices, use Mosquitto or EMQX.

## How it works

```text
device ── mutual TLS, MQTT 5 ──> gateway node ──> PostgreSQL <── back end: registration,
device ──────────────────────>  gateway node ──>             <── configuration, commands
                                     ^                                │
                                     └───── HTTPS: send to device ────┘
```

- **Up:** a node stores each message in PostgreSQL, and only then acknowledges it (QoS 1).
- **Down:** the back end gives a message to any node, which finds the node that has the device. The answer
  says at once if the device is offline. Nothing is queued: whoever sent it decides whether to send again.
- **Several nodes** share the devices. If one dies, its devices connect to another.

## What it is not

- **Not a general MQTT broker.** No messages between devices, stored sessions, retained messages or QoS 2.
- **Not a whole cloud.** What a registration, a configuration or a command *means* is the back end's to decide.
  The gateway carries them, and enforces who may send and receive what.
- **Not ready for production.** The aim is a reference server, tested as a production server should be.

## Security

[docs/security.md](docs/security.md) says what is protected, from whom and why, for the whole system: devices, gateway, back end and
people. It also says what is missing. [docs/messages.md](docs/messages.md) says how services read what the devices sent, and
[docs/running.md](docs/running.md) how to set it up: the database, certificates and tokens.
[docs/production.md](docs/production.md) says what a real system needs around the gateway: a closed and watched network for the services, and the provider's
protection against large attacks, with a reference architecture for AWS.
[docs/limits.md](docs/limits.md) says what happens when a device goes crazy and sends without end, or a service sends too many commands or changes of the configuration.
[docs/firmware.md](docs/firmware.md) says how a device gets new software through the gateway, piece by piece, and what the service that gives it out must do.
[docs/health.md](docs/health.md) is about the report in which a device tells how it is, with its modem: what a cloud does with it, what it costs, and why it was decided so.

## Checking it

`scripts/check.sh` runs what a change must pass, the same here and on GitHub. It needs Podman only, and takes about two
minutes, more the first time.

| Step | What it checks |
|---|---|
| `lint` | Format, and the compilers' and linters' warnings |
| `unit` | The parsers and the small rules alone: known packets, random input, and how much a device may send |
| `component` | Real gateways and a real PostgreSQL, tested from outside, in Python ([tests/](tests/)) |
| `vulnerabilities` | Known faults in the packages and the image |
| `real-client` | The real lean-c-iot-client over mutual TLS, also its whole life on two nodes: held, released, a node killed, the database gone, shut out, let in, crazy and repaired. And as a forwarder for the programs of a Linux device. And its will, when it is killed. And its build with a small buffer for TLS. Not for each pull request on GitHub, but [every week](.github/workflows/weekly.yml), also with the client's latest code. It builds its device from lean-iot-cloud-demo's files, which must be beside this repository |
| `health` | [The health reports](docs/health.md) of the real client, from a held device, from one in trouble, and from one that gets too many changes of its configuration, to whoever monitors. About six minutes. On GitHub every week, too |
| `firmware` | [New software](docs/firmware.md) for lean-c-iot-client's reference firmware, read through the gateway by an emulated board, once while it is held. About a minute. On GitHub every week, too |

`scripts/check.sh quick` runs the first two, for every save. `CLIENT=main scripts/check.sh real-client` takes the client's latest code instead of the pinned release.

## Where it comes from

A proof of concept, `mqtt-server-poc`, which isn't public, built the same gateway in Python, Go and Rust and compared them. The
Rust gateway did 12 hours with 2,000 simulated devices: 4.3 million commands, none over a second, and no
growing memory. This project continues with Rust only.

## The order of work

1. **Skeleton:** the Rust gateway from the proof of concept, its checks on GitHub, a protected `main`.
2. **Compatibility:** every "must" in [the contract](docs/compatibility.md) has a test that passes.
   Nothing new is added before that, but security: the back end's authentication is built.
3. **For real use:** limits for each device, which are built, and measurements.

## Related projects

To see the whole set work together, start with
[lean-iot-cloud-demo](https://github.com/mmikki/lean-iot-cloud-demo).

| Project | What it is |
|---|---|
| [lean-c-iot-client](https://github.com/mmikki/lean-c-iot-client) | The client in the device. It decides what the gateway must do |
| [lean-iot-cloud-demo](https://github.com/mmikki/lean-iot-cloud-demo) | A whole demo cloud with EMQX as its broker: the back end that this gateway doesn't have. Not for production |
| [tiny-test-harness](https://github.com/mmikki/tiny-test-harness) | Tests embedded applications from the outside, against faulty networks and servers |
| [tls-handshake-lab](https://github.com/mmikki/tls-handshake-lab) | Learn TLS by running real handshakes and seeing inside them |

## Contributing, security and licence

[CONTRIBUTING.md](CONTRIBUTING.md) says how to take part, and [SECURITY.md](SECURITY.md) how to report a vulnerability in private.

Licensed under the [Apache License, Version 2.0](LICENSE), as the client is. The packages it is built from
([Cargo.lock](Cargo.lock)) keep their own licences.
