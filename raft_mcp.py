"""Model Context Protocol server on stdio, and its installer for agent harnesses.

Every tool is one `raft --json` child process, never a second call path into
Raft. A tool therefore validates, fails and reports exactly as the command does,
and the server holds no state: a restart loses nothing.

The server speaks MCP 2026-07-28, where each request carries its own protocol
version, and still answers the `initialize` handshake of earlier revisions.
Only stdio is served. An HTTP endpoint would hand root on every box to whoever
can reach the port, which a single-operator CLI should not offer.
"""

import argparse
import base64
from datetime import datetime, timezone
import hmac
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import urllib.parse

import raft_output

PROTOCOL = "2026-07-28"
# Revisions that open with `initialize`, newest first.
LEGACY_PROTOCOLS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]
META = "io.modelcontextprotocol/"
TASKS = META + "tasks"
# Tail of each output stream returned to the model. Build failures end with the
# cause, so the tail is the part worth the context it costs.
OUTPUT_LIMIT = 64 * 1024
# The host keeps a detached job's result for seven days after it finishes.
JOB_RETENTION_MS = 7 * 86400 * 1000
JOB_POLL_MS = 5000
# tasks/get reads a job's state and then its output.
TASK_TOOLS = {"raft_job_status", "raft_job_logs"}

INSTRUCTIONS = """Raft runs private Linux boxes on hosts the operator controls. \
Commands run as root inside a box, never on the controller.

Before creating a box, read raft_locations and raft_config for host notes, defaults \
and required note fields, and raft_capacity for room. Read raft_list and each box's \
note before touching a box you did not create; a handle does not make it yours.

Give every new box a purpose, an owner and a next step. Use raft_run for one-shot \
work: it creates a box, runs the command, collects artifacts and deletes the box. \
Use raft_new and raft_exec for work that spans several commands. raft_exec takes an \
argument array, not a shell string; pass ["bash", "-lc", "..."] for pipes and \
expansion. Pass detach for anything longer than a minute or two, then poll \
raft_job_status and read raft_job_logs.

Each result carries exitCode, stdout, stderr and any JSON records in data. Only \
exitCode 0 confirms tool success. Detached job tools include job.state and the \
guest's nullable job.exitCode; job logs include logs even when empty. After a \
transport error, inspect the box or job before \
rerunning a command that may already have run.

Snapshots, forks and restores need a stopped box. Stopping ends processes and \
deletes a disposable box. Destroy the boxes you created when the work is done, and \
confirm with raft_list."""

LOCATION = r"^[A-Za-z0-9][A-Za-z0-9_-]*$"
HANDLE = r"^[A-Za-z0-9][A-Za-z0-9_-]*:.+$"
NAME = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"


def text(description, pattern=None):
    schema = {"type": "string", "description": description}
    if pattern:
        schema["pattern"] = pattern
    return schema


def number(description, minimum=1):
    return {"type": "integer", "minimum": minimum, "description": description}


def flag(description):
    return {"type": "boolean", "description": description}


BOX = text("Exact LOCATION:BOX handle from raft_new or raft_list", HANDLE)
JOB = text("Job ID returned by raft_exec with detach", r"^[^-\s]\S*$")
SNAPSHOT = text("Snapshot name: letters, digits, _ or -, up to 64 characters", NAME)
ONE_LOCATION = text("Configured location; see raft_locations", LOCATION)
ANY_LOCATION = text("Only this location (default: every configured location)", LOCATION)
TTL = number("Lifetime in seconds, 60 to 2592000", 60)
CPU = {
    "description": 'CPU limit: 2, "0.5" or low-priority "shared"',
    # Fractions are strings: JSON Schema cannot limit a number's decimals exactly.
    "anyOf": [
        {"type": "integer", "minimum": 1},
        {"type": "string", "pattern": r"^(shared|0\.[1-9]\d?|[1-9]\d*(\.\d{1,2})?)$"},
    ],
}
MEMORY = text(
    "RAM, e.g. 4GiB or 512MiB", r"^([1-9]\d*GiB|(25[6-9]|2[6-9]\d|[3-9]\d\d|[1-9]\d{3,})MiB)$"
)
LOW_DISK = flag("Skip the free disk check")
NOTE = {
    "purpose": text("Box note: what the box is for"),
    "owner": text("Box note: who uses the box"),
    "next": text("Box note: what happens to the box next"),
}
SIZING = {
    "location": ONE_LOCATION,
    "cpu": CPU,
    "memory": MEMORY,
    "disk": text(
        "Own fixed-size disk such as 20GiB, or shared for the shared pool",
        r"^([1-9][0-9]*GiB|shared)$",
    ),
    "allow_low_disk": LOW_DISK,
    "vm": flag("Boot a virtual machine from the location's pinned VM image"),
    "from": text(
        "LOCATION:BOX/SNAPSHOT to copy instead of the image, filesystem secrets included",
        r"^[A-Za-z0-9][A-Za-z0-9_-]*:.+/[A-Za-z0-9][A-Za-z0-9_-]*$",
    ),
    **NOTE,
}
ARGV = {
    "type": "array",
    "minItems": 1,
    "items": {"type": "string"},
    "description": 'Command as an argument array, e.g. ["bash", "-lc", "make test"]',
}
RESULT_SCHEMA = {
    "type": "object",
    "required": ["exitCode"],
    "properties": {
        "exitCode": {
            "type": "integer",
            "description": "CLI/tool status; 0 does not imply a detached job completed",
        },
        "job": {"type": "object", "description": "Guest job state, including its own exitCode"},
        "logs": {
            "type": "string",
            "description": "Retained job output; empty string means no logs yet",
        },
        "data": {"type": "array", "description": "JSON records the command reported"},
        "stdout": {"type": "string"},
        "stderr": {"type": "string"},
        "errors": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"code": {"type": "string"}, "message": {"type": "string"}},
            },
        },
        "truncated": {
            "type": "boolean",
            "description": f"True when only the last {OUTPUT_LIMIT} bytes of a stream are shown",
        },
    },
}


def options(arguments, *keys):
    """Render optional arguments as --key=value, which no value can turn into a flag."""
    rendered = []
    for key in keys:
        value = arguments.get(key)
        if value is True:
            rendered.append("--" + key.replace("_", "-"))
        elif value is not None and value is not False:
            rendered.append(f"--{key.replace('_', '-')}={value}")
    return rendered


