"""Chunk integrity report and per-type tables of the passage benchmark (issue #338).

Invented texts only. ``chars:N:O`` chunks are fixed windows of N characters (overlap O, trimmed),
so the expected values below are worked out by hand from the character positions.
"""

import contextlib
import io
import json
import re
import sqlite3
import tempfile
import unittest
from pathlib import Path

import chunking
import passages
import retrieval

from zotero_pdf_text.fts import build_fts_index

CORPUS = Path(__file__).parent / "fixtures" / "retrieval" / "synthetic_integrity_corpus.json"
TYPES = (
    "<b>a</b> & \\*b*",
    "@no--such--user",
    "www.example.com",
    "$(ls)",
    "`a` and ``b`` inside `",
    "first line\n# second line",
    "x" * 500,
    "Größe",
)
# Three lines of 9, 11 (the dashes) and 9 characters; rows start at 0 and 22.
TABLE = "| a | b |\n| --- | - |\n| 1 | 2 |"


def _record(text, blocks=None, number=1):
    record = {"zotero_attachment_key": f"KEY{number}", "citation_key": f"cite{number}", "text": text}
    if blocks is not None:
        record["blocks"] = blocks
    return record


def _run(records, *args, questions=None, jsonl=None):
    """Standard output of the command for a corpus and a question file written to a temporary folder."""
    with tempfile.TemporaryDirectory() as tmp:
        corpus = Path(tmp) / "corpus.json"
        corpus.write_text(json.dumps(records), encoding="utf-8")
        if jsonl is not None:
            corpus = Path(tmp) / "corpus.jsonl"
            corpus.write_text(jsonl, encoding="utf-8")
        path = Path(tmp) / "x.questions.json"
        path.write_text(
            json.dumps({
                "format": retrieval.FORMAT, "version": 1, "synthetic": True,
                "questions": questions or [{"id": "q1", "query": "gauge", "expected": [{"citation_key": "cite1"}]}],
            }),
            encoding="utf-8",
        )
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            retrieval.main(["--questions", str(path), "--corpus", str(corpus), *args])
        return buffer.getvalue()


def _integrity(records, *specs, **kwargs):
    args = [a for spec in specs for a in ("--chunking", spec)]
    return json.loads(_run(records, *args, "--json", **kwargs))["integrity"]


def _fixture():
    return json.loads(CORPUS.read_text(encoding="utf-8"))


def _judged(qtype, number, query="gauges"):
    return {
        "id": f"q{number}", "type": qtype, "query": query,
        "evidence": [{"citation_key": "harbor2021", "quote": "The invented gauges were read once a day"}],
    }


class CoverageTests(unittest.TestCase):
    # GH-338 AC-4
    def test_coverage_counts_overlap_and_gaps_per_paper_position(self):
        records = [_record("abcdefghij", number=2), _record("klmno")]  # KEY2 before KEY1
        plain, overlapped = _integrity(records, "chars:5:0", "chars:6:2")
        self.assertEqual(
            plain["papers"][0],
            {"paper": 1, "chunks": 2, "covered": 1.0, "duplicated": 0.0, "missing_chars": 0,
             "offsets_match": 2, "hashes_match": 2},
        )
        self.assertEqual([(p["paper"], p["chunks"]) for p in plain["papers"]], [(1, 2), (2, 1)])  # file order
        # windows 0-6 and 4-10 share two of ten characters
        self.assertEqual((overlapped["papers"][0]["covered"], overlapped["papers"][0]["duplicated"]), (1.0, 0.2))

    # GH-338 AC-4, AC-25
    def test_a_gap_is_counted_even_when_the_share_rounds_to_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            docs = {"K": chunking.CorpusDoc("K", "c", "a" * 3000)}
            summary = chunking.build_experiment_index(
                docs, chunking.parse_spec("chars:1000:0"), chunking.RegexTokenizer(),
                Path(tmp) / f"x{chunking.EXPERIMENT_SUFFIX}",
            )
            _alter(summary.path, "end_char = 999, text = substr(text, 1, 999) WHERE chunk_index = 0")
            (paper,) = passages._chunk_integrity(summary, docs)["papers"]
        self.assertEqual((paper["covered"], paper["missing_chars"]), (1.0, 1))

    # GH-338 AC-5
    def test_whitespace_between_and_inside_chunks_changes_nothing(self):
        # windows: "ab", 2-4 blank (no chunk), "cd"
        (gap,) = _integrity([_record("ab\u00a0\u3000cd")], "chars:2:0")
        # chunks 0-8 and 2-9 share "c", three blanks and "de": three of the six other characters
        (overlap,) = _integrity([_record("abc \u00a0\u3000def")], "chars:8:6")
        for entry, duplicated in ((gap, 0.0), (overlap, 0.5)):
            paper = entry["papers"][0]
            self.assertEqual((paper["covered"], paper["duplicated"], paper["missing_chars"]), (1.0, duplicated, 0))

    # GH-338 AC-4
    def test_empty_texts_have_no_shares_and_jsonl_positions_count_records(self):
        lines = "\n\n".join(json.dumps(r) for r in (_record(""), _record(" \n ", number=2), _record("ab", number=3)))
        (entry,) = _integrity([], "chars:5:0", jsonl=lines)
        self.assertEqual(
            [(p["paper"], p["chunks"], p["covered"], p["duplicated"], p["missing_chars"]) for p in entry["papers"]],
            [(1, 0, None, None, 0), (2, 0, None, None, 0), (3, 1, 1.0, 0.0, 0)],
        )
        self.assertEqual(entry["tables"]["n"], 0)
        self.assertIsNone(entry["tables"]["whole_share"])
        self.assertIsNone(entry["captions"]["kept_share"])


