"""Linking Zotero highlights to index chunks (Z4 part 2, #139)."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from zotero_pdf_text.annotation_links import link_annotations, link_key, searchable_text, skeleton
from zotero_pdf_text.annotations import AnnotationRecord
from zotero_pdf_text.fts import build_fts_index

FILLER = " ".join(f"word{n}" for n in range(60))
PAGES = [
    (1, "Latent growth models con-\nverge **quickly** in large samples.\n\n"),
    (2, "Results<br>show the eﬃcient estimator ![fig](images/a.png) works well. A part of the art.\n\n"),
    (3, f"The model is good. {FILLER} The model is good.\n\n"),
    (4, "Fit indices and fit indices again.\n\n"),
    (5, "Cross-page highlights begin here and"),
    (6, " end on the next page with more words.\n\n"),
    (7, "The authors estimated a three-level random intercept model with robust standard errors "
        "for all outcomes in the panel study.\n\n"),
    # Page 8 produced no text, so it has no range.
    (9, "Closing remarks.\n"),
]
TEXT = "".join(text for _, text in PAGES)


def _page_map() -> list[list[int]]:
    result, offset = [], 0
    for page, text in PAGES:
        result.append([page, offset, offset + len(text)])
        offset += len(text)
    return result


def _record(**fields) -> dict[str, object]:
    record: dict[str, object] = {
        "zotero_parent_key": "AAAA1111", "zotero_attachment_key": "BBBB2222", "title": "A Synthetic Title",
        "creators": "Ann Example", "year": "2026", "doi": "", "citation_key": "example2026", "source_path": "",
        "markdown_path": "", "markdown_sha256": "", "extraction_tool": "pymupdf4llm.to_markdown",
        "char_count": len(TEXT), "word_count": 100, "page_count": "9", "classification": "mapped_verified",
        "identity_status": "verified", "identity_rule": "doi_exact", "has_math": False, "text": TEXT,
        "page_map": _page_map(),
    }
    record.update(fields)
    return record


def build_index(root: Path, *records: dict[str, object]) -> Path:
    jsonl = root / "index.jsonl"
    jsonl.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    db_path = root / "index.sqlite"
    build_fts_index(jsonl, db_path, chunk_chars=160, overlap_chars=30)
    return db_path


ANNOTATION = AnnotationRecord(
    annotation_key="ANNO0001", library_id=1, attachment_key="BBBB2222", parent_key="AAAA1111",
    title="A Synthetic Title", type="highlight", text="", text_truncated=False, comment="",
    comment_truncated=False, color="#ffd400", page_label="", pdf_page_start=1, pdf_page_end=1,
    sort_index="", tags=(), author="", date_modified="", external=False,
)


def highlight(text: str, page: int, end_page: int | None = None, **fields) -> AnnotationRecord:
    return replace(ANNOTATION, text=text, pdf_page_start=page, pdf_page_end=end_page or page, **fields)


class SkeletonTests(unittest.TestCase):
    def test_folding_keeps_offsets_into_the_source(self):
        folded, offsets = skeleton("eﬃ-\ncient Straße", 100)
        self.assertEqual(folded, "efficientstrasse")
        # Both letters of a ligature and of ß point at the one source character.
        self.assertEqual(offsets[1:4], [101, 101, 101])
        self.assertEqual(offsets[-3:-1], [114, 114])

    def test_precomposed_and_decomposed_accents_compare_equal(self):
        self.assertEqual(skeleton("café")[0], skeleton("café")[0])

    def test_markup_is_blanked_at_unchanged_offsets(self):
        text = "a<br>b ![alt](x/y.png) <span class='k'>c</span>"
        blanked = searchable_text(text)
        self.assertEqual(len(blanked), len(text))
        self.assertEqual(skeleton(blanked)[0], "abc")


class LinkTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = build_index(
            self.root,
            _record(),
            _record(zotero_attachment_key="NOMAP000", page_map=None),
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def link(self, record: AnnotationRecord):
        indexed, links = link_annotations(self.db_path, [record])
        return indexed, links.get(link_key(record))

    def chunk(self, chunk_index: int) -> tuple[int, str]:
        with contextlib.closing(sqlite3.connect(self.db_path)) as con:
            row = con.execute(
                "SELECT start_char, text FROM chunks WHERE record_id = 1 AND chunk_index = ?", (chunk_index,)
            ).fetchone()
        return int(row[0]), str(row[1])

    def assert_exact_place(self, record: AnnotationRecord, link) -> None:
        self.assertEqual(link.status, "exact")
        start, text = self.chunk(link.chunk_index)
        self.assertLessEqual(start, link.start_char)
        excerpt = text[link.start_char - start : link.end_char - start]
        self.assertEqual(skeleton(searchable_text(excerpt))[0], skeleton(record.text)[0])

    def test_exact_match_across_line_break_hyphen_and_emphasis(self):
        record = highlight("Latent growth models converge quickly", 1)
        indexed, link = self.link(record)
        self.assertEqual(indexed, {"BBBB2222"})
        self.assert_exact_place(record, link)
        self.assertEqual(len(link.chunk_sha256), 64)

    def test_ligature_html_and_image_markup_do_not_block_a_match(self):
        record = highlight("Results show the efficient estimator works well", 2)
        self.assertEqual(self.link(record)[1].status, "exact")

    def test_short_highlight_counts_only_whole_words(self):
        # "art" also occurs inside "part"; only the standalone word is a match.
        record = highlight("art", 2)
        link = self.link(record)[1]
        self.assert_exact_place(record, link)
        self.assertEqual(TEXT[link.start_char - 1], " ")

    def test_repeats_in_different_chunks_are_ambiguous(self):
        link = self.link(highlight("The model is good", 3))[1]
        self.assertEqual((link.status, link.chunk_index, link.start_char), ("ambiguous", None, None))

    def test_repeats_in_one_chunk_link_the_chunk_without_offsets(self):
        link = self.link(highlight("fit indices", 4))[1]
        self.assertEqual(link.status, "exact")
        self.assertIn("fit indices", self.chunk(link.chunk_index)[1].lower())
        self.assertIsNone(link.start_char)

    def test_cross_page_highlight_searches_both_pages(self):
        record = highlight("highlights begin here and end on the next page", 5, 6)
        self.assert_exact_place(record, self.link(record)[1])
        self.assertEqual(self.link(highlight("highlights begin here and end on the next page", 5))[1].status, "none")

    def test_overlap_picks_the_lowest_chunk_holding_the_whole_match(self):
        record = highlight("highlights begin here and end on the next page", 5, 6)
        link = self.link(record)[1]
        with contextlib.closing(sqlite3.connect(self.db_path)) as con:
            holders = [
                index
                for (index,) in con.execute(
                    "SELECT chunk_index FROM chunks WHERE record_id = 1 AND start_char <= ? AND end_char >= ? "
                    "ORDER BY chunk_index",
                    (link.start_char, link.end_char),
                )
            ]
        self.assertEqual(link.chunk_index, holders[0])

    def test_approximate_needs_both_ends_in_order(self):
        text = (
            "The authors estimated a three-level random intercept model, using cluster-robust standard "
            "errors for all outcomes in the panel study."
        )
        link = self.link(highlight(text, 7))[1]
        self.assertEqual(link.status, "approximate")
        self.assertIsNotNone(link.chunk_index)
        swapped = "for all outcomes in the panel study the authors estimated a three-level random intercept model"
        self.assertEqual(self.link(highlight(swapped, 7))[1].status, "none")

    def test_text_not_on_the_page_gives_no_link(self):
        self.assertEqual(self.link(highlight("Latent growth models converge quickly", 2))[1].status, "none")
        # Page 8 produced no text.
        self.assertEqual(self.link(highlight("anything at all", 8))[1].status, "none")

    def test_no_page_boundaries_is_unavailable(self):
        self.assertEqual(self.link(highlight("Latent growth models", 1, attachment_key="NOMAP000"))[1].status, "unavailable")
        self.assertEqual(self.link(replace(highlight("Latent growth", 1), pdf_page_start=None))[1].status, "unavailable")

    def test_an_index_from_before_page_maps_is_unavailable(self):
        with contextlib.closing(sqlite3.connect(self.db_path)) as con:
            con.execute("DROP TABLE pages")
            con.commit()
        indexed, link = self.link(highlight("Latent growth models converge quickly", 1))
        self.assertEqual((indexed, link.status), ({"BBBB2222"}, "unavailable"))

    def test_unindexed_shared_and_non_text_annotations(self):
        records = [
            highlight("Latent growth", 1, annotation_key="A1", attachment_key="ZZZZ9999"),
            highlight("Latent growth", 1, annotation_key="A2", attachment_key_shared=True),
            replace(highlight("", 1), annotation_key="A3", type="note"),
            replace(highlight("", 1), annotation_key="A4"),
        ]
        indexed, links = link_annotations(self.db_path, records)
        # A3 and A4 name the indexed PDF; the shared key A2 counts as unknown, not indexed.
        self.assertEqual(indexed, {"BBBB2222"})
        self.assertEqual(link_annotations(self.db_path, records[:2])[0], set())
        self.assertEqual({key: link.status for key, link in links.items()}, {(1, "A1"): "not_indexed"})

    def test_equal_annotation_keys_in_two_libraries_keep_their_own_links(self):
        mine = highlight("Latent growth models converge quickly", 1, annotation_key="SAME0001")
        theirs = replace(mine, library_id=2, attachment_key="ZZZZ9999")
        _, links = link_annotations(self.db_path, [mine, theirs])
        self.assertEqual(links[(1, "SAME0001")].status, "exact")
        self.assertEqual(links[(2, "SAME0001")].status, "not_indexed")

    def test_a_match_inside_words_is_at_best_approximate(self):
        # "of the art" occurs only as the end of "part of the art".
        link = self.link(highlight("rt of the art", 2))[1]
        self.assertEqual(link.status, "approximate")
        self.assertIsNotNone(link.chunk_index)

    def test_truncated_text_is_approximate(self):
        record = highlight("Latent growth models converge quickly", 1, text_truncated=True)
        self.assertEqual(self.link(record)[1].status, "approximate")


class MarkupTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def build(self, pages: list[tuple[int, str]]) -> Path:
        text, page_map, offset = "", [], 0
        for page, page_text in pages:
            page_map.append([page, offset, offset + len(page_text)])
            text += page_text
            offset += len(page_text)
        return build_index(self.root, _record(text=text, page_map=page_map, char_count=len(text)))

    def test_fallback_page_markers_and_html_comments_are_not_text(self):
        db = self.build([
            (1, "## Page 1\n\nThe first part of a sentence that\n\n"),
            (2, "## Page 2\n\n<!-- picture -->continues on the following page.\n"),
        ])
        record = highlight("a sentence that continues on the following page", 1, 2)
        self.assertEqual(link_annotations(db, [record])[1][link_key(record)].status, "exact")

    def test_offsets_keep_a_trailing_decomposed_accent(self):
        page = "A local cafe\u0301 nearby.\n"
        db = self.build([(1, page)])
        record = highlight("local caf\u00e9", 1)
        link = link_annotations(db, [record])[1][link_key(record)]
        self.assertEqual(page[link.start_char : link.end_char], "local cafe\u0301")


if __name__ == "__main__":
    unittest.main()
