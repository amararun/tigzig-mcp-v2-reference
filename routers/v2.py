"""Tigzig V2 unified MCP surface.

================================================================
REFERENCE CODE - NOT A RUNNABLE PROJECT
================================================================
This is the actual V2 router behind https://api.tigzig.com/v2/.
It imports several Tigzig-internal helpers (concurrency caps, IP
forwarding, DuckDB driver) that are NOT in this repo. Treat this as
a reference for the V2 progressive-disclosure pattern - copy what
you need, adapt to your stack. See ./README.md for the architecture
notes and ./helpers/README.md for what the imported helpers do.

The HEART of V2 is the 4 tools below:
  list_categories                  -> the 8-category menu
  list_indicators_in_category      -> per-category catalog WITH notes
  find_indicator                   -> cross-category fuzzy search
  v2_get_series                    -> wide-format time series, json | tsv

The download/* endpoints at the bottom are tigzig-specific aliases over
pre-generated static files - useful as reference but not strictly part
of the MCP pattern itself.
================================================================

Phase 1: wraps the existing macro_tracker.duckdb (the same DB Tremor V1 reads)
with a category-first navigation pattern. Two MCP tools:

  list_indicators_in_category(category) -> indicator metadata for that category
  get_series(indicator, ...)              -> actual time series

The category list is NOT a separate tool. It's baked into the MCP server
"instructions" field at registration time (see app.py) so an agent that
loads this server sees the full menu at tool-discovery time with no tool
call needed.

V2 lives ALONGSIDE Tremor V1; both remain available. V1 is the right shape
when an agent wants the full ~290-indicator catalog in one shot. V2 is the
right shape when an agent wants progressive disclosure (pick a domain, then
indicators within it), which scales linearly as we add new categories in
Phase 2 (Bank NDFI account-level, MF NAV scheme-level, Vigil signals, etc.).

Catalog source: data/v2_catalog.yaml. Edit there to add/rename a category;
the router picks it up on next restart. No SQL changes needed in this file.
"""
from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Optional

import yaml
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, PlainTextResponse
from slowapi import Limiter
from tigzig_concurrency import get_real_client_ip as get_client_ip

from helpers.concurrency import check_concurrency, release_concurrency
from helpers.duckdb_local import query_local_duckdb as query_duckdb
from helpers.tremor_download_generator import (
    get_manifest as _get_tremor_manifest,
    get_download_path as _get_tremor_download_path,
)
from helpers.validation import validate_date
# V2 download endpoints serve the SAME files V1 serves - they're just thin
# aliases under the /v2/ prefix so consumers using V2 don't have to know V1's
# URL prefix. Constants below are imported from tremor.py to avoid drift.
from routers.tremor import (
    ALL_DOWNLOAD_FORMATS,
    DOWNLOAD_RATE_LIMIT,
    DOWNLOADS_DIR,
    MANIFEST_PATH,
    TABLE_DOWNLOAD_FORMATS,
    VALID_DOWNLOAD_TABLES,
)

logger = logging.getLogger(__name__)

RATE_LIMIT = "60/minute"
GLOBAL_RATE_LIMIT = "2000/minute"

limiter = Limiter(key_func=get_client_ip)

router = APIRouter(prefix="/v2", tags=["V2 - Unified Data Surface"])

_v2_global_key = lambda *args, **kwargs: "v2_global"


# ---------- Catalog load ----------

_CATALOG_PATH = Path(__file__).resolve().parent.parent / "data" / "v2_catalog.yaml"


def _load_catalog() -> dict:
    """Read v2_catalog.yaml. Fail loud if missing; this is the source of truth."""
    if not _CATALOG_PATH.exists():
        raise FileNotFoundError(
            f"V2 catalog not found at {_CATALOG_PATH}. "
            "Add the file or remove the V2 router mount."
        )
    with open(_CATALOG_PATH, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)
    cats = data.get("categories", [])
    if not cats:
        raise ValueError(f"V2 catalog has no categories: {_CATALOG_PATH}")
    return data


_CATALOG = _load_catalog()
_CATEGORIES = {c["id"]: c for c in _CATALOG["categories"]}

# Slug pattern matches the catalog 'id' values.
CATEGORY_SLUG_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,40}$")


