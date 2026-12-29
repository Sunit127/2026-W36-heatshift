import asyncio
import os
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timezone

import pytest

os.environ["HEATSHIFT_DB_PATH"] = "/tmp/heatshift-test.sqlite3"
os.environ["HEATSHIFT_CORS_ORIGINS"] = "http://localhost:8080"

from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from server.app import (
    BodyLimitMiddleware,
    DB_PATH,
    MAX_BODY_BYTES,
    app,
    check_database_readiness,
    check_rate_limit,
    configured_cors_origins,
    configured_trusted_proxies,
    create_app,
    resolve_client_address,
)

client = TestClient(app)

BASE_PLAN = {
    "shiftName": "Roof crew",
    "startTime": "12:00",
    "duration": 4,
    "temperature": 34,
    "humidity": 68,
    "intensity": "moderate",
    "sun": "direct",
    "ppe": "standard",
    "acclimatized": False,
}


def test_health_and_headers():
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}

    ready = client.get("/readyz")
    assert ready.status_code == 200
    assert ready.json() == {"status": "ready"}

    # API responses should carry hardening headers.
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["permissions-policy"] == "camera=(), geolocation=(), microphone=()"
    assert response.headers["x-permitted-cross-domain-policies"] == "none"


@pytest.mark.parametrize("damage", [
    "DROP TABLE plans",
    "DROP INDEX plans_retry_idx",
    "DROP TABLE rate_limit_buckets",
    "ALTER TABLE plans RENAME COLUMN payload TO obsolete",
    "DELETE FROM schema_migrations WHERE version=1",
    "CREATE TRIGGER skip_write BEFORE INSERT ON plans BEGIN SELECT RAISE(IGNORE); END",
    "UPDATE rate_limit_config SET salt=42",
])
def test_readiness_rejects_incomplete_storage(monkeypatch, tmp_path, damage):
    import server.app as module

    monkeypatch.setattr(module, "DB_PATH", tmp_path / "probe.sqlite3")
    module.migrate()
    with module.db() as connection:
        connection.execute(damage)

    response = client.get("/readyz")
    assert response.status_code == 503
    assert response.json() == {"detail": "Database not ready"}
    assert client.get("/healthz").status_code == 200


def test_readiness_bounds_writer_wait_and_rolls_back(monkeypatch, tmp_path):
    import server.app as module

    monkeypatch.setattr(module, "DB_PATH", tmp_path / "busy.sqlite3")
    module.migrate()
    with module.db() as writer, module.db() as probe:
        writer.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            check_database_readiness(probe)
        assert time.monotonic() - started < 2
        writer.rollback()

        check_database_readiness(probe)
        assert not probe.in_transaction
        assert probe.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert probe.execute("SELECT COUNT(*) FROM plans").fetchone()[0] == 0
        assert probe.execute("SELECT COUNT(*) FROM rate_limit_buckets").fetchone()[0] == 0


def test_readiness_requires_writable_database():
    connection = sqlite3.connect(":memory:")
    connection.execute(
        "CREATE TABLE schema_migrations "
        "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    connection.execute(
        "INSERT INTO schema_migrations(version,applied_at) VALUES(1, ?)",
        (datetime.now(timezone.utc).isoformat(),),
    )
    connection.commit()
    connection.execute("PRAGMA query_only=ON")

    with pytest.raises(sqlite3.OperationalError):
        check_database_readiness(connection)

    connection.close()


def test_readiness_failure_is_generic_and_keeps_liveness_available(monkeypatch):
    @contextmanager
    def readonly_database():
        connection = sqlite3.connect(":memory:")
        connection.execute(
            "CREATE TABLE schema_migrations "
            "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO schema_migrations(version,applied_at) VALUES(1, 'now')"
        )
        connection.commit()
        connection.execute("PRAGMA query_only=ON")
        try:
            yield connection
        finally:
            connection.close()

    monkeypatch.setattr("server.app.db", readonly_database)

    assert client.get("/healthz").json() == {"status": "ok"}
    response = client.get("/readyz")
    assert response.status_code == 503
    assert response.json() == {"detail": "Database not ready"}


