#!/usr/bin/env node
/**
 * normalize-md.mjs
 *
 * Round-trip hand-written markdown through 5etools so it comes out in the same
 * house style as books exported with export-book.mjs:
 *
 *   markdown → MarkdownConverter.getEntries → 5etools entries JSON
 *            → RendererMarkdown.render     → markdown
 *
 * Usage:
 *   node scripts/normalize-md.mjs <in.md> [--out <out.md>] [--json <out.json>]
 *
 * The first `# H1` line becomes the wrapping section's name. Without --out the
 * result goes to stdout. --json also writes the intermediate entries, which is
 * the place to look when the round-trip misreads a structure.
 */

import { readFileSync, writeFileSync } from "fs";
import { join, dirname } from "path";
import { parseArgs } from "util";

const REPO_ROOT = new URL("../", import.meta.url).pathname.replace(/\/$/, "");
const toolsSrc  = process.env.FIVETOOLS_SRC ?? join(dirname(REPO_ROOT), "5etools-src");

for (const mod of ["parser.js", "utils.js", "utils-config.js", "hist.js", "render.js", "render-markdown.js"]) {
  await import(`file://${toolsSrc}/js/${mod}`);
}

// The GM Binder cleanup scrubs HTML with the browser-only `ee` DOM helper. In Node
// it throws asynchronously and kills the process; it would also strip the
// `<!-- p.N -->` page anchors we want to keep. Our input has no GMB markup.
MarkdownConverter._getCleanGmBinder = (s) => s;

const { values, positionals } = parseArgs({
  args: process.argv.slice(2),
  options: { out: { type: "string" }, json: { type: "string" } },
  allowPositionals: true,
});
if (!positionals[0]) {
  console.error("Usage: node scripts/normalize-md.mjs <in.md> [--out <out.md>] [--json <out.json>]");
  process.exit(1);
}

let src = readFileSync(positionals[0], "utf8");

// Pull off the H1 so it names the wrapping section instead of being parsed as content.
let name = "";
src = src.replace(/^# (.+)\n+/, (_, h1) => { name = h1.trim(); return ""; });

const entries = MarkdownConverter.getEntries(src);

// MarkdownConverter only finds tables at the top level; inside an inset the rows
// come back as plain strings. Convert any run of pipe-table strings in nested
// `entries` with 5etools' own table converter (the renderer handles them fine).
const isRow = (s) => typeof s === "string" && /^\s*\|.*\|\s*$/.test(s);
const isRule = (s) => typeof s === "string" && /^[\s|:-]+$/.test(s) && s.includes("---");
function fixNestedTables (node, nested = false) {
  if (Array.isArray(node)) {
    if (nested) {
      for (let i = 0; i + 1 < node.length; ++i) {
        if (isRow(node[i]) && isRule(node[i + 1])) {
          let j = i + 2;
          while (j < node.length && isRow(node[j])) ++j;
          node.splice(i, j - i, MarkdownConverter.getConvertedTable(node.slice(i, j)));
        }
      }
    }
    node.forEach(n => fixNestedTables(n, nested));
  } else if (node && typeof node === "object") {
    for (const k of ["entries", "items"]) {
      if (node[k]) fixNestedTables(node[k], nested || node.type === "inset" || node.type === "insetReadaloud");
    }
  }
}
fixNestedTables(entries);
if (values.json) writeFileSync(values.json, JSON.stringify(entries, null, "\t"), "utf8");

// RendererMarkdown ignores the inset prefix when rendering a table, so a table
// inside a box would print outside it. Render the table on its own, then prefix
// each of its lines.
const origRenderTable = RendererMarkdown.prototype._renderTable;
RendererMarkdown.prototype._renderTable = function (entry, textStack, meta, options) {
  const pre = options?.prefix;
  if (pre !== ">" && pre !== ">>") return origRenderTable.call(this, entry, textStack, meta, options);
  const tmp = [""];
  origRenderTable.call(this, entry, tmp, meta, { ...options, prefix: undefined });
  const body = tmp[0].replace(/^\n+|\n+$/g, "");
  textStack[0] += body.split("\n").map(l => `${pre}${l}`).join("\n") + (options.suffix ?? `\n${pre}\n`);
};

// Likewise a list inside a box ends with a bare blank line, which splits the box
// in two when parsed again. Give that closing line the box prefix.
const origRenderList = RendererMarkdown.prototype._renderList;
RendererMarkdown.prototype._renderList = function (entry, textStack, meta, options) {
  origRenderList.call(this, entry, textStack, meta, options);
  const pre = options?.prefix;
  if ((pre === ">" || pre === ">>") && textStack[0].endsWith("\n\n")) {
    textStack[0] = textStack[0].slice(0, -1) + `${pre}\n`;
  }
};

const md = RendererMarkdown.get().render({ type: "section", name, entries });
if (values.out) writeFileSync(values.out, md, "utf8");
else process.stdout.write(md);
