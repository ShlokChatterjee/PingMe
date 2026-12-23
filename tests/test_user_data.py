"""Per-user data folder, keychain secrets, settings.json, and the one-time migration."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from pingme.cli import main
from pingme.config import ConfigError, load_settings, update_settings_json
from pingme.keychain import SERVICE
from pingme.migration import migrate, needs_migration
from pingme.paths import resolve_data_dir

ICS = "https://m.example/export?authtoken=tok-SECRET"
APP_PASSWORD = "abcd efgh ijkl mnop"
API_KEY = "sk-ant-secret-key"

ENV_TEXT = (
    f"MOODLE_ICS_URL={ICS}\n"
    "GMAIL_ADDRESS=bot@gmail.com\n"
    f"GMAIL_APP_PASSWORD={APP_PASSWORD}\n"
    f"LLM_API_KEY={API_KEY}\n"
    "BRIEFING_RECIPIENT=me@example.com\n"
)
SECRET_VALUES = (ICS, APP_PASSWORD, API_KEY)


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Path:
    """A working folder with an old-style setup: .env, config.yaml, and data/."""
    folder = tmp_path / "repo"
    (folder / "data" / "browser_state").mkdir(parents=True)
    (folder / ".env").write_text(ENV_TEXT, encoding="utf-8")
    (folder / "config.yaml").write_text(
        "briefs:\n  daily_time: '06:30'\n"
        "ingestion:\n  interval_hours: 2\n"
        "paths:\n  log_file: ''\n"
        "colour: blue\n",
        encoding="utf-8",
    )
    with sqlite3.connect(folder / "data" / "pingme.db") as conn:
        conn.execute("CREATE TABLE marker (x)")
    conn.close()
    (folder / "data" / "browser_state" / "moodle.json").write_text("{}", encoding="utf-8")
    monkeypatch.chdir(folder)
    for var in ("MOODLE_ICS_URL", "GMAIL_ADDRESS", "GMAIL_APP_PASSWORD", "LLM_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("BRIEFING_RECIPIENT", raising=False)
    return folder


# --- where data lives -------------------------------------------------------------


def test_data_dir_override_then_dev_then_user_folder(isolated_user_data, tmp_path):
    assert resolve_data_dir(tmp_path / "x", {"PINGME_DEV": "1"}) == tmp_path / "x"
    assert resolve_data_dir(None, {"PINGME_DEV": "1"}) == Path("data")
    assert resolve_data_dir(None, {}) == isolated_user_data
    assert resolve_data_dir(None, {"PINGME_DEV": "0"}) == isolated_user_data


def test_paths_default_to_user_folder_and_repo_files_are_ignored(repo, isolated_user_data):
    settings = load_settings(required=(), environ={})
    assert settings.data_dir == isolated_user_data
    assert settings.db_path == isolated_user_data / "pingme.db"
    assert settings.browser_state_path == isolated_user_data / "browser_state" / "moodle.json"
    assert settings.outlines_dir == isolated_user_data / "outlines"
    assert settings.log_file == isolated_user_data / "pingme.log"
    # Outside dev mode the repository's .env and config.yaml are not read.
    assert settings.gmail_app_password == ""
    assert settings.daily_time == "07:00"


def test_dev_mode_keeps_repo_layout(repo):
    settings = load_settings(required=(), environ={"PINGME_DEV": "1"})
    assert settings.db_path == Path("data") / "pingme.db"
    assert settings.gmail_app_password == APP_PASSWORD
    assert settings.daily_time == "06:30"
    assert settings.log_file is None  # from config.yaml


def test_data_dir_argument_moves_every_path(tmp_path):
    settings = load_settings(required=(), environ={}, data_dir=tmp_path / "elsewhere")
    assert settings.db_path == tmp_path / "elsewhere" / "pingme.db"
    assert settings.browser_state_path.parent.parent == tmp_path / "elsewhere"


def test_explicit_env_file_is_read_outside_dev_mode(repo):
    settings = load_settings(env_file=repo / ".env", required=(), environ={})
    assert settings.llm_api_key == API_KEY


# --- keychain and settings.json --------------------------------------------------------


def test_secrets_from_keychain_and_addresses_from_settings_json(isolated_user_data, fake_keyring):
    fake_keyring.set_password(SERVICE, "GMAIL_APP_PASSWORD", APP_PASSWORD)
    fake_keyring.set_password(SERVICE, "LLM_API_KEY", API_KEY)
    fake_keyring.set_password(SERVICE, "MOODLE_ICS_URL", ICS)
    update_settings_json(
        isolated_user_data / "settings.json",
        {
            ("email", "gmail_address"): "bot@gmail.com",
            ("email", "briefing_recipient"): "me@example.com",
        },
    )
    settings = load_settings(environ={})
    assert settings.gmail_app_password == APP_PASSWORD
    assert settings.llm_api_key == API_KEY
    assert settings.moodle_ics_url == ICS
    assert settings.gmail_address == "bot@gmail.com"
    assert settings.briefing_recipient == "me@example.com"


def test_environment_overrides_keychain(fake_keyring):
    fake_keyring.set_password(SERVICE, "LLM_API_KEY", API_KEY)
    settings = load_settings(required=(), environ={"LLM_API_KEY": "from-env"})
    assert settings.llm_api_key == "from-env"


def test_settings_json_values_and_relative_paths(isolated_user_data, repo):
    (isolated_user_data).mkdir(parents=True)
    (isolated_user_data / "settings.json").write_text(
        json.dumps(
            {
                "version": 1,
                "briefs": {"weekly_day": "sat", "daily_time": "08:15"},
                "paths": {"outlines": "my-outlines"},
            }
        ),
        encoding="utf-8",
    )
    settings = load_settings(required=(), environ={})
    assert settings.weekly_day == "sat"
    assert settings.outlines_dir == isolated_user_data / "my-outlines"
    # An explicit config.yaml still wins over settings.json.
    settings = load_settings(config_file=repo / "config.yaml", required=(), environ={})
    assert settings.daily_time == "06:30"
    assert settings.weekly_day == "sat"


def test_invalid_settings_json_names_the_file(isolated_user_data):
    isolated_user_data.mkdir(parents=True)
    (isolated_user_data / "settings.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError, match="settings.json"):
        load_settings(required=(), environ={})
    (isolated_user_data / "settings.json").write_text('{"briefs": {"weekly_day": "x"}}')
    with pytest.raises(ConfigError, match="weekly_day"):
        load_settings(required=(), environ={})


def test_missing_secret_points_at_settings_command_and_hides_values(fake_keyring):
    fake_keyring.set_password(SERVICE, "LLM_API_KEY", API_KEY)
    with pytest.raises(ConfigError) as err:
        load_settings(required=("LLM_API_KEY", "GMAIL_APP_PASSWORD"), environ={})
    message = str(err.value)
    assert "GMAIL_APP_PASSWORD" in message
    assert "LLM_API_KEY" not in message
    assert "pingme settings set" in message
    assert API_KEY not in message


def test_locked_keychain_reads_as_missing(fake_keyring, caplog):
    fake_keyring.store[(SERVICE, "LLM_API_KEY")] = API_KEY
    fake_keyring.locked = True
    with pytest.raises(ConfigError, match="LLM_API_KEY"):
        load_settings(required=("LLM_API_KEY",), environ={})
    assert API_KEY not in caplog.text


# --- migration ----------------------------------------------------------------------


def test_migration_imports_everything_and_reports_names_only(
    repo, isolated_user_data, fake_keyring
):
    assert needs_migration(isolated_user_data, repo)
    report = migrate(isolated_user_data, repo)

    assert fake_keyring.store == {
        (SERVICE, "MOODLE_ICS_URL"): ICS,
        (SERVICE, "GMAIL_APP_PASSWORD"): APP_PASSWORD,
        (SERVICE, "LLM_API_KEY"): API_KEY,
    }
    stored = json.loads((isolated_user_data / "settings.json").read_text(encoding="utf-8"))
    assert stored["version"] == 1
    assert stored["email"] == {
        "gmail_address": "bot@gmail.com",
        "briefing_recipient": "me@example.com",
    }
    assert stored["briefs"] == {"daily_time": "06:30"}
    assert stored["ingestion"] == {"interval_hours": 2}
    assert "paths" not in stored
    assert stored["migration"]["source"] == str(repo.resolve())
    assert (isolated_user_data / "pingme.db").read_bytes() == (
        repo / "data" / "pingme.db"
    ).read_bytes()
    assert (isolated_user_data / "browser_state" / "moodle.json").is_file()

    text = report.render()
    for value in (*SECRET_VALUES, "bot@gmail.com"):
        assert value not in text
        assert value not in json.dumps(stored["migration"])
    for name in ("GMAIL_APP_PASSWORD", "LLM_API_KEY", "MOODLE_ICS_URL", "briefs.daily_time"):
        assert name in text
    assert "config.yaml paths.log_file" in text
    assert "colour (unknown setting)" in text
    assert "delete .env, config.yaml, data/" in text
    assert "PINGME_DEV=1" in text
    # The originals stay until the student deletes them.
    assert (repo / ".env").is_file() and (repo / "data" / "pingme.db").is_file()

    # One-time: settings.json now marks the folder as set up.
    assert not needs_migration(isolated_user_data, repo)
    settings = load_settings(environ={})
    assert settings.llm_api_key == API_KEY
    assert settings.daily_time == "06:30"
    assert settings.ingest_interval_hours == 2


def test_migration_keeps_files_already_in_the_new_folder(repo, isolated_user_data):
    isolated_user_data.mkdir(parents=True)
    (isolated_user_data / "pingme.db").write_bytes(b"newer")
    report = migrate(isolated_user_data, repo)
    assert (isolated_user_data / "pingme.db").read_bytes() == b"newer"
    assert report.skipped_files == ["pingme.db"]
    assert "browser_state/moodle.json" in report.files


def test_locked_keychain_aborts_migration_without_changes(repo, isolated_user_data, fake_keyring):
    fake_keyring.locked = True
    with pytest.raises(ConfigError) as err:
        migrate(isolated_user_data, repo)
    for value in SECRET_VALUES:
        assert value not in str(err.value)
    assert "PINGME_DEV=1" in str(err.value)
    assert not (isolated_user_data / "settings.json").exists()
    assert not (isolated_user_data / "pingme.db").exists()
    assert needs_migration(isolated_user_data, repo)


def test_no_migration_without_old_files_or_into_the_same_folder(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    assert not needs_migration(tmp_path / "new", empty)
    # Someone else's files are not PingMe's setup.
    (empty / ".env").write_text("OTHER_APP_TOKEN=1\n", encoding="utf-8")
    (empty / "config.yaml").write_text("server:\n  port: 80\n", encoding="utf-8")
    (empty / "data").mkdir()
    (empty / "data" / "photos.zip").write_bytes(b"x")
    assert not needs_migration(tmp_path / "new", empty)
    (empty / ".env").write_text("LLM_API_KEY=k\n", encoding="utf-8")
    assert needs_migration(tmp_path / "new", empty)
    assert not needs_migration(empty / "data", empty)
    with pytest.raises(ConfigError):
        migrate(empty / "data", empty)


def test_invalid_config_yaml_stops_migration_before_changes(repo, isolated_user_data, fake_keyring):
    (repo / "config.yaml").write_text("briefs:\n  weekly_day: funday\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="weekly_day"):
        migrate(isolated_user_data, repo)
    assert fake_keyring.store == {}


# --- command line -------------------------------------------------------------------


def test_first_cli_run_migrates_once_and_says_what_moved(repo, isolated_user_data, capsys):
    assert main(["allowlist", "list"]) == 0
    err = capsys.readouterr().err
    assert "PingMe moved your setup" in err
    assert str(isolated_user_data.resolve()) in err
    for value in SECRET_VALUES:
        assert value not in err
    assert (isolated_user_data / "pingme.db").is_file()

    assert main(["allowlist", "list"]) == 0
    assert "moved your setup" not in capsys.readouterr().err


def test_cli_does_not_migrate_in_dev_mode(repo, isolated_user_data, monkeypatch, capsys):
    monkeypatch.setenv("PINGME_DEV", "1")
    (repo / "config.yaml").write_text("paths:\n  log_file: ''\n", encoding="utf-8")
    assert main(["allowlist", "list"]) == 0
    assert "moved your setup" not in capsys.readouterr().err
    assert not isolated_user_data.exists()
    assert main(["migrate"]) == 2


def test_packaged_app_never_migrates_from_its_working_folder(
    repo, isolated_user_data, monkeypatch, capsys
):
    # Start at login may run PingMe.exe from any folder; that folder is not an old setup.
    monkeypatch.setattr("sys.frozen", True, raising=False)
    assert main(["allowlist", "list"]) == 0
    assert "moved your setup" not in capsys.readouterr().err
    assert not (isolated_user_data / "settings.json").exists()


def test_migrate_command_with_from(tmp_path, repo, isolated_user_data, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["migrate", "--from", str(repo)]) == 0
    assert "GMAIL_APP_PASSWORD" in capsys.readouterr().out
    assert (isolated_user_data / "settings.json").is_file()
    assert main(["migrate", "--from", str(tmp_path / "nothing-here")]) == 1


def test_data_dir_flag(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "custom"
    assert main(["--data-dir", str(target), "allowlist", "list"]) == 0
    assert (target / "pingme.db").is_file()


def test_settings_set_show_unset(tmp_path, isolated_user_data, fake_keyring, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("getpass.getpass", lambda prompt: API_KEY)
    assert main(["settings", "set", "LLM_API_KEY"]) == 0
    assert fake_keyring.store[(SERVICE, "LLM_API_KEY")] == API_KEY

    monkeypatch.setattr("builtins.input", lambda prompt: "me@example.com")
    assert main(["settings", "set", "BRIEFING_RECIPIENT"]) == 0
    stored = json.loads((isolated_user_data / "settings.json").read_text(encoding="utf-8"))
    assert stored["email"]["briefing_recipient"] == "me@example.com"

    capsys.readouterr()
    assert main(["settings", "show"]) == 0
    out = capsys.readouterr().out
    assert API_KEY not in out
    assert "LLM_API_KEY" in out and "stored" in out
    assert "me@example.com" in out

    monkeypatch.setattr("builtins.input", lambda prompt: "not-an-address")
    assert main(["settings", "set", "GMAIL_ADDRESS"]) == 2

    assert main(["settings", "unset", "LLM_API_KEY"]) == 0
    assert (SERVICE, "LLM_API_KEY") not in fake_keyring.store
    assert main(["settings", "unset", "BRIEFING_RECIPIENT"]) == 0
    stored = json.loads((isolated_user_data / "settings.json").read_text(encoding="utf-8"))
    assert stored["email"] == {}
