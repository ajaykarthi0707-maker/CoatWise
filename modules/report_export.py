"""Phase 7 - report exports: Excel (.xlsx) and PDF, written with the Python
standard library only (no extra packages).

Both contain the report title, the company or scope, the selected date range,
the generation date, every section's summary figures and every table with its
totals. Charts are not drawn in the exports; their figures are in the tables.
"""
import re
import zipfile
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
from xml.sax.saxutils import escape

from modules.catalog_common import fmt_money, fmt_quantity
from modules.role_management import role_label

# --- Cell values ----------------------------------------------------------------------------
def _thousands(text):
    whole, _, frac = text.partition(".")
    sign = "-" if whole.startswith("-") else ""
    whole = whole.lstrip("-")
    return f"{sign}{int(whole):,}" + (f".{frac}" if frac else "")


def cell_text(value, kind="text"):
    """How a report value is shown on the page and in the PDF."""
    if value is None or value == "":
        return "-"
    if kind == "int" and isinstance(value, (int, float, Decimal)):
        return f"{int(value):,}"
    if kind == "qty" and isinstance(value, (int, float, Decimal)):
        return _thousands(fmt_quantity(Decimal(str(value))))
    if kind == "money" and isinstance(value, (int, float, Decimal)):
        return fmt_money(Decimal(str(value)))
    if isinstance(value, datetime):
        return value.strftime("%d %b %Y, %H:%M") if kind != "date" else value.strftime("%d %b %Y")
    if isinstance(value, date):
        return value.strftime("%d %b %Y")
    return str(value)


def sort_value(value):
    """A value the page's table sorter can compare (numbers or ISO dates)."""
    if value is None:
        return ""
    if isinstance(value, (int, float, Decimal)):
        return str(float(value))
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value).lower()


def json_value(value):
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


def header_lines(report, user):
    period = report["period"]
    return [
        ("Report", report["title"]),
        ("Company" if user.role != "ADMIN" else "Scope", report["subtitle"]),
        ("Prepared for", f"{user.full_name} ({user.email})"),
        ("Date range", period.text),
        ("Generated", report["generated_at"].strftime("%d %b %Y, %H:%M")),
    ]


def filename(report, user, extension):
    period = report["period"]
    span = (f"all-time-to-{period.end:%Y%m%d}" if period.key == "all"
            else f"{period.start:%Y%m%d}-{period.end:%Y%m%d}")
    return f"coatwise-{role_label(user.role).lower()}-report-{span}.{extension}"


# --- Excel ----------------------------------------------------------------------------------
_ILLEGAL_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
NUMERIC = ("int", "qty", "money")


def _col(index):
    name = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        name = chr(65 + rem) + name
    return name


def _sheet_name(title, used):
    name = re.sub(r"[\[\]:*?/\\]", " ", title)[:31].strip() or "Sheet"
    base, n = name, 2
    while name.lower() in used:
        suffix = f" ({n})"
        name = base[:31 - len(suffix)] + suffix
        n += 1
    used.add(name.lower())
    return name


class _Sheet:
    def __init__(self, name):
        self.name, self.rows, self.widths = name, [], {}

    def add(self, cells, style=0):
        """cells: [(value, kind)]; style 1 = bold, 2 = title, 3 = header."""
        self.rows.append((cells, style))
        for i, (value, kind) in enumerate(cells):
            text = cell_text(value, kind) if kind not in NUMERIC else str(value)
            self.widths[i] = min(max(self.widths.get(i, 8), len(text) + 2), 60)

    def xml(self):
        out = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
               '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">']
        if self.widths:
            out.append("<cols>" + "".join(
                f'<col min="{i + 1}" max="{i + 1}" width="{w}" customWidth="1"/>'
                for i, w in sorted(self.widths.items())) + "</cols>")
        out.append("<sheetData>")
        for r, (cells, style) in enumerate(self.rows, start=1):
            out.append(f'<row r="{r}">')
            for c, (value, kind) in enumerate(cells):
                ref = f"{_col(c)}{r}"
                if value is None or value == "":
                    continue
                if kind in NUMERIC and isinstance(value, (int, float, Decimal)):
                    num_style = {"int": 4, "qty": 5, "money": 6}[kind]
                    if style:
                        num_style = {"int": 7, "qty": 8, "money": 9}[kind]
                    out.append(f'<c r="{ref}" s="{num_style}"><v>{Decimal(str(value))}</v></c>')
                else:
                    text = escape(_ILLEGAL_XML.sub("", cell_text(value, kind)))
                    out.append(f'<c r="{ref}" t="inlineStr" s="{style}"><is><t xml:space="preserve">'
                               f"{text}</t></is></c>")
            out.append("</row>")
        out.append("</sheetData></worksheet>")
        return "".join(out)


