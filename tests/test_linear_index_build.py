"""The index build grows in proportion to text length, and stores what it stored before.

Two kinds of test. The growth check times one step on a generated text at several sizes, in CPU
time, and compares the time per character. The comparison tests run the chunking path a second time
with verbatim copies of the replaced code (the ``old_*`` definitions below) and expect the same
chunks and rows.
"""

from __future__ import annotations

import bisect
import contextlib
import json
import random
import re
import sqlite3
import tempfile
import time
import unittest
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from unittest.mock import patch

from zotero_pdf_text import _extract_markdown, fts, sections
from zotero_pdf_text.pages import PageMap
from zotero_pdf_text.sections import Heading, Region

FIXTURES = Path(__file__).parent / "fixtures"
DEFAULTS = (fts.DEFAULT_CHUNK_CHARS, fts.DEFAULT_OVERLAP_CHARS)


# --- The code as it was before GH-336 -----------------------------------------------------------

OLD_INLINE_AUTHOR_RE = re.compile(
    rf"(?<=[.)\]]) (?=[{sections._UPPER}][\w'’\-]+(?: [\w'’\-]+)?,\s*[{sections._UPPER}]\s?\."
    rf"|[{sections._UPPER}][\w'’\-]+ [{sections._UPPER}]{{1,3}}\.?(?:,| and | & )"
    rf"|(?:[{sections._UPPER}]\.\s*-?)+\s?[{sections._UPPER}][\w'’\-]+)"
)


def old_run_on_entries(paragraph: str) -> int:
    text = re.sub(r"<[^>]*>", "", paragraph).strip()
    starts = [0] + [m.start() + 1 for m in OLD_INLINE_AUTHOR_RE.finditer(text)]
    pieces = [text[a:b] for a, b in zip(starts, starts[1:] + [len(text)])]
    entries = sum(
        1 for piece in pieces
        if len(piece) <= sections.MAX_ENTRY_CHARS and sections._YEAR_RE.search(piece)
        and (sections._PAGE_RANGE_RE.search(piece) or sections._DOI_RE.search(piece))
    )
    return entries if entries >= 3 and len(text) <= 600 * entries else 0


def old_with_entry_runs(text: str, regions: list[Region]) -> list[Region]:
    length = len(text)
    bounds = [r.start for r in regions[1:]] + [length]
    found: list[tuple[Region, int]] = []
    candidates: list[tuple[Region, int]] = []
    for i, (region, end) in enumerate(zip(regions, bounds)):
        if region.role not in ("body", "appendix"):
            continue
        before_list = i + 1 < len(regions) and regions[i + 1].role == "references" and regions[i + 1].confidence == "high"
        late = end > length * sections.UNHEADED_START_FRACTION
        if not late and not before_list:
            continue
        # Early in a document only a run next to the heading counts, so only the end is scanned.
        scan_start = region.start if late else max(region.start, end - sections.ADJACENT_SCAN_CHARS)
        for run_start, run_end, entries, considered, cited in sections._entry_runs(text, scan_start, end):
            if entries < considered * sections.CONTINUATION_ENTRY_SHARE or cited * 2 < entries:
                continue
            gap = len(text[run_end:end].strip())
            if before_list and entries >= sections.MIN_ADJACENT_ENTRIES and gap <= sections.MAX_ADJACENT_GAP_CHARS:
                # The run joins the headed list and takes its confidence.
                found.append((Region(run_start, "references", "high"), end))
            elif run_start < length * sections.UNHEADED_START_FRACTION:
                continue
            elif entries >= sections.MIN_UNHEADED_ENTRIES:
                found.append((Region(run_start, "references", "medium"), run_end))
            elif entries >= sections.MIN_UNHEADED_CANDIDATE and region.role == "body":
                candidates.append((Region(run_start, "body", "low"), run_end))
    if not found and not any(r.role == "references" for r in regions):
        found = candidates
    return sections._merge_regions(sections._overlay(regions, found, length))


def old_region_at(regions: list[Region], offset: int) -> Region:
    current = regions[0]
    for region in regions:
        if region.start > offset:
            break
        current = region
    return current


