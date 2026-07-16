#!/usr/bin/env python3
"""Run RepoPilot's fixed local evaluation set against a running API.

The report contains observed workflow data only. Demo-provider model outputs are
kept visibly marked as simulated; subprocess test results remain real evidence.
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parent
TERMINAL = {"completed", "failed", "rejected"}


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


def evaluate_case(base_url: str, case: dict[str, Any], timeout: float) -> dict[str, Any]:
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
    run = poll(base_url, run_id, {"awaiting_approval", "failed"}, deadline)
    if run.get("approval_checkpoint") == "plan":
        request(base_url, "POST", f"/api/runs/{run_id}/approve", {"checkpoint": "plan", "note": "Plan approved by fixed local evaluation"})
        run = poll(base_url, run_id, {"awaiting_approval", "failed"}, deadline)
    if run.get("approval_checkpoint") == "diff":
        request(base_url, "POST", f"/api/runs/{run_id}/approve", {"checkpoint": "diff", "note": "Exact Diff approved by fixed local evaluation"})
        run = poll(base_url, run_id, TERMINAL, deadline)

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
    return {
        "case_id": case["id"],
        "run_id": run_id,
        "status": run.get("status"),
        "provider_mode": run.get("provider_mode"),
        "simulated_model_calls": stats.get("simulated_calls", 0),
        "duration_ms": stats.get("duration_ms", round((time.monotonic() - started) * 1000)),
        "model_calls": stats.get("model_calls", 0),
        "input_tokens": stats.get("input_tokens", 0),
        "output_tokens": stats.get("output_tokens", 0),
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
    return {
        "case_count": len(results),
        "workflow_success_rate": sum(item["status"] == "completed" for item in results) / len(results),
        "test_pass_rate": sum(item["test_passed"] for item in results) / len(results),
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
        "",
        "> Metrics below are observed from this run. Model calls marked simulated came from the deterministic demo provider, not the OpenAI API.",
        "",
        "| Metric | Observed value |",
        "| --- | ---: |",
        f"| Cases | {summary['case_count']} |",
        f"| Workflow success rate | {summary['workflow_success_rate']:.1%} |",
        f"| Test pass rate | {summary['test_pass_rate']:.1%} |",
        f"| Average requirement coverage | {summary['average_requirement_coverage'] if summary['average_requirement_coverage'] is not None else 'N/A'} |",
        f"| Reviewer defect detection rate | {summary['reviewer_defect_detection_rate'] if summary['reviewer_defect_detection_rate'] is not None else 'N/A'} |",
        f"| Average duration | {summary['average_duration_ms']} ms |",
        f"| Model calls | {summary['model_calls']} ({summary['simulated_model_calls']} simulated) |",
        f"| Tokens | {summary['input_tokens']} input / {summary['output_tokens']} output |",
        "",
        "## Cases",
        "",
        "| Case | Status | Tests | Review | Duration | Mode |",
        "| --- | --- | --- | --- | ---: | --- |",
    ]
    for item in report["cases"]:
        rows.append(
            f"| {item['case_id']} | {item['status']} | {'pass' if item['test_passed'] else 'fail'} "
            f"| {item['review_verdict'] or 'N/A'} | {item['duration_ms']} ms | {item['provider_mode']} |"
        )
    return "\n".join(rows) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--timeout", type=float, default=60)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "results")
    args = parser.parse_args()

    cases = json.loads((ROOT / "cases.json").read_text())
    results = [evaluate_case(args.base_url, case, args.timeout) for case in cases]
    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "suite_version": "p1-double-approval-v1",
        "base_url": args.base_url,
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