# ---------- The category menu (server-instructions field, set in app.py) ----------
# This is the text that goes into the FastApiMCP `description=` constructor
# arg, which the MCP protocol surfaces as the server's "instructions" string
# at session init. An MCP client that respects that field will see this text
# at session start with no tool call. If a client ignores it, the agent's
# fallback path is the deliberate-error pattern in
# list_indicators_in_category: pass an unknown category and the response
# enumerates the valid ones.


def _build_compact_menu() -> str:
    """One line per category: id + one_liner. Used inside tool descriptions
    so the agent sees the menu at tool-discovery time (Claude.ai clients
    appear to not surface the MCP server `instructions` field, so we put
    the menu where it's most reliably visible: tool descriptions)."""
    lines = ["Categories:"]
    for c in _CATALOG["categories"]:
        lines.append(f"  {c['id']:<14} {c['one_liner']}")
    return "\n".join(lines)


COMPACT_MENU = _build_compact_menu()


def _build_server_instructions() -> str:
    """Brief, no-menu intro. Earlier version baked the full category menu
    here but a Claude.ai (Cowork) test confirmed the MCP `instructions`
    field is not surfaced to that client. The menu now lives in the
    individual tool descriptions below + a dedicated list_categories tool."""
    return (
        "Tigzig V2 - unified data API. Read-only access to multiple data "
        "domains via a single MCP surface. Call list_categories first to "
        "see the available domains, then list_indicators_in_category to "
        "expand any one of them, then v2_get_series to pull data. "
        "find_indicator(query) is a cross-category fuzzy-search shortcut."
    )


V2_SERVER_INSTRUCTIONS = _build_server_instructions()


# ---------- REST endpoint: catalog (cheap, for inspection / Cowork sanity) ----------


@router.get(
    "/",
    summary="V2 catalog - lists every category with a one-liner",
    operation_id="v2_catalog",
)
@limiter.limit(RATE_LIMIT)
@limiter.shared_limit(GLOBAL_RATE_LIMIT, scope="v2_global", key_func=_v2_global_key)
async def catalog(request: Request):
    """V2 catalog entry point. Returns the categories list + tool surface
    summary. Convenient for humans to inspect; MCP agents see the same
    information via the server-instructions field at session init.
    """
    return {
        "version": _CATALOG.get("version", 1),
        "categories": [
            {"id": c["id"], "one_liner": c["one_liner"], "backend": c["backend"]}
            for c in _CATALOG["categories"]
        ],
        "tools": {
            "list_categories": {
                "path": "/v2/categories",
                "description": "List all V2 categories with one-liner descriptions. Start here if you don't know which domain a question lives in.",
            },
            "list_indicators_in_category": {
                "path": "/v2/categories/{category}/indicators",
                "description": "Returns indicator metadata for one category. Optional ?compact=true returns just {id, name, frequency, last_date}.",
            },
            "find_indicator": {
                "path": "/v2/find",
                "description": "Cross-category fuzzy substring search on indicator id and display name. Required: query. Optional: limit (default 50, max 200).",
            },
            "get_series": {
                "path": "/v2/series",
                "description": "Time series for one or more indicators. Wide-format pivot. Required: ids (comma-separated, max 10). Optional: from, to (YYYY-MM-DD), format (json | tsv).",
            },
        },
        "downloads": {
            "manifest": {
                "path": "/v2/downloads/manifest",
                "description": "File manifest with sizes, row counts, and generated_at timestamp. Iterate this instead of hard-coding filenames.",
            },
            "download_table": {
                "path": "/v2/download/{table_name}",
                "description": "One Tremor table as a pre-generated file. Tables: macro_indicators, stock_prices, indicator_config. 9 formats (csv/tsv/parquet/sqlite/duckdb + .gz / .zip variants).",
            },
            "download_all": {
                "path": "/v2/download/all",
                "description": "All 3 tables in one file. Formats: sqlite, sqlite.gz, duckdb, duckdb.gz. README.md inside.",
            },
        },
        "limits": {
            "per_ip_per_minute": 60,
            "per_ip_downloads_per_minute": 10,
            "max_ids_per_series_call": 10,
            "max_rows_per_response": 10000,
            "on_429": (
                "When you exceed a limit, the API returns HTTP 429 with "
                "Retry-After: 60 (honor it to back off cleanly) and a JSON body "
                "that names the limit hit + a path-aware suggestion."
            ),
            "heavy_pull_guidance": (
                "If you need many indicators or long history, use "
                "/v2/download/all (full dataset, one file) or "
                "/v2/download/{table}?format=parquet (one table). One request "
                "vs many small ones avoids rate limits entirely."
            ),
        },
        "notes": (
            "V2 is a progressive-disclosure surface. Pick a category, expand to "
            "its indicator catalog, then fetch data. Bulk downloads serve the "
            "same pre-generated files as V1's /tremor/v1/download/*. V1 "
            "(/tremor/v1/) remains operational for existing integrations."
        ),
    }


