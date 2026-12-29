"""Verify portable recovery between real hosts using a Debian fixture or full image."""

import argparse
import importlib.util
import json
from pathlib import Path
import re
import sys
import tempfile
import time
import uuid

spec = importlib.util.spec_from_file_location(
    "verify_live", Path(__file__).with_name("verify-live.py")
)
live = importlib.util.module_from_spec(spec)
spec.loader.exec_module(live)


def parse_handle(value):
    location, separator, name = value.partition(":")
    if not separator or not name or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("Use the location-qualified handle returned by new")
    entry = live.settings(location)
    if "plugin" not in entry and not re.fullmatch(r"rf-[a-f0-9]{16}", name):
        raise ValueError("Use the location-qualified handle returned by new")
    return location, name


def inventory(location):
    return [
        box
        for box in json.loads(live.incus(location, "list", "--fast", "--format", "json"))
        if box["config"].get("user.raft") == "true"
    ]


def address(location, name, wait=30):
    box = next((item for item in inventory(location) if item["name"] == name), None)
    if box is None:
        raise ValueError("Raft box not found")
    vm = box["type"] == "virtual-machine"
    mac = box["config"].get("volatile.eth0.hwaddr") if vm else None
    if vm and mac is None:
        raise ValueError("VM has no managed eth0 hardware address; check that it is running")
    command = ["ip", "-json", "addr", "show"]
    if not vm:
        command += ["dev", "eth0"]
    deadline = time.monotonic() + wait
    while True:
        response = live.raft("exec", f"{location}:{name}", "--", *command, check=False)
        if response.returncode == 0:
            for interface in json.loads(response.stdout):
                if vm and interface.get("address") != mac:
                    continue
                for candidate in interface["addr_info"]:
                    if candidate["family"] == "inet" and candidate["scope"] == "global":
                        return candidate["local"]
        elif not vm or time.monotonic() >= deadline:
            raise RuntimeError(response.stderr.strip())
        if time.monotonic() >= deadline:
            device = "managed" if vm else "eth0"
            raise ValueError(f"Running box has no {device} IPv4 address after {wait} s")
        time.sleep(0.5)


def wait_address(box):
    # Incus Running precedes DHCP readiness. Use the canonical managed-NIC
    # lookup, not hostname -I, which can include guest Docker bridge addresses.
    location, name = parse_handle(box)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            return address(location, name)
        except ValueError:
            time.sleep(0.2)
    raise RuntimeError("Resumed workspace has no managed IPv4 address after 30 seconds")


def wait_guest(box, development_image):
    if development_image:
        live.wait_running(box)
        return
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        if live.raft("exec", box, "--", "true", check=False).returncode == 0:
            return
        time.sleep(0.2)
    raise RuntimeError("Guest did not become ready")


