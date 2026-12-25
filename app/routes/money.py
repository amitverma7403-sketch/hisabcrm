"""Home dashboard, expenses, team report, Excel export, backup."""
import io
import re
from datetime import timedelta
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, Response
from openpyxl import Workbook
from openpyxl.styles import Font

from .. import bot, config, db, jobs, teams, telegram
from ..export import HEADER, order_rows
from ..period import Period
from ..security import Forbidden, boss_user, check_csrf, current_user, decrypt
from ..util import (FormError, file_stamp, active_due, clean, inr, iso_date, log, need, note, next_due, now, paise, profit, today)
from ..web import go, page
from .khata import KINDS, contacts_with_balance
from .orders import SELECT, own

router = APIRouter()


def totals(user, start: str, end: str) -> dict:
    where, args = own(user, "created_by")
    sold_where, sold_args = own(user, "sold_by")
    spent_where, spent_args = own(user, "created_by")
    added = db.one(f"SELECT COUNT(*) n, COALESCE(SUM(amount),0) v FROM orders WHERE status!='cancelled' "
                   f"AND order_date BETWEEN ? AND ? AND {where}", start, end, *args)
    sold = db.one(f"SELECT COUNT(*) n, COALESCE(SUM(sold_price),0) v, "
                  f"COALESCE(SUM(sold_price-amount-commission),0) p FROM orders "
                  f"WHERE sold_date BETWEEN ? AND ? AND {sold_where}", start, end, *sold_args)
    spent = db.one(f"SELECT COALESCE(SUM(amount),0) v FROM expenses WHERE spent_date BETWEEN ? AND ? "
                   f"AND {spent_where}", start, end, *spent_args)["v"]
    return {"bought_n": added["n"], "bought": added["v"], "sold_n": sold["n"], "sold": sold["v"],
            "profit": sold["p"], "spent": spent, "net": sold["p"] - spent}


def last_days(user, count=14) -> list:
    days = [(now().date() - timedelta(days=i)).isoformat() for i in reversed(range(count))]

    def per_day(column, value, user_column, extra="1=1"):
        where, args = own(user, user_column)
        return dict(db.rows(f"SELECT {column}, SUM({value}) FROM orders WHERE {column}>=? AND {extra} "
                            f"AND {where} GROUP BY {column}", days[0], *args))

    bought = per_day("order_date", "amount", "created_by", "status!='cancelled'")
    sold = per_day("sold_date", "sold_price", "sold_by")
    top = max([bought.get(d, 0) for d in days] + [sold.get(d, 0) for d in days]) or 1
    return [{"date": d, "bought": bought.get(d, 0), "sold": sold.get(d, 0),
             "bought_h": round(bought.get(d, 0) * 100 / top), "sold_h": round(sold.get(d, 0) * 100 / top)}
            for d in days]


@router.get("/")
def home(request: Request, user=Depends(current_user)):
    day = today()
    where, args = own(user, "created_by")
    count = lambda cond: db.one(f"SELECT COUNT(*) n, COALESCE(SUM(amount),0) v FROM orders WHERE {cond} AND {where}", *args)
    late = db.rows(f"{SELECT} WHERE o.status='ordered' AND o.expected_date!='' AND o.expected_date<? "
                   f"AND {own(user)[0]} ORDER BY o.expected_date", day, *args)
    due_cards = []
    if user["boss"] and teams.plan()["paid"]:
        on = now().date()
        for card in db.rows("SELECT * FROM cards WHERE active=1 AND due_day IS NOT NULL"):
            due = next_due(card["id"], card["due_day"], on)
            if due and (due - on).days <= 7:
                due_cards.append({"ref": card["ref_name"], "last4": card["last4"], "due": due.isoformat(),
                                  "days": (due - on).days})
        due_cards.sort(key=lambda c: c["days"])
    commission = db.one("SELECT COALESCE(SUM(CASE WHEN commission_paid=0 THEN commission END),0) pending, "
                        "COALESCE(SUM(CASE WHEN commission_paid=1 THEN commission END),0) given "
                        f"FROM orders WHERE status!='cancelled' AND {where}", *args)
    period = Period(request, "today")
    return page(request, "home.html", chart=last_days(user), period=period,
                picked=totals(user, period.start, period.end), month=totals(user, day[:8] + "01", day),
                pending=count("status='ordered'"), stock=count("status='delivered' AND sold_date IS NULL"),
                card_pending=count("card_status='pending' AND status!='cancelled'"), late=late,
                due_cards=due_cards, commission=commission)


@router.get("/expenses")
def expenses(request: Request, user=Depends(current_user)):
    period = Period(request, "month")
    where, args = own(user, "e.created_by")
    found = db.rows(f"SELECT e.*, u.name AS by_name FROM expenses e JOIN users u ON u.id=e.created_by "
                    f"WHERE e.spent_date BETWEEN ? AND ? AND {where} ORDER BY e.spent_date DESC, e.id DESC",
                    period.start, period.end, *args)
    names = [r[0] for r in db.rows(f"SELECT DISTINCT name FROM expenses e WHERE {where} ORDER BY name", *args)]
    return page(request, "expenses.html", expenses=found, period=period, names=names,
                total=sum(e["amount"] for e in found))


