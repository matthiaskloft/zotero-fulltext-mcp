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
from unittest.mock import patch

from zotero_pdf_text import annotation_links, fts, identity, image_ocr, quality

SIZE = 200_000
# Each case runs in about 0.5 s or less; before the fix most took from 2 s to well over a minute.
# CPU time of the test process, so waiting for a busy machine (parallel tests) does not count.
BUDGET_SECONDS = 1.0


def _repeat(unit: str, size: int = SIZE) -> str:
    return (unit * (size // len(unit) + 1))[:size]


UNTERMINATED_IMAGES = _repeat("![x](a.png ")
IMAGE_SHAPES = {
    "unterminated": UNTERMINATED_IMAGES,
    "nested parentheses": _repeat("![x]((a)") + ")",
    "angle brackets": _repeat("![x](<") + ")",
    # Every "<" finds the same ">", so every destination starts its scan at the same place.
    "angle brackets sharing one >": _repeat("![x](<", SIZE // 2) + ">" + "(" * (SIZE // 2),
    "spaced angle brackets sharing one >": _repeat("![x]( \t<", SIZE // 2) + ">" + "(" * (SIZE // 2),
    "open titles": _repeat('![x](a "b ') + ")",
    "mixed titles": _repeat("![x](a \"b ![x](a 'c ") + ")",
    "titles on the next line": _repeat('![x](a\n"t" ![x](b ') + ")",
    # Quotes that put every later "(" inside a title for every other reference.
    "titles around each reference": _repeat("![x](' 'a "),
    "titles and parentheses": "'![a](<![a](" + _repeat("'\" \"(![a](\\\"'"),
}


class TimeBudgetTests(unittest.TestCase):
    def assert_fast(self, label: str, call: Callable[[], object]) -> None:
        start = time.process_time()
        call()
        elapsed = time.process_time() - start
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
            # A long title reaches the heading-name patterns.
            "digits title": "# " + "1" * SIZE,
            "angle brackets title": "# " + "<" * SIZE,
            "numbered title": "# " + _repeat("1."),
            "many digit titles": _repeat("# " + "1" * 400 + "\n"),
        }.items():
            with self.subTest(shape=shape):
                self.assert_fast(
                    f"chunk_document, {shape}",
                    lambda text=text: list(fts.chunk_document(text, fts.DEFAULT_CHUNK_CHARS, fts.DEFAULT_OVERLAP_CHARS)),
                )

    def test_image_stripping_for_quality_and_identity(self):
        self.assert_fast("score_extraction", lambda: quality.score_extraction(UNTERMINATED_IMAGES, 1))
        for shape, text in {
            "parentheses in a token": "x" + "(" * SIZE + "x",
            "dashes in a token": "a" + "-" * SIZE + "b",
            "underscores in a token": "a" + "_" * SIZE + "b",
        }.items():
            with self.subTest(shape=shape):
                self.assert_fast(f"score_extraction, {shape}", lambda text=text: quality.score_extraction(text, 1))
        self.assert_fast("strip_markdown_images", lambda: identity.strip_markdown_images(UNTERMINATED_IMAGES))
        self.assert_fast("strip_markdown_images, alt", lambda: identity.strip_markdown_images("![" * (SIZE // 2)))
        self.assert_fast("sanitize_ocr_output", lambda: image_ocr.sanitize_ocr_output(UNTERMINATED_IMAGES))
        with tempfile.TemporaryDirectory() as tmp:
            self.assert_fast("find_crop_refs", lambda: image_ocr.find_crop_refs(UNTERMINATED_IMAGES, Path(tmp)))

    def test_finding_crop_references(self):
        cases = {
            "image lines": _repeat("![x](a)\n"),
            "image lines and blank lines": _repeat("![x](a)\n\n"),
            "one destination with title quotes": "![x](" + _repeat(' "a') + ")",
            # Just under MAX_IMAGE_DESTINATION_CHARS, so each still reaches the title pattern.
            "destinations of title quotes": _repeat("![x](" + _repeat(' "a', 1020) + ")\n"),
        }
        # Each reference looks for its file once; that is linear, and left out to time the scans.
        with tempfile.TemporaryDirectory() as tmp, patch.object(image_ocr, "read_png_size", lambda _path: None):
            for shape, text in cases.items():
                with self.subTest(shape=shape):
                    self.assert_fast(
                        f"find_crop_refs, {shape}", lambda text=text: image_ocr.find_crop_refs(text, Path(tmp))
                    )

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
            start = time.process_time()
            fts.build_fts_index(jsonl, Path(tmp) / "index.sqlite")
            elapsed = time.process_time() - start
        # About 0.3 s: chunking and indexing 400 KB of text, which the scans no longer dominate.
        self.assertLess(elapsed, 5 * BUDGET_SECONDS)

    # GH-337 AC-10
    def test_reading_a_section_of_a_book_length_record(self):
        record = {
            "zotero_attachment_key": "AAAAAAAA",
            "markdown_sha256": "0" * 64,
            "text": "# Book\n\n" + "## H\n\ntext\n\n" * (SIZE // 12) + "# " * (SIZE // 2) + "x",
        }
        with tempfile.TemporaryDirectory() as tmp:
            jsonl = Path(tmp) / "records.jsonl"
            jsonl.write_text(json.dumps(record) + "\n", encoding="utf-8")
            database = Path(tmp) / "index.sqlite"
            fts.build_fts_index(jsonl, database)
            self.assert_fast(
                "get_section",
                lambda: fts.get_section(database, attachment_key="AAAAAAAA", chunk_index=0, max_chars=12_000),
            )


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

    def test_bounded_destinations_sharing_one_angle_bracket(self):
        # Three destinations share the ">"; the bound keeps those that close within it.
        text = "![a](<![b](<![c](<x> y)"
        self.assertEqual(
            [text[start:end] for start, _alt, end in fts._image_references(text)], ["![a](<![b](<![c](<x> y)"]
        )
        self.assertEqual(
            [text[start:end] for start, _alt, end in fts._image_references(text, max_destination_chars=10)],
            ["![c](<x> y)"],
        )
        self.assertEqual(list(fts._image_references(text, max_destination_chars=5)), [])

    @staticmethod
    def _old_neighbouring_lines(body: str, start: int, end: int, *, forward: bool, count: int) -> list[str]:
        # image_ocr's per-reference version before the lines were read once.
        lines = (body[end:] if forward else body[:start]).split("\n")
        found: list[str] = []
        for line in lines if forward else reversed(lines):
            stripped = line.strip()
            if stripped and not identity.MARKDOWN_IMAGE_RE.fullmatch(stripped):
                found.append(stripped)
                if len(found) == count:
                    break
        return found

    def test_crop_reference_neighbours_match_the_old_reading(self):
        body = (
            "Table 1\r\n\r\n_A title_\n![a](x.png)\n\n![b](y.png)\ntext ![c](z.png) after\n"
            "  \n![d](w.png \"t\")\n\nFigure 2. Caption\n![e](v.png)"
        )
        refs = image_ocr.find_crop_refs(body, Path("missing-images-dir"))
        self.assertEqual(len(refs), 5)
        for ref in refs:
            with self.subTest(markup=ref.markup):
                start, end = ref.span
                before = self._old_neighbouring_lines(body, start, end, forward=False, count=2)
                after = self._old_neighbouring_lines(body, start, end, forward=True, count=1)
                self.assertEqual(ref.text_before, before[0] if before else "")
                self.assertEqual(ref.text_lead, before[1] if len(before) > 1 else "")
                self.assertEqual(ref.text_after, after[0] if after else "")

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
