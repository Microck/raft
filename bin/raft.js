#!/usr/bin/env node
"use strict";

const { spawnSync } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");

const platform = { linux: "linux", darwin: "darwin", win32: "win32" }[process.platform];
const arch = { x64: "x64", arm64: "arm64" }[process.arch];
const suffix = process.platform === "win32" ? ".exe" : "";
const accessMode = process.platform === "win32" ? fs.constants.F_OK : fs.constants.X_OK;
const candidates = [];
if (platform && arch) {
  candidates.push(path.resolve(__dirname, `raft-${platform}-${arch}${suffix}`));
}
candidates.push(path.resolve(__dirname, "..", "dist", `raft${suffix}`));

const binary = candidates.find((candidate) => {
  try {
    fs.accessSync(candidate, accessMode);
    return true;
  } catch {
    return false;
  }
});

if (!binary) {
  const target = platform && arch ? `${platform}-${arch}` : `${process.platform}-${process.arch}`;
  console.error(
    `raft: no native binary for ${target} (looked for ${candidates.join(", ")}). ` +
      "Install a release that supports this platform, or build from a checkout with " +
      `\`blood build --release -o dist/raft${suffix}\`.`,
  );
  process.exit(1);
}

const result = spawnSync(binary, process.argv.slice(2), { stdio: "inherit" });
if (result.error) {
  console.error(`raft: failed to start ${binary}: ${result.error.message}`);
  process.exit(1);
}
if (result.signal) {
  process.kill(process.pid, result.signal);
}
process.exit(result.status ?? 1);
