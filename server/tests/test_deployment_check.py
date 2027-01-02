from __future__ import annotations

import base64
import hashlib
import json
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
    static_headers["content-type"] = "text/html"
    config = f'globalThis.HEATSHIFT_API_BASE = globalThis.HEATSHIFT_API_BASE || "{API}";'.encode()
    assets = {
        "index.html": (b"app", "text/html"),
        "config.js": (config, "text/javascript"),
        "styles.css": (b"css", "text/css"),
        "app.js": (b"app", "text/javascript"),
        "logic.js": (b"logic", "application/javascript"),
        "team-api.js": (b"api", "text/javascript"),
        "manifest.webmanifest": (b"{}", "application/manifest+json"),
        "assets/heatshift-bg.svg": (b"svg", "image/svg+xml"),
        "assets/icon-192.png": (b"192", "image/png"),
        "assets/icon-512.png": (b"512", "image/png"),
    }
    integrity = {
        "./" + path: "sha256-" + base64.b64encode(hashlib.sha256(body).digest()).decode()
        for path, (body, _) in assets.items()
    }
    integrity["./"] = integrity["./index.html"]
    manifest = json.dumps(integrity, separators=(",", ":")).encode()
    worker = b"self.skipWaiting();"
    release_id = hashlib.sha256(worker + manifest).hexdigest()
    release = json.dumps({"id": release_id, "integrity": integrity}, separators=(",", ":"))
    return {
        **{
            (STATIC + "/" + path, "GET"): response(body, headers=static_headers.copy() if path == "index.html" else {"content-type": mime})
            for path, (body, mime) in assets.items()
        },
        (STATIC + "/", "GET"): response(b"app", headers=static_headers),
        (STATIC + "/sw.js", "GET"): response(
            f"self.SHELL_RELEASE = {release};\n".encode() + worker,
            headers={
                "cache-control": "no-cache, no-store, must-revalidate",
                "content-type": "text/javascript; charset=utf-8",
            },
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



@pytest.mark.parametrize("path", ["logic.js", "", "assets/icon-512.png", "sw.js"])
def test_mixed_releases_fail_even_with_valid_headers(path):
    responses = production_responses()
    key = (STATIC + "/" + path, "GET")
    responses[key] = replace(responses[key], body=responses[key].body + b"stale")
    with pytest.raises(DeploymentCheckError, match="integrity|release ID"):
        audit_deployment(STATIC, API, requester=requester_for(responses))


@pytest.mark.parametrize("header,value", [
    ("content-type", "text/html"),
    ("cache-control", "public, private"),
    ("cache-control", "no-store"),
    ("vary", "*"),
])
def test_unusable_shell_files_fail_even_with_matching_bytes(header, value):
    responses = production_responses()
    responses[(STATIC + "/styles.css", "GET")].headers[header] = value
    with pytest.raises(DeploymentCheckError, match="styles.css"):
        audit_deployment(STATIC, API, requester=requester_for(responses))



def test_index_alias_must_also_enforce_csp():
    responses = production_responses()
    del responses[(STATIC + "/index.html", "GET")].headers["content-security-policy"]
    with pytest.raises(DeploymentCheckError, match="Static CSP"):
        audit_deployment(STATIC, API, requester=requester_for(responses))


def test_large_static_assets_fail_closed():
    responses = production_responses()
    responses[(STATIC + "/app.js", "GET")] = response(
        b"x" * 1_048_577, headers={"content-type": "text/javascript"}
    )
    with pytest.raises(DeploymentCheckError, match="app.js exceeds"):
        audit_deployment(STATIC, API, requester=requester_for(responses))
