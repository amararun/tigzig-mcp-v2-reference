# Helpers - what `routers/v2.py` imports

`routers/v2.py` imports several Tigzig-internal helpers. They are NOT in this repo - you'd write equivalents for your stack. Here's what each one does so you can write a simple version.

## `tigzig_concurrency.get_real_client_ip(request)`

Returns the real client IP from the most-trusted forwarded header. Behind Cloudflare, parse `CF-Connecting-IP`. Behind any other CDN, use whichever header your edge sets.

Simple version:

```python
def get_real_client_ip(request) -> str:
    # Behind Cloudflare:
    cf = request.headers.get("cf-connecting-ip")
    if cf:
        return cf.strip()
    # Behind your own load balancer that sets X-Original-Client-IP:
    own = request.headers.get("x-original-client-ip")
    if own:
        return own.strip()
    # Generic forwarded chain - first hop is the real client:
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "0.0.0.0"
```

## `helpers.concurrency.check_concurrency` + `release_concurrency`

Per-IP slot cap to prevent a single client from monopolizing the DB connection pool. Default 6 concurrent requests per IP. Implemented as a `Counter` + an `asyncio.Lock`. If a 7th request arrives from the same IP while 6 are in flight, returns HTTP 429 with "Server is busy".

You may not need this at all if your DB has its own connection pool with backpressure. We added it because heavy MCP agents can spawn many parallel `get_series` calls.

Minimal sketch:

```python
import asyncio
from collections import Counter

_MAX_PER_IP = 6
_inflight = Counter()
_lock = asyncio.Lock()

async def check_concurrency(client_ip: str):
    async with _lock:
        if _inflight[client_ip] >= _MAX_PER_IP:
            raise HTTPException(status_code=429, detail="Server is busy")
        _inflight[client_ip] += 1

async def release_concurrency(client_ip: str):
    async with _lock:
        _inflight[client_ip] = max(0, _inflight[client_ip] - 1)
```

IMPORTANT: every `await check_concurrency(ip)` MUST be paired with `await release_concurrency(ip)` in a `finally:` block. Otherwise slots leak permanently and the IP gets stuck after ~6 calls.

## `helpers.duckdb_local.query_local_duckdb(sql, client_ip=None)`

Async wrapper that opens a read-only DuckDB connection, executes the query, and returns `{"columns": [...], "rows": [[...], ...]}`. Connections are pooled.

Trivial version:

```python
import duckdb
import asyncio

DB_PATH = "/path/to/your.duckdb"

async def query_local_duckdb(sql: str, client_ip=None) -> dict:
    loop = asyncio.get_event_loop()
    def _run():
        conn = duckdb.connect(DB_PATH, read_only=True)
        try:
            cur = conn.execute(sql)
            cols = [d[0] for d in cur.description] if cur.description else []
            rows = cur.fetchall()
            return {"columns": cols, "rows": [list(r) for r in rows]}
        finally:
            conn.close()
    return await loop.run_in_executor(None, _run)
```

For production behind a long-lived backend, use a connection pool (DuckDB allows multiple read-only connections concurrently).

## `helpers.validation.validate_date(s: str) -> str`

Validates and normalizes a `YYYY-MM-DD` date string. Returns the normalized string or raises `HTTPException(400, "invalid date")`.

```python
import re
from fastapi import HTTPException

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

def validate_date(s: str) -> str:
    if not s or not _DATE_RE.match(s):
        raise HTTPException(status_code=400, detail=f"Invalid date: {s!r}. Use YYYY-MM-DD.")
    return s
```

## `helpers.tremor_download_generator.*`

These are pre-generated-static-file helpers - `get_manifest()` reads the static `manifest.json`, `get_download_path()` resolves `(table, format) -> filesystem path`. They power the `/v2/download/*` aliases at the bottom of `v2.py`.

Out of scope for the MCP pattern itself. If you don't have a bulk-download surface yet, just delete the import line and remove the download endpoints from `v2.py`.

## `routers.tremor.*`

`v2.py` imports a handful of constants from the V1 Tremor router (download format list, table whitelist, paths). These are also tigzig-specific. Either inline the constants or strip the download endpoints entirely.

## Bottom line

The MCP-pattern parts of `v2.py` that matter:
- `_CATALOG` + `_CATEGORIES` (the YAML catalog loading)
- `COMPACT_MENU` + `_build_compact_menu()` (the menu baked into tool descriptions)
- `_LIST_INDICATORS_DESCRIPTION` and the other tool description strings
- `@router.get(... description=...)` decorators (FastAPI captures decorator args at registration time - this is THE place to put tool descriptions, NOT docstrings)
- The 4 endpoint handlers (`list_categories`, `list_indicators_in_category`, `find_indicator`, `get_series`)

Everything else - concurrency caps, IP forwarding, DuckDB driver, download aliases - is plumbing you'd write to fit your own stack.
