import io
import re
from datetime import date, datetime

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app import config, db, jobs, security, telegram, util
from app.main import create_app

IMEI = "356938035643809"
GOOGLE = {}
HUMAN = {"ms": 3000, "moves": 6, "touch": 0, "keys": 0, "scroll": 0, "fake": 0}


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    sent = []
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "secret")
    from app.routes import public
    GOOGLE.clear()
    GOOGLE.update(email="new@shop.in", email_verified=True, name="New Boss")
    monkeypatch.setattr(public, "google_profile", lambda code, redirect: dict(GOOGLE))
    security.reset_abuse()
    monkeypatch.setattr(telegram, "send", lambda text, buttons=None, to=None: sent.append(text) or True)
    monkeypatch.setattr(telegram, "send_later", lambda text: sent.append(text))
    security._fails.clear()
    app = create_app(run_jobs=False)
    db.init()
    for username, role in (("boss", "boss"), ("ravi", "staff")):
        db.run("INSERT INTO users(username,name,password,role) VALUES(?,?,?,?)",
               username, username.title(), security.hash_password("password123"), role)

    def login(username):
        client = TestClient(app)
        response = client.post("/login", data={"username": username, "password": "password123"})
        assert response.status_code == 200
        client.csrf = re.search(r'name="csrf" value="([^"]+)"', client.get("/more").text).group(1)
        client.submit = lambda url, **data: client.post(url, data={"csrf": client.csrf, **data},
                                                      headers={"referer": "http://testserver/more"},
                                                      follow_redirects=False)
        return client

    return login, sent


def add_order(client, **extra):
    data = {"category": "mobile", "model": "iQOO 13", "variant": "12/256", "amount": "50,000",
            "order_date": util.today(), "platform": "Amazon", "card_id": "", "pay_type": "flat",
            "commission": "500", **extra}
    response = client.submit("/orders/new", **data)
    assert "err=" not in response.headers["location"], response.headers["location"]
    return db.one("SELECT MAX(id) v FROM orders")["v"]


def add_card(boss, **extra):
    boss.submit("/cards/new", ref_name="Papa HDFC", number="4111 1111 1111 1234", bill_day="1", due_day="20", **extra)
    return db.one("SELECT * FROM cards")


def test_full_flow_and_profit(site):
    login, sent = site
    boss = login("boss")
    card = add_card(boss)
    order = add_order(boss, card_id=str(card["id"]))
    assert boss.submit(f"/orders/{order}/delivered", serial="123").headers["location"].count("err=")
    boss.submit(f"/orders/{order}/delivered", serial=IMEI)
    assert IMEI in sent[-1] and "Papa HDFC" in sent[-1] and "4111111111111234" not in sent[-1]
    assert IMEI in boss.get("/orders?view=stock").text

    other = add_order(boss)
    assert "already" in boss.submit(f"/orders/{other}/delivered", serial=IMEI).headers["location"]

    boss.submit(f"/orders/{order}/sold", buyer="Sharma Mobiles", buyer_mobile="9999999999",
              buyer_kind="shopkeeper", price="55000", received="40000")
    row = db.one("SELECT * FROM orders WHERE id=?", order)
    assert util.profit(row) == 450000  # 55000 - 50000 - 500, in paise
    assert "₹15,000" in boss.get("/khata").text
    assert "₹4,500" in boss.get("/orders?view=sold").text

    boss.submit(f"/orders/{order}/unsell")
    assert not db.rows("SELECT * FROM khata")


def test_cancel_restore_and_laptop(site):
    login, _ = site
    boss = login("boss")
    order = add_order(boss, category="laptop", gst="with", model="HP Victus")
    boss.submit(f"/orders/{order}/cancel")
    assert "HP Victus" in boss.get("/orders?view=cancelled").text
    boss.submit(f"/orders/{order}/restore")
    boss.submit(f"/orders/{order}/delivered", serial="5cd-123 abc")
    row = db.one("SELECT * FROM orders WHERE id=?", order)
    assert (row["serial"], row["gst"], row["status"]) == ("5CD123ABC", "with", "delivered")


def test_staff_limits(site):
    login, _ = site
    boss, ravi = login("boss"), login("ravi")
    card = add_card(boss)
    secret = add_order(boss, model="Boss Phone")
    mine = add_order(ravi, model="Ravi Phone", card_id=str(card["id"]))
    page = ravi.get("/orders").text
    assert "Ravi Phone" in page and "Boss Phone" not in page
    assert ravi.get(f"/orders/{secret}").status_code == 403
    assert ravi.submit(f"/orders/{secret}/cancel").status_code == 403
    for url in ("/cards", "/cards/new", f"/cards/{card['id']}/edit", "/team", "/team/report",
                "/export.xlsx", "/backup.db"):
        assert ravi.get(url).status_code == 403, url
    assert "4111111111111234" not in ravi.get("/orders/new").text
    ravi.submit(f"/orders/{mine}/delivered", serial=IMEI)
    ravi.submit(f"/orders/{mine}/sold", buyer="Walk in", price="60000")
    assert "Profit" not in ravi.get(f"/orders/{mine}").text
    assert "Profit" not in ravi.get("/").text
    report = boss.get("/team/report").text
    assert "Ravi Phone" in report and "Walk in" in report


def test_card_number_encrypted_and_copyable(site):
    login, _ = site
    boss = login("boss")
    card = add_card(boss)
    assert b"4111111111111234" not in card["number_enc"]
    assert 'data-copy="4111111111111234"' in boss.get("/cards").text


def test_csrf_and_login_required(site):
    login, _ = site
    boss = login("boss")
    assert boss.post("/expenses", data={"name": "x", "amount": "1"}).status_code == 403
    anonymous = TestClient(boss.app)
    assert anonymous.get("/cards", follow_redirects=False).headers["location"] == "/login"


def test_expense_khata_export(site):
    login, _ = site
    boss = login("boss")
    boss.submit("/expenses", name="=HYPERLINK(1)", amount="250", spent_date=util.today())
    boss.submit("/khata/contact", name="Mama ji", mobile="98", kind="family", permanent="1")
    contact = db.one("SELECT id FROM contacts")["id"]
    assert "Mama ji" in boss.get("/khata").text  # permanent shows even at zero
    boss.submit(f"/khata/{contact}/entry", kind="dene", amount="1000")
    boss.submit(f"/khata/{contact}/entry", kind="diya", amount="400")
    assert "₹600" in boss.get(f"/khata/{contact}").text
    book = load_workbook(io.BytesIO(boss.get("/export.xlsx").content))
    assert book["Expenses"]["B2"].data_type == "s"
    assert book["Udhaar"]["D2"].value == 600
    assert boss.get("/backup.db").content.startswith(b"SQLite")


def at(day, hour):
    return datetime(2027, 3, day, hour, 5, tzinfo=config.TZ)


def test_reminder_window(site):
    login, sent = site
    add_card(login("boss"))  # due on the 20th
    for day in range(15, 25):
        for hour in (0, 6, 12, 18):
            jobs.send_card_reminders(at(day, hour))
            jobs.send_card_reminders(at(day, hour))  # same slot: no duplicate
    assert len(sent) == 16  # 18, 19, 20, 21 March x 4 times
    assert "in 2 day" in sent[0] and "OVERDUE" in sent[-1]


def test_paid_bill_stops_reminders(site, monkeypatch):
    login, sent = site
    boss = login("boss")
    card = add_card(boss)
    order = add_order(boss, card_id=str(card["id"]), order_date="2027-02-25")
    emi = add_order(boss, card_id=str(card["id"]), order_date="2027-02-25", pay_type="emi")
    from app.routes import cards
    monkeypatch.setattr(cards, "now", lambda: at(18, 9))
    boss.submit(f"/cards/{card['id']}/paid", due="2027-03-20", orders="1")
    assert jobs.send_card_reminders(at(19, 12)) == 0
    status = lambda i: db.one("SELECT card_status s FROM orders WHERE id=?", i)["s"]
    assert (status(order), status(emi)) == ("paid", "pending")


def test_dates():
    assert util.active_due(31, date(2027, 2, 26)) == date(2027, 2, 28)
    assert util.active_due(1, date(2027, 1, 30)) == date(2027, 2, 1)
    assert util.active_due(31, date(2027, 1, 1)) == date(2026, 12, 31)
    assert util.inr(12345678900) == "₹12,34,56,789"


