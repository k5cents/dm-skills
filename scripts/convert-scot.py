#!/usr/bin/env python3
"""
convert-scot.py — draft markdown from the *Sharn: City of Towers* (3.5e) PDF.

Run with PyMuPDF via uv (no global install):

    uv run --with pymupdf python -I scripts/convert-scot.py draft 99 111 --out sourcebooks/scot/_work/draft/p099-111.md
    uv run --with pymupdf python -I scripts/convert-scot.py render 99 111

The draft is the *input* to hand review; after review, run normalize-md.mjs over
it so 5etools' own renderer has the final say on formatting (see the plan in the
WiC repo: scratch/scot-conversion-plan.md).

Contains no book text. The PDF path defaults to ~/Documents/scot/; override with
--pdf or SCOT_PDF.

Page handling, in order:
  1. Rebuild each line's text from character boxes, inserting spaces the PDF
     omits on tightly justified lines.
  2. Drop page furniture: rotated margin tabs, folios, text printed over art.
  3. Split the page into horizontal bands at full-width elements (ornament bars
     around 3.5e stat-block boxes, centered titles); read each band left column
     first, then right.
Then, across pages: classify headings by size, join lines into paragraphs by
indent and vertical gap, dehyphenate, mark run-in labels bold, and wrap stat
boxes as `>>` insets.

Known gap: pp.107-192 (chapters 3-8) use an unembedded "MyriadPro-Regular" for
all text, so the PDF itself carries no bold or italic there. Run-in labels are
recovered heuristically and flagged; italics are lost.
"""

import argparse
import collections
import os
import re
import sys
from pathlib import Path

import pymupdf

PDF_DEFAULT = os.environ.get("SCOT_PDF", str(Path.home() / "Documents/scot/Sharn City of Towers.pdf"))
WORK = Path(__file__).resolve().parent.parent / "sourcebooks/scot/_work"

PAGE_W = 594
MID_X = PAGE_W / 2
SPACE_GAP = 0.105         # fraction of font size; letter gaps top out ~1.0 pt, word gaps start ~1.3 pt at 11 pt
INDENT = 12               # pt beyond column left edge that marks a paragraph's first line
PARA_GAP = 1.45           # line pitch multiple that marks a paragraph break

LIGATURES = {"ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl", "ﬅ": "st", "ﬆ": "st"}
QUOTES = {"’": "'", "‘": "'", "“": '"', "”": '"', "\u00a0": " "}
SMALL_WORDS = {"a", "an", "and", "as", "at", "but", "by", "for", "in", "of", "on", "or", "the", "to", "vs", "with", "from", "into"}


# ── Text helpers ──────────────────────────────────────────────────────────────

def clean_chars(s):
    for k, v in {**LIGATURES, **QUOTES}.items():
        s = s.replace(k, v)
    return s


def title_case(s):
    words = s.lower().split()
    out = []
    for i, w in enumerate(words):
        if i and w in SMALL_WORDS:
            out.append(w)
        else:
            # Capitalize after apostrophes only for d'/ir' style prefixes
            out.append(w[:1].upper() + w[1:])
    return " ".join(out)


# ── Page extraction ───────────────────────────────────────────────────────────

class Line:
    __slots__ = ("x0", "y0", "x1", "y1", "runs", "size", "page", "box", "band", "color")

    def __init__(self, x0, y0, x1, y1, runs, size, page):
        self.x0, self.y0, self.x1, self.y1 = x0, y0, x1, y1
        self.runs = runs            # list of (text, bold, italic, size, font)
        self.size = size            # dominant (by chars) size
        self.page = page
        self.box = False
        self.band = 0
        self.color = 0

    @property
    def text(self):
        return "".join(r[0] for r in self.runs)

    @property
    def max_size(self):
        return max((r[3] for r in self.runs if r[0].strip()), default=self.size)


