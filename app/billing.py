"""Marking a card bill as paid (used by the website and by the Telegram button)."""
from datetime import date

from .util import bill_date_for, log, now


def mark_paid(con, user, card, due: date, orders: bool = True) -> int:
    """Stops reminders for this bill. Returns how many flat orders were marked paid."""
    con.execute("INSERT OR IGNORE INTO card_paid VALUES(?,?,?)",
                (card["id"], due.isoformat(), now().isoformat(timespec="seconds")))
    count = 0
    if orders:
        # EMI orders stay pending: one bill does not clear them
        upto = bill_date_for(card["bill_day"], due) if card["bill_day"] else now().date()
        count = con.execute("UPDATE orders SET card_status='paid' WHERE card_id=? AND card_status='pending' "
                            "AND pay_type='flat' AND status!='cancelled' AND order_date<=?",
                            (card["id"], upto.isoformat())).rowcount
    log(con, user, f"Card bill paid: {card['ref_name']} (due {due.isoformat()})"
        + (f", {count} order(s) marked paid" if count else "") + (" [Telegram]" if user.get("via") else ""))
    return count
