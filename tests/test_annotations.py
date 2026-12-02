"""Zotero annotations: the snapshot read, the store beside the index, search, the CLI and MCP tools.

Every annotation here is synthetic. The Zotero tables come from `build_zotero_db`, which follows
each supported release's own shape, so the read is exercised on every release.
"""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from test_zotero_version import RELEASES, build_zotero_db

from zotero_pdf_text import annotations
from zotero_pdf_text.annotations import (
    ANNOTATION_STORE_NAME,
    AnnotationStoreUnavailableError,
    AnnotationStoreUnsupportedError,
    annotation_store_path,
    annotation_store_status,
    normalize_color,
    pdf_pages_from_position,
    read_annotations,
    refresh_annotation_store,
    search_annotations,
)
from zotero_pdf_text.artifacts import stage_and_publish, write_jsonl_from_existing
from zotero_pdf_text.cli import main as cli_main
from zotero_pdf_text.fts import build_fts_index
from zotero_pdf_text.mcp_contract import (
    ANNOTATION_MCP_TOOL_NAMES,
    READ_ONLY_TOOL_ANNOTATIONS,
    PublicMcpError,
    create_server,
)

NEWEST = list(RELEASES)[-1]
COMMENT = "private reading note about sample size"


def _position(page_index: int, *, next_page: bool = False) -> str:
    data: dict[str, object] = {"pageIndex": page_index, "rects": [[10.0, 20.0, 30.0, 40.0]]}
    if next_page:
        data["nextPageRects"] = [[10.0, 700.0, 30.0, 720.0]]
    return json.dumps(data)