def lifecycle(arguments):
    if "disposable" not in arguments:
        return []
    return ["--disposable" if arguments["disposable"] else "--persistent"]


def run_argv(a):
    pulls = [part for pair in a.get("pull", []) for part in ("--pull", *pair)]
    return [
        "run",
        *options(a, *SIZING, "timeout", "push", "push_all", "cwd"),
        *pulls,
        "--",
        *a["command"],
    ]


# Validated values such as handles go before "--" and free text after it, so
# neither can be read as an option.
TOOLS = {}


def tool(name, title, description, properties, required, argv, **hints):
    TOOLS["raft_" + name] = {
        "title": title,
        "description": description,
        "properties": properties,
        "required": required,
        "argv": argv,
        "read_only": hints.get("read_only", False),
        "destructive": hints.get("destructive", False),
        "idempotent": hints.get("idempotent", False),
        "open_world": hints.get("open_world", False),
    }


def box_tool(name, title, description, extra=None, required=(), before=(), after=(), **hints):
    """A tool that acts on one box: options, the handle, then validated positionals."""
    tool(
        name,
        title,
        description,
        {"box": BOX, **(extra or {})},
        ["box", *required],
        lambda a: [
            name.replace("job_", "").replace("_", "-"),
            *options(a, *before),
            a["box"],
            *(a[key] for key in after),
        ],
        **hints,
    )


tool(
    "locations",
    "List locations",
    "List configured locations and their operator notes without contacting any host.",
    {},
    [],
    lambda a: ["locations"],
    read_only=True,
)
for report, title, description in [
    (
        "config",
        "Show defaults and policy",
        "Show defaults for new boxes and each host's required note fields and retention.",
    ),
    ("doctor", "Check host health", "Check host services, the expiry worker and storage."),
    ("list", "List boxes", "List boxes with state, deadlines, disk and ownership note."),
]:
    tool(
        report,
        title,
        description,
        {"location": ANY_LOCATION},
        [],
        lambda a, report=report: [report, *options(a, "location")],
        read_only=True,
    )
tool(
    "capacity",
    "Estimate host capacity",
    "Report host CPU, RAM and disk headroom and live box use. Advisory, not a quota.",
    {
        "location": ANY_LOCATION,
        "disk": flag("Measure each box's disk use too; can take minutes"),
    },
    [],
    lambda a: ["capacity", *options(a, "location", "disk")],
    read_only=True,
)
box_tool(
    "info",
    "Inspect a box",
    "Read a box's native metadata without starting guest processes.",
    read_only=True,
)
box_tool(
    "usage",
    "Measure box usage",
    "Report a running box's CPU, memory and filesystem use.",
    read_only=True,
)
box_tool("snapshots", "List snapshots", "List a box's named snapshots.", read_only=True)
box_tool(
    "job_status",
    "Check a detached job",
    "Read a detached job's state and exit code. Works after the box is gone.",
    {"job": JOB},
    ["job"],
    after=["job"],
    read_only=True,
)
box_tool(
    "job_logs",
    "Read detached job output",
    "Read the first 1 MiB of a detached job's combined output, kept for seven days.",
    {"job": JOB},
    ["job"],
    after=["job"],
    read_only=True,
)
tool(
    "new",
    "Create a box",
    "Create a box and return its handle on stdout. Guest services may not be ready yet.",
    {**SIZING, "ttl": TTL, "disposable": flag("Delete on stop or expiry; false keeps the disk")},
    [],
    lambda a: ["new", *options(a, *SIZING, "ttl"), *lifecycle(a)],
)
tool(
    "exec",
    "Run a command in a box",
    "Run a command as root in /workspace and return its exit code and output. "
    "With detach, return a job ID at once and keep running on the host.",
    {
        "box": BOX,
        "command": ARGV,
        "detach": flag("Run in the background and return a job ID"),
        "stdin": text("Text piped to the command's stdin; not available with detach"),
    },
    ["box", "command"],
    lambda a: ["exec", *options(a, "detach"), a["box"], "--", *a["command"]],
    open_world=True,
)
tool(
    "run",
    "Run a one-shot job",
    "Create a temporary box, run one command, collect artifacts and delete the box.",
    {
        **SIZING,
        "command": ARGV,
        "timeout": number("Total deadline in seconds (default: 600)"),
        "push": text("Controller directory to upload: Git-tracked and unignored files only"),
        "push_all": text("Controller directory to upload whole, ignored and hidden files included"),
        "cwd": text("Guest working directory", r"^/"),
        "pull": {
            "type": "array",
            "description": "Pairs of [guest directory, new controller directory] collected before cleanup",
            "items": {
                "type": "array",
                "minItems": 2,
                "maxItems": 2,
                "items": {"type": "string", "pattern": "^[^-]"},
            },
        },
    },
    ["command"],
    run_argv,
    open_world=True,
)
box_tool(
    "stop",
    "Stop a box",
    "Stop a box's processes. A persistent box keeps its disk; a disposable box is deleted.",
    destructive=True,
)
box_tool(
    "resume",
    "Resume a box",
    "Start a stopped box with a new lifetime.",
    {"ttl": TTL, "cpu": CPU, "memory": MEMORY, "allow_low_disk": LOW_DISK},
    ["ttl"],
    before=["ttl", "cpu", "memory", "allow_low_disk"],
)
box_tool(
    "extend",
    "Extend a box",
    "Reset a running box's deadline to now plus ttl.",
    {"ttl": TTL},
    ["ttl"],
    before=["ttl"],
    idempotent=True,
)
box_tool(
    "destroy",
    "Destroy a box",
    "Permanently delete a box and all its snapshots.",
    destructive=True,
    idempotent=True,
)
tool(
    "note",
    "Set a box note",
    "Replace a box's whole note, or clear it.",
    {"box": BOX, **NOTE, "clear": flag("Remove the note")},
    ["box"],
    lambda a: ["note", *options(a, *NOTE, "clear"), a["box"]],
    idempotent=True,
)
for transfer, title, description in [
    (
        "upload",
        "Upload to a box",
        "Copy a controller file to an absolute guest path. With recursive, copy a directory to a new guest path.",
    ),
    (
        "download",
        "Download from a box",
        "Copy an absolute guest path to the controller. With recursive, copy a directory to a new controller path.",
    ),
]:
    tool(
        transfer,
        title,
        description,
        {
            "box": BOX,
            "source": text("Source path"),
            "destination": text("Destination path"),
            "recursive": flag("Copy a directory"),
        },
        ["box", "source", "destination"],
        lambda a, transfer=transfer: [
            transfer,
            *options(a, "recursive"),
            a["box"],
            "--",
            a["source"],
            a["destination"],
        ],
    )
