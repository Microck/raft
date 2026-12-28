#!/usr/bin/env python3
"""Self-hosted persistent Linux workspaces powered by Incus."""

import argparse

try:
    import fcntl
except ImportError:
    fcntl = None  # Windows uses msvcrt.locking below.
import getpass
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import tarfile
import threading
import time
import urllib.error
import urllib.request
import uuid

import raft_files
import raft_run
import raft_jobs
import raft_mcp
import raft_output
import raft_plugins

__version__ = "0.14.0"

CONFIG = Path.home() / ".config/raft/incus.json"
# Controller defaults for new live apart from the location inventory, so location
# names can never collide with setting names.
DEFAULTS_CONFIG = Path.home() / ".config/raft/config.json"
PROJECT = "raft"
LOCATION_NAME = r"[a-zA-Z0-9][a-zA-Z0-9_-]*"
MIB = 1024**2
GIB = 1024**3
# Below this much free space, capacity warns and creation in the shared pool stops.
LOW_DISK = 5 * GIB
# Boxes use the shared Btrfs pool unless `new --disk` gives them their own disk:
# a fixed-size thin logical volume in this LVM pool. Deployment always creates the
# shared pool; the own-disk pool exists only on hosts deployed with --disk-pool.
SHARED_POOL = "raft-data"
BOX_DISK_POOL = "raft-disks"
# Size of a box created from the image without --cpu, --memory or a config.json
# default. Boxes created from a snapshot keep the snapshot's CPU, RAM and disk
# unless a flag overrides it; config.json defaults never do.
DEFAULT_CPU = 1
DEFAULT_MEMORY = "2GiB"
# Scheduling weight of --cpu shared: half the default, so sized boxes get twice the
# CPU time of a shared one when both compete.
SHARED_ALLOWANCE = "50%"
# Box notes follow one template so any agent can tell why a box exists, who uses
# it and what happens to it next. Each value is free text; purpose is required.
BOX_NOTE_FIELDS = ["purpose", "owner", "next"]

VM = "virtual-machine"
KVM_CHECK = """test -c /dev/kvm && test -w /dev/kvm || { echo 'VM workspaces require usable KVM on the Incus host' >&2; exit 1; }
"""

# Runs in the guest. Arguments: instance type, root path and workspace path. A box
# can mount something else over /workspace, so pool space is always read from the
# root filesystem and a separate workspace mount is reported on its own.
USAGE = """import json, os, shutil, sys
from pathlib import Path
kind, root, workspace = sys.argv[1:]
group = Path('/sys/fs/cgroup')
disk = shutil.disk_usage(root)
mounts = []
for line in Path('/proc/self/mountinfo').read_text().splitlines():
    fields, _, source = line.partition(' - ')
    device, _, path = fields.split()[2:5]
    filesystem, _, options = source.split(' ', 2)
    for code, character in [('040', ' '), ('011', chr(9)), ('012', chr(10)), ('134', chr(92))]:
        path = path.replace(chr(92) + code, character)
    mounts.append((path, filesystem, options.split(','), os.makedev(*map(int, device.split(':')))))

def mounted(path):
    # A later mount can hide an earlier one, at the same path or above it. The
    # device tells which is visible; Btrfs subvolumes report another device, so
    # those fall back to the last of the longest matching paths.
    path = os.path.realpath(path)
    matching = [mount for mount in mounts if os.path.commonpath([mount[0], path]) == mount[0]]
    try:
        device = os.stat(path).st_dev
    except OSError:
        device = None
    visible = [mount for mount in matching if mount[3] == device]
    return max(reversed(visible or matching), key=lambda mount: len(mount[0]))

def in_memory(mount):
    # An overlay stores its writes wherever its upper directory lives.
    _, filesystem, options, _ = mount
    if filesystem != 'overlay':
        return filesystem in ('tmpfs', 'ramfs')
    upper = next((option[9:] for option in options if option.startswith('upperdir=')), None)
    return upper is not None and mounted(upper)[1] in ('tmpfs', 'ramfs')

def used_bytes(path, filesystem):
    if filesystem != 'ramfs':
        return shutil.disk_usage(path).used
    # ramfs keeps no counters, so add up its files.
    device, total = os.stat(path).st_dev, 0
    for directory, _, names in os.walk(path):
        for name in names:
            try:
                status = os.lstat(os.path.join(directory, name))
            except OSError:
                continue
            total += status.st_size if status.st_dev == device else 0
    return total

separate = None
if os.stat(workspace).st_dev != os.stat(root).st_dev:
    mount = mounted(workspace)
    separate = {
        'filesystem': mount[1],
        'usedBytes': used_bytes(workspace, mount[1]),
        'availableBytes': shutil.disk_usage(workspace).free,
        'inMemory': in_memory(mount),
    }
# Bind mounts repeat one filesystem under several paths; count each device once,
# and skip mounts hidden by a later one.
memory_files = {}
for path, filesystem, _, device in mounts:
    if filesystem in ('tmpfs', 'ramfs') and device not in memory_files:
        try:
            if os.stat(path).st_dev != device:
                continue
            used = used_bytes(path, filesystem)
        except OSError:
            continue
        if used:
            memory_files[device] = {'path': path, 'usedBytes': used}
if kind == 'virtual-machine':
    memory = dict(line.split()[:2] for line in Path('/proc/meminfo').read_text().splitlines())
    limit = int(memory['MemTotal:']) * 1024
    used = limit - int(memory['MemAvailable:']) * 1024
    user, nice, system, _, _, irq, softirq, *_ = map(
        int, Path('/proc/stat').read_text().splitlines()[0].split()[1:]
    )
    hz = os.sysconf('SC_CLK_TCK')
    cpu = {
        'user_usec': str((user + nice) * 1000000 // hz),
        'system_usec': str((system + irq + softirq) * 1000000 // hz),
        'usage_usec': str((user + nice + system + irq + softirq) * 1000000 // hz),
    }
else:
    used = int((group / 'memory.current').read_text())
    limit = (group / 'memory.max').read_text().strip()
    cpu = dict(line.split() for line in (group / 'cpu.stat').read_text().splitlines())
print(json.dumps({
    'memoryBytes': used,
    'memoryLimit': str(limit),
    'cpuTime': cpu,
    'effectiveCpus': (group / 'cpuset.cpus.effective').read_text().strip(),
    'filesystemUsedBytes': disk.used,
    'filesystemAvailableBytes': disk.free,
    'workspaceMount': separate,
    'memoryFilesystems': sorted(memory_files.values(), key=lambda item: -item['usedBytes']),
}))
"""
# Files in RAM-backed filesystems vanish when a box stops. Every box keeps a few
# MiB under /run, so usage warns only once the amount looks like someone's work.
MEMORY_FILES_WARNING = 256 * 1024**2


def configuration():
    inventory = json.loads(CONFIG.read_text())
    if not isinstance(inventory, dict) or not inventory:
        raise ValueError("Configure at least one location in ~/.config/raft/incus.json")
    for location, entry in inventory.items():
        if not re.fullmatch(LOCATION_NAME, location):
            raise ValueError("Location names must use letters, digits, underscores or hyphens")
        if not isinstance(entry, dict):
            raise ValueError("Each configured location must be a JSON object")
        if "plugin" in entry:
            raft_plugins.validate(entry)
        elif not isinstance(entry.get("ssh"), str) or not entry["ssh"]:
            raise ValueError(
                "Each configured location needs a nonempty ssh target or plugin command"
            )
        if not isinstance(entry.get("note", ""), str):
            raise ValueError("Location notes must be strings")
    return inventory


def settings(location):
    inventory = configuration()
    if location not in inventory:
        raise ValueError(f"Unknown location: {location}")
    return inventory[location]


def edit_json(path, load, change):
    """Apply change(document) to a controller JSON file and save it.

    load() reads and validates the current file. An empty document removes the file.
    """
    # main() sets umask 077, so a new configuration directory is private.
    path.parent.mkdir(parents=True, exist_ok=True)
    # Hold a controller lock across read, edit and replace so concurrent edits
    # cannot drop each other. Readers need no lock because replacement is atomic.
    with (path.parent / f".{path.name}.lock").open("w") as lock:
        if fcntl is not None:
            fcntl.flock(lock, fcntl.LOCK_EX)
        elif os.name == "nt":
            import msvcrt

            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        # Onboarding can start on a controller that has no configuration yet.
        document = load() if path.exists() else {}
        change(document)
        if not document:
            # Removing the last entry restores the unconfigured state.
            path.unlink(missing_ok=True)
            return
        # Key order is preserved because the first location is the default for new.
        # Replace atomically so an interrupted write cannot truncate the file;
        # NamedTemporaryFile creates the staged file with mode 0600.
        staged = tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=".raft-", delete=False)
        try:
            with staged:
                json.dump(document, staged, indent=2)
                staged.write("\n")
            os.replace(staged.name, path)
        finally:
            # A no-op after a successful replace; removes the file after a failure.
            Path(staged.name).unlink(missing_ok=True)


def edit_configuration(change):
    """Apply change(inventory) to the location inventory and save it."""
    edit_json(CONFIG, configuration, change)


def set_note(location, text):
    """Record operator guidance for a location. Raft shows notes but never enforces them."""
    if text is not None and not text.strip():
        raise ValueError("Use --clear to remove a note")

    def change(inventory):
        if location not in inventory:
            raise ValueError(f"Unknown location: {location}")
        if text is None:
            inventory[location].pop("note", None)
        else:
            inventory[location]["note"] = text.strip()

    edit_configuration(change)


def box_note(args):
    """Build a box note from --purpose, --owner and --next; None when none is given."""
    note = {}
    for field in BOX_NOTE_FIELDS:
        value = getattr(args, field, None)
        if value is not None:
            if not value.strip():
                raise ValueError(f"--{field} cannot be empty")
            note[field] = value.strip()
    if note and "purpose" not in note:
        raise ValueError("Box notes need --purpose")
    return note or None


def read_box_note(box):
    """Return a box's note as a dict, or None. Raft writes it as JSON in user.raft.note."""
    stored = box["config"].get("user.raft.note")
    return json.loads(stored) if stored else None


def cpu_count(value):
    """Parse --cpu: whole CPUs, a fraction such as 0.5, or shared.

    Whole counts stay int, so plugins keep receiving the values they always did.
    """
    if value == "shared":
        return value
    if not re.fullmatch(r"[0-9]+(\.[0-9]{1,2})?", value) or float(value) < 0.1:
        raise argparse.ArgumentTypeError(
            "CPU count must be a number from 0.1 with at most two decimals, e.g. 2 or 0.5, or shared"
        )
    count = float(value)
    return int(count) if count.is_integer() else count


def gib_size(value):
    """Parse --disk and --disk-pool. Whole GiB like 16GiB is the one accepted form."""
    if not re.fullmatch(r"[1-9][0-9]*GiB", value):
        raise argparse.ArgumentTypeError("Use a whole number of GiB, e.g. 16GiB")
    return value


def memory_size(value):
    """Parse --memory: whole GiB, or whole MiB from 256MiB for small boxes."""
    match = re.fullmatch(r"([1-9][0-9]*)(MiB|GiB)", value)
    if match is None or (match[2] == "MiB" and int(match[1]) < 256):
        raise argparse.ArgumentTypeError(
            "Use whole GiB or at least 256 whole MiB, e.g. 16GiB or 512MiB"
        )
    return value


def disk_size(value):
    """Parse new --disk: an own-disk size like 20GiB, or shared for the shared pool."""
    return value if value == "shared" else gib_size(value)


def gib(size):
    return int(size.removesuffix("GiB"))


def box_disk(box):
    """Return a box's own disk size, e.g. 20GiB, or "shared" for the shared pool."""
    root = box["expanded_devices"].get("root", {})
    return root.get("size", "") if root.get("pool") == BOX_DISK_POOL else "shared"


# Box note policy. A host can require note fields for every box it holds; the
# policy lives on the host, in the Incus project key user.raft.require (for
# example "purpose,owner"), so every controller reads the same rule. Each
# command that creates a box or changes its note checks the policy twice: once
# from the controller for an actionable message before any work, and again in
# the host transaction that writes the note, under the host lock. This is a
# guardrail for agents: SSH and sudo on the host bypass it, and controllers
# older than this check never run it.
POLICY_KEY = "user.raft.require"
# Stopped-box retention, the second host policy: the host expiry worker deletes
# raft boxes that have been stopped for this many hours. Its .since key holds
# when the policy was last set, in epoch seconds: the retention clock starts at
# the later of a box's stop and that time, so setting or shortening a policy
# never deletes a box sooner than the given hours after the change. Mirrors
# RETENTION_KEY in deploy/raft-expire.py, which enforces it.
RETENTION_KEY = "user.raft.delete-stopped-after"
RETENTION_SINCE_KEY = RETENTION_KEY + ".since"

# Host half of the check, run with the required fields and the note the box
# will carry. Kept short; the controller builds the detailed message.
CHECK_NOTE_CODE = """import json, sys
required = [field for field in sys.argv[1].split(",") if field]
note = json.loads(sys.argv[2]) if sys.argv[2] else {}
missing = [field for field in required if not note.get(field)]
if missing:
    raise SystemExit(
        "This host requires box note fields " + ", ".join(required)
        + " (Incus project key user.raft.require); missing " + ", ".join(missing)
        + ". Nothing was changed. Give the note with "
        + " ".join("--" + field for field in required) + " and retry"
    )
"""
# Read the policy with errexit active: inside a command substitution used as an
# argument, a failed read would pass an empty policy and let every note through.
READ_NOTE_POLICY = f"require=$(incus project get raft {POLICY_KEY})\n"
# Callers set $note to the exact value they write to user.raft.note.
CHECK_NOTE = "python3 -c " + shlex.quote(CHECK_NOTE_CODE) + ' "$require" "$note"'


def host_policy(location):
    """Return a location's host policies and their last recorded changes, as raft config shows them."""
    # `incus query` rejects the --project flag that remote() always passes.
    projects = json.loads(
        host_read(
            location,
            "import subprocess\nprint(subprocess.check_output(['incus', 'project', 'list', '--format', 'json'], text=True))",
        )
    )
    if not isinstance(projects, list) or any(not isinstance(item, dict) for item in projects):
        raise ValueError(f"{location}: malformed project list reply")
    project = next((item for item in projects if item.get("name") == PROJECT), None)
    if project is None:
        raise ValueError(f"{location}: Raft project is missing")
    if not isinstance(project.get("config"), dict):
        raise ValueError(f"{location}: malformed project config reply")
    return parse_host_policy(location, project["config"])


def parse_host_policy(location, config):
    """Validate native policy values before displaying or enforcing them."""
    stored = config.get(POLICY_KEY, "")
    required = [field for field in stored.split(",") if field]
    unknown = [field for field in required if field not in BOX_NOTE_FIELDS]
    if unknown:
        raise ValueError(
            f"{location}: host policy {POLICY_KEY}={stored!r} names unknown note fields; "
            f"fix it with raft policy {location} --require FIELDS or --require none"
        )
    hours = config.get(RETENTION_KEY, "")
    since = config.get(RETENTION_SINCE_KEY, "")
    # Raft writes both as whole numbers; anything else came from a native Incus edit.
    if hours and not (re.fullmatch(r"[1-9][0-9]*", hours) and re.fullmatch(r"[0-9]+", since)):
        raise ValueError(
            f"{location}: host policy {RETENTION_KEY}={hours!r} ({RETENTION_SINCE_KEY}={since!r}) "
            f"is not a whole number of hours; fix it with raft policy {location} "
            "--delete-stopped-after HOURS or --delete-stopped-after never"
        )
    return {
        "require": required,
        "requireChanged": config.get(POLICY_KEY + ".changed", ""),
        "deleteStoppedAfterHours": int(hours) if hours else None,
        "deleteStoppedAfterSince": int(since) if hours else None,
        "deleteStoppedAfterChanged": config.get(RETENTION_KEY + ".changed", ""),
    }


def delete_at(box, policy):
    """When the host worker deletes a stopped box under the retention policy, or None.

    Must match the deletion rule in deploy/raft-expire.py. A stopped box without
    a recorded stop time has no deadline until the worker records one.
    """
    hours = policy["deleteStoppedAfterHours"]
    stopped = box["config"].get("user.raft.stopped-at")
    if box["status"] != "Stopped" or hours is None or not stopped:
        return None
    return max(int(stopped), policy["deleteStoppedAfterSince"]) + hours * 3600


def note_problem(location, required, note, command, hint=""):
    """Describe how note falls short of the required fields, or return None."""
    missing = [field for field in required if not (note or {}).get(field)]
    if not missing:
        return None
    flags = " and ".join("--" + field for field in missing)
    usage = " ".join(
        f'--{field} "..."' if field in required else f'[--{field} "..."]'
        for field in BOX_NOTE_FIELDS
    )
    return (
        f"location {location} requires {flags} (host policy).{hint} "
        f"Add {'it' if len(missing) == 1 else 'them'}: raft {command} {usage}"
    )


def require_note(location, note, command, hint=""):
    """Fail before any host change when note lacks a field the location requires."""
    problem = note_problem(location, host_policy(location)["require"], note, command, hint)
    if problem:
        raise ValueError(problem)