def test_sqlite_connections_use_contention_safe_pragmas():
    from server import app as module

    with module.db() as connection:
        assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert connection.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"


def test_create_and_fetch():
    response = client.post("/api/v1/plans", json=BASE_PLAN)
    assert response.status_code == 201

    token = response.json()["shareToken"]
    assert response.json()["expiresAt"] > response.json()["createdAt"]
    fetched = client.get(f"/api/v1/plans/{token}")

    assert fetched.status_code == 200
    assert fetched.json()["plan"]["shiftName"] == "Roof crew"

    deleted = client.delete(f"/api/v1/plans/{token}")
    assert deleted.status_code == 204
    assert client.get(f"/api/v1/plans/{token}").status_code == 404

    # Avoid accidental medical/regulatory claims in response data.
    assert "medical" not in fetched.text.lower()


def test_concurrent_retries_are_bound_to_one_live_plan(monkeypatch, tmp_path):
    import server.app as module

    monkeypatch.setattr(module, "DB_PATH", tmp_path / "retries.sqlite3")
    module.migrate()
    key = os.urandom(32).hex()
    headers = {"Idempotency-Key": key}
    endpoint = "/api/v1/plans"

    async def submit():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
            return await asyncio.gather(*(
                api.post(endpoint, json=BASE_PLAN, headers=headers) for _ in range(4)
            ))

    responses = asyncio.run(submit())
    original = responses[0].json()
    assert all(r.status_code == 201 and r.json() == original for r in responses)
    with module.db() as connection:
        assert [row[0] for row in connection.execute("SELECT length(retry_hash) FROM plans")] == [32]

    changed = client.post(endpoint, json={**BASE_PLAN, "humidity": 50}, headers=headers)
    assert changed.status_code == 409
    assert original["shareToken"] not in changed.text
    invalid = client.post(endpoint, json=BASE_PLAN, headers={"Idempotency-Key": "short"})
    assert invalid.status_code == 400
    assert client.delete(f"{endpoint}/{original['shareToken']}").status_code == 204
    fresh = client.post(endpoint, json=BASE_PLAN, headers=headers).json()
    assert fresh["shareToken"] != original["shareToken"]
    with module.db() as connection:
        connection.execute("UPDATE plans SET expires_at='2000-01-01'")
    assert client.post(endpoint, json=BASE_PLAN, headers=headers).json()["shareToken"] != fresh["shareToken"]


def test_content_type_and_validation_fail_closed():
    unsupported = client.post("/api/v1/plans", data="{}")
    assert unsupported.status_code == 415

def test_body_limit_counts_received_chunks():
    messages = [
        {
            "type": "http.request",
            "body": b"x" * MAX_BODY_BYTES,
            "more_body": True,
        },
        {"type": "http.request", "body": b"x", "more_body": False},
    ]
    sent = []

    async def receive():
        return messages.pop(0)

    async def send(message):
        sent.append(message)

    async def consume_body(_scope, limited_receive, _send):
        while True:
            message = await limited_receive()
            if not message.get("more_body", False):
                break

    middleware = BodyLimitMiddleware(consume_body, MAX_BODY_BYTES)
    asyncio.run(middleware({"type": "http"}, receive, send))

    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 413
    headers = dict(sent[0]["headers"])
    assert headers[b"x-content-type-options"] == b"nosniff"
    assert b"Request body too large" in sent[1]["body"]


def test_validation_fails_closed():
    response = client.post("/api/v1/plans", json={**BASE_PLAN, "temperature": 99})
    assert response.status_code == 422
    assert client.get("/api/v1/plans/not-a-token").status_code == 404


