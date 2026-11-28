#!/usr/bin/env node
"use strict";

const { spawnSync } = require("node:child_process");
const path = require("node:path");

const script = path.resolve(__dirname, "..", "raft.py");
const args = process.argv.slice(2);
const candidates = process.platform === "win32"
  ? [["py", ["-3"]], ["python", []], ["python3", []]]
  : [["python3", []], ["python", []]];

function findPython() {
  for (const [command, prefix] of candidates) {
    const probe = spawnSync(
      command,
      [...prefix, "-c", "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)"],
      { stdio: "ignore" },
    );
    if (!probe.error && probe.status === 0) return [command, prefix];
  }
  return null;
}

const found = findPython();
if (!found) {
  console.error(
    "raft: Python 3.11+ is required on PATH (tried " +
      candidates.map(([c, p]) => [c, ...p].join(" ")).join(", ") +
      ").",
  );
  process.exit(1);
}

const [command, prefix] = found;
const result = spawnSync(command, [...prefix, script, ...args], { stdio: "inherit" });
if (result.error) {
  console.error(`raft: failed to start ${command}: ${result.error.message}`);
  process.exit(1);
}
if (result.signal) {
  process.kill(process.pid, result.signal);
}
process.exit(result.status ?? 1);
