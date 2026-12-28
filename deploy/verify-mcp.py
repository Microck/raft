"""Verify the MCP server through real `raft mcp` processes, without hosts or credentials.

Run with python3 deploy/verify-mcp.py. Tools act on a small executable plugin
whose boxes are directories under a temporary HOME, so every call crosses the
real CLI, the real plugin protocol and real child processes.
"""

import base64
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import tomllib

ROOT = Path(__file__).resolve().parent.parent
RAFT = os.environ.get("RAFT_CLI") or str(ROOT / "raft.py")
RAFT_CMD = [RAFT] if os.environ.get("RAFT_CLI") else [sys.executable, RAFT]
sys.path.insert(0, str(ROOT))
if os.environ.get("RAFT_CLI"):
    META = "io.modelcontextprotocol/"
    TASKS = {"extensions": {"io.modelcontextprotocol/tasks": {}}}
    PROTOCOL = "2026-07-28"
    TOOLS = [
        "raft_locations",
        "raft_config",
        "raft_doctor",
        "raft_list",
        "raft_capacity",
        "raft_info",
        "raft_usage",
        "raft_snapshots",
        "raft_job_status",
        "raft_job_logs",
        "raft_new",
        "raft_exec",
        "raft_run",
        "raft_stop",
        "raft_resume",
        "raft_extend",
        "raft_destroy",
        "raft_note",
        "raft_upload",
        "raft_download",
        "raft_sync",
        "raft_snapshot",
        "raft_snapshot_delete",
        "raft_restore",
        "raft_fork",
        "raft_job_cancel",
    ]
    OUTPUT_LIMIT = 65536
    JOB_RETENTION_MS = 604800000
    HARNESSES = [
        "claude-code",
        "claude-desktop",
        "codex",
        "cursor",
        "vscode",
        "windsurf",
        "gemini",
        "antigravity",
        "opencode",
        "cline",
        "droid",
    ]
    VERSION = subprocess.check_output([*RAFT_CMD, "--version"], text=True).strip()

    def encode_task(box, job, created):
        packed = json.dumps([box, job, created]).encode()
        return base64.urlsafe_b64encode(packed).decode().rstrip("=")

else:
    import raft  # noqa: E402
    import raft_mcp  # noqa: E402

    META = raft_mcp.META
    TASKS = {"extensions": {raft_mcp.TASKS: {}}}
    PROTOCOL = raft_mcp.PROTOCOL
    TOOLS = list(raft_mcp.TOOLS)
    OUTPUT_LIMIT = raft_mcp.OUTPUT_LIMIT
    JOB_RETENTION_MS = raft_mcp.JOB_RETENTION_MS
    HARNESSES = list(raft_mcp.HARNESSES)
    VERSION = raft.__version__
    encode_task = raft_mcp.encode_task

