#!/usr/bin/env python3
"""Raft protocol v1 adapter for Proxmox VE QEMU workspaces."""

import argparse
import base64
import binascii
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import ssl
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener
import uuid


COMMANDS = ["new", "list", "info", "exec", "stop", "resume", "destroy"]
HANDLE = re.compile(r"([1-9][0-9]{2,8})-([0-9a-f]{32})")
LOCATION = re.compile(r"[A-Za-z0-9_-]+")
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")
USER = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
TOKEN = re.compile(r"[A-Za-z0-9_.+@-]+![A-Za-z0-9_.-]+")
SECRET_ENV = "RAFT_PROXMOX_TOKEN_SECRET"
MARKER = "raft-proxmox/v1"
LIMIT = 4 * 1024 * 1024


class Error(RuntimeError):
    pass


class UnknownOutcome(Error):
    """Proxmox may still complete a previously submitted mutation."""


class ApiError(Error):
    def __init__(self, status, method, path):
        self.status = status
        super().__init__(f"Proxmox returned HTTP {status} for {method} {path}")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def positive(value, label, maximum=999999999):
    if type(value) is not int or not 1 <= value <= maximum:
        raise Error(f"{label} must be a positive integer no greater than {maximum}")
    return value


def vmid(value):
    if type(value) is str and re.fullmatch(r"[1-9][0-9]{2,8}", value):
        value = int(value)
    value = positive(value, "VM ID")
    if value < 100:
        raise Error("VM ID must be at least 100")
    return value


def string(obj, key, pattern=None):
    value = obj.get(key)
    if not isinstance(value, str) or not value or (pattern and not pattern.fullmatch(value)):
        raise Error(f"Invalid or missing {key}")
    return value


def public_key(content):
    fields = content.split()
    if len(fields) < 2 or fields[0] != "ssh-ed25519":
        raise Error("Expected an OpenSSH Ed25519 public key")
    try:
        wire = base64.b64decode(fields[1], validate=True)
    except (binascii.Error, ValueError):
        raise Error("Invalid Ed25519 public key encoding") from None
    if len(wire) != 51 or not wire.startswith(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"):
        raise Error("Invalid Ed25519 public key")
    return " ".join(fields[:2])


def read_config(path):
    cfg = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(cfg, dict):
        raise Error("Config must be a JSON object")
    required = {
        "endpoint",
        "node",
        "pool",
        "template_vmid",
        "owner_id",
        "token_id",
        "guest_cidr",
        "ssh_user",
        "ssh_identity",
    }
    allowed = required | {"storage", "ca_file", "task_timeout", "boot_timeout"}
    if cfg.keys() - allowed or required - cfg.keys():
        raise Error("Unknown or missing configuration keys; see the example config")
    url = urlsplit(string(cfg, "endpoint"))
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.password is not None
        or url.path not in ("", "/")
        or url.query
        or url.fragment
        or not re.fullmatch(r"[A-Za-z0-9.:-]+", url.hostname)
    ):
        raise Error("endpoint must be an HTTPS origin without credentials or a path")
    _ = url.port
    cfg["endpoint"] = urlunsplit(("https", url.netloc, "/api2/json", "", ""))
    for key in ("node", "pool", "storage"):
        if key in cfg:
            string(cfg, key, SAFE_ID)
    cfg["template_vmid"] = vmid(cfg["template_vmid"])
    cfg["owner_id"] = uuid.UUID(string(cfg, "owner_id")).hex
    string(cfg, "token_id", TOKEN)
    string(cfg, "ssh_user", USER)
    cfg["guest_cidr"] = ipaddress.IPv4Network(string(cfg, "guest_cidr"))
    for key in ("ssh_identity", "ca_file"):
        if key in cfg:
            candidate = Path(string(cfg, key)).expanduser()
            cfg[key] = (path.parent / candidate).resolve(strict=True)
            if not cfg[key].is_file():
                raise Error(f"{key} must name a regular file")
    cfg["ssh_key"] = public_key(Path(str(cfg["ssh_identity"]) + ".pub").read_text(encoding="utf-8"))
    for key, default in (("task_timeout", 300), ("boot_timeout", 180)):
        cfg[key] = positive(cfg.get(key, default), key, 1800)
    return cfg


