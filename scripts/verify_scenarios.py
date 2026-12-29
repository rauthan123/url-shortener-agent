import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = PROJECT_ROOT / "artifacts"

SCENARIO_COMMANDS = (
    (
        "greenfield-stop",
        ["--scenario", "greenfield", "--stop-after-stage", "implement_url_shortening"],
        "stopped",
    ),
    (
        "greenfield-resume",
        ["--scenario", "greenfield", "--resume", "--approve"],
        "completed",
    ),
    ("brownfield-hold", ["--scenario", "brownfield"], "halted_for_approval"),
    (
        "brownfield-approved",
        ["--scenario", "brownfield", "--approve"],
        "completed",
    ),
    ("ambiguous", ["--scenario", "ambiguous"], "awaiting_clarification"),
    (
        "ambiguous-clarified",
        [
            "--scenario",
            "ambiguous",
            "--resume",
            "--clarification",
            "Add link expiration and expose it in stats",
            "--acceptance-criteria",
            "A link with a future expiration includes its expiration timestamp in stats.",
            "--acceptance-criteria",
            "An expired link returns HTTP 410 and does not increment clicks.",
            "--acceptance-criteria",
            "Expiration timestamps must be timezone-aware and in the future.",
            "--acceptance-test",
            "AC-1=tests/test_shortener.py::test_link_expiration_is_available_in_stats",
            "--acceptance-test",
            "AC-2=tests/test_shortener.py::test_expired_link_returns_gone_without_counting_a_click",
            "--acceptance-test",
            "AC-3=tests/test_shortener.py::test_expiration_requires_a_future_timezone_aware_timestamp",
        ],
        "awaiting_implementation",
    ),
    (
        "ambiguous-generated-patch",
        ["--scenario", "ambiguous", "--resume", "--apply-patch", "--approve"],
        "completed",
    ),
)


