#!/usr/bin/env node
'use strict';

const path = require('node:path');
const { build } = require('../src/build');

const USAGE = `Usage: atlas-press build [options]

Options:
  --content <dir>     Content directory (default: content)
  --templates <dir>   Templates directory (default: templates)
  --config <file>     Config file (default: atlas.config.json)
  --out <dir>         Output directory (default: dist)
  --cache <dir>       Cache directory (default: .atlas-cache)
  --incremental       Reuse cache when available
  --help              Show this help
`;

function parseArgs(argv) {
  const options = {
    contentDir: path.resolve('content'),
    templatesDir: path.resolve('templates'),
    configPath: path.resolve('atlas.config.json'),
    outDir: path.resolve('dist'),
    cacheDir: path.resolve('.atlas-cache'),
    incremental: false,
  };
  const args = argv.slice();
  while (args.length) {
    const arg = args.shift();
    if (arg === '--help' || arg === '-h') {
      process.stdout.write(USAGE);
      process.exit(0);
    }
    if (arg === '--incremental') {
      options.incremental = true;
      continue;
    }
    const valueFlags = {
      '--content': 'contentDir',
      '--templates': 'templatesDir',
      '--config': 'configPath',
      '--out': 'outDir',
      '--cache': 'cacheDir',
    };
    if (Object.prototype.hasOwnProperty.call(valueFlags, arg)) {
      if (args.length === 0) {
        process.stderr.write(`missing value for ${arg}\n`);
        process.exit(2);
      }
      options[valueFlags[arg]] = path.resolve(args.shift());
      continue;
    }
    process.stderr.write(`unknown option: ${arg}\n`);
    process.exit(2);
  }
  return options;
}

function main() {
  const argv = process.argv.slice(2);
  if (argv[0] !== 'build') {
    process.stderr.write(USAGE);
    process.exit(2);
  }
  const options = parseArgs(argv.slice(1));
  try {
    const code = build(options);
    process.exit(code);
  } catch (err) {
    process.stderr.write(`${err.message || String(err)}\n`);
    process.exit(1);
  }
}

main();