def test_scalar_types_are_not_silently_coerced():
    string_number = client.post(
        "/api/v1/plans", json={**BASE_PLAN, "temperature": "34"}
    )
    boolean_number = client.post(
        "/api/v1/plans", json={**BASE_PLAN, "duration": True}
    )
    string_boolean = client.post(
        "/api/v1/plans", json={**BASE_PLAN, "acclimatized": "false"}
    )
    non_finite = client.post(
        "/api/v1/plans",
        content='{"shiftName":"Crew","startTime":"12:00","duration":4,'
        '"temperature":NaN,"humidity":68,"intensity":"moderate",'
        '"sun":"direct","ppe":"standard","acclimatized":false}',
        headers={"content-type": "application/json"},
    )

    assert string_number.status_code == 422
    assert boolean_number.status_code == 422
    assert string_boolean.status_code == 422
    assert non_finite.status_code == 422
    assert non_finite.json()["detail"][0]["loc"] == ["body", "temperature"]
    assert "input" not in non_finite.json()["detail"][0]


def test_unknown_fields_are_rejected():
    # Unknown payload keys should be rejected before persistence.
    response = client.post("/api/v1/plans", json={**BASE_PLAN, "unexpected": "value"})
    assert response.status_code == 422
    assert "extra" in response.text.lower()


def test_client_derived_values_are_rejected():
    """Callers cannot smuggle untrusted planning conclusions into shared data."""
    for field, value in (("heatIndex", 42), ("tier", "routine")):
        response = client.post(
            "/api/v1/plans",
            json={**BASE_PLAN, field: value},
        )
        assert response.status_code == 422
        assert response.json()["detail"][0]["type"] == "extra_forbidden"


def test_expired_share_is_not_retrievable():
    token = "expired-share-token-123456"
    payload = '{"shiftName":"Expired"}'
    with sqlite3.connect(DB_PATH) as connection:
        connection.execute("DELETE FROM plans WHERE share_token=?", (token,))
        connection.execute(
            "INSERT INTO plans(share_token,payload,created_at,expires_at) VALUES(?,?,?,?)",
            (token, payload, "2020-01-01T00:00:00+00:00", "2020-01-02T00:00:00+00:00"),
        )

    response = client.get(f"/api/v1/plans/{token}")

    assert response.status_code == 404


def test_health_and_preflight_do_not_consume_rate_limit(monkeypatch):
    """Operational probes stay available when the API quota is exhausted."""
    monkeypatch.setattr("server.app.RATE_LIMIT", 1)
    with sqlite3.connect(DB_PATH) as connection:
        connection.execute("DELETE FROM rate_limit_buckets")

    preflight = client.options(
        "/api/v1/plans",
        headers={
            "Origin": "http://localhost:8080",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "Content-Type, Idempotency-Key",
        },
    )
    assert preflight.status_code == 200
    assert "idempotency-key" in preflight.headers["access-control-allow-headers"].lower()
    assert client.get("/healthz").status_code == 200
    assert client.get("/healthz").status_code == 200
    assert client.get("/readyz").status_code == 200
    assert client.get("/readyz").status_code == 200


def test_forwarded_client_addresses_require_a_trusted_proxy(monkeypatch):
    """Untrusted peers cannot evade quotas by spoofing forwarding headers."""
    monkeypatch.setenv(
        "HEATSHIFT_TRUSTED_PROXIES",
        "127.0.0.0/8, 2001:db8:ffff::/48",
    )
    trusted = configured_trusted_proxies()

    assert resolve_client_address("198.51.100.9", "203.0.113.4", trusted) == (
        "198.51.100.9"
    )
    assert resolve_client_address("127.0.0.1", "203.0.113.4", trusted) == (
        "203.0.113.4"
    )
    assert resolve_client_address(
        "127.0.0.1",
        "203.0.113.4, 2001:db8:ffff::10",
        trusted,
    ) == "203.0.113.4"
    assert resolve_client_address("::ffff:127.0.0.1", "203.0.113.5", trusted) == (
        "203.0.113.5"
    )

    # Malformed and excessive chains fail closed to the socket peer.
    assert resolve_client_address("127.0.0.1", "not-an-ip", trusted) == "127.0.0.1"
    oversized_chain = ",".join("203.0.113.4" for _ in range(21))
    assert resolve_client_address("127.0.0.1", oversized_chain, trusted) == (
        "127.0.0.1"
    )


