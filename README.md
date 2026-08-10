⚠️ **This repo is archived and no longer maintained.** It stays up as reference code for the build guides. No updates, including security updates, so review before you use any of it anywhere serious. The live apps run on newer, hardened versions of this code.

# Tigzig MCP v2 - Reference Code

The wrapper code behind [api.tigzig.com/v2/](https://api.tigzig.com/v2/) - the Tigzig V2 MCP server that exposes ~330 macro / credit / valuation / insurance / India / global / markets / FX indicators across 8 categories to AI agents (Claude.ai connectors, Cursor, Continue, anything that speaks MCP).

> **THIS IS REFERENCE CODE, NOT A RUNNABLE PROJECT.**
>
> The intent is to show you the *pattern* we shipped to production - the catalog YAML, the 4-tool progressive-disclosure design, the MCP mount block, and the conventions that made AI agents actually USE the server correctly. Copy what you need, adapt to your stack. Don't expect `pip install + uvicorn app:app` to just work - several imports point at internal Tigzig helpers (concurrency caps, IP forwarding, DB drivers) that aren't in this repo.

If you want the live, running server, talk to it at:
- REST: `https://api.tigzig.com/v2/`
- MCP Streamable HTTP: `https://api.tigzig.com/v2/mcp/http`
- MCP SSE (legacy): `https://api.tigzig.com/v2/mcp/sse`
- Swagger UI: `https://api.tigzig.com/v2/docs`

If you want to build your own wrapper on YOUR data, this is the reference.

## Why V2 (the progressive-disclosure pattern)

V1 (still alive at `api.tigzig.com/tremor/v1/`) was the flat-catalog shape: ONE tool whose description baked the FULL ~290-indicator directory inline. Worked great until the menu got too big and we wanted multi-domain coverage (macro + credit + India + insurance + markets + FX).

V2 is the scale-out shape - 4 tools the agent navigates:

```
list_categories()                                  -> 8 categories with one-liners
list_indicators_in_category(category, compact?)    -> per-category catalog (with NOTES)
find_indicator(query, limit?)                      -> cross-category fuzzy search
v2_get_series(ids, from?, to?, format?)            -> the actual time series
```

Session-init token weight dropped from **~7,854 to ~1,383** (82% reduction) and we got: multi-domain support, per-category metadata richness, and easy "add a new domain" workflow (one YAML entry, no router rewrite).

## What's in this repo

| File | What it is |
|---|---|
| `routers/v2.py` | The full V2 router - 4 tools + catalog loading + the compact menu pattern + TSV-with-meta-comment format. The heart of it. |
| `data/v2_catalog.yaml` | Categories source of truth. 8 entries today. Add a domain = add a YAML block. |
| `app_excerpt.py` | The FastApiMCP mount block from the main `app.py` - shows how V2 gets wired to both Streamable HTTP and SSE transports. |
| `helpers/README.md` | Pointers to the internal helpers v2.py imports (validation, concurrency caps, DuckDB driver) - WHAT they do, so you can write equivalents for your stack. |
| `data/sample_indicator_metadata_with_notes.md` | One real category's worth of metadata responses showing the per-row shape including the `notes` field that captures sharp-edges (annualization recipes, cumulative-vs-per-period, base-year vintages). |
| `LICENSE` | MIT |

## Patterns worth stealing

1. **Catalog as YAML, not Python.** `data/v2_catalog.yaml` is the source of truth. Adding a category is a YAML edit + container restart - no SQL changes, no router rewrite.

2. **Menu lives in TOOL DESCRIPTIONS, not the MCP `serverInfo.instructions` field.** Claude.ai consumer does not surface server instructions to the agent. We empirically verified this. Bake the category menu into the description of every discovery tool.

3. **TSV body opens with `# meta:` comment line.** HTTP headers do NOT reach an MCP agent (tool result = response body only). So `X-V2-Unknown-Ids` etc. are invisible. The fix: prepend `# meta: count=N unknown=[...] empty=[...]` to every TSV body. Most TSV parsers respect `#` comments (pandas: `comment='#'`; DuckDB: `SKIP`).

4. **Per-indicator `notes` field carries the sharp-edges.** Field name is misleadingly generic - this is where annualization recipes, cumulative-vs-per-period semantics, base-year vintages, and source-method discontinuities live. Agents READ THIS BEFORE COMPUTING (we tell them so in the tool description).

5. **Graceful 429.** When rate-limited, return `Retry-After: 60` header + a JSON body with a path-aware suggestion ("use bulk download instead of paginating"). Default slowapi responses are useless.

6. **Compact mode.** `compact=true` on `list_indicators_in_category` returns just `{id, name, frequency, last_date}` per row. Roughly 75% token savings on big categories.

7. **Deliberate-error discoverability.** Unknown category returns HTTP 404 with the valid category list inline. Agents that skipped `list_categories` recover from the 404 response.

## Security - YOU MUST HANDLE THIS

This reference code is what we shipped to a PUBLICLY OPEN endpoint, but the public-safe production deployment also has:

- Multi-layer rate limiting (Cloudflare zone + CF Worker + slowapi at app)
- Velocity-based abuse detection (an external process scans logs and pushes 4-hour IP blocks via Cloudflare API)
- SQL allowlist validation (regex + cached visible-set check before any user-supplied id reaches a query)
- TLS-only at the edge, with origin direct-IP blocked
- Read-only DB user inside the app process

**None of those are in this reference repo.** They're cross-cutting infrastructure decisions that you have to make for YOUR deployment - the exact knobs depend on your hosting provider, your tolerance for abuse, and how exposed you want the endpoint to be.

For our full security checklist - access control, rate limiting, abuse prevention, secret hygiene, dependency pinning, DB hardening, monitoring - see:

**https://www.tigzig.com/security**

It's the same checklist we audit against ourselves. Open + free + opinionated.

If you're standing up a public MCP server on YOUR data, read it before you ship.

## What this repo is NOT

- ❌ Not a runnable project. `pip install + uvicorn app:app` will NOT work.
- ❌ Not a fastapi-mcp tutorial - go to [fastapi-mcp](https://github.com/tadata-org/fastapi_mcp) for that.
- ❌ Not the live server - that runs at api.tigzig.com/v2/.
- ❌ Not a security framework - see https://www.tigzig.com/security.
- ❌ Not battle-hardened for non-Tigzig contexts - YOU are responsible for your deployment.

## What this repo IS

- ✅ The actual code we run, lightly trimmed of Tigzig-internal helpers
- ✅ A reference for the V2 progressive-disclosure pattern
- ✅ The conventions (menu placement, TSV meta line, notes field, compact mode) that made AI agents work with the server
- ✅ A working example for the [`build-data-mcp` skill](https://www.tigzig.com/mcp-server-tremor) that describes the pattern

## Questions / feedback

Open an issue. Or email amar@harolikar.com. Or just fork and adapt.

## License

MIT License

## Author

Built by [Amar Harolikar](https://www.linkedin.com/in/amarharolikar)

Explore open source AI tools, MCPs and APIs for analytics, dashboards & automation at [tigzig.com](https://www.tigzig.com)
