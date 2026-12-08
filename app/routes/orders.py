import re

from fastapi import APIRouter, Depends, Request

from .. import db, telegram
from ..security import boss_user, check_csrf, current_user, Forbidden
from ..util import FormError, clean, inr, iso_date, log, need, nice_date, paise, profit, today
from ..web import go, page
from .khata import find_or_create_contact

router = APIRouter()
PLATFORMS = ["Flipkart", "Amazon", "Croma", "Vivo", "iQOO", "OnePlus"]
CATEGORIES = ("mobile", "laptop", "other")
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


@router.get("/orders")
def listing(request: Request, view: str = "ordered", cat: str = "", q: str = "", user=Depends(current_user)):
    view = view if view in VIEWS else "ordered"
    heading, condition, sort = VIEWS[view]
    where, args = own(user)
    sql = f"{SELECT} WHERE {condition} AND {where}"
    if cat in CATEGORIES:
        sql += " AND o.category=?"
        args.append(cat)
    q = q.strip()
    if q:
        fields = ["model", "variant", "platform", "order_ref", "serial", "serial2", "card_ref",
                  "card_last4", "order_mobile", "order_email"]
        sql += " AND (" + " OR ".join(f"o.{f} LIKE ?" for f in fields) + " OR c.name LIKE ?)"
        args += [f"%{q}%"] * (len(fields) + 1)
    found = db.rows(f"{sql} ORDER BY {sort} DESC, o.id DESC", *args)
    return page(request, "orders.html", orders=found, view=view, heading=heading, cat=cat, q=q,
                total=sum(o["amount"] for o in found),
                total_profit=sum(profit(o) for o in found) if view == "sold" else 0)


