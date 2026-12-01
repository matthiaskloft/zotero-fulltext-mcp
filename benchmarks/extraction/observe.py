"""Export the CURRENT production extraction as an ``observation`` record (roadmap E1/E2).

Benchmark-side only: nothing here ships in the wheel and no behaviour of the production conversion
changes. The extractor is the one the converter runs (``zotero_pdf_text._extract_markdown``, in the
same subprocess, with the same options), and its per-page lengths are read back with the
converter's own ``_read_page_texts``, so the page of every block is *measured* by the package's page
map, never estimated. The optional crop OCR reuses ``image_ocr.plan_crops`` / ``_run_ocr`` /
``render_replacement`` / ``splice`` page by page.

``observe_pdf`` returns the schema-valid record together with the exact Markdown its ``output_span``
offsets refer to. Markdown structure becomes blocks (headings, paragraphs, list items, pipe tables,
``$$`` equations, captions, picture placeholders, a trailing bare page number, and reference-list
entries under a References/Bibliography heading). Nothing the extractor did not measure is invented:
no bounding boxes, no render identity, no LaTeX numbers, no table spans, no citation markers. See
``docs/extraction-quality-plan.md`` ("Observation exporter") for what is and is not detected.

When ``pages`` is given the whole document is still extracted (as in production) and the requested
pages' Markdown is sliced out by the page map, so page text is identical to a whole-document run.
"""

from __future__ import annotations

import contextlib
import os
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from zotero_pdf_text.sections import REFERENCES_HEADING_RE

from .records import options_sha256, sha256_bytes, sha256_text, validate_record

OBSERVER_NAME = "extraction-observe"
OBSERVER_VERSION = "4"
DEFAULT_TIMEOUT_S = 600
# A folio is digits or a strict roman numeral below 400 (no m/d, so "mix", "mild", "civil" are words).
_ROMAN = r"(?:c{0,3})(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})"
_ROMAN_FOLIO = re.compile(r"^(?:\d{1,4}|(?=[ivxlc])" + _ROMAN + r"|(?=[IVXLC])" + _ROMAN.upper() + r")$")
_ENV_LOCK = threading.Lock()


class ExtractionFailed(Exception):
    """The extractor could not produce Markdown for this PDF (message: the underlying error)."""


@dataclass(frozen=True)
class ObservationResult:
    observation: dict[str, Any]
    markdown: str
    extractor: dict[str, Any]
    elapsed_s: float


# --- Markdown -> blocks ----------------------------------------------------------------------

_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+\S")
_LIST_ITEM = re.compile(r"^[ \t]*(?:[-*+•]|\d{1,3}[.)])[ \t]+\S")
_TABLE_ROW = re.compile(r"^[ \t]*\|.*\|[ \t]*$")
_TABLE_RULE = re.compile(r"^[ \t]*\|?[ \t]*:?-{2,}:?[ \t]*(?:\|[ \t]*:?-{2,}:?[ \t]*)*\|?[ \t]*$")
_IMAGE_LINE = re.compile(r"^[ \t]*!\[[^\]]*\]\([^)]*\)[ \t]*$")
_RULE = re.compile(r"^[ \t]*(?:-{3,}|\*{3,}|_{3,})[ \t]*$")
_FENCE = re.compile(r"^[ \t]*(```|~~~)")
_PICTURE_START = "<!-- Start of picture text -->"
_PICTURE_END = "<!-- End of picture text -->"
# Captions: the label is emphasised ("**Fig. 1** ..."), or followed by a separator ("Table 2. ...").
# A sentence that merely opens with a label ("Table 3 reports ...") is a cross-reference, not a caption.
_LABEL = r"(?:figure|fig\.?|table|tab\.?|abbildung|abb\.?|tabelle)"
_CAPTION_EMPHASISED = re.compile(r"^[\s#>]*(?:\*\*|__|\*|_)\s*" + _LABEL + r"\s*\d+[A-Za-z]?\s*[.:]?\s*(?:\*\*|__|\*|_)", re.I)
_CAPTION_SEPARATED = re.compile(r"^[\s#>*_]*" + _LABEL + r"\s*\d+[A-Za-z]?\s*[.:]\s", re.I)
_TABLE_LABEL = re.compile(r"^[\s#>*_]*(?:table|tab\.?|tabelle)", re.I)
_FIGURE_LABEL = re.compile(r"^[\s#>*_]*(?:figure|fig\.?|abbildung|abb\.?)", re.I)
# Shared with the index's section roles (zotero_pdf_text.sections), so both agree on what a
# reference heading is.
_REFERENCES_HEADING = REFERENCES_HEADING_RE
_DOI = re.compile(r"10\.\d{4,9}/[^\s<>\"'|\]]+", re.I)
# A link destination may hold one level of balanced parentheses (DOIs such as 10.1016/S0169-7439(95)00013-9).
_MD_LINK = re.compile(r"\[([^\]]*)\]\(((?:[^()\s]|\([^()\s]*\))*)(?:\s[^)]*)?\)")


def _clean_doi(value: str) -> str:
    """Trim trailing punctuation and any ``)`` that has no opening ``(`` inside the DOI."""
    while value:
        if value[-1] in ".,;:}]":
            value = value[:-1]
        elif value[-1] == ")" and value.count(")") > value.count("("):
            value = value[:-1]
        else:
            break
    return value
_REFERENCE_START = re.compile(r"^[ \t]*(?:\[\d{1,3}\]|\d{1,3}[.)])[ \t]+\S")


