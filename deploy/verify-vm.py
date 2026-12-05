"""Verify opt-in CLI behavior and the native VM lifecycle on an isolated Incus host."""

import argparse
import importlib.util
import json
import os
from pathlib import Path
import tempfile

spec = importlib.util.spec_from_file_location("live", Path(__file__).with_name("verify-live.py"))
live = importlib.util.module_from_spec(spec)
spec.loader.exec_module(live)


def verify_arguments():
    with tempfile.TemporaryDirectory(prefix="raft-vm-cli-") as home:
        config = Path(home) / ".config/raft"
        config.mkdir(parents=True)
        (config / "incus.json").write_text(
            json.dumps({"lab": {"ssh": "unused", "image": "a" * 64}})
        )
        env = {**os.environ, "HOME": home, "RAFT_NO_UPDATE_CHECK": "1"}
        for action in ("new", "run"):
            payload = ["--", "true"] if action == "run" else []
            flags = [action, "--vm", "--location", "lab"]
            missing = live.raft(*flags, *payload, env=env, check=False)
            assert missing.returncode == 1 and "raft host vm-image lab" in missing.stderr, missing
            conflict = live.raft(
                *flags, "--from", "lab:fixture/snap", *payload, env=env, check=False
            )
            assert conflict.returncode == 2 and "not allowed with argument" in conflict.stderr, (
                conflict
            )


def verify_live(location):
    owned = set()

    def create(*arguments):
        box = live.raft(*arguments).stdout.strip()
        owned.add(box)
        return box

    def destroy(box):
        live.raft("destroy", box)
        owned.remove(box)

    def metadata(box):
        return json.loads(live.raft("info", box).stdout)

    try:
        # A pinned VM image must leave the default creation path on containers.
        container = create("new", "--location", location, "--disposable")
        assert metadata(container)["type"] == "container"
        destroy(container)

        box = create(
            "new",
            "--location",
            location,
            "--vm",
            "--persistent",
            "--ttl",
            "1200",
            "--disk",
            "12GiB",
        )
        created = metadata(box)
        assert created["type"] == "virtual-machine", created
        assert created["expanded_devices"]["root"]["pool"] == "raft-disks", created
        live.wait_running(box)
        assert live.execute(box, "systemd-detect-virt", "--vm") == "kvm"
        usage = json.loads(live.raft("usage", box).stdout)
        assert 0 < usage["memoryBytes"] < int(usage["memoryLimit"]), usage
        assert int(usage["cpuTime"]["usage_usec"]) > 0, usage

        with tempfile.TemporaryDirectory(prefix="raft-vm-proof-") as folder:
            source = Path(folder) / "source"
            source.mkdir()
            (source / "proof.txt").write_text("raft-vm-proof")
            live.raft("sync", box, str(source), "/workspace/source", "--all")
            assert live.execute(box, "cat", "/workspace/source/proof.txt") == "raft-vm-proof"

            job_id = live.raft(
                "exec",
                box,
                "--detach",
                "--",
                "python3",
                "-m",
                "http.server",
                "8080",
                "--directory",
                "/workspace/source",
            ).stdout.strip()
            response = live.fetch_through_tunnel(
                ["forward", box, "--remote", "8080"], "/proof.txt", timeout=40
            )
            assert response == b"raft-vm-proof", response
            live.raft("cancel", box, job_id)
            assert live.wait_job(box, job_id)["state"] == "cancelled"

            live.raft("stop", box)
            live.raft("snapshot", box, "proof")
            clone = create("new", "--from", f"{box}/proof", "--disposable")
            live.wait_running(clone)
            assert metadata(clone)["type"] == "virtual-machine"
            assert live.execute(clone, "cat", "/workspace/source/proof.txt") == "raft-vm-proof"
            destroy(clone)

            archive = Path(folder) / "vm.tar.gz"
            live.raft("backup", box, str(archive))
            destroy(box)
            recovered = create("recover", str(archive), "--location", location)
            assert metadata(recovered)["type"] == "virtual-machine"
            assert metadata(recovered)["status"] == "Stopped"
            live.raft("restore", recovered, "proof")
            live.raft("resume", recovered, "--ttl", "600")
            live.wait_running(recovered)
            assert live.execute(recovered, "cat", "/workspace/source/proof.txt") == "raft-vm-proof"
            destroy(recovered)

        before = live.raft("list", "--location", location).stdout
        result = live.raft(
            "run", "--location", location, "--vm", "--", "systemd-detect-virt", "--vm"
        )
        assert result.stdout.strip() == "kvm", result
        assert live.raft("list", "--location", location).stdout == before
    finally:
        for box in owned:
            live.raft("destroy", box)
    print(
        "Native VM creation, exec, usage, sync, detached jobs, forwarding, snapshots, recovery and run passed."
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--location")
    args = parser.parse_args()
    verify_arguments()
    if args.location:
        verify_live(args.location)
    else:
        print("VM CLI arguments and missing-image behavior passed.")
