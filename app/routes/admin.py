"""Owner-only admin panel: add teams and look inside any team (for support)."""
from fastapi import APIRouter, Depends, Request

from .. import config, db, security, teams
from ..security import Forbidden, check_csrf, current_user
from ..util import FormError, need, note
from ..web import go, page
from .account import good_password

router = APIRouter()


def admin_user(request: Request) -> dict:
    user = current_user(request)
    if not user.get("admin"):
        raise Forbidden()
    return user


@router.get("/admin")
def admin_page(request: Request, user=Depends(admin_user)):
    rows = [{**dict(t), **teams.stats(t["slug"]), "plan": teams.plan(t["slug"])} for t in teams.all_teams()]
    with config.using("main"):
        blocks = db.rows("SELECT * FROM blocks ORDER BY created_at DESC")
    return page(request, "admin.html", teams=rows, mine=teams.stats("main"), blocks=blocks, rev=teams.revenue())


@router.get("/admin/invoice/{order_id}")
def admin_invoice(request: Request, order_id: str, user=Depends(admin_user)):
    from .public import show_invoice
    return show_invoice(request, order_id, None)


@router.post("/admin/unblock", dependencies=[Depends(check_csrf)])
async def unblock(request: Request, user=Depends(admin_user)):
    form = await request.form()
    ip = need(form, "ip", "Address")
    security.unblock_ip(ip)
    note(user, f"Unblocked {ip}")
    return go("/admin", f"{ip} can use the site again")


@router.post("/admin/teams", dependencies=[Depends(check_csrf)])
async def add_team(request: Request, user=Depends(admin_user)):
    form = await request.form()
    name = need(form, "name", "Team name")
    slug = need(form, "slug", "Team code").lower()
    teams.create(name, slug, need(form, "username", "Boss username"), need(form, "boss_name", "Boss name"), good_password(form))
    note(user, f"Created team {name} ({slug})")
    return go("/admin", f"Team {name} is ready. Give them the username and password.")


def team_or_404(slug: str):
    team = teams.get(slug)
    if not team:
        raise FormError("Team not found")
    return team


@router.post("/admin/teams/{slug}/view", dependencies=[Depends(check_csrf)])
def view_team(request: Request, slug: str, user=Depends(admin_user)):
    team = team_or_404(slug)
    note(user, f"Opened team {team['name']} to look inside")
    response = go("/")
    response.set_cookie(teams.VIEW_COOKIE, slug, httponly=True, samesite="lax",
                        secure=request.url.scheme == "https", max_age=8 * 3600)
    return response


@router.post("/admin/exit", dependencies=[Depends(check_csrf)])
def exit_view():
    response = go("/admin")
    response.delete_cookie(teams.VIEW_COOKIE)
    return response


@router.post("/admin/teams/{slug}/reset", dependencies=[Depends(check_csrf)])
async def reset_boss(request: Request, slug: str, user=Depends(admin_user)):
    team = team_or_404(slug)
    form = await request.form()
    password = security.hash_password(good_password(form))
    with config.using(slug):
        boss = db.one("SELECT id FROM users WHERE role='boss' ORDER BY id")
        db.run("UPDATE users SET password=?, active=1 WHERE id=?", password, boss["id"])
        db.run("DELETE FROM sessions WHERE user_id=?", boss["id"])
    note(user, f"Reset the boss password of team {team['name']}")
    return go("/admin", "Boss password changed")


@router.post("/admin/teams/{slug}/plan", dependencies=[Depends(check_csrf)])
async def team_plan(slug: str, request: Request, user=Depends(admin_user)):
    team = team_or_404(slug)
    form = await request.form()
    if form.get("action") == "clear":
        db.run("UPDATE teams SET plan_until=NULL WHERE slug=?", slug)
        message = "Now on the free plan"
    else:
        try:
            days = int(str(form.get("days") or "30").strip())
        except ValueError:
            days = 0
        if not 1 <= days <= 3650:
            raise FormError("Days must be between 1 and 3650")
        message = f"{days} free Pro days given, until {teams.give_free(slug, days, str(form.get('note') or '').strip())}"
    note(user, f"{message}: team {team['name']}")
    return go("/admin", message)


@router.post("/admin/teams/{slug}/toggle", dependencies=[Depends(check_csrf)])
def toggle_team(slug: str, user=Depends(admin_user)):
    team = team_or_404(slug)
    db.run("UPDATE teams SET active=? WHERE slug=?", 0 if team["active"] else 1, slug)
    note(user, f"{'Stopped' if team['active'] else 'Restored'} team {team['name']}")
    return go("/admin", "Team stopped. Nobody in it can log in." if team["active"] else "Team can log in again")
