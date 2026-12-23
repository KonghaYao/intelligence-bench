import fs from "node:fs";
import path from "node:path";
import crypto from "node:crypto";
import { renderMarkdown } from "./markdown.js";
import {
  parseFrontMatter,
  loadLayout,
  expandPartials,
  applyLayout,
} from "./templates.js";

const CACHE_VERSION = 2;

function sha256(data) {
  return crypto.createHash("sha256").update(data).digest("hex");
}

function compareStrings(a, b) {
  return a < b ? -1 : a > b ? 1 : 0;
}

function walkFiles(root) {
  const results = [];
  const visit = (dir, prefix) => {
    const entries = fs
      .readdirSync(dir, { withFileTypes: true })
      .sort((a, b) => compareStrings(a.name, b.name));
    for (const entry of entries) {
      const rel = prefix ? path.join(prefix, entry.name) : entry.name;
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) {
        visit(full, rel);
      } else if (entry.isFile()) {
        results.push(rel);
      }
    }
  };
  if (fs.existsSync(root)) {
    visit(root, "");
  }
  return results;
}

function removeEmptyDirs(root) {
  if (!fs.existsSync(root)) {
    return;
  }
  const entries = fs.readdirSync(root, { withFileTypes: true });
  for (const entry of entries) {
    if (entry.isDirectory()) {
      removeEmptyDirs(path.join(root, entry.name));
    }
  }
  if (fs.readdirSync(root).length === 0 && root !== path.resolve(root, "..")) {
    try {
      fs.rmdirSync(root);
    } catch {
      // ignore races on non-empty directories
    }
  }
}

function templateFingerprint(layoutsDir, partialsDir) {
  const hash = crypto.createHash("sha256");
  hash.update(`cache:${CACHE_VERSION}\n`);
  const roots = [
    ["layouts", layoutsDir],
    ["partials", partialsDir],
  ];
  for (const [label, root] of roots) {
    if (!fs.existsSync(root)) {
      continue;
    }
    for (const rel of walkFiles(root)) {
      const relPosix = rel.split(path.sep).join("/");
      const data = fs.readFileSync(path.join(root, rel));
      hash.update(`${label}/${relPosix}\n`);
      hash.update(String(data.length));
      hash.update("\n");
      hash.update(data);
      hash.update("\n");
    }
  }
  return hash.digest("hex");
}

export function parseArgs(argv) {
  if (argv.length === 0) {
    throw new Error("usage: inkpress build [options] | inkpress clean [options]");
  }
  const command = argv[0];
  if (command !== "build" && command !== "clean") {
    throw new Error(`unknown command: ${command}`);
  }
  const opts = {
    command,
    source: "content",
    layouts: "layouts",
    partials: "partials",
    out: "dist",
    manifest: "build-manifest.json",
    cache: ".inkpress-cache.json",
    full: false,
    clean: command === "clean",
  };
  for (let i = 1; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "--source" || arg === "--layouts" || arg === "--partials") {
      const key = arg.slice(2);
      const value = argv[i + 1];
      if (!value) {
        throw new Error(`missing value for ${arg}`);
      }
      opts[key] = value;
      i += 1;
    } else if (arg === "--out" || arg === "--manifest" || arg === "--cache") {
      const key = arg.slice(2);
      const value = argv[i + 1];
      if (!value) {
        throw new Error(`missing value for ${arg}`);
      }
      opts[key] = value;
      i += 1;
    } else if (arg === "--full") {
      opts.full = true;
    } else if (arg === "--clean") {
      opts.clean = true;
    } else if (arg === "--help" || arg === "-h") {
      opts.help = true;
    } else {
      throw new Error(`unknown option: ${arg}`);
    }
  }
  return opts;
}