@dataclass
class _Raw:
    """One block found in a page's Markdown; ``start``/``end`` are offsets into the page text."""

    type: str
    start: int
    end: int
    lines: list[str]


def _lines_with_offsets(text: str) -> Iterator[tuple[int, str]]:
    offset = 0
    for line in text.split("\n"):
        yield offset, line
        offset += len(line) + 1


def split_blocks(text: str) -> list[_Raw]:
    """Cut one page's Markdown into typed raw blocks (offsets relative to ``text``)."""
    blocks: list[_Raw] = []
    current: _Raw | None = None
    mode = ""  # "" | "para" | "list" | "table" | "math" | "fence" | "picture"

    def flush() -> None:
        nonlocal current, mode
        if current is not None:
            blocks.append(current)
        current, mode = None, ""

    def open_block(kind: str, new_mode: str, offset: int, line: str) -> None:
        nonlocal current, mode
        flush()
        current = _Raw(kind, offset, offset + len(line.rstrip()), [line])
        mode = new_mode

    def extend(offset: int, line: str) -> None:
        assert current is not None
        current.end = offset + len(line.rstrip())
        current.lines.append(line)

    for offset, line in _lines_with_offsets(text):
        stripped = line.strip()
        if mode == "fence":
            extend(offset, line)
            if _FENCE.match(line):
                flush()
            continue
        if mode == "math":
            extend(offset, line)
            if stripped.endswith("$$"):
                flush()
            continue
        if mode == "picture":
            extend(offset, line)
            if _PICTURE_END in line:
                flush()
            continue
        if not stripped:
            flush()
            continue
        if _FENCE.match(line):
            open_block("other", "fence", offset, line)
            continue
        if stripped.startswith("$$"):
            open_block("equation", "" if (len(stripped) > 2 and stripped.endswith("$$")) else "math", offset, line)
            if mode == "":
                flush()
            continue
        if stripped.startswith(_PICTURE_START):
            open_block("figure", "picture", offset, line)
            if _PICTURE_END in line:
                flush()
            continue
        if _IMAGE_LINE.match(line):
            open_block("figure", "", offset, line)
            flush()
            continue
        if _RULE.match(line) and mode != "para":
            flush()
            continue
        if _HEADING.match(line):
            open_block("heading", "", offset, line)
            flush()
            continue
        if _TABLE_ROW.match(line):
            if mode == "table":
                extend(offset, line)
            else:
                open_block("table", "table", offset, line)
            continue
        if mode == "table":
            flush()
        if _LIST_ITEM.match(line) and mode in ("", "list"):
            open_block("list_item", "list", offset, line)
            continue
        if mode in ("para", "list"):
            extend(offset, line)
            continue
        open_block("paragraph", "para", offset, line)
    flush()
    # A figure placeholder directly followed by its picture-text comment is one figure.
    merged: list[_Raw] = []
    for block in blocks:
        prev = merged[-1] if merged else None
        if (
            prev is not None and prev.type == "figure" and block.type == "figure"
            and block.lines[0].strip().startswith(_PICTURE_START)
            and text[prev.end:block.start].strip() == ""
            and text[prev.end:block.start].count("\n") <= 2
        ):
            prev.end, prev.lines = block.end, prev.lines + block.lines
        else:
            merged.append(block)
    return merged


def _split_row(line: str) -> list[str]:
    body = line.strip()
    if body.startswith("|"):
        body = body[1:]
    if body.endswith("|") and not body.endswith("\\|"):
        body = body[:-1]
    cells, cell, i = [], [], 0
    while i < len(body):
        ch = body[i]
        if ch == "\\" and i + 1 < len(body) and body[i + 1] == "|":
            cell.append("\\|")
            i += 2
            continue
        if ch == "|":
            cells.append("".join(cell).strip())
            cell = []
        else:
            cell.append(ch)
        i += 1
    cells.append("".join(cell).strip())
    return cells


def parse_table(lines: Sequence[str]) -> dict[str, Any] | None:
    """Pipe-table lines to a schema ``table`` payload; None if no usable rows. Spans are unknown."""
    rows = [_split_row(line) for line in lines if not _TABLE_RULE.match(line)]
    header = len(lines) > 1 and bool(_TABLE_RULE.match(lines[1]))
    rows = [row for row in rows if row]
    if not rows:
        return None
    cells = []
    for r, row in enumerate(rows):
        for c, text in enumerate(row):
            cell: dict[str, Any] = {"row": r, "col": c, "text": text}
            if header and r == 0:
                cell["is_header"] = True
            cells.append(cell)
    return {"n_rows": len(rows), "n_cols": max(len(row) for row in rows), "cells": cells}


def parse_equation(raw: str) -> str:
    """The LaTeX between ``$$`` delimiters, whitespace-trimmed."""
    body = raw.strip()
    body = body[2:] if body.startswith("$$") else body
    body = body[:-2] if body.endswith("$$") else body
    return body.strip()


_TAG = re.compile(r"\\tag(\*?)\s*\{([^{}]*)\}")


def equation_payload(raw: str) -> dict[str, Any]:
    """Display-equation payload: the LaTeX, with a ``\\tag{n}`` moved into ``number`` as printed,
    ``(n)``; ``\\tag*{n}`` prints without parentheses, so it becomes ``n`` (the printed equation
    number is a separate field in the schema, not formula content)."""
    latex = parse_equation(raw)
    payload: dict[str, Any] = {"display": True}
    tag = _TAG.search(latex)
    if tag:
        number = tag.group(2).strip()
        payload["number"] = number if tag.group(1) else f"({number})"
        latex = (latex[:tag.start()] + latex[tag.end():]).strip()
    payload["latex"] = latex
    return payload


