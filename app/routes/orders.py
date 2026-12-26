import base64
import binascii
import hmac
import io
import json
import os
import re
import tempfile
import urllib.request
import zipfile
from datetime import datetime
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request

from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData

from .. import bills, config, db, teams, telegram
from ..period import Period
from ..security import boss_user, check_csrf, current_user, Forbidden
from ..util import FormError, changes, clean, note, inr, iso_date, log, need, nice_date, paise, profit, today
from ..web import go, page
from .khata import find_or_create_contact

router = APIRouter()
PLATFORMS = ["Flipkart", "Amazon", "Croma", "Vivo", "iQOO", "OnePlus"]
CATEGORIES = ("mobile", "laptop", "other")
DATE_COLUMN = {"ordered": ("expected_date", "Delivery date"), "stock": ("delivered_date", "Delivered date"),
               "sold": ("sold_date", "Sold date"), "cancelled": ("cancelled_date", "Cancelled date")}
LABELS = {"category": "Category", "gst": "GST", "model": "Model", "variant": "Variant", "platform": "Bought from",
          "order_ref": "Order ID", "amount": "Amount", "order_date": "Order date", "card_ref": "Card name",
          "card_last4": "Card last 4", "pay_type": "Payment mode", "order_mobile": "Order mobile",
          "order_email": "Mail ID", "card_status": "Card payment", "commission": "Commission",
          "commission_paid": "Commission given", "expected_date": "Delivery date", "notes": "Note",
          "serial": "IMEI / Serial", "serial2": "IMEI 2", "delivered_date": "Delivered on",
          "sold_price": "Selling rate", "sold_date": "Sold date"}
VIEWS = {
    "ordered": ("Pending delivery", "status='ordered'", "order_date"),
    "stock": ("Catalog / in stock", "status='delivered' AND sold_date IS NULL", "delivered_date"),
    "sold": ("Sold", "sold_date IS NOT NULL", "sold_date"),
    "cancelled": ("Cancelled", "status='cancelled'", "cancelled_date"),
}
SELECT = ("SELECT o.*, u.name AS added_by, c.name AS buyer, c.mobile AS buyer_mobile FROM orders o "
          "JOIN users u ON u.id=o.created_by LEFT JOIN contacts c ON c.id=o.buyer_id")


def own(user, column="o.created_by"):
    """SQL filter: staff only see their own entries."""
    return ("1=1", []) if user["boss"] else (f"{column}=?", [user["id"]])


def get_order(order_id: int, user: dict):
    where, args = own(user)
    order = db.one(f"{SELECT} WHERE o.id=? AND {where}", order_id, *args)
    if not order:
        raise Forbidden()
    return order


def title(order) -> str:
    return f"{order['model']} {order['variant'] or ''}".strip()


# ---------- Grabix: Flipkart orders, read by the Grabix program on the same server ----------
# Works only for the owner's own shop, only inside this server, and only with the secret key of both .env files.
FLIPKART_ID = re.compile(r"OD\d{10,24}")


def grabix_key() -> str:
    key = config.env("GRABIX_CRM_KEY").strip()
    return key if len(key) >= 24 else ""


def owner_only(user=Depends(current_user)):
    if not user["admin"]:
        raise Forbidden()
    return user


def grabix_only(request: Request):
    """Lets in only Grabix: the right key, from this server itself and not through the website."""
    sent, key = request.headers.get("x-grabix-key", ""), grabix_key()
    outside = request.headers.get("x-forwarded-for") or request.headers.get("x-real-ip")
    local = request.client and request.client.host in ("127.0.0.1", "::1", "testclient")
    if not key or outside or not local or not hmac.compare_digest(sent.encode(), key.encode()):
        raise Forbidden()


def owner() -> dict:
    row = db.one("SELECT id, name FROM users WHERE role='boss' ORDER BY id")
    if not row:
        raise Forbidden()
    return {**dict(row), "boss": True}


def by_flipkart_id(refs) -> dict:
    """{order ID: its rows in the CRM}"""
    found: dict = {}
    refs = [r for r in dict.fromkeys(str(r) for r in refs) if FLIPKART_ID.fullmatch(r)]
    for i in range(0, len(refs), 400):
        part = refs[i:i + 400]
        for o in db.rows(f"SELECT id, trim(order_ref) ref, status, sold_date, serial, category FROM orders "
                         f"WHERE trim(order_ref) IN ({','.join('?' * len(part))}) ORDER BY id", *part):
            found.setdefault(o["ref"], []).append(
                {"id": o["id"], "status": "sold" if o["sold_date"] else o["status"], "serial": o["serial"] or ""})
    return found


def waiting_refs() -> list:
    return [r["ref"] for r in db.rows("SELECT DISTINCT trim(order_ref) ref FROM orders WHERE status='ordered' "
                                      "AND order_ref LIKE '%OD%'") if FLIPKART_ID.fullmatch(r["ref"])]


def india_day(ms) -> str:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, config.TZ).date().isoformat() if ms else ""
    except (ValueError, TypeError, OverflowError, OSError):
        return ""


def read_payment(form) -> dict:
    """How the ticked Flipkart orders were paid: a saved card, another card, cash on delivery or no card."""
    choice, note_text = clean(form, "card_id"), clean(form, "note", 300)
    pay = {"card_id": None, "card_ref": "", "card_last4": "", "mode": clean(form, "pay_type", 10), "note": note_text}
    if choice == "cod":
        pay.update(mode="flat", note=" · ".join(t for t in ("Cash on delivery", note_text) if t))
    elif choice == "other":
        last4 = clean(form, "other_last4")
        if not re.fullmatch(r"[0-9]{4}", last4):
            raise FormError("Enter the last 4 digits of the card")
        pay.update(card_last4=last4, card_ref=need(form, "other_ref", "Card name"))
    elif choice:
        card = db.one("SELECT * FROM cards WHERE id=? AND active=1", int(choice)) if choice.isdecimal() else None
        if not card:
            raise FormError("Card not found")
        pay.update(card_id=card["id"], card_ref=card["ref_name"], card_last4=card["last4"])
    return pay


