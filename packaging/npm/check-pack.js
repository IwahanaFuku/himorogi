"use strict";

// prepack: refuse to pack without binaries, without LICENSE, or with a version
// that differs from the Python package.
const fs = require("node:fs");
const path = require("node:path");

const here = (...parts) => path.join(__dirname, ...parts);
const problems = [];

const version = require("./package.json").version;
const init = fs.readFileSync(here("..", "pypi", "himorogi", "__init__.py"), "utf8");
const pyVersion = /__version__ = "([^"]+)"/.exec(init)?.[1];
if (version !== pyVersion) {
  problems.push(`package.json is ${version} but the Python package is ${pyVersion}`);
}

if (!fs.existsSync(here("LICENSE"))) problems.push("LICENSE is missing");

const vendor = here("vendor");
const platforms = fs.existsSync(vendor) ? fs.readdirSync(vendor).sort() : [];
if (platforms.length === 0) problems.push("vendor/ has no binaries");
for (const key of platforms) {
  const name = key.startsWith("win32-") ? "himorogi.exe" : "himorogi";
  if (!fs.existsSync(path.join(vendor, key, name))) {
    problems.push(`vendor/${key}/${name} is missing`);
    continue;
  }
  const built = path.join(vendor, key, "VERSION");
  const builtVersion = fs.existsSync(built) ? fs.readFileSync(built, "utf8").trim() : "unknown";
  if (builtVersion !== version) {
    problems.push(`vendor/${key} was built from ${builtVersion}, not ${version}`);
  }
}

if (problems.length > 0) {
  console.error(problems.map((p) => `check-pack: ${p}`).join("\n"));
  console.error("check-pack: run build_binary.py on each platform first.");
  process.exit(1);
}
console.error(`check-pack: ${version}, binaries for ${platforms.join(", ")}`);
