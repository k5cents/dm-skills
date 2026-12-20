"""Draft the Lyrandar Tower web enhancement (SCoT PDF pp.193-199) as markdown.

Usage: convert-scot-we.py [first last] > draft.md   (default 193 199; PDF from $SCOT_PDF)

The web enhancement is a separate 2005 document with its own layout, so it gets
this small font-driven extractor instead of convert-scot.py's book heuristics.

Two serif columns; Masoch-Dirach headings (>=20 pt initial = H2, 15 pt = H3),
bold 13 pt = H4, "•" bullets with hanging indent, DL5AIcons glyph before NPC
stat lines. Text under 9 pt (credits, legal) and rotated side tabs are dropped.
"""
import importlib.util, re, sys
from pathlib import Path
import pymupdf as fitz

spec = importlib.util.spec_from_file_location("cs", str(Path(__file__).resolve().parent / "convert-scot.py"))
cs = importlib.util.module_from_spec(spec); spec.loader.exec_module(cs)

pdf = fitz.open(cs.PDF_DEFAULT)
first, last = (int(sys.argv[1]), int(sys.argv[2])) if len(sys.argv) > 2 else (193, 199)
vocab = cs.build_vocab(pdf)
cs.DEHYPH_KNOWN.update(cs.load_dict()); cs.DEHYPH_KNOWN.update(w for w, n in vocab.items() if n >= 2 and "-" not in w)


def style(s):
    f = s["font"]
    return ("Bold" in f), ("Italic" in f or "BoldIt" in f)


def split_x(page):
    import collections
    c = collections.Counter()
    for b in page.get_text("dict")["blocks"]:
        for l in b.get("lines", []):
            if abs(l["dir"][0] - 1) < 0.01 and l["spans"] and l["spans"][0]["size"] > 9.5:
                c[round(l["bbox"][0] / 4)] += 1
    top = sorted(k for k, _ in c.most_common(2))
    return top[-1] * 4 - 6 if len(top) == 2 and top[1] - top[0] > 30 else page.rect.width / 2


def lines_of(page):
    W2 = split_x(page)
    out = []
    for b in page.get_text("dict")["blocks"]:
        for l in b.get("lines", []):
            if abs(l["dir"][0] - 1) > 0.01:
                continue
            sp = [s for s in l["spans"] if s["text"].strip() or s["text"] == " "]
            if not any(s["text"].strip() for s in sp):
                continue
            big = max(s["size"] for s in sp)
            fonts = {s["font"] for s in sp if s["text"].strip()}
            if big < 9 or fonts == {"2MrsEavesBold"}:          # credits/legal, page number
                continue
            x0 = min(s["bbox"][0] for s in sp if s["text"].strip())
            x1 = max(s["bbox"][2] for s in sp)
            y0 = min(s["bbox"][1] for s in sp); y1 = max(s["bbox"][3] for s in sp)
            out.append(dict(x0=x0, x1=x1, y0=y0, y1=y1, sp=sp, big=big, fonts=fonts))
    # merge pieces of one baseline (same column, overlapping y)
    for l in out:
        l["R"] = l["x0"] > W2
    out.sort(key=lambda l: (l["R"], round(l["y1"]), l["x0"]))
    merged = []
    for l in out:
        m = merged[-1] if merged else None
        if m and m["R"] == l["R"] and abs(m["y1"] - l["y1"]) < 3:
            m["sp"] += l["sp"]; m["x1"] = l["x1"]; m["big"] = max(m["big"], l["big"]); m["fonts"] |= l["fonts"]
        else:
            merged.append(l)
    return merged


def kind(l):
    if "Masoch-Dirach" in l["fonts"]:
        return "h2" if l["big"] >= 20 else "h3" if l["big"] >= 14.5 else "h3"
    if l["big"] >= 12.5 and "2MrsEavesSmartLigBold" in l["fonts"]:
        return "h4"
    if l["big"] >= 14 and "•" in "".join(s["text"] for s in l["sp"]):
        return "li"
    if "DL5AIcons-Regular" in l["fonts"]:
        return "stat"
    if l["big"] >= 14:
        return "title"
    return "body"


