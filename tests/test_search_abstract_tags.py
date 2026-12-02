"""Opt-in abstract and tag filters (#77 F).

Abstracts and tags are Zotero metadata held once per record in their own FTS tables. The filters
restrict which records qualify and never change how a query ranks chunks; a search without them
must return exactly what it returned before.
"""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from zotero_pdf_text.fts import (
    ABSTRACT_FTS_TABLE,
    STEMMED_ABSTRACT_FTS_TABLE,
    TAG_FTS_TABLE,
    AbstractSearchUnavailableError,
    abstract_search_text,
    build_fts_index,
    get_fulltext,
    index_statistics,
    search_fts,
    search_reference_scope,
)
from zotero_pdf_text.mcp_contract import create_server

from test_fts import _filter_record
from test_mcp_server import FakeFastMCP, _assert_tool_error


def _tags(*names: str) -> list[dict[str, object]]:
    return [{"name": name, "type": "automatic" if name.startswith("Auto") else "manual"} for name in names]


def _records() -> list[dict[str, object]]:
    return [
        _filter_record(
            "A1", creators="Jane Smith", year="2020", text="Regression of reading scores. " * 80,
            abstract="<p>We study <i>Bayesian</i> modeling of growth curves.</p>",
            tags=_tags("Machine Learning", "Auto Statistics - Methodology"),
        ),
        _filter_record(
            "A2", creators="John Doe", year="2019", text="Growth curves and regression. " * 80,
            abstract="Growth curve models for large panels.",
            tags=_tags("Machine", "Learning Theory"),
        ),
        _filter_record("A3", year="2021", text="Regression without metadata.", abstract="", tags=[]),
        _filter_record("A4", year="2018", text="Survey of libraries.", abstract="Libraries &amp; growth.", tags=_tags("Café")),
    ]


def _build(tmp: str, records: list[dict[str, object]] | None = None) -> Path:
    root = Path(tmp)
    jsonl = root / "index.jsonl"
    jsonl.write_text("".join(json.dumps(r) + "\n" for r in (records or _records())), encoding="utf-8")
    db = root / "index.sqlite"
    build_fts_index(jsonl, db)
    return db


def _publish(tmp: str) -> tuple[Path, Path]:
    """A managed index generation as the MCP server reads it: (the anchor to serve, its database)."""
    from zotero_pdf_text.artifacts import resolve_reader_db_path, stage_and_publish, write_jsonl_from_existing

    index_root = Path(tmp) / "index"
    index_root.mkdir()
    jsonl = index_root / "zotero_text_index.jsonl"
    jsonl.write_text("".join(json.dumps(r) + "\n" for r in _records()), encoding="utf-8")
    stage_and_publish(index_root, write_jsonl_from_existing(jsonl), command="test")
    anchor = index_root / "zotero_text_index.sqlite"
    return anchor, resolve_reader_db_path(anchor)


def _keys(results) -> list[str]:
    return [r.zotero_attachment_key for r in results]


