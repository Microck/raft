<p align="center">
  <img src=".github/assets/raft-logo.png" width="220" alt="raft logo">
</p>

<h1 align="center">raft</h1>

<p align="center">
  <a href="https://github.com/Microck/raft/releases"><picture><source media="(prefers-color-scheme: dark)" srcset="https://shieldcn.dev/github/release/Microck/raft.svg?variant=secondary&amp;size=xs&amp;logo=false&amp;mode=dark"><img src="https://shieldcn.dev/github/release/Microck/raft.svg?variant=secondary&amp;size=xs&amp;logo=false&amp;mode=light" alt="release"></picture></a>
  <a href="https://github.com/Microck/raft/actions/workflows/check.yml"><picture><source media="(prefers-color-scheme: dark)" srcset="https://shieldcn.dev/github/ci/Microck/raft.svg?workflow=check.yml&amp;branch=main&amp;variant=secondary&amp;size=xs&amp;logo=false&amp;mode=dark"><img src="https://shieldcn.dev/github/ci/Microck/raft.svg?workflow=check.yml&amp;branch=main&amp;variant=secondary&amp;size=xs&amp;logo=false&amp;mode=light" alt="ci status"></picture></a>
  <a href="https://www.npmjs.com/package/@microck/raft"><picture><source media="(prefers-color-scheme: dark)" srcset="https://shieldcn.dev/npm/dt/%40microck%2Fraft.svg?variant=secondary&amp;size=xs&amp;logo=false&amp;mode=dark"><img src="https://shieldcn.dev/npm/dt/%40microck%2Fraft.svg?variant=secondary&amp;size=xs&amp;logo=false&amp;mode=light" alt="npm total downloads"></picture></a>
  <a href="LICENSE"><picture><source media="(prefers-color-scheme: dark)" srcset="https://shieldcn.dev/github/license/Microck/raft.svg?variant=secondary&amp;size=xs&amp;logo=false&amp;mode=dark"><img src="https://shieldcn.dev/github/license/Microck/raft.svg?variant=secondary&amp;size=xs&amp;logo=false&amp;mode=light" alt="license"></picture></a>
</p>

---