def _item_spans(raw: _Raw, text: str) -> list[tuple[int, int]]:
    """List items inside one list raw block: each marker line opens an item."""
    items: list[list[int]] = []
    offset = raw.start
    for line in raw.lines:
        if _LIST_ITEM.match(line):
            items.append([offset, offset + len(line.rstrip())])
        elif items and line.strip():
            items[-1][1] = offset + len(line.rstrip())
        offset += len(line) + 1
    return [(a, b) for a, b in items]


def _reference_spans(raw: _Raw) -> list[tuple[int, int, bool]]:
    """Pieces of one reference-list paragraph as ``(start, end, starts_entry)``. Each numbered line
    (``[n]`` or ``n.``) opens an entry. Lines before the first numbered line (a wrapped tail carried
    over from the previous page) are their own piece with ``starts_entry`` False, so no text is lost.
    A paragraph with fewer than two numbered lines and no leading tail is one entry."""
    starts = [i for i, line in enumerate(raw.lines) if _REFERENCE_START.match(line)]
    if not starts:
        return _unnumbered_spans(raw)
    if len(starts) < 2 and starts[0] == 0:
        return [(raw.start, raw.end, True)]
    offsets, offset = [], raw.start
    for line in raw.lines:
        offsets.append(offset)
        offset += len(line) + 1

    def span(first: int, last: int) -> tuple[int, int]:
        return offsets[first], offsets[last] + len(raw.lines[last].rstrip())

    pieces: list[tuple[int, int, bool]] = []
    if starts[0] > 0:
        pieces.append((*span(0, starts[0] - 1), False))
    for n, i in enumerate(starts):
        last = (starts[n + 1] if n + 1 < len(starts) else len(raw.lines)) - 1
        pieces.append((*span(i, last), True))
    return pieces


# Unnumbered reference lists: an entry opens with author initials and a surname ("R Beck, ...",
# "JS Czepluch, ...") or a surname and initials ("Beck, R. ..."). Some extractors run the whole list
# into one line, so a start is also accepted inside a line, but only after a strong closing context
# (see ``_closes_entry``): a year closer, a URL/DOI tail or a stray dash separator.
_INITIALS_START = r"[A-Z]{1,3}\s+[A-Z][\w'\u2019\-]+,"
_SURNAME_START = r"[A-Z][\w'\u2019\-]+(?:\s[A-Z][\w'\u2019\-]+)?,\s+[A-Z]\.(?:\s|[A-Z]\.)"
_ENTRY_START_LINE = re.compile(r"^[ \t]*(?:" + _INITIALS_START + "|" + _SURNAME_START + ")")
_ENTRY_START_INLINE = re.compile(r"[ \t]+(?=" + _INITIALS_START + ")")
# Journal, publisher and society acronyms that look like initials ("BMJ Open, 3(2)").
_ACRONYM_NOT_INITIALS = frozenset({
    "ACM", "AIP", "AMS", "APA", "ASA", "BMC", "BMJ", "IEE", "IEEE", "IOP", "MIT", "NIH", "OSA", "PLOS",
    "PLoS", "PNAS", "SIAM", "SPIE", "OUP", "CUP", "MDPI", "RSC", "ACS", "APS", "EMBO", "JAMA", "NEJM",
})
_DASHES = frozenset({"-", "\u2013", "\u2014"})
_YEAR = r"(?:1[5-9]|20)\d\d[a-z]?"
# Inline closers: a year in parentheses or followed by ``)``/full stop/``;`` (Vancouver ``2016;3:1-10.``),
# a page range ending in a full stop, and "in press"/"forthcoming"/"n.d." forms.
_INLINE_CLOSER = re.compile(
    r"(?:\(" + _YEAR + r"\)|" + _YEAR + r"\)|" + _YEAR + r"\.|" + _YEAR + r";\S*\d\.|\d+[-\u2013]\d+\.)[.,;]?$")
_LINE_CLOSER = re.compile(r"(?:" + _YEAR + r"|\d+[-\u2013]\d+)[.,;]?$")
_PRESS_TAILS = ("press).", "press)", "forthcoming.", "forthcoming).", "forthcoming)", "n.d.).", "n.d.)")
_EDITOR_TOKENS = frozenset({"(eds)", "(eds.)", "(ed.)", "(ed)", "eds.", "eds", "ed.", "in:", "by", "in"})
# A full stop after one of these abbreviations does not end an entry.
_ABBREVIATIONS = frozenset({"proc", "j", "phys", "rev", "lett", "vol", "no", "ed", "eds"})


def _closes_entry(previous_text: str, *, line_boundary: bool = False) -> bool:
    """Does the text before a candidate start end a reference entry? Inline: a year closer
    (``(2016)``, ``2016)``, ``2016.``, ``2016;3:1-10.``), a page range with a full stop, ``(in press)``/
    ``forthcoming``/``(n.d.)``, a URL or DOI tail, or a stray dash. A line boundary also accepts a bare
    trailing year, page range or ``forthcoming``, and a final full stop unless it follows an abbreviation
    (``Proc.``, ``J.``). Never after an editor marker (``(eds)``, ``ed. by``, ``In:``)."""
    tokens = previous_text.split()
    if not tokens:
        return False
    last = tokens[-1]
    low = last.lower()
    if low in _EDITOR_TOKENS:
        return False
    if last in _DASHES or "://" in last or last.startswith("www.") or re.search(r"\d/", last):
        return True
    if _INLINE_CLOSER.search(last) or low.endswith(_PRESS_TAILS):
        return True
    if not line_boundary:
        return False
    if _LINE_CLOSER.search(last) or low in ("forthcoming", "press"):
        return True
    return last.endswith(".") and low.rstrip(".") not in _ABBREVIATIONS