tool(
    "sync",
    "Sync source into a box",
    "Update a guest directory from a controller directory with rsync. Guest-only files stay.",
    {
        "box": BOX,
        "source": text("Controller directory"),
        "destination": text("Absolute guest directory"),
        "all": flag("Include ignored and hidden files; check them for secrets first"),
        "dry_run": flag("Report changes without writing"),
    },
    ["box", "source", "destination"],
    lambda a: [
        "sync",
        *options(a, "all", "dry_run"),
        a["box"],
        "--",
        a["source"],
        a["destination"],
    ],
    idempotent=True,
)
box_tool(
    "snapshot",
    "Snapshot a box",
    "Save a named disk snapshot of a stopped persistent box.",
    {"name": SNAPSHOT},
    ["name"],
    after=["name"],
)
box_tool(
    "snapshot_delete",
    "Delete a snapshot",
    "Permanently delete one named snapshot.",
    {"name": SNAPSHOT},
    ["name"],
    after=["name"],
    destructive=True,
    idempotent=True,
)
box_tool(
    "restore",
    "Restore a snapshot",
    "Replace a stopped box's files with a named snapshot. Later disk changes are lost.",
    {"name": SNAPSHOT},
    ["name"],
    after=["name"],
    destructive=True,
    idempotent=True,
)
tool(
    "fork",
    "Fork a box",
    "Copy a stopped box on its host, files and secrets included, and start the copy.",
    {
        "box": BOX,
        "ttl": TTL,
        "cpu": CPU,
        "memory": MEMORY,
        "allow_low_disk": LOW_DISK,
        "disposable": flag("Delete the copy on stop or expiry"),
        **NOTE,
    },
    ["box", "ttl"],
    lambda a: [
        "fork",
        *options(a, "ttl", "cpu", "memory", "allow_low_disk", "disposable", *NOTE),
        a["box"],
    ],
)
box_tool(
    "job_cancel",
    "Cancel a detached job",
    "Stop a detached job and its child processes. Its output stays readable.",
    {"job": JOB},
    ["job"],
    after=["job"],
    idempotent=True,
)

WITHHELD = (
    "ssh, forward and desktop need a terminal or a foreground tunnel; host, policy, "
    "plugin, config set, gc, prune, backup, recover and self-update change more than "
    "one box and stay with the operator at the terminal"
)

RESOURCES = [
    {
        "uri": "raft://locations",
        "name": "locations",
        "title": "Raft locations",
        "description": "Configured locations and their operator notes",
        "mimeType": "application/json",
    },
    {
        "uri": "raft://boxes",
        "name": "boxes",
        "title": "Raft boxes",
        "description": "Every box with its state, deadlines and ownership note",
        "mimeType": "application/json",
    },
]
BOX_TEMPLATE = "raft://box/{box}"
RESOURCE_TEMPLATES = [
    {
        "uriTemplate": BOX_TEMPLATE,
        "name": "box",
        "title": "Raft box",
        "description": "One box's native metadata, by LOCATION:BOX handle",
        "mimeType": "application/json",
    }
]
PROMPTS = {
    "raft_task": {
        "title": "Run a task in a Raft box",
        "description": "Do a piece of work in a box you create, verify it and clean up",
        "arguments": [
            {"name": "task", "description": "What to do", "required": True},
            {"name": "location", "description": "Location to use"},
        ],
        "text": "Do this in a Raft box: {task}\n\n{where}Read raft_config and raft_capacity "
        "first. Create the box with a purpose, an owner and a next step, sized for the work. "
        "Use raft_run when one command is enough. Detach anything long and poll the job. "
        "Check each exitCode. Collect what I need before cleanup, then destroy the boxes "
        "you created and confirm with raft_list. Report what ran, the result and anything "
        "you left behind.",
    },
    "raft_cleanup": {
        "title": "Review Raft boxes",
        "description": "List boxes, read their notes and propose what to stop or destroy",
        "arguments": [{"name": "location", "description": "Only this location"}],
        "text": "Review my Raft boxes. {where}Read raft_list and raft_capacity. Group the "
        "boxes by owner and purpose from their notes, and flag boxes with no note, a "
        "passed deadline or a pending deletion. Propose what to stop or destroy and why. "
        "Change nothing until I confirm.",
    },
}


class RpcError(Exception):
    def __init__(self, code, message, data=None):
        super().__init__(message)
        self.code = code
        self.data = data


def invalid(message):
    return RpcError(-32602, message)


def matches(schema, value):
    if "anyOf" in schema:
        return any(matches(option, value) for option in schema["anyOf"])
    kind = schema["type"]
    if kind == "string":
        # JSON Schema's $ and \d are stricter than Python's, which also accept a
        # trailing newline and non-ASCII digits.
        pattern = re.sub(r"\$$", r"\\Z", schema.get("pattern", ""))
        return (
            isinstance(value, str)
            and "\0" not in value
            and re.search(pattern, value, re.ASCII) is not None
        )
    if kind == "integer":
        return type(value) is int and value >= schema.get("minimum", value)
    if kind == "boolean":
        return type(value) is bool
    return (
        isinstance(value, list)
        and schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", len(value))
        and all(matches(schema["items"], item) for item in value)
    )


def check(definition, arguments):
    """Enforce the advertised schema. Argument safety rests on its patterns."""
    properties = definition["properties"]
    if not isinstance(arguments, dict):
        raise ValueError("arguments must be an object")
    unknown = sorted(set(arguments) - set(properties))
    if unknown:
        raise ValueError(f"Unknown arguments: {', '.join(unknown)}. Known: {', '.join(properties)}")
    missing = [key for key in definition["required"] if key not in arguments]
    if missing:
        raise ValueError("Missing arguments: " + ", ".join(missing))
    for key, value in arguments.items():
        if not matches(properties[key], value):
            raise ValueError(
                f"Invalid {key}: expected {json.dumps({k: v for k, v in properties[key].items() if k != 'description'})}"
            )