def span_style(span):
    font = span["font"].split("+")[-1]
    bold = "Bold" in font or bool(span["flags"] & 16)
    italic = "Italic" in font or bool(span["flags"] & 2)
    return font, bold, italic


def build_line(raw_line, page_no):
    """Rebuild a line's text from char boxes, inserting missing word spaces."""
    runs = []
    sizes = collections.Counter()
    colors = collections.Counter()

    # Pass 1: gaps between consecutive non-space chars across the whole line.
    chars = [(span, ch) for span in raw_line["spans"] for ch in span["chars"]]
    gaps = {}
    for i in range(1, len(chars)):
        a, b = chars[i - 1][1], chars[i][1]
        if a["c"] != " " and b["c"] != " ":
            gaps[i] = b["bbox"][0] - a["bbox"][2]
    # Tightly justified lines squeeze word gaps below the global threshold. If the
    # line has a long space-free run, switch to a line-relative threshold: word
    # gaps are then the clear outliers above the ~0 letter gaps.
    plain = "".join(ch["c"] for _, ch in chars)
    adaptive = None
    if re.search(r"[^\s]{16,}", plain):
        pos = sorted(g for g in gaps.values() if g > 0.3)
        if pos:
            adaptive = max(0.45, min(pos) - 0.05) if len(set(round(g, 1) for g in pos)) <= 3 else 0.45

    # Pass 2: rebuild runs, inserting spaces.
    idx = 0
    for span in raw_line["spans"]:
        font, bold, italic = span_style(span)
        size = round(span["size"], 1)
        buf = []
        for ch in span["chars"]:
            g = gaps.get(idx)
            if g is not None:
                thr = adaptive if adaptive is not None else SPACE_GAP * size
                if g > thr:
                    buf.append(" ")
            buf.append(ch["c"])
            idx += 1
        text = clean_chars("".join(buf))
        if text:
            runs.append([text, bold, italic, size, font])
            sizes[size] += len(text.strip())
            colors[span["color"]] += len(text.strip())
    if not runs or not "".join(r[0] for r in runs).strip():
        return None
    x0, y0, x1, y1 = raw_line["bbox"]
    size = sizes.most_common(1)[0][0] if sizes else runs[0][3]
    ln = Line(x0, y0, x1, y1, runs, size, page_no)
    ln.color = colors.most_common(1)[0][0] if colors else 0
    return ln


