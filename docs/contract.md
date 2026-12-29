---
title: Runtime contract
description: Detailed implementation behavior and safety boundaries for maintainers.
---

# Raft contract

This is the implementation reference for maintainers and advanced operators.
For a first run, use [host setup](./operations.mdx) and [your first box](./first-box.mdx).

Raft defaults to unprivileged Incus system containers, which share the host kernel. On a KVM-capable Incus location with a pinned `vmImage`, `raft new --vm` and `raft run --vm` boot a virtual machine with its own kernel. Images must match the host architecture. VM images must boot with the Incus guest agent and provide the same workspace tools as the container image. Snapshot copies and recovered backups keep their instance type. Both types use the same Raft network and lifecycle policy.

## Executable location plugins

Users can register trusted controller executables as locations with `raft plugin
add LOCATION -- COMMAND ...`. `plugin info` inspects their versioned capability
handshake; `plugin remove` unregisters them without changing provider resources.
Plugins own their dependencies and provider guarantees. The dependency-free
native CLI keeps Incus as its built-in backend.

Plugin entries use `plugin` argv and optional `options`, not `ssh`. Selected
commands negotiate protocol 1 before invoking a declared action with inherited
stdio and a JSON `RAFT_PLUGIN_REQUEST` environment value. Unsupported commands
fail without invoking the action; uncertain actions are never retried. Plugin box
IDs are opaque after the location separator. Explicit and configured `new`
defaults apply; omitted built-in Incus sizing does not. `config` reports plugin
host policies as `null`. Incus deployment tools select only SSH locations.

Incus-specific guarantees in the sections below do not apply to plugins.
Plugins run with the controller user's privileges and inherited credentials;
they are not sandboxed. See [user plugins](./guides/plugins.mdx) for the complete
protocol, output contract and a sandbox-sdk adapter.

## Image releases

- Versioned releases provide clean ARM64 and AMD64 templates with SHA-256 checksums, package inventories, and build provenance.
- Publication requires native lifecycle checks, recovery verification, and fresh AMD64 Ubuntu VM provisioning and reboot checks.
- Disposable AMD64 KVM verification uses a sparse 100 GiB disk and does not certify physical storage capacity or ARM64 host reboot behavior.

## CLI distribution

- npm publishes `@microck/raft` with the native Blood binary and deployment files. Its executable is `raft`; the controller supports Linux x64 and arm64, macOS arm64 and Windows x64, and Incus hosts require Linux. Linux binaries are static and need no particular glibc; x64 binaries run on CPUs without AVX. On Windows, `raft run` is refused because its deadline signaling needs a POSIX controller. Installation runs no scripts and downloads no workspace images.
- `raft --version` reports the release version without reading host configuration. The Blood package, npm metadata and release tag must agree before publication.
- Release assets use native CLI binary names such as `raft-linux-x64`, `raft-linux-arm64`, `raft-darwin-arm64` and `raft-win32-x64.exe`, npm tarballs and both native images with checksums. The release workflow verifies installation outside the checkout and publishes npm with provenance before creating the GitHub release.
- **Self-update**: `raft self-update [--check | --version X.Y.Z]` takes the latest version from the GitHub releases API and compares versions numerically. It upgrades only npm global installs (through the registry, at the same prefix) and native release binaries (a release asset verified against the release `SHA256SUMS`), and refuses checkouts, uv tools and other layouts. It never downgrades without `--version`, never changes hosts, and prints `raft doctor` as the next step. `--check` exits `100` when a newer release exists.
- **Release notice**: At most once per 24 hours a command checks the latest release in the background and, if it is newer, prints one stderr line after the command. It never installs, prompts, changes stdout or exit status, or waits more than 2 seconds; failures stay silent. `RAFT_NO_UPDATE_CHECK=1` disables it, and `self-update` and `--version` skip it.

## Infrastructure and deployment