def _alter(path, assignment):
    con = sqlite3.connect(path)
    try:
        con.execute(f"UPDATE chunks SET {assignment}")
        con.commit()
    finally:
        con.close()


class AlteredIndexTests(unittest.TestCase):
    # GH-338 AC-6, AC-25
    def test_altered_offsets_text_or_hash_are_counted_and_lose_their_blocks(self):
        text = f"{TABLE}\n" + "z" * 31
        docs = {"K": chunking.CorpusDoc("K", "c", text, blocks=(chunking.Block("table", 0, len(TABLE)),))}
        cases = {
            "untouched": (None, 2, 2, 0, 1),
            "offsets": ("start_char = 1", 1, 1, None, 0),
            "outside": ("end_char = 9999", 1, 1, None, 0),
            "text": ("text = 'other'", 1, 2, None, 0),
            "hash": ("chunk_sha256 = 'other'", 2, 1, 0, 1),
        }
        # The first chunk alone holds the table's characters that are not whitespace.
        first_only = sum(not c.isspace() for c in text[: len(TABLE)])
        for name, (change, offsets, hashes, missing, whole) in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                summary = chunking.build_experiment_index(
                    docs, chunking.parse_spec(f"chars:{len(TABLE)}:0"), chunking.RegexTokenizer(),
                    Path(tmp) / f"x{chunking.EXPERIMENT_SUFFIX}",
                )
                if change:
                    _alter(summary.path, f"{change} WHERE chunk_index = 0")
                entry = passages._chunk_integrity(summary, docs)
                (paper,) = entry["papers"]
                chunks = paper["chunks"]
                self.assertEqual(
                    (paper["offsets_match"], paper["hashes_match"]),
                    (chunks - 2 + offsets, chunks - 2 + hashes),
                )
                self.assertEqual(paper["missing_chars"], first_only if missing is None else missing)
                self.assertEqual(paper["covered"] < 1, missing is None)
                self.assertEqual((entry["tables"]["whole"], entry["tables"]["cut_inside_row"]), (whole, 1 - whole))