def _run_scenario(name: str, arguments: list[str], expected_status: str) -> dict:
    command = [sys.executable, "-m", "orchestrator.runner", *arguments]
    completed = subprocess.run(
        command,
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode:
        raise RuntimeError(
            f"{name} failed with exit code {completed.returncode}:\n"
            f"{completed.stderr}\n{completed.stdout}"
        )
    result = json.loads(completed.stdout)
    if result["status"] != expected_status:
        raise RuntimeError(
            f"{name} expected {expected_status}, got {result['status']}"
        )

    correlation_id = result["lineage"][-1]["correlation_id"]
    audit_path = ARTIFACTS / "audit" / f"{correlation_id}.jsonl"
    if not audit_path.is_file():
        raise FileNotFoundError(f"Expected run lineage is missing: {audit_path}")
    events = [
        json.loads(line)
        for line in audit_path.read_text(encoding="utf-8").splitlines()
        if line
    ]
    terminal_event = next(
        (
            event["event"]
            for event in reversed(events)
            if event.get("stage") == "run"
        ),
        None,
    )
    if terminal_event != expected_status:
        raise RuntimeError(
            f"{name} audit ended as {terminal_event}, expected {expected_status}"
        )
    if name == "ambiguous-generated-patch":
        context = result["context"]
        if (
            context.get("implementation_status") != "patched_in_isolated_workspace"
            or context.get("tests_status") != "passed"
            or context.get("lint_status") != "passed"
            or context.get("missing_features") != []
        ):
            raise RuntimeError(f"{name} did not pass isolated source verification")
        patch_path = Path(context["implementation_patch_artifact"])
        diff_path = Path(context["implementation_diff"])
        workspace = Path(context["implementation_workspace"])
        patched_source = workspace / "service" / "main.py"
        patched_tests = workspace / "tests" / "test_shortener.py"
        live_source = PROJECT_ROOT / "service" / "main.py"
        if not patch_path.is_file() or not diff_path.is_file():
            raise FileNotFoundError(f"{name} patch artifacts are missing")
        if (
            not patched_source.is_file()
            or "expires_at" not in patched_source.read_text(encoding="utf-8")
            or "expires_at" in live_source.read_text(encoding="utf-8")
            or "test_expired_link_returns_gone" not in patched_tests.read_text(
                encoding="utf-8"
            )
        ):
            raise RuntimeError(f"{name} did not preserve isolated source changes")
    if name in {
        "greenfield-resume",
        "brownfield-hold",
        "brownfield-approved",
        "ambiguous-generated-patch",
    }:
        scenario = (
            "greenfield"
            if name.startswith("greenfield")
            else "ambiguous"
            if name == "ambiguous-generated-patch"
            else "brownfield"
        )
        traceability_path = ARTIFACTS / f"{scenario}-traceability.json"
        traceability = json.loads(traceability_path.read_text(encoding="utf-8"))
        criteria = traceability.get("acceptance_criteria", [])
        if not criteria or any(
            criterion.get("verification_status") != "passed"
            or not criterion.get("test_selectors")
            for criterion in criteria
        ):
            raise RuntimeError(
                f"{name} traceability is missing passing per-criterion test evidence"
            )
        final_verification = traceability["final_verification"]
        release_task = next(
            task for task in traceability["tasks"] if task["name"] == "release"
        )
        approval_status = (
            "approved" if expected_status == "completed" else "awaiting approval"
        )
        if final_verification["release_approval"] != approval_status:
            raise RuntimeError(
                f"{name} traceability has incorrect release approval status"
            )
        if expected_status == "completed" and (
            final_verification["release_status"] != "ready"
            or final_verification["approval"]["correlation_id"] != correlation_id
        ):
            raise RuntimeError(f"{name} traceability has incomplete approval details")
        expected_release_status = (
            "passed" if expected_status == "completed" else "awaiting_approval"
        )
        if release_task["execution_status"] != expected_release_status:
            raise RuntimeError(
                f"{name} traceability has incorrect release task status"
            )
        results = traceability["verification_results"]
        for gate in ("tests", "lint", "security_check"):
            if results[gate]["status"] != "passed" or results[gate]["exit_code"] != 0:
                raise RuntimeError(f"{name} traceability shows failed {gate} gate")
            if not results[gate]["command"]:
                raise RuntimeError(f"{name} traceability is missing {gate} command")
        docs = results["docs"]
        if docs["status"] != "passed" or docs["method"] != "file_existence_check":
            raise RuntimeError(f"{name} traceability is missing docs check evidence")
        if not docs["checked_files"] or any(
            not Path(path).is_file() for path in docs["checked_files"]
        ):
            raise RuntimeError(f"{name} docs check lists missing files")
    return {
        "name": name,
        "command": command,
        "status": result["status"],
        "correlation_id": correlation_id,
        "audit_file": str(audit_path.relative_to(PROJECT_ROOT)),
        "verification_status": result.get("context", {}).get(
            "verification_status"
        ),
        "implementation_status": result.get("context", {}).get(
            "implementation_status"
        ),
        "missing_features": result.get("context", {}).get("missing_features", []),
        "implementation_diff": result.get("context", {}).get(
            "implementation_diff"
        ),
        "implementation_patch_artifact": result.get("context", {}).get(
            "implementation_patch_artifact"
        ),
    }


def main() -> None:
    runs = [
        _run_scenario(name, arguments, expected)
        for name, arguments, expected in SCENARIO_COMMANDS
    ]
    expected_artifacts = [
        "artifacts/greenfield-requirements.json",
        "artifacts/greenfield-task-plan.json",
        "artifacts/greenfield-design.json",
        "artifacts/greenfield-traceability.json",
        "artifacts/generated/greenfield-implementation.json",
        "artifacts/generated/greenfield-docs-check.json",
        "artifacts/brownfield-requirements.json",
        "artifacts/brownfield-task-plan.json",
        "artifacts/brownfield-design.json",
        "artifacts/brownfield-traceability.json",
        "artifacts/brownfield-impact.json",
        "artifacts/generated/brownfield-implementation.json",
        "artifacts/generated/brownfield-docs-check.json",
        "artifacts/ambiguous-requirements.json",
        "artifacts/ambiguous-task-plan.json",
        "artifacts/ambiguous-design.json",
        "artifacts/ambiguous-traceability.json",
        "artifacts/generated/ambiguous-implementation.json",
        "artifacts/generated/ambiguous-docs-check.json",
        "artifacts/audit/checkpoint-greenfield.json",
        "artifacts/audit/checkpoint-brownfield.json",
        "artifacts/audit/checkpoint-ambiguous.json",
        "artifacts/audit/approvals.jsonl",
        "artifacts/audit/metrics.json",
    ]
    missing = [
        path
        for path in expected_artifacts
        if not (PROJECT_ROOT / Path(path)).is_file()
    ]
    if missing:
        raise FileNotFoundError(f"Expected scenario artifacts are missing: {missing}")

    evidence = {
        "generated_at": datetime.now(UTC).isoformat(),
        "runs": runs,
        "expected_artifacts": expected_artifacts,
        "missing_artifacts": missing,
        "notes": [
            "Greenfield and Brownfield fixture features are already present and verified.",
            "Unpatched clarification waits for implementation; --apply-patch generates and verifies the bounded expiration change in isolation.",
        ],
    }
    evidence_path = ARTIFACTS / "scenario-evidence.json"
    evidence_path.write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    print(json.dumps({"evidence": str(evidence_path), "runs": runs}, indent=2))


if __name__ == "__main__":
    main()