- **Strict infrastructure validation**: Deployment refuses conflicting storage or network names and incomplete infrastructure rather than overwriting or repairing state.
- **Storage pool sizing**: The shared Btrfs pool `raft-data` must retain its configured 60 GiB size. The own-disk pool `raft-disks` is opt-in: deployment creates it only when `--disk-pool SIZE` is given, on a fresh host or on any later redeploy, as a loop-backed LVM thin pool (`lvm.use_thinpool=true`) of SIZE whose file is allocated in full on the host disk and whose thin pool uses `--discards nopassdown`. A fresh host needs 80 GiB free, plus SIZE when `--disk-pool` is given; adding the pool later needs SIZE plus 20 GiB free. A host without `raft-disks` is healthy. An existing `raft-disks` keeps its size, a different explicit `--disk-pool` is refused, and a pool with another driver or thick volumes is rejected. Deployment never resizes either pool.
- **Firewall precedence**: Redeployment reapplies firewall rules. Incus startup requires successful firewall application before the daemon starts, including socket activation.
- **Guided onboarding**: `raft host add LOCATION --ssh TARGET` probes the target read-only and refuses unsupported hosts, including macOS, before any change. It prints the exact plan and applies it only after an interactive yes or `--yes`; `--dry-run` stops after the plan. It runs the same deployer as `deploy/deploy.py`, imports an image only after its SHA-256 matches (release `SHA256SUMS` or the local archive digest) and its architecture matches the host, then registers the location with the image fingerprint. It finishes with `doctor` and a disposable create/exec/destroy smoke test; if either fails, it removes the new location from the configuration and leaves host changes for a rerun. It uses existing key-based SSH and never collects passwords or changes SSH, other firewall rules or IP configuration. It requires the deployment files from the npm package, a source checkout, or `RAFT_DEPLOY_ROOT`.
- **CLI coverage**: The single-operator workflow spans lifecycle, execution, files, snapshots, jobs, tunnels, backup, and advisory capacity inspection; see the [command reference](./reference/cli.md).
- **Capability discovery**: Installed `--help` and nested command help describe the current commands, arguments and operational constraints without contacting hosts. `config --location NAME` and `doctor --location NAME` inspect only that configured host; omitting the flag preserves inspection of all hosts. A location filter on `config set/unset` is rejected because defaults belong to the controller.
- **Read latency**: Listing collects policy and inventory through one SSH connection per host. Capacity collects resources and inventory through one connection. Doctor performs its sequential checks through one connection, retaining the worker compatibility lock. These are read-only observations, not locked snapshots; lifecycle validation remains inside its existing transactions.

## Configuration and lifecycle defaults

| Setting | Behavior |
| --- | --- |
| Host identification | Configuration requires named SSH targets using letters, digits, underscores, or hyphens. |
| Qualified handles | Every handle includes location and instance name (`<location>:<name>`). |
| Image pinning | Workspace creation requires the immutable 64-hex image fingerprint, not an updating alias. |
| Lifecycle defaults | Built-in defaults are the first configured location, 1 CPU, 2 GiB RAM, the shared pool, a persistent box and 600-second lifetime. `~/.config/raft/config.json` can override them for `new` only; explicit flags win, and `--persistent` overrides a `disposable` default. Boxes from a snapshot (`new --from`) and forks keep the source's CPU, RAM and disk instead of any default, configured or built-in; each flag overrides only its own value. `--cpu` takes a number from 0.1 with up to two decimals or `shared`, `--memory` whole GiB or at least 256 whole MiB, `--disk` a positive whole GiB or `shared`, and TTL 60 to 2,592,000 seconds (30 days). |
| Box count and size | Raft limits neither how many boxes a host holds nor their size. CPU or RAM limits larger than the whole host (CPU count, or `MemTotal` rounded up to whole GiB) are refused under the host lock before any change, because Incus would clip them silently. A fraction sets `limits.cpu.allowance` as a hard quota; `shared` gives the box every host CPU at a 50% weight. Both are container-only and refused for VMs. Before a shared-pool box is created, copied or resumed, the same transaction refuses when `raft-data` or its backing host disk has less than 5 GiB free, unless `--allow-low-disk` is given. After the lock is released, the controller measures the pool and adds its largest users to the error. Other failures come from Incus. |
| TTL calculation | Running TTL begins after launch completes, using the host clock. Cold image preparation does not consume TTL. |
| Host locking | Creation, lifecycle transitions, and expiry are serialized by host file lock (`/run/lock/raft-incus.lock`). Noninteractive transactions and metadata lookups close controller stdin so commands cannot wait for piped input while holding this lock or consume payload input. Synchronous `raft exec` and interactive SSH forward controller stdin; file transfers use their own streams. Native Incus admin calls bypass CLI policy. |

