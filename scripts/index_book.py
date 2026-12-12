"""Build an ordered local index and provisional lesson ranges."""
import argparse
import hashlib
import json
import os
import posixpath
import re
import shutil
import struct
import subprocess
import tempfile
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree as ET

WORDS = re.compile(r"[A-Za-z]+(?:[’'-][A-Za-z]+)*")
LIMIT = 96 * 1024 * 1024


class UnsupportedMobi(ValueError):
    pass


class TextBlocks(HTMLParser):
    block_tags = set("p h1 h2 h3 h4 h5 h6 li td th div section body article blockquote pre figcaption mbp:pagebreak".split())
    hidden_tags = {"head", "script", "style", "svg", "noscript", "nav"}
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden = []
        self.parts = []
        self.blocks = []
        self.kind = "p"

    def flush(self):
        s = re.sub(r"\s+", " ", "".join(self.parts)).strip()
        if s:
            self.blocks.append((self.kind, s))
        self.parts.clear()

    def handle_starttag(self, tag, attrs):
        if self.hidden:
            if tag in self.hidden_tags:
                self.hidden.append(tag)
            return
        if tag in self.hidden_tags:
            self.flush()
            self.hidden.append(tag)
        elif tag == "img":
            self.flush()
            alt = dict(attrs).get("alt", "")
            self.blocks.append(("figure", "图像，需对照原书" + (": " + alt if alt else "")))
        elif tag in self.block_tags:
            self.flush()
            self.kind = tag
        elif tag == "br":
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
        elif tag in self.block_tags:
            self.flush()
            self.kind = "p"

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def html_blocks(data):
    parser = TextBlocks()
    parser.feed(data)
    parser.close()
    parser.flush()
    return parser.blocks


def epub(path):
    with zipfile.ZipFile(path) as z:
        def read(member):
            item = z.getinfo(member)
            if item.file_size > LIMIT:
                raise ValueError(f"EPUB section too large: {member}")
            return z.read(item)

        if "META-INF/encryption.xml" in z.namelist():
            enc = ET.fromstring(read("META-INF/encryption.xml"))
            algs = [n.get("Algorithm") for n in enc.findall(".//{*}EncryptionMethod")]
            fonts = {"http://www.idpf.org/2008/embedding", "http://ns.adobe.com/pdf/enc#RC"}
            if not algs or any(x not in fonts for x in algs):
                raise ValueError("EPUB encryption detected; provide a DRM-free copy.")
        container = ET.fromstring(read("META-INF/container.xml"))
        rootfile = container.find(".//{*}rootfile")
        if rootfile is None:
            raise ValueError("EPUB does not have a package document.")
        opf = rootfile.get("full-path")
        pack = ET.fromstring(read(opf))
        manifest = {n.get("id"): n for n in pack.findall("./{*}manifest/{*}item")}
        spine = pack.findall("./{*}spine/{*}itemref")
        if not spine:
            raise ValueError("EPUB spine is empty.")
        for i, ref in enumerate(spine, 1):
            entry = manifest.get(ref.get("idref"))
            loc = f"EPUB spine {i}"
            if entry is None:
                yield loc, loc, "review", "正文清单缺项，需核对原书。"
                continue
            target = urlsplit(entry.get("href", ""))
            loc += " · " + unquote(target.path)
            if target.scheme or target.netloc:
                yield loc, loc, "review", "外部资源未下载，需核对原书。"
                continue
            key = posixpath.normpath(posixpath.join(posixpath.dirname(opf), unquote(target.path)))
            if "nav" in entry.get("properties", "").split():
                yield loc, loc, "reference", "EPUB 导航目录，供查阅。"
                continue
            if entry.get("media-type") not in {"application/xhtml+xml", "text/html"} or key not in z.namelist():
                yield loc, loc, "review", "无法提取此正文项目，需核对原书。"
                continue
            raw = read(key)
            match = re.search(br'encoding\s*=\s*["\x27]([A-Za-z0-9_.-]+)', raw[:200])
            encoding = match[1].decode("ascii") if match else "utf-8-sig"
            if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
                encoding = "utf-16"
            s = raw.decode(encoding, errors="replace")
            if "\ufffd" in s:
                yield loc, loc, "review", "检测到乱码，需对照原书校对。"
            blocks = html_blocks(s)
            heading = next((x for tag, x in blocks if tag in {"h1", "h2"}), "")
            section = loc + (f" · {heading[:100]}" if heading else "")
            if ref.get("linear") == "no":
                section += " · 补充项"
            if not blocks:
                yield section, loc, "review", "未抽到可读内容，需核对原书。"
            for n, (tag, value) in enumerate(blocks, 1):
                yield section, f"{loc} · 段 {n}", tag, value


