"""Telegram bot: connect from Settings with one tap, then work from the chat.

Only the connected chat is obeyed. Everything done here is written to the activity log
as the boss, with [Telegram] at the end.
"""
import logging
import re
import secrets
import threading
from datetime import timedelta

from . import config, billing, db, jobs, telegram
from .util import FormError, inr, next_due, nice_date, now, paise, today

log = logging.getLogger("hisab.bot")
CODE_MINUTES = 15
HELP = ("🤖 Hisab CRM\n"
        "/due - card bills and pending amount, with Mark paid buttons\n"
        "/today - today's report\n"
        "/pending - orders waiting for delivery\n"
        "/stock - delivered items in catalog\n"
        "/udhaar - who owes what\n"
        "/expense Chai 40 - add an expense\n"
        "/help - this list")


def boss() -> dict:
    row = db.one("SELECT id, name, username, role FROM users WHERE role='boss' AND active=1 ORDER BY id")
    return {**dict(row), "boss": True, "via": "telegram"} if row else None


# ---------- connecting ----------
def new_code() -> str:
    code = secrets.token_urlsafe(6).replace("-", "a").replace("_", "b")
    db.run("INSERT OR REPLACE INTO meta VALUES('telegram_code', ?)",
           f"{code}|{(now() + timedelta(minutes=CODE_MINUTES)).isoformat()}")
    return code


def live_code() -> str:
    saved = db.one("SELECT value FROM meta WHERE key='telegram_code'")
    if saved:
        code, until = saved["value"].split("|")
        if now().isoformat() < until:
            return code
    return ""


def connect(chat: str, code: str) -> str:
    good = live_code()
    if not good or not secrets.compare_digest(code, good):
        return "That connect link has expired. Open Settings in the CRM and press Connect Telegram again."
    with db.connect() as con:
        con.execute("INSERT OR REPLACE INTO meta VALUES('telegram_chat', ?)", (chat,))
        con.execute("DELETE FROM meta WHERE key='telegram_code'")
        user = boss()
        if user:
            con.execute("INSERT INTO activity(user_id, at, text) VALUES(?,?,?)",
                        (user["id"], now().isoformat(timespec="seconds"), "Connected Telegram chat"))
    return "✅ Connected. Card due reminders, delivery alerts and the daily report will come here.\n\n" + HELP


# ---------- commands ----------
def card_lines(only_unpaid=False):
    on = now().date()
    text, buttons = [], []
    for card in db.rows("SELECT * FROM cards WHERE active=1 ORDER BY ref_name"):
        pending = db.one("SELECT COALESCE(SUM(amount),0) v FROM orders WHERE card_id=? AND card_status='pending' "
                         "AND status!='cancelled'", card["id"])["v"]
        line = f"💳 {card['ref_name']} •••• {card['last4']}"
        due = next_due(card["id"], card["due_day"], on) if card["due_day"] else None
        if due:
            days = (due - on).days
            line += f"\n   Due {nice_date(due.isoformat())} ({'today' if days == 0 else f'{days} day(s)' if days > 0 else 'overdue'})"
            buttons.append([(f"✅ {card['ref_name']} bill paid", f"paid:{card['id']}:{due.isoformat()}")])
        line += f"\n   Unpaid orders: {inr(pending)}"
        if card["credit_limit"]:
            line += f"\n   Limit {inr(card['credit_limit'])} · available {inr(card['credit_limit'] - pending)}"
        text.append(line)
    return text, buttons


def cmd_due():
    text, buttons = card_lines()
    return ("\n\n".join(text) if text else "No cards saved yet."), buttons


def cmd_pending():
    found = db.rows("SELECT model, variant, platform, expected_date FROM orders WHERE status='ordered' "
                    "ORDER BY expected_date='' , expected_date LIMIT 25")
    total = db.one("SELECT COUNT(*) n FROM orders WHERE status='ordered'")["n"]
    if not found:
        return "Nothing is waiting for delivery.", None
    lines = [f"- {o['model']} {o['variant'] or ''} ({o['platform'] or '-'})"
             + (f", expected {nice_date(o['expected_date'])}" if o["expected_date"] else "") for o in found]
    return f"⏳ Pending delivery: {total}\n" + "\n".join(lines) + ("\n..." if total > len(found) else ""), None


def cmd_stock():
    found = db.rows("SELECT model, variant, serial, amount FROM orders WHERE status='delivered' "
                    "AND sold_date IS NULL ORDER BY delivered_date DESC LIMIT 25")
    total = db.one("SELECT COUNT(*) n, COALESCE(SUM(amount),0) v FROM orders WHERE status='delivered' "
                   "AND sold_date IS NULL")
    if not found:
        return "Catalog is empty.", None
    lines = [f"- {o['model']} {o['variant'] or ''}  {o['serial'] or ''}" for o in found]
    return f"📦 In catalog: {total['n']} ({inr(total['v'])})\n" + "\n".join(lines) + ("\n..." if total["n"] > len(found) else ""), None


def cmd_udhaar():
    from .routes.khata import BALANCE
    rows = db.rows(f"SELECT c.name, {BALANCE} AS balance FROM contacts c LEFT JOIN khata k ON k.contact_id=c.id "
                   "GROUP BY c.id HAVING balance != 0 ORDER BY ABS(balance) DESC")
    if not rows:
        return "Udhaar is clear.", None
    lene = sum(r["balance"] for r in rows if r["balance"] > 0)
    dene = -sum(r["balance"] for r in rows if r["balance"] < 0)
    lines = [f"- {r['name']}: {inr(abs(r['balance']))} {'lene' if r['balance'] > 0 else 'dene'}" for r in rows[:25]]
    return f"₹ Mujhe lene hain {inr(lene)}\nMujhe dene hain {inr(dene)}\n\n" + "\n".join(lines), None


