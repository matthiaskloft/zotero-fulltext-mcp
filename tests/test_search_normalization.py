"""Search normalization (#138): compatibility characters, diacritics and CJK.

Indexed FTS columns and queries go through one shared normalize_for_search(); stored chunk text,
offsets and hashes stay the source's own, and snippets quote the original characters.
"""

import json
import sqlite3
import tempfile
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

from zotero_pdf_text import fts
from zotero_pdf_text.search_text import normalize_with_offsets
from zotero_pdf_text.fts import (
    SEARCH_NORMALIZATION_TABLE,
    build_fts_index,
    chunk_sha256,
    get_fulltext,
    index_statistics,
    normalize_for_search,
    search_fts,
)

from test_fts import _filter_record

RECORDS = [
    _filter_record("ACCENT", title="Café culture", text="Coffee in a café near the station."),
    _filter_record("PLAIN", title="Plain", text="A cafe that serves h2o and tea."),
    _filter_record("SUB", title="H₂O study", text="Measuring H₂O uptake where x² grows quickly."),
    _filter_record("LIG", title="Ligatures", text="The ﬁnding was ﬂagged as signiﬁcant."),
    _filter_record("QUOTE", title="Quotes", text="The “so-called” effect: it’s robust — mostly."),
    _filter_record("WIDE", title="Wide", text="Full-width ＡＢＣ letters and １２３ digits."),
    _filter_record("VIET", title="Vietnamese", text="Một nghiên cứu về giáo dục."),
    _filter_record("CJK", title="東京の研究", text="東京都庁の職員は調査を行った。Python编程语言 also appears."),
    _filter_record("KANA", title="Kana", text="データ分析の方法"),
    _filter_record("MIXED", title="Mixed", text="编程Python语言 and 学习 machine learning; 東京 大学 campus."),
    _filter_record("HALF", title="Half-width", text="ｶﾞｲﾄﾞ ﾌﾞｯｸ"),
    _filter_record("DECOMP", title="Résumé notes", text="ガイド and café au lait"),
    _filter_record("NFD", title="Decomposed", text='데이터 분석 결과'),
    _filter_record("UNIT", title="Units", text="The sample weighs 10㎏ at 20℃, a Brand™ scale."),
]


def _build(tmp: str, records=RECORDS) -> Path:
    root = Path(tmp)
    jsonl = root / "index.jsonl"
    jsonl.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")
    db = root / "index.sqlite"
    build_fts_index(jsonl, db)
    return db


def _keys(results) -> set[str]:
    return {r.zotero_attachment_key for r in results}


class MatchingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.db = _build(cls._tmp.name)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def assertFinds(self, query, expected, **kwargs):
        self.assertEqual(_keys(search_fts(self.db, query, **kwargs)), set(expected), query)

    def test_accents_fold_both_ways(self):
        self.assertFinds("cafe", {"ACCENT", "PLAIN", "DECOMP"})
        self.assertFinds("café", {"ACCENT", "PLAIN", "DECOMP"})

    def test_subscripts_and_superscripts_match_plain_digits(self):
        self.assertFinds("h2o", {"PLAIN", "SUB"})
        self.assertFinds("H₂O", {"PLAIN", "SUB"})
        self.assertFinds("x2", {"SUB"})
        self.assertFinds("H₂O uptake", {"SUB"}, search_mode="phrase")

    def test_ligatures_match_their_letters(self):
        self.assertFinds("finding", {"LIG"})
        self.assertFinds("significant flagged", {"LIG"})
        self.assertFinds("ﬁnding", {"LIG"})

    def test_curly_and_straight_quotes_match_in_phrases(self):
        self.assertFinds("it's robust", {"QUOTE"}, search_mode="phrase")
        self.assertFinds("it’s robust", {"QUOTE"}, search_mode="phrase")
        self.assertFinds('"so-called" effect', {"QUOTE"}, search_mode="phrase")

    def test_full_width_forms_match_ascii(self):
        self.assertFinds("abc 123", {"WIDE"})
        self.assertFinds("ＡＢＣ", {"WIDE"})

    def test_stacked_diacritics_fold(self):
        # remove_diacritics 2: "ộ" (o + circumflex + dot below) folds to "o"; level 1 does not.
        self.assertFinds("mot", {"VIET"})
        self.assertFinds("nghien cuu", {"VIET"}, search_mode="phrase")

    def test_cjk_substrings_match(self):
        self.assertFinds("京都", {"CJK"})
        self.assertFinds("東京都", {"CJK"})
        self.assertFinds("都庁の職員", {"CJK"})
        self.assertFinds("编程", {"CJK", "MIXED"})
        self.assertFinds("分析", {"KANA"})
        self.assertFinds("データ", {"KANA"})

    def test_single_cjk_character_matches_anywhere_in_a_run(self):
        self.assertFinds("庁", {"CJK"})
        # The last character of a run, which no bigram starts with.
        self.assertFinds("法", {"KANA"})

    def test_cjk_query_is_a_phrase_not_a_bag_of_characters(self):
        # Both characters occur, but never adjacent in this order.
        self.assertFinds("員職", set())
        self.assertFinds("京東", set())

    def test_cjk_works_with_other_modes_and_stemming(self):
        self.assertFinds("東京 nothing", {"CJK", "MIXED"}, search_mode="any_terms")
        self.assertFinds("東京 職員", {"CJK"}, search_mode="near")
        self.assertFinds("庁", {"CJK"}, stemming=True)
        self.assertFinds("東京都", {"CJK"}, stemming=True)

    def test_cjk_run_followed_by_more_tokens_matches_as_a_phrase(self):
        self.assertFinds("编程Python", {"MIXED"})
        self.assertFinds("学习 machine", {"MIXED"}, search_mode="phrase")
        self.assertFinds("東京 大学", {"MIXED"}, search_mode="phrase")
        self.assertFinds("Python语言", {"MIXED"})

    def test_characters_that_compose_without_combining_class(self):
        # Half-width voicing marks and conjoining jamo have combining class 0 but still compose.
        self.assertFinds("ガイド", {"HALF", "DECOMP"})
        self.assertFinds("ｶﾞｲﾄﾞ", {"HALF", "DECOMP"})
        self.assertFinds("ブック", {"HALF"})
        self.assertFinds("데이터", {"NFD"})
        self.assertFinds(unicodedata.normalize("NFD", "데이터"), {"NFD"})

    def test_decomposed_queries_keep_their_combining_marks(self):
        # A combining mark is not \w; split there, "ガイド" became the terms カ and イド.
        self.assertFinds("ガイド", {"DECOMP", "HALF"})
        self.assertFinds("ガイド", {"DECOMP", "HALF"})
        self.assertFinds("café au lait", {"DECOMP"}, search_mode="phrase")
        self.assertEqual(_keys(search_fts(self.db, title="résumé")), {"DECOMP"})
        self.assertEqual(_keys(search_fts(self.db, title="resume")), {"DECOMP"})

    def test_compatibility_symbols_stay_part_of_query_words(self):
        self.assertFinds("10㎏", {"UNIT"})
        self.assertFinds("10kg", {"UNIT"})
        self.assertFinds("20℃", {"UNIT"})
        self.assertFinds("Brand™", {"UNIT"})
        self.assertFinds("brandtm", {"UNIT"})

    def test_filters_are_normalized_like_queries(self):
        self.assertEqual(_keys(search_fts(self.db, title="h2o")), {"SUB"})
        self.assertEqual(_keys(search_fts(self.db, title="cafe")), {"ACCENT"})
        self.assertEqual(_keys(search_fts(self.db, title="東京")), {"CJK"})

    def test_within_attachment_search_is_normalized(self):
        hits = search_fts(self.db, "京都", attachment_key="CJK")
        self.assertEqual([hit.chunk_index for hit in hits], [0])
        self.assertEqual(search_fts(self.db, "h2o", attachment_key="SUB")[0].zotero_attachment_key, "SUB")


class OriginalTextTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.db = _build(cls._tmp.name)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def _snippet(self, query, key, **kwargs):
        (hit,) = [r for r in search_fts(self.db, query, **kwargs) if r.zotero_attachment_key == key]
        return hit

    def test_snippets_quote_the_original_characters(self):
        self.assertIn("[H₂O]", self._snippet("h2o", "SUB").snippet)
        self.assertIn("x²", self._snippet("h2o", "SUB").snippet)
        self.assertIn("[ﬁnding]", self._snippet("finding", "LIG").snippet)
        self.assertIn("“so-called”", self._snippet("effect", "QUOTE").snippet)
        self.assertIn("[ＡＢＣ]", self._snippet("abc", "WIDE").snippet)
        cjk = self._snippet("京都", "CJK").snippet
        self.assertIn("東京都庁の職員", cjk.replace("[", "").replace("]", ""))
        self.assertIn("[京都]", cjk)
        # A one-character query matches as a prefix of a bigram, so the bigram is what is marked.
        self.assertIn("[庁の]", self._snippet("庁", "CJK").snippet)

    def test_unchanged_text_keeps_the_fts_snippet(self):
        self.assertEqual(self._snippet("serves", "PLAIN").snippet, "A cafe that [serves] h2o and tea.")

    def test_passages_and_hashes_are_the_stored_text(self):
        hit = self._snippet("h2o", "SUB")
        passage = get_fulltext(self.db, attachment_key="SUB", chunk_index=0, max_chars=1000)
        self.assertEqual(passage.text, "Measuring H₂O uptake where x² grows quickly.")
        self.assertEqual(hit.chunk_sha256, chunk_sha256(passage.text))
        self.assertEqual((hit.start_char, hit.end_char), (0, len(passage.text)))

    def test_matched_fields_ignore_normalization_only_differences(self):
        # The title "H₂O study" is stored normalized in the FTS column; a body-only hit must not
        # report it as matched.
        self.assertEqual(self._snippet("uptake", "SUB").matched_fields, ["text"])
        self.assertEqual(sorted(self._snippet("h2o", "SUB").matched_fields), ["text", "title"])

    def test_snippet_with_image_markup_still_blanks_the_destination(self):
        with tempfile.TemporaryDirectory() as tmp:
            text = "H₂O figure ![plot](figures/H₂O-plot.png) shows uptake."
            db = _build(tmp, [_filter_record("IMG", text=text)])
            (hit,) = search_fts(db, "uptake")
            self.assertNotIn("figures", hit.snippet)
            self.assertIn("H₂O", hit.snippet)
            self.assertEqual(search_fts(db, "png"), [])


