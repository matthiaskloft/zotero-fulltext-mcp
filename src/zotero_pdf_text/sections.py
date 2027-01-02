"""Section roles for converted Markdown: front matter, body, reference list, appendix (#81).

Every character of a document gets one role. Chunks never cross a role boundary (see
``fts._chunk_text``), so each chunk carries exactly one role and a search can include or leave out
reference lists.

Roles:

- ``front_matter``: text before the first heading, and the title, abstract and keyword sections
  that open a document.
- ``references``: a reference list or bibliography, found by its heading (in English or German)
  or, without one, by a run of reference-entry paragraphs late in the document, also inside an
  appendix or just before a headed list (two-column layouts put part of a list before its
  heading). Non-list text after a headed list's last entry (tables, figure captions, author
  biographies, licence notes) is cut off and stays body.
- ``appendix``: appendices, supplementary material and back-of-book indexes.
- ``body``: everything else.

Confidence is ``high`` or ``medium`` for a detected role. A candidate that did not pass its checks
(a "Literature" heading over ordinary prose, a short unheaded list) stays ``body`` with confidence
``low``, so a wrong exclusion can be seen and diagnosed instead of silently dropping text. Plain
body text has an empty confidence.
"""

from __future__ import annotations

import bisect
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
    r"^[\s#>*_]*(?:\d+(?:\.\d+)*\.?\s*|[ivx]+\.\s*|[a-z]\s+)?"
    r"(?:references?|reference list|bibliograph(?:y|ie)|literature(?: cited)?|cited literature|works cited"
    r"|(?:selected|key|important|additional|general|other) references"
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
_NON_SPACE_RE = re.compile(r"\S")
# An entry number: [12], 12. or 12), or a citation label such as [Ant1]; possibly bold ("**12.**"),
# after a list bullet or a blockquote marker.
_ENTRY_NUMBER = r"(?:\[\d{1,4}\]|\[[A-Z][A-Za-z+]{0,7}\d{0,4}[a-z]?\]|\d{1,4}[.)])"
_ENTRY_MARKER_RE = re.compile(
    rf"^\s*(?:>\s*)*(?:[-*+•]\s+[*_]{{0,2}}(?:{_ENTRY_NUMBER}|\d{{1,4}})|[*_]{{0,2}}{_ENTRY_NUMBER})[*_]{{0,2}}\s+"
)
_LIST_BULLET_RE = re.compile(r"^\s*(?:>\s*)*(?:[-*+•]\s+)?")
# Letters set apart by spaces, as some journals print headings: "R E F E R E N C E S".
_SPACED_LETTERS_RE = re.compile(r"[^\W\d_]{1,5}(?: [^\W\d_]{1,5}){2,}")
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
# Where one entry follows another inside a paragraph: after a sentence end, an author with
# initials (Surname, I. | Surname IJ, | I. Surname). Full first names are left out: prose sentences
# open the same way ("However, Smith ...").
_INLINE_SURNAME_RE = re.compile(
    rf"(?<=[.)\]]) (?=[{_UPPER}][\w'’\-]+(?: [\w'’\-]+)?,\s*[{_UPPER}]\s?\."
    rf"|[{_UPPER}][\w'’\-]+ [{_UPPER}]{{1,3}}\.?(?:,| and | & ))"
)
# The I. Surname form is found a whole chain of initials at a time (see _inline_author_starts):
# a lookahead would read the rest of a long chain again from every initial in it. The possessive
# quantifiers change no match, as a surname can never start at anything they give back.
_INITIALS_CHAIN_RE = re.compile(rf"(?:[{_UPPER}]\.\s*+-?+)++(\s?[{_UPPER}][\w'’\-]+)?")
_INLINE_INITIAL_RE = re.compile(rf"(?<=[.)\]]) (?=[{_UPPER}]\.)")
_DOI_RE = re.compile(r"10\.\d{4,9}/|\bdoi:|doi\.org", re.I)
_PAGE_RANGE_RE = re.compile(r"\d+\s?[-–—]\s?\d+|\bpp?\.\s?\d")
# A reference the author patterns miss (an institution as author, a Chicago-style entry): a
# parenthesized year near the start, or a year with a URL, DOI or publisher.
_EARLY_PAREN_YEAR_RE = re.compile(r"^.{0,120}?\((?:1[6-9]|20)\d{2}[a-z]?\)", re.S)
_PUBLICATION_CUE_RE = re.compile(r"https?://|\bwww\.|\bpress\b|\bverlag\b", re.I)
# Copyright and licence notes carry a year and a URL but are not references.
_LICENCE_RE = re.compile(r"©|\bcopyright\b|\blicen[cs]", re.I)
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
# A run of entries ending just before a headed list (at most MAX_ADJACENT_GAP_CHARS of page
# furniture in between) joins it from this many entries.
MIN_ADJACENT_ENTRIES = 3
MAX_ADJACENT_GAP_CHARS = 300
ADJACENT_SCAN_CHARS = 20000
# Text after a list's last entry is cut off from its first paragraph of MIN_TAIL_PARAGRAPH_CHARS,
# when the cut text has at least MIN_TAIL_CHARS and at most MAX_TAIL_CITATIONS_PER_1000 years or
# DOIs per 1000 characters (entries have several).
MIN_TAIL_PARAGRAPH_CHARS = 200
MIN_TAIL_CHARS = 500
# A run of entries keeps up to two following paragraphs of at most this length (a wrapped entry).
MAX_CONTINUATION_CHARS = 200
MAX_TAIL_CITATIONS_PER_1000 = 3
# Front matter covers at most this share of a document.
MAX_FRONT_MATTER_FRACTION = 0.3
# Only this much of a heading is read for its name. No section name is that long, and the heading
# patterns take quadratic time on one long crafted title ("# 1111…", "# <<<<…").
MAX_HEADING_TITLE_CHARS = 200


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
    """Heading text without emphasis, HTML tags, numbering and trailing punctuation, lower-cased.

    Reads the first MAX_HEADING_TITLE_CHARS characters of ``title`` only.
    """
    text = re.sub(r"<[^>]*>", " ", title[:MAX_HEADING_TITLE_CHARS])
    text = re.sub(r"[*_`~]+", " ", text)
    text = " ".join(text.split()).strip(" .:")
    name = _NUMBERING_RE.sub("", text).lower()
    if _SPACED_LETTERS_RE.fullmatch(name):
        joined = name.replace(" ", "")
        if REFERENCES_HEADING_RE.match(joined) or _APPENDIX_HEADING_RE.match(joined):
            return joined
    return name


