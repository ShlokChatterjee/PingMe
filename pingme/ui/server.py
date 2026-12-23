"""The desktop app's local web server: FastAPI on 127.0.0.1, one secret token per launch.

Every request must carry the token. The window opens `/?token=...` once; the server
answers with an HttpOnly, SameSite=Strict cookie and a redirect that drops the token
from the address. Requests that change something (every non-GET) must also send the
token in the X-PingMe-Token header, which htmx adds from the page; a page on another
local port cannot set that header, so it cannot forge requests. The Host header must
be this server's own address, which defeats DNS rebinding.

Pages are server-rendered Jinja templates; htmx swaps in partial responses. All work
goes through PingMeService.
"""

from __future__ import annotations

import logging
import secrets
import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from pingme import __version__
from pingme.clock import format_local
from pingme.config import ConfigError
from pingme.desktop.instance import ACTIVATE_HEADER, ACTIVATE_PATH
from pingme.feedback import build_report
from pingme.keychain import KeychainError, keychain_name
from pingme.paths import dev_mode
from pingme.service import PingMeService
from pingme.ui import forms
from pingme.ui.screens import add_screens
from pingme.ui.tasks import TaskRunner
from pingme.ui.wizard import add_wizard

log = logging.getLogger(__name__)

HERE = Path(__file__).parent
TOKEN_COOKIE = "pingme_token"
TOKEN_HEADER = "X-PingMe-Token"
DELETE_CONFIRMATION = "DELETE"
SETUP_OPEN_PATHS = ("/setup", "/static/", "/favicon.ico")

SOURCE_LABELS = {
    "moodle": "Moodle pages",
    "moodle_ics": "Moodle calendar feed",
    "gmail": "PingMe Gmail",
}
STATE_LABELS = {"valid": "OK", "expired": "Sign-in needed", "failing": "Failing"}


