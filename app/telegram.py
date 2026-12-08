import json
import logging
import threading
import urllib.request
import uuid

from . import config

log = logging.getLogger("hisab.telegram")


def configured() -> bool:
    return bool(config.env("TELEGRAM_BOT_TOKEN") and config.env("TELEGRAM_CHAT_ID"))


def _post(method: str, body: bytes, content_type: str) -> bool:
    url = f"https://api.telegram.org/bot{config.env('TELEGRAM_BOT_TOKEN')}/{method}"
    request = urllib.request.Request(url, data=body, headers={"Content-Type": content_type})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status == 200
    except Exception as error:  # never log the URL, it contains the token
        log.warning("Telegram %s failed: %s", method, type(error).__name__)
        return False


def send(text: str) -> bool:
    if not configured():
        return False
    body = json.dumps({"chat_id": config.env("TELEGRAM_CHAT_ID"), "text": text[:4000]}).encode()
    return _post("sendMessage", body, "application/json")


def send_later(text: str):
    """Send without making the web page wait."""
    if configured():
        threading.Thread(target=send, args=(text,), daemon=True).start()


def send_file(path, caption="") -> bool:
    if not configured():
        return False
    boundary = uuid.uuid4().hex
    parts = []
    for name, value in (("chat_id", config.env("TELEGRAM_CHAT_ID")), ("caption", caption)):
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{path.name}"'
                 f'\r\nContent-Type: application/octet-stream\r\n\r\n'.encode())
    parts.append(path.read_bytes() + f"\r\n--{boundary}--\r\n".encode())
    return _post("sendDocument", b"".join(parts), f"multipart/form-data; boundary={boundary}")
