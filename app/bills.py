"""Bill photos / PDFs, saved in data/bills."""
import secrets

from . import config, db
from .util import FormError, now

MAX_BYTES = 10 * 1024 * 1024
MAX_PER_ORDER = 10
TYPES = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp", "pdf": "application/pdf"}


def kind_of(data: bytes):
    """Decided from the file's own first bytes, never from its name."""
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:5] == b"%PDF-":
        return "pdf"
    return None


def folder():
    path = config.data_dir() / "bills"
    path.mkdir(exist_ok=True)
    return path


async def read_uploads(form, name="bill"):
    """Return [(extension, original name, bytes)] after checking every file."""
    found = []
    for item in form.getlist(name):
        if isinstance(item, str) or not item.filename:
            continue
        data = await item.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise FormError("Bill file is larger than 10 MB")
        kind = kind_of(data)
        if not kind:
            raise FormError("Bill must be a photo (JPG, PNG, WEBP) or a PDF")
        found.append((kind, item.filename[-100:], data))
    return found


def save(con, user, order_id, files) -> int:
    count = con.execute("SELECT COUNT(*) n FROM bills WHERE order_id=?", (order_id,)).fetchone()["n"]
    if count + len(files) > MAX_PER_ORDER:
        raise FormError(f"Only {MAX_PER_ORDER} bill files per order")
    for kind, original, data in files:
        stored = f"{order_id}-{secrets.token_hex(8)}.{kind}"
        (folder() / stored).write_bytes(data)
        con.execute("INSERT INTO bills(order_id, stored, original, uploaded_by, at) VALUES(?,?,?,?,?)",
                    (order_id, stored, original, user["id"], now().isoformat(timespec="seconds")))
    return len(files)


def of(order_id):
    return db.rows("SELECT * FROM bills WHERE order_id=? ORDER BY id", order_id)


def remove_file(stored: str):
    (folder() / stored).unlink(missing_ok=True)
