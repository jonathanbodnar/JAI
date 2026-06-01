"""In-process Supabase project query — the MCP-style fast path.

Why this exists: the user's connected Supabase projects (Shoutout, etc.)
were being queried via the codegen + sandbox path, which costs ~15-20s
per turn (Qwen draft → ast.parse → Cloudflare sandbox boot → pip install
→ HTTP call → JSON synthesis). Same query in-process is ~500ms-2s.

This module exposes a small surface (list projects, describe schema,
query a table, aggregate a table) that the LangGraph tool_router's
ReAct agent can call directly via LangChain tools. The model picks
the right tool, fills the args, gets rows back, and synthesizes — same
loop as Cursor/Claude Desktop's MCP integration, just running in our
own FastAPI process.
"""

from __future__ import annotations

import time
from typing import Any

import httpx
import structlog

from ..db import supabase_admin
from ..skills.credentials import decrypt

log = structlog.get_logger()


# Project lookup is cached for 60s — the data_sources table changes
# rarely and a single chat turn often makes 3-5 calls against the same
# project (list tables → describe → query → aggregate). Re-decrypting
# the service key on every call is wasteful.
_PROJECT_CACHE: dict[tuple[str, str], tuple[float, dict]] = {}
_PROJECT_TTL_S = 60.0

# Schema cache lasts longer — schemas rarely change mid-session and
# the OpenAPI spec fetch is the slowest single call (~300-600ms on a
# big project). 10 minutes balances freshness vs latency.
_SCHEMA_CACHE: dict[tuple[str, str], tuple[float, dict]] = {}
_SCHEMA_TTL_S = 600.0


async def _project(user_id: str, slug: str) -> dict | None:
    """Look up a connected Supabase project by slug. Returns decrypted creds."""
    cache_key = (user_id, slug)
    cached = _PROJECT_CACHE.get(cache_key)
    if cached and time.time() - cached[0] < _PROJECT_TTL_S:
        return cached[1]

    sb = supabase_admin()
    res = (
        sb.table("data_sources")
        .select("id, slug, label, url, key_encrypted, is_active, kind")
        .eq("user_id", user_id)
        .eq("slug", slug)
        .eq("is_active", True)
        .eq("kind", "supabase")
        .limit(1)
        .execute()
    )
    if not res.data:
        return None
    row = res.data[0]
    try:
        key = decrypt(row["key_encrypted"].encode("ascii"))
    except Exception as e:
        log.error("supabase_inproc.decrypt_failed", slug=slug, error=str(e))
        return None
    proj = {
        "slug": slug,
        "label": row.get("label"),
        "url": row["url"].rstrip("/"),
        "key": key,
    }
    _PROJECT_CACHE[(user_id, slug)] = (time.time(), proj)
    return proj


async def list_projects(user_id: str) -> list[dict]:
    """List the user's connected Supabase projects."""
    sb = supabase_admin()
    res = (
        sb.table("data_sources")
        .select("slug, label, url, last_test_ok")
        .eq("user_id", user_id)
        .eq("is_active", True)
        .eq("kind", "supabase")
        .order("created_at")
        .execute()
    )
    return res.data or []


async def _fetch_full_schema(user_id: str, slug: str) -> dict:
    """Fetch + parse the project's full PostgREST schema.

    Returns {"tables": {table: [{name, type}, ...]}} or {"error": ...}.
    Cached 10 min. This is the heavy call (parses the OpenAPI spec);
    list_tables / describe_schema read from this.
    """
    cache_key = (user_id, slug)
    cached = _SCHEMA_CACHE.get(cache_key)
    if cached and time.time() - cached[0] < _SCHEMA_TTL_S:
        return cached[1]

    proj = await _project(user_id, slug)
    if not proj:
        return {"error": f"project '{slug}' not found or inactive"}

    target = f"{proj['url']}/rest/v1/"
    headers = {"apikey": proj["key"], "Authorization": f"Bearer {proj['key']}"}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0)) as c:
            r = await c.get(target, headers=headers)
    except Exception as e:
        return {"error": f"schema fetch failed: {e}"}
    if r.status_code >= 400:
        return {"error": f"HTTP {r.status_code}: {(r.text or '')[:200]}"}

    try:
        spec = r.json()
    except Exception as e:
        return {"error": f"bad OpenAPI response: {e}"}

    schema: dict[str, list[dict]] = {}
    definitions = spec.get("definitions") or {}
    for path in (spec.get("paths") or {}).keys():
        if not path.startswith("/") or path in ("/", "/rpc/"):
            continue
        # PostgREST paths look like "/orders" for table=orders.
        table = path.lstrip("/").split("/")[0]
        if not table or table == "rpc":
            continue
        defn = definitions.get(table) or {}
        props = (defn.get("properties") or {}) if isinstance(defn, dict) else {}
        cols: list[dict] = []
        for col_name, col_def in props.items():
            if not isinstance(col_def, dict):
                continue
            col_type = col_def.get("format") or col_def.get("type") or "unknown"
            cols.append({"name": col_name, "type": col_type})
        # Keep the table even if columns came back empty (still useful to
        # know it EXISTS); just record an empty column list.
        if table not in schema:
            schema[table] = cols

    out = {"tables": schema}
    _SCHEMA_CACHE[cache_key] = (time.time(), out)
    return out