class AbstractTagIndexTests(unittest.TestCase):
    def test_abstract_text_drops_markup_and_entities(self):
        self.assertEqual(abstract_search_text("<p>We study <i>Bayesian</i> models.</p>"), "We study Bayesian models.")
        self.assertEqual(abstract_search_text("A &amp; B <jats:p>x</jats:p>"), "A & B x")
        # Inline tags inside a word or formula keep it one token; block tags still separate words.
        self.assertEqual(abstract_search_text("Atmospheric CO<sub>2</sub> and <jats:italic>p</jats:italic>-values"),
                         "Atmospheric CO2 and p-values")
        self.assertEqual(abstract_search_text("<p>one</p><p>two</p>"), "one two")
        # Comparison signs in prose are not markup.
        prose = "Effects were small (d < 0.2) for samples of n > 500 participants."
        self.assertEqual(abstract_search_text(prose), prose)

    def test_one_abstract_row_per_record_with_an_abstract_and_one_row_per_tag(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _build(tmp)
            con = sqlite3.connect(db)
            try:
                self.assertEqual(con.execute(f"SELECT COUNT(*) FROM {ABSTRACT_FTS_TABLE}").fetchone()[0], 3)
                self.assertEqual(con.execute(f"SELECT COUNT(*) FROM {TAG_FTS_TABLE}").fetchone()[0], 5)
            finally:
                con.close()
            stats = index_statistics(db)
            self.assertTrue(stats["abstract_search"])
            self.assertTrue(stats["schema_current"])


class AbstractTagSearchTests(unittest.TestCase):
    def test_searches_without_the_new_filters_are_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _build(tmp)
            plain = _build(tempfile.mkdtemp(dir=tmp), [{**r, "abstract": "", "tags": []} for r in _records()])
            for kwargs in ({"query": "regression"}, {"query": "growth curves"}, {"author": "smith"}):
                with self.subTest(**kwargs):
                    hits = search_fts(db, **kwargs)
                    self.assertEqual(
                        [(h.zotero_attachment_key, h.chunk_index, h.score, h.snippet, h.matched_fields) for h in hits],
                        [
                            (h.zotero_attachment_key, h.chunk_index, h.score, h.snippet, h.matched_fields)
                            for h in search_fts(plain, **kwargs)
                        ],
                    )
                    self.assertTrue(all(h.matched_tags == [] and h.abstract_snippet == "" for h in hits))
                    # CLI --json output (to_dict) gains no keys either.
                    self.assertTrue(all("matched_tags" not in h.to_dict() and "abstract_snippet" not in h.to_dict() for h in hits))

    def test_abstract_alone_needs_every_word_and_points_at_chunk_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _build(tmp)
            hits = search_fts(db, abstract="growth curves")
            self.assertEqual(_keys(hits), ["A1"])
            (hit,) = hits
            self.assertEqual((hit.chunk_index, hit.matched_fields), (0, ["abstract"]))
            self.assertEqual(hit.abstract_snippet, "We study Bayesian modeling of [growth] [curves].")
            self.assertEqual(get_fulltext(db, attachment_key="A1", chunk_index=0).chunk_sha256, hit.chunk_sha256)
            self.assertEqual(set(_keys(search_fts(db, abstract="growth"))), {"A1", "A2", "A4"})
            # Markup and entities are stripped before indexing: "p" and "amp" are not words.
            self.assertEqual(_keys(search_fts(db, abstract="amp")), [])

    def test_stemming_applies_to_the_abstract(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _build(tmp)
            self.assertEqual(_keys(search_fts(db, abstract="model")), [])
            self.assertEqual(set(_keys(search_fts(db, abstract="model", stemming=True))), {"A1", "A2"})

    def test_a_tag_entry_matches_within_one_tag_never_across_two(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _build(tmp)
            # A2 has the tags "Machine" and "Learning Theory": the phrase must not straddle them.
            hits = search_fts(db, tags=["machine learning"])
            self.assertEqual(_keys(hits), ["A1"])
            self.assertEqual((hits[0].matched_fields, hits[0].matched_tags), (["tags"], ["Machine Learning"]))
            self.assertEqual(hits[0].to_dict()["matched_tags"], ["Machine Learning"])
            self.assertEqual(set(_keys(search_fts(db, tags=["learning"]))), {"A1", "A2"})
            self.assertEqual(_keys(search_fts(db, tags=["learning machine"])), [])
            self.assertEqual(_keys(search_fts(db, tags=["mach"])), [])
            self.assertEqual(_keys(search_fts(db, tags=["cafe"])), ["A4"])

    def test_several_tag_entries_must_all_match_and_report_in_zotero_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _build(tmp)
            (hit,) = search_fts(db, tags=["methodology", "machine learning"])
            self.assertEqual(hit.matched_tags, ["Machine Learning", "Auto Statistics - Methodology"])
            self.assertEqual(_keys(search_fts(db, tags=["methodology", "theory"])), [])

    def test_with_a_query_the_filters_restrict_records_and_the_query_matches_body_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _build(tmp)
            self.assertEqual(set(_keys(search_fts(db, "regression"))), {"A1", "A2", "A3"})
            hits = {h.zotero_attachment_key: h for h in search_fts(db, "regression", abstract="growth")}
            self.assertEqual(set(hits), {"A1", "A2"})
            self.assertEqual(hits["A1"].matched_fields, ["text", "abstract"])
            self.assertIn("[growth]", hits["A1"].abstract_snippet)
            self.assertIn("[Regression]", hits["A1"].snippet)
            (hit,) = search_fts(db, "regression", tags=["machine learning"])
            self.assertEqual((hit.zotero_attachment_key, hit.matched_fields), ("A1", ["text", "tags"]))

    def test_filters_combine_with_author_year_and_reference_lists(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _build(tmp)
            (hit,) = search_fts(db, author="smith", abstract="growth")
            self.assertEqual((hit.zotero_attachment_key, hit.matched_fields), ("A1", ["creators", "abstract"]))
            self.assertEqual(_keys(search_fts(db, author="doe", abstract="bayesian")), [])
            self.assertEqual(_keys(search_fts(db, abstract="growth", year_from=2019, year_to=2019)), ["A2"])
            results, scope = search_reference_scope(db, "regression", reference_lists="exclude", tags=["machine"])
            self.assertEqual((set(_keys(results)), scope), ({"A1", "A2"}, "exclude"))

    def test_invalid_filters_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _build(tmp)
            for kwargs in (
                {"tags": "machine"},
                {"tags": [""]},
                {"tags": [3]},
                {"tags": ["x"] * 21},
                {"abstract": "growth", "attachment_key": "A1", "query": "regression"},
                {"year_from": 2020},
            ):
                with self.subTest(**{k: str(v) for k, v in kwargs.items()}), self.assertRaises(ValueError):
                    search_fts(db, **kwargs)


class LegacyIndexTests(unittest.TestCase):
    def _drop_record_tables(self, db: Path) -> None:
        con = sqlite3.connect(db)
        for table in (STEMMED_ABSTRACT_FTS_TABLE, ABSTRACT_FTS_TABLE, TAG_FTS_TABLE):
            con.execute(f"DROP TABLE {table}")
        con.commit()
        con.close()

    def test_old_index_searches_as_before_and_names_the_rebuild_for_the_filters(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _build(tmp)
            before = search_fts(db, "regression")
            self._drop_record_tables(db)
            self.assertEqual(search_fts(db, "regression"), before)
            for kwargs in ({"abstract": "growth"}, {"query": "regression", "tags": ["machine"]}):
                with self.subTest(**{k: str(v) for k, v in kwargs.items()}):
                    with self.assertRaises(AbstractSearchUnavailableError) as raised:
                        search_fts(db, **kwargs)
                    self.assertIn("rebuild-index", str(raised.exception))
            stats = index_statistics(db)
            self.assertFalse(stats["abstract_search"])
            self.assertFalse(stats["schema_current"])


class McpAbstractTagTests(unittest.TestCase):
    def test_tool_returns_the_new_fields_only_when_the_filters_are_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            anchor, _ = _publish(tmp)
            search = create_server(anchor, mcp_factory=FakeFastMCP).tools["search_fulltext"]
            plain = search("regression")["results"]
            self.assertTrue(plain)
            self.assertTrue(all("matched_tags" not in r and "abstract_snippet" not in r for r in plain))
            (hit,) = search(abstract="bayesian", tags=["machine learning"])["results"]
            self.assertEqual(hit["matched_fields"], ["abstract", "tags"])
            self.assertEqual(hit["matched_tags"], ["Machine Learning"])
            self.assertIn("[Bayesian]", hit["abstract_snippet"])
            _assert_tool_error(self, lambda: search(tags="machine"), "invalid_tags")
            _assert_tool_error(self, lambda: search(tags=["***"]), "invalid_tags")
            _assert_tool_error(self, lambda: search(abstract=3), "invalid_abstract")
            _assert_tool_error(self, lambda: search(year_from=2020), "invalid_query")

    def test_tool_reports_abstract_search_unavailable_on_an_old_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            anchor, db = _publish(tmp)
            LegacyIndexTests._drop_record_tables(None, db)  # type: ignore[arg-type]
            search = create_server(anchor, mcp_factory=FakeFastMCP).tools["search_fulltext"]
            self.assertFalse(create_server(anchor, mcp_factory=FakeFastMCP).tools["library_status"]()["index"]["abstract_search"])
            _assert_tool_error(self, lambda: search(abstract="growth"), "abstract_search_unavailable")
            self.assertTrue(search("regression")["results"])


if __name__ == "__main__":
    unittest.main()
