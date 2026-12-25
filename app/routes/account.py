from fastapi import APIRouter, Depends, Request

from .. import bot, config, db, security, teams, telegram
from ..security import boss_user, check_csrf, current_user
from ..util import FormError, clean, log, need, note
from ..web import go, page

router = APIRouter()


@router.get("/login")
def login_page(request: Request):
    from .public import google_ready
    return page(request, "login.html", user=None, no_users=not db.one("SELECT 1 FROM users"), google=google_ready())


@router.post("/login")
async def login(request: Request):
    form = await request.form()
    username = clean(form, "username", 60)
    ip = security.client_ip(request)
    key = (ip, username.lower())
    if form.get("website"):  # the hidden box: only a bot fills it
        security.strike(ip, "Bot-like login form", limit=3)
        return go("/login", err="Wrong username or password")
    left = security.lock_left(key)
    if left:
        return go("/login", err=f"Too many wrong passwords. This login is locked, try again in {-(-left // 60)} minute(s).")
    found = []
    for slug in teams.login_slugs():
        with config.using(slug):
            row = db.one("SELECT * FROM users WHERE username=? AND active=1", username)
        if row:
            found.append((slug, row))
    chosen = next(((slug, row) for slug, row in found if security.check_password(str(form.get("password") or ""), row["password"])), None)
    if not chosen:
        locked = security.wrong_password(key)
        security.strike(ip, "Many wrong passwords", limit=25)  # one address trying many logins
        if found:
            with config.using(found[0][0]):
                note(found[0][1], "Wrong password tried on this login")
        if locked:
            return go("/login", err="5 wrong passwords. This login is locked for 5 minutes.")
        return go("/login", err="Wrong username or password")
    slug, row = chosen
    security.clear_attempts(key)
    return start_session(request, slug, row)


def start_session(request: Request, slug: str, row, message: str = ""):
    """Logs a person in (password, signup or Google) and sends them to the dashboard."""
    with config.using(slug):
        note(row, "Logged in")
        token = security.create_session(row["id"])
    response = go("/", message)
    secure = request.url.scheme == "https"
    response.set_cookie(security.COOKIE, token, httponly=True, samesite="lax", secure=secure, max_age=security.SESSION_DAYS * 86400)
    response.set_cookie(teams.TEAM_COOKIE, slug, httponly=True, samesite="lax", secure=secure, max_age=security.SESSION_DAYS * 86400)
    response.delete_cookie(teams.VIEW_COOKIE)
    return response


@router.post("/logout", dependencies=[Depends(check_csrf)])
def logout(request: Request, user=Depends(current_user)):
    note(user, "Logged out")
    token = request.cookies.get(security.COOKIE)
    security.end_session(token)
    with config.using("main"):
        security.end_session(token)  # the owner's own login lives in the main shop
    response = go("/login")
    for name in (security.COOKIE, teams.TEAM_COOKIE, teams.VIEW_COOKIE):
        response.delete_cookie(name)
    return response


def telegram_state(user) -> dict:
    if not user["boss"]:
        return {}
    code = bot.live_code() if telegram.token() and not telegram.configured() else ""
    name = telegram.bot_username() if code else ""
    return {"token": bool(telegram.token()), "connected": telegram.configured(),
            "link": f"https://t.me/{name}?start={code}" if code and name else "", "waiting": bool(code), "own_bot": config.team() != "main"}


@router.get("/more")
def more(request: Request, user=Depends(current_user)):
    return page(request, "more.html", telegram_ok=telegram.configured(), tg=telegram_state(user))


def good_password(form) -> str:
    password = str(form.get("password") or "")
    if len(password) < 8:
        raise FormError("Password must be at least 8 characters")
    return password


@router.post("/password", dependencies=[Depends(check_csrf)])
async def password(request: Request, user=Depends(current_user)):
    form = await request.form()
    row = db.one("SELECT password FROM users WHERE id=?", user["id"])
    if not security.check_password(str(form.get("old") or ""), row["password"]):
        raise FormError("Old password is wrong")
    db.run("UPDATE users SET password=? WHERE id=?", security.hash_password(good_password(form)), user["id"])
    note(user, "Changed own password")
    return go("/more", "Password changed")


@router.post("/account/email", dependencies=[Depends(check_csrf)])
async def save_email(request: Request, user=Depends(current_user)):
    """The e-mail used for Sign in with Google."""
    form = await request.form()
    email = clean(form, "email", 120).lower()
    if email and ("@" not in email or "." not in email.split("@")[-1]):
        raise FormError("Enter a correct e-mail")
    if email and teams.email_taken(email) and not db.one("SELECT 1 FROM users WHERE id=? AND lower(email)=?", user["id"], email):
        raise FormError("This e-mail is already used by another login")
    db.run("UPDATE users SET email=? WHERE id=?", email, user["id"])
    note(user, "Saved login e-mail" if email else "Removed login e-mail")
    return go("/more", "E-mail saved" if email else "E-mail removed")


@router.get("/team")
def team(request: Request, user=Depends(boss_user)):
    return page(request, "team.html", members=db.rows("SELECT * FROM users ORDER BY role, name"),
                can_add=teams.plan()["paid"])


@router.post("/team", dependencies=[Depends(check_csrf)])
async def add_member(request: Request, user=Depends(boss_user)):
    teams.need_paid("Adding team members")
    form = await request.form()
    username = need(form, "username", "Username")
    name = need(form, "name", "Name")
    hashed = security.hash_password(good_password(form))
    if teams.username_taken(username):
        raise FormError("This username already exists")
    with db.connect() as con:
        con.execute("INSERT INTO users(username, name, password) VALUES(?,?,?)", (username, name, hashed))
        log(con, user, f"Added team member {name}")
    return go("/team", f"{name} can now log in")


@router.post("/team/{member_id}", dependencies=[Depends(check_csrf)])
async def change_member(request: Request, member_id: int, user=Depends(boss_user)):
    form = await request.form()
    member = db.one("SELECT * FROM users WHERE id=? AND role='staff'", member_id)
    if not member:
        raise FormError("Member not found")
    if form.get("action") == "reset":
        db.run("UPDATE users SET password=? WHERE id=?", security.hash_password(good_password(form)), member_id)
        message = "Password reset"
    else:
        db.run("UPDATE users SET active=? WHERE id=?", 0 if member["active"] else 1, member_id)
        message = "Access removed" if member["active"] else "Access restored"
    db.run("DELETE FROM sessions WHERE user_id=?", member_id)
    note(user, f"{message}: {member['name']}")
    return go("/team", message)