def pdf(path):
    try:
        import pymupdf as fitz
    except ImportError:
        try:
            import fitz
        except ImportError:
            fitz = None
    if fitz is not None and hasattr(fitz, "open"):
        with fitz.open(path) as doc:
            if doc.needs_pass:
                raise ValueError("PDF is password-protected; provide an unlocked copy.")
            starts = {page: title for _, title, page, *_ in doc.get_toc() if page > 0}
            section = "PDF 正文（无可用书签时对照目录）"
            for i, page in enumerate(doc, 1):
                if i in starts:
                    section = f"PDF p.{i} · {starts[i]}"
                blocks = page.get_text("blocks")
                texts = [x[4].strip() for x in blocks if x[6] == 0 and x[4].strip()]
                if page.get_image_info() or page.get_drawings():
                    yield section, f"PDF p.{i}", "figure", "Visual content on page; check its relevance against the original."
                if not texts:
                    yield section, f"PDF p.{i}", "review", "无可提取文字，核对是否空白、图页或需 OCR。"
                for n, s in enumerate(texts, 1):
                    if "\ufffd" in s:
                        yield section, f"PDF p.{i} · 块 {n}", "review", "文字疑有乱码，需核对原书。"
                    yield section, f"PDF p.{i} · 块 {n}", "p", s
        return
    try:
        from pypdf import PdfReader
    except ImportError:
        raise ValueError("PDF import needs PyMuPDF or pypdf in this Python environment.") from None
    doc = PdfReader(path)
    if doc.is_encrypted:
        raise ValueError("PDF is password-protected; provide an unlocked copy.")
    for i, page in enumerate(doc.pages, 1):
        s = (page.extract_text() or "").strip()
        yield "PDF 正文（需对照目录）", f"PDF p.{i}", "p" if s else "review", s or "无可提取文字，需对照原书。"


def palmdoc(raw):
    out = bytearray()
    i = 0
    while i < len(raw):
        c = raw[i]
        i += 1
        if 1 <= c <= 8:
            if i + c > len(raw):
                raise UnsupportedMobi("Truncated PalmDOC literal")
            out.extend(raw[i:i+c])
            i += c
        elif c <= 0x7f:
            out.append(c)
        elif c >= 0xc0:
            out.extend((32, c ^ 0x80))
        else:
            if i >= len(raw):
                raise UnsupportedMobi("Truncated PalmDOC reference")
            v = (c << 8) | raw[i]
            i += 1
            distance, count = (v >> 3) & 0x7ff, (v & 7) + 3
            if not 0 < distance <= len(out):
                raise UnsupportedMobi("Invalid PalmDOC reference")
            for _ in range(count):
                out.append(out[-distance])
        if len(out) > LIMIT:
            raise ValueError("MOBI expansion exceeds safety limit.")
    return out


def mobi(path):
    if path.stat().st_size > LIMIT:
        raise UnsupportedMobi("Large MOBI; use Calibre.")
    data = path.read_bytes()
    if len(data) < 86 or data[60:68] != b"BOOKMOBI":
        raise UnsupportedMobi("Not a classic MOBI container.")
    count = struct.unpack_from(">H", data, 76)[0]
    if count < 2 or 78 + 8 * count > len(data):
        raise UnsupportedMobi("Invalid record table.")
    offsets = [struct.unpack_from(">I", data, 78 + 8*i)[0] for i in range(count)] + [len(data)]
    if offsets[0] < 78 + 8*count or any(a >= b for a, b in zip(offsets, offsets[1:])):
        raise UnsupportedMobi("Invalid record offsets.")
    head = data[offsets[0]:offsets[1]]
    if len(head) < 40 or head[16:20] != b"MOBI":
        raise UnsupportedMobi("MOBI header unavailable.")
    comp, length, ntext, _, encryption = struct.unpack_from(">H2xIHHH", head)
    if encryption:
        raise ValueError("MOBI encryption detected; provide a DRM-free copy.")
    enc, version = struct.unpack_from(">I4xI", head, 28)
    if version >= 8 or comp not in (1, 2) or not 0 < ntext < count or length > LIMIT:
        raise UnsupportedMobi("Requires conversion for this MOBI variant.")
    out = bytearray()
    for i in range(1, ntext+1):
        raw = data[offsets[i]:offsets[i+1]]
        out.extend(raw if comp == 1 else palmdoc(raw))
        if len(out) >= length:
            break
    if len(out) < length:
        raise UnsupportedMobi("MOBI text record length mismatch.")
    s = out[:length].decode("utf-8" if enc == 65001 else "cp1252", errors="replace")
    if "\ufffd" in s:
        raise UnsupportedMobi("MOBI text encoding needs conversion.")
    section = "MOBI 正文"
    for i, (tag, value) in enumerate(html_blocks(s), 1):
        if tag in {"h1", "h2"}:
            section = f"MOBI 段 {i} · {value[:100]}"
        yield section, f"MOBI 段 {i}", tag, value


