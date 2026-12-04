"""Drive the real Raft CLI against a disposable HTTPS PVE/SSH fixture."""

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shlex
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
from urllib.parse import parse_qs, unquote, urlsplit

import raft_proxmox as plugin


HERE = Path(__file__).resolve().parent
RAFT = HERE.parents[1] / "raft.py"
SECRET = "12345678-9abc-4def-8123-456789abcdef"
KEY = (
    "ssh-ed25519 "
    + base64.b64encode(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes(range(32))).decode()
)
ROOT = "/nodes/pve/qemu/"
TEMPLATE = {"template": 1, "agent": "enabled=1", "ide2": "local:vm-9000-cloudinit,media=cdrom"}


class FakePve:
    def __init__(self):
        self.vms = {}
        self.calls = []
        self.failure = None

    def request(self, method, raw_path, params):
        path = unquote(urlsplit(raw_path).path).removeprefix("/api2/json")
        self.calls.append((method, path, params))
        if path == self.failure:
            return 500, None
        if path == "/redirect":
            return 302, None
        if path == "/pools/lab":
            return 200, {"members": [{"type": "qemu", "node": "pve", "vmid": x} for x in self.vms]}
        if path == "/cluster/nextid":
            return 200, str(max([200, *self.vms]) + 1)
        if path.startswith("/nodes/pve/tasks/"):
            return 200, {"status": "stopped", "exitstatus": "OK"}
        if not path.startswith(ROOT):
            return 501, None
        vm, _, action = path.removeprefix(ROOT).partition("/")
        vm = int(vm)
        if vm == 9000 and action == "config":
            return 200, TEMPLATE
        task = 200, f"UPID:pve:0000:0000:0000:{action or 'destroy'}:{vm}:raft@pve!controller:"
        if vm == 9000 and action == "clone":
            ident = int(params["newid"])
            self.vms[ident] = {k: params[k] for k in ("name", "description")}
            self.vms[ident]["state"] = "stopped"
            return task
        if vm not in self.vms:
            return 404, None
        record = self.vms[vm]
        if action == "config":
            if method == "PUT":
                record.update(params)
                return 200, None
            return 200, record
        if action == "status/current":
            return 200, {"status": record["state"]}
        if action == "status/start":
            record["state"] = "running"
            return task
        if action == "status/shutdown":
            record["state"] = "stopped"
            return task
        if action == "agent/network-get-interfaces":
            return 200, {
                "result": [
                    {
                        "ip-addresses": [
                            {"ip-address-type": "ipv4", "ip-address": "192.0.2.42"},
                            {"ip-address-type": "ipv4", "ip-address": "127.0.0.1"},
                        ]
                    }
                ]
            }
        if action == "agent/file-read":
            return 200, {"content": KEY + "\n"}
        if method == "DELETE" and not action:
            del self.vms[vm]
            return task
        return 501, None


class Handler(BaseHTTPRequestHandler):
    def handle_call(self):
        if self.headers.get("Authorization") != "PVEAPIToken=raft@pve!controller=" + SECRET:
            self.send_error(403)
            return
        length = int(self.headers.get("Content-Length", 0))
        data = self.rfile.read(length).decode() if length else urlsplit(self.path).query
        params = {k: v[0] for k, v in parse_qs(data).items()}
        status, result = self.server.raft_fixture.request(self.command, self.path, params)
        self.send_response(status)
        if status == 302:
            self.send_header("Location", "/api2/json/pools/lab")
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"data": result}).encode())

    do_GET = do_POST = do_PUT = do_DELETE = handle_call

    def log_message(self, *_):
        pass


class CliTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        cls.ca = cls.root / "local.pem"
        tls_key = cls.root / "tls.key"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-nodes",
                "-newkey",
                "rsa:2048",
                "-addext",
                "subjectAltName=IP:127.0.0.1",
                "-subj",
                "/CN=127.0.0.1",
                "-days",
                "1",
                "-keyout",
                str(tls_key),
                "-out",
                str(cls.ca),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cls.ca, tls_key)
        cls.server.socket = tls.wrap_socket(cls.server.socket, server_side=True)
        cls.addClassCleanup(cls.server.server_close)
        cls.server.raft_fixture = FakePve()
        thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(cls.server.shutdown)

    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=self.root)
        self.addCleanup(temp.cleanup)
        directory = Path(temp.name)
        self.fixture = self.server.raft_fixture = FakePve()
        identity = directory / "identity"
        identity.write_text("fake; OpenSSH is stubbed")
        identity.with_suffix(".pub").write_text(KEY)
        self.config = directory / "config.json"
        self.cfg = dict(
            endpoint=f"https://127.0.0.1:{self.server.server_port}",
            node="pve",
            pool="lab",
            template_vmid=9000,
            owner_id="f44ad775-1a30-4969-89dc-8149096b5555",
            token_id="raft@pve!controller",
            guest_cidr="192.0.2.0/24",
            ssh_user="raft",
            ssh_identity=str(identity),
            ca_file=str(self.ca),
            task_timeout=2,
            boot_timeout=2,
        )
        self.config.write_text(json.dumps(self.cfg))
        shim = directory / "raft"
        shim.write_text(
            f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(RAFT))} "$@"\n'
        )
        shim.chmod(0o700)
        ssh = directory / "ssh"
        self.ssh_log = directory / "ssh.log"
        ssh.write_text(
            "#!/usr/bin/env python3\nimport json, os, sys\nfrom pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "assert 'RAFT_PROXMOX_TOKEN_SECRET' not in os.environ\n"
            "assert 'StrictHostKeyChecking=yes' in args\n"
            "hosts = next(x.split('=', 1)[1].strip(chr(34)) for x in args "
            "if x.startswith('UserKnownHostsFile='))\n"
            f"assert {KEY!r} in Path(hosts).read_text()\n"
            f"Path({str(self.ssh_log)!r}).write_text(json.dumps(args))\n"
            "if 'printf' in args[-1]:\n print('guest stdout'); sys.exit(7)\n"
        )
        ssh.chmod(0o700)
        self.env = {
            **os.environ,
            "HOME": str(directory),
            "PATH": str(directory) + os.pathsep + os.environ["PATH"],
            "RAFT_NO_UPDATE_CHECK": "1",
            plugin.SECRET_ENV: SECRET,
        }

    def invoke(self, executable, *args, status=0, env=None):
        p = subprocess.run(
            [str(executable), *args],
            env=self.env if env is None else env,
            timeout=14,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p.returncode, status, (p.stdout, p.stderr))
        self.assertNotIn(SECRET, p.stdout + p.stderr)
        return p

    def raft(self, *args, **kwargs):
        return self.invoke(sys.executable, str(RAFT), *args, **kwargs)

    def wrapper(self, *args, **kwargs):
        return self.invoke(
            sys.executable,
            str(HERE / "raft_proxmox.py"),
            "--config",
            str(self.config),
            "--manual-lifecycle",
            *args,
            **kwargs,
        )

    def register(self):
        env = self.env.copy()
        env.pop(plugin.SECRET_ENV)
        self.wrapper("register", "lab", env=env)
        cfg = json.loads((Path(self.env["HOME"]) / ".config/raft/incus.json").read_text())
        self.assertEqual(str(self.config), cfg["lab"]["plugin"][-2])
        self.assertEqual([], self.fixture.calls)

    def test_entire_lifecycle_through_raft(self):
        self.wrapper("check")
        self.assertEqual({}, self.fixture.vms)
        self.fixture.calls.clear()
        self.register()
        self.assertEqual(
            plugin.COMMANDS, json.loads(self.raft("plugin", "info", "lab").stdout)["commands"]
        )
        p = self.raft(
            "new",
            "--location",
            "lab",
            "--persistent",
            "--cpu",
            "3",
            "--memory",
            "4GiB",
            "--purpose",
            "test v1",
        )
        self.assertIn("no automatic expiry", p.stderr)
        box = p.stdout.strip()
        info = json.loads(self.raft("info", box).stdout)
        ident = info["vmid"]
        self.assertEqual({"purpose": "test v1"}, info["note"])
        self.assertEqual("4096", self.fixture.vms[ident]["memory"])
        self.assertEqual("3", self.fixture.vms[ident]["cores"])
        self.assertEqual(KEY, unquote(self.fixture.vms[ident]["sshkeys"]))
        row = json.loads(self.raft("list", "--location", "lab").stdout)
        self.assertEqual(
            (box, "", "", None), (row["box"], row["stopAt"], row["deleteAt"], row["disk"])
        )
        p = self.raft("exec", box, "--", "printf", "%s", "a; $HOME", "a'b", "", status=7)
        self.assertEqual("guest stdout\n", p.stdout)
        self.assertEqual(
            ["cd", "/workspace", "&&", "exec", "printf", "%s", "a; $HOME", "a'b", ""],
            shlex.split(json.loads(self.ssh_log.read_text())[-1]),
        )
        self.raft("stop", box)
        self.assertEqual("stopped", self.fixture.vms[ident]["state"])
        self.raft("resume", box, "--ttl", "600", "--memory", "2GiB")
        self.assertEqual("2048", self.fixture.vms[ident]["memory"])
        self.raft("destroy", box)
        self.assertEqual({}, self.fixture.vms)
        self.assertEqual("", self.raft("list", "--location", "lab").stdout)

    def test_foreign_stale_and_unsupported_never_mutate(self):
        self.register()
        self.fixture.vms[301] = {"name": "unrelated", "state": "running"}
        self.assertEqual("", self.raft("list", "--location", "lab").stdout)
        self.raft("destroy", "lab:301-" + "0" * 32, status=1)
        self.raft("new", "--location", "lab", "--disposable", status=1)
        self.raft("new", "--location", "lab", "--ttl", "901", status=1)
        self.raft("new", "--location", "lab", "--disk", "20GiB", status=1)
        self.assertEqual({301}, self.fixture.vms.keys())
        self.assertTrue(all(call[0] == "GET" for call in self.fixture.calls))

    def test_uncertain_clone_is_not_retried_or_deleted(self):
        self.register()
        self.fixture.failure = ROOT + "9000/clone"
        result = self.raft("new", "--location", "lab", status=1)
        self.assertIn("possible Raft handle: lab:201-", result.stderr)
        self.assertEqual(
            [("POST", ROOT + "9000/clone")],
            [call[:2] for call in self.fixture.calls if call[0] != "GET"],
        )

    def test_failed_first_boot_keeps_discoverable_vm(self):
        self.register()
        self.fixture.failure = ROOT + "201/status/start"
        result = self.raft("new", "--location", "lab", status=1)
        self.assertIn("possible Raft handle", result.stderr)
        self.assertEqual({201}, self.fixture.vms.keys())
        row = json.loads(self.raft("list", "--location", "lab").stdout)
        self.assertEqual("stopped", row["state"])
        self.assertIn(row["box"], result.stderr)
        self.raft("destroy", row["box"])
        self.assertEqual({}, self.fixture.vms)

    def test_tls_and_redirect_fail_closed(self):
        self.cfg.pop("ca_file")
        self.config.write_text(json.dumps(self.cfg))
        self.wrapper("check", status=1)
        self.assertEqual([], self.fixture.calls)
        self.cfg["ca_file"] = str(self.ca)
        self.config.write_text(json.dumps(self.cfg))
        with mock.patch.dict(os.environ, self.env):
            api = plugin.Api(plugin.read_config(self.config))
            with self.assertRaises(plugin.ApiError) as failure:
                api.call("GET", "/redirect")
        self.assertEqual(302, failure.exception.status)
        self.assertEqual([("GET", "/redirect", {})], self.fixture.calls)


if __name__ == "__main__":
    unittest.main()
