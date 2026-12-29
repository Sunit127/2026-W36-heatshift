from __future__ import annotations

import argparse
import json
import re
import ssl
from dataclasses import dataclass
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import (
    HTTPRedirectHandler,
    HTTPSHandler,
    Request,
    build_opener,
)


class DeploymentCheckError(RuntimeError):
    """Raised when a deployed client or API violates the production contract."""


@dataclass(frozen=True)
class ProbeResponse:
    status: int
    headers: dict[str, str]
    body: bytes


Requester = Callable[[str, str, dict[str, str]], ProbeResponse]


class RejectRedirects(HTTPRedirectHandler):
    """Keep an audit pinned to the exact hosts supplied by the operator."""

    def redirect_request(self, request, file_pointer, code, message, headers, url):
        return None


def normalized_base_url(value: str, *, allow_http: bool) -> str:
    """Accept HTTPS deployments and explicit loopback-only HTTP test targets."""
    parsed = urlsplit(value)
    try:
        parsed.port
    except ValueError as exc:
        raise DeploymentCheckError(f"Invalid deployment URL: {value}") from exc

    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise DeploymentCheckError(f"Invalid deployment URL: {value}")
    if parsed.scheme != "https":
        loopback = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if not allow_http or not loopback:
            raise DeploymentCheckError(
                "Deployment URLs must use HTTPS; --allow-http is loopback-only"
            )
    return value.rstrip("/")


def origin_for(value: str) -> str:
    parsed = urlsplit(value)
    return f"{parsed.scheme}://{parsed.netloc}"


def request_url(url: str, method: str, headers: dict[str, str]) -> ProbeResponse:
    request = Request(url, method=method, headers=headers)
    opener = build_opener(
        HTTPSHandler(context=ssl.create_default_context()),
        RejectRedirects(),
    )
    try:
        with opener.open(request, timeout=10) as response:
            return ProbeResponse(
                response.status,
                {key.lower(): value for key, value in response.headers.items()},
                response.read(1_048_577),
            )
    except HTTPError as exc:
        return ProbeResponse(
            exc.code,
            {key.lower(): value for key, value in exc.headers.items()},
            exc.read(1_048_577),
        )
    except (OSError, URLError) as exc:
        raise DeploymentCheckError(f"Could not reach {url}: {exc}") from exc


def require_status(response: ProbeResponse, expected: set[int], label: str) -> None:
    if response.status not in expected:
        raise DeploymentCheckError(
            f"{label} returned HTTP {response.status}; expected "
            + "/".join(str(value) for value in sorted(expected))
        )


def require_header(
    response: ProbeResponse,
    name: str,
    expected: str,
    label: str,
) -> None:
    actual = response.headers.get(name.lower(), "")
    if actual.lower() != expected.lower():
        raise DeploymentCheckError(
            f"{label} must send {name}: {expected}; received {actual or '<missing>'}"
        )


def require_tokens(value: str, tokens: set[str], label: str) -> None:
    normalized = {token.strip().lower() for token in value.split(",")}
    missing = sorted(token for token in tokens if token.lower() not in normalized)
    if missing:
        raise DeploymentCheckError(f"{label} is missing: {', '.join(missing)}")


def parse_csp(value: str) -> dict[str, set[str]]:
    directives: dict[str, set[str]] = {}
    for raw_directive in value.split(";"):
        parts = raw_directive.strip().split()
        if parts:
            directives[parts[0].lower()] = {part.lower() for part in parts[1:]}
    return directives


def check_static_headers(
    response: ProbeResponse,
    static_url: str,
    api_url: str,
) -> None:
    label = "Static application"
    require_status(response, {200}, label)
    require_header(response, "X-Content-Type-Options", "nosniff", label)
    require_header(response, "X-Frame-Options", "DENY", label)
    require_header(response, "Referrer-Policy", "no-referrer", label)
    require_header(response, "Cross-Origin-Opener-Policy", "same-origin", label)
    require_header(response, "Cross-Origin-Resource-Policy", "same-origin", label)
    require_tokens(
        response.headers.get("permissions-policy", ""),
        {"camera=()", "geolocation=()", "microphone=()"},
        "Static Permissions-Policy",
    )
    if urlsplit(static_url).scheme == "https":
        hsts = response.headers.get("strict-transport-security", "").lower()
        match = re.search(r"(?:^|;)\s*max-age=(\d+)(?:;|$)", hsts)
        if not match or int(match.group(1)) < 31_536_000:
            raise DeploymentCheckError(
                "Static application HSTS max-age must be at least one year"
            )

    cache_control = response.headers.get("cache-control", "").lower()
    if "must-revalidate" not in cache_control:
        raise DeploymentCheckError("Static application must revalidate its app shell")

    csp = parse_csp(response.headers.get("content-security-policy", ""))
    exact_directives = {
        "default-src": {"'none'"},
        "script-src": {"'self'"},
        "style-src": {"'self'"},
        "frame-ancestors": {"'none'"},
        "object-src": {"'none'"},
        "base-uri": {"'none'"},
    }
    for directive, tokens in exact_directives.items():
        if csp.get(directive, set()) != tokens:
            raise DeploymentCheckError(
                f"Static CSP must set only {directive} {' '.join(sorted(tokens))}"
            )
    serialized_csp = response.headers.get("content-security-policy", "").lower()
    if "'unsafe-inline'" in serialized_csp or "'unsafe-eval'" in serialized_csp:
        raise DeploymentCheckError("Static CSP must not allow unsafe inline/eval code")

    connect_sources = csp.get("connect-src", set())
    api_origin = origin_for(api_url).lower()
    if origin_for(static_url).lower() == api_origin:
        expected_connect_sources = {"'self'"}
    else:
        expected_connect_sources = {"'self'", api_origin}
    if connect_sources != expected_connect_sources:
        raise DeploymentCheckError(
            "Static CSP connect-src must contain only self and the API origin"
        )