## Locations, notes and capacity inspection

`raft locations` lists configured locations as JSONL with `location`, `default` and `note` fields without contacting hosts. `raft note LOCATION TEXT` and `raft note LOCATION --clear` edit the optional `note` field in the controller configuration atomically, preserving location order and mode `0600`. Notes are advisory guidance; Raft shows them in `locations`, `capacity` and on stderr from `new`, and never enforces them.

Boxes accept an optional note with a fixed template: `purpose` (required), `owner` and `next`, all nonempty strings. `raft new --purpose TEXT [--owner TEXT] [--next TEXT]` and `raft note BOX ...` store it as JSON in the box's `user.raft.note` Incus key; `raft note BOX --clear` removes it. Each edit replaces the whole note. `raft list` reports it as `note`, or `null`, reports each box's `disk` as `"shared"` or its own disk size, and reports `deleteAt`, the Unix time retention deletes a stopped box, or `""`. `new` always writes the key, so `new --from` never inherits a snapshot's note. Forks and recovered backups keep it unless `fork` or `recover` gets note flags, which replace the whole note. Box notes never change lifecycle behavior.

Unscoped `capacity`, `doctor`, `list` and `config` inspect every configured SSH location even if an earlier location fails. Each SSH probe has a 10-second connection timeout and a 30-second total timeout. Empty and malformed structured replies are location failures. `capacity --json` and `list` emit `{location, error}` JSONL records alongside successful records. Global `--json` wraps these in data events, emits operation error events, and ends with exit code 1 when any location failed. Doctor success is `{location, report}` in global JSON mode and host text otherwise. `config` always emits one report with successful `policy` entries and an optional `errors` map keyed by failed location, returning 1 for partial failure. Plugin policies remain `null`; plugin inspection failures do not hide later locations. Mutation commands retain fail-fast behavior.

`raft list` covers only Raft's own Incus project. `raft list --all-projects --location NAME` lists every instance of that host's Incus daemon, in any project and state, for callers that need to know what else shares the host. It takes no lock and is a snapshot, not a reservation.

- **Named host**: `--all-projects` without `--location` is a usage error. Plugin locations refuse it before the plugin runs, because the plugin protocol cannot say whether a provider's list is complete.
- **All or nothing**: The command prints the whole list, or one `{location, error}` record and exit code 1. An empty list with exit code 0 means Incus has no instances. Incus leaves out instances a limited client may not view without reporting it, so the probe runs with an empty `INCUS_CONF` and `--force-local` (bypassing saved CLI aliases and non-local defaults) and first requires that Incus was reached through its local Unix socket, which is never limited. It uses `incus --force-local list --all-projects`, which fails on versions without the flag; the API would ignore an unknown parameter and answer for one project. A missing project, name, type or state is an error. An instance Incus cannot load is still listed, in state `Error`; it has no handle, because Incus returns it without the configuration that marks a box.
- **Other projects' data**: Each record has only `box`, `location`, `project`, `name`, `type` and `state`. The host drops everything else before replying, because instance configuration can hold secrets. `box` is a handle for Raft's own boxes and `null` for the rest: an instance in another project can share a box's name, and a handle for it would lead commands to that box.
- **Access**: It uses the SSH and sudo access every other command uses and grants nothing new. The MCP `raft_list` tool does not offer it.

## Controller defaults and host policies