def page_lines(page, page_no, log):
    d = page.get_text("rawdict")
    infos = page.get_image_info()
    page_area = page.rect.width * page.rect.height

    rules, art = [], []
    for info in infos:
        r = pymupdf.Rect(info["bbox"]) & page.rect
        if r.is_empty:
            continue
        if r.width > 400 and r.height < 30:
            rules.append(r)                       # ornament bar around a stat box
        elif 0.08 * page_area < r.width * r.height < 0.9 * page_area and r.width > 150:
            art.append(r)                         # illustration; text on it is a caption

    lines = []
    for block in d["blocks"]:
        if block["type"] != 0:
            continue
        for rl in block["lines"]:
            if tuple(round(v) for v in rl["dir"]) != (1, 0):
                continue                          # rotated margin tab
            ln = build_line(rl, page_no)
            if ln is None:
                continue
            t = ln.text.strip()
            if re.fullmatch(r"\d{1,3}", t) and ln.y0 > 740:
                continue                          # folio
            if ln.x0 > 545 or ln.x1 < 50:
                continue                          # margin furniture
            cx, cy = (ln.x0 + ln.x1) / 2, (ln.y0 + ln.y1) / 2
            on_art = any(a.contains(pymupdf.Point(cx, cy)) for a in art)
            if ln.color == 0xFFFFFF or (on_art and ln.color != 0 and ln.max_size < 14):
                log.append(f"p.{page_no} dropped (caption/art text): {t[:80]}")
                continue
            lines.append(ln)

    # Merge pieces of one visual line (PyMuPDF sometimes splits a line into several)
    lines.sort(key=lambda l: (round(l.y0), l.x0))
    merged = []
    for ln in lines:
        if merged:
            m = merged[-1]
            same_col = (m.x1 < MID_X + 20) == (ln.x0 < MID_X - 5) or abs(ln.x0 - m.x1) < 12
            if abs(ln.y0 - m.y0) < 3 and 0 <= ln.x0 - m.x1 < 12 and same_col:
                m.runs.extend(ln.runs)
                m.x1 = ln.x1
                m.y1 = max(m.y1, ln.y1)
                continue
        merged.append(ln)
    lines = merged

    # Stat boxes: region between ornament-bar pairs
    rules.sort(key=lambda r: r.y0)
    boxes = []
    i = 0
    while i < len(rules):
        top = rules[i].y1
        bot = rules[i + 1].y0 if i + 1 < len(rules) else page.rect.height
        boxes.append((top, bot))
        i += 2
    for ln in lines:
        cy = (ln.y0 + ln.y1) / 2
        ln.box = any(t <= cy <= b for t, b in boxes)

    # Bands: break at box edges and at full-width lines (crossing the gutter)
    cuts = sorted({y for t, b in boxes for y in (t, b)})
    def band_of(ln):
        cy = (ln.y0 + ln.y1) / 2
        return sum(1 for c in cuts if cy > c)
    def full(ln):
        if ln.x0 < MID_X - 30 and ln.x1 > MID_X + 30:
            return True
        # centered display line (box titles), even if narrow
        return ln.max_size >= 14 and abs((ln.x0 + ln.x1) / 2 - MID_X) < 25 and ln.x0 > MID_X - 120
    for ln in lines:
        ln.band = band_of(ln)

    ordered = []
    for band in sorted({ln.band for ln in lines}):
        bl = [ln for ln in lines if ln.band == band]
        # full-width lines split the band further
        fw_ys = sorted(ln.y0 for ln in bl if full(ln))
        sub = collections.defaultdict(list)
        for ln in bl:
            k = sum(1 for y in fw_ys if ln.y0 >= y - 0.5)
            sub[(k, full(ln))].append(ln)
        for k in sorted({k for k, _ in sub}):
            for ln in sorted(sub.get((k, True), []), key=lambda l: l.y0):
                ordered.append(("full", ln))
            rest = sub.get((k, False), [])
            left = sorted([l for l in rest if (l.x0 + l.x1) / 2 < MID_X], key=lambda l: l.y0)
            right = sorted([l for l in rest if (l.x0 + l.x1) / 2 >= MID_X], key=lambda l: l.y0)
            ordered += [("L", l) for l in left] + [("R", l) for l in right]
    return ordered


# ── Classification ────────────────────────────────────────────────────────────

def heading_level(ln):
    """Return markdown heading depth for a line, or None for body text."""
    ms = ln.max_size
    t = ln.text.strip()
    if ms >= 40:
        return "chapter"                         # chapter title art; H1 comes from the chapter map
    if re.fullmatch(r"CHAPTER [A-Z]+", t):
        return "chapter"
    if ln.box and ms >= 15 and abs((ln.x0 + ln.x1) / 2 - MID_X) < 40:
        return "boxtitle"
    if ms >= 17.5:
        return 2
    if ms >= 14.5:
        return 3
    if ms >= 13.5:
        return 4
    return None


def heading_text(ln):
    t = re.sub(r"\s+", " ", ln.text).strip()
    # Small caps: 24/18 pt initials come through as separate words ("T he G overnment")
    t = re.sub(r"\b([A-Z]) (?=[a-z])", r"\1", t)
    t = re.sub(r"\b([A-Z]) (?=[A-Z]{2,})", r"\1", t)
    return t


