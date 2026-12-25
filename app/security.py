import hashlib
import hmac
import ipaddress
import os
import secrets
import time
from datetime import timedelta

from cryptography.fernet import Fernet, InvalidToken
from fastapi import Request

from . import config, db
from .util import now

COOKIE = "hisab_session"
SESSION_DAYS = 30


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 310_000)
    return f"{salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    salt, digest = stored.split("$")
    test = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 310_000)
    return hmac.compare_digest(test.hex(), digest)


def _fernet() -> Fernet:
    path = config.data_dir() / "secret.key"
    if not path.exists():
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(Fernet.generate_key())
    return Fernet(path.read_bytes().strip())


def encrypt(text: str) -> bytes:
    return _fernet().encrypt(text.encode())


def decrypt(blob) -> str:
    if not blob:
        return ""
    try:
        return _fernet().decrypt(blob).decode()
    except InvalidToken:
        return ""


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    expires = (now() + timedelta(days=SESSION_DAYS)).isoformat()
    db.run("DELETE FROM sessions WHERE expires < ?", now().isoformat())
    db.run("INSERT INTO sessions VALUES(?,?,?,?)", _hash(token), user_id, secrets.token_urlsafe(16), expires)
    return token


def end_session(token: str):
    db.run("DELETE FROM sessions WHERE token_hash=?", _hash(token or ""))


class NotLoggedIn(Exception):
    pass


class Forbidden(Exception):
    pass


VIEW_NOTE = " (by admin)"


def _find(token: str):
    row = db.one("SELECT u.id, u.name, u.username, u.role, u.email, s.csrf FROM sessions s JOIN users u ON u.id=s.user_id "
                 "WHERE s.token_hash=? AND s.expires > ? AND u.active=1", _hash(token), now().isoformat())
    if not row:
        return None
    user = dict(row)
    user["boss"] = user["role"] == "boss"
    # the owner = the first boss of the main shop; only this login gets the Admin button
    first = db.one("SELECT MIN(id) v FROM users WHERE role='boss'")["v"]
    user["admin"] = config.team() == "main" and user["boss"] and user["id"] == first
    return user


def current_user(request: Request) -> dict:
    token = request.cookies.get(COOKIE)
    if not token:
        raise NotLoggedIn()
    if getattr(request.state, "viewing", False):
        # the owner is looking inside another team: log in is checked in the main shop, work happens in the team
        with config.using("main"):
            owner = _find(token)
        if not owner or not owner["admin"]:
            raise NotLoggedIn()
        boss = db.one("SELECT id, name, username, role FROM users WHERE role='boss' AND active=1 ORDER BY id")
        if not boss:
            raise Forbidden()
        user = {**dict(boss), "boss": True, "admin": False, "csrf": owner["csrf"], "viewing": config.team()}
    else:
        user = _find(token)
        if not user:
            raise NotLoggedIn()
    request.state.user = user
    return user


def boss_user(request: Request) -> dict:
    user = current_user(request)
    if not user["boss"]:
        raise Forbidden()
    return user


async def check_csrf(request: Request):
    user = current_user(request)
    form = await request.form()
    if not hmac.compare_digest(str(form.get("csrf") or "").encode(), user["csrf"].encode()):
        raise Forbidden()


# simple in-memory login throttle
_fails: dict = {}


def too_many_attempts(key) -> bool:
    _fails[key] = [t for t in _fails.get(key, []) if time.time() - t < 900]
    return len(_fails[key]) >= 8


def failed_attempt(key):
    _fails.setdefault(key, []).append(time.time())


def clear_attempts(key):
    _fails.pop(key, None)


# 5 wrong passwords lock that login (from that address) for 5 minutes
LOCK_AFTER, LOCK_SECONDS = 5, 300
_locked: dict = {}


def lock_left(key) -> int:
    """Seconds this login is still locked (0 = free to try)."""
    until = _locked.get(key, 0)
    if until <= time.time():
        _locked.pop(key, None)
        return 0
    return int(until - time.time()) + 1


