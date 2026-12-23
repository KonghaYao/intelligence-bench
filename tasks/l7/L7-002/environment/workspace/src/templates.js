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

export function resolveTemplatePath(rootDir, name, defaultExt = null) {
  let candidate = String(name).trim();
  if (defaultExt && path.extname(candidate) === "") {
    candidate += defaultExt;
  }
  return path.join(rootDir, candidate);
}

export function loadPartial(partialsDir, name, stack = []) {
  const filePath = path.resolve(resolveTemplatePath(partialsDir, name, ".md"));
  if (stack.includes(filePath)) {
    throw new Error(`partial include cycle: ${name}`);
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
  const filePath = path.join(layoutsDir, `${name}.html`);
  return fs.readFileSync(filePath, "utf8");
}

export function applyLayout(layoutSource, vars) {
  let html = String(layoutSource);
  for (const [key, value] of Object.entries(vars)) {
    html = html.replace(new RegExp(`\\{\\{\\s*${key}\\s*\\}\\}`, "g"), () => value);
  }
  return html;
}
