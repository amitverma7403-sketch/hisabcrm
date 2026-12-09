# Hisab CRM

CRM for a mobile shop: purchases on credit cards, delivery with IMEI / serial, stock, sales with profit,
udhaar, expenses, team logins and Telegram alerts. Made for phone screens.

## What it does

| Section | What you can do |
|---|---|
| Add | Mobile or laptop (with / without GST), variant, amount, date, platform, order ID, card, Flat / EMI, order mobile, mail ID, card payment pending / done, owner commission, delivery date |
| Orders → Pending | Mark **delivered** (asks IMEI / serial) or **cancelled** |
| Orders → Catalog | Delivered items in stock. Mark **sold** with buyer and rate |
| Orders → Sold | Profit per item = selling rate − buying amount − commission |
| Edit / Duplicate | Buttons on every order in the list. Every detail can be corrected, also IMEI and selling rate |
| Delete (boss) | Delete button on each order and **Delete selected** with tick boxes; both ask to confirm |
| Live Google Sheet | Orders tab is rewritten a few seconds after any add, edit or delete. See below |
| Udhaar | One row per person: name, pending, then amount + note with **+** / **−** buttons. **Cash** is always there |
| Duplicate | Each copy can have its own order ID, mobile, mail ID and card. Paste a column from Excel |
| Dates | All / Today / Yesterday / Tomorrow / This month / Custom on the dashboard, orders, udhaar, expenses, bills, activity and team report |
| Bills (boss) | View or download one bill, or **Download all** as one ZIP for the chosen dates |
| Bill | Photo or PDF on a delivered item. A **With GST** item cannot be sold without it |
| Scan | Camera button next to IMEI / serial, back or front camera (live camera needs HTTPS) |
| Activity log (boss) | Who did what and when, with old → new values |
| Udhaar | Money to take and to give, permanent members, history |
| Expenses | Name, amount, date |
| Cards (boss) | Full number with one-tap copy, bill date, due date, mark bill paid |
| Team (boss) | Add staff, see what each one added and sold on any day |
| More (boss) | Excel download, database backup, Telegram test |

Staff see only their own entries. They never see card numbers or profit. While adding an order they can
pick a card by its reference name and last 4 digits.

## Telegram messages

- When an item is marked delivered (with IMEI / serial)
- Card due reminder every 6 hours: 2 days before, 1 day before, on the due date and 1 day after.
  It stops as soon as you tap **Mark bill paid**.
- Daily report at 9 PM IST, with late deliveries

## Setup on a VPS (Ubuntu)

### 1. Download

```bash
git clone https://github.com/amitverma7403-sketch/hisabcrm.git
cd hisabcrm
```

### 2. Install

```bash
sudo bash deploy/install.sh
```

It asks for your boss username and password. Then add these two lines' values in `.env`:

```
TELEGRAM_BOT_TOKEN=your_bot_token
TELEGRAM_CHAT_ID=your_chat_id
```

and restart: `sudo systemctl restart hisabcrm`

### 3. HTTPS (do not skip)

Without HTTPS, passwords and card numbers travel openly on the internet. The app listens only on the
server itself (`127.0.0.1:8791`) until you put HTTPS in front of it.

If ports 80 and 443 are free on your VPS:

```bash
sudo apt install -y caddy
sudo nano /etc/caddy/Caddyfile
```

Add this (for IP `203.0.113.5` write `203-0-113-5.sslip.io`, or use your own domain):

```
203-0-113-5.sslip.io {
    reverse_proxy 127.0.0.1:8791
}
```

```bash
sudo systemctl reload caddy
```

Open `https://203-0-113-5.sslip.io` on your phone, then choose **Add to Home screen**.
If another web server already uses ports 80 / 443, add a proxy to `127.0.0.1:8791` in that server instead.
With nginx also add `client_max_body_size 12m;`, otherwise bill uploads are refused.

## Update later

```bash
cd hisabcrm && git pull
sudo .venv/bin/pip install -r requirements.txt
sudo systemctl restart hisabcrm
```

## Backup — important

Everything is in the `data/` folder:

- `data/crm.db` – your records (a copy is saved daily in `data/backups/`, last 30 kept)
- `data/secret.key` – unlocks the saved card numbers
- `data/bills/` – uploaded bill files. **Download backup does not include them**; use **Bills → Download all**

Copy `secret.key` once to a safe place away from the VPS. Without it a restored backup cannot show the
card numbers. Download a backup from **More → Download backup** now and then.

To restore: stop the service, delete `data/crm.db-wal` and `data/crm.db-shm`, copy the backup to
`data/crm.db`, start the service.

Never upload `.env` or `data/` to GitHub (`.gitignore` already blocks them).

## Run on your own computer (to try it)

```bash
pip install -r requirements.txt
python manage.py boss
python run.py
```

Open http://127.0.0.1:8791

## Live Google Sheet (optional)

1. Google Cloud Console → create a project → **APIs & Services → Library** → enable **Google Sheets API**.
2. **IAM & Admin → Service accounts** → create one → **Keys → Add key → JSON**. A file downloads.
3. Save that file on the server as `data/google-service-account.json` (it is never uploaded to GitHub).
4. Make an empty Google Sheet and **Share** it with the `client_email` from the JSON file as **Editor**.
5. Add `GOOGLE_SHEET_ID=` (the sheet link or the long id in it) to `.env` and restart.

The CRM then keeps a tab called **Orders** up to date. Settings shows the last sync and has **Sync now**. **Download Excel** works with or without it.

## Telegram bot

Only `TELEGRAM_BOT_TOKEN` is needed in `.env`. Open **Settings → Connect Telegram**, tap **Open Telegram**, press **Start**. No chat id.
Then from the chat: `/due` (cards, limit, pending, Mark paid buttons), `/today`, `/pending`, `/stock`, `/udhaar`, `/expense Chai 40`. Card reminders carry a **Mark bill paid** button.
The CRM listens to the bot, so do not run another program that reads messages from the same bot token (sending only is fine).