def note_fields(text):
    """Parse --require FIELDS into BOX_NOTE_FIELDS order; none means no required fields."""
    if text == "none":
        return []
    fields = [field.strip() for field in text.split(",") if field.strip()]
    unknown = [field for field in fields if field not in BOX_NOTE_FIELDS]
    if unknown or not fields:
        raise ValueError(
            "Give note fields from " + ", ".join(BOX_NOTE_FIELDS) + ", e.g. --require purpose,owner"
        )
    if "purpose" not in fields:
        # Every box note has a purpose, so a policy without it would be misleading.
        raise ValueError("Box notes always need purpose; include it, e.g. --require purpose,owner")
    return [field for field in BOX_NOTE_FIELDS if field in fields]


def retention_hours(text):
    """Parse --delete-stopped-after HOURS: a positive whole number, or never for no retention."""
    if text == "never":
        return None
    if not re.fullmatch(r"[1-9][0-9]*", text):
        raise ValueError(
            "Give a positive whole number of hours, e.g. --delete-stopped-after 48, or never"
        )
    return int(text)


def set_policy(location, key, value, journal, check=""):
    """Set one host policy key to value, empty to clear it, and record the change.

    Returns the previous value. journal names the policy in the host journal entry;
    check is shell that must pass first, under the same lock.
    """
    # Who and when is recorded on the host beside the policy and in its journal.
    # The controller identity is self-reported; SUDO_USER is the SSH account.
    # Retention also records when it was set, for the worker's clock (see RETENTION_KEY).
    since = f' {RETENTION_SINCE_KEY}="$([ -z "$1" ] || date +%s)"' if key == RETENTION_KEY else ""
    return transaction(
        location,
        check + f"before=$(incus project get raft {key})\n"
        'changed="$(date -u +%Y-%m-%dT%H:%M:%SZ) by ${SUDO_USER:-root} from $2"\n'
        f'incus project set raft {key}="$1" {key}.changed="$changed"{since}\n'
        f"logger -t raft \"{journal}: '$before' -> '$1' ($changed)\"\n"
        "printf '%s\\n' \"$before\"",
        value,
        f"{getpass.getuser()}@{socket.gethostname()}",
    ).strip()


def change_policy(args):
    """Apply raft policy: each given option sets or clears its own policy independently."""
    if args.require is None and args.delete_stopped_after is None:
        raise ValueError("Give --require FIELDS|none, --delete-stopped-after HOURS|never, or both")
    settings(args.location)
    # Parse every option before the first host change. Retention goes first: its
    # worker check is the one step that can still refuse.
    fields = None if args.require is None else note_fields(args.require)
    hours = (
        None if args.delete_stopped_after is None else retention_hours(args.delete_stopped_after)
    )
    if args.delete_stopped_after is not None:
        value = "" if hours is None else str(hours)
        before = set_policy(
            args.location,
            RETENTION_KEY,
            value,
            "Stopped-box retention: hours",
            # Only a current worker enforces retention; clearing is safe on any worker.
            check=CHECK_WORKER if hours else "",
        )

        def shown(stored):
            return "never" if not stored else stored + (" hour" if stored == "1" else " hours")

        print(f"{args.location}: delete stopped boxes after {shown(before)} -> {shown(value)}")
    if fields is not None:
        value = ",".join(fields)
        before = set_policy(args.location, POLICY_KEY, value, "Box note policy: required fields")
        print(f"{args.location}: required note fields {before or 'none'} -> {value or 'none'}")


def receive(command, destination, *, stdin=None):
    """Write streamed bytes in Python: SSH can exit zero after a local write error."""
    with tempfile.TemporaryFile() as errors:
        with subprocess.Popen(
            command, stdin=stdin, stdout=subprocess.PIPE, stderr=errors
        ) as process:
            try:
                shutil.copyfileobj(process.stdout, destination)
                returncode = process.wait()
            except BaseException:
                process.kill()
                process.wait()
                raise
        errors.seek(0)
        return subprocess.CompletedProcess(command, returncode, None, errors.read())


# stdin defaults to /dev/null: an inherited stdin lets the first SSH lookup drain input
# piped to `raft exec`. Only calls that run the user's command pass stdin=None (inherit).
def remote(
    location, argv, *, capture=True, stdin=subprocess.DEVNULL, stdout=None, tty=False, locked=False
):
    entry = settings(location)
    if "plugin" in entry:
        raise ValueError(f"{location} is a plugin location; this operation requires Incus")
    command = ["sudo", "-n"]
    if locked:
        command += ["flock", "/run/lock/raft-incus.lock"]
    command += ["incus", "--project", PROJECT, *argv]
    connection = [
        "ssh",
        *(["-tt"] if tty else ["-T"]),
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        entry["ssh"],
        shlex.join(command),
    ]
    if stdout is not None:
        return receive(connection, stdout, stdin=stdin)
    return subprocess.run(
        connection,
        stdin=stdin,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        check=False,
    )


def incus(location, *argv, locked=False):
    response = remote(location, argv, locked=locked)
    if response.returncode:
        raise RuntimeError(response.stderr.decode(errors="replace").strip())
    return response.stdout.decode()


# Read-only probe. It runs through the login shell of any SSH target, including
# macOS, so each fact degrades to an empty value instead of failing the script.
# Sizes are printed in KiB because mawk formats large products in exponent form.
HOST_FACTS = """echo "kernel=$(uname -s)"
if [ -r /etc/os-release ]; then . /etc/os-release; echo "os=${ID:-}"; echo "version=${VERSION_ID:-}"; fi
echo "arch=$(dpkg --print-architecture 2>/dev/null)"
echo "cpus=$(getconf _NPROCESSORS_ONLN 2>/dev/null)"
echo "memory=$(awk '/^MemTotal:/ {print $2}' /proc/meminfo 2>/dev/null)"
directory=/var/lib/incus; [ -d "$directory" ] || directory=/var/lib
echo "disk=$(df -Pk "$directory" 2>/dev/null | awk 'NR == 2 {print $4}')"
if sudo -n true 2>/dev/null; then echo sudo=yes; else echo sudo=no; fi
if command -v python3 >/dev/null 2>&1; then echo python3=yes; else echo python3=no; fi
if sudo -n incus project list --format csv -c n 2>/dev/null | grep -qx raft; then echo deployed=yes; else echo deployed=no; fi
"""


def host_problems(facts, disk_pool=None):
    """Return reasons a probed SSH target cannot become a Raft host; empty means supported."""
    kernel = facts.get("kernel") or "an unknown system"
    if kernel != "Linux":
        return [
            f"The target runs {kernel}, not Linux. Raft hosts need Ubuntu 22.04 or 24.04 on "
            "ARM64 or AMD64. On macOS, run an Ubuntu VM and onboard the VM's SSH target"
        ]
    problems = []
    release = f"{facts.get('os', '')} {facts.get('version', '')}".strip() or "unknown"
    if facts.get("os") != "ubuntu" or facts.get("version") not in {"22.04", "24.04"}:
        problems.append(f"Raft hosts need Ubuntu 22.04 or 24.04; found {release}")
    if facts.get("arch") not in {"arm64", "amd64"}:
        problems.append(f"Raft hosts need ARM64 or AMD64; found {facts.get('arch') or 'unknown'}")
    if facts.get("sudo") != "yes":
        problems.append("Configure passwordless sudo for the SSH user; `sudo -n true` must succeed")
    if facts.get("python3") != "yes":
        problems.append("Install python3 on the host")
    cpus = int(facts.get("cpus") or 0)
    if cpus < 2:
        problems.append(f"Raft hosts need at least 2 CPUs; found {cpus}")
    # MemTotal excludes firmware and kernel reservations: 8 GiB machines report
    # about 7.7 GiB. The threshold accepts them and rejects 6 GiB machines.
    memory = int(facts.get("memory") or 0) * 1024
    if memory < 7.5 * GIB:
        problems.append(f"Raft hosts need at least 8 GiB RAM; found {memory / GIB:.1f} GiB")
    # Only a fresh deployment creates the 60 GiB shared pool, and the own-disk
    # pool when --disk-pool asks for it; deploy.py enforces the same minimum.
    disk = int(facts.get("disk") or 0) * 1024
    needed = 80 + (gib(disk_pool) if disk_pool else 0)
    if facts.get("deployed") != "yes" and disk < needed * GIB:
        problems.append(
            f"Fresh hosts need at least {needed} GiB free disk"
            + (f" (80 GiB plus the {disk_pool} own-disk pool)" if disk_pool else "")
            + f"; found {disk / GIB:.1f} GiB"
            + (". A smaller --disk-pool needs less" if disk_pool else "")
        )
    return problems