- **Controller defaults**: `~/.config/raft/config.json` holds `{"defaults": {...}}` with optional `location`, `ttl`, `cpu`, `memory`, `disk` and `disposable` for `new`. Precedence is explicit flag, then configured default, then built-in default. `cpu`, `memory` and `disk` apply only to boxes from the image: `new --from` keeps the snapshot's location, CPU, RAM and disk unless a flag overrides them, and `--disk shared` is refused there. `ttl` and `disposable` apply to `new --from` as well, because a snapshot carries no lifecycle; `new --disposable` and `--persistent` are mutually exclusive overrides. `fork` takes no defaults and is persistent without `--disposable`. A `disk` default on a host without `raft-disks`, or larger than its unreserved space, fails like `--disk` and names `defaults.disk` as the source. Other commands take no defaults. A value is valid exactly when the same text is valid for the flag. Unknown keys, bad values and malformed JSON fail `new` with the file path and key, before any host access. `raft config set/unset` validate first, write atomically under a controller lock, keep mode `0600`, print the change and can repair the key they edit. The file is separate from `incus.json`, so location names never collide with setting names.
- **Policy storage**: `raft policy LOCATION [--require FIELDS|none] [--delete-stopped-after HOURS|never]` sets either host policy or both; each option changes only its own. Required box note fields, which must include `purpose`, live in the Incus project key `user.raft.require`, and `--require none` empties it. Stopped-box retention lives in `user.raft.delete-stopped-after` as a positive whole number of hours, with the time it was set in `user.raft.delete-stopped-after.since`; `never` empties both. Both values are validated before any host change. Each change runs under the host lock, prints the old and new value, records UTC time, the SSH account (`SUDO_USER`) and the self-reported controller user and hostname in the policy's `.changed` key, and logs to the host journal with tag `raft`. Redeployment leaves these keys unchanged.
- **Note policy enforcement**: `new` (including `--from`), `fork`, `recover` and `raft note BOX` check the note the box will carry. The controller reads the policy first and fails with the missing flags and a complete corrected command before changing anything. The host repeats the check inside the transaction that writes the note, under the host lock, so a concurrent policy change cannot be missed. That transaction also holds the oversize and own-disk reservation checks; all of them run before Incus creates anything. `fork` checks the given note or, without one, the source note read under the lock. `recover` checks a given note before upload; an archived note is checked after import, and a failing import is deleted in the same transaction. `note --clear` and replacement notes that drop a required field are rejected.
- **Retention enforcement**: The host expiry worker deletes a stopped Raft box, with its snapshots, once the hours have passed since the later of its `user.raft.stopped-at` and the policy's `.since` time, so setting, shortening or renewing a policy never deletes a box sooner than its hours after the change. It runs on the 15-second timer and on `raft gc`, under the host lock, and writes each deletion to the host journal with tag `raft`. Running boxes are never touched. A stopped Raft box without `user.raft.stopped-at`, from a guest poweroff, a native stop, a failed start or `raft recover`, gets the worker's current time as its stop time, never an earlier guess, whether or not a policy is set. A malformed retention value makes the worker delete nothing by retention, still enforce deadlines, and exit nonzero; the CLI reports it with the fix. Setting retention requires the current worker protocol; clearing it does not.
- **Policy scope**: Policies are guardrails for agents, not access controls. Anyone with host SSH and sudo can change them or create boxes with native Incus commands, and controllers without note policy support do not check it. A native `incus start` leaves a stale stop time that retention trusts. `raft config` reports every location's policies and last changes.

`raft capacity [--location NAME] [--json]` inspects hosts without modifying state. Text and JSON (`notice`) lead with: "Advisory estimate only. Raft enforces no box count or size budget; create the boxes your task needs." It reports effective CPUs, total and available RAM, saved and active box counts, active resource limits, headroom, free space in the host disk and the shared pool, and for `raft-disks` its data space, reserved and used bytes and metadata use (`boxDiskPool`, `null` when own box disks are not enabled).

