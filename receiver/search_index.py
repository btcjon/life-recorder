"""SQLite FTS5 cross-day search index, B-tree indexes, and bookmarks. Stdlib only."""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

DISPLAY_ZONE = ZoneInfo("America/New_York")
MAX_SEARCH_LIMIT = 100
DEFAULT_SEARCH_LIMIT = 50
MAX_NOTE_LEN = 500
MAX_TAGS = 12
MAX_TAG_LEN = 40

_TOKEN_RE = re.compile(r'"([^"]+)"|([^\s"]+)')


def ensure_search_schema(db) -> None:
    """Create performance indexes, FTS5 virtual table, and bookmarks table."""
    db.execute("CREATE INDEX IF NOT EXISTS idx_chunks_started ON chunks(started, id)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_chunks_status_retry ON chunks(status, retry_at, started)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_chunks_audio_state ON chunks(status, audio_state, completed_at)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_speaker_turns_chunk ON speaker_turns(chunk_id, started)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_speaker_turns_person ON speaker_turns(person_id)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_speech_spans_chunk ON chunk_speech_spans(chunk_id)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_speech_event_chunks_event ON speech_event_chunks(event_id)")
    db.execute(
        """CREATE TABLE IF NOT EXISTS chunk_bookmarks (
            chunk_id TEXT PRIMARY KEY,
            note TEXT NOT NULL DEFAULT '',
            tags_json TEXT NOT NULL DEFAULT '[]',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            FOREIGN KEY(chunk_id) REFERENCES chunks(id)
        )"""
    )
    db.execute(
        """CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
            chunk_id UNINDEXED,
            transcript,
            tokenize='porter unicode61'
        )"""
    )
    # Idempotently backfill any completed chunks missing from FTS5.
    db.execute(
        """INSERT INTO chunks_fts(chunk_id, transcript)
           SELECT c.id, c.transcript
           FROM chunks c
           WHERE c.status='complete'
             AND c.transcript IS NOT NULL
             AND TRIM(c.transcript) != ''
             AND NOT EXISTS (
                 SELECT 1 FROM chunks_fts f WHERE f.chunk_id = c.id
             )"""
    )


def upsert_chunk_fts(db, chunk_id: str, transcript: str) -> None:
    """Keep chunks_fts synchronized for one chunk."""
    db.execute("DELETE FROM chunks_fts WHERE chunk_id=?", (chunk_id,))
    cleaned = (transcript or "").strip()
    if cleaned:
        db.execute("INSERT INTO chunks_fts(chunk_id, transcript) VALUES (?, ?)", (chunk_id, cleaned))


def sanitize_fts_query(raw: str) -> str:
    """Convert arbitrary user search text into a safe FTS5 MATCH expression."""
    text = (raw or "").strip()
    if not text:
        return ""
    parts: list[str] = []
    for match in _TOKEN_RE.finditer(text):
        quoted, bare = match.group(1), match.group(2)
        if quoted is not None:
            cleaned = " ".join(re.findall(r"[\w']+", quoted, flags=re.UNICODE))
            if cleaned:
                parts.append(f'"{cleaned}"')
        elif bare is not None:
            tokens = re.findall(r"[\w']+", bare, flags=re.UNICODE)
            for token in tokens:
                if len(token) >= 2:
                    parts.append(f'"{token}"*')
                elif token:
                    parts.append(f'"{token}"')
    return " ".join(parts[:16])


def _day_bounds_utc(day_from: str | None, day_to: str | None) -> tuple[str | None, str | None]:
    start_iso = None
    end_iso = None
    if day_from:
        dt = datetime.strptime(day_from, "%Y-%m-%d").replace(tzinfo=DISPLAY_ZONE)
        start_iso = dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    if day_to:
        dt = (datetime.strptime(day_to, "%Y-%m-%d").replace(tzinfo=DISPLAY_ZONE) + timedelta(days=1))
        end_iso = dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return start_iso, end_iso


def _format_local(started_utc: str) -> tuple[str, str]:
    dt = datetime.fromisoformat(started_utc.replace("Z", "+00:00")).astimezone(DISPLAY_ZONE)
    return dt.strftime("%Y-%m-%d"), dt.strftime("%Y-%m-%d %H:%M %Z")


