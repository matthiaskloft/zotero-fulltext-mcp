"""Section roles, reference-list detection and the sections search filter (#81, #77 H)."""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from zotero_pdf_text.fts import (
    DEFAULT_REFERENCE_LISTS,
    SectionsUnavailableError,
    search_reference_scope,
    build_fts_index,
    chunk_document,
    get_fulltext,
    index_statistics,
    search_fts,
)
from zotero_pdf_text.mcp_contract import create_server
from zotero_pdf_text.sections import REFERENCES_HEADING_RE, classify_regions, looks_like_entry, normalize_heading
from zotero_pdf_text.fts import _sections

from test_fts import _filter_record
from test_mcp_server import FakeFastMCP, _assert_tool_error, _build_index

PROSE = "This paragraph discusses the measurement model and its assumptions in plain prose. " * 6


def _entries(count: int, *, numbered: bool = False, start_year: int = 1990) -> str:
    lines = []
    for i in range(count):
        entry = f"Marlow, Q. ({start_year + i}). Study number {i} of rating scales. Journal of Tests, {i + 1}, 1-9."
        lines.append(f"{i + 1}. {entry}" if numbered else f"- {entry}")
    return "\n\n".join(lines)


def _roles(text: str) -> list[tuple[str, str, str]]:
    """(role, confidence, first line) per region."""
    _spans, _headings, regions = _sections(text, 375)
    return [(r.role, r.confidence, text[r.start:].split("\n", 1)[0]) for r in regions]


def _role_of(text: str, needle: str) -> tuple[str, str]:
    _spans, _headings, regions = _sections(text, 375)
    offset = text.index(needle)
    current = regions[0]
    for region in regions:
        if region.start > offset:
            break
        current = region
    return current.role, current.confidence


class HeadingTests(unittest.TestCase):
    def test_reference_headings_in_english_and_german(self):
        for title in (
            "References", "**REFERENCES**", "_References_", "7. References", "Bibliography", "Works Cited",
            "Literatur", "Literaturverzeichnis", "Zitierte Literatur", "Weiterführende Literatur",
            "Further Reading", "<mark>References</mark>",
        ):
            with self.subTest(title=title):
                self.assertRegex(normalize_heading(title), REFERENCES_HEADING_RE)
        for title in ("Literature Review", "Related work", "Referenced studies", "Discussion"):
            with self.subTest(title=title):
                self.assertNotRegex(normalize_heading(title), REFERENCES_HEADING_RE)

    def test_entry_shapes(self):
        for entry in (
            "- Marlow, Q. (2019). A title. Journal, 1, 2-3.",
            "1. Marlow Q, Quill R. A title. J Tests 2019;1:2-3.",
            "- [4] Q. Marlow and R. Quill, “A title,” Journal, vol. 1, 2019.",
            "- Marlow, Q . R . (2005) . A spaced title . Journal .",
            "Quill Marlow, Ann Other. 2018. A title. In Proceedings, pages 1-9.",
            "Marlow A. Partial pooling in small-area estimation. Synthetic Journal. 2015.",
        ):
            with self.subTest(entry=entry):
                self.assertTrue(looks_like_entry(entry))
        for prose in (PROSE, "As shown by Marlow (2019), the effect holds.", "Short."):
            with self.subTest(prose=prose[:30]):
                self.assertFalse(looks_like_entry(prose))


