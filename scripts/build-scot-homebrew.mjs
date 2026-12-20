#!/usr/bin/env node
/**
 * build-scot-homebrew.mjs
 *
 * Package the locally converted Sharn: City of Towers chapters as one 5etools
 * homebrew file, for 5e.tools → Manage Homebrew → Load from File.
 *
 *   sourcebooks/scot/chNN-*.md → normalize-md.mjs --json → entries
 *                              → { _meta, book, bookData } homebrew JSON
 *
 * Usage:
 *   node scripts/build-scot-homebrew.mjs [--out <file.json>]
 *
 * Default output is sourcebooks/scot/scot-homebrew.json (gitignored with the
 * rest of sourcebooks/). It holds the book text: keep it local, never upload it.
 *
 * `<!-- p.N -->` page anchors are removed from the text; the page each section
 * starts on is kept as the entry's `page` field instead.
 */

import { readFileSync, writeFileSync, readdirSync, mkdtempSync, rmSync } from "fs";
import { join } from "path";
import { tmpdir } from "os";
import { execFileSync } from "child_process";
import { parseArgs } from "util";

const REPO_ROOT = new URL("../", import.meta.url).pathname.replace(/\/$/, "");
const SCOT_DIR  = join(REPO_ROOT, "sourcebooks", "scot");
const SOURCE    = "SCoT";

const { values } = parseArgs({ options: { out: { type: "string" } } });
const outPath = values.out ?? join(SCOT_DIR, "scot-homebrew.json");

const files = readdirSync(SCOT_DIR).filter(f => /^ch\d\d-.*\.md$/.test(f)).sort();
if (!files.length) {
  console.error(`No chNN-*.md chapters in ${SCOT_DIR}; convert the book first (see SETUP.md).`);
  process.exit(1);
}

const PAGE = /^<!-- p\.(\d+) -->$/;
const PAGE_ANY = /\s*<!-- p\.\d+ -->\s*/g;
const MARKER_NOTE = / ?`<!-- p\.N -->` marks where page N begins\./;
const MARKER_REF = /`<!-- p\.N -->` markers/g;

// MarkdownConverter leaves some inline markdown (list items, lead paragraphs)
// untagged; convert what is left to 5etools tags.
// It also reads an escaped footnote star pair ("+5\* … +1\*") as italics;
// put those stars back first.
const tagInline = (s) => s
  .replace(/\\\{@i /g, "*").replace(/\\\}/g, "*")
  .replace(/\*\*\*(\S(?:.*?\S)?)\*\*\*/g, "{@b {@i $1}}")
  .replace(/\*\*(\S(?:.*?\S)?)\*\*/g, "{@b $1}")
  .replace(/(?<![\w*])\*(\S(?:.*?\S)?)\*(?![\w*])/g, "{@i $1}")
  .replace(/\\([*_|#\\\[\]])/g, "$1");

// MarkdownConverter nests each `##` section inside the previous one. A 5etools
// book chapter is one `section` whose headers are top-level `entries`, so hoist
// every nested section to the top in source order and retype it.
function flattenSections (arr) {
  const out = [];
  for (const e of arr) {
    if (e?.type !== "section") { out.push(e); continue; }
    const own = e.entries.filter(c => c?.type !== "section");
    const nested = e.entries.filter(c => c?.type === "section");
    out.push({ ...e, type: "entries", entries: own }, ...flattenSections(nested));
  }
  return out;
}

// Drop page-anchor strings and stamp each named entry with the page it starts on.
function stripPages (arr, state) {
  const out = [];
  for (const e of arr) {
    if (typeof e === "string") {
      const m = PAGE.exec(e.trim());
      if (m) { state.page = Number(m[1]); continue; }
      const s = e.replace(MARKER_NOTE, "").replace(MARKER_REF, "page numbers").replace(PAGE_ANY, " ").trim();
      if (s) out.push(tagInline(s));
      continue;
    }
    if (e && typeof e === "object") {
      if (typeof e.name === "string") e.name = tagInline(e.name);
      if (e.name && state.page && e.page == null) e.page = state.page;
      for (const k of ["entries", "items"]) if (Array.isArray(e[k])) e[k] = stripPages(e[k], state);
      if (Array.isArray(e.colLabels)) e.colLabels = e.colLabels.map(c => typeof c === "string" ? tagInline(c) : c);
      if (Array.isArray(e.rows)) e.rows = e.rows.map(r => Array.isArray(r) ? r.map(c => typeof c === "string" ? tagInline(c.replace(PAGE_ANY, " ").trim()) : c) : r);
    }
    out.push(e);
  }
  return out;
}

const tmp = mkdtempSync(join(tmpdir(), "scot-hb-"));
const contents = [];
const data = [];
try {
  for (const f of files) {
    const src = readFileSync(join(SCOT_DIR, f), "utf8");
    const name = (/^# (.+)$/m.exec(src)?.[1] ?? f).trim();
    const json = join(tmp, f.replace(/\.md$/, ".json"));
    execFileSync(process.execPath, [join(REPO_ROOT, "scripts", "normalize-md.mjs"), join(SCOT_DIR, f), "--out", "/dev/null", "--json", json], { stdio: ["ignore", "ignore", "inherit"] });
    const state = { page: 0 };
    const entries = flattenSections(stripPages(JSON.parse(readFileSync(json, "utf8")), state));
    const firstPage = /<!-- p\.(\d+) -->/.exec(src)?.[1];

    const num = Number(/^ch(\d\d)/.exec(f)[1]);
    const chapter = { name, headers: entries.filter(e => e?.name).map(e => e.name) };
    if (num >= 1 && num <= 8) chapter.ordinal = { type: "chapter", identifier: num };
    contents.push(chapter);

    const section = { type: "section", name, entries };
    if (firstPage) section.page = Number(firstPage);
    data.push(section);
  }
} finally {
  rmSync(tmp, { recursive: true, force: true });
}

const now = Math.floor(Date.now() / 1000);
const brew = {
  _meta: {
    sources: [{
      json: SOURCE,
      abbreviation: SOURCE,
      full: "Sharn: City of Towers",
      authors: ["Wizards of the Coast"],
      convertedBy: ["dm-skills build-scot-homebrew.mjs (local, from the owner's PDF)"],
      version: "1.0.0",
    }],
    dateAdded: now,
    dateLastModified: now,
  },
  book: [{
    name: "Sharn: City of Towers",
    id: SOURCE,
    source: SOURCE,
    group: "setting",
    author: "Wizards of the Coast",
    contents,
  }],
  bookData: [{ id: SOURCE, source: SOURCE, data }],
};

writeFileSync(outPath, JSON.stringify(brew, null, "\t") + "\n", "utf8");
console.error(`${files.length} chapters → ${outPath}`);
