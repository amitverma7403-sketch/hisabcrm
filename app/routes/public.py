"""Pages anyone can open (landing, signup, Google login, privacy, terms) and the paid plan (billing)."""
import hashlib
import hmac
import json
import secrets
import urllib.parse
import urllib.request
import base64

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from .. import config, db, security, teams
from ..security import boss_user, check_csrf
from ..util import FormError, clean, now
from ..web import go, page
from .account import start_session

router = APIRouter()
OAUTH_COOKIE = "hisab_oauth"
GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GOOGLE_INFO = "https://openidconnect.googleapis.com/v1/userinfo"
RAZORPAY_ORDERS = "https://api.razorpay.com/v1/orders"


def site_url(request: Request) -> str:
    return (config.env("SITE_URL") or str(request.base_url)).rstrip("/")


def google_ready() -> bool:
    return bool(config.env("GOOGLE_CLIENT_ID") and config.env("GOOGLE_CLIENT_SECRET"))


def razorpay_ready() -> bool:
    return bool(config.env("RAZORPAY_KEY_ID") and config.env("RAZORPAY_KEY_SECRET"))


def landing(request: Request):
    return page(request, "landing.html", user=None, google=google_ready(), price=teams.price(), free=teams.FREE_UDHAAR,
                orders=teams.FREE_ORDERS, history=teams.FREE_HISTORY_DAYS)


@router.get("/privacy")
def privacy(request: Request):
    return page(request, "legal.html", which="privacy")


@router.get("/terms")
def terms(request: Request):
    return page(request, "legal.html", which="terms")


@router.get("/signup")
def signup_page():
    return go("/login")  # accounts are made only with Google sign in


@router.post("/human")
async def human(request: Request):
    """The page sends what it saw of the visitor (mouse, touch, keys, time). Real people get a one-time pass."""
    ip = security.client_ip(request)
    try:
        stats = await request.json()
    except ValueError:
        stats = {}
    if not isinstance(stats, dict) or not security.looks_human(stats):
        security.strike(ip, "Failed the real-user check", limit=6)
        return JSONResponse({"error": "Please move the mouse or touch the screen for a moment and try again."}, status_code=400)
    return {"token": security.human_token(ip)}


