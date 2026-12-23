import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { execFileSync } from "node:child_process";

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const bin = path.join(repoRoot, "bin", "inkpress.js");

function makeTemp(prefix) {
  return fs.mkdtempSync(path.join(os.tmpdir(), prefix));
}

function runCli(args, cwd = repoRoot) {
  return execFileSync(process.execPath, [bin, ...args], {
    cwd,
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
  });
}

function copySite(target) {
  for (const dir of ["content", "layouts", "partials", "src", "bin"]) {
    fs.cpSync(path.join(repoRoot, dir), path.join(target, dir), { recursive: true });
  }
  fs.copyFileSync(path.join(repoRoot, "package.json"), path.join(target, "package.json"));
}

test("build renders markdown pages with metadata, layout and partials", () => {
  const tmp = makeTemp("inkpress-build-");
  try {
    const dist = path.join(tmp, "dist");
    const manifestPath = path.join(tmp, "manifest.json");
    const cachePath = path.join(tmp, "cache.json");
    runCli([
      "build",
      "--source",
      "content",
      "--layouts",
      "layouts",
      "--partials",
      "partials",
      "--out",
      dist,
      "--manifest",
      manifestPath,
      "--cache",
      cachePath,
      "--clean",
    ]);

    const index = fs.readFileSync(path.join(dist, "index.html"), "utf8");
    assert.match(index, /<h1>Inkpress 文档<\/h1>/);
    assert.match(index, /<a href="guide\/start\.html">快速开始<\/a>/);
    assert.match(index, /<footer>Built offline with Inkpress<\/footer>/);
    assert.match(index, /<strong>提示<\/strong>/);

    const start = fs.readFileSync(path.join(dist, "guide", "start.html"), "utf8");
    assert.match(start, /<h1>快速开始<\/h1>/);
    assert.match(start, /<pre><code>node bin\/inkpress\.js build<\/code><\/pre>/);

    const manifest = JSON.parse(fs.readFileSync(manifestPath, "utf8"));
    assert.equal(manifest.version, 1);
    assert.equal(manifest.pages.length, 4);
    const sources = manifest.pages.map((page) => page.source).sort();
    assert.deepEqual(sources, [
      "guide/start.md",
      "guide/templates.md",
      "index.md",
      "notes/deprecated.md",
    ]);
    for (const page of manifest.pages) {
      assert.ok(page.output.endsWith(".html"));
      assert.ok(page.title);
      assert.ok(page.hash);
    }
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("incremental build refreshes a changed page", () => {
  const tmp = makeTemp("inkpress-incremental-");
  try {
    copySite(tmp);
    runCli(["build"], tmp);
    fs.appendFileSync(path.join(tmp, "content", "guide", "start.md"), "\n新增说明段落。\n");
    runCli(["build"], tmp);
    const html = fs.readFileSync(path.join(tmp, "dist", "guide", "start.html"), "utf8");
    assert.match(html, /新增说明段落/);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("clean build removes stale output", () => {
  const tmp = makeTemp("inkpress-clean-");
  try {
    copySite(tmp);
    runCli(["build"], tmp);
    const stale = path.join(tmp, "dist", "stale.html");
    fs.writeFileSync(stale, "old", "utf8");
    runCli(["build", "--clean"], tmp);
    assert.equal(fs.existsSync(stale), false);
    assert.equal(fs.existsSync(path.join(tmp, "dist", "index.html")), true);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("clean command removes dist and cache", () => {
  const tmp = makeTemp("inkpress-clean-command-");
  try {
    copySite(tmp);
    runCli(["build"], tmp);
    assert.equal(fs.existsSync(path.join(tmp, "dist")), true);
    runCli(["clean"], tmp);
    assert.equal(fs.existsSync(path.join(tmp, "dist")), false);
    assert.equal(fs.existsSync(path.join(tmp, ".inkpress-cache.json")), false);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});
