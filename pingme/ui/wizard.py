"""The first-run setup wizard (desktop plan, "Setup wizard").

Shown until it finishes: while settings.json does not exist, or while it is marked
in progress. Steps: welcome and privacy, Moodle sign-in with the courses found, the
calendar feed (generated from the session, or pasted), where briefs go plus a test
email, the schedule, optional extras, and a first check with a daily brief preview.
Grade weights and the Outlook sender list need the first check's data, so the extras
step only records whether to show them afterwards.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from pingme.config import ConfigError, check_value, read_settings_json, update_settings_json
from pingme.keychain import KeychainError, keychain_name
from pingme.service import PingMeService
from pingme.ui import forms
from pingme.ui.tasks import StepFailed, Task, TaskRunner

STEPS = [
    ("welcome", "Welcome"),
    ("moodle", "Moodle"),
    ("calendar", "Calendar"),
    ("email", "Email"),
    ("schedule", "Schedule"),
    ("extras", "Extras"),
    ("finish", "First check"),
]
SCHEDULE_FIELDS = ("daily_time", "weekly_day", "weekly_time", "timezone")
SOURCE_LABELS = {
    "moodle_ics": "Moodle calendar feed",
    "gmail": "PingMe Gmail",
    "moodle": "Moodle pages",
}
SIGN_IN_FAILED = (
    "No signed-in Moodle page was seen: the window was closed or the 5-minute limit "
    "passed. Try again."
)

Page = Callable[..., HTMLResponse]


def go(path: str) -> HTMLResponse:
    """Send htmx (and the window) to another page."""
    return HTMLResponse("", headers={"HX-Redirect": path})


def add_wizard(app: FastAPI, service: PingMeService, page: Page, runner: TaskRunner) -> None:
    proposals: dict[str, Any] = {}  # course -> GradeProposal waiting for confirmation
    lookups: dict[str, Any] = {}  # course -> OutlineLookup

    def step_page(request: Request, step: str, **context: Any) -> HTMLResponse:
        names = [name for name, _ in STEPS]
        index = names.index(step) if step in names else len(names) - 1
        return page(
            request,
            f"setup/{step}.html",
            wizard=True,
            steps=STEPS,
            step_index=index,
            keychain=keychain_name(),
            **context,
        )

    def task_view(request: Request, task: Task) -> HTMLResponse:
        return page(request, "setup/_task.html", task=task, labels=SOURCE_LABELS)

    def notice(request: Request, kind: str, text: str) -> HTMLResponse:
        return page(request, "_notice.html", kind=kind, text=text)

    def setup_choices() -> dict[str, Any]:
        setup = read_settings_json(service.settings_file).get("setup")
        return setup if isinstance(setup, dict) else {}

    # -- welcome ------------------------------------------------------------------

    @app.get("/setup")
    def setup_home() -> RedirectResponse:
        return RedirectResponse("/setup/welcome", status_code=303)

    @app.get("/setup/welcome", response_class=HTMLResponse)
    def welcome(request: Request) -> HTMLResponse:
        return step_page(request, "welcome")

    @app.post("/setup/start")
    def start() -> HTMLResponse:
        service.begin_setup()
        return go("/setup/moodle")

    # -- tasks ----------------------------------------------------------------------

    @app.get("/setup/task/{task_id}", response_class=HTMLResponse)
    def task_status(request: Request, task_id: str) -> HTMLResponse:
        task = runner.get(task_id)
        if task is None:
            return notice(request, "error", "That step is no longer running. Try again.")
        return task_view(request, task)

    def start_task(
        request: Request, kind: str, message: str, work: Callable[[Task], Any]
    ) -> HTMLResponse:
        task = runner.start(kind, message, work)
        if task.kind != kind:
            return notice(request, "error", f"Wait for “{task.message}” to finish first.")
        return task_view(request, task)

    # -- Moodle ---------------------------------------------------------------------

    @app.get("/setup/moodle", response_class=HTMLResponse)
    def moodle(request: Request) -> HTMLResponse:
        saved = service.settings.browser_state_path.is_file()
        return step_page(request, "moodle", session_saved=saved)

    def sign_in(task: Task) -> list[tuple[str, str]]:
        if not service.relogin():
            raise StepFailed(SIGN_IN_FAILED)
        task.message = "Signed in. Reading your courses..."
        return service.detect_courses()

    @app.post("/setup/moodle/signin", response_class=HTMLResponse)
    def moodle_sign_in(request: Request) -> HTMLResponse:
        return start_task(
            request,
            "signin",
            "A browser window is open: sign in to Moodle and approve the MFA prompt.",
            sign_in,
        )

    @app.post("/setup/moodle/check", response_class=HTMLResponse)
    def moodle_check(request: Request) -> HTMLResponse:
        return start_task(
            request, "signin", "Reading your courses...", lambda t: service.detect_courses()
        )

    # -- calendar -------------------------------------------------------------------

    @app.get("/setup/calendar", response_class=HTMLResponse)
    def calendar(request: Request) -> HTMLResponse:
        connected = service.secret_status()["MOODLE_ICS_URL"]
        return step_page(request, "calendar", connected=connected)

    @app.post("/setup/calendar/auto", response_class=HTMLResponse)
    def calendar_auto(request: Request) -> HTMLResponse:
        return start_task(
            request,
            "calendar",
            "Getting your calendar address from Moodle...",
            lambda t: service.connect_calendar(),
        )

    @app.post("/setup/calendar/paste", response_class=HTMLResponse)
    async def calendar_paste(request: Request) -> HTMLResponse:
        url = str((await request.form()).get("ics_url", "")).strip()
        try:
            check_value("MOODLE_ICS_URL", url)
            if "export_execute.php" not in url:
                raise ConfigError("That is not a Moodle calendar export address.")
            service.set_secret("MOODLE_ICS_URL", url)
        except (ConfigError, KeychainError) as exc:
            return notice(request, "error", str(exc))
        return page(request, "setup/_calendar_done.html")

    # -- email ----------------------------------------------------------------------

    @app.get("/setup/email", response_class=HTMLResponse)
    def email(request: Request) -> HTMLResponse:
        s = service.settings
        return step_page(
            request,
            "email",
            gmail_address=s.gmail_address,
            briefing_recipient=s.briefing_recipient,
            password_stored=service.secret_status()["GMAIL_APP_PASSWORD"],
        )

    @app.post("/setup/email", response_class=HTMLResponse)
    async def email_save(request: Request) -> HTMLResponse:
        form = await request.form()
        recipient = str(form.get("briefing_recipient", "")).strip()
        gmail = str(form.get("gmail_address", "")).strip()
        password = str(form.get("gmail_app_password", "")).strip()
        try:
            check_value("BRIEFING_RECIPIENT", recipient)
            if gmail:
                check_value("GMAIL_ADDRESS", gmail)
            service.update_settings(
                {
                    ("email", "briefing_recipient"): recipient,
                    ("email", "gmail_address"): gmail or None,
                }
            )
            if password:
                service.set_secret("GMAIL_APP_PASSWORD", password)
        except (ConfigError, KeychainError) as exc:
            return notice(request, "error", str(exc))
        return notice(request, "ok", "Saved. Send a test email to check it works.")

    @app.post("/setup/email/test", response_class=HTMLResponse)
    def email_test(request: Request) -> HTMLResponse:
        return start_task(
            request, "test_email", "Sending a test email...", lambda t: service.send_test_email()
        )

    # -- schedule -------------------------------------------------------------------

    @app.get("/setup/schedule", response_class=HTMLResponse)
    def schedule(request: Request) -> HTMLResponse:
        return step_page(request, "schedule", **schedule_context())

    def schedule_context(**extra: Any) -> dict[str, Any]:
        s = service.settings
        stored = read_settings_json(service.settings_file)
        values = {f: forms.field_value(s, field_by_name(f)) for f in SCHEDULE_FIELDS}
        if "timezone" not in stored:
            values["timezone"] = service.system_timezone(s.timezone)
        return {
            "fields": [field_by_name(f) for f in SCHEDULE_FIELDS],
            "values": values,
            "errors": {},
            **extra,
        }

    @app.post("/setup/schedule", response_class=HTMLResponse)
    async def schedule_save(request: Request) -> HTMLResponse:
        form = {k: str(v) for k, v in (await request.form()).items() if k in SCHEDULE_FIELDS}
        changes, errors = forms.parse_settings_form(form, service.settings)
        if not errors:
            try:
                if changes:
                    service.update_settings(changes)
            except ConfigError as exc:
                errors["timezone" if "timezone" in str(exc) else "daily_time"] = str(exc)
        if errors:
            context = schedule_context(errors=errors)
            context["values"].update(form)
            return page(request, "setup/_schedule_form.html", **context)
        return go("/setup/extras")

    # -- extras ---------------------------------------------------------------------

    @app.get("/setup/extras", response_class=HTMLResponse)
    def extras(request: Request) -> HTMLResponse:
        choices = setup_choices()
        return step_page(
            request,
            "extras",
            key_stored=service.secret_status()["LLM_API_KEY"],
            want_grades=choices.get("want_grades", False),
            want_senders=choices.get("want_senders", False),
        )

    @app.post("/setup/extras", response_class=HTMLResponse)
    async def extras_save(request: Request) -> HTMLResponse:
        form = await request.form()
        key = str(form.get("llm_api_key", "")).strip()
        try:
            if key:
                service.set_secret("LLM_API_KEY", key)
        except KeychainError as exc:
            return notice(request, "error", str(exc))
        update_settings_json(
            service.settings_file,
            {
                ("setup", "want_grades"): bool(form.get("want_grades")),
                ("setup", "want_senders"): bool(form.get("want_senders")),
            },
        )
        return go("/setup/finish")

    # -- first check ------------------------------------------------------------------

    @app.get("/setup/finish", response_class=HTMLResponse)
    def finish(request: Request) -> HTMLResponse:
        choices = setup_choices()
        return step_page(
            request,
            "finish",
            want_grades=choices.get("want_grades", False),
            want_senders=choices.get("want_senders", False),
            has_llm=bool(service.settings.llm_api_key),
        )

    def first_check(task: Task) -> dict[str, Any]:
        from pingme.intelligence.brief_builder import render_text

        rows = {
            name: {"label": label, "state": "waiting", "detail": ""}
            for name, label in SOURCE_LABELS.items()
        }
        task.steps = list(rows.values())

        def progress(source: str, outcome: Any) -> None:
            row = rows.setdefault(source, {"label": source, "state": "", "detail": ""})
            if outcome is None:
                row["state"] = "running"
            elif outcome.error or outcome.skipped:
                row["state"] = "failed"
                row["detail"] = outcome.error or outcome.skipped
            else:
                row["state"] = "done"
                row["detail"] = f"{outcome.found} items"

        service.ingest(progress=progress)
        task.message = "Building your first daily brief..."
        return {"preview": render_text(service.preview_brief("daily"))}

    @app.post("/setup/finish/run", response_class=HTMLResponse)
    def finish_run(request: Request) -> HTMLResponse:
        return start_task(
            request, "first_check", "Checking Moodle, the calendar and email...", first_check
        )

    @app.post("/setup/complete")
    def complete() -> HTMLResponse:
        service.finish_setup()
        return go("/status")

    # -- grade weights (after the first check) ------------------------------------------

    @app.get("/setup/grades", response_class=HTMLResponse)
    def grades(request: Request) -> HTMLResponse:
        return step_page(
            request,
            "grades",
            courses=service.grade_courses(),
            has_llm=bool(service.settings.llm_api_key),
        )

    @app.post("/setup/grades/find", response_class=HTMLResponse)
    async def grades_find(request: Request) -> HTMLResponse:
        course = str((await request.form()).get("course", ""))

        def work(task: Task) -> dict[str, Any]:
            lookup = service.find_outlines(course)
            service.close_browser()
            lookups[course] = lookup
            return {"course": course, "lookup": lookup}

        return start_task(request, "find", f"Looking for the {course} outline...", work)

    @app.post("/setup/grades/propose", response_class=HTMLResponse)
    async def grades_propose(request: Request) -> HTMLResponse:
        form = await request.form()
        course = str(form.get("course", ""))
        lookup = lookups.get(course)
        try:
            candidate = lookup.candidates[int(str(form.get("candidate", "0")))]
        except (AttributeError, ValueError, IndexError):
            return notice(request, "error", "Choose a file first.")

        def work(task: Task) -> dict[str, Any]:
            try:
                path = service.download_outline(course, candidate)
            finally:
                service.close_browser()
            task.message = f"Reading {path.name} with Claude..."
            proposal = service.propose_grades(course, path)
            proposals[course] = proposal
            return {"course": course, "proposal": proposal}

        return start_task(request, "propose", f"Downloading {candidate.name}...", work)

    @app.post("/setup/grades/confirm", response_class=HTMLResponse)
    async def grades_confirm(request: Request) -> HTMLResponse:
        from pingme.intelligence.grade_weights import GradeImportError

        form = await request.form()
        course = str(form.get("course", ""))
        proposal = proposals.get(course)
        if proposal is None:
            return notice(request, "error", "Read the outline again first.")
        percents: dict[str, float] = {}
        for comp in proposal.proposal.components:
            raw = str(form.get(f"pct::{comp.name}", "")).strip().rstrip("%")
            if raw:
                try:
                    percents[comp.name] = float(raw)
                except ValueError:
                    return notice(request, "error", f"{comp.name}: enter a number.")
        service.edit_grades(proposal, percents)
        try:
            service.confirm_grades(proposal)
        except GradeImportError as exc:
            return page(
                request, "setup/_proposal.html", course=course, proposal=proposal, error=str(exc)
            )
        proposals.pop(course, None)
        return notice(request, "ok", f"Saved the {course} grade weights.")

    # -- professor email (after the first check) -----------------------------------------

    @app.get("/setup/senders", response_class=HTMLResponse)
    def senders(request: Request) -> HTMLResponse:
        return step_page(request, "senders", senders=service.senders(mark_printed=False))

    @app.post("/setup/senders/done", response_class=HTMLResponse)
    def senders_done(request: Request) -> HTMLResponse:
        service.senders(mark_printed=True)
        return notice(request, "ok", "Noted. PingMe will tell you when a new teacher appears.")


def field_by_name(name: str) -> forms.Field:
    return next(f for f in forms.ALL_FIELDS if f.name == name)
