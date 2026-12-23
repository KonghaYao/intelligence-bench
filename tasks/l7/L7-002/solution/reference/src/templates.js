import fs from "node:fs";
import path from "node:path";

export function parseFrontMatter(raw) {
  const text = String(raw).replace(/\r\n/g, "\n");
  if (!text.startsWith("---\n")) {
    return { data: {}, body: text };
  }
  const end = text.indexOf("\n---", 4);
  if (end === -1) {
    return { data: {}, body: text };
  }
  const block = text.slice(4, end);
  const after = text.slice(end + 4).replace(/^\n/, "");
  const data = {};
  for (const line of block.split("\n")) {
    const trimmed = line.trim();
    if (!trimmed || trimmed.startsWith("#")) {
      continue;
    }
    const index = trimmed.indexOf(":");
    if (index === -1) {
      continue;
    }
    const key = trimmed.slice(0, index).trim();
    let value = trimmed.slice(index + 1).trim();
    if (
      (value.startsWith('"') && value.endsWith('"')) ||
      (value.startsWith("'") && value.endsWith("'"))
    ) {
      value = value.slice(1, -1);
    }
    data[key] = value;
  }
  return { data, body: after };
}

function resolveWithinRoot(rootDir, name, defaultExt) {
  if (typeof name !== "string" || name.trim() === "" || name.includes("\0")) {
    throw new Error(`invalid template path: ${JSON.stringify(name)}`);
  }
  let candidate = name.trim();
  if (defaultExt && path.extname(candidate) === "") {
    candidate += defaultExt;
  }
  const root = path.resolve(rootDir);
  const target = path.resolve(root, candidate);
  if (target !== root && !target.startsWith(root + path.sep)) {
    throw new Error(`template path escapes configured directory: ${name}`);
  }
  return target;
}

export function resolveTemplatePath(rootDir, name, defaultExt = null) {
  return resolveWithinRoot(rootDir, name, defaultExt);
}

export function loadPartial(partialsDir, name, stack = []) {
  const filePath = resolveWithinRoot(partialsDir, name, ".md");
  if (stack.includes(filePath)) {
    throw new Error(`partial include cycle: ${name}`);
  }
  if (!fs.existsSync(filePath) || !fs.statSync(filePath).isFile()) {
    throw new Error(`partial not found: ${name}`);
  }
  const content = fs.readFileSync(filePath, "utf8");
  return expandPartials(content, partialsDir, stack.concat(filePath));
}

export function expandPartials(source, partialsDir, stack = []) {
  return String(source).replace(/\{\{>\s*([^}]+?)\s*\}\}/g, (_match, name) =>
    loadPartial(partialsDir, name, stack)
  );
}

export function loadLayout(layoutsDir, name) {
  if (typeof name !== "string" || name.trim() === "") {
    throw new Error("invalid layout name");
  }
  const filePath = resolveWithinRoot(layoutsDir, `${name.trim()}.html`, null);
  if (!fs.existsSync(filePath) || !fs.statSync(filePath).isFile()) {
    throw new Error(`layout not found: ${name}`);
  }
  return fs.readFileSync(filePath, "utf8");
}

export function applyLayout(layoutSource, vars) {
  let html = String(layoutSource);
  for (const [key, value] of Object.entries(vars)) {
    html = html.replace(new RegExp(`\\{\\{\\s*${key}\\s*\\}\\}`, "g"), () => value);
  }
  return html;
}