def _unnumbered_spans(raw: _Raw) -> list[tuple[int, int, bool]]:
    """Split an unnumbered reference paragraph at every position that clearly opens a new entry
    (see ``_ENTRY_START_LINE`` / ``_ENTRY_START_INLINE``). No such position: one entry, as before."""
    text = "\n".join(raw.lines)
    cuts: list[int] = []
    offset = 0
    for i, line in enumerate(raw.lines):
        first_word = line.split(None, 1)[0].rstrip(",") if line.strip() else ""
        if (i > 0 and first_word not in _ACRONYM_NOT_INITIALS and _ENTRY_START_LINE.match(line)
                and _closes_entry(text[:offset], line_boundary=True)):
            cuts.append(offset + len(line) - len(line.lstrip()))
        for m in _ENTRY_START_INLINE.finditer(line):
            if m.start() == 0 or line[m.end():].split(None, 1)[0] in _ACRONYM_NOT_INITIALS:
                continue
            if _closes_entry(text[:offset + m.start()]):
                cuts.append(offset + m.end())
        offset += len(line) + 1
    cuts = sorted(set(cuts))
    if not cuts:
        return [(raw.start, raw.end, True)]
    bounds = [0, *cuts]
    pieces: list[tuple[int, int, bool]] = []
    for n, a in enumerate(bounds):
        b = bounds[n + 1] if n + 1 < len(bounds) else len(text)
        piece = text[a:b].rstrip()
        tokens = piece.rsplit(None, 1)
        if len(tokens) == 2 and tokens[1] in _DASHES:
            piece = tokens[0].rstrip()
        if piece:
            pieces.append((raw.start + a, raw.start + a + len(piece), True))
    return pieces


def _is_caption(text: str) -> bool:
    first = text.lstrip()
    return bool(_CAPTION_EMPHASISED.match(first) or _CAPTION_SEPARATED.match(first))


def build_page_blocks(
    page: int, page_text: str, base: int, markdown_sha: str, state: dict[str, Any],
    full_markdown: str,
) -> list[dict[str, Any]]:
    """Typed schema blocks for one page. ``base`` is the page text's offset in the full Markdown;
    ``state`` carries ``order`` (next reading order) and ``in_references`` across pages."""
    raws = split_blocks(page_text)
    out: list[dict[str, Any]] = []
    n = 0

    def new_block(btype: str, start: int, end: int) -> dict[str, Any]:
        nonlocal n
        n += 1
        block: dict[str, Any] = {
            "id": f"p{page}-b{n}", "type": btype, "page": page, "reading_order": state["order"],
            "output_span": {
                "markdown_sha256": markdown_sha, "start": base + start, "end": base + end,
                "span_sha256": sha256_text(full_markdown[base + start:base + end]),
            },
        }
        state["order"] += 1
        return block

    furniture = state.get("furniture", frozenset())
    roles = _page_roles(raws, furniture, _references_before(raws, page_text, bool(state["in_references"])))
    for index, raw in enumerate(raws):
        raw_text = page_text[raw.start:raw.end]
        if raw.type == "heading" and _is_caption(raw_text):
            # A caption formatted as a heading is still a caption and must not reset section state.
            block = new_block("caption", raw.start, raw.end)
            block["text"] = raw_text
        elif raw.type == "heading":
            state["in_references"] = bool(_REFERENCES_HEADING.match(raw_text))
            block = new_block("heading", raw.start, raw.end)
            block["text"] = raw_text
        elif raw.type == "table":
            table = parse_table(raw.lines)
            block = new_block("table", raw.start, raw.end)
            if table is not None:
                block["table"] = table
        elif raw.type == "equation":
            block = new_block("equation", raw.start, raw.end)
            block["equation"] = equation_payload(raw_text)
        elif raw.type == "figure":
            block = new_block("figure", raw.start, raw.end)
            block["graphic"] = {"kind": "image" if raw.lines[0].lstrip().startswith("![") else "figure"}
        elif raw.type == "list_item":
            for a, b in _item_spans(raw, page_text):
                if state["in_references"]:
                    # A bullet is list syntax, not reference text; a numbered marker is printed text.
                    marker = _BULLET.match(page_text[a:b])
                    a += marker.end() if marker else 0
                item = new_block("reference_entry" if state["in_references"] else "list_item", a, b)
                item["text"] = page_text[a:b]
                out.append(item)
                if state["in_references"]:
                    _entry_or_fragment(state, item, page, page_text[a:b])
            continue
        elif roles[index] is not None:
            block = new_block(roles[index], raw.start, raw.end)
            block["text"] = raw_text
        elif raw.type == "other":
            block = new_block("other", raw.start, raw.end)
            block["text"] = raw_text
        elif state["in_references"]:
            for number, (a, b, starts_entry) in enumerate(_reference_spans(raw)):
                entry_block = new_block("reference_entry", a, b)
                entry_block["text"] = page_text[a:b]
                entry_block["text_sha256"] = sha256_text(page_text[a:b])
                out.append(entry_block)
                if starts_entry:
                    if number == 0:
                        _entry_or_fragment(state, entry_block, page, page_text[a:b])
                    else:
                        _add_entry(state, entry_block, page, page_text[a:b])
            continue
        elif _is_caption(raw_text):
            block = new_block("caption", raw.start, raw.end)
            block["text"] = raw_text
        else:
            block = new_block("paragraph", raw.start, raw.end)
            block["text"] = raw_text
        if isinstance(block.get("text"), str):
            block["text_sha256"] = sha256_text(block["text"])
        out.append(block)
    _link_captions(out)
    return out


