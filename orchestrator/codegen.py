from pathlib import Path


def generate_implementation_patch(
    requirement: str, project_root: Path
) -> dict | None:
    lowered = requirement.lower()
    if not any(term in lowered for term in ("expiration", "expires", "expire", "ttl")):
        return None

    service_path = project_root / "service" / "main.py"
    test_path = project_root / "tests" / "test_shortener.py"
    service_source = service_path.read_text(encoding="utf-8")
    test_source = test_path.read_text(encoding="utf-8")
    compact_source = service_source.replace(" ", "")
    if (
        "expires_at" in service_source
        and "status_code=410" in compact_source
        and 'expires_at=rec["expires_at"]' in compact_source
    ):
        return None
    original_service = service_source
    original_tests = test_source

    def replace_once(
        path: str,
        source: str,
        before: str,
        after: str,
        expected_count: int = 1,
    ) -> str:
        if not before or source.count(before) != expected_count:
            raise ValueError(
                f"Built-in patch expected {expected_count} source anchor(s) in {path}"
            )
        return source.replace(before, after, expected_count)

    before = "created_at TEXT NOT NULL"
    after = "created_at TEXT NOT NULL,\n                expires_at TEXT"
    service_source = replace_once(
        "service/main.py", service_source, before, after
    )

    before = """        connection.execute(
            \"\"\"
            CREATE TABLE IF NOT EXISTS idempotency (
"""
    after = """        columns = {
            row[\"name\"]
            for row in connection.execute(\"PRAGMA table_info(urls)\").fetchall()
        }
        if \"expires_at\" not in columns:
            connection.execute(\"ALTER TABLE urls ADD COLUMN expires_at TEXT\")
        connection.execute(
            \"\"\"
            CREATE TABLE IF NOT EXISTS idempotency (
"""
    service_source = replace_once(
        "service/main.py", service_source, before, after
    )

    before = """        for row in connection.execute(\"SELECT code, target_url, clicks, created_at FROM urls\").fetchall():
            URLS[row[\"code\"]] = {
                \"target_url\": row[\"target_url\"],
                \"clicks\": row[\"clicks\"],
                \"created_at\": row[\"created_at\"],
            }
"""
    after = """        for row in connection.execute(
            \"SELECT code, target_url, clicks, created_at, expires_at FROM urls\"
        ).fetchall():
            URLS[row[\"code\"]] = {
                \"target_url\": row[\"target_url\"],
                \"clicks\": row[\"clicks\"],
                \"created_at\": row[\"created_at\"],
                \"expires_at\": row[\"expires_at\"],
            }
"""
    service_source = replace_once(
        "service/main.py", service_source, before, after
    )

    before = """class CreateURLRequest(BaseModel):
    target_url: HttpUrl
    custom_alias: str | None = None
"""
    after = """class CreateURLRequest(BaseModel):
    target_url: HttpUrl
    custom_alias: str | None = None
    expires_at: datetime | None = None

    @field_validator(\"expires_at\")
    @classmethod
    def validate_expiration(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(\"expires_at must include a timezone\")
        value = value.astimezone(UTC)
        if value <= datetime.now(UTC):
            raise ValueError(\"expires_at must be in the future\")
        return value
"""
    service_source = replace_once(
        "service/main.py", service_source, before, after
    )

    before = """class URLStatsResponse(BaseModel):
    code: str
    target_url: str
    clicks: int
    created_at: str
"""
    after = """class URLStatsResponse(BaseModel):
    code: str
    target_url: str
    clicks: int
    created_at: str
    expires_at: str | None
"""
    service_source = replace_once(
        "service/main.py", service_source, before, after
    )

    before = """    canonical = f\"{req.target_url!s}|{req.custom_alias or ''}\"
"""
    after = """    expiration = req.expires_at.isoformat() if req.expires_at else \"\"
    canonical = f\"{req.target_url!s}|{req.custom_alias or ''}|{expiration}\"
"""
    service_source = replace_once(
        "service/main.py", service_source, before, after
    )

    before = """    target = str(req.target_url)
    payload_hash = _payload_hash(req)
"""
    after = """    target = str(req.target_url)
    expires_at = req.expires_at.isoformat() if req.expires_at else None
    payload_hash = _payload_hash(req)
"""
    service_source = replace_once(
        "service/main.py", service_source, before, after
    )

    before = """            \"SELECT target_url, clicks, created_at FROM urls WHERE code = ?\", (code,)
"""
    after = """            \"SELECT target_url, clicks, created_at, expires_at FROM urls WHERE code = ?\",
            (code,),
"""
    service_source = replace_once(
        "service/main.py", service_source, before, after, expected_count=2
    )

    before = """                    \"INSERT INTO urls(code, target_url, clicks, created_at) VALUES (?, ?, 0, ?)\",
                    (code, target, rec[\"created_at\"]),
"""
    after = """                    \"INSERT INTO urls(code, target_url, clicks, created_at, expires_at) VALUES (?, ?, 0, ?, ?)\",
                    (code, target, rec[\"created_at\"], expires_at),
"""
    service_source = replace_once(
        "service/main.py", service_source, before, after, expected_count=2
    )

    before = """                rec = {
                    \"target_url\": target,
                    \"clicks\": 0,
                    \"created_at\": datetime.now(UTC).isoformat(),
                }
"""
    after = """                rec = {
                    \"target_url\": target,
                    \"clicks\": 0,
                    \"created_at\": datetime.now(UTC).isoformat(),
                    \"expires_at\": expires_at,
                }
"""
    service_source = replace_once(
        "service/main.py", service_source, before, after, expected_count=2
    )

    before = """                if existing[\"target_url\"] != target:
                    raise HTTPException(status_code=409, detail=\"Alias already in use\")
                rec = dict(existing)
"""
    after = """                if existing[\"target_url\"] != target:
                    raise HTTPException(status_code=409, detail=\"Alias already in use\")
                if existing[\"expires_at\"] != expires_at:
                    raise HTTPException(
                        status_code=409,
                        detail=\"URL already exists with a different expiration\",
                    )
                rec = dict(existing)
"""
    service_source = replace_once(
        "service/main.py", service_source, before, after
    )

    before = """            \"SELECT target_url, clicks FROM urls WHERE code = ?\", (code,)
"""
    after = """            \"SELECT target_url, clicks, expires_at FROM urls WHERE code = ?\",
            (code,),
"""
    service_source = replace_once(
        "service/main.py", service_source, before, after
    )

    before = """        if not rec:
            raise HTTPException(status_code=404, detail=\"Not Found\")
        connection.execute(
            \"UPDATE urls SET clicks = clicks + 1 WHERE code = ?\", (code,)
"""
    after = """        if not rec:
            raise HTTPException(status_code=404, detail=\"Not Found\")
        if rec[\"expires_at\"] and datetime.fromisoformat(
            rec[\"expires_at\"]
        ) <= datetime.now(UTC):
            raise HTTPException(status_code=410, detail=\"Link has expired\")
        connection.execute(
            \"UPDATE urls SET clicks = clicks + 1 WHERE code = ?\", (code,)
"""
    service_source = replace_once(
        "service/main.py", service_source, before, after
    )

    before = """    URLS.setdefault(code, {\"target_url\": rec[\"target_url\"], \"clicks\": 0, \"created_at\": \"\"})
"""
    after = """    URLS.setdefault(
        code,
        {
            \"target_url\": rec[\"target_url\"],
            \"clicks\": 0,
            \"created_at\": \"\",
            \"expires_at\": rec[\"expires_at\"],
        },
    )
"""
    service_source = replace_once(
        "service/main.py", service_source, before, after
    )

    before = """    return URLStatsResponse(code=code, target_url=rec[\"target_url\"], clicks=rec[\"clicks\"], created_at=rec[\"created_at\"])
"""
    after = """    return URLStatsResponse(
        code=code,
        target_url=rec[\"target_url\"],
        clicks=rec[\"clicks\"],
        created_at=rec[\"created_at\"],
        expires_at=rec[\"expires_at\"],
    )
"""
    service_source = replace_once(
        "service/main.py", service_source, before, after
    )

    before = """def test_ssrf_targets_are_rejected() -> None:
"""
    after = """def test_link_expiration_is_available_in_stats() -> None:
    from datetime import UTC, datetime, timedelta

    expires_at = datetime.now(UTC) + timedelta(days=1)
    created = client.post(
        \"/urls\",
        json={
            \"target_url\": \"https://example.com/expiring\",
            \"custom_alias\": \"exp1\",
            \"expires_at\": expires_at.isoformat(),
        },
    )
    assert created.status_code == 201

    stats_response = client.get(\"/urls/exp1/stats\")
    assert stats_response.status_code == 200
    assert stats_response.json()[\"expires_at\"] == expires_at.isoformat()


def test_expired_link_returns_gone_without_counting_a_click() -> None:
    import sqlite3
    from datetime import UTC, datetime, timedelta

    from service.main import DB_PATH

    created = client.post(
        \"/urls\",
        json={
            \"target_url\": \"https://example.com/expired\",
            \"custom_alias\": \"exp2\",
            \"expires_at\": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
        },
    )
    assert created.status_code == 201
    expired_at = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    with sqlite3.connect(DB_PATH) as connection:
        connection.execute(
            \"UPDATE urls SET expires_at = ? WHERE code = ?\",
            (expired_at, \"exp2\"),
        )

    assert client.get(\"/r/exp2\").status_code == 410
    assert client.get(\"/urls/exp2/stats\").json()[\"clicks\"] == 0


def test_expiration_requires_a_future_timezone_aware_timestamp() -> None:
    from datetime import UTC, datetime, timedelta

    naive = (datetime.now() + timedelta(days=1)).isoformat()
    past = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()

    for expires_at in (naive, past):
        response = client.post(
            \"/urls\",
            json={
                \"target_url\": \"https://example.com/invalid-expiration\",
                \"custom_alias\": \"exp3\",
                \"expires_at\": expires_at,
            },
        )
        assert response.status_code == 422


def test_ssrf_targets_are_rejected() -> None:
"""
    test_source = replace_once(
        "tests/test_shortener.py", test_source, before, after
    )

    return {
        "implements": ["link_expiration"],
        "changes": [
            {
                "path": "service/main.py",
                "before": original_service,
                "after": service_source,
            },
            {
                "path": "tests/test_shortener.py",
                "before": original_tests,
                "after": test_source,
            },
        ],
    }
