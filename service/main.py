import hashlib
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, HttpUrl

app = FastAPI(title="URL Shortener", version="0.1.0")

STATIC_DIR = Path(__file__).resolve().parent / "static"
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

URLS: dict[str, dict] = {}
IDEMPOTENCY: dict[str, str] = {}


class CreateURLRequest(BaseModel):
    target_url: HttpUrl
    custom_alias: str | None = None


class CreateURLResponse(BaseModel):
    code: str
    short_url: str
    target_url: str


def _make_code(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()[:8]


@app.get("/", include_in_schema=False)
def root() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/urls", response_model=CreateURLResponse, status_code=201)
def create_url(
    req: CreateURLRequest,
    request: Request,
    idempotency_key: str | None = Header(default=None),
):
    if idempotency_key and idempotency_key in IDEMPOTENCY:
        code = IDEMPOTENCY[idempotency_key]
        rec = URLS[code]
        return CreateURLResponse(
            code=code,
            short_url=f"{str(request.base_url).rstrip('/')}/r/{code}",
            target_url=rec["target_url"],
        )

    # Reject any duplicate custom alias immediately
    if req.custom_alias and req.custom_alias in URLS:
        raise HTTPException(status_code=409, detail="Alias already in use")

    code = req.custom_alias or _make_code(str(req.target_url))
    if (
        not req.custom_alias
        and code in URLS
        and URLS[code]["target_url"] != str(req.target_url)
    ):
        raise HTTPException(status_code=409, detail="Alias already in use")

    URLS[code] = {
        "target_url": str(req.target_url),
        "clicks": 0,
        "created_at": datetime.now(UTC).isoformat(),
    }
    if idempotency_key:
        IDEMPOTENCY[idempotency_key] = code

    return CreateURLResponse(
        code=code,
        short_url=f"{str(request.base_url).rstrip('/')}/r/{code}",
        target_url=str(req.target_url),
    )


@app.get("/r/{code}")
def redirect_url(code: str):
    rec = URLS.get(code)
    if not rec:
        raise HTTPException(status_code=404, detail="Not found")
    rec["clicks"] += 1
    return RedirectResponse(url=rec["target_url"], status_code=307)


@app.get("/urls/{code}/stats")
def stats(code: str):
    rec = URLS.get(code)
    if not rec:
        raise HTTPException(status_code=404, detail="Not found")
    return {"code": code, **rec}