def expenses_for(date: str) -> str:
    """Address of the list that contains this date."""
    return "/expenses" if date[:7] == today()[:7] else f"/expenses?period=custom&from={date}&to={date}"


@router.post("/expenses", dependencies=[Depends(check_csrf)])
async def add_expense(request: Request, user=Depends(current_user)):
    form = await request.form()
    name = need(form, "name", "Expense name")
    amount = paise(form.get("amount"))
    date = iso_date(form.get("spent_date") or today())
    with db.connect() as con:
        con.execute("INSERT INTO expenses(name, amount, spent_date, note, created_by, created_at) VALUES(?,?,?,?,?,?)",
                    (name, amount, date, clean(form, "note", 300), user["id"], now().isoformat()))
        log(con, user, f"Expense: {name} {inr(amount)}")
    return go(expenses_for(date), "Expense saved")


@router.post("/expenses/{expense_id}/delete", dependencies=[Depends(check_csrf)])
def delete_expense(expense_id: int, user=Depends(current_user)):
    row = db.one("SELECT * FROM expenses WHERE id=?", expense_id)
    if not row or (not user["boss"] and row["created_by"] != user["id"]):
        raise Forbidden()
    with db.connect() as con:
        con.execute("DELETE FROM expenses WHERE id=?", (expense_id,))
        log(con, user, f"Deleted expense: {row['name']} {inr(row['amount'])}")
    return go(expenses_for(row["spent_date"]), "Expense deleted")


@router.get("/team/report")
def team_report(request: Request, user=Depends(boss_user)):
    period = Period(request, "today")
    dates = (period.start, period.end)
    people = []
    for member in db.rows("SELECT * FROM users ORDER BY role, name"):
        uid = member["id"]
        entry = {
            "name": member["name"], "role": member["role"],
            "added": db.rows(f"{SELECT} WHERE o.created_by=? AND substr(o.created_at,1,10) BETWEEN ? AND ?",
                             uid, *dates),
            "sold": db.rows(f"{SELECT} WHERE o.sold_by=? AND o.sold_date BETWEEN ? AND ?", uid, *dates),
            "activity": db.rows("SELECT * FROM activity WHERE user_id=? AND substr(at,1,10) BETWEEN ? AND ? "
                                "ORDER BY id DESC LIMIT 200", uid, *dates),
        }
        entry["profit"] = sum(profit(o) for o in entry["sold"])
        if member["active"] or entry["activity"]:
            people.append(entry)
    return page(request, "report.html", people=people, period=period)


@router.get("/activity")
def activity(request: Request, who: str = "", q: str = "", page_no: str = "1", user=Depends(boss_user)):
    period = Period(request)
    where, args = ["substr(a.at,1,10) BETWEEN ? AND ?"], [period.start, period.end]
    if who.isdecimal():
        where.append("a.user_id=?")
        args.append(int(who))
    q = q.strip()
    if q:
        where.append("a.text LIKE ?")
        args.append(f"%{q}%")
    number = max(int(page_no), 1) if page_no.isdecimal() else 1
    found = db.rows(f"SELECT a.*, u.name AS by_name FROM activity a JOIN users u ON u.id=a.user_id "
                    f"WHERE {' AND '.join(where)} ORDER BY a.id DESC LIMIT 101 OFFSET ?", *args, (number - 1) * 100)
    link = lambda n: "/activity?" + urlencode({"who": who, "q": q, **period.params, "page_no": n})
    return page(request, "activity.html", entries=found[:100], who=who, q=q, period=period,
                members=db.rows("SELECT id, name FROM users ORDER BY name"),
                newer=link(number - 1) if number > 1 else "", older=link(number + 1) if len(found) > 100 else "")


def sheet(book, name, header, rows):
    ws = book.create_sheet(name)
    ws.append(header)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for row in rows:
        ws.append(row)
        for cell in ws[ws.max_row]:
            if cell.data_type == "f":  # text starting with "=" must stay text
                cell.data_type = "s"
    for column in ws.columns:
        ws.column_dimensions[column[0].column_letter].width = 18


CATEGORIES = {"": "All", "mobile": "Mobiles", "laptop": "Laptops", "other": "Others"}


def export_choice(request):
    period = Period(request, download=True)
    cat = request.query_params.get("cat", "")
    cat = cat if cat in CATEGORIES else ""
    what = "orders" if request.query_params.get("what") == "orders" else "all"
    return period, cat, what


@router.get("/export")
def export_page(request: Request, user=Depends(boss_user)):
    period, cat, what = export_choice(request)
    rows = order_rows(period.start, period.end, cat)
    keep = {"cat": cat, "what": what}
    link = lambda **change: "/export?" + urlencode({**keep, **period.params, **change})
    preview = [[r[0], r[1], r[3], r[4], r[6], r[7], r[16], r[21], r[23]] for r in rows[:15]]
    return page(request, "export.html", period=period, cat=cat, what=what, categories=CATEGORIES, pick=link,
                count=len(rows), total=round(sum(r[7] or 0 for r in rows) * 100), preview=preview,
                download="/export.xlsx?" + urlencode({**keep, **period.params}))