# ---------- REST endpoint: list indicators in a category ----------


_LIST_INDICATORS_DESCRIPTION = (
    "Returns metadata for every visible indicator in one Tigzig V2 category.\n\n"
    "Each indicator row carries: indicator_id, name, country, frequency, "
    "unit, source, source_series_id, seasonally_adjusted, first_date, "
    "last_date, record_count, and `notes` (free-text caveats: annualization "
    "rules, cumulative-vs-per-period semantics, base-year vintages, "
    "source-method discontinuities). READ THE NOTES before computing - they "
    "capture the gotchas that the name + unit fields alone don't convey. "
    "Pick which ids you need, then call v2_get_series with those ids.\n\n"
    "Tip: pass compact=true for big categories - returns just "
    "{indicator_id, name, frequency, last_date} per row (no notes), saves tokens.\n\n"
    + COMPACT_MENU + "\n\n"
    "Unknown category returns HTTP 404 with the valid list, so an agent "
    "that skipped list_categories can still recover."
)


@router.get(
    "/categories/{category}/indicators",
    summary="List indicators in a V2 category",
    description=_LIST_INDICATORS_DESCRIPTION,
    operation_id="list_indicators_in_category",
)
@limiter.limit(RATE_LIMIT)
@limiter.shared_limit(GLOBAL_RATE_LIMIT, scope="v2_global", key_func=_v2_global_key)
async def list_indicators_in_category(
    request: Request,
    category: str,
    compact: bool = Query(
        False,
        description="If true, return {indicator_id, name, frequency, last_date} only. "
                    "Lighter payload for big categories.",
    ),
):
    """The user-facing description lives in the @router.get decorator's
    description= arg (FastAPI captures decorator args at registration time).
    See _LIST_INDICATORS_DESCRIPTION at the top of this module.
    """
    if not CATEGORY_SLUG_PATTERN.match(category or ""):
        raise HTTPException(status_code=400, detail=f"Invalid category slug: {category!r}")

    cat_def = _CATEGORIES.get(category)
    if cat_def is None:
        valid = sorted(_CATEGORIES.keys())
        raise HTTPException(
            status_code=404,
            detail=(
                f"Unknown category {category!r}. "
                f"Valid categories: {', '.join(valid)}. "
                "GET /v2/ for the full menu with one-liners."
            ),
        )

    client_ip = get_client_ip(request)
    await check_concurrency(client_ip)
    try:
        backend = cat_def.get("backend", "time_series")
        if backend == "time_series":
            sql_filter = cat_def["sql_filter"]
            sql = f"""
                SELECT
                    m.indicator                                AS indicator_id,
                    MAX(COALESCE(c.display_name, m.indicator_name)) AS name,
                    MAX(m.country)                              AS country,
                    MAX(m.category)                             AS source_category,
                    MAX(m.frequency)                            AS frequency,
                    MAX(m.unit)                                 AS unit,
                    MAX(m.source)                               AS source,
                    MAX(m.source_series_id)                     AS source_series_id,
                    BOOL_AND(COALESCE(m.seasonally_adj, FALSE)) AS seasonally_adjusted,
                    MIN(m.date)                                 AS first_date,
                    MAX(m.date)                                 AS last_date,
                    COUNT(*)                                    AS record_count,
                    MAX(c.notes)                                AS notes
                FROM macro_indicators m
                JOIN indicator_config c USING (indicator)
                WHERE c.visible = TRUE AND ({sql_filter})
                GROUP BY m.indicator
                ORDER BY m.indicator
            """
        elif backend == "market_prices":
            sql = """
                SELECT
                    symbol                AS indicator_id,
                    MAX(symbol_name)      AS name,
                    'GLOBAL'              AS country,
                    MAX(asset_class)      AS source_category,
                    'daily'               AS frequency,
                    'price'               AS unit,
                    MAX(source)           AS source,
                    symbol                AS source_series_id,
                    FALSE                 AS seasonally_adjusted,
                    MIN(date)             AS first_date,
                    MAX(date)             AS last_date,
                    COUNT(*)              AS record_count,
                    NULL                  AS notes
                FROM stock_prices
                GROUP BY symbol
                ORDER BY symbol
            """
        else:
            raise HTTPException(
                status_code=500, detail=f"V2 backend {backend!r} not implemented yet"
            )

        result = await query_duckdb(sql, client_ip=client_ip)
    finally:
        await release_concurrency(client_ip)

    rows = result.get("rows") or []
    cols = result.get("columns") or []
    indicators = [dict(zip(cols, r)) for r in rows]
    # Dates land as either date objects or ISO strings depending on driver;
    # normalize to ISO strings so JSON serialization is consistent.
    for ind in indicators:
        for k in ("first_date", "last_date"):
            v = ind.get(k)
            if v is not None and not isinstance(v, str):
                ind[k] = str(v)
    if compact:
        indicators = [
            {
                "indicator_id": i["indicator_id"],
                "name": i.get("name"),
                "frequency": i.get("frequency"),
                "last_date": i.get("last_date"),
            }
            for i in indicators
        ]
    return {
        "category": category,
        "one_liner": cat_def["one_liner"],
        "backend": backend,
        "count": len(indicators),
        "compact": compact,
        "indicators": indicators,
    }


