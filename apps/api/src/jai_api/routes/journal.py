"""Journal — long-form reflective writing that feeds memory + the graph.

Notes are quick Keep-style cards; the journal is Google-Docs-style
long-form. Crucially, journal content is mined into all three memory
tiers so it shapes JAI's model of the user:

  - Qdrant   — chunked + embedded for semantic recall in chat.
  - Mem0     — durable identity facts (beliefs, goals, values).
  - Neo4j    — entities + relations into the identity graph.

We reuse the exact extraction pipeline the document-ingest path uses
(`context_ingest`), so a journal entry contributes to context the same
way an uploaded doc does — no parallel, drifting implementation.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import structlog
from fastapi import APIRouter, BackgroundTasks, HTTPException
from pydantic import BaseModel

from ..auth import CurrentUserDep
from ..audit import write as audit_write
from ..db import supabase_admin
from ..memory.mem0 import JaiMem0
from ..memory.qdrant import JaiQdrant
from .context_ingest import (
    _anchor_to_document,
    _chunk,
    _extract_entities,
    _extract_facts,
    _link_concept_network,
    _resolve_user_display_name,
    _write_to_neo4j,
)

log = structlog.get_logger()
router = APIRouter()


# --- models --------------------------------------------------------------


class JournalIn(BaseModel):
    title: str | None = None
    body: str | None = None
    tags: list[str] | None = None
    mood: str | None = None


def _word_count(text: str | None) -> int:
    return len((text or "").split())


def _snippet(body: str | None, n: int = 220) -> str:
    b = (body or "").strip().replace("\n", " ")
    return b[:n] + ("…" if len(b) > n else "")


# --- background sync into memory/graph -----------------------------------


async def _sync_entry(*, user_id: str, entry_id: str) -> None:
    """Push one journal entry into Qdrant + Mem0 + Neo4j.

    Mirrors context_ingest._process_one but sourced from a journal row.
    Re-syncing is idempotent: Qdrant points are keyed by a stable source
    tag we purge first, and Neo4j upserts MERGE rather than duplicate.
    """
    sb = supabase_admin()
    try:
        row = (
            sb.table("journal_entries")
            .select("id, title, body, created_at")
            .eq("id", entry_id)
            .eq("user_id", user_id)
            .single()
            .execute()
        ).data
    except Exception as e:
        log.warning("journal.sync.fetch_failed", entry=entry_id, error=str(e))
        return
    if not row:
        return

    title = (row.get("title") or "").strip()
    body = (row.get("body") or "").strip()
    full = (f"{title}\n\n{body}" if title else body).strip()

    if len(full) < 20:
        # Too little to learn from — mark indexed so the UI doesn't nag.
        sb.table("journal_entries").update(
            {"index_status": "indexed", "indexed_at": datetime.now(timezone.utc).isoformat()}
        ).eq("id", entry_id).eq("user_id", user_id).execute()
        return

    source = f"journal:{entry_id}"
    qd = JaiQdrant()
    mem = JaiMem0()
    try:
        await qd.ensure_collection()

        # Purge prior vectors for this entry so edits don't pile up stale
        # copies, then re-add the current text.
        try:
            await qd.delete_by_source(user_id=user_id, source=source)
        except Exception as e:
            log.warning("journal.sync.purge_failed", entry=entry_id, error=str(e))

        items = [
            {
                "text": ch,
                "source": source,
                "metadata": {"kind": "journal", "title": title or "Journal entry", "entry_id": entry_id},
            }
            for ch in _chunk(full)
        ]
        if items:
            await qd.add_batch(user_id=user_id, items=items, batch_size=64)

        # Identity facts → Mem0
        try:
            facts = await _extract_facts(full)
            if facts:
                msgs = [{"role": "user", "content": f"Fact about me: {x}"} for x in facts]
                await mem.add(user_id, msgs, metadata={"source": source})
        except Exception as e:
            log.warning("journal.sync.mem0_failed", entry=entry_id, error=str(e))

        # Entities/relations → Neo4j (same first-person extractor as docs)
        try:
            display = await _resolve_user_display_name(user_id)
            ents = await _extract_entities(full, user_display_name=display)
            if ents:
                _n, _e, touched = await _write_to_neo4j(user_id, ents, user_display_name=display)
                try:
                    await _anchor_to_document(
                        user_id,
                        doc_id=entry_id,
                        filename=title or "Journal entry",
                        created_at=row.get("created_at"),
                        kind="journal",
                        entities=touched,
                    )
                except Exception as e:
                    log.warning("journal.sync.anchor_failed", entry=entry_id, error=str(e))
                try:
                    await _link_concept_network(user_id)
                except Exception as e:
                    log.warning("journal.sync.crosslink_failed", entry=entry_id, error=str(e))
        except Exception as e:
            log.warning("journal.sync.graph_failed", entry=entry_id, error=str(e))

        sb.table("journal_entries").update(
            {
                "index_status": "indexed",
                "index_error": None,
                "indexed_at": datetime.now(timezone.utc).isoformat(),
            }
        ).eq("id", entry_id).eq("user_id", user_id).execute()

        await audit_write(
            user_id=user_id,
            actor="journal",
            action="journal.sync.complete",
            target=entry_id,
            payload={"chunks": len(items)},
        )
    except Exception as e:
        log.exception("journal.sync.failed", entry=entry_id)
        try:
            sb.table("journal_entries").update(
                {"index_status": "failed", "index_error": str(e)[:400]}
            ).eq("id", entry_id).eq("user_id", user_id).execute()
        except Exception:
            pass
    finally:
        try:
            await qd.close()
        except Exception:
            pass


# --- routes --------------------------------------------------------------


@router.get("")
async def list_entries(user: CurrentUserDep) -> list[dict[str, Any]]:
    sb = supabase_admin()
    res = (
        sb.table("journal_entries")
        .select("id, title, body, tags, mood, word_count, index_status, indexed_at, created_at, updated_at")
        .eq("user_id", user.user_id)
        .order("updated_at", desc=True)
        .limit(500)
        .execute()
    )
    out: list[dict[str, Any]] = []
    for r in res.data or []:
        out.append(
            {
                "id": r["id"],
                "title": r.get("title"),
                "snippet": _snippet(r.get("body")),
                "tags": r.get("tags") or [],
                "mood": r.get("mood"),
                "word_count": r.get("word_count") or 0,
                "index_status": r.get("index_status") or "idle",
                "indexed_at": r.get("indexed_at"),
                "created_at": r.get("created_at"),
                "updated_at": r.get("updated_at"),
            }
        )
    return out


@router.get("/{entry_id}")
async def get_entry(user: CurrentUserDep, entry_id: str) -> dict[str, Any]:
    sb = supabase_admin()
    res = (
        sb.table("journal_entries")
        .select("*")
        .eq("user_id", user.user_id)
        .eq("id", entry_id)
        .limit(1)
        .execute()
    )
    if not res.data:
        raise HTTPException(404, "journal entry not found")
    return res.data[0]


@router.post("")
async def create_entry(user: CurrentUserDep, body: JournalIn) -> dict[str, Any]:
    sb = supabase_admin()
    payload = {
        "user_id": user.user_id,
        "title": (body.title or None),
        "body": body.body or "",
        "tags": body.tags or [],
        "mood": body.mood,
        "word_count": _word_count(body.body),
        "index_status": "idle",
    }
    res = sb.table("journal_entries").insert(payload).execute()
    return res.data[0]


@router.patch("/{entry_id}")
async def update_entry(user: CurrentUserDep, entry_id: str, body: JournalIn) -> dict[str, Any]:
    sb = supabase_admin()
    updates: dict[str, Any] = {}
    if body.title is not None:
        updates["title"] = body.title or None
    if body.body is not None:
        updates["body"] = body.body
        updates["word_count"] = _word_count(body.body)
    if body.tags is not None:
        updates["tags"] = body.tags
    if body.mood is not None:
        updates["mood"] = body.mood
    if not updates:
        raise HTTPException(400, "nothing to update")
    # Any content change means the indexed copy is now stale.
    if "body" in updates or "title" in updates:
        updates["index_status"] = "idle"
    res = (
        sb.table("journal_entries")
        .update(updates)
        .eq("user_id", user.user_id)
        .eq("id", entry_id)
        .execute()
    )
    if not res.data:
        raise HTTPException(404, "journal entry not found")
    return res.data[0]


@router.post("/{entry_id}/sync")
async def sync_entry(
    user: CurrentUserDep, entry_id: str, background: BackgroundTasks
) -> dict[str, Any]:
    """Index this entry into memory + the graph (background)."""
    sb = supabase_admin()
    res = (
        sb.table("journal_entries")
        .update({"index_status": "indexing", "index_error": None})
        .eq("user_id", user.user_id)
        .eq("id", entry_id)
        .execute()
    )
    if not res.data:
        raise HTTPException(404, "journal entry not found")
    background.add_task(_sync_entry, user_id=user.user_id, entry_id=entry_id)
    return {"ok": True, "index_status": "indexing"}


@router.delete("/{entry_id}")
async def delete_entry(user: CurrentUserDep, entry_id: str) -> dict[str, Any]:
    sb = supabase_admin()
    sb.table("journal_entries").delete().eq("user_id", user.user_id).eq("id", entry_id).execute()
    # Best-effort purge of this entry's vectors so deleted journals stop
    # surfacing in chat recall.
    qd = JaiQdrant()
    try:
        await qd.ensure_collection()
        await qd.delete_by_source(user_id=user.user_id, source=f"journal:{entry_id}")
    except Exception as e:
        log.warning("journal.delete.purge_failed", entry=entry_id, error=str(e))
    finally:
        try:
            await qd.close()
        except Exception:
            pass
    return {"ok": True}
