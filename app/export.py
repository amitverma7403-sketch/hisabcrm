"""Rows of the Orders sheet, used by the Excel download and the live Google Sheet."""
from . import db
from .util import today, profit

HEADER = ["Order date", "Category", "GST", "Model", "Variant", "Platform", "Order ID", "Amount", "Card", "Last 4",
          "Flat/EMI", "Order mobile", "Order email", "Card payment", "Commission", "Commission paid", "Status",
          "Delivery date", "Delivered on", "IMEI / Serial", "IMEI 2", "Sold date", "Buyer", "Selling rate",
          "Profit", "Added by"]

QUERY = ("SELECT o.*, u.name AS added_by, c.name AS buyer, c.mobile AS buyer_mobile FROM orders o "
         "JOIN users u ON u.id=o.created_by LEFT JOIN contacts c ON c.id=o.buyer_id "
         "WHERE o.order_date BETWEEN ? AND ? AND (?='' OR o.category=?) ORDER BY o.order_date, o.id")


def order_rows(start="0000-00-00", end="9999-99-99", category="") -> list:
    """Orders placed between two dates (all by default), optionally only mobiles / laptops / others."""
    money = lambda v: (v or 0) / 100
    return [[o["order_date"], o["category"], o["gst"], o["model"], o["variant"], o["platform"], o["order_ref"],
             money(o["amount"]), o["card_ref"], o["card_last4"], o["pay_type"], o["order_mobile"],
             o["order_email"], o["card_status"], money(o["commission"]), "yes" if o["commission_paid"] else "no",
             "sold" if o["sold_date"] else o["status"], o["expected_date"], o["delivered_date"], o["serial"],
             o["serial2"], o["sold_date"], o["buyer"], money(o["sold_price"]) if o["sold_date"] else None,
             money(profit(o)) if o["sold_date"] else None, o["added_by"]]
            for o in db.rows(QUERY, start, end, category, category)]


def statement_pdf(contact, rows, opening, start, end, sign, kinds) -> bytes:
    """A person's udhaar statement: every entry in the dates, a running balance and the closing amount."""
    import io
    import os
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    from .util import inr, nice_date

    font, bold, rupee = "Helvetica", "Helvetica-Bold", "Rs "
    regular = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    if os.path.exists(regular):  # this font has the rupee sign; without it we write Rs
        pdfmetrics.registerFont(TTFont("HisabSans", regular))
        font = bold = "HisabSans"
        bold_file = regular.replace("DejaVuSans.ttf", "DejaVuSans-Bold.ttf")
        if os.path.exists(bold_file):
            pdfmetrics.registerFont(TTFont("HisabSans-Bold", bold_file))
            bold = "HisabSans-Bold"
        rupee = "\u20b9"
    money = lambda paise_: inr(abs(paise_)).replace("\u20b9", rupee)
    state = lambda bal: ("They owe me (lene)" if bal > 0 else "I owe (dene)" if bal < 0 else "Clear")

    title = ParagraphStyle("t", fontName=bold, fontSize=18, leading=22)
    small = ParagraphStyle("s", fontName=font, fontSize=9.5, leading=13, textColor=colors.HexColor("#475569"))
    cell = ParagraphStyle("c", fontName=font, fontSize=9, leading=11)
    first, last = (start if start > "0001" else ""), (end if end < "9999" else "")
    dates = f"{nice_date(first)} to {nice_date(last)}" if first and last else "All dates"
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=16 * mm, rightMargin=16 * mm, topMargin=16 * mm, bottomMargin=16 * mm,
                            title=f"Statement {contact['name']}")
    story = [Paragraph("Account statement", title), Spacer(1, 3 * mm),
             Paragraph(f"<b>{contact['name']}</b>" + (f" &nbsp; {contact['mobile']}" if contact["mobile"] else ""), ParagraphStyle("n", parent=small, fontName=bold, fontSize=12, leading=16, textColor=colors.black)),
             Paragraph(f"Period: {dates} &nbsp;|&nbsp; Made on {nice_date(today())}", small), Spacer(1, 5 * mm)]
    table = [["Date", "Details", "They owe (lene)", "Paid / dene", "Balance"]]
    balance = opening
    if opening:
        table.append(["", Paragraph("Balance before these dates", cell), "", "", f"{money(opening)} {'lene' if opening > 0 else 'dene'}"])
    owe = paid = 0
    for e in rows:
        plus = sign[e["kind"]] > 0
        balance += e["amount"] if plus else -e["amount"]
        owe += e["amount"] if plus else 0
        paid += 0 if plus else e["amount"]
        note = kinds[e["kind"]] + (f" - {e['note']}" if e["note"] else "")
        table.append([nice_date(e["entry_date"]), Paragraph(note.replace("&", "&amp;").replace("<", "&lt;"), cell),
                      money(e["amount"]) if plus else "", "" if plus else money(e["amount"]),
                      f"{money(balance)} {'lene' if balance > 0 else 'dene' if balance < 0 else ''}".strip()])
    table.append(["", Paragraph("<b>Total</b>", cell), money(owe), money(paid), ""])
    grid = Table(table, colWidths=[27 * mm, 62 * mm, 30 * mm, 28 * mm, 27 * mm], repeatRows=1)
    grid.setStyle(TableStyle([
        ("FONTNAME", (0, 0), (-1, -1), font), ("FONTSIZE", (0, 0), (-1, -1), 9), ("FONTNAME", (0, 0), (-1, 0), bold),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e0f2fe")), ("ALIGN", (2, 0), (-1, -1), "RIGHT"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LINEBELOW", (0, 0), (-1, -1), 0.4, colors.HexColor("#cbd5e1")),
        ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#f1f5f9")), ("FONTNAME", (0, -1), (-1, -1), bold)]))
    story += [grid, Spacer(1, 6 * mm),
              Paragraph(f"<b>Closing balance: {money(balance)}</b> &nbsp; {state(balance)}", ParagraphStyle("z", parent=small, fontName=bold, fontSize=13, leading=18, textColor=colors.black))]
    if not rows:
        story.insert(len(story) - 2, Paragraph("No entries in these dates.", small))
    doc.build(story)
    return buffer.getvalue()