class ClassifyTests(unittest.TestCase):
    def test_headed_reference_list(self):
        text = f"# Introduction\n\n{PROSE}\n\n## References\n\n{_entries(6)}"
        self.assertEqual(_role_of(text, "## References"), ("references", "high"))
        self.assertEqual(_role_of(text, "This paragraph"), ("body", ""))

    def test_entries_on_single_lines_without_blank_lines(self):
        lines = "\n".join(
            f"{i + 1}. Marlow Q, Quill R. Study {i} of a long title about rating scales and their drift. "
            f"Journal of Tests. {1990 + i};{i}:1-9." for i in range(30)
        )
        text = f"# Introduction\n\n{PROSE}\n\n## References\n\n{lines}"
        self.assertEqual(_role_of(text, "## References"), ("references", "high"))
        unnumbered = "\n".join(
            f"Marlow Q{chr(65 + i)}. Partial pooling study {i}. Synthetic Journal. {2000 + i}." for i in range(12)
        )
        text = f"# Introduction\n\n{PROSE}\n\n## References\n\n{unnumbered}"
        self.assertEqual(_role_of(text, "## References"), ("references", "high"))

    def test_german_heading_and_numbered_style(self):
        text = f"# Einleitung\n\n{PROSE}\n\n## Literaturverzeichnis\n\n{_entries(6, numbered=True)}"
        self.assertEqual(_role_of(text, "## Literaturverzeichnis"), ("references", "high"))

    def test_reference_list_followed_by_an_appendix(self):
        text = f"# Introduction\n\n{PROSE}\n\n## References\n\n{_entries(6)}\n\n## Appendix A\n\n{PROSE}\n\n### A.1 Proofs\n\n{PROSE}"
        self.assertEqual(_role_of(text, "## References"), ("references", "high"))
        self.assertEqual(_role_of(text, "## Appendix A"), ("appendix", "medium"))
        self.assertEqual(_role_of(text, "### A.1 Proofs"), ("appendix", "medium"))

    def test_list_without_a_heading(self):
        text = f"# Introduction\n\n{PROSE}\n\n{PROSE}\n\n{PROSE}\n\n{_entries(10)}"
        self.assertEqual(_role_of(text, "- Marlow, Q. (1990)"), ("references", "medium"))
        self.assertEqual(_role_of(text, "This paragraph"), ("body", ""))

    def test_unheaded_list_across_a_fallback_page_marker(self):
        text = (
            f"## Page 1\n\n{PROSE}\n\n{PROSE}\n\n{PROSE}\n\n{_entries(6)}\n\n## Page 2\n\n"
            f"{_entries(4, start_year=2000)}"
        )
        self.assertEqual(_role_of(text, "- Marlow, Q. (1990)"), ("references", "medium"))
        self.assertEqual(_role_of(text, "- Marlow, Q. (2003)"), ("references", "medium"))

    def test_unheaded_list_before_an_appendix(self):
        text = f"# Introduction\n\n{PROSE}\n\n{PROSE}\n\n{PROSE}\n\n{_entries(10)}\n\n# Appendix\n\n{PROSE}"
        self.assertEqual(_role_of(text, "- Marlow, Q. (1990)"), ("references", "medium"))
        self.assertEqual(_role_of(text, "# Appendix"), ("appendix", "medium"))

    def test_low_confidence_candidates_stay_body(self):
        short = f"# Introduction\n\n{PROSE}\n\n{PROSE}\n\n{PROSE}\n\n{_entries(6)}"
        self.assertEqual(_role_of(short, "- Marlow, Q. (1990)"), ("body", "low"))
        review = f"# Introduction\n\n{PROSE}\n\n## Literature\n\n{PROSE}\n\n## Method\n\n{PROSE}"
        self.assertEqual(_role_of(review, "## Literature"), ("body", "low"))
        self.assertEqual(_role_of(review, "## Method"), ("body", ""))

    def test_empty_reference_heading_takes_the_next_sections_decision(self):
        text = f"# Kapitel\n\n{PROSE}\n\n## Literatur\n\n### Zitierte Literatur\n\n{_entries(5)}"
        self.assertEqual(_role_of(text, "## Literatur"), ("references", "high"))
        text = f"# Kapitel\n\n{PROSE}\n\n## Literatur\n\n### Ausblick\n\n{PROSE}"
        self.assertEqual(_role_of(text, "## Literatur"), ("body", "low"))

    def test_reference_list_continues_over_junk_headings(self):
        text = f"# Intro\n\n{PROSE}\n\n## References\n\n{_entries(4)}\n\n## 12\n\n{_entries(4, start_year=2000)}\n\n## Acknowledgements\n\n{PROSE}"
        # One region per role run: the continuation joins the headed list.
        self.assertEqual(_role_of(text, "## 12"), ("references", "high"))
        self.assertEqual(_role_of(text, "## Acknowledgements"), ("body", ""))

    def test_citation_dense_prose_is_not_a_reference_list(self):
        cited = (
            "Quill et al. (2019) showed that scales drift, and Marlow et al. (2020) replicated it "
            "with doi-registered data; later work (Quill, 2021; Marlow, 2022) extended the design. "
        ) * 3
        paragraphs = "\n\n".join([cited] * 4)
        after = f"# Intro\n\n{PROSE}\n\n## References\n\n{_entries(6)}\n\n## Author contributions\n\n{paragraphs}"
        self.assertEqual(_role_of(after, "## Author contributions"), ("body", ""))
        review = f"# Intro\n\n{PROSE}\n\n## Literature\n\n{paragraphs}\n\n## Method\n\n{PROSE}"
        self.assertEqual(_role_of(review, "## Literature"), ("body", "low"))

    def test_an_empty_chapter_heading_ends_a_reference_list(self):
        text = f"# Chapter 1\n\n{PROSE}\n\n## References\n\n{_entries(6)}\n\n# Measuring Scales\n\n## Case study\n\n{PROSE}"
        self.assertEqual(_role_of(text, "# Measuring Scales"), ("body", ""))
        self.assertEqual(_role_of(text, "## Case study"), ("body", ""))
        chapter = f"# Chapter 1\n\n{PROSE}\n\n## References\n\n{_entries(6)}\n\n# Chapter 2\n\n{_entries(6)}"
        self.assertEqual(_role_of(chapter, "# Chapter 2"), ("body", ""))

    def test_front_matter_needs_evidence(self):
        text = f"# A Study of Scales\n\nQuill Marlow\n\n## Abstract\n\nShort abstract.\n\n## 1 Introduction\n\n{PROSE * 3}"
        self.assertEqual(_role_of(text, "Quill Marlow"), ("front_matter", "medium"))
        self.assertEqual(_role_of(text, "## 1 Introduction"), ("body", ""))
        unclear = f"# Paper\n\n## Methods\n\n{PROSE}"
        self.assertEqual({role for role, _c, _l in _roles(unclear)}, {"body"})

    def test_document_without_headings(self):
        self.assertEqual(classify_regions(PROSE, [])[0].role, "body")
        self.assertEqual(classify_regions("", [])[0].role, "body")