def runs(l):
    r = []
    for s in l["sp"]:
        if s["font"].startswith("DL5AIcons") or s["text"].strip() == "•":
            continue
        b, i = style(s)
        r.append([cs.clean_chars(s["text"]), b, i])
    return r


blocks = []   # [kind, runs, pageno]
for pn in range(first, last + 1):
    page = pdf[pn - 1]
    pend_page = pn
    ls = lines_of(page)
    colx = {}
    for side in (False, True):
        xs = sorted(round(l["x0"]) for l in ls if l["R"] == side and kind(l) == "body")
        cand = [x for x in xs if sum(abs(y - x) < 2 for y in xs) >= 3]
        colx[side] = min(cand) if cand else (min(xs) if xs else 0)
    prev = None; in_li = bool(blocks) and blocks[-1][0] == "li"
    in_st = False
    for l in ls:
        nb = len(blocks)
        k = kind(l); side = l["R"]; cx = colx[side]
        text_runs = runs(l)
        if k in ("h2", "h3", "h4", "title"):
            t = cs.heading_case(re.sub(r"\s+", " ", "".join(r[0] for r in text_runs)).strip())
            if prev and prev[0] == k and abs(l["y0"] - prev_y1) < 6:
                blocks[-1][1] += " " + t
            else:
                blocks.append([k, t, pn])
            in_li = False; prev = (k,); prev_y1 = l["y1"]
            if pend_page and len(blocks) > nb:
                blocks.insert(nb, ["page", None, pend_page]); pend_page = None
            continue
        ind = l["x0"] - cx
        if k != "stat" and not (in_st and k == "body" and ind >= 4 and l["y0"] - prev_y1 < 6):
            in_st = False
        gap = l["y0"] - prev_y1 if prev else 99
        if k == "li":
            blocks.append(["li", text_runs, pn]); in_li = True
        elif k == "stat":
            blocks.append(["p", text_runs, pn]); in_li = False; in_st = True; prev = (k,); prev_y1 = l["y1"]
            if pend_page and len(blocks) > nb:
                blocks.insert(nb, ["page", None, pend_page]); pend_page = None
            continue
        elif in_st and gap < 6 and k == "body" and not ind < 4:
            blocks[-1][1] += [["\n", 0, 0]] + text_runs
        elif in_li and 6 < ind < 16 and (gap < 6 or prev is None):
            blocks[-1][1] += [["\n", 0, 0]] + text_runs
        elif prev and blocks[-1][0] in ("p", "li") and ind < 4 and gap < 6 and blocks[-1][2] == pn or \
                (prev is None and blocks[-1][0] in ("p", "li") and ind < 4):
            blocks[-1][1] += [["\n", 0, 0]] + text_runs
        else:
            blocks.append(["p", text_runs, pn]); in_li = False
        prev = (k,); prev_y1 = l["y1"]
        if pend_page and len(blocks) > nb:
            blocks.insert(nb, ["page", None, pend_page]); pend_page = None
    if pend_page:
        blocks.append(["page", None, pend_page])


def join(rs):
    # rs: runs with "\n" markers at line ends; dehyphenate across them
    out = []
    for r in rs:
        if r[0] == "\n":
            continue
        out.append(r)
    # rebuild with line joins
    res = []; pending = False
    for r in rs:
        if r[0] == "\n":
            pending = True; continue
        if pending and res:
            while len(res) > 1 and not res[-1][0].strip():
                res.pop()
            last = res[-1]
            t, sep = cs.dehyphen_join(last[0].rstrip(), r[0].lstrip(), vocab)
            last[0] = t; r = [sep + r[0].lstrip(), r[1], r[2]]
            pending = False
        res.append(list(r))
    s = cs.run_markup(res)
    s = re.sub(r"[ \t]+", " ", s).strip()
    s = re.sub(r"^\*\*([^*]+?):\*\*\s*", r"**\1:** ", s)
    return s


md = []
for k, v, pn in blocks:
    if k == "page":
        md.append(f"<!-- p.{pn} -->"); continue
    if k == "title":
        md.append(f"<!-- title: {v} -->"); continue
    if k in ("h2", "h3", "h4"):
        md.append({"h2": "##", "h3": "###", "h4": "####"}[k] + " " + v); continue
    t = join(v)
    md.append(("- " if k == "li" else "") + t)
print("\n\n".join(md))