def heading_case(t):
    """Title-case headings that came through in (small) caps; fix small words."""
    letters = [c for c in t if c.isalpha()]
    if letters and sum(c.isupper() for c in letters) > 0.6 * len(letters):
        t = title_case(t)
    words = t.split()
    return " ".join(w if i == 0 or w.lower() not in SMALL_WORDS else w.lower() for i, w in enumerate(words))


PUNCT_EDGE = ",;:."


def run_markup(runs):
    """Render (text, bold, italic) runs as markdown.

    Whitespace-only runs between two runs of the same style adopt that style so
    a phrase isn't split into *word* *word*; edge punctuation goes outside the
    markers ("*cause fear*," not "*cause fear,*").
    """
    rs = [[r[0].replace("*", "\\*"), r[1], r[2]] for r in runs if r[0]]
    for i in range(1, len(rs) - 1):
        if not rs[i][0].strip() and rs[i - 1][1:] == rs[i + 1][1:]:
            rs[i][1:] = rs[i - 1][1:]
    merged = []
    for t, b, it in rs:
        if merged and merged[-1][1] == b and merged[-1][2] == it:
            merged[-1][0] += t
        else:
            merged.append([t, b, it])
    out = []
    for t, b, it in merged:
        if not (b or it) or not t.strip():
            out.append(t)
            continue
        m = re.match(rf"^([\s{re.escape(PUNCT_EDGE)}]*)(.*?)([\s{re.escape(PUNCT_EDGE)}]*)$", t, re.S)
        lead, core, trail = m.groups()
        if b and trail.strip().startswith(":"):
            # bold run-in labels keep their colon inside: **Label:**
            core, trail = core + ":", trail.replace(":", "", 1)
        if not core.strip():
            out.append(t)
            continue
        mark = "***" if (b and it) else "**" if b else "*"
        out.append(f"{lead}{mark}{core}{mark}{trail}")
    s = "".join(out)
    s = re.sub(r"(?<!\*)\*(\S[^*]*?)\*(?!\*)\*(?!\*)", r"*\1*", s)   # guard stray triple marks
    return s


_W = r"(?:[A-Z0-9][\w'()\-/]*|of|the|and|in|to|on|for|with|a|an|de|d')"
RUNIN = re.compile(rf"^({_W}(?: {_W}){{0,6}}(?: \([A-Z][\w ]{{1,14}}\))?):\s")


# ── Assembly ──────────────────────────────────────────────────────────────────

def build_vocab(doc_pdf):
    words = collections.Counter()
    for page in doc_pdf:
        txt = clean_chars(page.get_text())
        words.update(w.lower() for w in re.findall(r"[A-Za-z]+(?:-[A-Za-z]+)*", txt))
    return words


def load_dict():
    try:
        return {w.strip().lower() for w in open("/usr/share/dict/words") if len(w.strip()) > 1 or w.strip() in ("a", "I")}
    except OSError:
        return set()


def segmenter(vocab, dictionary):
    """Split zero-gap run-togethers ("fireresistancefullplate") into known words."""
    known = {w for w, n in vocab.items() if n >= 3 and "-" not in w} | dictionary
    common = {w for w, n in vocab.items() if n >= 3}

    def split(tok):
        l = tok.lower()
        n = len(l)
        best = [None] * (n + 1)
        best[0] = (0, [])
        for i in range(1, n + 1):
            for j in range(max(0, i - 20), i):
                if best[j] is None:
                    continue
                piece = l[j:i]
                if piece in known and (len(piece) > 1 or piece == "a"):
                    cost = best[j][0] + (1 if piece in common else 1.6)
                    if best[i] is None or cost < best[i][0]:
                        best[i] = (cost, best[j][1] + [(j, i)])
        if best[n] is None or len(best[n][1]) < 2:
            return None
        return " ".join(tok[a:b] for a, b in best[n][1])
    return known, split


SUFFIXES = ("s", "es", "ed", "d", "ing", "ies", "ied", "er", "ers", "ly", "tion", "tions", "ation", "ations", "ment", "ments", "ness")