def wrong_password(key) -> bool:
    """Counts a wrong password. True when this was the last try and the login is now locked."""
    tries = [t for t in _fails.get(key, []) if time.time() - t < 900] + [time.time()]
    _fails[key] = tries
    if len(tries) >= LOCK_AFTER:
        _locked[key] = time.time() + LOCK_SECONDS
        _fails.pop(key, None)
        return True
    return False


# ---------- bots and abuse ----------
_blocked: set = set()
_loaded = 0.0
_strikes: dict = {}
_used: set = set()
HUMAN_MIN_MS = 1200
HUMAN_MAX_AGE = 600


def client_ip(request: Request) -> str:
    """The visitor's real address. Behind our own nginx the address comes from nginx, never from the visitor."""
    peer = request.client.host if request.client else ""
    if peer in ("127.0.0.1", "::1"):
        real = request.headers.get("x-real-ip") or request.headers.get("x-forwarded-for", "").split(",")[-1]
        if real.strip():
            return real.strip()[:64]
    return peer


def _never_block(ip: str) -> bool:
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return not ip  # an empty address cannot be blocked
    return address.is_loopback or address.is_private


def blocked_ips() -> set:
    global _blocked, _loaded
    if time.time() - _loaded > 20:  # a short cache, so every request is not a database read
        with config.using("main"):
            _blocked = {r["ip"] for r in db.rows("SELECT ip FROM blocks")}
        _loaded = time.time()
    return _blocked


def block_ip(ip: str, reason: str) -> bool:
    global _loaded
    if _never_block(ip):
        return False
    with config.using("main"):
        db.run("INSERT INTO blocks(ip, reason, created_at) VALUES(?,?,?) "
               "ON CONFLICT(ip) DO UPDATE SET hits=hits+1", ip, reason[:200], now().isoformat(timespec="seconds"))
    _blocked.add(ip)
    _loaded = time.time()
    return True


def unblock_ip(ip: str):
    global _loaded
    with config.using("main"):
        db.run("DELETE FROM blocks WHERE ip=?", ip)
    _blocked.discard(ip)
    _strikes.pop(ip, None)
    _loaded = time.time()


def strike(ip: str, reason: str, limit: int = 8, window: int = 900) -> bool:
    """Counts a bad action (wrong human check, bot-like form...). Too many in a short time block the address."""
    marks = [t for t in _strikes.get(ip, []) if time.time() - t < window] + [time.time()]
    _strikes[ip] = marks
    if len(marks) >= limit:
        block_ip(ip, f"{reason} ({len(marks)} times in {window // 60} minutes)")
        return True
    return False


def reset_abuse():
    global _blocked, _loaded
    _blocked, _loaded = set(), 0.0
    _strikes.clear()
    _used.clear()
    _locked.clear()
    _fails.clear()


def _human_secret() -> bytes:
    with config.using("main"):
        path = config.data_dir() / "human.key"
    if not path.exists():
        path.write_bytes(secrets.token_bytes(32))
    return path.read_bytes()


def looks_human(stats: dict) -> bool:
    """What the page saw: real (not scripted) mouse, touch, key or scroll events, and some time spent on the page."""
    def number(name):
        try:
            return int(stats.get(name) or 0)
        except (TypeError, ValueError):
            return 0
    if number("ms") < HUMAN_MIN_MS or number("fake") > 0:
        return False
    return number("moves") >= 3 or number("touch") >= 2 or number("keys") >= 1 or number("scroll") >= 2


def human_token(ip: str) -> str:
    stamp, nonce = str(int(time.time())), secrets.token_hex(6)
    sign = hmac.new(_human_secret(), f"{stamp}|{nonce}|{ip}".encode(), hashlib.sha256).hexdigest()
    return f"{stamp}.{nonce}.{sign}"


def human_ok(token: str, ip: str) -> bool:
    stamp, _, rest = str(token or "").partition(".")
    nonce, _, sign = rest.partition(".")
    if not stamp.isdecimal() or not nonce or time.time() - int(stamp) > HUMAN_MAX_AGE:
        return False
    good = hmac.new(_human_secret(), f"{stamp}|{nonce}|{ip}".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(good, sign) or token in _used:
        return False
    _used.add(token)  # one check, one sign-in
    if len(_used) > 5000:
        _used.clear()
    return True
