from __future__ import annotations

import contextlib
import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "se-lab"))

from agent import common, runtime

runtime.configure(repo_root=ROOT, product_name="m3undle", env_prefix="M3UNDLE")

from agent.commands import report
from agent.suites import run_suites, suite
from m3undle_lab import commands, database


@pytest.fixture
def run_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("M3UNDLE_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("LAB_LIVE_PROGRESS", "0")
    monkeypatch.setattr(commands, "_describe_run_plan", lambda _: SimpleNamespace(confirm=lambda **_: True))
    monkeypatch.setattr(commands, "_host_compose_up", lambda: None)
    monkeypatch.setattr(commands, "_stop_stack", lambda: None)
    monkeypatch.setattr(commands.access, "open_access", lambda _: None)
    data = tmp_path / "runtime" / "data"
    data.mkdir(parents=True)
    with contextlib.closing(sqlite3.connect(data / "m3undle.db")) as conn:
        conn.execute("CREATE TABLE profiles (name TEXT)")
        conn.execute("INSERT INTO profiles VALUES ('mine')")
        conn.commit()
    monkeypatch.setattr(common, "get_current_image", lambda: "test-image")
    monkeypatch.setattr(common, "get_deployment_metadata", lambda: {
        "source_type": "branch", "source_ref": "main", "source_commit": "product-commit", "image": "test-image",
    })
    monkeypatch.setattr(common, "git_commit", lambda *_, **__: "lab-commit")
    monkeypatch.setattr(common, "git_branch", lambda _: "lab-main")
    target = suite("notifications")
    target.case("NOTIF-01")(lambda ctx: ctx.fail("NOTIF-01", "tls_failed"))
    monkeypatch.setattr(commands, "discover_suites", lambda _: [target])
    arguments = SimpleNamespace(target=None, pull=None, local=False, no_deploy=True,
                                keep=False, only=None, test_group=None, case=None, yes=True)
    return arguments


@pytest.mark.parametrize("keep", [False, True])
def test_run_records_failures_before_teardown_and_preserves_history(run_environment, monkeypatch, capsys, keep):
    arguments = run_environment
    arguments.keep = keep
    recorded_at_stop = []
    monkeypatch.setattr(commands, "_stop_stack", lambda: recorded_at_stop.append(common.read_latest_artifact_record()))
    assert commands.handle_run(arguments, None) == 1
    first = common.read_latest_artifact_record()
    assert commands.handle_run(arguments, None) == 1
    second = common.read_latest_artifact_record()
    assert first["summary_path"] != second["summary_path"]
    assert Path(first["summary_path"]).is_file()
    # Each run stops the stack before it starts, and afterwards unless --keep.
    expected = [None, first] if keep else [None, first, first, second]
    assert recorded_at_stop == expected
    view, error = report.load_latest_run_view()
    assert error is None and view["failed"] == 1 and view["status"] == "FAIL"
    assert view["product_commit"] == "product-commit" and view["lab_commit"] == "lab-commit"
    assert report.handle_report_failed(SimpleNamespace(from_run=None, include_skipped=False), None) == 0
    output = capsys.readouterr().out
    assert "FAIL NOTIF-01: tls_failed" in output
    assert any("Product commit" in line and "product-comm" in line for line in output.splitlines())
    assert any("Lab commit" in line and "lab-commit" in line for line in output.splitlines())


def test_teardown_failure_does_not_lose_saved_results(run_environment, monkeypatch):
    def stop():
        if common.read_latest_artifact_record() is not None:
            raise RuntimeError("compose down failed")

    monkeypatch.setattr(commands, "_stop_stack", stop)
    with pytest.raises(RuntimeError, match="compose down failed"):
        commands.handle_run(run_environment, None)
    pointer = common.read_latest_artifact_record()
    assert pointer["status"] == "FAIL"
    assert json.loads(Path(pointer["summary_path"]).read_text())["suites"][0]["failed"] == 1


@pytest.mark.parametrize("keep", [False, True])
def test_suites_get_an_empty_database_and_leave_the_own_one_alone(run_environment, monkeypatch, keep):
    run_environment.keep = keep
    own = common.runtime_data_dir() / "m3undle.db"
    before = own.read_bytes()
    found = []

    def run_suites(*_, **__):
        assert database.data_dir() == common.runtime_dir() / "test-data"
        test_database = database.data_dir() / "m3undle.db"
        found.append(test_database.exists())
        test_database.write_bytes(b"left by a suite")
        raise RuntimeError("runner failed")

    monkeypatch.setattr(commands, "run_suites", run_suites)
    for _ in range(2):
        with pytest.raises(RuntimeError, match="runner failed"):
            commands.handle_run(run_environment, None)
    assert found == [False, False]
    assert own.read_bytes() == before
    # What comes next in this process, such as `up`, uses the own data again.
    assert database.data_dir() == common.runtime_data_dir()


def test_compose_mounts_the_folder_the_lab_reads():
    template = (ROOT / "docker-config" / "docker-compose.yaml").read_text(encoding="utf-8")
    assert f"./${{{database.DATA_FOLDER_ENV}:-data}}:/data" in template


def test_up_does_not_hide_a_setup_saved_by_an_older_lab(run_environment):
    (common.runtime_dir() / "saved-state").mkdir()
    with pytest.raises(SystemExit, match="saved-state"):
        commands.handle_up(SimpleNamespace(target=None, pull=None, local=False, refresh=False), None)


def test_stop_stack_refuses_to_continue_while_the_container_runs(run_environment, monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(common, "compose_command", lambda *_, **__: ["true"])
    monkeypatch.setattr(common, "run", lambda *_, **__: None)
    monkeypatch.setattr(common, "run_capture", lambda *_, **__: SimpleNamespace(returncode=0, stdout="abc123\n"))
    with pytest.raises(SystemExit, match="stopped"):
        commands._stop_stack()
