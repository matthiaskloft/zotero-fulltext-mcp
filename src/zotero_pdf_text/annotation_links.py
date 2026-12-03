"""Link Zotero highlights to the index chunk that holds the highlighted passage.

Links are computed per request against the published index, never stored: a rebuild changes
chunk boundaries, and a stored link would then point at the wrong text. The search is limited to
the PDF page(s) Zotero records for the annotation, and compares a "skeleton" of both texts:
letters and digits only, case-folded and compatibility-decomposed, so whitespace, line-break
hyphens, punctuation, Markdown emphasis, ligatures and accents do not prevent a match. A link is
returned only when its place is certain; an unclear match is reported, without a chunk, because a
wrong link is worse than none.
"""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Iterable, Sequence

from .annotations import AnnotationRecord
from .fts import _image_references, _page_schema, chunk_sha256, connect_readonly
from .pages import _FALLBACK_PAGE_MARKER_RE

LINKABLE_TYPES = frozenset({"highlight", "underline"})

EXACT = "exact"
APPROXIMATE = "approximate"
AMBIGUOUS = "ambiguous"
NONE = "none"
UNAVAILABLE = "unavailable"
NOT_INDEXED = "not_indexed"

# A match is exact only where the source text has a word boundary on both sides. A match inside
# words still counts once (as approximate) for a skeleton at least this long; a shorter one
# ("art" in "part") is too likely to be chance.
SHORT_SKELETON_CHARS = 8
# Approximate matching compares the opening and closing stretch of a highlight. Each anchor must
# be long enough to be specific and must occur exactly once on the page.
ANCHOR_CHARS = 24
# An approximate match may span this much more or less text than the highlight itself.
APPROXIMATE_LENGTH_TOLERANCE = 0.2
# Used for the head check when a match runs past the end of the chosen chunk.
VERIFY_HEAD_CHARS = 16

# Inline HTML the converter leaves in Markdown (<br>, <sup>, <span ...>): tag names would
# otherwise enter the skeleton as letters the PDF never showed. Comments are found by
# _html_comment_spans: a lazy "<!--.*?-->" retries at every "<!--" and reads to the end each time.
_HTML_TAG_RE = re.compile(r"</?[A-Za-z][A-Za-z0-9]*(?:\s[^<>]*)?/?>")


@dataclass(frozen=True)
class ChunkLink:
    """Where a highlight's text was found in the index, or why no place is given.

    ``start_char``/``end_char`` address the record's stored text (like chunk offsets) and are
    set only when the match has one place; ``chunk_index``/``chunk_sha256`` are set for
    ``exact`` and ``approximate``.
    """

    status: str
    chunk_index: int | None = None
    chunk_sha256: str | None = None
    start_char: int | None = None
    end_char: int | None = None


@lru_cache(maxsize=4096)
def _fold(char: str) -> str:
    folded = unicodedata.normalize("NFKD", char.casefold())
    return "".join(part for part in folded if part.isalnum())


def skeleton(text: str, base: int = 0) -> tuple[str, list[int]]:
    """Letters and digits of ``text``, folded, with each one's offset (plus ``base``) in ``text``.

    Folding happens per source character, so an offset is always a position in ``text`` even
    where folding changes the length (a ligature becomes two letters, ``ß`` becomes ``ss``).
    """
    chars: list[str] = []
    offsets: list[int] = []
    for index, char in enumerate(text):
        if char.isascii():
            if char.isalnum():
                chars.append(char.lower())
                offsets.append(base + index)
            continue
        for part in _fold(char):
            chars.append(part)
            offsets.append(base + index)
    return "".join(chars), offsets


def _html_comment_spans(text: str) -> list[tuple[int, int]]:
    """Spans of ``<!-- ... -->`` comments, each ending at the first ``-->`` after its opening.

    A tag cannot contain ``<``, so no tag span crosses a comment's edge and blanking both lists
    gives what one combined pattern gave. Once no ``-->`` is left, no later comment can close.
    """
    spans: list[tuple[int, int]] = []
    pos = 0
    while (start := text.find("<!--", pos)) != -1:
        close = text.find("-->", start + 4)
        if close == -1:
            break
        spans.append((start, close + 3))
        pos = close + 3
    return spans