def is_word(tok, known):
    l = tok.lower()
    if l in known:
        return True
    for suf in SUFFIXES:
        if l.endswith(suf) and len(l) - len(suf) >= 3:
            stem = l[: -len(suf)]
            if stem in known or stem + "e" in known or (suf.startswith("i") and stem + "y" in known):
                return True
    return False


def fix_runtogethers(text, known, split, log, page):
    """Last resort for zero-gap run-togethers the geometry can't see.

    Only long all-lowercase tokens that aren't words (allowing common suffixes),
    and only when every piece of the split is a real word of 3+ letters (or a
    short function word). Every split is logged for review.
    """
    short_ok = {"a", "an", "of", "to", "by", "in", "on", "or", "at", "is", "it", "be", "as"}
    def rep(m):
        tok = m.group(0)
        if is_word(tok, known):
            return tok
        out = split(tok)
        if out and all(len(w) >= 3 or w.lower() in short_ok for w in out.split()):
            log.append(f"p.{page} split (dictionary): {tok} → {out}")
            return out
        log.append(f"p.{page} unknown long token (left as is): {tok}")
        return tok
    return re.sub(r"(?<![\w*])[a-z]{15,}(?![\w])", rep, text)


def dehyphen_join(prev_text, nxt_text, vocab):
    """Return (prev_text', sep) to join a line ending prev_text with nxt_text."""
    m = re.search(r"([A-Za-z]+)-$", prev_text)
    if m:
        if nxt_text[:1].isupper():
            return prev_text, ""                     # Lower-/City → Lower-City
        tm = re.match(r"([A-Za-z]+)", nxt_text)
        if tm:
            head, tail = m.group(1), tm.group(1)
            joined, hyph = (head + tail).lower(), f"{head}-{tail}".lower()
            if joined in vocab or hyph not in vocab:
                return prev_text[:-1], ""
            return prev_text, ""
    if prev_text.endswith(("—", "/")):
        return prev_text, ""
    return prev_text.rstrip(), " "


def assemble(pdf, first, last, log):
    vocab = build_vocab(pdf)
    out = []          # (kind, payload, box, page); payload = runs for "p", text otherwise
    para = None       # dict(runs, box, page)

    def flush():
        nonlocal para
        if para and "".join(r[0] for r in para["runs"]).strip():
            out.append(("p", para["runs"], para["box"], para["page"]))
        para = None

    def mark_page(pno, box):
        out.append(("page", str(pno), box, pno))

    for pno in range(first, last + 1):
        items = page_lines(pdf[pno - 1], pno, log)
        if not items:
            log.append(f"p.{pno} no text kept")
        page_marked = False
        col_x0 = {}
        for side in ("L", "R", "full"):
            xs = [ln.x0 for s, ln in items if s == side and heading_level(ln) is None]
            col_x0[side] = min(xs) if xs else None

        prev_ln = prev_side = None
        after_heading = True
        for side, ln in items:
            lvl = heading_level(ln)
            if lvl == "chapter":
                flush()
                prev_ln, after_heading = None, True
                continue
            if lvl is not None:
                flush()
                if not page_marked:
                    mark_page(pno, ln.box); page_marked = True
                ht = heading_case(heading_text(ln))
                if out and out[-1][0] == ("h", lvl) and prev_ln is not None and heading_level(prev_ln) == lvl \
                        and ln.y0 - prev_ln.y1 < ln.max_size:
                    k, t, b, p = out[-1]
                    out[-1] = (k, f"{t} {ht}", b, p)
                else:
                    out.append((("h", lvl), ht, ln.box, pno))
                prev_ln, prev_side, after_heading = ln, side, True
                continue

            x0c = col_x0.get(side) or ln.x0
            indent = ln.x0 - x0c
            indented = indent >= INDENT
            # Drop-cap wrap: consecutive lines sharing the same deep indent are one paragraph
            if indented and prev_ln is not None and side == prev_side and heading_level(prev_ln) is None \
                    and abs(prev_ln.x0 - ln.x0) < 2 and indent > 25:
                indented = False
            gap_break = False
            if prev_ln is not None and side == prev_side and heading_level(prev_ln) is None:
                gap_break = (ln.y0 - prev_ln.y0) > PARA_GAP * max(ln.size, 10) * 1.05
            box_change = para is not None and para["box"] != ln.box
            first_run = next((r for r in ln.runs if r[0].strip()), ln.runs[0])
            label_start = bool(first_run[1] and first_run[0].strip().endswith(":"))
            starts_new = para is None or indented or gap_break or box_change or label_start

            runs = [list(r) for r in ln.runs]
            if starts_new:
                flush()
                if not page_marked:
                    mark_page(pno, ln.box); page_marked = True
                runs[0][0] = runs[0][0].lstrip()
                if after_heading and indent > 25 and re.match(r"[a-z]", ln.text.strip()):
                    log.append(f"p.{pno} paragraph starts lowercase — drop cap missing? '{ln.text.strip()[:30]}'")
                para = {"runs": runs, "box": ln.box, "page": pno}
            else:
                last = para["runs"][-1]
                last[0], sep = dehyphen_join(last[0], runs[0][0].lstrip(), vocab)
                runs[0][0] = runs[0][0].lstrip()
                if sep:
                    # the joining space takes the style of the preceding run so phrases stay whole
                    last[0] += sep
                para["runs"].extend(runs)
            prev_ln, prev_side, after_heading = ln, side, False
        if not page_marked:
            log.append(f"p.{pno} nothing starts on this page (art, or a paragraph carried over); no anchor")
    flush()
    return out, vocab