export function build(opts, cwd = process.cwd()) {
  const sourceDir = path.resolve(cwd, opts.source);
  const layoutsDir = path.resolve(cwd, opts.layouts);
  const partialsDir = path.resolve(cwd, opts.partials);
  const outDir = path.resolve(cwd, opts.out);
  const manifestPath = path.resolve(cwd, opts.manifest);
  const cachePath = path.resolve(cwd, opts.cache);

  if (opts.command === "clean") {
    fs.rmSync(outDir, { recursive: true, force: true });
    fs.rmSync(cachePath, { force: true });
    return { pages: 0, manifest: null };
  }

  if (!fs.existsSync(sourceDir)) {
    throw new Error(`source directory not found: ${opts.source}`);
  }

  let full = Boolean(opts.full);
  if (opts.clean) {
    fs.rmSync(outDir, { recursive: true, force: true });
    fs.rmSync(cachePath, { force: true });
    full = true;
  }

  let cache = { version: CACHE_VERSION, templateHash: "", pages: {} };
  if (!full && fs.existsSync(cachePath)) {
    try {
      const parsed = JSON.parse(fs.readFileSync(cachePath, "utf8"));
      if (
        parsed &&
        parsed.version === CACHE_VERSION &&
        parsed.pages &&
        typeof parsed.pages === "object"
      ) {
        cache = parsed;
      }
    } catch {
      cache = { version: CACHE_VERSION, templateHash: "", pages: {} };
    }
  }

  const templateHash = templateFingerprint(layoutsDir, partialsDir);
  const sources = walkFiles(sourceDir)
    .filter((rel) => rel.toLowerCase().endsWith(".md"))
    .map((rel) => rel.split(path.sep).join("/"))
    .sort(compareStrings);

  const manifestPages = [];
  const nextCachePages = {};
  const expectedOutputs = new Set();

  for (const rel of sources) {
    const sourcePath = path.join(sourceDir, rel.split("/").join(path.sep));
    const raw = fs.readFileSync(sourcePath, "utf8");
    const sourceHash = sha256(raw);
    const outputRel = rel.replace(/\.md$/i, ".html");
    const outputPath = path.join(outDir, outputRel.split("/").join(path.sep));
    const cached = cache.pages && cache.pages[rel];

    let reused = false;
    if (
      !full &&
      cached &&
      cached.sourceHash === sourceHash &&
      cached.templateHash === templateHash &&
      cached.output === outputRel &&
      typeof cached.outputHash === "string" &&
      fs.existsSync(outputPath) &&
      fs.statSync(outputPath).isFile()
    ) {
      const currentOutputHash = sha256(fs.readFileSync(outputPath));
      if (currentOutputHash === cached.outputHash) {
        manifestPages.push({
          source: rel,
          output: outputRel,
          title: cached.title || "",
          hash: cached.outputHash,
        });
        nextCachePages[rel] = {
          sourceHash,
          templateHash,
          output: outputRel,
          title: cached.title || "",
          outputHash: cached.outputHash,
        };
        expectedOutputs.add(outputRel);
        reused = true;
      }
    }

    if (reused) {
      continue;
    }

    const { data, body } = parseFrontMatter(raw);
    const title = data.title || path.basename(rel, path.extname(rel));
    const layoutName = data.layout || "page";
    const layoutSource = loadLayout(layoutsDir, layoutName);
    const layoutExpanded = expandPartials(layoutSource, partialsDir);
    const bodyExpanded = expandPartials(body, partialsDir);
    const contentHtml = renderMarkdown(bodyExpanded);
    const html = applyLayout(layoutExpanded, {
      content: contentHtml,
      title,
      description: data.description || "",
    });

    fs.mkdirSync(path.dirname(outputPath), { recursive: true });
    fs.writeFileSync(outputPath, html, "utf8");

    const outputHash = sha256(html);
    manifestPages.push({
      source: rel,
      output: outputRel,
      title,
      hash: outputHash,
    });
    nextCachePages[rel] = {
      sourceHash,
      templateHash,
      output: outputRel,
      title,
      outputHash,
    };
    expectedOutputs.add(outputRel);
  }

  if (fs.existsSync(outDir)) {
    for (const rel of walkFiles(outDir)) {
      const relPosix = rel.split(path.sep).join("/");
      if (!expectedOutputs.has(relPosix)) {
        fs.rmSync(path.join(outDir, rel), { force: true });
      }
    }
    removeEmptyDirs(outDir);
  }

  manifestPages.sort((a, b) => compareStrings(a.source, b.source));
  const manifest = {
    version: 1,
    pages: manifestPages,
  };
  fs.mkdirSync(path.dirname(manifestPath), { recursive: true });
  fs.writeFileSync(manifestPath, `${JSON.stringify(manifest, null, 2)}\n`, "utf8");

  const orderedCachePages = {};
  for (const rel of Object.keys(nextCachePages).sort(compareStrings)) {
    orderedCachePages[rel] = nextCachePages[rel];
  }
  const nextCache = {
    version: CACHE_VERSION,
    templateHash,
    pages: orderedCachePages,
  };
  fs.mkdirSync(path.dirname(cachePath), { recursive: true });
  fs.writeFileSync(cachePath, `${JSON.stringify(nextCache, null, 2)}\n`, "utf8");

  return { pages: manifestPages.length, manifest };
}

export async function run(argv) {
  const opts = parseArgs(argv);
  if (opts.help) {
    console.log("usage: inkpress build [--source DIR] [--layouts DIR] [--partials DIR]");
    console.log("                    [--out DIR] [--manifest FILE] [--cache FILE] [--full] [--clean]");
    console.log("       inkpress clean [--out DIR] [--cache FILE]");
    return;
  }
  const result = build(opts);
  console.log(`inkpress: built ${result.pages} page(s)`);
}