def test_other_category_and_typed_site(site):
    login, _ = site
    boss = login("boss")
    order = add_order(boss, category="other", model="Watch", platform="__other__", platform_other="Reliance")
    row = db.one("SELECT * FROM orders WHERE id=?", order)
    assert (row["category"], row["platform"]) == ("other", "Reliance")
    boss.submit(f"/orders/{order}/delivered", serial="ab-12")
    assert db.one("SELECT serial FROM orders WHERE id=?", order)["serial"] == "AB12"
    assert "<option >Reliance</option>" in boss.get("/orders/new").text


def test_duplicate(site):
    login, _ = site
    boss = login("boss")
    card = add_card(boss)
    order = add_order(boss)
    boss.submit(f"/orders/{order}/duplicate", copies="3", card_id=str(card["id"]), pay_type="emi", amount="")
    rows = db.rows("SELECT * FROM orders WHERE id!=?", order)
    assert len(rows) == 3
    assert {(r["card_last4"], r["pay_type"], r["amount"], r["status"], r["card_status"]) for r in rows} \
        == {("1234", "emi", 5000000, "ordered", "pending")}
    assert "err=" in boss.submit(f"/orders/{order}/duplicate", copies="500").headers["location"]


def test_bulk_sell(site):
    login, _ = site
    boss, ravi = login("boss"), login("ravi")
    ids = []
    for n in range(3):
        ids.append(add_order(boss))
        boss.submit(f"/orders/{ids[-1]}/delivered", serial=f"35693803564380{n}")
    query = "&".join(f"id={i}" for i in ids)
    assert "Sell 3 item" in boss.get(f"/orders/bulk-sell?{query}").text
    assert ravi.get(f"/orders/bulk-sell?{query}").status_code == 403
    data = {f"price_{i}": "52000" for i in ids}
    boss.submit("/orders/bulk-sell", id=ids, buyer="Sharma", buyer_mobile="98", received="100000", **data)
    assert db.one("SELECT COUNT(*) n FROM orders WHERE sold_date IS NOT NULL")["n"] == 3
    assert db.one("SELECT COUNT(*) n FROM contacts WHERE name!='Cash'")["n"] == 1
    assert db.one("SELECT SUM(amount) v FROM khata")["v"] == (156000 - 100000) * 100
    assert "err=" in boss.submit("/orders/bulk-sell", id=ids, buyer="Again", **data).headers["location"]


def test_card_expiry_cvv(site):
    login, _ = site
    boss = login("boss")
    boss.submit("/cards/new", ref_name="Amit HDFC", number="4111111111111234", expiry="8/2029", cvv="987")
    card = db.one("SELECT * FROM cards")
    assert card["expiry"] == "08/29" and b"987" != card["cvv_enc"]
    page = boss.get("/cards").text
    assert '<code>987</code>' in page and 'data-copy="4111111111111234"' in page
    again = boss.submit("/cards/new", ref_name="Twice", number="4111 1111 1111 1234")
    assert "already" in again.headers["location"]
    assert "987" not in boss.get("/orders/new").text


def test_old_database_is_upgraded(tmp_path, monkeypatch):
    import sqlite3
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    old = sqlite3.connect(tmp_path / "crm.db")
    old.executescript("CREATE TABLE cards(id INTEGER PRIMARY KEY, ref_name TEXT, last4 TEXT);"
                      "CREATE TABLE expenses(id INTEGER PRIMARY KEY, name TEXT, amount INTEGER);"
                      "INSERT INTO cards VALUES(1,'Keep me','1111');")
    old.commit()
    old.close()
    db.init()
    db.init()
    assert db.one("SELECT ref_name, expiry, cvv_enc FROM cards")["ref_name"] == "Keep me"


def upload(client, url, data=b"%PDF-1.4 test bill", name="bill.pdf", **fields):
    return client.post(url, data={"csrf": client.csrf, **fields}, files={"bill": (name, data)},
                       headers={"referer": "http://testserver/more"}, follow_redirects=False)


def test_gst_item_needs_bill_before_sale(site):
    login, _ = site
    boss = login("boss")
    order = add_order(boss, category="laptop", gst="with")
    boss.submit(f"/orders/{order}/delivered", serial="SN12345")
    sale = {"buyer": "Sharma", "price": "60000", "received": "60000"}
    assert "bill" in boss.submit(f"/orders/{order}/sold", **sale).headers["location"]
    assert "bill+first" in boss.get(f"/orders/bulk-sell?id={order}").text or "GST bill first" in boss.get(f"/orders/bulk-sell?id={order}").text
    boss.submit("/orders/bulk-sell", ids=str(order), buyer="Sharma", **{f"price_{order}": "60000"})
    assert db.one("SELECT sold_date FROM orders WHERE id=?", order)["sold_date"] is None

    assert "err=" in upload(boss, f"/orders/{order}/bill", b"<script>alert(1)</script>", "x.pdf").headers["location"]
    assert "err=" not in upload(boss, f"/orders/{order}/sold", **sale).headers["location"]
    assert db.one("SELECT sold_date FROM orders WHERE id=?", order)["sold_date"]

    bill = db.one("SELECT * FROM bills")
    response = boss.get(f"/bills/{bill['id']}")
    assert response.headers["content-type"] == "application/pdf" and response.content.startswith(b"%PDF")
    ravi = login("ravi")
    assert ravi.get(f"/bills/{bill['id']}").status_code == 403
    assert upload(ravi, f"/orders/{order}/bill").status_code == 403
    assert ravi.submit(f"/bills/{bill['id']}/delete").status_code == 403

    path = config.data_dir() / "bills" / bill["stored"]
    boss.submit(f"/orders/{order}/delete")
    assert not path.exists() and not db.one("SELECT * FROM bills")


def test_edit_everything_and_logs(site):
    login, _ = site
    boss, ravi = login("boss"), login("ravi")
    order = add_order(ravi, order_ref="OLD-1", order_email="a@x.com")
    ravi.submit(f"/orders/{order}/delivered", serial=IMEI)
    ravi.submit(f"/orders/{order}/sold", buyer="Sharma", price="55000", received="40000")
    base = {"category": "mobile", "model": "iQOO 13", "variant": "12/256", "amount": "50000", "platform": "Amazon",
            "order_date": util.today(), "card_id": "", "pay_type": "flat", "commission": "500",
            "order_ref": "NEW-2", "order_email": "b@x.com", "serial": IMEI, "delivered_date": util.today(),
            "sold_price": "56000", "sold_date": util.today()}
    response = ravi.submit(f"/orders/{order}/edit", **base)
    assert "err=" not in response.headers["location"], response.headers["location"]
    assert db.one("SELECT SUM(amount) v FROM khata WHERE order_id=?", order)["v"] == 1600000  # 56000 - 40000

    text = " | ".join(r["text"] for r in db.rows("SELECT text FROM activity"))
    assert "Order ID: OLD-1 → NEW-2" in text and "Mail ID: a@x.com → b@x.com" in text
    assert "Selling rate: ₹55,000 → ₹56,000" in text and "Logged in" in text
    assert "OLD-1 → NEW-2" in boss.get("/activity").text
    assert "OLD-1 → NEW-2" in boss.get(f"/orders/{order}").text
    ravi_id = db.one("SELECT id FROM users WHERE username='ravi'")["id"]
    assert "NEW-2" in boss.get(f"/activity?who={ravi_id}&period=today&q=NEW-2").text
    assert ravi.get("/activity").status_code == 403
    listing = ravi.get("/orders?view=sold").text
    assert f"/orders/{order}/edit" in listing and f"/orders/{order}/duplicate" in listing


def test_card_secrets_never_logged(site):
    login, _ = site
    boss = login("boss")
    card = add_card(boss, cvv="987", expiry="12/30")
    boss.submit(f"/cards/{card['id']}/edit", ref_name="Amit HDFC", number="5500 0000 0000 0004", cvv="654",
                expiry="11/31", bill_day="1", due_day="20")
    text = " | ".join(r["text"] for r in db.rows("SELECT text FROM activity"))
    assert "CVV changed" in text and "card number changed" in text
    for secret in ("987", "654", "4111111111111234", "5500000000000004"):
        assert secret not in text


