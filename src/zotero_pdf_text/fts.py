from __future__ import annotations

import bisect
import contextlib
import functools
import hashlib
import html
import json
import math
import os
import re
import sqlite3
import unicodedata
from dataclasses import asdict, dataclass, replace
from dataclasses import field as dataclass_field
from pathlib import Path
from typing import Iterable, Literal, TypedDict, cast

from ._atomic import replace_with_retry
from .identity import extract_isbns, normalize_doi_identifier, normalize_isbn
from .pages import PageMap, page_range, validate_page_map
from .quality import detect_language, quality_signals_json, score_extraction
from .search_text import (
    COMBINING_MARKS,
    SEARCH_NORMALIZATION_VERSION,
    normalize_for_search,
    normalize_with_offsets,
    query_term_tokens,
)
from .sections import FALLBACK_PAGE_MARKER_RE, SECTION_ROLES, Heading, Region, classify_regions, region_at
from .zotero_db import read_only_uri


# Chunks follow document structure (see _chunk_text): headings first, then paragraphs, then
# sentences, within this budget. overlap_chars applies only where one paragraph has to be split.
CHUNKING_STRATEGY = "structure-v2"
# Strategies whose chunk_chars/overlap_chars mean the same budget as the current one, so a library
# deliberately built with custom sizes keeps them across the upgrade. structure-v2 added section-
# role boundaries (#81) to structure-v1.
COMPATIBLE_CHUNKING_STRATEGIES = frozenset({"structure-v1", CHUNKING_STRATEGY})
DEFAULT_CHUNK_CHARS = 1500
DEFAULT_OVERLAP_CHARS = 150
# A section shorter than chunk_chars // this (a heading followed directly by a subheading, a
# two-line abstract) is merged into the section after it instead of becoming a chunk of its own.
MIN_SECTION_CHARS_FRACTION = 4
MAX_HEADING_PATH_CHARS = 300
MAX_QUERY_CHARS = 1_000
MAX_QUERY_TERMS = 20
MAX_QUERY_TERM_CHARS = 64
MAX_SEARCH_RESULTS = 100
SearchMode = Literal["all_terms", "any_terms", "phrase", "near"]
SEARCH_MODES = frozenset({"all_terms", "any_terms", "phrase", "near"})
# search_mode "near": every term within this many tokens of the others (FTS5 NEAR). The default is
# FTS5's own; the maximum keeps "near" meaningfully narrower than all_terms over a whole chunk.
DEFAULT_NEAR_DISTANCE = 10
MAX_NEAR_DISTANCE = 100
# A query term may end in "*" to match every indexed token starting with it. Short prefixes would
# match a large share of the vocabulary, so a prefix needs at least this many word characters.
MIN_PREFIX_CHARS = 3
PREFIX_MARKER = "*"
# Where Unicode keeps the non-word symbols whose NFKC form holds a word character (900 of them in
# Unicode 15; a scan of every code point finds none outside these ranges).
_COMPATIBILITY_SYMBOL_RANGES = ((0xA0, 0x400), (0x1E00, 0x3400), (0xA700, 0xA800), (0xFB00, 0xFFF0), (0x1F100, 0x1F300))


# A word, optionally followed by a "*" that is not itself followed by a word character, so
# "psychometr*" is a prefix term while "a*b" stays the two plain terms it always was.
@functools.lru_cache(maxsize=1)
def _term_patterns() -> tuple[re.Pattern[str], re.Pattern[str]]:
    r"""Query and filter word patterns: \w, combining marks, and symbols whose NFKC holds a word.

    The index stores "10㎏" as "10kg" and "™" as "TM", so those symbols must stay part of a term
    rather than separate it (an index built before normalization reads them as separators either
    way). Combining marks stay too, so a decomposed "ガイド" is one term that NFKC composes
    to "ガイド" instead of two terms "カ" and "イド"; an index built before normalization tokenizes
    the kept term exactly as it tokenized the text. Built on first use.
    """
    symbols = "".join(
        re.escape(char)
        for low, high in _COMPATIBILITY_SYMBOL_RANGES
        for code in range(low, high)
        if not re.match(r"\w", char := chr(code))
        and re.search(r"\w", unicodedata.normalize("NFKC", char))
    )
    word = rf"(?:\w|[{COMBINING_MARKS}]|[{symbols}])+"
    return re.compile(word + r"(?:\*(?!\w))?"), re.compile(word)


def split_search_terms(value: str) -> list[str]:
    """The words of a query or filter as search_fts counts them, without prefix markers."""
    return _term_patterns()[1].findall(value)


# unicode61 splits words at "_" (Python's \w does not), so the prefix FTS5 actually sees is the
# part after the last underscore; that part is what MIN_PREFIX_CHARS counts.
_UNICODE61_SEPARATOR_RE = re.compile(r"_+")
# Starting guess for how many characters consecutive stored chunks advance by. An index is not
# required to have been built with the default chunk_chars/overlap_chars, so this is only an
# initial estimate for the first fetch in _fetch_covering_chunks below, never assumed correct.
# Structure-based chunks end at paragraph boundaries, so they are usually shorter than the budget.
_CHUNK_ADVANCE_CHARS_ESTIMATE = max(DEFAULT_CHUNK_CHARS // 2, 1)
_MAX_CHUNK_FETCH_ITERATIONS = 6
DEFAULT_CONTEXT_RECORD_LIMIT = 50
# Longer than any real image path; bounds the per-request link scan (see image_destination_spans).
MAX_IMAGE_DESTINATION_CHARS = 1024


@dataclass(frozen=True)
class FtsBuildSummary:
    database: str
    source_jsonl: str
    records: int
    chunks: int
    total_chars: int
    total_words: int

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class SearchResult:
    zotero_parent_key: str
    zotero_attachment_key: str
    title: str
    creators: str
    year: str
    doi: str
    citation_key: str
    snippet: str
    score: float
    chunk_index: int
    start_char: int
    end_char: int
    markdown_sha256: str
    chunk_sha256: str
    matched_fields: list[str]
    source_path: str
    markdown_path: str
    extraction_tool: str
    classification: str
    identity_status: str
    identity_rule: str
    has_math: bool
    page_start: int | None = None
    page_end: int | None = None
    heading_path: str = ""
    section_role: str = ""
    # Set only by the abstract and tags filters: the record's tags that matched an entry (as
    # stored in Zotero), and an excerpt of the Zotero abstract around the matched words.
    matched_tags: list[str] = dataclass_field(default_factory=list)
    abstract_snippet: str = ""

    def to_dict(self) -> dict[str, object]:
        data = asdict(self)
        # Present only when the abstract or tags filter applied, so other output is unchanged.
        if "tags" not in self.matched_fields:
            del data["matched_tags"]
        if "abstract" not in self.matched_fields:
            del data["abstract_snippet"]
        return data


@dataclass(frozen=True)
class FullTextResult:
    zotero_parent_key: str
    zotero_attachment_key: str
    title: str
    creators: str
    year: str
    doi: str
    citation_key: str
    chunk_index: int | None
    start_char: int
    end_char: int
    total_chars: int
    markdown_sha256: str
    chunk_sha256: str | None
    chunk_count: int
    previous_chunk_index: int | None
    next_chunk_index: int | None
    has_more: bool | None
    stored_chunk_char_start: int | None
    stored_chunk_char_end: int | None
    truncated: bool
    text: str
    source_path: str
    markdown_path: str
    extraction_tool: str
    classification: str
    identity_status: str
    identity_rule: str
    has_math: bool

    page_start: int | None = None
    page_end: int | None = None
    heading_path: str = ""
    has_page_map: bool = False
    section_role: str = ""

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


class ChunkNotFoundError(LookupError):
    """Raised when an attachment exists but an exact chunk index does not."""


class PageMapUnavailableError(LookupError):
    """Raised when an attachment's text has no measured page boundaries to read a page by."""


class PageNotFoundError(LookupError):
    """Raised when an attachment has a page map but no text on the requested physical page."""


@dataclass(frozen=True)
class PageResult:
    zotero_parent_key: str
    zotero_attachment_key: str
    title: str
    creators: str
    year: str
    doi: str
    citation_key: str
    page: int
    previous_page: int | None
    next_page: int | None
    start_char: int
    end_char: int
    stored_page_char_start: int
    stored_page_char_end: int
    page_sha256: str
    truncated: bool
    text: str
    markdown_sha256: str
    extraction_tool: str
    classification: str
    identity_status: str
    has_math: bool

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


class StaleLocatorError(LookupError):
    """Raised when a caller's source locator names content the index no longer holds.

    A locator carries the ``markdown_sha256`` its character offsets were measured against. If the
    attachment has since been reconverted -- by a math-OCR pass, an image-OCR enrichment, or a
    plain reconversion -- those offsets now address different text, and the chunk at that index is
    no longer the passage the caller cited. The attachment still exists, so this is neither
    ``KeyError`` nor ``ChunkNotFoundError``: it is a specific, recoverable staleness that the
    caller repairs by searching again.
    """

    def __init__(self, message: str, *, expected: str, actual: str) -> None:
        super().__init__(message)
        self.expected = expected
        self.actual = actual


class DuplicateAttachmentKeyError(ValueError):
    """Raised when an index build encounters the same zotero_attachment_key twice.

    Duplicate keys would make get_fulltext return an arbitrary row for that attachment, so the
    build refuses instead of publishing an ambiguous index.
    """


def chunk_sha256(text: str) -> str:
    """Hash one stored chunk's text, deriving what a document-level hash cannot express.

    Not stored as a column. `chunks.text` is already on disk, so this is computable by any reader
    from an index built by any version -- adding a column would instead force every existing index
    to be rebuilt before a caller could use chunk-level verification at all. Search computes it
    only for the rows it actually returns, inside the query that already reads their stored text.
    """
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class IndexSchemaUnsupportedError(RuntimeError):
    """Raised when a SQLite file is not (or is no longer) a supported full-text index."""


_REQUIRED_TABLES = frozenset({"metadata", "chunks", "chunks_fts"})
# Optional second FTS5 index over the same rows, tokenized with the Porter stemmer (English). It is
# an external-content table reading its columns from chunks_fts, so it adds an index but no second
# copy of the text, and highlight()/snippet() return the same stored text. Absent from indexes
# built before stemming existed; search with stemming=True then raises StemmingUnavailableError.
STEMMED_FTS_TABLE = "chunks_fts_stemmed"


class StemmingUnavailableError(RuntimeError):
    """The index was built before the stemmed FTS table existed; a rebuild adds it."""


# Present (one row, the normalization version) when the FTS columns hold normalize_for_search()
# text (#138). An index built before has the source text in them; it stays searchable with the
# query terms as typed, and a rebuild adds normalized matching.
SEARCH_NORMALIZATION_TABLE = "search_normalization"
FTS_TOKENIZER = "unicode61 remove_diacritics 2"


# Added with structure-based chunking. Like the metadata columns that are not required, an index
# built before them stays readable: it reports no pages (see _page_schema) and a rebuild adds them.
PAGE_CHUNK_COLUMNS = ("page_start", "page_end", "heading_path")
# Added with section roles (#81); an index built before them reports an empty role, and a sections
# filter raises SectionsUnavailableError until a rebuild.
SECTION_CHUNK_COLUMNS = ("section_role", "section_confidence")
ChunkTuple = tuple[int, int, int, str, str, str, str]


class SectionsUnavailableError(RuntimeError):
    """The index was built before chunks carried section roles; a rebuild adds them."""


# Record-level search over Zotero metadata (#77 F), kept apart from the chunk tables so the
# abstract is indexed once per record rather than repeated on every chunk row. abstracts_fts has
# one row per record with a non-empty abstract (rowid = record_id) and a Porter-stemmed
# external-content sibling; tags_fts has one row per tag, so a tag phrase can never match across
# two tags. Absent from indexes built before them: the abstract and tags filters then raise
# AbstractSearchUnavailableError.
ABSTRACT_FTS_TABLE = "abstracts_fts"
STEMMED_ABSTRACT_FTS_TABLE = "abstracts_fts_stemmed"
TAG_FTS_TABLE = "tags_fts"
# Tag-shaped markup only (<p>, </i>, <jats:p>, <a href="...">): a bare "<" or ">" in prose such as
# "d < 0.2 ... n > 500" must survive.
_MARKUP_TAG_RE = re.compile(r"</?([A-Za-z][\w:.-]*)(?:\s[^<>]{0,200})?/?>")
# Inline formatting that can sit inside a word or formula (CO<sub>2</sub>); removed without a separator.
_INLINE_MARKUP_TAGS = frozenset(
    {"a", "abbr", "b", "bold", "code", "em", "i", "italic", "mark", "monospace", "s", "sc", "small",
     "span", "strike", "strong", "sub", "sup", "u", "underline"}
)


class AbstractSearchUnavailableError(RuntimeError):
    """The index was built before abstract and tag search existed; a rebuild adds them."""

_REQUIRED_METADATA_COLUMNS = frozenset(
    {
        "record_id",
        "zotero_parent_key",
        "zotero_attachment_key",
        "title",
        "creators",
        "year",
        "doi",
        "citation_key",
        "source_path",
        "markdown_path",
        "markdown_sha256",
        "extraction_tool",
        "char_count",
        "word_count",
        "page_count",
        "classification",
        "identity_status",
        "identity_rule",
        "has_math",
        "source_sha256",
        "indexed_at",
    }
)


def build_fts_index(
    index_jsonl: Path,
    output: Path,
    *,
    chunk_chars: int = DEFAULT_CHUNK_CHARS,
    overlap_chars: int = DEFAULT_OVERLAP_CHARS,
) -> FtsBuildSummary:
    if not index_jsonl.exists():
        raise FileNotFoundError(index_jsonl)
    _validate_chunking(chunk_chars, overlap_chars)
    output.parent.mkdir(parents=True, exist_ok=True)

    # Build into a same-directory temp file and only replace `output` via an atomic os.replace
    # once the build is complete and passes an integrity check. A crash or interruption mid-build
    # then leaves the previous `output` (if any) untouched and still queryable, rather than
    # destroyed by the old unlink-then-build-in-place approach.
    tmp_path = output.with_name(f".{output.name}.tmp-{os.getpid()}")
    tmp_path.unlink(missing_ok=True)
    try:
        con = sqlite3.connect(tmp_path)
        try:
            _create_schema(con)
            records = chunks = total_chars = total_words = 0
            seen_attachment_keys: set[str] = set()
            with index_jsonl.open("r", encoding="utf-8") as handle:
                for line in handle:
                    if not line.strip():
                        continue
                    record = json.loads(line)
                    attachment_key = str(record.get("zotero_attachment_key") or "")
                    if attachment_key:
                        if attachment_key in seen_attachment_keys:
                            raise DuplicateAttachmentKeyError(
                                f"Attachment key {attachment_key} appears more than once in "
                                f"{index_jsonl}; a duplicate key would make full-text retrieval "
                                "return an arbitrary row. Run 'zotero-pdf-text "
                                "find-duplicate-attachments' to locate the duplicates, then "
                                "remove the redundant JSONL record before rebuilding."
                            )
                        seen_attachment_keys.add(attachment_key)
                    records += 1
                    total_chars += int(record.get("char_count") or 0)
                    total_words += int(record.get("word_count") or 0)
                    record_id = _insert_metadata(con, record)
                    _insert_record_search(con, record_id, record)
                    record_text = record.get("text", "")
                    if not isinstance(record_text, str):
                        record_text = ""
                    image_spans = image_markup_spans(record_text)
                    page_map = validate_page_map(record.get("page_map"), len(record_text)) or None
                    _insert_pages(con, record_id, record_text, page_map)
                    for chunk in chunk_document(record_text, chunk_chars, overlap_chars):
                        chunks += 1
                        _insert_chunk(con, record_id, record, chunk, image_spans, page_map)
            con.commit()
        finally:
            con.close()

        _check_integrity(tmp_path)
        replace_with_retry(tmp_path, output)
    finally:
        # Suppress cleanup failures here so they never shadow a real exception from the build or
        # integrity check above (missing_ok=True already handles the common case where the
        # temp file no longer exists because the replace above succeeded).
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)

    return FtsBuildSummary(
        database=str(output),
        source_jsonl=str(index_jsonl),
        records=records,
        chunks=chunks,
        total_chars=total_chars,
        total_words=total_words,
    )


def _check_integrity(db_path: Path) -> None:
    con = sqlite3.connect(db_path)
    try:
        rows = con.execute("PRAGMA integrity_check").fetchall()
        # FTS5's own structural check of each stemmed external-content index.
        stemmed_tables = [STEMMED_FTS_TABLE] if has_stemmed_index(con) else []
        if has_record_search(con):
            stemmed_tables.append(STEMMED_ABSTRACT_FTS_TABLE)
        for table in stemmed_tables:
            if not rows or rows[0][0] != "ok":
                break
            try:
                con.execute(f"INSERT INTO {table}({table}) VALUES ('integrity-check')")
            except sqlite3.DatabaseError as exc:
                rows = [(f"{table}: {exc}",)]
    finally:
        con.close()
    if not rows or rows[0][0] != "ok":
        details = "; ".join(row[0] for row in rows) if rows else "no result"
        raise RuntimeError(f"FTS build failed integrity check: {details}")