# A real provider: boxes are directories, detached jobs are real processes.
PROVIDER = r"""
import json, os, shutil, signal, subprocess, sys
from pathlib import Path

store = Path(sys.argv[1])
action = sys.argv[2]
request = json.loads(os.environ["RAFT_PLUGIN_REQUEST"])
commands = ["new", "list", "info", "exec", "status", "logs", "cancel", "destroy"]
if action == "describe":
    print(json.dumps({"protocol": 1, "commands": commands}))
    sys.exit(0)
args = request["args"]
location = request["location"]
root = store / location
root.mkdir(parents=True, exist_ok=True)

def box_directory(handle):
    directory = root / handle.partition(":")[2]
    if not handle.startswith(location + ":") or not directory.is_dir():
        raise SystemExit("box not found: " + handle)
    return directory

if action == "new":
    number = len(list(root.glob("box-*"))) + 1 + len(list(root.glob("gone-*")))
    (root / f"box-{number}" / "jobs").mkdir(parents=True)
    note = {key: args[key] for key in ("purpose", "owner", "next") if args[key] is not None}
    (root / f"box-{number}" / "note.json").write_text(json.dumps(note or None))
    print(f"{location}:box-{number}")
elif action == "list":
    if (root / "noisy").exists():
        sys.stderr.write("x" * 70000)
    for directory in sorted(root.glob("box-*")):
        note = json.loads((directory / "note.json").read_text())
        print(json.dumps({"box": f"{location}:{directory.name}", "state": "Running", "note": note}))
elif action == "info":
    print(json.dumps({"name": box_directory(args["box"]).name, "status": "Running"}, indent=2))
elif action == "destroy":
    directory = box_directory(args["box"])
    directory.rename(root / directory.name.replace("box", "gone"))
elif action == "exec":
    directory = box_directory(args["box"])
    if not args["detach"]:
        sys.exit(subprocess.run(args["command"], cwd=directory).returncode)
    job = directory / "jobs" / f"job-{len(list((directory / 'jobs').iterdir())) + 1}"
    job.mkdir()
    script = '"$@" > "$JOB/output" 2>&1; echo $? > "$JOB/exit"'
    worker = subprocess.Popen(
        ["sh", "-c", script, "job", *args["command"]],
        env={**os.environ, "JOB": str(job)},
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    (job / "pid").write_text(str(worker.pid))
    print(job.name)
else:
    job = box_directory(args["box"]) / "jobs" / args["job"]
    if not job.is_dir():
        raise SystemExit("Detached job not found")
    if action == "logs":
        sys.stdout.write((job / "output").read_text())
    elif action == "cancel":
        (job / "cancelled").touch()
        try:
            os.killpg(int((job / "pid").read_text()), signal.SIGTERM)
        except ProcessLookupError:
            pass
    else:
        record = {"job": job.name, "state": "running", "exitCode": None, "finishedAt": None}
        if (job / "cancelled").exists():
            record["state"] = "cancelled"
        elif (job / "exit").exists() and (job / "exit").read_text().strip():
            record.update(state="completed", exitCode=int((job / "exit").read_text()))
        print(json.dumps(record))
"""