class BlockTests(unittest.TestCase):
    def _groups(self, text, blocks, spec):
        (entry,) = _integrity([_record(text, blocks)], spec)
        return entry

    def _table(self, spec, text=TABLE):
        tables = self._groups(text, [{"kind": "table", "quote": text}], spec)["tables"]
        self.assertEqual(tables["whole"] + tables["split_between_rows"] + tables["cut_inside_row"], tables["n"])
        return [name for name in ("whole", "split_between_rows", "cut_inside_row") if tables[name]]

    # GH-338 AC-7
    def test_a_table_is_whole_split_between_rows_or_cut_inside_a_row(self):
        self.assertEqual(self._table("chars:100:0"), ["whole"])
        self.assertEqual(self._table("chars:22:0"), ["split_between_rows"])
        self.assertEqual(self._table("chars:26:0"), ["cut_inside_row"])
        (entry,) = _integrity([_record(TABLE, [{"kind": "table", "quote": TABLE}])], "chars:22:0")
        self.assertEqual(entry["tables"]["split_between_rows_share"], 1.0)
        self.assertEqual(entry["tables"]["whole_share"], 0.0)

    # GH-338 AC-8
    def test_a_row_cut_by_one_chunk_but_whole_in_an_overlapping_one_is_not_cut(self):
        # rows at 0-9 and 10-19; windows 0-14 (cuts the second row) and 9-23
        self.assertEqual(self._table("chars:14:5", "| a | b |\n| 1 | 2 |\nzzz"[:19]), ["split_between_rows"])

    # GH-338 AC-9
    def test_only_the_dash_line_in_second_place_may_be_cut(self):
        # window 0-10 ends inside the "| --- |" line (6-13)
        self.assertEqual(self._table("chars:10:0","| a |\n| --- |\n| 1 |\n| 2 |"), ["split_between_rows"])
        # the later "| - | - |" line (20-29) is a row, and the window ending at 25 cuts it
        self.assertEqual(self._table("chars:25:0", "| a |\n| --- |\n| 1 |\n| - | - |"), ["cut_inside_row"])

    # GH-338 AC-7
    def test_windows_line_ends_and_outer_whitespace_are_not_needed(self):
        text = "  | a |\r\n| 1 |\r\n"
        self.assertEqual(self._table("chars:9:0", text), ["split_between_rows"])

    # GH-338 AC-10
    def test_an_equation_is_whole_only_in_one_chunk(self):
        blocks = [{"kind": "equation", "quote": "$$a=b$$"}]
        self.assertEqual(self._groups("$$a=b$$", blocks, "chars:7:0")["equations"], {"n": 1, "whole": 1, "whole_share": 1.0})
        self.assertEqual(self._groups("$$a=b$$", blocks, "chars:6:3")["equations"], {"n": 1, "whole": 0, "whole_share": 0.0})

    # GH-338 AC-11
    def test_a_table_caption_needs_the_full_caption_and_one_complete_row(self):
        text = f"Cap one.\n{TABLE}"  # caption 0-8, rows 9-18 and 31-40, dash line 19-30
        blocks = [
            {"kind": "caption", "quote": "Cap one.", "for": "t"},
            {"kind": "table", "quote": TABLE, "id": "t"},
            {"kind": "caption", "quote": "Cap", "for": "t"},
        ]
        kept = {spec: self._groups(text, blocks, spec)["captions"]["kept"]
                for spec in ("chars:18:0", "chars:17:0", "chars:7:0")}
        self.assertEqual(kept, {"chars:18:0": 2, "chars:17:0": 0, "chars:7:0": 0})
        # windows of 12 characters: the second holds the dash line and the caption, but no row
        dash_only = "    | row |\n| --- |\nCap."
        dash = [
            {"kind": "table", "quote": "| row |\n| --- |", "id": "d"},
            {"kind": "caption", "quote": "Cap.", "for": "d"},
        ]
        self.assertEqual(self._groups(dash_only, dash, "chars:12:0")["captions"], {"n": 1, "kept": 0, "kept_share": 0.0})

    # GH-338 AC-12
    def test_a_figure_caption_needs_the_full_image_reference(self):
        text = "![f](a.png)\nFig one."
        blocks = [
            {"kind": "figure", "quote": "![f](a.png)", "id": "f"},
            {"kind": "caption", "quote": "Fig one.", "for": "f"},
        ]
        self.assertEqual(self._groups(text, blocks, "chars:20:0")["captions"]["kept"], 1)
        self.assertEqual(self._groups(text, blocks, "chars:19:10")["captions"]["kept"], 0)

    # GH-338 AC-13
    def test_only_labelled_blocks_are_counted(self):
        self.assertEqual(self._groups(TABLE, None, "structural:100:0")["tables"]["n"], 0)
        bare = "a | b\n--- | ---\n1 | 2"
        self.assertEqual(self._groups(bare, [{"kind": "table", "quote": bare}], "structural:100:0")["tables"]["n"], 1)