# ---------- REST endpoint: list categories (Cowork ask) ----------


@router.get(
    "/categories",
    summary="List all V2 categories with one-liner descriptions",
    description=(
        "Returns the full menu of Tigzig V2 categories with a one-line summary "
        "of each. Call this first when you don't know which domain a question "
        "lives in. Then call list_indicators_in_category to expand any.\n\n"
        + COMPACT_MENU
    ),
    operation_id="list_categories",
)
@limiter.limit(RATE_LIMIT)
@limiter.shared_limit(GLOBAL_RATE_LIMIT, scope="v2_global", key_func=_v2_global_key)
async def list_categories(request: Request):
    """One row per category: id, one_liner, backend type. Cheap (in-memory)."""
    return {
        "count": len(_CATALOG["categories"]),
        "categories": [
            {
                "id": c["id"],
                "one_liner": c["one_liner"],
                "backend": c["backend"],
            }
            for c in _CATALOG["categories"]
        ],
    }


# ---------- REST endpoint: cross-category indicator search (Cowork ask) ----------


@router.get(
    "/find",
    summary="Cross-category indicator search by id substring or name",
    description=(
        "Substring search over indicator IDs and display names across ALL V2 "
        "categories. Use this when you know what you want but not which "
        "category it lives in (e.g. 'usdinr', 'shiller', 'cape', 'nominal').\n\n"
        "Returns: {indicator_id, name, category, country, frequency, "
        "first_date, last_date}. Match is case-insensitive substring on "
        "indicator_id OR display name. The `category` field on each hit "
        "tells you which V2 category to call list_indicators_in_category "
        "or v2_get_series against."
    ),
    operation_id="find_indicator",
)
@limiter.limit(RATE_LIMIT)
@limiter.shared_limit(GLOBAL_RATE_LIMIT, scope="v2_global", key_func=_v2_global_key)
async def find_indicator(
    request: Request,
    query: str = Query(..., min_length=2, max_length=60,
                       description="Substring to match against indicator_id or display name."),
    limit: int = Query(50, ge=1, le=200,
                       description="Max results to return."),
):
    """Search every V2 category's catalog and return all matches with their
    home category. Idea is the agent can say 'I want X' without knowing
    which category X lives in - this tool is the bridge."""
    q = query.strip().lower()
    if not q or not re.match(r"^[a-z0-9_\-^=.\s]+$", q):
        raise HTTPException(status_code=400, detail="Invalid query")
    q_esc = q.replace("'", "''")

    client_ip = get_client_ip(request)
    await check_concurrency(client_ip)
    try:
        # Union: macro_indicators (visible) + stock_prices, both filtered
        # to fuzzy-match on id OR display name. Annotate each row with the
        # V2 category it belongs to so the agent can pivot to
        # list_indicators_in_category or v2_get_series.
        cat_clauses = []
        for c in _CATALOG["categories"]:
            cat_id = c["id"]
            backend = c.get("backend", "time_series")
            if backend == "time_series":
                cat_clauses.append(
                    f"SELECT '{cat_id}' AS category, m.indicator AS indicator_id, "
                    f"MAX(COALESCE(c.display_name, m.indicator_name)) AS name, "
                    f"MAX(m.country) AS country, MAX(m.frequency) AS frequency, "
                    f"MIN(m.date) AS first_date, MAX(m.date) AS last_date "
                    f"FROM macro_indicators m JOIN indicator_config c USING(indicator) "
                    f"WHERE c.visible = TRUE AND ({c['sql_filter']}) "
                    f"AND (LOWER(m.indicator) LIKE '%{q_esc}%' "
                    f"     OR LOWER(COALESCE(c.display_name, m.indicator_name)) LIKE '%{q_esc}%') "
                    f"GROUP BY m.indicator"
                )
            elif backend == "market_prices":
                cat_clauses.append(
                    f"SELECT '{cat_id}' AS category, symbol AS indicator_id, "
                    f"MAX(symbol_name) AS name, 'GLOBAL' AS country, 'daily' AS frequency, "
                    f"MIN(date) AS first_date, MAX(date) AS last_date "
                    f"FROM stock_prices "
                    f"WHERE LOWER(symbol) LIKE '%{q_esc}%' OR LOWER(symbol_name) LIKE '%{q_esc}%' "
                    f"GROUP BY symbol"
                )
        sql = (
            "WITH hits AS (\n"
            + "\n  UNION ALL\n".join(cat_clauses)
            + f"\n)\nSELECT * FROM hits ORDER BY indicator_id LIMIT {limit}"
        )
        result = await query_duckdb(sql, client_ip=client_ip)
    finally:
        await release_concurrency(client_ip)

    rows = result.get("rows") or []
    cols = result.get("columns") or []
    matches = [dict(zip(cols, r)) for r in rows]
    for m in matches:
        for k in ("first_date", "last_date"):
            v = m.get(k)
            if v is not None and not isinstance(v, str):
                m[k] = str(v)
    return {
        "query": query,
        "limit": limit,
        "count": len(matches),
        "matches": matches,
    }