class Client:
    """One `raft mcp` process and the messages it writes."""

    def __init__(self, env, *flags, command=None):
        self.process = subprocess.Popen(
            command or [*RAFT_CMD, "mcp", *flags],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        self.messages = queue.Queue()
        self.notifications = []
        self.next = 0
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        for line in self.process.stdout:
            self.messages.put(json.loads(line))
        self.messages.put(None)

    def write(self, text):
        self.process.stdin.write(text.encode() + b"\n")
        self.process.stdin.flush()

    def send(self, method, params=None, *, capabilities=None, legacy=False, meta=None):
        """Send a request and return its ID."""
        self.next += 1
        params = dict(params or {})
        if not legacy:
            params["_meta"] = {
                META + "protocolVersion": PROTOCOL,
                META + "clientInfo": {"name": "verify-mcp", "version": "1"},
                META + "clientCapabilities": capabilities or {},
                **(meta or {}),
            }
        elif meta:
            params["_meta"] = meta
        self.write(
            json.dumps({"jsonrpc": "2.0", "id": self.next, "method": method, "params": params})
        )
        return self.next

    def receive(self, identifier, timeout=60):
        while True:
            message = self.messages.get(timeout=timeout)
            assert message is not None, f"server exited before answering {identifier}"
            if message.get("id") == identifier and "method" not in message:
                return message
            self.notifications.append(message)

    def request(self, method, params=None, **options):
        response = self.receive(self.send(method, params, **options))
        assert "result" in response, response
        return response["result"]

    def error(self, method, params=None, **options):
        response = self.receive(self.send(method, params, **options))
        assert "error" in response, response
        return response["error"]

    def call(self, name, arguments=None, **options):
        return self.request("tools/call", {"name": name, "arguments": arguments or {}}, **options)

    def close(self):
        """Stop the server and keep every frame it wrote that nobody waited for."""
        self.process.stdin.close()
        assert self.process.wait(timeout=30) == 0
        while (message := self.messages.get(timeout=30)) is not None:
            self.notifications.append(message)
        self.process.stdout.close()


def controller(directory):
    """A clean controller HOME with two plugin locations."""
    home = directory / "home"
    home.mkdir()
    env = {
        "HOME": str(home),
        "PATH": os.environ["PATH"],
        "RAFT_NO_UPDATE_CHECK": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    script = directory / "provider.py"
    script.write_text(PROVIDER)
    for location in ("lab", "other"):
        subprocess.run(
            [
                *RAFT_CMD,
                "plugin",
                "add",
                location,
                "--",
                sys.executable,
                str(script),
                str(directory / "state"),
            ],
            env=env,
            check=True,
            capture_output=True,
        )
    return env


def protocol(env):
    client = Client(env)
    discovered = client.request("server/discover")
    assert discovered["resultType"] == "complete" and discovered["supportedVersions"] == [
        "2026-07-28"
    ]
    assert discovered["capabilities"] == {
        "tools": {},
        "resources": {},
        "prompts": {},
        "completions": {},
        "extensions": {"io.modelcontextprotocol/tasks": {}},
    }
    assert discovered["_meta"][META + "serverInfo"] == {"name": "raft", "version": VERSION}
    assert discovered["ttlMs"] > 0 and discovered["cacheScope"] == "public"
    assert "raft_run" in discovered["instructions"]

    # Malformed input is answered and does not end the session.
    client.write("not json")
    assert client.receive(None)["error"]["code"] == -32700
    client.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/unknown"}))
    client.write(json.dumps({"jsonrpc": "1.0", "id": 99, "method": "tools/list"}))
    assert client.receive(99)["error"]["code"] == -32600
    assert client.error("no/such")["code"] == -32601
    assert client.error("ping")["code"] == -32601, "ping left the protocol in 2026-07-28"

    client.next += 1
    stale = {META + "protocolVersion": "2025-11-25", META + "clientCapabilities": {}}
    client.write(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": client.next,
                "method": "tools/list",
                "params": {"_meta": stale},
            }
        )
    )
    unsupported = client.receive(client.next)["error"]
    assert unsupported["code"] == -32022
    assert unsupported["data"] == {"supported": ["2026-07-28"], "requested": "2025-11-25"}
    client.next += 1
    bare = {META + "protocolVersion": "2026-07-28"}
    client.write(
        json.dumps(
            {"jsonrpc": "2.0", "id": client.next, "method": "tools/list", "params": {"_meta": bare}}
        )
    )
    assert client.receive(client.next)["error"]["code"] == -32602

    listed = client.request("tools/list")
    assert listed["ttlMs"] > 0 and listed["cacheScope"] == "public"
    names = [tool["name"] for tool in listed["tools"]]
    assert names == TOOLS and len(set(names)) == len(names)
    for tool in listed["tools"]:
        assert set(tool["annotations"]) == {
            "readOnlyHint",
            "destructiveHint",
            "idempotentHint",
            "openWorldHint",
        }
        assert tool["inputSchema"]["type"] == "object" and tool["outputSchema"]["type"] == "object"
        assert not (tool["annotations"]["readOnlyHint"] and tool["annotations"]["destructiveHint"])
    assert len(json.dumps(listed)) < 40000, "tool list must stay cheap to load"
    assert client.error("tools/call", {"name": "raft_ssh"})["code"] == -32602
    client.close()

    # Clients of earlier revisions open with initialize and get plain results.
    client = Client(env)
    opened = client.request(
        "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}}, legacy=True
    )
    assert opened["protocolVersion"] == "2025-06-18" and opened["serverInfo"]["name"] == "raft"
    assert "resultType" not in opened and "extensions" not in opened["capabilities"]
    client.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}))
    newest = client.request("initialize", {"protocolVersion": "1999-01-01"}, legacy=True)
    assert newest["protocolVersion"] == "2025-11-25"
    assert client.request("ping", legacy=True) == {}
    assert "resultType" not in client.request("tools/list", legacy=True)
    assert client.error("server/discover", legacy=True)["code"] == -32601
    assert client.error("tasks/get", {"taskId": "x"}, legacy=True)["code"] == -32601
    assert client.call("raft_locations", legacy=True)["structuredContent"]["exitCode"] == 0
    client.close()
    print(
        "protocol: per-request versions, discovery, caching hints, errors and the initialize handshake"
    )