def search_fts(
    db_path: Path,
    query: str | None = None,
    *,
    limit: int = 10,
    search_mode: SearchMode = "all_terms",
    attachment_key: str | None = None,
    author: str | None = None,
    title: str | None = None,
    citation_key: str | None = None,
    year_from: int | None = None,
    year_to: int | None = None,
    near_distance: int | None = None,
    stemming: bool = False,
    sections: Iterable[str] | None = None,
    abstract: str | None = None,
    tags: Iterable[str] | None = None,
) -> list[SearchResult]:
    """Search the index; with attachment_key, rank that one attachment's chunks instead.

    Global search keeps one best chunk per record. A within-attachment search returns up to `limit`
    distinct matching chunks ordered by score, then chunk_index, and matches body text only: a
    title or creator term would otherwise match every chunk of the attachment and return passages
    that are not evidence. It searches the same single record get_fulltext resolves for the key,
    so it never mixes records. An attachment key absent from the index raises KeyError, so it is
    distinguishable from no match.

    Optional filters narrow a global search before ranking and limits. author (matches the flat
    creators field, so every creator role including editors), title and citation_key each require
    all of their words in that one field (whole words, case- and diacritic-insensitive, no prefix
    or substring matching); when any of them is given, query matches body text only. A query may
    be omitted when at least one of those three is given, which returns records by metadata alone
    (hits then point at chunk 0 as a navigation start, not as evidence). year_from/year_to bound
    metadata.year inclusively and exclude records whose year is not a plain four-digit year. A
    year filter alone is rejected. Filters cannot be combined with attachment_key.

    Query terms (not filters) may end in "*" for prefix matching (at least MIN_PREFIX_CHARS
    characters before it, else the "*" is ignored as it always was; in phrase mode it counts only
    on the last term). Prefixes cannot be combined with stemming. search_mode "near" requires every
    term within near_distance tokens (default DEFAULT_NEAR_DISTANCE) of the others, between
    all_terms (anywhere in the chunk) and phrase (adjacent, in order); near_distance is rejected
    with any other mode.

    stemming=True matches query terms and filters by their English Porter stem (model, models,
    modeling; estimate, estimation), against the stemmed index built beside the exact one. Ranking
    weights, results shape and locators are the same; an index without that table raises
    StemmingUnavailableError.

    sections restricts hits to chunks with one of the given section roles (front_matter, body,
    references, appendix; see sections.py) and needs a query. When references is among them, the
    query matches body text only: every chunk's row repeats the paper's own title and creators, so
    a creators match on a reference-list chunk would return the cited author's own papers instead
    of papers citing them. Without references it is a pure filter on the usual ranking.
    A reference-list hit is evidence that the paper cites a work, not about what that work says.
    None searches every role. An index built before section roles raises SectionsUnavailableError.

    abstract and tags filter by Zotero metadata held once per record (#77 F). abstract requires all
    of its words in the record's Zotero abstract (like title; stemming applies), so records without
    an abstract never match. tags is a list; each entry must match within a single tag name as a
    whole-word phrase (case- and diacritic-insensitive, automatic tags included, no stemming).
    They restrict which records qualify; like the other field filters they also restrict the query
    to body text (so a title-only match drops out and bm25 scores the text column alone) and let
    it be omitted. Without a query the hit points at chunk 0 and records are ordered by how well
    the abstract matches (else by attachment key); records without chunks are not returned. Hits report the filters in matched_fields, the matching tags in matched_tags
    and an abstract excerpt in abstract_snippet: Zotero metadata, not text from the PDF. An index
    built before these tables raises AbstractSearchUnavailableError.
    """
    if not isinstance(stemming, bool):
        raise ValueError("stemming must be true or false")
    fts = STEMMED_FTS_TABLE if stemming else "chunks_fts"
    abstract_terms = _normalize_terms(abstract, "abstract")
    tag_entries = _validate_tag_filter(tags)
    record_filters = bool(abstract_terms or tag_entries)
    terms, field_terms, year_from, year_to = _validate_search_request(
        query, limit, search_mode, author=author, title=title, citation_key=citation_key,
        year_from=year_from, year_to=year_to, stemming=stemming, record_filters=record_filters,
    )
    if near_distance is not None and not terms:
        raise ValueError("near_distance needs a query")
    section_filter = validate_sections(sections)
    if section_filter is not None and not terms:
        raise ValueError("sections needs a query")
    near_distance = validate_near_distance(near_distance, search_mode)
    if attachment_key is not None and (
        field_terms or record_filters or year_from is not None or year_to is not None
    ):
        raise ValueError(
            "attachment_key cannot be combined with author, title, citation_key, abstract, tags or year filters"
        )
    if record_filters and not terms:
        return _search_records(
            db_path, abstract_terms, tag_entries, field_terms,
            limit=limit, year_from=year_from, year_to=year_to, stemming=stemming,
        )
    section_sql = ""
    if section_filter is not None:
        section_sql = f"AND c.section_role IN ({', '.join('?' for _ in section_filter)})"
    # A metadata-only match (field filter, no query) scores every chunk of a record on the same
    # metadata, so bm25 length normalization would pick an arbitrary chunk; take chunk 0, the
    # natural navigation start.
    record_order = (
        "CASE WHEN instr(body_match_marker, char(2)) > 0 THEN 0 ELSE 1 END, score ASC, chunk_index ASC"
        if terms
        else "chunk_index ASC"
    )
    year_filter, year_params = _year_filter_sql(year_from, year_to)
    attachment_filter = ""
    rank_filter = "WHERE record_rank = 1"
    con = connect_readonly(db_path)
    con.row_factory = sqlite3.Row
    try:
        if stemming and not has_stemmed_index(con):
            raise StemmingUnavailableError(
                f"{db_path} was built before stemmed search existed. Rebuild it with "
                "'zotero-pdf-text rebuild-index' to search with stemming."
            )
        if section_filter is not None and not has_section_roles(con):
            raise SectionsUnavailableError(
                f"{db_path} was built before chunks carried section roles. Rebuild it with "
                "'zotero-pdf-text rebuild-index' to filter by section."
            )
        normalized = has_search_normalization(con)
        if normalized:
            terms, field_terms = _normalized_terms(terms, search_mode, field_terms)
        record_sql, record_params = "", cast("tuple[object, ...]", ())
        if record_filters:
            abstract_terms, tag_entries = _prepare_record_filters(con, db_path, abstract_terms, tag_entries)
            record_sql, record_params = _record_filter_sql(abstract_terms, tag_entries, stemming=stemming)
        match_query = _compose_match_query(terms, search_mode, field_terms, near_distance=near_distance)
        body_only = record_filters or (section_filter is not None and "references" in section_filter)
        if body_only and attachment_key is None and not field_terms:
            match_query = f"text : ({match_query})"
        params: tuple[object, ...] = (
            match_query, *year_params, *record_params, *(section_filter or ()), limit
        )
        if attachment_key is not None:
            # Same lookup as get_fulltext, so hits resolve to the record retrieval will verify.
            record = con.execute(
                "SELECT record_id FROM metadata WHERE zotero_attachment_key = ?", (attachment_key,)
            ).fetchone()
            if record is None:
                raise KeyError(f"No record found for attachment key {attachment_key}")
            # chunks_fts.record_id is UNINDEXED, so filtering on it alone would still visit every
            # library-wide match. build_fts_index inserts one record's chunks consecutively with
            # rowid = chunk_id, so a rowid range bounds the FTS scan to this attachment; the
            # record_id filter keeps the result correct even if that range were ever not tight.
            bounds = con.execute(
                "SELECT MIN(chunk_id), MAX(chunk_id) FROM chunks WHERE record_id = ?", (record["record_id"],)
            ).fetchone()
            match_query = f"text : ({match_query})"
            attachment_filter = "AND f.rowid BETWEEN ? AND ? AND m.record_id = ?"
            rank_filter = ""
            params = (match_query, bounds[0], bounds[1], record["record_id"], *(section_filter or ()), limit)
        # record_rank dedup requires ranking the full matched-row set before LIMIT applies (a
        # window function can't use SQLite's top-N/ORDER BY LIMIT shortcut), so a common query
        # term can force a full scan of matching chunk rows. Acceptable for this tool's
        # single-user/personal-index scale; revisit if the index grows much larger.
        #
        # This ranking pass only needs a bounded, cheap signal for "did the text field match"
        # (the char(2)/char(3) marker technique below, scoped to a 32-token snippet), not the
        # full stored chunk text. The full highlight()-vs-original comparison used to detect
        # matched_fields precisely is deferred to a second query scoped to just the rows that
        # survive ranking and LIMIT, so it never runs against the full candidate set.
        chunk_page_columns = _chunk_page_columns(con, "c")
        section_column = _chunk_section_column(con, "c")
        rows = con.execute(
            f"""
            WITH matches AS (
                SELECT
                    m.record_id,
                    m.zotero_parent_key,
                    m.zotero_attachment_key,
                    m.title,
                    m.creators,
                    m.year,
                    m.doi,
                    m.citation_key,
                    snippet({fts}, 2, '[', ']', ' ... ', 32) AS snippet,
                    -- Body-match detection only, using control characters that cannot appear in
                    -- indexed document text (unlike '[' or ']', which are common in citations and
                    -- math notation and would otherwise falsely signal a body-text match).
                    snippet({fts}, 2, char(2), char(3), '', 32) AS body_match_marker,
                    bm25({fts}, 8.0, 1.0, 1.0, 6.0) AS score,
                    c.chunk_id,
                    c.chunk_index,
                    c.start_char,
                    c.end_char,
                    {chunk_page_columns},
                    {section_column},
                    m.markdown_sha256,
                    m.source_path,
                    m.markdown_path,
                    m.extraction_tool,
                    m.classification,
                    m.identity_status,
                    m.identity_rule,
                    m.has_math
                FROM {fts} f
                JOIN chunks c ON c.chunk_id = f.chunk_id
                JOIN metadata m ON m.record_id = f.record_id
                WHERE {fts} MATCH ? {attachment_filter} {year_filter} {record_sql} {section_sql}
            ), ranked AS (
                SELECT *, ROW_NUMBER() OVER (
                    PARTITION BY record_id
                    ORDER BY {record_order}
                ) AS record_rank
                FROM matches
            )
            SELECT * FROM ranked
            {rank_filter}
            ORDER BY score ASC, zotero_attachment_key ASC, chunk_index ASC
            LIMIT ?
            """,
            params,
        ).fetchall()
        chunk_facts_by_chunk_id = _chunk_facts_for_chunks(
            con,
            match_query,
            [row["chunk_id"] for row in rows],
            fts=fts,
            snippet_windows=(
                {row["chunk_id"]: row["body_match_marker"] for row in rows} if normalized else None
            ),
        )
        record_facts = (
            _record_facts(
                con, [row["record_id"] for row in rows], abstract_terms, tag_entries, stemming=stemming
            )
            if record_filters
            else {}
        )
    finally:
        con.close()
    results: list[SearchResult] = []
    for row in rows:
        row_dict = dict(row)
        record_id = row_dict.pop("record_id")
        row_dict.pop("record_rank")
        row_dict.pop("body_match_marker")
        facts = chunk_facts_by_chunk_id[row_dict.pop("chunk_id")]
        row_dict["matched_fields"] = facts.matched_fields
        row_dict["chunk_sha256"] = facts.text_sha256
        if facts.snippet is not None:
            row_dict["snippet"] = facts.snippet
        row_dict["has_math"] = bool(row_dict["has_math"])
        result = SearchResult(**row_dict)
        if record_filters:
            result = _with_record_facts(result, record_facts.get(record_id), abstract_terms, tag_entries)
        results.append(result)
    return results


def _year_filter_sql(year_from: int | None, year_to: int | None) -> tuple[str, tuple[object, ...]]:
    """SQL bounding metadata.year (alias m) inclusively; records without a four-digit year drop out."""
    if year_from is None and year_to is None:
        return "", ()
    sql = "AND trim(m.year) GLOB '[0-9][0-9][0-9][0-9]'"
    params: tuple[object, ...] = ()
    if year_from is not None:
        sql += " AND CAST(trim(m.year) AS INTEGER) >= ?"
        params += (year_from,)
    if year_to is not None:
        sql += " AND CAST(trim(m.year) AS INTEGER) <= ?"
        params += (year_to,)
    return sql, params


@dataclass(frozen=True)
class _RecordFacts:
    matched_tags: list[str]
    abstract_snippet: str


def _validate_tag_filter(tags: object) -> list[list[str]]:
    """The tags filter as one list of words per entry; None or an empty list means not supplied."""
    if tags is None:
        return []
    if isinstance(tags, str) or not isinstance(tags, Iterable):
        raise ValueError("tags must be a list of tag names")
    values = list(tags)
    if len(values) > MAX_QUERY_TERMS:
        raise ValueError(f"tags may contain at most {MAX_QUERY_TERMS} entries")
    entries = []
    for value in values:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("each tags entry must be a non-empty tag name")
        entries.append(_normalize_terms(value, "tags"))
    return entries


def _prepare_record_filters(
    con: sqlite3.Connection, db_path: Path, abstract_terms: list[str], tag_entries: list[list[str]]
) -> tuple[list[str], list[list[str]]]:
    """Check the index has the record tables; return the filter words normalized like its text."""
    if not has_record_search(con):
        raise AbstractSearchUnavailableError(
            f"{db_path} was built before abstract and tag search existed. Rebuild it with "
            "'zotero-pdf-text rebuild-index' to filter by abstract or tags."
        )
    return (
        [_normalized_term(word) for word in abstract_terms],
        [[_normalized_term(word, followed=i < len(entry) - 1) for i, word in enumerate(entry)] for entry in tag_entries],
    )


def _abstract_match(abstract_terms: list[str]) -> str:
    return " AND ".join(_quote_term(word) for word in abstract_terms)


def _record_filter_sql(
    abstract_terms: list[str], tag_entries: list[list[str]], *, stemming: bool, alias: str = "m"
) -> tuple[str, tuple[object, ...]]:
    """SQL restricting {alias}.record_id to records matching the abstract and every tags entry."""
    abstract_table = STEMMED_ABSTRACT_FTS_TABLE if stemming else ABSTRACT_FTS_TABLE
    clauses: list[str] = []
    params: list[object] = []
    if abstract_terms:
        clauses.append(f"{alias}.record_id IN (SELECT rowid FROM {abstract_table} WHERE {abstract_table} MATCH ?)")
        params.append(_abstract_match(abstract_terms))
    for entry in tag_entries:
        # One row per tag, so the phrase matches within a single tag name.
        clauses.append(f"{alias}.record_id IN (SELECT record_id FROM {TAG_FTS_TABLE} WHERE {TAG_FTS_TABLE} MATCH ?)")
        params.append(_match_query(entry, "phrase"))
    return "".join(f" AND {clause}" for clause in clauses), tuple(params)


def _record_facts(
    con: sqlite3.Connection,
    record_ids: list[int],
    abstract_terms: list[str],
    tag_entries: list[list[str]],
    *,
    stemming: bool,
) -> dict[int, _RecordFacts]:
    """The matched tags and abstract excerpt of already-selected records (bounded by the limit)."""
    if not record_ids:
        return {}
    placeholders = ",".join("?" for _ in record_ids)
    # Tag rows were inserted in the record's tag order, so rowid order is Zotero's order.
    matched_rows: dict[int, tuple[int, str]] = {}
    for entry in tag_entries:
        for rowid, record_id, display in con.execute(
            f"""
            SELECT rowid, record_id, display FROM {TAG_FTS_TABLE}
            WHERE {TAG_FTS_TABLE} MATCH ? AND record_id IN ({placeholders})
            """,
            (_match_query(entry, "phrase"), *record_ids),
        ):
            matched_rows[rowid] = (record_id, display)
    tags_by_record: dict[int, list[str]] = {record_id: [] for record_id in record_ids}
    for rowid in sorted(matched_rows):
        record_id, display = matched_rows[rowid]
        tags_by_record[record_id].append(display)
    snippets: dict[int, str] = {}
    if abstract_terms:
        table = STEMMED_ABSTRACT_FTS_TABLE if stemming else ABSTRACT_FTS_TABLE
        for row in con.execute(
            f"""
            SELECT rowid, abstract, source,
                snippet({table}, 0, '[', ']', ' ... ', 32) AS fts_snippet,
                snippet({table}, 0, char(2), char(3), '', 32) AS window,
                highlight({table}, 0, char(2), char(3)) AS highlighted
            FROM {table}
            WHERE {table} MATCH ? AND rowid IN ({placeholders})
            """,
            (_abstract_match(abstract_terms), *record_ids),
        ):
            rowid, indexed, source, fts_snippet, window, highlighted = row
            snippets[rowid] = _source_snippet(source, indexed, highlighted, window) or fts_snippet
    return {
        record_id: _RecordFacts(tags_by_record[record_id], snippets.get(record_id, ""))
        for record_id in record_ids
    }


def _with_record_facts(
    result: SearchResult, facts: _RecordFacts | None, abstract_terms: list[str], tag_entries: list[list[str]]
) -> SearchResult:
    matched = [*result.matched_fields, *(["abstract"] if abstract_terms else []), *(["tags"] if tag_entries else [])]
    return replace(
        result,
        matched_fields=matched,
        matched_tags=facts.matched_tags if facts else [],
        abstract_snippet=facts.abstract_snippet if facts else "",
    )


def _leading_snippet(text: str, words: int = 32) -> str:
    """The first words of a chunk, for a hit selected by metadata alone (no highlighted match)."""
    tokens = text.split()
    return " ".join(tokens[:words]) + (" ... " if len(tokens) > words else "")


