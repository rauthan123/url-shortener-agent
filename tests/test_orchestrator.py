import json
import threading
import time

import pytest

from approvals.store import ApprovalStore
from orchestrator import runner as runner_module
from orchestrator.gates import policy_guardrail_gate
from orchestrator.graph import GovernedOrchestrator, Stage
from orchestrator.runner import (
    PROJECT_ROOT,
    _acceptance_criteria,
    _acceptance_criteria_test_mapping_errors,
    _acceptance_criteria_test_results,
    _brownfield_impact,
    _implemented_feature_evidence,
    _parse_acceptance_test_args,
    _validate_patch_coverage,
)


def test_brownfield_fixture_defines_explicit_acceptance_criteria():
    scenario = json.loads(
        (PROJECT_ROOT / "fixtures" / "scenarios" / "brownfield.json").read_text(
            encoding="utf-8"
        )
    )

    criteria, inferred = _acceptance_criteria(scenario, scenario["requirement"])

    assert criteria == scenario["acceptance_criteria"]
    assert len(criteria) == 5
    assert inferred is False
    assert not _acceptance_criteria_test_mapping_errors(
        criteria, scenario["acceptance_criteria_tests"]
    )


@pytest.mark.parametrize("scenario_name", ["greenfield", "brownfield", "ambiguous"])
def test_every_scenario_has_explicit_test_mapped_acceptance_criteria(scenario_name):
    scenario = json.loads(
        (PROJECT_ROOT / "fixtures" / "scenarios" / f"{scenario_name}.json").read_text(
            encoding="utf-8"
        )
    )
    criteria, inferred = _acceptance_criteria(scenario, scenario["requirement"])

    assert criteria
    assert inferred is False
    assert not _acceptance_criteria_test_mapping_errors(
        criteria, scenario["acceptance_criteria_tests"]
    )


def test_missing_acceptance_criteria_are_not_inferred():
    criteria, inferred = _acceptance_criteria({}, "Add a feature with no criteria")

    assert criteria == []
    assert inferred is False


def test_acceptance_test_arguments_allow_multiple_tests_per_criterion():
    assert _parse_acceptance_test_args(
        [
            "AC-1=tests/test_shortener.py::test_idempotency_replay_and_mismatch",
            "AC-1=tests/test_orchestrator.py::test_release_requires_approval_by_default",
        ]
    ) == {
        "AC-1": [
            "tests/test_shortener.py::test_idempotency_replay_and_mismatch",
            "tests/test_orchestrator.py::test_release_requires_approval_by_default",
        ]
    }


def test_acceptance_criteria_tests_must_pass(tmp_path):
    junit_path = tmp_path / "results.xml"
    junit_path.write_text(
        '<testsuites><testsuite><testcase classname="tests.test_ac" '
        'name="test_acceptance_criterion" /></testsuite></testsuites>',
        encoding="utf-8",
    )

    result = _acceptance_criteria_test_results(
        junit_path,
        ["The criterion is met."],
        {"AC-1": ["tests/test_ac.py::test_acceptance_criterion"]},
    )

    assert result[0]["id"] == "AC-1"
    assert result[0]["status"] == "passed"
    assert result[0]["test_selectors"] == [
        "tests/test_ac.py::test_acceptance_criterion"
    ]
    assert result[0]["passed_test_count"] == 1


def test_failed_acceptance_criteria_test_blocks_verification(tmp_path):
    junit_path = tmp_path / "results.xml"
    junit_path.write_text(
        '<testsuites><testsuite><testcase classname="tests.test_ac" '
        'name="test_acceptance_criterion"><failure /></testcase></testsuite></testsuites>',
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match="did not all pass"):
        _acceptance_criteria_test_results(
            junit_path,
            ["The criterion is met."],
            {"AC-1": ["tests/test_ac.py::test_acceptance_criterion"]},
        )