def filters(env):
    client = Client(env, "--read-only")
    tools = client.request("tools/list")["tools"]
    assert tools and all(tool["annotations"]["readOnlyHint"] for tool in tools)
    assert (
        "disabled on this server" in client.error("tools/call", {"name": "raft_destroy"})["message"]
    )
    client.close()
    client = Client(env, "--tools", "raft_list,raft_info")
    assert [tool["name"] for tool in client.request("tools/list")["tools"]] == [
        "raft_list",
        "raft_info",
    ]
    client.close()
    client = Client(env, "--exclude-tools=raft_run")
    assert "raft_run" not in [tool["name"] for tool in client.request("tools/list")["tools"]]
    client.close()
    for flags in (
        ["--tools", "raft_nope"],
        ["--location", "missing"],
        ["--tools", "raft_list", "--exclude-tools", "raft_run"],
        ["--tools", ","],
        ["--tools", "raft_list", "install", "claude-code", "--exclude-tools", "raft_run"],
    ):
        refused = subprocess.run(
            [*RAFT_CMD, "mcp", *flags],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
        )
        assert refused.returncode in (1, 2) and not refused.stdout, flags
    refused = subprocess.run(
        [*RAFT_CMD, "--json", "mcp"],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
    )
    assert refused.returncode == 1 and b"owns stdout" in refused.stdout
    print("filters: read-only, tool selection and rejected server options")


