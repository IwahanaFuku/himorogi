#!/usr/bin/env node
"use strict";

// Runs the bundled himorogi binary for this platform (vendor/<platform>-<arch>).
const { spawnSync } = require("node:child_process");
const fs = require("node:fs");
const path = require("node:path");

const VENDOR = path.join(__dirname, "vendor");
const key = `${process.platform}-${process.arch}`;
const binary = path.join(
  VENDOR,
  key,
  process.platform === "win32" ? "himorogi.exe" : "himorogi",
);

function fail(message) {
  console.error(`himorogi: ${message}`);
  console.error(
    "The Python package runs on any platform with Python 3.10 or later:\n" +
      "  pip install himorogi",
  );
  process.exit(3);
}

if (!fs.existsSync(binary)) {
  const bundled = fs.existsSync(VENDOR) ? fs.readdirSync(VENDOR).sort() : [];
  fail(
    `no bundled binary for ${key} (this package has: ${bundled.join(", ") || "none"}).`,
  );
}

if (process.platform !== "win32") {
  // A package packed on Windows loses the executable bit.
  try {
    fs.accessSync(binary, fs.constants.X_OK);
  } catch {
    try {
      fs.chmodSync(binary, 0o755);
    } catch (error) {
      fail(`cannot make ${binary} executable (${error.code}).`);
    }
  }
}

const result = spawnSync(binary, process.argv.slice(2), { stdio: "inherit" });
if (result.error) {
  fail(`cannot run ${binary} (${result.error.code || result.error.message}).`);
}
if (result.signal) {
  process.kill(process.pid, result.signal);
}
process.exitCode = result.status ?? 1;