# ---------- REST endpoint: get_series ----------


_GET_SERIES_DESCRIPTION = (
    "Returns wide-format time series: one row per date, one column per "
    "indicator. Works seamlessly across V2 backends - mix macro indicators "
    "and market prices in one call.\n\n"
    "Required: ids (comma-separated, max 10). Optional: from + to "
    "(YYYY-MM-DD), format (json | tsv).\n\n"
    "Use format=tsv for long / daily series to save tokens - much lighter "
    "than the default JSON. The TSV body has this shape:\n"
    "  # meta: count=N unknown=[id1,...] empty=[id1,...]\n"
    "  date<TAB>id1<TAB>id2<TAB>...\n"
    "  YYYY-MM-DD<TAB>val<TAB>val<TAB>...\n"
    "First line is always a '#' meta comment - same unknown/empty signals as "
    "the JSON path. Most TSV parsers skip '#' lines (pandas: comment='#'; "
    "duckdb read_csv: SKIP). The HTTP headers X-V2-Unknown-Ids / X-V2-Empty-Ids "
    "/ X-V2-Count also carry this info for REST consumers.\n\n"
    "JSON response includes meta.unknown_ids (ids not in any V2 catalog) "
    "and meta.empty_ids (ids that exist but returned no rows in the date "
    "range). Use these to distinguish 'typo' from 'no data here'."
)


