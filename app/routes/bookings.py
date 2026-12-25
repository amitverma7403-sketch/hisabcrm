"""Bookings: other people book items (laptops, phones...) for the shop on its GST. Track units, money and delivery."""
from fastapi import APIRouter, Depends, Request

from ..period import Period
from .. import db
from ..security import boss_user, check_csrf, current_user, Forbidden
from ..util import FormError, clean, inr, iso_date, log, need, paise, today
from ..web import go, page

router = APIRouter()
VIEWS = [("open", "Waiting"), ("received", "Received"), ("cancelled", "Cancelled"), ("all", "All")]
CATEGORIES = ("mobile", "laptop", "other")


def get_booking(booking_id: int, user: dict):
    row = db.one("SELECT b.*, u.name AS by_name FROM bookings b JOIN users u ON u.id=b.created_by WHERE b.id=?", booking_id)
    if not row or (not user["boss"] and row["created_by"] != user["id"]):
        raise Forbidden()
    return row


def read_form(form) -> dict:
    category = form.get("category") if form.get("category") in CATEGORIES else "laptop"
    units = clean(form, "units") or "1"
    if not units.isdecimal() or not 1 <= int(units) <= 1000:
        raise FormError("Units must be 1 to 1000")
    return {
        "party_name": need(form, "party_name", "Party name"), "party_mobile": clean(form, "party_mobile", 20),
        "model": need(form, "model", "Model name"), "variant": clean(form, "variant"), "category": category,
        "gst": "with" if form.get("gst") == "with" else "without", "units": int(units),
        "rate": paise(form.get("rate"), "Rate per unit"), "advance": paise(form.get("advance"), "Advance", required=False),
        "booked_date": iso_date(form.get("booked_date"), "Booked date"),
        "expected_date": iso_date(form.get("expected_date"), "Expected delivery", required=False),
        "note": clean(form, "note", 500),
    }


def describe(b) -> str:
    return f"{b['units']} x {b['model']} {b['variant'] or ''} from {b['party_name']}".replace("  ", " ")


@router.get("/bookings")
def listing(request: Request, view: str = "open", q: str = "", user=Depends(current_user)):
    view = view if view in dict(VIEWS) else "open"
    period = Period(request)
    sql, args = ("SELECT b.*, u.name AS by_name FROM bookings b JOIN users u ON u.id=b.created_by "
                 "WHERE (b.booked_date BETWEEN ? AND ?" + (" OR b.status='open')" if period.cutoff and not period.active else ")")), \
        [period.start, period.end]  # open bookings always show, they are still pending
    if view != "all":
        sql += " AND b.status=?"
        args.append(view)
    if not user["boss"]:
        sql += " AND b.created_by=?"
        args.append(user["id"])
    if q:
        sql += " AND (b.party_name LIKE ? OR b.party_mobile LIKE ? OR b.model LIKE ?)"
        args += [f"%{q}%"] * 3
    found = [dict(r, total=r["rate"] * r["units"]) for r in db.rows(sql + " ORDER BY b.booked_date DESC, b.id DESC", *args)]
    for b in found:
        b["balance"] = b["total"] - b["advance"]
    return page(request, "bookings.html", bookings=found, tab=view, views=VIEWS, q=q, period=period,
                units=sum(b["units"] for b in found), pending_units=sum(b["units"] - b["received_units"] for b in found if b["status"] == "open"),
                total=sum(b["total"] for b in found), advance=sum(b["advance"] for b in found))


@router.get("/bookings/new")
def new(request: Request, user=Depends(current_user)):
    return page(request, "booking_form.html", b=None, cat="laptop")


@router.post("/bookings/new", dependencies=[Depends(check_csrf)])
async def create(request: Request, user=Depends(current_user)):
    data = read_form(await request.form())
    data.update(created_by=user["id"], created_at=today() + "T00:00:00")
    with db.connect() as con:
        con.execute(f"INSERT INTO bookings({','.join(data)}) VALUES({','.join('?' * len(data))})", list(data.values()))
        log(con, user, f"Booking added: {describe(data)}, rate {inr(data['rate'])}, advance {inr(data['advance'])}")
    return go("/bookings", "Booking saved")


@router.get("/bookings/{booking_id}/edit")
def edit(request: Request, booking_id: int, user=Depends(current_user)):
    b = get_booking(booking_id, user)
    return page(request, "booking_form.html", b=b, cat=b["category"])


@router.post("/bookings/{booking_id}/edit", dependencies=[Depends(check_csrf)])
async def update(request: Request, booking_id: int, user=Depends(current_user)):
    old = get_booking(booking_id, user)
    data = read_form(await request.form())
    if data["units"] < old["received_units"]:
        raise FormError(f"{old['received_units']} unit(s) are already received, units cannot be fewer")
    data["status"] = "received" if old["status"] != "cancelled" and data["units"] == old["received_units"] else \
        ("open" if old["status"] == "received" else old["status"])
    with db.connect() as con:
        con.execute(f"UPDATE bookings SET {','.join(f'{k}=?' for k in data)} WHERE id=?", [*data.values(), booking_id])
        log(con, user, f"Booking edited: {describe(data)}, rate {inr(data['rate'])}, advance {inr(data['advance'])}")
    return go("/bookings?view=all", "Changes saved")


@router.post("/bookings/{booking_id}/receive", dependencies=[Depends(check_csrf)])
async def receive(request: Request, booking_id: int, user=Depends(current_user)):
    b = get_booking(booking_id, user)
    form = await request.form()
    left = b["units"] - b["received_units"]
    count = clean(form, "count") or str(left)
    if b["status"] != "open" or not count.isdecimal() or not 1 <= int(count) <= left:
        raise FormError(f"Units received must be 1 to {left}")
    got = b["received_units"] + int(count)
    with db.connect() as con:
        con.execute("UPDATE bookings SET received_units=?, status=? WHERE id=?", (got, "received" if got == b["units"] else "open", booking_id))
        log(con, user, f"Booking received {count} unit(s): {describe(b)} ({got} of {b['units']})")
    return go("/bookings", f"{count} unit(s) marked received" + ("" if got < b["units"] else ". Booking complete."))


@router.post("/bookings/{booking_id}/cancel", dependencies=[Depends(check_csrf)])
def cancel(booking_id: int, user=Depends(current_user)):
    b = get_booking(booking_id, user)
    with db.connect() as con:
        con.execute("UPDATE bookings SET status='cancelled' WHERE id=?", (booking_id,))
        log(con, user, f"Booking cancelled: {describe(b)}")
    return go("/bookings?view=cancelled", "Booking cancelled")


@router.post("/bookings/{booking_id}/reopen", dependencies=[Depends(check_csrf)])
def reopen(booking_id: int, user=Depends(current_user)):
    b = get_booking(booking_id, user)
    status = "received" if b["received_units"] >= b["units"] else "open"
    with db.connect() as con:
        con.execute("UPDATE bookings SET status=? WHERE id=?", (status, booking_id))
        log(con, user, f"Booking reopened: {describe(b)}")
    return go("/bookings", "Booking is back")


@router.post("/bookings/{booking_id}/delete", dependencies=[Depends(check_csrf)])
def delete(booking_id: int, user=Depends(boss_user)):
    b = get_booking(booking_id, user)
    with db.connect() as con:
        con.execute("DELETE FROM bookings WHERE id=?", (booking_id,))
        log(con, user, f"Booking deleted: {describe(b)}")
    return go("/bookings?view=all", "Booking deleted")
