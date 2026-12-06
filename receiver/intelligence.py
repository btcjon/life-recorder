"""Deterministic actionable intelligence: commitments, decisions, questions, daily digest, and Hindsight export."""
from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

DISPLAY_ZONE = ZoneInfo("America/New_York")
SESSION_GAP_SECONDS = 15 * 60
VALID_KINDS = ("commitment", "decision", "question")
VALID_STATUSES = ("open", "done", "dismissed")
MAX_ITEMS_PER_CHUNK = 12

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")

_COMMITMENT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("self_commitment", re.compile(
        r"\b(?:i['’]ll|i will|i need to|i have to|i should|i['’]m going to|i am going to|let me)\s+"
        r"(?:send|email|text|call|check|review|follow up|schedule|book|buy|order|fix|build|ship|"
        r"update|write|finish|share|prepare|ask|talk to|meet with|reach out|look into|make sure|"
        r"get back to|confirm|cancel|pay|submit|create|draft|set up|move|add|remove)\b",
        re.IGNORECASE,
    )),
    ("reminder_cue", re.compile(
        r"\b(?:remind me to|don['’]t forget to|note to self|action item|next step is|follow up with|"
        r"make sure (?:i|we)|we need to|we should|todo:?|to-do:?)\b",
        re.IGNORECASE,
    )),
]

_DECISION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("explicit_decision", re.compile(
        r"\b(?:we decided|i decided|let['’]s go with|we['’]re going with|we agreed|"
        r"agreed that|agreed to|the decision is|final call is|settled on|we['’]ll go with|"
        r"decided to)\b",
        re.IGNORECASE,
    )),
]

_TRIVIAL_QUESTION_RE = re.compile(
    r"^(?:right|okay|ok|yeah|yes|no|really|seriously|what|huh|you know|makes sense|sound good)\?*$",
    re.IGNORECASE,
)


def ensure_intelligence_schema(db) -> None:
    """Create intelligence_items table and indexes."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS intelligence_items (
            id TEXT PRIMARY KEY,
            chunk_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            text TEXT NOT NULL,
            cue TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            speaker_name TEXT,
            person_id TEXT,
            occurred_at TEXT NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            FOREIGN KEY(chunk_id) REFERENCES chunks(id)
        )"""
    )
    db.execute("CREATE INDEX IF NOT EXISTS idx_intelligence_chunk ON intelligence_items(chunk_id)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_intelligence_occurred ON intelligence_items(occurred_at, kind)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_intelligence_status ON intelligence_items(status, occurred_at)")


def _item_id(chunk_id: str, kind: str, normalized_text: str) -> str:
    digest = hashlib.sha256(f"{chunk_id}|{kind}|{normalized_text}".encode("utf-8")).hexdigest()[:24]
    return f"intel_{digest}"


def extract_items(transcript: str) -> list[dict]:
    """Deterministically extract commitments, decisions, and substantive questions."""
    text = " ".join((transcript or "").split())
    if not text:
        return []
    sentences = [s.strip() for s in _SENTENCE_SPLIT.split(text) if s.strip()]
    found: list[dict] = []
    seen: set[tuple[str, str]] = set()

    for sentence in sentences:
        words = sentence.split()
        if len(words) < 4:
            continue
        clipped = sentence[:320]
        norm = re.sub(r"[^\w\s]", "", clipped.casefold()).strip()
        if not norm:
            continue

        matched_kind = None
        matched_cue = None

        for cue_name, pattern in _DECISION_PATTERNS:
            if pattern.search(clipped):
                matched_kind = "decision"
                matched_cue = cue_name
                break

        if matched_kind is None:
            for cue_name, pattern in _COMMITMENT_PATTERNS:
                if pattern.search(clipped):
                    matched_kind = "commitment"
                    matched_cue = cue_name
                    break

        if matched_kind is None and clipped.endswith("?") and len(words) >= 5:
            if not _TRIVIAL_QUESTION_RE.match(clipped):
                matched_kind = "question"
                matched_cue = "open_question"

        if matched_kind and (matched_kind, norm) not in seen:
            seen.add((matched_kind, norm))
            found.append({
                "kind": matched_kind,
                "text": clipped,
                "cue": matched_cue or matched_kind,
                "normalized": norm,
            })
            if len(found) >= MAX_ITEMS_PER_CHUNK:
                break

    return found