def test_each_copy_gets_its_own_details(site):
    login, _ = site
    boss = login("boss")
    card = add_card(boss)
    order = add_order(boss, order_ref="FIRST", order_mobile="1", order_email="first@x.com")
    boss.submit(f"/orders/{order}/duplicate", copies="3", card_id="", copy_ref=["A", "B", ""],
                copy_mobile=["11", "22", ""], copy_email=["a@x.com", "b@x.com", ""],
                copy_card=["", str(card["id"]), "", ""])
    got = db.rows("SELECT order_ref, order_mobile, order_email, card_last4, card_status FROM orders "
                  "WHERE id>? ORDER BY id", order)
    assert [tuple(r) for r in got] == [("A", "11", "a@x.com", "", "na"), ("B", "22", "b@x.com", "1234", "pending"),
                                       ("", "", "", "", "na")]


def test_date_filter_everywhere(site):
    from datetime import timedelta
    login, _ = site
    boss = login("boss")
    day = lambda n: (util.now().date() + timedelta(days=n)).isoformat()
    add_order(boss, model="ArrivesTomorrow", expected_date=day(1), order_date=day(-1))
    add_order(boss, model="ArrivesToday", expected_date=day(0), order_date=day(0))
    page = boss.get("/orders?period=tomorrow").text
    assert "ArrivesTomorrow" in page and "ArrivesToday" not in page
    page = boss.get("/orders?period=yesterday&by=order").text
    assert "ArrivesTomorrow" in page and "ArrivesToday" not in page
    page = boss.get(f"/orders?period=custom&from={day(0)}&to={day(1)}").text
    assert "ArrivesTomorrow" in page and "ArrivesToday" in page

    boss.submit("/expenses", name="OldRent", amount="10", spent_date=day(-1))
    assert "OldRent" in boss.get("/expenses?period=yesterday").text
    assert "<b>OldRent</b>" not in boss.get("/expenses?period=today").text
    boss.submit("/khata/contact", name="Mohan", amount="500", entry="lene")
    assert "Entries · Today" in boss.get("/khata?period=today").text
    for path in ("/", "/orders?view=sold&", "/khata", "/khata/1", "/expenses", "/activity", "/team/report", "/bills"):
        for key in ("all", "today", "yesterday", "tomorrow", "month", "custom"):
            joiner = "" if path.endswith("&") else "?"
            assert boss.get(f"{path}{joiner}period={key}&from=bad").status_code == 200, (path, key)
    assert "Mohan" not in boss.get("/activity?period=yesterday").text


def test_download_all_bills(site):
    import zipfile
    login, _ = site
    boss, ravi = login("boss"), login("ravi")
    for serial in ("SN111111", "SN222222"):
        order = add_order(boss, category="laptop", gst="with", model="Vivobook")
        boss.submit(f"/orders/{order}/delivered", serial=serial)
        upload(boss, f"/orders/{order}/bill")
    archive = zipfile.ZipFile(io.BytesIO(boss.get("/bills.zip?period=today").content))
    assert len(archive.namelist()) == 2 and any("SN111111" in n for n in archive.namelist())
    assert "Vivobook" in boss.get("/bills").text
    assert ravi.get("/bills").status_code == 403 and ravi.get("/bills.zip").status_code == 403
    assert "attachment" in boss.get("/bills/1?download=1").headers["content-disposition"]


def test_delete_one_and_bulk_with_confirm(site):
    login, _ = site
    boss, ravi = login("boss"), login("ravi")
    ids = [add_order(boss, model=f"Del{i}") for i in range(4)]
    page = boss.get("/orders").text
    assert "data-delete-selected" in page and f'data-delete="/orders/{ids[0]}/delete"' in page
    assert "delete-dialog" not in ravi.get("/orders").text and "data-delete-selected" not in ravi.get("/orders").text
    assert ravi.submit(f"/orders/{ids[0]}/delete").status_code == 403
    assert ravi.submit("/orders/bulk-delete", id=[str(ids[0])]).status_code == 403
    assert "err=" in boss.submit("/orders/bulk-delete").headers["location"]

    assert "view=ordered" in boss.submit(f"/orders/{ids[0]}/delete", back="ordered").headers["location"]
    boss.submit("/orders/bulk-delete", id=[str(i) for i in ids[1:3]], back="ordered")
    left = [r["model"] for r in db.rows("SELECT model FROM orders")]
    assert left == ["Del3"]
    assert "Deleted order" in boss.get("/activity").text


def test_cash_and_inline_udhaar(site):
    login, _ = site
    boss, ravi = login("boss"), login("ravi")
    cash = db.one("SELECT * FROM contacts WHERE name='Cash'")
    assert cash["permanent"] == 1 and cash["created_by"] == 0
    page = ravi.get("/khata").text
    assert "Cash" in page and f'action="/khata/{cash["id"]}/entry"' in page
    ravi.submit(f"/khata/{cash['id']}/entry", kind="lene", amount="500", note="shop sale", **{"from": "list"})
    boss.submit(f"/khata/{cash['id']}/entry", kind="dene", amount="120", note="tea", **{"from": "list"})
    assert db.one("SELECT SUM(CASE kind WHEN 'lene' THEN amount ELSE -amount END) v FROM khata")["v"] == 38000
    assert "shop sale" in boss.get(f"/khata/{cash['id']}").text
    assert "err=" in boss.submit(f"/khata/{cash['id']}/permanent").headers["location"]
    boss.submit("/khata/contact", name="Cash", mobile="", amount="", permanent="1")
    assert db.one("SELECT COUNT(*) n FROM contacts WHERE lower(name)='cash'")["n"] == 1
    assert "principal" not in boss.get("/khata").text.lower() and "principal" not in boss.get("/expenses").text.lower()
    assert boss.post("/khata/principal", data={"csrf": boss.csrf}).status_code in (404, 405)


def test_telegram_connect_without_chat_id_and_commands(site, monkeypatch):
    from app import bot
    login, sent = site
    boss = login("boss")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    calls = []
    monkeypatch.setattr(telegram, "call", lambda method, payload, timeout=30: calls.append((method, payload)) or {})
    msg = lambda chat, text: {"update_id": 1, "message": {"chat": {"id": chat}, "text": text}}

    assert not telegram.configured()
    bot.handle(msg(555, "/due"))                       # strangers get nothing
    assert "private" in sent[-1]
    bot.handle(msg(555, "/start wrongcode"))
    assert not telegram.configured() and "expired" in sent[-1]

    boss.submit("/telegram/connect")
    code = bot.live_code()
    assert code
    bot.handle(msg(777, f"/start {code}"))              # tapping the link sends /start CODE
    assert telegram.chat_id() == "777" and telegram.configured() and not bot.live_code()
    bot.handle(msg(777, f"/start {code}"))
    assert "expired" in sent[-1]
    bot.handle(msg(999, "/expense Hack 5"))
    assert not db.one("SELECT * FROM expenses")

    card = add_card(boss, credit_limit="2,00,000")
    order = add_order(boss, card_id=str(card["id"]), amount="50,000")
    bot.handle(msg(777, "/expense Chai 40"))
    assert db.one("SELECT name, amount FROM expenses")["amount"] == 4000
    assert "[Telegram]" in boss.get("/activity").text
    bot.handle(msg(777, "/udhaar"))
    bot.handle(msg(777, "/pending")); assert "iQOO 13" in sent[-1]
    bot.handle(msg(777, "/due"))
    assert "Limit ₹2,00,000" in sent[-1] and "available ₹1,50,000" in sent[-1]

    # the reminder carries a button, pressing it marks the bill paid and stops further reminders
    shown = []
    monkeypatch.setattr(telegram, "send", lambda text, buttons=None, to=None: shown.append((text, buttons)) or True)
    jobs.send_card_reminders(datetime(*map(int, util.next_due(card["id"], 20, util.now().date()).isoformat().split("-")), 9))
    button = shown[-1][1][0][0]
    assert button[1].startswith(f"paid:{card['id']}:")
    update = {"callback_query": {"id": "q1", "data": button[1], "message": {"chat": {"id": 777}, "message_id": 5}}}
    bot.handle({"update_id": 2, **update})
    assert db.one("SELECT 1 FROM card_paid")
    assert any(m == "editMessageReplyMarkup" for m, _ in calls)
    bot.handle({"update_id": 3, **{"callback_query": {**update["callback_query"], "message": {"chat": {"id": 1}, "message_id": 5}}}})
    assert calls[-1][1].get("text") == "Not allowed"
    assert "bill was already" in (bot.pay_bill(str(card["id"]), button[1].split(":", 2)[2]))
    assert "Connected" in boss.get("/more").text