def searchable_text(text: str) -> str:
    """``text`` with images (alt text included), inline HTML tags and comments, and the fallback
    extractor's "## Page N" markers blanked, at unchanged offsets.

    None of these is text the PDF shows where Zotero takes a highlight's text from (alt text stays
    searchable in the index all the same).
    """
    spans = [(start, end) for start, _alt_end, end in _image_references(text)]
    spans += [match.span() for match in _HTML_TAG_RE.finditer(text)]
    spans += _html_comment_spans(text)
    spans += [match.span() for match in _FALLBACK_PAGE_MARKER_RE.finditer(text)]
    if not spans:
        return text
    chars = list(text)
    for start, end in spans:
        chars[start:end] = " " * (end - start)
    return "".join(chars)


@dataclass
class _PageText:
    skeleton: str
    offsets: list[int]
    # Record text of the joined pages, at record offset `start`, for word-boundary checks.
    text: str
    start: int


def _occurrences(needle: str, haystack: str) -> list[int]:
    found: list[int] = []
    position = haystack.find(needle)
    while position >= 0:
        found.append(position)
        position = haystack.find(needle, position + 1)
    return found


def _is_word_bounded(page: _PageText, start: int, end: int) -> bool:
    before = start - page.start - 1
    after = end - page.start
    return (before < 0 or not page.text[before].isalnum()) and (
        after >= len(page.text) or not page.text[after].isalnum()
    )


def _span(page: _PageText, position: int, length: int) -> tuple[int, int]:
    end = page.offsets[position + length - 1] + 1
    # A decomposed accent after the last letter folds to nothing but belongs to it.
    while end - page.start < len(page.text) and unicodedata.combining(page.text[end - page.start]):
        end += 1
    return page.offsets[position], end