@router.get(
    "/series",
    summary="Get time-series data for one or more V2 indicators (wide format)",
    description=_GET_SERIES_DESCRIPTION,
    operation_id="v2_get_series",
)
@limiter.limit(RATE_LIMIT)
@limiter.shared_limit(GLOBAL_RATE_LIMIT, scope="v2_global", key_func=_v2_global_key)
async def get_series(
    request: Request,
    ids: str = Query(..., description="Comma-separated indicator ids. Max 10."),
    from_date: Optional[str] = Query(None, alias="from", description="YYYY-MM-DD"),
    to_date: Optional[str] = Query(None, alias="to", description="YYYY-MM-DD"),
    format: str = Query(
        "json",
        description="Response format: 'json' (default, wide-pivot with meta) or "
                    "'tsv' (tab-separated; meta goes into response headers).",
    ),
):
    """The user-facing description lives in the @router.get decorator's
    description= arg. See _GET_SERIES_DESCRIPTION at the top of this section.
    """
    raw_ids = [x.strip() for x in (ids or "").split(",") if x.strip()]
    if not raw_ids:
        raise HTTPException(status_code=400, detail="At least one id is required")
    if len(raw_ids) > 10:
        raise HTTPException(status_code=400, detail="Max 10 indicator ids per call")
    for i in raw_ids:
        # Match V1's pattern: lowercase letters/digits/underscore/hyphen, plus
        # uppercase for market symbols (stock_prices.symbol uses ^GSPC etc.).
        if not re.match(r"^[A-Za-z0-9_\-\^=.]{1,60}$", i):
            raise HTTPException(status_code=400, detail=f"Invalid indicator id: {i!r}")

    fmt = (format or "json").lower()
    if fmt not in ("json", "tsv"):
        raise HTTPException(status_code=400, detail="format must be 'json' or 'tsv'")

    if from_date:
        validate_date(from_date)
    if to_date:
        validate_date(to_date)

    client_ip = get_client_ip(request)
    await check_concurrency(client_ip)
    try:
        ids_quoted = ",".join(f"'{i}'" for i in raw_ids)

        # Discover which ids exist in either backend (visible-filtered for macro).
        mk_check = await query_duckdb(
            f"SELECT DISTINCT symbol FROM stock_prices WHERE symbol IN ({ids_quoted})",
            client_ip=client_ip,
        )
        market_ids_present = {r[0] for r in (mk_check.get("rows") or [])}

        macro_check = await query_duckdb(
            f"SELECT DISTINCT m.indicator FROM macro_indicators m "
            f"JOIN indicator_config c USING(indicator) "
            f"WHERE c.visible = TRUE AND m.indicator IN ({ids_quoted})",
            client_ip=client_ip,
        )
        macro_ids_present = {r[0] for r in (macro_check.get("rows") or [])}

        all_known = market_ids_present | macro_ids_present
        unknown_ids = [i for i in raw_ids if i not in all_known]
        macro_ids = [i for i in raw_ids if i in macro_ids_present and i not in market_ids_present]
        market_ids = [i for i in raw_ids if i in market_ids_present]

        union_parts = []
        if macro_ids:
            mids_quoted = ",".join(f"'{i}'" for i in macro_ids)
            union_parts.append(
                f"SELECT m.indicator AS series, m.date AS date, m.value AS value "
                f"FROM macro_indicators m JOIN indicator_config c USING(indicator) "
                f"WHERE c.visible = TRUE AND m.indicator IN ({mids_quoted})"
            )
        if market_ids:
            mkids_quoted = ",".join(f"'{i}'" for i in market_ids)
            union_parts.append(
                f"SELECT symbol AS series, date AS date, close AS value "
                f"FROM stock_prices WHERE symbol IN ({mkids_quoted})"
            )

        if not union_parts:
            # All ids unknown
            if fmt == "tsv":
                meta_unknown = ",".join(unknown_ids)
                body = (
                    f"# meta: count=0 unknown=[{meta_unknown}] empty=[]\n"
                    "date\t" + "\t".join(raw_ids) + "\n"
                )
                return PlainTextResponse(
                    body,
                    headers={
                        "X-V2-Unknown-Ids": ",".join(unknown_ids),
                        "X-V2-Empty-Ids": "",
                        "X-V2-Count": "0",
                    },
                )
            return {
                "ids": raw_ids,
                "from": from_date,
                "to": to_date,
                "count": 0,
                "data": [],
                "meta": {
                    "unknown_ids": unknown_ids,
                    "empty_ids": [],
                    "warning": (
                        "None of the requested ids are visible in V2. "
                        "Try find_indicator(query=...) to search across categories."
                    ),
                },
            }

        where_extra = []
        if from_date:
            where_extra.append(f"date >= '{from_date}'")
        if to_date:
            where_extra.append(f"date <= '{to_date}'")
        extra_sql = (" WHERE " + " AND ".join(where_extra)) if where_extra else ""

        # Pivot to wide format
        present_ids = [i for i in raw_ids if i in (set(macro_ids) | set(market_ids))]
        pivot_cols = ", ".join(
            f"MAX(CASE WHEN series = '{i}' THEN value END) AS \"{i}\"" for i in present_ids
        )
        sql = (
            f"WITH long AS (\n"
            + "\n  UNION ALL\n".join(union_parts)
            + f"\n)\nSELECT date, {pivot_cols} FROM long{extra_sql} "
            f"GROUP BY date ORDER BY date"
        )
        result = await query_duckdb(sql, client_ip=client_ip)
    finally:
        await release_concurrency(client_ip)

    rows = result.get("rows") or []
    cols = result.get("columns") or []
    if len(rows) > 10000:
        rows = rows[-10000:]

    # Determine which ids returned at least one non-null value (empty_ids =
    # present in catalog but no rows in the date range / all-null column).
    non_null_seen = {c: False for c in cols if c != "date"}
    for r in rows:
        for idx, col in enumerate(cols):
            if col == "date":
                continue
            if r[idx] is not None:
                non_null_seen[col] = True
    empty_present = [c for c, seen in non_null_seen.items() if not seen]
    # An id is "empty" if it was present in the catalog but no non-null data
    # came back. unknown_ids stays separate.
    known_present_ids = set(macro_ids) | set(market_ids)
    empty_ids = [i for i in raw_ids if i in known_present_ids and i in empty_present]

    if fmt == "tsv":
        # Write TSV with date + one col per requested id (in the original order).
        # Missing ids get blank cols so the user knows which they asked for.
        col_order = ["date"] + raw_ids
        out_lines = []
        # Meta comment line. Always emitted (even when clean) so an MCP agent
        # has a deterministic signal - through MCP the HTTP headers don't reach
        # the tool result, so the body is the only channel. Most TSV parsers
        # skip '#' comment lines (pandas: comment='#', duckdb read_csv: SKIP).
        meta_unknown = ",".join(unknown_ids) if unknown_ids else ""
        meta_empty = ",".join(empty_ids) if empty_ids else ""
        out_lines.append(
            f"# meta: count={len(rows)} unknown=[{meta_unknown}] empty=[{meta_empty}]"
        )
        out_lines.append("\t".join(col_order))
        # Build dict per row for easier missing-id handling
        for r in rows:
            row_d = dict(zip(cols, r))
            d = row_d.get("date")
            if d is not None and not isinstance(d, str):
                d = str(d)
            parts = [d or ""]
            for i in raw_ids:
                v = row_d.get(i)
                parts.append("" if v is None else (str(v)))
            out_lines.append("\t".join(parts))
        body = "\n".join(out_lines) + "\n"
        return PlainTextResponse(
            body,
            headers={
                "X-V2-Unknown-Ids": ",".join(unknown_ids),
                "X-V2-Empty-Ids": ",".join(empty_ids),
                "X-V2-Count": str(len(rows)),
            },
        )

    # JSON path
    data = []
    for r in rows:
        row = dict(zip(cols, r))
        d = row.get("date")
        if d is not None and not isinstance(d, str):
            row["date"] = str(d)
        data.append(row)
    return {
        "ids": raw_ids,
        "from": from_date,
        "to": to_date,
        "count": len(data),
        "data": data,
        "meta": {
            "unknown_ids": unknown_ids,
            "empty_ids": empty_ids,
            "format": fmt,
            "hint": (
                "unknown_ids = id is not visible anywhere in V2 (typo, hidden, "
                "or not yet loaded). empty_ids = id is in a category catalog "
                "but returned no rows in this date range. Use "
                "find_indicator(query) to disambiguate."
                if (unknown_ids or empty_ids)
                else None
            ),
        },
    }


