"""`python -m pingme` command line."""

from __future__ import annotations

import argparse
import contextlib
import logging
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from pingme.config import (
    AUTO,
    EMAIL_FIELDS,
    SECRET_VARS,
    ConfigError,
    Settings,
    check_value,
    load_settings,
    update_settings_json,
)
from pingme.keychain import KEYCHAIN_VARS, KeychainError, delete_secret, keychain_name, set_secret
from pingme.logging_setup import setup_logging
from pingme.paths import DEV_ENV, SETTINGS_FILE, dev_mode, resolve_data_dir
from pingme.service import PingMeService
from pingme.sources.errors import SourceError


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

    app_cmd = sub.add_parser("app", help="open PingMe in a window, with a tray icon")
    app_cmd.add_argument(
        "--no-window",
        action="store_true",
        help="serve the window's page and print its address instead of opening a window",
    )
    app_cmd.add_argument(
        "--hidden",
        action="store_true",
        help="start in the tray without showing the window (used at login)",
    )

    check = sub.add_parser("selfcheck", help="check that this copy of PingMe can run")
    check.add_argument(
        "--report", type=Path, help="also write the results to this file (the app has no console)"
    )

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
    "app": (),
}


# The CLI's application object is the service; the name is kept for callers and tests.
App = PingMeService


def make_app(args: argparse.Namespace) -> PingMeService:
    required = REQUIRED.get(args.command, SECRET_VARS)
    if args.command == "brief" and getattr(args, "dry_run", False):
        required = ()
    if args.command == "grades" and getattr(args, "action", "") == "show":
        required = ()

    def load(required: tuple[str, ...] = ()) -> Settings:
        return load_settings(
            args.env_file or AUTO, args.config or AUTO, required=required, data_dir=args.data_dir
        )

    settings = load(required)
    setup_logging(
        settings.secret_values(),
        level=logging.DEBUG if args.verbose else logging.INFO,
        log_file=settings.log_file,
    )
    return PingMeService(settings, settings_loader=load)


def cmd_relogin(app: PingMeService, args: argparse.Namespace) -> int:
    output = Path(args.output) if args.output else app.settings.browser_state_path
    print("Opening a browser window. Log in to Moodle and approve the MFA prompt.")
    print("The window closes by itself once your dashboard loads (5 minute limit).")
    if app.relogin(output):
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


def cmd_capture(app: PingMeService, args: argparse.Namespace) -> int:
    from pingme.sources.errors import SessionExpiredError

    print("Reading Moodle with the saved session (this takes a minute or two)...")
    try:
        result, lines, out_dir = app.capture(Path(args.output) if args.output else None)
    except SessionExpiredError:
        print(
            "The Moodle session has expired. Run `python -m pingme relogin` first.", file=sys.stderr
        )
        return 1
    for line in lines:
        print(line)
    print(f"Files are in {out_dir}")
    return 0 if result.records else 1


def cmd_senders(app: PingMeService, args: argparse.Namespace) -> int:
    from pingme.sender_list import format_sender_list

    print(format_sender_list(app.senders()))
    return 0


def cmd_allowlist(app: PingMeService, args: argparse.Namespace) -> int:
    if args.action == "add":
        try:
            pattern = app.allowlist_add(args.pattern, args.label)
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 2
        print(f"Added {pattern}. Run `python -m pingme senders` and update the Outlook rule.")
    elif args.action == "remove":
        if not app.allowlist_remove(args.pattern):
            print(f"{args.pattern} is not in the allowlist.", file=sys.stderr)
            return 1
        print(f"Removed {args.pattern}.")
    else:
        entries = app.allowlist()
        if not entries:
            print("The allowlist is empty.")
        for pattern, label in entries:
            print(f"{pattern}" + (f"  ({label})" if label else ""))
    return 0


def cmd_grades(app: PingMeService, args: argparse.Namespace) -> int:
    if args.action == "show":
        rows = app.grade_weights()
        if not rows:
            print("No grade weights stored. Run `python -m pingme grades import`.")
        for r in rows:
            state = "confirmed" if r["confirmed_at"] else "unconfirmed"
            print(
                f"{r['semester']}  {r['course']}: {r['component']} {r['weight'] * 100:.1f}%"
                f" ({state})"
            )
        return 0
    return run_grade_import(app, args)


