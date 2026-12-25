import logging
import threading
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware

from . import bot, config, db, jobs, security, teams
from .routes import account, admin, bookings, cards, khata, money, orders, public
from .util import FormError
from .web import go

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


def create_app(run_jobs: bool = True) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app):
        db.init()
        teams.init_all()
        stop = threading.Event()
        if run_jobs:
            jobs.start(stop)
            bot.start(stop)
        yield
        stop.set()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=config.ROOT / "app" / "static"), name="static")
    for module in (account, orders, bookings, cards, khata, money, admin, public):
        app.include_router(module.router)

    @app.get("/favicon.ico")
    def favicon():
        return FileResponse(config.ROOT / "app" / "static" / "icon.svg")

    @app.middleware("http")
    async def pick_team(request: Request, call_next):
        slug, viewing = teams.pick(request.cookies)  # each team works on its own database
        request.state.viewing = viewing
        with config.using(slug):
            return await call_next(request)

    @app.middleware("http")
    async def keep_blocked_out(request: Request, call_next):
        path = request.url.path
        if not path.startswith("/static") and path != "/razorpay/webhook" and security.client_ip(request) in security.blocked_ips():
            return PlainTextResponse("Access blocked. If this is a mistake, please contact the site owner.", status_code=403)
        return await call_next(request)

    @app.middleware("http")
    async def headers(request: Request, call_next):
        response = await call_next(request)
        path = request.url.path
        if not path.startswith("/static"):
            response.headers["Cache-Control"] = "no-store"
        elif "v" in request.query_params or path.startswith("/static/fonts/"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        return response

    app.add_middleware(GZipMiddleware, minimum_size=800)

    @app.exception_handler(security.NotLoggedIn)
    def not_logged_in(request, exc):
        if request.url.path == "/" and request.method == "GET":
            return public.landing(request)  # visitors see the home page, not a login box
        return go("/login")

    @app.exception_handler(teams.PlanRequired)
    def plan_needed(request, exc):
        user = getattr(request.state, "user", None)
        if user and user["boss"]:
            return go("/billing", err=str(exc))  # the boss can upgrade right there
        return bad_form(request, exc)  # a team member just sees the reason

    @app.exception_handler(security.Forbidden)
    def forbidden(request, exc):
        return PlainTextResponse("Not allowed", status_code=403)

    @app.exception_handler(FormError)
    def bad_form(request: Request, exc):
        back = urlsplit(request.headers.get("referer") or "/")
        query = "&".join(p for p in back.query.split("&") if p and not p.startswith(("msg=", "err=")))
        path = "/" + back.path.lstrip("/")
        return go(path + (f"?{query}" if query else ""), err=str(exc))

    return app


app = create_app()