def form_page(request, order=None, cat="mobile"):
    user = request.state.user
    where, args = own(user, "created_by")
    used = lambda col: [r[0] for r in db.rows(
        f"SELECT DISTINCT {col} FROM orders WHERE {col}!='' AND {where} ORDER BY id DESC LIMIT 50", *args)]
    return page(request, "order_form.html", order=order,
                cat=order["category"] if order else cat,
                cards=db.rows("SELECT id, ref_name, last4, active FROM cards ORDER BY ref_name"),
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
        "gst": ("with" if form.get("gst") == "with" else "without") if category == "laptop" else "",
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


@router.post("/orders/new", dependencies=[Depends(check_csrf)])
async def create(request: Request, user=Depends(current_user)):
    data = read_form(await request.form())
    data.update(created_by=user["id"], created_at=today() + "T00:00:00")
    with db.connect() as con:
        con.execute(f"INSERT INTO orders({','.join(data)}) VALUES({','.join('?' * len(data))})", list(data.values()))
        log(con, user, f"Added order: {data['model']} {data['variant']} for {inr(data['amount'])}")
    return go("/orders?view=ordered", "Order saved")


@router.post("/orders/{order_id}/edit", dependencies=[Depends(check_csrf)])
async def update(request: Request, order_id: int, user=Depends(current_user)):
    order = get_order(order_id, user)
    data = read_form(await request.form())
    with db.connect() as con:
        con.execute(f"UPDATE orders SET {','.join(f'{k}=?' for k in data)} WHERE id=?",
                    [*data.values(), order_id])
        log(con, user, f"Edited order #{order_id}: {data['model']}")
    return go(f"/orders/{order_id}", "Changes saved")


def card_choices():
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


def sell(con, user, order, buyer_id, name, price, received, date):
    changed = con.execute("UPDATE orders SET buyer_id=?, sold_price=?, sold_date=?, sold_by=? "
                          "WHERE id=? AND sold_date IS NULL", (buyer_id, price, date, user["id"], order["id"]))
    if not changed.rowcount:
        raise FormError(f"{title(order)} is already sold")
    if price > received:
        con.execute("INSERT INTO khata(contact_id, kind, amount, entry_date, note, order_id, created_by) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (buyer_id, "lene", price - received, date, f"Balance for {title(order)}", order["id"], user["id"]))
    log(con, user, f"Sold: {title(order)} to {name} for {inr(price)}")


@router.get("/orders/bulk-sell")
def bulk_page(request: Request, user=Depends(current_user)):
    items = selected_stock(request.query_params.getlist("id"), user)
    return page(request, "bulk_sell.html", items=items, contacts=buyer_list(user))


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
    with db.connect() as con:
        for _ in range(int(copies)):
            con.execute(f"INSERT INTO orders({','.join(data)}) VALUES({','.join('?' * len(data))})",
                        list(data.values()))
        log(con, user, f"Duplicated {title(order)} x {copies}")
    return go("/orders?view=ordered", f"{copies} copy(s) added to pending")


@router.get("/orders/{order_id}")
def detail(request: Request, order_id: int, user=Depends(current_user)):
    order = get_order(order_id, user)
    return page(request, "order.html", o=order, contacts=buyer_list(user), cards=card_choices())


def read_serial(form, name, category, required=True) -> str:
    value = re.sub(r"[\s-]", "", clean(form, name, 60)).upper()
    label = {"mobile": "IMEI", "laptop": "Serial number"}.get(category, "IMEI / Serial number")
    if not value:
        if required:
            raise FormError(f"{label} is required")
        return ""
    if category == "mobile" and not re.fullmatch(r"\d{15}", value):
        raise FormError("IMEI must be exactly 15 digits")
    if db.one("SELECT 1 FROM orders WHERE status='delivered' AND (serial=? OR serial2=?)", value, value):
        raise FormError(f"{label} {value} is already saved on another item")
    return value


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
    with db.connect() as con:
        con.execute("UPDATE orders SET status='delivered', delivered_date=?, delivered_by=?, serial=?, serial2=? "
                    "WHERE id=? AND status='ordered'", (date, user["id"], serial, serial2, order_id))
        log(con, user, f"Delivered: {title(order)} ({serial})")
    label = {"mobile": "IMEI", "laptop": "Serial no"}.get(order["category"], "IMEI / Serial")
    card = f"{order['card_ref']} •••• {order['card_last4']}" if order["card_last4"] else "No card"
    telegram.send_later(
        f"📦 Delivered\n{title(order)}\n{label}: {serial}" + (f"\nIMEI 2: {serial2}" if serial2 else "")
        + f"\nAmount: {inr(order['amount'])}\nPlatform: {order['platform'] or '-'}\nCard: {card}"
        + f"\nDate: {nice_date(date)}\nBy: {user['name']}")
    return go(f"/orders/{order_id}", "Marked as delivered. It is now in the catalog.")


@router.post("/orders/{order_id}/cancel", dependencies=[Depends(check_csrf)])
def cancel(order_id: int, user=Depends(current_user)):
    order = get_order(order_id, user)
    if order["status"] != "ordered":
        raise FormError("Only a pending order can be cancelled")
    with db.connect() as con:
        con.execute("UPDATE orders SET status='cancelled', cancelled_date=? WHERE id=?", (today(), order_id))
        log(con, user, f"Cancelled: {title(order)}")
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
        log(con, user, f"Moved back to pending: {title(order)}")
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
    with db.connect() as con:
        sell(con, user, order, find_or_create_contact(con, name, mobile, kind, user), name, price, received, date)
    return go(f"/orders/{order_id}", "Sale saved" + (f". {inr(price - received)} added to udhaar." if price > received else ""))


@router.post("/orders/{order_id}/unsell", dependencies=[Depends(check_csrf)])
def unsell(order_id: int, user=Depends(current_user)):
    order = get_order(order_id, user)
    with db.connect() as con:
        con.execute("UPDATE orders SET buyer_id=NULL, sold_price=NULL, sold_date=NULL, sold_by=NULL WHERE id=?",
                    (order_id,))
        con.execute("DELETE FROM khata WHERE order_id=?", (order_id,))
        log(con, user, f"Sale removed: {title(order)}")
    return go(f"/orders/{order_id}", "Sale removed, item is back in stock")


@router.post("/orders/{order_id}/toggle/{field}", dependencies=[Depends(check_csrf)])
def toggle(order_id: int, field: str, user=Depends(boss_user)):
    order = get_order(order_id, user)
    if field == "card" and order["card_status"] != "na":
        db.run("UPDATE orders SET card_status=? WHERE id=?",
               "pending" if order["card_status"] == "paid" else "paid", order_id)
    elif field == "commission":
        db.run("UPDATE orders SET commission_paid=? WHERE id=?", 0 if order["commission_paid"] else 1, order_id)
    return go(f"/orders/{order_id}", "Updated")


@router.post("/orders/{order_id}/delete", dependencies=[Depends(check_csrf)])
def delete(order_id: int, user=Depends(boss_user)):
    order = get_order(order_id, user)
    with db.connect() as con:
        con.execute("DELETE FROM orders WHERE id=?", (order_id,))
        con.execute("DELETE FROM khata WHERE order_id=?", (order_id,))
        log(con, user, f"Deleted order: {title(order)}")
    return go("/orders", "Order deleted")