def create_app(
    service: PingMeService,
    token: str,
    port: int,
    on_deleted: Callable[[], None] | None = None,
    export_dir: Path | None = None,
    runner: TaskRunner | None = None,
    activation_key: str | None = None,
    on_show: Callable[[], None] | None = None,
    start_at_login: Any = None,
    updates: Any = None,
) -> FastAPI:
    """`activation_key` lets a second PingMe launch ask this one to show its window
    (`on_show`); it grants nothing else. `start_at_login` (desktop.autostart) backs
    the Settings toggle. `updates` (pingme.updates.UpdateChecker) feeds the banner."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    def local_time(value: Any) -> str:
        if value in (None, ""):
            return "never"
        return format_local(value, service.settings.timezone)

    templates.env.filters["local"] = local_time

    def valid(candidate: str | None) -> bool:
        return bool(candidate) and secrets.compare_digest(candidate, token)

    @app.middleware("http")
    async def require_token(request: Request, call_next):
        if request.headers.get("host") not in allowed_hosts:
            return PlainTextResponse("Unknown host.", status_code=403)
        if request.url.path == ACTIVATE_PATH:
            given = request.headers.get(ACTIVATE_HEADER, "").encode("utf-8")
            if (
                request.method == "POST"
                and activation_key
                and on_show is not None
                and secrets.compare_digest(given, activation_key.encode("utf-8"))
            ):
                threading.Thread(target=on_show, daemon=True).start()
                return Response(status_code=204)
            return PlainTextResponse("Not allowed.", status_code=403)
        query_token = request.query_params.get("token")
        if request.method == "GET" and valid(query_token):
            # First load: move the token from the address into a cookie.
            response = RedirectResponse(request.url.path or "/", status_code=303)
            response.set_cookie(TOKEN_COOKIE, token, httponly=True, samesite="strict", path="/")
            return response
        if not valid(request.cookies.get(TOKEN_COOKIE)) and not valid(
            request.headers.get(TOKEN_HEADER)
        ):
            return PlainTextResponse("PingMe needs its launch token.", status_code=403)
        if request.method != "GET" and not valid(request.headers.get(TOKEN_HEADER)):
            return PlainTextResponse("Missing request token.", status_code=403)
        if service.deleted and request.url.path != "/static/style.css":
            removed = getattr(app.state, "removed", None)
            return templates.TemplateResponse(request, "deleted.html", {"removed": removed})
        path = request.url.path
        if not path.startswith(SETUP_OPEN_PATHS) and service.setup_needed():
            # First run: everything leads to the setup wizard until it finishes.
            if request.headers.get("HX-Request"):
                return HTMLResponse("", headers={"HX-Redirect": "/setup"})
            return RedirectResponse("/setup", status_code=303)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self'; script-src 'self'; frame-ancestors 'none'"
        )
        return response

    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")

    def available_update() -> Any:
        if updates is None or not service.settings.check_updates:
            return None
        return updates.available

    def page(request: Request, name: str, **context: Any) -> HTMLResponse:
        context.setdefault("active", name.split(".")[0])
        context.setdefault("update", available_update())
        return templates.TemplateResponse(request, name, {"token": token, **context})

    add_screens(app, service, page)

    # -- status --------------------------------------------------------------------

    def status_context() -> dict[str, Any]:
        summary = service.status()
        sources = [
            {
                "label": SOURCE_LABELS.get(s.source, s.source),
                "state": STATE_LABELS.get(s.state, s.state) if s.known else "Not run yet",
                "state_class": s.state if s.known else "unknown",
                "last_success": s.last_success_at,
                "last_attempt": s.last_attempt_at,
                "failures": s.consecutive_failures,
                "error": s.last_error,
            }
            for s in summary.sources
        ]
        return {"summary": summary, "sources": sources, "now": service.clock.now()}

    @app.get("/favicon.ico")
    def favicon() -> Response:
        return Response(status_code=204)

    @app.get("/status", response_class=HTMLResponse)
    def status_page(request: Request) -> HTMLResponse:
        return page(request, "status.html", **status_context())

    @app.get("/status/panel", response_class=HTMLResponse)
    def status_panel(request: Request) -> HTMLResponse:
        return page(request, "_status_panel.html", **status_context())

    @app.post("/status/open-logs", response_class=HTMLResponse)
    def open_logs(request: Request) -> HTMLResponse:
        try:
            folder = service.open_log_folder()
        except OSError as exc:
            return page(request, "_notice.html", kind="error", text=f"Could not open it: {exc}")
        return page(request, "_notice.html", kind="ok", text=f"Opened {folder}")

    # -- settings ------------------------------------------------------------------

    def start_at_login_context(notice: tuple[str, str] | None = None) -> dict[str, Any]:
        note = ""
        if start_at_login is None:
            note = "This takes effect when PingMe runs as the desktop app."
        elif not start_at_login.available:
            note = start_at_login.why_unavailable
        return {
            "start_at_login_on": service.settings.start_at_login,
            "start_at_login_note": note,
            "start_at_login_notice": notice,
        }

    def settings_context(**extra: Any) -> dict[str, Any]:
        s = service.settings
        return {
            **start_at_login_context(),
            **check_updates_context(),
            "feedback": build_report(service),
            "sections": forms.SECTIONS,
            "values": {f.name: forms.field_value(s, f) for f in forms.ALL_FIELDS},
            "secrets": [
                {"name": n, "label": forms.SECRET_LABELS[n], "stored": stored}
                for n, stored in service.secret_status().items()
            ],
            "errors": {},
            "keychain": keychain_name(),
            "data_dir": s.data_dir.resolve(),
            "settings_file": service.settings_file.resolve(),
            "dev_mode": dev_mode(),
            "confirmation": DELETE_CONFIRMATION,
            **extra,
        }

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request) -> HTMLResponse:
        return page(request, "settings.html", **settings_context())

    @app.post("/settings", response_class=HTMLResponse)
    async def save_settings(request: Request) -> HTMLResponse:
        form = {k: str(v) for k, v in (await request.form()).items()}
        changes, errors = forms.parse_settings_form(form, service.settings)
        to_set, to_clear, secret_errors = forms.parse_secrets_form(form)
        errors.update(secret_errors)
        if errors:
            return page(
                request,
                "_settings_form.html",
                **settings_context(
                    errors=errors, form=form, notice=("error", "Fix the marked fields.")
                ),
            )
        try:
            if changes:
                service.update_settings(changes)
            for name in to_clear:
                service.clear_secret(name)
            for name, value in to_set.items():
                service.set_secret(name, value)
        except (ConfigError, KeychainError) as exc:
            return page(
                request,
                "_settings_form.html",
                **settings_context(form=form, notice=("error", str(exc))),
            )
        saved = len(changes) + len(to_set) + len(to_clear)
        text = f"Saved {saved} change(s)." if saved else "Nothing changed."
        return page(request, "_settings_form.html", **settings_context(notice=("ok", text)))

    @app.post("/settings/start-at-login", response_class=HTMLResponse)
    async def save_start_at_login(request: Request) -> HTMLResponse:
        enabled = (await request.form()).get("start_at_login") == "on"
        try:
            service.update_settings({("app", "start_at_login"): enabled})
            if start_at_login is not None:
                start_at_login.sync(enabled)
        except (ConfigError, OSError) as exc:
            log.warning("start at login not changed (%s)", type(exc).__name__)
            notice = ("error", "Could not change it. Details are in the log.")
        else:
            on = (
                "PingMe will start when you sign in."
                if enabled
                else "PingMe won't start by itself."
            )
            notice = ("ok", on)
        return page(request, "_start_at_login.html", **start_at_login_context(notice))

    def check_updates_context(notice: tuple[str, str] | None = None) -> dict[str, Any]:
        return {
            "check_updates_on": service.settings.check_updates,
            "check_updates_notice": notice,
            "version": __version__,
        }

    @app.post("/settings/check-updates", response_class=HTMLResponse)
    async def save_check_updates(request: Request) -> HTMLResponse:
        enabled = (await request.form()).get("check_updates") == "on"
        try:
            service.update_settings({("app", "check_updates"): enabled})
        except ConfigError as exc:
            log.warning("update check setting not changed (%s)", type(exc).__name__)
            notice = ("error", "Could not change it. Details are in the log.")
        else:
            notice = ("ok", "Saved.")
            if enabled and updates is not None:
                threading.Thread(target=updates.check, daemon=True).start()
        return page(request, "_check_updates.html", **check_updates_context(notice))

    @app.post("/feedback/open", response_class=HTMLResponse)
    def open_feedback(request: Request) -> HTMLResponse:
        service.open_web_page(build_report(service).issue_url())
        return page(
            request,
            "_notice.html",
            kind="ok",
            text="Opened the feedback form in your browser. Check it, then submit.",
        )

    @app.post("/update/open", response_class=HTMLResponse)
    def open_update(request: Request) -> HTMLResponse:
        update = available_update()
        if update is None:
            return page(request, "_notice.html", kind="error", text="No update is known.")
        service.open_web_page(update.url)
        return page(request, "_notice.html", kind="ok", text="Opened the download page.")

    @app.get("/senders", response_class=HTMLResponse)
    def senders_page(request: Request) -> HTMLResponse:
        return page(request, "senders.html", active="", senders=service.senders(mark_printed=False))

    @app.post("/settings/export", response_class=HTMLResponse)
    def export(request: Request) -> HTMLResponse:
        try:
            path = service.export_data(export_dir)
        except OSError as exc:
            return page(request, "_notice.html", kind="error", text=f"Export failed: {exc}")
        app.state.last_export = path
        return page(request, "_export_done.html", path=path)

    @app.post("/settings/export/show", response_class=HTMLResponse)
    def show_export(request: Request) -> HTMLResponse:
        path = getattr(app.state, "last_export", None)
        if path is None:
            return page(request, "_notice.html", kind="error", text="Nothing exported yet.")
        service.open_folder(path.parent)
        return page(request, "_notice.html", kind="ok", text=f"Opened {path.parent}")

    @app.post("/settings/delete", response_class=HTMLResponse)
    async def delete_all(request: Request) -> HTMLResponse:
        form = await request.form()
        if str(form.get("confirm", "")).strip() != DELETE_CONFIRMATION:
            return page(
                request,
                "_notice.html",
                kind="error",
                text=f"Type {DELETE_CONFIRMATION} to confirm. Nothing was deleted.",
            )
        try:
            removed = service.delete_all_data()
        except (ConfigError, KeychainError, OSError) as exc:
            return page(request, "_notice.html", kind="error", text=f"Delete failed: {exc}")
        app.state.removed = removed
        if on_deleted is not None:
            on_deleted()
        # A full page load: every later request shows the "deleted" page.
        return HTMLResponse("", headers={"HX-Redirect": "/status"})

    app.state.runner = runner or TaskRunner()
    add_wizard(app, service, page, app.state.runner)

    @app.exception_handler(404)
    async def not_found(request: Request, exc: Exception) -> Response:
        return PlainTextResponse("Not found.", status_code=404)

    app.state.last_export = None
    app.state.started_at = datetime.now()
    return app
