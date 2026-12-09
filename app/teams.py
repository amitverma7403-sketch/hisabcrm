"""Teams: the owner's own shop is 'main'. Every other team has a separate database and folder."""
from . import config, db, security
from .util import FormError, now

TEAM_COOKIE = "hisab_team"
VIEW_COOKIE = "hisab_view"


def all_teams():
    with config.using("main"):
        return db.rows("SELECT * FROM teams ORDER BY created_at, slug")


def get(slug: str):
    if not config.SLUG.match(slug or ""):
        return None
    with config.using("main"):
        return db.one("SELECT * FROM teams WHERE slug=?", slug)


def login_slugs() -> list:
    return ["main"] + [t["slug"] for t in all_teams() if t["active"]]


def pick(cookies) -> tuple:
    """(team to work on, is the owner looking inside it). Only a real owner session makes 'looking' work."""
    view = cookies.get(VIEW_COOKIE, "")
    if get(view):
        return view, True
    team = get(cookies.get(TEAM_COOKIE, ""))
    if team and team["active"]:
        return team["slug"], False
    return "main", False


def username_taken(username: str) -> bool:
    for slug in ["main"] + [t["slug"] for t in all_teams()]:
        with config.using(slug):
            if db.one("SELECT 1 FROM users WHERE lower(username)=lower(?)", username):
                return True
    return False


def init_all():
    for team in all_teams():
        with config.using(team["slug"]):
            db.init()


def create(name: str, slug: str, username: str, boss_name: str, password: str):
    if not config.SLUG.match(slug) or slug == "main":
        raise FormError("Team code must be 2-20 small letters or numbers, like friend1")
    if get(slug):
        raise FormError("A team with this code already exists")
    if username_taken(username):
        raise FormError("This username is already used by someone")
    with config.using("main"):
        db.run("INSERT INTO teams(slug, name, created_at) VALUES(?,?,?)", slug, name, now().isoformat(timespec="seconds"))
    with config.using(slug):
        db.init()
        db.run("INSERT INTO users(username, name, password, role) VALUES(?,?,?,'boss')",
               username, boss_name, security.hash_password(password))


def stats(slug: str) -> dict:
    with config.using(slug):
        return {"orders": db.one("SELECT COUNT(*) n FROM orders")["n"],
                "users": db.one("SELECT COUNT(*) n FROM users")["n"],
                "boss": db.one("SELECT username FROM users WHERE role='boss' ORDER BY id")}