def _single_chunk_speaker(db, chunk_id: str) -> tuple[str | None, str | None]:
    rows = db.execute(
        """SELECT DISTINCT st.person_id, p.name
           FROM speaker_turns st
           JOIN people p ON p.id = st.person_id
           WHERE st.chunk_id = ? AND st.person_id IS NOT NULL""",
        (chunk_id,),
    ).fetchall()
    if len(rows) == 1:
        return rows[0]["person_id"], rows[0]["name"]
    return None, None


def index_chunk_intelligence(db, chunk_id: str, transcript: str, started: str) -> int:
    """Extract and upsert intelligence items for one chunk, preserving user status updates."""
    items = extract_items(transcript)
    existing_status = {
        row["id"]: row["status"]
        for row in db.execute(
            "SELECT id, status FROM intelligence_items WHERE chunk_id=?",
            (chunk_id,),
        )
    }
    person_id, speaker_name = _single_chunk_speaker(db, chunk_id)
    now = time.time()
    keep_ids: set[str] = set()
    for item in items:
        iid = _item_id(chunk_id, item["kind"], item["normalized"])
        keep_ids.add(iid)
        status = existing_status.get(iid, "open")
        db.execute(
            """INSERT INTO intelligence_items
               (id, chunk_id, kind, text, cue, status, speaker_name, person_id, occurred_at, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                   text=excluded.text,
                   cue=excluded.cue,
                   speaker_name=COALESCE(excluded.speaker_name, intelligence_items.speaker_name),
                   person_id=COALESCE(excluded.person_id, intelligence_items.person_id),
                   occurred_at=excluded.occurred_at,
                   updated_at=excluded.updated_at""",
            (iid, chunk_id, item["kind"], item["text"], item["cue"], status,
             speaker_name, person_id, started, now, now),
        )
    stale_ids = [old_id for old_id in existing_status if old_id not in keep_ids]
    if stale_ids:
        placeholders = ",".join("?" for _ in stale_ids)
        db.execute(f"DELETE FROM intelligence_items WHERE id IN ({placeholders})", stale_ids)
    return len(items)


def sync_chunk_speakers(db, chunk_id: str) -> None:
    """Update speaker attribution on intelligence items after a speaker turn is confirmed."""
    person_id, speaker_name = _single_chunk_speaker(db, chunk_id)
    if person_id and speaker_name:
        db.execute(
            "UPDATE intelligence_items SET person_id=?, speaker_name=?, updated_at=? WHERE chunk_id=?",
            (person_id, speaker_name, time.time(), chunk_id),
        )


def backfill_missing_intelligence(db) -> int:
    """Extract intelligence for completed chunks that have not been indexed yet."""
    rows = db.execute(
        """SELECT c.id, c.transcript, c.started
           FROM chunks c
           WHERE c.status='complete'
             AND c.transcript IS NOT NULL
             AND TRIM(c.transcript) != ''
             AND NOT EXISTS (
                 SELECT 1 FROM intelligence_items i WHERE i.chunk_id = c.id
             )"""
    ).fetchall()
    total = 0
    for row in rows:
        total += index_chunk_intelligence(db, row["id"], row["transcript"], row["started"])
    return total


def _day_utc_range(day: str) -> tuple[str, str]:
    start_local = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=DISPLAY_ZONE)
    end_local = start_local + timedelta(days=1)
    return (
        start_local.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        end_local.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
    )


