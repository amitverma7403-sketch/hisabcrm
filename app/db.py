import sqlite3
from contextlib import contextmanager

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE, name TEXT NOT NULL,
  password TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'staff', active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS sessions(
  token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL, csrf TEXT NOT NULL, expires TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cards(
  id INTEGER PRIMARY KEY, ref_name TEXT NOT NULL, holder TEXT, bank TEXT, owner_type TEXT,
  number_enc BLOB, last4 TEXT NOT NULL, bill_day INTEGER, due_day INTEGER, notes TEXT,
  active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS card_paid(
  card_id INTEGER NOT NULL, due_date TEXT NOT NULL, paid_at TEXT NOT NULL,
  PRIMARY KEY(card_id, due_date));
CREATE TABLE IF NOT EXISTS reminder_log(
  card_id INTEGER NOT NULL, due_date TEXT NOT NULL, slot TEXT NOT NULL,
  PRIMARY KEY(card_id, due_date, slot));
CREATE TABLE IF NOT EXISTS contacts(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, mobile TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL DEFAULT 'customer', permanent INTEGER NOT NULL DEFAULT 0,
  created_by INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS orders(
  id INTEGER PRIMARY KEY,
  category TEXT NOT NULL, gst TEXT NOT NULL DEFAULT '', model TEXT NOT NULL, variant TEXT,
  platform TEXT, order_ref TEXT, amount INTEGER NOT NULL, order_date TEXT NOT NULL,
  card_id INTEGER, card_ref TEXT, card_last4 TEXT,
  pay_type TEXT NOT NULL DEFAULT 'flat', emi_months INTEGER, emi_amount INTEGER,
  order_mobile TEXT, order_email TEXT,
  card_status TEXT NOT NULL DEFAULT 'pending',
  commission INTEGER NOT NULL DEFAULT 0, commission_paid INTEGER NOT NULL DEFAULT 0,
  expected_date TEXT, notes TEXT,
  status TEXT NOT NULL DEFAULT 'ordered',
  delivered_date TEXT, delivered_by INTEGER, serial TEXT, serial2 TEXT,
  cancelled_date TEXT,
  buyer_id INTEGER, sold_price INTEGER, sold_date TEXT, sold_by INTEGER,
  created_by INTEGER NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS khata(
  id INTEGER PRIMARY KEY, contact_id INTEGER NOT NULL, kind TEXT NOT NULL, amount INTEGER NOT NULL,
  entry_date TEXT NOT NULL, note TEXT, order_id INTEGER, created_by INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS expenses(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, amount INTEGER NOT NULL, spent_date TEXT NOT NULL,
  note TEXT, created_by INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS activity(
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, at TEXT NOT NULL, text TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bills(
  id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL, stored TEXT NOT NULL, original TEXT,
  uploaded_by INTEGER NOT NULL, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bookings(
  id INTEGER PRIMARY KEY, party_name TEXT NOT NULL, party_mobile TEXT, model TEXT NOT NULL, variant TEXT,
  category TEXT, gst TEXT, units INTEGER NOT NULL DEFAULT 1, received_units INTEGER NOT NULL DEFAULT 0,
  rate INTEGER NOT NULL DEFAULT 0, advance INTEGER NOT NULL DEFAULT 0, booked_date TEXT NOT NULL,
  expected_date TEXT, status TEXT NOT NULL DEFAULT 'open', note TEXT, created_by INTEGER NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS teams(slug TEXT PRIMARY KEY, name TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS blocks(
  ip TEXT PRIMARY KEY, reason TEXT NOT NULL, created_at TEXT NOT NULL, hits INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS payments(
  order_id TEXT PRIMARY KEY, slug TEXT NOT NULL, base INTEGER NOT NULL, gst INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'created', payment_id TEXT, created_at TEXT NOT NULL, paid_at TEXT);
"""


NEW_COLUMNS = [("cards", "expiry", "TEXT"), ("cards", "cvv_enc", "BLOB"), ("cards", "credit_limit", "INTEGER"), ("expenses", "created_at", "TEXT"),
               ("activity", "order_id", "INTEGER"), ("teams", "plan_until", "TEXT"), ("teams", "email", "TEXT"),
               ("users", "email", "TEXT"), ("payments", "kind", "TEXT DEFAULT 'razorpay'"),
               ("payments", "days", "INTEGER"), ("payments", "invoice_no", "TEXT"), ("payments", "note", "TEXT")]


def db_path():
    return config.data_dir() / "crm.db"


@contextmanager
def connect(watch=True):
    con = sqlite3.connect(db_path(), timeout=15)
    con.row_factory = sqlite3.Row
    before = con.total_changes
    changed = False
    try:
        yield con
        con.commit()
        changed = con.total_changes != before
    except BaseException:
        con.rollback()
        raise
    finally:
        con.close()


def init():
    with connect() as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript(SCHEMA)
        for table, column, kind in NEW_COLUMNS:  # upgrades an older database in place
            if column not in [r["name"] for r in con.execute(f"PRAGMA table_info({table})")]:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
                if (table, column) == ("teams", "plan_until"):  # teams made by the owner before plans existed stay free of charge
                    con.execute("UPDATE teams SET plan_until='2099-12-31'")
        # "Cash" is always there; created_by 0 means every team member can use it
        cash = con.execute("SELECT id FROM contacts WHERE lower(name)='cash' AND mobile='' ORDER BY id").fetchone()
        if cash:
            con.execute("UPDATE contacts SET created_by=0, permanent=1 WHERE id=?", (cash["id"],))
        else:
            con.execute("INSERT INTO contacts(name, mobile, kind, permanent, created_by) VALUES('Cash','','other',1,0)")


def rows(sql, *args):
    with connect() as con:
        return con.execute(sql, args).fetchall()


def one(sql, *args):
    with connect() as con:
        return con.execute(sql, args).fetchone()


def run(sql, *args):
    with connect() as con:
        return con.execute(sql, args).lastrowid
