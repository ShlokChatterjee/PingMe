"""`python -m pingme` command line."""

from __future__ import annotations

import argparse
import contextlib
import logging
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from pingme.clock import Clock, SystemClock
from pingme.config import (
    AUTO,
    EMAIL_FIELDS,
    SECRET_VARS,
    ConfigError,
    Settings,
    load_settings,
    update_settings_json,
)
from pingme.keychain import KEYCHAIN_VARS, KeychainError, delete_secret, keychain_name, set_secret
from pingme.logging_setup import setup_logging
from pingme.paths import DEV_ENV, SETTINGS_FILE, dev_mode, resolve_data_dir
from pingme.sources.errors import SourceError
from pingme.storage.database import Database


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pingme",
        description="PingMe: Moodle and course-email briefs for one UPEI student.",
    )
    parser.add_argument(
        "--data-dir",
        help="folder for PingMe's database, session, and settings "
        f"(default: your user data folder, or ./data with {DEV_ENV}=1)",
    )
    parser.add_argument(
        "--env-file", help=f"also read secrets from this .env (default with {DEV_ENV}=1: .env)"
    )
    parser.add_argument(
        "--config",
        help=f"also read settings from this config.yaml (default with {DEV_ENV}=1: config.yaml)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)

    sub.add_parser("run", help="start the scheduler (ingestion every few hours, briefs)")

    ingest = sub.add_parser("ingest", help="run ingestion")
    ingest.add_argument("--once", action="store_true", help="run one cycle and exit")

    brief = sub.add_parser("brief", help="build and send a brief now")
    brief.add_argument("kind", choices=["daily", "weekly"])
    brief.add_argument("--dry-run", action="store_true", help="print it instead of sending")

    relogin = sub.add_parser("relogin", help="open a visible browser to log in to Moodle")
    relogin.add_argument("--output", help="where to save the session file")

    cap = sub.add_parser("capture", help="save scrubbed Moodle pages for parser fixtures")
    cap.add_argument(
        "--output", help="folder to write to (default: captures/<time> in the data folder)"
    )

    sub.add_parser("senders", help="print the sender list for the Outlook redirect rule")

    allow = sub.add_parser("allowlist", help="manage extra relevant senders")
    allow_sub = allow.add_subparsers(dest="action", metavar="ACTION", required=True)
    add = allow_sub.add_parser("add", help="add an address or domain")
    add.add_argument("pattern", help="an address (prof@upei.ca) or a domain (upei.ca)")
    add.add_argument("--label", help="label shown in briefs, e.g. 'co-op office'")
    remove = allow_sub.add_parser("remove", help="remove an entry")
    remove.add_argument("pattern")
    allow_sub.add_parser("list", help="list entries")

    grades = sub.add_parser("grades", help="grade weights from course outlines")
    grades_sub = grades.add_subparsers(dest="action", metavar="ACTION", required=True)
    gimport = grades_sub.add_parser("import", help="extract and confirm grade weights")
    gimport.add_argument("--course", help="only this course")
    gimport.add_argument("--file", help="use this outline file instead of fetching")
    grades_sub.add_parser("show", help="show stored grade weights")

    chat = sub.add_parser("chat", help="ask questions about your courses")
    chat.add_argument("--redact", action="store_true", help="hide email bodies from the model")

    mig = sub.add_parser("migrate", help="import .env, config.yaml, and data/ from a folder")
    mig.add_argument(
        "--from", dest="source", help="folder holding the old setup (default: this folder)"
    )

    sett = sub.add_parser("settings", help="show or change secrets and email addresses")
    sett_sub = sett.add_subparsers(dest="action", metavar="ACTION", required=True)
    sett_sub.add_parser("show", help="show where PingMe keeps its data and what is set")
    sset = sett_sub.add_parser("set", help="store a value (secrets go to the OS keychain)")
    sset.add_argument("name", choices=SECRET_VARS)
    sunset = sett_sub.add_parser("unset", help="remove a stored value")
    sunset.add_argument("name", choices=SECRET_VARS)
    return parser


# Secrets each command needs; anything else is optional for that command.
REQUIRED: dict[str, tuple[str, ...]] = {
    "run": ("MOODLE_ICS_URL", "GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "BRIEFING_RECIPIENT"),
    "ingest": ("MOODLE_ICS_URL", "GMAIL_ADDRESS", "GMAIL_APP_PASSWORD"),
    # Briefs build without the Claude key (KTD-6); the summary then reads unavailable.
    "brief": ("GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "BRIEFING_RECIPIENT"),
    "relogin": (),
    "capture": (),
    "senders": (),
    "allowlist": (),
    "grades": ("LLM_API_KEY",),
    "chat": ("LLM_API_KEY",),
    "settings": (),
}


@dataclass
class App:
    settings: Settings
    db: Database
    clock: Clock


def make_app(args: argparse.Namespace) -> App:
    required = REQUIRED.get(args.command, SECRET_VARS)
    if args.command == "brief" and getattr(args, "dry_run", False):
        required = ()
    if args.command == "grades" and getattr(args, "action", "") == "show":
        required = ()
    settings = load_settings(
        args.env_file or AUTO, args.config or AUTO, required=required, data_dir=args.data_dir
    )
    setup_logging(
        settings.secret_values(),
        level=logging.DEBUG if args.verbose else logging.INFO,
        log_file=settings.log_file,
    )
    db = Database(settings.db_path)
    db.initialise()
    return App(settings=settings, db=db, clock=SystemClock())


def cmd_relogin(app: App, args: argparse.Namespace) -> int:
    from pingme.sources.browser import interactive_login
    from pingme.sources.session import MoodleSessionManager

    output = Path(args.output) if args.output else app.settings.browser_state_path
    print("Opening a browser window. Log in to Moodle and approve the MFA prompt.")
    print("The window closes by itself once your dashboard loads (5 minute limit).")
    manager = MoodleSessionManager(app.db, app.clock)
    ok = manager.relogin(
        lambda: interactive_login(
            app.settings.moodle_base_url, output, browser_preference=app.settings.browser
        )
    )
    if ok:
        print(f"Saved the Moodle session to {output}.")
        if args.output:
            print("Copy it to the PingMe host's browser_state path (see README).")
        return 0
    print(
        "No logged-in Moodle page was seen (5 minute limit, or the window was closed).\n"
        f"PingMe expects Moodle at {app.settings.moodle_base_url}. If you logged in at a "
        "different address (see the last pages above), set moodle.base_url in config.yaml.",
        file=sys.stderr,
    )
    return 1


def cmd_capture(app: App, args: argparse.Namespace) -> int:
    from pingme.sources.browser import MoodleBrowser
    from pingme.sources.capture import capture, write_capture
    from pingme.sources.errors import SessionExpiredError
    from pingme.sources.moodle_parser import PlaywrightMoodlePage

    now = app.clock.now()
    stamp = now.astimezone().strftime("%Y%m%d-%H%M%S")
    out_dir = Path(args.output) if args.output else app.settings.data_dir / "captures" / stamp
    print("Reading Moodle with the saved session (this takes a minute or two)...")
    try:
        with MoodleBrowser(
            app.settings.moodle_base_url,
            app.settings.browser_state_path,
            browser=app.settings.browser,
        ) as b:
            result = capture(PlaywrightMoodlePage(b), now, app.settings.timezone)
    except SessionExpiredError:
        print(
            "The Moodle session has expired. Run `python -m pingme relogin` first.", file=sys.stderr
        )
        return 1
    for line in write_capture(result, out_dir):
        print(line)
    print(f"Files are in {out_dir}")
    return 0 if result.records else 1


def cmd_senders(app: App, args: argparse.Namespace) -> int:
    from pingme.sender_list import build_sender_list, format_sender_list, mark_printed

    senders = build_sender_list(app.db)
    print(format_sender_list(senders))
    if senders.addresses:
        mark_printed(app.db)
    return 0


def cmd_allowlist(app: App, args: argparse.Namespace) -> int:
    from pingme.sender_list import allowlist_add, allowlist_entries, allowlist_remove

    if args.action == "add":
        try:
            pattern = allowlist_add(app.db, args.pattern, args.label)
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 2
        print(f"Added {pattern}. Run `python -m pingme senders` and update the Outlook rule.")
    elif args.action == "remove":
        if not allowlist_remove(app.db, args.pattern):
            print(f"{args.pattern} is not in the allowlist.", file=sys.stderr)
            return 1
        print(f"Removed {args.pattern}.")
    else:
        entries = allowlist_entries(app.db)
        if not entries:
            print("The allowlist is empty.")
        for pattern, label in entries:
            print(f"{pattern}" + (f"  ({label})" if label else ""))
    return 0


def make_llm(app: App):
    from pingme.intelligence.llm import AnthropicLLM

    return AnthropicLLM(app.settings.llm_api_key, timeout=app.settings.llm_timeout_seconds)


def cmd_grades(app: App, args: argparse.Namespace) -> int:
    from pingme.intelligence import grade_weights as gw

    if args.action == "show":
        rows = gw.stored_weights(app.db)
        if not rows:
            print("No grade weights stored. Run `python -m pingme grades import`.")
        for r in rows:
            state = "confirmed" if r["confirmed_at"] else "unconfirmed"
            print(
                f"{r['semester']}  {r['course']}: {r['component']} {r['weight'] * 100:.1f}%"
                f" ({state})"
            )
        return 0
    return run_grade_import(app, args, make_llm(app))


def run_grade_import(app: App, args: argparse.Namespace, llm, ask=input, say=print) -> int:
    from pingme.intelligence import grade_weights as gw
    from pingme.sender_list import store_outline_contacts
    from pingme.sources import outline_fetcher as of

    moodle_items = app.db.items(source="moodle")
    assignments = [i for i in moodle_items if i.item_type == "assignment"]
    # Every course with Moodle data: outlines also give teacher emails, which
    # matter even for courses with no Moodle assignments to weight.
    courses = sorted({i.course for i in moodle_items if i.course})
    if args.course:
        courses = [c for c in courses if c.lower() == args.course.lower()] or [args.course]
    if not courses:
        say("No Moodle courses stored yet. Run `python -m pingme ingest --once` first.")
        return 1
    semester = gw.current_semester(app.clock.now(), app.settings.timezone)
    browser = None
    saved = 0
    contacts_saved = 0
    try:
        for course in courses:
            course_items = [a for a in assignments if a.course == course]
            if args.file:
                path = Path(args.file)
            else:
                course_id = next(
                    (
                        i.metadata.get("course_id")
                        for i in moodle_items
                        if i.course == course and i.metadata.get("course_id")
                    ),
                    None,
                )
                if course_id is None:
                    say(f"{course}: course id unknown; rerun ingestion or use --file.")
                    continue
                if browser is None:
                    from pingme.sources.browser import MoodleBrowser

                    browser = MoodleBrowser(
                        app.settings.moodle_base_url,
                        app.settings.browser_state_path,
                        browser=app.settings.browser,
                    ).__enter__()
                browser.goto(f"{app.settings.moodle_base_url}/course/view.php?id={course_id}")
                page_html = browser.page.content()
                candidates = of.find_outline_candidates(page_html, app.settings.moodle_base_url)
                if not candidates:
                    files = of.course_files(page_html, app.settings.moodle_base_url)
                    if files:
                        say(f"{course}: no file is named like an outline.")
                        candidates = files
                if not candidates:
                    answer = ask(
                        f"{course}: no files found. Path to the outline file (Enter to skip): "
                    ).strip()
                    if not answer:
                        continue
                    path = Path(answer)
                else:
                    choice = gw.choose_file([c.name for c in candidates], ask, say)
                    if choice is None:
                        continue
                    path = of.download_outline(
                        browser,
                        candidates[choice],
                        app.settings.outlines_dir / of.safe_filename(course),
                    )
            say(f"\n{course}: reading {path.name} ...")
            text = of.extract_text(path)
            try:
                proposal = gw.propose_weights(
                    llm, app.settings.grade_model, course, text, course_items
                )
            except gw.GradeImportError as exc:
                say(str(exc))
                continue
            if proposal.contacts:
                new = store_outline_contacts(app.db, course, proposal.contacts, app.clock)
                contacts_saved += len(new)
                count = len(proposal.contacts)
                say(f"{course}: {count} contact(s) read, {len(new)} new or updated.")
                for line in gw.format_contacts(proposal):
                    say(line)
            if not proposal.components:
                say(f"{course}: no grade breakdown in this file; weights skipped.")
                continue
            if not course_items:
                say(f"{course}: no Moodle assignments to weight; breakdown not saved.")
                continue
            if gw.confirm_proposal(proposal, ask, say):
                gw.save_weights(app.db, proposal, semester, app.clock)
                saved += 1
                say(f"Saved {course}.")
    finally:
        if browser is not None:
            browser.close()
    say(f"\nDone: {saved} course(s) saved.")
    if contacts_saved:
        say(
            f"{contacts_saved} new or changed teacher address(es). Run `python -m pingme senders` "
            "and update your Outlook rule."
        )
    return 0


def make_sender(app: App):
    from pingme.delivery.email_sender import EmailSender

    return EmailSender(app.settings)


def make_ingestor(app: App, notify: bool = True):
    from pingme.ingest import EmailNotifier, Ingestor

    notifier = EmailNotifier(make_sender(app), app.settings) if notify else None
    return Ingestor(app.db, app.settings, app.clock, notifier=notifier)


def optional_llm(app: App):
    return make_llm(app) if app.settings.llm_api_key else None


def cmd_ingest(app: App, args: argparse.Namespace) -> int:
    notify = bool(app.settings.briefing_recipient)
    result = make_ingestor(app, notify=notify).run()
    for source_result in result.results:
        print(source_result.describe())
    return 0 if any(r.error is None and not r.skipped for r in result.results) else 1


def cmd_brief(app: App, args: argparse.Namespace) -> int:
    if args.dry_run:
        from pingme.intelligence.brief_builder import build_brief, render_text

        brief = build_brief(app.db, app.settings, app.clock, args.kind, optional_llm(app))
        print(render_text(brief))
        return 0
    from pingme.scheduler.jobs import run_brief_job

    ingestor = make_ingestor(app)
    _, delivered = run_brief_job(
        args.kind,
        app.db,
        app.settings,
        app.clock,
        lambda deadline: ingestor.run(deadline),
        optional_llm(app),
        make_sender(app),
    )
    print("Brief sent." if delivered else "The brief could not be sent; see the log.")
    return 0 if delivered else 1


def cmd_run(app: App, args: argparse.Namespace) -> int:
    from pingme.scheduler.jobs import configure_scheduler, make_blocking_scheduler, run_brief_job

    ingestor = make_ingestor(app)
    llm = optional_llm(app)
    sender = make_sender(app)

    def ingest_job() -> None:
        ingestor.run()

    def brief_job(kind: str) -> None:
        run_brief_job(kind, app.db, app.settings, app.clock, lambda d: ingestor.run(d), llm, sender)

    scheduler = configure_scheduler(
        make_blocking_scheduler(app.settings), app.settings, ingest_job, brief_job
    )
    logging.getLogger("pingme").info(
        "PingMe running: ingestion every %s h, daily brief %s, weekly brief %s %s (%s)",
        app.settings.ingest_interval_hours,
        app.settings.daily_time,
        app.settings.weekly_day,
        app.settings.weekly_time,
        app.settings.timezone,
    )
    with contextlib.suppress(KeyboardInterrupt, SystemExit):
        scheduler.start()
    return 0


def cmd_chat(app: App, args: argparse.Namespace) -> int:
    from pingme.intelligence.chat_agent import ChatAgent, chat_loop

    agent = ChatAgent(app.db, app.settings, app.clock, make_llm(app), redact=args.redact)
    if args.redact:
        print("Redacted mode: email bodies are not sent to the model.")
    chat_loop(agent)
    return 0


def maybe_migrate(args: argparse.Namespace) -> None:
    """On the first run outside dev mode, import an old setup from this folder."""
    from pingme.migration import migrate, needs_migration

    if dev_mode() or args.env_file or args.config:
        return
    data_dir = resolve_data_dir(args.data_dir)
    if needs_migration(data_dir, Path.cwd()):
        print(migrate(data_dir, Path.cwd()).render(), file=sys.stderr)
        print(file=sys.stderr)


def cmd_migrate(args: argparse.Namespace) -> int:
    from pingme.migration import legacy_files, migrate

    source = Path(args.source) if args.source else Path.cwd()
    if dev_mode() and not args.data_dir:
        raise ConfigError(
            f"{DEV_ENV}=1 keeps PingMe's data in ./data, so there is nowhere to move it. "
            f"Unset {DEV_ENV} or pass --data-dir."
        )
    if not legacy_files(source):
        print(f"No .env, config.yaml, or data/ found in {source.resolve()}.")
        return 1
    print(migrate(resolve_data_dir(args.data_dir), source).render())
    return 0


def _settings_file(args: argparse.Namespace) -> Path:
    return resolve_data_dir(args.data_dir) / SETTINGS_FILE


def cmd_settings(app: App, args: argparse.Namespace) -> int:
    settings = app.settings
    if args.action == "show":
        print(f"Data folder:  {settings.data_dir.resolve()}")
        print(f"Settings:     {(settings.data_dir / SETTINGS_FILE).resolve()}")
        print(f"Keychain:     {keychain_name()}")
        if dev_mode():
            print(f"Dev mode:     {DEV_ENV}=1 (.env and config.yaml are read too)")
        for name in SECRET_VARS:
            value = getattr(settings, name.lower())
            if name in KEYCHAIN_VARS:
                shown = "stored" if value else "not set"
            else:
                shown = value or "not set"
            print(f"  {name:<20} {shown}")
        return 0

    name = args.name
    if args.action == "unset":
        if name in KEYCHAIN_VARS:
            removed = delete_secret(name)
        else:
            update_settings_json(_settings_file(args), {_email_key(name): None})
            removed = True
        print(f"Removed {name}." if removed else f"{name} was not stored.")
        return 0

    value = _prompt(name)
    if not value:
        print("Nothing entered; unchanged.")
        return 1
    _check_value(name, value)
    if name in KEYCHAIN_VARS:
        set_secret(name, value)
        print(f"Saved {name} in {keychain_name()}.")
    else:
        update_settings_json(_settings_file(args), {_email_key(name): value})
        print(f"Saved {name} in {SETTINGS_FILE}.")
    return 0


def _email_key(name: str) -> tuple[str, ...]:
    return next(keys for keys, var in EMAIL_FIELDS.items() if var == name)


def _prompt(name: str) -> str:
    if name in KEYCHAIN_VARS:
        import getpass

        return getpass.getpass(f"{name} (input hidden): ").strip()
    return input(f"{name}: ").strip()


def _check_value(name: str, value: str) -> None:
    if name in {"GMAIL_ADDRESS", "BRIEFING_RECIPIENT"} and "@" not in value:
        raise ConfigError(f"{name} must be an email address")
    if name == "MOODLE_ICS_URL" and not value.startswith("https://"):
        raise ConfigError("MOODLE_ICS_URL must start with https://")


COMMANDS: dict[str, Callable[[App, argparse.Namespace], int]] = {
    "relogin": cmd_relogin,
    "capture": cmd_capture,
    "senders": cmd_senders,
    "allowlist": cmd_allowlist,
    "grades": cmd_grades,
    "run": cmd_run,
    "ingest": cmd_ingest,
    "brief": cmd_brief,
    "chat": cmd_chat,
    "settings": cmd_settings,
}


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "migrate":
            return cmd_migrate(args)
        maybe_migrate(args)
        app = make_app(args)
        return COMMANDS[args.command](app, args)
    except (ConfigError, KeychainError) as exc:
        print(f"Configuration problem: {exc}", file=sys.stderr)
        return 2
    except SourceError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