async def list_tables(user_id: str, slug: str) -> dict:
    """Return JUST the table names for a project — compact and complete.

    The full schema (every table × every column) is too big to hand a
    model in one shot — it gets truncated and the model wrongly concludes
    tables are "missing". So step 1 is always this: the small, complete
    list of table names. Then describe_schema(slug, table) for the few
    that matter.
    """
    full = await _fetch_full_schema(user_id, slug)
    if "error" in full:
        return full
    names = sorted(full.get("tables", {}).keys())
    return {"project": slug, "table_count": len(names), "tables": names}


def _resolve_table(tables: dict[str, list], wanted: str) -> str | None:
    """Best-effort match a requested table name to a real one.

    Handles the agent guessing 'orders' when the real table is 'order',
    or 'donations' vs 'donation_messages'. Exact → case-insensitive →
    substring either direction.
    """
    if not wanted:
        return None
    if wanted in tables:
        return wanted
    low = wanted.lower()
    by_lower = {t.lower(): t for t in tables}
    if low in by_lower:
        return by_lower[low]
    # singular/plural + substring
    candidates = [
        t for t in tables
        if low in t.lower() or t.lower() in low or low.rstrip("s") == t.lower().rstrip("s")
    ]
    return candidates[0] if candidates else None


async def describe_schema(user_id: str, slug: str, table: str | None = None) -> dict:
    """Describe columns for a project's tables.

    - table=None  → returns the list of table NAMES only (use list_tables
      semantics) plus a hint, because dumping all columns for all tables
      overflows the model's view and looks "truncated".
    - table="orders" → returns columns for that one table (with fuzzy
      name resolution so a near-miss still works).
    """
    full = await _fetch_full_schema(user_id, slug)
    if "error" in full:
        return full
    tables = full.get("tables", {})

    if not table:
        names = sorted(tables.keys())
        return {
            "project": slug,
            "table_count": len(names),
            "tables": names,
            "hint": "Call db_describe_schema(slug, table='<name>') for one table's columns.",
        }

    resolved = _resolve_table(tables, table)
    if not resolved:
        return {
            "project": slug,
            "error": f"table '{table}' not found",
            "available_tables": sorted(tables.keys()),
        }
    return {"project": slug, "table": resolved, "columns": tables.get(resolved, [])}


def _build_url(
    base: str,
    table: str,
    select: str,
    filters: dict[str, str] | None,
    order: str | None,
    limit: int | None,
) -> str:
    from urllib.parse import quote

    params: list[str] = [f"select={quote(select, safe=',()*.')}"]
    if filters:
        for k, v in filters.items():
            # PostgREST operators like "gte.2026-04-01" or "eq.live"
            # are already URL-safe enough, but we still encode the
            # value to be defensive against weird user input.
            params.append(f"{k}={quote(str(v), safe='.,():*')}")
    if order:
        params.append(f"order={quote(order, safe=',.()')}")
    if limit:
        params.append(f"limit={int(limit)}")
    return f"{base}/rest/v1/{table}?{'&'.join(params)}"


async def query_table(
    user_id: str,
    slug: str,
    table: str,
    select: str = "*",
    filters: dict[str, str] | None = None,
    order: str | None = None,
    limit: int = 50,
    exact_count: bool = False,
) -> dict:
    """Run a PostgREST query against a connected Supabase project.

    Args:
      slug: the project slug (e.g. "shoutout").
      table: the table name (e.g. "orders").
      select: PostgREST select string. Supports aggregations like
        "count" or "amount.sum()" or "status,count()".
      filters: dict of column -> PostgREST operator value. Examples:
        {"created_at": "gte.2026-04-01"}, {"status": "eq.completed"},
        {"type": "neq.wallet_credit"}.
      order: "<column>.<asc|desc>" e.g. "created_at.desc".
      limit: max rows. Capped at 1000 for safety.
      exact_count: if True, also return the total row count in the
        result (uses Prefer: count=exact).

    Returns: {rows: [...], count: int | None, error: str | None}.
    """
    proj = await _project(user_id, slug)
    if not proj:
        return {"error": f"project '{slug}' not found or inactive"}

    limit = max(1, min(int(limit), 1000))
    url = _build_url(proj["url"], table, select, filters, order, limit)
    headers = {
        "apikey": proj["key"],
        "Authorization": f"Bearer {proj['key']}",
    }
    if exact_count:
        headers["Prefer"] = "count=exact"

    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=5.0)) as c:
            r = await c.get(url, headers=headers)
    except Exception as e:
        return {"error": f"request failed: {e}"}

    if r.status_code >= 400:
        return {
            "error": f"HTTP {r.status_code}: {(r.text or '')[:400]}",
            "url": url.replace(proj["key"], "***"),
        }

    try:
        rows = r.json()
    except Exception as e:
        return {"error": f"bad JSON: {e}"}

    out: dict[str, Any] = {"rows": rows if isinstance(rows, list) else [rows]}
    if exact_count:
        cr = r.headers.get("content-range") or ""
        if "/" in cr:
            tail = cr.split("/")[-1]
            if tail.isdigit():
                out["count"] = int(tail)
    return out