def test_card_limit_shown(site):
    login, _ = site
    boss = login("boss")
    card = add_card(boss, credit_limit="1,00,000")
    add_order(boss, card_id=str(card["id"]), amount="25,000")
    page = boss.get("/cards").text
    assert "₹1,00,000" in page and "Available" in page and "₹75,000" in page and "25%" in page
    assert "100000" in boss.get(f"/cards/{card['id']}/edit").text
    boss.submit(f"/cards/{card['id']}/edit", ref_name="Papa HDFC", number="4111 1111 1111 1234", credit_limit="2,00,000",
                bill_day="1", due_day="20")
    assert "Credit limit: ₹1,00,000 → ₹2,00,000" in boss.get("/activity").text
    assert "err=" in boss.submit(f"/cards/{card['id']}/edit", ref_name="x", number="4111 1111 1111 1234",
                                 credit_limit="abc").headers["location"]


def test_admin_panel_teams_are_separate(site):
    login, sent = site
    boss, ravi = login("boss"), login("ravi")
    assert 'href="/admin"' in boss.get("/more").text
    assert 'href="/admin"' not in ravi.get("/more").text          # only the owner sees the button
    assert ravi.get("/admin", follow_redirects=False).status_code == 403
    add_order(boss, model="Owner phone")

    made = boss.submit("/admin/teams", name="Rahul Mobiles", slug="rahul", boss_name="Rahul",
                       username="rahul", password="friendpass1")
    assert "err=" not in made.headers["location"], made.headers["location"]
    assert "Rahul Mobiles" in boss.get("/admin").text
    dup = boss.submit("/admin/teams", name="X", slug="rahul2", boss_name="R", username="boss", password="friendpass1")
    assert "err=" in dup.headers["location"]                       # username already used

    friend = login_as("rahul", "friendpass1", login)
    assert "Owner phone" not in friend.get("/orders?view=ordered").text   # completely separate data
    assert friend.get("/admin", follow_redirects=False).status_code == 403
    add_order(friend, model="Friend phone")
    assert "Friend phone" not in boss.get("/orders?view=ordered").text

    # the owner opens the friend's data to help, sees it, and exits
    opened = boss.submit("/admin/teams/rahul/view")
    assert opened.status_code == 303
    inside = boss.get("/orders?view=ordered").text
    assert "Friend phone" in inside and "Owner phone" not in inside and "Admin view" in inside
    assert boss.get("/admin", follow_redirects=False).status_code == 403
    boss.submit("/admin/exit")
    assert "Owner phone" in boss.get("/orders?view=ordered").text
    activity = boss.get("/activity").text
    assert "Opened team Rahul Mobiles" in activity

    # stop the team: friend cannot log in; owner can still reset the password
    boss.submit("/admin/teams/rahul/toggle")
    assert TestClient(boss.app).post("/login", data={"username": "rahul", "password": "friendpass1"}).url.path == "/login"
    boss.submit("/admin/teams/rahul/toggle")
    boss.submit("/admin/teams/rahul/reset", password="newfriendpass")
    login_as("rahul", "newfriendpass", login)


def login_as(username, password, login):
    from fastapi.testclient import TestClient as TC
    import re as _re
    client = TC(login("boss").app)
    response = client.post("/login", data={"username": username, "password": password})
    assert response.url.path == "/", response.url
    client.csrf = _re.search(r'name="csrf" value="([^"]+)"', client.get("/more").text).group(1)
    client.submit = lambda url, **data: client.post(url, data={"csrf": client.csrf, **data},
                                                  headers={"referer": "http://testserver/more"}, follow_redirects=False)
    return client


def test_card_filter_by_whose_name(site):
    login, _ = site
    boss = login("boss")
    boss.submit("/cards/new", ref_name="Shop Card", number="4111 1111 1111 1234", owner_type="Company")
    boss.submit("/cards/new", ref_name="Papa Card", number="5500 0000 0000 0004", owner_type="Self")
    both = boss.get("/cards").text
    assert "Shop Card" in both and "Papa Card" in both and "/cards?whose=Company" in both
    only = boss.get("/cards?whose=Company").text
    assert "Shop Card" in only and "Papa Card" not in only


def test_export_page_filters_and_preview(site):
    login, _ = site
    boss = login("boss")
    add_order(boss, model="Phone One")
    add_order(boss, model="Laptop One", category="laptop", gst="with")
    page = boss.get("/export").text
    assert "Phone One" in page and "Laptop One" in page and "2 orders" in page
    only = boss.get("/export?cat=laptop").text
    assert "Laptop One" in only and "Phone One" not in only
    sheet = load_workbook(io.BytesIO(boss.get("/export.xlsx?cat=mobile&what=orders").content))
    assert sheet.sheetnames == ["Orders"] and sheet["Orders"].max_row == 2
    full = load_workbook(io.BytesIO(boss.get("/export.xlsx?period=yesterday").content))
    assert full.sheetnames == ["Orders", "Expenses", "Bookings", "Udhaar entries", "Udhaar"] and full["Orders"].max_row == 1


def test_units_gst_and_other_card_per_unit(site):
    login, _ = site
    boss = login("boss")
    form = boss.get("/orders/new").text
    assert 'name="units"' in form and "data-gst" in form and "Booked for" not in form
    post = lambda **extra: boss.post("/orders/new", data={"csrf": boss.csrf, "category": "mobile", "gst": "with", "model": "iPhone 16",
                                    "amount": "70000", "order_date": "2026-12-10", "pay_type": "flat", **extra},
                                    headers={"referer": "http://testserver/orders/new"}, follow_redirects=False)
    done = post(units="3", copy_ref=["A1", "A1", "A2"], copy_mobile=["1", "2", "3"], copy_email=["", "", ""],
                copy_card=["none", "other", ""], copy_last4=["", "5325", ""], copy_cardref=["", "SBI mine", ""])
    assert "err=" not in done.headers["location"], done.headers["location"]
    rows = db.rows("SELECT * FROM orders WHERE model='iPhone 16' ORDER BY id")
    assert [(r["order_ref"], r["order_mobile"], r["card_last4"], r["card_ref"], r["gst"]) for r in rows] == [
        ("A1", "1", "", "", "with"), ("A1", "2", "5325", "SBI mine", "with"), ("A2", "3", "", "", "with")]
    assert rows[1]["card_status"] == "pending" and rows[0]["card_status"] == "na"
    bad = post(units="2", copy_ref=["", ""], copy_mobile=["", ""], copy_email=["", ""], copy_card=["other", ""],
               copy_last4=["12", ""], copy_cardref=["", ""])
    assert "err=" in bad.headers["location"]
    assert "err=" in boss.submit("/orders/new", category="mobile", model="X", amount="1", order_date="2026-12-10", units="0").headers["location"]


