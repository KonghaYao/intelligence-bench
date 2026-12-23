import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import crypto from "node:crypto";
import { fileURLToPath } from "node:url";
import { execFileSync, spawnSync } from "node:child_process";

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const bin = path.join(repoRoot, "bin", "inkpress.js");

function makeScenario() {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "inkpress-regression-"));
  for (const dir of ["content", "layouts", "partials", "src", "bin"]) {
    fs.cpSync(path.join(repoRoot, dir), path.join(tmp, dir), { recursive: true });
  }
  fs.copyFileSync(path.join(repoRoot, "package.json"), path.join(tmp, "package.json"));
  return tmp;
}

function runCli(args, cwd) {
  return execFileSync(process.execPath, [bin, ...args], {
    cwd,
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
  });
}

function spawnCli(args, cwd) {
  return spawnSync(process.execPath, [bin, ...args], {
    cwd,
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
  });
}

function sha256(data) {
  return crypto.createHash("sha256").update(data).digest("hex");
}

function listFiles(root, prefix = "", out = {}) {
  if (!fs.existsSync(root)) {
    return out;
  }
  const entries = fs
    .readdirSync(root, { withFileTypes: true })
    .sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));
  for (const entry of entries) {
    const rel = prefix ? `${prefix}/${entry.name}` : entry.name;
    const full = path.join(root, entry.name);
    if (entry.isDirectory()) {
      listFiles(full, rel, out);
    } else if (entry.isFile()) {
      out[rel] = sha256(fs.readFileSync(full));
    }
  }
  return out;
}

function siteSnapshot(cwd) {
  const files = {};
  const dist = listFiles(path.join(cwd, "dist"));
  for (const [rel, hash] of Object.entries(dist)) {
    files[`dist/${rel}`] = hash;
  }
  const manifest = path.join(cwd, "build-manifest.json");
  if (fs.existsSync(manifest)) {
    files["build-manifest.json"] = sha256(fs.readFileSync(manifest));
  }
  return files;
}

function sleepMs(ms) {
  const until = Date.now() + ms;
  while (Date.now() < until) {
    // busy wait keeps the test synchronous in Node 20+
  }
}

function mutateSite(cwd) {
  fs.appendFileSync(path.join(cwd, "content", "index.md"), "\n新增的页面段落。\n");
  fs.appendFileSync(path.join(cwd, "layouts", "docs.html"), "\n<!-- layout revision 2 -->\n");
  fs.appendFileSync(path.join(cwd, "partials", "nav.html"), '<span class="nav-rev">2</span>\n');
  fs.rmSync(path.join(cwd, "content", "notes", "deprecated.md"));
}

test("clean builds are byte-for-byte reproducible", () => {
  const scenario = makeScenario();
  try {
    runCli(["build", "--clean"], scenario);
    const first = siteSnapshot(scenario);
    sleepMs(25);
    runCli(["build", "--clean"], scenario);
    const second = siteSnapshot(scenario);
    assert.deepEqual(second, first);
  } finally {
    fs.rmSync(scenario, { recursive: true, force: true });
  }
});

test("incremental build matches clean build after page, layout, partial edits and source deletion", () => {
  const incremental = makeScenario();
  const clean = makeScenario();
  try {
    runCli(["build"], incremental);
    runCli(["build"], clean);
    mutateSite(incremental);
    mutateSite(clean);
    runCli(["build"], incremental);
    runCli(["build", "--clean"], clean);
    assert.deepEqual(siteSnapshot(incremental), siteSnapshot(clean));
  } finally {
    fs.rmSync(incremental, { recursive: true, force: true });
    fs.rmSync(clean, { recursive: true, force: true });
  }
});

test("corrupted cache and missing output are rebuilt instead of reused or crashing", () => {
  const scenario = makeScenario();
  try {
    fs.writeFileSync(path.join(scenario, ".inkpress-cache.json"), "{not valid json", "utf8");
    runCli(["build"], scenario);
    assert.equal(fs.existsSync(path.join(scenario, "dist", "index.html")), true);

    fs.rmSync(path.join(scenario, "dist", "guide", "start.html"));
    runCli(["build"], scenario);
    assert.equal(fs.existsSync(path.join(scenario, "dist", "guide", "start.html")), true);
  } finally {
    fs.rmSync(scenario, { recursive: true, force: true });
  }
});

test("template traversal outside partials and layouts directories is rejected", () => {
  const scenario = makeScenario();
  try {
    fs.writeFileSync(path.join(scenario, "secret.txt"), "TOP-SECRET-MARKER\n", "utf8");
    fs.writeFileSync(
      path.join(scenario, "content", "evil.md"),
      "---\ntitle: Evil\nlayout: docs\n---\n# Evil\n\n{{> ../secret.txt }}\n",
      "utf8"
    );
    let result = spawnCli(["build"], scenario);
    assert.notEqual(result.status, 0, "partial traversal must fail the build");
    for (const rel of Object.keys(listFiles(path.join(scenario, "dist")))) {
      const content = fs.readFileSync(path.join(scenario, "dist", rel), "utf8");
      assert.equal(content.includes("TOP-SECRET-MARKER"), false);
    }

    fs.rmSync(path.join(scenario, "content", "evil.md"));
    fs.writeFileSync(path.join(scenario, "secret-layout.html"), "SECRET-LAYOUT-MARKER\n", "utf8");
    fs.writeFileSync(
      path.join(scenario, "content", "evil-layout.md"),
      "---\ntitle: Evil Layout\nlayout: ../secret-layout\n---\n# Evil\n",
      "utf8"
    );
    result = spawnCli(["build"], scenario);
    assert.notEqual(result.status, 0, "layout traversal must fail the build");
    assert.equal(fs.existsSync(path.join(scenario, "dist", "evil-layout.html")), false);

    fs.rmSync(path.join(scenario, "content", "evil-layout.md"));
    runCli(["build"], scenario);
    assert.equal(fs.existsSync(path.join(scenario, "dist", "index.html")), true);
  } finally {
    fs.rmSync(scenario, { recursive: true, force: true });
  }
});
