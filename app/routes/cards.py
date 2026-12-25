import re

from fastapi import APIRouter, Depends, Request

from .. import billing, db, teams
from ..security import boss_user, check_csrf, decrypt, encrypt
from ..util import (FormError, active_due, bill_date_for, changes, clean, log, need, next_due, now, paise)
from ..web import go, page

router = APIRouter(dependencies=[Depends(teams.paid_only)])


def day_of_month(form, name, label):
    value = clean(form, name)
    if not value:
        return None
    if not value.isdecimal() or not 1 <= int(value) <= 31:
        raise FormError(f"{label} must be a day from 1 to 31")
    return int(value)


def grouped(number: str) -> str:
    if len(number) == 15:  # Amex
        return f"{number[:4]} {number[4:10]} {number[10:]}"
    return " ".join(number[i:i + 4] for i in range(0, len(number), 4))


def saved_cards(except_id=0):
    return db.rows("SELECT ref_name, last4 FROM cards WHERE id!=? ORDER BY ref_name", except_id)


def read_expiry(form) -> str:
    value = clean(form, "expiry", 10).replace(" ", "")
    if not value:
        return ""
    match = re.fullmatch(r"(\d{1,2})[/-]?(\d{2}|20\d{2})", value)
    if not match or not 1 <= int(match[1]) <= 12:
        raise FormError("Expiry must be like 08/29")
    return f"{int(match[1]):02d}/{match[2][-2:]}"


@router.get("/cards")
def listing(request: Request, user=Depends(boss_user)):
    on = now().date()
    cards = []
    for row in db.rows("SELECT * FROM cards ORDER BY active DESC, ref_name"):
        card = dict(row)
        if user.get("viewing"):  # the site owner helping a friend never gets to see card numbers or CVV
            card.pop("number_enc"), card.pop("cvv_enc")
            card.update(number="", shown="Hidden: only the shop owner can see this", cvv="")
        else:
            card["number"] = decrypt(card.pop("number_enc"))
            card["shown"] = grouped(card["number"])
            card["cvv"] = decrypt(card.pop("cvv_enc"))
        sums = db.one(
            "SELECT COALESCE(SUM(CASE WHEN card_status='pending' THEN amount END),0) pending, "
            "COALESCE(SUM(CASE WHEN commission_paid=0 THEN commission END),0) commission "
            "FROM orders WHERE card_id=? AND status!='cancelled'", card["id"])
        card.update(pending=sums["pending"], commission=sums["commission"], due=None, days=None, soon=False)
        if card["due_day"] and card["active"]:
            due = next_due(card["id"], card["due_day"], on)
            if due:
                card.update(due=due.isoformat(), days=(due - on).days, soon=active_due(card["due_day"], on) == due)
        limit = card["credit_limit"] or 0
        card["available"] = limit - card["pending"]
        card["used_pct"] = round(card["pending"] * 100 / limit) if limit else 0
        cards.append(card)
    cards.sort(key=lambda c: (not c["active"], c["days"] if c["days"] is not None else 999))
    kinds = [k for k in ("Self", "Family", "Friend", "Company") if any(c["owner_type"] == k for c in cards)]
    whose = request.query_params.get("whose", "")
    if whose in kinds:  # filter by whose name the card is in
        cards = [c for c in cards if c["owner_type"] == whose]
    return page(request, "cards.html", cards=cards, kinds=kinds, whose=whose if whose in kinds else "")


@router.get("/cards/new")
def new(request: Request, user=Depends(boss_user)):
    private(user)
    return page(request, "card_form.html", card=None, number="", cvv="", saved=saved_cards())


@router.get("/cards/{card_id}/edit")
def edit(request: Request, card_id: int, user=Depends(boss_user)):
    private(user)
    card = db.one("SELECT * FROM cards WHERE id=?", card_id)
    if not card:
        return go("/cards", err="Card not found")
    return page(request, "card_form.html", card=card, number=grouped(decrypt(card["number_enc"])),
                cvv=decrypt(card["cvv_enc"]), saved=saved_cards(card_id))


def private(user):
    """Cards belong to the shop owner. Even the site admin, when looking inside, cannot read or change them."""
    if user.get("viewing"):
        raise FormError("Card details are private to the shop owner. You cannot open or change them from the admin view.")