def verify(source, target, directory, development_image=False):
    fixtures = []
    name = "rf-" + uuid.uuid4().hex[:16]
    box = source + ":" + name
    try:
        if development_image:
            box = live.raft(
                "new", "--location", source, "--ttl", "1800", "--cpu", "1", "--disk", "shared"
            ).stdout.strip()
            fixtures.append(box)
            live.wait_running(box)
        else:
            live.transaction(
                source,
                'incus --project raft launch images:debian/13 "$1" '
                "-c user.raft=true -c limits.cpu=1 -c limits.memory=1GiB; "
                'incus --project raft config set "$1" user.raft.expires="$(( $(date +%s) + 600 ))"',
                name,
            )
            fixtures.append(box)
            live.incus(source, "exec", name, "--", "mkdir", "-p", "/workspace")
            live.execute(
                box,
                "bash",
                "-ec",
                "apt-get update -qq; apt-get install -y --no-install-recommends python3",
            )
        inventories = None
        if development_image:
            inventories = live.execute(
                box, "sha256sum", "/opt/raft/packages.tsv", "/opt/raft/npm-packages.json"
            )
        print(f"{source}: fixture ready", flush=True)
        live.execute(
            box,
            "bash",
            "-ec",
            "printf raft-backup-proof > /workspace/proof; chmod 640 /workspace/proof",
        )
        job = live.raft(
            "exec",
            box,
            "--detach",
            "--",
            "bash",
            "-ec",
            "sleep 600 & echo $! > /workspace/child-pid; wait",
        ).stdout.strip()
        deadline = time.monotonic() + 10
        while live.raft(
            "exec", box, "--", "test", "-f", "/workspace/child-pid", check=False
        ).returncode:
            if time.monotonic() > deadline:
                raise RuntimeError("Detached job did not start")
            time.sleep(0.2)
        child = live.execute(box, "cat", "/workspace/child-pid")
        assert json.loads(live.raft("status", box, job).stdout)["state"] == "running"
        live.raft("extend", box, "--ttl", "1200")
        extended = json.loads(live.raft("info", box).stdout)
        assert (
            int(extended["config"]["user.raft.expires"])
            > int(live.execute(box, "date", "+%s")) + 1100
        )
        assert json.loads(live.raft("status", box, job).stdout)["state"] == "running"
        # Guest journal rotation cannot erase host-retained job state.
        live.execute(box, "journalctl", "--rotate", "--vacuum-size=1")
        assert json.loads(live.raft("status", box, job).stdout)["state"] == "running"
        live.raft("cancel", box, job)
        assert live.wait_job(box, job)["state"] == "cancelled"
        assert live.raft("logs", box, job).returncode == 0
        assert (
            live.raft("exec", box, "--", "test", "-e", "/proc/" + child, check=False).returncode
            != 0
        )
        for command in ["status", "logs", "cancel"]:
            missing = live.raft(command, box, "rfcmd-" + "0" * 32, check=False)
            assert missing.returncode == 1 and "Detached job not found" in missing.stderr
        usage = json.loads(live.raft("usage", box).stdout)
        assert 0 < usage["memoryBytes"] < int(usage["memoryLimit"])
        assert usage["filesystemScope"] == "shared Raft pool, not per-box usage"
        with tempfile.TemporaryDirectory(dir=directory, prefix="raft-controls-") as work:
            archive = Path(work) / "workspace with spaces.tar.gz"
            assert live.raft("backup", box, str(archive), check=False).returncode != 0
            assert not archive.exists()
            live.raft("stop", box)
            uploaded = Path(work) / "stopped upload.bin"
            downloaded = Path(work) / "stopped download.bin"
            uploaded.write_bytes(bytes(range(256)))
            live.raft("upload", box, str(uploaded), "/workspace/stopped file.bin")
            live.raft("download", box, "/workspace/stopped file.bin", str(downloaded))
            assert downloaded.read_bytes() == uploaded.read_bytes()
            assert live.raft("extend", box, "--ttl", "600", check=False).returncode != 0
            live.raft("snapshot", box, "checkpoint")
            print(f"{source}: exporting stopped workspace and snapshot", flush=True)
            live.raft("backup", box, str(archive))
            size = archive.stat().st_size
            assert size > 0 and archive.stat().st_mode & 0o077 == 0
            print(f"{source}: archive completed ({size} bytes)", flush=True)
            assert live.raft("backup", box, str(archive), check=False).returncode != 0
            assert archive.stat().st_size == size
            # The archived box has no note, so a target policy rejects it after import
            # and deletes the imported copy in the same locked transaction.
            live.raft("policy", target, "--require", "purpose,owner")
            try:
                saved = len(inventory(target))
                rejected = live.raft("recover", str(archive), "--location", target, check=False)
                if rejected.returncode == 0:
                    fixtures.append(rejected.stdout.strip())
                assert rejected.returncode == 1, rejected
                assert "requires box note fields purpose, owner" in rejected.stderr, rejected
                assert len(inventory(target)) == saved, "Rejected recovery kept a box"
                restored = live.raft(
                    "recover",
                    str(archive),
                    "--location",
                    target,
                    "--purpose",
                    "Recovery verification",
                    "--owner",
                    "verify-controls",
                ).stdout.strip()
                fixtures.append(restored)
            finally:
                live.raft("policy", target, "--require", "none")
            print(f"{target}: recovered stopped workspace", flush=True)
            note = json.loads(live.raft("info", restored).stdout)["config"]["user.raft.note"]
            assert json.loads(note) == {
                "purpose": "Recovery verification",
                "owner": "verify-controls",
            }
            metadata = json.loads(live.raft("info", restored).stdout)
            assert metadata["status"] == "Stopped"
            assert not metadata["config"].get("user.raft.expires")
            assert "checkpoint" in live.raft("snapshots", restored).stdout
            live.raft("resume", restored, "--ttl", "600")
            wait_guest(restored, development_image)
            if development_image:
                assert (
                    live.execute(
                        restored,
                        "sha256sum",
                        "/opt/raft/packages.tsv",
                        "/opt/raft/npm-packages.json",
                    )
                    == inventories
                )
                import subprocess

                subprocess.run(
                    [sys.executable, str(Path(__file__).with_name("verify-tools.py")), restored],
                    check=True,
                )
            recovered_config = json.loads(live.raft("info", restored).stdout)["config"]
            source_config = json.loads(live.raft("info", box).stdout)["config"]
            assert recovered_config["volatile.eth0.hwaddr"] != source_config["volatile.eth0.hwaddr"]
            assert live.execute(restored, "cat", "/workspace/proof") == "raft-backup-proof"
            assert live.execute(restored, "stat", "-c", "%a", "/workspace/proof") == "640"
            live.execute(restored, "bash", "-ec", "printf changed > /workspace/proof")
            live.raft("stop", restored)
            live.raft("restore", restored, "checkpoint")
            live.raft("resume", restored, "--ttl", "600")
            wait_guest(restored, development_image)
            assert live.execute(restored, "cat", "/workspace/proof") == "raft-backup-proof"
            restored_config = json.loads(live.raft("info", restored).stdout)["config"]
            assert restored_config["volatile.eth0.hwaddr"] != source_config["volatile.eth0.hwaddr"]
            if source == target:
                live.raft("resume", box, "--ttl", "600")
                wait_guest(box, development_image)
                original_ip = wait_address(box)
                recovered_ip = wait_address(restored)
                assert original_ip != recovered_ip
                assert live.execute(box, "cat", "/workspace/proof") == "raft-backup-proof"
            print(
                f"{source} -> {target}: cancellation, usage, portable recovery and snapshots passed ({size} bytes)",
                flush=True,
            )
    finally:
        for fixture in reversed(fixtures):
            live.raft("destroy", fixture)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument(
        "--directory", default=None, help="Controller directory with room for the archive"
    )
    parser.add_argument(
        "--development-image",
        action="store_true",
        help="Export the complete configured development image rather than a small fixture",
    )
    args = parser.parse_args()
    verify(args.source, args.target, args.directory, args.development_image)
