"""Safe text extraction from .docx and .md. We only read text, never run or open anything."""
import io
import json
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from defusedxml import ElementTree

from .. import config

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


class Rejected(Exception):
    """Upload refused. The message is safe to show to the user."""


def parse(filename: str, data: bytes):
    """Return (blocks, flags). blocks: [{'t': 'h1'..'h4'|'p'|'li'|'code', 'x': text}]."""
    ext = Path(filename).suffix.lower()
    if ext == ".docx":
        return _docx(data)
    if ext in (".md", ".markdown"):
        return _md(data)
    if ext == ".pdf":
        return _pdf(data)
    raise Rejected("Only .docx, .md and .pdf files are accepted")


def _pdf(data: bytes):
    if not data.startswith(b"%PDF-"):
        raise Rejected("Not a real PDF file (bad file signature)")
    flags = []
    try:
        r = subprocess.run([sys.executable, "-I", str(Path(__file__).with_name("_pdfworker.py")),
                            str(config.PDF_MAX_PAGES), str(config.PDF_MAX_CHARS)],
                           input=data, capture_output=True, timeout=config.PDF_TIMEOUT_S, cwd=tempfile.gettempdir())
    except subprocess.TimeoutExpired:
        raise Rejected("This PDF took too long to read and was stopped")
    try:
        out = json.loads(r.stdout.decode("utf-8")) if r.returncode == 0 else {"error": "unreadable"}
    except ValueError:
        out = {"error": "unreadable"}
    err = out.get("error") if isinstance(out, dict) else "unreadable"
    if err == "password":
        raise Rejected("Password-protected PDFs are not supported")
    if err == "pages":
        raise Rejected(f"PDF has more than {config.PDF_MAX_PAGES} pages. Split it into parts")
    if err:
        raise Rejected("Could not read this PDF (damaged or not a text PDF)")
    blocks = [{"t": b["t"], "x": b["x"][:20000]} for b in out.get("blocks", [])
              if isinstance(b, dict) and b.get("t") in ("h1", "h2", "h3", "h4", "p", "li") and isinstance(b.get("x"), str)]
    flags = [f for f in out.get("flags", []) if isinstance(f, str)][:10]
    if not blocks:
        raise Rejected("No text found in this PDF. Scanned PDFs (images of pages) are not supported yet")
    return blocks, flags


def _run_hidden(rpr) -> bool:
    v = rpr.find(W + "vanish")
    if v is not None and v.get(W + "val", "true").lower() not in ("0", "false"):
        return True
    col = rpr.find(W + "color")
    if col is not None and col.get(W + "val", "").upper() == "FFFFFF":
        return True
    sz = rpr.find(W + "sz")
    if sz is not None and sz.get(W + "val", "99").isdigit() and int(sz.get(W + "val")) <= 4:
        return True
    return False


