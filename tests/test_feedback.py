from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from pingme import __version__
from pingme.feedback import (
    MAX_RECORDS,
    NEW_ISSUE,
    FeedbackReport,
    recent_problems,
    scrub,
)

DATA = Path(r"C:\Users\student\AppData\Local\PingMe")


@pytest.mark.parametrize(
    "line, expected",
    [
        ("new teacher Jane Smith <jane.smith@upei.ca> found", "new teacher <name> found"),
        (
            "Moodle course MATH 2920 Linear Algebra failed: timeout",
            "Moodle course <course> <name> failed: timeout",
        ),
        (
            "grade extraction attempt 1 for CS-1910 failed: bad json",
            "grade extraction attempt 1 for <course> failed: bad json",
        ),
        (
            "could not reach https://moodle31.upei.ca/calendar/export_execute.php?authtoken=abc",
            "could not reach <link>",
        ),
        ("KeyError: 'Assignment 3: Final report'", "KeyError: '<text>'"),
        (r"saved C:\Users\student\AppData\Local\PingMe\x.zip", r"saved <folder>\x.zip"),
        (r"opened C:\Users\student\Downloads", r"opened C:\Users\<user>\Downloads"),
        ("session abcdefghijklmnopqrstuvwxyz0123 rejected", "session <token> rejected"),
        ("daily brief 12 could not be emailed", "daily brief 12 could not be emailed"),
        (
            "Moodle course Intro; Tutorial Assistants failed: selector 'assign_index.table' "
            "matched nothing on the page",
            "Moodle course <name> failed: selector 'assign_index.table' "
            "matched nothing on the page",
        ),
    ],
)
def test_scrub_removes_personal_data_and_keeps_the_rest(line, expected):
    assert scrub(line, [DATA]) == expected


def test_traceback_frames_keep_only_the_module_path():
    frame = (
        r'  File "C:\Users\student\AppData\Local\Programs\PingMe\_internal\pingme\ingest.py"'
        ", line 179, in run"
    )
    assert scrub(frame) == '  File "pingme/ingest.py", line 179, in run'
    assert scrub(r'  File "C:\Users\student\notes.py", line 3') == '  File "<file>", line 3'


def write_log(path: Path, lines: list[str]) -> Path:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_recent_problems_keeps_warnings_and_errors_with_traceback_tails(tmp_path):
    log = write_log(
        tmp_path / "pingme.log",
        [
            "2026-12-23 16:04:54,568 INFO pingme.ui.launcher: PingMe window server on 127.0.0.1:1",
            "2026-12-23 16:04:56,116 WARNING pingme.ingest: gmail: failed (bad password)",
            "2026-12-23 16:05:00,000 ERROR pingme.ingest: unexpected error ingesting moodle",
            "Traceback (most recent call last):",
            r'  File "C:\Users\student\x\pingme\ingest.py", line 179, in run',
            "ValueError: 'Midterm in MATH 2920'",
            "2026-12-23 16:06:00,000 INFO pingme.service: resumed",
            "an info continuation that must not be kept",
        ],
    )
    problems = recent_problems(log)
    assert problems == [
        "16:04:56 WARNING pingme.ingest: gmail: failed (bad password)",
        "16:05:00 ERROR pingme.ingest: unexpected error ingesting moodle\n"
        "Traceback (most recent call last):\n"
        '  File "pingme/ingest.py", line 179, in run\n'
        "ValueError: '<text>'",
    ]


def test_recent_problems_is_bounded_and_survives_a_missing_log(tmp_path):
    assert recent_problems(None) == [] and recent_problems(tmp_path / "nope.log") == []
    lines = [f"2026-12-23 10:00:{i:02d},000 ERROR pingme.x: problem {i}" for i in range(40)]
    problems = recent_problems(write_log(tmp_path / "pingme.log", lines))
    assert len(problems) == MAX_RECORDS and problems[-1].endswith("problem 39")


def test_issue_url_prefills_the_beta_form():
    url = FeedbackReport("0.1.0", "Windows 11", "10:00:00 ERROR x: y").issue_url()
    parsed = urlparse(url)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == NEW_ISSUE
    query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
    assert query == {
        "template": "beta-feedback.yml",
        "title": "[Beta] ",
        "version": "0.1.0",
        "system": "Windows 11",
        "logs": "10:00:00 ERROR x: y",
    }


def test_the_issue_form_has_the_fields_the_app_fills_in():
    import yaml

    form = Path(__file__).parent.parent / ".github" / "ISSUE_TEMPLATE" / "beta-feedback.yml"
    ids = {item.get("id") for item in yaml.safe_load(form.read_text(encoding="utf-8"))["body"]}
    assert {"version", "system", "logs"} <= ids


def test_report_from_a_service_has_no_personal_data(tmp_path):
    from pingme.config import load_settings
    from pingme.feedback import build_report
    from pingme.service import PingMeService

    data_dir = tmp_path / "PingMe"
    data_dir.mkdir()
    write_log(
        data_dir / "pingme.log",
        [
            f"2026-12-23 10:00:00,000 WARNING pingme.ingest: export saved to {data_dir}\\x.zip "
            "for jane@upei.ca"
        ],
    )

    def load():
        return load_settings(required=(), environ={}, data_dir=data_dir)

    settings = load()
    assert settings.log_file == data_dir / "pingme.log"
    report = build_report(PingMeService(settings, settings_loader=load))
    assert report.version == __version__
    assert "Setup finished: no" in report.system and "Moodle sign-in: never" in report.system
    assert str(data_dir) not in report.log and "jane@upei.ca" not in report.log
    assert "<folder>" in report.log