def test_invalid_trusted_proxy_configuration_is_rejected(monkeypatch):
    monkeypatch.setenv("HEATSHIFT_TRUSTED_PROXIES", "127.0.0.1, not-a-network")
    try:
        configured_trusted_proxies()
    except RuntimeError as error:
        assert "not-a-network" in str(error)
    else:
        raise AssertionError("invalid trusted proxy entry was accepted")


def test_cors_origins_must_be_exact_and_non_permissive():
    assert configured_cors_origins(
        "http://localhost:8080, https://team.example, http://localhost:8080"
    ) == ["http://localhost:8080", "https://team.example"]
    assert configured_cors_origins("") == []

    invalid_origins = (
        "*",
        "null",
        "https://team.example/",
        "https://team.example/path",
        "https://user:secret@team.example",
        "javascript:alert(1)",
        "https://team.example:99999",
    )
    for origin in invalid_origins:
        try:
            configured_cors_origins(origin)
        except RuntimeError as error:
            assert origin in str(error)
        else:
            raise AssertionError(f"invalid CORS origin was accepted: {origin}")


def test_rate_limit_separates_clients_behind_a_trusted_proxy(monkeypatch):
    monkeypatch.setattr("server.app.RATE_LIMIT", 1)
    monkeypatch.setenv("HEATSHIFT_TRUSTED_PROXIES", "127.0.0.0/8")
    trusted = configured_trusted_proxies()
    proxied_app = create_app(trusted)
    with sqlite3.connect(DB_PATH) as connection:
        connection.execute("DELETE FROM rate_limit_buckets")

    async def exercise_proxy():
        transport = ASGITransport(
            app=proxied_app,
            client=("127.0.0.1", 50_000),
        )
        async with AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as proxied_client:
            first = await proxied_client.get(
                "/not-found",
                headers={"x-forwarded-for": "203.0.113.10"},
            )
            second = await proxied_client.get(
                "/not-found",
                headers={"x-forwarded-for": "203.0.113.11"},
            )
            repeated = await proxied_client.get(
                "/not-found",
                headers={"x-forwarded-for": "203.0.113.11"},
            )
            return first, second, repeated

    first, second, repeated = asyncio.run(exercise_proxy())

    assert first.status_code == 404
    assert second.status_code == 404
    assert repeated.status_code == 429


def test_rejection_paths_keep_security_headers(monkeypatch):
    oversized = client.post(
        "/api/v1/plans",
        headers={"content-type": "application/json", "content-length": "65537"},
        content=b"{}",
    )
    assert oversized.status_code == 413
    assert oversized.headers["x-content-type-options"] == "nosniff"
    assert oversized.headers["cache-control"] == "no-store"

    unsupported = client.post("/api/v1/plans", data="{}")
    assert unsupported.status_code == 415
    assert unsupported.headers["x-frame-options"] == "DENY"

    monkeypatch.setattr("server.app.RATE_LIMIT", 1)
    with sqlite3.connect(DB_PATH) as connection:
        connection.execute("DELETE FROM rate_limit_buckets")
    assert client.get("/not-found").status_code == 404
    limited = client.get("/not-found")
    assert limited.status_code == 429
    assert limited.headers["content-security-policy"].startswith("default-src")


def test_migrate_adopts_legacy_database_without_migration_ledger(monkeypatch, tmp_path):
    """An existing pre-migration table must not make a fresh ledger crash."""
    legacy_db = tmp_path / "legacy.sqlite3"
    created_at = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(legacy_db) as connection:
        connection.execute(
            "CREATE TABLE plans (share_token TEXT PRIMARY KEY, payload TEXT NOT NULL, created_at TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO plans(share_token,payload,created_at) VALUES(?,?,?)",
            ("legacy-token", "{}", created_at),
        )

    monkeypatch.setattr("server.app.DB_PATH", legacy_db)
    from server.app import migrate
    migrate()

    with sqlite3.connect(legacy_db) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(plans)")}
        assert "expires_at" in columns
        assert connection.execute(
            "SELECT version FROM schema_migrations WHERE version=1"
        ).fetchone() == (1,)
        assert connection.execute(
            "SELECT expires_at FROM plans WHERE share_token='legacy-token'"
        ).fetchone()[0]

