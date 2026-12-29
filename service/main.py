import base64
import binascii
import hashlib
import ipaddress
import json
import os
import re
import socket
import sqlite3
import threading
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, HttpUrl, field_validator

app = FastAPI(title="URL Shortener", version="0.1.0")

STATIC_DIR = Path(__file__).resolve().parent / "static"
ARTIFACTS_DIR = Path(__file__).resolve().parent.parent / "artifacts"
MAX_ARTIFACT_SIZE = 5 * 1024 * 1024
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

URLS: dict[str, dict] = {}
IDEMPOTENCY: dict[str, dict] = {}

DB_PATH = os.getenv("URL_SHORTENER_DB", str(Path(__file__).resolve().parent.parent / "url_shortener.db"))
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL")
ALIAS_PATTERN = re.compile(r"^[A-Za-z0-9_-]{3,32}$")
RESERVED_ALIASES = {"health", "docs", "urls", "r", "openapi", "redoc"}

_db_lock = threading.Lock()


RATE_LIMIT_PER_MINUTE = int(os.getenv("RATE_LIMIT_PER_MINUTE", "120"))
_rate_windows: dict[str, list[float]] = {}


@app.middleware("http")
async def rate_limit(request: Request, call_next):
    if request.url.path.startswith("/static"):
        return await call_next(request)
    key = request.client.host if request.client else "unknown"
    now = time.monotonic()
    window = [stamp for stamp in _rate_windows.get(key, []) if now - stamp < 60]
    if len(window) >= RATE_LIMIT_PER_MINUTE:
        raise HTTPException(status_code=429, detail="Rate limit exceeded")
    window.append(now)
    _rate_windows[key] = window
    return await call_next(request)


def _connect() -> sqlite3.Connection:
    connection = sqlite3.connect(DB_PATH, check_same_thread=False)
    connection.row_factory = sqlite3.Row
    return connection


