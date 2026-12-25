"""Background jobs: card due reminders, daily report, daily backup."""
import logging
import sqlite3
import threading
from datetime import datetime, timedelta

from . import config, db, telegram, util
from .util import inr, nice_date

log = logging.getLogger("hisab.jobs")
KEEP_BACKUPS = 30


def reminder_hours():
    hours = sorted({int(h) for h in config.env("REMINDER_HOURS", "0,6,12,18").split(",") if h.strip()})
    return [h for h in hours if 0 <= h <= 23] or [0, 6, 12, 18]


def current_slot(now: datetime) -> str:
    past = [h for h in reminder_hours() if h <= now.hour]
    day = now.date() if past else now.date() - timedelta(days=1)
    hour = past[-1] if past else reminder_hours()[-1]
    return f"{day.isoformat()} {hour:02d}"


def send_card_reminders(now: datetime) -> int:
    from . import teams
    if not teams.plan()["paid"]:  # cards are a paid feature
        return 0
    sent = 0
    slot = current_slot(now)
    on = now.date()
    for card in db.rows("SELECT * FROM cards WHERE active=1 AND due_day IS NOT NULL"):
        due = util.active_due(card["due_day"], on)
        if not due:
            continue
        key = (card["id"], due.isoformat())
        if db.one("SELECT 1 FROM card_paid WHERE card_id=? AND due_date=?", *key):
            continue
        if db.one("SELECT 1 FROM reminder_log WHERE card_id=? AND due_date=? AND slot=?", *key, slot):
            continue
        days = (due - on).days
        when = "TODAY" if days == 0 else (f"in {days} day(s)" if days > 0 else "OVERDUE by 1 day")
        pending = db.one("SELECT COALESCE(SUM(amount),0) v FROM orders WHERE card_id=? "
                         "AND card_status='pending' AND status!='cancelled'", card["id"])["v"]
        text = (f"💳 Card bill due {when}\n{card['ref_name']} •••• {card['last4']}"
                f"{' (' + card['bank'] + ')' if card['bank'] else ''}\n"
                f"Due date: {nice_date(due.isoformat())}\nPending orders on this card: {inr(pending)}\n"
                "Press the button to stop these reminders.")
        if telegram.send(text, buttons=[[("✅ Mark bill paid", f"paid:{card['id']}:{due.isoformat()}")]]):
            # only logged when delivered, so failures are retried
            db.run("INSERT INTO reminder_log VALUES(?,?,?)", *key, slot)
            sent += 1
    return sent


def daily_report(day: str) -> str:
    count = lambda sql: db.one(sql, day)
    added = count("SELECT COUNT(*) n, COALESCE(SUM(amount),0) v FROM orders WHERE substr(created_at,1,10)=?")
    delivered = count("SELECT COUNT(*) n FROM orders WHERE delivered_date=? AND status='delivered'")
    sold = count("SELECT COUNT(*) n, COALESCE(SUM(sold_price),0) v, "
                 "COALESCE(SUM(sold_price-amount-commission),0) p FROM orders WHERE sold_date=?")
    spent = count("SELECT COALESCE(SUM(amount),0) v FROM expenses WHERE spent_date=?")["v"]
    late = db.rows("SELECT model, variant, platform, expected_date FROM orders WHERE status='ordered' "
                   "AND expected_date!='' AND expected_date<? ORDER BY expected_date LIMIT 10", day)
    lines = [f"📊 Daily report - {nice_date(day)}",
             f"Orders added: {added['n']} ({inr(added['v'])})",
             f"Delivered: {delivered['n']}",
             f"Sold: {sold['n']} ({inr(sold['v'])})",
             f"Profit on sales: {inr(sold['p'])}",
             f"Expenses: {inr(spent)}",
             f"Net: {inr(sold['p'] - spent)}"]
    if late:
        lines.append("\n⏰ Late deliveries:")
        lines += [f"- {o['model']} {o['variant'] or ''} ({o['platform'] or '-'}), "
                  f"expected {nice_date(o['expected_date'])}" for o in late]
    return "\n".join(lines)


def make_backup():
    folder = config.data_dir() / "backups"
    folder.mkdir(exist_ok=True)
    target = folder / f"crm-{util.now():%Y%m%d-%H%M%S}.db"
    source, copy = sqlite3.connect(db.db_path()), sqlite3.connect(target)
    try:
        source.backup(copy)
        copy.execute("DELETE FROM sessions")
        copy.commit()
    finally:
        source.close()
        copy.close()
    for old in sorted(folder.glob("crm-*.db"))[:-KEEP_BACKUPS]:
        old.unlink()
    return target


def run_daily(now: datetime):
    day = now.date().isoformat()
    last = db.one("SELECT value FROM meta WHERE key='last_daily'")
    if now.hour < int(config.env("REPORT_HOUR", "21")) or (last and last["value"] == day):
        return
    db.run("INSERT OR REPLACE INTO meta VALUES('last_daily', ?)", day)
    backup = make_backup()
    telegram.send(daily_report(day))
    if config.env("BACKUP_TO_TELEGRAM") == "1":
        telegram.send_file(backup, f"Backup {day}")


def tick(now: datetime = None):
    now = now or util.now()
    from . import teams
    for slug in ["main"] + [t["slug"] for t in teams.all_teams() if t["active"]]:
        with config.using(slug):
            for job in (send_card_reminders, run_daily):
                try:
                    job(now)
                except Exception:
                    log.exception("job %s failed (%s)", job.__name__, slug)


def start(stop: threading.Event):
    def loop():
        while not stop.is_set():
            tick()
            stop.wait(60)

    threading.Thread(target=loop, daemon=True, name="hisab-jobs").start()