def test_bookings_tab(site):
    login, _ = site
    boss, ravi = login("boss"), login("ravi")
    assert 'href="/bookings"' in boss.get("/more").text
    done = boss.submit("/bookings/new", category="laptop", gst="with", model="Dell Inspiron", variant="16/512", units="5",
                       party_name="Mr Verma", party_mobile="9876500000", rate="45000", advance="50000",
                       booked_date=util.today(), expected_date="2026-12-20")
    assert "err=" not in done.headers["location"], done.headers["location"]
    bid = db.one("SELECT id FROM bookings")["id"]
    page = boss.get("/bookings").text
    assert "Mr Verma" in page and "Dell Inspiron" in page and "0 / 5" in page and "₹2,25,000" in page and "₹1,75,000" in page
    assert "Mr Verma" not in ravi.get("/bookings").text                       # staff see only their own
    assert ravi.post(f"/bookings/{bid}/delete", data={"csrf": ravi.csrf}, follow_redirects=False).status_code == 403
    assert "err=" in boss.submit(f"/bookings/{bid}/receive", count="9").headers["location"]
    boss.submit(f"/bookings/{bid}/receive", count="2")
    assert "2 / 5" in boss.get("/bookings").text
    boss.submit(f"/bookings/{bid}/receive", count="3")
    assert db.one("SELECT status FROM bookings")["status"] == "received"
    assert "Mr Verma" in boss.get("/bookings?view=received").text and "Mr Verma" not in boss.get("/bookings").text
    assert "Mr Verma" not in boss.get("/bookings?view=all&period=tomorrow").text      # date filter
    boss.submit(f"/bookings/{bid}/cancel")
    assert "Mr Verma" in boss.get("/bookings?view=cancelled").text
    sheet = load_workbook(io.BytesIO(boss.get("/export.xlsx").content))
    assert sheet["Bookings"].max_row == 2
    boss.submit(f"/bookings/{bid}/delete")
    assert not db.rows("SELECT * FROM bookings")


def test_udhaar_pdf_and_delete_person(site):
    login, _ = site
    boss, ravi = login("boss"), login("ravi")
    boss.submit("/khata/contact", name="Sunil", mobile="9000000001", amount="500", entry="lene")
    cid = db.one("SELECT id FROM contacts WHERE name='Sunil'")["id"]
    boss.submit(f"/khata/{cid}/entry", kind="dene", amount="200", note="paid back", entry_date="2026-01-05")
    assert "PDF statement" in boss.get(f"/khata/{cid}").text
    pdf = boss.get(f"/khata/{cid}/statement.pdf")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF") and "attachment" in pdf.headers["content-disposition"]
    assert boss.get(f"/khata/{cid}/statement.pdf?range=lastmonth").content.startswith(b"%PDF")
    assert boss.get(f"/khata/{cid}/statement.pdf?range=custom&from=2026-01-01&to=2026-01-31").content.startswith(b"%PDF")
    # staff cannot delete; the boss can, and Cash can never be deleted
    assert ravi.post(f"/khata/{cid}/delete", data={"csrf": ravi.csrf}, follow_redirects=False).status_code == 403
    cash = db.one("SELECT id FROM contacts WHERE name='Cash'")["id"]
    assert "err=" in boss.submit(f"/khata/{cash}/delete").headers["location"]
    assert "err=" not in boss.submit(f"/khata/{cid}/delete").headers["location"]
    assert not db.one("SELECT 1 FROM contacts WHERE id=?", cid) and not db.rows("SELECT 1 FROM khata WHERE contact_id=?", cid)


def test_contact_entry_keeps_note(site):
    login, _ = site
    boss = login("boss")
    boss.submit("/khata/contact", name="Mohan", mobile="", amount="100", entry="lene")
    cid = db.one("SELECT id FROM contacts WHERE name='Mohan'")["id"]
    boss.submit(f"/khata/{cid}/entry", kind="lene", amount="250", note="phone advance")
    assert "phone advance" in boss.get(f"/khata/{cid}").text and 'name="note"' in boss.get(f"/khata/{cid}").text


def test_file_names_and_add_minus_choice(site):
    login, _ = site
    boss = login("boss")
    stamp = util.now().strftime("%d-%m-%y")
    assert f'filename="boss-crm-{stamp}.xlsx"' in boss.get("/export.xlsx").headers["content-disposition"]
    boss.submit("/khata/contact", name="Sunil Kumar", mobile="", amount="100", entry="lene")
    cid = db.one("SELECT id FROM contacts WHERE name='Sunil Kumar'")["id"]
    assert f'filename="sunil-kumar-{stamp}.pdf"' in boss.get(f"/khata/{cid}/statement.pdf").headers["content-disposition"]
    page = boss.get(f"/khata/{cid}").text
    assert 'value="lene"' in page and 'value="dene"' in page and 'value="mila"' not in page and 'value="diya"' not in page
    assert "Google Sheet" not in boss.get("/more").text and "Download all hisab" in boss.get("/more").text


def test_catalog_gst_only_filter(site):
    login, _ = site
    boss = login("boss")
    with_gst = add_order(boss, model="GstPhone", gst="with")
    plain = add_order(boss, model="PlainPhone", gst="without")
    boss.submit(f"/orders/{with_gst}/delivered", serial=IMEI)
    boss.submit(f"/orders/{plain}/delivered", serial="490154203237518")
    both = boss.get("/orders?view=stock").text
    assert "GstPhone" in both and "PlainPhone" in both
    only = boss.get("/orders?view=stock&gst=with").text
    assert "GstPhone" in only and "PlainPhone" not in only and "On my GST" in only


def google_in(app=None):
    """Sign in with Google the way a real browser does: real-user check, Google, back to us."""
    client = TestClient(app or create_app(run_jobs=False))
    token = client.post("/human", json=HUMAN).json()["token"]
    start = client.post("/auth/google/start", data={"human": token, "website": ""}, follow_redirects=False)
    assert start.headers["location"].startswith("https://accounts.google.com/"), start.headers["location"]
    client.get(f"/auth/google/callback?code=abc&state={client.cookies.get('hisab_oauth')}", follow_redirects=False)
    return client


def signed_up(site, username="newshop", email="new@shop.in"):
    """A public signup (Google only): a separate free shop. Returns a logged-in client."""
    GOOGLE.update(email=email, name="New Boss")
    client = google_in()
    client.csrf = re.search(r'name="csrf" value="([^"]+)"', client.get("/more").text).group(1)
    client.submit = lambda url, **data: client.post(url, data={"csrf": client.csrf, **data},
                                                  headers={"referer": "http://testserver/more"}, follow_redirects=False)
    return client


def test_public_pages_and_google_only_signup(site):
    login, _ = site
    visitor = TestClient(create_app(run_jobs=False))
    home = visitor.get("/").text
    assert "Continue with Google" in home and "Privacy Policy" in home and "116.82" in home and "/auth/google/start" in home
    assert "Your responsibility" in visitor.get("/terms").text and "Privacy Policy" in visitor.get("/privacy").text
    assert visitor.get("/signup", follow_redirects=False).headers["location"].startswith("/login")   # no e-mail signup
    assert visitor.post("/signup", data={"email": "a@b.in", "password": "freepass123"}).status_code in (404, 405)
    assert visitor.get("/orders", follow_redirects=False).status_code == 303      # data pages still need a login
    shop = signed_up(site)
    assert "Free plan" in shop.get("/").text
    add_order(shop, model="Shop phone")                                            # own data, separate from the owner's shop
    assert "Shop phone" not in login("boss").get("/orders?view=ordered").text
    again = google_in()                                                            # the same Google account comes back to the same shop
    assert "Shop phone" in again.get("/orders?view=ordered").text


def test_real_user_check_and_auto_block(site):
    from app import teams
    login, _ = site
    bot = TestClient(create_app(run_jobs=False), client=("49.36.10.20", 50000))
    # no check at all, or a filled hidden box, is refused
    assert "err=" in bot.post("/auth/google/start", data={"human": "", "website": ""}, follow_redirects=False).headers["location"]
    token = bot.post("/human", json=HUMAN).json()["token"]
    assert "err=" in bot.post("/auth/google/start", data={"human": token, "website": "http://spam"}, follow_redirects=False).headers["location"]
    # scripted events, or no movement, never get a pass
    assert bot.post("/human", json={**HUMAN, "fake": 2}).status_code == 400
    assert bot.post("/human", json={**HUMAN, "moves": 0}).status_code == 400
    assert bot.post("/human", json={**HUMAN, "ms": 200}).status_code == 400
    assert bot.post("/human", json={"touch": 3, "ms": 5000}).status_code == 200      # a phone: touches and time
    # one pass works once
    good = bot.post("/human", json=HUMAN).json()["token"]
    assert bot.post("/auth/google/start", data={"human": good, "website": ""}, follow_redirects=False).headers["location"].startswith("https://accounts")
    assert "err=" in bot.post("/auth/google/start", data={"human": good, "website": ""}, follow_redirects=False).headers["location"]
    # keeps trying: blocked by itself and shown to the owner
    for _ in range(8):
        bot.post("/human", json={"ms": 10})
    assert bot.get("/").status_code == 403 and "blocked" in bot.get("/login").text.lower()  # even the sign-in page
    boss = login("boss")
    panel = boss.get("/admin").text
    assert "1 blocked" in panel and "49.36.10.20" in panel and "times in 15 minutes" in panel
    boss.submit("/admin/unblock", ip="49.36.10.20")
    assert bot.get("/").status_code == 200
    # a bot that fills the hidden box of the password form
    assert "Wrong" in bot.post("/login", data={"username": "boss", "password": "password123", "website": "x"}).text
    assert "boss" not in bot.get("/more", follow_redirects=False).text