STYLES = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
    '<numFmts count="1"><numFmt numFmtId="165" formatCode="&quot;&#8377;&quot;#,##0.00"/></numFmts>'
    '<fonts count="3"><font><sz val="11"/><name val="Calibri"/></font>'
    '<font><b/><sz val="11"/><name val="Calibri"/></font>'
    '<font><b/><sz val="14"/><name val="Calibri"/></font></fonts>'
    '<fills count="3"><fill><patternFill patternType="none"/></fill>'
    '<fill><patternFill patternType="gray125"/></fill>'
    '<fill><patternFill patternType="solid"><fgColor rgb="FFE6EDF5"/></patternFill></fill></fills>'
    '<borders count="1"><border/></borders>'
    '<cellStyleXfs count="1"><xf/></cellStyleXfs>'
    '<cellXfs count="10">'
    '<xf/>'                                                      # 0 normal
    '<xf fontId="1" applyFont="1"/>'                             # 1 bold
    '<xf fontId="2" applyFont="1"/>'                             # 2 title
    '<xf fontId="1" fillId="2" applyFont="1" applyFill="1"/>'    # 3 header
    '<xf numFmtId="3" applyNumberFormat="1"/>'                   # 4 int
    '<xf numFmtId="0" applyNumberFormat="1"/>'                   # 5 qty (General)
    '<xf numFmtId="165" applyNumberFormat="1"/>'                 # 6 money
    '<xf numFmtId="3" fontId="1" applyNumberFormat="1" applyFont="1"/>'    # 7 bold int
    '<xf numFmtId="0" fontId="1" applyNumberFormat="1" applyFont="1"/>'    # 8 bold qty
    '<xf numFmtId="165" fontId="1" applyNumberFormat="1" applyFont="1"/>'  # 9 bold money
    '</cellXfs></styleSheet>'
)


def to_xlsx(report, user):
    used = set()
    summary = _Sheet(_sheet_name("Summary", used))
    summary.add([(report["title"], "text")], 2)
    for label, value in header_lines(report, user)[1:]:
        summary.add([(label, "text"), (value, "text")], 0)
    sheets = [summary]
    for sec in report["sections"]:
        summary.add([])
        summary.add([(sec["title"], "text")], 1)
        for k in sec["kpis"]:
            summary.add([(k["label"], "text"), (k["value"], "text"), (k["note"] or "", "text")])
        for note in sec["notes"]:
            summary.add([("Note", "text"), (note, "text")])
        for t in sec["tables"]:
            sheet = _Sheet(_sheet_name(t["title"], used))
            sheet.add([(t["title"], "text")], 2)
            sheet.add([(f"{sec['title']} - {report['period'].text}", "text")])
            sheet.add([])
            cols = t["columns"]
            sheet.add([(c["label"], "text") for c in cols], 3)
            for row in t["rows"]:
                sheet.add([(row.get(c["key"]), c["kind"]) for c in cols])
            if not t["rows"]:
                sheet.add([(t["empty"], "text")])
            if t["totals"] and t["rows"]:
                sheet.add([(t["totals"].get(c["key"]), c["kind"] if c["key"] in t["totals"]
                            and not isinstance(t["totals"].get(c["key"]), str) else "text")
                           for c in cols], 1)
            if t["truncated"]:
                sheet.add([(f"Only the first {len(t['rows']):,} rows are included.", "text")])
            if t["note"]:
                sheet.add([(t["note"], "text")])
            sheets.append(sheet)

    out = BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Default Extension="xml" ContentType="application/xml"/>'
                   '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                   '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
                   '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
                   + "".join(f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
                             for i in range(1, len(sheets) + 1)) + "</Types>")
        z.writestr("_rels/.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
                   '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
                   "</Relationships>")
        z.writestr("docProps/core.xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
                   'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
                   'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
                   f"<dc:title>{escape(report['title'])}</dc:title><dc:creator>CoatWise</dc:creator>"
                   f'<dcterms:created xsi:type="dcterms:W3CDTF">{report["generated_at"]:%Y-%m-%dT%H:%M:%S}Z</dcterms:created>'
                   "</cp:coreProperties>")
        z.writestr("xl/workbook.xml",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                   'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
                   + "".join(f'<sheet name="{escape(s.name, {chr(34): "&quot;"})}" sheetId="{i}" r:id="rId{i}"/>'
                             for i, s in enumerate(sheets, start=1)) + "</sheets></workbook>")
        z.writestr("xl/_rels/workbook.xml.rels",
                   '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   + "".join(f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i}.xml"/>'
                             for i in range(1, len(sheets) + 1))
                   + f'<Relationship Id="rId{len(sheets) + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
                   "</Relationships>")
        z.writestr("xl/styles.xml", STYLES)
        for i, s in enumerate(sheets, start=1):
            z.writestr(f"xl/worksheets/sheet{i}.xml", s.xml())
    return out.getvalue()


# --- PDF ------------------------------------------------------------------------------------
PAGE_W, PAGE_H = 842, 595  # A4 landscape, points
MARGIN = 36
FONT = 8.5
LINE = 13


def _pdf_text(text):
    """Text in the PDF's WinAnsi (cp1252) encoding, escaped for a string literal."""
    text = str(text).replace("₹", "Rs ").replace("–", "-").replace("→", "->")
    raw = text.encode("cp1252", "replace")
    return raw.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")


def _width(text, size):
    """Approximate Helvetica width (average glyph ~0.5 em, digits 0.556 em)."""
    return sum(0.278 if ch in " .,:;il|!'" else 0.611 if ch.isupper() else 0.52
               for ch in str(text)) * size


def _fit(text, width, size):
    text = str(text)
    if _width(text, size) <= width:
        return text
    while text and _width(text + "...", size) > width:
        text = text[:-1]
    return text + "..."


