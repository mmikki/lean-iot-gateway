# Changelog

Notable changes are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project will use
[Semantic Versioning](https://semver.org/spec/v2.0.0.html) from its first release.

There is no release yet: the version is 0.0.0, and only the latest commit of
`main` is supported. Until now, the merged pull requests are the history. From
here on, a change that someone running the gateway or building a back end for it
would notice is listed under "Unreleased", and so is each release of
[lean-c-iot-client](https://github.com/mmikki/lean-c-iot-client) that it is
tested with.

## [Unreleased]

- A device that is slowed down, and closes without waiting for the answers to its
  messages, is no longer reported as gone without a goodbye if it said one. And what it
  sent before it closed is stored: before, messages that the gateway hadn't read yet
  were lost, though never acknowledged. It reads them for 30 seconds at most
  ([docs/messages.md](docs/messages.md#when-a-device-is-gone)).
- What each service sends with the right `configure` is limited too: new changes of the
  configuration to one device and to all of them, and everything with this right to one
  device. The same change sent again isn't a new one. `/publish` answers `too_many` for
  what is over: keep it, and send it again later. The alarms have the new causes
  `changes`, `changes_to_one` and `configuration_to_one`, and the numbers are in the new
  table `configure_limit`. **Before you update, compare them with what your services
  send** ([docs/limits.md](docs/limits.md#changes-of-the-configuration)), and **run
  `create-tables` before you update the nodes.**
- What each service sends with the rights `command` and `maintain` is limited, to one
  device and to all of them. `/publish` answers `too_many` for what is over, and an
  alarm names the service: `/alarms` has a new field `service`. The numbers are in the
  new table `sending_limit`. **Before you update, compare them with what your services
  send** ([docs/limits.md](docs/limits.md#when-a-service-sends-too-much)), and **run
  `create-tables` before you update the nodes:** a new node doesn't start with the
  old tables. A service for an urgent stop needs a token and numbers of its own.
- Devices get TLS records of at most 2 KB, so a client built with small records
  (`IOTC_TLS_SMALL_RECORDS`) can be used. Before, it lost its connection when more
  than 4 KB was sent to it at once. If the server's certificates take more than
  2 KB, they are now sent in pieces, which some older TLS libraries can't join:
  [docs/running.md](docs/running.md#2-the-certificates).
- A device's will is stored as a message when the device is gone without a goodbye,
  also if its node dies with it. Before, wills were ignored. Services read them in
  `/inbox`. **Run `create-tables` before you update the nodes.** A CONNECT with a
  broken will is refused.
- A message's type, whether it is text, and how long it is good (MQTT 5) are
  passed on, both ways: `content_type`, `text` and `expires_s` in `/inbox`,
  `/messages` and `/publish`. **Run `create-tables` before you update the nodes:**
  a new node doesn't start with the old tables. A device that sends broken
  properties is disconnected (0x81); before, they were ignored.
- Tested with the client's release 0.11.0, through a whole life on two nodes, also
  when a node or the database fails. **What a back end must know of it:** the
  client's reference applications take at most two commands at a time, and drop a
  third without an answer. The client itself takes only so many changes of its
  configuration. So send again what isn't answered, a command with the same ID:
  [docs/compatibility.md](docs/compatibility.md#what-the-back-end-must-do-itself).
  Since 0.8.0, a device that is held while it is away no longer loses its last
  messages: it sends them after its release.
- An acknowledged message is always stored. Before, some could be lost if the
  database ended the node's connection at the moment of storing them, such as
  when it stopped or handed over to another.
- Many devices can disconnect at once, such as when a mobile network fails. Before,
  since 28 December 2026, a node could stop taking devices when hundreds left among
  100,000 connected ones, until it was restarted.
- A device's older question for firmware never replaces a newer one. Before, it could
  when the device had moved to another node, and the device had to ask again. The
  question's `at` is now when the gateway got it, not when it was in the table.