def add_annotations(db: Path) -> None:
    """Annotations covering each case the read has to get right, on top of build_zotero_db.

    The base fixture holds parent AAAA1111 (itemID 1) with PDF attachment BBBB2222 (itemID 2).
    """
    with contextlib.closing(sqlite3.connect(db)) as con:
        con.executescript(
            """
            INSERT INTO itemTypesCombined VALUES (3, 'annotation', 1, 0);
            INSERT INTO items (itemID, itemTypeID, libraryID, key, dateModified) VALUES
                (3, 2, 1, 'EPUB3333', '2026-01-01 00:00:00'),
                (4, 2, 2, 'GRPA4444', '2026-01-01 00:00:00'),
                (5, 2, 1, 'GONE5555', '2026-01-01 00:00:00'),
                (6, 1, 1, 'TPAR6666', '2026-01-01 00:00:00'),
                (7, 2, 1, 'UNDR7777', '2026-01-01 00:00:00'),
                (21, 3, 1, 'ANNO0021', '2026-02-11 10:00:00'),
                (11, 3, 1, 'ANNO0011', '2026-02-01 10:00:00'),
                (12, 3, 1, 'ANNO0012', '2026-02-02 10:00:00'),
                (13, 3, 1, 'ANNO0013', '2026-02-03 10:00:00'),
                (14, 3, 1, 'ANNO0014', '2026-02-04 10:00:00'),
                (15, 3, 1, 'ANNO0015', '2026-02-05 10:00:00'),
                (16, 3, 1, 'ANNO0016', '2026-02-06 10:00:00'),
                (17, 3, 1, 'ANNO0017', '2026-02-07 10:00:00'),
                (18, 3, 2, 'ANNO0018', '2026-02-08 10:00:00'),
                (19, 3, 1, 'ANNO0019', '2026-02-09 10:00:00'),
                (20, 3, 1, 'ANNO0020', '2026-02-10 10:00:00');
            INSERT INTO itemAttachments (itemID, parentItemID, linkMode, contentType, path) VALUES
                (3, 1, 2, 'application/epub+zip', 'attachments:example/book.epub'),
                (4, NULL, 2, 'application/pdf', 'attachments:group/standalone.pdf'),
                (5, 1, 2, 'application/pdf', 'attachments:example/trashed.pdf'),
                (7, 6, 2, 'application/pdf', 'attachments:example/under-trashed-parent.pdf');
            INSERT INTO deletedItems (itemID) VALUES (5), (6), (14);
            INSERT INTO tags (tagID, name) VALUES (2, 'Method'), (3, 'todo');
            INSERT INTO itemTags VALUES (11, 2, 0), (12, 3, 0), (13, 2, 0), (13, 3, 0);
            INSERT INTO users VALUES (7, 'Example Colleague');
            INSERT INTO groupItems (itemID, createdByUserID) VALUES (18, 7);
            """
        )
        rows = [
            # itemID, parent, type, authorName, text, comment, color, pageLabel, sortIndex, position, external
            (11, 2, 1, None, "Latent growth models converge quickly", "key ﬁnding", "#ffd400", "17",
             "00004|000100|00200", _position(4), 0),
            (12, 2, 5, None, "The estimator is biased in small samples", "", "#FF6666", "18",
             "00005|000900|00700", _position(5, next_page=True), 0),
            (13, 2, 2, None, None, COMMENT, "#5fb236", "1", "00000|000000|00010", _position(0), 0),
            (14, 2, 1, None, "trashed highlight", "", "#ffd400", "2", "00001|000000|00010", _position(1), 0),
            (15, 2, 4, None, None, None, "#2ea8e5", "3", "00002|000000|00010",
             json.dumps({"pageIndex": 2, "width": 2, "paths": [[1, 2, 3, 4]]}), 0),
            (16, 3, 1, None, "epub highlight", "", "#ffd400", "", "0|0", json.dumps({"type": "FragmentSelector"}), 0),
            (17, 5, 1, None, "on a trashed attachment", "", "#ffd400", "1", "00000|000000|00010", _position(0), 0),
            (18, 4, 1, None, "Group highlight about estimation", "", "#a28ae5", "iv", "00003|000000|00010",
             _position(3), 0),
            (19, 2, 99, "Imported Author", "Imported from the file", "", "#aaaaaa", "", "00006|000000|00010",
             "not json", 1),
            (20, 2, 3, None, None, "", "#f19837", "", "00007|000000|00010", _position(7), 0),
            (21, 7, 1, None, "under a trashed parent", "", "#ffd400", "1", "00000|000000|00010", _position(0), 0),
        ]
        columns = [row[1] for row in con.execute("PRAGMA table_info(itemAnnotations)")]
        names = [
            "itemID", "parentItemID", "type", "authorName", "text", "comment", "color", "pageLabel",
            "sortIndex", "position", "isExternal",
        ]
        assert set(names) <= set(columns)
        con.executemany(
            f"INSERT INTO itemAnnotations ({', '.join(names)}) VALUES ({', '.join('?' for _ in names)})", rows
        )
        con.commit()


def _zotero(root: Path, release: str = NEWEST) -> Path:
    data = root / "zotero-data"
    data.mkdir(parents=True, exist_ok=True)
    db = data / "zotero.sqlite"
    build_zotero_db(db, release)
    add_annotations(db)
    return db


class PositionAndColorTests(unittest.TestCase):
    def test_page_index_is_zero_based_and_next_page_rects_extend_the_range(self):
        self.assertEqual(pdf_pages_from_position(_position(0)), (1, 1))
        self.assertEqual(pdf_pages_from_position(_position(5, next_page=True)), (6, 7))

    def test_positions_without_a_page_have_none(self):
        for position in ("not json", "[]", json.dumps({"type": "FragmentSelector"}), json.dumps({"pageIndex": -1}),
                         json.dumps({"pageIndex": "3"}), json.dumps({"pageIndex": True}), None):
            with self.subTest(position=position):
                self.assertEqual(pdf_pages_from_position(position), (None, None))

    def test_colors_accept_palette_names_and_hex_in_any_case(self):
        self.assertEqual(normalize_color("Yellow"), "#ffd400")
        self.assertEqual(normalize_color("FF6666"), "#ff6666")
        self.assertEqual(normalize_color("#5FB236"), "#5fb236")
        self.assertIsNone(normalize_color("chartreuse"))
        self.assertIsNone(normalize_color("#12345"))