def check_api_headers(response: ProbeResponse, label: str) -> None:
    require_header(response, "Cache-Control", "no-store", label)
    require_header(response, "X-Content-Type-Options", "nosniff", label)
    require_header(response, "X-Frame-Options", "DENY", label)
    require_header(response, "Referrer-Policy", "no-referrer", label)
    require_tokens(
        response.headers.get("permissions-policy", ""),
        {"camera=()", "geolocation=()", "microphone=()"},
        f"{label} Permissions-Policy",
    )
    csp = parse_csp(response.headers.get("content-security-policy", ""))
    if csp.get("default-src") != {"'none'"}:
        raise DeploymentCheckError(f"{label} must send default-src 'none'")
    if csp.get("frame-ancestors") != {"'none'"}:
        raise DeploymentCheckError(f"{label} must send frame-ancestors 'none'")


def check_json_status(response: ProbeResponse, expected: str, label: str) -> None:
    require_status(response, {200}, label)
    try:
        payload = json.loads(response.body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DeploymentCheckError(f"{label} did not return valid JSON") from exc
    if payload != {"status": expected}:
        raise DeploymentCheckError(f"{label} returned an unexpected payload")
    check_api_headers(response, label)


def check_client_config(response: ProbeResponse, api_url: str) -> None:
    require_status(response, {200}, "Client configuration")
    try:
        source = response.body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DeploymentCheckError("Client configuration is not UTF-8") from exc
    # Accept the shipped fallback or a direct assignment. Never execute remote JS.
    assignment = "\n".join(
        line for line in source.splitlines() if not line.lstrip().startswith("//")
    ).strip()
    match = re.fullmatch(
        r"""globalThis\.HEATSHIFT_API_BASE\s*=\s*"""
        r"""(?:globalThis\.HEATSHIFT_API_BASE\s*\|\|\s*)?"""
        r"""(['"])([^'"\s]*)\1\s*;?""",
        assignment,
    )
    configured = match.group(2).rstrip("/") if match else ""
    if configured != api_url:
        raise DeploymentCheckError(
            f"Client apiBase is {configured or '<empty>'}; expected {api_url}"
        )


def audit_deployment(
    static_url: str,
    api_url: str,
    *,
    allow_http: bool = False,
    requester: Requester = request_url,
) -> list[str]:
    static_url = normalized_base_url(static_url, allow_http=allow_http)
    api_url = normalized_base_url(api_url, allow_http=allow_http)
    static_origin = origin_for(static_url)

    static_response = requester(static_url + "/", "GET", {})
    check_static_headers(static_response, static_url, api_url)

    config_response = requester(urljoin(static_url + "/", "config.js"), "GET", {})
    check_client_config(config_response, api_url)

    worker_response = requester(urljoin(static_url + "/", "sw.js"), "GET", {})
    require_status(worker_response, {200}, "Service worker")
    require_tokens(
        worker_response.headers.get("cache-control", ""),
        {"no-cache", "no-store", "must-revalidate"},
        "Service worker Cache-Control",
    )

    health = requester(api_url + "/healthz", "GET", {})
    check_json_status(health, "ok", "API liveness")
    readiness = requester(api_url + "/readyz", "GET", {})
    check_json_status(readiness, "ready", "API readiness")

    preflight_headers = {
        "Origin": static_origin,
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "Content-Type, Idempotency-Key",
    }
    preflight = requester(api_url + "/api/v1/plans", "OPTIONS", preflight_headers)
    require_status(preflight, {200, 204}, "API CORS preflight")
    require_header(
        preflight,
        "Access-Control-Allow-Origin",
        static_origin,
        "API CORS preflight",
    )
    require_tokens(
        preflight.headers.get("access-control-allow-methods", ""),
        {"post"},
        "API CORS methods",
    )
    require_tokens(
        preflight.headers.get("access-control-allow-headers", ""),
        {"content-type", "idempotency-key"},
        "API CORS headers",
    )

    hostile = requester(
        api_url + "/api/v1/plans",
        "OPTIONS",
        {**preflight_headers, "Origin": "https://deployment-check.invalid"},
    )
    if hostile.headers.get("access-control-allow-origin", "").lower() == (
        "https://deployment-check.invalid"
    ):
        raise DeploymentCheckError("API reflects an untrusted CORS origin")

    return [
        "static security and cache headers",
        "frontend API configuration",
        "service-worker revalidation",
        "API liveness and SQLite readiness",
        "exact-origin CORS policy",
    ]


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Audit a deployed HeatShift client and optional API"
    )
    parser.add_argument("--static-url", required=True)
    parser.add_argument("--api-url", required=True)
    parser.add_argument(
        "--allow-http",
        action="store_true",
        help="Allow HTTP only for localhost/loopback verification",
    )
    args = parser.parse_args()
    try:
        checks = audit_deployment(
            args.static_url,
            args.api_url,
            allow_http=args.allow_http,
        )
    except DeploymentCheckError as exc:
        parser.exit(1, f"Deployment check failed: {exc}\n")
    print("HeatShift deployment check passed:")
    for check in checks:
        print(f"- {check}")


if __name__ == "__main__":
    main()