def add_flipkart(user, found, form) -> tuple:
    """Adds Flipkart orders as pending, one row for each piece. An order ID that is already here is left alone."""
    pay = read_payment(form)
    added = skipped = 0
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")  # two clicks at the same moment must not add an order twice
        for o in found[:300]:
            ref = str(o.get("ref") or "")
            if not FLIPKART_ID.fullmatch(ref):
                raise FormError("This is not a Flipkart order ID")
            if con.execute("SELECT 1 FROM orders WHERE trim(order_ref)=?", (ref,)).fetchone():
                skipped += 1
                continue
            for item in o.get("items") or []:
                pieces = min(max(int(item.get("qty") or 1), 1), 50)
                total = paise(item.get("amount"))
                for i in range(pieces):
                    data = {
                        "category": item.get("category") if item.get("category") in CATEGORIES else "other",
                        "gst": "with" if o.get("gst") else "without",
                        "model": str(item.get("model") or "Flipkart order").strip()[:200],
                        "variant": str(item.get("variant") or "").strip()[:200], "platform": "Flipkart", "order_ref": ref,
                        "amount": total // pieces + (total % pieces if i == 0 else 0),
                        "order_date": india_day(o.get("date")) or today(), "pay_type": pay["mode"] if pay["mode"] in ("flat", "emi") else "emi" if o.get("emi") else "flat",
                        "order_mobile": "", "order_email": "", "commission": 0,
                        "expected_date": india_day(o.get("expected")),
                        "notes": " · ".join(t for t in (pay["note"], f"Flipkart account: {str(o.get('account') or '')[:60]}") if t),
                        "card_id": pay["card_id"], "card_ref": pay["card_ref"], "card_last4": pay["card_last4"],
                        "card_status": "pending" if pay["card_last4"] else "na",
                        "commission_paid": 0, "created_by": user["id"], "created_at": today() + "T00:00:00"}
                    insert_units(con, user, data, FormData(), 1, "Added from Grabix")
            added += 1
    return added, skipped


def bill_serials(data: bytes, category: str) -> list:
    """IMEI / serial numbers printed in a Flipkart bill, after the words IMEI/Serial No."""
    from pypdf import PdfReader
    try:
        text = "\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(data)).pages)
    except Exception:  # a damaged or locked PDF is simply not readable
        return []
    found = []
    for part in re.split(r"IMEI\s*/\s*Serial\s*No", text, flags=re.I)[1:]:
        part = part.lstrip(" .:]")
        if category == "mobile":
            found += [n for n in re.findall(r"(?<!\d)\d{15}(?!\d)", part[:400]) if luhn(n)]
        else:
            line = part.split("\n")[0]
            found += [w for w in re.findall(r"[A-Z0-9]{6,30}", line) if re.search(r"\d", w)]
    return list(dict.fromkeys(found))


