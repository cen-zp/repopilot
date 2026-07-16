#!/usr/bin/env python3
"""Run RepoPilot's fixed local evaluation set against a running API.

The report contains observed workflow data only. Demo-provider model outputs are
kept visibly marked as simulated; subprocess test results remain real evidence.
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parent
TERMINAL = {"completed", "failed", "rejected"}


def source_metadata() -> dict[str, Any]:
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=ROOT.parent,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        dirty = bool(subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=ROOT.parent,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip())
        return {"git_commit": commit, "working_tree_dirty": dirty}
    except (OSError, subprocess.CalledProcessError):
        return {"git_commit": None, "working_tree_dirty": None}


def request(base_url: str, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}{path}",
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            return json.loads(response.read() or b"null")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")
        raise RuntimeError(f"{method} {path} returned HTTP {exc.code}: {detail}") from exc


def artifact(run: dict[str, Any], kind: str) -> Any | None:
    matches = [item.get("content") for item in run.get("artifacts", []) if item.get("kind") == kind]
    return matches[-1] if matches else None


def poll(base_url: str, run_id: str, wanted: set[str], deadline: float) -> dict[str, Any]:
    while time.monotonic() < deadline:
        run = request(base_url, "GET", f"/api/runs/{run_id}")
        if run.get("status") in wanted:
            return run
        time.sleep(0.25)
    raise TimeoutError(f"run {run_id} did not reach {sorted(wanted)} before timeout")


def evaluate_case(base_url: str, case: dict[str, Any], timeout: float, repetition: int) -> dict[str, Any]:
    started = time.monotonic()
    created = request(
        base_url,
        "POST",
        "/api/runs",
        {
            "requirement": case["requirement"],
            "acceptance_criteria": case.get("acceptance_criteria", []),
            "repository": "sample_repo",
        },
    )
    run_id = created["id"]
    deadline = time.monotonic() + timeout
    while True:
        run = poll(base_url, run_id, TERMINAL | {"awaiting_approval"}, deadline)
        if run.get("status") in TERMINAL:
            break
        checkpoint = run.get("approval_checkpoint")
        if checkpoint not in {"plan", "diff", "reviewer_confirmation"}:
            raise RuntimeError(f"run {run_id} is awaiting an unknown approval checkpoint: {checkpoint}")
        notes = {
            "plan": "Plan approved by fixed local evaluation",
            "diff": "Exact Diff approved by fixed local evaluation",
            "reviewer_confirmation": "Reviewer confirmation approved by fixed local evaluation",
        }
        request(
            base_url,
            "POST",
            f"/api/runs/{run_id}/approve",
            {"checkpoint": checkpoint, "note": notes[checkpoint]},
        )

    test_result = artifact(run, "test_result") or artifact(run, "tests") or {}
    review = artifact(run, "review") or {}
    findings = " ".join(
        [
            *review.get("blocking_issues", []),
            *review.get("security_findings", []),
            str(review.get("summary", "")),
        ]
    ).lower()
    expected = case.get("expected_reviewer_findings", [])
    discovered = all(term.lower() in findings for term in expected) if expected else None
    test_passed = test_result.get("status") == "passed" or test_result.get("exit_code") == 0
    stats = run.get("stats", {})
    attempts = run.get("attempts", [])
    return {
        "case_id": case["id"],
        "case_title": case.get("title", case["id"]),
        "repetition": repetition,
        "run_id": run_id,
        "status": run.get("status"),
        "provider_mode": run.get("provider_mode"),
        "simulated_model_calls": stats.get("simulated_calls", 0),
        "duration_ms": stats.get("duration_ms", round((time.monotonic() - started) * 1000)),
        "model_calls": stats.get("model_calls", 0),
        "input_tokens": stats.get("input_tokens", 0),
        "output_tokens": stats.get("output_tokens", 0),
        "prompt_versions": sorted({item["prompt_version"] for item in attempts if item.get("prompt_version")}),
        "schema_versions": sorted({item["schema_version"] for item in attempts if item.get("schema_version")}),
        "requirement_coverage": review.get("requirement_coverage"),
        "test_passed": test_passed,
        "reviewer_expected_findings": expected,
        "reviewer_found_expected_defects": discovered,
        "review_verdict": review.get("verdict"),
        "error": run.get("error"),
    }


def aggregate(results: list[dict[str, Any]]) -> dict[str, Any]:
    coverages = [item["requirement_coverage"] for item in results if item["requirement_coverage"] is not None]
    defect_cases = [item for item in results if item["reviewer_found_expected_defects"] is not None]
    functional_cases = [item for item in results if not item["reviewer_expected_findings"]]
    return {
        "case_count": len(results),
        "workflow_success_rate": sum(item["status"] == "completed" for item in results) / len(results),
        "test_pass_rate": sum(item["test_passed"] for item in results) / len(results),
        "functional_test_pass_rate": (
            sum(item["test_passed"] for item in functional_cases) / len(functional_cases)
            if functional_cases
            else None
        ),
        "average_requirement_coverage": statistics.mean(coverages) if coverages else None,
        "reviewer_defect_detection_rate": (
            sum(item["reviewer_found_expected_defects"] for item in defect_cases) / len(defect_cases)
            if defect_cases
            else None
        ),
        "average_duration_ms": round(statistics.mean(item["duration_ms"] for item in results)),
        "model_calls": sum(item["model_calls"] for item in results),
        "input_tokens": sum(item["input_tokens"] for item in results),
        "output_tokens": sum(item["output_tokens"] for item in results),
        "simulated_model_calls": sum(item["simulated_model_calls"] for item in results),
    }


def render_markdown(report: dict[str, Any]) -> str:
    summary = report["summary"]
    rows = [
        "# RepoPilot Evaluation Report",
        "",
        f"Generated: {report['generated_at']}",
        f"Suite: {report['suite_version']} ({report['repetitions']} repetition(s) per task)",
        f"Provider: {report['provider']['mode']} / {report['provider'].get('model') or 'unknown model'}",
        f"Prompt/schema: {report['provider'].get('prompt_version') or 'unknown'} / {report['provider'].get('schema_version') or 'unknown'}",
        f"Source: {report['source'].get('git_commit') or 'unknown'} (dirty={report['source'].get('working_tree_dirty')})",
        "",
        "> Metrics below are observed from this run only. Calls marked simulated came from the deterministic Demo provider and are not evidence of real-model quality.",
        "",
        "| Metric | Observed value |",
        "| --- | ---: |",
        f"| Cases | {summary['case_count']} |",
        f"| Workflow success rate | {summary['workflow_success_rate']:.1%} |",
        f"| Test pass rate | {summary['test_pass_rate']:.1%} |",
        f"| Functional-case test pass rate | {summary['functional_test_pass_rate']:.1%} |" if summary["functional_test_pass_rate"] is not None else "| Functional-case test pass rate | N/A |",
        f"| Average requirement coverage | {summary['average_requirement_coverage'] if summary['average_requirement_coverage'] is not None else 'N/A'} |",
        f"| Reviewer defect detection rate | {summary['reviewer_defect_detection_rate'] if summary['reviewer_defect_detection_rate'] is not None else 'N/A'} |",
        f"| Average duration | {summary['average_duration_ms']} ms |",
        f"| Model calls | {summary['model_calls']} ({summary['simulated_model_calls']} simulated) |",
        f"| Tokens | {summary['input_tokens']} input / {summary['output_tokens']} output |",
        "",
        "## Cases",
        "",
        "| Case | Repeat | Status | Tests | Review | Duration | Mode |",
        "| --- | ---: | --- | --- | --- | ---: | --- |",
    ]
    for item in report["cases"]:
        rows.append(
            f"| {item['case_id']} | {item['repetition']} | {item['status']} | {'pass' if item['test_passed'] else 'fail'} "
            f"| {item['review_verdict'] or 'N/A'} | {item['duration_ms']} ms | {item['provider_mode']} |"
        )
    return "\n".join(rows) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--timeout", type=float, default=60)
    parser.add_argument("--repetitions", type=int, default=1)
    parser.add_argument("--cases", type=Path, default=ROOT / "cases.json")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "results")
    args = parser.parse_args()

    if args.repetitions < 1:
        parser.error("--repetitions must be at least 1")
    cases = json.loads(args.cases.read_text())
    health = request(args.base_url, "GET", "/api/health")
    results = [
        evaluate_case(args.base_url, case, args.timeout, repetition)
        for repetition in range(1, args.repetitions + 1)
        for case in cases
    ]
    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "suite_version": "p1-double-approval-10case-v2",
        "repetitions": args.repetitions,
        "task_count": len(cases),
        "base_url": args.base_url,
        "provider": {
            "mode": health.get("provider_mode", "unknown"),
            "model": health.get("model"),
            "prompt_version": health.get("prompt_version"),
            "schema_version": health.get("schema_version"),
        },
        "source": source_metadata(),
        "summary": aggregate(results),
        "cases": results,
    }
    args.output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    json_path = args.output_dir / f"evaluation-{stamp}.json"
    md_path = args.output_dir / f"evaluation-{stamp}.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    md_path.write_text(render_markdown(report))
    print(json.dumps({"json": str(json_path), "markdown": str(md_path), "summary": report["summary"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
