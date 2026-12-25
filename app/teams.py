"""Teams: the owner's own shop is 'main'. Every other team has a separate database and folder."""
import secrets
from datetime import date, timedelta

from fastapi import Depends, Request

from . import config, db, security
from .util import FormError, now, today

FREE_UDHAAR = 5          # people in Udhaar on the free plan
PRICE = 9900             # paise, before GST
GST_PERCENT = 18
PLAN_DAYS = 30
FREE_ORDERS = 20         # new orders on the free plan in every 30 days
FREE_CYCLE_DAYS = 30
FREE_HISTORY_DAYS = 90   # the free plan shows only the last 90 days
COMPLIMENTARY = "2099-12-31"  # teams the owner creates himself never pay


class PlanRequired(FormError):
    """Raised when a paid feature is used on the free plan."""


def price() -> dict:
    gst = round(PRICE * GST_PERCENT / 100)
    return {"base": PRICE, "gst": gst, "total": PRICE + gst, "days": PLAN_DAYS, "percent": GST_PERCENT}


def plan(slug: str = None) -> dict:
    """Free / Pro / Expired for a team. The owner's own shop has everything."""
    slug = slug or config.team()
    if slug == "main":
        return {"owner": True, "paid": True, "free": False, "expired": False, "until": "", "label": "Owner"}
    team = get(slug)
    until = (team["plan_until"] or "") if team else ""
    paid = bool(until) and until >= today()
    return {"owner": False, "paid": paid, "free": not paid, "expired": bool(until) and not paid, "until": until,
            "label": "Pro" if paid else ("Expired" if until else "Free")}


def need_paid(feature: str):
    if not plan()["paid"]:
        raise PlanRequired(f"{feature} is only in the paid plan. Upgrade to use it.")


def udhaar_people() -> int:
    return db.one("SELECT COUNT(*) n FROM contacts WHERE created_by!=0")["n"]


def check_new_person():
    if not plan()["paid"] and udhaar_people() >= FREE_UDHAAR:
        raise PlanRequired(f"Free plan allows only {FREE_UDHAAR} people in Udhaar. Upgrade to add more.")


def check_udhaar_entry():
    """Over the limit (for example after the plan ended): download only, no new entries."""
    if not plan()["paid"] and udhaar_people() > FREE_UDHAAR:
        raise PlanRequired(f"You have more than {FREE_UDHAAR} people in Udhaar. Upgrade to add entries. "
                           "You can still download everything.")


def history_cutoff(download: bool = False) -> str:
    """Oldest date a free user can see ('' = everything). Pro sees all. After Pro ends, Excel/backup still give everything."""
    status = plan()
    if status["paid"] or (download and status["expired"]):
        return ""
    return (date.fromisoformat(today()) - timedelta(days=FREE_HISTORY_DAYS)).isoformat()


