"""Measure a document's layout (PDF, DOCX) so "same format" is a measured claim, not a guess: page size, page
count, fonts with their sizes, colours and how much text each sets, margins, and a text preview. With a second
file it lists the differences. Uses PyMuPDF when it's importable, otherwise poppler's pdfinfo/pdffonts/pdftotext;
DOCX is read with the standard library."""
import os
import re
import shutil
import subprocess
import zipfile
from collections import Counter

PAPER = {(612, 792): "Letter", (595, 842): "A4", (612, 1008): "Legal", (420, 595): "A5"}


def _paper(w, h):
    for (pw, ph), name in PAPER.items():
        if abs(w - pw) <= 2 and abs(h - ph) <= 2 or abs(w - ph) <= 2 and abs(h - pw) <= 2:
            return name
    return "custom"


def _font_name(name):
    return re.sub(r"^[A-Z]{6}\+", "", name or "?")          # drop the subset prefix (ABCDEF+Calibri)


def _run(cmd, timeout=20):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _pdf_fitz(path):
    try:
        import pymupdf as fitz
    except ImportError:
        try:
            import fitz
        except ImportError:
            return None
    doc = fitz.open(path)
    info = {"kind": "PDF", "pages": doc.page_count, "sizes": [], "fonts": Counter(), "lefts": Counter(),
            "text": "", "tool": "PyMuPDF", "fills": 0, "bold_share": 0.0}
    chars = bold = 0
    for page in doc:
        w, h = round(page.rect.width), round(page.rect.height)
        info["sizes"].append((w, h))
        for b in page.get_text("dict").get("blocks", []):
            for line in b.get("lines", []):
                info["lefts"][round(line["bbox"][0])] += 1
                for s in line.get("spans", []):
                    t = s.get("text", "").strip()
                    if not t:
                        continue
                    key = (_font_name(s.get("font")), round(s.get("size", 0), 1), "#%06x" % s.get("color", 0))
                    info["fonts"][key] += len(t)
                    chars += len(t)
                    if "bold" in key[0].lower() or s.get("flags", 0) & 16:
                        bold += len(t)
        info["fills"] += sum(1 for d in page.get_drawings() if d.get("fill"))
        if len(info["text"]) < 1500:
            info["text"] += page.get_text()
    info["bold_share"] = bold / chars if chars else 0.0
    doc.close()
    return info


def _pdf_poppler(path):
    if not shutil.which("pdfinfo"):
        return None
    meta = _run(["pdfinfo", path])
    pages = int((re.search(r"^Pages:\s+(\d+)", meta, re.M) or [0, 0])[1])
    m = re.search(r"^Page size:\s+([\d.]+) x ([\d.]+)", meta, re.M)
    size = (round(float(m[1])), round(float(m[2]))) if m else (0, 0)
    fonts = Counter()
    for line in _run(["pdffonts", path]).splitlines()[2:]:
        if line.strip():
            fonts[(_font_name(line.split()[0]), 0, "?")] += 1
    text = _run(["pdftotext", "-l", "2", "-layout", path, "-"]) if shutil.which("pdftotext") else ""
    return {"kind": "PDF", "pages": pages, "sizes": [size] * max(1, pages), "fonts": fonts, "lefts": Counter(),
            "text": text[:1500], "tool": "poppler (no sizes/colours - install PyMuPDF for those)", "fills": None,
            "bold_share": None}


def _docx(path):
    try:
        with zipfile.ZipFile(path) as z:
            xml = z.read("word/document.xml").decode("utf-8", "replace")
            styles = z.read("word/styles.xml").decode("utf-8", "replace") if "word/styles.xml" in z.namelist() else ""
    except (OSError, KeyError, zipfile.BadZipFile) as e:
        return {"error": "can't read DOCX: %s" % e}
    fonts = Counter()
    for f in re.findall(r'w:rFonts [^>]*w:ascii="([^"]+)"', xml + styles):
        fonts[(f, 0, "?")] += 1
    for sz in re.findall(r'<w:sz w:val="(\d+)"', xml):
        fonts[("(size)", int(sz) / 2, "?")] += 1
    m = re.search(r'<w:pgSz w:w="(\d+)" w:h="(\d+)"', xml)
    size = (round(int(m[1]) / 20), round(int(m[2]) / 20)) if m else (0, 0)
    text = re.sub(r"<w:p[ >].*?</w:p>", lambda p: re.sub(r"<[^>]+>", "", p.group(0)) + "\n", xml, flags=re.S)
    text = re.sub(r"<[^>]+>", "", text)
    pages = xml.count('w:type="page"') + xml.count("<w:lastRenderedPageBreak/>") + 1
    return {"kind": "DOCX", "pages": pages, "sizes": [size], "fonts": fonts, "lefts": Counter(),
            "text": text[:1500], "tool": "DOCX XML (page count is approximate)", "fills": None, "bold_share": None}


def info(path):
    path = os.path.abspath(os.path.expanduser(path))
    if not os.path.isfile(path):
        return {"error": "no such file: %s" % path}
    ext = os.path.splitext(path)[1].lower()
    try:
        if ext == ".pdf":
            r = _pdf_fitz(path) or _pdf_poppler(path)
            if not r:
                return {"error": "no PDF reader here (needs PyMuPDF or poppler-utils: pdfinfo/pdffonts)."}
        elif ext == ".docx":
            r = _docx(path)
        else:
            return {"error": "document_info reads .pdf and .docx files."}
    except Exception as e:                                   # a damaged file must not crash the agent
        return {"error": "couldn't read %s: %s" % (path, e)}
    r["path"] = path
    return r