# ---------- Google login ----------
def google_profile(code: str, redirect: str) -> dict:
    """Trades the code Google sent for the person's verified e-mail and name."""
    body = urllib.parse.urlencode({"code": code, "client_id": config.env("GOOGLE_CLIENT_ID"),
                                   "client_secret": config.env("GOOGLE_CLIENT_SECRET"),
                                   "redirect_uri": redirect, "grant_type": "authorization_code"}).encode()
    with urllib.request.urlopen(urllib.request.Request(GOOGLE_TOKEN, data=body), timeout=20) as response:
        token = json.load(response)["access_token"]
    request = urllib.request.Request(GOOGLE_INFO, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.load(response)


@router.post("/auth/google/start")
async def google_start(request: Request):
    if not google_ready():
        return go("/login", err="Google login is not set up yet")
    form = await request.form()
    ip = security.client_ip(request)
    if form.get("website") or not security.human_ok(str(form.get("human") or ""), ip):
        security.strike(ip, "Bot-like Google sign-in", limit=6)  # a bot fills the hidden box or skips the check
        return go("/login", err="Could not check that you are a real person. Please try again.")
    state = secrets.token_urlsafe(16)
    query = urllib.parse.urlencode({
        "client_id": config.env("GOOGLE_CLIENT_ID"), "redirect_uri": site_url(request) + "/auth/google/callback",
        "response_type": "code", "scope": "openid email profile", "state": state, "prompt": "select_account"})
    response = go(f"{GOOGLE_AUTH}?{query}")
    response.set_cookie(OAUTH_COOKIE, state, max_age=600, httponly=True, samesite="lax",
                        secure=request.url.scheme == "https")
    return response


@router.get("/auth/google/callback")
def google_back(request: Request, code: str = "", state: str = ""):
    expected = request.cookies.get(OAUTH_COOKIE, "")
    if not code or not expected or not hmac.compare_digest(state, expected):
        security.strike(security.client_ip(request), "Bad Google sign-in return", limit=10)
        return go("/login", err="Google login failed. Please try again.")
    try:
        info = google_profile(code, site_url(request) + "/auth/google/callback")
    except Exception:
        return go("/login", err="Google login failed. Please try again.")
    email = str(info.get("email") or "").lower()
    if not email or not info.get("email_verified"):
        return go("/login", err="Google did not give a verified e-mail")
    found = teams.find_by_email(email)
    if found:
        slug, row = found
        response = start_session(request, slug, row)
    else:  # first time: a new free shop
        key = ("newshop", security.client_ip(request))
        if security.too_many_attempts(key):
            return go("/login", err="Too many new shops from this connection. Please wait 15 minutes.")
        security.failed_attempt(key)
        name = str(info.get("name") or email.split("@")[0])[:60]
        username = teams.free_username(email.split("@")[0])
        slug = teams.signup(f"{name}'s shop"[:80], name, email, username, secrets.token_urlsafe(24))
        with config.using(slug):
            row = db.one("SELECT * FROM users WHERE username=?", username)
        response = start_session(request, slug, row, "Welcome! Your free shop is ready.")
    response.delete_cookie(OAUTH_COOKIE)
    return response


# ---------- paid plan ----------
@router.get("/billing")
def billing_page(request: Request, user=Depends(boss_user)):
    slug = config.team()
    with config.using("main"):
        paid = db.rows("SELECT * FROM payments WHERE slug=? AND kind='razorpay' AND status='paid' ORDER BY paid_at DESC LIMIT 12", slug)
    return page(request, "billing.html", price=teams.price(), free=teams.FREE_UDHAAR, payments=paid,
                ready=razorpay_ready(), orders=teams.FREE_ORDERS, history=teams.FREE_HISTORY_DAYS)


def razorpay_order(amount: int, receipt: str, notes: dict) -> dict:
    auth = base64.b64encode(f"{config.env('RAZORPAY_KEY_ID')}:{config.env('RAZORPAY_KEY_SECRET')}".encode()).decode()
    body = json.dumps({"amount": amount, "currency": "INR", "receipt": receipt, "notes": notes}).encode()
    request = urllib.request.Request(RAZORPAY_ORDERS, data=body, headers={
        "Content-Type": "application/json", "Authorization": f"Basic {auth}"})
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.load(response)


@router.post("/billing/order", dependencies=[Depends(check_csrf)])
def billing_order(user=Depends(boss_user)):
    if config.team() == "main":
        return JSONResponse({"error": "Your own shop does not need a plan"}, status_code=400)
    if not razorpay_ready():
        return JSONResponse({"error": "Payments are not set up yet"}, status_code=400)
    cost, slug = teams.price(), config.team()
    try:
        order = razorpay_order(cost["total"], f"{slug}-{int(now().timestamp())}", {"team": slug})
    except Exception:
        return JSONResponse({"error": "Could not start the payment. Try again."}, status_code=502)
    with config.using("main"):
        db.run("INSERT INTO payments(order_id, slug, base, gst, created_at) VALUES(?,?,?,?,?)",
               order["id"], slug, cost["base"], cost["gst"], now().isoformat(timespec="seconds"))
    return {"order_id": order["id"], "amount": cost["total"], "key": config.env("RAZORPAY_KEY_ID"),
            "name": "Hisab CRM Pro", "email": user.get("email") or ""}


def signature_ok(message: bytes, signature: str, secret: str) -> bool:
    good = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    return bool(secret) and hmac.compare_digest(good, signature or "")


def apply_payment(order_id: str, payment_id: str) -> str:
    """Marks a payment as paid and adds the days, once. Returns the team code ('' when unknown)."""
    with config.using("main"):
        row = db.one("SELECT * FROM payments WHERE order_id=?", order_id)
        if not row:
            return ""
        if row["status"] != "paid":
            db.run("UPDATE payments SET status='paid', payment_id=?, paid_at=?, invoice_no=?, days=? WHERE order_id=?",
                   payment_id, now().isoformat(timespec="seconds"), teams.next_invoice_no(), teams.PLAN_DAYS, order_id)
            teams.extend(row["slug"])
    return row["slug"]


@router.post("/billing/verify", dependencies=[Depends(check_csrf)])
async def billing_verify(request: Request, user=Depends(boss_user)):
    form = await request.form()
    order_id, payment_id = clean(form, "razorpay_order_id"), clean(form, "razorpay_payment_id")
    if not signature_ok(f"{order_id}|{payment_id}".encode(), clean(form, "razorpay_signature"),
                        config.env("RAZORPAY_KEY_SECRET")):
        return JSONResponse({"error": "Payment could not be verified. If money was cut, it will be added soon."},
                            status_code=400)
    mine = config.team()
    with config.using("main"):
        row = db.one("SELECT slug FROM payments WHERE order_id=?", order_id)
    if not row or row["slug"] != mine:
        return JSONResponse({"error": "This payment is not for your shop"}, status_code=400)
    apply_payment(order_id, payment_id)
    return {"ok": True}


@router.post("/razorpay/webhook")
async def razorpay_webhook(request: Request):
    """Razorpay tells us even when the customer closed the tab after paying."""
    body = await request.body()
    if not signature_ok(body, request.headers.get("x-razorpay-signature", ""), config.env("RAZORPAY_WEBHOOK_SECRET")):
        return JSONResponse({"error": "bad signature"}, status_code=400)
    event = json.loads(body or b"{}")
    payment = ((event.get("payload") or {}).get("payment") or {}).get("entity") or {}
    if event.get("event") in ("payment.captured", "order.paid") and payment.get("order_id"):
        apply_payment(payment["order_id"], payment.get("id", ""))
    return {"ok": True}


def show_invoice(request: Request, order_id: str, only_slug: str | None):
    with config.using("main"):
        row = db.one("SELECT * FROM payments WHERE order_id=? AND kind='razorpay' AND status='paid'", order_id)
        team = db.one("SELECT * FROM teams WHERE slug=?", row["slug"]) if row else None
    if not row or not team or (only_slug and row["slug"] != only_slug):
        raise FormError("Invoice not found")
    if not row["invoice_no"]:  # paid before invoices existed
        with config.using("main"):
            row = {**dict(row), "invoice_no": teams.next_invoice_no()}
            db.run("UPDATE payments SET invoice_no=? WHERE order_id=?", row["invoice_no"], order_id)
    seller = {"name": config.env("BUSINESS_NAME") or "Hisab CRM", "gstin": config.env("BUSINESS_GSTIN"),
              "address": config.env("BUSINESS_ADDRESS")}
    return page(request, "invoice.html", pay=row, buyer=team, seller=seller, percent=teams.GST_PERCENT)


@router.get("/billing/invoice/{order_id}")
def my_invoice(request: Request, order_id: str, user=Depends(boss_user)):
    return show_invoice(request, order_id, config.team())