def _search_records(
    db_path: Path,
    abstract_terms: list[str],
    tag_entries: list[list[str]],
    field_terms: dict[str, list[str]],
    *,
    limit: int,
    year_from: int | None,
    year_to: int | None,
    stemming: bool,
) -> list[SearchResult]:
    """A search by record metadata alone (abstract and/or tags, no query): one hit per record at chunk 0.

    Records are ordered by the abstract's bm25 when an abstract filter is given (else all tie)
    and then by attachment key. author/title/citation_key filters apply through the chunk FTS
    table, as they match there.
    """
    fts = STEMMED_FTS_TABLE if stemming else "chunks_fts"
    abstract_table = STEMMED_ABSTRACT_FTS_TABLE if stemming else ABSTRACT_FTS_TABLE
    con = connect_readonly(db_path)
    con.row_factory = sqlite3.Row
    try:
        if stemming and not has_stemmed_index(con):
            raise StemmingUnavailableError(
                f"{db_path} was built before stemmed search existed. Rebuild it with "
                "'zotero-pdf-text rebuild-index' to search with stemming."
            )
        abstract_terms, tag_entries = _prepare_record_filters(con, db_path, abstract_terms, tag_entries)
        if has_search_normalization(con):
            _, field_terms = _normalized_terms([], "all_terms", field_terms)
        join_sql, join_params, score = "", cast("tuple[object, ...]", ()), "0.0"
        if abstract_terms:
            join_sql = (
                f"JOIN (SELECT rowid AS abstract_record_id, bm25({abstract_table}) AS abstract_score "
                f"FROM {abstract_table} WHERE {abstract_table} MATCH ?) a ON a.abstract_record_id = m.record_id"
            )
            join_params = (_abstract_match(abstract_terms),)
            score = "a.abstract_score"
        tag_sql, tag_params = _record_filter_sql([], tag_entries, stemming=stemming)
        field_sql, field_params = "", cast("tuple[object, ...]", ())
        if field_terms:
            field_sql = f" AND m.record_id IN (SELECT record_id FROM {fts} WHERE {fts} MATCH ?)"
            field_params = (_compose_match_query([], "all_terms", field_terms),)
        year_sql, year_params = _year_filter_sql(year_from, year_to)
        rows = con.execute(
            f"""
            SELECT
                m.zotero_parent_key, m.zotero_attachment_key, m.title, m.creators, m.year, m.doi,
                m.citation_key, {score} AS score, c.chunk_index, c.start_char, c.end_char,
                {_chunk_page_columns(con, "c")}, {_chunk_section_column(con, "c")},
                m.markdown_sha256, m.source_path, m.markdown_path, m.extraction_tool,
                m.classification, m.identity_status, m.identity_rule, m.has_math,
                m.record_id, c.text AS chunk_text
            FROM metadata m
            JOIN chunks c ON c.record_id = m.record_id AND c.chunk_index = 0
            {join_sql}
            WHERE 1 = 1 {year_sql} {tag_sql} {field_sql}
            ORDER BY score ASC, m.zotero_attachment_key ASC
            LIMIT ?
            """,
            (*join_params, *year_params, *tag_params, *field_params, limit),
        ).fetchall()
        record_facts = _record_facts(
            con, [row["record_id"] for row in rows], abstract_terms, tag_entries, stemming=stemming
        )
    finally:
        con.close()
    matched_fields = [_FILTER_COLUMNS[name] for name in ("title", "author", "citation_key") if name in field_terms]
    results = []
    for row in rows:
        row_dict = dict(row)
        record_id = row_dict.pop("record_id")
        chunk_text = row_dict.pop("chunk_text")
        row_dict["has_math"] = bool(row_dict["has_math"])
        result = SearchResult(
            **row_dict,
            snippet=_leading_snippet(chunk_text),
            chunk_sha256=chunk_sha256(chunk_text),
            matched_fields=matched_fields,
        )
        results.append(_with_record_facts(result, record_facts.get(record_id), abstract_terms, tag_entries))
    return results


@dataclass(frozen=True)
class _ChunkFacts:
    matched_fields: list[str]
    text_sha256: str
    # Set when the indexed text was normalized: the FTS snippet re-cut from the source characters.
    snippet: str | None = None


def _chunk_facts_for_chunks(
    con: sqlite3.Connection,
    match_query: str,
    chunk_ids: list[int],
    *,
    fts: str = "chunks_fts",
    snippet_windows: dict[int, str] | None = None,
) -> dict[int, _ChunkFacts]:
    """Compute precise matched_fields and a chunk content hash for already-selected chunks.

    Comparing each highlighted value with its source detects FTS-inserted markers without
    mistaking marker-like control characters already present in scholarly text for a match. This
    requires the full stored text of each field, so it is scoped to the caller's final result
    rows (bounded by the search `limit`) rather than the full ranking candidate set.

    The chunk hash is computed here rather than in a query of its own precisely because this one
    already reads `c.text` for exactly these rows: hashing rides along for free, and the ranking
    pass upstream keeps avoiding stored text entirely.

    snippet_windows (normalized indexes only) maps a chunk to the snippet window FTS5 chose, marked
    with char(2)/char(3) and without ellipses; the snippet is then rebuilt from the stored text.
    """
    if not chunk_ids:
        return {}
    placeholders = ",".join("?" for _ in chunk_ids)
    rows = con.execute(
        f"""
        SELECT
            c.chunk_id,
            highlight({fts}, 0, char(2), char(3)) AS title_highlighted,
            highlight({fts}, 1, char(2), char(3)) AS creators_highlighted,
            highlight({fts}, 2, char(2), char(3)) AS text_highlighted,
            highlight({fts}, 3, char(2), char(3)) AS citation_key_highlighted,
            f.title,
            f.creators,
            c.text AS stored_text,
            f.text AS indexed_text,
            f.citation_key
        FROM {fts} f
        JOIN chunks c ON c.chunk_id = f.chunk_id
        JOIN metadata m ON m.record_id = f.record_id
        WHERE {fts} MATCH ? AND c.chunk_id IN ({placeholders})
        """,
        (match_query, *chunk_ids),
    ).fetchall()
    result: dict[int, _ChunkFacts] = {}
    for row in rows:
        row_dict = dict(row)
        result[row_dict["chunk_id"]] = _ChunkFacts(
            matched_fields=[
                field
                for field, original_field in (
                    ("title", "title"),
                    ("creators", "creators"),
                    # The FTS body column can differ from the stored chunk (image destinations
                    # are not indexed), so compare the highlight against what was indexed.
                    ("text", "indexed_text"),
                    ("citation_key", "citation_key"),
                )
                if row_dict[f"{field}_highlighted"] != row_dict[original_field]
            ],
            text_sha256=chunk_sha256(row_dict["stored_text"]),
            snippet=(
                _source_snippet(
                    row_dict["stored_text"],
                    row_dict["indexed_text"],
                    row_dict["text_highlighted"],
                    snippet_windows.get(row_dict["chunk_id"], ""),
                )
                if snippet_windows is not None
                else None
            ),
        )
    return result


_HIGHLIGHT_OPEN, _HIGHLIGHT_CLOSE = "", ""


def _strip_highlight(marked: str) -> tuple[str, list[tuple[int, int]]]:
    """Remove char(2)/char(3) highlight markers; return the text and the marked spans in it."""
    plain: list[str] = []
    spans: list[tuple[int, int]] = []
    length = 0
    open_at: int | None = None
    for char in marked:
        if char == _HIGHLIGHT_OPEN:
            open_at = length
        elif char == _HIGHLIGHT_CLOSE:
            if open_at is not None:
                spans.append((open_at, length))
            open_at = None
        else:
            plain.append(char)
            length += 1
    return "".join(plain), spans


def _source_snippet(stored_text: str, indexed_text: str, highlighted: str, window: str) -> str | None:
    """Rebuild a snippet from the source characters of a chunk whose FTS text was normalized.

    FTS5 cuts snippets from the column it indexed, which holds normalize_for_search() text: H2O
    for H₂O, bigrams for CJK. The window FTS5 chose is mapped back through the normalization's
    offsets, so the snippet quotes the source. None keeps FTS5's own snippet: when normalization
    changed nothing (it is then already the source text), or when the mapping cannot be
    reproduced exactly (marker characters in the text, or image markup that only the whole record
    could identify).
    """
    if _HIGHLIGHT_OPEN in indexed_text or _HIGHLIGHT_CLOSE in indexed_text:
        return None
    source = fts_body_text(stored_text, 0, image_markup_spans(stored_text))
    if source == indexed_text:
        return None
    normalized, starts, ends = normalize_with_offsets(source)
    plain, spans = _strip_highlight(highlighted)
    window_plain, _ = _strip_highlight(window)
    if normalized != indexed_text or plain != normalized or not window_plain.strip():
        return None
    lo = plain.find(window_plain)
    if lo < 0:
        return None
    hi = lo + len(window_plain)
    source_lo = min(starts[lo:hi])
    source_hi = max(ends[lo:hi])
    marks: list[tuple[int, int]] = []
    for span_lo, span_hi in spans:
        span_lo, span_hi = max(span_lo, lo), min(span_hi, hi)
        if span_lo >= span_hi:
            continue
        mark = (min(starts[span_lo:span_hi]), max(ends[span_lo:span_hi]))
        if mark[0] >= mark[1]:
            continue
        # Overlapping CJK bigrams map to overlapping source spans; mark their union once.
        if marks and mark[0] <= marks[-1][1]:
            marks[-1] = (marks[-1][0], max(marks[-1][1], mark[1]))
        else:
            marks.append(mark)
    pieces = [" ... " if source[:source_lo].strip() else ""]
    cursor = source_lo
    for mark_lo, mark_hi in marks:
        pieces += [source[cursor:mark_lo], "[", source[mark_lo:mark_hi], "]"]
        cursor = mark_hi
    pieces.append(source[cursor:source_hi])
    pieces.append(" ... " if source[source_hi:].strip() else "")
    return "".join(pieces)


def check_locator_freshness(
    expected_content_sha256: str | None,
    stored_markdown_sha256: str,
    *,
    attachment_key: str,
) -> None:
    """Decide whether a caller's locator may still be used to retrieve a passage.

    ``expected_content_sha256`` is what the caller's locator recorded; ``stored_markdown_sha256``
    is what the index holds for that attachment right now. ``get_fulltext`` calls this only when
    the caller supplied a hash, so ``None`` should not normally arrive; an unverified request stays
    legal, because omitting the locator is how a caller reads a document it never searched for.

    Returns normally to allow retrieval; raises ``StaleLocatorError`` to refuse it, which reaches
    the MCP client as the ``stale_locator`` error code.

    The policy is to refuse, because the two failure modes are not symmetric. A refusal is loud and
    recoverable. Serving the chunk at the same index out of replaced content is silent and
    *undetectable downstream*: the response is shaped exactly like a correct one, so a caller that
    quotes it attributes wording to a source that no longer says it, and nothing later in the chain
    can notice. For a server whose purpose is supplying evidence for claims, that is the failure
    worth paying friction to exclude.

    Strictness here is cheap because it is opt-in. Supplying a hash *is* the request to be held to
    one version; a caller that does not care omits it and is unaffected. It is also the reversible
    direction -- loosening later, if staleness proves to fire mostly on passages that did not
    change, breaks no one, whereas shipping lenient and tightening afterwards breaks every caller
    that came to rely on soft behavior.

    This is the document-level check, which necessarily over-refuses: ``markdown_sha256`` covers
    the whole document, so a pass that rewrites one region -- image OCR splicing a recovered
    equation, say -- invalidates locators into every chunk of that document, including chunks whose
    text is byte-identical. ``check_chunk_freshness`` is the precise counterpart; a caller that
    supplies a chunk hash is verified by that instead.

    It is also not a substitute for that counterpart. ``get_fulltext`` calls this only for
    whole-document reads, and rejects a document hash paired with an exact ``chunk_index`` outright,
    because a document hash cannot decide a question about chunk boundaries -- see the guard there.
    """
    if expected_content_sha256 is None:
        return
    if expected_content_sha256 == stored_markdown_sha256:
        return
    raise StaleLocatorError(
        f"The converted text for attachment {attachment_key} has been replaced since this locator "
        "was issued; its character offsets no longer address the cited passage.",
        expected=expected_content_sha256,
        actual=stored_markdown_sha256,
    )


def check_chunk_freshness(
    expected_chunk_sha256: str | None,
    stored_chunk_text: str,
    *,
    attachment_key: str,
    chunk_index: int,
) -> None:
    """Verify one chunk's stored text against the hash a caller's locator recorded.

    Preferred over ``check_locator_freshness`` whenever the caller has a chunk hash, because it
    refuses exactly what changed. A reconversion that rewrites one equation leaves every other
    chunk byte-identical, and those citations stay valid under this check while the document hash
    would have rejected all of them.

    What it guarantees is textual, not positional: the passage returned is the passage cited. The
    surrounding document may still have shifted, so the response's character offsets are the
    current ones rather than the locator's -- which is why they are read back from the index on
    every call instead of being echoed from the request.
    """
    if expected_chunk_sha256 is None:
        return
    actual = chunk_sha256(stored_chunk_text)
    if expected_chunk_sha256 == actual:
        return
    raise StaleLocatorError(
        f"Chunk {chunk_index} of attachment {attachment_key} no longer holds the text this "
        "locator cited; it has been replaced since the locator was issued.",
        expected=expected_chunk_sha256,
        actual=actual,
    )


def get_fulltext(
    db_path: Path,
    *,
    attachment_key: str,
    max_chars: int = 12000,
    chunk_index: int | None = None,
    expected_content_sha256: str | None = None,
    expected_chunk_sha256: str | None = None,
) -> FullTextResult:
    if not attachment_key:
        raise ValueError("attachment_key is required")
    if max_chars < 1:
        raise ValueError("max_chars must be at least 1")
    if expected_chunk_sha256 is not None and chunk_index is None:
        # A preview spans several chunks, so there is no single chunk whose hash could be checked.
        raise ValueError("expected_chunk_sha256 requires an exact chunk_index")
    if expected_content_sha256 is not None and expected_chunk_sha256 is None and chunk_index is not None:
        # Refused rather than answered coarsely, because the document hash does not verify what an
        # exact chunk request asks about. ``markdown_sha256`` covers the converted text and nothing
        # about how it was divided, so a rebuild at a different chunk size leaves the document hash
        # matching while chunk N now holds an entirely different passage -- the check passes and the
        # wrong text is returned under the caller's citation. That is the one outcome this whole
        # mechanism exists to prevent, so the combination cannot be allowed to look like
        # verification. Callers reach the sound path by passing the locator's chunk_sha256.
        raise ValueError(
            "expected_content_sha256 cannot verify an exact chunk_index, because chunk boundaries "
            "can change while the document hash stays the same; pass expected_chunk_sha256 instead"
        )

    con = connect_readonly(db_path)
    con.row_factory = sqlite3.Row
    try:
        page_schema = _page_schema(con)
        has_page_map = (
            "EXISTS (SELECT 1 FROM pages WHERE pages.record_id = metadata.record_id)" if page_schema else "0"
        )
        metadata = con.execute(
            f"""
            SELECT metadata.*, (
                SELECT COUNT(*) FROM chunks WHERE chunks.record_id = metadata.record_id
            ) AS chunk_count, {has_page_map} AS has_page_map
            FROM metadata
            WHERE zotero_attachment_key = ?
            """,
            (attachment_key,),
        ).fetchone()
        if metadata is None:
            raise KeyError(f"No record found for attachment key {attachment_key}")
        if expected_content_sha256 is not None and expected_chunk_sha256 is None:
            # Reached only for whole-document reads: the guard above rejects a document hash paired
            # with an exact chunk_index. Checked before any chunk is read, because a stale locator's
            # offsets address text this index no longer holds, so there is nothing worth fetching
            # for it. Skipped when a chunk hash was supplied -- that check is strictly more precise,
            # and enforcing both would refuse a chunk whose own text is intact merely because some
            # other part of the document was rewritten, which is the over-refusal the chunk hash
            # exists to remove.
            check_locator_freshness(
                expected_content_sha256,
                metadata["markdown_sha256"] or "",
                attachment_key=attachment_key,
            )
        if chunk_index is None:
            chunk_rows = _fetch_covering_chunks(con, metadata["record_id"], max_chars)
        else:
            chunk_rows = con.execute(
                f"""
                SELECT chunk_index, start_char, end_char, text, {_chunk_page_columns(con)},
                    {_chunk_section_column(con)}
                FROM chunks
                WHERE record_id = ? AND chunk_index = ?
                ORDER BY chunk_index
                """,
                (metadata["record_id"], chunk_index),
            ).fetchall()
    finally:
        con.close()

    chunk_count = int(metadata["chunk_count"])
    page_start = page_end = None
    heading_path = section_role = ""
    if chunk_index is not None and not chunk_rows:
        raise ChunkNotFoundError(f"Chunk {chunk_index} does not exist for attachment {attachment_key}")

    if not chunk_rows:
        result_chunk_sha256 = None
        text = ""
        start_char = end_char = 0
        stored_chunk_char_start = stored_chunk_char_end = None
        truncated = end_char < int(metadata["char_count"] or 0)
        previous_chunk_index = next_chunk_index = has_more = None
    elif chunk_index is None:
        # A preview is assembled from several stored chunks, so no single chunk hash describes it.
        result_chunk_sha256 = None
        parts: list[str] = []
        start_char = int(chunk_rows[0]["start_char"])
        end_char = int(chunk_rows[0]["end_char"])
        for row in chunk_rows:
            next_part = row["text"]
            candidate = "\n\n".join(parts + [next_part]) if parts else next_part
            if len(candidate) > max_chars:
                remaining = max_chars - (len("\n\n".join(parts)) if parts else 0)
                if remaining > 0:
                    parts.append(next_part[:remaining])
                    end_char = int(row["start_char"]) + remaining
                break
            parts.append(next_part)
            end_char = int(row["end_char"])
        text = "\n\n".join(parts)[:max_chars]
        included = chunk_rows[: max(len(parts), 1)]
        if included[0]["page_start"] is not None:
            page_start, page_end = int(included[0]["page_start"]), int(included[-1]["page_end"])
        stored_chunk_char_start = stored_chunk_char_end = None
        truncated = end_char < int(metadata["char_count"] or 0)
        previous_chunk_index = next_chunk_index = has_more = None
    else:
        row = chunk_rows[0]
        # Verified against the full stored chunk, never the max_chars-truncated slice below: the
        # hash identifies the stored passage, so a smaller window must not change the answer.
        check_chunk_freshness(
            expected_chunk_sha256,
            row["text"],
            attachment_key=attachment_key,
            chunk_index=chunk_index,
        )
        result_chunk_sha256 = chunk_sha256(row["text"])
        # Like chunk_sha256, the page range describes the whole stored chunk, not a truncated slice.
        page_start, page_end = row["page_start"], row["page_end"]
        heading_path = row["heading_path"]
        section_role = row["section_role"]
        stored_chunk_char_start = start_char = int(row["start_char"])
        stored_chunk_char_end = int(row["end_char"])
        text = row["text"][:max_chars]
        end_char = start_char + len(text)
        truncated = end_char < stored_chunk_char_end
        previous_chunk_index = chunk_index - 1 if chunk_index > 0 else None
        next_chunk_index = chunk_index + 1 if chunk_index + 1 < chunk_count else None
        has_more = next_chunk_index is not None

    return FullTextResult(
        zotero_parent_key=metadata["zotero_parent_key"],
        zotero_attachment_key=metadata["zotero_attachment_key"],
        title=metadata["title"],
        creators=metadata["creators"],
        year=metadata["year"],
        doi=metadata["doi"],
        citation_key=metadata["citation_key"],
        chunk_index=chunk_index,
        start_char=start_char,
        end_char=end_char,
        total_chars=int(metadata["char_count"] or 0),
        markdown_sha256=metadata["markdown_sha256"],
        chunk_sha256=result_chunk_sha256,
        chunk_count=chunk_count,
        previous_chunk_index=previous_chunk_index,
        next_chunk_index=next_chunk_index,
        has_more=has_more,
        stored_chunk_char_start=stored_chunk_char_start,
        stored_chunk_char_end=stored_chunk_char_end,
        truncated=truncated,
        text=text,
        page_start=page_start,
        page_end=page_end,
        heading_path=heading_path,
        has_page_map=bool(metadata["has_page_map"]),
        section_role=section_role,
        source_path=metadata["source_path"],
        markdown_path=metadata["markdown_path"],
        extraction_tool=metadata["extraction_tool"],
        classification=metadata["classification"],
        identity_status=metadata["identity_status"],
        identity_rule=metadata["identity_rule"],
        has_math=bool(metadata["has_math"]),
    )