def is_references_heading(title: str) -> bool:
    return bool(REFERENCES_HEADING_RE.match(normalize_heading(title)))


def looks_like_entry(paragraph: str) -> bool:
    """Whether one paragraph reads like a reference-list entry: a year plus an author or entry cue."""
    return bool(_entry_cue(paragraph))


def _entry_cue(paragraph: str) -> str:
    """"author" for an entry with an author or DOI cue, "number" for one with only an entry
    number, "" for no entry. A number plus a year also fits numbered notes and dated lists, so an
    entry run found without a heading needs mostly author cues."""
    text = paragraph.strip()
    if not MIN_ENTRY_CHARS <= len(text) <= MAX_ENTRY_CHARS:
        return ""
    numbered = _ENTRY_MARKER_RE.match(text)
    body = text[numbered.end():] if numbered else _LIST_BULLET_RE.sub("", text, count=1)
    body = body.lstrip("*_ ")
    # A DOI is a cue only in a short paragraph: prose citing "et al." or a DOI is not an entry.
    if _AUTHOR_START_RE.match(body) or (len(text) <= 600 and _DOI_RE.search(text)):
        cue = "author"
    elif numbered:
        cue = "number"
    else:
        return ""
    # The year is checked last: searching every prose paragraph for one is the costly part.
    return cue if _YEAR_RE.search(text) else ""


def _inline_author_starts(text: str) -> list[int]:
    """Offsets where an author with initials follows a sentence end inside a paragraph."""
    starts = {match.end() for match in _INLINE_SURNAME_RE.finditer(text)}
    for chain in _INITIALS_CHAIN_RE.finditer(text):
        # With a surname after the chain, every initial in it that follows a sentence end counts.
        if chain[1] is not None:
            inside = _INLINE_INITIAL_RE.finditer(text, max(chain.start() - 1, 0), chain.end())
            starts.update(match.end() for match in inside)
    return sorted(starts)


def _run_on_entries(paragraph: str) -> int:
    """Entries in one paragraph that runs a list together (line breaks lost in extraction), else 0.

    Pieces start at an author pattern right after a sentence end; at least three must carry a
    year and a page range or DOI (prose sentences opening with a name carry a year too), at no
    more than 600 characters each on average.
    """
    # Tags are removed up to the last ">" only: no "<" after it closes, and the pattern would read
    # on to the end from each of them.
    tagged = paragraph.rfind(">") + 1
    text = (re.sub(r"<[^>]*>", "", paragraph[:tagged]) + paragraph[tagged:]).strip()
    starts = [0] + _inline_author_starts(text)
    pieces = [text[a:b] for a, b in zip(starts, starts[1:] + [len(text)])]
    entries = sum(
        1 for piece in pieces
        if len(piece) <= MAX_ENTRY_CHARS and _YEAR_RE.search(piece)
        and (_PAGE_RANGE_RE.search(piece) or _DOI_RE.search(piece))
    )
    return entries if entries >= 3 and len(text) <= 600 * entries else 0