class _Pdf:
    def __init__(self, footer, size=(PAGE_W, PAGE_H)):
        self.pages, self.ops, self.y, self.footer = [], None, 0, footer
        self.w, self.h = size  # reports: A4 landscape; the invoice: A4 portrait
        self.new_page()

    def new_page(self):
        self.ops = []
        self.pages.append(self.ops)
        self.y = self.h - MARGIN

    def need(self, height):
        if self.y - height < MARGIN + 20:
            self.new_page()
            return True
        return False

    def text(self, x, text, size=FONT, bold=False, color=(0.1, 0.14, 0.22)):
        font = "F2" if bold else "F1"
        self.ops.append(b"%.3f %.3f %.3f rg BT /%s %.1f Tf %.1f %.1f Td (" % (
            *color, font.encode(), size, x, self.y) + _pdf_text(text) + b") Tj ET")

    def rect(self, x, y, w, h, gray):
        self.ops.append(b"%.3f g %.1f %.1f %.1f %.1f re f" % (gray, x, y, w, h))

    def line(self, y):
        self.ops.append(b"0.8 G 0.5 w %.1f %.1f m %.1f %.1f l S" % (
            MARGIN, y, self.w - MARGIN, y))

    def write(self, text, size=FONT, bold=False, gap=LINE):
        self.need(gap)
        self.text(MARGIN, _fit(text, self.w - 2 * MARGIN, size), size, bold)
        self.y -= gap

    def build(self):
        objects = [b"<< /Type /Catalog /Pages 2 0 R >>", None,
                   b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica "
                   b"/Encoding /WinAnsiEncoding >>",
                   b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold "
                   b"/Encoding /WinAnsiEncoding >>"]
        kids = []
        total = len(self.pages)
        for n, ops in enumerate(self.pages, start=1):
            footer = (b"0.4 0.45 0.5 rg BT /F1 7.5 Tf %.1f %.1f Td (" % (MARGIN, MARGIN - 14)
                      + _pdf_text(f"{self.footer}  |  Page {n} of {total}") + b") Tj ET")
            stream = b"\n".join(ops + [footer])
            objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream
                           + b"\nendstream")
            content = len(objects)
            objects.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] "
                           b"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> "
                           b"/Contents %d 0 R >>" % (self.w, self.h, content))
            kids.append(len(objects))
        objects[1] = (b"<< /Type /Pages /Kids [" + b" ".join(b"%d 0 R" % k for k in kids)
                      + b"] /Count %d >>" % len(kids))
        out = BytesIO()
        out.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets = []
        for i, obj in enumerate(objects, start=1):
            offsets.append(out.tell())
            out.write(b"%d 0 obj\n" % i + obj + b"\nendobj\n")
        xref = out.tell()
        out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
        for off in offsets:
            out.write(b"%010d 00000 n \n" % off)
        out.write(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n"
                  % (len(objects) + 1, xref))
        return out.getvalue()


def _table(pdf, t):
    cols = t["columns"]
    usable = PAGE_W - 2 * MARGIN
    rows = [[cell_text(r.get(c["key"]), c["kind"]) for c in cols] for r in t["rows"]]
    totals = None
    if t["totals"] and t["rows"]:
        totals = [cell_text(t["totals"][c["key"]], c["kind"]
                            if not isinstance(t["totals"][c["key"]], str) else "text")
                  if c["key"] in t["totals"] else "" for c in cols]
    sample = rows[:200] + ([totals] if totals else [])
    # Bold header text is wider than the regular estimate, hence the extra room.
    natural = [max([_width(c["label"], FONT) * 1.12 + 14] + [_width(r[i], FONT) + 12 for r in sample])
               for i, c in enumerate(cols)]
    scale = min(1.0, usable / sum(natural)) if natural else 1
    widths = [w * scale for w in natural]
    usable = sum(widths)

    def header():
        pdf.rect(MARGIN, pdf.y - 4, usable, LINE + 1, 0.9)
        x = MARGIN
        for c, w in zip(cols, widths):
            align = c["kind"] in NUMERIC
            label = _fit(c["label"], w - 6, FONT)
            pdf.text(x + (w - 4 - _width(label, FONT) if align else 3), label, bold=True)
            x += w
        pdf.y -= LINE + 2

    def row(values, bold=False):
        if pdf.need(LINE):
            header()
        x = MARGIN
        for c, w, value in zip(cols, widths, values):
            text = _fit(value, w - 6, FONT)
            align = c["kind"] in NUMERIC
            pdf.text(x + (w - 4 - _width(text, FONT) if align else 3), text, bold=bold)
            x += w
        pdf.y -= LINE

    pdf.need(LINE * 4)
    pdf.write(t["title"], 10, True, 16)
    if not rows:
        pdf.write(t["empty"])
        pdf.y -= 6
        return
    header()
    for values in rows:
        row(values)
    if totals:
        pdf.line(pdf.y + LINE - 3)
        row(totals, bold=True)
    if t["truncated"]:
        pdf.write(f"Only the first {len(rows):,} rows are included.")
    if t["note"]:
        pdf.write(t["note"])
    pdf.y -= 8


