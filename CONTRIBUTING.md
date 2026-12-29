# Contributing

Thank you for your interest. This is a hobby project, maintained on a best-effort basis: there is no release schedule, and replies to
issues and pull requests may take a while.

New to the code? The [README](README.md) says how it works, and [docs/compatibility.md](docs/compatibility.md) what it must do.

## Running the checks

Everything runs in containers. The only requirement is [Podman](https://podman.io/docs/installation). `scripts/check.sh` runs what
GitHub runs, and `scripts/check.sh quick` the fastest part of it. The README lists the steps.

`real-client`, `health` and `firmware` don't run for a pull request, only every week on `main`. They need lean-iot-cloud-demo beside this repository.
If you can't run them, say so in the pull request.

## Pull requests

- **Keep each pull request to one change,** with its tests, and update the documents that it affects.
- **A change that closes a gap** in the contract starts with a test that fails without it.
- **Begin the description with `Intent:`**, one line on what the change is for, and `Areas:`, the areas of
  [.github/evidence.toml](.github/evidence.toml) that it touches. Then what changed, how you checked it, and any judgement call that you
  made without asking.
- **Read the evidence pack,** a comment that a script writes on each pull request: what the change touches, and what it weakens. Explain
  each of its flags by its ID under `## Explanation` ([how](https://github.com/mmikki/dev-process/blob/main/evidence/README.md)).
- **The checks must pass,** and the owner approves it.

The way of working is described in [dev-process](https://github.com/mmikki/dev-process/blob/main/docs/release-process.md), shared with
the related projects.

## AI-assisted contributions

Most changes here are made by the owner's AI agent, under its own account, `mmikki-agent`, and approved by the owner. Other
AI-assisted contributions are welcome on the same terms as any other:

- **You are responsible for every line.** Review and understand it, run the checks, and be ready to explain it.
- **Say so in the pull request,** and keep any co-author lines in the commits.

## Reporting problems

Report bugs and ideas as GitHub issues. Report security problems privately, as [SECURITY.md](SECURITY.md) describes, not in public
issues.

By contributing, you agree that your contribution is licensed under the project's licence, Apache-2.0 ([LICENSE](LICENSE)).
