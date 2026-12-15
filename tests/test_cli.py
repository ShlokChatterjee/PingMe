from __future__ import annotations

import pytest

from pingme.cli import build_parser, main


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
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
