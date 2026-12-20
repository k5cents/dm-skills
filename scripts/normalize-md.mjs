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
if (values.json) writeFileSync(values.json, JSON.stringify(entries, null, "\t"), "utf8");

const md = RendererMarkdown.get().render({ type: "section", name, entries });
if (values.out) writeFileSync(values.out, md, "utf8");
else process.stdout.write(md);
