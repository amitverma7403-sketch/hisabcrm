from datetime import timedelta

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response

from .. import db, export, teams
from ..period import Period, valid
from ..security import Forbidden, boss_user, check_csrf, current_user
from ..util import FormError, file_stamp, clean, inr, iso_date, log, need, note, now, paise, today
from ..web import go, page

router = APIRouter()
ENTRY_CHOICES = {"lene": "Add (+)", "dene": "Minus (−)"}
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
        where = "(c.created_by IN (?, 0) OR k.id IS NOT NULL)"
        args = [user["id"], user["id"]]
    return db.rows(f"SELECT c.*, {BALANCE} AS balance FROM contacts c LEFT JOIN khata k ON {join} "
                   f"WHERE {where} GROUP BY c.id ORDER BY (c.created_by=0) DESC, c.name COLLATE NOCASE", *args)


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
                lene=sum(c["balance"] for c in everyone if c["balance"] > 0),
                dene=-sum(c["balance"] for c in everyone if c["balance"] < 0))


@router.post("/khata/contact", dependencies=[Depends(check_csrf)])
async def add_contact(request: Request, user=Depends(current_user)):
    """Add a person, optionally with the first amount."""
    form = await request.form()
    name = need(form, "name", "Name")
    amount = paise(form.get("amount"), required=False)
    kind = "dene" if form.get("entry") == "dene" else "lene"
    if not db.one("SELECT 1 FROM contacts WHERE lower(name)=lower(?) AND mobile=?", name, clean(form, "mobile", 20)):
        teams.check_new_person()
    else:
        teams.check_udhaar_entry()
    with db.connect() as con:
        contact = find_or_create_contact(con, name, clean(form, "mobile", 20), "other", user,
                                         1 if form.get("permanent") else 0)
        log(con, user, f"Saved udhaar person {name} {clean(form, 'mobile', 20)}".strip())
        if amount:
            con.execute("INSERT INTO khata(contact_id, kind, amount, entry_date, created_by) VALUES(?,?,?,?,?)",
                        (contact, kind, amount, today(), user["id"]))
            log(con, user, f"Udhaar: {KINDS[kind]} {inr(amount)} - {name}")
    return go("/khata", "Saved")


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
    return page(request, "contact.html", c=contact, entries=entries, kinds=KINDS, sign=SIGN, period=period, choices=ENTRY_CHOICES)


@router.post("/khata/{contact_id}/entry", dependencies=[Depends(check_csrf)])
async def add_entry(request: Request, contact_id: int, user=Depends(current_user)):
    contact = get_contact(contact_id, user)
    teams.check_udhaar_entry()
    form = await request.form()
    kind = clean(form, "kind")  # the + button sends lene, the - button sends dene
    if kind not in KINDS:
        raise FormError("Choose the entry type")
    amount = paise(form.get("amount"))
    if not amount:
        raise FormError("Amount must be more than 0")
    with db.connect() as con:
        con.execute("INSERT INTO khata(contact_id, kind, amount, entry_date, note, created_by) VALUES(?,?,?,?,?,?)",
                    (contact_id, kind, amount, iso_date(form.get("entry_date") or today()),
                     clean(form, "note", 300), user["id"]))
        log(con, user, f"Udhaar: {KINDS[kind]} {inr(amount)} - {contact['name']}"
            + (f" ({clean(form, 'note', 300)})" if clean(form, "note", 300) else ""))
    return go("/khata" if form.get("from") == "list" else f"/khata/{contact_id}", f"Saved: {contact['name']}")


@router.post("/khata/{contact_id}/permanent", dependencies=[Depends(check_csrf)])
def permanent(contact_id: int, user=Depends(current_user)):
    contact = get_contact(contact_id, user)
    if contact["created_by"] == 0:
        raise FormError("Cash is always a permanent member")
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


def statement_dates(query):
    """The dates asked in the Download PDF box: all, this month, last month or a custom range."""
    choice, day = query.get("range", "all"), now().date()
    if choice == "month":
        return day.replace(day=1).isoformat(), day.isoformat()
    if choice == "lastmonth":
        end = day.replace(day=1) - timedelta(days=1)
        return end.replace(day=1).isoformat(), end.isoformat()
    if choice == "custom":
        first, last = valid(query.get("from")) or valid(query.get("to")), valid(query.get("to")) or valid(query.get("from"))
        if not first:
            raise FormError("Choose the From and To dates")
        return min(first, last), max(first, last)
    return "0000-00-00", "9999-99-99"


@router.get("/khata/{contact_id}/statement.pdf")
def statement(request: Request, contact_id: int, user=Depends(current_user)):
    contact = get_contact(contact_id, user)
    start, end = statement_dates(request.query_params)
    cutoff = teams.history_cutoff(download=True)
    if cutoff:  # free plan: the PDF covers the last 90 days; the opening balance still counts older entries
        start = max(start, cutoff)
    where, args = ("1=1", []) if user["boss"] else ("k.created_by=?", [user["id"]])
    before = db.one(f"SELECT {BALANCE} AS balance FROM khata k WHERE k.contact_id=? AND k.entry_date < ? AND {where}",
                    contact_id, start, *args)["balance"]
    entries = db.rows(f"SELECT k.* FROM khata k WHERE k.contact_id=? AND k.entry_date BETWEEN ? AND ? AND {where} "
                      f"ORDER BY k.entry_date, k.id", contact_id, start, end, *args)
    pdf = export.statement_pdf(contact, entries, before, start, end, SIGN, KINDS)
    note(user, f"Downloaded PDF statement of {contact['name']}")
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{file_stamp(contact["name"])}.pdf"'})


@router.post("/khata/{contact_id}/delete", dependencies=[Depends(check_csrf)])
def delete_contact(contact_id: int, user=Depends(boss_user)):
    contact = get_contact(contact_id, user)
    if contact["created_by"] == 0:
        raise FormError("Cash cannot be deleted")
    sold = db.one("SELECT COUNT(*) n FROM orders WHERE buyer_id=?", contact_id)["n"]
    if sold:
        raise FormError(f"{contact['name']} bought {sold} item(s) from you, so the person cannot be deleted. "
                        "Delete the udhaar entries instead.")
    with db.connect() as con:
        entries = con.execute("DELETE FROM khata WHERE contact_id=?", (contact_id,)).rowcount
        con.execute("DELETE FROM contacts WHERE id=?", (contact_id,))
        log(con, user, f"Deleted udhaar person {contact['name']} {contact['mobile'] or ''} with {entries} entries".replace("  ", " "))
    return go("/khata?show=all", f"{contact['name']} deleted")
