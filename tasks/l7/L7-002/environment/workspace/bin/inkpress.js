#!/usr/bin/env node
import { run } from "../src/build.js";

run(process.argv.slice(2)).catch((err) => {
  const message = err && err.message ? err.message : String(err);
  console.error(`inkpress: ${message}`);
  process.exit(1);
});
