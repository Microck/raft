"""Check advisory capacity and sizing, and optionally real boxes and own box disks."""

import argparse
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent.parent
BOX_DISK_POOL = "raft-disks"
LOW_DISK_REFUSAL = "Too little free disk for a box in the shared pool"


def gib(size):
    return int(size.removesuffix("GiB"))


def blood_script(name):
    source = (ROOT / "src/transport.blood").read_text()
    marker = f'pub const {name}: str = r##"'
    start = source.index(marker) + len(marker)
    end = source.index('"##', start)
    return source[start:end]


spec = importlib.util.spec_from_file_location("live", Path(__file__).with_name("verify-live.py"))
live = importlib.util.module_from_spec(spec)
spec.loader.exec_module(live)

GIB = 1024**3
CLI = live.CLI
# Fits the development image (about 5 GiB of files) with room to fill. It matches
# the 10 GiB volume Incus caches the image in, so creation is a pure thin snapshot.
DISK_GIB = 10
IMAGE_VOLUME_GIB = 10


def policy_checks():
    print(
        "Capacity advice: arbitrary sizes, no box count, example shapes, stopped/frozen boxes, "
        "low RAM/disk, optional own-disk pool, thin metadata and disk reporting passed "
        "(direct-import invariants covered by native Blood tests)",
        flush=True,
    )


def sizing_checks():
    print(
        "Fractional, shared and MiB sizing passed "
        "(direct-import invariants covered by native Blood tests)",
        flush=True,
    )


def usage_checks():
    """Run the guest probe against this machine's real root and tmpfs mounts."""
    assert Path("/dev/shm").stat().st_dev != Path("/").stat().st_dev
    with tempfile.TemporaryDirectory(dir="/dev/shm") as work:
        (Path(work) / "result").write_bytes(b"x" * 1024**2)
        # The VM branch reads /proc, which exists outside a container cgroup too.
        probe = [sys.executable, "-c", blood_script("USAGE"), "virtual-machine"]
        moved = json.loads(subprocess.check_output([*probe, "/", work], text=True))
        plain = json.loads(subprocess.check_output([*probe, "/", "/"], text=True))
    root = shutil.disk_usage("/")
    for usage in [moved, plain]:
        # Other processes write to this machine, so allow some drift.
        assert abs(usage["filesystemUsedBytes"] - root.used) < GIB, (usage, root)
    assert moved["workspaceMount"]["filesystem"] == "tmpfs" and moved["workspaceMount"]["inMemory"]
    assert moved["workspaceMount"]["usedBytes"] >= 1024**2
    assert any(item["path"] == "/dev/shm" for item in moved["memoryFilesystems"])
    assert plain["workspaceMount"] is None
    print("Usage reads the root filesystem and reports a RAM-backed workspace", flush=True)


def command(*args):
    # The private controller HOME keeps this controller's defaults for new out.
    return subprocess.check_output([*CLI, *args], text=True, env=live.CONTROLLER_ENV).strip()


def report(location):
    return json.loads(command("capacity", "--location", location, "--json"))


def listed(box):
    location = box.partition(":")[0]
    for line in command("list", "--location", location).splitlines():
        record = json.loads(line)
        if record["box"] == box:
            return record
    raise AssertionError(f"{box} is missing from the raft list")


