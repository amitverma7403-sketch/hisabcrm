from fastapi import APIRouter, Depends, Request

from .. import bot, db, security, sheets, telegram
from ..security import boss_user, check_csrf, current_user
from ..util import FormError, clean, log, need, note
from ..web import go, page

router = APIRouter()


@router.get("/login")
def login_page(request: Request):
    return page(request, "login.html", user=None, no_users=not db.one("SELECT 1 FROM users"))


@router.post("/login")
async def login(request: Request):
    form = await request.form()
    username = clean(form, "username", 60)
    key = (request.client.host if request.client else "", username.lower())
    if security.too_many_attempts(key):
        return go("/login", err="Too many wrong tries. Wait 15 minutes.")
    row = db.one("SELECT * FROM users WHERE username=? AND active=1", username)
    if not row or not security.check_password(str(form.get("password") or ""), row["password"]):
        security.failed_attempt(key)
        if row:
            note(row, "Wrong password tried on this login")
        return go("/login", err="Wrong username or password")
    security.clear_attempts(key)
    note(row, "Logged in")
    response = go("/")
    response.set_cookie(security.COOKIE, security.create_session(row["id"]), httponly=True, samesite="lax",
                        secure=request.url.scheme == "https", max_age=security.SESSION_DAYS * 86400)
    return response


@router.post("/logout", dependencies=[Depends(check_csrf)])
def logout(request: Request, user=Depends(current_user)):
    note(user, "Logged out")
    security.end_session(request.cookies.get(security.COOKIE))
    response = go("/login")
    response.delete_cookie(security.COOKIE)
    return response


def telegram_state(user) -> dict:
    if not user["boss"]:
        return {}
    code = bot.live_code() if telegram.token() and not telegram.configured() else ""
    name = telegram.bot_username() if code else ""
    return {"token": bool(telegram.token()), "connected": telegram.configured(),
            "link": f"https://t.me/{name}?start={code}" if code and name else "", "waiting": bool(code)}


@router.get("/more")
def more(request: Request, user=Depends(current_user)):
    return page(request, "more.html", telegram_ok=telegram.configured(), tg=telegram_state(user),
                sheet=sheets.status() if user["boss"] else None)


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


@router.get("/team")
def team(request: Request, user=Depends(boss_user)):
    return page(request, "team.html", members=db.rows("SELECT * FROM users ORDER BY role, name"))


@router.post("/team", dependencies=[Depends(check_csrf)])
async def add_member(request: Request, user=Depends(boss_user)):
    form = await request.form()
    username = need(form, "username", "Username")
    name = need(form, "name", "Name")
    hashed = security.hash_password(good_password(form))
    if db.one("SELECT 1 FROM users WHERE username=?", username):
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