# ============================================================================
# Bulk downloads - thin aliases under /v2/ pointing at V1's existing files
# ============================================================================
# These endpoints serve the SAME pre-generated files V1 serves. Same generator,
# same files on disk at /data/api-static/tremor/downloads/, same manifest.
# We expose them under /v2/ so consumers using V2 don't need to know V1's URL
# prefix - publishing surfaces can document a single base of /v2/ for everything.
# (Generation is admin-only and stays at POST /tremor/v1/generate-downloads -
# no point duplicating the trigger; both prefixes point at one generator.)


@router.get(
    "/downloads/manifest",
    summary="Manifest of pre-generated download files (sizes, row counts, generated_at)",
    description=(
        "Returns the manifest of pre-generated bulk download files. The "
        "manifest is the source of truth - iterate over it instead of "
        "hard-coding filenames, so future tables auto-appear without "
        "breaking client code.\n\n"
        "Same files served by V1's /tremor/v1/downloads/manifest - V2 is "
        "just a URL alias so V2 consumers don't need to know V1's prefix."
    ),
    operation_id="v2_downloads_manifest",
)
@limiter.limit(RATE_LIMIT)
@limiter.shared_limit(GLOBAL_RATE_LIMIT, scope="v2_global", key_func=_v2_global_key)
async def v2_downloads_manifest(request: Request):
    manifest = _get_tremor_manifest(MANIFEST_PATH)
    if not manifest:
        raise HTTPException(
            status_code=404,
            detail=(
                "Download files not yet generated. "
                "Admin should trigger POST /tremor/v1/generate-downloads."
            ),
        )
    return manifest


