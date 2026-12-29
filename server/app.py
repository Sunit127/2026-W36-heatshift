from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import sqlite3
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta, timezone
from ipaddress import (
    IPv4Address,
    IPv4Network,
    IPv6Address,
    IPv6Network,
    ip_address,
    ip_network,
)
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

logger = logging.getLogger(__name__)

DB_PATH = Path(os.getenv("HEATSHIFT_DB_PATH", "server/heatshift.sqlite3"))
DB_PATH.parent.mkdir(parents=True, exist_ok=True)


def configured_rate_limit() -> int:
    """Parse a bounded request quota without crashing or disabling protection."""
    try:
        value = int(os.getenv("HEATSHIFT_RATE_LIMIT", "60"))
    except (TypeError, ValueError):
        value = 60
    return max(1, min(value, 1_000))


RATE_LIMIT = configured_rate_limit()
WINDOW_SECONDS = 60
MAX_BODY_BYTES = 64 * 1024
MAX_RATE_LIMIT_BUCKETS = 10_000
MAX_FORWARDED_HOPS = 20
MAX_FORWARDED_LENGTH = 2_048
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{20,64}$")


def configured_trusted_proxies() -> tuple[IPv4Network | IPv6Network, ...]:
    """Parse only explicitly trusted reverse-proxy addresses and networks."""
    raw_value = os.getenv("HEATSHIFT_TRUSTED_PROXIES", "")
    networks: list[IPv4Network | IPv6Network] = []
    for raw_entry in raw_value.split(","):
        entry = raw_entry.strip()
        if not entry:
            continue
        try:
            networks.append(ip_network(entry, strict=False))
        except ValueError as exc:
            raise RuntimeError(
                f"Invalid HEATSHIFT_TRUSTED_PROXIES entry: {entry}"
            ) from exc
    return tuple(networks)


TRUSTED_PROXIES = configured_trusted_proxies()


def configured_cors_origins(raw_value: str | None = None) -> list[str]:
    """Accept only exact HTTP(S) origins; reject permissive CORS settings."""
    if raw_value is None:
        raw_value = os.getenv("HEATSHIFT_CORS_ORIGINS", "http://localhost:8080")

    origins: list[str] = []
    for raw_origin in raw_value.split(","):
        origin = raw_origin.strip()
        if not origin:
            continue
        try:
            parsed = urlsplit(origin)
            # Accessing port also validates malformed and out-of-range values.
            parsed.port
        except ValueError as exc:
            raise RuntimeError(f"Invalid HEATSHIFT_CORS_ORIGINS entry: {origin}") from exc

        if (
            origin in {"*", "null"}
            or parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path
            or parsed.query
            or parsed.fragment
            or origin != f"{parsed.scheme}://{parsed.netloc}"
        ):
            raise RuntimeError(f"Invalid HEATSHIFT_CORS_ORIGINS entry: {origin}")
        if origin not in origins:
            origins.append(origin)
    return origins


def normalized_ip(value: str) -> IPv4Address | IPv6Address:
    """Normalize IPv4-mapped addresses so proxy matching is deterministic."""
    address = ip_address(value.strip())
    if isinstance(address, IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def is_trusted_proxy(
    address: IPv4Address | IPv6Address,
    networks: tuple[IPv4Network | IPv6Network, ...],
) -> bool:
    return any(
        address.version == network.version and address in network
        for network in networks
    )


def resolve_client_address(
    peer: str,
    forwarded_for: str | None,
    trusted_proxies: tuple[IPv4Network | IPv6Network, ...] = TRUSTED_PROXIES,
) -> str:
    """Use X-Forwarded-For only across an explicitly trusted proxy chain."""
    try:
        peer_address = normalized_ip(peer)
    except ValueError:
        return peer or "unknown"

    if not forwarded_for or not is_trusted_proxy(peer_address, trusted_proxies):
        return str(peer_address)

    raw_chain = forwarded_for.split(",")
    if (
        len(forwarded_for) > MAX_FORWARDED_LENGTH
        or len(raw_chain) > MAX_FORWARDED_HOPS
    ):
        return str(peer_address)

    try:
        chain = [normalized_ip(value) for value in raw_chain]
    except ValueError:
        return str(peer_address)

    current = peer_address
    for candidate in reversed(chain):
        if not is_trusted_proxy(current, trusted_proxies):
            break
        current = candidate
    return str(current)


SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
    "Permissions-Policy": "camera=(), geolocation=(), microphone=()",
    "X-Permitted-Cross-Domain-Policies": "none",
}