def get_page(db_path: Path, *, attachment_key: str, page: int, max_chars: int) -> PageResult:
    """Return the stored text of one physical PDF page, at most max_chars of it.

    Raises KeyError for an unknown attachment, PageMapUnavailableError when its text has no
    measured page boundaries, and PageNotFoundError when the page produced no text or does not
    exist. Offsets address the record's stored text, like chunk offsets.
    """
    con = connect_readonly(db_path)
    con.row_factory = sqlite3.Row
    try:
        metadata = con.execute(
            "SELECT * FROM metadata WHERE zotero_attachment_key = ?", (attachment_key,)
        ).fetchone()
        if metadata is None:
            raise KeyError(f"No record found for attachment key {attachment_key}")
        record_id = metadata["record_id"]
        if not _page_schema(con):
            raise PageMapUnavailableError(f"The index predates page maps; rebuild it to read {attachment_key} by page")
        row = con.execute(
            "SELECT page, start_char, end_char, text FROM pages WHERE record_id = ? AND page = ?",
            (record_id, page),
        ).fetchone()
        if row is None:
            if con.execute("SELECT 1 FROM pages WHERE record_id = ? LIMIT 1", (record_id,)).fetchone() is None:
                raise PageMapUnavailableError(f"Attachment {attachment_key} has no recorded page boundaries")
            raise PageNotFoundError(f"Page {page} of attachment {attachment_key} has no stored text")
        neighbours = con.execute(
            """
            SELECT
                (SELECT MAX(page) FROM pages WHERE record_id = ? AND page < ?) AS previous_page,
                (SELECT MIN(page) FROM pages WHERE record_id = ? AND page > ?) AS next_page
            """,
            (record_id, page, record_id, page),
        ).fetchone()
    finally:
        con.close()
    stored_start = int(row["start_char"])
    text = row["text"][:max_chars]
    return PageResult(
        zotero_parent_key=metadata["zotero_parent_key"],
        zotero_attachment_key=metadata["zotero_attachment_key"],
        title=metadata["title"],
        creators=metadata["creators"],
        year=metadata["year"],
        doi=metadata["doi"],
        citation_key=metadata["citation_key"],
        page=int(row["page"]),
        previous_page=neighbours["previous_page"],
        next_page=neighbours["next_page"],
        start_char=stored_start,
        end_char=stored_start + len(text),
        stored_page_char_start=stored_start,
        stored_page_char_end=int(row["end_char"]),
        page_sha256=chunk_sha256(row["text"]),
        truncated=len(text) < len(row["text"]),
        text=text,
        markdown_sha256=metadata["markdown_sha256"],
        extraction_tool=metadata["extraction_tool"],
        classification=metadata["classification"],
        identity_status=metadata["identity_status"],
        has_math=bool(metadata["has_math"]),
    )


SectionBasis = Literal["heading", "neighbouring_text"]


@dataclass(frozen=True)
class SectionPart:
    """One stored chunk's share of a section; offsets address the converted text."""

    is_passage: bool
    chunk_index: int
    chunk_sha256: str  # of the whole stored chunk, as are the pages
    text: str
    start_char: int
    end_char: int
    stored_chunk_char_start: int
    stored_chunk_char_end: int
    truncated: bool
    page_start: int | None
    page_end: int | None
    heading_path: str
    section_role: str


@dataclass(frozen=True)
class SectionResult:
    zotero_parent_key: str
    zotero_attachment_key: str
    title: str
    creators: str
    year: str
    doi: str
    citation_key: str
    chunk_index: int
    chunk_count: int
    section_basis: SectionBasis
    cut_before: bool
    cut_after: bool
    parts: list[SectionPart]
    has_page_map: bool
    has_math: bool
    markdown_sha256: str
    extraction_tool: str
    classification: str
    identity_status: str


def get_section(
    db_path: Path,
    *,
    attachment_key: str,
    chunk_index: int,
    max_chars: int,
    expected_chunk_sha256: str | None = None,
) -> SectionResult:
    """Return the section around one stored chunk, one part per chunk, from the index alone.

    A section runs from its heading to the next heading of the same or a higher level. A chunk
    with text from several sections gets all of them. Without a heading around the passage, the
    neighbouring text is returned instead (section_basis "neighbouring_text"). The passage is
    always whole; neighbours are added nearest first, alternating sides, while all part texts fit
    in max_chars. cut_before and cut_after say that text was left out on that side.

    Raises KeyError for an unknown attachment, ChunkNotFoundError for an unknown chunk and
    StaleLocatorError when expected_chunk_sha256 does not match the stored chunk.
    """
    con = connect_readonly(db_path)
    con.row_factory = sqlite3.Row
    try:
        metadata = con.execute(
            "SELECT * FROM metadata WHERE zotero_attachment_key = ?", (attachment_key,)
        ).fetchone()
        if metadata is None:
            raise KeyError(f"No record found for attachment key {attachment_key}")
        has_pages = _page_schema(con)
        rows = con.execute(
            f"""
            SELECT chunk_index, start_char, end_char, text, {_chunk_page_columns(con)},
                {_chunk_section_column(con)}
            FROM chunks WHERE record_id = ? ORDER BY chunk_index
            """,
            (metadata["record_id"],),
        ).fetchall()
        pages = (
            con.execute(
                "SELECT start_char, text FROM pages WHERE record_id = ? ORDER BY start_char",
                (metadata["record_id"],),
            ).fetchall()
            if has_pages
            else []
        )
    finally:
        con.close()
    position = next((i for i, row in enumerate(rows) if row["chunk_index"] == chunk_index), None)
    if position is None:
        raise ChunkNotFoundError(f"Chunk {chunk_index} does not exist for attachment {attachment_key}")
    passage = rows[position]
    check_chunk_freshness(
        expected_chunk_sha256, passage["text"], attachment_key=attachment_key, chunk_index=chunk_index
    )

    text, unsure_starts = _text_from_chunks(rows, [(int(page[0]), str(page[1])) for page in pages])
    # Without the column, nothing can show that an unsure "#" chunk start is no heading.
    # Only a piece of a split paragraph can begin mid-line, and such a piece holds no paragraph break.
    unsure_paths = {
        start: str(row["heading_path"])
        for start, row in unsure_starts.items()
        if has_pages and not _PARAGRAPH_BREAK_RE.search(row["text"])
    }
    headings = _index_headings(text, unsure_paths)
    start = int(passage["start_char"])
    end = start + len(passage["text"])
    basis, lower, upper = _section_bounds(text, headings, start, end)

    # (start, path, has_body) entries as _heading_path_at reads them, the first for the preamble.
    entries = [(0, "", bool(text[: headings[0][0] if headings else len(text)].strip()))]
    for i, (heading_start, _level, path) in enumerate(headings):
        next_start = headings[i + 1][0] if i + 1 < len(headings) else len(text)
        entries.append((heading_start, path, _has_body(text, heading_start, next_start, heading=True)))
    offsets = [entry[0] for entry in entries]

    def part(row: sqlite3.Row, low: int, high: int, *, is_passage: bool = False) -> SectionPart | None:
        """The stored chunk's text inside [low, high), or None when only whitespace is left."""
        stored_start = int(row["start_char"])
        low = max(low, stored_start)
        raw = row["text"][low - stored_start : max(high - stored_start, 0)]
        shown = raw.strip()
        if not shown:
            return None
        low += len(raw) - len(raw.lstrip())
        return SectionPart(
            is_passage=is_passage,
            chunk_index=int(row["chunk_index"]),
            chunk_sha256=chunk_sha256(row["text"]),
            text=shown,
            start_char=low,
            end_char=low + len(shown),
            stored_chunk_char_start=stored_start,
            stored_chunk_char_end=int(row["end_char"]),
            truncated=len(shown) < len(row["text"]),
            page_start=row["page_start"],
            page_end=row["page_end"],
            heading_path=_heading_path_at(entries, offsets, low, low + len(shown)),
            section_role=row["section_role"],
        )

    def preceding() -> Iterable[SectionPart]:
        covered = start
        for row in reversed(rows[:position]):
            found = part(row, lower, covered)
            covered = min(covered, int(row["start_char"]))
            if found:
                yield found
            if covered <= lower:
                return

    def following() -> Iterable[SectionPart]:
        covered = end
        for row in rows[position + 1 :]:
            if int(row["start_char"]) >= upper:
                return
            found = part(row, covered, upper)
            covered = max(covered, int(row["start_char"]) + len(row["text"]))
            if found:
                yield found

    # The passage is shown whole and as stored, even where it is longer than max_chars.
    whole = cast(SectionPart, part(passage, start, end, is_passage=True))
    total = len(whole.text)
    before: list[SectionPart] = []
    after: list[SectionPart] = []
    cut = {"before": False, "after": False}
    open_sides = [("after", iter(following()), after), ("before", iter(preceding()), before)]
    while open_sides:
        for side in list(open_sides):
            name, candidates, taken = side
            found = next(candidates, None)
            if found is not None and total + len(found.text) <= max_chars:
                taken.append(found)
                total += len(found.text)
                continue
            cut[name] = found is not None
            open_sides.remove(side)

    return SectionResult(
        zotero_parent_key=metadata["zotero_parent_key"],
        zotero_attachment_key=metadata["zotero_attachment_key"],
        title=metadata["title"],
        creators=metadata["creators"],
        year=metadata["year"],
        doi=metadata["doi"],
        citation_key=metadata["citation_key"],
        chunk_index=chunk_index,
        chunk_count=len(rows),
        section_basis=basis,
        cut_before=cut["before"],
        cut_after=cut["after"],
        parts=[*reversed(before), whole, *after],
        has_page_map=bool(pages),
        has_math=bool(metadata["has_math"]),
        markdown_sha256=metadata["markdown_sha256"],
        extraction_tool=metadata["extraction_tool"],
        classification=metadata["classification"],
        identity_status=metadata["identity_status"],
    )


def _text_from_chunks(
    rows: list[sqlite3.Row], pages: list[tuple[int, str]]
) -> tuple[str, dict[int, sqlite3.Row]]:
    """The converted text as far as the index holds it, and the chunks whose line start is unsure.

    Chunks are placed at their offsets. The whitespace between them is not stored: page text
    supplies it where recorded, else it reads as line breaks. The returned mapping holds, by start
    offset, each chunk whose preceding character neither a chunk nor a page records.
    """
    pieces: list[str] = []
    unsure: dict[int, sqlite3.Row] = {}
    length = 0
    page = 0
    for row in rows:
        start = int(row["start_char"])
        if start > length:
            gap = ["\n"] * (start - length)
            known = False
            while page < len(pages) and pages[page][0] < start:
                page_start, page_text = pages[page]
                low, high = max(page_start, length), min(page_start + len(page_text), start)
                if low < high:
                    gap[low - length : high - length] = page_text[low - page_start : high - page_start]
                    known = known or high == start
                if page_start + len(page_text) > start:
                    break
                page += 1
            if not known:
                unsure[start] = row
            pieces.append("".join(gap))
            length = start
        added = row["text"][length - start :]
        pieces.append(added)
        length += len(added)
    return "".join(pieces), unsure


def _index_headings(text: str, unsure_paths: dict[int, str]) -> list[tuple[int, int, str]]:
    """``(start, level, heading_path)`` of each heading, by the index build's rules (see _sections).

    unsure_paths holds the stored heading_path of chunks that may begin in the middle of a line. A
    "#" there is a heading only if that path differs from the one in force before it, or that one
    already names its title (a repeated heading, possibly with the same subsection).
    """
    fences = [m.start() for m in _FENCE_RE.finditer(text)]
    headings: list[tuple[int, int, str]] = []
    stack: list[tuple[int, str]] = []
    path = ""
    for start, line, level, raw_title in _heading_lines(text):
        if bisect.bisect_left(fences, start) % 2 or _FALLBACK_PAGE_MARKER_RE.fullmatch(line):
            continue
        title = raw_title.replace("**", "").replace("__", "").strip()[:MAX_HEADING_PATH_CHARS]
        if unsure_paths.get(start) == path and all(name != title for _level, name in stack):
            continue
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, title))
        path = " > ".join(name for _level, name in stack if name)[:MAX_HEADING_PATH_CHARS]
        headings.append((start, level, path))
    return headings


def _section_bounds(
    text: str, headings: list[tuple[int, int, str]], start: int, end: int
) -> tuple[SectionBasis, int, int]:
    """The basis and the ``[lower, upper)`` range of text around the passage ``[start, end)``."""
    if not headings:
        return "neighbouring_text", 0, len(text)
    if end <= headings[0][0]:
        return "neighbouring_text", 0, headings[0][0]
    starts = [heading[0] for heading in headings]
    # Where each heading's section ends: at the next heading of the same or a higher level.
    ends = [len(text)] * len(headings)
    later: list[int] = []
    for i in range(len(headings) - 1, -1, -1):
        while later and headings[later[-1]][1] > headings[i][1]:
            later.pop()
        if later:
            ends[i] = starts[later[-1]]
        later.append(i)
    touched, with_body = [], []
    for i in range(max(bisect.bisect_right(starts, start) - 1, 0), bisect.bisect_left(starts, end)):
        next_start = starts[i + 1] if i + 1 < len(starts) else len(text)
        if text[max(start, starts[i]) : min(end, next_start)].strip():
            touched.append(i)
            # A bare heading (a title line above a section) does not widen the answer.
            if _has_body(text, starts[i], next_start, heading=True):
                with_body.append(i)
    chosen = with_body or touched
    return "heading", min(start, starts[chosen[0]]), max(end, *(ends[i] for i in chosen))


def get_markdown_path(db_path: Path, *, attachment_key: str) -> str:
    """Return the indexed converted-Markdown path for one attachment, for server-side use only.

    The path is local and never belongs in a public response; callers resolve sidecar files (the
    extracted images) against it and return their content instead.
    """
    if not attachment_key:
        raise ValueError("attachment_key is required")
    con = connect_readonly(db_path)
    try:
        row = con.execute(
            "SELECT markdown_path FROM metadata WHERE zotero_attachment_key = ?",
            (attachment_key,),
        ).fetchone()
    finally:
        con.close()
    if row is None:
        raise KeyError(f"No record found for attachment key {attachment_key}")
    return str(row[0] or "")


