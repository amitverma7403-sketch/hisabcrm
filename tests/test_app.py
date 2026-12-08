import io
import re
from datetime import date, datetime

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app import config, db, jobs, security, telegram, util
from app.main import create_app

IMEI = "356938035643809"


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    sent = []
    monkeypatch.setattr(telegram, "send", lambda text: sent.append(text) or True)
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