_BULLET = re.compile(r"[-*+\u2022][ \t]+")
_HTML_TAG = re.compile(r"</?[a-zA-Z][^>]*>")
_URL = re.compile(r"(?:https?://|www\.)\S+", re.I)
MAX_FURNITURE_CHARS = 250
EDGE_BLOCKS = 8
FOLIO_BLOCKS = 2
# A folio (digits or roman numeral) or a section-page folio such as "016004-8" (not "12.5").
_FOLIO = re.compile(r"^(?:" + _ROMAN_FOLIO.pattern + r"|\d{1,8}[-\u2013]\d{1,4})$")
_NUMBER_TOKEN = re.compile(r"(?<!\w)\d+(?:[-\u2013:./]\d+)*(?!\w)")


_YEAR_ONLY = re.compile(r"^(?:19|20)\d\d$")


def _is_folio(text: str, in_references: bool) -> bool:
    """A page number. Inside a reference list a bare year or a page range is more likely list text."""
    if not _FOLIO.match(text):
        return False
    # An article-page folio such as "016004-8" has a long first part; "12-14" is a page range.
    return not (in_references and (_YEAR_ONLY.match(text) or re.match(r"\d{1,4}[-\u2013]", text)))


def _furniture_key(raw: _Raw) -> str | None:
    """Key of a short single-line paragraph: URLs and tags dropped, page-number-like tokens (bare
    numbers, ranges, ``10:1523``) replaced by ``#``, case and punctuation ignored, so a running
    header or footer with a changing page number maps to one key; None otherwise."""
    if raw.type != "paragraph" or len(raw.lines) != 1:
        return None
    line = raw.lines[0].strip()
    if not line or len(line) > MAX_FURNITURE_CHARS or _REFERENCE_START.match(line) or _is_caption(line):
        return None
    text = _NUMBER_TOKEN.sub("#", _URL.sub("", _HTML_TAG.sub("", line)))
    key = re.sub(r"[^\w#]+|_", "", text).lower()
    return key if sum(ch.isalpha() for ch in key) >= 4 else None


def find_furniture(page_texts: Sequence[tuple[int, str]]) -> frozenset[str]:
    """Keys of short lines that repeat as running headers or footers. A key must sit among the first
    (or among the last) ``EDGE_BLOCKS`` blocks, always the same side, on at least three pages (two
    when the line carries a page-number token, the shape of a journal header), and must never occur as
    a short line anywhere else on a page. Conservative on purpose: unique or mid-page text is never taken."""
    pages_of: dict[str, set[int]] = {}
    sides: dict[str, set[str]] = {}
    elsewhere: set[str] = set()
    for page, text in page_texts:
        raws = split_blocks(text)
        count = len(raws)
        for index, raw in enumerate(raws):
            key = _furniture_key(raw)
            if key is None:
                continue
            top, bottom = index < min(EDGE_BLOCKS, count), index >= count - EDGE_BLOCKS
            if not (top or bottom):
                elsewhere.add(key)
                continue
            pages_of.setdefault(key, set()).add(page)
            sides.setdefault(key, set()).add("top" if top and (not bottom or index < count / 2) else "bottom")
    return frozenset(
        key for key, pages in pages_of.items()
        if len(pages) >= (2 if "#" in key else 3) and len(sides[key]) == 1 and key not in elsewhere)


def _references_before(raws: Sequence[_Raw], page_text: str, start: bool) -> list[bool]:
    """Per raw block: is it inside a reference list, given the section state on entering the page and
    any (non-caption) heading before it on the same page?"""
    inside, current = [], start
    for raw in raws:
        inside.append(current)
        if raw.type == "heading":
            text = page_text[raw.start:raw.end]
            if not _is_caption(text):
                current = bool(_REFERENCES_HEADING.match(text))
    return inside


def _page_roles(
    raws: Sequence[_Raw], furniture: frozenset[str], in_references: Sequence[bool] | None = None,
) -> list[str | None]:
    """``header`` / ``footer`` / ``page_number`` per raw block. Furniture is a contiguous run from
    the top of the page (known running-header lines) or from the bottom (known running-footer lines
    and, among the last ``FOLIO_BLOCKS`` blocks, folios), page images skipped; a block in the middle
    of the page is never furniture."""
    roles: list[str | None] = [None] * len(raws)
    top = 0
    while top < len(raws) and (raws[top].type == "figure" or _furniture_key(raws[top]) in furniture):
        if raws[top].type != "figure":
            roles[top] = "header"
        top += 1
    seen = 0
    for index in range(len(raws) - 1, top - 1, -1):
        raw = raws[index]
        if raw.type == "figure":
            continue  # a page image may sit after the footer lines; it neither ends nor joins the run
        seen += 1
        if seen <= FOLIO_BLOCKS and raw.type == "paragraph" and len(raw.lines) == 1 and _is_folio(
                raw.lines[0].strip(), bool(in_references and in_references[index])):
            roles[index] = "page_number"
        elif _furniture_key(raw) in furniture:
            roles[index] = "footer"
        else:
            break
    return roles


