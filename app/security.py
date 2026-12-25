import hashlib
import hmac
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