def old_chunk_document(text: str, chunk_chars: int, overlap_chars: int) -> Iterable[fts.ChunkTuple]:
    fts._validate_chunking(chunk_chars, overlap_chars)
    if not text:
        return
    chunk_index = 0
    spans, headings, regions = fts._sections(text, max(chunk_chars // fts.MIN_SECTION_CHARS_FRACTION, 1))
    for sec_start, sec_end in spans:
        for start, end in fts._pack_section(text, sec_start, sec_end, chunk_chars, overlap_chars):
            raw = text[start:end]
            chunk = raw.strip()
            heading_path = fts._heading_path_at(headings, start, end)  # type: ignore[call-arg, arg-type]
            if chunk:
                lead = len(raw) - len(raw.lstrip())
                region = fts.region_at(regions, start + lead)
                yield (
                    chunk_index, start + lead, start + lead + len(chunk), chunk, heading_path,
                    region.role, region.confidence,
                )
                chunk_index += 1


def old_sections(text: str, min_chars: int) -> tuple[list[tuple[int, int]], list[tuple[int, str, bool]], list[Region]]:
    fences = [m.start() for m in fts._FENCE_RE.finditer(text)]
    starts: list[tuple[int, str]] = [(0, "")]
    found: list[Heading] = []
    stack: list[tuple[int, str]] = []
    for heading_start, line, level, raw_title in fts._heading_lines(text):
        # A "#" line inside a code fence (an odd number of fence lines before it) is code.
        if bisect.bisect_left(fences, heading_start) % 2 or fts._FALLBACK_PAGE_MARKER_RE.fullmatch(line):
            continue
        title = raw_title.replace("**", "").replace("__", "").strip()
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, title))
        path = " > ".join(name for _level, name in stack if name)
        starts.append((heading_start, path[:fts.MAX_HEADING_PATH_CHARS]))
        found.append(Heading(heading_start, level, title))
    regions = fts.classify_regions(text, found)
    role_starts = {region.start for region in regions}
    heading_starts = {start for start, _path in starts}
    for boundary in sorted(role_starts - heading_starts):
        index = bisect.bisect_right([start for start, _path in starts], boundary)
        starts.insert(index, (boundary, starts[index - 1][1]))
    bounds = [start for start, _path in starts] + [len(text)]
    headings = [
        (start, path, fts._has_body(text, start, bounds[i + 1], heading=start in heading_starts and i > 0))
        for i, (start, path) in enumerate(starts)
    ]
    spans: list[tuple[int, int]] = []
    pending_start: int | None = None
    for i, (start, _path) in enumerate(starts):
        end = bounds[i + 1]
        if end <= start:
            continue
        merged_start = start if pending_start is None else pending_start
        if len(text[merged_start:end].strip()) < min_chars and i + 1 < len(starts) and end not in role_starts:
            pending_start = merged_start
            continue
        spans.append((merged_start, end))
        pending_start = None
    return spans, headings, regions


def old_heading_path_at(headings: list[tuple[int, str, bool]], start: int, end: int) -> str:
    starts = [heading_start for heading_start, _path, _body in headings]
    index = max(bisect.bisect_right(starts, start) - 1, 0)
    for heading_start, path, has_body in headings[index:]:
        if heading_start >= end:
            break
        if has_body:
            return path
    return headings[index][1]


def old_pack_section(
    text: str, start: int, end: int, chunk_chars: int, overlap_chars: int
) -> Iterable[tuple[int, int]]:
    breaks = [m.end() for m in fts._PARAGRAPH_BREAK_RE.finditer(text, start, end)]
    current_start: int | None = None
    current_end = start
    for p_start, p_end in zip([start] + breaks, breaks + [end]):
        if current_start is not None and len(text[current_start:p_end].strip()) <= chunk_chars:
            current_end = p_end
            continue
        if current_start is not None:
            yield current_start, current_end
            current_start = None
        if len(text[p_start:p_end].strip()) <= chunk_chars:
            current_start, current_end = p_start, p_end
        else:
            yield from fts._split_long(text, p_start, p_end, chunk_chars, overlap_chars)
    if current_start is not None:
        yield current_start, current_end