class DetectorGapTests(unittest.TestCase):
    """Failure patterns measured on a real library (#246), reproduced with synthetic text."""

    def test_letter_spaced_and_letter_numbered_headings(self):
        for heading in ("### **R E F E R E N C E S**", "### R EFER ENCES", "# **A References**"):
            with self.subTest(heading=heading):
                text = f"# Introduction\n\n{PROSE}\n\n{heading}\n\n{_entries(6)}"
                self.assertEqual(_role_of(text, heading), ("references", "high"))
        self.assertEqual(normalize_heading("N O T E S"), "n o t e s")
        self.assertEqual(normalize_heading("Teil I Die Welt"), "teil i die welt")

    def test_only_the_start_of_a_long_heading_is_read(self):
        from zotero_pdf_text.sections import MAX_HEADING_TITLE_CHARS

        prose = "a" * (MAX_HEADING_TITLE_CHARS - len("Introduction "))
        self.assertEqual(normalize_heading(f"Introduction {prose}"), f"introduction {prose}")
        self.assertEqual(normalize_heading(f"Introduction {prose} and more"), f"introduction {prose}")
        self.assertEqual(normalize_heading("1" * 50_000), "1" * MAX_HEADING_TITLE_CHARS)
        self.assertNotRegex(normalize_heading("1" * 50_000 + " References"), REFERENCES_HEADING_RE)

    def test_entry_markers_in_bold_blockquote_and_labels(self):
        for entry in (
            "**12.** Marlow Q, Quill R. A title. J Tests 2019;1:2-3.",
            "> Marlow, Q. (2019). A title. Journal of Tests, 1, 2-3.",
            "- [Mar19] Marlow, Q.: A title. Synthetic Press, Springfield (2019)",
        ):
            with self.subTest(entry=entry):
                self.assertTrue(looks_like_entry(entry))

    def test_entries_run_together_under_a_heading(self):
        run_on = " ".join(
            f"Marlow, Q. ({1990 + i}). Study {i} of rating scales. Journal of Tests, {i + 1}, 1-9." for i in range(8)
        )
        text = f"# Introduction\n\n{PROSE}\n\n## References\n\n{run_on}"
        self.assertEqual(_role_of(text, "## References"), ("references", "high"))

    def test_prose_with_sentences_opening_like_names_is_not_run_on(self):
        prose = (
            "Rating scales drift over time (Quill, 2019). However, Marlow (2020) found no drift in a "
            "second sample. Moreover, Quill (2021) argued that the design was too small. Indeed, Marlow "
            "and Quill (2022) agreed on a larger study. Finally, Quill (2023) closed the debate. "
        ) * 2
        paragraphs = "\n\n".join([prose] * 3)
        review = f"# Intro\n\n{PROSE}\n\n## Literature\n\n{paragraphs}\n\n## Method\n\n{PROSE}"
        self.assertEqual(_role_of(review, "## Literature"), ("body", "low"))
        after = f"# Intro\n\n{PROSE}\n\n## References\n\n{_entries(6)}\n\n## 12\n\n{paragraphs}"
        self.assertEqual(_role_of(after, "## 12"), ("body", ""))
        initials = (
            "J. Marlow (2019) found strong effects in the main sample of adults. R. Quill (2020) replicated "
            "this in children across several schools. K. Marlow (2021) extended it to older adults."
        )
        prose = "\n\n".join([PROSE] * 6)
        review = f"# Intro\n\n{PROSE}\n\n## Literature\n\n{prose}\n\n{initials}\n\n## Method\n\n{PROSE}"
        self.assertEqual(_role_of(review, "## Literature"), ("body", "low"))

    def test_a_run_on_part_after_a_page_break_stays_in_the_list(self):
        def run_on(first: int, count: int) -> str:
            return " ".join(
                f"Quill, R. ({1900 + i}). A long chapter title about the history of rating scales and the "
                f"many committees that argued over them. In Marlow, Q. (Ed.), Collected essays on measurement "
                f"and its institutions, volume {i}, pages {i + 10}-{i + 40}. Springfield Press, Springfield."
                for i in range(first, first + count)
            )
        text = f"# Introduction\n\n{PROSE}\n\n## References\n\n{run_on(0, 3)}\n\n{run_on(3, 7)}"
        self.assertEqual(_role_of(text, "Quill, R. (1905)"), ("references", "high"))

    def test_entries_just_before_the_heading_join_the_list(self):
        # A two-column page puts the first entries before the heading, under the previous section.
        text = (
            f"# Introduction\n\n{PROSE}\n\n{PROSE}\n\n## Acknowledgements\n\nWe thank the raters.\n\n"
            f"{_entries(4)}\n\n## References\n\n{_entries(6, start_year=2000)}"
        )
        self.assertEqual(_role_of(text, "- Marlow, Q. (1990)"), ("references", "high"))
        self.assertEqual(_role_of(text, "We thank the raters."), ("body", ""))
        self.assertEqual(_role_of(text, "- Marlow, Q. (2000)"), ("references", "high"))

    def test_unheaded_list_inside_an_appendix_or_before_back_matter(self):
        inside = f"# Introduction\n\n{PROSE}\n\n{PROSE}\n\n# Appendix A\n\n{PROSE}\n\n{_entries(10)}"
        self.assertEqual(_role_of(inside, "# Appendix A"), ("appendix", "medium"))
        self.assertEqual(_role_of(inside, "- Marlow, Q. (1990)"), ("references", "medium"))
        between = f"# Introduction\n\n{PROSE}\n\n{PROSE}\n\n{_entries(10)}\n\n# Appendix A\n\n{PROSE}\n\n# Appendix B\n\n{PROSE}"
        self.assertEqual(_role_of(between, "# Appendix B"), ("appendix", "medium"))
        # A list followed by a table and back-matter headings, not by an appendix.
        back_matter = (
            f"# Introduction\n\n{PROSE}\n\n{PROSE}\n\n## Conclusion\n\n{PROSE}\n\n{_entries(10)}\n\n"
            f"# Table 1\n\n|a|b|\n|---|---|\n|1|2|\n\n## Acknowledgements\n\nWe thank the raters."
        )
        self.assertEqual(_role_of(back_matter, "- Marlow, Q. (1990)"), ("references", "medium"))
        self.assertEqual(_role_of(back_matter, "# Table 1"), ("body", ""))

    def test_the_wrapped_end_of_an_unheaded_lists_last_entry_stays_in_it(self):
        text = (
            f"# Introduction\n\n{PROSE}\n\n{PROSE}\n\n{PROSE}\n\n{_entries(10)}\n\n"
            "Springfield: Synthetic Academic Press. https://example.org/measurement-handbook"
        )
        self.assertEqual(_role_of(text, "- Marlow, Q. (1990)"), ("references", "medium"))
        self.assertEqual(_role_of(text, "Springfield: Synthetic"), ("references", "medium"))

    def test_institutional_author_entries_at_the_end_stay_in_the_list(self):
        reports = "\n\n".join(
            f"The Rating Consortium ({year}). Technical report on the calibration of rating scales across "
            "national assessment programmes, including the documentation of rater training, anchor items, "
            "drift monitoring, scale linking procedures and the reporting standards agreed by the member "
            "institutes in the consortium. Springfield: Synthetic Academic Institute for Educational "
            "Measurement, Department of Rating Research."
            for year in (2005, 2006)
        )
        text = f"# Introduction\n\n{PROSE}\n\n## References\n\n{_entries(10)}\n\n{reports}"
        self.assertEqual(_role_of(text, "The Rating Consortium (2005)"), ("references", "high"))
        self.assertEqual(_role_of(text, "The Rating Consortium (2006)"), ("references", "high"))

    def test_numbered_notes_are_not_a_reference_list(self):
        notes = "\n\n".join(
            f"{i + 1}. Rater drift was coded as in the {1990 + i} wave of the panel study." for i in range(10)
        )
        text = f"# Introduction\n\n{PROSE}\n\n{PROSE}\n\n## Notes\n\n{notes}\n\n## References\n\n{_entries(6)}"
        self.assertEqual(_role_of(text, "1. Rater drift"), ("body", ""))
        self.assertEqual(_role_of(text, "## References"), ("references", "high"))

    def test_text_after_the_last_entry_is_cut_off(self):
        bio = (
            "Quill Marlow received a doctorate in measurement and works on rating scales, their drift over "
            "time and the training of raters in large assessment programmes at a public institute. "
        ) * 3
        table = "|Item|Loading|Uniqueness|\n|---|---|---|\n" + "\n".join(f"|T{i}|.{40 + i}|.{50 + i}|" for i in range(20))
        text = f"# Introduction\n\n{PROSE}\n\n## References\n\n{_entries(6)}\n\n{table}\n\n{bio}"
        self.assertEqual(_role_of(text, "## References"), ("references", "high"))
        self.assertEqual(_role_of(text, "|Item|"), ("body", ""))
        self.assertEqual(_role_of(text, "Quill Marlow received"), ("body", ""))
        # Entries the patterns miss carry years, so a list ending in them stays whole.
        missed = "\n\n".join(
            f"The Rating Consortium ({2000 + i}). Report {i} on scales, wave {2001 + i}. Springfield, 1-9."
            for i in range(6)
        )
        whole = f"# Introduction\n\n{PROSE}\n\n## References\n\n{_entries(6)}\n\n{missed}"
        self.assertEqual(_role_of(whole, "The Rating Consortium (2005)"), ("references", "high"))