class ReportTests(unittest.TestCase):
    ARGS = ("--chunking", "chars:6000:0", "--chunking", "chars:120:0")

    # GH-338 AC-14
    def test_the_labelled_corpus_gives_the_counts_worked_out_by_hand(self):
        whole, cut = _integrity(_fixture(), "chars:6000:0", "chars:120:0")
        self.assertEqual(
            (whole["tables"]["n"], whole["tables"]["whole"], whole["equations"]["whole"], whole["captions"]),
            (2, 2, 1, {"n": 3, "kept": 3, "kept_share": 1.0}),
        )
        # Window 120-240 ends inside the first table's last row; only the figure keeps its caption.
        self.assertEqual(
            (cut["tables"]["n"], cut["tables"]["whole"], cut["tables"]["cut_inside_row"]), (2, 1, 1)
        )
        self.assertEqual(cut["equations"], {"n": 1, "whole": 1, "whole_share": 1.0})
        self.assertEqual(cut["captions"], {"n": 3, "kept": 1, "kept_share": 0.333})

    # GH-338 AC-1, AC-3
    def test_integrity_has_one_entry_per_chunker_and_other_fields_are_unchanged(self):
        args = ["--chunking", "chars:120:0", "--chunking", "sentence:40:0", "--chunking", "chars:120",
                "--expand", "0,1", "--json"]
        report = json.loads(_run(_fixture(), *args))
        self.assertEqual([e["label"] for e in report["integrity"]], ["chars:120:0", "sentence:40:0"])
        self.assertEqual(
            report["integrity"][0]["chunking"], {"strategy": "chars", "target": 120, "overlap": 0, "unit": "chars"}
        )
        self.assertEqual(
            sorted(report),
            ["budgets", "changes", "configurations", "integrity", "judged_questions", "k", "splits", "tokenizer"],
        )
        self.assertEqual(len(report["configurations"]), 4)
        self.assertEqual(
            sorted(report["configurations"][0]),
            ["build", "channel", "invalid_queries", "judged_questions", "label", "latency_ms", "mode",
             "paper", "paper_by_type", "passage", "status"],
        )
        self.assertEqual(
            sorted(report["configurations"][0]["build"]),
            ["build_seconds", "chunking", "chunks", "chunks_over_target", "corpus_sha256", "documents",
             "index_bytes", "size_chars", "size_tokens", "tokenizer"],
        )
        bare = [{k: v for k, v in record.items() if k != "blocks"} for record in _fixture()]
        unlabelled = json.loads(_run(bare, *args))
        self.assertEqual(
            report["configurations"][0]["build"]["corpus_sha256"],
            unlabelled["configurations"][0]["build"]["corpus_sha256"],
        )
        sweep = json.loads(_run(_fixture(), "--sweep", "sentence", "--chunking", "sentence:128:0", "--json"))
        self.assertEqual(len(sweep["integrity"]), 10)
        self.assertEqual(sweep["integrity"][0]["label"], "sentence:128:0")

    # GH-338 AC-1, AC-2
    def test_integrity_appears_only_when_experimental_indexes_are_built(self):
        with tempfile.TemporaryDirectory() as tmp:
            jsonl = Path(tmp) / "c.jsonl"
            jsonl.write_text("".join(json.dumps(r) + "\n" for r in _fixture()), encoding="utf-8")
            db = Path(tmp) / "index.sqlite"
            build_fts_index(jsonl, db)
            for extra in ([], ["--passages"]):
                args = ["--db", str(db), *extra]
                self.assertNotIn("integrity", json.loads(_run(_fixture(), *args, "--json")))
                self.assertNotIn("Chunk integrity", _run(_fixture(), *args))
            both = json.loads(_run(_fixture(), "--db", str(db), "--chunking", "chars:120:0", "--json"))
            self.assertEqual([e["label"] for e in both["integrity"]], ["chars:120:0"])

    # GH-338 AC-16, AC-21
    def test_markdown_ends_with_the_integrity_tables_showing_the_json_numbers(self):
        records = [*_fixture(), _record("", number=9)]
        args = ("--chunking", "sentence:100:0", "--chunking", "chars:100:10")
        report = json.loads(_run(records, *args, "--json"))
        markdown = _run(records, *args)
        section = markdown[markdown.index("## Chunk integrity") :]
        self.assertEqual(section.count("\n## "), 0)
        tables = [
            [[cell.strip() for cell in line.strip("|").split("|")] for line in block.splitlines()[2:]]
            for block in re.findall(r"(?:^\|.*\n)+", section, re.MULTILINE)
        ]
        self.assertEqual(len(tables), 3)

        def text(value):
            return "-" if value is None else f"{value:.3f}" if isinstance(value, float) else str(value)

        for row, entry in zip(tables[0], report["integrity"], strict=True):
            t, e, c = entry["tables"], entry["equations"], entry["captions"]
            self.assertEqual(row, [
                f"`{entry['label']}`", str(t["n"]),
                *[f"{t[n]} ({text(t[n + '_share'])})" for n in ("whole", "split_between_rows", "cut_inside_row")],
                str(e["n"]), f"{e['whole']} ({text(e['whole_share'])})",
                str(c["n"]), f"{c['kept']} ({text(c['kept_share'])})",
            ])
        for table, entry in zip(tables[1:], report["integrity"], strict=True):
            self.assertIn(f"### `{entry['label']}`", section)
            self.assertEqual(table, [[text(v) for v in paper.values()] for paper in entry["papers"]])
        self.assertEqual(tables[1][-1][2:4], ["-", "-"])

    # GH-338 AC-17
    def test_a_markdown_run_without_judged_evidence_prints_only_the_integrity_report(self):
        for extra in ((), ("--channel", "semantic")):
            with self.subTest(extra):
                out = _run(_fixture(), *self.ARGS, *extra)
                self.assertIn("## Chunk integrity", out)
                self.assertNotIn("## Passage metrics", out)
                self.assertNotIn("## Paired change", out)

    # GH-338 AC-18
    def test_each_judged_type_has_a_table_equal_to_the_json_values(self):
        questions = [_judged("b", 1), _judged("a", 2), {"id": "q3", "type": "unjudged", "query": "pears",
                                                       "expected": [{"citation_key": "orchard2019"}]}]
        with tempfile.TemporaryDirectory() as tmp:
            jsonl = Path(tmp) / "c.jsonl"
            jsonl.write_text("".join(json.dumps(r) + "\n" for r in _fixture()), encoding="utf-8")
            db = Path(tmp) / "index.sqlite"
            build_fts_index(jsonl, db)
            args = ("--db", str(db), "--label", "a|b", "--chunking", "chars:40:0", "--k", "3", "--budget", "200")
            report = json.loads(_run(_fixture(), *args, "--json", questions=questions))
            markdown = _run(_fixture(), *args, questions=questions)
        self.assertEqual(re.findall(r"## Passage metrics by type: (.*)", markdown), ["`a`", "`b`"])
        names = ("ndcg", "span_recall", "char_recall", "precision", "dup_rate", "cited_span_recall",
                 "locator_validity", "trap_rate", "qualifier_recall")
        generation, chunked = report["configurations"]
        for qtype in ("a", "b"):
            # The two configurations differ, so values under the wrong label would not match.
            self.assertNotEqual(generation["passage"]["by_type"][qtype], chunked["passage"]["by_type"][qtype])
            section = markdown.split(f"## Passage metrics by type: `{qtype}`\n\n")[1].split("\n\n")[0]
            cells = [[c.strip() for c in re.split(r"(?<!\\)\|", row)[1:-1]] for row in section.splitlines()[2:]]
            expected = []
            for label, config in (("`a\\|b`", generation), ("`chars:40:0`", chunked)):
                by_type = config["passage"]["by_type"][qtype]
                for series, agg in (("top-3", by_type["topk"]["3"]), ("budget 200", by_type["budget"]["200"])):
                    expected.append([
                        label, "lexical", "per-question", series, "1",
                        *["-" if agg[n] is None else f"{agg[n]:.3f}" for n in names],
                        f"{agg['tokens']:.1f}", f"{agg['n_hits']:.1f}",
                    ])
            self.assertEqual(cells, expected)

    # GH-338 AC-19
    def test_type_headings_are_one_code_span_that_shows_the_type_literally(self):
        questions = [_judged(qtype, n) for n, qtype in enumerate(TYPES, start=1)]
        markdown = _run(_fixture(), "--chunking", "chars:6000:0", questions=questions)
        headings = re.findall(r"^## Passage metrics by type: (.*)$", markdown, re.MULTILINE)
        self.assertEqual(
            [_span_content(h) for h in headings], [" ".join(t.split()) for t in sorted(TYPES)]
        )
        self.assertNotIn("\n# second line", markdown)

    # GH-338 AC-23
    def test_neither_format_shows_keys_titles_labels_or_the_index_folder(self):
        records = _fixture()
        forbidden = []
        for record in records:
            forbidden += [record["zotero_attachment_key"], record["citation_key"], record["title"]]
            for block in record["blocks"]:
                forbidden += [block["quote"], json.dumps(block["quote"])[1:-1]]
                forbidden += [f'"{block["id"]}"', f"`{block['id']}`"] if "id" in block else []
        with tempfile.TemporaryDirectory() as tmp:
            for extra in ((), ("--json",)):
                out = _run(records, *self.ARGS, "--experiment-dir", tmp, *extra)
                for needle in [*forbidden, tmp, Path(tmp).name]:
                    self.assertNotIn(needle, out)