def _local_label(started_utc: str) -> str:
    return (
        datetime.fromisoformat(started_utc.replace("Z", "+00:00"))
        .astimezone(DISPLAY_ZONE)
        .strftime("%Y-%m-%d %H:%M %Z")
    )


def list_intelligence(
    db,
    *,
    day: str | None = None,
    kind: str | None = None,
    status: str | None = None,
    limit: int = 100,
) -> list[dict]:
    limit = max(1, min(int(limit or 100), 200))
    where = ["1=1"]
    params: list = []
    if day:
        start_iso, end_iso = _day_utc_range(day)
        where.append("occurred_at >= ? AND occurred_at < ?")
        params.extend([start_iso, end_iso])
    if kind:
        if kind not in VALID_KINDS:
            raise ValueError("Invalid intelligence kind")
        where.append("kind = ?")
        params.append(kind)
    if status:
        if status not in VALID_STATUSES:
            raise ValueError("Invalid intelligence status")
        where.append("status = ?")
        params.append(status)
    rows = db.execute(
        f"""SELECT id, chunk_id, kind, text, cue, status, speaker_name, person_id, occurred_at
            FROM intelligence_items
            WHERE {' AND '.join(where)}
            ORDER BY occurred_at DESC, id
            LIMIT ?""",
        [*params, limit],
    ).fetchall()
    return [
        {
            "id": row["id"],
            "chunk_id": row["chunk_id"],
            "kind": row["kind"],
            "text": row["text"],
            "cue": row["cue"],
            "status": row["status"],
            "speaker_name": row["speaker_name"],
            "person_id": row["person_id"],
            "occurred_at": row["occurred_at"],
            "occurred_local": _local_label(row["occurred_at"]),
        }
        for row in rows
    ]


def update_item_status(db, item_id: str, status: str) -> dict | None:
    if status not in VALID_STATUSES:
        raise ValueError("Invalid intelligence status")
    now = time.time()
    result = db.execute(
        "UPDATE intelligence_items SET status=?, updated_at=? WHERE id=?",
        (status, now, item_id),
    )
    if not result.rowcount:
        return None
    row = db.execute(
        "SELECT id, chunk_id, kind, text, cue, status, speaker_name, person_id, occurred_at FROM intelligence_items WHERE id=?",
        (item_id,),
    ).fetchone()
    return dict(row) if row else None


