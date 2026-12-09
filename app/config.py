import contextvars
import os
import re
from contextlib import contextmanager
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Asia/Kolkata")


def _load_env():
    path = ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_env()


def env(name, default=""):
    return os.environ.get(name, default)


SLUG = re.compile(r"^[a-z0-9]{2,20}$")
_team = contextvars.ContextVar("team", default="main")


def team() -> str:
    """Which team's data this request / job is working on. 'main' is the owner's own shop."""
    return _team.get()


@contextmanager
def using(slug: str):
    if slug != "main" and not SLUG.match(slug):
        raise ValueError("bad team name")
    token = _team.set(slug)
    try:
        yield
    finally:
        _team.reset(token)


def data_dir() -> Path:
    path = Path(env("DATA_DIR") or ROOT / "data")
    if team() != "main":  # every other team has its own folder: database, key, bills, backups
        path = path / "teams" / team()
    path.mkdir(parents=True, exist_ok=True)
    return path