def to_pdf(report, user):
    pdf = _Pdf(f"CoatWise - {report['title']} - {report['period'].text}")
    pdf.write(report["title"], 16, True, 24)
    for label, value in header_lines(report, user)[1:]:
        pdf.write(f"{label}: {value}", 9.5, False, 14)
    pdf.y -= 6
    for sec in report["sections"]:
        pdf.need(LINE * 6)
        pdf.line(pdf.y + 4)
        pdf.y -= 12
        pdf.write(sec["title"], 13, True, 20)
        kpis = sec["kpis"]
        per_row = 4
        col_w = (PAGE_W - 2 * MARGIN) / per_row
        for i in range(0, len(kpis), per_row):
            pdf.need(LINE * 3)
            for j, k in enumerate(kpis[i:i + per_row]):
                x = MARGIN + j * col_w
                pdf.text(x, _fit(k["label"], col_w - 8, 7.5), 7.5, color=(0.4, 0.45, 0.5))
                pdf.y -= 12
                pdf.text(x, _fit(k["value"], col_w - 8, 11), 11, True)
                pdf.y -= 11
                if k["note"]:
                    pdf.text(x, _fit(k["note"], col_w - 8, 7), 7, color=(0.4, 0.45, 0.5))
                pdf.y += 23
            pdf.y -= 36
        for note in sec["notes"]:
            pdf.write(f"Note: {note}", 7.5, False, 11)
        pdf.y -= 6
        for t in sec["tables"]:
            _table(pdf, t)
    return pdf.build()


# --- Customer invoice -----------------------------------------------------------------------
def invoice_number(order):
    """INV-<dealer>-<order sequence>, derived from the order number (one invoice per order)."""
    return "INV-" + order["order_number"].split("-", 1)[1]


INVOICE_SIZE = (595, 842)  # A4 portrait, points
_NAVY, _TEAL = (0.11, 0.17, 0.29), (0.09, 0.58, 0.55)
_INK, _MUTED, _WHITE = (0.12, 0.16, 0.24), (0.40, 0.45, 0.53), (1, 1, 1)


# Exact Helvetica / Helvetica-Bold glyph widths (1/1000 em) for ASCII 32-126,
# so the invoice can right-align figures precisely.
_HELV = [278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278,
         *[556] * 10, 278, 278, 584, 584, 584, 556, 1015, 667, 667, 722, 722, 667, 611,
         778, 722, 278, 500, 667, 556, 833, 722, 778, 667, 778, 722, 667, 611, 722, 667,
         944, 667, 667, 611, 278, 278, 278, 469, 556, 333, 556, 556, 500, 556, 556, 278,
         556, 556, 222, 222, 500, 222, 833, 556, 556, 556, 556, 333, 500, 278, 556, 500,
         722, 500, 500, 500, 334, 260, 334, 584]
_HELV_BOLD = [278, 333, 474, 556, 556, 889, 722, 238, 333, 333, 389, 584, 278, 333, 278,
              278, *[556] * 10, 333, 333, 584, 584, 584, 611, 975, 722, 722, 722, 722, 667,
              611, 778, 722, 278, 556, 722, 611, 833, 722, 778, 667, 778, 722, 667, 611,
              722, 667, 944, 667, 667, 611, 333, 278, 333, 584, 556, 333, 556, 611, 556,
              611, 556, 333, 611, 611, 278, 278, 556, 278, 889, 611, 611, 611, 611, 389,
              556, 333, 611, 556, 778, 556, 556, 500, 389, 280, 389, 584]


def _tw(text, size, bold=False):
    table = _HELV_BOLD if bold else _HELV
    text = str(text).replace("₹", "Rs ")
    return sum(table[ord(ch) - 32] if 32 <= ord(ch) <= 126 else 556 for ch in text) * size / 1000


def _tfit(text, width, size, bold=False):
    text = str(text)
    if _tw(text, size, bold) <= width:
        return text
    while text and _tw(text + "...", size, bold) > width:
        text = text[:-1]
    return text.rstrip() + "..."


def _wrap(text, width, size, bold=False, max_lines=None):
    """Split text into lines that fit the width (long words are cut to fit)."""
    lines, current = [], ""
    for word in str(text or "-").split():
        trial = f"{current} {word}".strip()
        if _tw(trial, size, bold) <= width or not current:
            current = _tfit(trial, width, size, bold)
        else:
            lines.append(current)
            current = _tfit(word, width, size, bold)
    lines = lines + [current] if current else lines or ["-"]
    if max_lines and len(lines) > max_lines:
        lines = lines[:max_lines - 1] + [_tfit(" ".join(lines[max_lines - 1:]),
                                               width, size, bold)]
    return lines


def _fill(pdf, x, y, w, h, color):
    pdf.ops.append(b"%.3f %.3f %.3f rg %.1f %.1f %.1f %.1f re f" % (*color, x, y, w, h))


def _box(pdf, x, y, w, h, color=(0.82, 0.85, 0.89), width=0.6):
    pdf.ops.append(b"%.3f %.3f %.3f RG %.2f w %.1f %.1f %.1f %.1f re S" % (
        *color, width, x, y, w, h))


def _right(pdf, right, text, size, bold=False, color=_INK):
    pdf.text(right - _tw(text, size, bold), text, size, bold, color)


