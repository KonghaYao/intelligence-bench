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

const CACHE_VERSION = 1;

function sha256(data) {
  return crypto.createHash("sha256").update(data).digest("hex");
}

function walkFiles(root) {
  const results = [];
  const visit = (dir, prefix) => {
    const entries = fs
      .readdirSync(dir, { withFileTypes: true })
      .sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0));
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

  let cache = { version: CACHE_VERSION, pages: {} };
  if (!full && fs.existsSync(cachePath)) {
    const parsed = JSON.parse(fs.readFileSync(cachePath, "utf8"));
    if (parsed && typeof parsed === "object" && parsed.pages) {
      cache = parsed;
    }
  }

  const buildTime = new Date().toISOString();
  const sources = walkFiles(sourceDir)
    .filter((rel) => rel.toLowerCase().endsWith(".md"))
    .map((rel) => rel.split(path.sep).join("/"));

  const manifestPages = [];
  const nextCachePages = {};

  for (const rel of sources) {
    const sourcePath = path.join(sourceDir, rel.split("/").join(path.sep));
    const raw = fs.readFileSync(sourcePath, "utf8");
    const sourceHash = sha256(raw);
    const outputRel = rel.replace(/\.md$/i, ".html");
    const outputPath = path.join(outDir, outputRel.split("/").join(path.sep));
    const cached = cache.pages && cache.pages[rel];

    if (!full && cached && cached.sourceHash === sourceHash) {
      manifestPages.push({
        source: rel,
        output: cached.output || outputRel,
        title: cached.title || "",
        hash: cached.hash || sourceHash,
      });
      nextCachePages[rel] = cached;
      continue;
    }

    const { data, body } = parseFrontMatter(raw);
    const title = data.title || path.basename(rel, path.extname(rel));
    const layoutName = data.layout || "page";
    const layoutSource = loadLayout(layoutsDir, layoutName);
    const layoutExpanded = expandPartials(layoutSource, partialsDir);
    const bodyExpanded = expandPartials(body, partialsDir);
    const contentHtml = renderMarkdown(bodyExpanded);
    let html = applyLayout(layoutExpanded, {
      content: contentHtml,
      title,
      description: data.description || "",
    });
    html = `<!-- inkpress build: ${buildTime} -->\n${html}`;

    fs.mkdirSync(path.dirname(outputPath), { recursive: true });
    fs.writeFileSync(outputPath, html, "utf8");

    const entry = {
      source: rel,
      output: outputRel,
      title,
      hash: sha256(html),
    };
    manifestPages.push(entry);
    nextCachePages[rel] = {
      sourceHash,
      output: outputRel,
      title,
      hash: entry.hash,
    };
  }

  const manifest = {
    version: 1,
    generatedAt: buildTime,
    pages: manifestPages,
  };
  fs.mkdirSync(path.dirname(manifestPath), { recursive: true });
  fs.writeFileSync(manifestPath, `${JSON.stringify(manifest, null, 2)}\n`, "utf8");

  const nextCache = {
    version: CACHE_VERSION,
    generatedAt: buildTime,
    pages: nextCachePages,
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