@router.get("/export.xlsx")
def export(request: Request, user=Depends(boss_user)):
    period, cat, what = export_choice(request)
    note(user, f"Downloaded Excel ({CATEGORIES[cat]}, {period.label}{', orders only' if what == 'orders' else ''})")
    book = Workbook()
    book.remove(book.active)
    money = lambda v: (v or 0) / 100
    sheet(book, "Orders", HEADER, order_rows(period.start, period.end, cat))
    if what == "all":
        sheet(book, "Expenses", ["Date", "Name", "Amount", "Note", "Added by"],
              [[e["spent_date"], e["name"], money(e["amount"]), e["note"], e["by_name"]] for e in db.rows(
                  "SELECT e.*, u.name by_name FROM expenses e JOIN users u ON u.id=e.created_by "
                  "WHERE spent_date BETWEEN ? AND ? ORDER BY spent_date", period.start, period.end)])
        sheet(book, "Bookings", ["Booked date", "Party", "Mobile", "Model", "Variant", "GST", "Units", "Received units", "Rate", "Total",
                                 "Advance", "Balance", "Expected delivery", "Status", "Added by"],
              [[b["booked_date"], b["party_name"], b["party_mobile"], b["model"], b["variant"], b["gst"], b["units"], b["received_units"],
                money(b["rate"]), money(b["rate"] * b["units"]), money(b["advance"]), money(b["rate"] * b["units"] - b["advance"]),
                b["expected_date"], b["status"], b["by_name"]] for b in db.rows(
                  "SELECT b.*, u.name by_name FROM bookings b JOIN users u ON u.id=b.created_by "
                  "WHERE booked_date BETWEEN ? AND ? ORDER BY booked_date", period.start, period.end)])
        sheet(book, "Udhaar entries", ["Date", "Person", "Mobile", "Type", "Amount", "Note", "Added by"],
              [[e["entry_date"], e["name"], e["mobile"], KINDS[e["kind"]], money(e["amount"]), e["note"], e["by_name"]] for e in db.rows(
                  "SELECT k.*, c.name, c.mobile, u.name by_name FROM khata k JOIN contacts c ON c.id=k.contact_id "
                  "JOIN users u ON u.id=k.created_by WHERE k.entry_date BETWEEN ? AND ? ORDER BY k.entry_date, k.id",
                  period.start, period.end)])
        sheet(book, "Udhaar", ["Name", "Mobile", "Lene hain", "Dene hain"],
              [[c["name"], c["mobile"], money(max(c["balance"], 0)), money(max(-c["balance"], 0))]
               for c in contacts_with_balance(user)])
    buffer = io.BytesIO()
    book.save(buffer)
    return Response(buffer.getvalue(),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{file_stamp(user['username'], 'crm')}.xlsx"'})


@router.get("/backup.db")
def backup(user=Depends(boss_user)):
    if teams.history_cutoff(download=True):
        raise teams.PlanRequired("Full backup is for Pro. Free plan can download the last 90 days as Excel.")
    note(user, "Downloaded backup")
    path = jobs.make_backup()
    return FileResponse(path, filename=path.name, media_type="application/octet-stream")


@router.post("/telegram/test", dependencies=[Depends(check_csrf)])
def telegram_test(user=Depends(boss_user)):
    if not telegram.configured():
        raise FormError("Telegram is not connected yet. Press Connect Telegram first.")
    if not telegram.send("✅ Hisab CRM is connected to this chat. Send /help to see what I can do."):
        raise FormError("Telegram did not accept the message. Check the bot token.")
    return go("/more", "Test message sent")


@router.post("/telegram/connect", dependencies=[Depends(check_csrf)])
def telegram_connect(user=Depends(boss_user)):
    if not telegram.token():
        raise FormError("Add the Telegram bot token first")
    bot.new_code()
    return go("/more", "Now tap the Open Telegram button below and press Start")


@router.post("/telegram/disconnect", dependencies=[Depends(check_csrf)])
def telegram_disconnect(user=Depends(boss_user)):
    db.run("DELETE FROM meta WHERE key IN ('telegram_chat', 'telegram_code')")
    note(user, "Disconnected Telegram chat")
    return go("/more", "Telegram chat disconnected")


@router.post("/telegram/token", dependencies=[Depends(check_csrf)])
async def telegram_token(request: Request, user=Depends(boss_user)):
    """Teams other than the owner's shop use their own bot: the token is saved here."""
    if config.team() == "main":
        raise FormError("The main shop bot token is set in .env")
    form = await request.form()
    token = str(form.get("token") or "").strip()
    if not re.fullmatch(r"\d{6,}:[A-Za-z0-9_-]{20,}", token):
        raise FormError("That does not look like a bot token (from @BotFather)")
    db.run("DELETE FROM meta WHERE key IN ('telegram_chat', 'telegram_code')")
    db.run("INSERT OR REPLACE INTO meta VALUES('telegram_token', ?)", token)
    note(user, "Saved the Telegram bot token")
    return go("/more", "Bot token saved. Now press Connect Telegram")
