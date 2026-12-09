"""Rows of the Orders sheet, used by the Excel download and the live Google Sheet."""
from . import db
from .util import profit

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