def build_daily_digest(db, day: str) -> dict:
    """Build a complete structured daily digest + Markdown summary for one Eastern day."""
    start_iso, end_iso = _day_utc_range(day)
    # Include chunks starting slightly before midnight UTC window? Use Eastern UTC window directly.
    chunks = db.execute(
        """SELECT id, started, duration, transcript, word_count, status
           FROM chunks
           WHERE status='complete' AND started >= ? AND started < ?
           ORDER BY started, id""",
        (start_iso, end_iso),
    ).fetchall()

    chunk_ids = [row["id"] for row in chunks]
    speakers_by_chunk: dict[str, set[str]] = {}
    people_seconds: dict[str, dict] = {}
    total_speaker_seconds = 0.0

    if chunk_ids:
        placeholders = ",".join("?" for _ in chunk_ids)
        for row in db.execute(
            f"""SELECT st.chunk_id, st.person_id, p.name, st.started, st.ended
                FROM speaker_turns st
                JOIN people p ON p.id = st.person_id
                WHERE st.chunk_id IN ({placeholders}) AND st.person_id IS NOT NULL""",
            chunk_ids,
        ):
            dur = max(0.0, float(row["ended"] or 0.0) - float(row["started"] or 0.0))
            speakers_by_chunk.setdefault(row["chunk_id"], set()).add(row["name"])
            entry = people_seconds.setdefault(
                row["person_id"],
                {"person_id": row["person_id"], "name": row["name"], "seconds": 0.0, "turn_count": 0},
            )
            entry["seconds"] += dur
            entry["turn_count"] += 1
            total_speaker_seconds += dur

    people_talk_time = sorted(people_seconds.values(), key=lambda x: (-x["seconds"], x["name"].lower()))
    for entry in people_talk_time:
        entry["seconds"] = round(entry["seconds"], 1)
        entry["share"] = round(entry["seconds"] / total_speaker_seconds, 3) if total_speaker_seconds > 0 else 0.0

    # Group chunks into capture sessions (15-min gap)
    sessions = []
    cur = None
    prev_end = None
    total_words = 0
    total_seconds = 0.0
    speech_chunks = 0

    for row in chunks:
        started_dt = datetime.fromisoformat(row["started"].replace("Z", "+00:00"))
        dur = max(0.0, float(row["duration"] or 0.0))
        end_ts = started_dt.timestamp() + dur
        words = int(row["word_count"] or len((row["transcript"] or "").split()))
        total_words += words
        total_seconds += dur
        if words > 0:
            speech_chunks += 1
        if cur is None or (prev_end is not None and (started_dt.timestamp() - prev_end) > SESSION_GAP_SECONDS):
            cur = {
                "number": len(sessions) + 1,
                "started": row["started"],
                "started_local": _local_label(row["started"]),
                "ended": (started_dt + timedelta(seconds=dur)).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                "duration_seconds": 0.0,
                "word_count": 0,
                "chunk_ids": [],
                "people": set(),
                "preview": "",
            }
            sessions.append(cur)
        cur["ended"] = (started_dt + timedelta(seconds=dur)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        cur["duration_seconds"] += dur
        cur["word_count"] += words
        cur["chunk_ids"].append(row["id"])
        cur["people"].update(speakers_by_chunk.get(row["id"], set()))
        if not cur["preview"] and (row["transcript"] or "").strip():
            clean = " ".join((row["transcript"] or "").split())
            cur["preview"] = clean[:160] + ("…" if len(clean) > 160 else "")
        prev_end = max(prev_end or 0.0, end_ts)

    for session in sessions:
        session["duration_seconds"] = round(session["duration_seconds"], 1)
        session["people"] = sorted(session["people"])

    items = list_intelligence(db, day=day, limit=200)
    commitments = [i for i in items if i["kind"] == "commitment"]
    decisions = [i for i in items if i["kind"] == "decision"]
    questions = [i for i in items if i["kind"] == "question"]

    bookmarks = []
    if chunk_ids:
        placeholders = ",".join("?" for _ in chunk_ids)
        for row in db.execute(
            f"""SELECT cb.chunk_id, cb.note, cb.tags_json, c.started, c.transcript
                FROM chunk_bookmarks cb
                JOIN chunks c ON c.id = cb.chunk_id
                WHERE cb.chunk_id IN ({placeholders})
                ORDER BY c.started""",
            chunk_ids,
        ):
            try:
                tags = json.loads(row["tags_json"] or "[]")
            except (TypeError, ValueError, json.JSONDecodeError):
                tags = []
            bookmarks.append({
                "chunk_id": row["chunk_id"],
                "started": row["started"],
                "started_local": _local_label(row["started"]),
                "note": row["note"] or "",
                "tags": tags if isinstance(tags, list) else [],
                "preview": " ".join((row["transcript"] or "").split())[:160],
            })

    md_lines = [
        f"# LifeRecorder Daily Digest — {day}",
        "",
        f"- **Sessions:** {len(sessions)} | **Clips:** {len(chunks)} ({speech_chunks} with speech) | **Words:** {total_words:,} | **Captured:** {round(total_seconds / 60.0, 1)} min",
    ]
    if people_talk_time:
        talk_str = ", ".join(f"{p['name']} ({round(p['seconds']/60, 1)}m / {int(p['share']*100)}%)" for p in people_talk_time)
        md_lines.append(f"- **People:** {talk_str}")
    md_lines.append("")

    if commitments:
        md_lines.append("## Commitments & Action Items")
        for c in commitments:
            box = "x" if c["status"] == "done" else ("-" if c["status"] == "dismissed" else " ")
            who = f" ({c['speaker_name']})" if c["speaker_name"] else ""
            md_lines.append(f"- [{box}] {c['text']}{who} — `{c['occurred_local']}` (`{c['chunk_id']}`)")
        md_lines.append("")

    if decisions:
        md_lines.append("## Decisions")
        for d in decisions:
            who = f" ({d['speaker_name']})" if d["speaker_name"] else ""
            md_lines.append(f"- {d['text']}{who} — `{d['occurred_local']}` (`{d['chunk_id']}`)")
        md_lines.append("")

    if bookmarks:
        md_lines.append("## Bookmarked Moments")
        for b in bookmarks:
            note_part = f" — *{b['note']}*" if b["note"] else ""
            md_lines.append(f"- `{b['started_local']}`{note_part}: {b['preview']} (`{b['chunk_id']}`)")
        md_lines.append("")

    if sessions:
        md_lines.append("## Sessions")
        for s in sessions:
            who = f" · {', '.join(s['people'])}" if s["people"] else ""
            md_lines.append(
                f"- **Session {s['number']}** (`{s['started_local']}`, {round(s['duration_seconds']/60, 1)}m, {s['word_count']} words{who}): {s['preview'] or 'Quiet'}"
            )
        md_lines.append("")

    return {
        "day": day,
        "chunk_count": len(chunks),
        "speech_chunk_count": speech_chunks,
        "total_words": total_words,
        "total_spoken_seconds": round(total_seconds, 1),
        "session_count": len(sessions),
        "sessions": sessions,
        "people_talk_time": people_talk_time,
        "commitments": commitments,
        "decisions": decisions,
        "questions": questions,
        "bookmarks": bookmarks,
        "markdown": "\n".join(md_lines).strip() + "\n",
    }


def build_hindsight_export(db, day: str) -> dict:
    """Build provenance-cited memory facts ready for Ruddir / Hindsight (bank: mia) ingestion."""
    digest = build_daily_digest(db, day)
    facts = []
    for item in digest["commitments"]:
        if item["status"] == "dismissed":
            continue
        who = f"Speaker: {item['speaker_name']}. " if item["speaker_name"] else ""
        facts.append({
            "fact_type": "commitment",
            "status": item["status"],
            "text": f"LifeRecorder commitment ({item['occurred_local']}): {who}{item['text']}",
            "citation": {
                "chunk_id": item["chunk_id"],
                "occurred_at": item["occurred_at"],
                "occurred_local": item["occurred_local"],
                "speaker_name": item["speaker_name"],
            },
        })
    for item in digest["decisions"]:
        if item["status"] == "dismissed":
            continue
        who = f"Speaker: {item['speaker_name']}. " if item["speaker_name"] else ""
        facts.append({
            "fact_type": "decision",
            "status": item["status"],
            "text": f"LifeRecorder decision ({item['occurred_local']}): {who}{item['text']}",
            "citation": {
                "chunk_id": item["chunk_id"],
                "occurred_at": item["occurred_at"],
                "occurred_local": item["occurred_local"],
                "speaker_name": item["speaker_name"],
            },
        })
    for bm in digest["bookmarks"]:
        facts.append({
            "fact_type": "bookmark",
            "status": "pinned",
            "text": f"LifeRecorder highlight ({bm['started_local']}): {bm['note'] or bm['preview']}",
            "citation": {
                "chunk_id": bm["chunk_id"],
                "occurred_at": bm["started"],
                "occurred_local": bm["started_local"],
                "tags": bm["tags"],
            },
        })
    return {
        "schema": "liferecorder.hindsight.v1",
        "target_bank": "mia",
        "day": day,
        "fact_count": len(facts),
        "facts": facts,
        "digest_markdown": digest["markdown"],
    }
