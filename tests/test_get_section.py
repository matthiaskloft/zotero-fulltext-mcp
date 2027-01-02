"""get_section: the whole section around a passage, as an MCP client receives it."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import itertools
import json
import re
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import asdict
from pathlib import Path

from zotero_pdf_text.artifacts import stage_and_publish, write_jsonl_from_existing
from zotero_pdf_text.fts import build_fts_index, get_section
from zotero_pdf_text.mcp_contract import (
    MCP_TEXT_LIMIT_CHARS,
    build_mcp_instructions,
    create_server,
    guide_response,
)

DOCS = Path(__file__).resolve().parents[1] / "docs"


def _sentences(tag: str, count: int) -> str:
    return " ".join(f"{tag} sentence {i} is here." for i in range(count))


def _paragraphs(tag: str, count: int) -> str:
    """Paragraphs of about 140 characters, so each is one chunk at chunk_chars=200."""
    return "\n\n".join(_sentences(f"{tag}{n}", 6) for n in range(count))


METHODS = "\n\n".join(
    [
        "# A study of invented things",
        "## Methods",
        _paragraphs("intro", 2),
        "### Sampling",
        _paragraphs("sampling", 2),
        "### Analysis",
        _paragraphs("analysis", 2),
        "## Results",
        _paragraphs("results", 2),
    ]
)


class _Paper:
    """One invented paper, indexed and published, read through the real MCP server."""

    def __init__(
        self, root: Path, text: str, *, chunk_chars: int = 200, overlap_chars: int = 0, pages: int = 0
    ) -> None:
        self.text = text
        record = {
            "zotero_parent_key": "PARENT1",
            "zotero_attachment_key": "ATTACH1",
            "title": "Invented study",
            "creators": "Jane Smith",
            "year": "2024",
            "doi": "10.1000/invented",
            "citation_key": "smith2024",
            "source_path": "invented.pdf",
            "markdown_path": "invented.md",
            "markdown_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "extraction_tool": "pymupdf4llm.to_markdown",
            "char_count": len(text),
            "word_count": len(text.split()),
            "page_count": str(pages or 1),
            "classification": "mapped_verified",
            "identity_status": "verified",
            "identity_rule": "doi_exact",
            "has_math": False,
            "text": text,
        }
        if pages:
            step = len(text) // pages + 1
            record["page_map"] = [
                [n + 1, n * step, min((n + 1) * step, len(text))] for n in range(pages)
            ]
        jsonl = root / "index.jsonl"
        jsonl.write_text(json.dumps(record) + "\n", encoding="utf-8")
        self.db = root / "index.sqlite"
        build_fts_index(jsonl, self.db, chunk_chars=chunk_chars, overlap_chars=overlap_chars)
        stage_and_publish(
            root,
            write_jsonl_from_existing(jsonl),
            command="test",
            chunk_chars=chunk_chars,
            overlap_chars=overlap_chars,
        )
        self.server = create_server(self.db)
        with closing(sqlite3.connect(self.db)) as con:
            con.row_factory = sqlite3.Row
            self.chunks = [dict(row) for row in con.execute("SELECT * FROM chunks ORDER BY chunk_index")]

    def index_of(self, needle: str) -> int:
        return next(c["chunk_index"] for c in self.chunks if needle in c["text"])

    def call(self, name: str, arguments: dict[str, object]):
        from mcp import Client

        async def run():
            async with Client(self.server, mode="legacy") as client:
                return await client.call_tool(name, arguments)

        return asyncio.run(run())

    def read(self, chunk_index: int, **arguments: object) -> dict:
        result = self.call(
            "get_section", {"attachment_key": "ATTACH1", "chunk_index": chunk_index, **arguments}
        )
        assert not result.is_error, result.content[0].text
        return result.structured_content

    def tool(self, name: str):
        return next(t for t in asyncio.run(self.server.list_tools()) if t.name == name)


def _joined(answer: dict) -> str:
    return "\n".join(part["text"] for part in answer["parts"])


def _indexes(answer: dict) -> list[int]:
    return [part["source_locator"]["chunk_index"] for part in answer["parts"]]


@unittest.skipUnless(importlib.util.find_spec("mcp"), "requires the optional MCP extra")
class GetSectionTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self._papers = itertools.count()

    def paper(self, text: str, **options: int) -> _Paper:
        root = self.root / str(next(self._papers))
        root.mkdir()
        return _Paper(root, text, **options)

    def assert_parts_address_the_text(self, paper: _Paper, answer: dict) -> None:
        parts = answer["parts"]
        for part in parts:
            locator = part["source_locator"]
            chunk = paper.chunks[locator["chunk_index"]]
            self.assertEqual(paper.text[locator["char_start"] : locator["char_end"]], part["text"])
            self.assertEqual(locator["chunk_sha256"], hashlib.sha256(chunk["text"].encode()).hexdigest())
            self.assertEqual(locator["truncated"], part["text"] != chunk["text"])
            pages = part["pdf_pages"]
            self.assertEqual(
                (pages["start"], pages["end"]) if pages else (None, None),
                (chunk["page_start"], chunk["page_end"]),
            )
        for earlier, later in zip(parts, parts[1:]):
            gap = (earlier["source_locator"]["char_end"], later["source_locator"]["char_start"])
            self.assertLessEqual(*gap)
            self.assertEqual(paper.text[gap[0] : gap[1]].strip(), "")

    # GH-337 AC-1
    def test_tool_is_listed_read_only_with_its_inputs_and_a_matching_answer(self):
        paper = self.paper(METHODS)
        tool = paper.tool("get_section")
        self.assertTrue(tool.annotations.read_only_hint)
        self.assertFalse(tool.annotations.destructive_hint)
        schema = tool.input_schema
        self.assertEqual(set(schema["required"]), {"attachment_key", "chunk_index"})
        properties = schema["properties"]
        self.assertEqual(set(properties), {"attachment_key", "chunk_index", "chunk_sha256", "max_chars"})
        self.assertEqual(properties["chunk_index"], {"type": "integer", "minimum": 0, "maximum": 100_000})
        self.assertEqual(
            properties["max_chars"], {"type": "integer", "minimum": 1, "maximum": 12_000, "default": 12_000}
        )
        self.assertIsNone(properties["chunk_sha256"]["default"])

        answer = paper.read(paper.index_of("sampling0"))

        import jsonschema

        jsonschema.validate(instance=answer, schema=tool.output_schema)
        self.assertEqual(
            set(answer),
            {
                "attachment_key", "parent_key", "title", "creators", "year", "doi", "citation_key",
                "chunk_index", "chunk_count", "section_basis", "cut_before", "cut_after", "parts",
                "has_page_map", "has_math", "warnings", "provenance",
            },
        )
        self.assertEqual(
            set(answer["parts"][0]),
            {"is_passage", "text", "image_links", "pdf_pages", "heading_path", "section_role", "source_locator"},
        )
        self.assertEqual(answer["chunk_count"], len(paper.chunks))

    # GH-337 AC-2, AC-3
    def test_parts_are_the_sections_chunks_in_order_with_their_own_locators(self):
        for pages in (0, 5):
            with self.subTest(pages=pages):
                paper = self.paper(METHODS, pages=pages)
                asked = paper.index_of("sampling1")
                answer = paper.read(asked)

                self.assertEqual(_indexes(answer), sorted(set(_indexes(answer))))
                self.assertGreater(len(answer["parts"]), 1)
                self.assertEqual(answer["has_page_map"], bool(pages))
                self.assert_parts_address_the_text(paper, answer)
                (passage,) = [part for part in answer["parts"] if part["is_passage"]]
                self.assertEqual(passage["text"], paper.chunks[asked]["text"])
                self.assertEqual(passage["source_locator"]["chunk_index"], asked)

    # GH-337 AC-4
    def test_a_section_includes_its_subsections_and_stops_at_the_next_equal_heading(self):
        paper = self.paper(METHODS)
        methods = _joined(paper.read(paper.index_of("intro0")))
        for expected in ("## Methods", "### Sampling", "sampling1", "### Analysis", "analysis1"):
            self.assertIn(expected, methods)
        self.assertNotIn("## Results", methods)

        sampling = _joined(paper.read(paper.index_of("sampling0")))
        self.assertIn("### Sampling", sampling)
        self.assertIn("sampling1", sampling)
        for absent in ("intro1", "### Analysis", "## Results"):
            self.assertNotIn(absent, sampling)

    # GH-337 AC-4
    def test_skipped_heading_levels_run_to_the_end_of_the_paper(self):
        paper = self.paper(
            f"# One\n\n{_paragraphs('one', 2)}\n\n### Deep\n\n{_paragraphs('deep', 2)}\n\n"
            f"## Last\n\n{_paragraphs('last', 2)}"
        )
        self.assertIn("last1", _joined(paper.read(0)))
        deep = _joined(paper.read(paper.index_of("deep0")))
        self.assertNotIn("## Last", deep)
        self.assertNotIn("one1", deep)
        last = _joined(paper.read(len(paper.chunks) - 1))
        self.assertTrue(last.startswith("## Last"))

    # GH-337 AC-5
    def test_a_section_starting_inside_a_merged_chunk_starts_at_its_own_heading(self):
        paper = self.paper(
            f"## Short\n\nTiny note.\n\n## Long\n\n{_paragraphs('long', 4)}", chunk_chars=300
        )
        self.assertIn("Tiny note.", paper.chunks[0]["text"])
        self.assertIn("long0", paper.chunks[0]["text"])

        first = paper.read(len(paper.chunks) - 1)["parts"][0]

        self.assertTrue(first["text"].startswith("## Long"))
        self.assertNotIn("Tiny note.", first["text"])
        self.assertTrue(first["source_locator"]["truncated"])
        self.assertEqual(first["heading_path"], "Long")

    # GH-337 AC-6
    def test_a_repeated_heading_yields_only_the_section_around_the_passage(self):
        for between in ("## Study two", ""):
            with self.subTest(between=between):
                paper = self.paper(
                    f"# Paper\n\n## Results\n\n{_paragraphs('alpha', 2)}\n\n{between}\n\n"
                    f"## Results\n\n{_paragraphs('beta', 2)}"
                )
                first = _joined(paper.read(paper.index_of("alpha1")))
                second = _joined(paper.read(paper.index_of("beta1")))

                self.assertIn("alpha0", first)
                self.assertNotIn("beta", first)
                self.assertIn("beta0", second)
                self.assertNotIn("alpha", second)

    # GH-337 AC-6
    def test_a_repeated_heading_with_the_same_subsection_keeps_the_sections_apart(self):
        # No page map, and the second "## Results" has no text before its subsection.
        for newline in ("\n\n", "\n"):
            with self.subTest(newline=newline):
                paper = self.paper(
                    f"## Results\n\n{_paragraphs('alpha', 2)}\n\n### Main\n\n{_paragraphs('amain', 2)}\n\n"
                    f"## Results{newline}### Main{newline}{_sentences('beta', 5)}\n\n{_paragraphs('bmore', 2)}"
                )

                first = _joined(paper.read(paper.index_of("alpha0")))
                second = _joined(paper.read(paper.index_of("bmore1")))

                self.assertIn("amain1", first)
                self.assertNotIn("beta", first)
                self.assertNotIn("bmore", first)
                self.assertIn("bmore0", second)
                self.assertNotIn("alpha", second)
                self.assertNotIn("amain", second)

    # GH-337 AC-7
    def test_a_long_section_is_cut_to_max_chars_and_the_cut_sides_are_named(self):
        paper = self.paper(f"## Long\n\n{_paragraphs('long', 7)}\n\n## Next\n\n{_paragraphs('next', 2)}")
        section = [c["chunk_index"] for c in paper.chunks if "next" not in c["text"]]
        cases = {
            "after": (section[0], 500, False, True),
            "before": (section[-1], 500, True, False),
            "both": (section[3], 500, True, True),
            "neither": (section[3], 12_000, False, False),
        }
        for name, (asked, max_chars, cut_before, cut_after) in cases.items():
            with self.subTest(cut=name):
                answer = paper.read(asked, max_chars=max_chars)
                shown = _indexes(answer)

                self.assertIn(asked, shown)
                self.assertLessEqual(sum(len(p["text"]) for p in answer["parts"]), max_chars)
                self.assertEqual(shown, list(range(shown[0], shown[-1] + 1)))
                self.assertEqual((answer["cut_before"], answer["cut_after"]), (cut_before, cut_after))
                self.assertEqual(shown[0] > section[0], cut_before)
                self.assertEqual(shown[-1] < section[-1], cut_after)

    # GH-337 AC-8
    def test_a_passage_longer_than_max_chars_is_returned_whole_and_alone(self):
        paper = self.paper(f"## Long\n\n{_paragraphs('long', 3)}")
        for asked, cuts in ((0, (False, True)), (1, (True, True)), (len(paper.chunks) - 1, (True, False))):
            with self.subTest(chunk=asked):
                answer = paper.read(asked, max_chars=1)

                self.assertEqual([p["text"] for p in answer["parts"]], [paper.chunks[asked]["text"]])
                self.assertEqual((answer["cut_before"], answer["cut_after"]), cuts)

    # GH-337 AC-9
    def test_text_shared_by_overlapping_chunks_appears_once(self):
        paper = self.paper(f"## Long\n\n{_sentences('flow', 30)}", overlap_chars=80)
        self.assertTrue(
            any(b["start_char"] < a["end_char"] for a, b in zip(paper.chunks, paper.chunks[1:]))
        )
        for asked in (0, len(paper.chunks) // 2, len(paper.chunks) - 1):
            with self.subTest(chunk=asked):
                answer = paper.read(asked)

                self.assert_parts_address_the_text(paper, answer)
                self.assertEqual(_joined(answer).count("flow sentence 7 is here."), 1)
                self.assertEqual(
                    "".join(_joined(answer).split()), "".join(paper.text.split())
                )

    # GH-337 AC-10
    def test_hash_lines_in_a_code_block_across_chunks_are_not_headings(self):
        code = "\n\n".join(f"# comment {n}\n{_sentences(f'code{n}', 5)}" for n in range(4))
        paper = self.paper(
            f"## Setup\n\n{_paragraphs('setup', 1)}\n\n```\n{code}\n```\n\n{_paragraphs('tail', 1)}"
            f"\n\n## Next\n\n{_paragraphs('next', 1)}"
        )
        self.assertGreater(sum("# comment" in c["text"] for c in paper.chunks), 1)

        answer = paper.read(paper.index_of("comment 2"))

        for expected in ("## Setup", "comment 0", "comment 3", "tail0"):
            self.assertIn(expected, _joined(answer))
        self.assertNotIn("## Next", _joined(answer))

    # GH-337 AC-11
    def test_every_section_the_passage_has_text_from_is_complete(self):
        paper = self.paper(
            "# Title line\n\n## Aims\n\nShort aim.\n\n## Methods\n\n"
            f"{_paragraphs('method', 3)}\n\n## Results\n\n{_paragraphs('results', 2)}",
            chunk_chars=300,
        )
        self.assertIn("# Title line", paper.chunks[0]["text"])
        self.assertIn("method0", paper.chunks[0]["text"])

        answer = paper.read(0)

        self.assertIn("# Title line", answer["parts"][0]["text"])
        self.assertIn("Short aim.", _joined(answer))
        self.assertIn("method2", _joined(answer))
        self.assertNotIn("## Results", _joined(answer))

    # GH-337 AC-11
    def test_a_passage_with_an_intro_and_its_first_subsection_returns_the_outer_section(self):
        paper = self.paper(
            f"## Methods\n\nShort intro.\n\n### First\n\n{_paragraphs('first', 2)}\n\n### Second\n\n"
            f"{_paragraphs('second', 2)}\n\n## Results\n\n{_paragraphs('results', 1)}",
            chunk_chars=300,
        )
        self.assertIn("Short intro.", paper.chunks[0]["text"])
        self.assertIn("first0", paper.chunks[0]["text"])

        answer = _joined(paper.read(0))

        self.assertIn("second1", answer)
        self.assertNotIn("## Results", answer)

    # GH-337 AC-11
    def test_a_heading_alone_in_its_chunk_returns_its_section(self):
        long_sentence = "This paragraph " + "goes on and on " * 20 + "until it ends."
        paper = self.paper(f"## Alone\n\n{long_sentence}\n\n## Next\n\nOther text that follows here.")
        self.assertEqual(paper.chunks[0]["text"], "## Alone")

        answer = paper.read(0)

        self.assertEqual(answer["section_basis"], "heading")
        self.assertIn("until it ends.", _joined(answer))
        self.assertNotIn("## Next", _joined(answer))

    # GH-337 AC-12
    def test_a_role_change_without_a_heading_stays_in_the_section(self):
        entries = "\n\n".join(
            f"Author, A. (20{n:02}). An invented work number {n}. Journal of Examples, 1(2), 3-9."
            for n in range(12)
        )
        paper = self.paper(f"## Discussion\n\n{_paragraphs('talk', 10)}\n\n{entries}")

        answer = paper.read(paper.index_of("talk9"))

        self.assertIn("work number 11", _joined(answer))
        self.assertEqual({p["section_role"] for p in answer["parts"]}, {"body", "references"})
        for part in answer["parts"]:
            self.assertEqual(
                part["section_role"], paper.chunks[part["source_locator"]["chunk_index"]]["section_role"]
            )

    # GH-337 AC-13
    def test_a_paper_without_headings_returns_neighbouring_text(self):
        marked = "\n\n".join(f"## Page {n}\n\n{_paragraphs(f'page{n}x', 2)}" for n in range(1, 4))
        for name, text in (("plain", _paragraphs("plain", 6)), ("page markers", marked)):
            with self.subTest(text=name):
                paper = self.paper(text)
                whole = paper.read(2)
                cut = paper.read(2, max_chars=400)

                self.assertEqual(whole["section_basis"], "neighbouring_text")
                self.assertEqual("".join(_joined(whole).split()), "".join(text.split()))
                self.assertEqual((whole["cut_before"], whole["cut_after"]), (False, False))
                self.assertEqual((cut["cut_before"], cut["cut_after"]), (True, True))
                self.assertLessEqual(sum(len(p["text"]) for p in cut["parts"]), 400)
        headed = self.paper(METHODS)
        self.assertEqual(headed.read(headed.index_of("sampling0"))["section_basis"], "heading")

    # GH-337 AC-14
    def test_a_passage_before_the_first_heading_stops_at_that_heading(self):
        paper = self.paper(f"{_paragraphs('early', 3)}\n\n## First\n\n{_paragraphs('later', 2)}")

        answer = paper.read(0)

        self.assertEqual(answer["section_basis"], "neighbouring_text")
        self.assertIn("early2", _joined(answer))
        self.assertNotIn("## First", _joined(answer))
        self.assertNotIn("later", _joined(answer))
        self.assertFalse(answer["cut_after"])

    def _old_index(self, paper: _Paper) -> Path:
        old = paper.db.with_name("old.sqlite")
        shutil.copy(paper.db, old)
        with closing(sqlite3.connect(old)) as con:
            for column in ("page_start", "page_end", "heading_path", "section_role", "section_confidence"):
                con.execute(f"ALTER TABLE chunks DROP COLUMN {column}")
            con.execute("DROP TABLE pages")
            con.commit()
        return old

    # GH-337 AC-15
    def test_an_older_index_gives_the_same_texts_and_offsets_and_is_not_changed(self):
        paper = self.paper(METHODS, pages=4)
        old = self._old_index(paper)
        before = old.read_bytes()
        for chunk in paper.chunks:
            with self.subTest(chunk=chunk["chunk_index"]):
                options = {"attachment_key": "ATTACH1", "chunk_index": chunk["chunk_index"], "max_chars": 12_000}
                current, older = get_section(paper.db, **options), get_section(old, **options)

                self.assertEqual(
                    [(p.text, p.start_char, p.end_char) for p in older.parts],
                    [(p.text, p.start_char, p.end_char) for p in current.parts],
                )
                for part in map(asdict, older.parts):
                    self.assertEqual(
                        (part["page_start"], part["page_end"], part["section_role"]), (None, None, "")
                    )
        self.assertEqual(old.read_bytes(), before)

    # GH-337 AC-15
    def test_a_hash_sign_in_the_middle_of_a_line_starts_no_section(self):
        # The sentence split leaves a chunk that begins with "# " though the line does not.
        line = f"{_sentences('lead', 6)} # Not a heading, only a sign. {_sentences('rest', 6)}"
        text = f"## Real\n\n{line}\n\n## Next\n\nOther text that follows here."
        for pages in (0, 2):
            with self.subTest(pages=pages):
                paper = self.paper(text, pages=pages, chunk_chars=160)
                asked = next(c["chunk_index"] for c in paper.chunks if c["text"].startswith("# Not"))

                answer = paper.read(asked)

                self.assertIn("## Real", _joined(answer))
                self.assertIn("rest sentence 5", _joined(answer))
                self.assertNotIn("## Next", _joined(answer))
        older = get_section(self._old_index(paper), attachment_key="ATTACH1", chunk_index=asked, max_chars=12_000)
        self.assertTrue(older.parts[0].text.startswith("# Not"))

    # GH-337 AC-16
    def test_wrong_inputs_return_an_error_code_and_no_content(self):
        paper = self.paper("## Private\n\nStored text that no error may repeat.")
        good = {"attachment_key": "ATTACH1", "chunk_index": 0}
        cases = [
            ({"chunk_index": None}, "invalid_chunk_index", "between 0 and 100000"),
            ({"chunk_index": "0"}, "invalid_chunk_index", "between 0 and 100000"),
            ({"chunk_index": 1.5}, "invalid_chunk_index", "between 0 and 100000"),
            ({"chunk_index": -1}, "invalid_chunk_index", "between 0 and 100000"),
            ({"chunk_index": 100_001}, "invalid_chunk_index", "between 0 and 100000"),
            ({"max_chars": 0}, "invalid_max_chars", "between 1 and 12000"),
            ({"max_chars": 12_001}, "invalid_max_chars", "between 1 and 12000"),
            ({"attachment_key": "../x"}, "invalid_attachment_key", ""),
            ({"chunk_sha256": ""}, "invalid_chunk_sha256", ""),
            ({"attachment_key": "MISSING1"}, "attachment_not_found", ""),
            ({"chunk_index": 99}, "chunk_not_found", ""),
        ]
        errors = []
        for arguments, code, detail in cases:
            with self.subTest(arguments=arguments):
                result = paper.call("get_section", {**good, **arguments})
                self.assertTrue(result.is_error)
                self.assertIsNone(result.structured_content)
                self.assertIn(f"{code}: ", result.content[0].text)
                self.assertIn(detail, result.content[0].text)
                errors.append(result.content[0].text)
        missing = paper.call("get_section", {"attachment_key": "ATTACH1"})
        self.assertTrue(missing.is_error)
        self.assertIn("chunk_index", missing.content[0].text)
        self.assertNotIn("invalid_", missing.content[0].text)
        for message in [*errors, missing.content[0].text]:
            self.assertNotIn("Stored text", message)
            self.assertNotIn(str(self.root), message)

    # GH-337 AC-17
    def test_a_replaced_passage_is_stale_and_no_hash_is_unverified(self):
        paper = self.paper(METHODS)
        arguments = {"attachment_key": "ATTACH1", "chunk_index": 0, "chunk_sha256": "0" * 64}

        stale = paper.call("get_section", arguments)
        sibling = paper.call("get_fulltext_chunk", arguments)

        self.assertTrue(stale.is_error)
        self.assertIsNone(stale.structured_content)
        self.assertIn("stale_locator: ", stale.content[0].text)
        self.assertEqual(
            stale.content[0].text.replace("get_section", "get_fulltext_chunk"), sibling.content[0].text
        )
        self.assertTrue(paper.read(0)["parts"])

    # GH-337 AC-18
    def test_hostile_text_arrives_literally_and_marked_untrusted(self):
        hostile = (
            "<b>a</b> & \\*b* `c` [d](e)\n# second line heading\n\n" + "w" * 500 + "\n\nGröße 研究方法 "
            "www.example.com @no--such--user $(ls)"
        )
        paper = self.paper(f"## Hostile\n\n{hostile}", chunk_chars=1500)

        answer = paper.read(0)

        self.assertEqual(_joined(answer), paper.text)
        self.assertEqual(answer["provenance"]["content_trust"], "untrusted_source")
        serialized = json.dumps(answer)
        for absent in ("source_path", "markdown_path", "invented.md", "invented.pdf"):
            self.assertNotIn(absent, serialized)

    # GH-337 AC-19
    def test_guidance_says_when_and_how_to_use_the_tool(self):
        description = self.paper(METHODS).tool("get_section").description
        for phrase in (
            "chunk_index and chunk_sha256", "parts", "section_basis", "cut_before", "cut_after",
            "get_fulltext_chunk", "exceptions",
        ):
            self.assertIn(phrase, description)
        self.assertLessEqual(len(description), MCP_TEXT_LIMIT_CHARS)
        names = ("enable_retry_timeout", "enable_bibtex", "enable_zotero_launch", "enable_annotations")
        for values in itertools.product((False, True), repeat=len(names)):
            flags = dict(zip(names, values))
            instructions = build_mcp_instructions(**flags)
            citing = guide_response("citing", **flags)["text"]
            for text in (instructions, citing):
                self.assertIn("get_section", text)
                self.assertIn("exceptions", text)
                self.assertLessEqual(len(text), MCP_TEXT_LIMIT_CHARS)

    # GH-337 AC-20
    def test_a_search_hit_leads_to_its_section_and_every_part_back_to_its_chunk(self):
        paper = self.paper(METHODS)
        hit = paper.call("search_fulltext", {"query": "sampling1"}).structured_content["results"][0]
        locator = hit["source_locator"]

        answer = paper.read(locator["chunk_index"], chunk_sha256=locator["chunk_sha256"])

        self.assertIn("sampling1", next(p["text"] for p in answer["parts"] if p["is_passage"]))
        for part in answer["parts"]:
            chunk = paper.call(
                "get_fulltext_chunk",
                {
                    "attachment_key": "ATTACH1",
                    "chunk_index": part["source_locator"]["chunk_index"],
                    "chunk_sha256": part["source_locator"]["chunk_sha256"],
                },
            )
            self.assertFalse(chunk.is_error)
            self.assertIn(part["text"], chunk.structured_content["text"])

    # GH-337 AC-2
    def test_an_image_link_cut_by_a_section_boundary_is_not_listed(self):
        paper = self.paper(
            "## Short\n\n![alt](images/whole.png) and ![cut\n## Long\n](images/cut.png)\n\n"
            f"{_paragraphs('long', 2)}",
            chunk_chars=300,
        )
        answer = paper.read(len(paper.chunks) - 1)

        self.assertEqual([link for p in answer["parts"] for link in p["image_links"]], [])

    # GH-337 AC-21
    def test_the_documented_sample_answer_has_the_shape_of_a_real_one(self):
        document = (DOCS / "mcp-tools.md").read_text(encoding="utf-8")
        sample = json.loads(re.search(r"```json\n(\{.*?\"section_basis\".*?\n\})\n```", document, re.S)[1])
        paper = self.paper(METHODS, pages=3)

        def shape(value: object) -> object:
            if isinstance(value, dict):
                return {key: shape(item) for key, item in value.items()}
            if isinstance(value, list):
                return [shape(item) for item in value[:1]]
            return type(value).__name__

        self.assertEqual(shape(sample), shape(paper.read(paper.index_of("sampling0"))))


if __name__ == "__main__":
    unittest.main()
