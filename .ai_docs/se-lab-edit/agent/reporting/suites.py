"""Tier A/B suite-run persistence and failure inspection, shared by product labs."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Sequence

from .. import common, runtime

if TYPE_CHECKING:
    from ..suites import SuiteRunResult


def write_suite_run_summary(
    results: Sequence[SuiteRunResult], *, results_dir: Path, started_at: datetime,
    completed_at: datetime, metadata: dict[str, Any] | None = None, failed: bool = False,
    summary_path: Path | None = None,
) -> Path:
    """Record the run beside its case results, then publish the latest pointer.

    Call once for the complete run, before container teardown. Keeping result paths
    relative to results_dir preserves historical runs when a later run executes.
    summary_path can place the rollup in the shared artifact tree for a consumer
    that keeps its case results elsewhere.
    """
    results_dir.mkdir(parents=True, exist_ok=True)
    meta = {
        "run_id": results_dir.name,
        "lab_repo_commit": common.git_commit(runtime.REPO_ROOT),
        "lab_repo_branch": common.git_branch(runtime.REPO_ROOT),
        "hostname": common.current_hostname(),
        "timestamp_utc": started_at.isoformat(),
        "completed_at_utc": completed_at.isoformat(),
        "duration_seconds": (completed_at - started_at).total_seconds(),
        "results_dir": str(results_dir.resolve()),
        **(metadata or {}),
    }
    rows = [
        {
            "suite": result.suite_name, "status": "PASS" if result.ok else "FAIL",
            "passed": result.passed, "failed": result.failed, "skipped": result.skipped,
            "elapsed_seconds": result.duration_seconds, "setup_error": result.setup_error,
            "expected": result.expected, "actual": result.actual,
            "result": f"results-{result.suite_name}.json",
        }
        for result in results
    ]
    status = "FAIL" if failed or any(not result.ok for result in results) else "PASS"
    path = summary_path or results_dir / "summary.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps({"metadata": meta, "suites": rows}, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)
    common.write_latest_artifact_record({
        "kind": "run-summary", "run_id": meta["run_id"], "status": status,
        "summary_path": str(path.resolve()), "artifacts_dir": str(results_dir.resolve()),
        "source_type": meta.get("source_type"), "source_ref": meta.get("source_ref"),
        "product_commit": meta.get("product_commit"), "lab_commit": meta["lab_repo_commit"],
        "host": meta["hostname"], "started_at_utc": meta["timestamp_utc"],
        "completed_at_utc": meta["completed_at_utc"], "duration_seconds": meta["duration_seconds"],
    })
    return path


def _read_object(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    return value


def _summary_in(directory: Path) -> Path | None:
    return next((directory / name for name in ("summary.json", "results-suite-run.json")
                 if (directory / name).is_file()), None)


def resolve_failure_summary(from_run: str | None) -> Path:
    """Accept canonical runs, older consumer run directories and pre-summary adhoc results."""
    if from_run:
        for candidate in (Path(from_run), common.runtime_run_artifacts_dir(from_run),
                          runtime.REPO_ROOT / "results" / from_run):
            path = _summary_in(candidate) if candidate.is_dir() else candidate
            if path is not None and path.is_file():
                return path
        from ..commands.support import resolve_summary_path

        return resolve_summary_path(from_run)

    latest = common.read_latest_artifact_record()
    if latest and latest.get("kind") in {"run-summary", "agent-report"}:
        summary = latest.get("summary_path")
        if summary:
            path = Path(str(summary))
            if (_read_object(path).get("metadata") or {}).get("results_dir"):
                return path
        # Older consumers recorded their rollup separately from their case results.
        artifacts = latest.get("artifacts_dir")
        if artifacts and (path := _summary_in(Path(str(artifacts)))) is not None:
            return path
        if summary:
            return Path(str(summary))

    candidates = common.list_run_summary_paths()
    candidates.extend((runtime.REPO_ROOT / "results").glob("*/results-suite-run.json"))
    if candidates:
        return max(candidates, key=lambda path: path.stat().st_mtime)
    adhoc = common.runtime_results_dir()
    if any(adhoc.glob("results-*.json")):
        return adhoc
    raise ValueError("No recorded lab run. Run './lab run' first.")


def _stamp(value: str) -> str:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC).strftime("%Y%m%dT%H%M%S")
    except ValueError:
        return value[:15]


def find_case_artifact_dir(case_id: str, started: str, finished: str, *, root: Path, project_prefix: str) -> Path | None:
    """Only link this run's logs; a suffixed scenario ID may belong to the same case."""
    needle = f"-{project_prefix}-{case_id.lower()}-"
    matches = (
        path for path in root.glob(f"*-{project_prefix}-*")
        if path.is_dir() and needle in path.name.lower() and started <= path.name[:15] <= finished
    )
    return max(matches, key=lambda path: path.name, default=None)


def render_failed_cases(summary_path: Path, *, include_skipped: bool = False) -> str:
    if summary_path.is_dir():
        directory = summary_path
        summary = {"suites": [{"suite": path.stem.removeprefix("results-"), "result": path.name}
                              for path in sorted(directory.glob("results-*.json"))]}
    else:
        directory = summary_path.parent
        summary = _read_object(summary_path)
    metadata = summary.get("metadata") or {}
    if metadata.get("results_dir"):
        directory = Path(metadata["results_dir"])
    started = _stamp(str(metadata.get("timestamp_utc") or directory.name))
    finished = _stamp(str(metadata.get("completed_at_utc") or summary.get("completed_at_utc") or
                          datetime.fromtimestamp(summary_path.stat().st_mtime, UTC).isoformat()))
    wanted = {"fail", "skip"} if include_skipped else {"fail"}
    lines = [f"Run: {directory.name}", ""]
    found = False
    for entry in summary.get("suites", []):
        name = entry.get("suite", "?")
        if entry.get("setup_error"):
            found = True
            lines.append(f"[{name}] SUITE SETUP FAILED: {entry['setup_error']}")
        elif entry.get("expected") is not None and entry.get("actual") != entry["expected"]:
            found = True
            lines.append(f"[{name}] RESULT DRIFT: expected {entry['expected']}, recorded {entry.get('actual')}")
        path = directory / str(entry.get("result") or f"results-{name}.json")
        if not path.is_file():
            if entry.get("setup_error"):
                continue
            raise ValueError(f"Missing case results for {name}: {path}")
        for case in _read_object(path).get("results", []):
            status = str(case.get("status", "")).lower()
            if status not in wanted:
                continue
            found = True
            case_id = str(case.get("name", "?"))
            lines.append(f"[{name}] {status.upper()} {case_id}: {case.get('message', '')}")
            detail = case.get("detail")
            artifact_dir = case.get("artifacts_dir") or (detail.get("artifacts_dir") if isinstance(detail, dict) else None)
            if not artifact_dir:
                artifact_dir = find_case_artifact_dir(case_id, started, finished, root=directory.parent,
                                                      project_prefix=common.project_name())
            lines.append(f"    logs: {artifact_dir}" if artifact_dir else
                         "    logs: this run saved none for this case (it may have failed before its containers started)")
    if not found:
        suffix = "" if include_skipped else " (pass --include-skipped to also see skips)"
        lines.append(f"No failed cases in this run.{suffix}")
    return "\n".join(lines)