def old_split_long(
    text: str, start: int, end: int, chunk_chars: int, overlap_chars: int
) -> Iterable[tuple[int, int]]:
    sentence_starts = [m.end() for m in fts._SENTENCE_END_RE.finditer(text, start, end) if m.end() < end]
    pos = previous_cut = start
    while pos < end:
        limit = pos + chunk_chars
        if limit >= end:
            yield pos, end
            return
        # Past the previous cut, so an overlapping piece never ends where the one before it did.
        fitting = [s for s in sentence_starts if max(pos, previous_cut) < s <= limit]
        word_safe = True
        if fitting:
            cut = fitting[-1]
        else:
            space = fts._LAST_SPACE_RE.search(text, max(pos, previous_cut) + 1, limit + 1)
            cut = space.end() if space else limit
            word_safe = space is not None
        previous_cut = cut
        yield pos, cut
        if not word_safe:
            # A mid-word cut keeps character overlap, so the split token is whole in one chunk.
            pos = max(cut - overlap_chars, pos + 1)
            continue
        # Restart at the earliest sentence start within the overlap window, else exactly at cut.
        overlap = [s for s in sentence_starts if max(cut - overlap_chars, pos + 1) <= s < cut]
        pos = overlap[0] if overlap else cut


def old_fts_body_text(text: str, start: int, spans: list[tuple[int, int]]) -> str:
    end = start + len(text)
    chars = list(text)
    for span_start, span_end in spans:
        lo, hi = max(span_start, start), min(span_end, end)
        if lo < hi:
            chars[lo - start : hi - start] = " " * (hi - lo)
    return "".join(chars)


def old_page_range(page_map: PageMap, start_char: int, end_char: int) -> tuple[int, int] | None:
    if not page_map or end_char <= start_char:
        return None
    starts = [start for _page, start, _end in page_map]
    first = max(bisect.bisect_right(starts, start_char) - 1, 0)
    last = max(bisect.bisect_right(starts, end_char - 1) - 1, 0)
    return page_map[first][0], page_map[last][0]


# Each replaced step, with the attributes that put its old code back. The old heading lookup and
# chunk_document go together: the new chunk_document passes the lookup another argument.
OLD_STEPS: dict[str, list[tuple[object, str, object]]] = {
    "sections": [(fts, "_sections", old_sections)],
    "heading path": [(fts, "_heading_path_at", old_heading_path_at), (fts, "chunk_document", old_chunk_document)],
    "paragraph packing": [(fts, "_pack_section", old_pack_section)],
    "sentence splitting": [(fts, "_split_long", old_split_long)],
    "region lookup": [(fts, "region_at", old_region_at)],
    "run-on entries": [(sections, "_run_on_entries", old_run_on_entries)],
    "entry runs": [(sections, "_with_entry_runs", old_with_entry_runs)],
    "page lookup": [(fts, "page_range", old_page_range)],
    "image blanking": [(fts, "fts_body_text", old_fts_body_text)],
}


@contextlib.contextmanager
def old_code(*steps: str) -> Iterator[None]:
    """Run with the old code of the named steps in place, or of every step when none is named."""
    with contextlib.ExitStack() as stack:
        for step in steps or tuple(OLD_STEPS):
            for module, name, old in OLD_STEPS[step]:
                stack.enter_context(patch.object(module, name, old))
        yield


# --- Generated texts ----------------------------------------------------------------------------