def invoice_pdf(order, items, payment=None):
    """A branded A4 PDF invoice for a customer order. Orders carry no tax; when
    the order was paid (a demo / simulated payment), the GST charged on it is shown too.
    Layout only: every figure comes straight from the order, its items and the payment."""
    number = invoice_number(order)
    invoice_date = (order["delivered_at"] or order["created_at"]).strftime("%d %b %Y")
    pdf = _Pdf(f"CoatWise - Invoice {number}", INVOICE_SIZE)
    page_w, page_h = INVOICE_SIZE
    left, right = 40, page_w - 40
    width = right - left

    # Brand band
    _fill(pdf, 0, page_h - 96, page_w, 96, _NAVY)
    _fill(pdf, 0, page_h - 100, page_w, 4, _TEAL)
    pdf.y = page_h - 50
    pdf.text(left, "COAT", 24, True, _WHITE)
    pdf.text(left + _tw("COAT", 24, True), "WISE", 24, True, (0.36, 0.83, 0.78))
    _right(pdf, right, "INVOICE", 24, True, _WHITE)
    pdf.y = page_h - 72
    pdf.text(left, "Paint manufacturing & supply chain", 10, False, (0.78, 0.83, 0.90))
    _right(pdf, right, number, 11, True, (0.78, 0.83, 0.90))

    # Invoice details strip
    paid = bool(payment)
    cells = [("Invoice number", number), ("Invoice date", invoice_date),
             ("Order ID", order["order_number"]),
             ("Order date", order["created_at"].strftime("%d %b %Y")),
             ("Payment", "Paid (demo)" if paid else "Not paid")]
    top = page_h - 124
    _fill(pdf, left, top - 46, width, 46, (0.95, 0.96, 0.98))
    _box(pdf, left, top - 46, width, 46)
    cell_w = width / len(cells)
    for i, (label, value) in enumerate(cells):
        x = left + i * cell_w + 10
        pdf.y = top - 17
        pdf.text(x, label.upper(), 8, True, _MUTED)
        pdf.y = top - 34
        colour = _TEAL if label == "Payment" and paid else _INK
        pdf.text(x, _tfit(value, cell_w - 14, 10.5, True), 10.5, True, colour)

    # Seller and buyer
    gap = 16
    half = (width - gap) / 2
    parties = [
        ("SOLD BY (DEALER)", order["supplier_name"],
         [order["supplier_contact"], order["supplier_phone"], order["supplier_email"]]),
        ("BILLED TO (CUSTOMER)", order["buyer_name"],
         [order["buyer_contact"], order["buyer_phone"], order["delivery_address"]]),
    ]
    blocks = []
    for title, name, details in parties:
        name_lines = _wrap(name, half - 28, 12, True)
        detail_lines = [ln for value in details if value
                        for ln in _wrap(value, half - 28, 10)]
        blocks.append((title, name_lines, detail_lines))
    box_h = max(30 + 16 * len(n) + 14 * len(d) for _, n, d in blocks) + 8
    top = page_h - 186
    for i, (title, name_lines, detail_lines) in enumerate(blocks):
        x = left + i * (half + gap)
        _box(pdf, x, top - box_h, half, box_h)
        _fill(pdf, x, top - box_h, 3, box_h, _TEAL)
        pdf.y = top - 18
        pdf.text(x + 14, title, 8.5, True, _TEAL)
        pdf.y -= 18
        for ln in name_lines:
            pdf.text(x + 14, ln, 12, True)
            pdf.y -= 16
        for ln in detail_lines:
            pdf.text(x + 14, ln, 10, False, _MUTED)
            pdf.y -= 14

    # Items table
    cols = [("#", 26, "l"), ("Product", 199, "l"), ("Pack size", 72, "l"),
            ("Qty (packs)", 62, "r"), ("Unit price", 76, "r"), ("Amount", 80, "r")]
    pdf.y = top - box_h - 26

    def header():
        _fill(pdf, left, pdf.y - 24, width, 24, _NAVY)
        x = left
        base = pdf.y
        pdf.y = base - 16
        for label, w, align in cols:
            if align == "r":
                _right(pdf, x + w - 8, label, 9.5, True, _WHITE)
            else:
                pdf.text(x + 8, label, 9.5, True, _WHITE)
            x += w
        pdf.y = base - 24

    header()
    for n, item in enumerate(items, start=1):
        name_lines = _wrap(item["product_name"], cols[1][1] - 16, 10, True, max_lines=2)
        row_h = 22 + 13 * len(name_lines)
        if pdf.need(row_h):
            pdf.y = page_h - 50
            header()
        base = pdf.y
        if n % 2 == 0:
            _fill(pdf, left, base - row_h, width, row_h, (0.97, 0.98, 0.99))
        pdf.ops.append(b"0.88 0.90 0.93 RG 0.5 w %.1f %.1f m %.1f %.1f l S" % (
            left, base - row_h, right, base - row_h))
        values = [str(n), None, item["pack_size"] or "-",
                  cell_text(item["quantity"], "int"),
                  cell_text(item["unit_price"], "money"),
                  cell_text(item["line_total"], "money")]
        x = left
        for (label, w, align), value in zip(cols, values):
            if value is None:  # product name (up to two lines) with its code underneath
                pdf.y = base - 15
                for ln in name_lines:
                    pdf.text(x + 8, ln, 10, True)
                    pdf.y -= 13
                pdf.text(x + 8, _tfit(f"Code: {item['product_code']}", w - 16, 8.5),
                         8.5, False, _MUTED)
            else:
                pdf.y = base - row_h / 2 - 3.5
                text = _tfit(value, w - 14, 10)
                if align == "r":
                    _right(pdf, x + w - 8, text, 10)
                else:
                    pdf.text(x + 8, text, 10, False, _MUTED if label == "#" else _INK)
            x += w
        pdf.y = base - row_h
    if not items:
        pdf.y -= 22
        pdf.text(left + 8, "No items.", 10, False, _MUTED)
        pdf.y -= 12

    # Totals
    total_packs = sum(i["quantity"] for i in items)
    if payment:
        lines = [("Subtotal", cell_text(payment["subtotal"], "money")),
                 (f"GST ({payment['tax_percent']:g}%)", cell_text(payment["tax_amount"], "money"))]
        grand = cell_text(payment["amount"], "money")
    else:
        lines = [("Items total", cell_text(order["total_amount"], "money")),
                 ("GST", "Not applied")]
        grand = cell_text(order["total_amount"], "money")
    pdf.need(150)
    pdf.y -= 18
    totals_w = 236
    tx = right - totals_w
    block_top = pdf.y
    for label, value in lines:
        pdf.text(tx + 12, label, 10.5, False, _MUTED)
        _right(pdf, right - 12, value, 10.5)
        pdf.y -= 20
    pdf.y -= 6
    _fill(pdf, tx, pdf.y - 14, totals_w, 30, _NAVY)
    pdf.y -= 4
    pdf.text(tx + 12, "Invoice amount", 12, True, _WHITE)
    _right(pdf, right - 12, grand, 12, True, _WHITE)
    totals_bottom = pdf.y - 10

    pdf.y = block_top
    pdf.text(left, f"Total packs: {total_packs}", 10, True)
    pdf.y -= 16
    if payment:
        note = (f"Paid by DEMO / SIMULATED payment, transaction {payment['transaction_id']} "
                f"({payment['paid_at']:%d %b %Y}).")
    else:
        note = "No tax is applied: the order has not been paid."
    for ln in _wrap(note, width - totals_w - 24, 9.5):
        pdf.text(left, ln, 9.5, False, _MUTED)
        pdf.y -= 13

    # Closing
    pdf.y = min(pdf.y, totals_bottom) - 30
    pdf.ops.append(b"0.82 0.85 0.89 RG 0.6 w %.1f %.1f m %.1f %.1f l S" % (
        left, pdf.y + 12, right, pdf.y + 12))
    pdf.y -= 6
    pdf.text(left, "Thank you for your business.", 11, True, _TEAL)
    pdf.y -= 15
    pdf.text(left, "This invoice was generated by CoatWise from the order record. "
                   "For questions, contact the dealer above.", 9, False, _MUTED)
    return pdf.build()


