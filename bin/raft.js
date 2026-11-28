#!/usr/bin/env node
"use strict";

const { spawnSync } = require("node:child_process");
const path = require("node:path");

const script = path.resolve(__dirname, "..", "raft.py");
const args = process.argv.slice(2);
const candidates = process.platform === "win32"
  ? [["py", ["-3", script, ...args]], ["python", [script, ...args]], ["python3", [script, ...args]]]
  : [["python3", [script, ...args]], ["python", [script, ...args]]];

for (const [command, commandArgs] of candidates) {
  const result = spawnSync(command, commandArgs, { stdio: "inherit" });
  if (result.error && result.error.code === "ENOENT") continue;
  if (result.error) {
    console.error(`raft: failed to start ${command}: ${result.error.message}`);
    process.exit(1);
  }
  if (result.signal) {
    process.kill(process.pid, result.signal);
  }
  process.exit(result.status ?? 1);
}

console.error("raft: Python 3 is required on PATH (tried python3, python" + (process.platform === "win32" ? ", py -3" : "") + ").");
process.exit(1);