def describe(name, definition):
    return {
        "name": name,
        "title": definition["title"],
        "description": definition["description"],
        "inputSchema": {
            "type": "object",
            "properties": definition["properties"],
            "required": definition["required"],
            "additionalProperties": False,
        },
        "outputSchema": RESULT_SCHEMA,
        "annotations": {
            "readOnlyHint": definition["read_only"],
            "destructiveHint": definition["destructive"],
            "idempotentHint": definition["idempotent"],
            "openWorldHint": definition["open_world"],
        },
    }


def tool_result(outcome):
    """One text block of the same JSON, for clients that do not read structuredContent."""
    return {
        "content": [{"type": "text", "text": json.dumps(outcome)}],
        "structuredContent": outcome,
        "isError": outcome["exitCode"] != 0,
    }


def refusal(message):
    return tool_result({"exitCode": 2, "errors": [{"code": "usage", "message": message}]})


def timestamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Tail:
    """The last OUTPUT_LIMIT bytes of a stream."""

    def __init__(self):
        self.kept = bytearray()
        self.dropped = False

    def add(self, chunk):
        self.kept += chunk
        if len(self.kept) > OUTPUT_LIMIT:
            del self.kept[: len(self.kept) - OUTPUT_LIMIT]
            self.dropped = True


class Server:
    def __init__(self, command, version, *, location, read_only, confirm_destructive, names):
        self.command = command
        self.version = version
        self.location = location
        self.confirm_destructive = confirm_destructive
        self.tools = {
            name: definition
            for name, definition in TOOLS.items()
            if name in names and (definition["read_only"] or not read_only)
        }
        self.lock = threading.Lock()
        self.output = None
        # Request key -> its running raft process, or None before one starts.
        self.active = {}
        self.cancelled = set()
        # Signs confirmation requests; a restarted server asks again.
        self.secret = os.urandom(32)

    # Transport

    def send(self, message):
        encoded = json.dumps(message).encode() + b"\n"
        with self.lock:
            self.output.write(encoded)
            self.output.flush()

    def serve(self, source, output):
        """Answer requests until stdin closes, then let running commands finish."""
        self.output = output
        workers = []
        for line in source:
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except ValueError as error:
                self.send(self.failure(None, RpcError(-32700, f"Parse error: {error}")))
                continue
            valid = (
                isinstance(message, dict)
                and message.get("jsonrpc") == "2.0"
                and isinstance(message.get("method"), str)
            )
            if not valid:
                # A response to a request this server never makes is dropped too.
                if isinstance(message, dict) and "id" in message and "result" not in message:
                    self.send(self.failure(message["id"], RpcError(-32600, "Invalid Request")))
                continue
            if "id" not in message:
                if message["method"] == "notifications/cancelled":
                    self.cancel(message.get("params"))
                continue
            # One thread per request: a long exec must not block a cancellation
            # or a status check that arrives behind it.
            with self.lock:
                self.active[json.dumps(message["id"])] = None
            worker = threading.Thread(target=self.answer, args=(message,))
            worker.start()
            workers.append(worker)
        for worker in workers:
            worker.join()

    def failure(self, identifier, error):
        body = {"code": error.code, "message": str(error)}
        if error.data is not None:
            body["data"] = error.data
        return {"jsonrpc": "2.0", "id": identifier, "error": body}

    def answer(self, message):
        key = json.dumps(message["id"])
        try:
            response = {"jsonrpc": "2.0", "id": message["id"], "result": self.handle(message, key)}
        except RpcError as error:
            response = self.failure(message["id"], error)
        except Exception as error:
            response = self.failure(message["id"], RpcError(-32603, f"Internal error: {error}"))
        with self.lock:
            self.active.pop(key, None)
            cancelled = key in self.cancelled
            self.cancelled.discard(key)
        # A cancelled request gets no response.
        if not cancelled:
            self.send(response)

    def cancel(self, params):
        if not isinstance(params, dict):
            return
        key = json.dumps(params.get("requestId"))
        with self.lock:
            if key not in self.active:
                return
            self.cancelled.add(key)
            process = self.active[key]
        if process is not None:
            interrupt(process)

    # Running raft

    def raft(self, argv, key=None, *, stdin=None, progress=None, records=False):
        """Run one `raft --json` command and fold its event stream into an outcome.

        With records, a cut stdout is an error: part of an inventory would read as all of it.
        """
        process = subprocess.Popen(
            [*self.command, "--json", *argv],
            stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
            stdout=subprocess.PIPE,
            env={**os.environ, "RAFT_NO_UPDATE_CHECK": "1"},
        )
        if key is not None:
            with self.lock:
                self.active[key] = process
                cancelled = key in self.cancelled
            if cancelled:
                interrupt(process)
        if stdin is not None:
            threading.Thread(target=feed, args=(process.stdin, stdin.encode()), daemon=True).start()
        streams = {"stdout": Tail(), "stderr": Tail()}
        outcome = {"exitCode": None}
        for line in process.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            kind = event.get("type")
            if kind in streams:
                chunk = base64.b64decode(event["data"])
                streams[kind].add(chunk)
                if progress:
                    progress(chunk)
            elif kind == "data":
                outcome.setdefault("data", []).append(event["value"])
            elif kind == "error":
                outcome.setdefault("errors", []).append(
                    {"code": event["code"], "message": event["message"]}
                )
            elif kind == "exit":
                outcome["exitCode"] = event["code"]
        status = process.wait()
        if outcome["exitCode"] is None:
            # Killed before it could report: use the shell convention for signals.
            outcome["exitCode"] = 128 - status if status < 0 else status or 1
        for kind, stream in streams.items():
            if stream.kept:
                outcome[kind] = stream.kept.decode(errors="replace")
            if stream.dropped:
                outcome["truncated"] = True
        if records and streams["stdout"].dropped:
            raise RpcError(
                -32603, f"Raft printed more than {OUTPUT_LIMIT} bytes; the records are incomplete"
            )
        return outcome

    def reporter(self, meta):
        """Stream output as progress to a caller that sent a progressToken."""
        token = meta.get("progressToken")
        if token is None:
            return None
        state = {"bytes": 0, "sent": 0.0}

        def report(chunk):
            state["bytes"] += len(chunk)
            lines = chunk.decode(errors="replace").strip().splitlines()
            # At most one a second: a build can print thousands of lines.
            if lines and time.monotonic() - state["sent"] >= 1:
                state["sent"] = time.monotonic()
                self.send(
                    {
                        "jsonrpc": "2.0",
                        "method": "notifications/progress",
                        "params": {
                            "progressToken": token,
                            "progress": state["bytes"],
                            "message": lines[-1][:200],
                        },
                    }
                )

        return report

    # Requests

    def handle(self, message, key):
        method = message["method"]
        params = message.get("params", {})
        if not isinstance(params, dict):
            raise invalid("params must be an object")
        meta = params.get("_meta")
        meta = meta if isinstance(meta, dict) else {}
        # Earlier revisions also allow _meta, for progressToken, so only the
        # namespaced version key marks a request as modern.
        modern = META + "protocolVersion" in meta
        if modern:
            requested = meta[META + "protocolVersion"]
            if requested != PROTOCOL:
                raise RpcError(
                    -32022,
                    "Unsupported protocol version",
                    {"supported": [PROTOCOL], "requested": requested},
                )
            if not isinstance(meta.get(META + "clientCapabilities"), dict):
                raise invalid(f"_meta.{META}clientCapabilities is required and must be an object")
        handlers = {
            "tools/list": lambda: {"tools": [describe(n, d) for n, d in self.tools.items()]},
            "tools/call": lambda: self.call(params, meta, modern, key),
            "resources/list": lambda: {"resources": RESOURCES},
            "resources/templates/list": lambda: {"resourceTemplates": RESOURCE_TEMPLATES},
            "resources/read": lambda: self.read(params, key),
            "prompts/list": lambda: {
                "prompts": [
                    {"name": name, **{k: v for k, v in prompt.items() if k != "text"}}
                    for name, prompt in PROMPTS.items()
                ]
            },
            "prompts/get": lambda: self.prompt(params),
            "completion/complete": lambda: self.complete(params, key),
        }
        capabilities = {"tools": {}, "resources": {}, "prompts": {}, "completions": {}}
        if modern:
            handlers |= {
                "server/discover": lambda: {
                    "supportedVersions": [PROTOCOL],
                    "capabilities": {**capabilities, "extensions": {TASKS: {}}},
                    "instructions": INSTRUCTIONS,
                },
                "tasks/get": lambda: self.task(params, key),
                "tasks/cancel": lambda: self.task_cancel(params, key),
            }
        else:
            handlers |= {
                "initialize": lambda: {
                    "protocolVersion": params.get("protocolVersion")
                    if params.get("protocolVersion") in LEGACY_PROTOCOLS
                    else LEGACY_PROTOCOLS[0],
                    "capabilities": capabilities,
                    "serverInfo": {"name": "raft", "version": self.version},
                    "instructions": INSTRUCTIONS,
                },
                "ping": lambda: {},
            }
        if method not in handlers:
            raise RpcError(-32601, "Method not found: " + method)
        result = handlers[method]()
        if modern:
            result.setdefault("resultType", "complete")
            result["_meta"] = {META + "serverInfo": {"name": "raft", "version": self.version}}
            if method in {"resources/read", "server/discover"} or method.endswith("/list"):
                # Lists are fixed for the life of the process; box state is not.
                live = method == "resources/read"
                result |= (
                    {"ttlMs": 0, "cacheScope": "private"}
                    if live
                    else {"ttlMs": 3600000, "cacheScope": "public"}
                )
        return result

    def scope(self, arguments):
        """Keep a server started with --location on that location."""
        if self.location is None:
            return
        if arguments.setdefault("location", self.location) != self.location:
            raise ValueError(f"This server only serves location {self.location}")
        for key in ("box", "from"):
            if key in arguments and not arguments[key].startswith(self.location + ":"):
                raise ValueError(f"This server only serves boxes at {self.location}")

    def visible(self, records):
        """Drop records of other locations, so a scoped server does not describe them."""
        return [
            record
            for record in records
            if self.location is None
            or not isinstance(record, dict)
            or record.get("location", self.location) == self.location
        ]

    def call(self, params, meta, modern, key):
        name = params.get("name")
        if name not in self.tools:
            hidden = " It is disabled on this server." if name in TOOLS else ""
            raise invalid(
                f"Unknown tool {name!r}.{hidden} Available: {', '.join(self.tools)}. "
                f"Not offered over MCP: {WITHHELD}."
            )
        definition = self.tools[name]
        arguments = params.get("arguments", {})
        # A call the model got wrong is a tool result it can read and correct,
        # not a protocol error.
        try:
            check(definition, arguments)
            self.scope(arguments)
            if "stdin" in arguments and arguments.get("detach"):
                raise ValueError("stdin is not available with detach")
        except ValueError as error:
            return refusal(str(error))
        capabilities = meta.get(META + "clientCapabilities", {})
        if definition["destructive"] and self.confirm_destructive:
            pending = self.confirm(name, arguments, params, capabilities, modern)
            if pending:
                return pending
        status_record = None
        if name == "raft_job_logs":
            # Read status before logs so a completed status never pairs with stale
            # earlier output (raft_jobs writes output before saving terminal state).
            status = self.raft(["status", arguments["box"], arguments["job"]], key, records=True)
            records = records_of(status)
            if status["exitCode"] or len(records) != 1:
                return tool_result(
                    {
                        **status,
                        "exitCode": status["exitCode"] or 1,
                        "errors": status.get("errors")
                        or [{"code": "operation", "message": "Job status is unreadable"}],
                    }
                )
            status_record = records[0]
        outcome = self.raft(
            definition["argv"](arguments),
            key,
            stdin=arguments.get("stdin"),
            progress=self.reporter(meta),
        )
        if "data" in outcome:
            outcome["data"] = self.visible(outcome["data"])
            if name == "raft_config" and self.location:
                # The controller default may name another location.
                for report in outcome["data"]:
                    report.get("defaults", {}).pop("location", None)
        if name == "raft_job_status" and not outcome["exitCode"]:
            records = records_of(outcome)
            if len(records) != 1:
                return tool_result(
                    {
                        **outcome,
                        "exitCode": 1,
                        "errors": [{"code": "operation", "message": "Job status is unreadable"}],
                    }
                )
            outcome["job"] = records[0]
        elif name == "raft_job_logs" and not outcome["exitCode"]:
            outcome["job"] = status_record
            outcome["logs"] = outcome.get("stdout", "")
        job = outcome.get("stdout", "").strip()
        # Only a client that declared the extension on this request may get a task,
        # and only from a server whose tools let tasks/get read it back.
        tasks = TASKS in capabilities.get("extensions", {}) and TASK_TOOLS <= set(self.tools)
        if name == "raft_exec" and arguments.get("detach") and tasks and not outcome["exitCode"]:
            now = int(time.time())
            return {
                "resultType": "task",
                "taskId": encode_task(arguments["box"], job, now),
                "status": "working",
                "statusMessage": f"Detached job {job} in {arguments['box']}",
                "createdAt": timestamp(now),
                "lastUpdatedAt": timestamp(now),
                "ttlMs": JOB_RETENTION_MS,
                "pollIntervalMs": JOB_POLL_MS,
            }
        return tool_result(outcome)

    def confirm(self, name, arguments, params, capabilities, modern):
        """Ask the person, through the client, before a destructive tool runs.

        The request state signs the tool and its arguments, so an answer only
        counts for the operation the person saw.
        """
        if not modern:
            return refusal(
                f"{name} needs a confirmation this client cannot show. The server runs with "
                f"--confirm-destructive, which needs MCP {PROTOCOL} elicitation."
            )
        responses = params.get("inputResponses")
        response = responses.get("confirm") if isinstance(responses, dict) else None
        operation = json.dumps([name, arguments], sort_keys=True).encode()
        state = hmac.new(self.secret, operation, "sha256").hexdigest()
        answered = hmac.compare_digest(str(params.get("requestState")).encode(), state.encode())
        if not isinstance(response, dict) or not answered:
            if "elicitation" not in capabilities:
                raise RpcError(
                    -32021,
                    "Missing required client capability",
                    {"requiredCapabilities": {"elicitation": {}}},
                )
            target = arguments["box"] + (
                f" snapshot {arguments['name']}" if "name" in arguments else ""
            )
            return {
                "resultType": "input_required",
                "requestState": state,
                "inputRequests": {
                    "confirm": {
                        "method": "elicitation/create",
                        "params": {
                            "mode": "form",
                            "message": f"{self.tools[name]['title']}: {target}. "
                            f"{self.tools[name]['description']}",
                            "requestedSchema": {
                                "type": "object",
                                "properties": {
                                    "confirm": {
                                        "type": "boolean",
                                        "title": "Confirm",
                                        "description": "Run this operation",
                                    }
                                },
                                "required": ["confirm"],
                            },
                        },
                    }
                },
            }
        content = response.get("content")
        accepted = response.get("action") == "accept" and isinstance(content, dict)
        if not accepted or content.get("confirm") is not True:
            return refusal(f"{name} was not confirmed; nothing changed")
        return None

    def read(self, params, key):
        uri = params.get("uri")
        prefix = BOX_TEMPLATE.removesuffix("{box}")
        try:
            if uri == "raft://locations":
                argv = ["locations"]
            elif uri == "raft://boxes":
                argv = ["list", *options({"location": self.location}, "location")]
            elif isinstance(uri, str) and uri.startswith(prefix):
                box = urllib.parse.unquote(uri.removeprefix(prefix))
                check({"properties": {"box": BOX}, "required": []}, {"box": box})
                self.scope({"box": box})
                argv = ["info", box]
            else:
                raise ValueError(f"Unknown resource {uri!r}")
        except ValueError as error:
            raise invalid(str(error)) from error
        outcome = self.raft(argv, key, records=True)
        if outcome["exitCode"]:
            raise RpcError(-32603, f"Could not read {uri}", outcome)
        records = self.visible(records_of(outcome))
        # A box is one record; the inventories are lists.
        body = records[0] if argv[0] == "info" and records else records
        return {
            "contents": [{"uri": uri, "mimeType": "application/json", "text": json.dumps(body)}]
        }

    def prompt(self, params):
        definition = PROMPTS.get(params.get("name"))
        if definition is None:
            raise invalid(f"Unknown prompt {params.get('name')!r}. Available: {', '.join(PROMPTS)}")
        arguments = params.get("arguments") or {}
        values = {}
        for argument in definition["arguments"]:
            value = arguments.get(argument["name"], "") if isinstance(arguments, dict) else ""
            if not isinstance(value, str) or (argument.get("required") and not value.strip()):
                raise invalid(f"Prompt argument {argument['name']} must be a non-empty string")
            values[argument["name"]] = value
        location = values.get("location") or self.location
        values["where"] = f"Use location {location}. " if location else ""
        return {
            "description": definition["description"],
            "messages": [
                {
                    "role": "user",
                    "content": {"type": "text", "text": definition["text"].format(**values)},
                }
            ],
        }

    def complete(self, params, key):
        """Suggest locations and box handles for prompt and resource arguments."""
        argument = params.get("argument")
        if not isinstance(argument, dict) or not isinstance(argument.get("value"), str):
            raise invalid("argument must carry a name and a string value")
        if argument.get("name") == "location":
            records = self.visible(self.raft(["locations"], key).get("data", []))
            values = [record["location"] for record in records]
        elif argument.get("name") == "box":
            argv = ["list", *options({"location": self.location}, "location")]
            values = [
                record["box"]
                for record in records_of(self.raft(argv, key, records=True))
                if isinstance(record.get("box"), str)
            ]
        else:
            values = []
        values = sorted(value for value in values if value.startswith(argument["value"]))
        return {
            "completion": {
                "values": values[:100],
                "total": len(values),
                "hasMore": len(values) > 100,
            }
        }

    # Tasks: a detached job on the host, addressed without server state.

    def task_target(self, params, tools):
        # A task is another route to job tools, so it needs those tools enabled.
        missing = sorted(tools - set(self.tools))
        if missing:
            raise invalid(f"Tasks need {missing[0]}, which is disabled on this server")
        try:
            box, job, created = decode_task(params.get("taskId"))
            check(
                {"properties": {"box": BOX, "job": JOB}, "required": []}, {"box": box, "job": job}
            )
            self.scope({"box": box})
        except (ValueError, TypeError) as error:
            raise invalid(f"Unknown task: {error}") from error
        return box, job, created

    def task(self, params, key):
        box, job, created = self.task_target(params, TASK_TOOLS)
        # Read the clock first, so a later poll cannot report an earlier finish.
        now = time.time()
        status = self.raft(["status", box, job], key, records=True)
        records = records_of(status)
        if status["exitCode"] or not records:
            raise RpcError(-32602, "Unknown task or unreadable job status", status)
        record = records[0]
        state = record.get("state")
        finished = record.get("finishedAt")
        task = {
            "taskId": params["taskId"],
            "status": "working",
            "statusMessage": f"Job {job} in {box} is {state}",
            "createdAt": timestamp(created),
            "lastUpdatedAt": timestamp(finished if isinstance(finished, int) else now),
            "ttlMs": JOB_RETENTION_MS,
            "pollIntervalMs": JOB_POLL_MS,
        }
        if state == "completed":
            logs = self.raft(["logs", box, job], key)
            if logs["exitCode"]:
                # Reporting completion without output would read as an empty result.
                raise RpcError(
                    -32603, "The job completed but its output is unreadable; retry", logs
                )
            outcome = {"exitCode": record.get("exitCode")}
            outcome |= {k: logs[k] for k in ("stdout", "truncated") if k in logs}
            if record.get("droppedBytes"):
                outcome["truncated"] = True
            task |= {
                "status": "completed",
                "result": {"resultType": "complete", **tool_result(outcome)},
            }
        elif state == "cancelled":
            task["status"] = "cancelled"
        elif state in {"interrupted", "failed"}:
            reason = record.get("error") or f"Job was {state}; no exit code was confirmed"
            task |= {"status": "failed", "error": {"code": -32603, "message": reason}}
        return task

    def task_cancel(self, params, key):
        box, job, _ = self.task_target(params, {"raft_job_cancel"})
        outcome = self.raft(["cancel", box, job], key)
        if outcome["exitCode"]:
            raise RpcError(-32603, "Could not cancel the job; inspect it before retrying", outcome)
        return {}


