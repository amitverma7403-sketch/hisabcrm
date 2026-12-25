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


def order_limit() -> int:
    value = config.env("FREE_ORDERS_PER_MONTH", "0")
    return int(value) if value.isdecimal() else 0


def check_new_orders(adding: int = 1):
    limit = order_limit()
    if not limit or plan()["paid"]:
        return
    used = db.one("SELECT COUNT(*) n FROM orders WHERE order_date>=?", today()[:8] + "01")["n"]
    if used + adding > limit:
        raise PlanRequired(f"Free plan allows {limit} orders a month ({used} used). Upgrade to add more. "
                           "You can still download everything.")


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
