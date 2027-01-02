import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import zotero_pdf_text.fts as fts_module
from zotero_pdf_text.fts import (
    ChunkNotFoundError,
    DuplicateAttachmentKeyError,
    StaleLocatorError,
    check_chunk_freshness,
    check_locator_freshness,
    chunk_sha256,
    DEFAULT_CONTEXT_RECORD_LIMIT,
    _chunk_text,
    build_fts_index,
    connect_readonly,
    coverage_report,
    index_statistics,
    get_fulltext,
    get_item_context,
    holds_citation_keys,
    indexed_state_by_attachment,
    paper_citation_key_counts,
    search_fts,
)


class ConnectReadonlyPathTests(unittest.TestCase):
    """The index lives under `output_root`, which the user configures and can contain a `#`.

    Same defect as the Zotero readers, a different database: the truncated path is opened
    read-write/create, so the search path reports a missing schema and leaves a stray file.
    """

    def test_a_fragment_in_the_index_path_opens_the_real_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            holder = root / "output#1"
            holder.mkdir()
            jsonl = holder / "index.jsonl"
            sqlite_db = holder / "index.sqlite"
            _write_jsonl(jsonl)
            build_fts_index(jsonl, sqlite_db, chunk_chars=40, overlap_chars=5)
            before = {path.name for path in root.rglob("*")}

            con = connect_readonly(sqlite_db)
            try:
                chunks = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            finally:
                con.close()

            self.assertGreater(chunks, 0)
            created = {path.name for path in root.rglob("*")} - before
            self.assertEqual(created, set(), f"a read created files: {created}")


