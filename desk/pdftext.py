"""Minimal local text extraction for simple, text-based PDF specification sheets (Session 09).

Supports uncompressed or Flate-compressed content streams that draw text with Tj / TJ / ' / "
using standard single-byte fonts, which is what spreadsheet and report tools typically write for
tables. Each text line keeps its page number. Encrypted files, scanned images, CID/Unicode
font encodings and anything unreadable are rejected with a plain explanation instead of guessed.
No code in the document is executed; text is data only.
"""
import re
import zlib

MAX_PAGES = 50


class Unreadable(ValueError):
    pass


MAX_STREAM = 4 * 1024 * 1024        # inflated bytes per content stream
MAX_TOTAL = 16 * 1024 * 1024        # inflated bytes per document (decompression-bomb limit)
MAX_OBJECTS = 20000
OBJECT = re.compile(rb"(\d{1,7})\s+(\d{1,5})\s+obj\b")
REF = re.compile(rb"(\d{1,7})\s+\d{1,5}\s+R\b")


class _Budget:
    def __init__(self):
        self.left = MAX_TOTAL

    def inflate(self, body):
        engine = zlib.decompressobj()
        try:
            out = engine.decompress(body, min(MAX_STREAM, self.left) + 1)
        except zlib.error:
            return None
        if len(out) > min(MAX_STREAM, self.left) or engine.unconsumed_tail:
            raise Unreadable("The PDF expands to an unsupported size. Ask the supplier for a CSV or Excel file.")
        self.left -= len(out)
        return out


def _objects(data):
    """{object number: (dictionary bytes, stream bytes or None)} found by a linear scan."""
    from bisect import bisect_left
    found = {}
    positions = [(int(m.group(1)), m.end()) for m in OBJECT.finditer(data)]
    if len(positions) > MAX_OBJECTS:
        raise Unreadable("The PDF has too many internal objects to read safely. Ask for a CSV or Excel file.")
    ends = [m.start() for m in re.finditer(rb"endobj", data)]
    for index, (number, begin) in enumerate(positions):
        limit = positions[index + 1][1] if index + 1 < len(positions) else len(data)
        at = bisect_left(ends, begin)
        stop = ends[at] if at < len(ends) and ends[at] <= limit else limit
        body = data[begin:stop]
        marker = re.search(rb">>\s*stream\r?\n", body)
        if marker:
            tail = body.rfind(b"endstream")
            stream = body[marker.end():tail if tail > marker.end() else len(body)].rstrip(b"\r\n")
            found[number] = (body[:marker.start() + 2], stream)
        else:
            found[number] = (body, None)
    return found


def _text_stream(header, body, budget):
    if b"/Image" in header or (b"/XObject" in header and b"/Subtype" in header):
        return None
    if b"/FlateDecode" in header:
        return budget.inflate(body)
    if b"/Filter" in header:
        return None                                    # other filters (images, DCT, LZW) are not text we read
    return body


def _page_order(objects):
    """Page object numbers in page-tree order, or [] when the structure can't be followed."""
    pages = {n for n, (d, _s) in objects.items() if re.search(rb"/Type\s*/Page(?![s\w])", d)}
    trees = {n: d for n, (d, _s) in objects.items() if re.search(rb"/Type\s*/Pages\b", d)}
    kids_of = {}
    for n, d in trees.items():
        kids = re.search(rb"/Kids\s*\[([^\]]*)\]", d)
        kids_of[n] = [int(r) for r in REF.findall(kids.group(1))] if kids else []
    referenced = {k for ks in kids_of.values() for k in ks}
    roots = [n for n in trees if n not in referenced]
    order, seen = [], set()

    def walk(n, depth=0):
        if n in seen or depth > 20 or len(order) > MAX_PAGES:
            return
        seen.add(n)
        if n in pages:
            order.append(n)
        for kid in kids_of.get(n, []):
            walk(kid, depth + 1)

    for root in roots[:1]:
        walk(root)
    return order if order and len(order) == len(pages) else []


def _streams(data, budget=None):
    """[(page number, decoded content stream)] in page order (file order as a fallback)."""
    budget = budget or _Budget()
    objects = _objects(data)
    order = _page_order(objects)
    out = []
    if order:
        for page_no, number in enumerate(order, 1):
            contents = re.search(rb"/Contents\s*(\[[^\]]*\]|\d+\s+\d+\s+R)", objects[number][0])
            refs = [int(r) for r in REF.findall(contents.group(1))] if contents else []
            for ref in refs:
                header, body = objects.get(ref, (b"", None))
                if body is not None:
                    text = _text_stream(header, body, budget)
                    if text:
                        out.append((page_no, text))
        return out
    page_no = 0
    for header, body in objects.values():
        if body is None:
            continue
        text = _text_stream(header, body, budget)
        if text:
            page_no += 1
            out.append((page_no, text))
    return out