def _doi_payload(raw: str) -> dict[str, Any]:
    # Markdown links first: the label if it holds the DOI, else the destination.
    plain = _MD_LINK.sub(lambda m: m.group(1) if _DOI.search(m.group(1)) else m.group(2), raw)
    doi = _DOI.search(plain)
    if doi:
        return {"status": "present", "value": _clean_doi(doi.group(0))}
    return {"status": "not_found"}


# A lower-case surname particle that opens a real entry ("van der Waals, J. D. ...").
_PARTICLE_START = re.compile(
    r"^(?:(?:van|von|de|di|da|le|la|du|ter|del|della|den|der|dos|das|el|al)\s+)+[A-Z][\w'’\-]*,")


_FRAGMENT_ONLY = re.compile(r"^(?:pp?\.\s*\S|(?:doi:\s*)?(?:https?://|www\.|10\.\d{4,9}/)\S*$)", re.I)


def _continues_previous_entry(state: dict[str, Any], text: str) -> bool:
    """Does an unnumbered item or paragraph start continue the previous entry? Only with evidence:
    there is a document predecessor (``state["pred"]``, tracked on every page, emitted or not), it does
    not yet look closed (no year closer, URL/DOI tail or final full stop; a trailing dash is a break,
    not a closer), and the text does not open with a surname particle followed by a capitalised name
    and a comma. A bare DOI/URL or ``pp.`` fragment always continues it."""
    previous = state.get("pred")
    if previous is None:
        return False
    if _FRAGMENT_ONLY.match(text):
        return True  # a bare DOI/URL or a page range cannot open an entry
    if not text[:1].islower() or _REFERENCE_START.match(text) or _PARTICLE_START.match(text):
        return False
    raw = previous["raw"].rstrip()
    last = raw.split()[-1] if raw.split() else ""
    return last in _DASHES or not _closes_entry(raw, line_boundary=True)


def _entry_or_fragment(state: dict[str, Any], block: dict[str, Any], page: int, text: str) -> None:
    """Shared by the list-item and paragraph paths: a continuation extends the predecessor, anything
    else opens an entry. The predecessor state (accumulated raw) is updated by every fragment on every
    page; the emitted entry is only changed if it belongs to this record and the page is part of it,
    otherwise the fragment stays an entry-less ``reference_entry`` block."""
    if not _continues_previous_entry(state, text):
        _add_entry(state, block, page, text)
        return
    pred = state["pred"]
    pred["raw"] = f"{pred['raw']} {text}"
    entry = pred["entry"]
    if state.get("scratch"):
        pred["gap"] = True  # text of an omitted page: never copied into an emitted entry
    elif entry is not None and not pred.get("gap"):
        entry["raw"] = f"{entry['raw']} {text}"
        entry["raw_sha256"] = sha256_text(entry["raw"])
        entry["doi"] = _doi_payload(entry["raw"])
        # The fragment joins the entry's block chain, so the scorer treats its text as the entry's
        # and it cannot also satisfy an unrelated body-text expectation.
        block["continues_from"] = pred["tail"]
        pred["tail"] = block["id"]
        if block["page"] != entry["page"]:
            entry["end_page"] = block["page"]


def _add_entry(state: dict[str, Any], block: dict[str, Any], page: int, raw: str) -> None:
    entries: list[dict[str, Any]] = state["entries"]
    doi_payload = _doi_payload(raw)
    state["entry_count"] += 1
    entry = {
        "id": f"ref-{state['entry_count']}", "ordinal": state["entry_count"], "page": page, "block_id": block["id"],
        "raw": raw, "raw_sha256": sha256_text(raw), "doi": doi_payload,
    }
    entries.append(entry)
    state["pred"] = {"raw": raw, "entry": None if state.get("scratch") else entry, "tail": block["id"]}


def _link_captions(blocks: list[dict[str, Any]]) -> None:
    """Heuristic ``caption_for``: a table/figure caption points at the adjacent block of the matching
    kind (the one before it first, else the one after), if that block is not already captioned."""
    taken: set[str] = set()
    for i, block in enumerate(blocks):
        if block["type"] != "caption":
            continue
        text = block.get("text", "")
        kind = "table" if _TABLE_LABEL.match(text) else "figure" if _FIGURE_LABEL.match(text) else None
        if kind is None:
            continue
        for j in (i - 1, i + 1):
            if 0 <= j < len(blocks) and blocks[j]["type"] == kind and blocks[j]["id"] not in taken:
                block["caption_for"] = blocks[j]["id"]
                taken.add(blocks[j]["id"])
                break


# --- extraction ------------------------------------------------------------------------------


@contextlib.contextmanager
def _package_importable() -> Iterator[None]:
    """The extractor subprocess must import the same ``zotero_pdf_text`` this process uses.

    Mutates ``os.environ`` for the duration, guarded by a lock: ``observe_pdf`` is not meant to be
    called from concurrent threads (use processes); the lock only keeps the environment consistent."""
    import zotero_pdf_text

    root = str(Path(zotero_pdf_text.__file__).resolve().parent.parent)
    with _ENV_LOCK:
        previous = os.environ.get("PYTHONPATH")
        os.environ["PYTHONPATH"] = root if not previous else root + os.pathsep + previous
        try:
            yield
        finally:
            if previous is None:
                os.environ.pop("PYTHONPATH", None)
            else:
                os.environ["PYTHONPATH"] = previous


