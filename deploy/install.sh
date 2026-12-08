#!/usr/bin/env bash
# Run on the VPS from the project folder:  sudo bash deploy/install.sh
set -euo pipefail
[ "$(id -u)" = "0" ] || { echo "Run with sudo"; exit 1; }
DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$DIR"

apt-get update
apt-get install -y python3 python3-venv python3-pip
python3 -m venv --clear .venv   # rebuild: a copied .venv does not work
.venv/bin/pip install -r requirements.txt

[ -f .env ] || cp .env.example .env
mkdir -p data
chmod 700 data
chmod 600 .env

cat > /etc/systemd/system/hisabcrm.service <<UNIT
[Unit]
Description=Hisab CRM
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=$DIR
ExecStart=$DIR/.venv/bin/python run.py
Restart=always
RestartSec=5
UMask=0077

[Install]
WantedBy=multi-user.target
UNIT

echo
echo "Now create your boss login:"
.venv/bin/python manage.py boss
systemctl daemon-reload
systemctl enable hisabcrm
systemctl restart hisabcrm
echo "Hisab CRM is running. Next: set up HTTPS (see README, step 3)."