- **Reserve calculations**: Estimates leave out 1 CPU on hosts with more than 2 CPUs, no CPU on smaller hosts, and the larger of 2 GiB or 10% host RAM.
- **Example shapes**: `estimates` lists shapes doubling from 1 CPU / 2 GiB at 2 GiB per CPU while they fit an empty host, with `fitEmptyHost` and `fitNow` counts. No count is capped.
- **Live utilization and limit estimates**: `host.loadAverage` contains measured 1/5/15-minute load averages; `host.memoryAvailableBytes` is live available RAM. Load average includes runnable and uninterruptible tasks, not a CPU usage percentage. `host.busyCpus` and `activeBoxUsage` are measured over one second from `/proc/stat` and container cgroups; VM use is `null`. `headroom` and `fitNow` use measured CPU and available RAM above the reserve. `allocated` sums configured limits and `limitHeadroom` is what they leave; shared-CPU boxes add no CPUs there, although they can compete for them. Every non-`Stopped` state (including `Frozen`) counts as active.
- **Writable disk**: `effectiveWritableDiskBytes` is the minimum of shared-pool and backing-host free bytes for the deployed loop-backed shared pool. If either is exhausted, `fitNow` is zero. Positive estimates do not guarantee room for a particular build; no disk footprint is assumed. Warnings name the backing-host constraint below 5 GiB. Check both host and pool before large builds even when the guest reports free space.
- **Pool use**: `poolUsage` runs `btrfs filesystem du` on every volume in `raft-data`, in all Incus projects, without the lifecycle lock. A separate host lock allows one walk at a time; a second caller gets an error, or a warning when the walk was automatic. It runs with `--disk` (600-second budget) or when pool space is below 5 GiB (60 seconds). Volumes not measured in time have `null` sizes. `exclusiveBytes` is a lower bound for a box with snapshots, because blocks they share count as shared.
- **Advisory only**: CPU and RAM estimates never block creation, resume or fork; only the low-disk check does. Disk space below 5 GiB and `raft-disks` thin pool metadata above 80% trigger warnings; a missing `raft-disks` does not.

## Container lifecycle and execution

- **Stop and resume**: For a persistent box, stop terminates guest processes and preserves disk contents; stopped boxes retain disk but do not reserve guest RAM. Resume starts the container anew with an explicit TTL without restoring process memory.
- **Lifetime extension**: `raft extend --ttl` resets a running box's deadline from current host time without restarting; stopped boxes require `raft resume`.
- **Host worker contract**: `doctor`, disposable creation/fork, prune and setting a retention policy require the current worker protocol (2 since 0.6.0, which added retention). `doctor` checks it without running expiry or changing boxes, and reports the failing location. A mismatch fails before executing deletion policy or creating a disposable box; deploy the current checkout explicitly. Installing a new CLI does not update host workers.
- **Disposable lifecycle**: `new --disposable`, or a configured `disposable` default without `--persistent`, opts a box into deletion on stop or TTL expiry, including its snapshots. Clones and recovered boxes default to persistent whatever the default; fork accepts an explicit `--disposable`.
- **Manual cleanup**: `prune --older-than DAYS` previews persistent stopped boxes with a recorded stop timestamp. `--yes` deletes matching boxes under the host lifecycle lock. Running boxes and boxes without a recorded stop time are excluded. Automatic deletion of persistent stopped boxes happens only under a host retention policy.
- **Resizing**: Resume and fork accept optional CPU/RAM overrides, preserving omitted values. Resume validates stopped state under the lock before changing sizing. Neither changes a box's disk.
- **Expiration cleanup**: The host timer checks expirations every 15 seconds, stopping expired persistent containers, deleting expired disposable containers and applying stopped-box retention. Expiry may be delayed by graceful shutdown, long locked transactions, and host outage until startup.
- **Destroy**: Removes the container instance and its snapshots, releasing storage. Destroy confirms absence; SSH failure is not proof of deletion. Disposable boxes created with `new --disposable` are deleted on explicit stop or expiry. Persistent boxes still require explicit destroy, prune or a retention policy for deletion.
- **Execution transport**: Incus exec and file APIs travel over authenticated host SSH without a public Incus listener or injected credentials. Interactive SSH runs a PTY over host SSH and Incus exec.
- **State inspection and tunnels**: `raft list` and `raft info` read native metadata without guest process counters during shutdown; tunnels use the managed NIC.
- **Resource reporting**: `raft usage` reports running cgroup memory, CPU microseconds, CPU affinity, and root filesystem space with `filesystemScope`. A separate `/workspace` mount is reported in `workspaceMount`, tmpfs use in `memoryFilesystems`, and RAM-backed files above 256 MiB in `warnings`. Containers on the shared pool report pool-wide filesystem space. VMs on the shared pool report the space inside the VM guest filesystem. Own disks report guest filesystem space as `own SIZE box disk`. VMs report guest-wide CPU and memory instead of container cgroups. It provides no billing. Filesystem counters retain their guest/pool scope and do not measure free space on the backing host; use `capacity --location NAME` before large writes.
- **Recursive transfers**: `upload/download --recursive` require a running workspace and GNU `tar` plus POSIX shell tools in the guest. They stream a tar archive and publish a new destination directory atomically without overwriting or merging. Relative links contained within the tree, regular files, directories and internal hardlinks are supported; escaping paths/links and special files are rejected. Source entries are pinned with no-follow descriptors before metadata inspection, file reads or directory descent, so pathname replacement cannot redirect access outside the selected tree. Failed transfers leave existing destinations unchanged.
- **Directory transfer completion**: The receiver verifies the sender's exact archive byte count before publication. A truncated stream, including one ending between complete entries, is rejected without publishing a partial tree.
- **File transfer failures**: Controller write errors return an error before replacing a download destination or publishing a backup archive. Single-file downloads close the temporary handle before replacement or removal on every supported platform; failed receipt or publication preserves the existing destination.