# --- Payment receipts and statements (branded, A4 portrait) -----------------------------------
_LIGHT = (0.95, 0.96, 0.98)
_SOFT_TEAL = (0.90, 0.97, 0.96)


def _doc_header(pdf, label, number, subtitle="Paint manufacturing & supply chain"):
    """The navy brand band with the document type and number (as on the invoice)."""
    page_w, page_h = pdf.w, pdf.h
    left, right = 40, page_w - 40
    _fill(pdf, 0, page_h - 96, page_w, 96, _NAVY)
    _fill(pdf, 0, page_h - 100, page_w, 4, _TEAL)
    pdf.y = page_h - 50
    pdf.text(left, "COAT", 24, True, _WHITE)
    pdf.text(left + _tw("COAT", 24, True), "WISE", 24, True, (0.36, 0.83, 0.78))
    _right(pdf, right, label, 20, True, _WHITE)
    pdf.y = page_h - 72
    pdf.text(left, subtitle, 10, False, (0.78, 0.83, 0.90))
    _right(pdf, right, number, 11, True, (0.78, 0.83, 0.90))
    pdf.y = page_h - 124


def _doc_strip(pdf, cells, highlight=None):
    """A row of labelled values under the header; ``highlight`` = label shown in teal."""
    left, width = 40, pdf.w - 80
    top = pdf.y
    _fill(pdf, left, top - 46, width, 46, _LIGHT)
    _box(pdf, left, top - 46, width, 46)
    cell_w = width / len(cells)
    for i, (label, value) in enumerate(cells):
        x = left + i * cell_w + 10
        pdf.y = top - 17
        pdf.text(x, _tfit(label.upper(), cell_w - 14, 8, True), 8, True, _MUTED)
        pdf.y = top - 34
        pdf.text(x, _tfit(str(value), cell_w - 14, 10.5, True), 10.5, True,
                 _TEAL if label == highlight else _INK)
    pdf.y = top - 62


def _doc_parties(pdf, parties):
    """Two boxes side by side: [(title, name, [detail lines])]."""
    left, width, gap = 40, pdf.w - 80, 16
    half = (width - gap) / 2
    blocks = []
    for title, name, details in parties:
        name_lines = _wrap(name or "-", half - 28, 12, True)
        detail_lines = [ln for value in details if value for ln in _wrap(value, half - 28, 10)]
        blocks.append((title, name_lines, detail_lines))
    box_h = max(30 + 16 * len(n) + 14 * len(d) for _, n, d in blocks) + 8
    top = pdf.y
    for i, (title, name_lines, detail_lines) in enumerate(blocks):
        x = left + i * (half + gap)
        _box(pdf, x, top - box_h, half, box_h)
        _fill(pdf, x, top - box_h, 3, box_h, _TEAL)
        pdf.y = top - 18
        pdf.text(x + 14, title, 8.5, True, _TEAL)
        pdf.y -= 18
        for ln in name_lines:
            pdf.text(x + 14, ln, 12, True)
            pdf.y -= 16
        for ln in detail_lines:
            pdf.text(x + 14, ln, 10, False, _MUTED)
            pdf.y -= 14
    pdf.y = top - box_h - 24


