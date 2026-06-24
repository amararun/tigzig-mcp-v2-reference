"""V2 MCP mount block - excerpted from TIGZIG_API/app.py.

This is the relevant slice of our main FastAPI `app.py` that wires the V2
router (routers/v2.py) into a fastapi-mcp surface and mounts it on two
transports - Streamable HTTP and SSE - simultaneously.

REFERENCE CODE - copy what you need, adapt to your stack.

Three pieces shown:
  1. The Limiter (slowapi) used app-wide
  2. The graceful 429 handler (Retry-After header + path-aware suggestion)
  3. The FastApiMCP instance for V2 with both transports mounted

What's deliberately omitted:
  - APIMonitorMiddleware setup (tigzig-internal observability)
  - per-API filtered Swagger docs
  - CORS / health endpoints / static-asset routes
"""
from __future__ import annotations

import os
import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi_mcp import FastApiMCP
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded

# We use a shared helper that pulls the real client IP from the most-trusted
# forwarded header chain (CF-Connecting-IP > X-Original-Client-IP >
# X-Forwarded-For first hop). For your stack just write your own; signature
# is `get_client_ip(request: Request) -> str`.
# from tigzig_concurrency import get_real_client_ip as get_client_ip
def get_client_ip(request: Request) -> str:
    # Trivial fallback - for production behind Cloudflare, parse
    # CF-Connecting-IP. See helpers/README.md.
    return request.client.host if request.client else "0.0.0.0"


_CORS_HEADERS = {
    "access-control-allow-origin": "*",
    "access-control-allow-methods": "GET",
    "access-control-allow-headers": "*",
}


# ---------------- App + Limiter ----------------

app = FastAPI(
    title="Your Public API",
    description=(
        "Tigzig V2 reference - replace this description with your own. The "
        "real one at api.tigzig.com lists per-app rate limits + 429 behavior."
    ),
    version="3.x.x",
)

# App-level default rate limit (applied to undecorated endpoints).
# Each router defines its own per-route limits.
RATE_LIMIT = os.getenv("RATE_LIMIT", "50/minute")

limiter = Limiter(key_func=get_client_ip, default_limits=[RATE_LIMIT])
# NOTE: headers_enabled=True is a trap - it requires every rate-limited
# endpoint to take a `response: Response` arg. The 429 handler below
# delivers Retry-After + body suggestion without that refactor.

app.state.limiter = limiter


# ---------------- Graceful 429 handler ----------------

async def _rate_limit_handler(request: Request, exc: RateLimitExceeded):
    """When rate-limited, return Retry-After: 60 + body with path-aware
    suggestion. The most common right answer to 'I'm hitting limits' is
    'use the bulk download instead of paginating' - surface that inline."""
    detail = str(exc.detail) if hasattr(exc, "detail") else ""
    retry_after = 60
    path = request.url.path

    if path.startswith("/v2/series") or "/v1/series" in path:
        suggestion = (
            "For multi-indicator or long-history pulls use the bulk download "
            "endpoints instead of paginating: /v2/download/all (full dataset) "
            "or /v2/download/{table}?format=parquet (one table)."
        )
    elif "/download/" in path or "/downloads/" in path:
        suggestion = (
            "Download requests are rate-limited to protect the file cache. "
            "Use /v2/downloads/manifest to see when files were last refreshed."
        )
    else:
        suggestion = (
            "Honor the Retry-After header and reduce request rate. For heavy "
            "data pulls see /v2/download/all (full dataset in one file)."
        )

    return JSONResponse(
        status_code=429,
        content={
            "detail": "Rate limit exceeded",
            "limit": detail,
            "retry_after_seconds": retry_after,
            "suggestion": suggestion,
            "limits_doc": "https://api.tigzig.com/v2/",
        },
        headers={**_CORS_HEADERS, "Retry-After": str(retry_after)},
    )


app.add_exception_handler(RateLimitExceeded, _rate_limit_handler)


# ---------------- Include V2 router ----------------
# (See routers/v2.py)
# from routers import v2 as _v2_module
# app.include_router(_v2_module.router)


# ---------------- V2 MCP server ----------------
# Distinct from any V1 / domain-specific MCP servers you may also mount.
# V2 exposes 4 operations (the 4 tools agents call). Both transports
# mount from the SAME FastApiMCP instance - same tools, same descriptions,
# different wire protocol. Streamable HTTP is the modern default; SSE is
# legacy fallback for older clients.

# _v2_mcp = FastApiMCP(
#     app,
#     name="Tigzig V2 Unified Data Surface",
#     description=_v2_module.V2_SERVER_INSTRUCTIONS,
#     include_operations=[
#         "list_categories",
#         "list_indicators_in_category",
#         "find_indicator",
#         "v2_get_series",
#     ],
#     describe_all_responses=True,
#     describe_full_response_schema=True,
#     # ASGI in-process transport - critical for header forwarding + no
#     # double-network-hop. The MCP server calls our FastAPI routes
#     # in-process via httpx ASGITransport.
#     http_client=httpx.AsyncClient(
#         transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
#         base_url="http://apiserver",
#         timeout=60.0,
#     ),
#     # Forward these headers from the MCP client through to our FastAPI
#     # routes so rate-limiting + IP-based audit logging see the real IP.
#     headers=[
#         "authorization",
#         "x-original-client-ip",
#         "cf-connecting-ip",
#         "x-forwarded-for",
#         "x-real-ip",
#     ],
# )
# # Mount BOTH transports.
# _v2_mcp.mount_http(mount_path="/v2/mcp/http")
# _v2_mcp.mount_sse(mount_path="/v2/mcp/sse")


# ---------------- IMPORTANT: streaming-middleware gotcha ----------------
# If you use any BaseHTTPMiddleware (request-logging, observability,
# RequestLoggingMiddleware), EXCLUDE /mcp paths or it will silently break
# streaming responses. Pure-ASGI middleware is fine.
#
# app.add_middleware(
#     YourLoggingMiddleware,
#     exclude_prefixes=("/v2/mcp", "/tremor/v1/mcp", "/vigil/v1/mcp"),
# )