class _Linker:
    def __init__(self, con: sqlite3.Connection) -> None:
        self._con = con
        self._has_pages = _page_schema(con)
        self._records: dict[str, int | None] = {}
        self._mapped: dict[int, bool] = {}
        self._pages: dict[tuple[int, int, int], _PageText | None] = {}

    def record_id(self, attachment_key: str) -> int | None:
        if attachment_key not in self._records:
            row = self._con.execute(
                "SELECT record_id FROM metadata WHERE zotero_attachment_key = ? ORDER BY record_id LIMIT 1",
                (attachment_key,),
            ).fetchone()
            self._records[attachment_key] = None if row is None else int(row[0])
        return self._records[attachment_key]

    def link(self, record: AnnotationRecord, record_id: int) -> ChunkLink:
        if not self._has_pages or record.pdf_page_start is None or not self._is_mapped(record_id):
            return ChunkLink(UNAVAILABLE)
        needle, _ = skeleton(record.text)
        if not needle:
            return ChunkLink(NONE)
        page = self._page_text(record_id, record.pdf_page_start, record.pdf_page_end or record.pdf_page_start)
        if page is None:
            return ChunkLink(NONE)
        found = [_span(page, position, len(needle)) for position in _occurrences(needle, page.skeleton)]
        spans = [span for span in found if _is_word_bounded(page, *span)]
        # A capped text covers only the start of the highlight, so its place is known but not
        # its extent.
        status = APPROXIMATE if record.text_truncated else EXACT
        if len(spans) == 1:
            return self._chunk_link(status, record_id, needle, *spans[0])
        if len(spans) > 1:
            return self._repeated(status, record_id, needle, spans)
        if len(found) == 1 and len(needle) >= SHORT_SKELETON_CHARS:
            # Found once, but starting or ending inside a word: Zotero highlights can, yet so can
            # a chance match ("of the model" inside "proof the model").
            return self._chunk_link(APPROXIMATE, record_id, needle, *found[0])
        if found:
            return ChunkLink(AMBIGUOUS if len(found) > 1 and len(needle) >= SHORT_SKELETON_CHARS else NONE)
        return self._approximate(record_id, needle, page)

    def _is_mapped(self, record_id: int) -> bool:
        if record_id not in self._mapped:
            row = self._con.execute("SELECT 1 FROM pages WHERE record_id = ? LIMIT 1", (record_id,)).fetchone()
            self._mapped[record_id] = row is not None
        return self._mapped[record_id]

    def _page_text(self, record_id: int, first: int, last: int) -> _PageText | None:
        key = (record_id, first, last)
        if key not in self._pages:
            rows = self._con.execute(
                "SELECT start_char, text FROM pages WHERE record_id = ? AND page BETWEEN ? AND ? ORDER BY page",
                (record_id, first, last),
            ).fetchall()
            if not rows:
                self._pages[key] = None
            else:
                # Page ranges are contiguous in the record text (a page without text has no
                # range), so the joined rows are the record text from the first row's start.
                text = "".join(str(row_text) for _, row_text in rows)
                start = int(rows[0][0])
                page_skeleton, offsets = skeleton(searchable_text(text), start)
                self._pages[key] = _PageText(skeleton=page_skeleton, offsets=offsets, text=text, start=start)
        return self._pages[key]

    def _repeated(self, status: str, record_id: int, needle: str, spans: list[tuple[int, int]]) -> ChunkLink:
        """Several places on the page: certain only if they all fall in the same chunk."""
        links = [self._chunk_link(status, record_id, needle, start, end) for start, end in spans]
        if all(link.status == status for link in links) and len({link.chunk_index for link in links}) == 1:
            return ChunkLink(status, links[0].chunk_index, links[0].chunk_sha256)
        return ChunkLink(AMBIGUOUS)

    def _approximate(self, record_id: int, needle: str, page: _PageText) -> ChunkLink:
        """Both ends of the highlight found once each, in order, about the right distance apart."""
        if len(needle) < 3 * ANCHOR_CHARS:
            return ChunkLink(NONE)
        heads = _occurrences(needle[:ANCHOR_CHARS], page.skeleton)
        tails = _occurrences(needle[-ANCHOR_CHARS:], page.skeleton)
        if len(heads) != 1 or len(tails) != 1:
            return ChunkLink(NONE)
        head, tail_end = heads[0], tails[0] + ANCHOR_CHARS
        if abs((tail_end - head) - len(needle)) > APPROXIMATE_LENGTH_TOLERANCE * len(needle) or tails[0] < head + ANCHOR_CHARS:
            return ChunkLink(NONE)
        start = page.offsets[head]
        end = page.offsets[tail_end - 1] + 1
        return self._chunk_link(APPROXIMATE, record_id, needle[:ANCHOR_CHARS], start, end)

    def _chunk_link(self, status: str, record_id: int, needle: str, start: int, end: int) -> ChunkLink:
        """The lowest-numbered chunk holding the whole match, else the one where it starts.

        Chunks overlap, so a match can lie in two of them; the rule makes the choice stable. The
        chunk's own text must contain the match (or its opening, when the match runs past the
        chunk's end), which guards against page and chunk offsets disagreeing.
        """
        rows = self._con.execute(
            "SELECT chunk_index, start_char, end_char, text FROM chunks "
            "WHERE record_id = ? AND start_char <= ? AND end_char > ? ORDER BY chunk_index",
            (record_id, start, start),
        ).fetchall()
        if not rows:
            return ChunkLink(NONE)
        whole = [row for row in rows if int(row[2]) >= end]
        chunk_index, _start, _end, text = (whole or rows)[0]
        chunk_skeleton, _ = skeleton(searchable_text(str(text)))
        expected = needle if whole else needle[:VERIFY_HEAD_CHARS]
        if expected not in chunk_skeleton:
            return ChunkLink(NONE)
        return ChunkLink(status, int(chunk_index), chunk_sha256(str(text)), start, end)


LinkKey = tuple[int, str]


def link_key(record: AnnotationRecord) -> LinkKey:
    """Annotation keys, like attachment keys, are unique only within one library."""
    return record.library_id, record.annotation_key


def link_annotations(
    db_path: Path, records: Sequence[AnnotationRecord]
) -> tuple[set[str], dict[LinkKey, ChunkLink]]:
    """Which attachment keys the index holds, and a link for each linkable highlight.

    Both come from one read-only connection, so they describe the same index generation.
    Records whose attachment key another library shares are skipped (neither indexed nor
    linked): the index records no library, so the key could name a different PDF. Raises
    whatever opening the index raises; callers report the index as unreadable.
    """
    con = connect_readonly(db_path)
    try:
        linker = _Linker(con)
        indexed: set[str] = set()
        links: dict[LinkKey, ChunkLink] = {}
        for record in _unshared(records):
            record_id = linker.record_id(record.attachment_key)
            if record_id is not None:
                indexed.add(record.attachment_key)
            if record.type not in LINKABLE_TYPES or not record.text:
                continue
            links[link_key(record)] = (
                ChunkLink(NOT_INDEXED) if record_id is None else linker.link(record, record_id)
            )
    finally:
        con.close()
    return indexed, links


def _unshared(records: Iterable[AnnotationRecord]) -> Iterable[AnnotationRecord]:
    return (record for record in records if not record.attachment_key_shared)
