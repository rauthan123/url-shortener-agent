from orchestrator.graph import GovernedOrchestrator, Stage


def test_orchestrator_completes_and_records_lineage():
    orch = GovernedOrchestrator(
        stages=[
            Stage("req", [], lambda ctx: {"req": "ok"}),
            Stage("impl", ["req"], lambda ctx: {"impl": "ok"}),
        ]
    )
    res = orch.run({"scenario": "greenfield"})
    assert res["status"] == "completed"
    assert len(res["lineage"]) == 2


def test_orchestrator_blocks_policy_violation():
    orch = GovernedOrchestrator(stages=[Stage("req", [], lambda ctx: {"req": "ok"})])
    res = orch.run({"requirement": "DROP TABLE urls;"})
    assert res["status"] == "blocked_by_policy"


def test_orchestrator_halts_for_approval():
    orch = GovernedOrchestrator(
        stages=[Stage("release", [], lambda ctx: {"ok": True}, requires_approval=True)],
        approval_fn=lambda stage, ctx: False,
    )
    res = orch.run({"scenario": "brownfield"})
    assert res["status"] == "halted_for_approval"


def test_orchestrator_retries_and_rolls_back():
    def always_fail(ctx: dict) -> dict:
        raise RuntimeError("boom")

    orch = GovernedOrchestrator(
        stages=[Stage("impl", [], always_fail, max_retries=1)],
    )
    res = orch.run({"scenario": "greenfield"})
    assert res["status"] == "rolled_back"
    assert res["telemetry"]["retries"] == 2
    assert res["telemetry"]["rollbacks"] == 1


def test_orchestrator_does_not_retry_unexpected_errors():
    def fail_with_value_error(ctx: dict) -> dict:
        raise ValueError("invalid input")

    orch = GovernedOrchestrator(
        stages=[Stage("impl", [], fail_with_value_error, max_retries=1)],
    )

    try:
        orch.run({"scenario": "greenfield"})
    except ValueError as exc:
        assert str(exc) == "invalid input"
    else:
        raise AssertionError("ValueError should propagate without retries")
