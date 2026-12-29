from __future__ import annotations

from dataclasses import replace

import pytest

from server.deployment_check import (
    DeploymentCheckError,
    ProbeResponse,
    audit_deployment,
    normalized_base_url,
)


STATIC = "https://heatshift.example"
API = "https://api.heatshift.example"


def response(
    body: bytes = b"",
    *,
    status: int = 200,
    headers: dict[str, str] | None = None,
) -> ProbeResponse:
    return ProbeResponse(status, headers or {}, body)


def production_responses() -> dict[tuple[str, str], ProbeResponse]:
    static_headers = {
        "cache-control": "public, max-age=0, must-revalidate",
        "content-security-policy": (
            "default-src 'none'; base-uri 'none'; "
            f"connect-src 'self' {API}; frame-ancestors 'none'; "
            "object-src 'none'; script-src 'self'; style-src 'self'"
        ),
        "cross-origin-opener-policy": "same-origin",
        "cross-origin-resource-policy": "same-origin",
        "permissions-policy": "camera=(), geolocation=(), microphone=()",
        "referrer-policy": "no-referrer",
        "strict-transport-security": "max-age=31536000",
        "x-content-type-options": "nosniff",
        "x-frame-options": "DENY",
    }
    api_headers = {
        "cache-control": "no-store",
        "content-security-policy": "default-src 'none'; frame-ancestors 'none'",
        "permissions-policy": "camera=(), geolocation=(), microphone=()",
        "referrer-policy": "no-referrer",
        "x-content-type-options": "nosniff",
        "x-frame-options": "DENY",
    }
    cors_headers = {
        **api_headers,
        "access-control-allow-origin": STATIC,
        "access-control-allow-methods": "GET, POST, DELETE",
        "access-control-allow-headers": "Content-Type, Idempotency-Key",
    }
    return {
        (STATIC + "/", "GET"): response(b"app", headers=static_headers),
        (STATIC + "/config.js", "GET"): response(
            f'globalThis.HEATSHIFT_API_BASE = globalThis.HEATSHIFT_API_BASE || "{API}";'.encode()
        ),
        (STATIC + "/sw.js", "GET"): response(
            b"worker",
            headers={"cache-control": "no-cache, no-store, must-revalidate"},
        ),
        (API + "/healthz", "GET"): response(
            b'{"status":"ok"}', headers=api_headers
        ),
        (API + "/readyz", "GET"): response(
            b'{"status":"ready"}', headers=api_headers
        ),
        (API + "/api/v1/plans", "OPTIONS"): response(
            status=204, headers=cors_headers
        ),
    }


def requester_for(responses: dict[tuple[str, str], ProbeResponse]):
    def requester(url: str, method: str, headers: dict[str, str]) -> ProbeResponse:
        current = responses[(url, method)]
        if headers.get("Origin") == "https://deployment-check.invalid":
            return replace(
                current,
                headers={**current.headers, "access-control-allow-origin": STATIC},
            )
        return current

    return requester


def test_audit_accepts_the_complete_deployment_contract():
    checks = audit_deployment(
        STATIC,
        API,
        requester=requester_for(production_responses()),
    )
    assert checks[-1] == "exact-origin CORS policy"


def test_audit_rejects_policy_drift_and_wrong_client_configuration():
    responses = production_responses()
    static = responses[(STATIC + "/", "GET")]
    responses[(STATIC + "/", "GET")] = replace(
        static,
        headers={
            **static.headers,
            "content-security-policy": "default-src *; script-src 'unsafe-inline'",
        },
    )
    with pytest.raises(DeploymentCheckError, match="Static CSP"):
        audit_deployment(STATIC, API, requester=requester_for(responses))

    responses = production_responses()
    responses[(STATIC + "/config.js", "GET")] = response(
        b'globalThis.HEATSHIFT_API_BASE = "";'
    )
    with pytest.raises(DeploymentCheckError, match="Client apiBase"):
        audit_deployment(STATIC, API, requester=requester_for(responses))


def test_audit_rejects_missing_retry_support():
    responses = production_responses()
    preflight = responses[(API + "/api/v1/plans", "OPTIONS")]
    preflight.headers["access-control-allow-headers"] = "Content-Type"
    with pytest.raises(DeploymentCheckError, match="idempotency-key"):
        audit_deployment(STATIC, API, requester=requester_for(responses))


def test_audit_rejects_unready_storage_and_permissive_cors():
    responses = production_responses()
    ready = responses[(API + "/readyz", "GET")]
    responses[(API + "/readyz", "GET")] = replace(ready, status=503)
    with pytest.raises(DeploymentCheckError, match="API readiness returned HTTP 503"):
        audit_deployment(STATIC, API, requester=requester_for(responses))

    responses = production_responses()

    def reflecting_requester(url: str, method: str, headers: dict[str, str]):
        current = responses[(url, method)]
        if method == "OPTIONS":
            return replace(
                current,
                headers={
                    **current.headers,
                    "access-control-allow-origin": headers["Origin"],
                },
            )
        return current

    with pytest.raises(DeploymentCheckError, match="reflects an untrusted"):
        audit_deployment(STATIC, API, requester=reflecting_requester)


def test_http_override_is_loopback_only():
    assert normalized_base_url(
        "http://127.0.0.1:8080", allow_http=True
    ) == "http://127.0.0.1:8080"
    with pytest.raises(DeploymentCheckError, match="must use HTTPS"):
        normalized_base_url("http://heatshift.example", allow_http=True)
