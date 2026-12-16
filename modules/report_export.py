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
    def __init__(self, footer):
        self.pages, self.ops, self.y, self.footer = [], None, 0, footer
        self.new_page()

    def new_page(self):
        self.ops = []
        self.pages.append(self.ops)
        self.y = PAGE_H - MARGIN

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
            MARGIN, y, PAGE_W - MARGIN, y))

    def write(self, text, size=FONT, bold=False, gap=LINE):
        self.need(gap)
        self.text(MARGIN, _fit(text, PAGE_W - 2 * MARGIN, size), size, bold)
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
                           b"/Contents %d 0 R >>" % (PAGE_W, PAGE_H, content))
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


def invoice_pdf(order, items, payment=None):
    """A one-page PDF invoice for a customer order. Orders carry no tax; when
    the order was paid online, the GST charged on the payment is shown too."""
    number = invoice_number(order)
    invoice_date = (order["delivered_at"] or order["created_at"]).strftime("%d %b %Y")
    pdf = _Pdf(f"CoatWise - Invoice {number}")
    pdf.write("Invoice", 18, True, 26)
    for line in (f"Invoice number: {number}", f"Invoice date: {invoice_date}",
                 f"Order ID: {order['order_number']}  (placed "
                 f"{order['created_at'].strftime('%d %b %Y')})"):
        pdf.write(line, 10, False, 15)
    pdf.y -= 8
    top = pdf.y
    half = (PAGE_W - 2 * MARGIN) / 2
    for x, title, lines in (
            (MARGIN, "Sold by (dealer)", [order["supplier_name"], order["supplier_contact"],
                                          order["supplier_phone"], order["supplier_email"]]),
            (MARGIN + half, "Billed to (customer)", [order["buyer_name"], order["buyer_contact"],
                                                     order["buyer_phone"],
                                                     order["delivery_address"]])):
        pdf.y = top
        pdf.text(x, title, 10, True)
        for value in lines:
            pdf.y -= 14
            pdf.text(x, _fit(value or "-", half - 12, 9.5), 9.5)
    pdf.y -= 30
    _table(pdf, {
        "title": "Items", "empty": "No items.", "truncated": False, "note": None,
        "columns": [{"key": "product_name", "label": "Product", "kind": "text"},
                    {"key": "product_code", "label": "Product code", "kind": "text"},
                    {"key": "pack_size", "label": "Pack size", "kind": "text"},
                    {"key": "quantity", "label": "Quantity (packs)", "kind": "int"},
                    {"key": "unit_price", "label": "Unit price", "kind": "money"},
                    {"key": "line_total", "label": "Total", "kind": "money"}],
        "rows": items,
        "totals": {"product_name": "Invoice total",
                   "quantity": sum(i["quantity"] for i in items),
                   "line_total": order["total_amount"]},
    })
    if payment:
        pdf.write(f"Subtotal: {cell_text(payment['subtotal'], 'money')}", 10, False, 15)
        pdf.write(f"GST ({payment['tax_percent']:g}%): {cell_text(payment['tax_amount'], 'money')}",
                  10, False, 15)
        pdf.write(f"Invoice amount: {cell_text(payment['amount'], 'money')}", 12, True, 18)
        pdf.write(f"Paid online, transaction {payment['transaction_id']} "
                  f"({payment['paid_at']:%d %b %Y}).", 8.5, False, 13)
    else:
        pdf.write(f"Invoice amount: {cell_text(order['total_amount'], 'money')}", 12, True, 18)
        pdf.write("No tax is applied: the order has not been paid online.", 8.5, False, 13)
    return pdf.build()


# --- Payment receipt ------------------------------------------------------------------------
def payment_receipt_pdf(payment, items):
    """A one-page receipt for a successful (test mode) payment."""
    from modules.payments import FLOW_LABELS, REFUND_LABELS

    pdf = _Pdf(f"CoatWise - Payment receipt {payment['transaction_id']}")
    pdf.write("Payment receipt", 18, True, 26)
    for line in (f"Transaction ID: {payment['transaction_id']}",
                 f"Payment date: {payment['paid_at']:%d %b %Y, %H:%M}",
                 f"Order ID: {payment['order_number']}   ({FLOW_LABELS[payment['flow']]})",
                 f"Paid by: {payment['method'] or 'online'} through Razorpay (test mode)",
                 f"Razorpay payment ID: {payment['gateway_payment_id'] or '-'}"):
        pdf.write(line, 10, False, 15)
    if payment["refund_status"]:
        pdf.write(f"Refund: {REFUND_LABELS[payment['refund_status']]}", 10, True, 15)
    pdf.y -= 8
    top = pdf.y
    half = (PAGE_W - 2 * MARGIN) / 2
    for x, title, lines in (
            (MARGIN, "Paid by", [payment["payer_company"], payment["payer_name"],
                                 payment["payer_phone"], payment["payer_email"]]),
            (MARGIN + half, "Paid to", [payment["payee_company"], payment["payee_name"],
                                        payment["payee_phone"], payment["payee_email"]])):
        pdf.y = top
        pdf.text(x, title, 10, True)
        for value in lines:
            pdf.y -= 14
            pdf.text(x, _fit(value or "-", half - 12, 9.5), 9.5)
    pdf.y -= 30
    _table(pdf, {
        "title": "Items", "empty": "No items.", "truncated": False, "note": None,
        "columns": [{"key": "product_name", "label": "Product", "kind": "text"},
                    {"key": "product_code", "label": "Product code", "kind": "text"},
                    {"key": "pack_size", "label": "Pack size", "kind": "text"},
                    {"key": "quantity", "label": "Quantity (packs)", "kind": "int"},
                    {"key": "unit_price", "label": "Unit price", "kind": "money"},
                    {"key": "line_total", "label": "Total", "kind": "money"}],
        "rows": items,
        "totals": {"product_name": "Subtotal", "quantity": sum(i["quantity"] for i in items),
                   "line_total": payment["subtotal"]},
    })
    pdf.write(f"Subtotal: {cell_text(payment['subtotal'], 'money')}", 10, False, 15)
    pdf.write(f"GST ({payment['tax_percent']:g}%): {cell_text(payment['tax_amount'], 'money')}",
              10, False, 15)
    pdf.write(f"Amount paid: {cell_text(payment['amount'], 'money')}", 12, True, 18)
    pdf.write("Razorpay Test Mode: no real money was transferred.", 8.5, False, 13)
    return pdf.build()