class ChunkBoundaryTests(unittest.TestCase):
    def test_no_chunk_crosses_a_role_boundary(self):
        text = f"# Introduction\n\n{PROSE}\n\n## Acknowledgements\n\nThanks.\n\n## References\n\n{_entries(6)}\n\n## Appendix\n\nTiny."
        chunks = list(chunk_document(text, 1500, 150))
        _spans, _headings, regions = _sections(text, 375)
        starts = {r.start for r in regions}
        for chunk in chunks:
            inside = [s for s in starts if chunk[1] < s < chunk[2]]
            self.assertEqual(inside, [], chunk[3][:40])
        acknowledgements = next(c for c in chunks if "Thanks." in c[3])
        self.assertEqual(acknowledgements[5], "body")
        self.assertNotIn("Marlow", acknowledgements[3])
        self.assertEqual({c[5] for c in chunks if "Marlow" in c[3]}, {"references"})

    def test_unheaded_list_start_splits_a_section(self):
        text = f"# Introduction\n\n{PROSE}\n\n{PROSE}\n\n{PROSE}\n\n{_entries(10)}"
        chunks = list(chunk_document(text, 1500, 150))
        for chunk in chunks:
            self.assertEqual(chunk[5], "references" if chunk[3].startswith("- Marlow") else "body")
            self.assertEqual(chunk[4], "Introduction")