`raft` is an independent, self-hosted open-source alternative to
[boat.dev](https://boat.dev). it gives you persistent Linux boxes on machines you
control, with command execution, Docker, file transfer, snapshots, forks and a
private desktop. boxes are unprivileged Incus containers that share the host kernel.
use trusted workloads only: your SSH identity controls the host. Raft is not affiliated with Boat.



https://github.com/user-attachments/assets/ad6b0e67-1e33-4e36-a51b-401f29901eae



[setup](docs/operations.mdx) | [feature parity](docs/boat-capabilities.md) | [verification](docs/verification.mdx) | [agent skill](skills/raft-cli/SKILL.md) | [mcp server](docs/guides/mcp.mdx) | [sandbox sdk provider](sandbox-sdk/README.md) | [docs site](https://raft.micr.dev/)

## quickstart

follow the [setup guide](docs/operations.mdx) to install the CLI, configure SSH,
set up Incus and download or build an image.

install the CLI on Linux, macOS or Windows:

```sh
npm install -g @microck/raft
raft --version
```

| requirement | minimum |
| --- | --- |
| host | dedicated ARM64 or AMD64 Ubuntu host, 2 CPUs, 8 GiB RAM, 80 GiB free disk, plus the pool size if you enable own box disks |
| host access | SSH and passwordless sudo |
| controller | Linux, macOS on Apple silicon or Windows x64, SSH and SCP; npm or a native release binary for installation |

then onboard a dedicated Ubuntu host over key-based SSH. `raft host add` checks
the host, shows its plan, provisions Incus, imports a verified image and runs a
smoke test:

```sh
raft host add lab --ssh ubuntu@192.0.2.10
```

once your host and image are configured, run the commands below. replace `lab`
with a location from your configuration:

```sh
box=$(raft new --location lab --ttl 600 --persistent --purpose "Explore Raft" --owner "local operator" --next "Destroy after exploring")
raft exec "$box" -- node --version
raft ssh "$box"
raft stop "$box"
```

## use your own sandbox backend

register a trusted executable plugin as a location, then use the same commands:

```sh
raft plugin add cloud -- node /absolute/path/to/plugin.mjs
raft plugin info cloud
raft new --location cloud --disposable
```

plugins own their dependencies and provider guarantees. the core CLI is a native
binary with no runtime dependency. see [user plugins](docs/guides/plugins.mdx) and the runnable
[sandbox-sdk adapter](examples/sandbox-sdk/README.md).

## give an agent raft tools

`raft mcp` is a Model Context Protocol server. it gives a coding agent typed tools
for boxes, commands, files, snapshots and background jobs, so the agent does not
have to learn the CLI first. install it into a harness with one command:

```sh
raft mcp install claude-code codex cursor
raft mcp install cursor --name raft-lab --location lab --read-only
```

the server speaks MCP 2026-07-28 and the older `initialize` handshake. it runs on
stdio only and holds no state. see the [MCP guide](docs/guides/mcp.mdx).

## image and workspace control

the image builder starts with Debian 13 and installs language runtimes,
build tools, GitHub CLI, Docker, Chromium, FFmpeg and a Voxl desktop with optional noVNC.
a short guide in `/opt/raft/AGENTS.md` tells Claude Code and Codex how the box works. build your own image
or download an image for your host architecture from
[versioned releases](https://github.com/Microck/raft/releases). pin its fingerprint
in your configuration. see
[image builds and boot measurements](docs/boot-performance.mdx) for checks and timings.

see the task guides for [background jobs](docs/guides/background-jobs.mdx),
[file transfer](docs/guides/files.mdx),
[snapshots and forks](docs/guides/snapshots-forks.mdx),
[private services and desktops](docs/guides/desktop-services.mdx),
[backup and recovery](docs/guides/backup-recovery.mdx)
and [Docker](docs/guides/docker.mdx).

See [project setup and templates](docs/guides/project-setup.mdx),
[persistent services](docs/guides/long-running-services.mdx),
[scripting and CI](docs/guides/scripting-ci.mdx),
[disposable CI jobs](docs/guides/ci-jobs.mdx), and
[upgrades](docs/guides/upgrades.mdx) for complete operator workflows.

stop the source box before taking a snapshot, restoring one or making a fork.
stopping a box ends its jobs without saving process memory.

backups include the box's files and credentials. keep them private and import
only trusted exports. a long backup can delay expiration checks on its host.

## startup performance

median startup times from five runs per architecture on native Ubuntu 24 CI
hosts. each box had one CPU, 2 GiB RAM and a cached image:

| measurement | ARM64 | AMD64 |
| --- | ---: | ---: |
| command ready after create | 0.87 s | 1.38 s |
| Docker ready after create | 2.28 s | 3.04 s |
| desktop, after its separate start request | 1.12 s | 1.59 s |
| compressed development image | 1.79 GiB | 1.86 GiB |

times depend on hardware, installed software and services, storage, image cache
and SSH latency. the measurements include CLI and SSH overhead. they exclude
image downloads and host reboots.

the first image unpack can take longer. the runners used different hardware,
so these results do not show that ARM64 is faster.

both native images passed the lifecycle tests and all 31 development-tool checks. see
[measurements and methodology](docs/boot-performance.mdx) for raw samples,
resume timings and the measured image-size and desktop-startup improvements.

## feature parity

✅ supported · ❌ unavailable · ❓ not established in Boat's docs. matching checks
do not imply identical behavior. the [full comparison](docs/boat-capabilities.md)
records differences, sources and test coverage.

| Capability | Boat | Raft | Raft limits / differences |
| --- | :---: | :---: | --- |
| Self-hosting on operator hardware | ❌ | ✅ | Incus on your hosts |
| Native ARM64 workspaces | ❌ | ✅ | Boat documents x86_64 machines only |
| Create/list/inspect/delete | ✅ | ✅ | Single operator |
| Persistent stop/resume | ✅ | ✅ | Shared host kernel |
| TTL and lifetime extension | ✅ | ✅ | Persistent boxes retain disk; disposable boxes delete |
| CPU/memory sizing and usage | ✅ | ✅ | Whole, fractional or shared CPUs and MiB or GiB of RAM up to the host. Usage covers the shared pool or the box's own disk |
| Host capacity estimates | ❌ | ✅ | Advisory only; Raft has no box count limit. Boat reports plan limits |
| Root terminal and command execution | ✅ | ✅ | Host SSH transport |
| Disposable foreground CI jobs | ✅ | ✅ | `raft run` provides a fixed timeout, Git-aware upload, artifact collection and guarded cleanup |
| Background jobs, logs and cancellation | ✅ | ✅ | No process checkpoints |
| File upload/download | ✅ | ✅ | Files and recursive trees; new directory destinations only |
| Snapshots and same-host forks | ✅ | ✅ | Stopped source, checked under the lifecycle lock |
| Deploy/delete named snapshots | ✅ | ✅ | Same-host templates and named snapshot deletion |
| Portable backup/recovery | ❓ | ✅ | Raft native archives; Boat whole-instance archive import is not established |
| Docker and development tools | ✅ | ✅ | Native ARM64 and AMD64 images. See [image tests](docs/boot-performance.mdx) |
| Private port forwarding | ✅ | ✅ | Local SSH tunnel |
| Desktop access | ✅ | ✅ | Voxl by default; optional noVNC; see verification limits |
| Reverse forwarding | ✅ | ❌ | Not implemented |
| Public workspace hosting and browser-only streaming | ✅ | ❌ | Not implemented |
| Resize on resume/fork | ✅ | ✅ | Optional CPU/RAM overrides; disks keep their size |
| CLI-wide JSON mode | ✅ | ❌ | Boat JSON/JSONL; Raft list/info/usage/capacity/config plus prune JSONL |
| Snapshot file browsing/download | ✅ | ❌ | Whole-box backup only |
| Strict per-box disk quotas | ✅ | ✅ | On hosts deployed with `--disk-pool`, `new --disk SIZE` gives a box its own fixed-size, copy-on-write disk; the default shared pool has none |
| Separate-kernel VM isolation | ✅ | ❌ | Container runtime |
| Named environments and managed secrets | ✅ | ❌ | Manual configuration |
| Organizations and webhooks | ✅ | ❌ | Raft is single-operator; no event API |
| Dashboard and remote API | ✅ | ❌ | CLI and Sandbox SDK provider; no dashboard or remote API |
| Managed agent conversations | ✅ | ❌ | Not implemented |
| Automatic deletion and retention | ✅ | ✅ | Disposable deletion, optionally by default; per-host retention deletes boxes stopped for N hours; age-based prune with preview |
| CLI self-update | ✅ | ✅ | Explicit `raft self-update` for npm global installs and native release binaries plus a daily stderr notice. Boat also updates itself after commands; Raft only notifies |

## verification and development

install Blood v0.0.26, then run `blood check`, `blood lint`, `blood test --engine native`
and `blood build --release -o dist/raft` to check the CLI.
[verification](docs/verification.mdx) lists the real-host test suites.
they create disposable boxes and remove only their own fixtures.

the optional `--restart-incus` check restarts the host's Incus daemon. run it on
dedicated test infrastructure.

the tests cover Raft's behavior. they do not compare it against the live Boat
service. Raft has not had a security audit.

read [the contract](docs/contract.md), [architecture and references](docs/boat-parity-design.md)
and the optional [agent skill](skills/raft-cli/SKILL.md).

## license

[MIT](LICENSE). third-party tools retain their own licenses.