def _fetch_covering_chunks(con: sqlite3.Connection, record_id: int, max_chars: int) -> list[sqlite3.Row]:
    """Fetch just enough leading chunks (in order) to cover max_chars characters of text.

    An index is not required to have been built with DEFAULT_CHUNK_CHARS/DEFAULT_OVERLAP_CHARS,
    so a single LIMIT computed from those defaults can under-fetch for a smaller chunk size. This
    starts from that default as an estimate, then grows the LIMIT and re-queries until the
    actually-fetched rows span at least max_chars characters or no more rows exist -- bounded by
    _MAX_CHUNK_FETCH_ITERATIONS so a small window request still never degrades into reading an
    entire large document's chunks.
    """
    limit = math.ceil(max_chars / _CHUNK_ADVANCE_CHARS_ESTIMATE) + 1
    page_columns = _chunk_page_columns(con)
    rows: list[sqlite3.Row] = []
    for _ in range(_MAX_CHUNK_FETCH_ITERATIONS):
        rows = con.execute(
            f"""
            SELECT chunk_index, start_char, end_char, text, {page_columns}
            FROM chunks
            WHERE record_id = ?
            ORDER BY chunk_index
            LIMIT ?
            """,
            (record_id, limit),
        ).fetchall()
        if not rows or len(rows) < limit:
            return rows
        span = int(rows[-1]["end_char"]) - int(rows[0]["start_char"])
        if span >= max_chars:
            return rows
        limit *= 2
    return rows


def get_item_context(
    db_path: Path,
    *,
    parent_key: str | None = None,
    attachment_key: str | None = None,
    limit: int = DEFAULT_CONTEXT_RECORD_LIMIT,
) -> dict[str, object]:
    if (parent_key is None) == (attachment_key is None):
        raise ValueError("exactly one of parent_key and attachment_key is required")
    if limit < 1:
        raise ValueError("limit must be at least 1")
    con = connect_readonly(db_path)
    con.row_factory = sqlite3.Row
    try:
        if attachment_key:
            rows = con.execute(
                "SELECT * FROM metadata WHERE zotero_attachment_key = ? ORDER BY title LIMIT ?",
                (attachment_key, limit),
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT * FROM metadata WHERE zotero_parent_key = ? ORDER BY title LIMIT ?",
                (parent_key, limit),
            ).fetchall()
    finally:
        con.close()
    return {"records": [{**_metadata_dict(row), **_extended_metadata(row)} for row in rows]}


MAX_LOOKUP_PARENT_KEYS = 1000


def lookup_citation_key(
    db_path: Path,
    citation_key: str,
    *,
    limit: int = DEFAULT_CONTEXT_RECORD_LIMIT,
) -> dict[str, object]:
    """Return every indexed attachment whose stored citation key equals ``citation_key`` exactly.

    The comparison is case-sensitive (SQLite's default BINARY collation on the column): Better
    BibTeX treats ``Smith2020`` and ``smith2020`` as distinct keys and LaTeX's cite command resolves
    them distinctly, so folding case could return a different paper than the one cited. Keys are
    never synthesized: a record whose citation key is empty is never matched.

    Rows are ordered by parent key then attachment key, so a citation key shared by several
    parents is returned deterministically and in full (up to ``limit``) rather than resolved to
    one of them. ``truncated`` reports whether more rows matched than were returned;
    ``parent_keys`` lists every distinct matching parent regardless of that cap.

    No index on ``metadata.citation_key`` is added: the table holds one row per attachment, so a
    scan is cheap, and adding one would change the published schema for existing indexes.
    """
    if limit < 1:
        raise ValueError("limit must be at least 1")
    if not citation_key:
        raise ValueError("citation_key must be non-empty")
    con = connect_readonly(db_path)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            """
            SELECT metadata.*, (
                SELECT COUNT(*) FROM chunks WHERE chunks.record_id = metadata.record_id
            ) AS chunk_count
            FROM metadata
            WHERE citation_key = ?
            ORDER BY zotero_parent_key, zotero_attachment_key
            LIMIT ?
            """,
            (citation_key, limit + 1),
        ).fetchall()
        # Ambiguity must not depend on the record cap: a second parent past it would otherwise be
        # invisible. Distinct parents per key are few, but still bounded.
        parent_keys = [
            str(row[0])
            for row in con.execute(
                "SELECT DISTINCT zotero_parent_key FROM metadata WHERE citation_key = ? "
                "ORDER BY zotero_parent_key LIMIT ?",
                (citation_key, MAX_LOOKUP_PARENT_KEYS),
            ).fetchall()
        ]
    finally:
        con.close()
    records = []
    for row in rows[:limit]:
        record = {**_metadata_dict(row), **_extended_metadata(row)}
        record["chunk_count"] = int(row["chunk_count"])
        records.append(record)
    return {"records": records, "truncated": len(rows) > limit, "parent_keys": parent_keys}


# A citation key of only ASCII whitespace is blank; SQLite's TRIM strips spaces alone by default.
_HAS_CITATION_KEY = "TRIM(COALESCE(citation_key, ''), char(9, 10, 11, 12, 13, 32)) != ''"


def holds_citation_keys(db_path: Path) -> bool:
    """Whether any record in the index has a citation key that is not blank."""
    with contextlib.closing(connect_readonly(db_path)) as con:
        return con.execute(f"SELECT 1 FROM metadata WHERE {_HAS_CITATION_KEY} LIMIT 1").fetchone() is not None


def paper_citation_key_counts(db_path: Path) -> tuple[int, int]:
    """Return ``(papers, papers_with_citation_key)`` for the index.

    A paper is a distinct non-empty Zotero parent key; it has a citation key when any of its
    records has one that is not blank.
    """
    with contextlib.closing(connect_readonly(db_path)) as con:
        papers, with_key = con.execute(
            f"""
            SELECT COUNT(DISTINCT zotero_parent_key),
                   COUNT(DISTINCT CASE WHEN {_HAS_CITATION_KEY} THEN zotero_parent_key END)
            FROM metadata
            WHERE zotero_parent_key != ''
            """
        ).fetchone()
    return int(papers), int(with_key)


IdentifierType = Literal["doi", "isbn"]
MAX_IDENTIFIER_CHARS = 256


def parse_identifier(identifier: str) -> tuple[IdentifierType, str]:
    """Classify identifier as a DOI or an ISBN and return its normalized form.

    A DOI (bare, "doi:" or a doi.org URL) is case-folded, as DOIs are case-insensitive. An ISBN
    is returned in ISBN-13 form, so ISBN-10 and ISBN-13 spellings of one book match each other.
    Anything else, including an ISBN with a wrong check digit, raises ValueError.
    """
    if not isinstance(identifier, str) or not identifier.strip() or len(identifier) > MAX_IDENTIFIER_CHARS:
        raise ValueError(f"identifier must contain 1 to {MAX_IDENTIFIER_CHARS} characters")
    doi = normalize_doi_identifier(identifier)
    if re.fullmatch(r"10\.\d{4,9}/\S+", doi):
        return "doi", doi
    isbn = normalize_isbn(identifier)
    if isbn:
        return "isbn", isbn
    raise ValueError("identifier must be a DOI (10.xxxx/...) or an ISBN-10/ISBN-13 with a valid check digit")


def lookup_identifier(
    db_path: Path,
    identifier: str,
    *,
    limit: int = DEFAULT_CONTEXT_RECORD_LIMIT,
) -> dict[str, object]:
    """Return every indexed attachment whose stored DOI or ISBN equals ``identifier``.

    Exact after normalization (see parse_identifier): a stored DOI is compared in the same
    normalized form, and a stored ISBN field matches when any ISBN it lists does. Nothing is
    looked up online. The result has the shape of lookup_citation_key's plus ``identifier_type``
    and ``normalized``. An index that predates the isbn column matches no ISBN.

    The metadata table holds one row per attachment, so normalizing every non-empty value in
    Python is a cheap scan, and it needs no new index or schema change.
    """
    if limit < 1:
        raise ValueError("limit must be at least 1")
    identifier_type, normalized = parse_identifier(identifier)
    con = connect_readonly(db_path)
    con.row_factory = sqlite3.Row
    try:
        columns = {row[1] for row in con.execute("PRAGMA table_info(metadata)").fetchall()}
        if identifier_type not in columns:
            matching_ids: list[int] = []
        else:
            candidates = con.execute(
                f"SELECT record_id, {identifier_type} AS value FROM metadata WHERE {identifier_type} != ''"
            ).fetchall()
            if identifier_type == "doi":
                matching_ids = [int(row[0]) for row in candidates if normalize_doi_identifier(str(row[1])) == normalized]
            else:
                matching_ids = [int(row[0]) for row in candidates if normalized in extract_isbns(str(row[1]))]
        rows: list[sqlite3.Row] = []
        for start in range(0, len(matching_ids), INDEXED_STATE_BATCH_SIZE):
            batch = matching_ids[start : start + INDEXED_STATE_BATCH_SIZE]
            placeholders = ", ".join("?" for _ in batch)
            rows.extend(
                con.execute(
                    f"""
                    SELECT metadata.*, (
                        SELECT COUNT(*) FROM chunks WHERE chunks.record_id = metadata.record_id
                    ) AS chunk_count
                    FROM metadata
                    WHERE record_id IN ({placeholders})
                    """,
                    batch,
                ).fetchall()
            )
    finally:
        con.close()
    rows.sort(key=lambda row: (str(row["zotero_parent_key"]), str(row["zotero_attachment_key"])))
    parent_keys = {str(row["zotero_parent_key"]) for row in rows}
    records = []
    for row in rows[:limit]:
        record = {**_metadata_dict(row), **_extended_metadata(row)}
        record["chunk_count"] = int(row["chunk_count"])
        records.append(record)
    return {
        "identifier_type": identifier_type,
        "normalized": normalized,
        "records": records,
        "truncated": len(rows) > limit,
        "parent_keys": sorted(parent_keys)[:MAX_LOOKUP_PARENT_KEYS],
    }


# Keys per `IN (...)` query. Older SQLite builds cap bound parameters at 999, and the candidate
# history this is used for grows without bound, so one query over every key could fail outright.
INDEXED_STATE_BATCH_SIZE = 500


def indexed_state_by_attachment(db_path: Path, attachment_keys: Iterable[str]) -> dict[str, dict[str, str]]:
    """Return ``{attachment_key: {extraction_tool, indexed_at, source_sha256}}`` for held keys."""
    keys = sorted(set(attachment_keys))
    states: dict[str, dict[str, str]] = {}
    if not keys:
        return states
    con = connect_readonly(db_path)
    try:
        for start in range(0, len(keys), INDEXED_STATE_BATCH_SIZE):
            batch = keys[start : start + INDEXED_STATE_BATCH_SIZE]
            placeholders = ", ".join("?" for _ in batch)
            rows = con.execute(
                "SELECT zotero_attachment_key, extraction_tool, indexed_at, source_sha256 FROM metadata "
                f"WHERE zotero_attachment_key IN ({placeholders}) ORDER BY record_id",
                batch,
            ).fetchall()
            for key, tool, indexed_at, source_sha256 in rows:
                states[str(key)] = {
                    "extraction_tool": str(tool),
                    "indexed_at": str(indexed_at or ""),
                    "source_sha256": str(source_sha256 or ""),
                }
    finally:
        con.close()
    return states


# What `index_statistics` describes, stated in its own payload. The name "coverage" invited the
# reading these numbers cannot support -- a share of the Zotero library -- so the scope travels
# with the numbers rather than living only in a docstring no MCP client or JSON consumer reads.
INDEX_STATISTICS_SCOPE = "indexed_snapshot"
INDEX_STATISTICS_SCOPE_NOTE = (
    "Statistics about the rows in one published index generation. They describe what was "
    "indexed, not what share of the Zotero library is indexed: an attachment Zotero holds but "
    "that was never converted is absent from every number here. Use `audit-library` for "
    "source-library health."
)


class IndexStatistics(TypedDict):
    """The payload `index_statistics` returns, key for key and in its emitted order."""

    scope: str
    scope_note: str
    generation_id: str | None
    published_at: str | None
    records: int
    chunks: int
    total_chars: int
    total_words: int
    by_classification: dict[str, int]
    by_identity_status: dict[str, int]
    by_extraction_tool: dict[str, int]
    by_has_math: dict[bool, int]
    by_extraction_quality: dict[str, int]
    # `schema_current` only says the columns exist. `zotero_metadata_populated` counts the records
    # that actually hold Zotero fields (a non-empty item type, which any matched parent has), so a
    # rebuilt-but-never-refreshed index is not mistaken for a populated one.
    schema_current: bool
    zotero_metadata_populated: int
    # Whether the stemmed FTS table exists. It is part of schema_current, reported on its own so
    # a caller can name the right fix: a plain rebuild adds it, no Zotero metadata refresh needed.
    stemmed_search: bool
    # Whether the FTS text went through normalize_for_search() (NFKC, CJK bigrams). Like
    # stemmed_search, part of schema_current and added by a plain rebuild.
    search_normalization: bool
    # Section roles (#81): whether chunks carry them, chunk counts per role, records with a
    # detected reference list, and records holding a low-confidence candidate that was kept as
    # body text (a reference heading over prose, a short unheaded list), so wrong exclusions show.
    section_roles: bool
    chunks_by_section_role: dict[str, int]
    records_with_references: int
    records_with_low_confidence_sections: int
    # Whether the abstract and tag search tables exist (#77 F); part of schema_current and added
    # by a plain rebuild.
    abstract_search: bool


_GROUPED_STATISTIC_COLUMNS: tuple[tuple[str, str], ...] = (
    ("by_classification", "classification"),
    ("by_identity_status", "identity_status"),
    ("by_extraction_tool", "extraction_tool"),
)


def index_statistics(
    db_path: Path,
    *,
    generation_id: str | None = None,
    published_at: str | None = None,
) -> IndexStatistics:
    """Summarize one published index generation, aggregating in SQL rather than in Python.

    The previous implementation pulled every metadata row with `SELECT *` and counted them in
    memory to produce eight numbers, so its cost scaled with library size and with the width of
    the widest column -- the text-bearing ones it never looked at. SQLite computes the same
    counts over the same rows without materializing them here.

    `generation_id`/`published_at` are supplied by the caller rather than inferred from
    `db_path`, because the caller resolving the database already read `current.json` (see
    `artifacts.resolve_reader_generation`) and re-reading it here would risk labelling these
    numbers with a different generation's identity. They are reported as `None` when the caller
    does not know them, never guessed.
    """
    con = connect_readonly(db_path)
    con.row_factory = sqlite3.Row
    try:
        totals = con.execute(
            """
            SELECT COUNT(*) AS records,
                   COALESCE(SUM(char_count), 0) AS total_chars,
                   COALESCE(SUM(word_count), 0) AS total_words
            FROM metadata
            """
        ).fetchone()
        chunks = con.execute("SELECT COUNT(*) AS n FROM chunks").fetchone()["n"]
        grouped = {
            payload_key: _grouped_counts(con, column)
            for payload_key, column in _GROUPED_STATISTIC_COLUMNS
        }
        # Kept separate from the string-valued groupings above because its keys are booleans,
        # not column text: `has_math` is stored as 0/1 and has always been reported under
        # true/false rather than under "0"/"1".
        has_math_rows = con.execute(
            """
            SELECT CASE WHEN has_math THEN 1 ELSE 0 END AS flag, COUNT(*) AS n
            FROM metadata
            GROUP BY flag
            """
        ).fetchall()
        # An index built before extraction quality was scored has no such column. Report its rows
        # as "unscored" and say the schema is not current, rather than failing the whole summary.
        columns = {row[1] for row in con.execute("PRAGMA table_info(metadata)").fetchall()}
        stemmed_search = has_stemmed_index(con)
        search_normalization = has_search_normalization(con)
        section_roles = has_section_roles(con)
        abstract_search = has_record_search(con)
        schema_current = (
            set(DERIVED_COLUMNS + ZOTERO_TEXT_COLUMNS + ZOTERO_JSON_COLUMNS) <= columns
            and _page_schema(con)
            and stemmed_search
            and search_normalization
            and section_roles
            and abstract_search
        )
        by_section_role: dict[str, int] = {}
        records_with_references = records_with_low = 0
        if section_roles:
            by_section_role = {
                str(row[0]): int(row[1])
                for row in con.execute(
                    "SELECT section_role, COUNT(*) FROM chunks GROUP BY section_role ORDER BY section_role"
                )
            }
            records_with_references, records_with_low = con.execute(
                """
                SELECT COUNT(DISTINCT CASE WHEN section_role = 'references' THEN record_id END),
                       COUNT(DISTINCT CASE WHEN section_confidence = 'low' THEN record_id END)
                FROM chunks
                """
            ).fetchone()
        populated = (
            int(con.execute("SELECT COUNT(*) FROM metadata WHERE item_type != ''").fetchone()[0])
            if "item_type" in columns
            else 0
        )
        if "quality_label" in columns:
            by_quality = {
                (value or "unscored"): count
                for value, count in _grouped_counts(con, "quality_label").items()
            }
        else:
            by_quality = {"unscored": int(totals["records"])} if totals["records"] else {}
    finally:
        con.close()

    return {
        "scope": INDEX_STATISTICS_SCOPE,
        "scope_note": INDEX_STATISTICS_SCOPE_NOTE,
        "generation_id": generation_id,
        "published_at": published_at,
        "records": int(totals["records"]),
        "chunks": int(chunks),
        "total_chars": int(totals["total_chars"]),
        "total_words": int(totals["total_words"]),
        "by_classification": grouped["by_classification"],
        "by_identity_status": grouped["by_identity_status"],
        "by_extraction_tool": grouped["by_extraction_tool"],
        "by_has_math": {bool(row["flag"]): int(row["n"]) for row in has_math_rows},
        "by_extraction_quality": by_quality,
        "schema_current": schema_current,
        "zotero_metadata_populated": populated,
        "stemmed_search": stemmed_search,
        "search_normalization": search_normalization,
        "section_roles": section_roles,
        "chunks_by_section_role": by_section_role,
        "records_with_references": int(records_with_references),
        "records_with_low_confidence_sections": int(records_with_low),
        "abstract_search": abstract_search,
    }


