from __future__ import annotations

import json
import os
from datetime import UTC, datetime

import pytest

from agent import common, runtime
from agent.commands import report
from agent.reporting.suites import find_case_artifact_dir, render_failed_cases, write_suite_run_summary
from agent.results import RunContext
from agent.suites import SuiteRunResult, run_suites, suite


@pytest.fixture(autouse=True)
def isolated_runtime(monkeypatch, tmp_path):
    monkeypatch.setenv("SELFTEST_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setattr(runtime, "REPO_ROOT", tmp_path / "lab")
    monkeypatch.setattr(common, "git_commit", lambda _: "lab-commit")
    monkeypatch.setattr(common, "git_branch", lambda _: "lab-main")
    monkeypatch.setenv("LAB_NO_LOCAL_EDIT_GUARD", "1")


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def test_suite_run_round_trips_through_latest_and_failed(tmp_path, capsys):
    from agent.cli import main

    target = suite("notifications")
    target.case("N-01")(lambda ctx: ctx.fail("N-01", "tls_failed"))
    target.case("N-02")(lambda ctx: ctx.ok("N-02", "accepted"))
    target.case("N-03")(lambda ctx: ctx.skip("N-03", "unavailable"))
    directory = common.runtime_run_artifacts_dir("suites-all-20261210T210000Z")
    started = datetime(2026, 12, 10, 21, tzinfo=UTC)
    result = run_suites([target], results_dir=directory, live_progress=False)
    path = write_suite_run_summary(result.results, results_dir=directory, started_at=started, completed_at=started,
                                   metadata={"source_type": "branch", "source_ref": "main", "product_commit": "product-commit"})
    capsys.readouterr()
    assert main(["report", "latest", "--json"]) == 0
    latest = json.loads(capsys.readouterr().out)
    assert (latest["passed"], latest["failed"], latest["skipped"]) == (1, 1, 1)
    assert latest["product_commit"] == "product-commit"
    assert latest["lab_commit"] == "lab-commit"
    assert latest["status"] == "FAIL" and latest["duration_seconds"] == 0
    assert main(["report", "failed"]) == 0
    output = capsys.readouterr().out
    assert "FAIL N-01: tls_failed" in output
    assert "N-02" not in output and "N-03" not in output
    assert main(["report", "failed", "--from-run", str(path), "--include-skipped"]) == 0
    assert "SKIP N-03" in capsys.readouterr().out
    assert main(["report", "failed", "--from-run", directory.name]) == 0


def test_report_failed_can_read_old_adhoc_results(tmp_path, capsys):
    from agent.cli import main

    _write(common.runtime_results_dir() / "results-notifications.json", {
        "results": [{"name": "NOTIF-01", "status": "fail", "message": "tls_failed"}],
    })
    assert main(["report", "failed"]) == 0
    assert "FAIL NOTIF-01: tls_failed" in capsys.readouterr().out


@pytest.mark.parametrize("finished", ["20261127T222347000000Z", None])
def test_legacy_report_only_links_logs_created_by_that_run(tmp_path, finished):
    root = runtime.REPO_ROOT / "results"
    directory = root / "20261127T210512843705Z-suites-all"
    summary = directory / "results-suite-run.json"
    _write(summary, {"completed_at_utc": finished, "suites": [{"suite": "release", "result": "results-release.json"}]})
    _write(directory / "results-release.json", {"results": [
        {"name": name, "status": "fail", "message": "broke"} for name in ("AR-03", "AR-04")
    ]})
    if finished is None:
        stamp = datetime(2026, 11, 27, 22, 23, 47, tzinfo=UTC).timestamp()
        os.utime(summary, (stamp, stamp))
    for stamp, case in (("163900", "ar-04"), ("221747", "ar-03"), ("230000", "ar-03"), ("230100", "ar-04")):
        (root / f"20261127T{stamp}Z-selftest-lab-{case}-000000").mkdir()
    text = render_failed_cases(summary)
    first, second = text.split("[release] FAIL AR-04")
    assert "221747Z-selftest-lab-ar-03" in first
    assert "this run saved none" in second
    assert "163900" not in text and "230000" not in text
    from agent.reporting.suites import resolve_failure_summary

    assert resolve_failure_summary(None) == summary
    assert resolve_failure_summary(directory.name) == summary


def test_case_log_lookup_does_not_match_a_longer_case_id(tmp_path):
    for stamp, case in (("221000", "case-02"), ("221500", "case-02-key"), ("222000", "case-020")):
        (tmp_path / f"20261127T{stamp}Z-selftest-lab-{case}-000000").mkdir()
    found = find_case_artifact_dir("CASE-02", "20261127T210512", "20261127T222347", root=tmp_path, project_prefix="selftest-lab")
    assert found is not None and "221500" in found.name


def test_setup_failure_and_result_drift_are_not_reported_as_a_pass(tmp_path):
    directory = common.runtime_run_artifacts_dir("run-errors")
    context = RunContext("drift", emit_progress=False)
    context.write_json(directory / "results-drift.json")
    started = datetime.now(UTC)
    path = write_suite_run_summary([
        SuiteRunResult("setup", False, "cannot start", 1, 0),
        SuiteRunResult("drift", True, None, 2, 0),
    ], results_dir=directory, started_at=started, completed_at=started)
    text = render_failed_cases(path)
    assert "SUITE SETUP FAILED: cannot start" in text and "RESULT DRIFT: expected 2, recorded 0" in text
    assert "No failed cases" not in text
    assert report.load_latest_run_view()[0]["status"] == "FAIL"


@pytest.mark.parametrize("contents", ["{bad json", "[]"])
def test_corrupt_results_fail_with_a_useful_error(tmp_path, capsys, contents):
    from agent.cli import main

    path = tmp_path / "summary.json"
    path.write_text(contents)
    assert main(["report", "failed", "--from-run", str(path)]) == 1
    assert "Could not read run failures" in capsys.readouterr().err


def test_missing_case_results_are_not_silently_reported_as_passing(tmp_path):
    path = tmp_path / "summary.json"
    _write(path, {"suites": [{"suite": "lost"}]})
    with pytest.raises(ValueError, match="Missing case results for lost"):
        render_failed_cases(path)


def test_missing_runs_report_an_error(capsys):
    from agent.cli import main

    assert main(["report", "failed"]) == 1
    assert "No recorded lab run" in capsys.readouterr().err


def test_new_run_does_not_overwrite_old_run_results(tmp_path):
    started = datetime.now(UTC)
    paths = []
    for name, message in (("run-first", "old failure"), ("run-second", "new failure")):
        directory = common.runtime_run_artifacts_dir(name)
        context = RunContext("test", emit_progress=False)
        context.fail("T-01", message)
        context.write_json(directory / "results-test.json")
        paths.append(write_suite_run_summary([SuiteRunResult("test", True, None, 1, 1, failed=1)],
                                             results_dir=directory, started_at=started, completed_at=started))
    assert "old failure" in render_failed_cases(paths[0])
    assert "new failure" not in render_failed_cases(paths[0])
    assert common.read_latest_artifact_record()["summary_path"] == str(paths[1].resolve())


def test_shared_index_supports_consumers_with_separate_result_directories(tmp_path, capsys):
    from agent.cli import main

    directory = runtime.REPO_ROOT / "results" / "legacy-suites-all"
    context = RunContext("test", emit_progress=False)
    context.fail("T-01", "external result directory")
    context.write_json(directory / "results-test.json")
    now = datetime.now(UTC)
    path = common.runtime_run_summary_path(directory.name)
    write_suite_run_summary([SuiteRunResult("test", True, None, 1, 1, failed=1)], results_dir=directory,
                            summary_path=path, started_at=now, completed_at=now)
    capsys.readouterr()
    assert main(["report", "run", "--from-run", directory.name]) == 0
    assert json.loads(capsys.readouterr().out)["metadata"]["results_dir"] == str(directory.resolve())
    assert main(["report", "failed"]) == 0
    assert "external result directory" in capsys.readouterr().out
    assert main(["artifacts", "list"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["status"] == "fail"