def workspace(env):
    client = Client(env)
    created = client.call(
        "raft_new", {"location": "lab", "purpose": "verify", "owner": "verify-mcp"}
    )
    assert created["isError"] is False, created
    box = created["structuredContent"]["stdout"].strip()
    assert (
        box == "lab:box-1"
        and json.loads(created["content"][0]["text"]) == created["structuredContent"]
    )
    listed = client.call("raft_list", {"location": "lab"})["structuredContent"]
    assert json.loads(listed["stdout"])["note"] == {"purpose": "verify", "owner": "verify-mcp"}

    # Arguments reach the guest literally: dashes, separators, spaces and stdin.
    echoed = client.call(
        "raft_exec",
        {
            "box": box,
            "command": [
                "sh",
                "-c",
                'cat; printf "%s|" "$@"; exit 7',
                "sh",
                "--help",
                "--",
                "-x",
                "a b",
            ],
            "stdin": "in\n",
        },
    )
    assert echoed["isError"] is True
    assert echoed["structuredContent"] == {"exitCode": 7, "stdout": "in\n--help|--|-x|a b|"}

    # A value that could be read as an option never reaches the command line.
    for arguments in (
        {"box": "--help", "command": ["true"]},
        {"box": "-lab:box-1", "command": ["true"]},
        {"box": box, "command": []},
        {"box": box, "command": "true"},
        {"box": box, "command": ["true"], "extra": 1},
        {"box": box, "command": ["true"], "detach": True, "stdin": "x"},
        {"command": ["true"]},
    ):
        refused = client.call("raft_exec", arguments)
        assert refused["isError"] and refused["structuredContent"]["exitCode"] == 2, refused
        assert refused["structuredContent"]["errors"][0]["code"] == "usage"
    assert client.call("raft_job_status", {"box": box, "job": "--help"})["isError"]
    assert client.call("raft_new", {"location": "lab", "ttl": True})["isError"]
    missing = client.call("raft_info", {"box": "lab:box-9"})
    assert missing["isError"] and "box not found" in missing["structuredContent"]["stderr"]

    # Long output keeps its tail.
    long = client.call(
        "raft_exec",
        {"box": box, "command": ["sh", "-c", "head -c 200000 /dev/zero | tr '\\0' a; echo END"]},
    )
    assert long["structuredContent"]["truncated"] is True
    assert len(long["structuredContent"]["stdout"]) == OUTPUT_LIMIT
    assert long["structuredContent"]["stdout"].endswith("aEND\n")

    # Output streams as progress to a caller that asked for it.
    token = {"progressToken": "p1"}
    client.call(
        "raft_exec",
        {"box": box, "command": ["sh", "-c", "echo first; sleep 1.2; echo second"]},
        meta=token,
    )
    progress = [
        m["params"] for m in client.notifications if m.get("method") == "notifications/progress"
    ]
    assert [p["message"] for p in progress] == ["first", "second"], progress
    assert (
        all(p["progressToken"] == "p1" for p in progress)
        and progress[0]["progress"] < progress[1]["progress"]
    )

    # A cancelled call stops its command and is never answered.
    marker = Path(env["HOME"]) / "survived"
    slow = client.send(
        "tools/call",
        {
            "name": "raft_exec",
            "arguments": {
                "box": box,
                "command": ["sh", "-c", 'sleep 20; touch -- "$1"', "sh", str(marker)],
            },
        },
    )
    time.sleep(1)
    began = time.monotonic()
    client.write(
        json.dumps(
            {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": slow}}
        )
    )
    assert client.call("raft_info", {"box": box})["isError"] is False, "server must stay responsive"
    client.close()
    assert time.monotonic() - began < 15 and not marker.exists()
    assert all(message.get("id") != slow for message in client.notifications)
    print(
        "workspace: create, literal exec, stdin, refusals, output tail, progress and cancellation"
    )
    return box


def tasks(env, box):
    client = Client(env)
    plain = client.call("raft_exec", {"box": box, "command": ["true"], "detach": True})
    assert plain["structuredContent"] == {"exitCode": 0, "stdout": "job-1\n"}, (
        "no task without the extension"
    )

    # The job waits for the gate, so the first poll always finds it running.
    gate = Path(env["HOME"]) / "gate"
    script = 'echo building; until [ -e "$1" ]; do sleep 0.1; done; echo failed >&2; exit 3'
    command = ["sh", "-c", script, "sh", str(gate)]
    try:
        task = client.call(
            "raft_exec", {"box": box, "command": command, "detach": True}, capabilities=TASKS
        )
        assert (
            task["resultType"] == "task" and task["status"] == "working" and "content" not in task
        )
        assert task["ttlMs"] == JOB_RETENTION_MS and task["pollIntervalMs"] > 0
        identifier = task["taskId"]
        polled = client.request("tasks/get", {"taskId": identifier})
        assert polled["status"] == "working" and polled["resultType"] == "complete"
        assert polled["createdAt"] == task["createdAt"]
    finally:
        gate.touch()
    client.close()

    # The ID is the job's address: a new server process resolves it.
    client = Client(env)
    deadline = time.monotonic() + 30
    while polled["status"] == "working" and time.monotonic() < deadline:
        time.sleep(0.5)
        polled = client.request("tasks/get", {"taskId": identifier})
    assert polled["status"] == "completed", polled
    assert polled["result"]["isError"] is True and polled["result"]["resultType"] == "complete"
    assert polled["result"]["structuredContent"] == {"exitCode": 3, "stdout": "building\nfailed\n"}

    sleeper = client.call(
        "raft_exec", {"box": box, "command": ["sleep", "60"], "detach": True}, capabilities=TASKS
    )
    cancelled = client.request("tasks/cancel", {"taskId": sleeper["taskId"]})
    assert set(cancelled) == {"resultType", "_meta"}
    assert client.request("tasks/get", {"taskId": sleeper["taskId"]})["status"] == "cancelled"

    assert client.error("tasks/get", {"taskId": "not-a-task"})["code"] == -32602
    absent = encode_task(box, "job-99", 0)
    assert client.error("tasks/get", {"taskId": absent})["code"] == -32602
    assert (
        client.error("tasks/get", {"taskId": encode_task("--help", "job-1", 0)})["code"]
        == -32602
    )
    client.close()
    print("tasks: detached jobs as tasks, polling across server restarts, results and cancellation")


def context(env, box):
    client = Client(env)
    assert [r["uri"] for r in client.request("resources/list")["resources"]] == [
        "raft://locations",
        "raft://boxes",
    ]
    assert (
        client.request("resources/templates/list")["resourceTemplates"][0]["uriTemplate"]
        == "raft://box/{box}"
    )
    read = client.request("resources/read", {"uri": "raft://locations"})
    assert read["ttlMs"] == 0 and read["cacheScope"] == "private"
    assert [r["location"] for r in json.loads(read["contents"][0]["text"])] == ["lab", "other"]
    assert box in client.request("resources/read", {"uri": "raft://boxes"})["contents"][0]["text"]
    one = client.request("resources/read", {"uri": "raft://box/lab%3Abox-1"})
    assert json.loads(one["contents"][0]["text"])["name"] == "box-1"
    for uri in ("raft://nothing", "raft://box/--help", None):
        assert client.error("resources/read", {"uri": uri})["code"] == -32602
    assert client.error("resources/read", {"uri": "raft://box/lab:box-9"})["code"] == -32603

    reference = {"type": "ref/resource", "uri": "raft://box/{box}"}
    boxes = client.request(
        "completion/complete", {"ref": reference, "argument": {"name": "box", "value": "lab:"}}
    )
    assert boxes["completion"] == {"values": [box], "total": 1, "hasMore": False}
    reference = {"type": "ref/prompt", "name": "raft_task"}
    places = client.request(
        "completion/complete", {"ref": reference, "argument": {"name": "location", "value": "o"}}
    )
    assert places["completion"]["values"] == ["other"]

    prompts = client.request("prompts/list")["prompts"]
    assert [p["name"] for p in prompts] == ["raft_task", "raft_cleanup"] and "text" not in prompts[
        0
    ]
    prompt = client.request(
        "prompts/get",
        {"name": "raft_task", "arguments": {"task": "run {the} tests", "location": "lab"}},
    )
    words = prompt["messages"][0]["content"]["text"]
    assert "run {the} tests" in words and "Use location lab." in words
    assert client.error("prompts/get", {"name": "raft_task"})["code"] == -32602
    assert client.error("prompts/get", {"name": "nope"})["code"] == -32602

    # Part of a long inventory is not an inventory.
    note = Path(env["HOME"]).parent / "state" / "lab" / "box-1" / "note.json"
    short = note.read_text()
    note.write_text(json.dumps({"purpose": "x" * OUTPUT_LIMIT}))
    assert client.error("resources/read", {"uri": "raft://boxes"})["code"] == -32603
    reference = {"type": "ref/resource", "uri": "raft://box/{box}"}
    assert (
        client.error(
            "completion/complete", {"ref": reference, "argument": {"name": "box", "value": ""}}
        )["code"]
        == -32603
    )
    note.write_text(short)
    # Long diagnostics do not cut the records.
    noisy = note.parent.parent / "noisy"
    noisy.touch()
    assert box in client.request("resources/read", {"uri": "raft://boxes"})["contents"][0]["text"]
    noisy.unlink()
    client.close()
    print("context: resources, the box template, completion and prompts")


def scoped(env, box):
    client = Client(env, "--location", "other")
    refused = client.call("raft_exec", {"box": box, "command": ["true"]})
    assert (
        refused["isError"] and "only serves" in refused["structuredContent"]["errors"][0]["message"]
    )
    assert client.call("raft_list", {"location": "lab"})["isError"]
    assert client.error("resources/read", {"uri": "raft://box/lab%3Abox-1"})["code"] == -32602
    assert (
        client.error("tasks/get", {"taskId": encode_task(box, "job-1", 0)})["code"]
        == -32602
    )
    # Other locations are not described either, and tasks obey the tool limits.
    assert [r["location"] for r in client.call("raft_locations")["structuredContent"]["data"]] == [
        "other"
    ]
    assert (
        "lab"
        not in client.request("resources/read", {"uri": "raft://locations"})["contents"][0]["text"]
    )
    reference = {"type": "ref/prompt", "name": "raft_task"}
    suggested = client.request(
        "completion/complete", {"ref": reference, "argument": {"name": "location", "value": ""}}
    )
    assert suggested["completion"]["values"] == ["other"]
    reader = Client(env, "--read-only")
    address = {"taskId": encode_task(box, "job-1", 0)}
    assert reader.request("tasks/get", address)["status"] == "completed"
    assert "disabled" in reader.error("tasks/cancel", address)["message"]
    reader.close()
    # A task reads a job's state and output, so it needs both tools.
    for excluded in ("raft_job_status", "raft_job_logs"):
        reader = Client(env, "--exclude-tools", excluded)
        assert excluded in reader.error("tasks/get", address)["message"]
        plain = reader.call(
            "raft_exec", {"box": box, "command": ["true"], "detach": True}, capabilities=TASKS
        )
        assert "taskId" not in plain and plain["structuredContent"]["stdout"].startswith("job-")
        reader.close()
    # The controller default location (lab) is not this server's to report.
    report = client.call("raft_config")["structuredContent"]["data"][0]
    assert "location" not in report["defaults"] and list(report["policy"]) == ["other"]
    # An omitted location is the server's, not the controller default (lab).
    mine = client.call("raft_new")["structuredContent"]["stdout"].strip()
    assert mine == "other:box-1"
    assert mine in client.request("resources/read", {"uri": "raft://boxes"})["contents"][0]["text"]
    assert box not in client.call("raft_list")["structuredContent"]["stdout"]
    client.close()
    print("scope: a server started with --location stays on that location")
    return mine


def confirmation(env, box):
    client = Client(env, "--confirm-destructive")
    call = {"name": "raft_destroy", "arguments": {"box": box}}
    lacking = client.error("tools/call", call)
    assert lacking["code"] == -32021 and lacking["data"] == {
        "requiredCapabilities": {"elicitation": {}}
    }
    asked = client.request("tools/call", call, capabilities={"elicitation": {}})
    assert asked["resultType"] == "input_required" and "content" not in asked
    form = asked["inputRequests"]["confirm"]
    assert form["method"] == "elicitation/create" and box in form["params"]["message"]
    state = {"requestState": asked["requestState"]}
    for response in ({"action": "decline"}, {"action": "accept", "content": {"confirm": False}}):
        declined = client.request(
            "tools/call", {**call, **state, "inputResponses": {"confirm": response}}
        )
        assert (
            declined["isError"]
            and "not confirmed" in declined["structuredContent"]["errors"][0]["message"]
        )
    assert client.call("raft_info", {"box": box})["isError"] is False, (
        "a declined destroy changes nothing"
    )
    assert client.call("raft_destroy", {"box": box}, legacy=True)["isError"]
    accepted = {"confirm": {"action": "accept", "content": {"confirm": True}}}
    # An answer counts only for the operation it was asked about.
    other = {"name": "raft_stop", "arguments": {"box": box}}
    for retry in ({**call, "inputResponses": accepted}, {**other, **state}):
        again = client.request(
            "tools/call", {"inputResponses": accepted, **retry}, capabilities={"elicitation": {}}
        )
        assert again["resultType"] == "input_required" and again["requestState"]
    done = client.request("tools/call", {**call, **state, "inputResponses": accepted})
    assert done["isError"] is False
    assert client.call("raft_info", {"box": box})["isError"] is True
    client.close()
    print("confirmation: destructive tools wait for an elicited answer")


def installation(env, directory):
    home = Path(env["HOME"])

    def install(*arguments, expect=0):
        done = subprocess.run(
            [*RAFT_CMD, "mcp", "install", *arguments],
            env=env,
            capture_output=True,
            text=True,
        )
        assert done.returncode == expect, done.stderr
        return [json.loads(line) for line in done.stdout.splitlines()]

    harnesses = HARNESSES
    assert all(change["action"] == "added" for change in install(*harnesses, "--dry-run"))
    assert not (home / ".cursor").exists(), "a dry run writes nothing"

    # Existing entries, comments and a dotfile manager's symlink survive.
    codex = home / ".codex/config.toml"
    managed = directory / "dotfiles/config.toml"
    managed.parent.mkdir()
    managed.write_text(
        '# my codex settings\nmodel = "gpt"\n\n[mcp_servers.other]\ncommand = "other"  # keep\n\n'
        '[mcp_servers.raft]\ncommand = "old"\nargs = [\n  "stale",\n]\nstartup_timeout_sec = 30 # mine\n\n'
        '[mcp_servers.raft.env]\nA = "1"\n\n[profiles.x]\nmodel = "y"\n'
    )
    codex.parent.mkdir()
    codex.symlink_to(managed)
    cursor = home / ".cursor/mcp.json"
    cursor.parent.mkdir()
    cursor.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}, "theme": "dark"}))
    opencode = home / ".config/opencode/opencode.json"
    opencode.parent.mkdir(parents=True)
    opencode.write_text(
        '{\n  // comment with "quotes"\n  "theme": "a // b", /* c */\n  "mcp": {}, /* after a comma */\n}\n'
    )

    changes = {change["harness"]: change for change in install(*harnesses)}
    assert changes["codex"]["action"] == "updated" and changes["cursor"]["action"] == "added"
    assert all(change["action"] == "unchanged" for change in install(*harnesses)), (
        "a second run changes nothing"
    )
    if os.environ.get("RAFT_CLI"):
        expected_command = RAFT
        expected = ["mcp"]
    else:
        expected_command = sys.executable
        expected = [RAFT, "mcp"]
    for harness, change in changes.items():
        assert change["command"] == expected_command and change["args"] == expected, change
        assert Path(change["path"]).is_file(), harness

    assert codex.is_symlink()
    written = managed.read_text()
    saved = tomllib.loads(written)
    assert saved["mcp_servers"]["raft"] == {
        "command": expected_command,
        "args": expected,
        "startup_timeout_sec": 30,
        "env": {"A": "1"},
    }
    assert saved["mcp_servers"]["other"] == {"command": "other"} and saved["profiles"] == {
        "x": {"model": "y"}
    }
    for comment in ("# my codex settings", "# keep", "# mine"):
        assert comment in written
    assert json.loads(cursor.read_text()) == {
        "mcpServers": {
            "other": {"command": "x"},
            "raft": {"command": expected_command, "args": expected},
        },
        "theme": "dark",
    }
    assert json.loads(opencode.read_text()) == {
        "theme": "a // b",
        "mcp": {"raft": {"type": "local", "command": [expected_command, *expected], "enabled": True}},
    }

    # Server options become part of the entry, wherever they are written.
    pinned = install(
        "cursor",
        "--location",
        "lab",
        "--read-only",
        "--tools",
        "raft_list,raft_info",
        "--name",
        "raft-lab",
    )[0]
    assert pinned["action"] == "added"
    assert pinned["args"] == [
        *expected,
        "--location=lab",
        "--read-only",
        "--tools=raft_list,raft_info",
    ]
    before = subprocess.run(
        [*RAFT_CMD, "mcp", "--read-only", "--confirm-destructive", "install", "cursor"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert json.loads(before.stdout)["args"] == [
        *expected,
        "--read-only",
        "--confirm-destructive",
    ]
    assert json.loads(before.stdout)["action"] == "updated"

    # The written entry starts a working server.
    entry = json.loads(cursor.read_text())["mcpServers"]["raft-lab"]
    client = Client(env, command=[entry["command"], *entry["args"]])
    assert [tool["name"] for tool in client.request("tools/list")["tools"]] == [
        "raft_list",
        "raft_info",
    ]
    client.close()

    for arguments in (
        ["nope"],
        ["cursor", "--name", "bad name"],
        ["cursor", "--location", "missing"],
    ):
        install(*arguments, expect=2 if arguments == ["nope"] else 1)
    cursor.write_text("[1]")
    install("cursor", expect=1)
    codex.unlink()
    codex.write_text('mcp_servers = { raft = { command = "inline" } }\n')
    install("codex", expect=1)
    assert codex.read_text() == 'mcp_servers = { raft = { command = "inline" } }\n'
    print(f"install: {len(harnesses)} harness configs, idempotent, preserving and launchable")


def verify():
    with tempfile.TemporaryDirectory(prefix="raft-mcp-") as directory:
        directory = Path(directory)
        env = controller(directory)
        protocol(env)
        filters(env)
        box = workspace(env)
        tasks(env, box)
        context(env, box)
        mine = scoped(env, box)
        confirmation(env, mine)
        installation(env, directory)
    print("MCP verification passed; no live hosts or operator state used")


if __name__ == "__main__":
    verify()
