"""A Raft executable plugin for Ubuntu workspaces on Windows Hyper-V."""

import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import uuid

COMMANDS = ("new", "run", "list", "info", "exec", "stop", "resume", "destroy")
GIB = 1024**3


class HyperV:
    def __init__(self, config, location):
        self.location = location
        self.host = config.host
        self.remote_dir = config.remote_dir
        self.identity = config.identity
        self.ssh_config = ["-F", str(config.ssh_config)] if config.ssh_config else []
        self.ssh_options = [
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=5",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=3",
        ]

    def call(self, action, box=None, *, timeout=25, **fields):
        request = {"action": action, "location": self.location, "id": box, **fields}
        result = subprocess.run(
            [
                "ssh",
                *self.ssh_config,
                *self.ssh_options,
                "-T",
                self.host,
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-File",
                f"{self.remote_dir}/host.ps1",
            ],
            input=json.dumps(request),
            text=True,
            capture_output=True,
            timeout=timeout,
        )
        if result.returncode:
            raise RuntimeError(f"Hyper-V {action} failed: {result.stderr.strip()}")
        return json.loads(result.stdout) if result.stdout.strip() else None

    def seed(self, box, directory):
        identity = Path(str(self.identity) + ".pub").read_text().strip()
        private_key = directory / "host-key"
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", private_key],
            check=True,
            timeout=10,
        )
        host_key = (directory / "host-key.pub").read_text().strip()
        cloud_config = {
            "users": [
                {
                    "name": "raft",
                    "shell": "/bin/bash",
                    "sudo": "ALL=(ALL) NOPASSWD:ALL",
                    "ssh_authorized_keys": [identity],
                }
            ],
            "ssh_pwauth": False,
            "disable_root": True,
            "ssh_deletekeys": True,
            "ssh_keys": {"ed25519_private": private_key.read_text(), "ed25519_public": host_key},
            "runcmd": [["install", "-d", "-o", "raft", "-g", "raft", "/workspace"]],
        }
        source = directory / "seed"
        source.mkdir()
        (source / "meta-data").write_text(
            f"instance-id: raft-hv-{box}\nlocal-hostname: raft-hv-{box}\n"
        )
        (source / "user-data").write_text("#cloud-config\n" + json.dumps(cloud_config))
        image = directory / "seed.iso"
        subprocess.run(
            [
                "genisoimage",
                "-quiet",
                "-output",
                image,
                "-volid",
                "cidata",
                "-joliet",
                "-rock",
                source,
            ],
            check=True,
            timeout=10,
        )
        return host_key, image

    def guest(self, box, command, *, cwd="/workspace", probe=False):
        if not box["address"]:
            if probe:
                return 1
            raise RuntimeError("VM has no IPv4 lease on the Hyper-V Default Switch")
        address = str(ipaddress.IPv4Address(box["address"]))
        hop = shlex.join(["ssh", *self.ssh_config, *self.ssh_options, "-W", "%h:%p", self.host])
        with tempfile.TemporaryDirectory(prefix="raft-hv-ssh-") as directory:
            known_hosts = Path(directory) / "known_hosts"
            known_hosts.write_text(f"{box['id']} {box['hostKey']}\n")
            result = subprocess.run(
                [
                    "ssh",
                    "-F",
                    "/dev/null",
                    *self.ssh_options,
                    "-T",
                    "-o",
                    "IdentitiesOnly=yes",
                    "-i",
                    self.identity,
                    "-o",
                    "CheckHostIP=no",
                    "-o",
                    "GlobalKnownHostsFile=/dev/null",
                    "-o",
                    f"UserKnownHostsFile={known_hosts}",
                    "-o",
                    f"HostKeyAlias={box['id']}",
                    "-o",
                    f"ProxyCommand={hop}",
                    f"raft@{address}",
                    f"cd {shlex.quote(cwd)} && exec {shlex.join(command)}",
                ],
                stdin=subprocess.DEVNULL if probe else None,
                capture_output=probe,
                timeout=8 if probe else None,
            )
        return result.returncode

    def wait_ready(self, box):
        until = time.monotonic() + 180
        while time.monotonic() < until:
            current = self.call("info", box)
            try:
                if self.guest(current, ["test", "-w", "/workspace"], probe=True) == 0:
                    return current
            except subprocess.TimeoutExpired:
                pass
            time.sleep(2)
        raise RuntimeError("VM did not become SSH-ready within 180 seconds")

    def create(self, box, args):
        note = {key: args[key].strip() for key in ("purpose", "owner", "next") if args.get(key)}
        if note and not note.get("purpose"):
            raise ValueError("Box notes need --purpose")
        with tempfile.TemporaryDirectory(prefix="raft-hv-seed-") as directory:
            host_key, seed = self.seed(box, Path(directory))
            self.call(
                "prepare", box, hostKey=host_key, note=note or None, disposable=args["disposable"]
            )
            subprocess.run(
                [
                    "scp",
                    *self.ssh_config,
                    *self.ssh_options,
                    "-q",
                    seed,
                    f"{self.host}:{self.remote_dir}/boxes/{box}/seed.iso",
                ],
                check=True,
                timeout=20,
            )
        self.call(
            "start",
            box,
            timeout=120,
            cpu=args.get("cpu") or 2,
            memory=int((args.get("memory") or "2GiB").removesuffix("GiB")) * GIB,
        )
        current = self.wait_ready(box)
        self.call("ready", box, ttl=args["ttl"])
        return current

    def record(self, box):
        running = box["state"] == "Running"
        return {
            "box": f"{self.location}:{box['id']}",
            "state": "running" if running else "stopped",
            "stopAt": (box["deadline"] or "") if running and not box["disposable"] else "",
            "deleteAt": (box["deadline"] or "") if box["disposable"] else "",
            "disk": None,
            "note": box["note"],
        }

    def dispatch(self, action, args):
        if action in ("new", "run"):
            if not args.get("vm"):
                raise ValueError("Hyper-V requires --vm")
            if args.get("disk") is not None or args.get("template") is not None:
                raise ValueError(
                    "Hyper-V uses the configured template and does not support --disk or --from"
                )
            if action == "run" and (args.get("push") or args.get("push_all") or args.get("pull")):
                raise ValueError("Hyper-V run does not support file transfers")
            command = args.get("command", [])
            if command[:1] == ["--"]:
                command = command[1:]
            box = uuid.uuid4().hex
            created = False
            try:
                current = self.create(box, args)
                if action == "run":
                    return self.guest(current, command, cwd=args.get("cwd") or "/workspace")
                print(f"{self.location}:{box}", flush=True)
                created = True
            finally:
                if not created:
                    failed = sys.exc_info()[0] is not None
                    try:
                        self.call("destroy", box, timeout=5)
                    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                        print(
                            f"raft-hyperv: cleanup of {self.location}:{box} failed: {error}",
                            file=sys.stderr,
                        )
                        if not failed:
                            raise
            return 0
        if action == "list":
            for box in self.call("list"):
                print(json.dumps(self.record(box)))
            return 0
        location, separator, box = args["box"].partition(":")
        if not separator or location != self.location or not re.fullmatch(r"[a-f0-9]{32}", box):
            raise ValueError("Use the exact Hyper-V workspace handle returned by Raft")
        if action == "info":
            current = self.call("info", box)
            print(
                json.dumps(
                    {
                        **self.record(current),
                        "type": "virtual-machine",
                        "providerId": current["vmId"],
                    }
                )
            )
        elif action == "exec":
            if args.get("detach"):
                raise ValueError("Hyper-V exec does not support --detach")
            return self.guest(self.call("info", box), args["command"])
        elif action == "resume":
            if args.get("cpu") or args.get("memory"):
                raise ValueError("Hyper-V resume does not support resizing")
            self.call(action, box, ttl=args["ttl"])
            self.wait_ready(box)
        else:
            self.call(action, box)
        return 0


def interrupt(_signum, _frame):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True, help="Windows SSH alias")
    parser.add_argument("--identity", type=Path, required=True, help="guest SSH private key")
    parser.add_argument("--ssh-config", type=Path, help="alternate OpenSSH config file")
    parser.add_argument(
        "--remote-dir", default="raft-hyperv", help="plugin directory in Windows SSH home"
    )
    parser.add_argument("action", choices=("describe", *COMMANDS))
    config = parser.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.@-]*", config.host):
        parser.error("--host must be an SSH alias or user@hostname")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", config.remote_dir):
        parser.error("--remote-dir must be a single directory name")
    if config.action == "describe":
        print(json.dumps({"protocol": 1, "commands": COMMANDS, "vm": True}))
        return 0
    signal.signal(signal.SIGTERM, interrupt)
    try:
        request = json.loads(os.environ["RAFT_PLUGIN_REQUEST"])
        if request["protocol"] != 1:
            raise ValueError("Unsupported Raft plugin protocol")
        return HyperV(config, request["location"]).dispatch(config.action, request["args"])
    except KeyboardInterrupt:
        return 130
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f"raft-hyperv: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