def _docx(data: bytes):
    if not data.startswith(b"PK\x03\x04"):
        raise Rejected("Not a real .docx file (bad file signature)")
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise Rejected("Corrupt .docx file")
    infos = z.infolist()
    if len(infos) > config.MAX_ZIP_ENTRIES or sum(i.file_size for i in infos) > config.MAX_UNZIPPED:
        raise Rejected("Document is too large when unpacked")
    names = [i.filename.lower() for i in infos]
    if any("vbaproject" in n for n in names):
        raise Rejected("Documents with macros are not accepted")
    try:
        info = z.getinfo("word/document.xml")
    except KeyError:
        raise Rejected("Not a Word document (word/document.xml missing)")
    if info.file_size > config.MAX_UNZIPPED:
        raise Rejected("Document body is too large")

    flags = []
    if any(n.startswith(("word/embeddings/", "word/activex/")) for n in names):
        flags.append("contains embedded objects")
    try:
        root = ElementTree.fromstring(z.read(info))
    except Exception:
        raise Rejected("Document XML is invalid or uses blocked XML features")

    blocks, hidden = [], [0]

    def para_text(p) -> str:
        parts = []
        for r in p.iter(W + "r"):
            text = "".join(t.text or "" for t in r.iter(W + "t"))
            rpr = r.find(W + "rPr")
            if rpr is not None and _run_hidden(rpr):
                hidden[0] += bool(text.strip())
                continue
            parts.append(text)
        return "".join(parts).strip()

    def paragraph(p):
        text = para_text(p)
        if not text:
            return
        style = p.find(f"{W}pPr/{W}pStyle")
        sv = (style.get(W + "val", "") if style is not None else "").lower()
        m = re.match(r"heading(\d)", sv)
        if m:
            blocks.append({"t": f"h{min(int(m[1]), 4)}", "x": text})
        elif sv == "title":
            blocks.append({"t": "h1", "x": text})
        elif sv.startswith("list") or p.find(f"{W}pPr/{W}numPr") is not None:
            blocks.append({"t": "li", "x": text})
        else:
            blocks.append({"t": "p", "x": text})

    def table(tbl):
        for tr in tbl.iter(W + "tr"):  # one block per row keeps each row's cells together
            cells = [" ".join(t for t in (para_text(p) for p in tc.iter(W + "p")) if t) for tc in tr.findall(W + "tc")]
            if any(cells):
                blocks.append({"t": "row", "x": " | ".join(cells), "cells": cells})

    def walk(parent):
        for el in parent:
            if el.tag == W + "p":
                paragraph(el)
            elif el.tag == W + "tbl":
                table(el)
            elif el.tag == W + "sdt":  # content controls wrap real paragraphs
                content = el.find(W + "sdtContent")
                if content is not None:
                    walk(content)

    body = root.find(W + "body")
    walk(body if body is not None else root)
    if hidden[0]:
        flags.append(f"hidden text in {hidden[0]} place(s)")
    return blocks, flags


def _decode_text(data: bytes) -> str:
    """Windows tools save text as UTF-8 (with or without BOM), UTF-16 (PowerShell '>') or Windows-1252 (Notepad ANSI)."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        enc = "utf-16"
    elif data.startswith(b"\xef\xbb\xbf"):
        enc = "utf-8-sig"
    else:
        enc = "utf-8"
    try:
        text = data.decode(enc)
    except UnicodeDecodeError:
        if enc != "utf-8":
            raise Rejected("Could not read this file as text")
        text = data.decode("cp1252", errors="replace")
    if "\x00" in text:
        raise Rejected("Binary content found in .md file")
    controls = sum(1 for ch in text if ord(ch) < 32 and ch not in "\t\n\r")
    if controls > max(3, len(text) // 50):
        raise Rejected("This does not look like a text file")
    return text.lstrip("﻿")


def _md(data: bytes):
    text = _decode_text(data)
    flags = []
    if "<!--" in text:
        flags.append("hidden HTML comments")
        text = re.sub(r"<!--.*?-->", "", text, flags=re.S)

    blocks, para, code = [], [], None

    def flush():
        if para:
            blocks.append({"t": "p", "x": " ".join(para)})
            para.clear()

    for line in text.splitlines():
        if line.strip().startswith("```"):
            if code is None:
                flush()
                code = []
            else:
                blocks.append({"t": "code", "x": "\n".join(code)})
                code = None
            continue
        if code is not None:
            code.append(line)
            continue
        if line.lstrip().startswith("|"):
            flush()
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if not all(re.fullmatch(r":?-{2,}:?", c) for c in cells):  # skip the |---|---| divider row
                blocks.append({"t": "row", "x": " | ".join(cells), "cells": cells})
            continue
        h = re.match(r"^(#{1,6})\s+(.+?)\s*#*\s*$", line)
        if h:
            flush()
            blocks.append({"t": f"h{min(len(h[1]), 4)}", "x": h[2]})
            continue
        li = re.match(r"^\s*(?:[-*+]|\d+\.)\s+(.*)$", line)
        if li:
            flush()
            blocks.append({"t": "li", "x": li[1]})
            continue
        if not line.strip():
            flush()
            continue
        para.append(line.strip())
    flush()
    if code:
        blocks.append({"t": "code", "x": "\n".join(code)})
    return blocks, flags