def interrupt(process):
    """SIGINT lets raft clean up as it does for Ctrl+C; `raft run` deletes its box."""
    if os.name == "nt":
        process.terminate()
    else:
        try:
            process.send_signal(signal.SIGINT)
        except ProcessLookupError:
            pass


def feed(pipe, content):
    try:
        pipe.write(content)
        pipe.close()
    except OSError:
        # The command exited without reading its input.
        pass


def records_of(outcome):
    """JSON records from both channels: Incus locations report data, plugins print lines."""
    records = list(outcome.get("data", []))
    printed = outcome.get("stdout", "")
    try:
        # One document, possibly pretty-printed over several lines, as `info` may be.
        whole = json.loads(printed)
    except ValueError:
        whole = None
    if isinstance(whole, dict):
        return [*records, whole]
    for line in printed.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def encode_task(box, job, created):
    """The task ID is the job's address, so any server process can resolve it."""
    packed = json.dumps([box, job, created]).encode()
    return base64.urlsafe_b64encode(packed).decode().rstrip("=")


def decode_task(identifier):
    if not isinstance(identifier, str):
        raise ValueError("taskId must be a string")
    packed = base64.urlsafe_b64decode(identifier + "=" * (-len(identifier) % 4))
    box, job, created = json.loads(packed)
    if not isinstance(created, int):
        raise ValueError("malformed taskId")
    return box, job, created