def test_rate_limit_is_shared_and_discards_plaintext_addresses(monkeypatch, tmp_path):
    import server.app as module

    shared_db = tmp_path / "shared-rate-limit.sqlite3"
    monkeypatch.setattr(module, "DB_PATH", shared_db)
    module.migrate()

    with module.db() as first_worker:
        assert check_rate_limit(
            first_worker,
            "203.0.113.25",
            now=1_800_000_000,
            limit=1,
        ) == (False, 60)

    with module.db() as second_worker:
        assert check_rate_limit(
            second_worker,
            "203.0.113.25",
            now=1_800_000_001,
            limit=1,
        ) == (True, 59)
        stored = second_worker.execute(
            "SELECT client_hash FROM rate_limit_buckets"
        ).fetchone()[0]

    assert b"203.0.113.25" not in stored


def test_rate_limit_prunes_old_windows_and_bounds_new_clients(monkeypatch, tmp_path):
    import server.app as module

    shared_db = tmp_path / "bounded-rate-limit.sqlite3"
    monkeypatch.setattr(module, "DB_PATH", shared_db)
    monkeypatch.setattr(module, "MAX_RATE_LIMIT_BUCKETS", 1)
    module.migrate()

    with module.db() as connection:
        assert check_rate_limit(
            connection,
            "203.0.113.1",
            now=1_800_000_000,
        )[0] is False
        assert check_rate_limit(
            connection,
            "203.0.113.2",
            now=1_800_000_001,
        )[0] is True
        assert check_rate_limit(
            connection,
            "203.0.113.2",
            now=1_800_000_060,
        )[0] is False


def test_idle_retention_cleanup_removes_expired_shares(monkeypatch):
    import server.app as module

    token = "idle-expired-token-12345"
    monkeypatch.setattr(module, "CLEANUP_INTERVAL_SECONDS", 0.01)
    with TestClient(module.create_app()):
        # Insert after startup migration so only the periodic idle loop can purge it.
        with module.db() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO plans(share_token,payload,created_at,expires_at) "
                "VALUES(?,?,?,?)",
                (
                    token,
                    "{}",
                    "2020-01-01T00:00:00+00:00",
                    "2020-01-02T00:00:00+00:00",
                ),
            )

        for _attempt in range(50):
            with module.db() as connection:
                remaining = connection.execute(
                    "SELECT 1 FROM plans WHERE share_token=?",
                    (token,),
                ).fetchone()
            if remaining is None:
                break
            time.sleep(0.01)

    assert remaining is None


def test_existing_plans_gain_indexed_expiry_cleanup(monkeypatch, tmp_path):
    import server.app as module

    monkeypatch.setattr(module, "DB_PATH", tmp_path / "upgrade.sqlite3")
    module.migrate()
    with module.db() as connection:
        connection.execute("DROP INDEX IF EXISTS plans_expiry_idx")
        connection.executemany(
            "INSERT INTO plans(share_token,payload,created_at,expires_at) VALUES(?, '{}', '2026-01-01', ?)",
            [("expired", "2000-01-01"), ("live", "2099-01-01")],
        )

    module.migrate()
    module.migrate()
    with module.db() as connection:
        assert [row[0] for row in connection.execute("SELECT share_token FROM plans")] == ["live"]
        queries = []
        connection.set_trace_callback(queries.append)
        module.purge_expired(connection)
        delete = next(sql for sql in queries if sql.startswith("DELETE FROM plans"))
        steps = connection.execute("EXPLAIN QUERY PLAN " + delete)
        assert any("SEARCH plans USING INDEX plans_expiry_idx" in row[3] for row in steps)