def luhn(number: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(number)):
        n = int(ch) * (2 if i % 2 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


@router.post("/grabix/state", dependencies=[Depends(grabix_only)])
async def grabix_state(request: Request):
    body = await request.json()
    with config.using("main"):
        return {"orders": by_flipkart_id(body.get("refs") or []), "waiting": waiting_refs(),
                "cards": [dict(c) for c in card_choices()]}


@router.post("/grabix/add", dependencies=[Depends(grabix_only)])
async def grabix_add(request: Request):
    body = await request.json()
    with config.using("main"):
        try:
            added, skipped = add_flipkart(owner(), body.get("orders") or [], body)
        except (FormError, ValueError, TypeError) as error:
            return {"ok": False, "error": str(error)}
    return {"ok": True, "added": added, "skipped": skipped}


@router.post("/grabix/delivered", dependencies=[Depends(grabix_only)])
async def grabix_delivered(request: Request):
    return await run_in_threadpool(deliver_flipkart, await request.json())


def deliver_flipkart(body: dict) -> dict:
    """Flipkart delivered this order: read the IMEI from its bill and move it to stock. If unsure, change nothing."""
    with config.using("main"):
        user, ref = owner(), str(body.get("ref") or "")
        items = db.rows(f"{SELECT} WHERE trim(o.order_ref)=? AND o.status='ordered' ORDER BY o.id", ref) \
            if FLIPKART_ID.fullmatch(ref) else []
        if not items:
            return {"ok": True, "done": 0}
        files = []
        for i, bill in enumerate((body.get("bills") or [])[:bills.MAX_PER_ORDER]):
            try:
                data = base64.b64decode(str(bill), validate=True)
            except (binascii.Error, ValueError):
                continue
            if bills.kind_of(data) == "pdf" and len(data) <= bills.MAX_BYTES:
                files.append(("pdf", f"{ref}-{i + 1}.pdf", data))
        wait = lambda why: {"ok": True, "done": 0, "wait": why, "id": items[0]["id"], "item": title(items[0])}
        if len({(o["category"], o["model"], o["variant"]) for o in items}) > 1:
            return wait("This order has different items, so type the IMEI / serial of each one")
        category = items[0]["category"]
        label = "IMEI" if category == "mobile" else "Serial number"
        where = {}
        for file in files:
            for number in bill_serials(file[2], category):
                where.setdefault(number, file)
        numbers = list(where)
        if len(items) == 1 and category == "mobile" and len(numbers) == 2:
            pairs = [(numbers[0], numbers[1])]
        elif numbers and len(numbers) == len(items):
            pairs = [(n, "") for n in numbers]
        elif not files:
            return wait("Flipkart has not given the bill yet")
        else:
            return wait(f"{label} is not on the bill" if not numbers else
                        f"The bill has {len(numbers)} numbers for {len(items)} item(s)")
        date = india_day(body.get("date")) or today()
        try:  # check every number before the first item is changed
            checked = [(read_serial({"serial": a}, "serial", category),
                        read_serial({"serial": b}, "serial", category, required=False)) for a, b in pairs]
        except FormError as error:
            return wait(str(error))
        for order, (serial, serial2) in zip(items, checked):
            mine = files if len(items) == 1 else [where[serial]]
            save_delivery(user, order, serial, serial2, date, mine, " by Grabix")
        return {"ok": True, "done": len(items), "item": title(items[0]), "serials": [s for s, _ in checked]}


def ask_grabix(refresh: bool) -> dict:
    """The Flipkart orders Grabix knows. Grabix runs on this server, so this never goes to the internet."""
    call = urllib.request.Request(config.env("GRABIX_URL", "http://127.0.0.1:8792").rstrip("/") + "/crm/list",
                                  data=json.dumps({"refresh": refresh}).encode(), method="POST",
                                  headers={"Content-Type": "application/json", "X-Grabix-Key": grabix_key()})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(call, timeout=170 if refresh else 15) as r:
            return json.loads(r.read())
    except (OSError, ValueError):
        return {"ok": False, "error": "Grabix did not answer. Check that it is running and that both .env files have the same GRABIX_CRM_KEY."}


@router.get("/orders/flipkart")
def flipkart(request: Request, user=Depends(owner_only)):
    if not grabix_key():
        raise FormError("Add GRABIX_CRM_KEY to .env first")
    data = ask_grabix(False)
    rows = data.get("rows") or []
    known = by_flipkart_id(r["ref"] for r in rows)
    for r in rows:
        r["crm"] = known.get(r["ref"], [])
        r["day"], r["expected_day"] = india_day(r.get("date")), india_day(r.get("expected"))
        r["total"] = paise(r.get("amount") or 0)
    at = datetime.fromtimestamp(data["at"] / 1000, config.TZ).strftime("%d %b, %I:%M %p") if data.get("at") else ""
    return page(request, "orders.html", orders=[], flipkart=True, view="", heading="Flipkart orders", cards=card_choices(),
                problem="" if data.get("ok") else data.get("error"), at=at, errors=data.get("errors") or [],
                ofd=[r for r in rows if r["stage"] == "ofd"], fresh=[r for r in rows if not r["crm"]])


@router.post("/orders/flipkart/check", dependencies=[Depends(check_csrf)])
def flipkart_check(user=Depends(owner_only)):
    data = ask_grabix(True)
    return go("/orders/flipkart", "Flipkart orders updated" if data.get("ok") else "", data.get("error") or "")


@router.post("/orders/flipkart/add", dependencies=[Depends(check_csrf)])
async def flipkart_add(request: Request, user=Depends(owner_only)):
    form = await request.form()
    wanted = set(form.getlist("ref"))
    if not wanted:
        raise FormError("Select at least one order")
    found = [r for r in (await run_in_threadpool(ask_grabix, False)).get("rows") or [] if r["ref"] in wanted]
    if not found:
        raise FormError("Press Check Flipkart now, then select the orders again")
    for r in found:
        for item in r.get("items") or []:
            item["category"] = form.get(f"cat_{r['ref']}") if len(r["items"]) == 1 and form.get(f"cat_{r['ref']}") else item.get("category")
    added, skipped = add_flipkart(user, found, form)
    return go("/orders?view=ordered", f"{added} Flipkart order(s) added" + (f", {skipped} were already here" if skipped else ""))


@router.get("/orders")
def listing(request: Request, view: str = "ordered", cat: str = "", q: str = "", by: str = "",
            gst: str = "", user=Depends(current_user)):
    view = view if view in VIEWS else "ordered"
    heading, condition, sort = VIEWS[view]
    where, args = own(user)
    sql = f"{SELECT} WHERE {condition} AND {where}"
    if cat in CATEGORIES:
        sql += " AND o.category=?"
        args.append(cat)
    gst = gst if gst in ("with", "without") else ""
    if gst:
        sql += " AND o.gst=?"
        args.append(gst)
    q = q.strip()
    if q:
        fields = ["model", "variant", "platform", "order_ref", "serial", "serial2", "card_ref",
                  "card_last4", "order_mobile", "order_email"]
        sql += " AND (" + " OR ".join(f"o.{f} LIKE ?" for f in fields) + " OR c.name LIKE ?)"
        args += [f"%{q}%"] * (len(fields) + 1)
    period = Period(request)
    if period.active:
        column = "order_date" if by == "order" else DATE_COLUMN[view][0]
        sql += f" AND o.{column} BETWEEN ? AND ?"
        args += [period.start, period.end]
    elif view in ("sold", "cancelled") and period.cutoff:  # free plan: history shows the last 90 days
        sql += f" AND o.{DATE_COLUMN[view][0]} >= ?"
        args.append(period.cutoff)
    found = db.rows(f"{sql} ORDER BY {sort} DESC, o.id DESC", *args)
    return page(request, "orders.html", orders=found, view=view, heading=heading, cat=cat, q=q, gst=gst,
                cards=card_choices(), period=period, by=by, grabix=user["admin"] and bool(grabix_key()), date_name=DATE_COLUMN[view][1],
                total=sum(o["amount"] for o in found),
                total_profit=sum(profit(o) for o in found) if view == "sold" else 0)


def form_page(request, order=None, cat="mobile"):
    user = request.state.user
    where, args = own(user, "created_by")
    used = lambda col: [r[0] for r in db.rows(
        f"SELECT DISTINCT {col} FROM orders WHERE {col}!='' AND {where} ORDER BY id DESC LIMIT 50", *args)]
    return page(request, "order_form.html", order=order,
                cat=order["category"] if order else cat,
                cards=db.rows("SELECT id, ref_name, last4, active FROM cards ORDER BY ref_name") if teams.plan()["paid"] else [],
                platforms=list(dict.fromkeys(PLATFORMS + used("platform") +
                                             ([order["platform"]] if order and order["platform"] else []))),
                mobiles=used("order_mobile"), emails=used("order_email"), models=used("model"))


@router.get("/orders/new")
def new(request: Request, cat: str = "mobile", user=Depends(current_user)):
    return form_page(request, cat=cat if cat in CATEGORIES else "mobile")


@router.get("/orders/{order_id}/edit")
def edit(request: Request, order_id: int, user=Depends(current_user)):
    return form_page(request, get_order(order_id, user))


def read_form(form) -> dict:
    category = form.get("category") if form.get("category") in CATEGORIES else "mobile"
    platform = clean(form, "platform")
    if platform == "__other__":
        platform = need(form, "platform_other", "Site / shop name")
    data = {
        "category": category,
        "gst": "with" if form.get("gst") == "with" else "without",
        "model": need(form, "model", "Model name"),
        "variant": clean(form, "variant"),
        "platform": platform,
        "order_ref": clean(form, "order_ref"),
        "amount": paise(form.get("amount")),
        "order_date": iso_date(form.get("order_date"), "Order date"),
        "pay_type": "emi" if form.get("pay_type") == "emi" else "flat",
        "order_mobile": clean(form, "order_mobile", 20),
        "order_email": clean(form, "order_email"),
        "commission": paise(form.get("commission"), "Commission", required=False),
        "expected_date": iso_date(form.get("expected_date"), "Delivery date", required=False),
        "notes": clean(form, "notes", 500),
        "card_id": None, "card_ref": "", "card_last4": "",
    }
    choice = clean(form, "card_id")
    if choice == "other":
        last4 = clean(form, "other_last4")
        if not re.fullmatch(r"\d{4}", last4):
            raise FormError("Enter the last 4 digits of the card")
        data.update(card_last4=last4, card_ref=need(form, "other_ref", "Card reference name"))
    elif choice.isdecimal():
        card = db.one("SELECT * FROM cards WHERE id=?", int(choice))
        if not card:
            raise FormError("Card not found")
        data.update(card_id=card["id"], card_ref=card["ref_name"], card_last4=card["last4"])
    has_card = bool(data["card_last4"])
    data["card_status"] = ("paid" if form.get("card_status") == "paid" else "pending") if has_card else "na"
    data["commission_paid"] = 1 if form.get("commission_paid") else 0
    return data


def insert_units(con, user, data, form, count, source=""):
    """Add `count` orders. Each one can have its own order ID, mobile, mail ID and card (rows copy_ref...)."""
    own_fields = {"order_ref": "copy_ref", "order_mobile": "copy_mobile", "order_email": "copy_email"}
    typed = {field: [str(v).strip()[:200] for v in form.getlist(name)] for field, name in own_fields.items()}
    row_cards = [str(v) for v in form.getlist("copy_card")]
    last4s, card_names = form.getlist("copy_last4"), form.getlist("copy_cardref")
    ids = []
    for i in range(count):
        row = dict(data)
        if count > 1:
            for field, values in typed.items():
                if values:  # an empty box stays empty, it is not copied from another unit
                    row[field] = values[i] if i < len(values) else ""
        choice = row_cards[i] if i < len(row_cards) else ""
        if count > 1 and choice == "none":
            row.update(card_id=None, card_ref="", card_last4="")
        elif count > 1 and choice.isdecimal():
            card = con.execute("SELECT * FROM cards WHERE id=?", (int(choice),)).fetchone()
            if not card:
                raise FormError("Card not found")
            row.update(card_id=card["id"], card_ref=card["ref_name"], card_last4=card["last4"])
        elif count > 1 and choice == "other":  # a card that is not saved: last 4 digits and a name
            last4 = str(last4s[i]).strip() if i < len(last4s) else ""
            name = str(card_names[i]).strip()[:60] if i < len(card_names) else ""
            if not re.fullmatch(r"\d{4}", last4) or not name:
                raise FormError(f"Unit {i + 1}: enter the last 4 digits and a name for the other card")
            row.update(card_id=None, card_ref=name, card_last4=last4)
        row["card_status"] = "na" if not row["card_last4"] else (
            data["card_status"] if row["card_last4"] == data["card_last4"] else "pending")
        new_id = con.execute(f"INSERT INTO orders({','.join(row)}) VALUES({','.join('?' * len(row))})",
                             list(row.values())).lastrowid
        ids.append(new_id)
        log(con, user, f"{source or 'Added order'}: {row['model']} {row['variant']} for {inr(row['amount'])}"
            + (f" (unit {i + 1} of {count})" if count > 1 and not source else "")
            + (f", order ID {row['order_ref']}" if row["order_ref"] else "")
            + (f", mobile {row['order_mobile']}" if row["order_mobile"] and count > 1 else "")
            + (f", card {row['card_ref']} {row['card_last4']}" if row["card_last4"] else "")
            , new_id)
    return ids


@router.post("/orders/new", dependencies=[Depends(check_csrf)])
async def create(request: Request, user=Depends(current_user)):
    form = await request.form()
    data = read_form(form)
    units = clean(form, "units") or "1"
    if not units.isdecimal() or not 1 <= int(units) <= 50:
        raise FormError("Units must be 1 to 50")
    teams.check_new_orders(int(units))
    data.update(created_by=user["id"], created_at=today() + "T00:00:00")
    with db.connect() as con:
        teams.count_new_orders(con, int(units))
        insert_units(con, user, data, form, int(units))
    return go("/orders?view=ordered", "Order saved" if units == "1" else f"{units} orders saved")


@router.post("/orders/{order_id}/edit", dependencies=[Depends(check_csrf)])
async def update(request: Request, order_id: int, user=Depends(current_user)):
    order = get_order(order_id, user)
    form = await request.form()
    data = read_form(form)
    if order["status"] == "delivered":  # IMEI, delivery and sale details can be corrected too
        data["serial"] = read_serial(form, "serial", data["category"], skip=order_id)
        second = read_serial(form, "serial2", "mobile", required=False, skip=order_id) \
            if data["category"] == "mobile" else ""
        data["serial2"] = "" if second == data["serial"] else second
        data["delivered_date"] = iso_date(form.get("delivered_date"), "Delivered date")
    pending = None
    if order["sold_date"]:
        data["sold_price"] = paise(form.get("sold_price"), "Selling rate")
        data["sold_date"] = iso_date(form.get("sold_date"), "Sold date")
        if data["sold_price"] != order["sold_price"]:  # keep the buyer's udhaar correct
            owed = db.one("SELECT COALESCE(SUM(amount),0) v FROM khata WHERE order_id=?", order_id)["v"]
            pending = max(data["sold_price"] - (order["sold_price"] - owed), 0)
    what = changes(order, data, LABELS)
    with db.connect() as con:
        con.execute(f"UPDATE orders SET {','.join(f'{k}=?' for k in data)} WHERE id=?",
                    [*data.values(), order_id])
        if pending is not None:
            con.execute("DELETE FROM khata WHERE order_id=?", (order_id,))
            if pending:
                con.execute("INSERT INTO khata(contact_id, kind, amount, entry_date, note, order_id, created_by) "
                            "VALUES(?,?,?,?,?,?,?)", (order["buyer_id"], "lene", pending, data["sold_date"],
                                                      f"Balance for {data['model']}", order_id, user["id"]))
        if what:
            log(con, user, f"Edited {title(order)}: {what}", order_id)
    return go(f"/orders/{order_id}", "Changes saved" if what else "Nothing was changed")


def card_choices():
    if not teams.plan()["paid"]:  # saved cards are a paid feature
        return []
    return db.rows("SELECT id, ref_name, last4 FROM cards WHERE active=1 ORDER BY ref_name")


def selected_stock(ids, user):
    ids = list(dict.fromkeys(int(i) for i in ids if str(i).isdecimal()))
    if not ids:
        raise FormError("Select at least one item")
    if len(ids) > 100:
        raise FormError("Select 100 items or fewer at a time")
    items = [get_order(i, user) for i in ids]
    if any(o["status"] != "delivered" or o["sold_date"] for o in items):
        raise FormError("Only items in stock can be sold")
    return items


def buyer_list(user):
    where, args = own(user, "created_by")
    return db.rows(f"SELECT name, mobile FROM contacts WHERE {where} ORDER BY name", *args)


def read_buyer(form):
    return (need(form, "buyer", "Customer / shopkeeper name"), clean(form, "buyer_mobile", 20),
            "shopkeeper" if form.get("buyer_kind") == "shopkeeper" else "customer",
            iso_date(form.get("sold_date") or today(), "Sold date"))


def needs_bill(con, order) -> bool:
    return order["gst"] == "with" and not con.execute(
        "SELECT 1 FROM bills WHERE order_id=?", (order["id"],)).fetchone()


def sell(con, user, order, buyer_id, name, price, received, date):
    if needs_bill(con, order):
        raise FormError(f"Upload the GST bill of {title(order)} before selling it")
    changed = con.execute("UPDATE orders SET buyer_id=?, sold_price=?, sold_date=?, sold_by=? "
                          "WHERE id=? AND sold_date IS NULL", (buyer_id, price, date, user["id"], order["id"]))
    if not changed.rowcount:
        raise FormError(f"{title(order)} is already sold")
    if price > received:
        con.execute("INSERT INTO khata(contact_id, kind, amount, entry_date, note, order_id, created_by) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (buyer_id, "lene", price - received, date, f"Balance for {title(order)}", order["id"], user["id"]))
    log(con, user, f"Sold: {title(order)} to {name} for {inr(price)}"
        + (f" ({inr(price - received)} pending)" if price > received else ""), order["id"])


@router.get("/orders/bulk-sell")
def bulk_page(request: Request, user=Depends(current_user)):
    items = selected_stock(request.query_params.getlist("id"), user)
    with db.connect() as con:
        missing = [o for o in items if needs_bill(con, o)]
    return page(request, "bulk_sell.html", items=items, contacts=buyer_list(user), missing=missing)


@router.post("/orders/bulk-sell", dependencies=[Depends(check_csrf)])
async def bulk_sell(request: Request, user=Depends(current_user)):
    form = await request.form()
    items = selected_stock(form.getlist("id"), user)
    name, mobile, kind, date = read_buyer(form)
    prices = [paise(form.get(f"price_{o['id']}"), f"Rate of {title(o)}") for o in items]
    total = sum(prices)
    left = paise(form.get("received"), "Amount received") if clean(form, "received") else total
    if left > total:
        raise FormError("Amount received cannot be more than the total")
    pending = total - left
    with db.connect() as con:
        buyer = find_or_create_contact(con, name, mobile, kind, user)
        for order, price in zip(items, prices):  # money received is set against items in order
            received = min(price, left)
            left -= received
            sell(con, user, order, buyer, name, price, received, date)
    return go("/orders?view=sold", f"{len(items)} item(s) sold to {name}"
              + (f". {inr(pending)} added to udhaar." if pending else ""))


@router.post("/orders/{order_id}/duplicate", dependencies=[Depends(check_csrf)])
async def duplicate(request: Request, order_id: int, user=Depends(current_user)):
    order = get_order(order_id, user)
    form = await request.form()
    copies = clean(form, "copies")
    if not copies.isdecimal() or not 1 <= int(copies) <= 50:
        raise FormError("Number of copies must be 1 to 50")
    fields = ["category", "gst", "model", "variant", "platform", "order_ref", "amount", "order_date", "card_id",
              "card_ref", "card_last4", "pay_type", "order_mobile", "order_email", "commission",
              "expected_date", "notes"]
    data = {f: order[f] for f in fields}
    choice = str(form.get("card_id", "same"))
    if choice == "":
        data.update(card_id=None, card_ref="", card_last4="")
    elif choice.isdecimal():
        card = db.one("SELECT * FROM cards WHERE id=?", int(choice))
        if not card:
            raise FormError("Card not found")
        data.update(card_id=card["id"], card_ref=card["ref_name"], card_last4=card["last4"])
    if form.get("pay_type") in ("flat", "emi"):
        data["pay_type"] = form.get("pay_type")
    if clean(form, "amount"):
        data["amount"] = paise(form.get("amount"))
    data.update(card_status="pending" if data["card_last4"] else "na", created_by=user["id"],
                created_at=today() + "T00:00:00")
    # one row per copy: its own order ID, mobile, mail ID and (if wanted) card
    own_fields = {"order_ref": "copy_ref", "order_mobile": "copy_mobile", "order_email": "copy_email"}
    typed = {field: [str(v).strip()[:200] for v in form.getlist(name)] for field, name in own_fields.items()}
    row_cards = [str(v) for v in form.getlist("copy_card")]
    teams.check_new_orders(int(copies))
    with db.connect() as con:
        teams.count_new_orders(con, int(copies))
        for i in range(int(copies)):
            row = dict(data)
            for field, values in typed.items():
                if values:  # an empty box stays empty, it is not copied from the first order
                    row[field] = values[i] if i < len(values) else ""
            choice = row_cards[i] if i < len(row_cards) else ""
            if choice == "none":
                row.update(card_id=None, card_ref="", card_last4="")
            elif choice.isdecimal():
                card = con.execute("SELECT * FROM cards WHERE id=?", (int(choice),)).fetchone()
                if not card:
                    raise FormError("Card not found")
                row.update(card_id=card["id"], card_ref=card["ref_name"], card_last4=card["last4"])
            row["card_status"] = "pending" if row["card_last4"] else "na"
            new_id = con.execute(f"INSERT INTO orders({','.join(row)}) VALUES({','.join('?' * len(row))})",
                                 list(row.values())).lastrowid
            log(con, user, f"Added as copy of order #{order_id}: {title(order)} for {inr(row['amount'])}"
                + (f", order ID {row['order_ref']}" if row["order_ref"] else "")
                + (f", mobile {row['order_mobile']}" if row["order_mobile"] else "")
                + (f", mail {row['order_email']}" if row["order_email"] else ""), new_id)
    return go("/orders?view=ordered", f"{copies} copy(s) added to pending")


@router.get("/orders/{order_id}")
def detail(request: Request, order_id: int, user=Depends(current_user)):
    order = get_order(order_id, user)
    history = db.rows("SELECT a.*, u.name AS by_name FROM activity a JOIN users u ON u.id=a.user_id "
                      "WHERE a.order_id=? ORDER BY a.id DESC", order_id)
    return page(request, "order.html", o=order, contacts=buyer_list(user), cards=card_choices(),
                bills=bills.of(order_id), history=history)


def read_serial(form, name, category, required=True, skip=0) -> str:
    value = re.sub(r"[\s-]", "", clean(form, name, 60)).upper()
    label = {"mobile": "IMEI", "laptop": "Serial number"}.get(category, "IMEI / Serial number")
    if not value:
        if required:
            raise FormError(f"{label} is required")
        return ""
    if category == "mobile" and not re.fullmatch(r"\d{15}", value):
        raise FormError("IMEI must be exactly 15 digits")
    if db.one("SELECT 1 FROM orders WHERE status='delivered' AND id!=? AND (serial=? OR serial2=?)",
              skip, value, value):
        raise FormError(f"{label} {value} is already saved on another item")
    return value


def save_delivery(user, order, serial, serial2, date, files, how=""):
    """Moves a pending order to stock. Used by the Delivered button and by Grabix."""
    with db.connect() as con:
        changed = con.execute("UPDATE orders SET status='delivered', delivered_date=?, delivered_by=?, serial=?, serial2=? "
                              "WHERE id=? AND status='ordered'", (date, user["id"], serial, serial2, order["id"]))
        if not changed.rowcount:
            raise FormError("This order is not pending")
        log(con, user, f"Delivered{how}: {title(order)} ({serial})", order["id"])
        if files:
            bills.save(con, user, order["id"], files)
            log(con, user, f"Uploaded {len(files)} bill file(s) for {title(order)}", order["id"])
    label = {"mobile": "IMEI", "laptop": "Serial no"}.get(order["category"], "IMEI / Serial")
    card = f"{order['card_ref']} •••• {order['card_last4']}" if order["card_last4"] else "No card"
    telegram.send_later(
        f"📦 Delivered\n{title(order)}\n{label}: {serial}" + (f"\nIMEI 2: {serial2}" if serial2 else "")
        + f"\nAmount: {inr(order['amount'])}\nPlatform: {order['platform'] or '-'}\nCard: {card}"
        + f"\nDate: {nice_date(date)}\nBy: {user['name']}{how and ' (Grabix)'}")


@router.post("/orders/{order_id}/delivered", dependencies=[Depends(check_csrf)])
async def delivered(request: Request, order_id: int, user=Depends(current_user)):
    order = get_order(order_id, user)
    if order["status"] != "ordered":
        raise FormError("This order is not pending")
    form = await request.form()
    serial = read_serial(form, "serial", order["category"])
    serial2 = read_serial(form, "serial2", "mobile", required=False) if order["category"] == "mobile" else ""
    if serial2 == serial:
        serial2 = ""
    date = iso_date(form.get("delivered_date") or today(), "Delivered date")
    save_delivery(user, order, serial, serial2, date, await bills.read_uploads(form))
    return go(f"/orders/{order_id}", "Marked as delivered. It is now in the catalog.")


@router.post("/orders/{order_id}/cancel", dependencies=[Depends(check_csrf)])
def cancel(order_id: int, user=Depends(current_user)):
    order = get_order(order_id, user)
    if order["status"] != "ordered":
        raise FormError("Only a pending order can be cancelled")
    with db.connect() as con:
        con.execute("UPDATE orders SET status='cancelled', cancelled_date=? WHERE id=?", (today(), order_id))
        log(con, user, f"Cancelled: {title(order)}", order_id)
    return go("/orders?view=cancelled", "Order moved to cancelled list")


@router.post("/orders/{order_id}/restore", dependencies=[Depends(check_csrf)])
def restore(order_id: int, user=Depends(current_user)):
    """Undo a wrong 'delivered' or 'cancelled' click."""
    order = get_order(order_id, user)
    if order["sold_date"]:
        raise FormError("Undo the sale first")
    with db.connect() as con:
        con.execute("UPDATE orders SET status='ordered', delivered_date=NULL, delivered_by=NULL, serial=NULL, "
                    "serial2=NULL, cancelled_date=NULL WHERE id=?", (order_id,))
        log(con, user, f"Moved back to pending: {title(order)}"
            + (f" (IMEI / serial {order['serial']} removed)" if order["serial"] else ""), order_id)
    return go(f"/orders/{order_id}", "Moved back to pending")


@router.post("/orders/{order_id}/sold", dependencies=[Depends(check_csrf)])
async def sold(request: Request, order_id: int, user=Depends(current_user)):
    order = get_order(order_id, user)
    if order["status"] != "delivered" or order["sold_date"]:
        raise FormError("Only an item in stock can be sold")
    form = await request.form()
    name, mobile, kind, date = read_buyer(form)
    price = paise(form.get("price"), "Selling rate")
    received = paise(form.get("received"), "Amount received") if clean(form, "received") else price
    if received > price:
        raise FormError("Amount received cannot be more than the selling rate")
    files = await bills.read_uploads(form)
    with db.connect() as con:
        buyer = find_or_create_contact(con, name, mobile, kind, user)
        if needs_bill(con, order) and not files:
            raise FormError("This is a GST item. Upload its bill to mark it sold.")
        if files:
            bills.save(con, user, order_id, files)
            log(con, user, f"Uploaded {len(files)} bill file(s) for {title(order)}", order_id)
        sell(con, user, order, buyer, name, price, received, date)
    return go(f"/orders/{order_id}", "Sale saved" + (f". {inr(price - received)} added to udhaar." if price > received else ""))


@router.post("/orders/{order_id}/unsell", dependencies=[Depends(check_csrf)])
def unsell(order_id: int, user=Depends(current_user)):
    order = get_order(order_id, user)
    with db.connect() as con:
        con.execute("UPDATE orders SET buyer_id=NULL, sold_price=NULL, sold_date=NULL, sold_by=NULL WHERE id=?",
                    (order_id,))
        con.execute("DELETE FROM khata WHERE order_id=?", (order_id,))
        log(con, user, f"Sale removed: {title(order)} (was {inr(order['sold_price'])} to {order['buyer']})", order_id)
    return go(f"/orders/{order_id}", "Sale removed, item is back in stock")


@router.post("/orders/{order_id}/toggle/{field}", dependencies=[Depends(check_csrf)])
def toggle(order_id: int, field: str, user=Depends(boss_user)):
    order = get_order(order_id, user)
    with db.connect() as con:
        if field == "card" and order["card_status"] != "na":
            value = "pending" if order["card_status"] == "paid" else "paid"
            con.execute("UPDATE orders SET card_status=? WHERE id=?", (value, order_id))
            log(con, user, f"Card payment of {title(order)} set to {value}", order_id)
        elif field == "commission":
            value = 0 if order["commission_paid"] else 1
            con.execute("UPDATE orders SET commission_paid=? WHERE id=?", (value, order_id))
            log(con, user, f"Commission of {title(order)} set to {'given' if value else 'not given'}", order_id)
    return go(f"/orders/{order_id}", "Updated")


def remove_orders(user, order_ids) -> int:
    """Delete orders with their udhaar entries and bill files; every one is written to the activity log."""
    found = [get_order(i, user) for i in order_ids]
    files = [b for o in found for b in bills.of(o["id"])]
    with db.connect() as con:
        for order in found:
            oid = order["id"]
            con.execute("DELETE FROM orders WHERE id=?", (oid,))
            con.execute("DELETE FROM khata WHERE order_id=?", (oid,))
            con.execute("DELETE FROM bills WHERE order_id=?", (oid,))
            log(con, user, f"Deleted order #{oid}: {title(order)}, {inr(order['amount'])}, "
                           f"order ID {order['order_ref'] or '-'}, IMEI / serial {order['serial'] or '-'}", oid)
    for item in files:
        bills.remove_file(item["stored"])
    return len(found)


def back_to(form) -> str:
    view = str(form.get("back") or "")
    return f"/orders?view={view}" if view in ("ordered", "stock", "sold", "cancelled") else "/orders"


@router.post("/orders/bulk-delete", dependencies=[Depends(check_csrf)])
async def bulk_delete(request: Request, user=Depends(boss_user)):
    form = await request.form()
    ids = list(dict.fromkeys(int(v) for v in form.getlist("id") if str(v).isdecimal()))
    if not ids:
        raise FormError("Select at least one order")
    count = remove_orders(user, ids)
    return go(back_to(form), f"{count} order(s) deleted")


@router.post("/orders/{order_id}/delete", dependencies=[Depends(check_csrf)])
async def delete(request: Request, order_id: int, user=Depends(boss_user)):
    remove_orders(user, [order_id])
    return go(back_to(await request.form()), "Order deleted")


@router.post("/orders/{order_id}/bill", dependencies=[Depends(check_csrf)])
async def upload_bill(request: Request, order_id: int, user=Depends(current_user)):
    order = get_order(order_id, user)
    files = await bills.read_uploads(await request.form())
    if not files:
        raise FormError("Choose a bill photo or PDF")
    with db.connect() as con:
        bills.save(con, user, order_id, files)
        log(con, user, f"Uploaded {len(files)} bill file(s) for {title(order)}", order_id)
    return go(f"/orders/{order_id}", "Bill saved")


def get_bill(bill_id: int, user: dict):
    row = db.one("SELECT * FROM bills WHERE id=?", bill_id)
    if not row:
        raise Forbidden()
    return row, get_order(row["order_id"], user)  # staff only reach their own orders


def found_bills(request: Request, q: str, gst: str):
    period = Period(request)
    sql = ("SELECT b.*, o.model, o.variant, o.serial, o.order_ref, o.gst, o.delivered_date, u.name AS by_name "
           "FROM bills b JOIN orders o ON o.id=b.order_id JOIN users u ON u.id=b.uploaded_by "
           "WHERE substr(b.at,1,10) BETWEEN ? AND ?")
    args = [period.start, period.end]
    if gst == "with":
        sql += " AND o.gst='with'"
    q = q.strip()
    if q:
        sql += " AND (o.model LIKE ? OR o.serial LIKE ? OR o.order_ref LIKE ?)"
        args += [f"%{q}%"] * 3
    return period, db.rows(sql + " ORDER BY b.id DESC", *args)


@router.get("/bills")
def bill_list(request: Request, q: str = "", gst: str = "", user=Depends(boss_user)):
    period, found = found_bills(request, q, gst)
    keep = {k: v for k, v in (("q", q), ("gst", gst)) if v} | period.params
    return page(request, "bills.html", bills=found, q=q, gst=gst, period=period,
                zip_link="/bills.zip" + ("?" + urlencode(keep) if keep else ""))


@router.get("/bills.zip")
def download_bills(request: Request, q: str = "", gst: str = "", user=Depends(boss_user)):
    _, found = found_bills(request, q, gst)
    found = [b for b in found if (bills.folder() / b["stored"]).exists()]
    if not found:
        raise FormError("No bill files to download")
    handle, path = tempfile.mkstemp(suffix=".zip")
    os.close(handle)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as archive:  # photos and PDFs are already compressed
        for b in found:
            words = [b["delivered_date"] or b["at"][:10], b["model"], b["variant"], b["serial"], str(b["id"])]
            name = "_".join(re.sub(r"[^A-Za-z0-9-]+", "-", w).strip("-") for w in words if w)
            archive.write(bills.folder() / b["stored"], f"{name}.{b['stored'].rsplit('.', 1)[1]}")
    note(user, f"Downloaded {len(found)} bill file(s)")
    return FileResponse(path, media_type="application/zip", filename=f"bills-{today()}.zip",
                        background=BackgroundTask(os.unlink, path))


@router.get("/bills/{bill_id}")
def show_bill(bill_id: int, download: str = "", user=Depends(current_user)):
    row, _ = get_bill(bill_id, user)
    path = bills.folder() / row["stored"]
    if not path.exists():
        raise Forbidden()
    kind = row["stored"].rsplit(".", 1)[1]
    return FileResponse(path, media_type=bills.TYPES[kind], filename=f"bill-{row['order_id']}-{row['id']}.{kind}",
                        content_disposition_type="attachment" if download else "inline")


@router.post("/bills/{bill_id}/delete", dependencies=[Depends(check_csrf)])
def delete_bill(bill_id: int, user=Depends(boss_user)):
    row, order = get_bill(bill_id, user)
    with db.connect() as con:
        con.execute("DELETE FROM bills WHERE id=?", (bill_id,))
        log(con, user, f"Deleted a bill file of {title(order)}", order["id"])
    bills.remove_file(row["stored"])
    return go(f"/orders/{order['id']}", "Bill deleted")