def _unescape(raw):
    out, i = bytearray(), 0
    while i < len(raw):
        c = raw[i]
        if c == 0x5C and i + 1 < len(raw):            # backslash
            n = raw[i + 1]
            mapping = {ord("n"): 10, ord("r"): 13, ord("t"): 9, ord("("): 40, ord(")"): 41, 0x5C: 0x5C}
            if n in mapping:
                out.append(mapping[n]); i += 2; continue
            octal = re.match(rb"[0-7]{1,3}", raw[i + 1:i + 4])
            if octal:
                out.append(int(octal.group(0), 8) & 0xFF); i += 1 + len(octal.group(0)); continue
            i += 1; continue
        out.append(c); i += 1
    return out.decode("latin-1")


STRING = rb"\((?:\\.|[^\\)])*+\)"


def _lines(stream):
    lines, current = [], []
    # Alternatives are disjoint ("(" starts only a string) so matching stays linear (review H6).
    pattern = rb"(\[(?:" + STRING + rb"|[^\]\(\\])*\])\s*TJ|(" + STRING + rb")\s*(Tj|'|\")|(T\*|Td|TD|Tm|ET)\b"
    for token in re.finditer(pattern, stream, re.S):
        if token.group(4) or token.group(3) in (b"'", b'"'):
            if current:
                lines.append("".join(current))
                current = []
            if token.group(4):
                continue
        if token.group(1):
            parts = re.findall(STRING, token.group(1))
            current.append("".join(_unescape(p[1:-1]) for p in parts))
        else:
            current.append(_unescape(token.group(2)[1:-1]))
    if current:
        lines.append("".join(current))
    return [line.strip() for line in lines if line.strip()]


def extract(data):
    """[(page, line)] for a text PDF, or raise Unreadable."""
    if not data.startswith(b"%PDF-"):
        raise Unreadable("This is not a PDF file.")
    if b"/Encrypt" in data:
        raise Unreadable("The PDF is encrypted. Export an unprotected copy.")
    pages = [p for p in re.split(rb"/Type\s*/Page[^s]", data)[1:]] or [data]
    if len(pages) > MAX_PAGES:
        raise Unreadable(f"The PDF has more than {MAX_PAGES} pages.")
    found = []
    for page_no, stream in _streams(data):
        found += [(page_no, line) for line in _lines(stream)]
    if not found or sum(len(l) for _, l in found) < 10:
        raise Unreadable("No readable text was found. Scanned or image-only PDFs are not supported; ask the supplier "
                         "for a text PDF, CSV or Excel file.")
    if sum(1 for _, l in found if re.search(r"[\x00-\x08\x0e-\x1f]", l)) > len(found) / 4:
        raise Unreadable("The PDF uses a font encoding DataDesk cannot read reliably. Ask for a CSV or Excel file.")
    return found


def table(found):
    """Rows of cells from lines separated by '|' or two or more spaces; the first such line is the header."""
    rows = []
    for page, line in found:
        cells = [c.strip() for c in (line.split("|") if "|" in line else re.split(r"\s{2,}|\t", line))]
        if len(cells) >= 2:
            rows.append((page, cells))
    return rows


def write_simple_pdf(lines_by_page):
    """Write a minimal uncompressed text PDF (used to create the fictional test documents)."""
    objects, kids = [], []
    font_ref = 3 + 2 * len(lines_by_page)
    for index, lines in enumerate(lines_by_page):
        page_ref, content_ref = 3 + 2 * index, 4 + 2 * index
        kids.append(f"{page_ref} 0 R")
        text = "BT /F1 9 Tf 40 800 Td 12 TL " + " ".join(
            "(" + line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") + ") ' " for line in lines) + "ET"
        objects.append((page_ref, f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents {content_ref} 0 R "
                                  f"/Resources << /Font << /F1 {font_ref} 0 R >> >> >>"))
        objects.append((content_ref, f"<< /Length {len(text)} >>\nstream\n{text}\nendstream"))
    objects = [(1, "<< /Type /Catalog /Pages 2 0 R >>"),
               (2, f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>")] + objects + [
        (font_ref, "<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>")]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for ref, body in objects:
        offsets.append(len(out))
        out += f"{ref} 0 obj\n{body}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)