# Installing the server into agent harnesses.


def config_home():
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def application_data(name):
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support" / name
    if os.name == "nt":
        return Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming") / name
    return config_home() / name


def stdio_entry(command, args):
    return {"command": command, "args": args}


# Harness -> (config path, key holding the servers, entry for this server).
# Paths honor each harness's own home variable, so the entry lands where it reads.
HARNESSES = {
    "claude-code": (
        lambda: Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home()) / ".claude.json",
        "mcpServers",
        stdio_entry,
    ),
    "claude-desktop": (
        lambda: application_data("Claude") / "claude_desktop_config.json",
        "mcpServers",
        stdio_entry,
    ),
    "codex": (
        lambda: Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml",
        "mcp_servers",
        stdio_entry,
    ),
    "cursor": (lambda: Path.home() / ".cursor/mcp.json", "mcpServers", stdio_entry),
    "vscode": (
        lambda: application_data("Code") / "User/mcp.json",
        "servers",
        lambda command, args: {"type": "stdio", "command": command, "args": args},
    ),
    "windsurf": (lambda: Path.home() / ".codeium/mcp_config.json", "mcpServers", stdio_entry),
    "gemini": (lambda: Path.home() / ".gemini/settings.json", "mcpServers", stdio_entry),
    "antigravity": (
        lambda: Path.home() / ".gemini/antigravity-cli/mcp_config.json",
        "mcpServers",
        stdio_entry,
    ),
    "opencode": (
        lambda: config_home() / "opencode/opencode.json",
        "mcp",
        lambda command, args: {"type": "local", "command": [command, *args], "enabled": True},
    ),
    "cline": (
        lambda: Path.home() / ".cline/mcp.json",
        "mcpServers",
        lambda command, args: {
            "command": command,
            "args": args,
            "disabled": False,
            "autoApprove": [],
        },
    ),
    "droid": (
        lambda: Path.home() / ".factory/mcp.json",
        "mcpServers",
        lambda command, args: {
            "type": "stdio",
            "command": command,
            "args": args,
            "disabled": False,
        },
    ),
}