@router.api_route(
    "/download/all",
    methods=["GET", "HEAD"],
    summary="Download ALL Tremor tables in one file (sqlite or duckdb)",
    description=(
        "Single file with macro_indicators (visible-filtered), stock_prices, "
        "and indicator_config (data dictionary). README.md inside the zip.\n\n"
        "Formats: sqlite (default, .db.zip), sqlite.gz, duckdb (.duckdb.zip), "
        "duckdb.gz. CSV/TSV/Parquet are per-table only - use /v2/download/{table}.\n\n"
        "Same file served by V1's /tremor/v1/download/all."
    ),
    operation_id="v2_download_all",
)
@limiter.limit(DOWNLOAD_RATE_LIMIT)
@limiter.shared_limit(GLOBAL_RATE_LIMIT, scope="v2_global", key_func=_v2_global_key)
async def v2_download_all(
    request: Request,
    format: str = Query(
        "sqlite",
        description=(
            "One-file-everything format. Choose: sqlite (default, .db.zip), "
            "sqlite.gz, duckdb (.duckdb.zip), duckdb.gz. CSV/TSV/Parquet are "
            "per-table only (use /v2/download/{table_name})."
        ),
        enum=["sqlite", "sqlite.gz", "duckdb", "duckdb.gz"],
    ),
):
    fmt = format.lower()
    info = ALL_DOWNLOAD_FORMATS.get(fmt)
    if not info:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid format. Choose: {', '.join(ALL_DOWNLOAD_FORMATS.keys())}",
        )
    path = _get_tremor_download_path(DOWNLOADS_DIR, info["filename"])
    if not path:
        raise HTTPException(
            status_code=404,
            detail=(
                "Download file not yet generated. "
                "Admin should trigger POST /tremor/v1/generate-downloads."
            ),
        )
    return FileResponse(path, media_type=info["media_type"], filename=info["filename"])


@router.api_route(
    "/download/{table_name}",
    methods=["GET", "HEAD"],
    summary="Download one Tremor table as a pre-generated file",
    description=(
        "Available tables (visible-filtered):\n"
        "- macro_indicators: long-format time series, ~290 visible indicators\n"
        "- stock_prices: daily OHLCV for 16 market symbols\n"
        "- indicator_config: data dictionary (display name, source, notes per indicator)\n\n"
        "Formats: csv (zip), csv.gz, tsv (zip), tsv.gz, parquet (default), "
        "sqlite (.db.zip), sqlite.gz, duckdb (.duckdb.zip), duckdb.gz.\n\n"
        "Same files served by V1's /tremor/v1/download/{table_name}."
    ),
    operation_id="v2_download_table",
)
@limiter.limit(DOWNLOAD_RATE_LIMIT)
@limiter.shared_limit(GLOBAL_RATE_LIMIT, scope="v2_global", key_func=_v2_global_key)
async def v2_download_table(
    request: Request,
    table_name: str,
    format: str = Query(
        "parquet",
        description=(
            "File format. Choose: csv (zip), csv.gz, tsv (zip), tsv.gz, "
            "parquet (default), sqlite (.db.zip), sqlite.gz, duckdb (.duckdb.zip), duckdb.gz."
        ),
        enum=["csv", "csv.gz", "tsv", "tsv.gz", "parquet", "sqlite", "sqlite.gz", "duckdb", "duckdb.gz"],
    ),
):
    if table_name not in VALID_DOWNLOAD_TABLES:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unknown table: {table_name!r}. "
                f"Available: {sorted(VALID_DOWNLOAD_TABLES)}"
            ),
        )
    fmt = format.lower()
    info = TABLE_DOWNLOAD_FORMATS.get(fmt)
    if not info:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid format. Choose: {', '.join(TABLE_DOWNLOAD_FORMATS.keys())}",
        )
    filename = f"{table_name}{info['suffix']}"
    path = _get_tremor_download_path(DOWNLOADS_DIR, filename)
    if not path:
        raise HTTPException(
            status_code=404,
            detail=(
                f"Download file '{filename}' not found. "
                "Admin should trigger POST /tremor/v1/generate-downloads."
            ),
        )
    return FileResponse(path, media_type=info["media_type"], filename=filename)
