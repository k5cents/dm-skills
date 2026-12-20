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
    __slots__ = ("x0", "y0", "x1", "y1", "runs", "size", "page", "box", "band", "color", "words", "bullet", "wrap", "fullw", "ttitle")

    def __init__(self, x0, y0, x1, y1, runs, size, page):
        self.x0, self.y0, self.x1, self.y1 = x0, y0, x1, y1
        self.runs = runs            # list of (text, bold, italic, size, font)
        self.size = size            # dominant (by chars) size
        self.page = page
        self.box = False
        self.band = 0
        self.color = 0
        self.words = []   # [text, x0, x1] after space recovery, for table cells
        self.bullet = False
        self.wrap = None       # "L"/"R": beside art that intrudes into the column: indents are contour, not paragraphs
        self.fullw = False     # part of a full-width table
        self.ttitle = False    # a table's title line (becomes its caption)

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


def _word_gap_cluster(values):
    """Find the word-boundary gaps on a line that has lost its space glyphs.

    InDesign set each word separately, so on such a line every word boundary has
    the *same* gap, and that value sits apart from the letter gaps at one end of
    the distribution: the top (e.g. +0.13 vs letters <= 0.06) or, with italic
    overhang, the bottom (e.g. -1.14 vs letters >= -0.93). Returns a predicate,
    or None if no clean cluster exists.
    """
    vals = sorted(round(v, 2) for v in values)
    def cluster(end):
        if end == "top":
            v = vals[-1]; members = [x for x in vals if x >= v - 0.02]; rest = [x for x in vals if x < v - 0.02]
            margin = v - 0.02 - max(rest) if rest else 0
        else:
            v = vals[0]; members = [x for x in vals if x <= v + 0.02]; rest = [x for x in vals if x > v + 0.02]
            margin = min(rest) - (v + 0.02) if rest else 0
        return v, len(members), margin
    best = None
    for end in ("top", "bottom"):
        v, n, margin = cluster(end)
        if n >= 2 and margin >= 0.05 and n <= len(vals) / 3:
            if best is None or n > best[2]:
                best = (end, v, n)
    if best is None:
        return None
    end, v, _ = best
    return (lambda g: g >= v - 0.02) if end == "top" else (lambda g: g <= v + 0.02)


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
    word_gap = None   # predicate on a gap value, when the line needs line-relative spacing
    if re.search(r"[A-Za-z]{16,}", plain) and len(gaps) > 8:
        word_gap = _word_gap_cluster(list(gaps.values()))
    # Letter-spaced lines (loosely justified beside art): most letter gaps exceed the space
    # threshold, so a word gap has to stand well above the line's typical letter gap.
    if word_gap is None and len(gaps) >= 6:
        med = sorted(gaps.values())[len(gaps) // 2]
        size0 = chars[0][0]["size"] if chars else 11
        if med > SPACE_GAP * size0:
            word_gap = lambda g, m=med, z=size0: g > max(1.8 * m, m + 0.12 * z)

    # Pass 2: rebuild runs, inserting spaces; also collect word boxes.
    dom = collections.Counter()
    for sp in raw_line["spans"]:
        dom[round(sp["size"], 1)] += len(sp["chars"])
    dom_size = dom.most_common(1)[0][0] if dom else 11
    idx = 0
    words = []
    cur = None
    for span in raw_line["spans"]:
        font, bold, italic = span_style(span)
        size = round(span["size"], 1)
        buf = []
        for ch in span["chars"]:
            g = gaps.get(idx)
            brk = False
            if g is not None:
                if (word_gap(g) if word_gap else g > SPACE_GAP * size):
                    buf.append(" ")
                    brk = True
            c = ch["c"]
            if c.isdigit() and span["size"] < 0.72 * dom_size:
                c = "⁰¹²³⁴⁵⁶⁷⁸⁹"[int(c)]                 # superscript footnote marker
            buf.append(c)
            if c == " " or brk:
                if cur:
                    words.append(cur)
                cur = None
            if c != " ":
                if cur is None:
                    cur = [c, ch["bbox"][0], ch["bbox"][2]]
                else:
                    cur[0] += c
                    cur[2] = ch["bbox"][2]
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
    if cur:
        words.append(cur)
    ln = Line(x0, y0, x1, y1, runs, size, page_no)
    ln.color = colors.most_common(1)[0][0] if colors else 0
    ln.words = [[clean_chars(w[0]), w[1], w[2]] for w in words]
    if ln.words:
        ln.x0 = ln.words[0][1]       # the bbox includes leading space glyphs; the text starts here
    return ln


def page_lines(page, page_no, log):
    d = page.get_text("rawdict")
    infos = page.get_image_info()
    page_area = page.rect.width * page.rect.height

    rules, art, wrap_art = [], [], []
    for info in infos:
        r = pymupdf.Rect(info["bbox"]) & page.rect
        if r.is_empty:
            continue
        if r.width > 400 and r.height < 30 and r.x0 > 30 and r.x1 < page.rect.width - 30:
            rules.append(r)                       # ornament bar around a stat box
        elif 0.08 * page_area < r.width * r.height < 0.9 * page_area and r.width > 150:
            art.append(r)                         # illustration; text on it is a caption
        if 0.008 * page_area < r.width * r.height < 0.9 * page_area and r.width > 40:   # 0.8%: drop-cap art too
            wrap_art.append(r)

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
            caption_style = all(r[1] and r[2] for r in ln.runs if r[0].strip())   # bold italic
            if TABLE_TITLE.match(t):
                pass                              # table title: coloured, but kept
            elif ln.color == 0xFFFFFF or (on_art and ln.max_size < 14 and (ln.color != 0 or caption_style)):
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
                m.words.extend(ln.words)
                m.x1 = ln.x1
                m.y1 = max(m.y1, ln.y1)
                continue
        merged.append(ln)
    lines = merged

    # Inline bullets (unstyled pages set "• text" as one line): strip the glyph, mark the item
    for ln in lines:
        t = ln.text.lstrip()
        if t[:1] in ("•", "◦") and len(t.strip()) > 1:
            for r in ln.runs:
                if r[0].strip():
                    r[0] = re.sub(r"^\s*[•◦]\s*", "", r[0])
                    break
            ln.runs = [r for r in ln.runs if r[0]]
            ln.words = [w for w in ln.words if not re.fullmatch(r"[•◦]+", w[0])]
            for w in ln.words[:1]:
                if w[0][:1] in "•◦":
                    w[0] = w[0].lstrip("•◦")
            ln.bullet = True
            # the glyph was larger than the text: size/x0 now follow the text
            body = [r for r in ln.runs if r[0].strip()]
            if body:
                ln.size = min(ln.size, max(r[3] for r in body))
                for r in ln.runs:
                    if r[3] > 12.5 and r[0].strip() == "":
                        r[3] = ln.size
            if ln.words:
                ln.x0 = ln.words[0][1]

    # Lines beside a cut-out that intrudes into their column from the left
    for ln in lines:
        for a in wrap_art:
            if not a.y0 - 2 <= (ln.y0 + ln.y1) / 2 <= a.y1 + 26:   # art often ends a line or two above its contour
                continue
            if a.x0 < ln.x0 and a.x1 > ln.x0 - 60:
                ln.wrap = "L"                     # cut-out on the left: indents are contour
            elif ln.x0 + 50 < a.x0 < ln.x1 + 60 and a.x1 > ln.x1:
                ln.wrap = ln.wrap or "R"          # cut-out on the right: lines end short

    # Full-width tables: 9-10.5 pt rows whose cells sit on both sides of the gutter on one baseline
    small = [ln for ln in lines if ln.max_size < 10.9]
    shared = [ln for ln in small if any(o is not ln and abs(o.y1 - ln.y1) < 3 and (o.x0 < MID_X) != (ln.x0 < MID_X) for o in small)]
    if len(shared) >= 4:
        y0, y1 = min(l.y0 for l in shared), max(l.y1 for l in shared)
        span = [ln for ln in small if y0 <= ln.y0 <= y1]
        hdr = [l for l in shared if 10 <= l.max_size < 10.9]
        if len(shared) < 0.6 * len(span) or len({l.x0 < MID_X for l in hdr}) < 2:
            shared = []                           # two column tables that happen to share a few baselines
    if len(shared) >= 4:
        while True:                                   # wrapped cell lines run on below the last shared row
            more = [ln for ln in small if y1 < ln.y0 <= y1 + 4 and ln.max_size < TABLE_MAX]
            if not more:
                break
            y1 = max(ln.y1 for ln in more)
        for ln in small:
            if y0 - 14 <= ln.y0 <= y1 + 2:
                ln.fullw = True

    # Bullets arrive as separate 14 pt "•" lines: mark the item line beside each and drop the glyph
    bullets = [ln for ln in lines if ln.text.strip() in ("•", "◦", "–")]
    for b in bullets:
        item = min((ln for ln in lines if ln is not b and ln not in bullets and abs(ln.y0 - b.y0) < 6 and 0 < ln.x0 - b.x1 < 25),
                   key=lambda ln: ln.x0 - b.x1, default=None)
        if item is not None:
            item.bullet = True
    lines = [ln for ln in lines if ln not in bullets or not any(o.bullet and abs(o.y0 - ln.y0) < 6 for o in lines)]

    # Captions off the art: coloured, small, and not aligned to a column edge (centered)
    col_edges = (54, 72, 297, 315)
    kept = []
    for ln in lines:
        if ln.color not in (0,) and ln.max_size < 13.5 and min(abs(ln.x0 - e - ind) for e in col_edges for ind in (0, 18)) > 5 \
                and not ln.bullet and not any(r.x0 <= ln.x0 <= r.x1 for r in []):
            kept.append((ln, True))
        else:
            kept.append((ln, False))
    lines = []
    for ln, cap in kept:
        if cap:
            log.append(f"p.{page_no} dropped (centered coloured caption): {ln.text.strip()[:80]}")
        else:
            lines.append(ln)

    # Stat boxes: region between ornament-bar pairs. A bar right under a table title is the table's rule.
    # Table titles: "TABLE 7–1: …", or a short coloured all-caps 11 pt line just above an ornament bar
    for ln in lines:
        t = ln.text.strip()
        if TABLE_TITLE.match(t) or (t and len(t) <= 60 and not re.search(r"[a-z]", t) and ln.color not in (0, None)
                                    and 10.5 <= ln.max_size < 11.6
                                    and any(-6 <= r.y0 - ln.y1 < 20 and r.x0 - 30 < ln.x0 < r.x1 for r in rules)):
            ln.ttitle = True
    titles = [ln for ln in lines if ln.ttitle]
    for t in titles:                                  # the title of a full-width table reads with the table
        if any(l.fullw and 0 < l.y0 - t.y1 < 40 for l in lines):
            t.fullw = True
    rules = [r for r in rules if not any(-6 <= r.y0 - t.y1 < 20 for t in titles)]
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
        if ln.fullw:
            return True
        if ln.x0 < MID_X - 30 and ln.x1 > MID_X + 30:
            return True
        # centered display line (box titles), even if narrow
        # centered display line (box titles): straddles the gutter, unlike a column heading
        return ln.max_size >= 14 and ln.x0 < MID_X - 5 and ln.x1 > MID_X + 5 and abs((ln.x0 + ln.x1) / 2 - MID_X) < 25
    for ln in lines:
        ln.band = band_of(ln)

    def read_order(group):
        """Full-width lines split the group into segments; each segment reads L then R."""
        fw_ys = sorted(ln.y0 for ln in group if full(ln))
        seg = collections.defaultdict(list)
        for ln in group:
            seg[(sum(1 for y in fw_ys if ln.y0 >= y - 0.5), full(ln))].append(ln)
        out = []
        for k in sorted({k for k, _ in seg}):
            out += [("full", l) for l in sorted(seg.get((k, True), []), key=lambda l: l.y0)]
            rest = seg.get((k, False), [])
            out += [("L", l) for l in sorted((l for l in rest if (l.x0 + l.x1) / 2 < MID_X), key=lambda l: l.y0)]
            out += [("R", l) for l in sorted((l for l in rest if (l.x0 + l.x1) / 2 >= MID_X), key=lambda l: l.y0)]
        return out

    # Body text flows *around* boxes: read each column top to bottom ignoring them,
    # then drop each box in at the first paragraph start after its top edge.
    flow = read_order([ln for ln in lines if not ln.box])
    col_x0 = {}
    for side, ln in flow:
        col_x0[side] = min(col_x0.get(side, ln.x0), ln.x0)

    def starts_para(i):
        side, ln = flow[i]
        if ln.max_size >= 13.5:
            return True
        if ln.x0 - col_x0.get(side, ln.x0) >= INDENT:
            return True
        first = next((r for r in ln.runs if r[0].strip()), ln.runs[0])
        if first[1] and first[0].strip().endswith(":"):
            return True
        if i and flow[i - 1][0] == side and ln.y0 - flow[i - 1][1].y0 > PARA_GAP * max(ln.size, 10) * 1.05:
            return True
        return False

    ordered = list(flow)
    for top, bot in sorted(boxes, reverse=True):      # insert bottom-up so indices stay valid
        box_lines = read_order([ln for ln in lines if ln.box and top <= (ln.y0 + ln.y1) / 2 <= bot])
        if not box_lines:
            continue
        at = len(ordered)
        if not any(ln.y0 > top for _, ln in flow):
            ordered[at:at] = box_lines                # box at the foot of the page: after both columns
            continue
        for i, (side, ln) in enumerate(flow):
            past = ln.y0 > top if side == "L" else True if side == "R" else ln.y0 > top
            if past and starts_para(i):
                at = ordered.index(flow[i])
                break
        ordered[at:at] = box_lines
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
    t = re.sub(r"(?<!['’])\b([A-Z]) (?=[A-Z]{2,})", r"\1", t)
    return t


def heading_case(t):
    """Title-case headings that came through in (small) caps; fix small words."""
    letters = [c for c in t if c.isalpha()]
    if letters and sum(c.isupper() for c in letters) > 0.6 * len(letters):
        t = title_case(t)
    words = [ACRONYMS.get(w, w) for w in t.split()]
    return " ".join(w[:1].upper() + w[1:] if i and words[i - 1].endswith(":") else
                    w if i == 0 or w.lower() not in SMALL_WORDS else w.lower()
                    for i, w in enumerate(words))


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


_W = r"(?:[A-Z0-9][\w'()\-/]*|(?:d'|ir')[A-Z][\w'\-]*|of|the|and|in|to|on|for|with|per|a|an|de)"
RUNIN = re.compile(rf"^({_W}(?:,? {_W}){{0,6}}(?: \([A-Z][\w ]{{1,14}}\))?):(?:\s|(?=\+))")
TABLE_TITLE = re.compile(r"^TABLE \d+[–-]\d+:")    # "TABLE 7–1: NPC ARTIFICER", set above its table
ACRONYMS = {"Npc": "NPC", "Npcs": "NPCs", "Pc": "PC", "Pcs": "PCs", "Dm": "DM", "Xp": "XP"}

# 3.5e monster entries: one "Field: value" per line, wrapped lines hang-indented
STAT_FIELD = re.compile(r"^(Hit Dice|Initiative|Speed|AC|Armor Class|Base Attack/Grapple|Attack|Full Attack|Space/Reach"
                        r"|Special Attacks|Special Qualities|Saves|Abilities|Skills|Feats|Environment|Organization"
                        r"|Challenge Rating|Treasure|Alignment|Advancement|Level Adjustment"
                        # 3.5e spells
                        r"|Level|Components|Casting Time|Range|Targets?|Effect|Area|Duration|Saving Throw|Spell Resistance):\s")



# ── Tables ────────────────────────────────────────────────────────────────────

TABLE_MAX = 10.0      # table cells are set at 9 pt
HEADER_MAX = 10.9     # table headers at 10.5 pt; body text is 10.9-11


def is_table_line(ln):
    return ln.max_size < TABLE_MAX


def is_table_header(ln):
    return TABLE_MAX <= ln.max_size < HEADER_MAX


def cells_by_gap(words, gap=5.0):
    cells = []
    for w in words:
        if cells and w[1] - cells[-1][2] <= gap:
            cells[-1][0] += " " + w[0]
            cells[-1][2] = w[2]
        else:
            cells.append(list(w))
    return cells


def build_table(lines, log, page):
    """Lines (header first if present) → (header_cells, rows, footnotes)."""
    # Cells of one row arrive as separate lines; merge lines that share a baseline.
    merged = []
    for l in sorted(lines, key=lambda l: (round(l.y1), l.x0)):
        if merged and abs(merged[-1].y1 - l.y1) < 3:
            m = merged[-1]
            m.words = sorted(m.words + l.words, key=lambda w: w[1])
            m.runs = m.runs + [[" ", False, False, l.size, ""]] + l.runs
            m.x1 = max(m.x1, l.x1)
            m.size = min(m.size, l.size) if is_table_header(m) == is_table_header(l) else m.size
        else:
            c = Line(l.x0, l.y0, l.x1, l.y1, [list(r) for r in l.runs], l.size, l.page)
            c.words = sorted(l.words, key=lambda w: w[1])
            merged.append(c)
    lines = merged
    headers = []
    while len(headers) < len(lines) - 1 and is_table_header(lines[len(headers)]):
        headers.append(lines[len(headers)])          # a header set on two baselines: "Skill Pts./" over "Feats"
    header = None
    if headers:
        header = headers[-1]                          # the bottom header line sets column starts
    body = lines[len(headers):]
    foot = []
    while body and re.match(r"\s*[*†]", body[-1].text) or (body and foot and not re.match(r"\s*[*†]", body[-1].text) and body[-1].x0 <= foot[0].x0 + 1 and False):
        foot.insert(0, body.pop())
    # Unmarked notes under a table: trailing single-cell lines, at least one of them spanning
    # most of the table ("Fort DC: The DC of the Fortitude save…", "1 This drug is magical…")
    if body and not foot:
        width = max(l.x1 for l in lines) - min(l.x0 for l in lines)
        k = len(body)
        while k > 0 and len(cells_by_gap(body[k - 1].words)) == 1:
            k -= 1
        tail = body[k:]
        if k > 0 and tail and any(l.x1 - l.x0 > 0.5 * width for l in tail) \
                and (tail[0].x1 - tail[0].x0 > 0.5 * width) \
                and re.match(r"\s*([*†]|\d+ |[A-Z][\w ]{0,20}:\s)", tail[0].text):
            foot = tail
            body = body[:k]
    # footnote continuation lines: everything after the first "*" line
    for i, l in enumerate(body):
        if re.match(r"\s*[*†]", l.text):
            foot = body[i:] + foot
            body = body[:i]
            break

    # Column starts: from header cells and every row that splits cleanly by gap
    starts = []
    src_rows = ([header] if header else []) + body
    for l in src_rows:
        cs = cells_by_gap(l.words)
        for c in cs[1:]:
            starts.append(c[1])
    bounds = []
    for x in sorted(starts):
        if bounds and x - bounds[-1][-1] < 10:
            bounds[-1].append(x)
        else:
            bounds.append([x])
    bounds = [min(b) - 1 for b in bounds if len(b) >= 2 or header is None]
    ncol = len(bounds) + 1

    def split(l, centre=False):
        row = [""] * ncol
        for w in l.words:
            x = (w[1] + w[2]) / 2 if centre else w[1]   # header words sit centred over their column
            k = sum(1 for b in bounds if x >= b)
            row[k] = (row[k] + " " + w[0]).strip()
        return row

    # Cell-order mode: when the header and most rows split by whitespace into the same kc cells,
    # map cells by position. Right-aligned or centred columns leave no vertical gutter to cluster on.
    banner = None
    if header is not None:
        kc = len(cells_by_gap(header.words))
        multi = [c for c in (cells_by_gap(l.words) for l in body) if len(c) > 1]
        if kc >= 2 and multi and sum(len(c) == kc for c in multi) >= 0.7 * len(multi):
            full_rows = [c for c in multi if len(c) == kc]
            lo = [sorted(c[i][1] for c in full_rows)[len(full_rows) // 2] for i in range(kc)]
            hi = [sorted(c[i][2] for c in full_rows)[len(full_rows) // 2] for i in range(kc)]
            split_bounds, ncol_bounds = split, ncol
            ncol = kc

            def nearest(c):
                return min(range(kc), key=lambda i: min(abs(c[1] - lo[i]), abs(c[2] - hi[i]), abs((c[1] + c[2]) / 2 - (lo[i] + hi[i]) / 2)))

            def split(l, centre=False):
                nonlocal banner
                row = [""] * kc
                if centre and l is not header:
                    # an upper header line: dash rules mark a banner spanning several columns ("—— Minimum Cost ——")
                    cells, cur, dashed = [], None, False
                    for w in l.words:
                        if re.fullmatch(r"[—–-]{2,}", w[0]):
                            if cur:
                                cells.append(cur + [dashed])
                            cur, dashed = None, True
                            continue
                        if cur and w[1] - cur[2] <= 5.0:
                            cur[0] += " " + w[0]; cur[2] = w[2]
                        else:
                            if cur:
                                cells.append(cur + [dashed])
                                dashed = False
                            cur = list(w)
                    if cur:
                        cells.append(cur + [dashed])
                    for c in cells:
                        if c[3]:
                            banner = c[0]
                        else:
                            row[nearest(c)] = (row[nearest(c)] + " " + c[0]).strip()
                    return row
                cs = cells_by_gap(l.words)
                if cs and cs[0][1] > lo[0] + 20 and cs[0][1] > hi[0]:
                    cs = [[" ".join(c[0] for c in cs), cs[0][1], cs[-1][2]]]   # wrapped text of a later column
                if len(cs) == kc:
                    return [c[0] for c in cs]
                # a row of touching cells runs from the first column to the right edge; a group label stops short
                reaches_edge = bool(cs) and abs(cs[-1][2] - hi[-1]) < 4 and cs[0][1] <= lo[0] + 20
                if (len(cs) > 1 or reaches_edge) and ncol_bounds == kc:
                    return split_bounds(l)                # touching cells: fall back to column positions
                for c in cs:
                    i = nearest(c)
                    row[i] = (row[i] + " " + c[0]).strip()
                return row
            log.append(f"p.{page} table columns by cell order ({kc})")

    hdr = None
    if headers:
        hdr = [""] * ncol
        for h in headers:                             # stack the header lines column by column, top first
            for k, c in enumerate(split(h, centre=True)):
                hdr[k] = (hdr[k] + " " + c).strip()
    rows = []
    for l in body:
        r = split(l)
        filled = [i for i, c in enumerate(r) if c]
        # wrapped cell text: a lowercase continuation in one column joins the row above
        # (or any lone cell outside the first column: the first column keys the rows)
        if rows and len(filled) == 1 and (re.match(r"[a-z(]", r[filled[0]]) or filled[0] > 0):
            k = filled[0]
            prev = rows[-1][k]
            if prev.endswith("-"):
                rows[-1][k] = prev[:-1] + r[k]
            elif re.match(r"\d+(st|nd|rd|th)-level ", prev) and re.match(r"\d+(st|nd|rd|th)-level ", r[k]):
                rows[-1][k] = prev + "/" + r[k]       # 3.5e multiclass: 2nd-level warrior/1st-level fighter
            else:
                rows[-1][k] = (prev + " " + r[k]).strip()
            continue
        rows.append(r)
    if hdr is None and rows:
        hdr, rows = rows[0], rows[1:]
        log.append(f"p.{page} table without a header row; first row used as header")
    # A narrow table set n-up across the page repeats its header: unstack it
    for k in range(1, len(hdr) // 2 + 1):
        if len(hdr) % k == 0 and len(hdr) > k and all(hdr[i:i + k] == hdr[:k] for i in range(0, len(hdr), k)):
            stacked = []
            for g in range(0, len(hdr), k):
                stacked += [r[g:g + k] for r in rows if any(r[g:g + k])]
            log.append(f"p.{page} table set {len(hdr) // k}-up; unstacked to {k} columns")
            hdr, rows = hdr[:k], stacked
            break
    if banner:
        log.append(f"p.{page} header banner '{banner}' used as the caption")
    return hdr, rows, foot, banner


def table_md(hdr, rows):
    cols = len(hdr)
    def align(k):
        vals = [r[k] for r in rows if r[k]]
        dice = sum(bool(re.fullmatch(r"[\d–\-+×x/ d,.%gpsc]+(?: (?:minutes?|hours?|days?|rounds?))?", v)) for v in vals)
        return ":---:" if vals and dice >= 0.6 * len(vals) and k == 0 else "---"
    esc = lambda c: c.replace("|", "\\|").replace("*", "\\*")
    out = ["| " + " | ".join(esc(c) for c in hdr) + " |",
           "|" + "|".join(align(k) for k in range(cols)) + "|"]
    for r in rows:
        cells = [esc(c) for c in r]
        if cols > 1 and cells[0] and not any(cells[1:]):
            cells[0] = f"**{cells[0]}**"            # group row ("Foot Travel")
        out.append("| " + " | ".join(cells) + " |")
    return out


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
    known = {w for w, n in vocab.items() if n >= 3 and "-" not in w and w not in SUFFIXES} | dictionary
    # Line-end hyphenation leaves fragments ("ing", "tion") in the raw vocabulary; they aren't words.
    common = {w for w, n in vocab.items() if n >= 3 and w not in SUFFIXES and (len(w) > 3 or w in dictionary)}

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
                if (len(piece) > 1 or piece == "a") and (piece in known or (len(piece) > 4 and is_word(piece, known))):
                    cost = best[j][0] + (1 if piece in common else 2.2)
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
    # Case joins: "Master'sGuide", "EBERRONCampaign" (small caps run into the next word)
    def case_join(m):
        log.append(f"p.{page} case-join split: {m.group(0)}")
        return f"{m.group(1)} {m.group(2)}"
    text = re.sub(r"\b([A-Za-z]+'s|[A-Z]{4,})([A-Z][a-z]{2,})", case_join, text)
    short_ok = {"a", "an", "of", "to", "by", "in", "on", "or", "at", "is", "it", "be", "as"}
    def rep(m):
        tok = m.group(0)
        if is_word(tok, known):
            return tok
        out = split(tok)
        if out and all(len(w) >= 3 or w.lower() in short_ok for w in out.split()) \
                and (len(out.split()) >= 3 or len(tok) >= 18):
            log.append(f"p.{page} split (dictionary): {tok} → {out}")
            return out
        log.append(f"p.{page} unknown long token (left as is): {tok}")
        return tok
    return re.sub(r"(?<![\w*])[a-z]{15,}(?![\w])", rep, text)


DEHYPH_KNOWN = set()


def dehyphen_join(prev_text, nxt_text, vocab):
    """Return (prev_text', sep) to join a line ending prev_text with nxt_text."""
    m = re.search(r"([A-Za-z]+)-$", prev_text)
    if m:
        if nxt_text[:1].isupper():
            return prev_text, ""                     # Lower-/City → Lower-City
        tm = re.match(r"([A-Za-z]+)", nxt_text)
        if tm:
            head, tail = m.group(1), tm.group(1)
            joined = (head + tail).lower()
            if vocab.get(f"{head}-{tail}".lower(), 0) > vocab.get(joined, 0):
                return prev_text, ""                 # the book prints it hyphenated ("flat-footed")
            # Join only into a real word; otherwise it's a compound ("half-celestial",
            # "behind-the-scenes") and keeps its hyphen.
            if vocab.get(joined, 0) >= 1 and is_word(joined, DEHYPH_KNOWN) or is_word(joined, DEHYPH_KNOWN):
                return prev_text[:-1], ""
            return prev_text, ""
    if prev_text.endswith(("—", "/")):
        return prev_text, ""
    return prev_text.rstrip(), " "


def assemble(pdf, first, last, log):
    vocab = build_vocab(pdf)
    # Words the book itself prints unbroken at least twice, plus the system dictionary
    DEHYPH_KNOWN.update(load_dict())
    DEHYPH_KNOWN.update(w for w, n in vocab.items() if n >= 2 and "-" not in w)
    out = []          # (kind, payload, box, page); payload = runs for "p", text otherwise
    para = None       # dict(runs, box, page)
    colx1_of = {}     # id(line) -> its page's right column edge
    resumes = set()   # id(runs) of paragraphs that only broke because a box interrupted them
    resumes_t = set() # ... or a table set across the page (checked against punctuation later)
    after_table = False
    pending_caption = None

    def flush():
        nonlocal para
        if para and "".join(r[0] for r in para["runs"]).strip():
            out.append(("li" if para.get("list") else "p", para["runs"], para["box"], para["page"]))
        para = None

    def mark_page(pno, box):
        out.append(("page", str(pno), box, pno))

    for pno in range(first, last + 1):
        items = page_lines(pdf[pno - 1], pno, log)
        if not items:
            log.append(f"p.{pno} no text kept")
        page_marked = False
        col_x0, col_x1 = {}, {}
        for side in ("L", "R", "full"):
            xs = [ln.x0 for s, ln in items if s == side and heading_level(ln) is None]
            # the column's left edge: the lowest x0 that several lines share (a stray line doesn't move it)
            common = [x for x in xs if sum(abs(x - y) < 1.5 for y in xs) >= 3]
            col_x0[side] = min(common or xs) if xs else None
            x1s = sorted(ln.x1 for s, ln in items if s == side and heading_level(ln) is None)
            col_x1[side] = x1s[int(len(x1s) * 0.9)] if x1s else None

        # Group table regions (optional 10.5 pt header + 9 pt rows, same column)
        tables = {}
        i = 0
        while i < len(items):
            side, ln = items[i]
            j = i
            while is_table_header(items[j][1]) and j + 1 < len(items) and items[j + 1][0] == side \
                    and (is_table_header(items[j + 1][1]) or is_table_line(items[j + 1][1])) \
                    and items[j + 1][1].y0 - ln.y0 < 30:   # header cells (maybe on two baselines)
                j += 1
            if is_table_line(items[j][1]) and (j > i or is_table_line(ln)):
                k = j
                while k + 1 < len(items) and items[k + 1][0] == side and is_table_line(items[k + 1][1]):
                    k += 1
                if k - i >= 2:                      # 3+ lines: a table, not stray small print
                    tables[i] = k
                    i = k + 1
                    continue
            i += 1

        prev_ln = prev_side = None
        after_heading = True
        skip_to = -1
        for idx_item, (side, ln) in enumerate(items):
            if idx_item <= skip_to:
                continue
            if idx_item in tables:
                flush()
                if not page_marked:
                    mark_page(pno, ln.box); page_marked = True
                region = [l for _, l in items[idx_item:tables[idx_item] + 1]]
                hdr, rows, foot, banner = build_table(region, log, pno)
                pending_caption = pending_caption or banner
                if pending_caption:
                    out.append((("caption",), pending_caption, ln.box, pno))
                    pending_caption = None
                out.append(("table", table_md(hdr, rows), ln.box, pno))
                after_table = True
                if foot:
                    # one paragraph per note: a note starts with a marker or a "Label:"
                    notes = []
                    for fl in foot:
                        if not notes or re.match(r"\s*([*†]|\d+ |[A-Z][\w ]{0,20}:\s)", fl.text):
                            notes.append([])
                        runs = notes[-1]
                        if runs:
                            runs[-1][0], sep = dehyphen_join(runs[-1][0].rstrip(), fl.text.lstrip(), vocab)
                            runs[-1][0] += sep
                        runs += [list(r) for r in fl.runs]
                    for runs in notes:
                        runs[0][0] = runs[0][0].lstrip()
                        out.append(("p", runs, ln.box, pno))
                log.append(f"p.{pno} table: {len(hdr)} cols × {len(rows)} rows — check")
                skip_to = tables[idx_item]
                prev_ln, prev_side, after_heading = region[-1], side, False
                continue
            t_ = ln.text.strip()
            caps_title = (t_ and len(t_) <= 60 and not re.search(r"[a-z]", t_) and ln.color not in (0, None)
                          and 10.5 <= ln.max_size < 11.6 and (idx_item + 1) in tables)
            if ln.ttitle or caps_title:              # coloured caps line right above a table: its title
                flush()
                pending_caption = heading_case(re.sub(r"\s+", " ", ln.text.strip()).replace("’", "'"))
                continue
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
            colx1_of[id(ln)] = col_x1.get(side)
            indent = ln.x0 - x0c
            indented = indent >= INDENT
            same_flow = prev_ln is not None and side == prev_side and heading_level(prev_ln) is None
            if indented and same_flow and ln.wrap == "L" and prev_ln.x1 > (col_x1.get(side) or ln.x1) - 15:
                indented = False                     # contour of a cut-out, and the line above ran full width
            if indented and same_flow:
                prev_indent = prev_ln.x0 - x0c
                if indent > 25 and abs(prev_ln.x0 - ln.x0) < 2:
                    indented = False                 # drop-cap wrap: same deep indent
                elif indent > 25 and ln.x0 >= prev_ln.x0 - 2 \
                        and prev_ln.x1 > (col_x1.get(side) or ln.x1) - 15:
                    indented = False                 # text wrapping around art: each line starts further in
                elif para is not None and para.get("list") and abs(indent - para["item_rel"]) < 3:
                    indented = False                 # hanging indent of a list item
            gap_break = False
            if prev_ln is not None and side == prev_side and heading_level(prev_ln) is None:
                gap_break = (ln.y0 - prev_ln.y0) > PARA_GAP * max(ln.size, 10) * 1.05
            box_change = para is not None and para["box"] != ln.box
            first_run = next((r for r in ln.runs if r[0].strip()), ln.runs[0])
            label_start = bool(first_run[1] and first_run[0].strip().endswith(":"))
            in_list = para is not None and (para.get("list") or para.get("list_para")) and not ln.bullet \
                and para["box"] == ln.box
            # did the line above run to its right edge? (that page's column edge; beside art, the next line's end)
            prev_edge = colx1_of.get(id(prev_ln)) or (prev_ln.x1 if prev_ln is not None else 0)
            if prev_ln is not None and prev_ln.wrap:
                prev_edge = min(prev_edge, ln.x1)
            prev_full = prev_ln is None or prev_ln.x1 > prev_edge - 15   # new page: unknown, so keep going
            if in_list and not prev_full:
                in_list = False                      # the item's last line was short: it ended
                starts_new = True
            if in_list and abs(indent - para["item_rel"]) < 3:
                indented = False                     # list item continuing, also across a column or page break
                gap_break = False if prev_side != side else gap_break
            starts_new = para is None or indented or gap_break or box_change or label_start or ln.bullet \
                or (para is not None and para.get("list") and not ln.bullet and not prev_full)
            if in_list and abs(indent - para["item_rel"]) >= 3:
                starts_new = True                    # back at the margin: the list has ended
            stat_line = not ln.box and (indent < INDENT or bool(para and para.get("stat"))) \
                and bool(STAT_FIELD.match(ln.text.strip()))   # unboxed; the first field at the margin
            if stat_line:
                starts_new = True                    # each monster stat field is its own line
            elif para is not None and para.get("stat"):
                if indent >= INDENT:
                    starts_new = box_change or gap_break  # hanging indent continues the field
                else:
                    starts_new = True                     # back at the margin: the stat block has ended

            runs = [list(r) for r in ln.runs]
            if os.environ.get("SCOT_DEBUG") and pno == int(os.environ["SCOT_DEBUG"]):
                print("DBG", repr(ln.text[:25]), dict(sn=starts_new, ind=indented, gap=gap_break, il=in_list,
                      pf=prev_full, rel=round(indent), item=para and round(para["item_rel"]), lst=para and para.get("list")), file=sys.stderr)
            if starts_new:
                list_para = (para is not None and bool(para.get("list") or para.get("list_para")) and not ln.bullet
                             and para["box"] == ln.box and 12 <= indent - para["item_rel"] <= 30)
                prev_item_rel = para["item_rel"] if para is not None else None
                flush()
                if not page_marked:
                    mark_page(pno, ln.box); page_marked = True
                runs[0][0] = runs[0][0].lstrip()
                if after_heading and indent > 25 and re.match(r"[a-z]", ln.text.strip()):
                    log.append(f"p.{pno} paragraph starts lowercase — drop cap missing? '{ln.text.strip()[:30]}'")
                if box_change and not ln.box and not (indented or gap_break or label_start or ln.bullet or stat_line):
                    resumes.add(id(runs))            # back from a box mid-paragraph
                if after_table and not ln.box and not (indented or label_start or ln.bullet or stat_line):
                    resumes_t.add(id(runs))
                para = {"runs": runs, "box": ln.box, "page": pno, "list": ln.bullet, "item_x": ln.x0,
                        "item_rel": prev_item_rel if list_para else indent, "stat": stat_line,
                        "list_para": list_para}   # a paragraph inside a list item: keeps the item's hanging indent
            else:
                last = para["runs"][-1]
                last[0], sep = dehyphen_join(last[0], runs[0][0].lstrip(), vocab)
                runs[0][0] = runs[0][0].lstrip()
                if sep:
                    # the joining space takes the style of the preceding run so phrases stay whole
                    last[0] += sep
                para["runs"].extend(runs)
            prev_ln, prev_side, after_heading = ln, side, False
            after_table = False
        if not page_marked:
            log.append(f"p.{pno} nothing starts on this page (art, or a paragraph carried over); no anchor")
    flush()

    # A box set at the foot of a page interrupts a paragraph that runs on to the next page: rejoin it
    def text_of(runs):
        return "".join(r[0] for r in runs).strip()
    i = 0
    while i < len(out):
        if out[i][0] == "p" and not out[i][2]:
            j = i + 1
            while j < len(out) and (out[j][2] or out[j][0] in ("page", "table", ("caption",))):
                j += 1
            between = out[i + 1:j]
            if j < len(out) and out[j][0] == "p" and (
                    (id(out[j][1]) in resumes and any(o[2] for o in between))
                    or (id(out[j][1]) in resumes_t and any(o[0] == "table" for o in between)
                        and not re.search(r"[.!?:\"”)]$", text_of(out[i][1])))):
                runs = out[i][1]
                runs[-1][0], sep = dehyphen_join(runs[-1][0].rstrip(), out[j][1][0][0].lstrip(), vocab)
                runs[-1][0] += sep
                out[j][1][0][0] = out[j][1][0][0].lstrip()
                runs.extend(out[j][1])
                log.append(f"p.{out[j][3]} paragraph rejoined across a box")
                del out[j]
                continue
        i += 1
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
        if kind == "table":
            if box and not in_box:
                lines += ["> ##### (untitled box) (3.5e)", ">"]
                in_box = True
            lines += [f"{pre}{row}" for row in payload] + [pre]
            continue
        if kind == ("caption",):
            lines.append(f"{pre}##### {payload}")   # 5etools: a title line directly above a table is its caption
            continue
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
        if kind == "li":
            t = re.sub(r"[ \t]{2,}", " ", run_markup(payload)).strip()
            t = fix_runtogethers(t, known, split, log, page)
            if box and not in_box:
                lines += ["> ##### (untitled box) (3.5e)", ">"]
                in_box = True
            if lines and lines[-1] == pre and len(lines) > 1 and lines[-2].startswith(f"{pre}- "):
                lines.pop()                          # keep list items contiguous
            lines += [f"{pre}- {t}", pre]
            continue
        t = re.sub(r"[ \t]{2,}", " ", run_markup(payload)).strip()
        t = re.sub(r"(?<=\w)— (?=\w)|(?<=\w) —(?=\w)", "—", t)   # the book closes its em dashes
        t = fix_runtogethers(t, known, split, log, page)
        t = re.sub(r"(?<=[a-z])B(?=[,.;]|$)", " (B)", t)   # 3.5e superscript bonus-feat marker: "Improved InitiativeB"
        if page in unstyled:
            m = RUNIN.match(t)
            if m and len(m.group(1)) <= 45:
                t = f"**{m.group(1)}:** " + t[m.end():].lstrip()
                log.append(f"p.{page} run-in bold (heuristic): {m.group(1)}")
        if box and not in_box:
            lines += ["> ##### (untitled box) (3.5e)", ">"]
            in_box = True
            log.append(f"p.{page} box continues without a title")
        lines += [f"{pre}{t}", pre]
    md = "\n".join(lines)
    # "(3.5e)" only on boxes that hold a stat block; plain sidebars keep their title
    def tag_box(m):
        title, body = m.group(1), m.group(2)
        if re.search(r"\bCR \d|; HD \d|Starting Attitude:|^>\((?:[LNC][GNE]|N) [a-z]", body, re.M):
            return m.group(0)
        return f"> ##### {title}\n{body}"
    md = re.sub(r"> ##### (.+?) \(3\.5e\)\n((?:>.*\n?)*)", tag_box, md)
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