def _extract_pages(pdf_path: Path, workdir: Path, timeout_s: int) -> tuple[list[tuple[int, str]], bool, Path]:
    """Run the production primary extractor exactly as the converter does (crop images always
    written, which is what leaves the ``![](...)`` placeholders); return (page_texts, has_math,
    images_dir)."""
    from zotero_pdf_text import converter

    raw_path = workdir / "raw.md"
    images_dir = workdir / "images"
    try:
        with _package_importable():
            converter._run_extractor(
                pdf_path, raw_path, converter.PRIMARY_EXTRACTION_TOOL, timeout_s,
                image_dir=images_dir,
            )
    except subprocess.TimeoutExpired as exc:
        raise ExtractionFailed(f"TimeoutExpired: exceeded {timeout_s} seconds") from exc
    except subprocess.CalledProcessError as exc:
        raise ExtractionFailed(f"CalledProcessError: {converter._stderr_tail(exc)}") from exc
    except OSError as exc:
        raise ExtractionFailed(f"{type(exc).__name__}: {exc}") from exc
    raw = raw_path.read_text(encoding="utf-8")
    page_texts = converter._read_page_texts(raw_path.with_suffix(".pages.json"), raw)
    if not page_texts:
        raise ExtractionFailed("the extractor produced no measured page map; refusing to guess page boundaries")
    has_math = converter._read_math_sidecar(raw_path.with_suffix(".math.json"))
    return page_texts, has_math, images_dir


def _enrich_with_ocr(page_texts: list[tuple[int, str]], images_dir: Path, has_math: bool, settings: Mapping[str, Any]) -> tuple[list[tuple[int, str]], str]:
    """Crop OCR through the package's own planner/runner, splicing page by page (page boundaries
    survive because replacements never cross a page text)."""
    from zotero_pdf_text import image_ocr
    from zotero_pdf_text.config import ImageOcrSettings

    config = ImageOcrSettings(**dict(settings))
    status = image_ocr.probe(config.base_url, config.model)
    if not status.ok:
        raise ExtractionFailed(f"image OCR unavailable: {status.detail}")
    # Plan and run on the joined body, as production does (crop classification looks at neighbouring
    # lines, which can lie on the adjacent page), then split the result back at the page offsets.
    joined = "".join(text for _page, text in page_texts)
    plans = image_ocr._run_ocr(image_ocr.plan_crops(joined, images_dir, has_math=has_math), settings=config, images_dir=images_dir)
    # _run_ocr reports a failed crop on the plan instead of raising; a run with failures is not an OCR run.
    failed = [plan for plan in plans if plan.error and plan.crop_class != image_ocr.CLASS_SKIP]
    if failed:
        first = "; ".join(f"{plan.ref.link}: {plan.error}" for plan in failed[:3])
        raise ExtractionFailed(f"image OCR failed for {len(failed)} of {len(plans)} crops (first: {first})")
    replacements = [
        (plan.ref.span, image_ocr.render_replacement(plan.crop_class, plan.ocr_text, plan.ref.markup))
        for plan in plans if plan.ocr_text
    ]
    enriched_joined = image_ocr.splice(joined, replacements)
    enriched, old_start, new_start = [], 0, 0
    for page, text in page_texts:
        old_end = old_start + len(text)
        grown = sum(len(new) - (end - start) for (start, end), new in replacements if old_start <= start < old_end)
        enriched.append((page, enriched_joined[new_start:new_start + len(text) + grown]))
        old_start, new_start = old_end, new_start + len(text) + grown
    return enriched, config.model


def _package_version() -> str:
    from importlib import metadata

    try:
        return metadata.version("zotero-fulltext-mcp")
    except metadata.PackageNotFoundError:
        return "unknown"