def cmd_expense(argument: str):
    found = re.fullmatch(r"(.+?)\s+([\d,.]+)", argument.strip())
    if not found:
        return "Send it like: /expense Chai 40", None
    try:
        amount = paise(found[2], "Amount")
    except FormError as error:
        return str(error), None
    if not amount:
        return "Amount must be more than 0", None
    user = boss()
    name = found[1].strip()[:80]
    with db.connect() as con:
        con.execute("INSERT INTO expenses(name, amount, spent_date, note, created_by, created_at) VALUES(?,?,?,?,?,?)",
                    (name, amount, today(), "", user["id"], now().isoformat(timespec="seconds")))
        con.execute("INSERT INTO activity(user_id, at, text) VALUES(?,?,?)",
                    (user["id"], now().isoformat(timespec="seconds"), f"Added expense: {name} {inr(amount)} [Telegram]"))
    return f"✅ Expense saved: {name} {inr(amount)}", None


def pay_bill(card_id: str, due_text: str) -> str:
    card = db.one("SELECT * FROM cards WHERE id=?", int(card_id))
    if not card:
        return "Card not found"
    if db.one("SELECT 1 FROM card_paid WHERE card_id=? AND due_date=?", card["id"], due_text):
        return f"{card['ref_name']} bill was already marked paid."
    try:
        due = now().date().fromisoformat(due_text)
    except ValueError:
        return "This button is old."
    with db.connect() as con:
        count = billing.mark_paid(con, boss(), card, due)
    return (f"✅ {card['ref_name']} bill ({nice_date(due_text)}) marked paid. No more reminders for it."
            + (f"\n{count} flat order(s) on this bill marked paid too." if count else ""))


# ---------- incoming messages ----------
def handle(update: dict):
    """One Telegram update (a message or a button press)."""
    query = update.get("callback_query")
    if query:
        chat = str(query["message"]["chat"]["id"])
        if chat != telegram.chat_id():
            return telegram.call("answerCallbackQuery", {"callback_query_id": query["id"], "text": "Not allowed"})
        data = str(query.get("data", ""))
        if data.startswith("paid:"):
            _, card_id, due = data.split(":", 2)
            reply = pay_bill(card_id, due)
            telegram.call("answerCallbackQuery", {"callback_query_id": query["id"], "text": reply[:190]})
            telegram.call("editMessageReplyMarkup", {"chat_id": chat, "message_id": query["message"]["message_id"],
                                                     "reply_markup": {"inline_keyboard": []}})
            telegram.send(reply, to=chat)
        else:
            telegram.call("answerCallbackQuery", {"callback_query_id": query["id"]})
        return
    message = update.get("message") or {}
    text = str(message.get("text") or "").strip()
    if not text or "chat" not in message:
        return
    chat = str(message["chat"]["id"])
    command, _, argument = text.partition(" ")
    command = command.split("@")[0].lower()
    if command == "/start" and argument.strip():
        return telegram.send(connect(chat, argument.strip()), to=chat)
    if chat != telegram.chat_id():
        return telegram.send("This bot is private. Open Settings in the CRM and press Connect Telegram.", to=chat)
    if command in ("/start", "/help"):
        return telegram.send(HELP, to=chat)
    actions = {"/due": cmd_due, "/cards": cmd_due, "/pending": cmd_pending, "/stock": cmd_stock,
               "/udhaar": cmd_udhaar, "/today": lambda: (jobs.daily_report(today()), None)}
    if command == "/expense":
        reply, buttons = cmd_expense(argument)
    elif command in actions:
        reply, buttons = actions[command]()
    else:
        reply, buttons = "I did not understand that.\n\n" + HELP, None
    telegram.send(reply, buttons=buttons, to=chat)


def poll(stop: threading.Event, slug: str = "main"):
    with config.using(slug):
        offset = 0
        while not stop.is_set():
            if not telegram.token():
                if slug != "main":
                    return  # the supervisor starts it again when a token is saved
                stop.wait(30)
                continue
            updates = telegram.call("getUpdates", {"offset": offset, "timeout": 25, "allowed_updates": ["message", "callback_query"]}, 40)
            if updates is None:
                stop.wait(10)
                continue
            for update in updates:
                offset = update["update_id"] + 1
                try:
                    handle(update)
                except Exception:
                    log.exception("bot update failed")


def start(stop: threading.Event):
    """One bot listener for the main shop, and one for every team that saved its own bot token."""
    from . import teams
    running = {}

    def supervise():
        while not stop.is_set():
            for team in teams.all_teams():
                slug = team["slug"]
                if running.get(slug) and running[slug].is_alive():
                    continue
                with config.using(slug):
                    has_token = bool(telegram.token())
                if has_token and team["active"]:
                    running[slug] = threading.Thread(target=poll, args=(stop, slug), daemon=True, name=f"hisab-bot-{slug}")
                    running[slug].start()
            stop.wait(30)

    threading.Thread(target=poll, args=(stop,), daemon=True, name="hisab-bot").start()
    threading.Thread(target=supervise, daemon=True, name="hisab-bot-teams").start()
