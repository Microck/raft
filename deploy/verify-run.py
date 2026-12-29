"""Fault-injection, real signal/file tests, and optional native-host CI-run verification."""

import argparse
import base64
import importlib.util
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def resolve_cli():
    if os.environ.get("RAFT_CLI"):
        return [os.environ["RAFT_CLI"]]
    built = ROOT / "dist/raft"
    if built.exists():
        return [str(built)]
    found = shutil.which("raft")
    if found:
        return [found]
    raise RuntimeError("Build the CLI with `blood build --release -o dist/raft` or set RAFT_CLI")


CLI = resolve_cli()


spec = importlib.util.spec_from_file_location("live", Path(__file__).with_name("verify-live.py"))
live = importlib.util.module_from_spec(spec)
spec.loader.exec_module(live)


def inventory(location):
    return live.inventory(location)


def location_entry(location):
    config = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "raft/incus.json"
    return json.loads(config.read_text())[location]


def blood_cli_checks():
    """Exercise the compiled CLI's plugin run path without a host."""
    with tempfile.TemporaryDirectory(prefix="raft-run-blood-") as directory:
        root = Path(directory)
        home = root / "home"
        provider = root / "provider.py"
        provider.write_text(
            "import json, os, subprocess, sys\n"
            "action = sys.argv[1]\n"
            "request = json.loads(os.environ['RAFT_PLUGIN_REQUEST'])\n"
            "if action == 'describe':\n"
            "    print(json.dumps({'protocol': 1, 'commands': ['run']}))\n"
            "    sys.exit(0)\n"
            "if action == 'run':\n"
            "    command = request['args']['command']\n"
            "    if command and command[0] == '--':\n"
            "        command = command[1:]\n"
            "    sys.exit(subprocess.run(command).returncode)\n"
            "sys.exit(1)\n"
        )
        env = {
            **os.environ,
            "HOME": str(home),
            "PATH": "/usr/bin:/bin",
            "RAFT_NO_UPDATE_CHECK": "1",
        }
        subprocess.run(
            [*CLI, "plugin", "add", "lab", "--", sys.executable, str(provider)],
            env=env,
            capture_output=True,
            check=True,
        )
        result = subprocess.run(
            [*CLI, "run", "--location", "lab", "--timeout", "5", "--", "echo", "hello"],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == 0 and result.stdout == "hello\n", result
        result = subprocess.run(
            [
                *CLI,
                "run",
                "--location",
                "lab",
                "--timeout",
                "5",
                "--",
                sys.executable,
                "-c",
                "import sys; sys.exit(23)",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == 23, result
        result = subprocess.run(
            [*CLI, "run", "--location", "lab", "--timeout", "1", "--", "sleep", "5"],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == 124 and "deadline" in result.stderr, result
        result = subprocess.run(
            [
                *CLI,
                "--json",
                "run",
                "--location",
                "lab",
                "--timeout",
                "5",
                "--",
                "echo",
                "json",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        records = [json.loads(line) for line in result.stdout.splitlines()]
        assert result.returncode == 0 and records[-1] == {"type": "exit", "code": 0}, records
        stdout = b"".join(
            base64.b64decode(record["data"])
            for record in records
            if record["type"] == "stdout"
        )
        assert stdout == b"json\n", records
    print("Blood run plugin success, status, timeout and JSON events passed", flush=True)


def native(location):
    """Real CLI/SSH/Incus transfers, templates and cancellation on a selected fixture host."""
    owner = "verify-run-" + uuid.uuid4().hex
    before = {box["name"] for box in inventory(location)}
    owned = set()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        config = root / ".config/raft"
        config.mkdir(parents=True)
        (config / "incus.json").write_text(json.dumps({location: location_entry(location)}))
        environment = {**os.environ, "HOME": directory, "RAFT_NO_UPDATE_CHECK": "1"}
        command = list(CLI)
        options = [
            "--location",
            location,
            "--purpose",
            "Disposable CI verification",
            "--owner",
            owner,
            "--next",
            "Delete after verification",
        ]

        def remember(output):
            texts = [output]
            for line in output.splitlines():
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if (
                    isinstance(record, dict)
                    and record.get("type") == "stderr"
                    and record.get("encoding") == "base64"
                ):
                    texts.append(base64.b64decode(record["data"]).decode(errors="replace"))
            for text in texts:
                for handle in re.findall(r"^raft run: allocated (.+)$", text, re.MULTILINE):
                    if handle.partition(":")[0] == location:
                        owned.add(handle)

        def cli(*args):
            result = subprocess.run(
                [*command, *args], env=environment, capture_output=True, text=True, timeout=150
            )
            remember(result.stderr + result.stdout)
            return result

        source = root / "source"
        source.mkdir()
        (source / "input.txt").write_text("source arrived")
        try:
            for status in [0, 23]:
                output = root / f"output-{status}"
                result = cli(
                    "run",
                    *options,
                    "--timeout",
                    "60",
                    "--push-all",
                    str(source),
                    "--pull",
                    "/workspace/project/out",
                    str(output),
                    "--",
                    "bash",
                    "-lc",
                    f"mkdir out; cp input.txt out/result.txt; printf payload-output; exit {status}",
                )
                assert result.returncode == status, result.stderr
                assert result.stdout == "payload-output", result.stdout
                assert (output / "result.txt").read_text() == "source arrived"
                assert "cleanup confirmed" in result.stderr, result.stderr
            result = cli(
                "--json",
                "run",
                *options,
                "--timeout",
                "60",
                "--",
                "bash",
                "-lc",
                "printf payload-output; printf payload-error >&2",
            )
            assert result.returncode == 0, result.stderr
            records = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
            assert records[-1] == {"type": "exit", "code": 0}, records
            stdout = b"".join(
                base64.b64decode(record["data"])
                for record in records
                if record["type"] == "stdout"
            )
            stderr = b"".join(
                base64.b64decode(record["data"])
                for record in records
                if record["type"] == "stderr"
            )
            assert stdout == b"payload-output", records
            assert b"payload-error" in stderr, records
            assert b"cleanup confirmed" in stderr, records
            subprocess.run(["git", "init", "-q", str(source)], check=True)
            (source / ".gitignore").write_text(".env\n")
            (source / ".env").write_text("fixture-not-a-real-secret")
            result = cli(
                "run",
                *options,
                "--timeout",
                "60",
                "--push",
                str(source),
                "--",
                "bash",
                "-lc",
                "set -e; test ! -e .git; test ! -e .env; cat input.txt",
            )
            assert result.returncode == 0 and result.stdout == "source arrived", result.stderr
            result = cli(
                "run", *options, "--timeout", "10", "--", "bash", "-lc", "echo started; sleep 60"
            )
            assert result.returncode == 124 and "started" in result.stdout, (
                result.returncode,
                result.stderr,
            )
            assert "cleanup confirmed" in result.stderr, result.stderr
            for cancellation in [signal.SIGINT, signal.SIGTERM]:
                with tempfile.TemporaryFile(mode="w+") as errors:
                    with subprocess.Popen(
                        [
                            *command,
                            "run",
                            *options,
                            "--timeout",
                            "60",
                            "--",
                            "bash",
                            "-lc",
                            "echo started; sleep 60",
                        ],
                        env=environment,
                        stdout=subprocess.PIPE,
                        stderr=errors,
                        text=True,
                    ) as process:
                        try:
                            assert select.select([process.stdout], [], [], 30)[0], (
                                "No payload-ready marker"
                            )
                            assert process.stdout.readline().strip() == "started"
                            process.send_signal(cancellation)
                            process.communicate(timeout=70)
                            assert process.returncode == 128 + cancellation, process.returncode
                        finally:
                            if process.poll() is None:
                                process.kill()
                                process.wait()
                            errors.seek(0)
                            diagnostic = errors.read()
                            remember(diagnostic)
                    assert "cleanup confirmed" in diagnostic, diagnostic
            created = cli(
                "new", *options, "--persistent", "--ttl", "600", "--cpu", "1", "--memory", "2GiB"
            )
            assert created.returncode == 0, created.stderr
            base = created.stdout.strip()
            owned.add(base)
            prepared = cli(
                "exec",
                base,
                "--",
                "bash",
                "-lc",
                "mkdir -p /opt/ci-cache; echo warm >/opt/ci-cache/proof",
            )
            assert prepared.returncode == 0, prepared.stderr
            assert cli("stop", base).returncode == 0
            assert cli("snapshot", base, "ci-base").returncode == 0
            for _ in range(2):
                result = cli(
                    "run",
                    *options,
                    "--from",
                    base + "/ci-base",
                    "--timeout",
                    "60",
                    "--",
                    "bash",
                    "-lc",
                    'set -e; test "$(cat /opt/ci-cache/proof)" = warm; '
                    "test ! -e /opt/ci-cache/job; touch /opt/ci-cache/job; cat /sys/fs/cgroup/memory.max",
                )
                assert result.returncode == 0 and result.stdout.strip() == str(2 * 1024**3), (
                    result.stderr
                )
            assert cli("info", base).returncode == 0, "Template source must remain"
        finally:
            # Only recorded handles whose unique note still belongs to this invocation.
            for handle in owned:
                name = handle.partition(":")[2]
                found = next((box for box in inventory(location) if box["name"] == name), None)
                if (
                    found
                    and json.loads(found["config"].get("user.raft.note") or "{}").get("owner")
                    == owner
                ):
                    removed = cli("destroy", handle)
                    assert removed.returncode == 0, removed.stderr
    after = {box["name"] for box in inventory(location)}
    assert before == after, f"CI run leaked boxes: {after - before}"
    print(f"{location}: native transfers, status, signals, timeout and template isolation passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--location")
    args = parser.parse_args()
    blood_cli_checks()
    if args.location:
        native(args.location)
