"""Phase 1 10x upgrades: FTS5 cross-day search, intelligence, bookmarks, daily digest, Hindsight export."""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "receiver"))

import intelligence as intel_mod  # noqa: E402
import receiver as receiver_mod  # noqa: E402
import search_index as search_mod  # noqa: E402
import viewer as viewer_mod  # noqa: E402


def _add_chunk(inbox: receiver_mod.Inbox, started: str, transcript: str, duration: float = 60.0, words=None) -> str:
    chunk_id = str(uuid.uuid4())
    device_id = str(uuid.uuid4())
    raw = f"audio-{chunk_id}".encode()
    digest = hashlib.sha256(raw).hexdigest()
    tmp = inbox.audio / f"{chunk_id}.upload"
    tmp.write_bytes(raw)
    inbox.accept(tmp, chunk_id, digest, device_id, started, duration)
    prov = {"engine": "parakeet", "model": "test", "summary": {"wordTimings": words or []}}
    inbox.complete(chunk_id, transcript, prov)
    return chunk_id


class Phase1SearchAndIntelligenceTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.inbox = receiver_mod.Inbox(self.root)

    def tearDown(self):
        self.tempdir.cleanup()

    def test_schema_v9_indexes_and_fts_backfill(self):
        with self.inbox.connect() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            self.assertEqual(version, 9)
            indexes = {row[1] for row in db.execute("PRAGMA index_list(chunks)")}
            self.assertIn("idx_chunks_started", indexes)
            self.assertIn("idx_chunks_status_retry", indexes)
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn("chunks_fts", tables)
            self.assertIn("chunk_bookmarks", tables)
            self.assertIn("intelligence_items", tables)

    def test_cross_day_fts_search_ranking_stemming_and_punctuation_safety(self):
        c1 = _add_chunk(
            self.inbox,
            "2026-12-01T14:00:00.000Z",
            "We talked about framing the pole barn near Clayton and ordering lumber.",
        )
        c2 = _add_chunk(
            self.inbox,
            "2026-12-03T16:30:00.000Z",
            "Pole barn roof trusses arrive Friday. Pole barn concrete pad looks great.",
        )
        _add_chunk(
            self.inbox,
            "2026-12-04T18:00:00.000Z",
            "Picked up groceries and coffee on the way home.",
        )

        # Phrase + cross-day BM25 ranking (c2 mentions pole barn twice)
        res = self.inbox.search_transcripts('"pole barn"')
        self.assertEqual(res["total"], 2)
        self.assertEqual(res["results"][0]["chunk_id"], c2)
        self.assertEqual(res["results"][1]["chunk_id"], c1)
        self.assertIn("[[", res["results"][0]["snippet"])

        # Porter stemming: "order" matches "ordering"
        stem = self.inbox.search_transcripts("order")
        self.assertEqual(stem["total"], 1)
        self.assertEqual(stem["results"][0]["chunk_id"], c1)

        # Date range filter
        ranged = self.inbox.search_transcripts("pole barn", day_from="2026-12-02", day_to="2026-12-04")
        self.assertEqual(ranged["total"], 1)
        self.assertEqual(ranged["results"][0]["chunk_id"], c2)

        # Hostile punctuation / FTS5 operators never crash
        for tricky in ['"unclosed', "OR AND NOT : * ???", "---", "clayton?!"]:
            out = self.inbox.search_transcripts(tricky)
            self.assertIsInstance(out["results"], list)

    def test_intelligence_extraction_bookmarks_and_speaker_sync(self):
        c1 = _add_chunk(
            self.inbox,
            "2026-12-05T15:00:00.000Z",
            "I'll send the updated quote to Mike tomorrow morning. "
            "We decided to go with the standing seam metal roof. "
            "What is the lead time on the garage doors? Right?",
        )
        items = self.inbox.list_intelligence(day="2026-12-05")
        kinds = {i["kind"] for i in items}
        self.assertEqual(kinds, {"commitment", "decision", "question"})
        # Trivial "Right?" must not be extracted
        questions = [i for i in items if i["kind"] == "question"]
        self.assertEqual(len(questions), 1)
        self.assertIn("lead time", questions[0]["text"])

        # Update status to done and ensure re-indexing preserves status
        commitment = next(i for i in items if i["kind"] == "commitment")
        updated = self.inbox.update_intelligence_status(commitment["id"], "done")
        self.assertEqual(updated["status"], "done")
        with self.inbox.connect() as db:
            intel_mod.index_chunk_intelligence(
                db, c1,
                "I'll send the updated quote to Mike tomorrow morning. "
                "We decided to go with the standing seam metal roof. "
                "What is the lead time on the garage doors? Right?",
                "2026-12-05T15:00:00.000Z",
            )
        refetched = next(i for i in self.inbox.list_intelligence(day="2026-12-05") if i["id"] == commitment["id"])
        self.assertEqual(refetched["status"], "done")

        # Bookmark CRUD & filter
        bm = self.inbox.set_bookmark(c1, bookmarked=True, note="Roof & quote call", tags=["house", "roof"])
        self.assertTrue(bm["bookmarked"])
        bm_search = self.inbox.search_transcripts("", bookmarked_only=True)
        self.assertEqual(bm_search["total"], 1)
        self.assertEqual(bm_search["results"][0]["bookmark_note"], "Roof & quote call")

        # Speaker attribution + talk time in daily digest + Hindsight export
        person = self.inbox.create_person("JB")
        turn_id = str(uuid.uuid4())
        run_id = str(uuid.uuid4())
        with self.inbox.connect() as db:
            db.execute(
                """INSERT INTO speaker_turns(id,run_id,chunk_id,speaker_key,started,ended,quality,person_id,label_source)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (turn_id, run_id, c1, "S1", 1.0, 46.0, 0.9, person["id"], "confirmed"),
            )
            intel_mod.sync_chunk_speakers(db, c1)

        digest = self.inbox.daily_digest("2026-12-05")
        self.assertEqual(digest["chunk_count"], 1)
        self.assertEqual(digest["session_count"], 1)
        self.assertEqual(digest["people_talk_time"][0]["name"], "JB")
        self.assertAlmostEqual(digest["people_talk_time"][0]["seconds"], 45.0, places=1)
        self.assertIn("Commitments & Action Items", digest["markdown"])
        self.assertIn("Decisions", digest["markdown"])
        self.assertIn("Bookmarked Moments", digest["markdown"])

        export = self.inbox.hindsight_export("2026-12-05")
        self.assertEqual(export["schema"], "liferecorder.hindsight.v1")
        self.assertEqual(export["target_bank"], "mia")
        self.assertEqual(export["fact_count"], 3)  # 1 commitment + 1 decision + 1 bookmark
        self.assertTrue(all(f["citation"]["chunk_id"] == c1 for f in export["facts"]))

        # Dismissing decision excludes it from Hindsight export
        decision = next(i for i in items if i["kind"] == "decision")
        self.inbox.update_intelligence_status(decision["id"], "dismissed")
        export2 = self.inbox.hindsight_export("2026-12-05")
        self.assertEqual(export2["fact_count"], 2)


class Phase1ViewerAPITests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.inbox = receiver_mod.Inbox(self.root)
        self.server = viewer_mod.start_viewer(self.inbox, port=0)
        self.port = self.server.server_address[1]
        self.token = self.server.viewer_token
        self.c1 = _add_chunk(
            self.inbox,
            "2026-12-05T14:00:00.000Z",
            "Remind me to call the surveyor about lot boundaries. We agreed to schedule closing next Tuesday.",
            words=[
                {"word": "Remind", "startTime": 0.5, "endTime": 0.9},
                {"word": "me", "startTime": 0.9, "endTime": 1.1},
            ],
        )

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tempdir.cleanup()

    def _req(self, method: str, path: str, body=None, auth: bool = True, origin: str | None = None):
        url = f"http://127.0.0.1:{self.port}{path}"
        headers = {}
        if auth:
            headers["Authorization"] = f"Bearer {self.token}"
        if origin is not None:
            headers["Origin"] = origin
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode())

    def test_authenticated_endpoints_and_security_guards(self):
        # Unauthenticated rejected
        for path in ("/v1/search?q=surveyor", "/v1/days/2026-12-05/digest", "/v1/intelligence", "/v1/export/hindsight?day=2026-12-05"):
            code, _ = self._req("GET", path, auth=False)
            self.assertEqual(code, 401)

        # Bad origin rejected
        code, _ = self._req("POST", f"/v1/chunks/{self.c1}/bookmark", body={"bookmarked": True}, origin="https://evil.example")
        self.assertEqual(code, 403)

        # Search works
        code, data = self._req("GET", "/v1/search?q=surveyor")
        self.assertEqual(code, 200)
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["results"][0]["chunk_id"], self.c1)

        # Bookmark works
        code, bm = self._req("POST", f"/v1/chunks/{self.c1}/bookmark", body={"bookmarked": True, "note": "Surveyor call", "tags": ["land"]})
        self.assertEqual(code, 200)
        self.assertTrue(bm["bookmarked"])

        # Chunk review exposes word timings + bookmark
        code, rev = self._req("GET", f"/v1/chunks/{self.c1}/review")
        self.assertEqual(code, 200)
        self.assertEqual(len(rev["words"]), 2)
        self.assertTrue(rev["bookmarked"])

        # Digest works
        code, dig = self._req("GET", "/v1/days/2026-12-05/digest")
        self.assertEqual(code, 200)
        self.assertEqual(dig["chunk_count"], 1)
        self.assertGreaterEqual(len(dig["commitments"]), 1)
        self.assertGreaterEqual(len(dig["decisions"]), 1)

        # Update intelligence status works & invalid status rejected
        item_id = dig["commitments"][0]["id"]
        code, _ = self._req("POST", f"/v1/intelligence/{item_id}/status", body={"status": "bogus"})
        self.assertEqual(code, 400)
        code, upd = self._req("POST", f"/v1/intelligence/{item_id}/status", body={"status": "done"})
        self.assertEqual(code, 200)
        self.assertEqual(upd["status"], "done")

        # Hindsight export works & invalid day rejected
        code, _ = self._req("GET", "/v1/export/hindsight?day=not-a-day")
        self.assertEqual(code, 400)
        code, exp = self._req("GET", "/v1/export/hindsight?day=2026-12-05")
        self.assertEqual(code, 200)
        self.assertEqual(exp["schema"], "liferecorder.hindsight.v1")
        self.assertGreaterEqual(exp["fact_count"], 2)


if __name__ == "__main__":
    unittest.main()
