from __future__ import annotations

import pytest

from pingme.cli import build_parser, main


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    # The repository layout: ./config.yaml, ./data (see test_user_data.py for the rest).
    monkeypatch.setenv("PINGME_DEV", "1")
    for var in (
        "MOODLE_ICS_URL",
        "GMAIL_ADDRESS",
        "GMAIL_APP_PASSWORD",
        "LLM_API_KEY",
        "BRIEFING_RECIPIENT",
    ):
        monkeypatch.delenv(var, raising=False)
    (tmp_path / "config.yaml").write_text("paths:\n  log_file: ''\n", encoding="utf-8")
    return tmp_path


def test_help_lists_all_subcommands(capsys):
    with pytest.raises(SystemExit):
        build_parser().parse_args(["--help"])
    out = capsys.readouterr().out
    for command in ("run", "ingest", "brief", "relogin", "senders", "allowlist", "grades", "chat"):
        assert command in out


def test_allowlist_round_trip(cli_env, capsys):
    assert main(["allowlist", "add", "coop.upei.ca", "--label", "co-op office"]) == 0
    assert main(["allowlist", "list"]) == 0
    assert "coop.upei.ca  (co-op office)" in capsys.readouterr().out
    assert main(["allowlist", "remove", "coop.upei.ca"]) == 0
    assert main(["allowlist", "add", "bad value"]) == 2


def test_senders_on_empty_database(cli_env, capsys):
    assert main(["senders"]) == 0
    assert "no senders yet" in capsys.readouterr().out


def test_missing_secret_reports_variable(cli_env, capsys):
    assert main(["chat"]) == 2
    assert "LLM_API_KEY" in capsys.readouterr().err


def test_grade_import_with_file(cli_env, capsys, clock):
    import argparse

    from pingme.cli import App, run_grade_import
    from pingme.clock import iso
    from pingme.config import Settings
    from pingme.intelligence.ranking import confirmed_weights
    from pingme.storage.database import Database
    from tests.fakes import FakeLLM

    db = Database(cli_env / "t.db")
    db.initialise()
    now = iso(clock.now())
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO scraped_items (id, source, item_type, item_id, title, course, "
            "first_seen_at, last_seen_at) VALUES (1, 'moodle', 'assignment', 'assign:1', 'A1', "
            "'CS 2910', ?, ?)",
            (now, now),
        )
    outline = cli_env / "outline.txt"
    outline.write_text("Assignments (1) 40%, Final 60%", encoding="utf-8")
    llm = FakeLLM(
        [
            {
                "components": [
                    {"name": "Assignments", "weight_percent": 40, "type": "assignment", "count": 1},
                    {"name": "Final", "weight_percent": 60, "type": "exam", "count": 0},
                ],
                "mapping": [{"assignment_id": 1, "component": "Assignments"}],
            }
        ]
    )
    app = App(settings=Settings(), db=db, clock=clock)
    args = argparse.Namespace(course=None, file=str(outline))
    out = []
    assert run_grade_import(app, args, llm, ask=lambda q: "c", say=out.append) == 0
    assert confirmed_weights(db) == {1: 0.4}
    assert any("Saved CS 2910" in line for line in out)


def test_brief_dry_run_prints_without_delivering(cli_env, capsys):
    from pingme.storage.database import Database

    assert main(["brief", "daily", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "PingMe Daily brief" in out
    assert "Nothing is due today or tomorrow." in out
    db = Database(cli_env / "data" / "pingme.db")
    with db.connect() as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM briefings WHERE delivered_at IS NOT NULL"
            ).fetchone()[0]
            == 0
        )


def test_ingest_requires_feed_and_gmail_settings(cli_env, capsys):
    assert main(["ingest", "--once"]) == 2
    err = capsys.readouterr().err
    assert "MOODLE_ICS_URL" in err and "GMAIL_APP_PASSWORD" in err


def test_capture_without_session_says_to_relogin(cli_env, capsys):
    assert main(["capture"]) == 1
    assert "relogin" in capsys.readouterr().err


def test_grade_import_saves_contacts_for_course_without_assignments(cli_env, clock):
    import argparse

    from pingme.cli import App, run_grade_import
    from pingme.clock import iso
    from pingme.config import Settings
    from pingme.sender_list import build_sender_list
    from pingme.storage.database import Database
    from tests.fakes import FakeLLM

    db = Database(cli_env / "t.db")
    db.initialise()
    now = iso(clock.now())
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO scraped_items (source, item_type, item_id, title, course, metadata, "
            "first_seen_at, last_seen_at) VALUES ('moodle', 'announcement', 'discussion:1', "
            "'Welcome', 'MATH 2910', '{\"course_id\": 202}', ?, ?)",
            (now, now),
        )
    outline = cli_env / "outline.txt"
    outline.write_text(
        "Instructor: Grace Hopper, ghopper@upei.ca. Tests 40%, Final 60%.", encoding="utf-8"
    )
    llm = FakeLLM(
        [
            {
                "components": [
                    {"name": "Tests", "weight_percent": 40, "type": "exam", "count": 2},
                    {"name": "Final", "weight_percent": 60, "type": "exam", "count": 0},
                ],
                "mapping": [],
                "contacts": [
                    {"name": "Grace Hopper", "email": "ghopper@upei.ca", "role": "instructor"}
                ],
            }
        ]
    )
    app = App(settings=Settings(), db=db, clock=clock)
    out = []
    args = argparse.Namespace(course="MATH 2910", file=str(outline))
    assert run_grade_import(app, args, llm, ask=lambda q: "c", say=out.append) == 0
    assert build_sender_list(db).addresses == ["ghopper@upei.ca"]
    assert any("no Moodle assignments to weight" in line for line in out)
    assert any("pingme senders" in line for line in out)


def test_only_one_pingme_runs_per_data_folder(cli_env, monkeypatch, capsys, tmp_path):
    from pingme.desktop import instance as inst

    monkeypatch.setattr(inst.tempfile, "gettempdir", lambda: str(tmp_path / "locks"))
    for var, value in (
        ("MOODLE_ICS_URL", "https://moodle.example.edu/calendar/export_execute.php?a=1"),
        ("GMAIL_ADDRESS", "bot@gmail.com"),
        ("GMAIL_APP_PASSWORD", "abcd efgh ijkl mnop"),
        ("BRIEFING_RECIPIENT", "me@example.com"),
    ):
        monkeypatch.setenv(var, value)
    holder = inst.SingleInstance(cli_env / "data")
    assert holder.acquire()
    try:
        assert main(["run"]) == 1
        assert "already running" in capsys.readouterr().err
        # A second `app` asks the first to show its window; nobody answers here.
        assert main(["app", "--no-window"]) == 1
        assert "already running" in capsys.readouterr().err

        monkeypatch.setattr(inst, "show_running", lambda instance, post=None: True)
        assert main(["app"]) == 0
        assert "its window is now showing" in capsys.readouterr().out
    finally:
        holder.release()


def test_app_command_has_hidden_start():
    args = build_parser().parse_args(["app", "--hidden"])
    assert args.hidden and not args.no_window