def _doc_table(pdf, title, cols, rows, empty="No transactions.", highlight=None, totals=None):
    """A navy-headed table. cols: [(label, width, align, key, kind)]; widths are scaled
    to the page. ``highlight(row)`` -> True shades that row; ``totals`` is one row."""
    left, right = 40, pdf.w - 40
    width = right - left
    scale = width / sum(c[1] for c in cols)
    cols = [(label, w * scale, align, key, kind) for label, w, align, key, kind in cols]
    pdf.need(70)
    pdf.text(left, title, 12, True)
    pdf.y -= 10

    def header():
        _fill(pdf, left, pdf.y - 22, width, 22, _NAVY)
        base, x = pdf.y, left
        pdf.y = base - 15
        for label, w, align, _, _ in cols:
            text = _tfit(label, w - 12, 8.5, True)
            if align == "r":
                _right(pdf, x + w - 6, text, 8.5, True, _WHITE)
            else:
                pdf.text(x + 6, text, 8.5, True, _WHITE)
            x += w
        pdf.y = base - 22

    def line(row, bold=False, fill=None):
        row_h = 22
        if pdf.need(row_h):
            pdf.y = pdf.h - 50
            header()
        base = pdf.y
        if fill:
            _fill(pdf, left, base - row_h, width, row_h, fill)
        pdf.ops.append(b"0.88 0.90 0.93 RG 0.5 w %.1f %.1f m %.1f %.1f l S" % (
            left, base - row_h, right, base - row_h))
        x = left
        pdf.y = base - 14.5
        for label, w, align, key, kind in cols:
            value = row.get(key)
            text = "" if value is None else (cell_text(value, kind) if kind != "text" else str(value))
            text = _tfit(text, w - 12, 9, bold)
            if align == "r":
                _right(pdf, x + w - 6, text, 9, bold)
            else:
                pdf.text(x + 6, text, 9, bold)
            x += w
        pdf.y = base - row_h

    header()
    for n, row in enumerate(rows):
        shade = _SOFT_TEAL if highlight and highlight(row) else (_LIGHT if n % 2 else None)
        line(row, bold=bool(highlight and highlight(row)), fill=shade)
    if not rows:
        pdf.y -= 18
        pdf.text(left + 6, empty, 9.5, False, _MUTED)
        pdf.y -= 8
    if totals:
        line(totals, bold=True, fill=(0.90, 0.92, 0.95))
    pdf.y -= 18


def _doc_totals(pdf, lines, grand_label, grand_value, note_lines=()):
    """The totals panel on the right, notes on the left."""
    left, right = 40, pdf.w - 40
    pdf.need(40 + 20 * len(lines) + 40)
    totals_w = 250
    tx = right - totals_w
    block_top = pdf.y
    for label, value in lines:
        pdf.text(tx + 12, label, 10.5, False, _MUTED)
        _right(pdf, right - 12, value, 10.5)
        pdf.y -= 20
    pdf.y -= 6
    _fill(pdf, tx, pdf.y - 14, totals_w, 30, _NAVY)
    pdf.y -= 4
    pdf.text(tx + 12, grand_label, 12, True, _WHITE)
    _right(pdf, right - 12, grand_value, 12, True, _WHITE)
    bottom = pdf.y - 10
    pdf.y = block_top
    for note in note_lines:
        for ln in _wrap(note, tx - left - 24, 9.5):
            pdf.text(left, ln, 9.5, False, _MUTED)
            pdf.y -= 13
        pdf.y -= 4
    pdf.y = min(pdf.y, bottom) - 24


def _doc_closing(pdf, thanks, small):
    left, right = 40, pdf.w - 40
    pdf.need(60)
    pdf.ops.append(b"0.82 0.85 0.89 RG 0.6 w %.1f %.1f m %.1f %.1f l S" % (
        left, pdf.y + 12, right, pdf.y + 12))
    pdf.y -= 6
    pdf.text(left, thanks, 11, True, _TEAL)
    pdf.y -= 15
    for ln in _wrap(small, right - left, 8.5):
        pdf.text(left, ln, 8.5, False, _MUTED)
        pdf.y -= 12


