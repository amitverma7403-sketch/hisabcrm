from fastapi import APIRouter, Depends, Request

from .. import db
from ..period import Period
from ..security import Forbidden, boss_user, check_csrf, current_user
from ..util import FormError, clean, inr, iso_date, log, need, note, now, paise, principal, today
from ..web import go, page

router = APIRouter()
KINDS = {"lene": "Mujhe lene hain", "dene": "Mujhe dene hain", "mila": "Paise mile", "diya": "Paise diye"}
# positive balance = they have to pay me
SIGN = {"lene": 1, "mila": -1, "dene": -1, "diya": 1}
BALANCE = "COALESCE(SUM(CASE k.kind WHEN 'lene' THEN k.amount WHEN 'diya' THEN k.amount " \
          "WHEN 'mila' THEN -k.amount WHEN 'dene' THEN -k.amount END),0)"


def find_or_create_contact(con, name, mobile, kind, user, permanent=0) -> int:
    row = con.execute("SELECT id FROM contacts WHERE lower(name)=lower(?) AND mobile=?", (name, mobile)).fetchone()
    if row:
        if permanent:
            con.execute("UPDATE contacts SET permanent=1 WHERE id=?", (row["id"],))
        return row["id"]
    return con.execute("INSERT INTO contacts(name, mobile, kind, permanent, created_by) VALUES(?,?,?,?,?)",
                       (name, mobile, kind, permanent, user["id"])).lastrowid


def contacts_with_balance(user):
    join, args = "k.contact_id=c.id", []
    where = "1=1"
    if not user["boss"]:
        join += " AND k.created_by=?"
        where = "(c.created_by=? OR k.id IS NOT NULL)"
        args = [user["id"], user["id"]]
    return db.rows(f"SELECT c.*, {BALANCE} AS balance FROM contacts c LEFT JOIN khata k ON {join} "
                   f"WHERE {where} GROUP BY c.id ORDER BY c.name COLLATE NOCASE", *args)


@router.get("/khata")
def listing(request: Request, show: str = "", user=Depends(current_user)):
    everyone = contacts_with_balance(user)
    shown = everyone if show == "all" else [c for c in everyone if c["balance"] or c["permanent"]]
    period = Period(request)
    entries, sums = [], {}
    if period.active:  # what was given and taken in these dates
        where, args = ("1=1", []) if user["boss"] else ("k.created_by=?", [user["id"]])
        entries = db.rows(f"SELECT k.*, c.name, u.name AS by_name FROM khata k JOIN contacts c ON c.id=k.contact_id "
                          f"JOIN users u ON u.id=k.created_by WHERE k.entry_date BETWEEN ? AND ? AND {where} "
                          f"ORDER BY k.entry_date DESC, k.id DESC", period.start, period.end, *args)
        for e in entries:
            sums[e["kind"]] = sums.get(e["kind"], 0) + e["amount"]
    return page(request, "khata.html", contacts=shown, show=show, period=period, entries=entries, sums=sums,
                kinds=KINDS, sign=SIGN,
                principal=principal() if user["boss"] else None,
                lene=sum(c["balance"] for c in everyone if c["balance"] > 0),
                dene=-sum(c["balance"] for c in everyone if c["balance"] < 0))


@router.post("/khata/contact", dependencies=[Depends(check_csrf)])
async def add_contact(request: Request, user=Depends(current_user)):
    """Add a person, optionally with the first amount."""
    form = await request.form()
    name = need(form, "name", "Name")
    amount = paise(form.get("amount"), required=False)
    kind = "dene" if form.get("entry") == "dene" else "lene"
    with db.connect() as con:
        contact = find_or_create_contact(con, name, clean(form, "mobile", 20), "other", user,
                                         1 if form.get("permanent") else 0)
        log(con, user, f"Saved udhaar person {name} {clean(form, 'mobile', 20)}".strip())
        if amount:
            con.execute("INSERT INTO khata(contact_id, kind, amount, entry_date, created_by) VALUES(?,?,?,?,?)",
                        (contact, kind, amount, today(), user["id"]))
            log(con, user, f"Udhaar: {KINDS[kind]} {inr(amount)} - {name}")
    return go("/khata", "Saved")