def test_many_wrong_passwords_block_the_address(site):
    login, _ = site
    attacker = TestClient(create_app(run_jobs=False), client=("117.200.5.5", 40000))
    for n in range(25):
        attacker.post("/login", data={"username": f"user{n}", "password": "nope"})
    assert attacker.get("/login").status_code == 403
    boss = login("boss")
    assert "Many wrong passwords" in boss.get("/admin").text


def test_real_address_comes_from_our_nginx_only(site):
    class Fake:
        def __init__(self, peer, headers):
            self.client = type("C", (), {"host": peer})()
            self.headers = headers
    assert security.client_ip(Fake("127.0.0.1", {"x-real-ip": "49.36.1.1"})) == "49.36.1.1"
    assert security.client_ip(Fake("127.0.0.1", {"x-forwarded-for": "6.6.6.6, 49.36.1.2"})) == "49.36.1.2"
    assert security.client_ip(Fake("49.36.10.30", {"x-real-ip": "6.6.6.6"})) == "49.36.10.30"   # a visitor cannot pretend
    assert not security.block_ip("127.0.0.1", "x") and not security.block_ip("192.168.1.5", "x")  # never blocks itself


def test_free_plan_limits_and_expiry(site):
    from app import teams
    shop = signed_up(site)
    slug = [t["slug"] for t in teams.all_teams()][0]
    for n in range(5):
        assert "err=" not in shop.submit("/khata/contact", name=f"Person {n}", amount="100").headers["location"]
    sixth = shop.submit("/khata/contact", name="Person 6", amount="100")
    assert "/billing" in sixth.headers["location"] and "only+5" in sixth.headers["location"]
    assert "Person 6" not in shop.get("/khata?show=all").text
    with config.using(slug):
        one = db.one("SELECT id FROM contacts WHERE name='Person 0'")["id"]
    assert "err=" not in shop.submit(f"/khata/{one}/entry", kind="lene", amount="50").headers["location"]  # 5 is allowed
    # credit cards are for paid users only
    assert shop.get("/cards", follow_redirects=False).headers["location"].startswith("/billing")
    assert shop.submit("/cards/new", ref_name="X", number="4111 1111 1111 1111").headers["location"].startswith("/billing")
    assert "Papa" not in shop.get("/orders/new").text

    # paid: everything opens
    teams.extend(slug)
    assert shop.get("/cards").status_code == 200
    assert "err=" not in shop.submit("/khata/contact", name="Person 6", amount="100").headers["location"]
    assert "Pro until" in shop.get("/").text
    # plan ends: over the free limit, so no new entry; downloads still work
    with config.using("main"):
        db.run("UPDATE teams SET plan_until='2020-01-01' WHERE slug=?", slug)
    assert teams.plan(slug)["expired"]
    blocked = shop.submit(f"/khata/{one}/entry", kind="lene", amount="50")
    assert "/billing" in blocked.headers["location"]
    assert shop.get("/cards", follow_redirects=False).headers["location"].startswith("/billing")
    assert shop.get("/export.xlsx").status_code == 200
    assert "Renew" in shop.get("/billing").text


def test_free_order_quota_renews_every_30_days(site):
    from datetime import timedelta
    from app import teams
    shop = signed_up(site)
    slug = [t["slug"] for t in teams.all_teams()][0]
    for n in range(19):
        add_order(shop, model=f"M{n}")
    add_order(shop, model="Twentieth")                               # the 20th is fine
    with config.using(slug):
        first = db.one("SELECT MAX(id) v FROM orders")["v"]
    over = shop.submit("/orders/new", category="mobile", model="TwentyOne", amount="1000", order_date=util.today(),
                       pay_type="flat", platform="Amazon")
    assert "/billing" in over.headers["location"] and "20+orders" in over.headers["location"]
    assert "20 of 20" in shop.get("/").text
    # deleting an order does not give the allowance back, duplicating counts too
    with config.using(slug):
        db.run("DELETE FROM orders WHERE id=?", first)
    again = shop.submit("/orders/new", category="mobile", model="TwentyOne", amount="1000", order_date=util.today(),
                        pay_type="flat", platform="Amazon")
    assert "/billing" in again.headers["location"]
    with config.using(slug):
        keep = db.one("SELECT id FROM orders ORDER BY id LIMIT 1")["id"]
    assert "/billing" in shop.submit(f"/orders/{keep}/duplicate", copies="2").headers["location"]
    # 30 days later the allowance is new again, for this user only
    with config.using("main"):
        old = (date.today() - timedelta(days=31)).isoformat() + "T10:00:00+05:30"
        db.run("UPDATE teams SET created_at=? WHERE slug=?", old, slug)
    assert "0 of 20" in shop.get("/").text
    assert "err=" not in shop.submit(f"/orders/{keep}/duplicate", copies="2").headers["location"]
    assert "2 of 20" in shop.get("/").text
    # Pro has no limit
    teams.extend(slug)
    for n in range(25):
        add_order(shop, model=f"Pro{n}")


def test_free_plan_sees_only_90_days_and_pro_sees_all(site):
    from datetime import timedelta
    from app import teams
    shop = signed_up(site)
    slug = [t["slug"] for t in teams.all_teams()][0]
    old = (date.today() - timedelta(days=120)).isoformat()
    recent = (date.today() - timedelta(days=10)).isoformat()
    def new_order(model):
        add_order(shop, model=model)
        with config.using(slug):
            return db.one("SELECT MAX(id) v FROM orders")["v"]
    sold_old, sold_new, pending_old = new_order("OldSold"), new_order("NewSold"), new_order("OldPending")
    with config.using(slug):
        db.run("UPDATE orders SET status='delivered', sold_date=?, sold_price=1, delivered_date=?, order_date=? WHERE id=?", old, old, old, sold_old)
        db.run("UPDATE orders SET status='delivered', sold_date=?, sold_price=1, delivered_date=?, order_date=? WHERE id=?", recent, recent, recent, sold_new)
        db.run("UPDATE orders SET order_date=? WHERE id=?", old, pending_old)
        db.run("INSERT INTO expenses(name, amount, spent_date, created_by) VALUES('OldTea',100,?,1)", old)
        db.run("INSERT INTO contacts(name, mobile, kind, permanent, created_by) VALUES('Raju','','other',0,1)")
        raju = db.one("SELECT id FROM contacts WHERE name='Raju'")["id"]
        db.run("INSERT INTO khata(contact_id, kind, amount, entry_date, created_by) VALUES(?, 'lene', 70000, ?, 1)", raju, old)
        db.run("INSERT INTO khata(contact_id, kind, amount, entry_date, created_by) VALUES(?, 'lene', 5000, ?, 1)", raju, recent)
    sold = shop.get("/orders?view=sold").text
    assert "NewSold" in sold and "OldSold" not in sold and "Free plan shows the last 90 days" in sold
    assert "OldPending" in shop.get("/orders?view=ordered").text            # open work is never hidden
    assert shop.get("/expenses?period=all").text.count("OldTea") == 1     # only in the name suggestions, not in the list
    contact = shop.get(f"/khata/{raju}").text
    assert "₹750" in contact                                              # the balance still counts the old entry
    assert "₹700" not in contact and "₹50" in contact                    # but the old entry row is hidden
    xl = load_workbook(io.BytesIO(shop.get("/export.xlsx").content))
    assert [r[3] for r in xl["Orders"].iter_rows(min_row=2, values_only=True)].count("OldSold") == 0
    assert shop.get("/backup.db", follow_redirects=False).headers["location"].startswith("/billing")   # free: no full backup
    # Pro sees everything again
    teams.extend(slug)
    assert "OldSold" in shop.get("/orders?view=sold").text and shop.get("/expenses?period=all").text.count("OldTea") > 1
    assert shop.get("/backup.db").status_code == 200
    # Pro ended: the app shows 90 days again but Excel and backup give everything
    with config.using("main"):
        db.run("UPDATE teams SET plan_until='2020-01-01' WHERE slug=?", slug)
    assert "OldSold" not in shop.get("/orders?view=sold").text
    xl = load_workbook(io.BytesIO(shop.get("/export.xlsx").content))
    assert [r[3] for r in xl["Orders"].iter_rows(min_row=2, values_only=True)].count("OldSold") == 1
    assert shop.get("/backup.db").status_code == 200