## Source sync

`sync BOX SOURCE DESTINATION` incrementally copies source into a running guest.
It requires rsync on the controller and guest. By default, Git selects tracked
and unignored files and excludes `.git`; submodules are rejected. `--all` opts
into the entire source tree, including ignored and hidden files. Git filtering
is not a secret scanner. Missing tracked files are omitted.

Matching files are replaced, but guest-only files are never deleted. Checksums
find changed content even when size and timestamps match. Relative symlinks
that stay within the source tree are copied; rsync skips unsafe links and
special files and reports them. Destination must be an absolute non-root path;
its parent must exist. `--dry-run` reports changes without writing guest files.
Files are replaced individually through rsync temporary files, not as an atomic
tree. An interrupted sync can leave some files updated; rerunning converges.
No host filesystem path is exposed: rsync runs through Incus inside the guest.

## Security and network isolation

- **User namespaces**: Guest root maps to an unprivileged host UID. Container nesting and intercepted syscalls support Docker without mounting the host Docker socket.
- **Network filtering**: Dedicated bridge `rfbr0` allows DNS, DHCP, and outbound internet. Interface-scoped firewall rules block guest access to host services, cloud metadata, and private address ranges.
- **Bridge peer isolation**: A native nftables bridge rule blocks all inter-workspace frames on `rfbr0`. IPv6 and link-local peer traffic are blocked.
- **Private tunnels**: Forwarding listeners bind strictly to controller loopback (`127.0.0.1`). Guest services must listen on `0.0.0.0` or their managed IP, not guest loopback.
- **Agent guide**: `/opt/raft/AGENTS.md` describes the box to agents running inside it. Claude Code loads it through `/etc/claude-code/CLAUDE.md`, Codex through `developer_instructions` in `/etc/codex/config.toml`, which a user's own setting replaces. Agents that use `raft exec` from outside do not load it.
- **Image hygiene**: Development images omit coding agents, personal keys, and host credentials. SSH host keys are generated fresh on first boot. Release inspection rejects root and non-root SSH content, guest host keys, and credential-path links or nonregular entries.

## Storage, snapshots, and cloning