class FtsTests(unittest.TestCase):
    def test_build_search_and_fetch_fulltext(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            _write_jsonl(jsonl)

            summary = build_fts_index(jsonl, sqlite_db, chunk_chars=40, overlap_chars=5)

            self.assertEqual(summary.records, 2)
            self.assertGreater(summary.chunks, 1)
            results = search_fts(sqlite_db, "cultural consensus", limit=5)
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0].zotero_attachment_key, "ATTACH1")
            self.assertEqual(results[0].citation_key, "smithConsensus2024")
            self.assertIn("cultural", results[0].snippet.casefold())
            self.assertIs(results[0].has_math, True)
            self.assertEqual(results[0].markdown_sha256, "abc")
            self.assertIn("text", results[0].matched_fields)

            fulltext = get_fulltext(sqlite_db, attachment_key="ATTACH1", max_chars=50)
            self.assertEqual(fulltext.zotero_parent_key, "PARENT1")
            self.assertEqual(fulltext.citation_key, "smithConsensus2024")
            self.assertLessEqual(len(fulltext.text), 50)
            self.assertIs(fulltext.has_math, True)
            self.assertEqual(fulltext.markdown_sha256, "abc")

            fulltext_no_math = get_fulltext(sqlite_db, attachment_key="ATTACH2", max_chars=50)
            self.assertIs(fulltext_no_math.has_math, False)

            context = get_item_context(sqlite_db, parent_key="PARENT1")
            self.assertEqual(context["records"][0]["zotero_attachment_key"], "ATTACH1")
            self.assertEqual(context["records"][0]["citation_key"], "smithConsensus2024")
            self.assertIs(context["records"][0]["has_math"], True)

            citation_results = search_fts(sqlite_db, "smithConsensus2024", limit=1)
            self.assertEqual(citation_results[0].zotero_attachment_key, "ATTACH1")

            old_record_context = get_item_context(sqlite_db, parent_key="PARENT2")
            self.assertEqual(old_record_context["records"][0]["citation_key"], "")
            self.assertIs(old_record_context["records"][0]["has_math"], False)

            stats = index_statistics(sqlite_db)
            self.assertEqual(stats["records"], 2)
            self.assertEqual(stats["by_extraction_tool"]["pymupdf4llm.to_markdown"], 2)
            self.assertEqual(stats["by_has_math"], {True: 1, False: 1})

    def test_interrupted_rebuild_preserves_previous_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            _write_jsonl(jsonl)
            build_fts_index(jsonl, sqlite_db, chunk_chars=40, overlap_chars=5)
            previous_bytes = sqlite_db.read_bytes()

            with patch("zotero_pdf_text.fts._insert_chunk", side_effect=RuntimeError("boom")):
                with self.assertRaises(RuntimeError):
                    build_fts_index(jsonl, sqlite_db, chunk_chars=40, overlap_chars=5)

            # The previous database is untouched, byte-for-byte, and still queryable.
            self.assertEqual(sqlite_db.read_bytes(), previous_bytes)
            results = search_fts(sqlite_db, "cultural consensus", limit=5)
            self.assertEqual(len(results), 1)

            # No leftover temp file from the failed build.
            self.assertEqual(list(root.glob(".index.sqlite.tmp-*")), [])

    def test_failed_integrity_check_preserves_previous_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            _write_jsonl(jsonl)
            build_fts_index(jsonl, sqlite_db, chunk_chars=40, overlap_chars=5)
            previous_bytes = sqlite_db.read_bytes()

            with patch("zotero_pdf_text.fts._check_integrity", side_effect=RuntimeError("corrupt")):
                with self.assertRaises(RuntimeError):
                    build_fts_index(jsonl, sqlite_db, chunk_chars=40, overlap_chars=5)

            self.assertEqual(sqlite_db.read_bytes(), previous_bytes)
            self.assertEqual(list(root.glob(".index.sqlite.tmp-*")), [])

    def test_replace_retries_past_transient_permission_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            _write_jsonl(jsonl)

            real_replace = os.replace
            calls = {"count": 0}

            def flaky_replace(src, dst):
                calls["count"] += 1
                if calls["count"] < 3:
                    raise PermissionError("simulated concurrent reader")
                real_replace(src, dst)

            with patch("zotero_pdf_text._atomic.os.replace", side_effect=flaky_replace), patch(
                "zotero_pdf_text._atomic.time.sleep"
            ):
                summary = build_fts_index(jsonl, sqlite_db, chunk_chars=40, overlap_chars=5)

            self.assertEqual(calls["count"], 3)
            self.assertEqual(summary.records, 2)
            self.assertEqual(list(root.glob(".index.sqlite.tmp-*")), [])

    def test_replace_gives_up_after_exhausting_retries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            _write_jsonl(jsonl)

            with patch(
                "zotero_pdf_text._atomic.os.replace", side_effect=PermissionError("always locked")
            ), patch("zotero_pdf_text._atomic.time.sleep"):
                with self.assertRaises(PermissionError):
                    build_fts_index(jsonl, sqlite_db, chunk_chars=40, overlap_chars=5)

            self.assertFalse(sqlite_db.exists())
            self.assertEqual(list(root.glob(".index.sqlite.tmp-*")), [])

    def test_successful_rebuild_fully_replaces_previous_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            _write_jsonl(jsonl)
            build_fts_index(jsonl, sqlite_db, chunk_chars=40, overlap_chars=5)

            records = [json.loads(line) for line in jsonl.read_text(encoding="utf-8").splitlines()]
            records = records[:1]
            jsonl.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")

            summary = build_fts_index(jsonl, sqlite_db, chunk_chars=40, overlap_chars=5)

            self.assertEqual(summary.records, 1)
            self.assertEqual(list(root.glob(".index.sqlite.tmp-*")), [])
            results = search_fts(sqlite_db, "cultural consensus", limit=5)
            self.assertEqual(len(results), 1)
            self.assertEqual(search_fts(sqlite_db, "response time models", limit=5), [])

    def test_search_rejects_empty_query(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            _write_jsonl(jsonl)
            build_fts_index(jsonl, sqlite_db)

            with self.assertRaises(ValueError):
                search_fts(sqlite_db, " / ")

    def test_search_modes_and_bounds_are_explicit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            _write_jsonl(jsonl)
            build_fts_index(jsonl, sqlite_db)

            self.assertEqual(search_fts(sqlite_db, "cultural psychometric", search_mode="all_terms"), [])
            self.assertEqual(
                {result.zotero_attachment_key for result in search_fts(sqlite_db, "cultural psychometric", search_mode="any_terms")},
                {"ATTACH1", "ATTACH2"},
            )
            phrase_results = search_fts(sqlite_db, "cultural consensus", search_mode="phrase")
            self.assertEqual([result.zotero_attachment_key for result in phrase_results], ["ATTACH1"])
            self.assertEqual(
                [result.zotero_attachment_key for result in search_fts(sqlite_db, "consensus cultural", search_mode="all_terms")],
                ["ATTACH1"],
            )
            self.assertEqual(search_fts(sqlite_db, "consensus cultural", search_mode="phrase"), [])

            with self.assertRaises(ValueError):
                search_fts(sqlite_db, "topic", search_mode="unsupported")
            with self.assertRaises(ValueError):
                search_fts(sqlite_db, "x" * 65)
            with self.assertRaises(ValueError):
                search_fts(sqlite_db, "topic", limit=101)

    def test_title_matches_rank_before_body_only_matches_and_ties_are_deterministic(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            _write_jsonl(jsonl)
            records = [json.loads(line) for line in jsonl.read_text(encoding="utf-8").splitlines()]
            records[0].update({"title": "Unrelated", "text": "target " * 20})
            records[1].update({"title": "Target methods", "text": "unrelated"})
            jsonl.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
            build_fts_index(jsonl, sqlite_db)

            ranked = search_fts(sqlite_db, "target")
            self.assertEqual(ranked[0].zotero_attachment_key, "ATTACH2")

            records[0].update({"title": "Unrelated", "citation_key": "", "text": "target"})
            records[1].update({"title": "Unrelated", "citation_key": "target", "text": "unrelated"})
            jsonl.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
            build_fts_index(jsonl, sqlite_db)
            self.assertEqual(search_fts(sqlite_db, "target")[0].zotero_attachment_key, "ATTACH2")

            records[0].update({"title": "Tie", "creators": "", "citation_key": "", "text": "target"})
            records[1].update({"title": "Tie", "creators": "", "citation_key": "", "text": "target"})
            jsonl.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
            build_fts_index(jsonl, sqlite_db)
            self.assertEqual(
                [result.zotero_attachment_key for result in search_fts(sqlite_db, "target")],
                ["ATTACH1", "ATTACH2"],
            )

    def test_chunk_offsets_describe_the_stored_trimmed_text(self):
        text = "  abcdefghij  "
        chunks = list(_chunk_text(text, chunk_chars=5, overlap_chars=2))

        self.assertEqual(chunks[0], (0, 2, 7, "abcde", ""))
        self.assertEqual(chunks[-1], (2, 8, 12, "ghij", ""))
        for _, start, end, chunk, _heading_path in chunks:
            self.assertEqual(text[start:end], chunk)

    def test_rebuild_replaces_old_chunks_and_preserves_trimmed_offsets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            _write_jsonl(jsonl)
            build_fts_index(jsonl, sqlite_db)

            records = [json.loads(line) for line in jsonl.read_text(encoding="utf-8").splitlines()]
            records[0]["text"] = "  replacement evidence  "
            records[0]["char_count"] = len(records[0]["text"])
            jsonl.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
            build_fts_index(jsonl, sqlite_db)

            self.assertEqual(search_fts(sqlite_db, "bayesian"), [])
            replacement = get_fulltext(sqlite_db, attachment_key="ATTACH1", chunk_index=0)
            self.assertEqual((replacement.start_char, replacement.end_char, replacement.text), (2, 22, "replacement evidence"))

    def test_search_query_limit_is_the_result_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            _write_jsonl(jsonl)
            build_fts_index(jsonl, sqlite_db)

            class _RecordingConnection(sqlite3.Connection):
                captured_limit = None

                def execute(self, sql, parameters=()):
                    if "FROM chunks_fts f" in sql and "LIMIT ?" in sql:
                        type(self).captured_limit = parameters[-1]
                    return super().execute(sql, parameters)

            real_connect = sqlite3.connect

            def connect_with_recording(*args, **kwargs):
                kwargs.setdefault("factory", _RecordingConnection)
                return real_connect(*args, **kwargs)

            with patch("zotero_pdf_text.fts.sqlite3.connect", side_effect=connect_with_recording):
                search_fts(sqlite_db, "cultural", limit=1)
                self.assertEqual(_RecordingConnection.captured_limit, 1)
                search_fts(sqlite_db, "cultural", limit=100)

            self.assertEqual(_RecordingConnection.captured_limit, 100)

    def test_search_deduplicates_long_title_matches_before_applying_the_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            _write_jsonl(jsonl)
            records = [json.loads(line) for line in jsonl.read_text(encoding="utf-8").splitlines()]
            records[0].update({"title": "Shared title", "text": "x " * 2_000})
            records[1].update({"title": "Shared title", "text": "short"})
            jsonl.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
            build_fts_index(jsonl, sqlite_db, chunk_chars=20, overlap_chars=0)

            self.assertEqual(
                {result.zotero_attachment_key for result in search_fts(sqlite_db, "shared title", limit=2)},
                {"ATTACH1", "ATTACH2"},
            )

    def test_literal_brackets_in_body_text_do_not_win_the_representative_chunk(self):
        # Regression test: the per-record chunk-selection heuristic used to check for a literal
        # '[' in the snippet, which collides with citation/math brackets that commonly occur in
        # body text unrelated to the actual match. Neither chunk here genuinely matches the query
        # in its body (the match is title-only), so the bracket-free, lower-chunk_index chunk
        # should win on the ordinary score/chunk_index tie-break rather than the chunk that merely
        # happens to contain a literal bracket.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            _write_jsonl(jsonl)
            records = [json.loads(line) for line in jsonl.read_text(encoding="utf-8").splitlines()]
            records[0].update(
                {
                    "title": "Consensus study",
                    "text": (
                        "Plain background details unrelated to the search term whatsoever. "
                        "References [3][4][5] cited here for additional background context."
                    ),
                }
            )
            jsonl.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
            # Both sentences are 66 characters, so chunk_chars=66 puts the bracket-free sentence
            # in chunk_index 0 and the bracket-containing sentence in chunk_index 1.
            build_fts_index(jsonl, sqlite_db, chunk_chars=66, overlap_chars=0)

            results = search_fts(sqlite_db, "consensus", limit=1)

            self.assertEqual(results[0].zotero_attachment_key, "ATTACH1")
            self.assertEqual(results[0].chunk_index, 0)
            self.assertNotIn("[", results[0].snippet)

    def test_search_reports_actual_matching_fields_without_marker_collisions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            _write_jsonl(jsonl)
            record = json.loads(jsonl.read_text(encoding="utf-8").splitlines()[0])
            record.update(
                {
                    "title": "Alpha heading",
                    "creators": "Beta Author",
                    "citation_key": "gammaKey",
                    "text": "Delta body with original control-like content \u0002noise\u0003.",
                }
            )
            jsonl.write_text(json.dumps(record) + "\n", encoding="utf-8")
            build_fts_index(jsonl, sqlite_db)

            self.assertEqual(search_fts(sqlite_db, "alpha")[0].matched_fields, ["title"])
            self.assertEqual(search_fts(sqlite_db, "beta")[0].matched_fields, ["creators"])
            self.assertEqual(search_fts(sqlite_db, "delta")[0].matched_fields, ["text"])
            self.assertEqual(search_fts(sqlite_db, "gammaKey")[0].matched_fields, ["citation_key"])
            self.assertEqual(
                search_fts(sqlite_db, "alpha beta delta gammaKey")[0].matched_fields,
                ["title", "creators", "text", "citation_key"],
            )

    def test_exact_chunk_navigation_truncation_and_out_of_range_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            _write_jsonl(jsonl)
            record = json.loads(jsonl.read_text(encoding="utf-8").splitlines()[0])
            record.update({"text": "abcdefghijABCDEFGHIJklmnopqrst", "char_count": 30})
            jsonl.write_text(json.dumps(record) + "\n", encoding="utf-8")
            build_fts_index(jsonl, sqlite_db, chunk_chars=10, overlap_chars=0)

            first = get_fulltext(sqlite_db, attachment_key="ATTACH1", chunk_index=0)
            middle = get_fulltext(sqlite_db, attachment_key="ATTACH1", chunk_index=1, max_chars=5)
            last = get_fulltext(sqlite_db, attachment_key="ATTACH1", chunk_index=2)
            preview = get_fulltext(sqlite_db, attachment_key="ATTACH1", max_chars=12)

            self.assertEqual(first.chunk_count, 3)
            self.assertEqual((first.previous_chunk_index, first.next_chunk_index, first.has_more), (None, 1, True))
            self.assertEqual((middle.previous_chunk_index, middle.next_chunk_index, middle.has_more), (0, 2, True))
            self.assertEqual((last.previous_chunk_index, last.next_chunk_index, last.has_more), (1, None, False))
            self.assertEqual((middle.start_char, middle.end_char), (10, 15))
            self.assertEqual((middle.stored_chunk_char_start, middle.stored_chunk_char_end), (10, 20))
            self.assertTrue(middle.truncated)
            self.assertEqual(
                (preview.previous_chunk_index, preview.next_chunk_index, preview.has_more),
                (None, None, None),
            )
            self.assertEqual((preview.stored_chunk_char_start, preview.stored_chunk_char_end), (None, None))
            self.assertTrue(preview.truncated)

            with self.assertRaises(ChunkNotFoundError):
                get_fulltext(sqlite_db, attachment_key="ATTACH1", chunk_index=3)

    def test_zero_chunk_record_supports_preview_but_not_exact_chunk(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            _write_jsonl(jsonl)
            record = json.loads(jsonl.read_text(encoding="utf-8").splitlines()[0])
            record.update({"text": "", "char_count": 0, "word_count": 0})
            jsonl.write_text(json.dumps(record) + "\n", encoding="utf-8")
            build_fts_index(jsonl, sqlite_db)

            preview = get_fulltext(sqlite_db, attachment_key="ATTACH1")
            self.assertEqual((preview.text, preview.chunk_count, preview.truncated), ("", 0, False))
            with self.assertRaises(ChunkNotFoundError):
                get_fulltext(sqlite_db, attachment_key="ATTACH1", chunk_index=0)

    def test_content_hash_tracks_rebuilt_markdown_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            _write_jsonl(jsonl)
            build_fts_index(jsonl, sqlite_db)
            original = search_fts(sqlite_db, "cultural")[0].markdown_sha256
            build_fts_index(jsonl, sqlite_db)
            rebuilt_identical = search_fts(sqlite_db, "cultural")[0].markdown_sha256

            records = [json.loads(line) for line in jsonl.read_text(encoding="utf-8").splitlines()]
            records[0].update({"text": "Changed cultural evidence", "markdown_sha256": "changed"})
            jsonl.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
            build_fts_index(jsonl, sqlite_db)

            self.assertEqual(original, "abc")
            self.assertEqual(rebuilt_identical, original)
            self.assertEqual(search_fts(sqlite_db, "cultural")[0].markdown_sha256, "changed")

    def test_get_fulltext_bounds_the_chunk_query_for_large_documents(self):
        # Regression test: get_fulltext used to fetch every chunk row for a record before
        # truncating the assembled text to max_chars. A small window request against a very
        # large document should only ever pull a bounded number of chunk rows from SQLite.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            long_text = " ".join(f"word{i}" for i in range(5000))
            record = {
                "zotero_parent_key": "PARENT3",
                "zotero_attachment_key": "ATTACH3",
                "title": "Long document",
                "creators": "A",
                "year": "2024",
                "doi": "",
                "citation_key": "",
                "source_path": "long.pdf",
                "markdown_path": "long.md",
                "markdown_sha256": "x",
                "extraction_tool": "pymupdf4llm.to_markdown",
                "char_count": len(long_text),
                "word_count": 5000,
                "page_count": "50",
                "classification": "mapped_verified",
                "identity_status": "verified",
                "identity_rule": "doi_exact",
                "has_math": False,
                "text": long_text,
            }
            with jsonl.open("w", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(record) + "\n")
            summary = build_fts_index(jsonl, sqlite_db, chunk_chars=200, overlap_chars=20)
            self.assertGreater(summary.chunks, 50)

            class _RecordingConnection(sqlite3.Connection):
                captured_limit = None

                def execute(self, sql, parameters=()):
                    if "FROM chunks" in sql and "LIMIT ?" in sql:
                        type(self).captured_limit = parameters[-1]
                    return super().execute(sql, parameters)

            real_connect = sqlite3.connect

            def connect_with_recording(*args, **kwargs):
                kwargs.setdefault("factory", _RecordingConnection)
                return real_connect(*args, **kwargs)

            with patch("zotero_pdf_text.fts.sqlite3.connect", side_effect=connect_with_recording):
                result = get_fulltext(sqlite_db, attachment_key="ATTACH3", max_chars=500)

            self.assertIsNotNone(_RecordingConnection.captured_limit)
            self.assertLess(_RecordingConnection.captured_limit, summary.chunks)
            self.assertLessEqual(len(result.text), 500)

    def test_chunk_lookups_use_an_index_instead_of_scanning(self):
        # Performance regression guard: without an index on chunks(record_id, ...), every passage
        # fetch and chunk count scanned the whole chunks table (see docs/performance-baselines.md).
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            _write_jsonl(jsonl)
            build_fts_index(jsonl, sqlite_db)

            con = sqlite3.connect(sqlite_db)
            try:
                queries = [
                    "SELECT text FROM chunks WHERE record_id = 1 AND chunk_index = 0",
                    "SELECT COUNT(*) FROM chunks WHERE record_id = 1",
                ]
                for sql in queries:
                    plan = " ".join(row[3] for row in con.execute(f"EXPLAIN QUERY PLAN {sql}"))
                    with self.subTest(sql=sql):
                        self.assertIn("chunks_record_chunk_idx", plan)
            finally:
                con.close()

    def test_get_fulltext_covers_max_chars_for_non_default_chunk_sizing(self):
        # Regression test: the chunk-covering query used to compute a single LIMIT from the
        # DEFAULT_CHUNK_CHARS/DEFAULT_OVERLAP_CHARS estimate. An index built with a smaller
        # chunk_chars (as here) advances faster than that estimate assumes, so the old fixed
        # LIMIT under-fetched and silently returned less than max_chars of text even though
        # more was available.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            long_text = " ".join(f"word{i}" for i in range(5000))
            record = {
                "zotero_parent_key": "PARENT4",
                "zotero_attachment_key": "ATTACH4",
                "title": "Long document",
                "creators": "A",
                "year": "2024",
                "doi": "",
                "citation_key": "",
                "source_path": "long.pdf",
                "markdown_path": "long.md",
                "markdown_sha256": "x",
                "extraction_tool": "pymupdf4llm.to_markdown",
                "char_count": len(long_text),
                "word_count": 5000,
                "page_count": "50",
                "classification": "mapped_verified",
                "identity_status": "verified",
                "identity_rule": "doi_exact",
                "has_math": False,
                "text": long_text,
            }
            with jsonl.open("w", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(record) + "\n")
            build_fts_index(jsonl, sqlite_db, chunk_chars=2000, overlap_chars=200)

            result = get_fulltext(sqlite_db, attachment_key="ATTACH4", max_chars=12000)

            self.assertEqual(len(result.text), 12000)

    def test_get_item_context_bounds_record_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            record_count = DEFAULT_CONTEXT_RECORD_LIMIT + 10
            with jsonl.open("w", encoding="utf-8", newline="\n") as handle:
                for i in range(record_count):
                    handle.write(
                        json.dumps(
                            {
                                "zotero_parent_key": "SHARED_PARENT",
                                "zotero_attachment_key": f"ATTACH{i}",
                                "title": f"Paper {i}",
                                "creators": "A",
                                "year": "2024",
                                "doi": "",
                                "citation_key": "",
                                "source_path": f"{i}.pdf",
                                "markdown_path": f"{i}.md",
                                "markdown_sha256": "x",
                                "extraction_tool": "pymupdf4llm.to_markdown",
                                "char_count": 10,
                                "word_count": 2,
                                "page_count": "1",
                                "classification": "mapped_verified",
                                "identity_status": "verified",
                                "identity_rule": "doi_exact",
                                "has_math": False,
                                "text": "short",
                            }
                        )
                        + "\n"
                    )
            build_fts_index(jsonl, sqlite_db)

            context = get_item_context(sqlite_db, parent_key="SHARED_PARENT")
            self.assertEqual(len(context["records"]), DEFAULT_CONTEXT_RECORD_LIMIT)

            with self.assertRaises(ValueError):
                get_item_context(sqlite_db, parent_key="SHARED_PARENT", limit=0)

            with self.assertRaises(ValueError):
                get_item_context(sqlite_db)
            with self.assertRaises(ValueError):
                get_item_context(sqlite_db, parent_key="SHARED_PARENT", attachment_key="ATTACH0")


class DuplicateAttachmentKeyTests(unittest.TestCase):
    """A duplicate key must stop the build, and must not damage the index already in place.

    `get_fulltext` resolves an attachment to exactly one metadata row, so two rows sharing a key
    would make it return an arbitrary one -- silently, and differently depending on row order.
    The guard exists for that; these tests are what hold it there.
    """

    def _records(self) -> list[dict]:
        return [
            {
                "zotero_parent_key": "PARENT1",
                "zotero_attachment_key": "ATTACH1",
                "title": "First",
                "creators": "Jane Smith",
                "year": "2024",
                "doi": "",
                "citation_key": "first2024",
                "source_path": "one.pdf",
                "markdown_path": "one.md",
                "markdown_sha256": "abc",
                "extraction_tool": "pymupdf4llm.to_markdown",
                "char_count": 20,
                "word_count": 4,
                "page_count": "1",
                "classification": "mapped_verified",
                "identity_status": "verified",
                "identity_rule": "doi_exact",
                "has_math": False,
                "text": "Consensus modelling of shared knowledge.",
            }
        ]

    def _write(self, path: Path, records: list[dict]) -> None:
        path.write_text(
            "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8"
        )

    def test_duplicate_key_is_rejected_with_an_actionable_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            duplicated = self._records()
            duplicated.append(dict(duplicated[0], title="Second", markdown_path="two.md"))
            self._write(jsonl, duplicated)

            with self.assertRaises(DuplicateAttachmentKeyError) as caught:
                build_fts_index(jsonl, root / "index.sqlite")

            message = str(caught.exception)
            self.assertIn("ATTACH1", message)
            # The guard is only useful if it says how to resolve the duplicate it found.
            self.assertIn("find-duplicate-attachments", message)

    def test_rejected_rebuild_leaves_the_published_index_queryable(self):
        """The rejection happens mid-build, so the previous index must survive it untouched."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            self._write(jsonl, self._records())
            build_fts_index(jsonl, sqlite_db)
            self.assertTrue(search_fts(sqlite_db, "consensus", limit=1))
            published_bytes = sqlite_db.read_bytes()

            duplicated = self._records()
            duplicated.append(dict(duplicated[0], title="Second"))
            self._write(jsonl, duplicated)
            with self.assertRaises(DuplicateAttachmentKeyError):
                build_fts_index(jsonl, sqlite_db)

            self.assertEqual(sqlite_db.read_bytes(), published_bytes)
            self.assertTrue(search_fts(sqlite_db, "consensus", limit=1))
            # A failed build must not leave its scratch database behind either.
            self.assertEqual(list(root.glob(".index.sqlite.tmp-*")), [])

    def test_blank_attachment_keys_do_not_collide_with_each_other(self):
        """Only real keys are deduplicated; the guard skips empty ones rather than merging them."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            keyless = [
                dict(self._records()[0], zotero_attachment_key="", citation_key="a2024"),
                dict(self._records()[0], zotero_attachment_key="", citation_key="b2024"),
            ]
            self._write(jsonl, keyless)
            summary = build_fts_index(jsonl, root / "index.sqlite")
            self.assertEqual(summary.records, 2)


class LocatorFreshnessTests(unittest.TestCase):
    """A locator must not silently retrieve text from a different document version.

    The policy is refusal: a caller that supplies its locator's content hash is asking to be held
    to one version of the document, and serving the chunk at that index out of replaced content
    would return different text under a citation the caller has already formed.
    """

    def _index(self, tmp: str) -> Path:
        root = Path(tmp)
        jsonl = root / "index.jsonl"
        sqlite_db = root / "index.sqlite"
        _write_jsonl(jsonl)
        build_fts_index(jsonl, sqlite_db, chunk_chars=40, overlap_chars=5)
        return sqlite_db

    def test_omitted_hash_retrieves_without_verification(self):
        """Reading a document you never searched for stays legal -- no locator, no check."""
        with tempfile.TemporaryDirectory() as tmp:
            sqlite_db = self._index(tmp)
            fulltext = get_fulltext(sqlite_db, attachment_key="ATTACH1", max_chars=50)
            self.assertEqual(fulltext.markdown_sha256, "abc")

    def test_matching_hash_is_checked_against_stored_content(self):
        """The stored hash is what the check receives, not the caller's own value echoed back."""
        with tempfile.TemporaryDirectory() as tmp:
            sqlite_db = self._index(tmp)
            seen: list[tuple[str | None, str]] = []
            with patch(
                "zotero_pdf_text.fts.check_locator_freshness",
                side_effect=lambda expected, actual, **kwargs: seen.append((expected, actual)),
            ):
                get_fulltext(
                    sqlite_db,
                    attachment_key="ATTACH1",
                    max_chars=50,
                    expected_content_sha256="abc",
                )
            self.assertEqual(seen, [("abc", "abc")])

    def test_stale_hash_refuses_retrieval(self):
        with tempfile.TemporaryDirectory() as tmp:
            sqlite_db = self._index(tmp)
            with self.assertRaises(StaleLocatorError):
                get_fulltext(
                    sqlite_db,
                    attachment_key="ATTACH1",
                    max_chars=50,
                    expected_content_sha256="stale-hash-from-a-previous-conversion",
                )

    def test_stale_error_carries_both_hashes(self):
        """The MCP layer reports cited-vs-current, so both must survive on the exception."""
        with self.assertRaises(StaleLocatorError) as caught:
            check_locator_freshness("cited", "current", attachment_key="ATTACH1")
        self.assertEqual(caught.exception.expected, "cited")
        self.assertEqual(caught.exception.actual, "current")

    def test_matching_hash_is_permitted(self):
        check_locator_freshness("same", "same", attachment_key="ATTACH1")

    # A document whose early chunks stay byte-identical when only its tail is rewritten:
    # chunk 0 spans characters 0-40 and chunk 3 ends at 145, so an edit from index 153 onward
    # touches the final chunk alone. That is what makes "changed elsewhere" a real condition
    # here rather than a stipulated one.
    _DOCUMENT = (
        "STABLE opening passage about cultural consensus theory and shared knowledge. "
        "Middle section carries additional prose for padding purposes here. "
        "TAILMARK original closing sentence."
    )
    _REVISED = _DOCUMENT.replace(
        "original closing sentence.", "REVISED closing sentence recovered by an OCR pass."
    )

    def _write_document(self, path: Path, text: str) -> None:
        record = {
            "zotero_parent_key": "PARENT1",
            "zotero_attachment_key": "ATTACH1",
            "title": "Cultural consensus theory",
            "creators": "Jane Smith",
            "year": "2024",
            "doi": "10.1000/one",
            "citation_key": "smithConsensus2024",
            "source_path": "one.pdf",
            "markdown_path": "one.md",
            # A real digest of the body, so rebuilding after an edit changes it the way a
            # reconversion would, instead of the test asserting a hand-written value.
            "markdown_sha256": chunk_sha256(text),
            "extraction_tool": "pymupdf4llm.to_markdown",
            "char_count": len(text),
            "word_count": len(text.split()),
            "page_count": "1",
            "classification": "mapped_verified",
            "identity_status": "verified",
            "identity_rule": "doi_exact",
            "has_math": False,
            "text": text,
        }
        path.write_text(json.dumps(record) + "\n", encoding="utf-8")

    def test_chunk_hash_survives_a_reconversion_elsewhere_in_the_document(self):
        """The point of chunk-level hashing: an unchanged passage stays citable.

        The document's tail really is rewritten here and its recorded hash really does change, so
        the document-level check refuses every locator into the record -- including locators into
        chunks the edit never touched. Verifying by chunk hash must still allow those, and must
        still refuse the chunk that actually changed.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            self._write_document(jsonl, self._DOCUMENT)
            build_fts_index(jsonl, sqlite_db, chunk_chars=40, overlap_chars=5)

            cited_early = get_fulltext(sqlite_db, attachment_key="ATTACH1", chunk_index=0)
            cited_tail = get_fulltext(sqlite_db, attachment_key="ATTACH1", chunk_index=4)
            cited_document_hash = cited_early.markdown_sha256
            self.assertIn("TAILMARK original", cited_tail.text)

            self._write_document(jsonl, self._REVISED)
            build_fts_index(jsonl, sqlite_db, chunk_chars=40, overlap_chars=5)

            # The document hash genuinely moved, so it refuses a read of the whole document.
            after = get_fulltext(sqlite_db, attachment_key="ATTACH1", chunk_index=0)
            self.assertNotEqual(after.markdown_sha256, cited_document_hash)
            with self.assertRaises(StaleLocatorError):
                get_fulltext(
                    sqlite_db,
                    attachment_key="ATTACH1",
                    expected_content_sha256=cited_document_hash,
                )
            # It cannot be aimed at the untouched early chunk at all: see
            # test_a_document_hash_cannot_verify_an_exact_chunk for why that combination is
            # refused rather than answered by the coarser check.
            with self.assertRaises(ValueError):
                get_fulltext(
                    sqlite_db,
                    attachment_key="ATTACH1",
                    chunk_index=0,
                    expected_content_sha256=cited_document_hash,
                )

            # The early chunk is byte-identical, so its locator still verifies and returns it.
            self.assertEqual(after.text, cited_early.text)
            recovered = get_fulltext(
                sqlite_db,
                attachment_key="ATTACH1",
                chunk_index=0,
                expected_chunk_sha256=cited_early.chunk_sha256,
            )
            self.assertEqual(recovered.text, cited_early.text)

            # The chunk that was actually rewritten is refused by its own hash.
            with self.assertRaises(StaleLocatorError):
                get_fulltext(
                    sqlite_db,
                    attachment_key="ATTACH1",
                    chunk_index=4,
                    expected_chunk_sha256=cited_tail.chunk_sha256,
                )
            self.assertIn(
                "REVISED", get_fulltext(sqlite_db, attachment_key="ATTACH1", chunk_index=4).text
            )

    def test_a_document_hash_cannot_verify_an_exact_chunk(self):
        """The combination is refused because it is unsound, not merely imprecise.

        Calling the document hash "coarser" suggests it over-refuses in the safe direction. For an
        exact chunk request it does the opposite. ``markdown_sha256`` covers the converted text and
        nothing about how that text was divided, so re-indexing the *same* document at a different
        chunk size leaves the document hash matching while chunk N now holds a different passage.
        The check would pass and the wrong text would be returned under the caller's citation --
        the precise failure the locator exists to prevent, arriving with a success response.

        This test rebuilds from byte-identical source text, so nothing but the chunking changed.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            self._write_document(jsonl, self._DOCUMENT)
            build_fts_index(jsonl, sqlite_db, chunk_chars=40, overlap_chars=5)

            cited = get_fulltext(sqlite_db, attachment_key="ATTACH1", chunk_index=1)
            document_hash = cited.markdown_sha256

            # Same text, different chunking: exactly what re-running the pipeline with another
            # chunk size does.
            build_fts_index(jsonl, sqlite_db, chunk_chars=20, overlap_chars=5)
            now_at_the_same_index = get_fulltext(sqlite_db, attachment_key="ATTACH1", chunk_index=1)

            # The premise: the document hash is unchanged, and the passage at that index is not.
            self.assertEqual(now_at_the_same_index.markdown_sha256, document_hash)
            self.assertNotEqual(now_at_the_same_index.text, cited.text)

            # So the document hash is refused for this request rather than allowed to pass.
            with self.assertRaises(ValueError) as caught:
                get_fulltext(
                    sqlite_db,
                    attachment_key="ATTACH1",
                    chunk_index=1,
                    expected_content_sha256=document_hash,
                )
            self.assertIn("chunk_sha256", str(caught.exception))

            # The chunk hash is the sound path, and it refuses this correctly.
            with self.assertRaises(StaleLocatorError):
                get_fulltext(
                    sqlite_db,
                    attachment_key="ATTACH1",
                    chunk_index=1,
                    expected_chunk_sha256=cited.chunk_sha256,
                )

    def test_a_document_hash_still_verifies_a_whole_document_read(self):
        """The guard narrows where the document hash applies; it does not remove it.

        Without an exact chunk_index there is no chunk boundary to be wrong about, so the check is
        sound there and stays available for a caller reading a document it never searched.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            self._write_document(jsonl, self._DOCUMENT)
            build_fts_index(jsonl, sqlite_db, chunk_chars=40, overlap_chars=5)
            cited = get_fulltext(sqlite_db, attachment_key="ATTACH1")

            self.assertTrue(
                get_fulltext(
                    sqlite_db,
                    attachment_key="ATTACH1",
                    expected_content_sha256=cited.markdown_sha256,
                ).text
            )

            self._write_document(jsonl, self._REVISED)
            build_fts_index(jsonl, sqlite_db, chunk_chars=40, overlap_chars=5)
            with self.assertRaises(StaleLocatorError):
                get_fulltext(
                    sqlite_db,
                    attachment_key="ATTACH1",
                    expected_content_sha256=cited.markdown_sha256,
                )

    def test_chunk_hash_takes_precedence_over_a_stale_document_hash(self):
        """Both supplied: the chunk hash decides, and the document hash is not also enforced.

        Without this, changing retrieval to require both would still pass every other test while
        silently breaking the documented contract.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            self._write_document(jsonl, self._DOCUMENT)
            build_fts_index(jsonl, sqlite_db, chunk_chars=40, overlap_chars=5)
            cited_early = get_fulltext(sqlite_db, attachment_key="ATTACH1", chunk_index=0)
            stale_document_hash = cited_early.markdown_sha256

            self._write_document(jsonl, self._REVISED)
            build_fts_index(jsonl, sqlite_db, chunk_chars=40, overlap_chars=5)

            passage = get_fulltext(
                sqlite_db,
                attachment_key="ATTACH1",
                chunk_index=0,
                expected_chunk_sha256=cited_early.chunk_sha256,
                expected_content_sha256=stale_document_hash,
            )
            self.assertEqual(passage.text, cited_early.text)
            # The response carries the current document hash, not the stale one it was handed.
            self.assertNotEqual(passage.markdown_sha256, stale_document_hash)

    def test_a_wrong_chunk_hash_is_not_rescued_by_a_correct_document_hash(self):
        """The other direction of precedence: no fallback to the coarser check."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            self._write_document(jsonl, self._DOCUMENT)
            build_fts_index(jsonl, sqlite_db, chunk_chars=40, overlap_chars=5)
            current = get_fulltext(sqlite_db, attachment_key="ATTACH1", chunk_index=0)

            with self.assertRaises(StaleLocatorError):
                get_fulltext(
                    sqlite_db,
                    attachment_key="ATTACH1",
                    chunk_index=0,
                    expected_chunk_sha256=chunk_sha256("text this chunk never held"),
                    expected_content_sha256=current.markdown_sha256,
                )

    def test_chunk_hash_refuses_replaced_chunk_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            sqlite_db = self._index(tmp)
            with self.assertRaises(StaleLocatorError) as caught:
                get_fulltext(
                    sqlite_db,
                    attachment_key="ATTACH1",
                    chunk_index=0,
                    expected_chunk_sha256=chunk_sha256("text this chunk never held"),
                )
            self.assertEqual(caught.exception.expected, chunk_sha256("text this chunk never held"))
            self.assertNotEqual(caught.exception.actual, caught.exception.expected)

    def test_chunk_hash_is_checked_against_untruncated_stored_text(self):
        """A smaller max_chars window must not change whether the locator verifies."""
        with tempfile.TemporaryDirectory() as tmp:
            sqlite_db = self._index(tmp)
            full = get_fulltext(sqlite_db, attachment_key="ATTACH1", chunk_index=0)
            narrow = get_fulltext(
                sqlite_db,
                attachment_key="ATTACH1",
                chunk_index=0,
                max_chars=5,
                expected_chunk_sha256=full.chunk_sha256,
            )
            self.assertTrue(narrow.truncated)
            self.assertEqual(narrow.chunk_sha256, full.chunk_sha256)

    def test_chunk_hash_requires_an_exact_chunk_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            sqlite_db = self._index(tmp)
            with self.assertRaises(ValueError):
                get_fulltext(
                    sqlite_db,
                    attachment_key="ATTACH1",
                    expected_chunk_sha256=chunk_sha256("anything"),
                )

    def test_preview_reports_no_chunk_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            sqlite_db = self._index(tmp)
            self.assertIsNone(get_fulltext(sqlite_db, attachment_key="ATTACH1").chunk_sha256)

    def test_chunk_freshness_accepts_matching_text(self):
        check_chunk_freshness(
            chunk_sha256("a passage"), "a passage", attachment_key="ATTACH1", chunk_index=0
        )

    def test_search_locator_round_trips_into_retrieval(self):
        """The payoff: a locator handed out by search is accepted verbatim by retrieval."""
        with tempfile.TemporaryDirectory() as tmp:
            sqlite_db = self._index(tmp)
            hit = search_fts(sqlite_db, "cultural consensus", limit=1)[0]
            passage = get_fulltext(
                sqlite_db,
                attachment_key=hit.zotero_attachment_key,
                max_chars=50,
                expected_content_sha256=hit.markdown_sha256,
            )
            self.assertEqual(passage.markdown_sha256, hit.markdown_sha256)


class IndexStatisticsTests(unittest.TestCase):
    """Rank 9 moved these aggregates from a `SELECT *`-and-count-in-Python loop into SQL.

    The numbers are the contract; where they are computed is not. The parity test below is the
    one that matters: it recounts the same rows in Python and requires SQL to agree. It runs
    against `_build_diverse`, not the shared two-record fixture, because a fixture whose rows
    share one value per grouped column cannot tell a working GROUP BY from a broken one -- every
    assertion would compare a single-key dict to itself.
    """

    # The shared `_write_jsonl` fixture holds two records whose classification, identity_status
    # and extraction_tool are all identical, so every grouped assertion against it compares a
    # one-key dict to a one-key dict and a broken GROUP BY would still pass. These records give
    # each grouped column more than one distinct value, which is the minimum needed for the
    # parity test below to constrain anything at all.
    _DIVERSE_RECORDS = (
        ("ATTACH1", "mapped_verified", "verified", "pymupdf4llm.to_markdown", True, 80, 10),
        ("ATTACH2", "mapped_verified", "verified", "pymupdf4llm.to_markdown", False, 50, 8),
        ("ATTACH3", "mapped_unverified", "unverified", "marker", True, 120, 17),
        ("ATTACH4", "unmapped", "unverified", "pymupdf4llm.to_markdown+glm-ocr", False, 30, 4),
    )

    def _build(self, root: Path) -> Path:
        jsonl = root / "index.jsonl"
        sqlite_db = root / "index.sqlite"
        _write_jsonl(jsonl)
        build_fts_index(jsonl, sqlite_db, chunk_chars=40, overlap_chars=5)
        return sqlite_db

    def _build_diverse(self, root: Path) -> Path:
        jsonl = root / "diverse.jsonl"
        sqlite_db = root / "diverse.sqlite"
        records = [
            {
                "zotero_parent_key": "PARENT" + key[-1],
                "zotero_attachment_key": key,
                "title": "Record " + key,
                "creators": "Author One",
                "year": "2026",
                "doi": "",
                "citation_key": "record" + key,
                "source_path": key + ".pdf",
                "markdown_path": key + ".md",
                "markdown_sha256": "hash" + key,
                "extraction_tool": tool,
                "char_count": chars,
                "word_count": words,
                "page_count": "1",
                "classification": classification,
                "identity_status": identity,
                "identity_rule": "doi_exact",
                "has_math": math,
                "text": "Body text for " + key,
            }
            for key, classification, identity, tool, math, chars, words in self._DIVERSE_RECORDS
        ]
        jsonl.write_text(
            "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8"
        )
        build_fts_index(jsonl, sqlite_db, chunk_chars=40, overlap_chars=5)
        return sqlite_db

    def test_sql_aggregates_match_a_python_recount(self):
        with tempfile.TemporaryDirectory() as tmp:
            sqlite_db = self._build_diverse(Path(tmp))
            stats = index_statistics(sqlite_db)

            # Guard the guard: if the fixture ever loses its variety this test silently stops
            # constraining the GROUP BY, which is exactly how the first version of it passed
            # while asserting nothing.
            self.assertGreater(len(stats["by_classification"]), 1)
            self.assertGreater(len(stats["by_extraction_tool"]), 1)
            self.assertGreater(len(stats["by_identity_status"]), 1)

            con = connect_readonly(sqlite_db)
            con.row_factory = sqlite3.Row
            try:
                rows = con.execute("SELECT * FROM metadata").fetchall()
                chunks = con.execute("SELECT COUNT(*) AS n FROM chunks").fetchone()["n"]
            finally:
                con.close()

            self.assertEqual(stats["records"], len(rows))
            self.assertEqual(stats["chunks"], int(chunks))
            self.assertEqual(stats["total_chars"], sum(int(r["char_count"] or 0) for r in rows))
            self.assertEqual(stats["total_words"], sum(int(r["word_count"] or 0) for r in rows))
            for payload_key, column in (
                ("by_classification", "classification"),
                ("by_identity_status", "identity_status"),
                ("by_extraction_tool", "extraction_tool"),
            ):
                expected: dict[str, int] = {}
                for row in rows:
                    expected[row[column] or ""] = expected.get(row[column] or "", 0) + 1
                self.assertEqual(stats[payload_key], expected)
            expected_math: dict[bool, int] = {}
            for row in rows:
                expected_math[bool(row["has_math"])] = expected_math.get(bool(row["has_math"]), 0) + 1
            self.assertEqual(stats["by_has_math"], expected_math)

    def test_has_math_keys_stay_booleans(self):
        """`has_math` is stored as 0/1; the payload has always keyed it true/false.

        A GROUP BY that reported the stored integers would change every consumer's key type
        without changing a single count, which is the kind of break a totals check misses.
        """
        with tempfile.TemporaryDirectory() as tmp:
            stats = index_statistics(self._build(Path(tmp)))
            self.assertEqual({type(key) for key in stats["by_has_math"]}, {bool})
            self.assertEqual(stats["by_has_math"], {True: 1, False: 1})

    def test_an_empty_index_reports_zeros_rather_than_none(self):
        """SUM() over no rows is NULL in SQLite. Without COALESCE this returned null totals."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            jsonl.write_text("", encoding="utf-8")
            build_fts_index(jsonl, sqlite_db, chunk_chars=40, overlap_chars=5)
            stats = index_statistics(sqlite_db)
            self.assertEqual(stats["records"], 0)
            self.assertEqual(stats["chunks"], 0)
            self.assertEqual(stats["total_chars"], 0)
            self.assertEqual(stats["total_words"], 0)
            self.assertEqual(stats["by_classification"], {})

    def test_the_generation_is_reported_only_when_the_caller_knows_it(self):
        """Never inferred from the database path -- see the docstring on `index_statistics`."""
        with tempfile.TemporaryDirectory() as tmp:
            sqlite_db = self._build(Path(tmp))
            unlabelled = index_statistics(sqlite_db)
            self.assertIsNone(unlabelled["generation_id"])
            self.assertIsNone(unlabelled["published_at"])

            labelled = index_statistics(
                sqlite_db,
                generation_id="20260101T000000Z-0123abcd",
                published_at="2026-01-01T00:00:00+00:00",
            )
            self.assertEqual(labelled["generation_id"], "20260101T000000Z-0123abcd")
            self.assertEqual(labelled["published_at"], "2026-01-01T00:00:00+00:00")

    def test_the_payload_says_what_it_is_a_statistic_about(self):
        """The name "coverage" invited a reading these numbers cannot support."""
        with tempfile.TemporaryDirectory() as tmp:
            stats = index_statistics(self._build(Path(tmp)))
            self.assertEqual(stats["scope"], "indexed_snapshot")
            self.assertIn("not what share of the Zotero library", str(stats["scope_note"]))
            self.assertIn("audit-library", str(stats["scope_note"]))

    def test_the_deprecated_alias_still_returns_the_same_numbers(self):
        with tempfile.TemporaryDirectory() as tmp:
            sqlite_db = self._build(Path(tmp))
            self.assertEqual(coverage_report(sqlite_db), index_statistics(sqlite_db))


class CitationKeyCountTests(unittest.TestCase):
    def _build(self, root: Path, records: list[tuple[str, str]]) -> Path:
        jsonl = root / "index.jsonl"
        jsonl.write_text(
            "".join(
                json.dumps(_filter_record(f"ATTACH{i}", zotero_parent_key=parent, citation_key=key)) + "\n"
                for i, (parent, key) in enumerate(records)
            ),
            encoding="utf-8",
        )
        build_fts_index(jsonl, root / "index.sqlite")
        return root / "index.sqlite"

    # GH-310 AC-17, AC-18
    def test_papers_count_parents_and_blank_citation_keys_do_not_count(self):
        records = [("PARENTAA", ""), ("PARENTAA", "a2024"), ("PARENTBB", " \t\n"), ("", "c2024")]
        with tempfile.TemporaryDirectory() as tmp:
            db = self._build(Path(tmp), records)
            self.assertEqual(paper_citation_key_counts(db), (2, 1))
            self.assertTrue(holds_citation_keys(db))

    # GH-310 AC-15, AC-18
    def test_blank_keys_only_or_no_records_hold_no_citation_keys(self):
        for records in ([("PARENTAA", "  "), ("PARENTBB", "")], []):
            with self.subTest(records=records), tempfile.TemporaryDirectory() as tmp:
                db = self._build(Path(tmp), records)
                self.assertFalse(holds_citation_keys(db))
                self.assertEqual(paper_citation_key_counts(db), (len(records), 0))


class IndexedStateByAttachmentTests(unittest.TestCase):
    def test_more_keys_than_one_batch_are_queried_in_bounded_batches(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl_path = root / "index.jsonl"
            sqlite_path = root / "index.sqlite"
            _write_jsonl(jsonl_path)
            build_fts_index(jsonl_path, sqlite_path)
            # Far more keys than one batch (and than SQLite's historical 999-parameter cap), with
            # the two indexed keys sorting into different batches.
            keys = ["ATTACH1", "ATTACH2", *(f"ATTACH1_{i:05d}" for i in range(1500))]

            with patch("zotero_pdf_text.fts.INDEXED_STATE_BATCH_SIZE", 500):
                states = indexed_state_by_attachment(sqlite_path, keys)

            self.assertEqual(set(states), {"ATTACH1", "ATTACH2"})
            self.assertEqual(states["ATTACH1"]["extraction_tool"], "pymupdf4llm.to_markdown")
            self.assertEqual(set(states["ATTACH2"]), {"extraction_tool", "indexed_at", "source_sha256"})

    def test_no_keys_does_not_open_the_database(self):
        self.assertEqual(indexed_state_by_attachment(Path("does-not-exist.sqlite"), []), {})


class SearchWithinAttachmentTests(unittest.TestCase):
    def test_constrains_to_one_attachment_among_siblings_and_returns_several_chunks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            _write_jsonl(jsonl)
            records = [json.loads(line) for line in jsonl.read_text(encoding="utf-8").splitlines()]
            sibling = dict(records[0], zotero_attachment_key="ATTACH3", title="Appendix",
                           citation_key="", text="Appendix: consensus estimation details and consensus priors.")
            records[0]["text"] = "Consensus one. " + "filler words here. " * 5 + "Consensus two again."
            jsonl.write_text("".join(json.dumps(r) + "\n" for r in [*records, sibling]), encoding="utf-8")
            build_fts_index(jsonl, sqlite_db, chunk_chars=40, overlap_chars=5)

            within = search_fts(sqlite_db, "consensus", limit=10, attachment_key="ATTACH1")
            self.assertGreater(len(within), 1)
            self.assertEqual({r.zotero_attachment_key for r in within}, {"ATTACH1"})
            self.assertEqual(len({r.chunk_index for r in within}), len(within))
            self.assertEqual(within, search_fts(sqlite_db, "consensus", limit=10, attachment_key="ATTACH1"))
            self.assertEqual(len(search_fts(sqlite_db, "consensus", limit=1, attachment_key="ATTACH1")), 1)
            self.assertEqual(
                {r.zotero_attachment_key for r in search_fts(sqlite_db, "consensus", attachment_key="ATTACH3")},
                {"ATTACH3"},
            )
            self.assertEqual(search_fts(sqlite_db, "estimation", attachment_key="ATTACH1"), [])
            self.assertEqual(search_fts(sqlite_db, "psychometric", attachment_key="ATTACH1"), [])
            with self.assertRaises(KeyError):
                search_fts(sqlite_db, "consensus", attachment_key="ABSENT1")
            with self.assertRaises(ValueError):
                search_fts(sqlite_db, " / ", attachment_key="ATTACH1")
            # Scoped search matches body text only: a title-only term matches no chunk.
            self.assertTrue(search_fts(sqlite_db, "theory", limit=10))
            self.assertEqual(search_fts(sqlite_db, "theory", attachment_key="ATTACH1"), [])
            self.assertEqual(search_fts(sqlite_db, "smithConsensus2024", attachment_key="ATTACH1"), [])
            self.assertEqual(
                {tuple(r.matched_fields) for r in search_fts(sqlite_db, "consensus", attachment_key="ATTACH1")},
                {("text",)},
            )
            # Global search still keeps one best chunk per attachment.
            self.assertEqual(
                sorted(r.zotero_attachment_key for r in search_fts(sqlite_db, "consensus", limit=10)),
                ["ATTACH1", "ATTACH3"],
            )


    def test_scoped_scan_is_bounded_by_rowid_among_many_matching_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            base = {
                "title": "t", "creators": "c", "markdown_sha256": "x", "classification": "mapped_verified",
                "identity_status": "verified", "identity_rule": "doi_exact",
            }
            with jsonl.open("w", encoding="utf-8", newline="\n") as handle:
                for i in range(200):
                    text = f"consensus passage {i}. " * 10 + ("target marker." if i == 123 else "")
                    handle.write(json.dumps(dict(base, zotero_parent_key=f"P{i}", zotero_attachment_key=f"A{i}", text=text)) + "\n")
            build_fts_index(jsonl, sqlite_db, chunk_chars=60, overlap_chars=5)

            statements: list[str] = []
            real_connect = fts_module.connect_readonly

            def traced(path: Path) -> sqlite3.Connection:
                con = real_connect(path)
                con.set_trace_callback(statements.append)
                return con

            with patch.object(fts_module, "connect_readonly", traced):
                within = search_fts(sqlite_db, "consensus", limit=50, attachment_key="A123")
            self.assertTrue(within)
            self.assertEqual({r.zotero_attachment_key for r in within}, {"A123"})
            self.assertEqual(
                [r.chunk_index for r in search_fts(sqlite_db, "marker", attachment_key="A123")],
                [r.chunk_index for r in search_fts(sqlite_db, "marker", limit=5) if r.zotero_attachment_key == "A123"],
            )

            ranking_sql = next(sql for sql in statements if "WITH matches" in sql)
            con = sqlite3.connect(sqlite_db)
            try:
                plan = " ".join(row[3] for row in con.execute("EXPLAIN QUERY PLAN " + ranking_sql))
            finally:
                con.close()
            # FTS5 encodes a MATCH plus a rowid lower and upper bound as "M...><" in its index string.
            self.assertRegex(plan, r"VIRTUAL TABLE INDEX \d+:M\d*><")

    def test_duplicate_attachment_key_rows_resolve_to_the_record_retrieval_uses(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            sqlite_db = root / "index.sqlite"
            _write_jsonl(jsonl)
            build_fts_index(jsonl, sqlite_db)
            # Builds refuse duplicate keys; simulate a legacy/foreign index that has one anyway.
            con = sqlite3.connect(sqlite_db)
            try:
                con.execute(
                    "INSERT INTO metadata (record_id, zotero_parent_key, zotero_attachment_key, title,"
                    " creators, year, doi, citation_key, source_path, markdown_path, markdown_sha256,"
                    " extraction_tool, char_count, word_count, page_count, classification,"
                    " identity_status, identity_rule, has_math, source_sha256, indexed_at)"
                    " SELECT 99, zotero_parent_key, 'ATTACH1', title, creators, year, doi,"
                    " citation_key, source_path, markdown_path, markdown_sha256, extraction_tool, char_count,"
                    " word_count, page_count, classification, identity_status, identity_rule, has_math,"
                    " source_sha256, indexed_at FROM metadata WHERE zotero_attachment_key = 'ATTACH2'"
                )
                con.execute(
                    "INSERT INTO chunks (chunk_id, record_id, chunk_index, start_char, end_char, text)"
                    " VALUES (999, 99, 0, 0, 20, 'Consensus impostor.')"
                )
                con.execute(
                    "INSERT INTO chunks_fts (rowid, title, creators, text, citation_key, record_id, chunk_id)"
                    " VALUES (999, '', '', 'Consensus impostor.', '', 99, 999)"
                )
                con.commit()
            finally:
                con.close()

            within = search_fts(sqlite_db, "consensus", limit=10, attachment_key="ATTACH1")
            self.assertTrue(within)
            self.assertEqual({r.markdown_sha256 for r in within}, {"abc"})
            for hit in within:
                fulltext = get_fulltext(
                    sqlite_db, attachment_key="ATTACH1", chunk_index=hit.chunk_index, expected_chunk_sha256=hit.chunk_sha256
                )
                self.assertNotIn("impostor", fulltext.text)


class ImageDestinationSearchTests(unittest.TestCase):
    """Generated image destinations are not body text (#35)."""

    def _build(self, root: Path) -> tuple[Path, str, str]:
        image_path = str(root / "private-images" / "Latent-Growth-Mixtures-fig1.png")
        text = (
            f"Intro prose about sampling. ![Figure one caption]({image_path}) "
            "Ordinary [visible link](https://example.org) text follows."
        )
        record = {
            "zotero_parent_key": "PARENT1",
            "zotero_attachment_key": "ATTACH1",
            "title": "Placeholder title",
            "creators": "Jane Smith",
            "year": "2024",
            "markdown_sha256": "abc",
            "text": text,
        }
        jsonl = root / "index.jsonl"
        jsonl.write_text(json.dumps(record) + "\n", encoding="utf-8")
        sqlite_db = root / "index.sqlite"
        build_fts_index(jsonl, sqlite_db, chunk_chars=4000, overlap_chars=0)
        return sqlite_db, text, image_path

    def test_phrase_only_in_image_filename_does_not_match_body(self):
        with tempfile.TemporaryDirectory() as tmp:
            sqlite_db, _, _ = self._build(Path(tmp))
            self.assertEqual(search_fts(sqlite_db, '"latent growth mixtures"', limit=5), [])
            self.assertEqual(search_fts(sqlite_db, "png", limit=5), [])

    def test_prose_alt_and_link_text_still_match_and_chunk_verifies(self):
        with tempfile.TemporaryDirectory() as tmp:
            sqlite_db, text, image_path = self._build(Path(tmp))
            for query in ("sampling", "caption", "visible link"):
                results = search_fts(sqlite_db, query, limit=5)
                self.assertEqual(len(results), 1, query)
                self.assertEqual(results[0].matched_fields, ["text"], query)
                self.assertNotIn(image_path, results[0].snippet)
                self.assertNotIn("private-images", results[0].snippet)
            result = search_fts(sqlite_db, "sampling", limit=5)[0]
            # The stored chunk keeps the original Markdown, so the locator hash still verifies.
            fulltext = get_fulltext(sqlite_db, attachment_key="ATTACH1", max_chars=10_000)
            self.assertEqual(fulltext.text, text)
            self.assertEqual(result.chunk_sha256, chunk_sha256(text))


class ImageDestinationParenthesesTests(unittest.TestCase):
    def test_destination_with_parentheses_angle_brackets_and_title_is_not_indexed(self):
        text = (
            "Prose about sampling. "
            "![Caption one](C:/Users/you/OneDrive (Work)/images/Private-Paper-Title.png) "
            "middle prose ![Caption two](<D:/Shared (Team)/Hidden-Figure.png> \"Figure (b)\") "
            "closing prose."
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            record = {"zotero_parent_key": "P1", "zotero_attachment_key": "A1", "title": "Placeholder", "text": text}
            jsonl = root / "index.jsonl"
            jsonl.write_text(json.dumps(record) + "\n", encoding="utf-8")
            sqlite_db = root / "index.sqlite"
            for chunk_chars, overlap in ((4000, 0), (19, 6)):
                build_fts_index(jsonl, sqlite_db, chunk_chars=chunk_chars, overlap_chars=overlap)
                for token in ("private", "title", "images", "onedrive", "work", "hidden", "team", "png"):
                    self.assertEqual(search_fts(sqlite_db, token, limit=50), [], (chunk_chars, token))
                hits = search_fts(sqlite_db, "sampling caption middle closing", limit=50, search_mode="any_terms")
                self.assertTrue(hits)
                for result in hits:
                    self.assertNotIn("Users", result.snippet)
                    self.assertNotIn("png", result.snippet)


class ImageDestinationChunkBoundaryTests(unittest.TestCase):
    def test_destination_split_across_chunks_is_not_indexed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image_path = str(root / "private-images" / "Latent_Growth_Mixtures_fig1.png")
            text = f"Prose about sampling here. ![Caption]({image_path}) Closing prose."
            record = {"zotero_parent_key": "P1", "zotero_attachment_key": "A1", "title": "Placeholder", "text": text}
            jsonl = root / "index.jsonl"
            jsonl.write_text(json.dumps(record) + "\n", encoding="utf-8")
            sqlite_db = root / "index.sqlite"
            # Tiny windows guarantee boundaries and overlaps fall inside the destination.
            build_fts_index(jsonl, sqlite_db, chunk_chars=17, overlap_chars=5)
            for token in ("mixtures", "fig1", "png", "private", "images"):
                self.assertEqual(search_fts(sqlite_db, token, limit=50), [], token)
            con = sqlite3.connect(sqlite_db)
            try:
                indexed = [row[0] for row in con.execute("SELECT text FROM chunks_fts")]
                stored = [row[0] for row in con.execute("SELECT text FROM chunks ORDER BY chunk_id")]
            finally:
                con.close()
            self.assertTrue(any("Latent" in chunk for chunk in stored))
            self.assertFalse(any("Latent" in chunk or "png" in chunk for chunk in indexed))
            prose_hits = search_fts(sqlite_db, "sampling caption closing", limit=50, search_mode="any_terms")
            self.assertTrue(prose_hits)
            for result in prose_hits:
                self.assertNotIn("private", result.snippet)
                self.assertNotIn("png", result.snippet)


def _filter_record(key: str, **overrides: object) -> dict[str, object]:
    record: dict[str, object] = {
        "zotero_parent_key": f"P{key}",
        "zotero_attachment_key": key,
        "title": "Untitled study",
        "creators": "Someone Else",
        "year": "2000",
        "doi": "",
        "citation_key": "",
        "source_path": f"{key}.pdf",
        "markdown_path": f"{key}.md",
        "markdown_sha256": f"sha-{key}",
        "extraction_tool": "pymupdf4llm.to_markdown",
        "char_count": 100,
        "word_count": 10,
        "page_count": "1",
        "classification": "mapped_verified",
        "identity_status": "verified",
        "identity_rule": "doi_exact",
        "text": "Nothing relevant here.",
    }
    record.update(overrides)
    return record


class SearchFilterTests(unittest.TestCase):
    def _build(self, tmp: str, extra: list[dict[str, object]] | None = None) -> Path:
        root = Path(tmp)
        records = [
            _filter_record("A", creators="John Doe; Jane Smith", year="1974", title="Judgment under uncertainty",
                           citation_key="doeJudgment1974", text="Heuristics and biases in judgment."),
            _filter_record("B", creators="Pat Lee", year="2020", title="A survey",
                           text="As Doe heuristics show, people err (Doe, 1974)."),
            _filter_record("C", creators="John Doe", year="", title="Undated note", text="More on heuristics."),
            _filter_record("D", creators="Anna Müller", year="2011", title="Reading study", text="Nothing relevant."),
            _filter_record("E", creators="John Doe", year="2020-05", title="Malformed year", text="Heuristics again."),
            _filter_record("F", creators="John Doe", year="2005", title="Heuristics primer", text="Plain prose only."),
            *(extra or []),
        ]
        jsonl = root / "index.jsonl"
        jsonl.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        db = root / "index.sqlite"
        build_fts_index(jsonl, db)
        return db

    @staticmethod
    def _keys(results) -> set[str]:
        return {r.zotero_attachment_key for r in results}

    def test_author_filter_excludes_papers_that_only_cite_the_author(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._build(tmp)
            results = search_fts(db, "heuristics", author="doe")
            self.assertEqual(self._keys(results), {"A", "C", "E"})
            self.assertTrue(all(r.matched_fields == ["creators", "text"] for r in results))

    def test_unfiltered_calls_unchanged_and_blank_filters_are_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._build(tmp)
            plain = search_fts(db, "heuristics")
            self.assertEqual(self._keys(plain), {"A", "B", "C", "E", "F"})
            self.assertEqual(plain, search_fts(db, "heuristics", author=None, title="", citation_key="  "))
            self.assertEqual(plain, search_fts(db, "heuristics", author="   ", year_from=None, year_to=None))

    def test_filter_only_search_returns_chunk_zero_metadata_hits(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._build(tmp)
            results = search_fts(db, None, author="doe")
            self.assertEqual(self._keys(results), {"A", "C", "E", "F"})
            for result in results:
                self.assertEqual(result.chunk_index, 0)
                self.assertEqual(result.matched_fields, ["creators"])
            self.assertEqual(self._keys(search_fts(db, "", author="doe")), {"A", "C", "E", "F"})

    def test_a_filter_only_python_call_may_omit_the_query_argument(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._build(tmp)
            self.assertEqual(self._keys(search_fts(db, author="doe")), {"A", "C", "E", "F"})
            self.assertEqual(search_fts(db, author="doe"), search_fts(db, None, author="doe"))
            with self.assertRaises(ValueError):
                search_fts(db)

    def test_filter_only_hit_is_chunk_zero_for_multi_chunk_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            long_text = "Long body text about many things. " * 12
            jsonl = root / "index.jsonl"
            jsonl.write_text(
                json.dumps(_filter_record("L", creators="John Doe", text=long_text)) + "\n", encoding="utf-8"
            )
            db = root / "index.sqlite"
            build_fts_index(jsonl, db, chunk_chars=60, overlap_chars=5)
            (hit,) = search_fts(db, None, author="doe")
            self.assertEqual((hit.chunk_index, hit.matched_fields), (0, ["creators"]))

    def test_multi_word_filter_requires_all_words_in_any_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._build(tmp)
            self.assertEqual(self._keys(search_fts(db, None, author="John Doe")), {"A", "C", "E", "F"})
            self.assertEqual(self._keys(search_fts(db, None, author="doe smith")), {"A"})
            self.assertEqual(self._keys(search_fts(db, None, author="Smith Doe")), {"A"})
            self.assertEqual(search_fts(db, None, author="Do"), [])
            self.assertEqual(search_fts(db, None, author="Smi"), [])

    def test_author_is_diacritic_insensitive_but_not_transliterating(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._build(tmp)
            self.assertEqual(self._keys(search_fts(db, None, author="MULLER")), {"D"})
            self.assertEqual(self._keys(search_fts(db, None, author="Müller")), {"D"})
            self.assertEqual(search_fts(db, None, author="Mueller"), [])

    def test_title_and_citation_key_filters(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._build(tmp)
            self.assertEqual(self._keys(search_fts(db, None, title="uncertainty judgment")), {"A"})
            # With a field filter the query matches body text only: F's title says "heuristics", its body does not.
            self.assertEqual(search_fts(db, "heuristics", title="primer"), [])
            hits = search_fts(db, None, title="primer")
            self.assertEqual([(h.zotero_attachment_key, h.matched_fields) for h in hits], [("F", ["title"])])
            self.assertEqual(self._keys(search_fts(db, None, citation_key="DOEJUDGMENT1974")), {"A"})
            self.assertEqual(search_fts(db, None, citation_key="doeJudgment"), [])
            self.assertEqual(search_fts(db, None, citation_key="1974"), [])

    def test_year_bounds_are_inclusive_and_exclude_missing_or_malformed_years(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._build(tmp)
            self.assertEqual(self._keys(search_fts(db, "heuristics", year_from=1974, year_to=2005)), {"A", "F"})
            self.assertEqual(self._keys(search_fts(db, "heuristics", year_from=2005)), {"B", "F"})
            self.assertEqual(self._keys(search_fts(db, "heuristics", year_to=1974)), {"A"})
            self.assertEqual(self._keys(search_fts(db, "heuristics", year_from=1975, year_to=1999)), set())
            # C has no year and E a malformed one: neither matches any year filter.
            everything = search_fts(db, "heuristics", year_from=1, year_to=9999)
            self.assertEqual(self._keys(everything), {"A", "B", "F"})
            self.assertEqual(self._keys(search_fts(db, None, author="doe", year_from=2000)), {"F"})

    def test_filters_apply_before_the_limit(self):
        noise = [
            _filter_record(f"N{i:03d}", creators="Noise Author", year="1990", title="Heuristics heuristics heuristics",
                           text="heuristics " * 30)
            for i in range(60)
        ]
        target = _filter_record("TARGET", creators="Target Writer", year="2015", title="Other", text="A heuristics remark.")
        with tempfile.TemporaryDirectory() as tmp:
            db = self._build(tmp, [*noise, target])
            self.assertEqual(self._keys(search_fts(db, "heuristics", limit=1, year_from=2010)), {"TARGET"})
            self.assertEqual(self._keys(search_fts(db, "heuristics", limit=1, author="target")), {"TARGET"})

    def test_search_mode_applies_to_query_and_author_stays_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._build(tmp)
            self.assertEqual(self._keys(search_fts(db, "heuristics biases", search_mode="phrase", author="doe")), set())
            self.assertEqual(self._keys(search_fts(db, "heuristics and", search_mode="phrase", author="doe")), {"A"})
            any_terms = search_fts(db, "biases prose", search_mode="any_terms", author="smith")
            self.assertEqual(self._keys(any_terms), {"A"})
            self.assertEqual(self._keys(search_fts(db, "biases nonsense", search_mode="any_terms", author="lee")), set())

    def test_rejects_invalid_requests(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._build(tmp)
            invalid_calls = [
                dict(query=None),
                dict(query="", author="  "),
                dict(query=None, year_from=2000),
                dict(query="heuristics", year_from=2010, year_to=2000),
                dict(query="heuristics", year_from=True),
                dict(query="heuristics", year_from="2020"),
                dict(query="heuristics", year_to=0),
                dict(query="heuristics", year_to=10000),
                dict(query="heuristics", author=" / "),
                dict(query="heuristics", title="w " * 21),
                dict(query="heuristics", citation_key="x" * 65),
                dict(query="heuristics", author="a" * 1001),
                dict(query="heuristics", attachment_key="A", author="doe"),
                dict(query="heuristics", attachment_key="A", year_from=2000),
            ]
            for kwargs in invalid_calls:
                with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                    search_fts(db, **kwargs)

    def test_filtered_hit_locator_round_trips_to_get_fulltext(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._build(tmp)
            (hit,) = search_fts(db, "heuristics", author="smith")
            chunk = get_fulltext(
                db,
                attachment_key=hit.zotero_attachment_key,
                chunk_index=hit.chunk_index,
                expected_chunk_sha256=hit.chunk_sha256,
            )
            self.assertIn("Heuristics and biases", chunk.text)


def _write_jsonl(path: Path) -> None:
    records = [
        {
            "zotero_parent_key": "PARENT1",
            "zotero_attachment_key": "ATTACH1",
            "title": "Cultural consensus theory",
            "creators": "Jane Smith",
            "year": "2024",
            "doi": "10.1000/one",
            "citation_key": "smithConsensus2024",
            "source_path": "one.pdf",
            "markdown_path": "one.md",
            "markdown_sha256": "abc",
            "extraction_tool": "pymupdf4llm.to_markdown",
            "char_count": 80,
            "word_count": 10,
            "page_count": "2",
            "classification": "mapped_verified",
            "identity_status": "verified",
            "identity_rule": "doi_exact",
            "has_math": True,
            "text": "Cultural consensus theory models shared knowledge. Bayesian models can extend it.",
        },
        {
            "zotero_parent_key": "PARENT2",
            "zotero_attachment_key": "ATTACH2",
            "title": "Response time models",
            "creators": "John Doe",
            "year": "2020",
            "doi": "10.1000/two",
            "source_path": "two.pdf",
            "markdown_path": "two.md",
            "markdown_sha256": "def",
            "extraction_tool": "pymupdf4llm.to_markdown",
            "char_count": 50,
            "word_count": 8,
            "page_count": "1",
            "classification": "mapped_verified",
            "identity_status": "verified",
            "identity_rule": "title_author_or_year",
            "text": "Response time models are useful for psychometric data.",
        },
    ]
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for record in records:
            handle.write(json.dumps(record) + "\n")


if __name__ == "__main__":
    unittest.main()
