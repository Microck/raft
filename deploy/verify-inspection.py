"""Exercise inspection failures, job results and portable controller I/O with real processes."""

import argparse
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import raft  # noqa: E402
import raft_files  # noqa: E402

CLI = [sys.executable, str(ROOT / "raft.py")]

# An executable transport fixture, with no hosts, credentials or live operator state.
SSH = r"""
import json, shlex, sys, time
location = sys.argv[-2]
if location == "offline":
    sys.exit("fixture host is offline")
if location == "empty":
    sys.exit(0)
if location == "malformed":
    print("not JSON")
    sys.exit(0)
if location == "stalled":
    time.sleep(60)
    sys.exit(0)
command = shlex.split(sys.argv[-1])
script = " ".join(command)
GIB = 1024**3
box = {"name": "rf-0123456789abcdef", "status": "Running", "type": "container",
       "config": {"user.raft": "true"}, "expanded_config": {"limits.cpu": "1", "limits.memory": "2GiB"},
       "expanded_devices": {"root": {"pool": "raft-data"}}}
if "loadAverage" in script:
    print(json.dumps({"cpus": 2, "loadAverage": [0.01, 0.02, 0.03],
        "memoryTotalBytes": 12*GIB, "memoryAvailableBytes": 10*GIB,
        "hostDiskFreeBytes": 0, "sharedPool": {"totalBytes": 60*GIB, "freeBytes": 51*GIB},
        "boxDiskPool": None}))
    print(json.dumps([box]))
elif "'policy':" in script:
    print(json.dumps({"policy": {}, "boxes": [box]}))
elif "['incus', 'project', 'list'" in script:
    print(json.dumps([{"name": "raft", "config": {}}]))
elif "worker_check" in script:
    print("healthy fixture host")
elif "rfcmd-" in script:
    if command[-3] == "logs":
        if command[-1] != "rfcmd-" + "0" * 32:
            sys.stdout.write("building\n")
    else:
        completed = command[-1] == "rfcmd-" + "f" * 32
        print(json.dumps({"state": "completed" if completed else "running",
                          "exitCode": 7 if completed else None, "finishedAt": None}))
else:
    sys.exit("unexpected fixture command: " + script)
"""


def portable():
    for shell, flag in [("bash", "-lc"), ("sh", "-c")]:
        for separator in [[], ["--"]]:
            args = raft.parser().parse_args(
                ["exec", "lab:box", *separator, shell, flag, "echo a b", "--", "-x"]
            )
            payload = args.command[1:] if args.command[:1] == ["--"] else args.command
            assert payload == [shell, flag, "echo a b", "--", "-x"], payload
    with tempfile.TemporaryDirectory() as work:
        destination = Path(work) / "artifact"
        destination.write_bytes(b"old")
        with raft_files.download_target(destination) as target:
            target.write(b"new")
        assert target.closed and destination.read_bytes() == b"new"
        for failure in [OSError("write failed"), RuntimeError("transport failed")]:
            try:
                with raft_files.download_target(destination) as target:
                    target.write(b"partial")
                    raise failure
            except type(failure):
                pass
            assert target.closed and destination.read_bytes() == b"new"
            assert not list(Path(work).glob(".raft-*"))
        directory = Path(work) / "existing-directory"
        directory.mkdir()
        try:
            with raft_files.download_target(directory) as target:
                target.write(b"cannot replace a directory")
        except OSError:
            pass
        else:
            raise AssertionError("publication unexpectedly replaced directory")
        assert directory.is_dir() and not list(Path(work).glob(".raft-*"))

    program = """
import os, raft_output
out = raft_output.JsonOutput().start()
os.write(1, bytes(range(256))*512)
os.write(2, b'errors'*32768)
raft_output.data({'state': 'running', 'exitCode': None})
out.finish(0)
"""
    result = subprocess.run(
        [sys.executable, "-c", program], cwd=ROOT, capture_output=True, timeout=20
    )
    assert result.returncode == 0 and not result.stderr, result.stderr
    events = [json.loads(line) for line in result.stdout.splitlines()]
    for kind, expected in [("stdout", bytes(range(256)) * 512), ("stderr", b"errors" * 32768)]:
        assert (
            b"".join(base64.b64decode(e["data"]) for e in events if e["type"] == kind) == expected
        )
    assert events[-1] == {"type": "exit", "code": 0}
    print("portable argv, Windows-safe file publication and JSON pipe transport passed")