class BodyLimitMiddleware:
    """Bound received bytes before FastAPI parses any request body."""

    def __init__(self, app, max_body_bytes: int):
        self.app = app
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        received = 0
        messages = []
        while True:
            message = await receive()
            messages.append(message)
            if message["type"] != "http.request":
                break

            received += len(message.get("body", b""))
            if received > self.max_body_bytes:
                response = JSONResponse(
                    {"detail": "Request body too large"},
                    status_code=413,
                    headers=SECURITY_HEADERS,
                )
                return await response(scope, receive, send)

            if not message.get("more_body", False):
                break

        async def replay_receive():
            if messages:
                return messages.pop(0)
            return await receive()

        return await self.app(scope, replay_receive, send)


def configured_share_ttl() -> int:
    """Keep opt-in share retention bounded even when deployment config is malformed."""
    try:
        value = int(os.getenv("HEATSHIFT_SHARE_TTL_SECONDS", str(30 * 24 * 60 * 60)))
    except ValueError:
        value = 30 * 24 * 60 * 60
    return max(300, min(value, 365 * 24 * 60 * 60))


SHARE_TTL_SECONDS = configured_share_ttl()


def configured_cleanup_interval() -> int:
    """Bound idle retention cleanup frequency to a practical operator range."""
    try:
        value = int(os.getenv("HEATSHIFT_CLEANUP_INTERVAL_SECONDS", "3600"))
    except ValueError:
        value = 3600
    return max(60, min(value, 24 * 60 * 60))


CLEANUP_INTERVAL_SECONDS = configured_cleanup_interval()


class Plan(BaseModel):
    # Security hardening: reject unknown fields so the backend only accepts known schema.
    model_config = ConfigDict(extra="forbid")
    shiftName: str = Field(min_length=1, max_length=60)
    startTime: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")

    duration: float = Field(ge=1, le=16)
    temperature: float = Field(ge=10, le=60)
    humidity: float = Field(ge=5, le=100)

    intensity: Literal["light", "moderate", "heavy"]
    sun: Literal["shade", "mixed", "direct"]
    ppe: Literal["breathable", "standard", "impermeable"]

    # Accept only source observations. Derived heat-index and tier values are
    # calculated by the offline client and must not be trusted or persisted.
    acclimatized: bool

    @field_validator("duration", "temperature", "humidity", mode="before")
    @classmethod
    def require_finite_json_number(cls, value):
        # Reject bools, numeric strings, NaN, and infinity instead of silently
        # coercing a malformed or non-standard JSON value into stored plan data.
        if value is None:
            return value
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("must be a JSON number")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("must be finite")
        return value

    @field_validator("acclimatized", mode="before")
    @classmethod
    def require_json_boolean(cls, value):
        if not isinstance(value, bool):
            raise ValueError("must be a JSON boolean")
        return value

    @field_validator("shiftName")
    @classmethod
    def clean_name(cls, v):
        # Normalize spacing and reject empty names after normalization.
        v = " ".join(v.split())
        if not v:
            raise ValueError("shiftName cannot be blank")
        return v


def db():
    connection = sqlite3.connect(DB_PATH, timeout=5)
    connection.row_factory = sqlite3.Row
    # WAL lets health/read requests continue while an opt-in share is written;
    # the busy timeout turns short writer contention into a retry window instead
    # of an avoidable 500/503 for a small team deployment.
    connection.execute("PRAGMA busy_timeout=5000")
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA foreign_keys=ON")
    return connection


def expiry_for(created_at: str) -> str:
    """Return an ISO-8601 expiry for a stored share, tolerating legacy timestamps."""
    try:
        created = datetime.fromisoformat(created_at)
    except ValueError:
        created = datetime.now(timezone.utc)
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return (created + timedelta(seconds=SHARE_TTL_SECONDS)).isoformat()


def purge_expired(connection: sqlite3.Connection) -> None:
    connection.execute(
        "DELETE FROM plans WHERE expires_at IS NOT NULL AND expires_at <= ?",
        (datetime.now(timezone.utc).isoformat(),),
    )


