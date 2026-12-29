from orchestrator.telemetry import RunTelemetry


def test_telemetry_includes_elapsed_time_from_before_resume():
    telemetry = RunTelemetry(
        retries=2,
        rollbacks=1,
        prior_elapsed_ms=125,
        started_at=100,
        ended_at=100.25,
    )

    assert telemetry.to_dict() == {
        "retries": 2,
        "rollbacks": 1,
        "e2e_latency_ms": 375.0,
        "mttr_samples_ms": [],
    }
