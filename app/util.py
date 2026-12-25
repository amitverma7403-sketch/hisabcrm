import calendar
import re
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from . import config, db


class FormError(ValueError):
    pass


def now() -> datetime:
    return datetime.now(config.TZ)


def today() -> str:
    return now().date().isoformat()


# Money is stored as integer paise
def paise(text, label="Amount", required=True) -> int:
    text = str(text or "").replace(",", "").replace("₹", "").strip()
    if not text:
        if required:
            raise FormError(f"{label} is required")
        return 0
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise FormError(f"{label} must be a number")
    if not value.is_finite() or value < 0 or value > Decimal("1000000000"):
        raise FormError(f"{label} is not a valid amount")
    return int((value * 100).to_integral_value())


def inr(value) -> str:
    value = int(value or 0)
    sign = "-" if value < 0 else ""
    rupees, p = divmod(abs(value), 100)
    s = str(rupees)
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        head = re.sub(r"(\d)(?=(\d\d)+$)", r"\1,", head)
        s = f"{head},{tail}"
    return f"{sign}₹{s}" + (f".{p:02d}" if p else "")


def rupees(value) -> str:
    """Plain number for pre-filling inputs."""
    if not value:
        return ""
    r, p = divmod(int(value), 100)
    return f"{r}.{p:02d}" if p else str(r)


def nice_date(text) -> str:
    if not text:
        return "-"
    return date.fromisoformat(text[:10]).strftime("%d %b %Y")


def iso_date(text, label="Date", required=True) -> str:
    text = str(text or "").strip()
    if not text:
        if required:
            raise FormError(f"{label} is required")
        return ""
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        raise FormError(f"{label} is not a valid date")


def clean(form, name, limit=200) -> str:
    return str(form.get(name) or "").strip()[:limit]


def need(form, name, label) -> str:
    value = clean(form, name)
    if not value:
        raise FormError(f"{label} is required")
    return value


# ---- card bill / due dates ----
def day_in_month(year, month, day) -> date:
    return date(year, month, min(day, calendar.monthrange(year, month)[1]))


def shift_month(year, month, step):
    index = year * 12 + month - 1 + step
    return index // 12, index % 12 + 1


def due_dates_around(due_day, on: date):
    return [day_in_month(*shift_month(on.year, on.month, s), due_day) for s in (-1, 0, 1)]


REMIND_BEFORE, REMIND_AFTER = 2, 1


def active_due(due_day, on: date):
    """Due date whose reminder window (2 days before .. 1 day after) contains `on`."""
    for due in due_dates_around(due_day, on):
        if due - timedelta(days=REMIND_BEFORE) <= on <= due + timedelta(days=REMIND_AFTER):
            return due
    return None


def next_due(card_id, due_day, on: date):
    """First unpaid due date that is not older than the reminder window."""
    paid = {r["due_date"] for r in db.rows("SELECT due_date FROM card_paid WHERE card_id=?", card_id)}
    for step in range(-1, 4):
        due = day_in_month(*shift_month(on.year, on.month, step), due_day)
        if due >= on - timedelta(days=REMIND_AFTER) and due.isoformat() not in paid:
            return due
    return None


def bill_date_for(bill_day, due: date):
    for step in (0, -1, -2):
        bill = day_in_month(*shift_month(due.year, due.month, step), bill_day)
        if bill < due:
            return bill


def log(con, user, text, order_id=None):
    if isinstance(user, dict) and user.get("viewing"):
        text += " (by admin)"
    con.execute("INSERT INTO activity(user_id, at, text, order_id) VALUES(?,?,?,?)",
                (user["id"], now().isoformat(timespec="seconds"), text[:2000], order_id))


def note(user, text, order_id=None):
    """Log an event when there is no open database connection."""
    with db.connect() as con:
        log(con, user, text, order_id)


def changes(old, new: dict, labels: dict) -> str:
    """'Order ID: A1 → A2; Mail: x → y' for every labelled field that changed."""
    found = []
    for field, label in labels.items():
        if field not in new:
            continue
        show = inr if field in ("amount", "commission", "sold_price", "credit_limit") else str
        before, after = old[field], new[field]
        if (before or "") != (after or ""):
            text = lambda v: show(v) if v not in (None, "") else "empty"
            found.append(f"{label}: {text(before)} → {text(after)}")
    return "; ".join(found)


def profit(order) -> int:
    return (order["sold_price"] or 0) - order["amount"] - (order["commission"] or 0)


def file_stamp(name: str, middle: str = "") -> str:
    """File name like rishabh-crm-25-12-26 (who, then the date as day-month-year)."""
    safe = "".join(ch if ch.isalnum() else "-" for ch in str(name).lower()).strip("-") or "hisab"
    return "-".join(part for part in (safe, middle, now().strftime("%d-%m-%y")) if part)