def payment_receipt_pdf(payment, items):
    """A branded receipt for a successful DEMO / SIMULATED checkout payment."""
    from modules.payments import FLOW_LABELS, REFUND_LABELS

    money = lambda v: cell_text(v, "money")  # noqa: E731
    pdf = _Pdf(f"CoatWise - Payment receipt {payment['transaction_id']}", INVOICE_SIZE)
    _doc_header(pdf, "PAYMENT RECEIPT", payment["transaction_id"])
    status = REFUND_LABELS[payment["refund_status"]] if payment["refund_status"] else "Paid"
    _doc_strip(pdf, [("Transaction ID", payment["transaction_id"]),
                     ("Paid on", f"{payment['paid_at']:%d %b %Y}"),
                     ("Order ID", payment["order_number"]),
                     ("Invoice", invoice_number({"order_number": payment["order_number"]})),
                     ("Status", status)], highlight="Status")
    _doc_parties(pdf, [
        ("RECEIVED FROM", payment["payer_company"],
         [payment["payer_name"], payment["payer_phone"], payment["payer_email"]]),
        ("RECEIVED BY", payment["payee_company"],
         [payment["payee_name"], payment["payee_phone"], payment["payee_email"]])])
    _doc_table(pdf, "Items paid for", [
        ("#", 24, "l", "n", "text"), ("Product", 170, "l", "product_name", "text"),
        ("Code", 70, "l", "product_code", "text"), ("Pack size", 60, "l", "pack_size", "text"),
        ("Qty", 44, "r", "quantity", "int"), ("Unit price", 76, "r", "unit_price", "money"),
        ("Amount", 80, "r", "line_total", "money")],
        [{**i, "n": n} for n, i in enumerate(items, start=1)], empty="No items.",
        totals={"product_name": "Subtotal", "quantity": sum(i["quantity"] for i in items),
                "line_total": payment["subtotal"]})
    _doc_table(pdf, "Payment transaction", [
        ("Transaction ID", 120, "l", "transaction_id", "text"),
        ("Date & time", 100, "l", "when", "text"), ("Flow", 110, "l", "flow_label", "text"),
        ("Method", 90, "l", "method_label", "text"), ("Reference", 110, "l", "reference", "text"),
        ("Amount", 80, "r", "amount", "money")],
        [{"transaction_id": payment["transaction_id"], "when": f"{payment['paid_at']:%d %b %Y, %H:%M}",
          "flow_label": FLOW_LABELS[payment["flow"]],
          "method_label": "Demo / simulated" if payment["method"] == "DEMO" else (payment["method"] or "-"),
          "reference": payment["gateway_payment_id"] or "-", "amount": payment["amount"]}])
    notes = [f"Payment for order {payment['order_number']} ({FLOW_LABELS[payment['flow']]})."]
    if payment["refund_status"]:
        notes.append(f"Refund status: {REFUND_LABELS[payment['refund_status']]}.")
    _doc_totals(pdf, [("Subtotal", money(payment["subtotal"])),
                      (f"GST ({payment['tax_percent']:g}%)", money(payment["tax_amount"]))],
                "Amount paid", money(payment["amount"]), notes)
    _doc_closing(pdf, "Thank you for your payment.",
                 "DEMO / SIMULATED payment for demonstration only: no payment gateway is "
                 "connected and no real money was transferred. Generated by CoatWise from the "
                 "payment record.")
    return pdf.build()


def payment_statement_pdf(user, sections, refund_labels, status_labels):
    """All the checkout payment transactions a user made or received, by flow."""
    money = lambda v: cell_text(v, "money")  # noqa: E731
    pdf = _Pdf("CoatWise - Payment transactions", INVOICE_SIZE)
    _doc_header(pdf, "PAYMENT TRANSACTIONS", f"{datetime.now():%d %b %Y}")
    paid = [r for s in sections for r in s["rows"] if r["status"] == "PAID"]
    _doc_strip(pdf, [("Account", user.company_name or user.full_name),
                     ("Transactions", sum(len(s["rows"]) for s in sections)),
                     ("Successful", len(paid)),
                     ("Generated", f"{datetime.now():%d %b %Y, %H:%M}")])
    grand_in, grand_out = Decimal("0"), Decimal("0")
    for section in sections:
        rows = []
        total = Decimal("0")
        for r in section["rows"]:
            state = status_labels[r["status"]]
            if r["refund_status"]:
                state = refund_labels[r["refund_status"]]
            counted = r["status"] == "PAID" and r["refund_status"] != "REFUNDED"
            if counted:
                total += Decimal(r["amount"])
            rows.append({"transaction_id": r["transaction_id"],
                         "when": f"{(r['paid_at'] or r['created_at']):%d %b %Y}",
                         "order_number": r["order_number"],
                         "party": r["payer_company"] if section["received"] else r["payee_company"],
                         "status": state, "amount": r["amount"]})
        if section["received"]:
            grand_in += total
        else:
            grand_out += total
        _doc_table(pdf, section["title"], [
            ("Transaction ID", 118, "l", "transaction_id", "text"),
            ("Date", 66, "l", "when", "text"), ("Order", 96, "l", "order_number", "text"),
            ("Received from" if section["received"] else "Paid to", 130, "l", "party", "text"),
            ("Status", 82, "l", "status", "text"), ("Amount", 80, "r", "amount", "money")],
            rows, empty="No payments yet.",
            totals={"transaction_id": "Total paid (refunds excluded)", "amount": total})
    lines = []
    if any(s["received"] for s in sections):
        lines.append(("Total received", money(grand_in)))
    if any(not s["received"] for s in sections):
        lines.append(("Total paid", money(grand_out)))
    _doc_totals(pdf, lines, "Net", money(grand_in - grand_out),
                ["Only successful payments that were not refunded are counted in the totals."])
    _doc_closing(pdf, "CoatWise payment statement",
                 "DEMO / SIMULATED payments for demonstration only: no real money was "
                 "transferred. Generated by CoatWise from the payment records.")
    return pdf.build()