def _build(tmp: str) -> Path:
    root = Path(tmp)
    records = [
        # Q1 is by Quill and about scales; Q2 cites Quill only in its reference list.
        _filter_record(
            "Q1", creators="Ann Quill", title="Rating scales",
            text=f"# Introduction\n\nRating scales are compared here.\n\n{PROSE}\n\n## References\n\n{_entries(4)}",
        ),
        _filter_record(
            "Q2", creators="Bo Marlow", title="Another study",
            text=f"# Introduction\n\n{PROSE}\n\n## References\n\n- Quill, A. (2001). Rating scales revisited. Journal, 2, 3-4.\n\n{_entries(4)}",
        ),
    ]
    jsonl = root / "index.jsonl"
    jsonl.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    db = root / "index.sqlite"
    build_fts_index(jsonl, db)
    return db


def _keys(results) -> set[str]:
    return {r.zotero_attachment_key for r in results}


class SectionSearchTests(unittest.TestCase):
    def test_references_scope_finds_citing_papers_not_the_cited_authors_own(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _build(tmp)
            # Unfiltered, the creators column makes Q1 match too.
            self.assertEqual(_keys(search_fts(db, "quill")), {"Q1", "Q2"})
            hits = search_fts(db, "quill", sections=["references"])
            self.assertEqual(_keys(hits), {"Q2"})
            self.assertEqual(hits[0].section_role, "references")
            self.assertEqual(hits[0].matched_fields, ["text"])

    def test_leaving_reference_lists_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _build(tmp)
            self.assertEqual(_keys(search_fts(db, "rating scales")), {"Q1", "Q2"})
            hits = search_fts(db, "rating scales", sections=["front_matter", "body", "appendix"])
            self.assertEqual(_keys(hits), {"Q1"})
            self.assertEqual(hits[0].section_role, "body")

    def test_default_results_report_their_role(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _build(tmp)
            roles = {hit.section_role for hit in search_fts(db, "marlow", search_mode="any_terms")}
            self.assertTrue(roles <= {"body", "references"} and roles)

    def test_within_one_attachment(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _build(tmp)
            hits = search_fts(db, "scales", attachment_key="Q1", sections=["references"])
            self.assertTrue(hits)
            self.assertEqual({hit.section_role for hit in hits}, {"references"})
            passage = get_fulltext(db, attachment_key="Q1", chunk_index=hits[0].chunk_index, max_chars=500)
            self.assertEqual(passage.section_role, "references")

    def test_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _build(tmp)
            for sections in ([], ["bibliography"], "references", [1]):
                with self.subTest(sections=sections), self.assertRaises(ValueError):
                    search_fts(db, "quill", sections=sections)
            with self.assertRaises(ValueError):
                search_fts(db, None, author="quill", sections=["body"])

    def test_statistics(self):
        with tempfile.TemporaryDirectory() as tmp:
            stats = index_statistics(_build(tmp))
            self.assertTrue(stats["section_roles"])
            self.assertTrue(stats["schema_current"])
            self.assertEqual(stats["records_with_references"], 2)
            self.assertEqual(stats["records_with_low_confidence_sections"], 0)
            self.assertEqual(set(stats["chunks_by_section_role"]), {"body", "references"})


class LegacySectionIndexTests(unittest.TestCase):
    def _drop_columns(self, db: Path) -> None:
        con = sqlite3.connect(db)
        con.executescript("ALTER TABLE chunks DROP COLUMN section_role; ALTER TABLE chunks DROP COLUMN section_confidence;")
        con.commit()
        con.close()

    def test_old_index_searches_and_names_the_rebuild(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _build(tmp)
            self._drop_columns(db)
            hits = search_fts(db, "quill")
            self.assertEqual({hit.section_role for hit in hits}, {""})
            with self.assertRaises(SectionsUnavailableError) as raised:
                search_fts(db, "quill", sections=["references"])
            self.assertIn("rebuild-index", str(raised.exception))
            stats = index_statistics(db)
            self.assertFalse(stats["section_roles"])
            self.assertFalse(stats["schema_current"])
            self.assertEqual(get_fulltext(db, attachment_key="Q1", chunk_index=0, max_chars=100).section_role, "")

    def test_reference_scope_on_an_old_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _build(tmp)
            self._drop_columns(db)
            # exclude cannot apply: it searches everything and says so instead of failing.
            hits, scope = search_reference_scope(db, "quill", reference_lists="exclude")
            self.assertEqual((_keys(hits), scope), ({"Q1", "Q2"}, "unavailable"))
            self.assertEqual(search_reference_scope(db, "quill", reference_lists="include")[1], "include")
            with self.assertRaises(SectionsUnavailableError):
                search_reference_scope(db, "quill", reference_lists="only")

    def test_mcp_reference_lists(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, sqlite_path, _ = _build_index(Path(tmp))
            server = create_server(sqlite_path, mcp_factory=FakeFastMCP)
            search = server.tools["search_fulltext"]
            within = server.tools["search_within_fulltext"]
            result = search("source")
            self.assertEqual(result["reference_lists"], DEFAULT_REFERENCE_LISTS)
            result = search("source", reference_lists="exclude")
            self.assertEqual(result["reference_lists"], "exclude")
            self.assertEqual(result["results"][0]["section_role"], "body")
            only = search("source", reference_lists="only")
            self.assertTrue(only["no_results"])
            self.assertEqual(only["reference_lists"], "only")
            self.assertEqual(within("ATTACH1", "source")["reference_lists"], "include")
            self.assertTrue(within("ATTACH1", "source", reference_lists="exclude")["results"])
            for bad in ("references", ["exclude"], None, "EXCLUDE"):
                with self.subTest(bad=bad):
                    _assert_tool_error(self, lambda: search("source", reference_lists=bad), "invalid_reference_lists")
            _assert_tool_error(self, lambda: search(author="someone", reference_lists="only"), "invalid_reference_lists")

            from zotero_pdf_text.artifacts import resolve_reader_db_path

            self._drop_columns(resolve_reader_db_path(sqlite_path))
            _assert_tool_error(self, lambda: search("source", reference_lists="only"), "reference_lists_unavailable")
            fallback = search("source", reference_lists="exclude")
            self.assertEqual(fallback["reference_lists"], "unavailable")
            self.assertEqual(fallback["results"][0]["section_role"], "")


class ReferenceScopeTests(unittest.TestCase):
    def test_the_three_scopes(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _build(tmp)
            self.assertEqual(_keys(search_reference_scope(db, "rating scales", reference_lists="include")[0]), {"Q1", "Q2"})
            # Q2 mentions rating scales only in its reference list.
            self.assertEqual(_keys(search_reference_scope(db, "rating scales", reference_lists="exclude")[0]), {"Q1"})
            # only: the query matches body text, so Quill's own paper (Q1) is not returned.
            hits, scope = search_reference_scope(db, "quill", reference_lists="only")
            self.assertEqual((_keys(hits), scope), ({"Q2"}, "only"))

    def test_metadata_only_search_and_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _build(tmp)
            for scope in ("include", "exclude"):
                with self.subTest(scope=scope):
                    hits, applied = search_reference_scope(db, None, reference_lists=scope, author="quill")
                    # No query, no section filter: the response reports "include".
                    self.assertEqual((_keys(hits), applied), ({"Q1"}, "include"))
            with self.assertRaises(ValueError):
                search_reference_scope(db, None, reference_lists="only", author="quill")
            with self.assertRaises(ValueError):
                search_reference_scope(db, "quill", reference_lists="references")
            # only + author: which of Marlow's papers cite Quill.
            hits, _ = search_reference_scope(db, "quill", reference_lists="only", author="marlow")
            self.assertEqual(_keys(hits), {"Q2"})

    def test_within_one_attachment(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = _build(tmp)
            hits, _ = search_reference_scope(db, "marlow", reference_lists="only", attachment_key="Q1")
            self.assertTrue(hits)
            self.assertEqual({hit.section_role for hit in hits}, {"references"})


class SharedHeadingTests(unittest.TestCase):
    def test_extraction_observer_uses_the_same_heading_rule(self):
        import pytest

        pytest.importorskip("pymupdf4llm")
        pytest.importorskip("jsonschema")
        # benchmarks/ is on sys.path (see conftest), as in test_extraction_observe.
        from extraction import observe

        self.assertIs(observe._REFERENCES_HEADING, REFERENCES_HEADING_RE)


def test_merge_regions_joins_a_run_split_by_an_empty_region() -> None:
    """An overlay that ends where the next one starts leaves an empty region; replacing it must not
    leave two adjacent body regions (a spare chunk boundary)."""
    from zotero_pdf_text.sections import Region, _merge_regions

    merged = _merge_regions([
        Region(0, "body", "high"), Region(100, "references", "medium"), Region(100, "body", "high"),
        Region(200, "references", "high"),
    ])
    assert merged == [Region(0, "body", "high"), Region(200, "references", "high")]
    # A low-confidence body candidate still stays its own region.
    assert _merge_regions([
        Region(0, "body", "high"), Region(100, "references", "medium"), Region(100, "body", "low"),
    ]) == [Region(0, "body", "high"), Region(100, "body", "low")]


if __name__ == "__main__":
    unittest.main()