def load_blocks(path):
    kind = path.suffix.lower()
    if kind == ".epub":
        return list(epub(path)), "epub-spine"
    if kind == ".pdf":
        return list(pdf(path)), "pdf-page"
    if kind == ".mobi":
        try:
            return list(mobi(path)), "mobi-classic"
        except UnsupportedMobi as e:
            paths = [Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Calibre2/ebook-convert.exe"]
            conv = shutil.which("ebook-convert") or next((str(p) for p in paths if p.is_file()), None)
            if not conv:
                raise ValueError(f"{e} Requires a compatible conversion tool or DRM-free EPUB.") from None
            with tempfile.TemporaryDirectory() as temp:
                dest = Path(temp) / "converted.epub"
                result = subprocess.run([conv, str(path), str(dest)], capture_output=True, timeout=180)
                if result.returncode or not dest.is_file():
                    raise ValueError("Calibre could not convert this MOBI. Verify format and DRM status.")
                return list(epub(dest)), "mobi-calibre-epub"
    raise ValueError("Provide a PDF, EPUB, or MOBI file.")


def segment(raw, target):
    for section, locator, kind, value in raw:
        value = re.sub(r"\s+", " ", value).strip()
        matches = list(WORDS.finditer(value))
        if len(matches) <= target or kind in {"figure", "review", "reference"}:
            yield section, locator, kind, value
            continue
        # Split oversized blocks near sentence ends; preserve every character.
        start = 0
        part = 1
        left = 0
        while len(matches) - left > target:
            near = matches[left+target-1].end()
            lo = matches[left+max(0, int(target*0.65)-1)].end()
            hi = matches[min(len(matches)-1, left+target+int(target*0.15))].end()
            ends = [lo+m.end() for m in re.finditer(r'''[.!?]["')\]]*(?=\s)''', value[lo:hi])]
            end = min(ends, key=lambda x:abs(x-near)) if ends else matches[left+target].start()
            if end <= start:
                break
            yield section, f"{locator} · 分段 {part}", kind, value[start:end].strip()
            while left < len(matches) and matches[left].start() < end:
                left += 1
            part += 1
            start = end
        if value[start:].strip():
            yield section, f"{locator} · 分段 {part}", kind, value[start:].strip()


def plan(blocks, target):
    groups = []
    current = []
    count = 0
    for b in blocks:
        n = b["words"]
        if current and (current[-1]["section"] != b["section"] or (count >= target*0.65 and n and count+n > target*1.15)):
            groups.append((current, count))
            current, count = [], 0
        current.append(b)
        count += n
    if current:
        groups.append((current, count))
    return [
        {"first": g[0]["id"], "last": g[-1]["id"], "section":g[0]["section"], "words":n,
         "kind": "reading" if n else "check-or-reference"}
        for g, n in groups
    ]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("book", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--words", type=int, default=350)
    a = p.parse_args()
    try:
        if not 50 <= a.words <= 2000:
            raise ValueError("--words must be between 50 and 2000.")
        if a.out.exists() and any(a.out.iterdir()):
            raise ValueError("Output directory is not empty; choose a new folder.")
        raw, engine = load_blocks(a.book.resolve())
        blocks = []
        for i, (sec, loc, kind, s) in enumerate(segment(raw, a.words), 1):
            visible = kind not in {"review", "reference", "figure"}
            blocks.append({"id":f"B{i:06d}", "section":sec, "locator":loc, "kind":kind,
                           "words":len(WORDS.findall(s)) if visible else 0, "text":s})
        if not blocks:
            raise ValueError("No readable sections found. Check the book format or extract via OCR.")
        h = hashlib.sha256()
        with a.book.open("rb") as f:
            for piece in iter(lambda:f.read(1024*1024), b""):
                h.update(piece)
        flags = [b["id"] for b in blocks if b["kind"] in {"review", "figure"}]
        index = {"file":a.book.name,"sha256":h.hexdigest(),"extractor":engine,
                 "status":"check_required" if flags or engine.startswith("pdf") else "provisional",
                 "review_blocks":flags,"blocks":blocks}
        lessons = plan(blocks, a.words)
        a.out.mkdir(parents=True, exist_ok=True)
        for name, obj in [("book-index.json",index),("draft-lessons.json",lessons)]:
            with (a.out / name).open("x", encoding="utf-8") as f:
                json.dump(obj,f,ensure_ascii=False,indent=2)
        print(f"{engine}: {len(blocks)} blocks; {sum(x['words'] for x in blocks)} words; "
              f"{len(lessons)} ranges; {len(flags)} review items")
    except (ValueError, OSError, LookupError, zipfile.BadZipFile, ET.ParseError, subprocess.TimeoutExpired) as exc:
        p.exit(2, f"Import failed: {exc}\n")


if __name__ == "__main__":
    main()