def migrate():
    with db() as c:
        # Serialize schema inspection and upgrades across simultaneous workers.
        c.execute("BEGIN IMMEDIATE")
        c.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        if (
            c.execute("SELECT 1 FROM schema_migrations WHERE version=1").fetchone()
            is None
        ):
            c.execute(
                "CREATE TABLE IF NOT EXISTS plans ("
                "share_token TEXT PRIMARY KEY, "
                "payload TEXT NOT NULL, "
                "created_at TEXT NOT NULL, "
                "expires_at TEXT"
                ")"
            )
            c.execute(
                "INSERT INTO schema_migrations(version,applied_at) VALUES(1, ?)",
                (datetime.now(timezone.utc).isoformat(),),
            )

        columns = {
            row["name"]
            for row in c.execute("PRAGMA table_info(plans)").fetchall()
        }
        if "expires_at" not in columns:
            c.execute("ALTER TABLE plans ADD COLUMN expires_at TEXT")

        # Rebuild on upgrade or restore before backfill and request-time cleanup.
        c.execute("CREATE INDEX IF NOT EXISTS plans_expiry_idx ON plans(expires_at)")
        legacy_rows = c.execute(
            "SELECT share_token,created_at FROM plans WHERE expires_at IS NULL"
        ).fetchall()
        for row in legacy_rows:
            c.execute(
                "UPDATE plans SET expires_at=? WHERE share_token=?",
                (expiry_for(row["created_at"]), row["share_token"]),
            )

        if (
            c.execute("SELECT 1 FROM schema_migrations WHERE version=2").fetchone()
            is None
        ):
            # Share short-lived quota state across API workers without storing
            # plaintext client addresses.
            c.execute(
                "CREATE TABLE IF NOT EXISTS rate_limit_config ("
                "id INTEGER PRIMARY KEY CHECK(id=1), salt BLOB NOT NULL)"
            )
            c.execute(
                "INSERT OR IGNORE INTO rate_limit_config(id,salt) VALUES(1,?)",
                (secrets.token_bytes(32),),
            )
            c.execute(
                "CREATE TABLE IF NOT EXISTS rate_limit_buckets ("
                "client_hash BLOB PRIMARY KEY, "
                "window_start INTEGER NOT NULL, "
                "request_count INTEGER NOT NULL CHECK(request_count > 0))"
            )
            c.execute(
                "CREATE INDEX IF NOT EXISTS rate_limit_window_idx "
                "ON rate_limit_buckets(window_start)"
            )
            c.execute(
                "INSERT INTO schema_migrations(version,applied_at) VALUES(2, ?)",
                (datetime.now(timezone.utc).isoformat(),),
            )
        if "retry_hash" not in columns:
            c.execute("ALTER TABLE plans ADD COLUMN retry_hash BLOB")
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS plans_retry_idx ON plans(retry_hash)")
        c.execute(
            "INSERT OR IGNORE INTO schema_migrations(version,applied_at) VALUES(3, ?)",
            (datetime.now(timezone.utc).isoformat(),),
        )
        purge_expired(c)


def rate_limit_salt(connection: sqlite3.Connection) -> bytes:
    row = connection.execute(
        "SELECT salt FROM rate_limit_config WHERE id=1"
    ).fetchone()
    if row is None or not isinstance(row[0], bytes) or len(row[0]) != 32:
        raise sqlite3.DatabaseError("Rate-limit configuration is unavailable")
    return row[0]


def check_rate_limit(
    connection: sqlite3.Connection,
    client_key: str,
    *,
    now: int | None = None,
    limit: int | None = None,
) -> tuple[bool, int]:
    """Atomically consume one shared fixed-window quota slot."""
    if now is None:
        now = int(datetime.now(timezone.utc).timestamp())
    if limit is None:
        limit = RATE_LIMIT
    window_start = now - (now % WINDOW_SECONDS)
    retry_after = max(1, window_start + WINDOW_SECONDS - now)

    client_hash = hmac.new(
        rate_limit_salt(connection),
        client_key.encode("utf-8", errors="replace"),
        hashlib.sha256,
    ).digest()

    connection.execute("BEGIN IMMEDIATE")
    try:
        connection.execute(
            "DELETE FROM rate_limit_buckets WHERE window_start < ?",
            (window_start,),
        )
        row = connection.execute(
            "SELECT window_start,request_count FROM rate_limit_buckets "
            "WHERE client_hash=?",
            (client_hash,),
        ).fetchone()
        if row is None:
            bucket_count = connection.execute(
                "SELECT COUNT(*) FROM rate_limit_buckets"
            ).fetchone()[0]
            if bucket_count >= MAX_RATE_LIMIT_BUCKETS:
                connection.rollback()
                return True, retry_after
            request_count = 1
            connection.execute(
                "INSERT INTO rate_limit_buckets"
                "(client_hash,window_start,request_count) VALUES(?,?,?)",
                (client_hash, window_start, request_count),
            )
        elif row["window_start"] != window_start:
            request_count = 1
            connection.execute(
                "UPDATE rate_limit_buckets SET window_start=?,request_count=1 "
                "WHERE client_hash=?",
                (window_start, client_hash),
            )
        else:
            request_count = min(row["request_count"] + 1, limit + 1)
            connection.execute(
                "UPDATE rate_limit_buckets SET request_count=? WHERE client_hash=?",
                (request_count, client_hash),
            )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    return request_count > limit, retry_after