def list_extraction_quality(
    db_path: Path, *, labels: tuple[str, ...] = ("degraded", "unusable"), limit: int | None = None
) -> list[dict[str, object]]:
    """List records whose extraction quality is one of `labels`, worst first. Path-free.

    This is the reconversion/OCR worklist. An index without quality scores raises
    `IndexSchemaUnsupportedError` with the rebuild command, since an empty list would read as
    "no problems".
    """
    con = connect_readonly(db_path)
    con.row_factory = sqlite3.Row
    try:
        columns = {row[1] for row in con.execute("PRAGMA table_info(metadata)").fetchall()}
        if "quality_label" not in columns:
            raise IndexSchemaUnsupportedError(
                f"{db_path} predates extraction-quality scores. Rebuild it with "
                "'zotero-pdf-text rebuild-index' to compute them."
            )
        marks = ",".join("?" for _ in labels)
        rows = con.execute(
            f"""
            SELECT zotero_attachment_key, zotero_parent_key, title, extraction_tool, page_count,
                   char_count, quality_label, quality_score, quality_signals
            FROM metadata
            WHERE quality_label IN ({marks})
            ORDER BY quality_score, zotero_attachment_key
            {"LIMIT ?" if limit is not None else ""}
            """,
            (*labels, *([limit] if limit is not None else [])),
        ).fetchall()
    finally:
        con.close()
    return [
        {
            "attachment_key": row["zotero_attachment_key"],
            "parent_key": row["zotero_parent_key"],
            "title": row["title"],
            "extraction_tool": row["extraction_tool"],
            "page_count": row["page_count"],
            "char_count": int(row["char_count"] or 0),
            "label": row["quality_label"],
            "score": row["quality_score"],
            "signals": _load_signals(row["quality_signals"]),
        }
        for row in rows
    ]


def _grouped_counts(con: sqlite3.Connection, column: str) -> dict[str, int]:
    """Count metadata rows per distinct value of `column`, normalizing NULL to the empty string.

    `column` is interpolated into SQL, so it is never caller-supplied: the only values that
    reach here are the literals in `_GROUPED_STATISTIC_COLUMNS`.
    """
    rows = con.execute(
        f"""
        SELECT COALESCE({column}, '') AS value, COUNT(*) AS n
        FROM metadata
        GROUP BY value
        """
    ).fetchall()
    return {str(row["value"]): int(row["n"]) for row in rows}


def coverage_report(db_path: Path) -> IndexStatistics:
    """Deprecated alias for `index_statistics`, kept so existing callers keep working.

    It cannot report a generation, because it never received one.
    """
    return index_statistics(db_path)


def _create_schema(con: sqlite3.Connection) -> None:
    con.executescript(
        """
        CREATE TABLE metadata (
            record_id INTEGER PRIMARY KEY,
            zotero_parent_key TEXT NOT NULL,
            zotero_attachment_key TEXT NOT NULL,
            title TEXT NOT NULL,
            creators TEXT NOT NULL,
            year TEXT NOT NULL,
            doi TEXT NOT NULL,
            citation_key TEXT NOT NULL,
            source_path TEXT NOT NULL,
            markdown_path TEXT NOT NULL,
            markdown_sha256 TEXT NOT NULL,
            extraction_tool TEXT NOT NULL,
            char_count INTEGER NOT NULL,
            word_count INTEGER NOT NULL,
            page_count TEXT NOT NULL,
            classification TEXT NOT NULL,
            identity_status TEXT NOT NULL,
            identity_rule TEXT NOT NULL,
            has_math INTEGER NOT NULL DEFAULT 0,
            source_sha256 TEXT NOT NULL DEFAULT '',
            indexed_at TEXT NOT NULL DEFAULT '',
            item_type TEXT NOT NULL DEFAULT '',
            abstract TEXT NOT NULL DEFAULT '',
            venue TEXT NOT NULL DEFAULT '',
            journal_abbreviation TEXT NOT NULL DEFAULT '',
            volume TEXT NOT NULL DEFAULT '',
            issue TEXT NOT NULL DEFAULT '',
            pages TEXT NOT NULL DEFAULT '',
            date TEXT NOT NULL DEFAULT '',
            publisher TEXT NOT NULL DEFAULT '',
            place TEXT NOT NULL DEFAULT '',
            isbn TEXT NOT NULL DEFAULT '',
            issn TEXT NOT NULL DEFAULT '',
            url TEXT NOT NULL DEFAULT '',
            language TEXT NOT NULL DEFAULT '',
            detected_language TEXT NOT NULL DEFAULT '',
            tags TEXT NOT NULL DEFAULT '[]',
            creators_structured TEXT NOT NULL DEFAULT '[]',
            quality_score REAL,
            quality_label TEXT NOT NULL DEFAULT '',
            quality_signals TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX metadata_attachment_key_idx ON metadata(zotero_attachment_key);
        CREATE INDEX metadata_parent_key_idx ON metadata(zotero_parent_key);
        CREATE TABLE chunks (
            chunk_id INTEGER PRIMARY KEY,
            record_id INTEGER NOT NULL,
            chunk_index INTEGER NOT NULL,
            start_char INTEGER NOT NULL,
            end_char INTEGER NOT NULL,
            text TEXT NOT NULL,
            page_start INTEGER,
            page_end INTEGER,
            heading_path TEXT NOT NULL DEFAULT '',
            section_role TEXT NOT NULL DEFAULT 'body',
            section_confidence TEXT NOT NULL DEFAULT '',
            FOREIGN KEY(record_id) REFERENCES metadata(record_id)
        );
        CREATE INDEX chunks_record_chunk_idx ON chunks(record_id, chunk_index);
        CREATE TABLE pages (
            record_id INTEGER NOT NULL,
            page INTEGER NOT NULL,
            start_char INTEGER NOT NULL,
            end_char INTEGER NOT NULL,
            text TEXT NOT NULL,
            PRIMARY KEY(record_id, page),
            FOREIGN KEY(record_id) REFERENCES metadata(record_id)
        );
        CREATE VIRTUAL TABLE chunks_fts USING fts5(
            title,
            creators,
            text,
            citation_key,
            record_id UNINDEXED,
            chunk_id UNINDEXED,
            tokenize='unicode61 remove_diacritics 2'
        );
        CREATE VIRTUAL TABLE chunks_fts_stemmed USING fts5(
            title,
            creators,
            text,
            citation_key,
            record_id UNINDEXED,
            chunk_id UNINDEXED,
            content='chunks_fts',
            tokenize='porter unicode61 remove_diacritics 2'
        );
        CREATE VIRTUAL TABLE abstracts_fts USING fts5(
            abstract,
            source UNINDEXED,
            tokenize='unicode61 remove_diacritics 2'
        );
        CREATE VIRTUAL TABLE abstracts_fts_stemmed USING fts5(
            abstract,
            source UNINDEXED,
            content='abstracts_fts',
            tokenize='porter unicode61 remove_diacritics 2'
        );
        CREATE VIRTUAL TABLE tags_fts USING fts5(
            name,
            record_id UNINDEXED,
            display UNINDEXED,
            tokenize='unicode61 remove_diacritics 2'
        );
        """
    )
    con.execute(f"CREATE TABLE {SEARCH_NORMALIZATION_TABLE} (version TEXT NOT NULL)")
    con.execute(f"INSERT INTO {SEARCH_NORMALIZATION_TABLE} (version) VALUES (?)", (SEARCH_NORMALIZATION_VERSION,))


def _insert_metadata(con: sqlite3.Connection, record: dict[str, object]) -> int:
    columns = [
        "zotero_parent_key",
        "zotero_attachment_key",
        "title",
        "creators",
        "year",
        "doi",
        "citation_key",
        "source_path",
        "markdown_path",
        "markdown_sha256",
        "extraction_tool",
        "char_count",
        "word_count",
        "page_count",
        "classification",
        "identity_status",
        "identity_rule",
        "has_math",
        "source_sha256",
        "indexed_at",
    ]
    # Coerce by column name, not by position. The previous positional form (values[11], values[17])
    # silently bound the wrong value to the wrong column the moment a column was inserted anywhere
    # above it -- which is exactly what adding source_sha256/indexed_at would have done.
    integer_columns = {"char_count", "word_count"}
    boolean_columns = {"has_math"}
    values: list[object] = []
    for column in columns:
        if column in integer_columns:
            values.append(int(cast("int | float | str", record.get(column) or 0)))
        elif column in boolean_columns:
            values.append(int(bool(record.get(column, False))))
        else:
            values.append(_string(record.get(column)))
    # Fields added after the first release are optional keys: a record without them (an older
    # JSONL, a manifest rebuild) stores empty values, never a guess.
    for column in ZOTERO_TEXT_COLUMNS:
        columns.append(column)
        values.append(_string(record.get(column)))
    for column in ZOTERO_JSON_COLUMNS:
        columns.append(column)
        values.append(_json_list(record.get(column)))
    record_text = record.get("text", "")
    record_text = record_text if isinstance(record_text, str) else ""
    score, label, signals = score_extraction(record_text, cast("str | int | None", record.get("page_count")))
    columns.extend(DERIVED_COLUMNS)
    values.extend([detect_language(record_text), score, label, quality_signals_json(signals)])
    cursor = con.execute(
        f"INSERT INTO metadata ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
        values,
    )
    return int(cast(int, cursor.lastrowid))


# Zotero-derived fields stored beside the original metadata. Every one is optional for readers:
# an index built before they existed lacks the columns and opens with these values empty.
ZOTERO_TEXT_COLUMNS: tuple[str, ...] = (
    "item_type",
    "abstract",
    "venue",
    "journal_abbreviation",
    "volume",
    "issue",
    "pages",
    "date",
    "publisher",
    "place",
    "isbn",
    "issn",
    "url",
    "language",
)
ZOTERO_JSON_COLUMNS: tuple[str, ...] = ("tags", "creators_structured")
# Computed at build from the stored Markdown; absent from older indexes.
DERIVED_COLUMNS: tuple[str, ...] = ("detected_language", "quality_score", "quality_label", "quality_signals")

# Response caps. Abstracts and tags are untrusted library content; bound what one call returns.
MAX_ABSTRACT_CHARS = 2000
MAX_TAGS = 30
MAX_CREATORS = 100


def _json_list(value: object) -> str:
    return json.dumps(value if isinstance(value, list) else [], ensure_ascii=False, separators=(",", ":"))


def _load_json_list(value: object, cap: int) -> list[object]:
    try:
        loaded = json.loads(value) if isinstance(value, str) and value else []
    except ValueError:
        return []
    return loaded[:cap] if isinstance(loaded, list) else []


def _load_signals(value: object) -> dict[str, object]:
    try:
        loaded = json.loads(value) if isinstance(value, str) and value else {}
    except ValueError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _extended_metadata(row: sqlite3.Row) -> dict[str, object]:
    """Zotero-derived and quality fields of one row, capped; empty when the index predates them."""
    present = set(row.keys())
    result: dict[str, object] = {}
    for column in ZOTERO_TEXT_COLUMNS:
        result[column] = str(row[column] or "") if column in present else ""
    result["abstract"] = str(result["abstract"])[:MAX_ABSTRACT_CHARS]
    result["tags"] = _load_json_list(row["tags"], MAX_TAGS) if "tags" in present else []
    result["creators_structured"] = (
        _load_json_list(row["creators_structured"], MAX_CREATORS) if "creators_structured" in present else []
    )
    result["detected_language"] = str(row["detected_language"] or "") if "detected_language" in present else ""
    score = row["quality_score"] if "quality_score" in present else None
    result["extraction_quality"] = {
        "label": str(row["quality_label"] or "") if "quality_label" in present else "",
        "score": float(score) if score is not None else None,
        "signals": _load_signals(row["quality_signals"]) if "quality_signals" in present else {},
    }
    return result


# Generated Markdown image references (``![alt](path)``, with an optional ``"title"`` inside the
# parentheses). Only the FTS body column drops the markup around the alt text: a filename echoing
# the paper title must not read as body-text evidence, and an absolute image path must not surface
# in a snippet. The alt text stays searchable, and the `chunks` table keeps the original Markdown,
# so passage retrieval and chunk_sha256 are unchanged.
# Where a destination scan stands: the index it reads next, its open title quote (if any), whether
# its title started on the next line, and how many parentheses it has open.
_ScanFrame = tuple[int, str | None, bool, int]
# Result of a scan: the index past its closing ``)`` (None when unterminated), and whether the
# title started on the next line.
_ScanResult = tuple[int | None, bool]
# A scan started at an image ``(`` in a given state: (index, open title quote, title on next line).
_ScanKey = tuple[int, str | None, bool]
_ANGLE_DESTINATION_STOP_RE = re.compile(r"[>\n]")
# The characters _scan_destination acts on, outside a title and inside each kind of title.
_DESTINATION_STOPS: dict[str | None, re.Pattern[str]] = {
    None: re.compile(r"[\n\\\"'()]"),
    "'": re.compile(r"[\n'(]"),
    '"': re.compile(r'[\n"(]'),
}


def _scan_destination(
    text: str, start: int, image_parens: set[int], known: dict[_ScanKey, _ScanResult], limit: int
) -> _ScanResult:
    """Read an image destination from ``start`` until the ``)`` that closes it.

    Destinations may hold balanced parentheses (``OneDrive (Work)/fig.png``) and carry an optional
    quoted title, so the first ``)`` is not necessarily the end. As in CommonMark, the title may
    start on the next line and a quoted title may continue across lines, but a blank line always
    ends the reference.

    A scan's future depends only on its position, its state (open quote, title on the next line)
    and how many parentheses it has open. So on reaching an image ``(`` (one of ``image_parens``)
    it takes the result of a scan started there in its state, with no parenthesis open, from
    ``known``, computing and keeping it first when missing: a failure there is its failure, and a
    ``)`` there closes one of its own parentheses or the destination. Every such result is
    computed once, so all the scans of a text take linear time between them, where reading each
    on its own made a line of unterminated references cost quadratic time. Pending scans wait on
    a stack, not in recursion, since one can wait on the next across a whole line.

    The scan reads no character at or past ``limit`` and fails when it would have to. A result
    cut short by the limit is kept in ``known`` too: it is reused only by scans with a lower limit
    (see _image_destination_ends), which would be cut short as well.
    """
    keys: list[_ScanKey | None] = [None]
    frames: list[_ScanFrame] = [(start, None, False, 0)]
    while True:
        key = keys[-1]
        origin = -1 if key is None else key[0]
        i, quote, title_line_break, depth = frames[-1]
        result: _ScanResult | None = None
        waiting = False
        while result is None:
            found = _DESTINATION_STOPS[quote].search(text, i, limit)
            if found is None:
                result = (None, False)
                break
            i = found.start()
            char = text[i]
            if char == "(" and i != origin and i in image_parens:
                inner = known.get((i, quote, title_line_break))
                if inner is None:
                    frames[-1] = (i, quote, title_line_break, depth)
                    keys.append((i, quote, title_line_break))
                    frames.append((i, quote, title_line_break, 0))
                    waiting = True
                    break
                end, line_break = inner
                if end is None or depth == 0:
                    result = inner
                    break
                depth -= 1
                i, quote, title_line_break = end, None, line_break
                continue
            if char == "\n":
                following = i + 1
                while following < limit and text[following] in " \t":
                    following += 1
                if following >= limit or text[following] == "\n":
                    result = (None, False)
                    break
                if quote is None:
                    # Only the whitespace before a title may break the line, and only once.
                    if title_line_break or text[following] not in "\"'":
                        result = (None, False)
                        break
                    title_line_break = True
                    quote = text[following]
                    i = following + 1
                    continue
            elif quote is not None:
                if char == quote:
                    quote = None
            elif char == "\\" and i + 1 < limit:
                i += 1
            elif char in "\"'" and text[i - 1] in " \t":
                quote = char
            elif char == "(":
                depth += 1
            elif char == ")":
                if depth == 0:
                    result = (i + 1, title_line_break)
                    break
                depth -= 1
            i += 1
        if waiting:
            continue
        assert result is not None
        frames.pop()
        keys.pop()
        if key is None:
            return result
        known[key] = result


def image_markup_spans(text: str) -> list[tuple[int, int]]:
    """Character spans of image markup (``![`` and ``](destination)``) in the whole record text.

    Spans are found before chunking, so a reference split across a chunk boundary or overlap is
    still blanked in every chunk that holds part of it.
    """
    spans: list[tuple[int, int]] = []
    for start, alt_end, end in _image_references(text):
        spans.append((start, start + 2))
        spans.append((alt_end, end))
    return spans


def image_destination_spans(text: str) -> list[tuple[int, int]]:
    """Character spans of each image's destination, between its ``(`` and closing ``)``.

    Read per request, so destinations are bounded by MAX_IMAGE_DESTINATION_CHARS: a line of
    unterminated references then costs linear rather than quadratic time.
    """
    return [
        (alt_end + 2, end - 1)
        for _, alt_end, end in _image_references(text, max_destination_chars=MAX_IMAGE_DESTINATION_CHARS)
    ]


