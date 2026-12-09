import json
import logging
import threading
import urllib.request
import uuid

from . import config, db

log = logging.getLogger("hisab.telegram")


def token() -> str:
    if config.team() != "main":  # each other team uses its own bot, saved from its Settings page
        saved = db.one("SELECT value FROM meta WHERE key='telegram_token'")
        return saved["value"] if saved else ""
    return config.env("TELEGRAM_BOT_TOKEN")


def chat_id() -> str:
    """The chat joined with the Connect button, otherwise TELEGRAM_CHAT_ID from .env (optional)."""
    saved = db.one("SELECT value FROM meta WHERE key='telegram_chat'")
    return saved["value"] if saved else (config.env("TELEGRAM_CHAT_ID") if config.team() == "main" else "")


def configured() -> bool:
    return bool(token() and chat_id())


def call(method: str, payload: dict, timeout: int = 30):
    """Returns Telegram's 'result', or None when it failed."""
    url = f"https://api.telegram.org/bot{token()}/{method}"
    request = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = json.loads(response.read())
            return data.get("result", True) if data.get("ok") else None
    except Exception as error:  # never log the URL, it contains the token
        log.warning("Telegram %s failed: %s", method, type(error).__name__)
        return None


def _post(method: str, body: bytes, content_type: str) -> bool:
    url = f"https://api.telegram.org/bot{token()}/{method}"
    request = urllib.request.Request(url, data=body, headers={"Content-Type": content_type})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status == 200
    except Exception as error:
        log.warning("Telegram %s failed: %s", method, type(error).__name__)
        return False


def keyboard(buttons):
    """[[("Label", "callback")]] -> Telegram inline keyboard."""
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in buttons]}


def send(text: str, buttons=None, to=None) -> bool:
    target = to or (chat_id() if token() else "")
    if not (token() and target):
        return False
    payload = {"chat_id": target, "text": text[:4000]}
    if buttons:
        payload["reply_markup"] = keyboard(buttons)
    return call("sendMessage", payload) is not None


def send_later(text: str):
    """Send without making the web page wait."""
    if configured():
        threading.Thread(target=send, args=(text,), daemon=True).start()


def send_file(path, caption="") -> bool:
    if not configured():
        return False
    boundary = uuid.uuid4().hex
    parts = []
    for name, value in (("chat_id", chat_id()), ("caption", caption)):
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{path.name}"'
                 f'\r\nContent-Type: application/octet-stream\r\n\r\n'.encode())
    parts.append(path.read_bytes() + f"\r\n--{boundary}--\r\n".encode())
    return _post("sendDocument", b"".join(parts), f"multipart/form-data; boundary={boundary}")


def bot_username() -> str:
    me = call("getMe", {}, 10)
    return me.get("username", "") if isinstance(me, dict) else ""
