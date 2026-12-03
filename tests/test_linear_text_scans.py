"""Text scans over converted Markdown stay linear on crafted long lines.

A small PDF can carry one long line of text (a tiny font is enough), which reaches the index build
unchanged. Each scan below used to retry at every repeated token and read on to the end of the
line, so 200 KB took from seconds to hours and stalled the build. Each must now finish within a
budget far above its measured time, and still give the results the old patterns gave.
"""

from __future__ import annotations

import json
import re
import tempfile
import time
import unittest
from collections.abc import Callable
from pathlib import Path

from zotero_pdf_text import annotation_links, fts, identity, image_ocr, quality

SIZE = 200_000
# Each case runs in 0.25 s or less; before the fix most took from 2 s to well over a minute.
BUDGET_SECONDS = 1.0


def _repeat(unit: str, size: int = SIZE) -> str:
    return (unit * (size // len(unit) + 1))[:size]


UNTERMINATED_IMAGES = _repeat("![x](a.png ")
IMAGE_SHAPES = {
    "unterminated": UNTERMINATED_IMAGES,
    "nested parentheses": _repeat("![x]((a)") + ")",
    "angle brackets": _repeat("![x](<") + ")",
    "open titles": _repeat('![x](a "b ') + ")",
    "mixed titles": _repeat("![x](a \"b ![x](a 'c ") + ")",
    "titles on the next line": _repeat('![x](a\n"t" ![x](b ') + ")",
    # Quotes that put every later "(" inside a title for every other reference.
    "titles around each reference": _repeat("![x](' 'a "),
    "titles and parentheses": "'![a](<![a](" + _repeat("'\" \"(![a](\\\"'"),
}


class TimeBudgetTests(unittest.TestCase):
    def assert_fast(self, label: str, call: Callable[[], object]) -> None:
        start = time.perf_counter()
        call()
        elapsed = time.perf_counter() - start
        self.assertLess(elapsed, BUDGET_SECONDS, f"{label}: {elapsed:.2f} s for {SIZE} characters")

    def test_image_spans_at_index_and_request_time(self):
        for shape, text in IMAGE_SHAPES.items():
            with self.subTest(shape=shape):
                self.assert_fast(f"image_markup_spans, {shape}", lambda text=text: fts.image_markup_spans(text))
                self.assert_fast(
                    f"image_destination_spans, {shape}", lambda text=text: fts.image_destination_spans(text)
                )

    def test_annotation_searchable_text(self):
        cases = dict(IMAGE_SHAPES, **{"html comments": "<!--" * (SIZE // 4), "html tags": _repeat("<a ")})
        for shape, text in cases.items():
            with self.subTest(shape=shape):
                self.assert_fast(
                    f"searchable_text, {shape}", lambda text=text: annotation_links.searchable_text(text)
                )

    def test_chunking_a_line_of_heading_marks(self):
        for shape, text in {
            "one line": "# " * (SIZE // 2) + "x",
            "many lines": _repeat("# " * 2000 + "x\n"),
        }.items():
            with self.subTest(shape=shape):
                self.assert_fast(
                    f"chunk_document, {shape}",
                    lambda text=text: list(fts.chunk_document(text, fts.DEFAULT_CHUNK_CHARS, fts.DEFAULT_OVERLAP_CHARS)),
                )

    def test_image_stripping_for_quality_and_identity(self):
        self.assert_fast("score_extraction", lambda: quality.score_extraction(UNTERMINATED_IMAGES, 1))
        self.assert_fast("strip_markdown_images", lambda: identity.strip_markdown_images(UNTERMINATED_IMAGES))
        self.assert_fast("strip_markdown_images, alt", lambda: identity.strip_markdown_images("![" * (SIZE // 2)))
        self.assert_fast("sanitize_ocr_output", lambda: image_ocr.sanitize_ocr_output(UNTERMINATED_IMAGES))
        with tempfile.TemporaryDirectory() as tmp:
            self.assert_fast("find_crop_refs", lambda: image_ocr.find_crop_refs(UNTERMINATED_IMAGES, Path(tmp)))

    def test_index_build_of_one_crafted_record(self):
        record = {
            "zotero_parent_key": "PPPPPPPP",
            "zotero_attachment_key": "AAAAAAAA",
            "title": "T",
            "creators": "C",
            "year": "2020",
            "citation_key": "k",
            "markdown_sha256": "0" * 64,
            "extraction_tool": "pymupdf.get_text",
            "page_count": "1",
            "text": "Intro.\n\n" + UNTERMINATED_IMAGES + "\n\n" + "# " * (SIZE // 2) + "x",
        }
        with tempfile.TemporaryDirectory() as tmp:
            jsonl = Path(tmp) / "records.jsonl"
            jsonl.write_text(json.dumps(record) + "\n", encoding="utf-8")
            start = time.perf_counter()
            fts.build_fts_index(jsonl, Path(tmp) / "index.sqlite")
            elapsed = time.perf_counter() - start
        # About 0.3 s: chunking and indexing 400 KB of text, which the scans no longer dominate.
        self.assertLess(elapsed, 5 * BUDGET_SECONDS)


class SameResultsTests(unittest.TestCase):
    """The linear scans give what the patterns they replace gave (spot checks; see the fuzz notes)."""

    OLD_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t#]*$", re.MULTILINE)

    def test_heading_lines_match_the_old_pattern(self):
        text = (
            "# Title\n## Methods ##\n### \n#  \n# ###\n####### seven\n#no space\n"
            "#\tTabbed **bold** #  \n## Page 3\n# a\r\n      # indented\n# last"
        )
        expected = [
            (m.start(), m.group(0), len(m.group(1)), m.group(2)) for m in self.OLD_HEADING_RE.finditer(text)
        ]
        self.assertEqual(list(fts._heading_lines(text)), expected)
        self.assertIn((text.index("#  \n"), "#  ", 1, " "), expected)
        self.assertIn((text.index("# ###"), "# ###", 1, "#"), expected)

    def test_image_references_reuse_inner_results_correctly(self):
        # An unbalanced "(" makes the outer reference fail; the inner one still closes.
        text = "![a](x ( ![b](y) ![c](<z w>) ![d](e\n  'title') ![f](g (h) i)"
        self.assertEqual(
            [text[start:end] for start, _alt, end in fts._image_references(text)],
            ["![b](y)", "![c](<z w>)", "![d](e\n  'title')", "![f](g (h) i)"],
        )

    def test_markdown_image_spans_match_the_pattern(self):
        text = "![a](x) ![b![c](y) ![d]z ![e](w\n) ![f](unclosed"
        self.assertEqual(
            list(identity.markdown_image_spans(text)), [m.span() for m in identity.MARKDOWN_IMAGE_RE.finditer(text)]
        )
        self.assertEqual(identity.replace_markdown_images(text, " "), identity.MARKDOWN_IMAGE_RE.sub(" ", text))

    def test_html_comments_and_tags_are_blanked_as_before(self):
        text = "a<!-- one <b> -->b<br/>c<!---->d<!-- open <i>e"
        self.assertEqual(annotation_links.searchable_text(text), "a" + " " * 16 + "b" + " " * 5 + "c" + " " * 7 + "d<!-- open    e")


if __name__ == "__main__":
    unittest.main()