class NormalizeForSearchTests(unittest.TestCase):
    def test_examples(self):
        self.assertEqual(normalize_for_search("H₂O x² ﬁ ＡＢＣ"), "H2O x2 fi ABC")
        self.assertEqual(normalize_for_search("東京都"), " 東京 京都 都 ")
        self.assertEqual(normalize_for_search("Python编程"), "Python 编程 程 ")
        self.assertEqual(normalize_for_search("plain ascii"), "plain ascii")

    def test_fast_path_matches_the_offset_path(self):
        samples = [
            "",
            "plain ascii",
            "café café H₂O x² ﬁﬂ ＡＢＣ１２３ ™ 1½ Một",
            "東京都庁の職員 a東b 京 Python编程语言 한국어 연구 データ・分析 ｶﾞ",
            "é̂ ́lead mixed 東 ﬁ東京ﬂ",
            "ｶﾞｲﾄﾞ ﾌﾞｯｸ " + unicodedata.normalize("NFD", "데이터 분석") + " 10㎏ ℃ ™",
        ]
        for sample in samples:
            self.assertEqual(normalize_for_search(sample), normalize_with_offsets(sample)[0], sample)

    def test_offsets_point_back_into_the_original(self):
        original = "aﬁb H₂O 東京"
        normalized, starts, ends = normalize_with_offsets(original)
        self.assertEqual(len(normalized), len(starts))
        self.assertEqual(len(normalized), len(ends))
        for index, char in enumerate(normalized):
            if char != " " or original[starts[index]:ends[index]].strip():
                self.assertTrue(0 <= starts[index] < ends[index] <= len(original))
        fi = normalized.index("fi")
        self.assertEqual(original[starts[fi]:ends[fi + 1]], "ﬁ")


class LegacyIndexTests(unittest.TestCase):
    def test_unnormalized_index_keeps_exact_matching_and_reports_rebuild(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(fts, "normalize_for_search", lambda text: text):
                db = _build(tmp)
            con = sqlite3.connect(db)
            con.execute(f"DROP TABLE {SEARCH_NORMALIZATION_TABLE}")
            con.commit()
            con.close()
            # Queries are not normalized against an index whose text was not.
            self.assertEqual(_keys(search_fts(db, "H₂O")), {"SUB"})
            self.assertEqual(_keys(search_fts(db, "東京都庁の職員は調査を行った")), {"CJK"})
            self.assertEqual(search_fts(db, "京都"), [])
            stats = index_statistics(db)
            self.assertFalse(stats["search_normalization"])
            self.assertFalse(stats["schema_current"])

    def test_near_check_on_unnormalized_index_is_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(fts, "normalize_for_search", lambda text: text):
                db = _build(tmp)
            con = sqlite3.connect(db)
            con.execute(f"DROP TABLE {SEARCH_NORMALIZATION_TABLE}")
            con.commit()
            con.close()
            # H₂O and h2o were two different tokens before normalization; near accepts the pair.
            self.assertEqual(search_fts(db, "H₂O h2o", search_mode="near"), [])

    def test_new_index_reports_normalization(self):
        with tempfile.TemporaryDirectory() as tmp:
            stats = index_statistics(_build(tmp))
            self.assertTrue(stats["search_normalization"])
            self.assertTrue(stats["schema_current"])


class McpTermCountTests(unittest.TestCase):
    """The MCP layer counts query and filter words the way search_fts does."""

    def test_a_symbol_only_query_or_filter_is_accepted(self):
        from zotero_pdf_text import mcp_contract

        self.assertEqual(mcp_contract._validate_query("\u2122"), "\u2122")
        self.assertEqual(mcp_contract._validate_search_filter("\u33cf", "title"), "\u33cf")
        self.assertEqual(fts.split_search_terms("10\u33cf psychometr*"), ["10\u33cf", "psychometr"])

    def test_punctuation_alone_is_still_rejected(self):
        from zotero_pdf_text import mcp_contract

        for call in (lambda: mcp_contract._validate_query("?!"), lambda: mcp_contract._validate_search_filter("--", "title")):
            with self.assertRaises(mcp_contract.PublicMcpError):
                call()

    def test_a_combining_mark_joins_words_into_one_term_for_the_length_limit(self):
        from zotero_pdf_text import mcp_contract

        joined = "a" * 40 + "́" + "b" * 40
        with self.assertRaises(ValueError):
            fts._normalize_terms(joined, "query")
        with self.assertRaises(mcp_contract.PublicMcpError):
            mcp_contract._validate_query(joined)


if __name__ == "__main__":
    unittest.main()
