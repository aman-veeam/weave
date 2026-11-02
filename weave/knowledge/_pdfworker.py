"""PDF text extraction. Runs as its own isolated process (python -I) so a hostile or broken PDF can only
hang or crash this worker, never the web server. Standalone on purpose: it imports nothing from aifluence.

stdin: PDF bytes.  argv: max_pages max_chars.  stdout: one JSON object {"blocks", "flags"} or {"error"}.
"""
import io
import json
import re
import sys
from collections import Counter
from statistics import median

MAX_PAGES, MAX_CHARS = int(sys.argv[1]), int(sys.argv[2])
BULLET = re.compile(r"^(?:[•●▪◦‣\-–*])\s+|^\d{1,2}[.)]\s+")


def is_white(color) -> bool:
    try:
        v = list(color) if isinstance(color, (list, tuple)) else [color]
        if len(v) in (1, 3):
            return all(isinstance(x, (int, float)) and x >= 0.98 for x in v)
        return len(v) == 4 and all(isinstance(x, (int, float)) and x <= 0.02 for x in v)  # CMYK white
    except Exception:
        return False


def main():
    from pdfminer.high_level import extract_pages
    from pdfminer.layout import LAParams, LTAnno, LTChar, LTTextContainer, LTTextLine
    from pdfminer.pdfdocument import PDFDocument
    from pdfminer.pdfpage import PDFPage
    from pdfminer.pdfparser import PDFParser
    from pdfminer.pdftypes import resolve1

    data = sys.stdin.buffer.read()
    flags = []
    try:
        doc = PDFDocument(PDFParser(io.BytesIO(data)))
        cat = doc.catalog
        if "OpenAction" in cat or "AA" in cat:
            flags.append("runs an action when opened")
        names = resolve1(cat.get("Names")) if cat.get("Names") is not None else None
        if isinstance(names, dict):
            if "JavaScript" in names:
                flags.append("contains JavaScript")
            if "EmbeddedFiles" in names:
                flags.append("contains embedded files")
        pages = sum(1 for _, _ in zip(PDFPage.get_pages(io.BytesIO(data)), range(MAX_PAGES + 1)))
    except Exception as e:
        name = type(e).__name__
        print(json.dumps({"error": "password" if ("Password" in name or "Encrypt" in name) else "unreadable"}))
        return
    if pages > MAX_PAGES:
        print(json.dumps({"error": "pages"}))
        return

    boxes, hidden, per_page_hf = [], 0, []
    for page in extract_pages(io.BytesIO(data), laparams=LAParams(), maxpages=MAX_PAGES):
        h, hf = page.height, set()
        for box in page:
            if not isinstance(box, LTTextContainer):
                continue
            lines = []
            for ln in box:
                if not isinstance(ln, LTTextLine):
                    continue
                parts, sizes, bold = [], [], 0
                for el in ln:
                    if isinstance(el, LTChar):
                        if el.size < 3 or is_white(getattr(el.graphicstate, "ncolor", None)):
                            hidden += bool(el.get_text().strip())
                            continue
                        parts.append(el.get_text())
                        sizes.append(el.size)
                        bold += "bold" in el.fontname.lower()
                    elif isinstance(el, LTAnno) and parts:
                        parts.append(el.get_text())
                text = re.sub(r"\s+", " ", "".join(parts)).strip()
                if not text:
                    continue
                norm = re.sub(r"\d+", "#", text.lower())
                if ln.y1 > 0.93 * h or ln.y0 < 0.07 * h:
                    hf.add(norm)
                lines.append({"t": text, "size": round(median(sizes) * 2) / 2, "bold": bold > len(sizes) / 2, "norm": norm})
            if lines:
                boxes.append(lines)
        per_page_hf.append(hf)
    counts = Counter(n for hf in per_page_hf for n in hf)
    repeated = {n for n, c in counts.items() if c >= max(3, int(0.4 * len(per_page_hf)))}  # running headers, footers, page numbers
    boxes = [[l for l in b if l["norm"] not in repeated] for b in boxes]
    boxes = [b for b in boxes if b]

    body = Counter()
    for b in boxes:
        for l in b:
            body[l["size"]] += len(l["t"])
    body_size = body.most_common(1)[0][0] if body else 0
    big = sorted({l["size"] for b in boxes for l in b if body_size and l["size"] >= body_size * 1.15}, reverse=True)
    level = {s: min(i + 1, 4) for i, s in enumerate(big)}
    bold_level = min(len(big) + 1, 4)

    blocks, total, cut = [], 0, False
    for b in boxes:
        cur = None

        def flush():
            nonlocal cur, total
            if cur:
                blocks.append({"t": cur[0], "x": cur[1]})
                total += len(cur[1])
            cur = None

        for l in b:
            t, s = l["t"], l["size"]
            lvl = level.get(s) if len(t) <= 120 and not t.endswith((".", ":")) else None
            if lvl is None and l["bold"] and len(b) == 1 and len(t) <= 80 and not t.endswith(".") and s >= body_size * 0.98:
                lvl = bold_level
            if lvl is not None:
                flush()
                if blocks and blocks[-1]["t"] == f"h{lvl}" and blocks[-1].get("_box") is b:
                    blocks[-1]["x"] += " " + t  # a heading that wrapped onto a second line
                else:
                    blocks.append({"t": f"h{lvl}", "x": t, "_box": b})
                continue
            if BULLET.match(t):
                flush()
                cur = ("li", BULLET.sub("", t, count=1))
            elif cur:
                cur = (cur[0], cur[1][:-1] + t if cur[1].endswith("-") and t[:1].islower() else cur[1] + " " + t)
            else:
                cur = ("p", t)
        flush()
        if total > MAX_CHARS:
            cut = True
            break
    for blk in blocks:
        blk.pop("_box", None)
    if hidden:
        flags.append(f"hidden text in {hidden} place(s)")
    if cut:
        flags.append("text was cut because the document is very long")
    print(json.dumps({"blocks": blocks, "flags": flags}))


try:
    main()
except Exception:
    print(json.dumps({"error": "unreadable"}))