def _image_references(text: str, *, max_destination_chars: int | None = None) -> Iterable[tuple[int, int, int]]:
    """Yield ``(start of "![", index of "]", index past ")")`` for each complete image reference.

    A failed reference resumes the search at its ``]``: every ``![`` before it would find the same
    ``]`` and destination, and fail the same way.
    """
    ends = _image_destination_ends(text, max_destination_chars)
    pos = 0
    while (start := text.find("![", pos)) != -1:
        alt_end = text.find("]", start + 2)
        if alt_end == -1:
            break
        if not text.startswith("(", alt_end + 1):
            pos = alt_end
            continue
        end = ends[alt_end + 1]
        if end is None:
            pos = alt_end
            continue
        yield start, alt_end, end
        pos = end


def _image_destination_ends(text: str, max_chars: int | None) -> dict[int, int | None]:
    """The index past the ``)`` closing each image destination, keyed by its ``(``.

    Each ``(`` an ``![...]`` leads to opens a destination, optionally wrapped in ``<...>`` (which
    may not span lines). The value is None when the destination is unterminated, or longer than
    ``max_chars`` when that bound is given. The scans share their results (see _scan_destination),
    destinations that start at the same index (every ``<`` before one ``>``) share one scan, and
    the first ``>`` or line break after each ``(`` is carried backwards rather than searched for
    again, so a long line of unterminated references takes linear time.

    With a bound, no scan reads past it: the bound is each scan's ``limit``. The destinations are
    read last to first, so each limit is lower than those of the scans before it, and a shared
    result that one limit cut short is cut short by every later one too.
    """
    open_parens: list[int] = []
    pos = 0
    while (start := text.find("![", pos)) != -1:
        alt_end = text.find("]", start + 2)
        if alt_end == -1:
            break
        if text.startswith("(", alt_end + 1):
            open_parens.append(alt_end + 1)
        pos = alt_end
    image_parens = set(open_parens)
    known: dict[_ScanKey, _ScanResult] = {}
    scanned: dict[int, int | None] = {}
    ends: dict[int, int | None] = {}
    angle_stop = len(text)
    searched_from = len(text)
    for open_paren in reversed(open_parens):
        match = _ANGLE_DESTINATION_STOP_RE.search(text, open_paren + 1, searched_from)
        if match:
            angle_stop = match.start()
        searched_from = open_paren + 1
        limit = len(text) if max_chars is None else min(len(text), open_paren + 1 + max_chars)
        i = open_paren + 1
        while i < len(text) and text[i] in " \t":
            i += 1
        scan_start: int | None = None
        if not text.startswith("<", i):
            scan_start = i
        elif angle_stop < limit and text[angle_stop] == ">":
            scan_start = angle_stop + 1
        end: int | None = None
        if scan_start is not None:
            if scan_start not in scanned:
                scanned[scan_start] = _scan_destination(text, scan_start, image_parens, known, limit)[0]
            end = scanned[scan_start]
        # A scan bounded at max_chars reads what the unbounded one reads until it closes or passes
        # the bound, so it succeeds exactly when the unbounded one closes within the bound. A
        # shared result may come from a scan with a higher limit.
        if end is not None and end > limit:
            end = None
        ends[open_paren] = end
    return ends


def fts_body_text(text: str, start: int, spans: list[tuple[int, int]]) -> str:
    """Return a chunk (``text`` at record offset ``start``) with image markup blanked out.

    ``spans`` are in order and do not overlap, as image_markup_spans returns them.
    """
    end = start + len(text)
    chars = list(text)
    # Start at the first span that ends inside the chunk, not at the record's first image.
    for i in range(bisect.bisect_right(spans, start, key=lambda span: span[1]), len(spans)):
        span_start, span_end = spans[i]
        if span_start >= end:
            break
        lo, hi = max(span_start, start), min(span_end, end)
        if lo < hi:
            chars[lo - start : hi - start] = " " * (hi - lo)
    return "".join(chars)


def _insert_chunk(
    con: sqlite3.Connection,
    record_id: int,
    record: dict[str, object],
    chunk: ChunkTuple,
    image_spans: list[tuple[int, int]],
    page_map: PageMap | None = None,
) -> None:
    chunk_index, start_char, end_char, text, heading_path, section_role, section_confidence = chunk
    pages = page_range(page_map, start_char, end_char) if page_map else None
    page_start, page_end = pages if pages else (None, None)
    cursor = con.execute(
        """
        INSERT INTO chunks (
            record_id, chunk_index, start_char, end_char, text, page_start, page_end, heading_path,
            section_role, section_confidence
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            record_id, chunk_index, start_char, end_char, text, page_start, page_end, heading_path,
            section_role, section_confidence,
        ),
    )
    chunk_id = int(cast(int, cursor.lastrowid))
    fts_row = (
        chunk_id,
        normalize_for_search(_string(record.get("title"))),
        normalize_for_search(_string(record.get("creators"))),
        normalize_for_search(fts_body_text(text, start_char, image_spans)),
        normalize_for_search(_string(record.get("citation_key"))),
        record_id,
        chunk_id,
    )
    # The stemmed table is external-content over chunks_fts: it must receive exactly the same row
    # under the same rowid, or its highlights would mark the wrong text.
    for table in ("chunks_fts", STEMMED_FTS_TABLE):
        con.execute(
            f"""
            INSERT INTO {table} (rowid, title, creators, text, citation_key, record_id, chunk_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            fts_row,
        )


def _insert_pages(con: sqlite3.Connection, record_id: int, text: str, page_map: PageMap | None) -> None:
    for page, start_char, end_char in page_map or ():
        con.execute(
            "INSERT INTO pages (record_id, page, start_char, end_char, text) VALUES (?, ?, ?, ?, ?)",
            (record_id, page, start_char, end_char, text[start_char:end_char]),
        )


def abstract_search_text(abstract: str) -> str:
    """A Zotero abstract as plain text for search: markup tags (<p>, <i>, <jats:p>) and entities removed."""
    return " ".join(html.unescape(_MARKUP_TAG_RE.sub(_markup_separator, abstract)).split())


def _markup_separator(match: re.Match[str]) -> str:
    """Nothing for inline tags (also JATS-prefixed, like jats:sub), a space for block tags such as <p>."""
    name = match.group(1).lower().rsplit(":", 1)[-1]
    return "" if name in _INLINE_MARKUP_TAGS else " "


def _tag_names(value: object) -> list[str]:
    """Distinct non-empty tag names from a record's Zotero tags ({name, type} objects), in order."""
    names: list[str] = []
    for tag in value if isinstance(value, list) else []:
        name = tag.get("name") if isinstance(tag, dict) else tag
        if isinstance(name, str) and name.strip() and name not in names:
            names.append(name)
    return names


def _insert_record_search(con: sqlite3.Connection, record_id: int, record: dict[str, object]) -> None:
    source = abstract_search_text(_string(record.get("abstract")))
    if source:
        # The stemmed table is external-content over abstracts_fts: same row, same rowid.
        for table in (ABSTRACT_FTS_TABLE, STEMMED_ABSTRACT_FTS_TABLE):
            con.execute(
                f"INSERT INTO {table} (rowid, abstract, source) VALUES (?, ?, ?)",
                (record_id, normalize_for_search(source), source),
            )
    con.executemany(
        f"INSERT INTO {TAG_FTS_TABLE} (name, record_id, display) VALUES (?, ?, ?)",
        [(normalize_for_search(name), record_id, name) for name in _tag_names(record.get("tags"))],
    )


def has_record_search(con: sqlite3.Connection) -> bool:
    """Whether this index has the abstract and tag search tables (built after #77 F)."""
    names = {
        row[0]
        for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name IN (?, ?, ?)",
            (ABSTRACT_FTS_TABLE, STEMMED_ABSTRACT_FTS_TABLE, TAG_FTS_TABLE),
        )
    }
    return len(names) == 3


def has_search_normalization(con: sqlite3.Connection) -> bool:
    """Whether this index's FTS columns hold normalize_for_search() text (built after #138)."""
    return (
        con.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (SEARCH_NORMALIZATION_TABLE,)
        ).fetchone()
        is not None
    )


def has_stemmed_index(con: sqlite3.Connection) -> bool:
    """Whether this index has the stemmed FTS table (built after stemmed search existed)."""
    return (
        con.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (STEMMED_FTS_TABLE,)
        ).fetchone()
        is not None
    )


def has_section_roles(con: sqlite3.Connection) -> bool:
    """Whether chunks carry section roles (indexes built after #81)."""
    columns = {row[1] for row in con.execute("PRAGMA table_info(chunks)").fetchall()}
    return set(SECTION_CHUNK_COLUMNS) <= columns