# Max rows we'll page through for a single aggregate. Guards against a
# runaway full-table scan; these analytics queries are date-bounded and
# rarely exceed a few thousand rows.
_AGG_MAX_ROWS = 20000
_AGG_PAGE = 1000


async def aggregate(
    user_id: str,
    slug: str,
    table: str,
    sum_column: str | None = None,
    date_column: str | None = None,
    since: str | None = None,
    until: str | None = None,
    filters: dict[str, str] | None = None,
    group_by_month: bool = False,
) -> dict:
    """Count rows (and optionally sum a numeric column) with filters.

    Computes the aggregate IN PYTHON by paging through matching rows.
    This is deliberate: Supabase disables PostgREST aggregate functions
    (amount.sum()) by default, so server-side sum() errors out. Fetching
    + summing locally is 100% reliable for the date-bounded analytics
    these tools serve.

    Args:
      table: table name.
      sum_column: numeric column to sum (e.g. "amount", "amount_cents").
        Omit to only count.
      date_column: timestamp/date column for the date range + monthly
        grouping (e.g. "created_at").
      since / until: ISO bounds applied to date_column as >= since and
        < until (e.g. since="2026-04-01", until="2026-06-01").
      filters: extra single-condition PostgREST filters keyed by column,
        e.g. {"type": "eq.reload", "fortis_transaction_id": "not.is.null"}.
        For NULL checks use "is.null" / "not.is.null".
      group_by_month: if True (and date_column set), returns per-month
        buckets instead of a single total.

    Returns:
      group_by_month=False → {count, sum, rows_scanned}
      group_by_month=True  → {by_month: {"2026-04": {count, sum}, ...}, total: {...}}
    """
    proj = await _project(user_id, slug)
    if not proj:
        return {"error": f"project '{slug}' not found or inactive"}

    # Build the select list — only what we need to aggregate.
    select_cols: list[str] = []
    if date_column:
        select_cols.append(date_column)
    if sum_column:
        select_cols.append(sum_column)
    select = ",".join(dict.fromkeys(select_cols)) or "*"

    # Assemble query params. Note: multiple conditions on the SAME column
    # (date range needs >= and <) can't go in a dict, so we build the
    # query string manually here.
    from urllib.parse import quote

    base_params: list[str] = [f"select={quote(select, safe=',*.')}"]
    if date_column and since:
        base_params.append(f"{date_column}=gte.{quote(str(since), safe='.:-')}")
    if date_column and until:
        base_params.append(f"{date_column}=lt.{quote(str(until), safe='.:-')}")
    if filters:
        for k, v in filters.items():
            base_params.append(f"{k}={quote(str(v), safe='.,():*-')}")

    headers = {"apikey": proj["key"], "Authorization": f"Bearer {proj['key']}"}

    all_rows: list[dict] = []
    offset = 0
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(25.0, connect=5.0)) as c:
            while offset < _AGG_MAX_ROWS:
                params = base_params + [f"limit={_AGG_PAGE}", f"offset={offset}"]
                url = f"{proj['url']}/rest/v1/{table}?{'&'.join(params)}"
                r = await c.get(url, headers=headers)
                if r.status_code >= 400:
                    return {
                        "error": f"HTTP {r.status_code}: {(r.text or '')[:400]}",
                        "url": url.replace(proj["key"], "***"),
                    }
                page = r.json()
                if not isinstance(page, list):
                    return {"error": "unexpected non-list response", "sample": str(page)[:300]}
                all_rows.extend(page)
                if len(page) < _AGG_PAGE:
                    break
                offset += _AGG_PAGE
    except Exception as e:
        return {"error": f"request failed: {e}"}

    def _num(v) -> float:
        try:
            return float(v)
        except (TypeError, ValueError):
            return 0.0

    def _bucket(rows: list[dict]) -> dict:
        b: dict[str, Any] = {"count": len(rows)}
        if sum_column:
            b["sum"] = round(sum(_num(row.get(sum_column)) for row in rows), 2)
        return b

    if group_by_month and date_column:
        buckets: dict[str, list[dict]] = {}
        for row in all_rows:
            ts = str(row.get(date_column) or "")
            key = ts[:7] if len(ts) >= 7 else "unknown"  # YYYY-MM
            buckets.setdefault(key, []).append(row)
        by_month = {k: _bucket(v) for k, v in sorted(buckets.items())}
        return {
            "table": table,
            "by_month": by_month,
            "total": _bucket(all_rows),
            "rows_scanned": len(all_rows),
        }

    result = _bucket(all_rows)
    result["table"] = table
    result["rows_scanned"] = len(all_rows)
    return result