def _cycle_start() -> str:
    """The free order allowance renews every 30 days, counted from the day the shop was made."""
    team = get(config.team())
    made = date.fromisoformat((team["created_at"] if team else today())[:10])
    return (made + timedelta(days=((date.fromisoformat(today()) - made).days // FREE_CYCLE_DAYS) * FREE_CYCLE_DAYS)).isoformat()


def quota() -> dict:
    """Free plan orders used in this 30-day cycle. Deleting an order does not give the quota back."""
    start = _cycle_start()
    saved = db.one("SELECT value FROM meta WHERE key='quota_start'")
    used = db.one("SELECT value FROM meta WHERE key='quota_used'")
    count = int(used["value"]) if saved and saved["value"] == start and used else 0
    renews = (date.fromisoformat(start) + timedelta(days=FREE_CYCLE_DAYS)).isoformat()
    return {"used": count, "limit": FREE_ORDERS, "left": max(FREE_ORDERS - count, 0), "renews": renews, "start": start}


def check_new_orders(adding: int = 1):
    if plan()["paid"]:
        return
    q = quota()
    if q["used"] + adding > FREE_ORDERS:
        raise PlanRequired(f"Free plan allows {FREE_ORDERS} orders in 30 days ({q['used']} used). "
                           f"It renews on {q['renews']}. Upgrade to add more.")


def count_new_orders(con, adding: int = 1):
    """Writes the new total in the same transaction that saves the orders."""
    if plan()["paid"]:
        return
    q = quota()
    con.execute("INSERT OR REPLACE INTO meta VALUES('quota_start', ?)", (q["start"],))
    con.execute("INSERT OR REPLACE INTO meta VALUES('quota_used', ?)", (str(q["used"] + adding),))


def extend(slug: str, days: int = PLAN_DAYS) -> str:
    """Adds paid days after today or after the current end date, whichever is later."""
    with config.using("main"):
        row = db.one("SELECT plan_until FROM teams WHERE slug=?", slug)
        start = date.fromisoformat(today())
        if row and row["plan_until"]:
            start = max(start, date.fromisoformat(row["plan_until"]))
        until = (start + timedelta(days=days)).isoformat()
        db.run("UPDATE teams SET plan_until=? WHERE slug=?", until, slug)
    return until

TEAM_COOKIE = "hisab_team"
VIEW_COOKIE = "hisab_view"


def all_teams():
    with config.using("main"):
        return db.rows("SELECT * FROM teams ORDER BY created_at, slug")


def get(slug: str):
    if not config.SLUG.match(slug or ""):
        return None
    with config.using("main"):
        return db.one("SELECT * FROM teams WHERE slug=?", slug)


def login_slugs() -> list:
    return ["main"] + [t["slug"] for t in all_teams() if t["active"]]


def pick(cookies) -> tuple:
    """(team to work on, is the owner looking inside it). Only a real owner session makes 'looking' work."""
    view = cookies.get(VIEW_COOKIE, "")
    if get(view):
        return view, True
    team = get(cookies.get(TEAM_COOKIE, ""))
    if team and team["active"]:
        return team["slug"], False
    return "main", False


def username_taken(username: str) -> bool:
    for slug in ["main"] + [t["slug"] for t in all_teams()]:
        with config.using(slug):
            if db.one("SELECT 1 FROM users WHERE lower(username)=lower(?)", username):
                return True
    return False


def init_all():
    for team in all_teams():
        with config.using(team["slug"]):
            db.init()


def create(name: str, slug: str, username: str, boss_name: str, password: str, email: str = "",
           plan_until: str = COMPLIMENTARY):
    if not config.SLUG.match(slug) or slug == "main":
        raise FormError("Team code must be 2-20 small letters or numbers, like friend1")
    if get(slug):
        raise FormError("A team with this code already exists")
    if username_taken(username):
        raise FormError("This username is already used by someone")
    with config.using("main"):
        db.run("INSERT INTO teams(slug, name, created_at, plan_until, email) VALUES(?,?,?,?,?)",
               slug, name, now().isoformat(timespec="seconds"), plan_until or None, email)
    with config.using(slug):
        db.init()
        db.run("INSERT INTO users(username, name, password, role, email) VALUES(?,?,?,'boss',?)",
               username, boss_name, security.hash_password(password), email)


def email_taken(email: str) -> bool:
    for slug in ["main"] + [t["slug"] for t in all_teams()]:
        with config.using(slug):
            if db.one("SELECT 1 FROM users WHERE lower(email)=lower(?) AND email!=''", email):
                return True
    return False


def find_by_email(email: str):
    """(team slug, user row) of an active user with this e-mail, or None."""
    for slug in login_slugs():
        with config.using(slug):
            row = db.one("SELECT * FROM users WHERE lower(email)=lower(?) AND email!='' AND active=1", email)
        if row:
            return slug, row
    return None


def free_slug() -> str:
    while True:
        slug = "s" + secrets.token_hex(5)
        if not get(slug):
            return slug


def free_username(base: str) -> str:
    base = "".join(ch for ch in base.lower() if ch.isalnum()) or "shop"
    name, n = base, 1
    while username_taken(name):
        n += 1
        name = f"{base}{n}"
    return name


def signup(shop: str, boss_name: str, email: str, username: str, password: str) -> str:
    """Public signup: its own separate shop on the free plan. Returns the team code."""
    if email and email_taken(email):
        raise FormError("This e-mail already has an account. Please log in.")
    slug = free_slug()
    create(shop, slug, username, boss_name, password, email, plan_until=None)
    return slug


def stats(slug: str) -> dict:
    with config.using(slug):
        return {"orders": db.one("SELECT COUNT(*) n FROM orders")["n"],
                "users": db.one("SELECT COUNT(*) n FROM users")["n"],
                "boss": db.one("SELECT username FROM users WHERE role='boss' ORDER BY id")}


def paid_only(request: Request, user=Depends(security.current_user)):
    need_paid("Credit cards")
    return user


def give_free(slug: str, days: int, note: str = "") -> str:
    """Complimentary Pro days from the owner. Recorded in payments as a gift worth nothing."""
    until = extend(slug, days)
    with config.using("main"):
        db.run("INSERT INTO payments(order_id, slug, base, gst, status, kind, days, note, created_at, paid_at) "
               "VALUES(?,?,0,0,'gift','gift',?,?,?,?)",
               "gift-" + secrets.token_hex(6), slug, days, note[:120], now().isoformat(timespec="seconds"),
               now().isoformat(timespec="seconds"))
    return until


def next_invoice_no() -> str:
    year = now().year
    n = db.one("SELECT COUNT(*) n FROM payments WHERE invoice_no LIKE ?", f"HC-{year}-%")["n"]
    return f"HC-{year}-{n + 1:04d}"


def revenue() -> dict:
    """Money received through Razorpay, and who is on which plan. Gifts are not money."""
    with config.using("main"):
        paid = db.rows("SELECT * FROM payments WHERE kind='razorpay' AND status='paid' ORDER BY paid_at")
        gifts = db.rows("SELECT * FROM payments WHERE kind='gift' ORDER BY paid_at DESC")
        every = db.rows("SELECT p.*, t.name team FROM payments p LEFT JOIN teams t ON t.slug=p.slug "
                        "WHERE p.status IN ('paid','gift') ORDER BY p.paid_at DESC LIMIT 60")
    month = today()[:7]
    months: dict = {}
    for p in paid:
        row = months.setdefault(p["paid_at"][:7], {"month": p["paid_at"][:7], "count": 0, "base": 0, "gst": 0})
        row["count"] += 1
        row["base"] += p["base"]
        row["gst"] += p["gst"]
    total = lambda rows: sum(r["base"] + r["gst"] for r in rows)
    mine = [r for r in paid if r["paid_at"][:7] == month]
    plans = [plan(t["slug"]) for t in all_teams()]
    return {"total": total(paid), "base": sum(r["base"] for r in paid), "gst": sum(r["gst"] for r in paid),
            "count": len(paid), "month": total(mine), "month_count": len(mine), "gifts": len(gifts),
            "gift_days": sum(g["days"] or 0 for g in gifts),
            "months": sorted(months.values(), key=lambda r: r["month"], reverse=True)[:12],
            "recent": every, "paying": len({r["slug"] for r in paid}),
            "pro": sum(1 for p in plans if p["paid"]), "free": sum(1 for p in plans if p["free"]),
            "expired": sum(1 for p in plans if p["expired"]), "teams": len(plans)}