def entry_share(text: str, start: int, end: int, *, run_on: bool = False) -> tuple[float, int, int]:
    """(share of entry-like paragraphs, entries, paragraphs) between start and end, headings excluded.

    With ``run_on`` (a section already headed as a reference list), a paragraph that runs several
    entries together counts as that many entry paragraphs.
    """
    paragraphs = [p for p in _paragraphs(text, start, end) if not p[2].lstrip().startswith("#")]
    paragraphs = [p for p in paragraphs if len(p[2].strip()) >= 20]
    if not paragraphs:
        return 0.0, 0, 0
    entries = total = 0
    for _start, _end, paragraph in paragraphs:
        count = max(int(looks_like_entry(paragraph)), _run_on_entries(paragraph) if run_on else 0)
        entries += count
        total += max(count, 1)
    return entries / total, entries, total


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
            share, entries, paragraphs = entry_share(text, sec_start, sec_end, run_on=True)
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
            share, _entries, paragraphs = entry_share(text, sec_start, sec_end, run_on=True)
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

    starts = [0] + [h.start for h in headings]
    regions = _merge_regions([Region(start, role, confidence) for start, (role, confidence) in zip(starts, labels)])
    regions = _merge_regions(_trim_reference_tails(text, regions))
    return _with_entry_runs(text, regions)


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


def _trim_reference_tails(text: str, regions: list[Region]) -> list[Region]:
    """End each reference list after its last entry when non-list text follows (see _list_tail_start)."""
    out: list[Region] = []
    for region, end in zip(regions, [r.start for r in regions[1:]] + [len(text)]):
        out.append(region)
        if region.role == "references":
            cut = _list_tail_start(text, region.start, end)
            if cut is not None:
                out.append(Region(cut, "body", ""))
    return out


def _list_tail_start(text: str, start: int, end: int) -> int | None:
    """Where non-list text after a list's last entry starts, or None to keep the list as it is.

    Tables, figure captions, author biographies and licence notes often follow a list under the
    same heading. They are cut off from the first long paragraph after the last entry, but only
    when what is cut holds no entry and few years or DOIs. A dated reference the entry patterns
    miss (_dated_reference) counts as an entry, so such references stay in the list.
    """
    paragraphs = [p for p in _paragraphs(text, start, end) if p[2].strip()]
    last = max(
        (
            i for i, p in enumerate(paragraphs)
            if looks_like_entry(p[2]) or _run_on_entries(p[2]) or _dated_reference(p[2])
        ),
        default=None,
    )
    if last is None:
        return None
    cut = next(
        (
            p[0] for p in paragraphs[last + 1:]
            if len(p[2].strip()) >= MIN_TAIL_PARAGRAPH_CHARS and not p[2].lstrip().startswith("#")
        ),
        None,
    )
    if cut is None:
        return None
    tail = text[cut:end].strip()
    citations = len(_YEAR_RE.findall(tail)) + len(_DOI_RE.findall(tail))
    if len(tail) < MIN_TAIL_CHARS or citations * 1000 > MAX_TAIL_CITATIONS_PER_1000 * len(tail):
        return None
    return cut


def _dated_reference(paragraph: str) -> bool:
    """Whether a paragraph reads as a reference in a format the entry patterns miss: a
    parenthesized year near its start, or a year together with a URL, DOI or publisher."""
    text = paragraph.strip()
    if not MIN_ENTRY_CHARS <= len(text) <= MAX_ENTRY_CHARS or text.startswith(("#", "|")):
        return False
    if _LICENCE_RE.search(text):
        return False
    if _EARLY_PAREN_YEAR_RE.match(text):
        return True
    return bool(_YEAR_RE.search(text) and (_PUBLICATION_CUE_RE.search(text) or _DOI_RE.search(text)))


