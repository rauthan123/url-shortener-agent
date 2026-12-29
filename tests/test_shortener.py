from fastapi.testclient import TestClient

from service.main import URLS, app

client = TestClient(app)


def setup_function() -> None:
    URLS.clear()


def test_root_serves_the_shortener_ui() -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "Shorten your link" in response.text


def test_duplicate_custom_alias_returns_409() -> None:
    payload = {"target_url": "https://example.com", "custom_alias": "ex"}
    first = client.post("/urls", json=payload)
    assert first.status_code == 201
    assert first.json()["short_url"] == "http://testserver/r/ex"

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