def run_grade_import(
    app: PingMeService, args: argparse.Namespace, llm=None, ask=input, say=print
) -> int:
    """The interactive `grades import`: the service's steps, with prompts in between."""
    from pingme.intelligence import grade_weights as gw

    courses = app.grade_courses(args.course)
    if not courses:
        say("No Moodle courses stored yet. Run `python -m pingme ingest --once` first.")
        return 1
    saved = 0
    contacts_saved = 0
    try:
        for course in courses:
            if args.file:
                path = Path(args.file)
            else:
                lookup = app.find_outlines(course)
                if lookup.problem:
                    say(f"{course}: {lookup.problem}")
                    continue
                if lookup.candidates and not lookup.named_like_outline:
                    say(f"{course}: no file is named like an outline.")
                if not lookup.candidates:
                    answer = ask(
                        f"{course}: no files found. Path to the outline file (Enter to skip): "
                    ).strip()
                    if not answer:
                        continue
                    path = Path(answer)
                else:
                    choice = gw.choose_file([c.name for c in lookup.candidates], ask, say)
                    if choice is None:
                        continue
                    path = app.download_outline(course, lookup.candidates[choice])
            say(f"\n{course}: reading {path.name} ...")
            try:
                proposal = app.propose_grades(course, path, llm=llm)
            except gw.GradeImportError as exc:
                say(str(exc))
                continue
            if proposal.proposal.contacts:
                contacts_saved += proposal.contacts_saved
                count = len(proposal.proposal.contacts)
                say(f"{course}: {count} contact(s) read, {proposal.contacts_saved} new or updated.")
                for line in gw.format_contacts(proposal.proposal):
                    say(line)
            if proposal.skip_reason:
                say(f"{course}: {proposal.skip_reason}")
                continue
            if gw.confirm_proposal(proposal.proposal, ask, say):
                app.confirm_grades(proposal)
                saved += 1
                say(f"Saved {course}.")
    finally:
        app.close_browser()
    say(f"\nDone: {saved} course(s) saved.")
    if contacts_saved:
        say(
            f"{contacts_saved} new or changed teacher address(es). Run `python -m pingme senders` "
            "and update your Outlook rule."
        )
    return 0


def cmd_ingest(app: PingMeService, args: argparse.Namespace) -> int:
    result = app.ingest()
    for source_result in result.results:
        print(source_result.describe())
    return 0 if any(r.error is None and not r.skipped for r in result.results) else 1


def cmd_brief(app: PingMeService, args: argparse.Namespace) -> int:
    if args.dry_run:
        from pingme.intelligence.brief_builder import render_text

        print(render_text(app.preview_brief(args.kind)))
        return 0
    _, delivered = app.send_brief(args.kind)
    print("Brief sent." if delivered else "The brief could not be sent; see the log.")
    return 0 if delivered else 1


ALREADY_RUNNING = (
    "PingMe is already running for this data folder (the desktop app or `pingme run`). "
    "Quit it first."
)


def cmd_run(app: PingMeService, args: argparse.Namespace) -> int:
    from pingme.desktop.instance import SingleInstance

    instance = SingleInstance(app.settings.data_dir)
    if not instance.acquire():  # two schedulers would send every brief twice
        print(ALREADY_RUNNING, file=sys.stderr)
        return 1
    try:
        with contextlib.suppress(SystemExit):
            app.run_forever()
    finally:
        instance.release()
    return 0


def cmd_app(app: PingMeService, args: argparse.Namespace) -> int:
    from pingme.desktop.instance import SingleInstance, show_running
    from pingme.ui.launcher import run_app

    instance = SingleInstance(app.settings.data_dir)
    if not instance.acquire():
        if show_running(instance):
            print("PingMe is already running; its window is now showing.")
            return 0
        print(ALREADY_RUNNING, file=sys.stderr)
        return 1
    try:
        return run_app(
            app, open_window=not args.no_window, start_hidden=args.hidden, instance=instance
        )
    finally:
        instance.release()


def cmd_chat(app: PingMeService, args: argparse.Namespace) -> int:
    from pingme.intelligence.chat_agent import chat_loop

    agent = app.new_chat(redact=args.redact)
    if args.redact:
        print("Redacted mode: email bodies are not sent to the model.")
    chat_loop(agent)
    return 0


def cmd_selfcheck(args: argparse.Namespace) -> int:
    from pingme import __version__
    from pingme.selfcheck import run_checks

    results = run_checks()
    lines = [f"PingMe {__version__}", *(r.render() for r in results)]
    print("\n".join(lines))
    if args.report:
        args.report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0 if all(r.ok for r in results) else 1


def maybe_migrate(args: argparse.Namespace) -> None:
    """On the first run outside dev mode, import an old setup from this folder."""
    from pingme.migration import migrate, needs_migration

    if dev_mode() or args.env_file or args.config or getattr(sys, "frozen", False):
        return  # the packaged app has no old setup next to it, wherever it was started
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


def cmd_settings(app: PingMeService, args: argparse.Namespace) -> int:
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
    check_value(name, value)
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


COMMANDS: dict[str, Callable[[PingMeService, argparse.Namespace], int]] = {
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
    "app": cmd_app,
}


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "migrate":
            return cmd_migrate(args)
        if args.command == "selfcheck":
            return cmd_selfcheck(args)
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