- **Shared pool**: Boxes default to a dedicated 60 GiB Btrfs pool per host with instant snapshots and clones. Btrfs quotas cannot bound a box there, because nested subvolumes (Docker's, for example) escape them. The native compressed image cache resides outside both pools, so host disk space still matters.
- **Own box disks**: `new --disk SIZE` puts the box's root on an LVM thin volume of SIZE in `raft-disks`. A container uses an ext4 filesystem. A VM has a block disk and a separate Incus configuration volume. Writes to the guest root filesystem fail with ENOSPC when the filesystem fills. New own-disk boxes are thin snapshots of the cached image volume, and forks, templates and snapshots of own-disk boxes are thin snapshots of their source. The pool is never overcommitted: under the host lock, before `new`, `new --from`, `fork`, `snapshot` or `recover` adds thin volumes to `raft-disks`, Raft sums the sizes of every thin volume in the pool (from `lvs`) plus the new ones and refuses, before creating anything, if the total exceeds the thin pool's data space. A new volume counts as the larger of its size and its source's; each uncached image fingerprint also counts a new image volume (`volume.size` or 10 GiB for containers); a recovered backup counts its size once per snapshot plus once. `restore` reserves nothing. On a host without `raft-disks`, `new --disk` and recovery of an own-disk backup fail before creating anything and name the deploy command that enables the pool. `fork` and `new --from` keep the source disk; `new --from ... --disk SIZE` copies onto an own disk of SIZE. VM disk reservations use the native image virtual size recorded in the prepared shared pool cache and include the Incus volume for firmware and configuration. A disk too small for its contents fails creation.
- **Stopped-state requirement**: Snapshots, restores and forks require a stopped source for consistent disk contents. Operations run under the host lifecycle lock.
- **Snapshot restore**: `raft restore` rolls back disk blocks via `--diskonly`, retaining container configuration, limits, and MAC address.
- **Snapshot management**: `snapshot-delete <box> <name>` removes one named snapshot under the lock. `new --from LOCATION:BOX/SNAPSHOT` creates a same-host box from that snapshot, with the snapshot's CPU, RAM and disk unless `--cpu`, `--memory` or `--disk` overrides them, and a fresh network identity. The source may run; the named snapshot is immutable. Templates retain filesystem secrets.
- **Workspace forks**: `raft fork` copies filesystem data and secrets to a new container with an independent Incus name, fresh MAC address, and renewed TTL. Source snapshots are not inherited.

## Background jobs and desktop

- **Detached jobs**: Launching requires a running guest and rejects unavailable guests before allocating a record. Commands run as guest systemd units. A transient host supervisor captures the first 1 MiB of combined stdout/stderr in a root-private host store and records completion. `status` returns JSON with state, exitCode, timestamps and droppedBytes; `logs` returns the retained bytes. A confirmed normal exit records its status; signal termination records 128 plus the signal number. Completed results survive workspace stop, deletion and host reboot. Running jobs do not survive guest stop or host reboot; a stopping guest or missing supervisor is reported as interrupted, even if a shutdown handler returns zero. Cancel stops the guest unit's control group and records cancellation even if its host supervisor has already exited. Cancellation waits at most 120 seconds; a timeout preserves the cancellation request and requires inspection or retry. Unknown IDs and mismatched workspace handles are rejected without starting the guest.
- **Job supervision bounds**: Host submission is asynchronous and waits at most 10 seconds. A submission timeout preserves the record for status inspection because the supervisor may already be queued. Post-run guest inspection waits at most 60 seconds; an unconfirmed result is interrupted. Host reconciliation waits at most 10 seconds and reports an error without changing job states if systemd does not respond. Failed pre-submission setup removes its incomplete record.
- **Job retention**: `/var/lib/raft-jobs` holds at most 512 records, with one 1 MiB log per record. Results expire seven days after completion. Commands prune expired records when the store is accessed; an idle host may keep expired files until that next access. Full stores reject new jobs rather than evicting unexpired results. Completed records and captured logs are flushed to disk before publication. Unreadable records remain on the host for inspection and count toward the record limit, but do not block access to other jobs. Logs can contain secrets and stay root-private. No historical guest-journal fallback is provided; jobs created by an older controller must be inspected with that version before upgrading.
- **Desktop service**: On-demand Xvfb and Openbox on display `:99` without a login manager. `raft desktop` starts Voxl by default on guest port 6080; `--backend novnc` starts noVNC on guest port 6081. Both share the same desktop and may run together. The controller tunnel defaults to local port 6080 for either backend and prints the viewer URL (`/` for Voxl, `/vnc.html` for noVNC). No automatic fallback or existing-image migration occurs. Voxl 0.3.2 is built from a checksum-pinned source crate with its locked dependencies. It runs as `developer`, has its file root at `/workspace`, disables audio/microphone and password login, and retains host/origin checks. SSH authenticates private tunnel access; neither backend port is public ingress. Voxl needs H.264 WebCodecs in a secure browser context such as localhost. Closing a tunnel leaves services running; stopping `raft-desktop` stops both streaming backends. Desktop provides full workspace access, not browser confinement.
- **Voxl distribution**: The x264-linked executable is distributed under GPL-2.0; Voxl's own source retains its MIT license. Images include GPL/MIT texts, a notice, and `/opt/raft/voxl-source.tar.gz` with vendored locked Rust sources, matching Debian native-library sources and patches, and build instructions. Native release assets include the extracted source bundle and notices, with checksums. Publication rejects images missing these materials.

## Backup and recovery

- **Export safeguards**: `raft backup` exports stopped containers and snapshots to a local archive. Destination path must not exist, requires mode `0600`, and uses atomic hard-link publication.
- **Host locking**: Export holds the host lifecycle lock, temporarily delaying expiry checks on the source host.
- **Recovery**: `raft recover` imports archives into a stopped container with a fresh name, new MAC address, and cleared TTL. It reads the archive's recorded pool from `backup/index.yaml`: own-disk backups return to `raft-disks` with their size after the reservation check, failing on a host without the pool, and other archives land in `raft-data`. The host note policy applies after the reservation check. Recovery never overwrites existing boxes.
- **Archive security**: Archives contain full container filesystems, including credentials. Native archive configuration is not sanitized; backups do not imply scheduled off-host uploads. Store archives privately and import only trusted exports.

## Disposable foreground CI

This section specifies the disposable CI behavior introduced in 0.7.0.

`run` creates a uniquely marked disposable box and establishes its fixed host
expiry before startup. It streams one foreground command without retrying it,
optionally transfers a Git-filtered or explicitly complete source tree, collects
result directories even after payload failure, then checks ownership and deletes
under the lifecycle lock. The controller handles timeout and cancellation with
bounded collection/cleanup attempts and reports unconfirmed cleanup as failure.
Unacknowledged creation is cancelled under the same lock with a private host
record; a queued creation checks it before allocation. These root-only records
remain in `/run/raft-ci-cancelled` until reboot so late SSH requests cannot outlive
their cancellation. Ordinary acknowledged runs leave no record.
Host expiry is a backstop dependent on the worker and lock, not a strict deletion
guarantee after transport failure. Existing nonzero payload status is preserved.
This is not a registered runner, a scoped CI identity or VM-grade isolation.
See [Disposable CI jobs](./guides/ci-jobs.mdx) for the full contract.

## Structured output and completion

`raft --json COMMAND ...` writes only JSON Lines events to stdout. Native
structured reports use `{"type":"data","value":...}`. Other output uses
`stdout` or `stderr` events with `encoding: "base64"` and a `data` field so
arbitrary bytes survive unchanged. Stream chunk boundaries are not lines.
Expected failures add an `error` event with `code` (`usage` or `operation`) and
`message`. The final `exit` event contains `code`, matching the process status,
including payload failures. Local subprocess signal termination becomes
`128 + signal` in both the exit event and process status. Usage errors return 2;
top-level operation errors return 1. `run` also emits operation errors for setup,
artifact collection and cleanup failures, while retaining its existing payload,
timeout and cleanup exit-status precedence.
Help and version also end with an exit event. Release notices are disabled in
JSON mode. `--json` belongs before the command; arguments after a payload's
`--` belong to that payload. Exec also accepts a literal command without the separator, including shell flags such as `bash -lc` when a PowerShell/npm launcher consumes `--`. Raft options such as `--detach` must precede the payload. Existing command-local JSON flags keep their
existing output when global JSON mode is absent.

Interactive SSH and foreground tunnels/desktop reject JSON mode before any
side effect because these commands require terminal or session ownership.
Other commands retain their existing behavior. JSON events are flushed as
output arrives; memory use does not grow with payload output.

`raft completions bash|zsh|fish` prints a shell integration script without
reading host configuration. It asks the installed parser for command, option
and fixed-choice candidates when completing, so added commands and options
need no second maintained catalog. It does not contact hosts or suggest
workspace IDs or secret values.

MCP job tools keep the top-level `exitCode` as the CLI/tool status. Both `raft_job_status` and `raft_job_logs` include a `job` object with the guest state and its own nullable `exitCode`; tool success does not mean job completion. Logs also return `logs`, including `""` when no output has been retained. CLI job commands are `exec --detach BOX -- COMMAND`, `status BOX JOB`, `logs BOX JOB` and `cancel BOX JOB`. JSON stdout/stderr capture drains each descriptor independently so job output cannot disappear because pipe selection is unsupported.