def inspection():
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        executable = root / "ssh"
        executable.write_text("#!" + sys.executable + "\n" + SSH)
        executable.chmod(0o755)
        config = root / ".config/raft"
        config.mkdir(parents=True)
        hosts = {
            name: {"ssh": name, "image": ""}
            for name in ["offline", "empty", "malformed", "healthy"]
        }
        (config / "incus.json").write_text(json.dumps(hosts))
        env = {
            **os.environ,
            "HOME": work,
            "PATH": work + os.pathsep + os.environ["PATH"],
            "RAFT_NO_UPDATE_CHECK": "1",
        }
        for action in ["capacity", "list", "config", "doctor"]:
            for global_json in [False, True]:
                command = [*CLI, *(["--json"] if global_json else []), action]
                if action == "capacity" and not global_json:
                    command.append("--json")
                result = subprocess.run(command, env=env, capture_output=True, timeout=10)
                assert result.returncode == 1, (action, result)
                if action == "doctor" and not global_json:
                    assert b"healthy fixture host" in result.stdout
                    continue
                if action == "config" and not global_json:
                    report = json.loads(result.stdout)
                    assert "healthy" in report["policy"] and set(report["errors"]) == {
                        "offline",
                        "empty",
                        "malformed",
                    }
                    continue
                records = [json.loads(line) for line in result.stdout.splitlines()]
                if global_json:
                    assert records.pop() == {"type": "exit", "code": 1}
                    records = [r["value"] for r in records if r["type"] == "data"]
                if action == "config":
                    assert "healthy" in records[0]["policy"] and len(records[0]["errors"]) == 3
                else:
                    # Doctor's arbitrary host text is valid, including the malformed fixture.
                    errors = [r for r in records if "error" in r]
                    assert len(errors) == (2 if action == "doctor" else 3), records
                    assert any(
                        r.get("location") == "healthy" or r.get("box", "").startswith("healthy:")
                        for r in records
                    )

        for action in ["capacity", "list", "config", "doctor"]:
            result = subprocess.run(
                [*CLI, "--json", action, "--location", "healthy"],
                env=env,
                capture_output=True,
                timeout=10,
            )
            records = [json.loads(line) for line in result.stdout.splitlines()]
            assert result.returncode == 0 and records[-1] == {"type": "exit", "code": 0}, records
            assert not any(r["type"] == "error" for r in records), records

        # A connected but stalled host also has a wall-clock bound.
        (config / "incus.json").write_text(
            json.dumps({"stalled": {"ssh": "stalled", "image": ""}, "healthy": hosts["healthy"]})
        )
        result = subprocess.run(
            [*CLI, "capacity", "--json"], env=env, capture_output=True, timeout=40
        )
        records = [json.loads(line) for line in result.stdout.splitlines()]
        assert (
            result.returncode == 1
            and "timed out" in records[0]["error"]
            and records[1]["location"] == "healthy"
        )
        (config / "incus.json").write_text(json.dumps({"healthy": hosts["healthy"]}))
        server_program = """
import json, raft_mcp, sys
server = raft_mcp.Server([sys.executable, 'raft.py'], 'test', location=None, read_only=False, confirm_destructive=False, names=raft_mcp.TOOLS)
for job in ['0'*32, '1'*32, 'f'*32]:
    for name in ['raft_job_status', 'raft_job_logs']:
        print(json.dumps(server.call({'name': name, 'arguments': {'box': 'healthy:rf-0123456789abcdef', 'job': 'rfcmd-'+job}}, {}, False, 'test')['structuredContent']))
"""
        result = subprocess.run(
            [sys.executable, "-c", server_program],
            cwd=ROOT,
            env=env,
            capture_output=True,
            timeout=15,
        )
        assert result.returncode == 0, result.stderr
        results = [json.loads(line) for line in result.stdout.splitlines()]
        assert len(results) == 6, (result.stdout, result.stderr)
        for index, result in enumerate(results):
            assert result["exitCode"] == 0 and result["job"]["exitCode"] == (
                7 if index >= 4 else None
            ), result
            if index % 2:
                assert result["logs"] == ("" if index == 1 else "building\n"), result
        print("partial inspection, stalled probes and running/completed/empty job results passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--portable", action="store_true", help="Run only controller checks supported on Windows"
    )
    args = parser.parse_args()
    portable()
    if not args.portable:
        inspection()