def deploy_module(filename):
    """Load a host deployment script shipped beside the CLI."""
    path = Path(__file__).resolve().parent / "deploy" / filename
    if not path.exists():
        raise ValueError(
            "Host onboarding needs the deployment files in the npm package or a source "
            "checkout; the Python wheel contains only the CLI"
        )
    spec = importlib.util.spec_from_file_location("raft_" + path.stem.replace("-", "_"), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def smoke_test(location):
    """Create a disposable box, wait until it runs a command, then delete it."""
    handle = new(
        argparse.Namespace(
            location=location,
            ttl=600,
            cpu=1,
            memory="2GiB",
            # Explicit, so a configured disk default never moves the smoke box off the shared pool.
            disk="shared",
            disposable=True,
            template=None,
            # A full note satisfies any note policy left on a reused deployment.
            purpose="raft host add smoke test",
            owner="raft host add",
            next="Deleted by the smoke test",
        )
    )
    print("Smoke test box: " + handle, flush=True)
    name = handle.partition(":")[2]
    try:
        # new returns once Incus starts the box, before every guest service is ready.
        for _ in range(30):
            if execute(location, name, ["true"], capture=True).returncode == 0:
                break
            time.sleep(2)
        else:
            raise RuntimeError("Smoke test box did not become command-ready: " + handle)
    finally:
        incus(location, "delete", name, "--force", locked=True)
    print("Smoke test create/exec/destroy passed", flush=True)


def host_add(args):
    """Check, provision and register a new host location, then prove it works."""
    if not re.fullmatch(LOCATION_NAME, args.location):
        raise ValueError("Location names must use letters, digits, underscores or hyphens")
    if CONFIG.exists() and args.location in configuration():
        raise ValueError(f"{args.location} is already configured; check it with raft doctor")
    archive = Path(args.image_archive).resolve() if args.image_archive else None
    if archive is not None and not archive.is_file():
        raise ValueError(f"Image archive not found: {archive}")
    deployer = deploy_module("deploy.py")
    probe = subprocess.run(
        [
            "ssh",
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            args.ssh,
            shlex.join(["sh", "-c", HOST_FACTS]),
        ],
        capture_output=True,
        text=True,
    )
    if probe.returncode:
        raise RuntimeError(
            f"Cannot reach {args.ssh} with key-based SSH: {probe.stderr.strip()}\n"
            f"Verify the host key interactively, then check `ssh -o BatchMode=yes {args.ssh} true`"
        )
    facts = dict(line.split("=", 1) for line in probe.stdout.splitlines() if "=" in line)
    problems = host_problems(facts, args.disk_pool)
    if problems:
        raise ValueError(
            f"{args.ssh} cannot host Raft boxes; nothing was changed:\n- " + "\n- ".join(problems)
        )
    architecture = facts["arch"]
    if args.build:
        image = f"build a native {architecture} image from Debian 13 on the host"
    elif archive is not None:
        image = f"upload and import {archive}"
    else:
        image = f"download raft-dev-{architecture}.tar.gz from release {args.image_release} and import it"
    print(
        f"Plan for {args.location} ({args.ssh}: Ubuntu {facts['version']} {architecture}, "
        f"{facts['cpus']} CPUs, {int(facts['memory']) * 1024 / GIB:.1f} GiB RAM)\n"
        "- install Incus 6.0 LTS from the Zabbly apt repository, btrfs-progs, lvm2 and nftables "
        "if missing\n"
        + (
            "- reuse and verify the existing raft project, raft-data pool and rfbr0 bridge\n"
            if facts["deployed"] == "yes"
            else "- create Incus project raft, 60 GiB Btrfs pool raft-data and bridge rfbr0 "
            "(10.232.0.1/24 with NAT)\n"
        )
        + (
            f"- create the {args.disk_pool} thin LVM pool raft-disks for own box disks if it is "
            "missing, and allocate its file on the host disk in full\n"
            if args.disk_pool
            else ""
        )
        + "- install raft-network.service (rfbr0 isolation rules) and raft-expire.timer\n"
        f"- {image}; images are checked by SHA-256 and architecture\n"
        f"- add {args.location} with the image fingerprint to {CONFIG}\n"
        "- run doctor and a disposable create/exec/destroy smoke test\n"
        "SSH configuration, other firewall rules, IP addresses and account passwords are not changed.",
        flush=True,
    )
    if args.dry_run:
        print("Dry run: nothing was changed")
        return
    if not args.yes:
        if not sys.stdin.isatty():
            raise ValueError("Review the plan, then rerun with --yes to apply it")
        if input("Apply this plan? [y/N] ").strip().lower() not in {"y", "yes"}:
            raise ValueError("Onboarding cancelled; nothing was changed")
    deployer.deploy(args.location, args.ssh, args.disk_pool)
    if args.build:
        # A fresh alias avoids refusing to build beside an earlier raft-dev image.
        alias = "raft-dev-" + uuid.uuid4().hex[:8]
        fingerprint = deploy_module("build-image.py").build(args.ssh, alias)
    elif archive is not None:
        fingerprint = deployer.import_archive(args.ssh, archive, architecture)
    else:
        fingerprint = deployer.import_release(args.ssh, args.image_release, architecture)

    def register(inventory):
        if args.location in inventory:
            raise ValueError(f"{args.location} was configured while onboarding ran")
        inventory[args.location] = {"ssh": args.ssh, "image": fingerprint}

    edit_configuration(register)
    try:
        doctor(args.location)
        smoke_test(args.location)
    except BaseException:
        # Never leave a plausible-looking but unusable location behind.
        edit_configuration(lambda inventory: inventory.pop(args.location, None))
        print(
            f"Removed {args.location} from {CONFIG}. Host changes remain; a rerun reuses them.",
            file=sys.stderr,
        )
        raise
    print(f"{args.location} is ready: raft new --location {args.location}")


def host_vm_image(args):
    """Build or import a native Raft VM image and pin it for this location."""
    entry = settings(args.location)
    host = entry.get("ssh")
    if host is None:
        raise ValueError("VM images require an Incus location")
    module = deploy_module("deploy.py" if args.image_archive else "build-image.py")
    transaction(args.location, KVM_CHECK)
    if args.image_archive:
        fingerprint = module.import_archive(
            host, args.image_archive, module.host_architecture(host), image_type=VM
        )
        module.prepare_image_cache(host, fingerprint, image_type=VM)
    else:
        alias = "raft-vm-" + uuid.uuid4().hex[:8]
        fingerprint = module.build(host, alias, image_type=VM)

    def pin(inventory):
        current = inventory.get(args.location)
        if current is None or any(current.get(key) != entry.get(key) for key in ("ssh", "vmImage")):
            raise ValueError(
                "Location changed during image preparation. Inspect it before pinning the new image."
            )
        current["vmImage"] = fingerprint

    edit_configuration(pin)
    print(f"{args.location} VM image: {fingerprint}")


def parse_handle(value):
    location, separator, name = value.partition(":")
    if not separator or not name or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("Use the location-qualified handle returned by new")
    entry = settings(location)
    if "plugin" not in entry and not re.fullmatch(r"rf-[a-f0-9]{16}", name):
        raise ValueError("Use the location-qualified handle returned by new")
    return location, name


def instance(location, name):
    box = json.loads(incus(location, "list", name, "--fast", "--format", "json"))
    box = next((item for item in box if item["name"] == name), None)
    if box is None or box["config"].get("user.raft") != "true":
        raise ValueError("Raft box not found")
    return box


def inventory(location):
    return [
        box
        for box in json.loads(incus(location, "list", "--fast", "--format", "json"))
        if box["config"].get("user.raft") == "true"
    ]


# These probes retain --fast so stopped/stopping guests never need live counters.
HOST_BOXES = (
    "project = "
    + repr(PROJECT)
    + "\n"
    + """
print(json.dumps(json.loads(subprocess.run(['incus', '--project', project, 'list', '--fast', '--format', 'json'],
                     check=True, capture_output=True).stdout)))
"""
)
HOST_INVENTORY = (
    "project = "
    + repr(PROJECT)
    + "\n"
    + """import json, subprocess
projects = json.loads(subprocess.run(['incus', '--project', project, 'project', 'list', '--format', 'json'],
                                    check=True, capture_output=True).stdout)
boxes = json.loads(subprocess.run(['incus', '--project', project, 'list', '--fast', '--format', 'json'],
                                 check=True, capture_output=True).stdout)
print(json.dumps({'policy': next(p for p in projects if p['name'] == project)['config'], 'boxes': boxes}))
"""
)
# Every project's instances, for `list --all-projects`. The answer must be complete,
# and other projects' data must stay on the host:
# - Incus leaves out instances a limited client may not view and still succeeds. Its
#   local Unix socket is never limited, so any other connection is refused.
# - A saved Incus CLI alias (such as `list status=running @ARGS@`) silently filters
#   output and exits 0. An empty INCUS_CONF isolates both calls from saved aliases,
#   and --force-local skips first-run config writes and non-local defaults.
# - `incus list` fails if its version lacks --all-projects. The API ignores unknown
#   parameters and would answer for one project as if it were all of them.
# - Instance configuration can hold secrets, so only the listed fields cross SSH.
HOST_INSTANCES = (
    "project = "
    + repr(PROJECT)
    + "\n"
    + """import json, os, subprocess, sys, tempfile
with tempfile.TemporaryDirectory() as empty_config:
    env = {**os.environ, 'INCUS_CONF': empty_config}
    env.pop('INCUS_ALIASES', None)
    def read(*arguments):
        response = subprocess.run(
            ['incus', '--force-local', *arguments],
            capture_output=True,
            text=True,
            env=env,
        )
        if response.returncode:
            sys.exit(response.stderr.strip() or f'incus {arguments[0]} failed')
        return json.loads(response.stdout)
    if read('query', '/1.0').get('auth_user_method') != 'unix':
        sys.exit('Incus was not reached through its local Unix socket, so it may leave out instances')
    instances = []
    for item in read('list', '--all-projects', '--fast', '--format', 'json'):
        record = {key: item.get(key) for key in ['project', 'name', 'type', 'status']}
        if not all(record.values()):
            sys.exit('Incus returned an instance without its project, name, type or state')
        # An instance Incus cannot load has state Error and no config.
        marked = (item['config'] or {}).get('user.raft') == 'true'
        instances.append({**record, 'raft': marked and item['project'] == project})
    print(json.dumps(instances))
"""
)


REQUIRE_STOPPED = """state=$(incus --project raft list "$1" --fast --format json | python3 -c 'import json,sys; print(next(x["status"] for x in json.load(sys.stdin) if x["name"] == sys.argv[1] and x["config"].get("user.raft") == "true"))' "$1")
test "$state" = Stopped || { echo 'Stop the source box before resume, snapshot, restore, fork or backup' >&2; exit 1; }
"""


# Refuses a host whose expiry worker speaks another PROTOCOL than this CLI. Bump
# PROTOCOL here and in deploy/raft-expire.py together whenever the CLI starts to
# rely on new worker behavior; protocol 2 added stopped-box retention.
CHECK_WORKER = (
    "python3 -c "
    + shlex.quote(
        "import runpy; "
        "worker = runpy.run_path('/usr/local/lib/raft/expire-worker'); "
        "\nif worker.get('PROTOCOL') != 2:\n"
        " raise SystemExit('Host expiry worker differs from this CLI; deploy the current Raft checkout first')"
    )
    + "\n"
)


# Host-side accounting for the own-disk pool, shared by capacity reports and the
# reservation check. It runs as root on the host, where python3 and lvs exist.
#
# raft-disks is a thin LVM pool, so forks, templates and snapshots of own-disk
# boxes are thin snapshots that share blocks instead of copies. Thin volumes can
# promise more space than the pool holds, and a full thin pool fails every volume
# in it at once. Raft never lets that happen: a thin volume can never hold more
# data than its virtual size, so while the virtual sizes of all thin volumes in
# the pool (boxes, their snapshots, the cached image and anything else) add up to
# no more than the pool's data space, the pool cannot fill. Every Raft operation
# that adds a thin volume to raft-disks checks that sum first, under the host lock.
BOX_DISK_ACCOUNTING = (
    "POOL = "
    + repr(BOX_DISK_POOL)
    + """
import json, subprocess, sys
GIB = 1024**3

def query(path):
    return json.loads(subprocess.run(['incus', 'query', path], check=True, capture_output=True).stdout)

def size_bytes(value):
    # Raft sizes own disks in whole GiB; anything else came from a native Incus edit.
    if not value.endswith('GiB') or not value[:-3].isdigit():
        sys.exit(f'Unexpected own-disk size {value!r}; inspect it with incus')
    return int(value[:-3]) * GIB

def box_disk_pool():
    # Own box disks are opt-in per host, so a missing pool is a normal state.
    if '/1.0/storage-pools/' + POOL not in query('/1.0/storage-pools'):
        return None
    config = query('/1.0/storage-pools/' + POOL)['config']
    thinpool = config['lvm.thinpool_name']
    columns = 'lv_name,lv_size,pool_lv,data_percent,metadata_percent,vg_extent_size'
    report = subprocess.run(['lvs', '--reportformat', 'json', '--units', 'b', '--nosuffix', '-o', columns, config['lvm.vg_name']], check=True, capture_output=True)
    volumes = json.loads(report.stdout)['report'][0]['lv']
    pool = next(volume for volume in volumes if volume['lv_name'] == thinpool)
    # LVM reports usage only while the thin pool is active; reservations never need it.
    active = pool['data_percent'] != ''
    total = int(pool['lv_size'])
    return {
        'totalBytes': total,
        'reservedBytes': sum(int(volume['lv_size']) for volume in volumes if volume['pool_lv'] == thinpool),
        'extentBytes': int(pool['vg_extent_size']),
        'usedBytes': int(total * float(pool['data_percent']) / 100) if active else None,
        'metadataUsedPercent': float(pool['metadata_percent']) if active else None,
        # Container caches use the pool size. VM caches can grow to fit the image.
        'imageVolumeBytes': size_bytes(config.get('volume.size', '10GiB')),
    }

def vm_state_bytes(root):
    # Incus adds a filesystem volume for VM firmware and configuration. LVM
    # snapshots, image cache entries and recovered VM disks each carry one.
    size = root.get('size.state') or '500MiB'
    if size.endswith('MiB') and size[:-3].isdigit():
        return int(size[:-3]) * 1024**2
    return size_bytes(size)


def reserved_disk_bytes(root, state, extent):
    # LVM rounds the root disk and the VM configuration volume independently.
    return sum((size + extent - 1) // extent * extent for size in (root, state))


def image_disk_reservations(requested, pool_default, *, root_bytes=0, state=0, extent=1, cached=False):
    cache_bytes = max(pool_default, root_bytes)
    added = [reserved_disk_bytes(max(requested, cache_bytes), state, extent)]
    if not cached:
        added.append(reserved_disk_bytes(cache_bytes, state, extent))
    return added


def reserve(location, pool, added, origin=''):
    # Exit with the reason unless thin volumes of the added sizes fit in full.
    # origin, when given, is a sentence saying where the requested size came from.
    suffix = '. ' + origin if origin else ''
    if added and pool is None:
        sys.exit(
            f'{location} has no {POOL} pool, so own box disks are not enabled there; nothing was '
            f'created. Enable them with python3 deploy/deploy.py --location {location} '
            '--disk-pool SIZE' + suffix
        )
    if added and pool['reservedBytes'] + sum(added) > pool['totalBytes']:
        sys.exit(
            f'{location}: own box disks would need {sum(added) / GIB:.1f} GiB more of {POOL}, '
            f'which has {(pool["totalBytes"] - pool["reservedBytes"]) / GIB:.1f} of '
            f'{pool["totalBytes"] / GIB:.1f} GiB unreserved; nothing was created. Destroy '
            'own-disk boxes or snapshots you no longer need, or use a smaller disk or the '
            'shared pool' + suffix
        )
"""
)

HOST_RESOURCES = (
    BOX_DISK_ACCOUNTING
    + """
import os, re, shutil, time
from pathlib import Path

def cpu_seconds():
    # Busy host CPU time: everything except idle and iowait. Guest time is in user.
    user, nice, system, _, _, irq, softirq, steal, *_ = map(
        int, Path('/proc/stat').read_text().splitlines()[0].split()[1:]
    )
    return (user + nice + system + irq + softirq + steal) / os.sysconf('SC_CLK_TCK')

def box_counters():
    # Container cgroups only. LXC adds a -N suffix when an old cgroup lingers.
    counters = {}
    for group in Path('/sys/fs/cgroup').glob('lxc.payload.raft_*'):
        match = re.fullmatch(r'lxc\\.payload\\.raft_(rf-[a-f0-9]{16})(-[0-9]+)?', group.name)
        if not match:
            continue
        try:
            cpu = dict(line.split() for line in (group / 'cpu.stat').read_text().splitlines())
            memory = int((group / 'memory.current').read_text())
        except (OSError, ValueError):
            continue  # The box stopped while it was being read.
        counters[match[1]] = (int(cpu['usage_usec']) / 1000000, memory)
    return counters

began, busy, before = time.monotonic(), cpu_seconds(), box_counters()
time.sleep(1)
elapsed, busy, after = time.monotonic() - began, cpu_seconds() - busy, box_counters()
memory = dict(line.split()[:2] for line in Path('/proc/meminfo').read_text().splitlines())
disk = shutil.disk_usage('/var/lib/incus')
space = query('/1.0/storage-pools/raft-data/resources')['space']
own = box_disk_pool()
if own is not None:
    del own['imageVolumeBytes'], own['extentBytes']
print(json.dumps({
    'cpus': len(os.sched_getaffinity(0)),
    'loadAverage': list(os.getloadavg()),
    'busyCpus': round(max(0, busy) / elapsed, 2),
    'memoryTotalBytes': int(memory['MemTotal:']) * 1024,
    'memoryAvailableBytes': int(memory['MemAvailable:']) * 1024,
    'hostDiskFreeBytes': disk.free,
    'sharedPool': {'totalBytes': space['total'], 'freeBytes': space['total'] - space['used']},
    'boxDiskPool': own,
    'boxUsage': {
        name: {'cpus': round(max(0, used - before[name][0]) / elapsed, 2), 'memoryBytes': memory}
        for name, (used, memory) in after.items() if name in before
    },
}))
"""
)

# Measures what holds the shared pool, across every Incus project, as one JSON
# list. It runs as root and walks every file, so it is never part of a routine
# probe and never holds the lifecycle lock. pool_usage() prepends BUDGET, the
# seconds after which unfinished volumes are reported without a size. Incus names volumes PROJECT_INSTANCE outside the default project;
# neither part can contain an underscore.
DISK_USAGE = (
    "POOL = "
    + repr("/var/lib/incus/storage-pools/" + SHARED_POOL)
    + """
import fcntl, json, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
# One walk per host at a time: several callers must not multiply the disk load.
lock = open('/run/lock/raft-disk-usage.lock', 'w')
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit('another disk measurement is already running on this host; retry when it finishes')
deadline = time.monotonic() + BUDGET

def measure(path):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    try:
        report = subprocess.run(['btrfs', 'filesystem', 'du', '-s', '--raw', str(path)], check=True,
                                capture_output=True, text=True, timeout=remaining)
        total, exclusive = report.stdout.splitlines()[-1].split()[:2]
        return int(total), int(exclusive)
    except (subprocess.SubprocessError, ValueError, IndexError):
        return None

kinds = {'containers': 'container', 'virtual-machines': 'virtual-machine', 'images': 'image', 'custom': 'volume'}
owners = {}
for directory in Path(POOL).iterdir():
    kind = kinds.get(directory.name.removesuffix('-snapshots'), directory.name)
    for path in directory.iterdir():
        project, separator, name = path.name.partition('_')
        if kind == 'image' or not separator:
            project, name = None if kind == 'image' else 'default', path.name
        owners.setdefault((kind, project, name), []).append(path)
with ThreadPoolExecutor(2) as pool:
    sizes = {key: [pool.submit(measure, path) for path in paths] for key, paths in owners.items()}
report = []
for (kind, project, name), measured in sizes.items():
    measured = [size.result() for size in measured]
    known = None not in measured
    report.append({
        'type': kind, 'project': project, 'name': name,
        'exclusiveBytes': sum(size[1] for size in measured) if known else None,
        'totalBytes': sum(size[0] for size in measured) if known else None,
    })
print(json.dumps(report))
"""
)

# Run inside creation transactions, before Incus creates anything in the shared
# pool. The pool is a sparse file, so writes also need free space on the host disk.
# The controller recognizes LOW_DISK_REFUSAL and adds what holds the space.
LOW_DISK_REFUSAL = "Too little free disk for a box in the shared pool"
CHECK_DISK_SPACE = (
    "python3 -c "
    + shlex.quote(
        f"""import json, shutil, subprocess, sys
space = json.loads(subprocess.run(['incus', 'query', '/1.0/storage-pools/{SHARED_POOL}/resources'],
                                  check=True, capture_output=True).stdout)['space']
pool, host = space['total'] - space['used'], shutil.disk_usage('/var/lib/incus').free
if min(pool, host) < {LOW_DISK}:
    sys.exit(f'{LOW_DISK_REFUSAL}: {{pool / {GIB}:.1f}} GiB free in {SHARED_POOL}, {{host / {GIB}:.1f}} GiB '
             'free on the host disk, {LOW_DISK // GIB} GiB needed in both; nothing was changed. Free space, '
             'use another location, or pass --allow-low-disk')
"""
    )
    + "\n"
)

# Reservation check run inside lifecycle transactions before Incus adds a thin
# volume to raft-disks. Arguments: location (for messages), the requested own-disk
# size in GiB (0 for none), the source: image:FINGERPRINT, BOX or BOX/SNAPSHOT,
# and the origin sentence for refusals (empty when the size is a flag).
# A new volume starts as a thin snapshot of its source and is then resized to the
# requested size, so it needs the larger of the two. Copies of shared-pool boxes
# without --disk never touch raft-disks and need nothing.
RESERVE_BOX_DISK = (
    BOX_DISK_ACCOUNTING
    + """
location, requested, source, origin, kind = sys.argv[1:]
requested = int(requested) * GIB
vm = kind == 'virtual-machine'
pool = box_disk_pool()
added = []
if source.startswith('image:'):
    if requested and pool is None:
        added.append(requested)
    elif requested:
        fingerprint = source.removeprefix('image:')
        volume = f'/1.0/storage-pools/{POOL}/volumes/image/{fingerprint}'
        cached = not subprocess.run(['incus', 'query', volume], capture_output=True).returncode
        root_bytes, state, extent = 0, 0, 1
        if vm:
            # Incus records the unpacked virtual disk size in its shared image volume.
            # A compressed archive's size cannot tell us how much LVM space it needs.
            shared_volume = f'/1.0/storage-pools/raft-data/volumes/image/{fingerprint}'
            try:
                root_bytes = int(query(shared_volume)['config']['volatile.rootfs.size'])
            except (subprocess.CalledProcessError, KeyError, ValueError):
                root_bytes = 0
            if root_bytes <= 0:
                sys.exit(f'{location}: VM image has no measured disk size. Prepare it again with '
                         f'raft host vm-image {location} before creating an own-disk VM.')
            if requested < root_bytes:
                sys.exit(f'{location}: VM disk is smaller than the image virtual disk '
                         f'({root_bytes / GIB:.2f} GiB); nothing was created.')
            state, extent = vm_state_bytes({}), pool['extentBytes']
        added.extend(image_disk_reservations(
            requested, pool['imageVolumeBytes'],
            root_bytes=root_bytes, state=state, extent=extent, cached=cached
        ))
else:
    path = '/1.0/instances/' + source.replace('/', '/snapshots/') + '?project=raft'
    root = query(path)['expanded_devices']['root']
    current = size_bytes(root['size']) if root.get('pool') == POOL else 0
    if current or requested:
        state = vm_state_bytes(root) if vm else 0
        extent = pool['extentBytes'] if vm and pool else 1
        added.append(reserved_disk_bytes(max(requested, current), state, extent))
reserve(location, pool, added, origin)
"""
)

# Prints the pool `raft recover` imports into, from backup/index.yaml, the first
# entry of every Incus export. Own-disk backups return to raft-disks with their
# recorded size after the same reservation check: Incus restores the box and each
# of its snapshots as a thin volume of that size. Other backups use the shared pool.
RECOVERY_POOL = (
    BOX_DISK_ACCOUNTING
    + "SHARED_POOL = "
    + repr(SHARED_POOL)
    + """
import tarfile, yaml
archive, location = sys.argv[1], sys.argv[2]
with tarfile.open(archive, 'r|gz') as backup:
    entry = backup.next()
    if entry is None or entry.name != 'backup/index.yaml':
        sys.exit('Not an Incus instance backup: backup/index.yaml is not its first entry')
    index = yaml.safe_load(backup.extractfile(entry))
if index.get('pool') != POOL:
    print(SHARED_POOL)
    sys.exit()
# Incus names this backup config key 'container' for both instance types.
root = index['config']['container']['expanded_devices']['root']
pool = box_disk_pool()
vm = index.get('type') == 'virtual-machine'
state = vm_state_bytes(root) if vm else 0
extent = pool['extentBytes'] if vm and pool else 1
size = reserved_disk_bytes(size_bytes(root['size']), state, extent)
reserve(location, pool, [size] * (1 + len(index.get('snapshots') or [])))
print(POOL)
"""
)


def reserve_box_disk(location, disk, source, origin="", *, vm=False):
    """Shell line that refuses an own-disk volume raft-disks could not hold in full."""
    size = str(gib(disk) if disk else 0)
    kind = VM if vm else "container"
    return (
        shlex.join(["python3", "-c", RESERVE_BOX_DISK, location, size, source, origin, kind]) + "\n"
    )


# Agents read capacity output to plan work. Earlier wording that looked like a cap
# made them skip boxes they needed, so every report leads with this sentence.
ADVISORY = (
    "Advisory estimate only. Raft enforces no box count or size budget; "
    "create the boxes your task needs."
)


# Incus memory suffixes, for limits set with native commands.
MEMORY_UNITS = {
    "": 1,
    "B": 1,
    **{
        prefix + suffix: base**power
        for suffix, base in [("B", 1000), ("iB", 1024)]
        for power, prefix in enumerate("KMGTPE", 1)
    },
    "kB": 1000,
}


def box_limits(box, host):
    """Return the most CPUs and memory bytes a box may use.

    A shared-CPU box counts as zero CPUs: it has no limit to add up, only a lower
    priority. Native Incus forms are accepted too, and a missing limit means the
    whole host.
    """
    config = box["expanded_config"]
    cpu = config.get("limits.cpu", "")
    if not cpu:
        cpus = host["cpus"]
    elif cpu.isdigit():
        cpus = int(cpu)
    else:
        # A pinned set such as 0-3,8.
        ranges = [part.partition("-") for part in cpu.split(",")]
        cpus = sum(int(last or first) - int(first) + 1 for first, _, last in ranges)
    allowance = config.get("limits.cpu.allowance", "")
    if allowance.endswith("%"):
        # A percentage is a scheduling weight, not a cap. Raft's own weight on every
        # host CPU is --cpu shared; any other one keeps its CPU count.
        if allowance == SHARED_ALLOWANCE and cpus >= host["cpus"]:
            cpus = 0
    elif allowance:
        quota, period = (float(part.strip().removesuffix("ms")) for part in allowance.split("/"))
        cpus = min(cpus, round(quota / period, 2))
    memory = config.get("limits.memory", "")
    if not memory:
        return cpus, host["memoryTotalBytes"]
    if memory.endswith("%"):
        return cpus, host["memoryTotalBytes"] * int(memory[:-1]) // 100
    amount, unit = re.fullmatch(r"([0-9]+)\s*([A-Za-z]*)", memory).groups()
    return cpus, int(amount) * MEMORY_UNITS[unit]


def capacity(host, boxes, live=None):
    """Advisory planning numbers, not a reservation, admission rule or limit.

    Boxes share the host at run time, so headroom and fitNow come from measured
    use. The sum of configured limits is reported beside them as limitHeadroom.
    """
    live = live or {}
    active = [box for box in boxes if box["status"] != "Stopped"]
    cpu_allocated = 0
    memory_allocated = 0
    usage = []
    for box in active:
        cpus, memory = box_limits(box, host)
        cpu_allocated += cpus
        memory_allocated += memory
        # Virtual machines have no container cgroup, so their use is unknown here.
        used = live.get(box["name"], {"cpus": None, "memoryBytes": None})
        usage.append(
            {
                "box": box["name"],
                **used,
                "cpuLimit": cpus or "shared",
                "memoryLimitBytes": memory,
            }
        )
    cpu_allocated = round(cpu_allocated, 2)
    memory_reserve = max(2 * GIB, host["memoryTotalBytes"] // 10)
    cpu_reserve = 1 if host["cpus"] > 2 else 0
    cpu_budget = max(0, host["cpus"] - cpu_reserve)
    writable = min(host["sharedPool"]["freeBytes"], host["hostDiskFreeBytes"])
    memory_budget = max(0, host["memoryTotalBytes"] - memory_reserve)
    cpu_headroom = max(0, round(cpu_budget - host["busyCpus"], 2))
    memory_headroom = max(0, host["memoryAvailableBytes"] - memory_reserve)
    # Background activity always takes a few hundredths of a CPU. Rounding to the
    # nearest whole CPU keeps an idle host from losing a CPU it can share.
    free_cpus = int(cpu_headroom + 0.5)
    # Example shapes double from the 1 CPU / 2 GiB default at 2 GiB per CPU and
    # stop at the largest that fits an empty host. Boxes may use any other size;
    # headroom lets callers work out counts for those.
    estimates = []
    cpu = 1
    while cpu == 1 or (cpu <= cpu_budget and 2 * cpu * GIB <= memory_budget):
        memory = 2 * cpu * GIB
        estimates.append(
            {
                "cpu": cpu,
                "memoryGiB": 2 * cpu,
                "fitEmptyHost": min(cpu_budget // cpu, memory_budget // memory),
                "fitNow": min(free_cpus // cpu, memory_headroom // memory) if writable > 0 else 0,
            }
        )
        cpu *= 2
    warnings = []
    if cpu_allocated > cpu_budget or memory_allocated > memory_budget:
        warnings.append(
            "Configured active-box limits exceed the host; boxes will slow down or run out of RAM if all peak at once"
        )
    if host["memoryAvailableBytes"] < memory_reserve:
        warnings.append(
            "Available host RAM is below the reserve; stop idle boxes or reduce other workloads"
        )
    if host["sharedPool"]["freeBytes"] < LOW_DISK:
        warnings.append(
            f"Shared-pool free disk is {host['sharedPool']['freeBytes'] / GIB:.1f} GiB, below 5 GiB; "
            "new shared-pool boxes are refused without --allow-low-disk"
        )
    if host["hostDiskFreeBytes"] < LOW_DISK:
        warnings.append(
            f"The backing host disk has {host['hostDiskFreeBytes'] / GIB:.1f} GiB free, below 5 GiB. "
            "The shared pool grows into it, so writes can fail even when guest space is free, and new "
            "shared-pool boxes are refused without --allow-low-disk. Find the cause on the host with "
            "sudo du -xh --max-depth=3 / | sort -rh | head"
        )
    # LVM sizes thin pool metadata for every data block mapped, and reservations
    # keep mappings within that, so this should never fire. It stays because full
    # metadata stops every own-disk box and needs offline repair.
    own = host["boxDiskPool"]
    if own is not None and (own["metadataUsedPercent"] or 0) >= 80:
        warnings.append(
            f"{BOX_DISK_POOL} thin pool metadata is {own['metadataUsedPercent']:.0f}% full; "
            "inspect it with lvs before creating more own-disk boxes"
        )
    return {
        "notice": ADVISORY,
        "host": host,
        "boxes": len(boxes),
        "activeBoxes": len(active),
        "allocated": {"cpus": cpu_allocated, "memoryBytes": memory_allocated},
        "reserve": {"cpus": cpu_reserve, "memoryBytes": memory_reserve},
        "estimateBasis": "measured CPU use over one second and available RAM, minus the reserve",
        "effectiveWritableDiskBytes": writable,
        "headroom": {"cpus": cpu_headroom, "memoryBytes": memory_headroom},
        "limitHeadroom": {
            "cpus": max(0, round(cpu_budget - cpu_allocated, 2)),
            "memoryBytes": max(0, memory_budget - memory_allocated),
        },
        "activeBoxUsage": usage,
        "estimates": estimates,
        "warnings": warnings,
    }


def host_read(location, script, timeout=30):
    """Run a read-only host probe without taking the lifecycle/expiry lock."""
    try:
        response = subprocess.run(
            [
                "ssh",
                "-n",
                "-T",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=10",
                settings(location)["ssh"],
                shlex.join(["sudo", "-n", "python3", "-c", script]),
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        raise RuntimeError(
            f"{location}: host inspection timed out after {timeout} seconds"
        ) from error
    if response.returncode:
        raise RuntimeError(f"{location}: {response.stderr.strip() or 'host probe failed'}")
    if not response.stdout.strip():
        raise RuntimeError(f"{location}: host probe returned no output")
    return response.stdout


def host_instances(location):
    """Describe every Incus instance on the host, in any project, or raise."""
    instances = json.loads(host_read(location, HOST_INSTANCES))
    if not isinstance(instances, list):
        raise ValueError(f"{location}: malformed instance list reply")
    return [
        {
            # An instance in another project can share a box's name, and a handle for
            # it would lead commands to that box. Only Raft's own boxes get one.
            "box": f"{location}:{item['name']}" if item["raft"] else None,
            "location": location,
            "project": item["project"],
            "name": item["name"],
            "type": item["type"],
            "state": item["status"],
        }
        for item in instances
    ]


def host_inventory(location):
    # Keep both native reads on the host: network latency costs more than JSON
    # decoding. Do not lock read-only inventory behind a long backup or creation.
    report = json.loads(host_read(location, HOST_INVENTORY))
    if (
        not isinstance(report, dict)
        or not isinstance(report.get("policy"), dict)
        or not isinstance(report.get("boxes"), list)
    ):
        raise ValueError(f"{location}: malformed inventory reply")
    policy = parse_host_policy(location, report["policy"])
    boxes = [box for box in report["boxes"] if box["config"].get("user.raft") == "true"]
    return policy, boxes


def pool_usage(location, boxes, budget):
    """Measure what holds the shared pool, largest first, giving up after budget seconds.

    Volumes the budget did not cover have null sizes and come first: a volume that
    takes too long to walk is usually a large one.
    """
    report = json.loads(
        host_read(location, f"BUDGET = {budget}\n" + DISK_USAGE, timeout=budget + 30)
    )
    notes = {box["name"]: read_box_note(box) for box in boxes}
    for item in report:
        # Raft lists only its own boxes, so anything else needs its Incus name.
        owned = item["project"] == PROJECT and item["name"] in notes
        item["box"] = f"{location}:{item['name']}" if owned else None
        item["note"] = notes.get(item["name"]) if owned else None
    return sorted(
        report,
        key=lambda item: (item["exclusiveBytes"] is not None, -(item["exclusiveBytes"] or 0)),
    )


def describe_pool_use(item):
    """One line for a pool_usage() record: size, name and who to ask about it."""
    exclusive = item["exclusiveBytes"]
    size = "not measured in time" if exclusive is None else f"{exclusive / GIB:.1f} GiB"
    if item["box"]:
        note = item["note"] or {}
        about = ", ".join(
            f"{field}: {note[field]}" for field in ["owner", "purpose"] if field in note
        )
        return f"{size}  {item['box']}" + (f" ({about})" if about else " (no note)")
    if item["type"] == "image":
        return f"{size}  cached image {item['name'][:12]}"
    return f"{size}  {item['type']} {item['name']} in Incus project {item['project']}, not managed by raft"


def largest_pool_use(usage):
    """The five largest holders plus everything Raft does not manage."""
    return [
        item
        for index, item in enumerate(usage)
        if index < 5 or (item["box"] is None and item["type"] != "image")
    ]


# Seconds to measure the pool when the caller asked for it, and when Raft does it
# unasked to explain low space.
DISK_BUDGET = 600
LOW_DISK_BUDGET = 60


def host_capacity(location, disk=False):
    lines = host_read(location, HOST_RESOURCES + HOST_BOXES).splitlines()
    if len(lines) != 2:
        raise ValueError(f"{location}: malformed capacity reply")
    resources, raw_boxes = json.loads(lines[0]), json.loads(lines[1])
    if not isinstance(resources, dict) or not isinstance(raw_boxes, list):
        raise ValueError(f"{location}: malformed capacity reply")
    boxes = [box for box in raw_boxes if box["config"].get("user.raft") == "true"]
    live = resources.pop("boxUsage")
    report = {
        "location": location,
        "note": settings(location).get("note", ""),
        **capacity(resources, boxes, live),
        "poolUsage": None,
    }
    for item in report["activeBoxUsage"]:
        item["box"] = location + ":" + item["box"]
    if disk or resources["sharedPool"]["freeBytes"] < LOW_DISK:
        try:
            report["poolUsage"] = pool_usage(
                location, boxes, DISK_BUDGET if disk else LOW_DISK_BUDGET
            )
        except (OSError, ValueError, RuntimeError) as error:
            # Without --disk this only explains a warning; keep the rest of the report.
            if disk:
                raise
            report["warnings"].append(f"Could not measure what fills the shared pool: {error}")
    return report


def print_capacity(report):
    host = report["host"]
    print(report["notice"])
    print(
        f"{report['location']}: {host['cpus']} CPUs, "
        f"{host['memoryTotalBytes'] / GIB:.1f} GiB RAM "
        f"({host['memoryAvailableBytes'] / GIB:.1f} GiB available)"
    )
    print(
        "Live host load average (1/5/15 min): "
        + " / ".join(f"{value:.2f}" for value in host["loadAverage"])
    )
    if report["note"]:
        print("Note: " + report["note"])
    print(f"Boxes: {report['boxes']} saved, {report['activeBoxes']} active")
    print(
        f"Configured limits of active boxes: {report['allocated']['cpus']} CPUs, "
        f"{report['allocated']['memoryBytes'] / GIB:.1f} GiB; "
        f"host reserve: {report['reserve']['cpus']} CPU, {report['reserve']['memoryBytes'] / GIB:.1f} GiB; "
        f"limit-based headroom: {report['limitHeadroom']['cpus']} CPUs, "
        f"{report['limitHeadroom']['memoryBytes'] / GIB:.1f} GiB"
    )
    print(
        f"In use now: {host['busyCpus']} of {host['cpus']} CPUs; live headroom: "
        f"{report['headroom']['cpus']} CPUs, {report['headroom']['memoryBytes'] / GIB:.1f} GiB"
    )
    for item in report["activeBoxUsage"]:
        limit = item["cpuLimit"]
        limits = f"limit {limit} CPUs" if limit != "shared" else "shared CPUs"
        limits += f", {item['memoryLimitBytes'] / GIB:.1f} GiB"
        if item["memoryBytes"] is None:
            print(f"  {item['box']}: live use unavailable ({limits})")
        else:
            print(
                f"  {item['box']}: {item['cpus']} CPUs, "
                f"{item['memoryBytes'] / GIB:.1f} GiB with file cache ({limits})"
            )
    print(
        f"Disk free: {host['sharedPool']['freeBytes'] / GIB:.1f} of "
        f"{host['sharedPool']['totalBytes'] / GIB:.1f} GiB shared pool, "
        f"{host['hostDiskFreeBytes'] / GIB:.1f} GiB backing host; "
        f"{report['effectiveWritableDiskBytes'] / GIB:.1f} GiB effectively writable"
    )
    own = host["boxDiskPool"]
    if own is None:
        print("Own box disks: not enabled (redeploy with --disk-pool SIZE)")
    else:
        print(
            f"Own box disks: {(own['totalBytes'] - own['reservedBytes']) / GIB:.1f} of "
            f"{own['totalBytes'] / GIB:.1f} GiB unreserved"
        )
    if report["poolUsage"] is not None:
        print("Shared pool use (space only that entry holds, snapshots included):")
        for item in largest_pool_use(report["poolUsage"]):
            print("  " + describe_pool_use(item))
    print("Estimates from live use:")
    print("CPU  RAM GiB  Fit on empty host  Fit now")
    for size in report["estimates"]:
        print(
            f"{size['cpu']:>3}  {size['memoryGiB']:>7}  {size['fitEmptyHost']:>17}  "
            f"{size['fitNow']:>7}"
        )
    print(
        "Fit now is a snapshot: running boxes can grow up to their limits later. "
        "Other sizes work too, including --cpu 0.5, --cpu shared and --memory 512MiB."
    )
    for warning in report["warnings"]:
        print("Warning: " + warning)


def doctor(location):
    # Health checks are sequential on the host, not separate SSH handshakes.
    # Only the worker compatibility check takes the lifecycle lock, as before.
    script = "import json, subprocess, sys\nworker_check = " + repr(CHECK_WORKER) + "\n"
    script += (
        f"project = {PROJECT!r}\nshared_pool = {SHARED_POOL!r}\nbox_disk_pool = {BOX_DISK_POOL!r}\n"
    )
    script += f"vm_configured = {bool(settings(location).get('vmImage'))!r}\n"
    script += """
def checked(*command):
    response = subprocess.run(command, capture_output=True, text=True)
    if response.returncode:
        sys.exit(response.stderr.strip() or response.stdout.strip())
    return response.stdout.strip()
print(checked('incus', '--project', project, 'version'))
checked('flock', '/run/lock/raft-incus.lock', 'sh', '-ec', worker_check)
print(checked('systemctl', 'is-active', 'incus', 'raft-expire.timer', 'raft-network.service'))
print(checked('df', '-h', '/'))
print(checked('incus', '--project', project, 'storage', 'info', shared_pool))
pools = checked('incus', '--project', project, 'storage', 'list', '--format', 'csv', '-c', 'n').split()
if box_disk_pool in pools:
    print(checked('incus', '--project', project, 'storage', 'info', box_disk_pool))
else:
    print('own box disks: not enabled (redeploy with --disk-pool SIZE)')
boxes = json.loads(checked('incus', '--project', project, 'list', '--fast', '--format', 'json'))
boxes = [box for box in boxes if box['config'].get('user.raft') == 'true']
vms = sum(box['type'] == 'virtual-machine' for box in boxes)
mode = f'{vms} virtual machines' if vm_configured or vms else 'system containers (shared host kernel)'
print(f'{len(boxes)} saved boxes; {mode}')
"""
    output = host_read(location, script)
    if raft_output.active():
        raft_output.data({"location": location, "report": output})
    else:
        print(location + ": " + output, end="")


def transaction(location, script, *arguments, stdout=None):
    # All lifecycle steps in a compound operation share the host expiry lock.
    command = [
        "sudo",
        "-n",
        "flock",
        "/run/lock/raft-incus.lock",
        "sh",
        "-c",
        "set -eu\n" + script,
        "raft",
        *arguments,
    ]
    connection = [
        # Lifecycle transactions take arguments, never interactive or piped input.
        "ssh",
        "-n",
        "-T",
        "-o",
        "BatchMode=yes",
        settings(location)["ssh"],
        shlex.join(command),
    ]
    if stdout is not None:
        response = receive(connection, stdout)
    else:
        response = subprocess.run(connection, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if response.returncode:
        raise RuntimeError(response.stderr.decode().strip())
    return response.stdout.decode() if response.stdout is not None else ""


def sync_source(args, location, name):
    """Use rsync's checksum/delta protocol inside the guest, never on the host tree."""
    if shutil.which("rsync") is None:
        raise ValueError("sync requires rsync on the controller; install rsync first")
    source = Path(args.source).resolve(strict=True)
    if not source.is_dir():
        raise ValueError("Sync source must be a directory")
    destination = raft_run.guest_path(args.destination)
    if destination == "/":
        raise ValueError("Sync destination must not be the guest root directory")
    selected = None if args.all else raft_run.git_files(source, all_option="--all")
    filters = None
    if selected is not None:
        # Recursive traversal never follows directory symlinks. A files-from list
        # would follow symlink ancestors when a tracked directory was replaced.
        allowed = set(selected)
        for path in selected:
            allowed.update(str(parent) for parent in Path(path).parents if str(parent) != ".")
        rules = []
        for path in sorted(allowed):
            if any(char in path for char in "*?["):
                path = re.sub(r"([\\*?\[])", r"\\\1", path)
            rules.append(b"+ /" + os.fsencode(path))
        filters = b"\0".join([*rules, b"- *", b""])
    receiver = shlex.join(
        ["sudo", "-n", "incus", "--project", PROJECT, "exec", name, "--", "rsync"]
    )
    command = [
        "rsync",
        "--recursive",
        "--links",
        "--safe-links",
        "--times",
        "--perms",
        "--checksum",
        "--omit-dir-times",
        "--itemize-changes",
        "--secluded-args",
        "--rsync-path",
        receiver,
        "-e",
        "ssh -T -o BatchMode=yes -o ConnectTimeout=10",
    ]
    if filters is not None:
        command += ["--from0", "--filter=merge -"]
    if args.dry_run:
        command.append("--dry-run")
    command += ["--", str(source) + "/", settings(location)["ssh"] + ":" + destination + "/"]
    return subprocess.run(command, input=filters).returncode


def snapshot_name(value):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", value):
        raise ValueError("Invalid snapshot name")
    return value


def sizing(args, *, vm=False):
    """Incus config values for --cpu and --memory, as KEY=VALUE strings."""
    values = []
    cpu = getattr(args, "cpu", None)
    if cpu is not None:
        if vm:
            if not isinstance(cpu, int):
                raise ValueError("Virtual machines take a whole CPU count; use --cpu 1 or more")
            values.append(f"limits.cpu={cpu}")
        else:
            # The allowance is always written, so resizing a box replaces an old one.
            if cpu == "shared":
                # shared_cpus() supplies limits.cpu, which only the host knows.
                values.append(f"limits.cpu.allowance={SHARED_ALLOWANCE}")
            elif isinstance(cpu, int):
                values += [f"limits.cpu={cpu}", "limits.cpu.allowance="]
            else:
                # A hard quota, spread over enough CPUs to spend it.
                values += [
                    f"limits.cpu={math.ceil(cpu)}",
                    f"limits.cpu.allowance={round(cpu * 100)}ms/100ms",
                ]
    if getattr(args, "memory", None) is not None:
        values.append(f"limits.memory={args.memory}")
    return values


def shared_cpus(args, flag=""):
    """Shell that appends every host CPU to "$@" for --cpu shared."""
    if args.cpu != "shared":
        return ""
    return f'set -- "$@" {flag} limits.cpu="$(nproc)"\n'


def config_flags(values):
    return [part for value in values for part in ["-c", value]]


def fits_host(args):
    """Shell checks that refuse a CPU or RAM limit larger than the whole host.

    Incus accepts such limits and quietly gives the box less, so an agent would
    plan around resources it never gets. MemTotal is rounded up to whole GiB:
    an 8 GiB machine reports about 7.7 GiB and must still accept 8GiB. The
    parsers already restrict both values, so they embed safely.
    """
    checks = ""
    if args.cpu is not None and args.cpu != "shared":
        checks += (
            f'test {math.ceil(args.cpu)} -le "$(nproc)" || '
            f'{{ echo "Requested {args.cpu} CPUs, but this host has $(nproc)" >&2; exit 1; }}\n'
        )
    if args.memory is not None:
        amount = int(args.memory[:-3]) * (1024 if args.memory.endswith("GiB") else 1)
        checks += (
            "total=$(awk '/^MemTotal:/ {print int(($2 + 1048575) / 1048576)}' /proc/meminfo)\n"
            f'test {amount} -le "$((total * 1024))" || '
            f'{{ echo "Requested {args.memory} RAM, but this host has $total GiB" >&2; exit 1; }}\n'
        )
    return checks


def disk_space(args, disk):
    """Shell check that a shared-pool box has room; own disks reserve theirs instead."""
    if disk != "shared" or getattr(args, "allow_low_disk", False):
        return ""
    return CHECK_DISK_SPACE


def admission(location, script, *arguments):
    """Run a creation transaction, naming the pool's largest users when space is low.

    Measuring walks every file, so it happens after the refusal released the lock.
    """
    try:
        return transaction(location, script, *arguments)
    except RuntimeError as error:
        if LOW_DISK_REFUSAL not in str(error):
            raise
        try:
            usage = pool_usage(location, inventory(location), LOW_DISK_BUDGET)
        except (OSError, ValueError, RuntimeError) as problem:
            raise RuntimeError(f"{error}\nCould not measure the shared pool: {problem}") from error
        lines = "\n".join("  " + describe_pool_use(item) for item in largest_pool_use(usage))
        raise RuntimeError(f"{error}\nLargest users of the shared pool:\n{lines}") from error


def own_disk(size):
    """Incus device overrides that give a box its own fixed-size disk in raft-disks.

    The full root device is spelled out because `incus copy` of a snapshot whose
    root comes from the profile adds an override as a whole new device.
    """
    return [
        "-d",
        "root,type=disk",
        "-d",
        "root,path=/",
        "-d",
        f"root,pool={BOX_DISK_POOL}",
        "-d",
        f"root,size={size}",
    ]


def create_box(location, name, setup, *arguments, expires_on_init=False, rollback=False):
    """Run allocation and startup under the lifecycle lock, returning the new handle."""
    handle = f"{location}:{name}"
    start = 'incus --project raft start "$name"'
    if not expires_on_init:
        start += (
            ' && incus --project raft config set "$name" '
            'user.raft.expires="$(( $(date +%s) + lifetime ))"'
        )
        if rollback:
            # Roll back only the VM initialized above, while still holding the host lock.
            start += ' || { status=$?; incus --project raft delete "$name" --force || true; exit "$status"; }'
    try:
        admission(location, setup + "; " + start, *arguments)
    except KeyboardInterrupt:
        if rollback:
            print(f"VM creation handle: {handle}", file=sys.stderr)
        raise
    except (OSError, RuntimeError) as error:
        if rollback:
            # SSH can fail before the controller receives the rollback result.
            raise RuntimeError(f"{error}\nVM creation handle: {handle}") from error
        raise
    return handle


def new(args, *, run_id=None, on_allocate=None):
    box_fields = box_note(args)
    # Sizes are filled here only for boxes from the image; a box from a snapshot
    # keeps the snapshot's CPU, RAM and disk unless a flag overrides them.
    from_config = apply_new_defaults(args)
    source = None
    vm = getattr(args, "vm", False)
    if args.template:
        handle, separator, snapshot = args.template.partition("/")
        if not separator:
            raise ValueError("Use --from LOCATION:BOX/SNAPSHOT")
        location, original = parse_handle(handle)
        snapshot_name(snapshot)
        if args.location is not None and args.location != location:
            raise ValueError("Snapshot templates must stay on their source host")
        args.location = location
        original_box = instance(location, original)
        vm = original_box["type"] == VM
        source = original + "/" + snapshot
    if source is None:
        source = settings(args.location).get("vmImage" if vm else "image", "")
        valid_image = isinstance(source, str) and re.fullmatch(r"[a-f0-9]{64}", source)
        if vm and not valid_image:
            raise ValueError(
                f"{args.location} has no pinned VM image. Run raft host vm-image {args.location} first."
            )
        if not valid_image:
            raise ValueError(
                "Build an image and configure its full immutable fingerprint before creating boxes"
            )
    # Validate the size before any host work; a VM rejects fractional CPUs.
    sizes = config_flags(sizing(args, vm=vm))
    disk = args.disk or (box_disk(original_box) if args.template else "shared")
    note = settings(args.location).get("note")
    if note:
        # Stderr keeps stdout limited to the handle for scripts.
        print(f"{args.location} note: {note}", file=sys.stderr)
    require_note(args.location, box_fields, "new")
    name = "rf-" + uuid.uuid4().hex[:16]
    if on_allocate is not None:
        on_allocate(args.location, name)
    return create_box(
        args.location,
        name,
        (raft_run.creation_guard(run_id) if run_id else "")
        + (CHECK_WORKER if args.disposable else "")
        + (KVM_CHECK if vm else "")
        + fits_host(args)
        + disk_space(args, disk)
        # Plain boxes from the image stay off raft-disks and skip the check.
        + (
            reserve_box_disk(
                args.location,
                args.disk,
                source if args.template else "image:" + source,
                # A refusal of a configured disk says where the size came from.
                disk_origin(args.disk) if "disk" in from_config else "",
                vm=vm,
            )
            if args.disk or args.template
            else ""
        )
        + 'lifetime="$1"; name="$2"; note="$3"; shift 3\n'
        + shared_cpus(args, "-c")
        + READ_NOTE_POLICY
        + CHECK_NOTE
        # Always set the note, so a box created from a snapshot never inherits the
        # source note. The host checks the same value it writes.
        + '\n"$@" -c user.raft.note="$note"'
        + (' -c user.raft.expires="$(( $(date +%s) + lifetime ))"' if run_id else ""),
        str(args.ttl),
        name,
        json.dumps(box_fields) if box_fields else "",
        "incus",
        "--project",
        PROJECT,
        "copy" if args.template else "init",
        *(["--vm"] if vm and not args.template else []),
        source,
        name,
        "-c",
        "user.raft=true",
        *([] if run_id else ["-c", "user.raft.expires="]),
        *(["-c", f"user.raft.run={run_id}"] if run_id else []),
        "-c",
        "user.raft.stopped-at=",
        "-c",
        f"user.raft.disposable={'true' if args.disposable else 'false'}",
        "-c",
        "volatile.eth0.hwaddr=",
        *sizes,
        # Without --disk, init uses the profile's shared pool and copy keeps the
        # snapshot's disk: the shared pool or an own disk of the same size. Copies
        # within either pool are snapshots that share the source's blocks.
        *(own_disk(args.disk) if args.disk else []),
        expires_on_init=bool(run_id),
        rollback=vm and not run_id,
    )


def execute(location, name, command, *, capture=False, cwd="/workspace", stdin=subprocess.DEVNULL):
    return remote(
        location, ["exec", name, "--cwd", cwd, "--", *command], capture=capture, stdin=stdin
    )


def transfer_tree(args, location, name):
    worker = Path(raft_files.__file__).read_text()
    with tempfile.TemporaryFile() as archive:
        if args.action == "upload":
            raft_files.pack_directory(args.source, archive, include=getattr(args, "include", None))
            size = archive.tell()
            archive.seek(0)
            response = remote(
                location,
                [
                    "exec",
                    name,
                    "--",
                    "python3",
                    "-c",
                    worker,
                    "unpack",
                    args.destination,
                    "--size",
                    str(size),
                ],
                stdin=archive,
            )
        else:
            response = remote(
                location,
                ["exec", name, "--", "python3", "-c", worker, "pack", args.source],
                stdout=archive,
            )
            if response.returncode == 0:
                size = archive.tell()
                archive.seek(0)
                raft_files.unpack_directory(archive, args.destination, size)
        if response.returncode:
            raise RuntimeError(response.stderr.decode(errors="replace").strip())
    return 0


def transfer(args, location, name):
    if args.recursive:
        return transfer_tree(args, location, name)
    # Stream file descriptors rather than buffering large artifacts in memory.
    if args.action == "upload":
        with Path(args.source).open("rb") as source:
            response = remote(
                location, ["file", "push", "-", name + args.destination], stdin=source
            )
    else:
        destination = Path(args.destination).resolve()
        with raft_files.download_target(destination) as target:
            response = remote(location, ["file", "pull", name + args.source, "-"], stdout=target)
            if response.returncode:
                raise RuntimeError(response.stderr.decode(errors="replace").strip())
    if response.returncode:
        raise RuntimeError(response.stderr.decode().strip())
    return 0


def backup(args, location, name):
    destination = Path(args.destination).resolve()
    if destination.exists():
        raise ValueError("Backup destination already exists; choose a new path")
    with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".raft-") as archive:
        # Some network filesystems ignore creation modes; enforce privacy before writing.
        if hasattr(os, "fchmod"):
            os.fchmod(archive.fileno(), 0o600)
            if os.fstat(archive.fileno()).st_mode & 0o077:
                raise ValueError("Backup storage must support private file permissions")
        elif os.name == "nt":
            acl = subprocess.run(
                [
                    "icacls",
                    archive.name,
                    "/inheritance:r",
                    "/grant:r",
                    f"{getpass.getuser()}:F",
                ],
                capture_output=True,
                text=True,
            )
            if acl.returncode != 0:
                raise ValueError("Backup storage must support private file permissions")
        # Check stopped state under the same lock as export, so resume cannot race it.
        transaction(
            location,
            REQUIRE_STOPPED + 'exec incus --project raft export "$1" - --compression gzip',
            name,
            stdout=archive,
        )
        archive.flush()
        os.fsync(archive.fileno())
        # Link refuses a destination created during export; never replace another backup.
        os.link(archive.name, destination)
    print(str(destination))


def recover(args):
    box_fields = box_note(args)
    host = settings(args.location)["ssh"]
    if box_fields:
        # Without a new note the archived one applies; the host checks it after import.
        require_note(args.location, box_fields, f"recover {args.source} --location {args.location}")
    name = "rf-" + uuid.uuid4().hex[:16]
    response = subprocess.run(
        ["ssh", "-T", "-o", "BatchMode=yes", host, "mktemp /tmp/raft-recovery.XXXXXXXX"],
        capture_output=True,
        check=True,
    )
    staged = response.stdout.decode().strip()
    if not re.fullmatch(r"/tmp/raft-recovery\.[a-zA-Z0-9]{8}", staged):
        raise RuntimeError("Host returned an invalid recovery staging path")
    print("Recovery handle: " + args.location + ":" + name, file=sys.stderr, flush=True)
    try:
        # Send through SSH stdin, avoiding SCP remote-path interpretation.
        with Path(args.source).open("rb") as archive:
            subprocess.run(
                [
                    "ssh",
                    "-T",
                    "-o",
                    "BatchMode=yes",
                    host,
                    shlex.join(["sh", "-c", 'umask 077; cat > "$1"', "raft", staged]),
                ],
                stdin=archive,
                check=True,
            )
        # The archive carries the source note, known only after import. A rejected
        # note deletes the imported box inside the same locked transaction.
        transaction(
            args.location,
            # The reservation check runs first and creates nothing when it refuses.
            'pool=$(python3 -c "$3" "$1" "$4")\n'
            + READ_NOTE_POLICY
            + 'incus --project raft import "$1" "$2" --storage "$pool" '
            "-c user.raft=true -c user.raft.expires= -c user.raft.disposable=false -c user.raft.stopped-at= -c volatile.eth0.hwaddr=\n"
            'if [ -n "$5" ]; then incus --project raft config set "$2" user.raft.note="$5"; fi\n'
            'note=$(incus --project raft config get "$2" user.raft.note)\n'
            + CHECK_NOTE
            + ' || { incus --project raft delete "$2" --force; exit 1; }',
            staged,
            name,
            RECOVERY_POOL,
            args.location,
            json.dumps(box_fields) if box_fields else "",
        )
        if instance(args.location, name)["status"] != "Stopped":
            raise RuntimeError("Recovered box unexpectedly running: " + args.location + ":" + name)
        print(args.location + ":" + name)
    finally:
        subprocess.run(
            [
                "ssh",
                "-T",
                "-o",
                "BatchMode=yes",
                host,
                shlex.join(["sudo", "-n", "rm", "-f", "--", staged]),
            ],
            check=True,
        )


def address(location, name, wait=30, *, box=None):
    # Incus gives the managed NIC a stable MAC. The VM's kernel assigns its name.
    if box is None:
        box = instance(location, name)
    vm = box["type"] == VM
    mac = box["config"].get("volatile.eth0.hwaddr") if vm else None
    if vm and mac is None:
        raise ValueError("VM has no managed eth0 hardware address; check that it is running")
    command = ["ip", "-json", "addr", "show"]
    if not vm:
        command += ["dev", "eth0"]
    deadline = time.monotonic() + wait
    while True:
        response = execute(location, name, command, capture=True)
        if response.returncode == 0:
            for interface in json.loads(response.stdout):
                if vm and interface.get("address") != mac:
                    continue
                for candidate in interface["addr_info"]:
                    if candidate["family"] == "inet" and candidate["scope"] == "global":
                        return candidate["local"]
        elif not vm or time.monotonic() >= deadline:
            raise RuntimeError(response.stderr.decode().strip())
        if time.monotonic() >= deadline:
            device = "managed" if vm else "eth0"
            raise ValueError(f"Running box has no {device} IPv4 address after {wait} s")
        time.sleep(0.5)


def forward(location, name, port, local_port, box):
    ip = address(location, name, box=box)
    print(f"http://127.0.0.1:{local_port} (Ctrl+C closes the private tunnel)", flush=True)
    return os.execvp(
        "ssh",
        [
            "ssh",
            "-N",
            "-o",
            "BatchMode=yes",
            "-o",
            "ExitOnForwardFailure=yes",
            "-o",
            "ServerAliveInterval=15",
            "-L",
            f"127.0.0.1:{local_port}:{ip}:{port}",
            settings(location)["ssh"],
        ],
    )


def ttl(value):
    seconds = int(value)
    if not 60 <= seconds <= 2592000:
        raise argparse.ArgumentTypeError("TTL must be 60 seconds to 30 days")
    return seconds


def location_name(value):
    if not re.fullmatch(LOCATION_NAME, value):
        raise ValueError("Location names must use letters, digits, underscores or hyphens")
    return value


def boolean(value):
    """Parse a true or false setting, e.g. raft config set disposable true."""
    if value not in {"true", "false"}:
        raise argparse.ArgumentTypeError("Use true or false")
    return value == "true"


def shown_default(value):
    """Print a default as it is typed: true and false, not Python's True and False."""
    return json.dumps(value) if isinstance(value, bool) else value


# Options of new that ~/.config/raft/config.json can default, with their built-in
# defaults and value checks. Values go through str() first, so a configured value
# is accepted exactly when the same text passed as the flag would be. Adding a
# defaultable option means adding one entry here and keeping its flag default None.
NEW_DEFAULTS = {
    # None means the first configured location.
    "location": (None, location_name),
    "ttl": (600, ttl),
    "cpu": (DEFAULT_CPU, cpu_count),
    "memory": (DEFAULT_MEMORY, memory_size),
    "disk": ("shared", disk_size),
    # new --disposable and --persistent override it. Unlike the sizes it applies
    # to new --from too: a snapshot carries no lifecycle, new always sets one.
    "disposable": (False, boolean),
}
# A box from a snapshot keeps the snapshot's size, so these defaults, configured
# or built-in, apply only to boxes created from the image.
SIZE_DEFAULTS = {"cpu", "memory", "disk"}


def default_value(key, value):
    """Validate one configured default; errors name the file and the key."""
    if key not in NEW_DEFAULTS:
        raise ValueError(
            f"{DEFAULTS_CONFIG}: unknown key defaults.{key}; "
            "supported keys: " + ", ".join(NEW_DEFAULTS)
        )
    try:
        # JSON true and false read back as the true and false text the CLI accepts.
        return NEW_DEFAULTS[key][1](str(shown_default(value)))
    except (ValueError, argparse.ArgumentTypeError) as error:
        raise ValueError(
            f"{DEFAULTS_CONFIG}: defaults.{key}={value!r} is invalid: {error}"
        ) from None


def configured_defaults(unchecked=None):
    """Return the validated defaults from config.json; a missing file means none.

    The unchecked key is returned as stored, so `raft config set/unset KEY` can
    repair a file whose only problem is that key.
    """
    if not DEFAULTS_CONFIG.exists():
        return {}
    try:
        document = json.loads(DEFAULTS_CONFIG.read_text())
    except json.JSONDecodeError as error:
        raise ValueError(f"{DEFAULTS_CONFIG}: invalid JSON: {error}") from None
    if (
        not isinstance(document, dict)
        or set(document) - {"defaults"}
        or not isinstance(document.get("defaults", {}), dict)
    ):
        raise ValueError(f'{DEFAULTS_CONFIG}: expected {{"defaults": {{"KEY": VALUE, ...}}}}')
    return {
        key: value if key == unchecked else default_value(key, value)
        for key, value in document.get("defaults", {}).items()
    }


def default_location(configured):
    """Resolve the configured default with the same recovery advice for every backend."""
    if "location" not in configured:
        return next(iter(configuration()))
    if configured["location"] in configuration():
        return configured["location"]
    raise ValueError(
        f"{DEFAULTS_CONFIG}: defaults.location names unknown location "
        f"{configured['location']}; run raft config set location NAME or "
        "raft config unset location"
    )


def apply_new_defaults(args):
    """Fill omitted new options: explicit flag, then config.json, then the built-in default.

    Returns the keys whose value came from config.json. With --from only explicit
    flags change the size: the snapshot's CPU, RAM and disk beat any default.
    """
    configured = configured_defaults()
    used = set()
    for key, (builtin, _) in NEW_DEFAULTS.items():
        # getattr's default lets internal callers such as smoke_test omit options.
        if key == "location" or getattr(args, key, None) is not None:
            continue
        if args.template and key in SIZE_DEFAULTS:
            continue
        if key in configured:
            used.add(key)
        setattr(args, key, configured.get(key, builtin))
    if args.disk == "shared":
        if args.template:
            raise ValueError(
                "--from keeps the snapshot's disk; leave out --disk, or give --disk SIZE "
                "for an own disk of that size"
            )
        # The rest of new() spells the shared pool as no own disk.
        args.disk = None
    # A --from template fixes the location, so only plain creation takes a default.
    if args.location is None and not args.template:
        args.location = default_location(configured)
        if "location" in configured:
            used.add("location")
    return used


def effective_defaults():
    """Return each defaultable option's effective value and where it comes from."""
    configured = configured_defaults()
    report = {}
    for key, (builtin, _) in NEW_DEFAULTS.items():
        if key in configured:
            report[key] = {"value": configured[key], "source": "config"}
        else:
            value = next(iter(configuration())) if key == "location" else builtin
            report[key] = {"value": value, "source": "built-in"}
    return report


def disk_origin(size):
    """Explain a reservation refusal for an own disk that config.json chose, not a flag."""
    return (
        f"The {size} own disk comes from defaults.disk in {DEFAULTS_CONFIG}; "
        "give --disk shared or --disk SIZE, or run raft config unset disk"
    )


def set_default(key, value):
    """Set (value) or remove (None) one default in config.json and print the change."""
    if value is not None:
        value = default_value(key, value)
        if key == "location":
            settings(value)
    previous = {}

    def change(document):
        defaults = document.setdefault("defaults", {})
        previous.update(defaults)
        if value is None:
            defaults.pop(key, None)
        else:
            defaults[key] = value
        if not defaults:
            document.pop("defaults")

    edit_json(DEFAULTS_CONFIG, lambda: {"defaults": configured_defaults(key)}, change)
    before = shown_default(previous.get(key, "built-in default"))
    print(
        f"defaults.{key}: {before} -> {'built-in default' if value is None else shown_default(value)}"
    )


# GitHub releases are the one source of version truth. The release workflow
# publishes npm before it creates the GitHub release, so every version this API
# reports is already installable from both supported channels.
RELEASES_API = "https://api.github.com/repos/Microck/raft/releases"
# Matches the user agent deploy/deploy.py sends for release downloads.
USER_AGENT = "OpenAI File Downloader, XaiImageApiFetch/1.0"
# self-update --check exit status when a newer release exists, as dnf check-update uses.
UPDATE_AVAILABLE = 100
UPDATE_CHECK_INTERVAL = 24 * 3600
UPDATE_CHECK_TIMEOUT = 2


def parse_version(text):
    """Return an X.Y.Z release version, optionally v-prefixed, as a comparable tuple."""
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", text)
    if match is None:
        raise ValueError(f"Not a release version: {text}")
    return tuple(int(part) for part in match.groups())


def release_version(value):
    """Parser type for self-update --version; returns the version without its v."""
    parse_version(value)
    return value.removeprefix("v")


def fetch(url, timeout):
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"}
    )
    return urllib.request.urlopen(request, timeout=timeout)


def release(api, version=None, timeout=30):
    """Return GitHub metadata for the latest release, or for release vVERSION."""
    try:
        with fetch(f"{api}/tags/v{version}" if version else api + "/latest", timeout) as response:
            metadata = json.load(response)
    except urllib.error.HTTPError as error:
        if version and error.code == 404:
            raise ValueError(f"No published Raft release v{version}") from error
        raise
    metadata["version"] = metadata["tag_name"].removeprefix("v")
    parse_version(metadata["version"])
    return metadata


def update_message(latest):
    return f"raft {latest} is available (you have {__version__}). Run: raft self-update"


def update_cache():
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "raft/update.json"


def save_update_check():
    """Record a release check. A torn write only makes the next command check again."""
    path = update_cache()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"checkedAt": time.time()}))
    except OSError:
        pass


def update_check(action, api=RELEASES_API):
    """Start the passive release check for a command; the returned function prints its notice.

    At most once per UPDATE_CHECK_INTERVAL, a background thread asks GitHub for
    the latest release while the command runs, and only that command can print
    the notice, so a controller sees it at most once per interval. The notice is
    one stderr line, so stdout stays parseable. It never installs anything, and
    network, thread or cache failures stay silent. RAFT_NO_UPDATE_CHECK=1
    disables it.
    """
    if action == "self-update" or os.environ.get("RAFT_NO_UPDATE_CHECK"):
        return lambda: None
    try:
        checked = float(json.loads(update_cache().read_text())["checkedAt"])
    except (OSError, ValueError, KeyError, TypeError):
        checked = 0
    # A timestamp in the future, e.g. after a clock change, counts as stale.
    if 0 <= time.time() - checked < UPDATE_CHECK_INTERVAL:
        return lambda: None
    # Record the attempt first: an offline controller then waits for at most one
    # timeout per interval instead of one per command.
    save_update_check()
    found = {}

    def check():
        try:
            found["latest"] = release(api, timeout=UPDATE_CHECK_TIMEOUT)["version"]
        except Exception:
            # A best-effort notice must not print tracebacks or fail commands.
            pass

    thread = threading.Thread(target=check, daemon=True)
    try:
        thread.start()
    except RuntimeError:
        # The runtime could not create the thread; skip this interval's notice.
        return lambda: None

    def notice():
        # Commands usually outlast the request; otherwise wait a bounded time.
        thread.join(UPDATE_CHECK_TIMEOUT)
        latest = found.get("latest")
        if latest is not None and parse_version(latest) > parse_version(__version__):
            print(update_message(latest), file=sys.stderr)

    return notice


def install_channel(source, prefix):
    """Return (channel, root) for the installation holding source, the resolved raft.py.

    self-update manages npm global installs and uv tools. Any other layout raises
    ValueError with instructions, so an update never moves to another channel.
    """
    package = source.parent
    if (package / ".git").exists():
        raise ValueError(
            f"raft runs from the source checkout {package}; update it with "
            "`git fetch --tags && git checkout vX.Y.Z` and `uv sync --locked`"
        )
    # A global install puts the package at PREFIX/lib/node_modules/@microck/raft and
    # links PREFIX/bin/raft to bin/raft.js (or raft.py). Project-local node_modules have no such link.
    if package.parts[-4:] == ("lib", "node_modules", "@microck", "raft"):
        npm_prefix = package.parents[3]
        if (npm_prefix / "bin/raft").resolve() in {source, (package / "bin/raft.js").resolve()}:
            return "npm", npm_prefix
    if os.name == "nt" and package.parts[-3:] == ("node_modules", "@microck", "raft"):
        npm_prefix = package.parents[2]
        if (npm_prefix / "raft.cmd").is_file():
            return "npm", npm_prefix
    # uv names each tool environment after its package and leaves a receipt in it.
    # Editable installs keep raft.py outside the environment and are excluded.
    if prefix.name == "raft" and (prefix / "uv-receipt.toml").exists():
        if source.is_relative_to(prefix):
            return "uv", prefix
    raise ValueError(
        f"self-update manages npm global installs and uv tools; {source} is neither. "
        "Reinstall with the tool you used, from a release verified against its SHA256SUMS: "
        "https://github.com/Microck/raft/releases"
    )


def verified_wheel(metadata, directory):
    """Download the release wheel and check it against the release SHA256SUMS."""
    name = f"raft-{metadata['version']}-py3-none-any.whl"
    assets = {asset["name"]: asset["browser_download_url"] for asset in metadata["assets"]}
    for asset in [name, "SHA256SUMS"]:
        if asset not in assets:
            raise ValueError(
                f"Release {metadata['tag_name']} has no {asset}; nothing was installed"
            )
        with fetch(assets[asset], 60) as response, (directory / asset).open("wb") as file:
            shutil.copyfileobj(response, file)
    expected = [
        line.split()[0]
        for line in (directory / "SHA256SUMS").read_text().splitlines()
        if line.split()[1:] == [name]
    ]
    with (directory / name).open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    if expected != [digest]:
        raise ValueError(f"{name} does not match the release SHA256SUMS; nothing was installed")
    return directory / name


def self_update(args, api=RELEASES_API):
    """Install the latest or the requested release through the channel that installed raft."""
    if args.check:
        latest = release(api)["version"]
        save_update_check()
        if parse_version(latest) > parse_version(__version__):
            print(update_message(latest))
            return UPDATE_AVAILABLE
        print(f"raft {__version__} is up to date (latest release: {latest})")
        return 0
    if args.version is not None and parse_version(args.version) == parse_version(__version__):
        print(f"raft {__version__} is already installed")
        return 0
    # Refuse unmanaged layouts before any download.
    channel, root = install_channel(Path(__file__).resolve(), Path(sys.prefix).resolve())
    tool = shutil.which(channel)
    if tool is None:
        raise ValueError(f"{channel} installed raft but is not on PATH")
    metadata = release(api, args.version)
    target = metadata["version"]
    # Without --version, never downgrade a build that is newer than the latest release.
    if args.version is None and parse_version(target) <= parse_version(__version__):
        print(f"raft {__version__} is up to date (latest release: {target})")
        return 0
    # Installer output goes to stderr; stdout carries only the result below.
    if channel == "npm":
        # An explicit prefix keeps the update in this install even when another
        # Node.js installation provides npm. The registry checks package integrity.
        subprocess.run(
            [tool, "install", "--global", "--prefix", str(root), f"@microck/raft@{target}"],
            stdout=sys.stderr,
            check=True,
        )
    else:
        tools = subprocess.run([tool, "tool", "dir"], capture_output=True, text=True, check=True)
        if Path(tools.stdout.strip()).resolve() != root.parent:
            raise ValueError(
                f"uv now installs tools in {tools.stdout.strip()}, not {root.parent}; "
                "set UV_TOOL_DIR to the original directory, then retry"
            )
        with tempfile.TemporaryDirectory(prefix="raft-update-") as work:
            wheel = verified_wheel(metadata, Path(work))
            print(f"Verified {wheel.name} against the release SHA256SUMS", file=sys.stderr)
            subprocess.run(
                [tool, "tool", "install", "--force", str(wheel)], stdout=sys.stderr, check=True
            )
    executable = root / ("raft.cmd" if channel == "npm" and os.name == "nt" else "bin/raft")
    installed = subprocess.run(
        [str(executable), "--version"], capture_output=True, text=True, check=True
    )
    if installed.stdout.strip() != target:
        raise RuntimeError(f"{channel} installed {installed.stdout.strip()}, not {target}")
    print(f"raft {__version__} -> {target}")
    print("Release notes: " + metadata["html_url"])
    print(
        "Hosts were not changed. Run `raft doctor`: if a host's worker differs from this CLI, "
        f"redeploy that host from release {metadata['tag_name']}. "
        f"`raft host add` now imports {metadata['tag_name']} images by default."
    )
    return 0


def note_options(command):
    """Add the box note template flags shared by new, note, fork and recover."""
    command.add_argument(
        "--purpose", help="Box note: what the box is for, e.g. 'Integration tests for PR 42'"
    )
    command.add_argument(
        "--owner", help="Box note: who uses the box, e.g. 'codex session in ~/work/app'"
    )
    command.add_argument(
        "--next", help="Box note: what happens next, e.g. 'Destroy after the tests pass'"
    )


def low_disk_option(command):
    command.add_argument(
        "--allow-low-disk",
        action="store_true",
        help="Start the box even with less than 5 GiB free in the shared pool or on its host disk",
    )


def creation_options(command, *, lifecycle=True):
    command.add_argument("--location", default=None)
    # Omitted options take ~/.config/raft/config.json defaults, then NEW_DEFAULTS.
    # With --from, every omitted size comes from the snapshot instead of a default.
    if lifecycle:
        command.add_argument(
            "--ttl", type=ttl, help="Lifetime in seconds, 60 to 2592000 (default: config, else 600)"
        )
    command.add_argument(
        "--cpu",
        type=cpu_count,
        help="CPU limit: whole, a fraction such as 0.5, or shared to use idle host CPUs at low "
        f"priority (default: config, else {DEFAULT_CPU}; with --from, the snapshot's)",
    )
    command.add_argument(
        "--memory",
        type=memory_size,
        help="RAM limit, e.g. 16GiB or 512MiB "
        f"(default: config, else {DEFAULT_MEMORY}; with --from, the snapshot's)",
    )
    command.add_argument(
        "--disk",
        type=disk_size,
        metavar="SIZE",
        help="Give the box its own disk of SIZE, e.g. 20GiB, that it cannot grow past, "
        "or shared for the shared pool "
        "(default: config, else shared; with --from, the snapshot's disk)",
    )
    low_disk_option(command)
    if lifecycle:
        policy = command.add_mutually_exclusive_group()
        policy.add_argument(
            "--disposable",
            dest="disposable",
            action="store_const",
            const=True,
            help="Delete on stop or expiry (default: config, else persistent)",
        )
        policy.add_argument(
            "--persistent",
            dest="disposable",
            action="store_const",
            const=False,
            help="Keep the disk on stop or expiry, despite a disposable default",
        )
    source = command.add_mutually_exclusive_group()
    source.add_argument(
        "--vm",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Boot a virtual machine from the location's pinned VM image",
    )
    source.add_argument(
        "--from",
        dest="template",
        metavar="LOCATION:BOX/SNAPSHOT",
        help="Copy a named snapshot on its source host, including filesystem secrets",
    )
    note_options(command)


def parser():
    cli = raft_output.Parser(description=__doc__)
    cli.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Emit JSONL data, byte-stream, error and exit events; use before the command",
    )
    cli.add_argument("--version", action="version", version=__version__)
    commands = cli.add_subparsers(dest="action", required=True)
    complete = commands.add_parser("completions", help="Print parser-driven shell completion setup")
    complete.add_argument("shell", choices=["bash", "zsh", "fish"])
    query = commands.add_parser("_complete")
    query.add_argument("words", nargs=argparse.REMAINDER)
    create = commands.add_parser(
        "new",
        help="Create a workspace and print its location-qualified handle",
        description="Create from the pinned image or a same-host named snapshot. "
        "Prints the handle before guest services are necessarily ready. "
        "Inspect config for defaults and required notes, and capacity for host resources. "
        "Disposable boxes are deleted on stop or expiry; persistent disks remain subject to host retention.",
    )
    creation_options(create)
    run = commands.add_parser("run", help="Run a command in a temporary CI box and clean up")
    creation_options(run, lifecycle=False)
    raft_run.add_options(run)
    commands.add_parser("locations", help="List configured locations and their notes")
    raft_mcp.add_options(commands)
    defaults = commands.add_parser(
        "config", help="Show defaults for new and each location's note policy, or change defaults"
    )
    defaults.add_argument("--location", help="Read policy only from this configured host")
    default_commands = defaults.add_subparsers(dest="config_action")
    default_set = default_commands.add_parser("set", help="Set a default for new")
    default_set.add_argument("key", choices=list(NEW_DEFAULTS))
    default_set.add_argument("value")
    default_unset = default_commands.add_parser("unset", help="Restore a built-in default")
    default_unset.add_argument("key", choices=list(NEW_DEFAULTS))
    policy = commands.add_parser(
        "policy",
        help="Set a location's required box note fields and stopped-box retention",
    )
    policy.add_argument("location")
    policy.add_argument(
        "--require",
        metavar="FIELDS|none",
        help="Note fields every box must carry, e.g. purpose,owner; none stops requiring them",
    )
    policy.add_argument(
        "--delete-stopped-after",
        metavar="HOURS|never",
        help="Delete boxes stopped for HOURS, e.g. 48; never keeps them",
    )
    note = commands.add_parser("note", help="Set or clear the note of a location or a box")
    note.add_argument("target", metavar="LOCATION|BOX", help="A location name or a box handle")
    note.add_argument("text", nargs="?", help="Location guidance, e.g. 'Preferred for builds'")
    note.add_argument("--clear", action="store_true", help="Remove the note")
    note_options(note)
    plugin = commands.add_parser("plugin", help="Register trusted executable location plugins")
    plugin_commands = plugin.add_subparsers(dest="plugin_action", required=True)
    add_plugin = plugin_commands.add_parser("add", help="Check and register a plugin command")
    add_plugin.add_argument("location")
    add_plugin.add_argument("command", nargs=argparse.REMAINDER, help="-- COMMAND [ARG ...]")
    for action in ["info", "remove"]:
        management = plugin_commands.add_parser(
            action,
            help="Inspect the plugin protocol" if action == "info" else "Remove registration only",
        )
        management.add_argument("location")
    host = commands.add_parser("host", help="Onboard workspace hosts")
    host_commands = host.add_subparsers(dest="host_action", required=True)
    onboard = host_commands.add_parser(
        "add", help="Check, provision, register and smoke-test a new host location"
    )
    onboard.add_argument("location")
    onboard.add_argument(
        "--ssh", required=True, help="Key-based SSH target: user@host or an ~/.ssh/config alias"
    )
    vm_image = host_commands.add_parser("vm-image", help="Build or import and pin a VM image")
    vm_image.add_argument("location")
    vm_image.add_argument(
        "--image-archive", type=Path, help="Import a trusted Raft VM image instead of building"
    )
    source = onboard.add_mutually_exclusive_group()
    source.add_argument(
        "--image-release",
        default="v" + __version__,
        metavar="TAG",
        help="Release whose checksummed image to download (default: this CLI's version)",
    )
    source.add_argument("--image-archive", metavar="PATH", help="Import a local image archive")
    source.add_argument("--build", action="store_true", help="Build the image on the host")
    onboard.add_argument(
        "--dry-run", action="store_true", help="Check the host and print the plan; change nothing"
    )
    onboard.add_argument("--yes", action="store_true", help="Apply the plan without prompting")
    onboard.add_argument(
        "--disk-pool",
        type=gib_size,
        metavar="SIZE",
        help="Enable own box disks: set aside SIZE of host disk for them, e.g. 40GiB "
        "(default: not enabled)",
    )
    listing = commands.add_parser(
        "list",
        help="List boxes as JSONL, including ownership notes and retention deadlines",
        description="List boxes as JSONL. Read note before using a box; deleteAt is its stopped-box deletion deadline, or empty when none is due.",
    )
    listing.add_argument("--location")
    listing.add_argument(
        "--all-projects",
        action="store_true",
        help="List every Incus instance on the --location host, in any project, by name, "
        "type and state only. Fails rather than print a partial list",
    )
    report = commands.add_parser("capacity", help=ADVISORY, description=ADVISORY)
    report.add_argument("--location")
    report.add_argument("--json", action="store_true")
    report.add_argument(
        "--disk",
        action="store_true",
        help="Also measure how much of the shared pool each box holds; reads every file, "
        "so it can take minutes",
    )
    doctor_command = commands.add_parser("doctor", help="Check host services, worker and storage")
    doctor_command.add_argument("--location", help="Inspect only this configured host")
    gc = commands.add_parser(
        "gc", help="Enforce deadlines and retention, including disposable deletion"
    )
    gc.add_argument("--location")
    prune = commands.add_parser("prune", help="Preview deletion of old stopped boxes")
    prune.add_argument("--location")
    prune.add_argument("--older-than", type=int, required=True, metavar="DAYS")
    prune.add_argument("--yes", action="store_true", help="Delete the matching boxes")
    recovery = commands.add_parser("recover", help="Import a portable backup as a new stopped box")
    recovery.add_argument("source")
    recovery.add_argument("--location", required=True)
    note_options(recovery)
    update = commands.add_parser(
        "self-update", help="Upgrade this CLI to the latest or a chosen release"
    )
    target = update.add_mutually_exclusive_group()
    target.add_argument(
        "--check",
        action="store_true",
        help=f"Only report whether a newer release exists; exit {UPDATE_AVAILABLE} if one does",
    )
    target.add_argument(
        "--version",
        type=release_version,
        metavar="X.Y.Z",
        help="Install this release instead of the latest, e.g. to roll back",
    )
    for action, description in {
        "info": "Read native box metadata as JSON without starting guest processes.",
        "stop": "Stop processes in a persistent box and retain its disk. Disposable boxes and their snapshots are deleted. Inspect info before stopping.",
        "resume": "Start a stopped persistent box with a new lifetime. Optional CPU and memory replace only those limits. Process memory is not restored.",
        "extend": "Reset the deadline of a running box from the host clock without restarting it. Use resume for stopped boxes.",
        "destroy": "Delete a box and all its snapshots, then confirm absence. Only destroy boxes owned by this task unless explicitly authorized.",
        "ssh": "Open a root shell through host SSH and Incus exec. This does not expose a guest SSH port.",
        "exec": "Run literal command arguments in /workspace and retain the exit status. Use an explicit shell for pipelines or expansions. Detached execution returns a job ID for status, logs and cancel.",
        "sync": "Incrementally sync source into a running guest. Matching files are replaced; guest-only files remain. Requires rsync on controller and guest. Git selects tracked and unignored files by default; --all includes ignored files. Unsafe symlinks and special files are skipped by rsync. Updates are atomic per file, not per tree.",
        "upload": "Copy a local file to an absolute guest path. Recursive transfers require a running guest and publish a new directory without merging or overwriting; escaping links and special files are rejected.",
        "download": "Copy an absolute guest path to a local file. Recursive transfers require a running guest and a new destination directory; the parent must exist. Failed downloads do not replace existing files.",
        "snapshot": "Save a named disk snapshot of a stopped persistent box. Snapshots disappear when their box is deleted, including by retention.",
        "snapshots": "List named snapshots through native Incus info.",
        "snapshot-delete": "Delete one named snapshot permanently without deleting its box.",
        "restore": "Replace disk contents from a named snapshot of a stopped box. Keep current instance configuration, resource limits and MAC address. Requires an explicitly requested rollback.",
        "fork": "Copy a stopped box on the same host, including files, secrets and note. Defaults to persistent. CPU and memory retain source limits unless overridden. Update the copy note for its new task.",
        "forward": "Open a foreground SSH tunnel bound to controller 127.0.0.1. Guest service must listen on its managed NIC or 0.0.0.0. Ctrl+C closes the tunnel.",
        "desktop": "Start the full guest desktop with Voxl (default) or noVNC and open its private foreground tunnel. Closing the tunnel leaves the desktop service running until explicitly stopped or the box stops.",
        "logs": "Print retained detached-job output, including after workspace stop or deletion. First 1 MiB retained for seven days.",
        "status": "Print retained job state, exit code, timestamps and dropped bytes as JSON, even after workspace deletion.",
        "cancel": "Stop the guest job control group. Host-retained output remains available for seven days.",
        "backup": "Export a stopped persistent box and its snapshots to a new private archive. Includes credentials. The host lifecycle lock delays expiry while exporting.",
        "usage": "Report running guest cgroup CPU and memory counters and root filesystem space as JSON. filesystemScope distinguishes shared storage from an own disk. workspaceMount covers a separate mount at /workspace, and warnings name files kept in RAM.",
    }.items():
        command = commands.add_parser(
            action, help=description.split(". ")[0], description=description
        )
        command.add_argument("box", help="Exact LOCATION:BOX handle returned by creation")
        if action in ["resume", "fork", "extend"]:
            command.add_argument(
                "--ttl", type=ttl, required=True, help="Lifetime in seconds, 60 to 2592000"
            )
        if action in ["resume", "fork"]:
            command.add_argument("--cpu", type=cpu_count)
            command.add_argument("--memory", type=memory_size)
            low_disk_option(command)
        if action == "fork":
            command.add_argument("--disposable", action="store_true")
            note_options(command)
        if action == "exec":
            command.add_argument("--detach", action="store_true")
            command.add_argument("command", nargs=argparse.REMAINDER)
        if action == "sync":
            command.add_argument("source")
            command.add_argument("destination")
            command.add_argument(
                "--all",
                action="store_true",
                help="Include ignored and hidden files; inspect for secrets first",
            )
            command.add_argument(
                "--dry-run", action="store_true", help="Report changes without writing guest files"
            )
        if action in ["upload", "download"]:
            command.add_argument("source")
            command.add_argument("destination")
            command.add_argument("--recursive", action="store_true")
        if action in ["snapshot", "restore", "snapshot-delete"]:
            command.add_argument("name")
        if action in ["logs", "status", "cancel"]:
            command.add_argument("job")
        if action == "backup":
            command.add_argument("destination")
        if action == "forward":
            command.add_argument("--remote", type=int, required=True)
            command.add_argument("--local", type=int, required=True)
        if action == "desktop":
            command.add_argument("--local", type=int, default=6080)
            command.add_argument(
                "--backend",
                choices=["voxl", "novnc"],
                default="voxl",
                help="Desktop streamer (default: voxl); novnc uses /vnc.html",
            )
    return cli


def plugin_management(args):
    """Registration never installs dependencies or removes provider resources."""
    location_name(args.location)
    if args.plugin_action == "add":
        command = args.command[1:] if args.command[:1] == ["--"] else args.command
        entry = {"plugin": command}
        raft_plugins.validate(entry)
        executable = shutil.which(command[0])
        if executable is None:
            raise ValueError(f"Plugin executable not found: {command[0]}")
        # Preserve virtualenv interpreter symlinks; resolving them drops their dependencies.
        entry["plugin"] = [str(Path(executable).absolute()), *command[1:]]

        def register(inventory):
            if args.location in inventory:
                raise ValueError(f"Location {args.location} is already configured")
            raft_plugins.describe(args.location, entry)
            inventory[args.location] = entry

        edit_configuration(register)
        print(f"Registered plugin location {args.location}")
        return 0
    entry = settings(args.location)
    if "plugin" not in entry:
        raise ValueError(f"{args.location} is not a plugin location")
    if args.plugin_action == "info":
        raft_output.data(raft_plugins.describe(args.location, entry), indent=2)
    else:

        def unregister(inventory):
            if "plugin" not in inventory.get(args.location, {}):
                raise ValueError(f"{args.location} is no longer a plugin location")
            del inventory[args.location]

        edit_configuration(unregister)
        print(f"Removed plugin registration {args.location}; provider resources were not changed")
    return 0


def creation_location(args):
    """Choose the backend before any Incus-specific creation or CI work."""
    location = args.location
    template = getattr(args, "template", None)
    if template:
        handle, separator, snapshot = template.partition("/")
        if not separator or not snapshot:
            raise ValueError("Use --from LOCATION:BOX/SNAPSHOT")
        source, _ = parse_handle(handle)
        if location is not None and location != source:
            raise ValueError("Snapshot templates must stay on their source location")
        location = source
    if location is None:
        location = default_location(configured_defaults())
    entry = settings(location)
    return location, entry


def plugin_defaults(args):
    """Honor explicit and configured defaults without imposing Incus image sizing."""
    configured = configured_defaults()
    for key, (builtin, _) in NEW_DEFAULTS.items():
        if key == "location" or getattr(args, key, None) is not None:
            continue
        if args.template and key in SIZE_DEFAULTS:
            continue
        setattr(args, key, configured.get(key, None if key in SIZE_DEFAULTS else builtin))


def dispatch(args):
    if getattr(args, "json_output", False) and args.action in {"ssh", "forward", "desktop"}:
        raise ValueError("JSON mode does not support interactive shells or foreground tunnels")
    if args.action == "mcp":
        if getattr(args, "json_output", False) and args.mcp_action is None:
            raise ValueError("The MCP server owns stdout; run raft mcp without --json")
        if args.location is not None:
            settings(args.location)
        return raft_mcp.main(args, version=__version__, script=Path(__file__).resolve())
    if args.action == "completions":
        print(raft_output.completions(args.shell), end="")
        return 0
    if args.action == "plugin":
        return plugin_management(args)
    if args.action == "self-update":
        return self_update(args)
    if args.action in ["new", "recover"]:
        location, entry = creation_location(args)
        if "plugin" in entry:
            box_note(args)
            if args.action == "new":
                plugin_defaults(args)
                if entry.get("note"):
                    print(f"{location} note: {entry['note']}", file=sys.stderr)
            return raft_plugins.run(location, entry, args)
    if args.action == "run":
        return raft_run.run(args, sys.modules[__name__])
    if args.action == "recover":
        recover(args)
        return 0
    if args.action == "new":
        print(new(args))
        return 0
    if args.action == "host":
        if args.host_action == "vm-image":
            host_vm_image(args)
        else:
            host_add(args)
        return 0
    if args.action == "config":
        if args.config_action is None:
            report = {"file": str(DEFAULTS_CONFIG), "defaults": effective_defaults(), "policy": {}}
            locations = [args.location] if args.location else configuration()
            errors = {}
            for location in locations:
                if "plugin" in settings(location):
                    report["policy"][location] = None
                    continue
                try:
                    report["policy"][location] = host_policy(location)
                except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
                    errors[location] = str(error)
            if errors:
                report["errors"] = errors
                if args.json_output:
                    for location, message in errors.items():
                        raft_output.error("operation", f"{location}: {message}")
            raft_output.data(report, indent=2)
            return int(bool(errors))
        else:
            if args.location:
                raise ValueError(
                    "--location selects a host policy report; defaults are controller-wide"
                )
            set_default(args.key, args.value if args.config_action == "set" else None)
        return 0
    if args.action == "policy":
        entry = settings(args.location)
        if "plugin" in entry:
            return raft_plugins.run(args.location, entry, args)
        change_policy(args)
        return 0
    if args.action == "note":
        fields = box_note(args)
        # Location names cannot contain ":", so a colon always means a box handle.
        if ":" not in args.target:
            if fields is not None:
                raise ValueError("--purpose, --owner and --next describe boxes; pass a box handle")
            if args.clear == (args.text is not None):
                raise ValueError("Give the location note TEXT or --clear")
            set_note(args.target, None if args.clear else args.text)
            return 0
        if args.text is not None:
            raise ValueError("Describe boxes with --purpose, --owner and --next")
        if args.clear == (fields is not None):
            raise ValueError("Give --purpose (with optional --owner and --next) or --clear")
        location, name = parse_handle(args.target)
        entry = settings(location)
        if "plugin" in entry:
            return raft_plugins.run(location, entry, args)
        instance(location, name)
        require_note(
            location,
            fields,
            f"note {args.target}",
            " Clearing would leave the box without them." if args.clear else "",
        )
        # Each call replaces the whole note; an empty value removes the key.
        transaction(
            location,
            'note="$2"\n'
            + READ_NOTE_POLICY
            + CHECK_NOTE
            + '\nincus --project raft config set "$1" user.raft.note="$note"',
            name,
            "" if args.clear else json.dumps(fields),
        )
        return 0
    if args.action == "locations":
        for index, (location, entry) in enumerate(configuration().items()):
            record = {"location": location, "default": index == 0, "note": entry.get("note", "")}
            raft_output.data(record)
        return 0
    if args.action in ["list", "capacity", "doctor", "gc", "prune"]:
        if args.action == "prune" and args.older_than < 1:
            raise ValueError("Retention must be at least one day")
        locations = configuration()
        if getattr(args, "location", None):
            locations = [args.location]
        failed = False
        for location in locations:
            try:
                entry = settings(location)
                if "plugin" in entry:
                    # Plugins cannot say whether their list covers the whole provider.
                    if getattr(args, "all_projects", False):
                        raise ValueError(
                            f"{location} is a plugin location; --all-projects requires Incus"
                        )
                    result = raft_plugins.run(location, entry, args)
                    if result:
                        if result in {130, 143} or args.action not in {
                            "list",
                            "capacity",
                            "doctor",
                        }:
                            return result
                        raise RuntimeError(
                            f"{location}: plugin inspection failed with status {result}"
                        )
                    continue
                if args.action == "capacity":
                    report = host_capacity(location, args.disk)
                    if args.json or args.json_output:
                        raft_output.data(report)
                    else:
                        print_capacity(report)
                elif args.action in ["gc", "prune"]:
                    worker = ["sudo", "-n", "/usr/local/lib/raft/expire"]
                    if args.action == "prune":
                        worker += ["--prune-days", str(args.older_than)]
                        if args.yes:
                            worker += ["--yes"]
                    if args.action == "prune":
                        output = transaction(
                            location,
                            CHECK_WORKER + 'exec /usr/local/lib/raft/expire-worker "$@"',
                            *worker[3:],
                        )
                    else:
                        response = subprocess.run(
                            [
                                "ssh",
                                "-T",
                                "-o",
                                "BatchMode=yes",
                                settings(location)["ssh"],
                                shlex.join(worker),
                            ],
                            capture_output=True,
                            text=True,
                        )
                        if response.returncode:
                            raise RuntimeError(response.stderr.strip())
                        output = response.stdout
                    if args.action == "prune":
                        for line in output.splitlines():
                            record = json.loads(line)
                            record["box"] = location + ":" + record["box"]
                            raft_output.data(record)
                    else:
                        print(output, end="")
                elif args.action == "doctor":
                    doctor(location)
                elif args.all_projects:
                    for record in host_instances(location):
                        raft_output.data(record)
                else:
                    policy, boxes = host_inventory(location)
                    for box in boxes:
                        deletion = delete_at(box, policy)
                        raft_output.data(
                            {
                                "box": location + ":" + box["name"],
                                "state": box["status"],
                                "stopAt": box["config"].get("user.raft.expires", ""),
                                "deleteAt": "" if deletion is None else str(deletion),
                                "disk": box_disk(box),
                                "note": read_box_note(box),
                            }
                        )
            except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
                if args.action not in {"list", "capacity", "doctor"}:
                    raise
                failed = True
                raft_output.data({"location": location, "error": str(error)})
                if args.json_output:
                    raft_output.error("operation", f"{location}: {error}")
                else:
                    print(f"{location}: {error}", file=sys.stderr)
        return int(failed)
    if args.action in {"logs", "status", "cancel"}:
        location, name = parse_handle(args.box)
        entry = settings(location)
        if "plugin" in entry:
            return raft_plugins.run(location, entry, args)
        if not re.fullmatch(r"rfcmd-[a-f0-9]{32}", args.job):
            raise ValueError("Use the job ID returned by exec --detach")
        command = shlex.join(
            [
                "sudo",
                "-n",
                "python3",
                "-c",
                Path(raft_jobs.__file__).read_text(),
                args.action,
                name,
                args.job,
            ]
        )
        response = subprocess.run(
            [
                "ssh",
                "-T",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=10",
                settings(location)["ssh"],
                command,
            ],
            capture_output=True,
        )
        if response.returncode:
            raise RuntimeError(response.stderr.decode(errors="replace").strip())
        if args.action == "status":
            record = json.loads(response.stdout)
            record["box"] = args.box
            raft_output.data(record)
        else:
            sys.stdout.buffer.write(response.stdout)
        return 0
    # Only fork accepts note flags here; check them before contacting the host.
    fields = box_note(args)
    location, name = parse_handle(args.box)
    entry = settings(location)
    if "plugin" in entry:
        return raft_plugins.run(location, entry, args)
    box = instance(location, name)
    if args.action == "info":
        raft_output.data(box, indent=2)
    elif args.action == "backup":
        backup(args, location, name)
    elif args.action == "usage":
        # Resource counters require a running guest; info remains metadata-only.
        response = execute(
            location, name, ["python3", "-c", USAGE, box["type"], "/", "/workspace"], capture=True
        )
        if response.returncode:
            raise RuntimeError(response.stderr.decode().strip())
        usage = json.loads(response.stdout)
        disk = box_disk(box)
        if box["type"] == VM and disk == "shared":
            usage["filesystemScope"] = "VM guest filesystem on the shared Raft pool"
        else:
            usage["filesystemScope"] = (
                "shared Raft pool, not per-box usage"
                if disk == "shared"
                else f"own {disk} box disk"
            )
        usage["warnings"] = memory_file_warnings(usage["memoryFilesystems"])
        raft_output.data(usage)
    elif args.action == "destroy":
        incus(location, "delete", name, "--force", locked=True)
        if any(item["name"] == name for item in inventory(location)):
            raise RuntimeError("Deletion was not confirmed")
        print("Destroyed " + args.box)
    elif args.action == "stop":
        transaction(
            location,
            'disposable=$(incus --project raft config get "$1" user.raft.disposable); '
            'if [ "$disposable" = true ]; then incus --project raft delete "$1" --force; '
            'else incus --project raft stop "$1" --timeout 30; '
            'incus --project raft config unset "$1" user.raft.expires; '
            'incus --project raft config set "$1" user.raft.stopped-at="$(date +%s)"; fi',
            name,
        )
    elif args.action == "resume":
        overrides = sizing(args, vm=box["type"] == VM)
        admission(
            location,
            REQUIRE_STOPPED
            + (KVM_CHECK if box["type"] == VM else "")
            + fits_host(args)
            + disk_space(args, box_disk(box))
            + 'name="$1"; lifetime="$2"; shift 2\n'
            + shared_cpus(args)
            + 'if [ "$#" -gt 0 ]; then incus --project raft config set "$name" "$@"; fi; '
            'incus --project raft start "$name"; '
            'incus --project raft config set "$name" user.raft.stopped-at=; '
            'incus --project raft config set "$name" user.raft.expires="$(( $(date +%s) + lifetime ))"',
            name,
            str(args.ttl),
            *overrides,
        )
    elif args.action == "extend":
        transaction(
            location,
            'test "$(incus --project raft list "$1" --fast --format json | '
            'python3 -c \'import json,sys; print(next(x["status"] for x in json.load(sys.stdin) '
            'if x["name"] == sys.argv[1]))\' "$1")" = Running '
            '|| { echo "Extend requires a running box; use resume for a stopped box" >&2; exit 1; }; '
            'incus --project raft config set "$1" user.raft.expires="$(( $(date +%s) + $2 ))"',
            name,
            str(args.ttl),
        )
    elif args.action == "ssh":
        return remote(
            location,
            ["exec", name, "--cwd", "/workspace", "--", "/bin/bash", "-l"],
            capture=False,
            stdin=None,
            tty=True,
        ).returncode
    elif args.action == "exec":
        payload = args.command[1:] if args.command[:1] == ["--"] else args.command
        if not payload:
            raise ValueError("Supply a command after --")
        if args.detach:
            job = "rfcmd-" + uuid.uuid4().hex
            source = Path(raft_jobs.__file__).read_text()
            print(
                transaction(
                    location,
                    'exec python3 -c "$1" start "$2" "$3" "$4" "$1"',
                    source,
                    name,
                    job,
                    json.dumps(payload),
                ).strip()
            )
        else:
            return execute(location, name, payload, stdin=None).returncode
    elif args.action == "sync":
        return sync_source(args, location, name)
    elif args.action in ["upload", "download"]:
        guest_path = args.destination if args.action == "upload" else args.source
        if not guest_path.startswith("/"):
            raise ValueError("Guest file path must be absolute")
        return transfer(args, location, name)
    elif args.action == "snapshot":
        snapshot_name(args.name)
        print(
            transaction(
                location,
                REQUIRE_STOPPED
                + reserve_box_disk(location, None, name, vm=box["type"] == VM)
                + 'incus --project raft snapshot create "$1" "$2"',
                name,
                args.name,
            ).strip()
        )
    elif args.action == "snapshot-delete":
        snapshot_name(args.name)
        incus(location, "snapshot", "delete", name, args.name, locked=True)
    elif args.action == "snapshots":
        print(incus(location, "info", name).strip())
    elif args.action == "restore":
        snapshot_name(args.name)
        # Imported/forked snapshots carry source configuration. Restore files,
        # keeping the destination's network identity and explicitly chosen limits.
        # On raft-disks Incus swaps in a thin snapshot of the snapshot for the box's
        # volume, so a restore needs no reservation: it writes no data, and the
        # reserved total is unchanged once the old volume is removed.
        transaction(
            location,
            REQUIRE_STOPPED + 'incus --project raft snapshot restore "$1" "$2" --diskonly',
            name,
            args.name,
        )
    elif args.action == "fork":
        # Note flags replace the whole note, as with raft note; without them the
        # fork keeps the source note, which must then satisfy the host policy.
        require_note(
            location,
            fields or read_box_note(box),
            f"fork {args.box} --ttl {args.ttl}",
            "" if fields else " Forks keep the source note unless you give a new one.",
        )
        sizes = config_flags(sizing(args, vm=box["type"] == VM))
        child = "rf-" + uuid.uuid4().hex[:16]
        handle = create_box(
            location,
            child,
            (CHECK_WORKER if args.disposable else "")
            + REQUIRE_STOPPED
            + (KVM_CHECK if box["type"] == VM else "")
            + fits_host(args)
            + disk_space(args, box_disk(box))
            + reserve_box_disk(location, None, name, vm=box["type"] == VM)
            + 'name="$2"; lifetime="$3"; source="$1"; note="$4"; shift 4\n'
            + shared_cpus(args, "-c")
            # Read the source note under the lock, so the check sees what the copy keeps.
            + 'if [ -z "$note" ]; then note=$(incus --project raft config get "$source" user.raft.note); fi\n'
            + READ_NOTE_POLICY
            + CHECK_NOTE
            + '\nincus --project raft copy "$source" "$name" --instance-only "$@" -c user.raft.note="$note"',
            name,
            child,
            str(args.ttl),
            json.dumps(fields) if fields else "",
            "-c",
            "user.raft.expires=",
            "-c",
            "user.raft.stopped-at=",
            "-c",
            f"user.raft.disposable={'true' if args.disposable else 'false'}",
            "-c",
            "volatile.eth0.hwaddr=",
            *sizes,
            rollback=box["type"] == VM,
        )
        print(handle)
    elif args.action in ["forward", "desktop"]:
        port = (
            args.remote if args.action == "forward" else (6080 if args.backend == "voxl" else 6081)
        )
        if not 1 <= port <= 65535 or not 1 <= args.local <= 65535:
            raise ValueError("Ports must be between 1 and 65535")
        if args.action == "desktop":
            service = f"raft-desktop-{args.backend}"
            response = execute(location, name, ["systemctl", "start", service], capture=True)
            if response.returncode:
                raise RuntimeError(
                    response.stderr.decode().strip()
                    + f"\nInspect journalctl -u raft-desktop -u {service} in the box. "
                    "Desktop backends require an updated Raft image; create a fresh box from it."
                )
            path = "/" if args.backend == "voxl" else "/vnc.html"
            print(f"{args.backend} viewer: http://127.0.0.1:{args.local}{path}", flush=True)
        return forward(location, name, port, args.local, box)
    return 0


def memory_file_warnings(filesystems):
    """Warn when a box keeps enough files in RAM that stopping it could lose work."""
    total = sum(item["usedBytes"] for item in filesystems)
    if total < MEMORY_FILES_WARNING:
        return []
    paths = ", ".join(item["path"] for item in filesystems if item["usedBytes"] >= MIB)
    return [
        f"{total / GIB:.1f} GiB of files are in RAM ({paths}) and are lost when the box stops or "
        "reaches its deadline. Download them, copy them to disk, or extend the deadline"
    ]


def exit_status(returncode):
    """Translate Python subprocess signals into shell-compatible process statuses."""
    return 128 - returncode if returncode < 0 else returncode


def parse_cli(argv=None):
    raw = list(sys.argv[1:] if argv is None else argv)
    cli = parser()
    args = cli.parse_args(raw)
    # REMAINDER preserves shell flags even when a Windows shim consumes --.
    # Keep the existing --detach position after BOX, before the literal payload,
    # unless an explicit -- already delimited the payload.
    if args.action == "exec" and args.command[:1] == ["--detach"]:
        delimited = len(raw) > len(args.command) and raw[-len(args.command) - 1] == "--"
        if not delimited:
            args.detach = True
            args.command = args.command[1:]
    if args.action == "exec" and not (
        args.command[1:] if args.command[:1] == ["--"] else args.command
    ):
        cli.error("exec requires COMMAND [ARG ...]")
    # A whole-host list is complete or an error, so it answers for one named host.
    if args.action == "list" and args.all_projects and not args.location:
        cli.error("list --all-projects requires --location")
    return cli, args


def main():
    if sys.version_info < (3, 11, 8):
        print("raft: Python 3.11.8 or newer is required", file=sys.stderr)
        return 1
    os.umask(0o077)
    # Only root options select this mode. A payload's --json is its own argument.
    root_options = []
    for argument in sys.argv[1:]:
        if not argument.startswith("-") or argument == "--":
            break
        root_options.append(argument)
    output = raft_output.JsonOutput().start() if "--json" in root_options else None
    status = 1
    notice = None
    try:
        cli, args = parse_cli()
        if args.action == "_complete":
            words = args.words[1:] if args.words[:1] == ["--"] else args.words
            print("\n".join(raft_output.candidates(cli, words)))
            status = 0
            return status
        notice = (
            None
            if output or args.action in {"completions", "_complete", "mcp"}
            else update_check(args.action, RELEASES_API)
        )
        status = dispatch(args)
    except raft_output.UsageError as error:
        raft_output.error("usage", error)
        status = 2
    except (
        OSError,
        ValueError,
        RuntimeError,
        tarfile.TarError,
        subprocess.CalledProcessError,
    ) as error:
        raft_output.error("operation", error)
        status = 1
    except SystemExit as error:
        status = error.code if isinstance(error.code, int) else 1
    except KeyboardInterrupt:
        status = 130
    finally:
        status = exit_status(status)
        if notice and status != 130:
            notice()
        if output:
            output.finish(status)
    return status


if __name__ == "__main__":
    sys.exit(main())
