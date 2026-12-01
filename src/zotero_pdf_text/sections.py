"""Section roles for converted Markdown: front matter, body, reference list, appendix (#81).

Every character of a document gets one role. Chunks never cross a role boundary (see
``fts._chunk_text``), so each chunk carries exactly one role and a search can include or leave out
reference lists.

Roles:

- ``front_matter``: text before the first heading, and the title, abstract and keyword sections
  that open a document.
- ``references``: a reference list or bibliography, found by its heading (in English or German)
  or, without one, by a run of reference-entry paragraphs late in the document.
- ``appendix``: appendices, supplementary material and back-of-book indexes.
- ``body``: everything else.

Confidence is ``high`` or ``medium`` for a detected role. A candidate that did not pass its checks
(a "Literature" heading over ordinary prose, a short unheaded list) stays ``body`` with confidence
``low``, so a wrong exclusion can be seen and diagnosed instead of silently dropping text. Plain
body text has an empty confidence.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

SectionRole = Literal["front_matter", "body", "references", "appendix"]
SECTION_ROLES: tuple[SectionRole, ...] = ("front_matter", "body", "references", "appendix")
SectionConfidence = Literal["high", "medium", "low", ""]

# Heading names of a reference list. Shared with the extraction observer
# (benchmarks/extraction/observe.py), so the index and the extraction scorer agree on what a
# reference heading is. Leading markup, numbering and trailing punctuation are tolerated.
REFERENCES_HEADING_RE = re.compile(
    r"^[\s#>*_]*(?:\d+(?:\.\d+)*\.?\s*|[ivx]+\.\s*)?"
    r"(?:references?|reference list|bibliograph(?:y|ie)|literature(?: cited)?|cited literature|works cited"
    r"|literatur(?:verzeichnis)?|(?:\w+ ){1,2}literatur"
    r"|quellen(?:verzeichnis)?|further reading|(?:suggested|recommended) readings?)"
    r"[\s*_.:]*$",
    re.I,
)
_APPENDIX_HEADING_RE = re.compile(
    r"^(?:[a-z]\s+)?(?:\w+\s+)?(?:appendix|appendices|anhang)\b"
    r"|^(?:supplementary|supplemental|supporting|online) (?:material|materials|information|methods|supplement)\b"
    r"|^online supplement\b"
    r"|^(?:author |subject |name )?index$|^(?:stichwort|sach|personen|namens)verzeichnis$|^(?:sach)?register$",
    re.I,
)
_FRONT_HEADING_RE = re.compile(
    r"^(?:abstract|summary|keywords?|key words|highlights|author note|article info(?:rmation)?|article history"
    r"|zusammenfassung|schlüsselwörter|schlagwörter)\b",
    re.I,
)
# A heading that opens the main text; front matter never extends past one.
_BODY_START_RE = re.compile(r"^(?:introduction|einleitung|background|chapter\b|kapitel\b|part\b|teil\b)", re.I)
_NUMBERING_RE = re.compile(r"^(?:\d+(?:\.\d+)*\.?|[ivxlc]+\.|[a-z]\.)\s+", re.I)

# The plain-text fallback (_extract_markdown) puts this line before every page; it looks like a
# heading but is not document structure. fts uses the same pattern.
FALLBACK_PAGE_MARKER_RE = re.compile(r"## Page \d+")
_PARAGRAPH_BREAK_RE = re.compile(r"\n[ \t]*\n")
_ENTRY_MARKER_RE = re.compile(r"^\s*(?:[-*+•]\s+(?:\[\d{1,4}\]|\d{1,4}[.)]?)|\[\d{1,4}\]|\d{1,4}[.)])\s+")
_LIST_BULLET_RE = re.compile(r"^\s*[-*+•]\s+")
_YEAR_RE = re.compile(r"(?<![\d/.])(?:1[6-9]|20)\d{2}[a-z]?(?![\d/])|\bin press\b|\bn\.\s?d\.", re.I)
_UPPER = "A-ZÀ-Þ"
_AUTHOR_START_RE = re.compile(
    # Surname, I.  |  Surname, Firstname  |  Surname IJ,  |  I. Surname  |  Firstname [I.] Surname, ...
    rf"^[{_UPPER}][\w'’\-]+(?: [\w'’\-]+)?,\s*(?:[{_UPPER}]\s?\.|[{_UPPER}][a-zß-ÿ]+)"
    rf"|^[{_UPPER}][\w'’\-]+ [{_UPPER}]{{1,3}}\.?(?:,| and | & )"
    # Surname IJ. Title (Vancouver without a comma after the initials)
    rf"|^[{_UPPER}][\w'’\-]+ [{_UPPER}]{{1,3}}\. [{_UPPER}0-9]"
    rf"|^(?:[{_UPPER}]\.\s*-?)+\s?[{_UPPER}][\w'’\-]+"
    rf"|^[{_UPPER}][a-zß-ÿ]+ (?:[{_UPPER}]\.? )?[{_UPPER}][\w'’\-]+(?:,| and | & )"
)
_DOI_RE = re.compile(r"10\.\d{4,9}/|\bdoi:|doi\.org", re.I)
MIN_ENTRY_CHARS = 25
MAX_ENTRY_CHARS = 1500

# A headed reference list needs this share of entry-like paragraphs; a section after it without
# a reference heading needs the higher share to continue the list.
HEADED_ENTRY_SHARE = 0.3
CONTINUATION_ENTRY_SHARE = 0.5
# An unheaded list: at least this many entries starting in the last part of the document. Fewer
# (down to MIN_UNHEADED_CANDIDATE) is reported as a low-confidence candidate and stays body.
MIN_UNHEADED_ENTRIES = 8
MIN_UNHEADED_CANDIDATE = 5
UNHEADED_START_FRACTION = 0.4
# Front matter covers at most this share of a document.
MAX_FRONT_MATTER_FRACTION = 0.3


@dataclass(frozen=True)
class Heading:
    start: int
    level: int
    title: str


@dataclass(frozen=True)
class Region:
    start: int
    role: SectionRole
    confidence: SectionConfidence


def normalize_heading(title: str) -> str:
    """Heading text without emphasis, HTML tags, numbering and trailing punctuation, lower-cased."""
    text = re.sub(r"<[^>]*>", " ", title)
    text = re.sub(r"[*_`~]+", " ", text)
    text = " ".join(text.split()).strip(" .:")
    return _NUMBERING_RE.sub("", text).lower()


def is_references_heading(title: str) -> bool:
    return bool(REFERENCES_HEADING_RE.match(normalize_heading(title)))


def looks_like_entry(paragraph: str) -> bool:
    """Whether one paragraph reads like a reference-list entry: a year plus an author or entry cue."""
    text = paragraph.strip()
    if not MIN_ENTRY_CHARS <= len(text) <= MAX_ENTRY_CHARS or not _YEAR_RE.search(text):
        return False
    numbered = _ENTRY_MARKER_RE.match(text)
    body = text[numbered.end():] if numbered else _LIST_BULLET_RE.sub("", text, count=1)
    body = body.lstrip("*_ ")
    # A DOI is a cue only in a short paragraph: prose citing "et al." or a DOI is not an entry.
    return bool(numbered or _AUTHOR_START_RE.match(body) or (len(text) <= 600 and _DOI_RE.search(text)))


def entry_share(text: str, start: int, end: int) -> tuple[float, int, int]:
    """(share of entry-like paragraphs, entries, paragraphs) between start and end, headings excluded."""
    paragraphs = [p for p in _paragraphs(text, start, end) if not p[2].lstrip().startswith("#")]
    paragraphs = [p for p in paragraphs if len(p[2].strip()) >= 20]
    if not paragraphs:
        return 0.0, 0, 0
    entries = sum(looks_like_entry(p[2]) for p in paragraphs)
    return entries / len(paragraphs), entries, len(paragraphs)


def classify_regions(text: str, headings: list[Heading]) -> list[Region]:
    """Role regions covering ``text``, in order; each runs until the next region's start.

    ``headings`` are the document's Markdown headings in order (code-fence and page-marker lines
    already removed). The first region always starts at 0.
    """
    length = len(text)
    if not text:
        return [Region(0, "body", "")]
    bounds = [h.start for h in headings] + [length]
    # Per heading section: its role decision. Index 0 of `labels` is the preamble before any heading.
    labels: list[tuple[SectionRole, SectionConfidence]] = [("body", "")] * (len(headings) + 1)
    in_references = False
    appendix_level: int | None = None
    # A reference heading with nothing under it ("Literatur" directly above "Zitierte Literatur")
    # is decided by the section after it.
    empty_reference_headings: list[int] = []
    # An empty heading inside a list (a page number set as a heading) continues it only when the
    # next section does; an empty chapter title after a list does not.
    empty_continuations: list[int] = []
    for i, heading in enumerate(headings):
        name = normalize_heading(heading.title)
        sec_start, sec_end = heading.start, bounds[i + 1]
        if REFERENCES_HEADING_RE.match(name):
            share, entries, paragraphs = entry_share(text, sec_start, sec_end)
            if not paragraphs:
                empty_reference_headings.append(i)
                labels[i + 1] = ("references", "high")
                in_references = True
            elif share >= HEADED_ENTRY_SHARE and entries >= 1:
                labels[i + 1] = ("references", "high")
                in_references = True
            else:
                labels[i + 1] = ("body", "low")
                in_references = False
            appendix_level = None
            continue
        if _APPENDIX_HEADING_RE.match(name):
            labels[i + 1] = ("appendix", "medium")
            in_references = False
            appendix_level = heading.level
            continue
        if in_references and not _BODY_START_RE.match(name):
            share, _entries, paragraphs = entry_share(text, sec_start, sec_end)
            if not paragraphs:
                empty_continuations.append(i)
                labels[i + 1] = ("references", "medium")
                continue
            if share >= CONTINUATION_ENTRY_SHARE:
                labels[i + 1] = ("references", "medium")
                continue
        in_references = False
        if appendix_level is not None:
            if heading.level > appendix_level and not _BODY_START_RE.match(name):
                labels[i + 1] = ("appendix", "medium")
                continue
            appendix_level = None
    for i in reversed(empty_continuations):
        if i + 2 >= len(labels) or labels[i + 2][0] != "references":
            labels[i + 1] = ("body", "")
    for i in reversed(empty_reference_headings):
        if i + 2 >= len(labels) or labels[i + 2][0] != "references":
            labels[i + 1] = ("body", "low")
    _label_front_matter(text, headings, labels)

    regions: list[Region] = []
    starts = [0] + [h.start for h in headings]
    for start, (role, confidence) in zip(starts, labels):
        # One region per role run; for body, a low-confidence candidate stays its own region so
        # it can be reported. A merged run keeps the confidence of its first section.
        if regions and regions[-1].role == role and (role != "body" or regions[-1].confidence == confidence):
            continue
        if regions and start == regions[-1].start:
            regions[-1] = Region(start, role, confidence)
            continue
        regions.append(Region(start, role, confidence))
    if not any(r.role == "references" for r in regions):
        regions = _with_unheaded_references(text, regions)
    return regions


def _label_front_matter(
    text: str, headings: list[Heading], labels: list[tuple[SectionRole, SectionConfidence]]
) -> None:
    """Label the opening of a document as front matter, given positive evidence only.

    The evidence is an abstract/keywords heading in the opening, or an introduction-like heading
    that ends it. Without either nothing is labelled, so a document whose structure is unclear
    keeps its opening as body text and is chunked as before.
    """
    if not headings:
        return
    limit = len(text) * MAX_FRONT_MATTER_FRACTION
    first = headings[0].start
    if first > limit:
        return
    tentative: list[tuple[int, SectionConfidence]] = []
    if text[:first].strip():
        tentative.append((0, "medium"))
    evidence = False
    for i, heading in enumerate(headings):
        if labels[i + 1][0] != "body" or heading.start > limit:
            break
        name = normalize_heading(heading.title)
        if _BODY_START_RE.match(name):
            evidence = True
            break
        if _FRONT_HEADING_RE.match(name):
            tentative.append((i + 1, "high"))
            evidence = True
            continue
        # The document's first heading is usually its title; it is front matter only while short
        # (title, authors, affiliations).
        end = headings[i + 1].start if i + 1 < len(headings) else len(text)
        if i == 0 and end - heading.start <= 1500 and heading.start <= len(text) * 0.05:
            tentative.append((i + 1, "medium"))
            continue
        break
    if evidence:
        for index, confidence in tentative:
            labels[index] = ("front_matter", confidence)


def _with_unheaded_references(text: str, regions: list[Region]) -> list[Region]:
    """Find a reference list without a heading: a run of entry paragraphs late in the document.

    The run is searched backwards from the start of the first appendix region (else the end of
    the document), tolerating short non-entry paragraphs (page furniture, wrapped entry lines).
    """
    end = next((r.start for r in regions if r.role == "appendix"), len(text))
    paragraphs = _paragraphs(text, 0, end)
    run_start: int | None = None
    entries = considered = gap = 0
    skipped_tail = 0
    for p_start, _p_end, paragraph in reversed(paragraphs):
        stripped = paragraph.strip()
        if not stripped:
            continue
        if FALLBACK_PAGE_MARKER_RE.fullmatch(stripped):
            # The plain-text fallback's page markers are not structure; a list continues across them.
            continue
        if stripped.startswith("#"):
            break
        if looks_like_entry(stripped):
            entries += 1
            considered += 1
            gap = 0
            run_start = p_start
            continue
        if run_start is None:
            # Trailing boilerplate after the list (publisher notes, page furniture).
            skipped_tail += len(stripped)
            if skipped_tail > 3000:
                break
            continue
        gap += 1
        considered += 1
        if gap > 2 or len(stripped) > 400:
            break
    if run_start is None or entries < MIN_UNHEADED_CANDIDATE or run_start < len(text) * UNHEADED_START_FRACTION:
        return regions
    if entries / considered < CONTINUATION_ENTRY_SHARE:
        return regions
    region = (
        Region(run_start, "references", "medium")
        if entries >= MIN_UNHEADED_ENTRIES
        else Region(run_start, "body", "low")
    )
    return _insert_region(regions, region, end, len(text))


def _insert_region(regions: list[Region], region: Region, end: int, length: int) -> list[Region]:
    """Overlay region over [region.start, end); the role in force at end resumes after it."""
    out = [r for r in regions if r.start < region.start] + [region]
    tail = [r for r in regions if r.start >= end]
    if end < length and (not tail or tail[0].start != end):
        resume = region_at(regions, end)
        out.append(Region(end, resume.role, resume.confidence))
    return out + tail


def _paragraphs(text: str, start: int, end: int) -> list[tuple[int, int, str]]:
    spans: list[tuple[int, int, str]] = []
    pos = start
    for match in _PARAGRAPH_BREAK_RE.finditer(text, start, end):
        spans.append((pos, match.start(), text[pos:match.start()]))
        pos = match.end()
    if pos < end:
        spans.append((pos, end, text[pos:end]))
    # A paragraph's offset points at its first non-blank character. Entries separated by single
    # newlines are split apart at each line that opens an entry, so a list without blank lines is
    # still counted entry by entry.
    out = []
    for p_start, p_end, paragraph in spans:
        for u_start, u_end in _entry_units(paragraph):
            unit = paragraph[u_start:u_end]
            lead = len(unit) - len(unit.lstrip())
            out.append((p_start + u_start + lead, p_start + u_end, unit))
    return out


def _entry_units(paragraph: str) -> list[tuple[int, int]]:
    """(start, end) offsets of the paragraph's parts, split before every line that opens an entry."""
    starts = [0]
    offset = 0
    # Split on newlines only: str.splitlines also splits at U+2028 and other separators in text.
    for line in paragraph.split("\n"):
        if offset and line.strip() and _opens_entry(line):
            starts.append(offset)
        offset += len(line) + 1
    return [(a, b) for a, b in zip(starts, starts[1:] + [len(paragraph)])]


def _opens_entry(line: str) -> bool:
    text = line.strip()
    if _ENTRY_MARKER_RE.match(text):
        return True
    body = _LIST_BULLET_RE.sub("", text, count=1).lstrip("*_ ")
    return bool(_AUTHOR_START_RE.match(body) and _YEAR_RE.search(text))


def region_at(regions: list[Region], offset: int) -> Region:
    current = regions[0]
    for region in regions:
        if region.start > offset:
            break
        current = region
    return current