class Api:
    def __init__(self, cfg):
        secret = os.environ.get(SECRET_ENV, "")
        try:
            secret = str(uuid.UUID(secret))
        except ValueError:
            raise Error(f"Set {SECRET_ENV} to the Proxmox API token secret") from None
        self.endpoint = cfg["endpoint"]
        self.headers = {"Authorization": f"PVEAPIToken={cfg['token_id']}={secret}"}
        context = ssl.create_default_context(cafile=cfg.get("ca_file"))
        # No proxy or redirects: the credential is only for the configured HTTPS origin.
        self.opener = build_opener(ProxyHandler({}), NoRedirect(), HTTPSHandler(context=context))

    def call(self, method, path, values=None, timeout=10):
        data = urlencode(values or {}).encode()
        query = "?" + data.decode("ascii") if method == "GET" and data else ""
        req = Request(
            self.endpoint + path + query,
            data=data if method in {"POST", "PUT"} else None,
            headers=self.headers,
            method=method,
        )
        try:
            with self.opener.open(req, timeout=timeout) as response:
                raw = response.read(LIMIT + 1)
            if len(raw) > LIMIT:
                raise ValueError("Oversized API response")
            return json.loads(raw)["data"]
        except HTTPError as exc:
            with exc:
                if method != "GET" and (exc.code >= 500 or exc.code == 408):
                    raise UnknownOutcome(
                        f"Uncertain {method} {path} (HTTP {exc.code}); not retried"
                    ) from None
                raise ApiError(exc.code, method, path) from None
        except (URLError, OSError, ValueError, KeyError, TypeError):
            if method == "GET":
                raise Error(f"Could not read Proxmox response for {path}") from None
            raise UnknownOutcome(f"Uncertain {method} {path}; not retried") from None


def option_path(path):
    return '"' + str(path).replace("\\", "/").replace('"', '\\"') + '"'