def _span_content(span):
    """What CommonMark shows for a code span that fills the whole string."""
    fence = re.match(r"`+", span).group()
    assert span.endswith(fence)
    body = span[len(fence) : -len(fence)]
    assert fence not in re.findall(r"`+", body)
    return body[1:-1] if body[0] == body[-1] == " " and body.strip() else body


class LabelErrorTests(unittest.TestCase):
    # GH-338 AC-15
    def test_each_wrong_label_ends_the_run_with_one_line_naming_its_position(self):
        text = "Secretword one. Secretword one.\n$$x$$\n| a |"
        table = {"kind": "table", "quote": "| a |", "id": "hiddenid"}
        equation = {"kind": "equation", "quote": "$$x$$", "id": "hiddeneq"}
        caption = {"kind": "caption", "quote": "Secretword", "occurrence": 1}
        cases = {
            "not a list": ("secretvalue", "list"),
            "not an object": (["secretvalue"], "object"),
            "unknown field": ([{**table, "secretfield": 1}], "allowed are"),
            "unknown kind": ([{**table, "kind": "secretkind"}], "table, equation, figure, caption"),
            "empty quote": ([{**table, "quote": " "}], "non-empty"),
            "missing quote": ([{"kind": "table"}], "non-empty"),
            "not found": ([{**table, "quote": "secretmissing"}], "not found"),
            "repeated": ([{"kind": "table", "quote": "Secretword"}], "add \"occurrence\""),
            "bad occurrence": ([{**table, "occurrence": True}], "from 1 to 1"),
            "high occurrence": ([{**table, "occurrence": 2}], "from 1 to 1"),
            "empty id": ([{**table, "id": ""}], "non-empty"),
            "duplicate id": ([table, {**equation, "id": "hiddenid"}], "its own"),
            "no for": ([caption], "needs \"for\""),
            "for elsewhere": ([{**equation, "for": "hiddenid"}], "only on a caption"),
            "for unknown": ([table, {**caption, "for": "secretother"}], "table or figure"),
            "for equation": ([equation, {**caption, "for": "hiddeneq"}], "table or figure"),
        }
        for name, (blocks, expected) in cases.items():
            with self.subTest(name), self.assertRaises(SystemExit) as caught:
                _run([_record("fine"), _record(text, blocks, number=2)], "--chunking", "chars:50:0")
            message = str(caught.exception)
            self.assertIn(expected, message)
            self.assertIn("record #2", message)
            if name != "not a list":
                self.assertRegex(message, r"block #[12]")
            self.assertNotIn("\n", message)
            for leak in ("secret", "Secretword", "hidden", "KEY2", "cite2", "$$x$$", "| a |"):
                self.assertNotIn(leak, message)


if __name__ == "__main__":
    unittest.main()
