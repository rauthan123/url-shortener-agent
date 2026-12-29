import base64
import json

from fastapi.testclient import TestClient

from service import main
from service.main import app, reset_storage

client = TestClient(app)


def setup_function() -> None:
    reset_storage()


def test_root_serves_the_shortener_ui() -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "Shorten your link" in response.text
    assert 'href="/artifacts"' not in response.text


def test_duplicate_custom_alias_returns_409() -> None:
    payload = {"target_url": "https://example.com", "custom_alias": "ex1"}
    first = client.post("/urls", json=payload)
    assert first.status_code == 201
    assert first.json()["short_url"] == "http://testserver/r/ex1"

    duplicate = client.post("/urls", json=payload)
    assert duplicate.status_code == 409


def test_unknown_code_returns_404_on_redirect_and_stats() -> None:
    assert client.get("/r/missing").status_code == 404
    assert client.get("/urls/missing/stats").status_code == 404


def test_invalid_target_url_returns_422() -> None:
    response = client.post(
        "/urls", json={"target_url": "not-a-valid-url", "custom_alias": "bad"}
    )
    assert response.status_code == 422


def test_reshorten_preserves_click_count() -> None:
    created = client.post(
        "/urls",
        json={"target_url": "https://example.com/preserved"},
    )
    assert created.status_code == 201
    code = created.json()["code"]
    redirected = client.get(f"/r/{code}", follow_redirects=False)
    assert redirected.status_code == 307
    assert redirected.headers["location"] == "https://example.com/preserved"
    reshorted = client.post(
        "/urls",
        json={"target_url": "https://example.com/preserved"},
    )
    assert reshorted.status_code == 201
    stats_response = client.get(f"/urls/{code}/stats")
    assert stats_response.status_code == 200
    assert stats_response.json()["clicks"] == 1


def test_alias_validation_and_reserved_names() -> None:
    assert client.post(
        "/urls", json={"target_url": "https://example.com", "custom_alias": "a/b"}
    ).status_code == 422
    assert client.post(
        "/urls", json={"target_url": "https://example.com", "custom_alias": "health"}
    ).status_code == 422


def test_idempotency_replay_and_mismatch() -> None:
    replay = client.post(
        "/urls",
        json={"target_url": "https://example.com/same", "custom_alias": "idem1"},
        headers={"Idempotency-Key": "idem-key-1"},
    )
    assert replay.status_code == 201
    repeated = client.post(
        "/urls",
        json={"target_url": "https://example.com/same", "custom_alias": "idem1"},
        headers={"Idempotency-Key": "idem-key-1"},
    )
    assert repeated.status_code == 201
    assert repeated.json()["code"] == replay.json()["code"]
    mismatch = client.post(
        "/urls",
        json={"target_url": "https://example.net/different", "custom_alias": "idem2"},
        headers={"Idempotency-Key": "idem-key-1"},
    )
    assert mismatch.status_code == 409


def test_ssrf_targets_are_rejected() -> None:
    for target in (
        "http://127.0.0.1/admin",
        "http://localhost:8000",
        "http://169.254.169.254/latest/meta-data",
        "http://10.0.0.1/private",
        "http://[::1]/",
    ):
        response = client.post("/urls", json={"target_url": target})
        assert response.status_code == 422


def test_artifact_viewer_is_disabled_unless_enabled(monkeypatch) -> None:
    monkeypatch.delenv("ARTIFACT_VIEWER_ENABLED", raising=False)

    assert client.get("/artifacts").status_code == 404
    assert client.get("/api/artifacts").status_code == 404


def test_artifact_browser_lists_artifacts_and_formats_handoffs(tmp_path, monkeypatch) -> None:
    artifact_root = tmp_path / "artifacts"
    audit_dir = artifact_root / "audit"
    workspace_dir = artifact_root / "workspaces" / "run" / "project"
    audit_dir.mkdir(parents=True)
    workspace_dir.mkdir(parents=True)
    (artifact_root / "greenfield-requirements.json").write_text(
        json.dumps({"scenario": "greenfield", "acceptance_criteria": ["AC-1"]}),
        encoding="utf-8",
    )
    (audit_dir / "run.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "stage": "requirements",
                        "event": "running",
                        "inputs": {"request": "shorten a link"},
                    }
                ),
                json.dumps(
                    {
                        "stage": "requirements",
                        "event": "passed",
                        "outputs": {"requirements": ["AC-1"]},
                    }
                ),
            ]
        ),
        encoding="utf-8",
    )
    (workspace_dir / "source.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(main, "ARTIFACTS_DIR", artifact_root)
    monkeypatch.setenv("ARTIFACT_VIEWER_ENABLED", "true")

    response = client.get("/api/artifacts")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    payload = response.json()
    assert payload["count"] == 2
    assert {item["path"] for item in payload["artifacts"]} == {
        "greenfield-requirements.json",
        "audit/run.jsonl",
    }
    assert client.get("/artifacts").status_code == 200

    log = next(item for item in payload["artifacts"] if item["path"] == "audit/run.jsonl")
    detail_response = client.get(f"/api/artifacts/{log['id']}")
    assert detail_response.headers["cache-control"] == "no-store"
    detail = detail_response.json()
    assert detail["content"][1]["handoff"] is True
    assert "merged into the shared run context" in detail["content"][1]["summary"]
    assert detail["content"][1]["data"]["outputs"] == {"requirements": ["AC-1"]}


def test_artifact_browser_rejects_path_traversal(tmp_path, monkeypatch) -> None:
    artifact_root = tmp_path / "artifacts"
    artifact_root.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text('{"secret": true}', encoding="utf-8")
    monkeypatch.setattr(main, "ARTIFACTS_DIR", artifact_root)
    monkeypatch.setenv("ARTIFACT_VIEWER_ENABLED", "true")
    traversal_id = base64.urlsafe_b64encode(b"../outside.json").decode("ascii").rstrip("=")

    response = client.get(f"/api/artifacts/{traversal_id}")

    assert response.status_code == 404