def test_team_members_only_for_paid(site):
    from app import teams
    shop = signed_up(site)
    slug = [t["slug"] for t in teams.all_teams()][0]
    assert "Pro feature" in shop.get("/team").text
    blocked = shop.submit("/team", name="Staff", username="staff1", password="staffpass1")
    assert "/billing" in blocked.headers["location"]
    with config.using(slug):
        assert not db.one("SELECT 1 FROM users WHERE username='staff1'")
    teams.extend(slug)
    assert "err=" not in shop.submit("/team", name="Staff", username="staff1", password="staffpass1").headers["location"]
    with config.using(slug):
        assert db.one("SELECT 1 FROM users WHERE username='staff1'")


def test_razorpay_payment_adds_30_days(site, monkeypatch):
    import hashlib, hmac, json
    from app import teams
    from app.routes import public
    monkeypatch.setenv("RAZORPAY_KEY_ID", "rzp_test_x")
    monkeypatch.setenv("RAZORPAY_KEY_SECRET", "topsecret")
    monkeypatch.setenv("RAZORPAY_WEBHOOK_SECRET", "hooksecret")
    asked = []
    monkeypatch.setattr(public, "razorpay_order", lambda amount, receipt, notes: asked.append(amount) or {"id": "order_A1"})
    shop = signed_up(site)
    slug = [t["slug"] for t in teams.all_teams()][0]
    assert "116.82" in shop.get("/billing").text
    made = shop.post("/billing/order", data={"csrf": shop.csrf})
    assert made.json()["order_id"] == "order_A1" and asked == [11682]      # Rs 99 + 18% GST
    bad = shop.post("/billing/verify", data={"csrf": shop.csrf, "razorpay_order_id": "order_A1",
                                             "razorpay_payment_id": "pay_1", "razorpay_signature": "wrong"})
    assert bad.status_code == 400 and not teams.plan(slug)["paid"]
    sign = hmac.new(b"topsecret", b"order_A1|pay_1", hashlib.sha256).hexdigest()
    good = shop.post("/billing/verify", data={"csrf": shop.csrf, "razorpay_order_id": "order_A1",
                                              "razorpay_payment_id": "pay_1", "razorpay_signature": sign})
    assert good.status_code == 200 and teams.plan(slug)["paid"]
    first_end = teams.plan(slug)["until"]
    shop.post("/billing/verify", data={"csrf": shop.csrf, "razorpay_order_id": "order_A1",   # same payment twice: no extra days
                                       "razorpay_payment_id": "pay_1", "razorpay_signature": sign})
    assert teams.plan(slug)["until"] == first_end
    # the webhook adds days too, for a payment the browser never confirmed
    monkeypatch.setattr(public, "razorpay_order", lambda amount, receipt, notes: {"id": "order_B2"})
    shop.post("/billing/order", data={"csrf": shop.csrf})
    body = json.dumps({"event": "payment.captured", "payload": {"payment": {"entity": {"order_id": "order_B2", "id": "pay_2"}}}}).encode()
    hook = TestClient(create_app(run_jobs=False))
    assert hook.post("/razorpay/webhook", content=body, headers={"x-razorpay-signature": "bad"}).status_code == 400
    signature = hmac.new(b"hooksecret", body, hashlib.sha256).hexdigest()
    assert hook.post("/razorpay/webhook", content=body, headers={"x-razorpay-signature": signature}).status_code == 200
    assert teams.plan(slug)["until"] > first_end
    # revenue report and invoices
    revenue = teams.revenue()
    assert revenue["count"] == 2 and revenue["total"] == 2 * 11682 and revenue["gst"] == 2 * 1782 and revenue["paying"] == 1
    monkeypatch.setenv("BUSINESS_NAME", "Amit Mobiles")
    monkeypatch.setenv("BUSINESS_GSTIN", "29ABCDE1234F1Z5")
    mine = shop.get("/billing").text
    assert "/billing/invoice/order_A1" in mine
    invoice = shop.get("/billing/invoice/order_A1").text
    assert "TAX INVOICE" in invoice and "Amit Mobiles" in invoice and "29ABCDE1234F1Z5" in invoice and "116.82" in invoice
    assert "HC-" in invoice
    owner = site[0]("boss")
    assert "TAX INVOICE" in owner.get("/admin/invoice/order_A1").text
    assert "/admin/invoice/order_A1" in owner.get("/admin").text
    assert shop.get("/admin/invoice/order_A1").status_code in (403, 404)
    assert shop.get("/billing/invoice/nothing", follow_redirects=False).status_code != 200


def test_google_login_and_signup(site):
    login, _ = site
    owner = login("boss")
    assert "err=" not in owner.submit("/account/email", email="boss@gmail.com").headers["location"]
    GOOGLE.update(email="boss@gmail.com", name="Amit")
    # a known e-mail logs into the existing account (the owner's own shop)
    assert 'href="/admin"' in google_in().get("/more").text
    # a wrong state is refused
    bad = TestClient(create_app(run_jobs=False))
    token = bad.post("/human", json=HUMAN).json()["token"]
    bad.post("/auth/google/start", data={"human": token, "website": ""}, follow_redirects=False)
    assert "err=" in bad.get("/auth/google/callback?code=abc&state=nope", follow_redirects=False).headers["location"]
    # a new e-mail makes a new free shop
    GOOGLE.update(email="fresh@gmail.com", name="Fresh Person")
    fresh = google_in()
    assert "Free plan" in fresh.get("/").text and 'href="/admin"' not in fresh.get("/more").text
    # an unverified Google e-mail is not accepted
    GOOGLE.update(email_verified=False, email="other@gmail.com")
    client = TestClient(create_app(run_jobs=False))
    token = client.post("/human", json=HUMAN).json()["token"]
    client.post("/auth/google/start", data={"human": token, "website": ""}, follow_redirects=False)
    back = client.get(f"/auth/google/callback?code=abc&state={client.cookies.get('hisab_oauth')}", follow_redirects=False)
    assert "err=" in back.headers["location"]


def test_admin_can_give_and_remove_pro(site):
    from app import teams
    login, _ = site
    boss = login("boss")
    shop = signed_up(site)
    slug = [t["slug"] for t in teams.all_teams()][0]
    boss.submit(f"/admin/teams/{slug}/plan", action="add", days="45", note="friend of the shop")
    assert teams.plan(slug)["paid"]
    bad = boss.submit(f"/admin/teams/{slug}/plan", action="add", days="0")
    assert "err=" in bad.headers["location"]
    page = boss.get("/admin").text
    assert "Free gift" in page and "friend of the shop" in page and "0 received" in page.replace("₹", "")
    assert teams.revenue()["total"] == 0 and teams.revenue()["gifts"] == 1   # gifts are not money
    boss.submit(f"/admin/teams/{slug}/plan", action="clear")
    assert teams.plan(slug)["free"]
    assert "New Boss" in boss.get("/admin").text