def test_skipped_acceptance_criteria_test_blocks_verification(tmp_path):
    junit_path = tmp_path / "results.xml"
    junit_path.write_text(
        '<testsuites><testsuite><testcase classname="tests.test_ac" '
        'name="test_acceptance_criterion"><skipped /></testcase></testsuite>'
        "</testsuites>",
        encoding="utf-8",
    )

    with pytest.raises(RuntimeError, match="did not all pass"):
        _acceptance_criteria_test_results(
            junit_path,
            ["The criterion is met."],
            {"AC-1": ["tests/test_ac.py::test_acceptance_criterion"]},
        )


def test_ambiguous_scenario_waits_for_clarification(tmp_path, monkeypatch):
    monkeypatch.setattr(runner_module, "ARTIFACTS", tmp_path / "artifacts")
    scenario = json.loads(
        (PROJECT_ROOT / "fixtures" / "scenarios" / "ambiguous.json").read_text(
            encoding="utf-8"
        )
    )
    orchestrator = runner_module.build_default_pipeline(
        "ambiguous",
        approval_store=ApprovalStore(tmp_path / "audit" / "approvals.jsonl"),
        checkpoint_path=tmp_path / "checkpoint.json",
    )

    result = orchestrator.run(scenario)

    assert result["status"] == "awaiting_clarification"
    assert "implement_url_shortening" not in result["state"]
    assert result["context"]["acceptance_criteria"]


