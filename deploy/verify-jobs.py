"""Real process/store checks and optional disposable-host retained-job verification."""

import argparse
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent.parent


def jobs_source():
    source = (ROOT / "src/jobs.blood").read_text()
    marker = 'pub const JOBS_SCRIPT: str = r#"'
    start = source.index(marker) + len(marker)
    end = source.index('"#', start)
    return source[start:end]


JOBS_SCRIPT = jobs_source()
jobs = {"__name__": "jobs_script"}
exec(compile(JOBS_SCRIPT, "jobs_script.py", "exec"), jobs)


def stored(job, *, state="completed", finished=None):
    return {
        "job": job,
        "box": "rf-" + "a" * 16,
        "state": state,
        "exitCode": 7,
        "finishedAt": int(time.time()) if finished is None else finished,
        "bootId": "old-boot",
    }


def verify():
    with (
        tempfile.TemporaryDirectory(prefix="raft-jobs-") as directory,
        tempfile.TemporaryDirectory(prefix="raft-jobs-module-") as module_directory,
    ):
        root = Path(directory)
        module = Path(module_directory)
        (module / "jobs_script.py").write_text(JOBS_SCRIPT)
        env = {**os.environ, "PYTHONPATH": str(module)}
        with jobs["private_store"](root):
            pass
        status, dropped = jobs["capture"](
            root,
            [
                sys.executable,
                "-c",
                "import os,sys; os.write(1,b'x'*(2*1024*1024)); os.write(2,b'err'); sys.exit(7)",
            ],
        )
        assert status == 7 and dropped == jobs["LOG_LIMIT"] + 3
        assert (root / "output").read_bytes() == b"x" * jobs["LOG_LIMIT"]
        (root / "output").unlink()
        # A real file-size limit fails the first record write before any service launch.
        rejected = subprocess.run(
            [
                sys.executable,
                "-c",
                "import resource,signal,sys; from pathlib import Path; import jobs_script; "
                "signal.signal(signal.SIGXFSZ, signal.SIG_IGN); "
                "resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0)); "
                "jobs_script.start(Path(sys.argv[1]), 'rf-'+'a'*16, 'rfcmd-'+'d'*32, ['true'], '')",
                str(root),
            ],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
        )
        assert rejected.returncode != 0 and "File too large" in rejected.stderr
        assert not list(root.iterdir()), "Failed allocation consumed a record slot"
        old = root / ("rfcmd-" + "a" * 32)
        old.mkdir()
        jobs["save"](old, stored(old.name, finished=int(time.time()) - jobs["RETENTION"] - 1))
        current = root / ("rfcmd-" + "b" * 32)
        current.mkdir()
        jobs["save"](current, stored(current.name))
        interrupted = root / ("rfcmd-" + "c" * 32)
        interrupted.mkdir()
        jobs["save"](interrupted, stored(interrupted.name, state="running"))
        incomplete = root / ("rfcmd-" + "e" * 32)
        incomplete.mkdir()
        damaged = root / ("rfcmd-" + "f" * 32)
        damaged.mkdir()
        (damaged / "result.json").write_text('{"state":')
        (damaged / "output").write_bytes(b"retained evidence")
        jobs["prune"](root)
        assert incomplete.exists() and (damaged / "output").read_bytes() == b"retained evidence"
        for unreadable in (incomplete, damaged):
            try:
                jobs["load"](unreadable)
            except ValueError as error:
                assert str(unreadable / "result.json") in str(error)
            else:
                raise AssertionError("Unreadable record accepted")
        inspected = subprocess.run(
            [
                sys.executable,
                "-c",
                "from pathlib import Path; import sys,jobs_script; "
                "root=Path(sys.argv.pop(1)); jobs_script.main(root)",
                str(root),
                "status",
                "rf-" + "a" * 16,
                current.name,
            ],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert json.loads(inspected.stdout)["exitCode"] == 7
        for malformed in (None, {}, {**stored(damaged.name), "finishedAt": "invalid"}):
            (damaged / "result.json").write_text(json.dumps(malformed))
            jobs["prune"](root)
            assert jobs["load"](current)["exitCode"] == 7
            try:
                jobs["load"](damaged)
            except ValueError:
                pass
            else:
                raise AssertionError("Malformed record accepted")
        assert not old.exists() and current.exists()
        assert jobs["load"](interrupted)["state"] == "interrupted"
        assert jobs["load"](interrupted)["exitCode"] is None
        root.chmod(0o755)
        try:
            with jobs["private_store"](root):
                raise AssertionError("World-readable job store accepted")
        except ValueError:
            pass
        finally:
            root.chmod(0o700)
        for index in range(jobs["RECORD_LIMIT"] - len(list(root.iterdir()))):
            (root / f"slot-{index}").mkdir()
        try:
            jobs["start"](root, "rf-" + "a" * 16, "rfcmd-" + "d" * 32, ["true"], "")
        except ValueError as error:
            assert "full" in str(error)
        else:
            raise AssertionError("Full store accepted a new job")
    print(
        "Real process capture, damaged-record isolation, retention, reboot interruption and store limits passed"
    )


def native(location):
    spec = importlib.util.spec_from_file_location("live", ROOT / "deploy/verify-live.py")
    live = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(live)
    box = live.raft(
        "new",
        "--location",
        location,
        "--persistent",
        "--ttl",
        "600",
        "--purpose",
        "Retained job verification",
        "--owner",
        "verify-jobs",
    ).stdout.strip()
    destroyed = False
    try:
        deadline = time.monotonic() + 40
        while True:
            readiness = live.raft(
                "exec", box, "--", "systemctl", "is-system-running", check=False
            )
            state = readiness.stdout.strip()
            if state in {"running", "degraded"}:
                break
            assert time.monotonic() < deadline, (
                f"Guest systemd did not become ready: {state or readiness.stderr.strip()}"
            )
            time.sleep(0.2)
        completed = live.raft(
            "exec", box, "--detach", "--", "sh", "-c", "printf retained-output; exit 23"
        ).stdout.strip()
        record = live.wait_job(box, completed)
        output = live.raft("logs", box, completed).stdout
        if record["exitCode"] != 23 or record["state"] != "completed":
            unit = live.raft("exec", box, "--", "systemctl", "show", completed, check=False)
            raise AssertionError(
                {"record": record, "output": output, "unit": unit.stdout, "error": unit.stderr}
            )
        assert output == "retained-output"
        for signum in (1, 2, 13, 15):
            signalled = live.raft(
                "exec",
                box,
                "--detach",
                "--",
                "python3",
                "-c",
                f"import os,signal; signal.signal({signum},signal.SIG_DFL); "
                f"os.kill(os.getpid(),{signum})",
            ).stdout.strip()
            record = live.wait_job(box, signalled)
            assert record["state"] == "completed" and record["exitCode"] == 128 + signum, (
                record,
                live.raft("logs", box, signalled).stdout,
            )
        active = live.raft(
            "exec", box, "--detach", "--", "sh", "-c", "echo ready; sleep 600"
        ).stdout.strip()
        deadline = time.monotonic() + 20
        while "ready" not in live.raft("logs", box, active).stdout:
            assert time.monotonic() < deadline
            time.sleep(0.2)
        live.raft("cancel", box, active)
        record = live.wait_job(box, active)
        assert record["state"] == "cancelled", (record, live.raft("logs", box, active).stdout)
        orphan = live.raft(
            "exec", box, "--detach", "--", "sh", "-c", "echo orphan-ready; exec sleep 600"
        ).stdout.strip()
        deadline = time.monotonic() + 20
        while "orphan-ready" not in live.raft("logs", box, orphan).stdout:
            assert time.monotonic() < deadline, "Orphan test payload did not start"
            time.sleep(0.2)
        live.transaction(location, 'systemctl kill --signal=SIGKILL "$1"', "raft-" + orphan)
        record = live.wait_job(box, orphan)
        assert record["state"] == "interrupted", record
        assert int(live.execute(box, "systemctl", "show", orphan, "-p", "MainPID", "--value")) > 0
        live.raft("cancel", box, orphan)
        record = json.loads(live.raft("status", box, orphan).stdout)
        assert record["state"] == "cancelled" and record["exitCode"] is None, record
        assert record["finishedAt"] is not None
        # ExecMainPID retains the historical PID after exit; MainPID tracks the live process.
        assert int(live.execute(box, "systemctl", "show", orphan, "-p", "MainPID", "--value")) == 0
        live.raft("cancel", box, orphan)
        assert json.loads(live.raft("status", box, orphan).stdout) == record
        interrupted = live.raft("exec", box, "--detach", "--", "sleep", "600").stdout.strip()
        zero_on_stop = live.raft(
            "exec",
            box,
            "--detach",
            "--",
            "python3",
            "-u",
            "-c",
            "import signal,sys,time; signal.signal(signal.SIGTERM, lambda *_: sys.exit(0)); "
            "print('shutdown-handler-ready'); time.sleep(600)",
        ).stdout.strip()
        deadline = time.monotonic() + 20
        while "shutdown-handler-ready" not in live.raft("logs", box, zero_on_stop).stdout:
            assert time.monotonic() < deadline, "Shutdown handler did not start"
            time.sleep(0.2)
        live.raft("stop", box)
        for stopped_job in (interrupted, zero_on_stop):
            record = live.wait_job(box, stopped_job)
            assert record["state"] == "interrupted" and record["exitCode"] is None, (
                record,
                live.raft("logs", box, stopped_job).stdout,
            )
        assert live.raft("logs", box, completed).stdout == "retained-output"
        count_records = "find /var/lib/raft-jobs -mindepth 1 -maxdepth 1 -type d | wc -l"
        before = live.transaction(location, count_records)
        refused = live.raft("exec", box, "--detach", "--", "true", check=False)
        assert refused.returncode == 1 and not refused.stdout, refused
        assert "no job was created" in refused.stderr, refused.stderr
        assert live.transaction(location, count_records) == before
        live.raft("destroy", box)
        destroyed = True
        assert json.loads(live.raft("status", box, completed).stdout)["exitCode"] == 23
        assert live.raft("logs", box, completed).stdout == "retained-output"
        wrong = location + ":rf-" + "0" * 16
        assert live.raft("logs", wrong, completed, check=False).returncode == 1
        print(f"{location}: completed, cancelled and interrupted results survive stop and deletion")
    finally:
        if not destroyed:
            live.raft("destroy", box)


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--location")
    args = cli.parse_args()
    verify()
    if args.location:
        native(args.location)