def _with_entry_runs(text: str, regions: list[Region]) -> list[Region]:
    """Label runs of entry paragraphs outside headed reference lists.

    A run in a body or appendix region is a reference list when it ends just before a headed list
    (at least MIN_ADJACENT_ENTRIES: two-column layouts put the start of a list before its heading)
    or, anywhere in the last part of the document, when it has at least MIN_UNHEADED_ENTRIES. In a
    document without any reference list, a body run of MIN_UNHEADED_CANDIDATE or more is reported
    as a low-confidence candidate. Most of a run's entries need an author or DOI cue, so numbered
    notes and dated lists do not qualify.
    """
    length = len(text)
    bounds = [r.start for r in regions[1:]] + [length]
    found: list[tuple[Region, int]] = []
    candidates: list[tuple[Region, int]] = []
    for i, (region, end) in enumerate(zip(regions, bounds)):
        if region.role not in ("body", "appendix"):
            continue
        before_list = i + 1 < len(regions) and regions[i + 1].role == "references" and regions[i + 1].confidence == "high"
        late = end > length * UNHEADED_START_FRACTION
        if not late and not before_list:
            continue
        # Early in a document only a run next to the heading counts, so only the end is scanned.
        scan_start = region.start if late else max(region.start, end - ADJACENT_SCAN_CHARS)
        # Read once for all the region's runs: stripping the rest of it per run is quadratic.
        text_end = region.start + len(text[region.start:end].rstrip())
        for run_start, run_end, entries, considered, cited in _entry_runs(text, scan_start, end):
            if entries < considered * CONTINUATION_ENTRY_SHARE or cited * 2 < entries:
                continue
            after = _NON_SPACE_RE.search(text, run_end, end)
            gap = text_end - after.start() if after else 0
            if before_list and entries >= MIN_ADJACENT_ENTRIES and gap <= MAX_ADJACENT_GAP_CHARS:
                # The run joins the headed list and takes its confidence.
                found.append((Region(run_start, "references", "high"), end))
            elif run_start < length * UNHEADED_START_FRACTION:
                continue
            elif entries >= MIN_UNHEADED_ENTRIES:
                found.append((Region(run_start, "references", "medium"), run_end))
            elif entries >= MIN_UNHEADED_CANDIDATE and region.role == "body":
                candidates.append((Region(run_start, "body", "low"), run_end))
    if not found and not any(r.role == "references" for r in regions):
        found = candidates
    return _merge_regions(_overlay(regions, found, length))


def _overlay(regions: list[Region], found: list[tuple[Region, int]], length: int) -> list[Region]:
    """Overlay each (region, end) of ``found`` (in order, not overlapping) over [region.start, end);
    the role in force at end resumes after it. One pass, so many overlays stay linear."""
    out: list[Region] = []
    i = 0
    current = regions[0]
    for region, end in found:
        while i < len(regions) and regions[i].start < region.start:
            current = regions[i]
            out.append(current)
            i += 1
        out.append(region)
        while i < len(regions) and regions[i].start < end:
            current = regions[i]
            i += 1
        if end < length and (i == len(regions) or regions[i].start != end):
            out.append(Region(end, current.role, current.confidence))
    return out + regions[i:]


def _entry_runs(text: str, start: int, end: int) -> list[tuple[int, int, int, int, int]]:
    """(start, end, entries, paragraphs considered, entries with an author cue) per run of entries.

    A run tolerates up to two short non-entry paragraphs in a row (page furniture, wrapped entry
    lines) and the plain-text fallback's page markers; a heading or a long paragraph ends it. Up
    to two short paragraphs right after the last entry (the rest of a wrapped entry: publisher,
    URL) stay in the run.
    """
    runs: list[tuple[int, int, int, int, int]] = []
    # start, end, entries, considered, cited, current gap, end including continuation lines
    run: list[int] | None = None
    for p_start, p_end, paragraph in _paragraphs(text, start, end):
        stripped = paragraph.strip()
        if not stripped or FALLBACK_PAGE_MARKER_RE.fullmatch(stripped):
            continue
        cue = "" if stripped.startswith("#") else _entry_cue(stripped)
        if cue:
            if run is None:
                run = [p_start, p_end, 0, 0, 0, 0, p_end]
            run[1] = run[6] = p_end
            run[2] += 1
            run[3] += 1 + run[5]
            run[4] += cue == "author"
            run[5] = 0
            continue
        if run is None:
            continue
        run[5] += 1
        if stripped.startswith("#") or run[5] > 2 or len(stripped) > 400:
            runs.append((run[0], run[6], run[2], run[3], run[4]))
            run = None
        elif len(stripped) <= MAX_CONTINUATION_CHARS and (run[5] == 1 or run[6] > run[1]):
            run[6] = p_end
    if run is not None:
        runs.append((run[0], run[6], run[2], run[3], run[4]))
    return runs


def _merge_regions(regions: list[Region]) -> list[Region]:
    """One region per role run; for body, a low-confidence candidate stays its own region so it can
    be reported. A merged run keeps the confidence of its first region."""
    def same_run(previous: Region, region: Region) -> bool:
        return previous.role == region.role and (region.role != "body" or previous.confidence == region.confidence)

    out: list[Region] = []
    for region in regions:
        if out and same_run(out[-1], region):
            continue
        if out and region.start == out[-1].start:
            # The region replaces an empty one, and may continue the run before it.
            out.pop()
            if out and same_run(out[-1], region):
                continue
        out.append(region)
    return out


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
    return regions[max(bisect.bisect_right(regions, offset, key=lambda region: region.start) - 1, 0)]