def cleanup_expired() -> None:
    """Delete expired shares even when no user request reaches the service."""
    with db() as connection:
        purge_expired(connection)


def check_database_readiness(connection: sqlite3.Connection) -> None:
    """Verify structural health and write access without persisting probe data."""
    result = connection.execute("PRAGMA quick_check(1)").fetchone()
    if result is None or result[0] != "ok":
        raise sqlite3.DatabaseError("SQLite quick_check failed")

    # Limit lock waits for probes without changing normal requests on this connection.
    previous_timeout = connection.execute("PRAGMA busy_timeout").fetchone()[0]
    connection.execute("PRAGMA busy_timeout=100")
    try:
        connection.execute("BEGIN IMMEDIATE")
    finally:
        connection.execute(f"PRAGMA busy_timeout={previous_timeout}")

    try:
        rate_limit_salt(connection)
        versions = connection.execute(
            "SELECT COUNT(*) FROM schema_migrations WHERE version IN (1, 2, 3)"
        ).fetchone()[0]
        if versions != 3:
            raise sqlite3.DatabaseError("Schema migration ledger is unavailable")

        # A valid SQLite file can still lack a table or reject application writes.
        now = datetime.now(timezone.utc).isoformat()
        plan = connection.execute(
            "INSERT INTO plans(share_token,payload,created_at,expires_at,retry_hash) "
            "VALUES(?,?,?,?,?) ON CONFLICT(retry_hash) DO NOTHING",
            (secrets.token_urlsafe(24), "{}", now, expiry_for(now), secrets.token_bytes(32)),
        )
        bucket = connection.execute(
            "INSERT INTO rate_limit_buckets(client_hash,window_start,request_count) "
            "VALUES(?,?,1)",
            (secrets.token_bytes(32), 0),
        )
        if plan.rowcount != 1 or bucket.rowcount != 1:
            raise sqlite3.DatabaseError("Database rejected probe writes")
    finally:
        if connection.in_transaction:
            connection.rollback()


async def retention_cleanup_loop() -> None:
    while True:
        await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)
        try:
            await asyncio.to_thread(cleanup_expired)
        except Exception:
            # A transient cleanup failure must not stop the API or future attempts.
            logger.exception("HeatShift retention cleanup failed")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    cleanup_task = asyncio.create_task(retention_cleanup_loop())
    try:
        yield
    finally:
        cleanup_task.cancel()
        with suppress(asyncio.CancelledError):
            await cleanup_task