def repeated(unit: str, size: int) -> str:
    return unit * (size // len(unit) + 1)


ENTRY = "[1] Doe, J. (2001). A study of invented things. Journal of Examples, 4, 10-19."
SHORT_LINES = "ab cd\n"
HEADINGS_WITH_TEXT = "## Part\n\nSome text here.\n\n"
BARE_HEADINGS = "## Part\n"

TEXTS: dict[str, Callable[[int], str]] = {
    "short lines": lambda n: repeated(SHORT_LINES, n),
    "blank lines": lambda n: "First.\n" + repeated("\n \n", n) + "Last.",
    "headings with text": lambda n: repeated(HEADINGS_WITH_TEXT, n),
    "bare headings": lambda n: repeated(BARE_HEADINGS, n),
    "short paragraphs": lambda n: repeated("Word.\n\n", n),
    "sentences in one paragraph": lambda n: repeated("Ab cd. ", n),
    "role changes": lambda n: repeated("# Appendix\nx\n\n# Introduction\ny\n\n", n),
    "entries under a reference heading": lambda n: "# Text\n\nBody.\n\n# References\n\n" + repeated(ENTRY + "\n\n", n),
    # Each entry is a run of its own: three short paragraphs end it. The non-BMP letter makes a
    # copy of the text cost what a copy of any non-ASCII paper costs.
    "separate groups of entries": lambda n: "𝑥\n\n" + repeated(ENTRY + "\n\nx\n\ny\n\nz\n\n", n),
    "long paragraph, then headings": lambda n: "# Top\n\n" + repeated("word ", n // 2) + "\n\n"
    + repeated(BARE_HEADINGS, n // 2),
    "long heading line, then headings": lambda n: "# " + "𝑥" * (n // 2) + "\n\n" + repeated("## a\nb\n\n", n // 2),
    # Each group is an unheaded candidate list: two role boundaries that are not at a heading.
    "bare headings, then groups of entries": lambda n: repeated(BARE_HEADINGS, n // 2)
    + repeated("[1] Doe, J. (2001). Ab, cd ef.\n\n" * 5 + "x\n\ny\n\nz\n\n", n // 2),
    "initials under a reference heading": lambda n: "# References\n\n" + repeated("A. ", n) + "\n\n## a\nb\n",
    "open angle brackets under a reference heading": lambda n: "# References\n\n" + repeated("<x ", n)
    + "\n\n## a\nb\n",
    "run-on entries under a reference heading": lambda n: "# References\n\n"
    + repeated("Doe, J. (2001). Things. J, 1-2. ", n // 2) + "\n\n" + repeated(BARE_HEADINGS, n // 2),
}

SIZES = (25_000, 75_000, 200_000)
# Sizes that differ from SIZES: larger where the old step's growth only shows late, smaller where
# the old code would take very long.
OTHER_SIZES: dict[str, tuple[int, int, int]] = {
    "blank lines": (8_000, 24_000, 128_000),
    "role changes": (25_000, 75_000, 250_000),
    "initials under a reference heading": (2_000, 6_000, 20_000),
    "open angle brackets under a reference heading": (8_000, 24_000, 64_000),
    "bare headings": (25_000, 100_000, 800_000),
    "bare headings, then groups of entries": (25_000, 100_000, 600_000),
    "long heading line, then headings": (25_000, 100_000, 1_600_000),
    "sentences in one paragraph": (25_000, 75_000, 250_000),
    "separate groups of entries": (25_000, 100_000, 400_000),
}


def sizes_of(name: str) -> tuple[int, int, int]:
    return OTHER_SIZES.get(name, SIZES)


# --- The steps that are timed -------------------------------------------------------------------

# Each takes a generated text and a folder and returns the call to time.
Prepare = Callable[[str, Path], Callable[[], object]]


def chunking(text: str, _folder: Path) -> Callable[[], object]:
    return lambda: list(fts.chunk_document(text, *DEFAULTS))


def role_detection(text: str, _folder: Path) -> Callable[[], object]:
    headings = [Heading(start, level, title) for start, _line, level, title in fts._heading_lines(text)]
    return lambda: sections.classify_regions(text, headings)


def record(text: str, key: str = "AAAAAAAA", page_map: list[list[int]] | None = None) -> dict[str, object]:
    return {
        "zotero_parent_key": "PPPPPPPP",
        "zotero_attachment_key": key,
        "title": "T",
        "creators": "C",
        "year": "2020",
        "citation_key": "k",
        "markdown_sha256": "0" * 64,
        "extraction_tool": "pymupdf4llm.to_markdown",
        "char_count": len(text),
        "page_count": "1",
        "text": text,
        "page_map": page_map,
    }


def pages_of(text: str, page_chars: int) -> list[list[int]]:
    starts = range(0, len(text), page_chars)
    return [[page, start, min(start + page_chars, len(text))] for page, start in enumerate(starts, 1)]


def index_build(page_chars: int | None = None) -> Prepare:
    def prepare(text: str, folder: Path) -> Callable[[], object]:
        jsonl = folder / f"{len(text)}.jsonl"
        page_map = pages_of(text, page_chars) if page_chars else None
        jsonl.write_text(json.dumps(record(text, page_map=page_map)) + "\n", encoding="utf-8")
        return lambda: fts.build_fts_index(jsonl, folder / "index.sqlite")

    return prepare


def page_lookup(text: str, _folder: Path) -> Callable[[], object]:
    page_map = [(page, start, end) for page, start, end in pages_of(text, 20)]
    chunks = [(chunk[1], chunk[2]) for chunk in fts.chunk_document(text, *DEFAULTS)]
    return lambda: [fts.page_range(page_map, start, end) for start, end in chunks]


def image_blanking(text: str, _folder: Path) -> Callable[[], object]:
    spans = fts.image_markup_spans(text)
    chunks = [(chunk[3], chunk[1]) for chunk in fts.chunk_document(text, *DEFAULTS)]
    return lambda: [fts.fts_body_text(chunk, start, spans) for chunk, start in chunks]


# --- The growth check ---------------------------------------------------------------------------

# Time per character at a larger size may be at most this many times that at the smallest one.
MAX_GROWTH = 3.0
# Each timing repeats the call until this much CPU time has passed, so that a coarse process clock
# (about 16 ms on Windows) and the fixed cost of one call do not decide the result.
MIN_TIMED_SECONDS = 0.05
TIMINGS = 3


def cpu_seconds(call: Callable[[], object]) -> float:
    """CPU time of one call, best of TIMINGS; waiting for a busy machine does not count."""
    best = float("inf")
    for _ in range(TIMINGS):
        calls = 0
        start = time.process_time()
        while True:
            call()
            calls += 1
            elapsed = time.process_time() - start
            if elapsed >= MIN_TIMED_SECONDS:
                break
        best = min(best, elapsed / calls)
        # A call this long is measured well enough; repeating it only slows the tests down.
        if elapsed >= 1.0:
            break
    return best


def growth(make_text: Callable[[int], str], sizes: tuple[int, ...], prepare: Prepare) -> float:
    """The largest ratio of time per character at a larger size to that at the smallest size."""
    per_char = []
    with tempfile.TemporaryDirectory() as tmp:
        for size in sizes:
            text = make_text(size)
            per_char.append(cpu_seconds(prepare(text, Path(tmp))) / len(text))
    return max(per_char[1:]) / per_char[0]


class GrowthTests(unittest.TestCase):
    def assert_linear(self, names: Iterable[str], prepare: Prepare) -> None:
        for name in names:
            with self.subTest(text=name):
                self.assertLessEqual(growth(TEXTS[name], sizes_of(name), prepare), MAX_GROWTH)

    # GH-336 AC-1
    def test_chunking_grows_in_proportion_to_text_length(self):
        self.assert_linear(
            [
                "short lines", "blank lines", "headings with text", "bare headings", "short paragraphs",
                "sentences in one paragraph", "role changes", "bare headings, then groups of entries",
            ],
            chunking,
        )

    # GH-336 AC-2
    def test_role_detection_grows_in_proportion_to_text_length(self):
        self.assert_linear(
            ["headings with text", "short lines", "entries under a reference heading", "separate groups of entries"],
            role_detection,
        )

    # GH-336 AC-4
    def test_long_paragraphs_and_heading_lines_grow_in_proportion_to_text_length(self):
        names = [
            "long paragraph, then headings", "long heading line, then headings", "initials under a reference heading",
            "open angle brackets under a reference heading", "run-on entries under a reference heading",
        ]
        self.assert_linear(names, chunking)
        self.assert_linear(names, role_detection)

    # GH-336 AC-3
    def test_index_build_grows_in_proportion_to_text_length(self):
        cases = {
            "short lines": (TEXTS["short lines"], index_build()),
            "headings": (TEXTS["headings with text"], index_build()),
            "pages": (TEXTS["short lines"], index_build(page_chars=200)),
            "images": (lambda n: repeated("![x](a.png)\n", n), index_build()),
        }
        for name, (make_text, prepare) in cases.items():
            with self.subTest(text=name):
                self.assertLessEqual(growth(make_text, SIZES, prepare), MAX_GROWTH)

    # GH-336 AC-13
    def test_page_lookup_grows_in_proportion_to_text_length(self):
        self.assertLessEqual(growth(TEXTS["short lines"], SIZES, page_lookup), MAX_GROWTH)

    # GH-336 AC-13
    def test_image_blanking_grows_in_proportion_to_text_length(self):
        self.assertLessEqual(growth(IMAGES, SIZES, image_blanking), MAX_GROWTH)

    # GH-336 AC-5
    def test_growth_check_fails_on_the_old_code_of_each_slow_step(self):
        cases = [
            ("sections", "bare headings, then groups of entries", chunking),
            ("sections", "long heading line, then headings", chunking),
            ("heading path", "bare headings", chunking),
            ("paragraph packing", "blank lines", chunking),
            ("sentence splitting", "sentences in one paragraph", chunking),
            ("region lookup", "role changes", chunking),
            ("run-on entries", "initials under a reference heading", role_detection),
            ("run-on entries", "open angle brackets under a reference heading", role_detection),
            ("entry runs", "separate groups of entries", role_detection),
        ]
        for step, name, prepare in cases:
            with self.subTest(step=step, text=name), old_code(step):
                self.assertGreater(growth(TEXTS[name], sizes_of(name), prepare), MAX_GROWTH)
        alone = [("page lookup", TEXTS["short lines"], page_lookup), ("image blanking", IMAGES, image_blanking)]
        for step, make_text, prepare in alone:
            with self.subTest(step=step), old_code(step):
                self.assertGreater(growth(make_text, SIZES, prepare), MAX_GROWTH)


def IMAGES(size: int) -> str:
    return repeated("![x](a.png)\n", size)


# --- The same results as before -----------------------------------------------------------------

FRAGMENTS = (
    "# Title", "## Introduction", "### Methods and **data**", "#### 2.1 Détails", "##### Fünf", "###### Six",
    "# Abstract", "# References", "## Literatur", "# Appendix A", "## Supplementary material", "## Page 3",
    "## " + "Long parent " * 40, "# ", "#  ", "```", "~~~", "", "", "", "   ", "\t", "\r", "\u00a0\u2028",
    ENTRY, "Smith AB, Jones C. Invented results. J Ex. 2004;3:1-9.", "- 12. Roe, R. (1999). Notes. doi:10.1234/abc",
    "B. Poe and C. Loe, Fictions, Example Press, 2010.", "Publisher, https://example.org/x",
    "A. B. Doe, Things, J. Ex. 1 (2002) 3-4. C.-D. Roe, More things, J. Ex. 2 (2003) 5-6. E. F. Poe, Others,"
    " J. Ex. 3 (2004) 7-8.",
    "Doe, J. (2001). One. J, 1-2. Roe, R. (2002). Two. J, 3-4. Poe, E. (2003). Three. <i>J</i>, 5-6. <open",
    "See above. A. B. C. D. and then. E.- F. G.H. Ij.", "![a figure](img/a.png)", "![x](<b c.png> \"t\")",
    "Text with ![two](a(1).png) images ![here](b.png).", "word " * 30, "Sentence one. Sentence two! Three? " * 8,
    "x" * 500, "supercalifragilistic" * 10, "Überprüfung der Maße — 漢字テキスト。 𝑥 = 1.", "<b> & \"quotes\" (a) [b]",
    "Ends with a quote.\" ", "Plain prose line that says something about nothing in particular.",
)


def generated_text(seed: int) -> str:
    rng = random.Random(seed)
    parts: list[str] = []
    for _ in range(rng.randrange(1, 60)):
        # Runs of one fragment make reference lists, blank stretches and heading runs.
        fragment = rng.choice(FRAGMENTS)
        parts += [fragment + rng.choice(("\n", "\n", "\n\n", " ", "\n \n"))] * rng.choice((1, 1, 1, 2, 4, 9))
    return "".join(parts)


def committed_texts(folder: Path) -> Iterator[tuple[str, str]]:
    for name in ("synthetic_corpus.json", "synthetic_passages_corpus.json"):
        for item in json.loads((FIXTURES / "retrieval" / name).read_text(encoding="utf-8")):
            yield f"{name} {item['zotero_attachment_key']}", item["text"]
    raw = folder / "raw.md"
    _extract_markdown.main([str(FIXTURES / "ocr_corpus" / "corpus.pdf"), str(raw)])
    yield "corpus.pdf", raw.read_text(encoding="utf-8")


class SameResultsTests(unittest.TestCase):
    def assert_same_chunks(self, label: str, text: str, sizes: tuple[int, int] = DEFAULTS) -> None:
        new = list(fts.chunk_document(text, *sizes))
        with old_code():
            old = list(fts.chunk_document(text, *sizes))
        # Chunks hold index, offsets, text, heading path, role and confidence; the hash follows.
        for new_chunk, old_chunk in zip(new, old):
            self.assertEqual(new_chunk, old_chunk, f"{label} at {sizes}")
            self.assertEqual(fts.chunk_sha256(new_chunk[3]), fts.chunk_sha256(old_chunk[3]))
        self.assertEqual(len(new), len(old), f"{label} at {sizes}")

    # GH-336 AC-6
    def test_committed_texts_chunk_as_before(self):
        with tempfile.TemporaryDirectory() as tmp:
            for label, text in committed_texts(Path(tmp)):
                with self.subTest(text=label):
                    self.assert_same_chunks(label, text)

    # GH-336 AC-7
    def test_generated_texts_chunk_as_before(self):
        for seed in range(600):
            text = generated_text(seed)
            for sizes in (DEFAULTS, (300, 60), (80, 0), (7, 3)):
                self.assert_same_chunks(f"seed {seed}", text, sizes)

    def test_edge_case_texts_chunk_as_before(self):
        # GH-336 AC-7
        for label, text in {
            "empty": "",
            "whitespace": " \n\n\t \n",
            "no headings": "One. Two.\n\nThree.",
            "heading at the start": "# Only",
            "generated at every size": "".join(generated_text(seed) for seed in range(40)),
            **{name: make(6_000) for name, make in TEXTS.items()},
        }.items():
            with self.subTest(text=label):
                self.assert_same_chunks(label, text)
                self.assert_same_chunks(label, text, (200, 0))

    # GH-336 AC-8
    def test_index_rows_are_as_before(self):
        records = []
        for seed in range(60):
            text = generated_text(seed) + "![a long alt text " + "x " * 900 + "](a.png)\n" + generated_text(seed + 1000)
            rng = random.Random(seed)
            cuts = sorted(rng.sample(range(1, len(text)), min(len(text) - 1, rng.randrange(1, 40))))
            bounds = [0, *cuts, len(text)]
            page_map = [[page, bounds[page - 1], bounds[page]] for page in range(1, len(bounds))]
            records.append(record(text, key=f"K{seed:07d}", page_map=page_map))

        def rows(database: Path) -> dict[str, list[tuple[object, ...]]]:
            with contextlib.closing(sqlite3.connect(database)) as con:
                return {
                    table: con.execute(f"SELECT rowid, * FROM {table} ORDER BY rowid").fetchall()
                    for table in ("chunks", "pages", "chunks_fts")
                }

        with tempfile.TemporaryDirectory() as tmp:
            jsonl = Path(tmp) / "records.jsonl"
            jsonl.write_text("".join(json.dumps(item) + "\n" for item in records), encoding="utf-8")
            fts.build_fts_index(jsonl, Path(tmp) / "new.sqlite")
            with old_code():
                fts.build_fts_index(jsonl, Path(tmp) / "old.sqlite")
            new, old = rows(Path(tmp) / "new.sqlite"), rows(Path(tmp) / "old.sqlite")
        for table in new:
            with self.subTest(table=table):
                self.assertEqual(new[table], old[table])
        self.assertTrue(any(row[7] is not None for row in new["chunks"]))

    # GH-336 AC-9
    def test_chunking_strategy_is_unchanged(self):
        self.assertEqual(fts.CHUNKING_STRATEGY, "structure-v2")


if __name__ == "__main__":
    unittest.main()