def search_chunks(
    db,
    query: str = "",
    *,
    day_from: str | None = None,
    day_to: str | None = None,
    person_id: str | None = None,
    bookmarked_only: bool = False,
    limit: int = DEFAULT_SEARCH_LIMIT,
    offset: int = 0,
) -> dict:
    """Search transcripts across all days with BM25 ranking, snippets, and filters."""
    limit = max(1, min(int(limit or DEFAULT_SEARCH_LIMIT), MAX_SEARCH_LIMIT))
    offset = max(0, int(offset or 0))
    fts_expr = sanitize_fts_query(query)
    start_iso, end_iso = _day_bounds_utc(day_from, day_to)

    where = ["c.status = 'complete'"]
    params: list = []

    if fts_expr:
        from_clause = "chunks_fts f JOIN chunks c ON c.id = f.chunk_id"
        where.append("chunks_fts MATCH ?")
        params.append(fts_expr)
        select_extra = "bm25(chunks_fts) AS rank_score, snippet(chunks_fts, 1, '[[', ']]', '…', 20) AS snippet"
        order_clause = "ORDER BY rank_score ASC, c.started DESC"
    else:
        from_clause = "chunks c"
        select_extra = "0.0 AS rank_score, SUBSTR(COALESCE(c.transcript, ''), 1, 180) AS snippet"
        order_clause = "ORDER BY c.started DESC, c.id DESC"

    if start_iso:
        where.append("c.started >= ?")
        params.append(start_iso)
    if end_iso:
        where.append("c.started < ?")
        params.append(end_iso)
    if person_id:
        where.append(
            "EXISTS (SELECT 1 FROM speaker_turns st WHERE st.chunk_id = c.id AND st.person_id = ?)"
        )
        params.append(person_id)
    if bookmarked_only:
        where.append("EXISTS (SELECT 1 FROM chunk_bookmarks cb WHERE cb.chunk_id = c.id)")

    where_sql = " AND ".join(where)
    total = int(
        db.execute(f"SELECT COUNT(*) FROM {from_clause} WHERE {where_sql}", params).fetchone()[0]
    )
    rows = db.execute(
        f"""SELECT c.id, c.started, c.duration, c.transcript, c.word_count, c.path,
                   c.audio_state, c.audio_pinned, c.engine,
                   cb.note AS bookmark_note, cb.tags_json AS bookmark_tags,
                   CASE WHEN cb.chunk_id IS NOT NULL THEN 1 ELSE 0 END AS bookmarked,
                   {select_extra}
            FROM {from_clause}
            LEFT JOIN chunk_bookmarks cb ON cb.chunk_id = c.id
            WHERE {where_sql}
            {order_clause}
            LIMIT ? OFFSET ?""",
        [*params, limit, offset],
    ).fetchall()

    chunk_ids = [row["id"] for row in rows]
    speakers_by_chunk: dict[str, list[dict]] = {}
    if chunk_ids:
        placeholders = ",".join("?" for _ in chunk_ids)
        for srow in db.execute(
            f"""SELECT DISTINCT st.chunk_id, p.id AS person_id, p.name
                FROM speaker_turns st
                JOIN people p ON p.id = st.person_id
                WHERE st.chunk_id IN ({placeholders})
                ORDER BY p.name COLLATE NOCASE""",
            chunk_ids,
        ):
            speakers_by_chunk.setdefault(srow["chunk_id"], []).append(
                {"id": srow["person_id"], "name": srow["name"]}
            )

    results = []
    for row in rows:
        day_str, local_str = _format_local(row["started"])
        playable = row["audio_state"] == "present" and bool(row["path"]) and Path(row["path"]).is_file()
        tags = []
        if row["bookmark_tags"]:
            try:
                parsed = json.loads(row["bookmark_tags"])
                if isinstance(parsed, list):
                    tags = [str(t) for t in parsed]
            except (TypeError, ValueError, json.JSONDecodeError):
                tags = []
        results.append({
            "chunk_id": row["id"],
            "day": day_str,
            "started": row["started"],
            "started_local": local_str,
            "duration": float(row["duration"] or 0.0),
            "word_count": int(row["word_count"] or 0),
            "snippet": row["snippet"] or "",
            "transcript": row["transcript"] or "",
            "score": round(float(row["rank_score"] or 0.0), 4),
            "audio_playable": playable,
            "audio_pinned": bool(row["audio_pinned"]),
            "bookmarked": bool(row["bookmarked"]),
            "bookmark_note": row["bookmark_note"] or "",
            "bookmark_tags": tags,
            "people": speakers_by_chunk.get(row["id"], []),
            "citation": {
                "chunk_id": row["id"],
                "started": row["started"],
                "started_local": local_str,
                "duration": float(row["duration"] or 0.0),
            },
        })

    return {
        "query": (query or "").strip(),
        "fts_query": fts_expr,
        "total": total,
        "limit": limit,
        "offset": offset,
        "results": results,
    }


def set_bookmark(db, chunk_id: str, *, bookmarked: bool = True, note: str = "", tags: list[str] | None = None) -> dict | None:
    """Create, update, or remove a bookmark on a chunk."""
    exists = db.execute("SELECT id FROM chunks WHERE id=?", (chunk_id,)).fetchone()
    if not exists:
        return None
    if not bookmarked:
        db.execute("DELETE FROM chunk_bookmarks WHERE chunk_id=?", (chunk_id,))
        return {"chunk_id": chunk_id, "bookmarked": False, "note": "", "tags": []}
    clean_note = " ".join(str(note or "").split())[:MAX_NOTE_LEN]
    clean_tags = []
    for raw_tag in (tags or [])[:MAX_TAGS]:
        t = " ".join(str(raw_tag or "").split())[:MAX_TAG_LEN]
        if t and t not in clean_tags:
            clean_tags.append(t)
    now = time.time()
    db.execute(
        """INSERT INTO chunk_bookmarks(chunk_id, note, tags_json, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(chunk_id) DO UPDATE SET
               note=excluded.note,
               tags_json=excluded.tags_json,
               updated_at=excluded.updated_at""",
        (chunk_id, clean_note, json.dumps(clean_tags), now, now),
    )
    return {"chunk_id": chunk_id, "bookmarked": True, "note": clean_note, "tags": clean_tags}