def create_app(
    trusted_proxies: tuple[IPv4Network | IPv6Network, ...] = TRUSTED_PROXIES,
):
    migrate()
    app = FastAPI(
        title="HeatShift team-sharing API",
        version="1.0.0",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )

    origins = configured_cors_origins()
    app.add_middleware(BodyLimitMiddleware, max_body_bytes=MAX_BODY_BYTES)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Content-Type", "Idempotency-Key"],
        max_age=600,
    )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(_request: Request, exc: RequestValidationError):
        # Do not reflect raw invalid values. Besides limiting data exposure, this
        # keeps non-standard floats such as NaN from breaking JSON serialization.
        details = [
            {
                "loc": error["loc"],
                "msg": error["msg"],
                "type": error["type"],
            }
            for error in exc.errors()
        ]
        return JSONResponse({"detail": details}, status_code=422)

    @app.middleware("http")
    async def hardening(request: Request, call_next):
        content_length = request.headers.get("content-length")
        if (
            content_length
            and (
                not content_length.isdigit()
                or int(content_length) > MAX_BODY_BYTES
            )
        ):
            # Reject oversized payloads before application parsing.
            return JSONResponse({"detail": "Request body too large"}, status_code=413, headers=SECURITY_HEADERS)

        if request.method == "POST" and request.url.path == "/api/v1/plans":
            content_type = request.headers.get("content-type", "").lower()
            if not content_type.startswith("application/json"):
                return JSONResponse(
                    {"detail": "Content-Type must be application/json"},
                    status_code=415,
                    headers=SECURITY_HEADERS,
                )

        # CORS preflights and operational probes should not consume the write quota.
        should_limit = (
            request.method != "OPTIONS"
            and request.url.path not in {"/healthz", "/readyz"}
        )
        if should_limit:
            peer = request.client.host if request.client else "unknown"
            client_key = resolve_client_address(
                peer,
                request.headers.get("x-forwarded-for"),
                trusted_proxies,
            )
            try:
                with db() as connection:
                    limited, retry_after = check_rate_limit(connection, client_key)
            except sqlite3.Error:
                return JSONResponse(
                    {"detail": "Service temporarily unavailable"},
                    status_code=503,
                    headers=SECURITY_HEADERS,
                )
            if limited:
                return JSONResponse(
                    {"detail": "Rate limit exceeded"},
                    status_code=429,
                    headers={
                        **SECURITY_HEADERS,
                        "Retry-After": str(retry_after),
                    },
                )

        response = await call_next(request)
        response.headers.update(SECURITY_HEADERS)
        return response

    @app.get("/healthz")
    def healthz():
        # Liveness stays cheap and independent of a temporarily unavailable volume.
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz():
        try:
            with db() as connection:
                check_database_readiness(connection)
        except sqlite3.Error:
            return JSONResponse(
                {"detail": "Database not ready"},
                status_code=503,
            )
        return {"status": "ready"}

    @app.post("/api/v1/plans", status_code=201)
    def create_plan(plan: Plan, request: Request):
        keys = request.headers.getlist("idempotency-key")
        if keys and (len(keys) != 1 or not re.fullmatch(r"[0-9a-f]{64}", keys[0])):
            raise HTTPException(400, "Invalid retry key")
        retry_hash = hashlib.sha256(keys[0].encode("ascii")).digest() if keys else None
        payload = plan.model_dump_json(exclude_none=True)

        # Cleanup, insert and replay run under one SQLite write lock across workers.
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            purge_expired(c)
            token = secrets.token_urlsafe(24)
            created_at = datetime.now(timezone.utc).isoformat()
            expires_at = expiry_for(created_at)
            inserted = c.execute(
                "INSERT INTO plans(share_token,payload,created_at,expires_at,retry_hash) "
                "VALUES(?,?,?,?,?) ON CONFLICT(retry_hash) DO NOTHING",
                (token, payload, created_at, expires_at, retry_hash),
            )
            if inserted.rowcount != 1:
                previous = c.execute(
                    "SELECT share_token,payload,created_at,expires_at FROM plans "
                    "WHERE retry_hash=?", (retry_hash,),
                ).fetchone()
                if previous is None or previous["payload"] != payload:
                    raise HTTPException(409, "Retry key conflict")
                token = previous["share_token"]
                created_at = previous["created_at"]
                expires_at = previous["expires_at"]
        return {
            "shareToken": token,
            "createdAt": created_at,
            "expiresAt": expires_at,
            "plan": plan.model_dump(exclude_none=True),
        }

    @app.delete("/api/v1/plans/{share_token}", status_code=204)
    def delete_plan(share_token: str):
        # Share tokens are bearer capabilities; deletion supports explicit data minimization.
        if not TOKEN_RE.fullmatch(share_token):
            raise HTTPException(404, "Plan not found")
        with db() as c:
            result = c.execute("DELETE FROM plans WHERE share_token=?", (share_token,))
            if result.rowcount != 1:
                raise HTTPException(404, "Plan not found")
        return Response(status_code=204)

    @app.get("/api/v1/plans/{share_token}")
    def get_plan(share_token: str):
        # Token format check blocks malformed keys before DB lookup.
        if not TOKEN_RE.fullmatch(share_token):
            raise HTTPException(404, "Plan not found")

        with db() as c:
            purge_expired(c)
            row = c.execute(
                "SELECT payload,created_at,expires_at "
                "FROM plans WHERE share_token=? AND expires_at > ?",
                (share_token, datetime.now(timezone.utc).isoformat()),
            ).fetchone()

        if row is None:
            raise HTTPException(404, "Plan not found")

        return {
            "shareToken": share_token,
            "createdAt": row["created_at"],
            "expiresAt": row["expires_at"],
            "plan": json.loads(row["payload"]),
        }

    return app


app = create_app()