def myriad_pages(pdf, first, last):
    pages = set()
    for pno in range(first, last + 1):
        c = collections.Counter()
        for b in pdf[pno - 1].get_text("dict")["blocks"]:
            for l in b.get("lines", []):
                for s in l["spans"]:
                    c["M" if "Myriad" in s["font"] else "E"] += len(s["text"])
        if sum(c.values()) and c["M"] / sum(c.values()) > 0.5:
            pages.add(pno)
    return pages


def render_md(blocks, unstyled, vocab, log):
    known, split = segmenter(vocab, load_dict())
    lines = []
    in_box = False
    for kind, payload, box, page in blocks:
        if in_box and not box:
            lines.append("")
            in_box = False
        if kind == "page":
            lines.append(f"><!-- p.{payload} -->" if in_box else f"<!-- p.{payload} -->")
            lines.append(">" if in_box else "")
            continue
        pre = ">" if box else ""
        if isinstance(kind, tuple):
            lvl = kind[1]
            text = heading_case(payload)
            if lvl == "boxtitle":
                if in_box:
                    lines.append("")
                lines += [f"> ##### {text} (3.5e)", ">"]
                in_box = True
                continue
            hashes = "#" * lvl
            lines += [f"{pre}{hashes} {text}", pre]
            continue
        t = re.sub(r"[ \t]{2,}", " ", run_markup(payload)).strip()
        t = fix_runtogethers(t, known, split, log, page)
        if page in unstyled:
            m = RUNIN.match(t)
            if m and len(m.group(1)) <= 45:
                t = f"**{m.group(1)}:** " + t[m.end():]
                log.append(f"p.{page} run-in bold (heuristic): {m.group(1)}")
        if box and not in_box:
            lines += ["> ##### (untitled box) (3.5e)", ">"]
            in_box = True
            log.append(f"p.{page} box continues without a title")
        lines += [f"{pre}{t}", pre]
    md = "\n".join(lines)
    md = re.sub(r"\n{3,}", "\n\n", md)
    md = re.sub(r"(>\n){2,}", ">\n", md)
    return md.strip() + "\n"


# ── Checks ────────────────────────────────────────────────────────────────────