def _describe(r):
    if "error" in r:
        return "Error: " + r["error"]
    sizes = Counter(r["sizes"])
    out = ["%s  (%s, read with %s)" % (r["path"], r["kind"], r["tool"]),
           "pages: %d" % r["pages"],
           "page size: " + ", ".join("%dx%d pt (%s) x%d" % (w, h, _paper(w, h), n) for (w, h), n in sizes.items())]
    total = sum(r["fonts"].values()) or 1
    out.append("fonts (name, size pt, colour, share of the text):")
    for (name, size, col), n in r["fonts"].most_common(14):
        out.append("  %-28s %5s  %-8s %3d%%" % (name[:28], size or "-", col, round(100 * n / total)))
    if r.get("bold_share") is not None:
        out.append("bold text: %d%% of all characters" % round(100 * r["bold_share"]))
    if r["lefts"]:
        out.append("line starts (x pt, lines): " + ", ".join("%d:%d" % kv for kv in sorted(r["lefts"].most_common(6))))
    if r.get("fills") is not None:
        out.append("filled shapes (boxes, highlights, rules): %d" % r["fills"])
    out.append("text preview:\n" + "\n".join("  " + ln for ln in r["text"].strip().splitlines()[:30]))
    return "\n".join(out)


def _differences(a, b):
    if "error" in a or "error" in b:
        return []
    d = []
    if a["pages"] != b["pages"]:
        d.append("page count: %d vs %d" % (a["pages"], b["pages"]))
    pa, pb = Counter(a["sizes"]).most_common(1)[0][0], Counter(b["sizes"]).most_common(1)[0][0]
    if abs(pa[0] - pb[0]) > 2 or abs(pa[1] - pb[1]) > 2:
        d.append("page size: %dx%d (%s) vs %dx%d (%s)" % (pa + (_paper(*pa),) + pb + (_paper(*pb),)))
    fa = {k[0] for k in a["fonts"]}
    fb = {k[0] for k in b["fonts"]}
    if fa != fb:
        d.append("fonts only in the first: %s; only in the second: %s" % (
            ", ".join(sorted(fa - fb)) or "-", ", ".join(sorted(fb - fa)) or "-"))
    sa = {k[1] for k in a["fonts"] if k[1]}
    sb = {k[1] for k in b["fonts"] if k[1]}
    if sa and sb and sa != sb:
        d.append("font sizes: %s vs %s" % (sorted(sa), sorted(sb)))
    ca = {k[2] for k in a["fonts"] if k[2] != "?"}
    cb = {k[2] for k in b["fonts"] if k[2] != "?"}
    if ca and cb and ca != cb:
        d.append("text colours: %s vs %s" % (sorted(ca), sorted(cb)))
    if a.get("bold_share") is not None and b.get("bold_share") is not None \
            and abs(a["bold_share"] - b["bold_share"]) > 0.15:
        d.append("bold text: %d%% vs %d%%" % (round(100 * a["bold_share"]), round(100 * b["bold_share"])))
    la = {x for x, _ in a["lefts"].most_common(4)}
    lb = {x for x, _ in b["lefts"].most_common(4)}
    if la and lb and not any(abs(x - y) <= 3 for x in la for y in lb):
        d.append("left margins/indents: %s vs %s" % (sorted(la), sorted(lb)))
    if a.get("fills") is not None and b.get("fills") is not None and (a["fills"] > 0) != (b["fills"] > 0):
        d.append("filled shapes (heading highlights, boxes): %d vs %d" % (a["fills"], b["fills"]))
    return d


def describe(path, compare=""):
    """Text report for the agent. With `compare`, both reports plus a list of differences."""
    a = info(path)
    if not compare:
        return _describe(a)
    b = info(compare)
    diff = _differences(a, b)
    head = ("DIFFERENCES (%s vs %s):\n" % (os.path.basename(path), os.path.basename(compare)) +
            ("\n".join("- " + x for x in diff) if diff else "- none found in page size, count, fonts, sizes, colours, "
             "bold, margins (still look at the rendered page if you can)"))
    return head + "\n\n" + _describe(a) + "\n\n" + _describe(b)


def render(path, out_dir, pages=2, dpi=70):
    """PNG previews of the first pages (to look at with view_image). Returns the image paths."""
    path = os.path.abspath(os.path.expanduser(path))
    os.makedirs(out_dir, exist_ok=True)
    stem = os.path.join(out_dir, os.path.splitext(os.path.basename(path))[0][:40].replace(" ", "_"))
    try:
        import pymupdf as fitz
    except ImportError:
        try:
            import fitz
        except ImportError:
            fitz = None
    if fitz:
        doc = fitz.open(path)
        out = []
        for i, page in enumerate(doc):
            if i >= pages:
                break
            p = "%s-%d.png" % (stem, i + 1)
            page.get_pixmap(dpi=dpi).save(p)
            out.append(p)
        doc.close()
        return out
    if shutil.which("pdftoppm"):
        _run(["pdftoppm", "-r", str(dpi), "-l", str(pages), "-png", path, stem], timeout=60)
        d = os.path.dirname(stem)
        return sorted(os.path.join(d, f) for f in os.listdir(d)
                      if f.startswith(os.path.basename(stem) + "-") and f.endswith(".png"))
    return []