def _chunk_section_column(con: sqlite3.Connection, alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    return f"{prefix}section_role" if has_section_roles(con) else "'' AS section_role"


def validate_sections(sections: object) -> tuple[str, ...] | None:
    """A sections filter as a sorted tuple of known roles; None means every role."""
    if sections is None:
        return None
    if isinstance(sections, str) or not isinstance(sections, Iterable):
        raise ValueError("sections must be a list of section roles")
    values = list(sections)
    if not values:
        raise ValueError("sections must name at least one section role")
    unknown = [value for value in values if value not in SECTION_ROLES]
    if unknown:
        raise ValueError(f"unknown section role {unknown[0]!r}; use one of {', '.join(SECTION_ROLES)}")
    return tuple(sorted(set(values)))


# The agent-facing choice over reference lists (#81): exclude them (what papers say), search only
# them (which papers cite a work), or search everything. Maps onto search_fts's sections filter.
ReferenceLists = Literal["exclude", "include", "only"]
REFERENCE_LISTS: tuple[ReferenceLists, ...] = ("exclude", "include", "only")
# Excluding by default waits for judged retrieval evidence (#81); this is the one constant to flip.
DEFAULT_REFERENCE_LISTS: ReferenceLists = "include"
_REFERENCE_LIST_SECTIONS: dict[str, tuple[str, ...] | None] = {
    "exclude": ("appendix", "body", "front_matter"),
    "include": None,
    "only": ("references",),
}


def validate_reference_lists(value: object) -> ReferenceLists:
    if value not in REFERENCE_LISTS:
        raise ValueError(f"use one of {', '.join(REFERENCE_LISTS)} for reference_lists")
    return cast(ReferenceLists, value)


def search_reference_scope(
    db_path: Path, query: str | None = None, *, reference_lists: object = DEFAULT_REFERENCE_LISTS, **kwargs: object
) -> tuple[list[SearchResult], str]:
    """search_fts with a reference_lists choice; returns the hits and the scope that applied.

    "only" needs a query and matches body text only (see search_fts sections). A metadata-only
    search applies no section filter, so it reports "include" whatever was asked. On an index
    built before section roles, "exclude" searches everything and reports the scope as
    "unavailable"; "only" raises SectionsUnavailableError.
    """
    scope = validate_reference_lists(reference_lists)
    has_query = query is not None and bool(query.strip())
    if scope == "only" and not has_query:
        raise ValueError("reference_lists 'only' needs a query")
    if not has_query:
        return search_fts(db_path, query, **kwargs), "include"  # type: ignore[arg-type]
    sections = _REFERENCE_LIST_SECTIONS[scope]
    try:
        return search_fts(db_path, query, sections=sections, **kwargs), scope  # type: ignore[arg-type]
    except SectionsUnavailableError:
        if scope != "exclude":
            raise
        return search_fts(db_path, query, **kwargs), "unavailable"  # type: ignore[arg-type]


def _page_schema(con: sqlite3.Connection) -> bool:
    """Whether this index has the page table and chunk page columns (built after page maps)."""
    if con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'pages'").fetchone() is None:
        return False
    columns = {row[1] for row in con.execute("PRAGMA table_info(chunks)").fetchall()}
    return set(PAGE_CHUNK_COLUMNS) <= columns


def _chunk_page_columns(con: sqlite3.Connection, alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    if _page_schema(con):
        return ", ".join(f"{prefix}{column}" for column in PAGE_CHUNK_COLUMNS)
    return "NULL AS page_start, NULL AS page_end, '' AS heading_path"


# Where an ATX heading line can start; _heading_lines reads the rest of the line.
_HEADING_START_RE = re.compile(r"^(#{1,6})[ \t]", re.MULTILINE)
_FENCE_RE = re.compile(r"^[ \t]{0,3}(```|~~~)", re.MULTILINE)
# The plain-text fallback's page markers look like headings but are not document structure.
_FALLBACK_PAGE_MARKER_RE = FALLBACK_PAGE_MARKER_RE
_LAST_SPACE_RE = re.compile(r"\s+(?!.*\s)", re.DOTALL)
_PARAGRAPH_BREAK_RE = re.compile(r"\n[ \t]*\n")
_SENTENCE_END_RE = re.compile(r"(?<=[.!?])[\"')\]]*\s+")


def _chunk_text(text: str, chunk_chars: int, overlap_chars: int) -> Iterable[tuple[int, int, int, str, str]]:
    """Split text into chunks that follow its structure: (index, start, end, text, heading_path).

    See chunk_document, which also yields each chunk's section role and confidence.
    """
    for chunk in chunk_document(text, chunk_chars, overlap_chars):
        yield chunk[:5]


def chunk_document(text: str, chunk_chars: int, overlap_chars: int) -> Iterable[ChunkTuple]:
    """Split text into chunks: (index, start, end, text, heading_path, section_role, section_confidence).

    Rules, in order: a chunk never crosses a section-role boundary (sections.classify_regions) or
    a Markdown heading, except that a section shorter than chunk_chars // MIN_SECTION_CHARS_FRACTION
    is merged into the section after it when both have the same role; within a section, whole
    paragraphs are packed up to chunk_chars; a paragraph longer than that is split at sentence
    ends, consecutive pieces overlapping by up to overlap_chars; a sentence longer than chunk_chars
    is cut at chunk_chars. Offsets address ``text``; chunk text is the stripped slice. heading_path
    joins the enclosing headings with " > ".
    """
    _validate_chunking(chunk_chars, overlap_chars)
    if not text:
        return
    chunk_index = 0
    spans, headings, regions = _sections(text, max(chunk_chars // MIN_SECTION_CHARS_FRACTION, 1))
    heading_offsets = [heading_start for heading_start, _path, _body in headings]
    for sec_start, sec_end in spans:
        for start, end in _pack_section(text, sec_start, sec_end, chunk_chars, overlap_chars):
            raw = text[start:end]
            chunk = raw.strip()
            heading_path = _heading_path_at(headings, heading_offsets, start, end)
            if chunk:
                lead = len(raw) - len(raw.lstrip())
                region = region_at(regions, start + lead)
                yield (
                    chunk_index, start + lead, start + lead + len(chunk), chunk, heading_path,
                    region.role, region.confidence,
                )
                chunk_index += 1


def _heading_lines(text: str) -> Iterable[tuple[int, str, int, str]]:
    """Yield ``(start, line, level, title)`` for each ATX heading line, in linear time.

    Matches exactly what ``^(#{1,6})[ \\t]+(.+?)[ \\t#]*$`` (MULTILINE) matched, ``line`` being the
    whole match and ``title`` its second group, without that pattern's quadratic backtracking on a
    long line of ``# # # ...``. The title is the rest of the line after the spaces that follow the
    hashes, less any trailing spaces, tabs and ``#``, but always at least one character.
    """
    for match in _HEADING_START_RE.finditer(text):
        line_end = text.find("\n", match.end())
        if line_end == -1:
            line_end = len(text)
        rest = text[match.end(1) : line_end]
        leading = len(rest) - len(rest.lstrip(" \t"))
        if leading == len(rest):
            # Only spaces and tabs: the title is the last of them, if one is left for it.
            if leading < 2:
                continue
            title = rest[-1]
        else:
            title = rest[leading : max(leading + 1, len(rest.rstrip(" \t#")))]
        yield match.start(), text[match.start() : line_end], len(match.group(1)), title


def _sections(
    text: str, min_chars: int
) -> tuple[list[tuple[int, int]], list[tuple[int, str, bool]], list[Region]]:
    """Return spans that start at headings or role boundaries, the headings, and the role regions.

    Small spans are merged forward unless the next span starts a new role. Each heading entry is
    (start, heading_path, has_body); the first entry covers any text before the first heading. A
    role boundary inside a heading's section (an unheaded reference list) adds an entry with that
    heading's path.
    """
    fences = [m.start() for m in _FENCE_RE.finditer(text)]
    starts: list[tuple[int, str]] = [(0, "")]
    found: list[Heading] = []
    stack: list[tuple[int, str]] = []
    for heading_start, line, level, raw_title in _heading_lines(text):
        # A "#" line inside a code fence (an odd number of fence lines before it) is code.
        if bisect.bisect_left(fences, heading_start) % 2 or _FALLBACK_PAGE_MARKER_RE.fullmatch(line):
            continue
        title = raw_title.replace("**", "").replace("__", "").strip()
        while stack and stack[-1][0] >= level:
            stack.pop()
        # Cut here too, so a very long parent title is not joined again for every heading under it.
        stack.append((level, title[:MAX_HEADING_PATH_CHARS]))
        path = " > ".join(name for _level, name in stack if name)
        starts.append((heading_start, path[:MAX_HEADING_PATH_CHARS]))
        found.append(Heading(heading_start, level, title))
    regions = classify_regions(text, found)
    role_starts = {region.start for region in regions}
    heading_starts = {start for start, _path in starts}
    offsets = [start for start, _path in starts]
    starts += [
        (boundary, starts[bisect.bisect_right(offsets, boundary) - 1][1])
        for boundary in role_starts - heading_starts
    ]
    starts.sort(key=lambda entry: entry[0])
    bounds = [start for start, _path in starts] + [len(text)]
    headings = [
        (start, path, _has_body(text, start, bounds[i + 1], heading=start in heading_starts and i > 0))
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


def _heading_path_at(headings: list[tuple[int, str, bool]], offsets: list[int], start: int, end: int) -> str:
    """The path of the section a chunk's text begins under.

    That is the section holding ``start``, unless it is a bare heading: then the first section
    inside the chunk that has text, so a run of headings takes the one its text sits under.
    """
    index = max(bisect.bisect_right(offsets, start) - 1, 0)
    for i in range(index, len(headings)):
        heading_start, path, has_body = headings[i]
        if heading_start >= end:
            break
        if has_body:
            return path
    return headings[index][1]


def _has_body(text: str, start: int, end: int, *, heading: bool) -> bool:
    section = text[start:end]
    if heading:
        section = section.split("\n", 1)[1] if "\n" in section else ""
    return bool(section.strip())


def _pack_section(text: str, start: int, end: int, chunk_chars: int, overlap_chars: int) -> Iterable[tuple[int, int]]:
    """Yield (start, end) spans packing the section's paragraphs into at most chunk_chars each."""
    breaks = [m.end() for m in _PARAGRAPH_BREAK_RE.finditer(text, start, end)]
    current_start: int | None = None
    current_end = start
    # Where the packed text starts, None while it is all whitespace.
    first_text: int | None = None
    for p_start, p_end in zip([start] + breaks, breaks + [end]):
        paragraph = text[p_start:p_end]
        stripped = paragraph.strip()
        lead = p_start + len(paragraph) - len(paragraph.lstrip())
        if current_start is not None:
            # len(text[current_start:p_end].strip()) <= chunk_chars, without reading the packed
            # span again for every paragraph: long runs of blank ones would take quadratic time.
            if not stripped or lead + len(stripped) - (lead if first_text is None else first_text) <= chunk_chars:
                current_end = p_end
                if first_text is None and stripped:
                    first_text = lead
                continue
            yield current_start, current_end
            current_start = None
        if len(stripped) <= chunk_chars:
            current_start, current_end = p_start, p_end
            first_text = lead if stripped else None
        else:
            yield from _split_long(text, p_start, p_end, chunk_chars, overlap_chars)
    if current_start is not None:
        yield current_start, current_end


def _split_long(text: str, start: int, end: int, chunk_chars: int, overlap_chars: int) -> Iterable[tuple[int, int]]:
    """Split one over-long paragraph at sentence ends, overlapping consecutive pieces."""
    sentence_starts = [m.end() for m in _SENTENCE_END_RE.finditer(text, start, end) if m.end() < end]
    pos = previous_cut = start
    while pos < end:
        limit = pos + chunk_chars
        if limit >= end:
            yield pos, end
            return
        # Past the previous cut, so an overlapping piece never ends where the one before it did.
        fitting = bisect.bisect_right(sentence_starts, limit)
        word_safe = True
        if fitting and sentence_starts[fitting - 1] > max(pos, previous_cut):
            cut = sentence_starts[fitting - 1]
        else:
            # No sentence end fits: cut before the last word that would not fit, so no search
            # token is split between two chunks. Only text without whitespace is cut mid-word.
            space = _LAST_SPACE_RE.search(text, max(pos, previous_cut) + 1, limit + 1)
            cut = space.end() if space else limit
            word_safe = space is not None
        previous_cut = cut
        yield pos, cut
        if not word_safe:
            # A mid-word cut keeps character overlap, so the split token is whole in one chunk.
            pos = max(cut - overlap_chars, pos + 1)
            continue
        # Restart at the earliest sentence start within the overlap window, else exactly at cut.
        first = bisect.bisect_left(sentence_starts, max(cut - overlap_chars, pos + 1))
        pos = sentence_starts[first] if first < len(sentence_starts) and sentence_starts[first] < cut else cut


def _validate_chunking(chunk_chars: int, overlap_chars: int) -> None:
    if chunk_chars < 1:
        raise ValueError("chunk_chars must be at least 1")
    if overlap_chars < 0:
        raise ValueError("overlap_chars must be non-negative")
    if overlap_chars >= chunk_chars:
        raise ValueError("overlap_chars must be smaller than chunk_chars")


# Fixed allowlist: the FTS column for each public filter name. Column names in the MATCH expression
# come only from here, never from caller input.
_FILTER_COLUMNS = {"author": "creators", "title": "title", "citation_key": "citation_key"}


def _normalize_terms(value: str | None, field: str, *, allow_prefix: bool = False) -> list[str]:
    """Split a query or filter into searchable word terms; None or blank means not supplied.

    With allow_prefix (the query, never a field filter), a term keeps a trailing PREFIX_MARKER.
    Without it a "*" is a separator, as it always was.
    """
    if value is None:
        return []
    if not isinstance(value, str) or len(value) > MAX_QUERY_CHARS:
        raise ValueError(f"{field} must contain 1 to {MAX_QUERY_CHARS} characters")
    if not value.strip():
        return []
    query_pattern, filter_pattern = _term_patterns()
    pattern = query_pattern if allow_prefix else filter_pattern
    terms = pattern.findall(value)
    if not terms:
        raise ValueError(f"{field} must contain at least one searchable term")
    if len(terms) > MAX_QUERY_TERMS:
        raise ValueError(f"{field} may contain at most {MAX_QUERY_TERMS} searchable terms")
    if any(len(term.removesuffix(PREFIX_MARKER)) > MAX_QUERY_TERM_CHARS for term in terms):
        raise ValueError(f"{field} terms may contain at most {MAX_QUERY_TERM_CHARS} characters")
    # A "*" after fewer than MIN_PREFIX_CHARS characters ("A* search") is ignored, as every "*"
    # was before prefix search existed, rather than turning an old query into an error.
    return [
        term.removesuffix(PREFIX_MARKER) if term.endswith(PREFIX_MARKER) and not _is_valid_prefix(term) else term
        for term in terms
    ]


def _is_valid_prefix(term: str) -> bool:
    last_token = _UNICODE61_SEPARATOR_RE.split(unicodedata.normalize("NFKC", term.removesuffix(PREFIX_MARKER)))[-1]
    return len(last_token) >= MIN_PREFIX_CHARS


def parse_query_terms(query: str, search_mode: str, *, stemming: bool = False) -> list[str]:
    """Validate a query for search_mode and return its terms; raises ValueError with the reason.

    Shared with the MCP boundary so both reject exactly the same queries with the same message.
    """
    terms = _normalize_terms(query, "query", allow_prefix=True)
    if not terms:
        raise ValueError("query must contain at least one searchable term")
    return _terms_for_mode(terms, search_mode, stemming=stemming)


def _terms_for_mode(terms: list[str], search_mode: str, *, stemming: bool = False) -> list[str]:
    if search_mode == "phrase":
        # FTS5 takes a prefix only on a phrase's last token. A "*" on an earlier term is ignored,
        # as before prefix search existed, so an old phrase query keeps its meaning.
        terms = [term.removesuffix(PREFIX_MARKER) for term in terms[:-1]] + terms[-1:]
    if stemming and any(term.endswith(PREFIX_MARKER) for term in terms):
        # FTS5 runs the prefix through the Porter tokenizer, which mangles partial words
        # ("estimat" no longer prefixes the stem "estim"), so the combination silently misses.
        raise ValueError(f"'{PREFIX_MARKER}' prefix terms cannot be combined with stemming; use one or the other")
    if search_mode == "near" and not _has_independent_pair(terms, stemming=stemming):
        raise ValueError("search_mode near needs at least two different query terms")
    return terms


def _normalized_term(term: str, *, followed: bool = False) -> str:
    """A validated query or filter term rewritten for an index built with normalize_for_search().

    The result is still one FTS5 phrase (see _quote_term): its tokens separated by spaces, with a
    trailing PREFIX_MARKER when the user asked for a prefix or the term ends in a single CJK
    character. A term that normalizes to no word at all is kept as typed. followed: more terms of
    the same phrase come after this one (search_mode phrase).
    """
    prefix = term.endswith(PREFIX_MARKER)
    tokens, single_cjk_last = query_term_tokens(term.removesuffix(PREFIX_MARKER), followed=followed)
    if not tokens:
        return term
    return " ".join(tokens) + (PREFIX_MARKER if prefix or single_cjk_last else "")


def _normalized_terms(
    terms: list[str], search_mode: str, field_terms: dict[str, list[str]]
) -> tuple[list[str], dict[str, list[str]]]:
    phrase = search_mode == "phrase"
    terms = [_normalized_term(term, followed=phrase and i < len(terms) - 1) for i, term in enumerate(terms)]
    if phrase and terms:
        # As in _terms_for_mode: FTS5 takes a prefix only at the end of the phrase.
        terms = [term.removesuffix(PREFIX_MARKER) for term in terms[:-1]] + terms[-1:]
    return terms, {name: [_normalized_term(word) for word in words] for name, words in field_terms.items()}


@functools.lru_cache(maxsize=1024)
def _fts_tokens(term: str, stemming: bool) -> str:
    """The token(s) FTS5 indexes for term, from SQLite's own tokenizer (case, diacritics, stem).

    Validation runs before the index is opened, so this is the view of an index built before
    search normalization. On a normalized index a pair such as "H₂O h2o" then passes the near
    check and searches as one term, rather than a valid pair being refused on an old index.
    """
    tokenizer = "porter unicode61" if stemming else "unicode61"
    with contextlib.closing(sqlite3.connect(":memory:")) as con:
        con.execute(f"CREATE VIRTUAL TABLE t USING fts5(x, tokenize='{tokenizer}')")
        con.execute("CREATE VIRTUAL TABLE v USING fts5vocab(t, 'instance')")
        con.execute("INSERT INTO t(x) VALUES (?)", (term,))
        return " ".join(str(row[0]) for row in con.execute("SELECT term FROM v ORDER BY offset"))


def _has_independent_pair(terms: list[str], *, stemming: bool) -> bool:
    """Whether two terms exist that no single indexed word can satisfy at once.

    FTS5's NEAR lets one occurrence satisfy several phrases, so "models modeling" (one stem),
    "café cafe" (one token after diacritic folding) or "mod* model" (the prefix covers the word)
    would otherwise make near a one-term search. Terms are compared as FTS5 tokenizes them.
    """
    # A term FTS5 reads as no token at all ("___") is ignored inside NEAR, so it cannot be one
    # of the pair.
    tokens = [
        (token, term.endswith(PREFIX_MARKER))
        for term in terms
        if (token := _fts_tokens(term.removesuffix(PREFIX_MARKER), stemming))
    ]

    def overlap(a: tuple[str, bool], b: tuple[str, bool]) -> bool:
        (token_a, prefix_a), (token_b, prefix_b) = a, b
        return (
            token_a == token_b
            or (prefix_a and token_b.startswith(token_a))
            or (prefix_b and token_a.startswith(token_b))
        )

    return any(
        not overlap(tokens[i], tokens[j]) for i in range(len(tokens)) for j in range(i + 1, len(tokens))
    )


def validate_near_distance(near_distance: object, search_mode: str) -> int:
    """Return the NEAR distance for search_mode near; reject one given with any other mode."""
    if near_distance is None:
        return DEFAULT_NEAR_DISTANCE
    if search_mode != "near":
        raise ValueError("near_distance applies only to search_mode near")
    if isinstance(near_distance, bool) or not isinstance(near_distance, int) or not 0 <= near_distance <= MAX_NEAR_DISTANCE:
        raise ValueError(f"near_distance must be an integer between 0 and {MAX_NEAR_DISTANCE}")
    return near_distance


def _validate_year(value: object, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 9999:
        raise ValueError(f"{field} must be an integer between 1 and 9999")
    return value


def _validate_search_request(
    query: str | None,
    limit: int,
    search_mode: str,
    *,
    author: str | None = None,
    title: str | None = None,
    citation_key: str | None = None,
    year_from: object = None,
    year_to: object = None,
    stemming: bool = False,
    record_filters: bool = False,
) -> tuple[list[str], dict[str, list[str]], int | None, int | None]:
    terms = _normalize_terms(query, "query", allow_prefix=True)
    field_terms = {
        name: normalized
        for name, value in (("author", author), ("title", title), ("citation_key", citation_key))
        if (normalized := _normalize_terms(value, name))
    }
    if not terms and not field_terms and not record_filters:
        raise ValueError("Supply a query or at least one of author, title, citation_key, abstract, tags.")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_SEARCH_RESULTS:
        raise ValueError(f"limit must be between 1 and {MAX_SEARCH_RESULTS}")
    if search_mode not in SEARCH_MODES:
        raise ValueError(f"search_mode must be one of: {', '.join(sorted(SEARCH_MODES))}")
    if terms:
        terms = _terms_for_mode(terms, search_mode, stemming=stemming)
    year_low = _validate_year(year_from, "year_from")
    year_high = _validate_year(year_to, "year_to")
    if year_low is not None and year_high is not None and year_low > year_high:
        raise ValueError("year_from must not be greater than year_to")
    return terms, field_terms, year_low, year_high


def _quote_term(term: str) -> str:
    r"""One FTS5 phrase for a term: quoted (terms are \w+ words, so no quote can occur), "*" kept outside."""
    if term.endswith(PREFIX_MARKER):
        return '"' + term.removesuffix(PREFIX_MARKER) + '"' + PREFIX_MARKER
    return '"' + term + '"'


def _match_query(terms: list[str], search_mode: str, *, near_distance: int = DEFAULT_NEAR_DISTANCE) -> str:
    if search_mode == "phrase":
        # FTS5 allows a prefix only on a phrase's last token: '"one two thr" *'.
        last = terms[-1]
        prefix = PREFIX_MARKER if last.endswith(PREFIX_MARKER) else ""
        words = [*terms[:-1], last.removesuffix(PREFIX_MARKER)]
        return '"' + " ".join(words) + '"' + prefix
    if search_mode == "near":
        return "NEAR(" + " ".join(_quote_term(term) for term in terms) + f", {int(near_distance)})"
    operator = " AND " if search_mode == "all_terms" else " OR "
    return operator.join(_quote_term(term) for term in terms)


def _compose_match_query(
    terms: list[str],
    search_mode: str,
    field_terms: dict[str, list[str]],
    *,
    near_distance: int = DEFAULT_NEAR_DISTANCE,
) -> str:
    """Build the FTS5 MATCH string; with field filters the query is restricted to body text.

    search_mode applies to the query only; every filter requires all of its words in its column.
    """
    if not field_terms:
        return _match_query(terms, search_mode, near_distance=near_distance)
    parts = []
    if terms:
        parts.append(f"text : ({_match_query(terms, search_mode, near_distance=near_distance)})")
    for name, words in field_terms.items():
        quoted = " AND ".join(_quote_term(word) for word in words)
        parts.append(f"{_FILTER_COLUMNS[name]} : ({quoted})")
    return " AND ".join(f"({part})" for part in parts)


def connect_readonly(db_path: Path) -> sqlite3.Connection:
    if not db_path.exists():
        raise FileNotFoundError(db_path)
    con = sqlite3.connect(read_only_uri(db_path, immutable=False), uri=True)
    try:
        _assert_supported_schema(con, db_path)
    except BaseException:
        con.close()
        raise
    return con


def _assert_supported_schema(con: sqlite3.Connection, db_path: Path) -> None:
    """Fail with a recovery instruction when db_path is not a supported full-text index.

    Without this, pointing a reader at an empty, foreign, or legacy-schema SQLite file surfaces
    as a low-level 'no such table'/'no such column' OperationalError from whichever query runs
    first, which names neither the problem nor the fix.
    """
    try:
        tables = {
            row[0]
            for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
            ).fetchall()
        }
        missing_tables = _REQUIRED_TABLES - tables
        missing_columns: frozenset[str] = frozenset()
        if not missing_tables:
            columns = {row[1] for row in con.execute("PRAGMA table_info(metadata)").fetchall()}
            missing_columns = _REQUIRED_METADATA_COLUMNS - columns
    except sqlite3.DatabaseError as exc:
        raise IndexSchemaUnsupportedError(
            f"{db_path} is not a readable SQLite database ({exc}). Rebuild the index with "
            "'zotero-pdf-text rebuild-index'."
        ) from exc
    if missing_tables or missing_columns:
        missing = ", ".join(sorted(missing_tables) + sorted(missing_columns))
        raise IndexSchemaUnsupportedError(
            f"{db_path} is not a supported full-text index (missing: {missing}). It may predate "
            "the current index schema or be a different SQLite file entirely. Rebuild it with "
            "'zotero-pdf-text rebuild-index'."
        )


def _metadata_dict(row: sqlite3.Row) -> dict[str, object]:
    keys = [
        "zotero_parent_key",
        "zotero_attachment_key",
        "title",
        "creators",
        "year",
        "doi",
        "citation_key",
        "source_path",
        "markdown_path",
        "markdown_sha256",
        "extraction_tool",
        "char_count",
        "word_count",
        "page_count",
        "classification",
        "identity_status",
        "identity_rule",
        "has_math",
        # Provenance must survive the projection. Both OCR paths rebuild their index record from
        # this dict, so a field omitted here is a field they silently republish as empty --
        # erasing the source hash on disk even though SQLite and the JSONL both hold it.
        "source_sha256",
        "indexed_at",
    ]
    result = {key: row[key] for key in keys}
    result["has_math"] = bool(result["has_math"])
    return result


def _string(value: object) -> str:
    return "" if value is None else str(value)