@router.post("/khata/principal", dependencies=[Depends(check_csrf)])
async def set_principal(request: Request, user=Depends(boss_user)):
    amount = paise((await request.form()).get("amount"), "Principal")
    with db.connect() as con:
        con.execute("INSERT OR REPLACE INTO meta VALUES('principal', ?)", (f"{amount}|{now().isoformat()}",))
        log(con, user, f"Principal set to {inr(amount)}")
    return go("/khata", "Principal saved")


def get_contact(contact_id, user):
    contact = next((c for c in contacts_with_balance(user) if c["id"] == contact_id), None)
    if not contact:
        raise Forbidden()
    return contact


@router.get("/khata/{contact_id}")
def detail(request: Request, contact_id: int, user=Depends(current_user)):
    contact = next((c for c in contacts_with_balance(user) if c["id"] == contact_id), None)
    if not contact:
        return go("/khata", err="Not found")
    where, args = ("1=1", []) if user["boss"] else ("k.created_by=?", [user["id"]])
    period = Period(request)
    entries = db.rows(f"SELECT k.*, u.name AS by_name FROM khata k JOIN users u ON u.id=k.created_by "
                      f"WHERE k.contact_id=? AND k.entry_date BETWEEN ? AND ? AND {where} "
                      f"ORDER BY k.entry_date DESC, k.id DESC", contact_id, period.start, period.end, *args)
    return page(request, "contact.html", c=contact, entries=entries, kinds=KINDS, sign=SIGN, period=period)


@router.post("/khata/{contact_id}/entry", dependencies=[Depends(check_csrf)])
async def add_entry(request: Request, contact_id: int, user=Depends(current_user)):
    contact = get_contact(contact_id, user)
    form = await request.form()
    kind = clean(form, "kind")
    if kind not in KINDS:
        raise FormError("Choose the entry type")
    amount = paise(form.get("amount"))
    if not amount:
        raise FormError("Amount must be more than 0")
    with db.connect() as con:
        con.execute("INSERT INTO khata(contact_id, kind, amount, entry_date, note, created_by) VALUES(?,?,?,?,?,?)",
                    (contact_id, kind, amount, iso_date(form.get("entry_date") or today()),
                     clean(form, "note", 300), user["id"]))
        log(con, user, f"Udhaar: {KINDS[kind]} {inr(amount)} - {contact['name']}")
    return go(f"/khata/{contact_id}", "Entry saved")


@router.post("/khata/{contact_id}/permanent", dependencies=[Depends(check_csrf)])
def permanent(contact_id: int, user=Depends(current_user)):
    contact = get_contact(contact_id, user)
    db.run("UPDATE contacts SET permanent=? WHERE id=?", 0 if contact["permanent"] else 1, contact_id)
    note(user, f"{contact['name']} {'removed from' if contact['permanent'] else 'made a'} permanent member")
    return go(f"/khata/{contact_id}", "Updated")


@router.post("/khata/entry/{entry_id}/delete", dependencies=[Depends(check_csrf)])
def delete_entry(entry_id: int, user=Depends(boss_user)):
    entry = db.one("SELECT * FROM khata WHERE id=?", entry_id)
    if not entry:
        raise FormError("Entry not found")
    with db.connect() as con:
        con.execute("DELETE FROM khata WHERE id=?", (entry_id,))
        person = con.execute("SELECT name FROM contacts WHERE id=?", (entry["contact_id"],)).fetchone()
        log(con, user, f"Deleted udhaar entry: {KINDS[entry['kind']]} {inr(entry['amount'])} - {person['name']}")
    return go(f"/khata/{entry['contact_id']}", "Entry deleted")
