from urllib.parse import urlencode

from fastapi import Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from . import config, teams, util

templates = Jinja2Templates(directory=str(config.ROOT / "app" / "templates"))
templates.env.filters.update(inr=util.inr, rupees=util.rupees, day=util.nice_date)
templates.env.finalize = lambda value: "" if value is None else value  # never print "None" in a field
# changes whenever a static file changes, so browsers can cache them for a long time
VERSION = str(int(max(f.stat().st_mtime for f in (config.ROOT / "app" / "static").glob("*.*"))))
templates.env.globals.update(profit=util.profit, v=VERSION)


def page(request: Request, name: str, **context):
    context.setdefault("user", getattr(request.state, "user", None))
    context["msg"] = request.query_params.get("msg", "")
    context["err"] = request.query_params.get("err", "")
    context.setdefault("today", util.today())
    context.setdefault("plan", teams.plan() if context.get("user") else None)
    plan = context["plan"]
    context.setdefault("quota", teams.quota() if plan and plan["free"] and not plan["owner"] else None)
    return templates.TemplateResponse(request, name, context)


def go(path: str, msg: str = "", err: str = ""):
    query = {k: v for k, v in (("msg", msg), ("err", err)) if v}
    if query:
        path += ("&" if "?" in path else "?") + urlencode(query)
    return RedirectResponse(path, status_code=303)