def apply_fixes(md, path, first, last, log):
    """Replay hand fixes from a TSV: page<TAB>old<TAB>new<TAB>note.

    Each `old` must occur exactly once in the draft, so a fix that stops matching
    after a re-draft is reported instead of silently skipped. Use \\n for newlines.
    """
    if not path.exists():
        return md
    for n, row in enumerate(path.read_text(encoding="utf8").splitlines(), 1):
        if not row.strip() or row.startswith("#"):
            continue
        cols = row.split("\t")
        page, old, new = int(cols[0]), cols[1].replace("\\n", "\n"), cols[2].replace("\\n", "\n")
        if not first <= page <= last:
            continue
        c = md.count(old)
        if c != 1:
            log.append(f"FIX {path.name}:{n} p.{page} matched {c}x, not applied: {old[:50]!r}")
            continue
        md = md.replace(old, new)
        log.append(f"fix applied p.{page}: {old[:40]!r} → {new[:40]!r}")
    return md


def word_counts(pdf, md, first, last):
    """Per-page word counts: PDF text layer vs draft (between anchors)."""
    parts = re.split(r"<!-- p\.(\d+) -->", md)
    draft = collections.Counter()
    cur = first
    for i, chunk in enumerate(parts):
        if i % 2 == 1:
            cur = int(chunk)
        else:
            draft[cur] += len(re.findall(r"[A-Za-z0-9]+", re.sub(r"[*#>]", " ", chunk)))
    rows = []
    for pno in range(first, last + 1):
        src = len(re.findall(r"[A-Za-z0-9]+", clean_chars(pdf[pno - 1].get_text())))
        rows.append((pno, src, draft.get(pno, 0)))
    return rows


# ── CLI ───────────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["draft", "render"])
    ap.add_argument("first", type=int)
    ap.add_argument("last", type=int)
    ap.add_argument("--pdf", default=PDF_DEFAULT)
    ap.add_argument("--out")
    ap.add_argument("--dpi", type=int, default=110)
    a = ap.parse_args()

    pdf = pymupdf.open(a.pdf)
    if a.cmd == "render":
        d = WORK / "png"; d.mkdir(parents=True, exist_ok=True)
        for n in range(a.first, a.last + 1):
            pdf[n - 1].get_pixmap(dpi=a.dpi).save(d / f"p{n:03d}.png")
        print(f"rendered {a.last - a.first + 1} pages → {d}")
        return

    log = []
    blocks, vocab = assemble(pdf, a.first, a.last, log)
    unstyled = myriad_pages(pdf, a.first, a.last)
    md = render_md(blocks, unstyled, vocab, log)
    md = apply_fixes(md, WORK / "fixes.tsv", a.first, a.last, log)
    out = Path(a.out) if a.out else WORK / "draft" / f"p{a.first:03d}-{a.last:03d}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(md, encoding="utf8")

    rows = word_counts(pdf, md, a.first, a.last)
    report = [f"# Draft report p.{a.first}-{a.last}", "",
              f"Unstyled (Myriad) pages: {sorted(unstyled) or 'none'}", "",
              "| page | pdf words | draft words | ratio |", "|---|---|---|---|"]
    for p, s, dr in rows:
        ratio = dr / s if s else 0
        flag = " ⚠" if s > 20 and abs(ratio - 1) > 0.05 else ""
        report.append(f"| {p} | {s} | {dr} | {ratio:.2f}{flag} |")
    ts, td = sum(r[1] for r in rows), sum(r[2] for r in rows)
    report.append(f"| **total** | {ts} | {td} | {td / ts:.3f} |")
    report += ["", "Per-page ratios drift because a paragraph is counted on the page where it starts; the total is the real check.", "", "## Log", ""] + [f"- {x}" for x in log]
    out.with_suffix(".report.md").write_text("\n".join(report) + "\n", encoding="utf8")
    print(f"wrote {out} and {out.with_suffix('.report.md').name}")


if __name__ == "__main__":
    main()
