# Working in lean-iot-gateway

The rules every project shares are in dev-process's
`docs/agent-rules.md`, imported here from a clone beside this one
(`git clone https://github.com/mmikki/dev-process ../dev-process` if it
is missing):

@../dev-process/docs/agent-rules.md

## This repository

- **The contract** is `docs/compatibility.md`: what lean-c-iot-client
  needs. A change that meets a need updates its "Today" there, and
  starts with a test that fails without it.
- **Its checks:** `scripts/check.sh` runs on the host and starts the
  containers itself; never run two at once. `scripts/check.sh quick`
  while working. CI runs its steps `lint unit`, `component` and
  `vulnerabilities` as jobs of those names. Each part's output goes to
  `build/check/PART.log`.
- **The real client:** `scripts/check.sh real-client`, on this computer:
  it builds its device from ../lean-iot-cloud-demo. GitHub runs it every
  week only, with `health` and `firmware`, with the pinned client and its
  latest code (`CLIENT=main`), and opens an issue when it fails.
- **The evidence pack** reads `.github/evidence.toml`: a new file needs
  an area there, a new kind of check a rule. CI doesn't run `real-client`,
  `health` and `firmware` for a pull request: a change that V3 flags says
  whether they were run.
- **Never commit** `build/` or `target/`.