def test_clarified_ambiguous_scenario_requires_criteria_and_test_mappings(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(runner_module, "ARTIFACTS", tmp_path / "artifacts")
    scenario = json.loads(
        (PROJECT_ROOT / "fixtures" / "scenarios" / "ambiguous.json").read_text(
            encoding="utf-8"
        )
    )
    orchestrator = runner_module.build_default_pipeline(
        "ambiguous",
        approval_store=ApprovalStore(tmp_path / "audit" / "approvals.jsonl"),
        stop_after_stage="requirements",
        checkpoint_path=tmp_path / "checkpoint.json",
    )
    orchestrator.run(scenario)

    held = orchestrator.resume(
        context_updates={
            "requirement": "Add link expiration and expose it in stats",
            "ambiguous": False,
            "acceptance_criteria": [],
            "acceptance_criteria_tests": {},
        },
        rerun_stages=["requirements"],
    )
    assert held["status"] == "awaiting_clarification"
    assert held["context"]["missing_acceptance_criteria"] is True

    criteria_only = orchestrator.resume(
        context_updates={
            "acceptance_criteria": ["Expired links return HTTP 410."],
            "acceptance_criteria_tests": {},
        },
        rerun_stages=["requirements"],
    )
    assert criteria_only["status"] == "awaiting_clarification"
    assert criteria_only["context"]["missing_acceptance_criteria_tests"] is True

    ready = orchestrator.resume(
        context_updates={
            "acceptance_criteria_tests": {
                "AC-1": ["tests/test_shortener.py::test_reshorten_preserves_click_count"]
            }
        },
        rerun_stages=["requirements"],
    )
    assert ready["status"] == "stopped"
    assert ready["state"]["requirements"] == "passed"
    assert ready["context"]["acceptance_criteria_inferred"] is False


def test_orchestrator_completes_and_records_lineage(tmp_path):
    orch = GovernedOrchestrator(
        stages=[
            Stage("req", [], lambda ctx: {"req": "ok"}),
            Stage("impl", ["req"], lambda ctx: {"impl": "ok"}),
        ],
        audit_dir=tmp_path / "audit",
    )
    res = orch.run({"scenario": "greenfield"})
    assert res["status"] == "completed"
    assert sum(
        event["event"] == "passed" and event["stage"] != "final_exit_gate"
        for event in res["lineage"]
    ) == 2


def test_orchestrator_blocks_policy_violation(tmp_path):
    orch = GovernedOrchestrator(
        stages=[Stage("req", [], lambda ctx: {"req": "ok"})],
        audit_dir=tmp_path / "audit",
    )
    res = orch.run({"requirement": "DROP TABLE urls;"})
    assert res["status"] == "blocked_by_policy"


def test_orchestrator_halts_for_approval(tmp_path):
    orch = GovernedOrchestrator(
        stages=[Stage("release", [], lambda ctx: {"ok": True}, requires_approval=True)],
        approval_fn=lambda stage, ctx: False,
        audit_dir=tmp_path / "audit",
    )
    res = orch.run({"scenario": "brownfield"})
    assert res["status"] == "halted_for_approval"


def test_orchestrator_retries_and_rolls_back(tmp_path):
    def always_fail(ctx: dict) -> dict:
        raise RuntimeError("boom")

    orch = GovernedOrchestrator(
        stages=[Stage("impl", [], always_fail, max_retries=1)],
        audit_dir=tmp_path / "audit",
    )
    res = orch.run({"scenario": "greenfield"})
    assert res["status"] == "rolled_back"
    assert res["telemetry"]["retries"] == 1
    assert res["telemetry"]["rollbacks"] == 0


def test_brownfield_impact_uses_specific_symbol_and_dependency_evidence():
    report = _brownfield_impact(
        PROJECT_ROOT, "Add idempotency keys and release gate to existing API"
    )
    json.dumps(report)

    modules = set(report["impacted_modules"])
    assert "key" in report["analysis"]["matched_terms"]
    assert "keys" not in report["analysis"]["unmatched_terms"]
    assert "service/main.py" in modules
    assert "tests/test_shortener.py" in modules
    assert "orchestrator/graph.py" in modules
    assert "approvals/store.py" in modules
    assert "orchestrator/patching.py" not in modules
    assert "tests/test_telemetry.py" not in modules
    create_route = next(
        route for route in report["impacted_apis"] if route["path"] == "/urls"
    )
    assert create_route["method"] == "POST"
    assert "_payload_hash" in create_route["evidence"]
    assert create_route["sql_statements"]
    assert any(
        edge["importer"] == "tests.test_shortener"
        and edge["dependency"] == "service.main"
        for edge in report["dependency_edges"]
    )
    expiration_report = _brownfield_impact(
        PROJECT_ROOT, "Add link expiration and expose it in stats"
    )
    assert "tests/test_orchestrator.py" in expiration_report["impacted_modules"]
    assert any(
        edge["importer"] == "tests.test_orchestrator"
        and edge["dependency"] == "orchestrator.runner"
        and edge["imported_symbol"] == "_brownfield_impact"
        for edge in expiration_report["dependency_edges"]
    )
    assert any(
        flow["endpoint"] == "/urls/{code}/stats"
        and any(
            table["table"] == "urls" and "read" in table["operations"]
            for table in flow["database_tables"]
        )
        for flow in expiration_report["data_flows"]
    )


def test_brownfield_analysis_discovers_unconfigured_module_and_sql_flow(tmp_path):
    service = tmp_path / "service"
    tests = tmp_path / "tests"
    service.mkdir()
    tests.mkdir()
    (service / "__init__.py").write_text("", encoding="utf-8")
    (tests / "__init__.py").write_text("", encoding="utf-8")
    (service / "api.py").write_text(
        '''from fastapi import FastAPI

app = FastAPI()


@app.post("/tokens")
def create_token():
    connection.execute("INSERT INTO token_store (nonce) VALUES (?)", ("n",))


@app.get("/tokens/{token}/stats")
def token_stats():
    connection.execute("SELECT nonce FROM token_store")
''',
        encoding="utf-8",
    )
    (service / "notes.py").write_text(
        '''DESCRIPTION = "nonce stats"


def unrelated():
    return "nonce stats"
''',
        encoding="utf-8",
    )
    (tests / "test_api.py").write_text(
        '''from service.api import app


def test_nonce_is_available_in_token_stats():
    assert app
''',
        encoding="utf-8",
    )

    report = _brownfield_impact(
        tmp_path, "Persist nonce values and expose nonce stats"
    )

    assert "service/api.py" in report["impacted_modules"]
    assert "service/notes.py" not in report["impacted_modules"]
    endpoints = {
        (flow["endpoint"], flow["relationship"])
        for flow in report["data_flows"]
    }
    assert ("/tokens", "requirement_or_local_call_match") in endpoints
    assert (
        "/tokens/{token}/stats",
        "requirement_or_local_call_match",
    ) in endpoints
    assert any(
        table["table"] == "token_store" and "write" in table["operations"]
        for flow in report["data_flows"]
        for table in flow["database_tables"]
    )


def test_implemented_feature_detection_matches_workspace_expiration_support():
    existing, evidence = _implemented_feature_evidence(
        "Build URL shortener with 307 redirect and stats"
    )
    expiration_supported, expiration_evidence = _implemented_feature_evidence(
        "Add link expiration and expose it in stats", PROJECT_ROOT
    )
    source = (PROJECT_ROOT / "service" / "main.py").read_text(encoding="utf-8")

    assert existing
    assert all(item["supported"] for item in evidence)
    expiration = next(
        item
        for item in expiration_evidence
        if item["feature"] == "link_expiration"
    )
    assert expiration["supported"] == expiration_supported
    compact_source = source.replace(" ", "")
    assert expiration["supported"] == (
        "expires_at:str|None" in compact_source
        and "status_code=410" in compact_source
        and 'expires_at=rec["expires_at"]' in compact_source
    )


def test_new_feature_patch_must_declare_feature_and_touch_source_and_tests():
    valid_patch = {
        "implements": ["link_expiration"],
        "changes": [
            {"path": "service/main.py"},
            {"path": "tests/test_shortener.py"},
        ],
    }
    _validate_patch_coverage(valid_patch, ["link_expiration"])

    with pytest.raises(ValueError, match="declare"):
        _validate_patch_coverage({"changes": valid_patch["changes"]}, ["link_expiration"])
    with pytest.raises(ValueError, match="mapped test"):
        _validate_patch_coverage(
            {
                "implements": ["link_expiration"],
                "changes": [{"path": "service/main.py"}],
            },
            ["link_expiration"],
        )


def test_approval_store_persists_actor_reason_and_correlation(tmp_path):
    audit_path = tmp_path / "audit" / "approvals.jsonl"
    store = ApprovalStore(audit_path)

    record = store.record(
        "release",
        "CLI --approve flag",
        True,
        "correlation-123",
        "command-line operator",
    )
    persisted = json.loads(audit_path.read_text(encoding="utf-8").strip())

    assert record.approver == "command-line operator"
    assert persisted["stage"] == "release"
    assert persisted["approved"] is True
    assert persisted["reason"] == "CLI --approve flag"
    assert persisted["correlation_id"] == "correlation-123"
    assert persisted["decided_at"] == record.decided_at


def test_metrics_exclude_human_holds_from_terminal_success_rate(tmp_path):
    audit_dir = tmp_path / "audit"
    held = GovernedOrchestrator(
        stages=[
            Stage("release", [], lambda ctx: {"released": True}, requires_approval=True)
        ],
        audit_dir=audit_dir,
    ).run({})
    assert held["status"] == "halted_for_approval"
    assert held["metrics"]["success_rate_denominator"] == 0
    assert json.loads(
        (audit_dir / "metrics.json").read_text(encoding="utf-8")
    )["e2e_latency_samples_ms"] == []

    completed = GovernedOrchestrator(
        stages=[Stage("work", [], lambda ctx: {"done": True})],
        audit_dir=audit_dir,
    ).run({})
    assert completed["metrics"]["success_rate"] == 1.0
    assert completed["metrics"]["success_rate_denominator"] == 1

    failed = GovernedOrchestrator(
        stages=[Stage("work", [], lambda ctx: {})],
        audit_dir=audit_dir,
    ).run({"requirement": "DROP TABLE urls"})
    assert failed["status"] == "blocked_by_policy"
    assert failed["metrics"]["success_rate"] == 0.5
    assert failed["metrics"]["success_rate_denominator"] == 2
    assert len(
        json.loads((audit_dir / "metrics.json").read_text(encoding="utf-8"))[
            "e2e_latency_samples_ms"
        ]
    ) == 2


def test_metrics_upgrade_preserves_pre_v2_data_separately(tmp_path):
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()
    old_metrics = {
        "total_runs": 4,
        "successful_runs": 2,
        "failed_runs": 1,
        "halted_for_approval_runs": 1,
        "success_rate": 2 / 3,
        "e2e_latency_samples_ms": [1.0, 2.0, 3.0, 4.0],
    }
    (audit_dir / "metrics.json").write_text(
        json.dumps(old_metrics), encoding="utf-8"
    )

    result = GovernedOrchestrator(
        stages=[Stage("work", [], lambda ctx: {"done": True})],
        audit_dir=audit_dir,
    ).run({})
    migrated = json.loads((audit_dir / "metrics.json").read_text(encoding="utf-8"))

    assert result["metrics"]["success_rate"] == 1.0
    assert result["metrics"]["success_rate_denominator"] == 1
    assert migrated["schema_version"] == 2
    assert migrated["legacy_metrics"] == old_metrics


def test_orchestrator_does_not_retry_unexpected_errors(tmp_path):
    def fail_with_value_error(ctx: dict) -> dict:
        raise ValueError("invalid input")

    orch = GovernedOrchestrator(
        stages=[Stage("impl", [], fail_with_value_error, max_retries=1)],
        audit_dir=tmp_path / "audit",
    )

    try:
        orch.run({"scenario": "greenfield"})
    except ValueError as exc:
        assert str(exc) == "invalid input"
    else:
        raise AssertionError("ValueError should propagate without retries")


def test_cycle_and_unknown_dependencies_fail_immediately():
    try:
        GovernedOrchestrator(
            stages=[
                Stage("a", ["b"], lambda ctx: {}),
                Stage("b", ["a"], lambda ctx: {}),
            ]
        )
    except ValueError as exc:
        assert "cycle" in str(exc).lower()
    else:
        raise AssertionError("Cycle should be rejected")

    try:
        GovernedOrchestrator(stages=[Stage("a", ["missing"], lambda ctx: {})])
    except ValueError as exc:
        assert "unknown dependency" in str(exc).lower()
    else:
        raise AssertionError("Unknown dependency should be rejected")


def test_independent_stages_run_in_parallel_and_join_waits(tmp_path):
    overlap = []
    lock = threading.Lock()

    def branch(name: str):
        def handler(ctx):
            with lock:
                overlap.append(name)
            time.sleep(0.05)
            return {name: True}
        return handler

    orch = GovernedOrchestrator(
        stages=[
            Stage("left", [], branch("left")),
            Stage("right", [], branch("right")),
            Stage("join", ["left", "right"], lambda ctx: {"joined": ctx["left"] and ctx["right"]}),
        ],
        audit_dir=tmp_path / "audit",
    )
    result = orch.run({"scenario": "greenfield"})
    assert result["status"] == "completed"
    assert overlap == ["left", "right"] or overlap == ["right", "left"]
    assert result["context"]["joined"] is True


def test_fallback_triggers_after_retries(tmp_path):
    def fail(ctx):
        raise RuntimeError("primary failed")

    def fallback(ctx, error):
        time.sleep(0.01)
        return {"fallback": str(error)}

    orch = GovernedOrchestrator(
        stages=[Stage("impl", [], fail, max_retries=1, fallback_handler=fallback)],
        audit_dir=tmp_path / "audit",
    )
    result = orch.run({"scenario": "greenfield"})
    assert result["status"] == "completed"
    assert result["context"]["fallback"] == "primary failed"
    assert result["telemetry"]["retries"] == 1
    assert result["metrics"]["mttr_ms"] > 0


def test_replan_event_is_recorded(tmp_path):
    orch = GovernedOrchestrator(
        stages=[
            Stage("requirements", [], lambda ctx: {"needs_replan": True}),
            Stage("implement", ["requirements"], lambda ctx: {"implemented": True}),
        ],
        audit_dir=tmp_path / "audit",
    )
    result = orch.run({"scenario": "ambiguous", "ambiguous": True})
    assert any(event["event"] == "replan" for event in result["lineage"])


def test_replan_inserts_requirement_specific_stages(tmp_path):
    def replan(ctx, current_stages):
        requirements = next(stage for stage in current_stages if stage.name == "requirements")
        task_name = f"implement_{ctx['feature']}"
        return [
            requirements,
            Stage(task_name, ["requirements"], lambda context: {"implemented": True}),
        ]

    orch = GovernedOrchestrator(
        stages=[
            Stage(
                "requirements",
                [],
                lambda ctx: {"feature": "analytics", "needs_replan": True},
            )
        ],
        replan_fn=replan,
        audit_dir=tmp_path / "audit",
    )
    result = orch.run({"scenario": "greenfield"})
    assert result["status"] == "completed"
    assert result["state"]["implement_analytics"] == "passed"
    replan_event = next(event for event in result["lineage"] if event["event"] == "replan")
    assert replan_event["applied"] is True


def test_release_requires_approval_by_default(tmp_path):
    orch = GovernedOrchestrator(
        stages=[Stage("release", [], lambda ctx: {"released": True}, requires_approval=True)],
        audit_dir=tmp_path / "audit",
    )
    result = orch.run({"scenario": "greenfield"})
    assert result["status"] == "halted_for_approval"
    approval_event = next(
        event for event in result["lineage"] if event["event"] == "approval_decision"
    )
    assert approval_event["approved"] is False
    assert approval_event["correlation_id"]
    audit_path = next((tmp_path / "audit").glob("*.jsonl"))
    persisted = [
        json.loads(line)
        for line in audit_path.read_text(encoding="utf-8").splitlines()
    ]
    persisted_decision = next(
        event for event in persisted if event.get("event") == "approval_decision"
    )
    assert persisted_decision["correlation_id"] == approval_event["correlation_id"]


def test_approval_decision_is_written_to_durable_lineage(tmp_path):
    orch = GovernedOrchestrator(
        stages=[
            Stage("release", [], lambda ctx: {"released": True}, requires_approval=True)
        ],
        approval_fn=lambda stage, ctx: True,
        audit_dir=tmp_path / "audit",
    )

    result = orch.run({"scenario": "greenfield"})
    audit_path = next((tmp_path / "audit").glob("*.jsonl"))
    events = [
        json.loads(line)
        for line in audit_path.read_text(encoding="utf-8").splitlines()
    ]
    decision = next(event for event in events if event["event"] == "approval_decision")

    assert result["status"] == "completed"
    assert decision["approved"] is True
    assert decision["approver"] == "operator"
    assert decision["reason"] == "Approval callback accepted"


def test_structured_security_and_verification_gates():
    assert not policy_guardrail_gate({"target_url": "http://127.0.0.1/admin"})[0]
    assert not policy_guardrail_gate({"custom_alias": "health"})[0]
    assert not policy_guardrail_gate({"tests_run": True, "test_exit_code": 1})[0]
    assert not policy_guardrail_gate({"lint_run": True, "lint_exit_code": 1})[0]


def test_stop_checkpoint_can_resume(tmp_path):
    checkpoint = tmp_path / "checkpoint.json"
    orch = GovernedOrchestrator(
        stages=[
            Stage("first", [], lambda ctx: {"first": True}),
            Stage("second", ["first"], lambda ctx: {"second": True}),
        ],
        checkpoint_path=checkpoint,
        audit_dir=tmp_path / "audit",
        stop_after_stage="first",
    )
    stopped = orch.run({"scenario": "greenfield"})
    assert stopped["status"] == "stopped"
    checkpoint_data = json.loads(checkpoint.read_text(encoding="utf-8"))
    assert checkpoint_data["state"]["first"] == "passed"
    resumed = orch.resume()
    assert resumed["status"] == "completed"
    assert resumed["context"]["second"] is True


def test_downstream_failure_rolls_back_artifact_snapshot(tmp_path):
    artifact = tmp_path / "generated.json"
    artifact.write_text("before", encoding="utf-8")
    backup = tmp_path / "generated.json.bak"

    def implement(ctx):
        backup.write_text(artifact.read_text(encoding="utf-8"), encoding="utf-8")
        artifact.write_text("after", encoding="utf-8")
        return {
            "artifact": str(artifact),
            "backup": str(backup),
            "artifact_preexisting": True,
        }

    def rollback(ctx):
        target = tmp_path / "generated.json"
        saved = tmp_path / "generated.json.bak"
        target.write_text(saved.read_text(encoding="utf-8"), encoding="utf-8")
        saved.unlink()
        time.sleep(0.01)
        return {"artifact_restored": True}

    def fail(ctx):
        raise RuntimeError("verification failed")

    orch = GovernedOrchestrator(
        stages=[
            Stage("implement", [], implement, rollback_handler=rollback),
            Stage("verify", ["implement"], fail, max_retries=0),
        ],
        audit_dir=tmp_path / "audit",
    )
    result = orch.run({"scenario": "greenfield"})
    assert result["status"] == "rolled_back"
    assert result["metrics"]["mttr_ms"] > 0
    assert artifact.read_text(encoding="utf-8") == "before"
    assert not backup.exists()


def test_parallel_failure_rolls_back_successful_sibling_stage(tmp_path):
    state = {"source_changed": False, "restored": False}

    def implement(ctx):
        state["source_changed"] = True
        return {"source_changed": True}

    def rollback(ctx):
        state["source_changed"] = False
        state["restored"] = True
        return {"source_restored": True}

    def fail(ctx):
        raise RuntimeError("parallel verification failed")

    result = GovernedOrchestrator(
        stages=[
            Stage("implement", [], implement, rollback_handler=rollback),
            Stage("verify", [], fail, max_retries=0),
        ],
        audit_dir=tmp_path / "audit",
    ).run({})

    assert result["status"] == "rolled_back"
    assert result["state"] == {
        "implement": "rolled_back",
        "verify": "rolled_back",
    }
    assert result["telemetry"]["rollbacks"] == 1
    assert state == {"source_changed": False, "restored": True}


def test_recovery_metric_is_preserved_when_resuming(tmp_path):
    checkpoint = tmp_path / "checkpoint.json"

    def fail(ctx):
        raise RuntimeError("recoverable failure")

    def fallback(ctx, error):
        time.sleep(0.01)
        return {"recovered": True}

    orch = GovernedOrchestrator(
        stages=[
            Stage(
                "recoverable",
                [],
                fail,
                max_retries=0,
                fallback_handler=fallback,
            ),
            Stage("finish", ["recoverable"], lambda ctx: {"finished": True}),
        ],
        checkpoint_path=checkpoint,
        audit_dir=tmp_path / "audit",
        stop_after_stage="recoverable",
    )

    stopped = orch.run({"scenario": "greenfield"})
    assert stopped["status"] == "stopped"
    assert stopped["metrics"]["mttr_ms"] == 0

    resumed = orch.resume()
    assert resumed["status"] == "completed"
    assert resumed["metrics"]["mttr_ms"] > 0