class ReadAnnotationsTests(unittest.TestCase):
    def test_every_supported_release_reads_the_same_annotations(self):
        for release in RELEASES:
            with self.subTest(release=release), tempfile.TemporaryDirectory() as tmp:
                records = read_annotations(_zotero(Path(tmp), release))
                self.assertEqual(
                    [r.annotation_key for r in records],
                    # Personal library first, document order within an attachment; trashed
                    # annotations, trashed attachments and EPUBs are left out.
                    ["ANNO0013", "ANNO0015", "ANNO0011", "ANNO0012", "ANNO0019", "ANNO0020", "ANNO0018"],
                )
                by_key = {r.annotation_key: r for r in records}
                highlight = by_key["ANNO0011"]
                self.assertEqual(
                    (highlight.type, highlight.color, highlight.page_label, highlight.pdf_page_start,
                     highlight.pdf_page_end, highlight.tags, highlight.parent_key, highlight.title),
                    ("highlight", "#ffd400", "17", 5, 5, ("Method",), "AAAA1111", "A Synthetic Title"),
                )
                self.assertEqual(highlight.date_modified, "2026-02-01 10:00:00")
                underline = by_key["ANNO0012"]
                self.assertEqual((underline.type, underline.color, underline.pdf_page_start, underline.pdf_page_end),
                                 ("underline", "#ff6666", 6, 7))
                note = by_key["ANNO0013"]
                self.assertEqual((note.type, note.text, note.comment, note.tags), ("note", "", COMMENT, ("Method", "todo")))
                self.assertEqual(by_key["ANNO0015"].type, "ink")
                self.assertEqual(by_key["ANNO0020"].type, "image")
                imported = by_key["ANNO0019"]
                self.assertEqual((imported.type, imported.external, imported.author, imported.pdf_page_start),
                                 ("unknown", True, "Imported Author", None))
                group = by_key["ANNO0018"]
                self.assertEqual((group.library_id, group.attachment_key, group.parent_key, group.title, group.author),
                                 (2, "GRPA4444", "", "", "Example Colleague"))

    def test_long_text_is_capped_and_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _zotero(Path(tmp))
            with contextlib.closing(sqlite3.connect(db)) as con:
                con.execute("UPDATE itemAnnotations SET comment = ? WHERE itemID = 11", ("x" * 5000,))
                con.commit()
            record = next(r for r in read_annotations(db) if r.annotation_key == "ANNO0011")
        self.assertEqual(len(record.comment), annotations.MAX_ANNOTATION_FIELD_CHARS)
        self.assertTrue(record.comment_truncated)
        self.assertFalse(record.text_truncated)

    def test_undecodable_text_is_replaced_never_quoted_in_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _zotero(Path(tmp))
            with contextlib.closing(sqlite3.connect(db)) as con:
                # "Secret" followed by a byte that is not valid UTF-8.
                con.execute("UPDATE itemAnnotations SET text = CAST(X'53656372657420ff' AS TEXT) WHERE itemID = 11")
                con.commit()
            record = next(r for r in read_annotations(db) if r.annotation_key == "ANNO0011")
        self.assertEqual(record.text, "Secret �")

    def test_a_database_without_the_table_has_no_annotations(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "zotero.sqlite"
            with contextlib.closing(sqlite3.connect(db)) as con:
                con.execute("CREATE TABLE items (itemID INTEGER PRIMARY KEY)")
            self.assertEqual(read_annotations(db), [])


class AnnotationStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db = _zotero(self.root)
        self.index_root = self.root / "output" / "index"
        self.summary = refresh_annotation_store(self.db, self.index_root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def keys(self, **filters) -> list[str]:
        records, _, _ = search_annotations(self.index_root, **filters)
        return [r.annotation_key for r in records]

    def test_refresh_writes_only_the_store_and_reports_counts(self):
        self.assertEqual(self.summary.annotations, 7)
        self.assertEqual(self.summary.attachments, 2)
        self.assertEqual(self.summary.zotero_version["last_opened_by"], NEWEST)
        self.assertEqual(Path(self.summary.store), self.index_root / ANNOTATION_STORE_NAME)
        self.assertEqual(sorted(p.name for p in self.index_root.iterdir()), [ANNOTATION_STORE_NAME])
        # Nothing new beside the user's Zotero database: no -wal, -shm or journal.
        self.assertEqual(sorted(p.name for p in self.db.parent.iterdir()), ["zotero.sqlite"])
        status = annotation_store_status(self.index_root)
        self.assertEqual((status.annotations, status.attachments), (7, 2))
        self.assertEqual(status.refreshed_at, self.summary.refreshed_at)

    def test_filters_combine(self):
        self.assertEqual(self.keys(colors=("#ffd400",)), ["ANNO0011"])
        self.assertEqual(self.keys(types=("highlight", "underline")), ["ANNO0011", "ANNO0012", "ANNO0018"])
        self.assertEqual(self.keys(tags=("method",)), ["ANNO0013", "ANNO0011"])
        self.assertEqual(self.keys(tags=("method", "TODO")), ["ANNO0013"])
        self.assertEqual(self.keys(parent_key="AAAA1111", types=("note",)), ["ANNO0013"])
        self.assertEqual(self.keys(attachment_key="GRPA4444"), ["ANNO0018"])
        self.assertEqual(self.keys(colors=("#ffd400",), types=("note",)), [])

    def test_query_matches_text_and_comment_through_the_index_term_rules(self):
        self.assertEqual(set(self.keys(query="estimat*")), {"ANNO0012", "ANNO0018"})
        self.assertEqual(self.keys(query="sample size"), ["ANNO0013"])
        # The comment holds the ligature "ﬁ"; normalized as in the full-text index, plain
        # "finding" matches it.
        self.assertEqual(self.keys(query="finding"), ["ANNO0011"])
        self.assertEqual(self.keys(query="growth converge", search_mode="phrase"), [])
        self.assertEqual(self.keys(query="models converge", search_mode="phrase"), ["ANNO0011"])
        self.assertEqual(self.keys(query="biased", colors=("#ffd400",)), [])
        # Query syntax cannot reach FTS5 unquoted.
        self.assertEqual(self.keys(query='key" finding*'), ["ANNO0011"])

    def test_paging_reports_whether_more_follow(self):
        first, more, refreshed = search_annotations(self.index_root, parent_key="AAAA1111", limit=4)
        self.assertEqual(len(first), 4)
        self.assertTrue(more)
        self.assertEqual(refreshed, self.summary.refreshed_at)
        rest, more, _ = search_annotations(self.index_root, parent_key="AAAA1111", limit=4, offset=4)
        self.assertEqual(len(rest), 2)
        self.assertFalse(more)

    def test_a_failed_refresh_keeps_the_previous_store(self):
        with self.assertRaises(FileNotFoundError):
            refresh_annotation_store(self.root / "missing" / "zotero.sqlite", self.index_root)
        self.assertFalse((self.root / "missing").exists())
        self.assertEqual(annotation_store_status(self.index_root).annotations, 7)

    def test_missing_and_foreign_stores_are_named_errors(self):
        with self.assertRaises(AnnotationStoreUnavailableError):
            annotation_store_status(self.root / "elsewhere")
        store = annotation_store_path(self.index_root)
        with contextlib.closing(sqlite3.connect(store)) as con:
            con.execute("UPDATE store_info SET value = '999' WHERE key = 'schema_version'")
            con.commit()
        with self.assertRaises(AnnotationStoreUnsupportedError):
            search_annotations(self.index_root, types=("note",))
        store.write_bytes(b"not a database")
        with self.assertRaises(AnnotationStoreUnsupportedError):
            annotation_store_status(self.index_root)


class FakeFastMCP:
    def __init__(self, name: str, instructions: str) -> None:
        self.instructions = instructions
        self.tools: dict[str, object] = {}
        self.tool_metadata: dict[str, dict[str, object]] = {}

    def tool(self, **metadata):
        def register(function):
            self.tools[function.__name__] = function
            self.tool_metadata[function.__name__] = metadata
            return function

        return register


def _index(
    index_root: Path, attachment_key: str = "BBBB2222", text: str = "Body text.", page_map: object = None
) -> Path:
    index_root.mkdir(parents=True, exist_ok=True)
    jsonl = index_root / "zotero_text_index.jsonl"
    record = {
        "zotero_parent_key": "AAAA1111", "zotero_attachment_key": attachment_key, "title": "A Synthetic Title",
        "creators": "Ann Example", "year": "2026", "doi": "", "citation_key": "example2026", "source_path": "",
        "markdown_path": "", "markdown_sha256": "", "extraction_tool": "pymupdf4llm.to_markdown",
        "char_count": 10, "word_count": 2, "page_count": "1", "classification": "mapped_verified",
        "identity_status": "verified", "identity_rule": "doi_exact", "has_math": False, "text": text,
        "page_map": page_map,
    }
    jsonl.write_text(json.dumps(record) + "\n", encoding="utf-8")
    db_path = index_root / "zotero_text_index.sqlite"
    build_fts_index(jsonl, db_path)
    # Readers resolve the managed generation when one is published, as the server does.
    stage_and_publish(index_root, write_jsonl_from_existing(jsonl), command="test")
    return db_path


class AnnotationToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.zotero_db = _zotero(self.root)
        self.db_path = _index(self.root / "output" / "index")
        self.server = create_server(self.db_path, enable_annotations=True, mcp_factory=FakeFastMCP)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def error(self, call) -> PublicMcpError:
        with self.assertRaises(PublicMcpError) as raised:
            call()
        return raised.exception

    def test_tools_are_registered_only_when_enabled(self):
        plain = create_server(self.db_path, mcp_factory=FakeFastMCP)
        for name in ANNOTATION_MCP_TOOL_NAMES:
            self.assertNotIn(name, plain.tools)
            self.assertNotIn(name, plain.instructions)
            self.assertIn(name, self.server.tools)
            self.assertIn(name, self.server.instructions)
            self.assertEqual(self.server.tool_metadata[name]["annotations"], READ_ONLY_TOOL_ANNOTATIONS)

    def test_without_a_store_the_tools_say_how_to_create_one(self):
        error = self.error(lambda: self.server.tools["get_annotations"](parent_key="AAAA1111"))
        self.assertEqual(error.code, "annotations_unavailable")
        self.assertIn("refresh-annotations", error.message)
        self.assertNotIn(str(self.root), error.message)
        status = self.server.tools["library_status"]()["annotations"]
        self.assertFalse(status["available"])
        self.assertIn("refresh-annotations", status["unavailable_reason"])

    def test_search_returns_untrusted_annotations_with_measured_pages(self):
        refresh_annotation_store(self.zotero_db, self.db_path.parent)
        response = self.server.tools["search_annotations"](colors=["yellow"])
        self.assertFalse(response["no_results"])
        [result] = response["annotations"]
        self.assertEqual(result["annotation_key"], "ANNO0011")
        self.assertEqual(result["color_name"], "yellow")
        self.assertEqual(result["pdf_pages"], {"start": 5, "end": 5, "numbering": "physical_pdf_page_1_based"})
        self.assertEqual(result["page_label"], "17")
        self.assertEqual(result["provenance"], {"content_trust": "untrusted_source", "source_kind": "zotero_annotation"})
        self.assertIs(result["indexed"], True)
        # The test index records no page boundaries for this PDF.
        self.assertEqual(
            result["chunk_link"],
            {"status": "unavailable", "chunk_index": None, "chunk_sha256": None, "start_char": None, "end_char": None},
        )
        self.assertTrue(response["refreshed_at"])
        group = self.server.tools["search_annotations"](query="estimation")["annotations"]
        self.assertEqual([(r["annotation_key"], r["indexed"]) for r in group], [("ANNO0018", False)])

    def test_a_highlight_links_to_the_chunk_that_get_fulltext_chunk_returns(self):
        pages = ["Front matter.\n\n", "Latent growth models con-\nverge quickly here.\n"]
        page_map = [[4, 0, len(pages[0])], [5, len(pages[0]), len(pages[0]) + len(pages[1])]]
        shutil.rmtree(self.db_path.parent)
        self.db_path = _index(self.db_path.parent, text="".join(pages), page_map=page_map)
        server = create_server(self.db_path, enable_annotations=True, mcp_factory=FakeFastMCP)
        refresh_annotation_store(self.zotero_db, self.db_path.parent)
        [result] = server.tools["search_annotations"](query="latent growth")["annotations"]
        link = result["chunk_link"]
        self.assertEqual(link["status"], "exact")
        # The hash verifies the chunk: a stale one would answer stale_locator instead.
        chunk = server.tools["get_fulltext_chunk"](
            attachment_key="BBBB2222", chunk_index=link["chunk_index"], chunk_sha256=link["chunk_sha256"]
        )
        start = link["start_char"] - chunk["start_char"]
        self.assertEqual(
            chunk["text"][start : link["end_char"] - chunk["start_char"]], "Latent growth models con-\nverge quickly"
        )
        # Notes have nothing to locate.
        [note] = server.tools["search_annotations"](types=["note"])["annotations"]
        self.assertIsNone(note["chunk_link"])

    def test_a_key_shared_across_libraries_is_never_reported_as_indexed(self):
        # The group library's PDF takes the personal PDF's key: legal in Zotero, where keys are
        # unique per library, but the index records no library and could hold either PDF.
        with contextlib.closing(sqlite3.connect(self.zotero_db)) as con:
            con.execute("UPDATE items SET key = 'BBBB2222' WHERE itemID = 4")
            con.commit()
        refresh_annotation_store(self.zotero_db, self.db_path.parent)
        results = self.server.tools["search_annotations"](attachment_key="BBBB2222", limit=20)["annotations"]
        self.assertEqual({r["library_id"] for r in results}, {1, 2})
        self.assertEqual({r["indexed"] for r in results}, {None})
        self.assertEqual({json.dumps(r["chunk_link"]) for r in results}, {"null"})

    def test_get_annotations_lists_one_item_in_reading_order_and_pages(self):
        refresh_annotation_store(self.zotero_db, self.db_path.parent)
        response = self.server.tools["get_annotations"](parent_key="AAAA1111", limit=2)
        self.assertEqual([r["annotation_key"] for r in response["annotations"]], ["ANNO0013", "ANNO0015"])
        self.assertTrue(response["has_more"])
        self.assertEqual(response["next_offset"], 2)
        rest = self.server.tools["get_annotations"](parent_key="AAAA1111", offset=2)
        self.assertEqual(len(rest["annotations"]), 4)
        self.assertIsNone(rest["next_offset"])
        empty = self.server.tools["get_annotations"](attachment_key="NOPE0000")
        self.assertTrue(empty["no_results"])

    def test_inputs_are_validated_at_the_boundary(self):
        refresh_annotation_store(self.zotero_db, self.db_path.parent)
        search = self.server.tools["search_annotations"]
        cases = [
            (lambda: search(), "invalid_query"),
            (lambda: search(colors=["chartreuse"]), "invalid_colors"),
            (lambda: search(colors="yellow"), "invalid_colors"),
            (lambda: search(types=["sticky"]), "invalid_types"),
            (lambda: search(tags=[""]), "invalid_tags"),
            (lambda: search(query="x", limit=21), "invalid_limit"),
            (lambda: search(query="x", offset=-1), "invalid_offset"),
            (lambda: search(attachment_key="../x"), "invalid_attachment_key"),
            (lambda: search(query="one", search_mode="near"), "invalid_query"),
            (lambda: self.server.tools["get_annotations"](), "invalid_context_key"),
            (lambda: self.server.tools["get_annotations"](parent_key="A", attachment_key="B"), "invalid_context_key"),
        ]
        for call, code in cases:
            with self.subTest(code=code):
                self.assertEqual(self.error(call).code, code)

    def test_library_status_reports_counts_and_time_only(self):
        summary = refresh_annotation_store(self.zotero_db, self.db_path.parent)
        status = self.server.tools["library_status"]()["annotations"]
        self.assertEqual(
            status,
            {"available": True, "refreshed_at": summary.refreshed_at, "annotations": 7, "attachments": 2,
             "unavailable_reason": None},
        )
        plain = create_server(self.db_path, mcp_factory=FakeFastMCP)
        self.assertIsNone(plain.tools["library_status"]()["annotations"])

    def test_an_unreadable_store_never_echoes_annotation_text(self):
        refresh_annotation_store(self.zotero_db, self.db_path.parent)
        with patch.object(annotations, "_record_from_row", side_effect=RuntimeError(COMMENT)):
            error = self.error(lambda: self.server.tools["get_annotations"](parent_key="AAAA1111"))
        self.assertNotIn(COMMENT, error.message)


class AnnotationCliTests(unittest.TestCase):
    def _config(self, root: Path, zotero_db: Path) -> Path:
        config = root / "config.json"
        config.write_text(
            json.dumps(
                {
                    "zotero_root": str(root),
                    "zotero_data_directory": str(zotero_db.parent),
                    "linked_attachments": str(root),
                    "output_root": str(root / "output"),
                }
            ),
            encoding="utf-8",
        )
        return config

    def test_refresh_annotations_writes_the_store_beside_the_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self._config(root, _zotero(root))
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(cli_main(["refresh-annotations", "--config", str(config)]), 0)
            result = json.loads(out.getvalue())
            self.assertEqual((result["annotations"], result["attachments"]), (7, 2))
            self.assertTrue((root / "output" / "index" / ANNOTATION_STORE_NAME).is_file())
            self.assertNotIn(COMMENT, out.getvalue())

    def test_refresh_annotations_fails_cleanly_without_a_zotero_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self._config(root, root / "absent" / "zotero.sqlite")
            err = io.StringIO()
            with redirect_stderr(err), redirect_stdout(io.StringIO()):
                self.assertEqual(cli_main(["refresh-annotations", "--config", str(config)]), 2)
            self.assertIn("Annotations were not refreshed", err.getvalue())
            self.assertFalse((root / "absent").exists())

    def test_rebuild_index_refreshes_annotations_only_when_asked_and_never_fails_for_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            zotero_db = _zotero(root)
            config = self._config(root, zotero_db)
            _index(root / "output" / "index")
            store = root / "output" / "index" / ANNOTATION_STORE_NAME
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(cli_main(["rebuild-index", "--output-root", str(root / "output")]), 0)
            self.assertNotIn("annotations", json.loads(out.getvalue()))
            self.assertFalse(store.exists())

            out = io.StringIO()
            with redirect_stdout(out):
                code = cli_main(["rebuild-index", "--config", str(config), "--refresh-annotations"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out.getvalue())["annotations"]["annotations"], 7)

            zotero_db.unlink()
            out = io.StringIO()
            with redirect_stdout(out):
                code = cli_main(["rebuild-index", "--config", str(config), "--refresh-annotations"])
            self.assertEqual(code, 0)
            self.assertIn("error", json.loads(out.getvalue())["annotations"])
            self.assertEqual(annotation_store_status(store.parent).annotations, 7)

    def test_install_mcp_passes_the_flag_and_enables_both_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = self._config(root, root / "zotero.sqlite")
            with patch("sys.executable", str(root / "Scripts" / "python.exe")), patch("sys.stdout") as stdout, \
                    redirect_stderr(io.StringIO()):
                self.assertEqual(cli_main(["install-mcp", "--config", str(config), "--enable-annotations"]), 0)
            printed = "".join(call.args[0] for call in stdout.write.call_args_list)
            self.assertIn("--enable-annotations", printed)
            for name in ANNOTATION_MCP_TOOL_NAMES:
                self.assertIn(f'"{name}"', printed)


if __name__ == "__main__":
    unittest.main()