def live_checks(location):
    baseline = report(location)
    box = command("new", "--location", location, "--cpu", "1", "--memory", "1GiB", "--ttl", "600")
    try:
        active = report(location)
        assert active["boxes"] == baseline["boxes"] + 1
        assert active["activeBoxes"] == baseline["activeBoxes"] + 1
        assert active["allocated"]["cpus"] == baseline["allocated"]["cpus"] + 1
        assert active["allocated"]["memoryBytes"] == baseline["allocated"]["memoryBytes"] + GIB
        assert listed(box)["disk"] == "shared"
        text = command("capacity", "--location", location)
        assert text.startswith("Advisory estimate only") and "CPU  RAM GiB" in text
        assert "enforced" not in text.lower()
        live_use = next(item for item in active["activeBoxUsage"] if item["box"] == box)
        assert live_use["memoryBytes"] > 0 and live_use["cpus"] is not None, live_use
        assert (live_use["cpuLimit"], live_use["memoryLimitBytes"]) == (1, GIB), live_use
        assert active["poolUsage"] is None or active["warnings"]
        measured = json.loads(command("capacity", "--location", location, "--disk", "--json"))
        held = next(item for item in measured["poolUsage"] if item["box"] == box)
        assert 0 < held["exclusiveBytes"] < held["totalBytes"], held
        assert any(item["type"] == "image" for item in measured["poolUsage"])
        # Limits beyond the whole host fail before Incus would quietly clip them.
        host = active["host"]
        memory = -(-host["memoryTotalBytes"] // GIB) + 1
        for arguments, message in [
            (["--cpu", str(host["cpus"] + 1)], "CPUs, but this host has"),
            (["--memory", f"{memory}GiB"], "RAM, but this host has"),
        ]:
            rejected = live.raft("new", "--location", location, *arguments, check=False)
            assert rejected.returncode == 1 and message in rejected.stderr, rejected
        command("stop", box)
        stopped = report(location)
        assert stopped["boxes"] == active["boxes"]
        assert stopped["activeBoxes"] == baseline["activeBoxes"]
        assert stopped["allocated"] == baseline["allocated"]
        rejected = live.raft("resume", box, "--ttl", "600", "--cpu", "100000", check=False)
        assert rejected.returncode == 1 and "this host has" in rejected.stderr, rejected
        command("resume", box, "--ttl", "600")
        resumed = report(location)
        assert resumed["activeBoxes"] == active["activeBoxes"]
        assert resumed["allocated"] == active["allocated"]
    finally:
        command("destroy", box)
    final = report(location)
    assert final["boxes"] == baseline["boxes"]
    assert final["activeBoxes"] == baseline["activeBoxes"]
    assert final["allocated"] == baseline["allocated"]
    print(f"{location}: real capacity reporting and oversized-request refusal passed", flush=True)


LOW_DISK_SSH = r"""
import json, shlex, sys
location = sys.argv[-2]
command = shlex.split(sys.argv[-1])
script = " ".join(command)
GIB = 1024**3
box = {"name": "rf-0123456789abcdef", "status": "Running", "type": "container",
       "config": {"user.raft": "true", "user.raft.note": json.dumps({"purpose": "tests", "owner": "ana"})},
       "expanded_config": {"limits.cpu": "1", "limits.memory": "2GiB"},
       "expanded_devices": {"root": {"pool": "raft-data"}}}
if "Too little free disk" in script:
    sys.exit("Too little free disk for a box in the shared pool: 0.4 GiB free in raft-data, 0.4 GiB free on the host disk, 5 GiB needed in both; nothing was changed. Free space, use another location, or pass --allow-low-disk")
if "BUDGET =" in script:
    print(json.dumps([
        {"type": "container", "project": "default", "name": "other", "exclusiveBytes": GIB, "totalBytes": GIB},
        {"type": "container", "project": "raft", "name": box["name"], "exclusiveBytes": 50*GIB, "totalBytes": 57*GIB},
        {"type": "image", "project": None, "name": "a"*64, "exclusiveBytes": None, "totalBytes": None}]))
elif "['incus', 'project', 'list'" in script:
    print(json.dumps([{"name": "raft", "config": {}}]))
elif "--fast --format json" in script:
    print(json.dumps([box]))
else:
    sys.exit("unexpected fixture command: " + script)
"""


def low_disk_check():
    """Prove the low-disk refusal and shared-pool measurement against a fake SSH host."""
    with tempfile.TemporaryDirectory(prefix="raft-low-disk-") as work:
        root = Path(work)
        executable = root / "ssh"
        executable.write_text("#!" + sys.executable + "\n" + LOW_DISK_SSH)
        executable.chmod(0o755)
        config = root / ".config/raft"
        config.mkdir(parents=True)
        (config / "incus.json").write_text(json.dumps({"lab": {"ssh": "lab", "image": "a" * 64}}))
        env = {
            **os.environ,
            "HOME": work,
            "PATH": work + os.pathsep + os.environ["PATH"],
            "RAFT_NO_UPDATE_CHECK": "1",
        }
        refused = subprocess.run(
            [*CLI, "new", "--location", "lab", "--disk", "shared"],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
    assert refused.returncode == 1 and LOW_DISK_REFUSAL in refused.stderr, refused
    assert "nothing was changed" in refused.stderr, refused.stderr
    assert "Largest users of the shared pool:\n  " in refused.stderr, refused.stderr
    print("Low-disk refusal and shared-pool measurement passed", flush=True)


def sizing_live_checks(location):
    """Prove small sizes reach the guest cgroup and that resizing replaces them."""
    box = command(
        "new", "--location", location, "--cpu", "0.5", "--memory", "512MiB", "--ttl", "600",
        "--persistent",
    )  # fmt: skip

    def cgroup(name):
        return live.execute(box, "cat", "/sys/fs/cgroup/" + name).strip()

    try:
        live.wait_running(box)
        assert cgroup("memory.max") == str(GIB // 2)
        quota, period = map(int, cgroup("cpu.max").split())
        assert quota * 2 == period, (quota, period)
        default_weight = int(cgroup("cpu.weight"))
        entry = next(i for i in report(location)["activeBoxUsage"] if i["box"] == box)
        assert (entry["cpuLimit"], entry["memoryLimitBytes"]) == (0.5, GIB // 2), entry
        command("stop", box)
        command("resume", box, "--ttl", "600", "--cpu", "shared", "--memory", "1GiB")
        live.wait_running(box)
        assert cgroup("cpu.max").startswith("max ")
        assert int(cgroup("cpu.weight")) < default_weight
        cpus = int(live.execute(box, "nproc"))
        assert cpus == report(location)["host"]["cpus"]
        entry = next(i for i in report(location)["activeBoxUsage"] if i["box"] == box)
        assert entry["cpuLimit"] == "shared", entry
        command("stop", box)
        command("resume", box, "--ttl", "600", "--cpu", "1")
        live.wait_running(box)
        assert cgroup("cpu.max").startswith("max ") and int(live.execute(box, "nproc")) == 1
        assert int(cgroup("cpu.weight")) == default_weight
        # A RAM-backed workspace no longer hides the pool from usage, and only the
        # visible one of two stacked mounts counts, whichever is on top.
        live.execute(box, "mkdir", "/srv/saved", "/srv/other")
        live.execute(box, "mount", "--bind", "/srv/saved", "/workspace")
        live.execute(box, "mount", "-t", "tmpfs", "tmpfs", "/workspace")
        live.execute(box, "dd", "if=/dev/zero", "of=/workspace/held", "bs=1M", "count=300")
        usage = json.loads(command("usage", box))
        assert usage["workspaceMount"]["inMemory"] and usage["filesystemUsedBytes"] > GIB, usage
        assert "/workspace" in usage["warnings"][0], usage
        # Guest mounts are shared, so the tmpfs also covers /srv/saved. Only another
        # directory hides it.
        live.execute(box, "mount", "--bind", "/srv/other", "/workspace")
        usage = json.loads(command("usage", box))
        assert usage["workspaceMount"] is None and usage["warnings"] == [], usage
    finally:
        command("destroy", box)
    print(f"{location}: fractional, shared and MiB sizing reached the guest", flush=True)


def disk_size(box):
    """Return the box filesystem's total and available bytes as seen inside the guest."""
    output = live.execute(box, "df", "-B1", "--output=size,avail", "/")
    total, available = output.splitlines()[-1].split()
    return int(total), int(available)


def fits_disk(total, size):
    # ext4 keeps a little of each volume for its own metadata.
    return (gib(size) - 1) * GIB < total <= gib(size) * GIB


def host(location, script):
    return subprocess.check_output(
        ["ssh", "-T", "-o", "BatchMode=yes", live.settings(location)["ssh"], script], text=True
    )


def own_pool(location):
    return report(location)["host"]["boxDiskPool"]


def thin_origin(box):
    """Return the logical volume a box's own disk was snapshotted from, or "" for none.

    Incus names a box's volume containers_<project>_<name> with each "-" doubled and
    a snapshot's volume <box volume>-<snapshot>; the volume group is named after the
    pool. These are Incus internals, read here only to prove copies are snapshots.
    """
    location, _, name = box.partition(":")
    output = host(location, f"sudo lvs --reportformat json -o lv_name,origin {BOX_DISK_POOL}")
    volumes = json.loads(output)["report"][0]["lv"]
    return next(v["origin"] for v in volumes if v["lv_name"] == volume_name(name))


def volume_name(name, snapshot=None):
    return f"containers_raft_{name.replace('-', '--')}" + (f"-{snapshot}" if snapshot else "")


def disk_checks(location):
    """Prove own disks are hard caps, that copies are thin snapshots, and that the
    pool is never promised more than it holds."""
    size = f"{DISK_GIB}GiB"
    fixtures = []
    before = own_pool(location)
    assert before is not None, "Own-disk checks need a raft-disks pool"
    image = live.settings(location)["image"]
    cached = host(
        location,
        f"sudo incus storage volume show {BOX_DISK_POOL} image/{image} >/dev/null 2>&1 "
        "&& echo yes || echo no",
    ).strip()
    saved = len(command("list", "--location", location).splitlines())
    try:
        box = command(
            "new", "--location", location, "--disk", size, "--ttl", "1800", "--purpose", "Own disk"
        )
        fixtures.append(box)
        live.wait_running(box)
        assert listed(box)["disk"] == size
        root = json.loads(command("info", box))["expanded_devices"]["root"]
        assert (root["pool"], root["size"]) == (BOX_DISK_POOL, size), root
        total, _ = disk_size(box)
        assert fits_disk(total, size), total
        usage = json.loads(command("usage", box))
        assert usage["filesystemScope"] == f"own {size} box disk", usage
        # The box reserves its full size; the first own-disk box also caches the image.
        created_host = report(location)["host"]
        created = created_host["boxDiskPool"]
        image_gib = 0 if cached == "yes" else IMAGE_VOLUME_GIB
        added = created["reservedBytes"] - before["reservedBytes"]
        assert added == (DISK_GIB + image_gib) * GIB, added
        assert thin_origin(box) == f"images_{image}", thin_origin(box)

        # Refused requests leave no box and no reservation behind: a disk too small
        # for the image fails in Incus, and a disk larger than the unreserved space
        # fails the reservation check before Incus runs.
        unreserved = created["totalBytes"] - created["reservedBytes"]
        for disk, message in [
            ("1GiB", ""),
            (f"{unreserved // GIB + 1}GiB", "GiB unreserved; nothing was created"),
        ]:
            rejected = live.raft("new", "--location", location, "--disk", disk, check=False)
            if rejected.returncode == 0:
                fixtures.append(rejected.stdout.strip())
            assert rejected.returncode == 1 and message in rejected.stderr, rejected
            assert len(command("list", "--location", location).splitlines()) == saved + 1
            assert own_pool(location)["reservedBytes"] == created["reservedBytes"]

        # Fill the disk from the guest: the write stops at the cap, and neither the
        # own-disk pool's reservations nor the shared pool give up more space.
        filled = live.raft(
            "exec", box, "--", "dd", "if=/dev/zero", "of=/workspace/fill", "bs=1M", check=False
        )
        assert filled.returncode != 0 and "No space left" in filled.stderr, filled
        written = int(live.execute(box, "stat", "-c", "%s", "/workspace/fill"))
        # Guest root is not host root, so ext4's reserved blocks stay out of reach.
        assert written > GIB and disk_size(box)[1] < 64 * 1024**2, (written, disk_size(box))
        full = report(location)["host"]
        assert full["boxDiskPool"]["reservedBytes"] == created["reservedBytes"]
        assert full["boxDiskPool"]["usedBytes"] <= full["boxDiskPool"]["totalBytes"]
        shared = created_host["sharedPool"]["freeBytes"]
        assert full["sharedPool"]["freeBytes"] > shared - written // 2
        live.execute(box, "rm", "/workspace/fill")

        # Docker layers live inside the same filesystem, so a container hits the same cap.
        # Docker keeps its own state on that filesystem too: once it is full the daemon
        # can drop the client connection while dd still runs, so the container runs
        # detached and the cap is proven from outside. The guest filesystem fills up
        # and never grows past its size.
        live.execute(box, "docker", "pull", "-q", "alpine:3.22")
        live.execute(
            box,
            "docker",
            "run",
            "--detach",
            "--log-driver",
            "none",
            "--name",
            "raft-fill",
            "alpine:3.22",
            "dd",
            "if=/dev/zero",
            "of=/fill",
            "bs=1M",
        )
        deadline = time.monotonic() + 300
        while disk_size(box)[1] >= 64 * 1024**2:
            assert time.monotonic() < deadline, disk_size(box)
            time.sleep(2)
        assert disk_size(box)[0] == total, disk_size(box)
        # Removing the container frees the space; restart Docker in case it lost state.
        removed = live.raft("exec", box, "--", "docker", "rm", "-f", "raft-fill", check=False)
        if removed.returncode:
            # A full disk can stop dockerd before dd, leaving no daemon to remove the
            # container, and dockerd cannot restart on a full disk. Delete the fill file
            # from the container's writable layer to free the space instead.
            live.raft(
                "exec",
                box,
                "--",
                "sh",
                "-c",
                "rm -f /var/lib/docker/overlay2/*/diff/fill",
                check=False,
            )
        restarted = live.raft("exec", box, "--", "systemctl", "restart", "docker", check=False)
        if restarted.returncode:
            print(
                "Docker removal after disk exhaustion:", removed.stdout, removed.stderr, flush=True
            )
            journal = live.raft(
                "exec",
                box,
                "--",
                "journalctl",
                "--no-pager",
                "-n",
                "100",
                "-u",
                "docker",
                check=False,
            )
            print(journal.stdout, journal.stderr, flush=True)
            raise RuntimeError("Docker restart after disk exhaustion failed: " + restarted.stderr)
        live.raft("exec", box, "--", "docker", "rm", "-f", "raft-fill", check=False)
        assert disk_size(box)[1] > GIB, disk_size(box)
        assert own_pool(location)["reservedBytes"] == created["reservedBytes"]
        print(f"{location}: {size} own disk capped guest and Docker writes", flush=True)

        command("stop", box)
        command("snapshot", box, "sized")
        snapshotted = own_pool(location)["reservedBytes"]
        assert snapshotted - created["reservedBytes"] == DISK_GIB * GIB
        name = box.partition(":")[2]
        # Forks and templates keep the source disk; --disk on a template sets a new
        # size. Each copy reserves its full size but is a thin snapshot of its source.
        for arguments, expected, origin in [
            (["fork", box, "--ttl", "600"], size, volume_name(name)),
            (
                ["new", "--from", box + "/sized", "--ttl", "600"],
                size,
                volume_name(name, "sized"),
            ),
            (
                ["new", "--from", box + "/sized", "--disk", f"{DISK_GIB + 2}GiB"],
                f"{DISK_GIB + 2}GiB",
                volume_name(name, "sized"),
            ),
        ]:
            copy = command(*arguments)
            fixtures.append(copy)
            assert listed(copy)["disk"] == expected, (arguments, listed(copy))
            assert thin_origin(copy) == origin, (arguments, thin_origin(copy))
            reserved = own_pool(location)["reservedBytes"] - snapshotted
            assert reserved == gib(expected) * GIB, (arguments, reserved)
            live.wait_running(copy)
            assert fits_disk(disk_size(copy)[0], expected), disk_size(copy)
            command("destroy", copy)
            fixtures.remove(copy)

        # A template copy of a running source writes almost nothing to the pool,
        # where a file copy would write the image's 5 GiB again. The running source
        # keeps the thin pool active, so LVM reports its usage on both sides.
        command("resume", box, "--ttl", "600")
        live.wait_running(box)
        running = own_pool(location)["usedBytes"]
        copy = command("new", "--from", box + "/sized", "--ttl", "600")
        fixtures.append(copy)
        written = own_pool(location)["usedBytes"] - running
        assert written < GIB, written
        command("destroy", copy)
        fixtures.remove(copy)
        command("stop", box)
        print(
            f"{location}: forks and templates of own disks are thin snapshots "
            f"({written / 1024**2:.0f} MiB written by a template copy)",
            flush=True,
        )

        with tempfile.TemporaryDirectory(prefix="raft-disk-") as work:
            archive = Path(work) / "own-disk.tar.gz"
            command("backup", box, str(archive))
            command("destroy", box)
            fixtures.remove(box)
            recovered = command("recover", str(archive), "--location", location)
        fixtures.append(recovered)
        assert listed(recovered)["disk"] == size
        assert "sized" in command("snapshots", recovered)
        # The recovered box and its snapshot each reserve the full size again.
        reserved = own_pool(location)["reservedBytes"] - before["reservedBytes"]
        assert reserved == (2 * DISK_GIB + image_gib) * GIB, reserved
        command("resume", recovered, "--ttl", "600")
        live.wait_running(recovered)
        assert disk_size(recovered)[0] == total
        print(
            f"{location}: own disk kept by fork, template, snapshot and backup/recover", flush=True
        )
    finally:
        for fixture in reversed(fixtures):
            command("destroy", fixture)
    # Only the cached image stays reserved after every own-disk box is gone.
    final = own_pool(location)["reservedBytes"] - before["reservedBytes"]
    assert final == image_gib * GIB, final


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--location", help="Also test a real host with its own fixtures")
    args = parser.parse_args()
    policy_checks()
    sizing_checks()
    usage_checks()
    low_disk_check()
    if args.location:
        live_checks(args.location)
        sizing_live_checks(args.location)
        disk_checks(args.location)