def _initialize_storage() -> None:
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    with _db_lock, closing(_connect()) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS urls (
                code TEXT PRIMARY KEY,
                target_url TEXT NOT NULL,
                clicks INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS idempotency (
                key TEXT PRIMARY KEY,
                payload_hash TEXT NOT NULL,
                code TEXT NOT NULL,
                target_url TEXT NOT NULL,
                custom_alias TEXT,
                FOREIGN KEY(code) REFERENCES urls(code)
            )
            """
        )
        connection.commit()
        URLS.clear()
        for row in connection.execute("SELECT code, target_url, clicks, created_at FROM urls").fetchall():
            URLS[row["code"]] = {
                "target_url": row["target_url"],
                "clicks": row["clicks"],
                "created_at": row["created_at"],
            }
        IDEMPOTENCY.clear()
        for row in connection.execute(
            "SELECT key, payload_hash, code, target_url, custom_alias FROM idempotency"
        ).fetchall():
            IDEMPOTENCY[row["key"]] = dict(row)


_initialize_storage()


def reset_storage() -> None:
    with _db_lock, closing(_connect()) as connection:
        connection.execute("DELETE FROM idempotency")
        connection.execute("DELETE FROM urls")
        connection.commit()
    URLS.clear()
    IDEMPOTENCY.clear()


def _is_private_target(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        addresses = {ipaddress.ip_address(host)}
    except ValueError:
        try:
            addresses = {
                ipaddress.ip_address(result[4][0])
                for result in socket.getaddrinfo(host, None)
            }
        except socket.gaierror:
            return True
    blocked = (
        ipaddress.ip_address("127.0.0.1"),
        ipaddress.ip_address("::1"),
        ipaddress.ip_address("169.254.169.254"),
    )
    for address in addresses:
        if address in blocked or address.is_private or address.is_loopback or address.is_link_local:
            return True
    return False


class CreateURLRequest(BaseModel):
    target_url: HttpUrl
    custom_alias: str | None = None

    @field_validator("custom_alias")
    @classmethod
    def validate_alias(cls, value: str | None) -> str | None:
        if value is None:
            return value
        if not ALIAS_PATTERN.fullmatch(value):
            raise ValueError("custom_alias must be 3-32 characters using letters, digits, underscores, or hyphens")
        if value.lower() in RESERVED_ALIASES:
            raise ValueError("custom_alias is reserved")
        return value

    @field_validator("target_url")
    @classmethod
    def validate_target(cls, value: HttpUrl) -> HttpUrl:
        host = value.host
        if not host or _is_private_target(host):
            raise ValueError("target_url must not point to a local or private network")
        return value


class CreateURLResponse(BaseModel):
    code: str
    short_url: str
    target_url: str


class URLStatsResponse(BaseModel):
    code: str
    target_url: str
    clicks: int
    created_at: str


def _make_code(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()[:8]


def _payload_hash(req: CreateURLRequest) -> str:
    canonical = f"{req.target_url!s}|{req.custom_alias or ''}"
    return hashlib.sha256(canonical.encode()).hexdigest()


def _base_url(request: Request) -> str:
    return (PUBLIC_BASE_URL or str(request.base_url)).rstrip("/")


def _artifact_viewer_enabled() -> bool:
    return os.getenv("ARTIFACT_VIEWER_ENABLED", "").lower() in {"1", "true", "yes", "on"}


def _require_artifact_viewer() -> None:
    if not _artifact_viewer_enabled():
        raise HTTPException(status_code=404, detail="Artifact viewer is disabled")


def _artifact_kind(name: str) -> str | None:
    if name.endswith(".jsonl"):
        return "jsonl"
    if name.endswith(".json.bak"):
        return "backup"
    if name.endswith(".json"):
        return "json"
    if name.endswith(".diff"):
        return "diff"
    return None


def _artifact_category(relative_path: str) -> str:
    if relative_path.startswith("audit/"):
        return "Audit and handovers"
    if relative_path.startswith("generated/"):
        return "Implementation outputs"
    if relative_path == "scenario-evidence.json":
        return "Scenario verification"
    name = relative_path.rsplit("/", 1)[-1]
    if name.startswith("task-plan-") or name in {
        "ambiguous.json",
        "brownfield.json",
        "greenfield.json",
    }:
        return "Legacy snapshots"
    return "Scenario outputs"


def _artifact_description(relative_path: str) -> str:
    name = relative_path.rsplit("/", 1)[-1]
    if name.endswith(".jsonl"):
        if name == "approvals.jsonl":
            return "Append-only approval decisions, approvers, and reasons."
        return "Run timeline with stage inputs, outputs, retries, and outcomes."
    if name.startswith("checkpoint-"):
        return "Latest resumable run state, shared context, and stage lineage."
    if name == "metrics.json":
        return "Aggregate run outcomes, retries, rollbacks, and latency samples."
    if name.endswith("-requirements.json"):
        return "Normalized requirements and acceptance criteria for a scenario."
    if name.endswith("-task-plan.json") or name.startswith("task-plan-"):
        return "Planned implementation tasks and their dependencies."
    if name.endswith("-design.json"):
        return "Design decisions and implementation structure for a scenario."
    if name == "brownfield-impact.json":
        return "Static impact analysis for the existing project."
    if name.endswith("-traceability.json"):
        return "Acceptance-criteria verification and release-gate results."
    if name == "scenario-evidence.json":
        return "End-to-end scenario results and expected artifact checks."
    if name.endswith("-implementation.patch.json"):
        return "Proposed source changes, represented as a structured patch."
    if name.endswith("-implementation.diff"):
        return "Readable source diff produced by an isolated implementation run."
    if name.endswith(("-implementation.json", "-implementation.json.bak")):
        return "Implementation stage result and validation summary."
    if name.endswith("-docs-check.json"):
        return "Documentation checks performed for the scenario."
    if name in {"ambiguous.json", "brownfield.json", "greenfield.json"}:
        return "Legacy scenario snapshot; retained for reference."
    return "Generated JSON artifact. Inspect its fields for the recorded result."


def _resolve_artifact(relative_path: str) -> Path:
    if "\\" in relative_path or relative_path.startswith("/"):
        raise HTTPException(status_code=404, detail="Artifact not found")
    parts = relative_path.split("/")
    if (
        not parts
        or any(part in {"", ".", ".."} for part in parts)
        or len(parts) not in {1, 2}
        or (len(parts) == 2 and parts[0] not in {"audit", "generated"})
    ):
        raise HTTPException(status_code=404, detail="Artifact not found")

    root = ARTIFACTS_DIR.resolve()
    candidate = ARTIFACTS_DIR.joinpath(*parts)
    if candidate.is_symlink() or not candidate.is_file():
        raise HTTPException(status_code=404, detail="Artifact not found")
    resolved = candidate.resolve()
    expected_parent = root if len(parts) == 1 else root / parts[0]
    if resolved.parent != expected_parent.resolve() or not resolved.is_relative_to(root):
        raise HTTPException(status_code=404, detail="Artifact not found")
    if _artifact_kind(candidate.name) is None:
        raise HTTPException(status_code=404, detail="Artifact not found")
    return candidate


def _artifact_id(relative_path: str) -> str:
    return base64.urlsafe_b64encode(relative_path.encode("utf-8")).decode("ascii").rstrip("=")


def _decode_artifact_id(value: str) -> str:
    if not value or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise HTTPException(status_code=404, detail="Artifact not found")
    try:
        padded = value + "=" * (-len(value) % 4)
        return base64.b64decode(padded, altchars=b"-_", validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        raise HTTPException(status_code=404, detail="Artifact not found") from exc


def _artifact_metadata(relative_path: str, path: Path) -> dict:
    stat = path.stat()
    return {
        "id": _artifact_id(relative_path),
        "path": relative_path,
        "name": path.name,
        "category": _artifact_category(relative_path),
        "description": _artifact_description(relative_path),
        "kind": _artifact_kind(path.name),
        "size_bytes": stat.st_size,
        "modified_at": datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(),
    }


def _event_description(event: dict) -> str:
    kind = event.get("event", "")
    descriptions = {
        "running": "Stage started. Inputs show the context it received.",
        "passed": "Stage passed. Outputs were merged into the shared run context.",
        "retry": "Stage retried after an error.",
        "failed": "Stage failed after its configured retries.",
        "rolled_back": "A completed stage was rolled back.",
        "approval_decision": "An approval decision was recorded.",
        "approval_blocked": "Execution paused because approval was not granted.",
        "replan": "The stage plan was updated.",
        "blocked": "A policy or entry gate blocked execution.",
    }
    return descriptions.get(kind, kind.replace("_", " ").capitalize() or "Run event.")


@app.get("/", include_in_schema=False)
def root() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/artifacts", include_in_schema=False)
def artifact_viewer() -> FileResponse:
    _require_artifact_viewer()
    return FileResponse(
        STATIC_DIR / "artifacts.html",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/artifacts")
def list_artifacts(response: Response) -> dict:
    _require_artifact_viewer()
    response.headers["Cache-Control"] = "no-store"
    paths: list[str] = []
    for directory in (ARTIFACTS_DIR, ARTIFACTS_DIR / "audit", ARTIFACTS_DIR / "generated"):
        if not directory.is_dir():
            continue
        for candidate in directory.iterdir():
            relative_path = candidate.relative_to(ARTIFACTS_DIR).as_posix()
            try:
                _resolve_artifact(relative_path)
            except HTTPException:
                continue
            paths.append(relative_path)

    artifacts = [
        _artifact_metadata(relative_path, _resolve_artifact(relative_path))
        for relative_path in paths
    ]
    artifacts.sort(key=lambda item: (item["modified_at"], item["path"]), reverse=True)
    return {"count": len(artifacts), "artifacts": artifacts}


@app.get("/api/artifacts/{artifact_id}")
def read_artifact(artifact_id: str, response: Response) -> dict:
    _require_artifact_viewer()
    response.headers["Cache-Control"] = "no-store"
    relative_path = _decode_artifact_id(artifact_id)
    path = _resolve_artifact(relative_path)
    metadata = _artifact_metadata(relative_path, path)
    if metadata["size_bytes"] > MAX_ARTIFACT_SIZE:
        raise HTTPException(status_code=413, detail="Artifact exceeds the 5 MB viewer limit")

    text = path.read_text(encoding="utf-8-sig")
    kind = metadata["kind"]
    try:
        if kind in {"json", "backup"}:
            content = json.loads(text)
        elif kind == "jsonl":
            content = []
            for line_number, line in enumerate(text.splitlines(), start=1):
                if not line.strip():
                    continue
                event = json.loads(line)
                if not isinstance(event, dict):
                    raise TypeError(f"Line {line_number} is not a JSON object")
                content.append(
                    {
                        "line": line_number,
                        "summary": _event_description(event),
                        "handoff": event.get("event") == "passed",
                        "data": event,
                    }
                )
        else:
            content = text
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=422,
            detail=f"Could not parse {relative_path}: {exc}",
        ) from exc

    return {**metadata, "content": content}


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/urls", response_model=CreateURLResponse, status_code=201)
def create_url(
    req: CreateURLRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None),
):
    target = str(req.target_url)
    payload_hash = _payload_hash(req)

    with _db_lock, closing(_connect()) as connection:
        if idempotency_key:
            row = connection.execute(
                "SELECT payload_hash, code, target_url, custom_alias FROM idempotency WHERE key = ?",
                (idempotency_key,),
            ).fetchone()
            if row:
                if row["payload_hash"] != payload_hash:
                    raise HTTPException(status_code=409, detail="Idempotency key reused with a different payload")
                code = row["code"]
                rec = connection.execute(
                    "SELECT target_url FROM urls WHERE code = ?", (code,)
                ).fetchone()
                if rec:
                    return CreateURLResponse(
                        code=code,
                        short_url=f"{_base_url(request)}/r/{code}",
                        target_url=rec["target_url"],
                    )

        code = req.custom_alias or _make_code(target)
        existing = connection.execute(
            "SELECT target_url, clicks, created_at FROM urls WHERE code = ?", (code,)
        ).fetchone()

        if req.custom_alias:
            if existing:
                raise HTTPException(status_code=409, detail="Alias already in use")
            else:
                rec = {
                    "target_url": target,
                    "clicks": 0,
                    "created_at": datetime.now(UTC).isoformat(),
                }
                connection.execute(
                    "INSERT INTO urls(code, target_url, clicks, created_at) VALUES (?, ?, 0, ?)",
                    (code, target, rec["created_at"]),
                )
        else:
            if existing:
                if existing["target_url"] != target:
                    raise HTTPException(status_code=409, detail="Alias already in use")
                rec = dict(existing)
            else:
                rec = {
                    "target_url": target,
                    "clicks": 0,
                    "created_at": datetime.now(UTC).isoformat(),
                }
                connection.execute(
                    "INSERT INTO urls(code, target_url, clicks, created_at) VALUES (?, ?, 0, ?)",
                    (code, target, rec["created_at"]),
                )

        if idempotency_key:
            connection.execute(
                """
                INSERT INTO idempotency(key, payload_hash, code, target_url, custom_alias)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(key) DO NOTHING
                """,
                (idempotency_key, payload_hash, code, target, req.custom_alias),
            )
        connection.commit()

    URLS[code] = rec
    return CreateURLResponse(
        code=code,
        short_url=f"{_base_url(request)}/r/{code}",
        target_url=target,
    )


@app.get("/r/{code}")
def redirect_url(code: str):
    with _db_lock, closing(_connect()) as connection:
        rec = connection.execute(
            "SELECT target_url, clicks FROM urls WHERE code = ?", (code,)
        ).fetchone()
        if not rec:
            raise HTTPException(status_code=404, detail="Not Found")
        connection.execute(
            "UPDATE urls SET clicks = clicks + 1 WHERE code = ?", (code,)
        )
        connection.commit()
    URLS.setdefault(code, {"target_url": rec["target_url"], "clicks": 0, "created_at": ""})
    URLS[code]["clicks"] = int(rec["clicks"]) + 1
    return RedirectResponse(url=rec["target_url"], status_code=307)

@app.get("/urls/{code}/stats", response_model=URLStatsResponse)
def stats(code: str) -> URLStatsResponse:
    with _db_lock, closing(_connect()) as connection:
        rec = connection.execute(
            "SELECT target_url, clicks, created_at FROM urls WHERE code = ?", (code,)
        ).fetchone()
    if not rec:
        raise HTTPException(status_code=404, detail="Not Found")
    return URLStatsResponse(code=code, target_url=rec["target_url"], clicks=rec["clicks"], created_at=rec["created_at"])