async def save(request, user, card_id=None):
    private(user)
    form = await request.form()
    number = re.sub(r"[\s-]", "", clean(form, "number", 30))
    if not re.fullmatch(r"\d{12,19}", number):
        raise FormError("Card number must be 12 to 19 digits")
    cvv = clean(form, "cvv", 8)
    if cvv and not re.fullmatch(r"\d{3,4}", cvv):
        raise FormError("CVV must be 3 or 4 digits")
    for other in db.rows("SELECT ref_name, number_enc FROM cards WHERE id!=?", card_id or 0):
        if decrypt(other["number_enc"]) == number:
            raise FormError(f"This card is already added as {other['ref_name']}")
    data = {
        "expiry": read_expiry(form), "cvv_enc": encrypt(cvv) if cvv else None,
        "ref_name": need(form, "ref_name", "Reference name"),
        "bank": clean(form, "bank"),
        "owner_type": clean(form, "owner_type", 20),
        "number_enc": encrypt(number), "last4": number[-4:],
        "bill_day": day_of_month(form, "bill_day", "Bill date"),
        "due_day": day_of_month(form, "due_day", "Due date"),
        "notes": clean(form, "notes", 500),
        "credit_limit": paise(form.get("credit_limit"), "Credit limit", required=False) or None,
        "active": 0 if form.get("inactive") else 1,
    }
    old = db.one("SELECT * FROM cards WHERE id=?", card_id) if card_id else None
    what = ""
    if old:
        what = changes(old, data, {"ref_name": "Name", "bank": "Bank", "owner_type": "Whose", "bill_day": "Bill date",
                                   "due_day": "Due date", "notes": "Note", "active": "In use",
                                   "credit_limit": "Credit limit"})
        if decrypt(old["number_enc"]) != number:
            what += "; card number changed"
        if (old["expiry"] or "") != data["expiry"]:
            what += "; expiry changed"
        if decrypt(old["cvv_enc"]) != cvv:
            what += "; CVV changed"
    with db.connect() as con:
        if card_id:
            con.execute(f"UPDATE cards SET {','.join(f'{k}=?' for k in data)} WHERE id=?",
                        [*data.values(), card_id])
            con.execute("UPDATE orders SET card_ref=?, card_last4=? WHERE card_id=?",
                        (data["ref_name"], data["last4"], card_id))
        else:
            con.execute(f"INSERT INTO cards({','.join(data)}) VALUES({','.join('?' * len(data))})",
                        list(data.values()))
        log(con, user, (f"Edited card {data['ref_name']} ({data['last4']}): {what.strip('; ') or 'no change'}")
            if old else f"Added card {data['ref_name']} ({data['last4']})")
    return go("/cards", "Card saved")


@router.post("/cards/new", dependencies=[Depends(check_csrf)])
async def create(request: Request, user=Depends(boss_user)):
    return await save(request, user)


@router.post("/cards/{card_id}/edit", dependencies=[Depends(check_csrf)])
async def update(request: Request, card_id: int, user=Depends(boss_user)):
    return await save(request, user, card_id)


@router.post("/cards/{card_id}/paid", dependencies=[Depends(check_csrf)])
async def paid(request: Request, card_id: int, user=Depends(boss_user)):
    private(user)
    form = await request.form()
    card = db.one("SELECT * FROM cards WHERE id=?", card_id)
    if not card or not card["due_day"]:
        raise FormError("Add a due date to this card first")
    due = next_due(card_id, card["due_day"], now().date())
    if not due or due.isoformat() != form.get("due"):
        raise FormError("This bill is already updated, please check again")
    with db.connect() as con:
        billing.mark_paid(con, user, card, due, bool(form.get("orders")))
    return go("/cards", f"{card['ref_name']} bill marked paid. No more reminders for this bill.")


@router.post("/cards/{card_id}/delete", dependencies=[Depends(check_csrf)])
def delete(card_id: int, user=Depends(boss_user)):
    private(user)
    card = db.one("SELECT ref_name, last4 FROM cards WHERE id=?", card_id)
    if not card:
        raise FormError("Card not found")
    with db.connect() as con:
        con.execute("UPDATE orders SET card_id=NULL WHERE card_id=?", (card_id,))
        for table in ("card_paid", "reminder_log"):
            con.execute(f"DELETE FROM {table} WHERE card_id=?", (card_id,))
        con.execute("DELETE FROM cards WHERE id=?", (card_id,))
        log(con, user, f"Deleted card {card['ref_name']} ({card['last4']})")
    return go("/cards", "Card deleted")
