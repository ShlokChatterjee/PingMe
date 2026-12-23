from pingme import cli, selfcheck
from pingme.selfcheck import Check, run_checks


def test_resources_and_wizard_pass_from_source():
    results = {r.name: r for r in run_checks()}
    assert results["resources"].ok, results["resources"].detail
    assert results["setup wizard"].ok, results["setup wizard"].detail
    assert results["setup wizard"].detail == "/setup/welcome renders"


def test_a_failing_check_is_reported_not_raised(monkeypatch):
    def broken():
        raise FileNotFoundError("missing selectors.yaml")

    monkeypatch.setattr(selfcheck, "CHECKS", [("fine", lambda: "yes"), ("broken", broken)])
    assert run_checks() == [
        Check("fine", True, "yes"),
        Check("broken", False, "FileNotFoundError: missing selectors.yaml"),
    ]


def test_cli_selfcheck_writes_a_report_and_fails_on_any_failure(monkeypatch, tmp_path, capsys):
    report = tmp_path / "check.txt"
    monkeypatch.setattr(selfcheck, "CHECKS", [("fine", lambda: "yes")])
    assert cli.main(["selfcheck", "--report", str(report)]) == 0
    assert "ok   fine: yes" in report.read_text(encoding="utf-8")
    assert "ok   fine: yes" in capsys.readouterr().out

    monkeypatch.setattr(selfcheck, "CHECKS", [("bad", lambda: 1 / 0)])
    assert cli.main(["selfcheck"]) == 1
    assert "FAIL bad: ZeroDivisionError" in capsys.readouterr().out