def without_comments(source):
    """Remove // and /* */ comments, then trailing commas, outside JSON strings."""
    string = r'"(?:\\.|[^"\\])*"'
    for extra in (r"//[^\n]*|/\*.*?\*/", r",(?=\s*[}\]])"):
        # Comments go first: one can sit between a trailing comma and its bracket.
        source = re.sub(
            f"{string}|{extra}",
            lambda found: found[0] if found[0][0] == '"' else "",
            source,
            flags=re.DOTALL,
        )
    return source


def write_config(path, content):
    """Replace a config atomically, through any symlink a dotfile manager made."""
    path = Path(os.path.realpath(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=".raft-", delete=False) as staged:
        staged.write(content)
    try:
        os.chmod(staged.name, mode)
        os.replace(staged.name, path)
    finally:
        Path(staged.name).unlink(missing_ok=True)


def toml_entry(source, name, command, args):
    """Set command and args of [mcp_servers.NAME], keeping every other line and comment.

    Python can read TOML but not write it, and rewriting the file would drop the
    comments Codex users keep there, so the table is edited as text.
    """
    servers = tomllib.loads(source).get("mcp_servers", {})
    current = servers.get(name) if isinstance(servers, dict) else None
    fields = [f"command = {json.dumps(command)}", f"args = {json.dumps(args)}"]
    if current is None:
        return (
            source.rstrip("\n")
            + ("\n\n" if source.strip() else "")
            + "\n".join([f"[mcp_servers.{name}]", *fields, ""])
        )
    lines = source.splitlines()
    header = re.compile(rf'^\s*\[\s*mcp_servers\s*\.\s*"?{re.escape(name)}"?\s*\]')
    start = next((index for index, line in enumerate(lines) if header.match(line)), None)
    if start is None:
        raise ValueError(f"mcp_servers.{name} is not written as its own table; edit it by hand")
    end = next(
        (i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")), len(lines)
    )
    kept = []
    index = start + 1
    while index < end:
        # Grow the slice until it parses, so a multi-line array stays one assignment.
        stop = index + 1
        while True:
            try:
                parsed = tomllib.loads("\n".join(lines[index:stop]))
                break
            except tomllib.TOMLDecodeError:
                stop += 1
                if stop > end:
                    raise ValueError(f"Cannot edit mcp_servers.{name}; edit it by hand") from None
        if not {"command", "args"} & set(parsed):
            kept += lines[index:stop]
        index = stop
    return "\n".join([*lines[: start + 1], *fields, *kept, *lines[end:], ""])


def install(harness, name, command, args, dry_run):
    locate, root, entry = HARNESSES[harness]
    path = locate()
    wanted = entry(command, args)
    source = path.read_text() if path.exists() else ""
    try:
        # OpenCode reads JSONC. Its comments do not survive the rewrite.
        document = (
            tomllib.loads(source)
            if harness == "codex"
            else json.loads(without_comments(source) if source.strip() else "{}")
        )
        servers = document.setdefault(root, {})
        existing = servers.get(name)
    except (ValueError, AttributeError) as error:
        raise ValueError(f"Cannot read {path}: {error}") from error
    # Compare only the keys this entry owns: a person may have added env or a timeout.
    same = isinstance(existing, dict) and all(existing.get(k) == v for k, v in wanted.items())
    action = "unchanged" if same else "updated" if existing is not None else "added"
    if action != "unchanged" and not dry_run:
        if harness == "codex":
            content = toml_entry(source, name, command, args)
            saved = tomllib.loads(content)[root][name]
            if any(saved.get(k) != v for k, v in wanted.items()):
                raise ValueError(f"Cannot edit {root}.{name} in {path}; edit it by hand")
        else:
            servers[name] = {**existing, **wanted} if isinstance(existing, dict) else wanted
            content = json.dumps(document, indent=2) + "\n"
        write_config(path, content)
    return {
        "harness": harness,
        "path": str(path),
        "action": action,
        "command": command,
        "args": args,
    }


# Command line


def names(value):
    chosen = [name.strip() for name in value.split(",") if name.strip()]
    if not chosen:
        # An empty list would read as no selection, which offers every tool.
        raise argparse.ArgumentTypeError("name at least one tool")
    return chosen


def add_options(commands):
    command = commands.add_parser(
        "mcp",
        help="Serve Raft to an agent harness over the Model Context Protocol",
        description="Run a Model Context Protocol server on stdin and stdout. A harness "
        "starts it; `raft mcp install` writes the entry. Tools run the commands they are "
        f"named after. Not offered: {WITHHELD}.",
    )
    installer = command.add_subparsers(dest="mcp_action").add_parser(
        "install",
        help="Add this server to agent harness configs",
        description="Write the server entry into each harness config, leaving other entries "
        "alone. The entry starts this installation with the server options given here. "
        "A second run reports unchanged.",
    )
    installer.add_argument("harness", nargs="+", choices=list(HARNESSES))
    installer.add_argument(
        "--name", default="raft", help="Server name in the config (default: raft)"
    )
    installer.add_argument("--dry-run", action="store_true", help="Report changes without writing")
    # Both parsers take the server options. The subparser's defaults are
    # suppressed so they cannot reset a value given before `install`.
    for parser, extra in ((command, {}), (installer, {"default": argparse.SUPPRESS})):
        parser.add_argument("--location", **extra, help="Serve only this location and its boxes")
        parser.add_argument(
            "--read-only", action="store_true", **extra, help="Offer only tools that change nothing"
        )
        parser.add_argument(
            "--confirm-destructive",
            action="store_true",
            **extra,
            help="Ask the person through the client before stop, destroy, restore and "
            f"snapshot-delete; needs MCP {PROTOCOL} elicitation",
        )
        chosen = parser.add_mutually_exclusive_group()
        chosen.add_argument(
            "--tools", type=names, metavar="NAME,...", **extra, help="Offer only these tools"
        )
        chosen.add_argument(
            "--exclude-tools",
            type=names,
            metavar="NAME,...",
            **extra,
            help="Offer every tool except these",
        )


def main(args, *, version, script):
    # argparse only catches the pair on one side of `install`.
    if args.tools and args.exclude_tools:
        raise ValueError("Use --tools or --exclude-tools, not both")
    for name in [*(args.tools or []), *(args.exclude_tools or [])]:
        if name not in TOOLS:
            raise ValueError(f"Unknown MCP tool {name}. Choose from: {', '.join(TOOLS)}")
    # Start this installation by path, so a raft outside PATH still works.
    command = [sys.executable, str(script)]
    if args.mcp_action == "install":
        if not re.fullmatch(r"[A-Za-z0-9_-]+", args.name):
            raise ValueError("Server name may contain only letters, digits, _ and -")
        chosen = {
            key: ",".join(getattr(args, key) or []) or None for key in ("tools", "exclude_tools")
        }
        server_args = [
            str(script),
            "mcp",
            *options(vars(args), "location", "read_only", "confirm_destructive"),
            *options(chosen, "tools", "exclude_tools"),
        ]
        for harness in dict.fromkeys(args.harness):
            raft_output.data(install(harness, args.name, command[0], server_args, args.dry_run))
        return 0
    chosen = set(args.tools or TOOLS) - set(args.exclude_tools or [])
    Server(
        command,
        version,
        location=args.location,
        read_only=args.read_only,
        confirm_destructive=args.confirm_destructive,
        names=chosen,
    ).serve(sys.stdin.buffer, sys.stdout.buffer)
    return 0