def test_five_wrong_passwords_lock_the_login_for_five_minutes(site, monkeypatch):
    import time
    login, _ = site
    client = TestClient(create_app(run_jobs=False), client=("49.36.77.1", 40000))
    for n in range(4):
        assert "Wrong+username" in client.post("/login", data={"username": "boss", "password": f"bad{n}"}, follow_redirects=False).headers["location"]
    fifth = client.post("/login", data={"username": "boss", "password": "bad4"}, follow_redirects=False)
    assert "locked" in fifth.headers["location"]
    locked = client.post("/login", data={"username": "boss", "password": "password123"}, follow_redirects=False)  # even the right one
    assert "locked" in locked.headers["location"] and "minute" in locked.headers["location"]
    other = TestClient(create_app(run_jobs=False), client=("49.36.77.2", 40000))     # another address is not affected
    assert other.post("/login", data={"username": "boss", "password": "password123"}, follow_redirects=False).headers["location"] == "/"
    monkeypatch.setattr(time, "time", lambda real=time.time: real() + 301)            # five minutes later
    ok = client.post("/login", data={"username": "boss", "password": "password123"}, follow_redirects=False)
    assert ok.headers["location"] == "/"


def test_passwords_are_salted_and_cards_stay_private(site):
    login, _ = site
    first, second = [r["password"] for r in db.rows("SELECT password FROM users ORDER BY id")[:2]]
    assert first != second and first.count("$") == 1 and len(first.split("$")[0]) == 32     # same password, different salt and hash
    boss = login("boss")
    boss.submit("/admin/teams", name="Rahul", slug="rahul", boss_name="Rahul", username="rahul", password="friendpass1")
    friend = login_as("rahul", "friendpass1", login)
    friend.submit("/cards/new", ref_name="Rahul Card", number="4111 1111 1111 1234", cvv="321", expiry="08/29")
    assert "4111 1111 1111 1234" in friend.get("/cards").text and "321" in friend.get("/cards").text   # the owner sees it
    boss.submit("/admin/teams/rahul/view")
    inside = boss.get("/cards").text
    assert "Rahul Card" in inside and "1234" in inside                                # the card exists, last 4 digits only
    assert "4111 1111 1111 1234" not in inside and ">321<" not in inside and "Copy number" not in inside
    assert "private" in boss.get("/cards/1/edit", follow_redirects=False).headers["location"].lower()
    assert "err=" in boss.submit("/cards/1/delete").headers["location"]
    assert "Rahul Card" in friend.get("/cards").text                                # nothing was changed
    boss.submit("/admin/exit")


KEY = "grabix-secret-key-for-the-tests-only"


def flipkart_bill(*lines):
    import base64
    from reportlab.pdfgen import canvas
    out = io.BytesIO()
    pdf = canvas.Canvas(out)
    for i, line in enumerate(("Tax Invoice", "Ack No 112610987654321", *lines)):
        pdf.drawString(40, 800 - 16 * i, line)
    pdf.save()
    return base64.b64encode(out.getvalue()).decode()


def grabix_order(ref, **extra):
    return {"ref": ref, "account": "mine", "date": 1798000000000, "gst": False,
            "items": [{"category": "mobile", "model": "OPPO K14", "variant": "128 GB", "qty": 1, "amount": 15127.0, **extra}]}


def test_grabix_needs_the_key(site, monkeypatch):
    client = TestClient(create_app(run_jobs=False))
    right = {"x-grabix-key": KEY}
    assert client.post("/grabix/state", json={}, headers=right).status_code == 403  # no key in .env: closed
    monkeypatch.setenv("GRABIX_CRM_KEY", KEY)
    for path in ("state", "add", "delivered"):
        assert client.post(f"/grabix/{path}", json={}).status_code == 403
        assert client.post(f"/grabix/{path}", json={}, headers={"x-grabix-key": KEY + "x"}).status_code == 403
        assert client.post(f"/grabix/{path}", json={}, headers={**right, "x-forwarded-for": "8.8.8.8"}).status_code == 403
    assert client.post("/grabix/state", json={}, headers=right).status_code == 200


def test_grabix_adds_and_delivers(site, monkeypatch):
    login, sent = site
    monkeypatch.setenv("GRABIX_CRM_KEY", KEY)
    client = TestClient(create_app(run_jobs=False), headers={"x-grabix-key": KEY})
    one, two, three = "OD439506653199078", "OD439506653199079", "OD439506653199080"
    body = {"orders": [grabix_order(one), grabix_order(two, qty=2, amount=30001), grabix_order(three)]}
    assert client.post("/grabix/add", json=body).json() == {"ok": True, "added": 3, "skipped": 0}
    assert client.post("/grabix/add", json=body).json() == {"ok": True, "added": 0, "skipped": 3}
    assert [r["amount"] for r in db.rows("SELECT amount FROM orders ORDER BY id")] == [1512700, 1500050, 1500050, 1512700]
    assert sorted(client.post("/grabix/state", json={"refs": [one]}).json()["waiting"]) == [one, two, three]

    deliver = lambda ref, *bills: client.post("/grabix/delivered", json={"ref": ref, "date": 1798086400000, "bills": list(bills)}).json()
    assert "not given the bill" in deliver(one)["wait"]
    assert "not on the bill" in deliver(one, flipkart_bill("no number here"))["wait"]
    assert "1 numbers for 2" in deliver(two, flipkart_bill(f"[IMEI/Serial No:  ]{IMEI}"))["wait"]
    assert db.one("SELECT COUNT(*) n FROM orders WHERE status='delivered'")["n"] == 0  # unsure: nothing changes
    assert deliver(one, flipkart_bill(f"1. [IMEI/Serial No:  ]{IMEI}"))["done"] == 1
    row = db.one("SELECT * FROM orders WHERE order_ref=?", one)
    assert (row["status"], row["serial"], row["delivered_date"]) == ("delivered", IMEI, util.iso_date("2026-12-24"))
    assert db.one("SELECT COUNT(*) n FROM bills WHERE order_id=?", row["id"])["n"] == 1 and IMEI in sent[-1]
    assert deliver(one, flipkart_bill(f"[IMEI/Serial No:  ]{IMEI}")) == {"ok": True, "done": 0}  # already done
    assert "already saved" in deliver(three, flipkart_bill(f"[IMEI/Serial No:  ]{IMEI}"))["wait"]


def test_flipkart_page_is_for_the_owner(site, monkeypatch):
    login, _ = site
    monkeypatch.setenv("GRABIX_CRM_KEY", KEY)
    from app.routes import orders
    row = {**grabix_order("OD439506653199078"), "product": "OPPO K14", "stage": "ofd", "status": "Out for delivery", "otp": "4321",
           "amount": 15127, "pieces": 1}
    monkeypatch.setattr(orders, "ask_grabix", lambda refresh: {"ok": True, "at": 1798000000000, "rows": [row], "errors": []})
    boss, staff = login("boss"), login("ravi")
    assert "4321" in boss.get("/orders/flipkart").text
    assert staff.get("/orders/flipkart").status_code == 403
    assert "Flipkart orders" in boss.get("/orders").text and "Flipkart orders" not in staff.get("/orders").text
    assert "1+Flipkart" in boss.submit("/orders/flipkart/add", ref="OD439506653199078").headers["location"]
    assert db.one("SELECT model FROM orders")["model"] == "OPPO K14"


def test_flipkart_payment_choices(site, monkeypatch):
    monkeypatch.setenv("GRABIX_CRM_KEY", KEY)
    client = TestClient(create_app(run_jobs=False), headers={"x-grabix-key": KEY})
    add = lambda n, emi=False, **pay: client.post("/grabix/add", json={"orders": [{**grabix_order(f"OD43950665319907{n}"), "emi": emi}], **pay}).json()
    row = lambda: db.one("SELECT card_last4, card_ref, card_status, pay_type, notes FROM orders ORDER BY id DESC")
    assert add(1, card_id="other", other_last4="98a1", other_ref="Papa")["error"] == "Enter the last 4 digits of the card"
    assert "Card name" in add(1, card_id="other", other_last4="9841")["error"]
    assert not db.one("SELECT 1 FROM orders")
    assert add(1, card_id="other", other_last4="9841", other_ref="Papa HDFC", pay_type="emi", note="for Ravi")["added"] == 1
    assert tuple(row()) == ("9841", "Papa HDFC", "pending", "emi", "for Ravi · Flipkart account: mine")
    assert add(2, emi=True, card_id="cod")["added"] == 1
    assert tuple(row()) == ("", "", "na", "flat", "Cash on delivery · Flipkart account: mine")
    add(3, emi=True)
    assert row()["pay_type"] == "emi"  # as on Flipkart
    add(4, emi=True, pay_type="flat")
    assert row()["pay_type"] == "flat"