def _package_git_describe() -> str:
    """``git describe --always --dirty`` of the package checkout, or "" when not a git checkout."""
    import zotero_pdf_text

    try:
        done = subprocess.run(
            ["git", "describe", "--always", "--dirty"], cwd=Path(zotero_pdf_text.__file__).resolve().parent,
            capture_output=True, text=True, timeout=10, check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip()


def _page_entries(pdf_path: Path, pages: Sequence[int] | None) -> tuple[list[dict[str, Any]], int, str]:
    import pymupdf

    try:
        doc = pymupdf.open(pdf_path)
    except Exception as exc:  # noqa: BLE001 - pymupdf raises several unrelated types
        raise ExtractionFailed(f"cannot open PDF: {type(exc).__name__}: {exc}") from exc
    try:
        count = doc.page_count
        if count < 1:
            raise ExtractionFailed("PDF has no pages")
        pages = list(pages) if pages is not None else list(range(1, count + 1))
        for number in pages:
            if not 1 <= number <= count:
                raise ValueError(f"page {number} is outside 1..{count}")
        entries = []
        for number in pages:
            page = doc[number - 1]
            entries.append({
                "physical_page": number,
                "printed_label": page.get_label() or None,
                # page.rect is the displayed (rotation applied) CropBox clipped to the MediaBox.
                "geometry": {
                    "unit": "pt", "origin": "top-left", "frame": "displayed", "box": "cropbox",
                    "rotation": page.rotation, "width": round(page.rect.width, 3), "height": round(page.rect.height, 3),
                },
            })
        title = (doc.metadata or {}).get("title") or ""
        return entries, count, title
    finally:
        doc.close()


def observe_pdf(
    pdf_path: Path, *, pages: Sequence[int] | None = None, options: Mapping[str, Any] | None = None
) -> ObservationResult:
    """Run the current production extraction on ``pdf_path`` and return a schema-valid observation.

    ``pages`` are 1-based physical pages (None = whole document). ``options``: ``image_ocr`` (bool,
    default False: also read crops with the local OCR model), ``image_ocr_settings`` (mapping of
    ``ImageOcrSettings`` fields), ``timeout_s`` (default 600). Raises ``ExtractionFailed`` when the
    extractor fails and ``ValueError`` for pages outside the document.
    """
    import pymupdf
    import pymupdf4llm
    from zotero_pdf_text.library import relative_image_links

    opts = dict(options or {})
    use_ocr = bool(opts.get("image_ocr", False))
    timeout_s = int(opts.get("timeout_s", DEFAULT_TIMEOUT_S))
    pdf_path = Path(pdf_path)
    started = time.perf_counter()
    try:
        pdf_bytes = pdf_path.read_bytes()
    except OSError as exc:
        raise ExtractionFailed(f"cannot read PDF: {exc}") from exc
    requested = sorted(set(pages)) if pages is not None else None
    if requested is not None and not requested:
        raise ValueError("pages must not be empty (use None for the whole document)")
    # Opened first so an unreadable PDF or a bad page number fails before the extractor subprocess.
    page_entries, page_count, title = _page_entries(pdf_path, requested)
    selected = [entry["physical_page"] for entry in page_entries]

    ocr_model = ""
    with tempfile.TemporaryDirectory(prefix="observe-") as tmp:
        page_texts, has_math, images_dir = _extract_pages(pdf_path, Path(tmp), timeout_s)
        # As the converter does for the primary tool: links relative to the Markdown, so no temporary
        # path ends up in the text the output spans address.
        virtual_markdown = Path("observe") / "observe.md"
        page_texts = [(page, relative_image_links(text, virtual_markdown)) for page, text in page_texts]
        if use_ocr:
            try:
                page_texts, ocr_model = _enrich_with_ocr(page_texts, images_dir, has_math, opts.get("image_ocr_settings", {}))
            except ExtractionFailed:
                raise
            except Exception as exc:  # noqa: BLE001 - OCR planner/runner errors are extractor failures
                raise ExtractionFailed(f"image OCR failed: {type(exc).__name__}: {exc}") from exc
    by_page = dict(page_texts)
    missing = [number for number in selected if number not in by_page]
    if missing:
        raise ExtractionFailed(f"the extractor returned no output for physical pages {missing}")

    markdown = "".join(by_page[number] for number in selected)
    markdown_sha = sha256_text(markdown)
    furniture = find_furniture(sorted(by_page.items()))
    state: dict[str, Any] = {"order": 0, "in_references": False, "entries": [], "entry_count": 0, "furniture": furniture}
    blocks: list[dict[str, Any]] = []
    base = 0
    chosen = set(selected)
    # Walk every page in order so section state (inside the reference list) is the same as in a
    # whole-document run; blocks are kept only for the selected pages.
    for number in sorted(by_page):
        text = by_page[number]
        if number in chosen:
            blocks.extend(build_page_blocks(number, text, base, markdown_sha, state, markdown))
            base += len(text)
        else:
            # Counted, not emitted: ordinals are whole-document list positions.
            scratch = {
                "order": 0, "in_references": state["in_references"], "entries": [], "entry_count": state["entry_count"],
                "scratch": True, "pred": state.get("pred"),
                "furniture": furniture,
            }
            build_page_blocks(number, text, 0, sha256_text(text), scratch, text)
            state["in_references"], state["entry_count"] = scratch["in_references"], scratch["entry_count"]
            state["pred"] = scratch["pred"]

    extractor_options: dict[str, Any] = {
        "image_ocr": use_ocr,
        "pymupdf4llm": {
            "function": "to_markdown", "page_chunks": True, "header_footer": "package defaults",
            "write_images": True, "image_format": "png", "image_size_limit": 0.05, "dpi": 150,
        },
        "pymupdf4llm_version": pymupdf4llm.__version__,
        "pymupdf_version": pymupdf.VersionBind,
        "observer": f"{OBSERVER_NAME}/{OBSERVER_VERSION}",
        "zotero_pdf_text_version": _package_version(),
        "zotero_pdf_text_git": _package_git_describe(),
    }
    if use_ocr:
        extractor_options["image_ocr_model"] = ocr_model
    from zotero_pdf_text import converter

    extractor = {
        "tool": converter.PRIMARY_EXTRACTION_TOOL,
        "name": converter.PRIMARY_EXTRACTION_TOOL,
        "version": f"pymupdf4llm {pymupdf4llm.__version__} / pymupdf {pymupdf.VersionBind}",
        "options": extractor_options,
    }
    opt_hash = options_sha256(extractor_options)
    pdf_sha = sha256_bytes(pdf_bytes)
    complete = selected == list(range(1, page_count + 1))
    identity: dict[str, Any] = {"tool": extractor["tool"], "version": extractor["version"], "options_sha256": opt_hash}
    if ocr_model:
        identity["model"] = ocr_model
        extractor["model"] = ocr_model
    tag = "whole" if complete else "p" + "-".join(str(n) for n in selected[:8])
    observation: dict[str, Any] = {
        "schema_version": 1,
        "record_kind": "observation",
        "record_id": f"obs-{pdf_sha[:12]}-{opt_hash[:8]}-{tag}"[:128],
        "document": {"pdf_sha256": pdf_sha, "title": title, "page_count": page_count},
        "scope": {"kind": "complete_document" if complete else "pages", "physical_pages": selected},
        "pages": page_entries,
        "blocks": blocks,
        "provenance": {
            "produced_by": identity,
            "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        },
    }
    if state["entries"]:
        observation["references"] = {"entries": state["entries"], "markers": []}
    elapsed = time.perf_counter() - started
    validate_record(observation)
    return ObservationResult(observation=observation, markdown=markdown, extractor=extractor, elapsed_s=elapsed)
