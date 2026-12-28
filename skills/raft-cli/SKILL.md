---
name: raft-cli
description: Create and operate private Linux workspaces with Raft. Discover the installed CLI, host policies and guest tools before choosing commands for builds, tests, files, jobs or desktop access. Hosted Boat uses its separate skill.
---

# Raft

## Discover before choosing a workflow

1. Run `raft --version` and `raft --help`. Use installed capabilities, not
   assumptions from Boat, newer releases or this skill. Never update the CLI
   merely to make an example work.
2. Read command and nested help through the operation, including arguments,
   defaults, output and constraints. Revisit help when the version or task changes.
3. For material gaps, inspect the installed source or matching version's
   `docs/reference/cli.md` and `docs/contract.md` (published at
   https://github.com/Microck/raft). Web docs may describe unreleased code.
   Report unsupported capabilities; never invent flags or bypass Raft with Incus.

## Select a host and establish ownership

1. Read `raft locations` for configured hosts and operator notes. Follow those
   notes when choosing a location; do not change them to fit the task.
2. Read help for `config`, `capacity`, `doctor` and `list`. Inspect the chosen
   host's defaults, required note fields, retention, health, capacity and boxes.
   Inspect healthy results even if another location fails; current versions
   return per-location errors and status 1 for partial success. Use location
   filtering for a chosen host; never rewrite inventory to hide an offline host.
   `list` shows only Raft's boxes. If the task needs the host to itself, also run
   `list --all-projects --location HOST` where help offers it. Treat an error as
   unknown, not as an empty host.
3. Read existing box notes before using a box. A handle or familiar name does
   not establish ownership. Operate only on task-owned boxes unless authorized
   otherwise, and keep the exact location-qualified handle returned by creation.
4. Give each new box a purpose, owner and next action using the flags discovered
   in help. Update its note when the plan changes. Obey host policy errors;
   never weaken policy or defaults to get past them.
5. Size the box for the workload using the host's actual capacity and storage
   capabilities. Headroom and fit come from live use, so running boxes can
   still grow into them. The limit-based headroom is only the budget left after
   the configured box limits and the reserve. It counts neither shared-CPU boxes
   nor other work on the host, so real room can be smaller. Before
   large writes, check effective writable disk and backing-host free space in
   capacity; guest usage alone cannot reveal an exhausted backing filesystem.
   If creation is refused for low disk, use another location or report the boxes
   the error names; do not override the check or delete boxes you do not own.

## Choose lifecycle and verify work

- For bounded one-shot work, check whether the installed CLI provides a command
  that owns creation, execution, collection and cleanup. Read its timeout and
  failure semantics before choosing it. Otherwise manage that lifecycle explicitly.
- For reusable work, select persistence explicitly and inspect retention.
  Stopping ends processes; it does not preserve memory. A disposable box can
  disappear on stop, and a persistent box can expire under stopped-box retention.
  Snapshots inside a box do not protect it against deletion of that box.
- Probe the needed guest service after creation; a returned handle does not
  prove readiness. Inspect tool versions inside the guest and its `/opt/raft/`
  inventory instead of assuming an image has every compiler, agent or login.
- Exec takes literal arguments; use a shell for shell syntax. Put Raft options
  before the payload. Windows launchers may consume `--`; shell flags still
  belong to the payload. For background work use `exec --detach`, then `status`,
  `logs` or `cancel` with the returned job ID. MCP tool exitCode confirms the
  call; inspect job.state and job.exitCode for guest completion, and logs for
  output. Keep payload status and collect artifacts before cleanup, including
  failures. After transport uncertainty, inspect before rerunning the payload.
- For temporary work, confirm destruction even after a failed command. For
  reusable work, stop when finished and report the handle and retention deadline.
  An SSH error or an eventual TTL is not proof of immediate cleanup.

## Preserve the boundaries

Incus boxes share the host kernel. For plugin locations, read `raft plugin info`
and that plugin's guarantees; Incus lifecycle and isolation rules do not apply.

Host onboarding, deployment, upgrades and global cleanup affect more than a
single workspace. Perform them only within explicit authorization; inspect a
supported dry-run or preview first. Do not change daily-driver hosts or install
updates as a side effect of an ordinary workspace task.

Snapshots, forks, transfers and backups can carry credentials. Copy only the
required files and never inject host credentials without authorization. Git
filtering is not a secret scanner. Import only trusted backups and store them
privately. Restore only an explicitly requested rollback.

For a tunnel or desktop, follow current help for listener addresses and service
binding. Report the address actually printed. A private tunnel is not public
hosting, and closing it does not necessarily stop the guest service.
