#!/usr/bin/env node
'use strict';

// Benchmark the full build and the single-page incremental build.
// Prints a single JSON object with timings in milliseconds.

const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { spawnSync } = require('node:child_process');

const ROOT = path.resolve(__dirname, '..');
const CLI = path.join(ROOT, 'bin', 'atlas-press.js');

function median(values) {
  const sorted = values.slice().sort((a, b) => a - b);
  const mid = Math.floor(sorted.length / 2);
  if (sorted.length % 2 === 1) return sorted[mid];
  return (sorted[mid - 1] + sorted[mid]) / 2;
}

function runBuild(args) {
  const start = process.hrtime.bigint();
  const proc = spawnSync(process.execPath, [CLI, 'build', ...args], {
    cwd: ROOT,
    encoding: 'utf8',
  });
  const end = process.hrtime.bigint();
  if (proc.status !== 0) {
    process.stderr.write(proc.stdout || '');
    process.stderr.write(proc.stderr || '');
    throw new Error(`build failed with exit code ${proc.status}`);
  }
  return Number(end - start) / 1e6;
}

function main() {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'atlas-bench-'));
  try {
    const src = path.join(tmp, 'src');
    fs.mkdirSync(src, { recursive: true });
    fs.cpSync(path.join(ROOT, 'content'), path.join(src, 'content'), { recursive: true });
    fs.cpSync(path.join(ROOT, 'templates'), path.join(src, 'templates'), { recursive: true });
    fs.copyFileSync(path.join(ROOT, 'atlas.config.json'), path.join(src, 'atlas.config.json'));

    const common = [
      '--content', path.join(src, 'content'),
      '--templates', path.join(src, 'templates'),
      '--config', path.join(src, 'atlas.config.json'),
    ];

    const fullRuns = [];
    for (let i = 0; i < 2; i += 1) {
      const out = path.join(tmp, `out-full-${i}`);
      const cache = path.join(tmp, `cache-full-${i}`);
      fullRuns.push(runBuild([...common, '--out', out, '--cache', cache]));
    }

    const out = path.join(tmp, 'out-inc');
    const cache = path.join(tmp, 'cache-inc');
    runBuild([...common, '--out', out, '--cache', cache]);

    const pageFile = path.join(src, 'content', 'guides', 'guides-00-overview.md');
    const original = fs.readFileSync(pageFile, 'utf8');
    const incrementalRuns = [];
    for (let i = 0; i < 3; i += 1) {
      const updated = original.replace(/^title: .*$/m, `title: "Benchmark Title ${i}"`);
      fs.writeFileSync(pageFile, updated, 'utf8');
      incrementalRuns.push(
        runBuild([...common, '--incremental', '--out', out, '--cache', cache])
      );
    }

    const result = {
      full_ms: Number(median(fullRuns).toFixed(2)),
      incremental_ms: Number(median(incrementalRuns).toFixed(2)),
      full_runs_ms: fullRuns.map((v) => Number(v.toFixed(2))),
      incremental_runs_ms: incrementalRuns.map((v) => Number(v.toFixed(2))),
    };
    process.stdout.write(`${JSON.stringify(result)}\n`);
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
}

main();
