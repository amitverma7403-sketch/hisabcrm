"""Live Google Sheet: the Orders tab is rewritten a few seconds after any change.

Needs a Google service account (a robot login). Nothing is sent until these exist:
  GOOGLE_SHEET_ID in .env, and the service account key file in data/google-service-account.json
"""
import base64
import hashlib
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from . import config, db
from .export import HEADER, order_rows
from .util import now

log = logging.getLogger("hisab.sheets")
API = "https://sheets.googleapis.com/v4/spreadsheets"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPE = "https://www.googleapis.com/auth/spreadsheets"
TAB = "Orders"
DELAY = 4  # seconds to wait, so ten quick changes are sent as one

_work = threading.Lock()
_guard = threading.Lock()
_timer = None
_token = ("", 0.0)
_last = ""


def sheet_id() -> str:
    value = config.env("GOOGLE_SHEET_ID", "").strip()
    found = re.search(r"/d/([A-Za-z0-9_-]+)", value)  # a pasted sheet link works too
    return found.group(1) if found else value


def key_path() -> Path:
    custom = config.env("GOOGLE_SERVICE_ACCOUNT_FILE", "").strip()
    return Path(custom) if custom else config.data_dir() / "google-service-account.json"


def enabled() -> bool:
    return config.team() == "main" and bool(sheet_id()) and key_path().exists()


def link() -> str:
    return f"https://docs.google.com/spreadsheets/d/{sheet_id()}" if sheet_id() else ""


def status() -> dict:
    saved = db.one("SELECT value FROM meta WHERE key='sheet_status'")
    when, state, text = (saved["value"].split("|", 2) + ["", ""])[:3] if saved else ("", "", "")
    return {"enabled": enabled(), "id_set": bool(sheet_id()), "key_found": key_path().exists(), "link": link(),
            "when": when, "state": state, "text": text}


def _save_status(state: str, text: str):
    with db.connect(watch=False) as con:  # must not count as an order change
        con.execute("INSERT OR REPLACE INTO meta VALUES('sheet_status', ?)",
                    (f"{now().isoformat(timespec='seconds')}|{state}|{text}",))


def _http(method: str, url: str, body: bytes = None, headers: dict = None) -> dict:
    request = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(request, timeout=30) as reply:
            return json.loads(reply.read() or b"{}")
    except urllib.error.HTTPError as error:
        try:
            message = json.loads(error.read())["error"]
            message = message.get("message", message) if isinstance(message, dict) else message
        except Exception:
            message = error.reason
        raise RuntimeError(f"Google said: {message}") from None


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def get_token() -> str:
    global _token
    if _token[0] and time.time() < _token[1]:
        return _token[0]
    info = json.loads(key_path().read_text())
    issued = int(time.time())
    head = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    claim = _b64(json.dumps({"iss": info["client_email"], "scope": SCOPE, "aud": info.get("token_uri", TOKEN_URL),
                             "iat": issued, "exp": issued + 3600}).encode())
    key = serialization.load_pem_private_key(info["private_key"].encode(), None)
    signature = key.sign(f"{head}.{claim}".encode(), padding.PKCS1v15(), hashes.SHA256())
    reply = _http("POST", info.get("token_uri", TOKEN_URL), urllib.parse.urlencode({
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
        "assertion": f"{head}.{claim}.{_b64(signature)}"}).encode(),
        {"Content-Type": "application/x-www-form-urlencoded"})
    _token = (reply["access_token"], time.time() + int(reply.get("expires_in", 3600)) - 120)
    return _token[0]


def _api(method: str, path: str, body=None) -> dict:
    return _http(method, f"{API}/{sheet_id()}{path}", json.dumps(body).encode() if body is not None else None,
                 {"Authorization": f"Bearer {get_token()}", "Content-Type": "application/json"})


def sync_now(force: bool = False) -> str:
    """Copy all orders into the sheet. Returns "" when fine, otherwise the problem in a short sentence."""
    global _last
    if not enabled():
        return "Google Sheet is not set up yet"
    rows = [HEADER] + [["" if v is None else v for v in row] for row in order_rows()]
    digest = hashlib.sha256(json.dumps(rows).encode()).hexdigest()
    with _work:
        if digest == _last and not force:
            return ""  # nothing changed in the orders
        try:
            titles = [s["properties"]["title"] for s in _api("GET", "?fields=sheets.properties.title").get("sheets", [])]
            if TAB not in titles:
                _api("POST", ":batchUpdate", {"requests": [{"addSheet": {"properties": {"title": TAB}}}]})
            _api("POST", f"/values/{TAB}:clear", {})
            _api("PUT", f"/values/{TAB}!A1?valueInputOption=RAW", {"values": rows})
        except Exception as error:
            text = str(error)[:200]
            if text != (status()["text"] if status()["state"] == "error" else None):
                _save_status("error", text)
            log.warning("Google Sheet sync failed: %s", text)
            return text
        _last = digest
        _save_status("ok", f"{len(rows) - 1} orders")
        return ""


def _run():
    global _timer
    with _guard:
        _timer = None
    sync_now()


def touch():
    """Something changed: sync soon (many changes in a row become one sync)."""
    global _timer
    if not enabled():
        return
    with _guard:
        if _timer is None:
            _timer = threading.Timer(DELAY, _run)
            _timer.daemon = True
            _timer.start()