class Backend:
    def __init__(self, cfg, location, api=None, ssh=None):
        self.cfg = cfg
        self.location = location
        self.api = Api(cfg) if api is None else api
        self.run_ssh = subprocess.run if ssh is None else ssh
        self.node = "/nodes/" + cfg["node"]

    def call(self, method, path, data=None, timeout=10):
        return self.api.call(method, path, data, timeout=timeout)

    def path(self, ident):
        return self.node + f"/qemu/{ident}"

    def pool(self):
        data = self.call("GET", "/pools/" + self.cfg["pool"])
        if not isinstance(data, dict) or not isinstance(data.get("members"), list):
            raise Error("Proxmox did not return the configured pool's members")
        return {
            vmid(vm.get("vmid"))
            for vm in data["members"]
            if vm.get("type") == "qemu" and vm.get("node") == self.cfg["node"]
        }

    def template(self):
        ident = self.cfg["template_vmid"]
        config = self.call("GET", self.path(ident) + "/config")
        if config.get("template") != 1:
            raise Error("template_vmid must be a QEMU template on the configured node")
        agent = str(config.get("agent", "0"))
        if not any(part in {"1", "enabled=1"} for part in agent.split(",")):
            raise Error("Enable QEMU Guest Agent on the template")
        if not any(
            re.fullmatch(r"(ide|scsi|sata|virtio)\d+", key)
            and re.search(r":(?:[^,]*\/)?(?:vm-\d+-)?cloudinit(?:[,\s]|$)", str(value))
            for key, value in config.items()
        ):
            raise Error("Attach a cloud-init drive to the template")
        if config.get("cicustom"):
            raise Error("Custom cloud-init data is not supported on the template")
        if config.get("onboot"):
            raise Error("Disable automatic start on the template")
        return config

    def metadata(self, ident, config):
        if ident == self.cfg["template_vmid"] or config.get("template"):
            return None
        name = config.get("name", "")
        if not isinstance(name, str) or not re.fullmatch(r"raft-[0-9a-f]{32}", name):
            return None
        stamp, sep, payload = str(config.get("description", "")).partition("\n")
        if not sep or stamp != f"{MARKER} {self.cfg['owner_id']} {ident} {name[5:]}":
            return None
        try:
            note = json.loads(payload)
        except ValueError:
            return None
        if note is not None and (
            not isinstance(note, dict)
            or not note.get("purpose")
            or any(
                k not in {"purpose", "owner", "next"} or not isinstance(v, str) or not v
                for k, v in note.items()
            )
        ):
            return None
        return name[5:], note

    def owned(self, ident, nonce):
        if ident not in self.pool():
            raise Error("VM is not in this location's configured node and pool")
        config = self.call("GET", self.path(ident) + "/config")
        metadata = self.metadata(ident, config)
        if metadata is None or metadata[0] != nonce:
            raise Error("VM does not belong to this Raft location or its handle is stale")
        return config, metadata[1]

    def by_handle(self, box):
        prefix = self.location + ":"
        match = (
            HANDLE.fullmatch(box[len(prefix) :])
            if isinstance(box, str) and box.startswith(prefix)
            else None
        )
        if not match:
            raise Error("Expected an exact location-qualified Proxmox box handle")
        return int(match[1]), match[2]

    def task(self, method, path, data=None):
        task = self.call(method, path, data)
        if not isinstance(task, str) or not task.startswith("UPID:" + self.cfg["node"] + ":"):
            raise UnknownOutcome(f"{method} {path} did not return a local task ID; not retried")
        deadline = time.monotonic() + self.cfg["task_timeout"]
        status_path = self.node + "/tasks/" + quote(task, safe="") + "/status"
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                status = self.call("GET", status_path, timeout=min(10, remaining))
            except Error:
                time.sleep(min(1, max(0, deadline - time.monotonic())))
                continue
            if not isinstance(status, dict):
                raise UnknownOutcome(f"Malformed task status for {task}; not retried")
            if status.get("status") == "stopped":
                if status.get("exitstatus") == "OK":
                    return
                raise Error(f"Proxmox task failed ({task}); inspect its task log")
            time.sleep(min(1, max(0, deadline - time.monotonic())))
        raise UnknownOutcome(f"Proxmox task still unconfirmed ({task}); not retried")

    def state(self, ident):
        data = self.call("GET", self.path(ident) + "/status/current")
        state = data.get("status")
        if state not in {"running", "stopped"}:
            raise Error("VM must be running or stopped; resolve its Proxmox state first")
        return state

    def lifecycle(self, args):
        if args.get("disposable"):
            raise Error("Disposable VMs are not supported")
        if args.get("ttl") not in (None, 600):
            raise Error("TTL is not supported; use manual lifecycle")
        print("Proxmox VM has no automatic expiry; stop or destroy it explicitly.", file=sys.stderr)

    def sizes(self, args):
        if args.get("disk") is not None:
            raise Error("Custom disk sizing is not supported; set it on the template")
        edits = {}
        if args.get("cpu") is not None:
            edits["cores"] = positive(args["cpu"], "CPU count", 256)
            edits["sockets"] = 1
        if args.get("memory") is not None:
            memory = args["memory"]
            if not isinstance(memory, str) or not re.fullmatch(r"[1-9][0-9]{0,3}GiB", memory):
                raise Error("Memory must be a whole number of GiB, e.g. 4GiB")
            edits["memory"] = positive(int(memory[:-3]), "Memory in GiB", 4096) * 1024
            edits["balloon"] = 0
        return edits

    def new(self, args):
        if args.get("template") is not None:
            raise Error("Raft snapshots cannot provision Proxmox VMs")
        edits = self.sizes(args)
        self.lifecycle(args)
        self.template()
        ident = vmid(self.call("GET", "/cluster/nextid"))
        nonce = uuid.uuid4().hex
        name = "raft-" + nonce
        handle = f"{self.location}:{ident}-{nonce}"
        note = {key: args[key] for key in ("purpose", "owner", "next") if args.get(key)} or None
        description = f"{MARKER} {self.cfg['owner_id']} {ident} {nonce}\n" + json.dumps(note)
        params = dict(
            newid=ident, name=name, description=description, pool=self.cfg["pool"], full=1
        )
        if "storage" in self.cfg:
            params["storage"] = self.cfg["storage"]
        try:
            self.task("POST", self.path(self.cfg["template_vmid"]) + "/clone", params)
            self.owned(ident, nonce)
            # PVE's sshkeys field itself takes URL-encoded OpenSSH keys.
            edits.update(ciuser=self.cfg["ssh_user"], sshkeys=quote(self.cfg["ssh_key"], safe=""))
            self.call("PUT", self.path(ident) + "/config", edits)
            self.task("POST", self.path(ident) + "/status/start")
            self.wait_ssh(ident, nonce)
        except (Error, OSError, ValueError, AttributeError, KeyError, TypeError, KeyboardInterrupt):
            # Mutations may have reached PVE. Never retry or blindly delete a possibly
            # in-flight clone/VM. The ownership check makes the emitted handle safe to inspect.
            print(
                f"Provisioning did not finish. Inspect Proxmox VM {ident}; possible Raft handle: {handle}",
                file=sys.stderr,
            )
            raise
        print(handle)

    def row(self, ident, nonce, note, state):
        return {
            "box": f"{self.location}:{ident}-{nonce}",
            "state": state,
            "stopAt": "",
            "deleteAt": "",
            "disk": None,
            "note": note,
        }

    def list(self):
        for ident in sorted(self.pool() - {self.cfg["template_vmid"]}):
            try:
                config = self.call("GET", self.path(ident) + "/config")
            except ApiError as exc:
                if exc.status == 404:
                    continue
                raise
            if (metadata := self.metadata(ident, config)) is not None:
                nonce, note = metadata
                print(json.dumps(self.row(ident, nonce, note, self.state(ident))))

    def guest(self, ident):
        agents = self.call("GET", self.path(ident) + "/agent/network-get-interfaces")
        addresses = set()
        for interface in agents.get("result", []):
            for entry in interface.get("ip-addresses", []):
                if entry.get("ip-address-type") != "ipv4":
                    continue
                try:
                    address = ipaddress.IPv4Address(entry.get("ip-address"))
                except (ValueError, TypeError):
                    continue
                if (
                    address in self.cfg["guest_cidr"]
                    and not address.is_loopback
                    and not address.is_link_local
                    and not address.is_multicast
                    and not address.is_unspecified
                ):
                    addresses.add(str(address))
        if len(addresses) != 1:
            raise Error("Guest must have exactly one IPv4 address in guest_cidr")
        key = self.call(
            "GET",
            self.path(ident) + "/agent/file-read",
            {"file": "/etc/ssh/ssh_host_ed25519_key.pub"},
        )
        if key.get("truncated") or not isinstance(key.get("content"), str):
            raise Error("Could not read the guest's complete SSH host public key")
        return addresses.pop(), public_key(key["content"])

    def ssh(self, ident, nonce, command, probe=False):
        self.owned(ident, nonce)
        address, host_key = self.guest(ident)
        alias = "raft-" + nonce
        with tempfile.TemporaryDirectory(prefix="raft-proxmox-") as directory:
            hosts = Path(directory) / "known_hosts"
            hosts.write_text(f"{alias} {host_key}\n", encoding="ascii")
            argv = [
                "ssh",
                "-F",
                os.devnull,
                "-T",
                "-o",
                "BatchMode=yes",
                "-o",
                "IdentitiesOnly=yes",
                "-o",
                "IdentityAgent=none",
                "-o",
                "GlobalKnownHostsFile=none",
                "-o",
                "StrictHostKeyChecking=yes",
                "-o",
                "ConnectTimeout=5",
                "-o",
                "ServerAliveInterval=15",
                "-o",
                "ServerAliveCountMax=2",
                "-o",
                "HostKeyAlgorithms=ssh-ed25519",
                "-o",
                f"UserKnownHostsFile={option_path(hosts)}",
                "-o",
                f"HostKeyAlias={alias}",
                "-i",
                str(self.cfg["ssh_identity"]),
                f"{self.cfg['ssh_user']}@{address}",
                command,
            ]
            env = dict(os.environ)
            env.pop(SECRET_ENV, None)
            kwargs = {"env": env, "check": False}
            if probe:
                kwargs.update(timeout=8, stdin=subprocess.DEVNULL, capture_output=True)
            return self.run_ssh(argv, **kwargs).returncode

    def wait_ssh(self, ident, nonce):
        deadline = time.monotonic() + self.cfg["boot_timeout"]
        while time.monotonic() < deadline:
            try:
                if self.ssh(ident, nonce, "cd /workspace && true", probe=True) == 0:
                    return
            except ApiError as exc:
                if exc.status in {401, 403}:
                    raise
            except (Error, subprocess.TimeoutExpired):
                pass
            time.sleep(min(2, max(0, deadline - time.monotonic())))
        raise Error(
            "Guest SSH was not ready before the deadline; verify agent, network and /workspace"
        )

    def action(self, action, args):
        if action == "new":
            self.new(args)
        elif action == "list":
            self.list()
        else:
            ident, nonce = self.by_handle(args.get("box"))
            config, note = self.owned(ident, nonce)
            if action == "info":
                row = self.row(ident, nonce, note, self.state(ident))
                row.update(vmid=ident, node=self.cfg["node"], name=config["name"])
                print(json.dumps(row))
            elif action == "exec":
                if args.get("detach"):
                    raise Error("Detached execution is not supported")
                argv = args.get("command")
                if (
                    not isinstance(argv, list)
                    or not argv
                    or not all(isinstance(s, str) and "\x00" not in s for s in argv)
                ):
                    raise Error("Expected a nonempty argument vector")
                if not argv[0] or argv[0].startswith("-"):
                    raise Error("Expected an executable name, not an option")
                status = self.ssh(ident, nonce, "cd /workspace && exec " + shlex.join(argv))
                return status if status >= 0 else 128 - status
            elif action == "resume":
                edits = self.sizes(args)
                self.lifecycle(args)
                if self.state(ident) != "stopped":
                    raise Error("Resume requires a stopped VM")
                if edits:
                    self.call("PUT", self.path(ident) + "/config", edits)
                self.task("POST", self.path(ident) + "/status/start")
                self.wait_ssh(ident, nonce)
            elif action in {"stop", "destroy"}:
                if self.state(ident) == "running":
                    self.task(
                        "POST",
                        self.path(ident) + "/status/shutdown",
                        {"timeout": 60, "forceStop": 0},
                    )
                self.owned(ident, nonce)
                if self.state(ident) != "stopped":
                    raise Error("VM did not stop gracefully; no force-stop or delete was attempted")
                if action == "destroy":
                    self.task("DELETE", self.path(ident))
                    if ident in self.pool():
                        raise Error("Deletion returned OK but VM is still listed in the pool")
        return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument(
        "--manual-lifecycle", action="store_true", help="Acknowledge that VMs do not expire"
    )
    parser.add_argument("action", choices=["register", "check", "describe", *COMMANDS])
    parser.add_argument("location", nargs="?")
    args = parser.parse_args()
    if args.action == "describe":
        # Raft sends describe with closed stdin. No config, secrets, or network needed.
        print(json.dumps({"protocol": 1, "commands": COMMANDS}))
        return 0
    if not args.manual_lifecycle:
        raise Error("Pass --manual-lifecycle to acknowledge that VMs do not expire")
    path = args.config.expanduser().resolve(strict=True)
    cfg = read_config(path)
    if args.action == "register":
        if not args.location or not LOCATION.fullmatch(args.location):
            raise Error("Provide a valid Raft location name")
        return subprocess.run(
            [
                "raft",
                "plugin",
                "add",
                args.location,
                "--",
                sys.executable,
                str(Path(__file__).resolve()),
                "--config",
                str(path),
                "--manual-lifecycle",
            ],
            check=False,
        ).returncode
    if args.action == "check":
        backend = Backend(cfg, "check")
        backend.pool()
        backend.template()
        print("Proxmox pool and QEMU cloud-init template are readable. No VM was changed.")
        return 0
    request = json.loads(os.environ.get("RAFT_PLUGIN_REQUEST", "null"))
    if not isinstance(request, dict) or request.get("protocol") != 1:
        raise Error("Use Raft to invoke provider actions (protocol 1)")
    action_args = request.get("args")
    if not isinstance(action_args, dict) or action_args.get("action") != args.action:
        raise Error("Raft request does not match the provider action")
    location = string(request, "location", LOCATION)
    return Backend(cfg, location).action(args.action, action_args)


def cli():
    try:
        return main()
    except KeyboardInterrupt:
        return 130
    except (Error, OSError, ValueError, AttributeError, KeyError, TypeError) as error:
        # Never dump raw request bodies, URL query strings or config snippets.
        if isinstance(error, Error):
            message = str(error)
        elif isinstance(error, OSError):
            message = error.strerror or "Local I/O failed"
        else:
            message = "Invalid config, Raft request or Proxmox response"
        print(f"raft-proxmox: {message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(cli())
