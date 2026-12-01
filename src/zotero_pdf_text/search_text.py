"""Text normalization shared by the full-text indexer and query building (#138).

SQLite's ``unicode61`` tokenizer already folds case and (with ``remove_diacritics 2``) accents,
and treats typographic quotes, dashes and apostrophes as separators. It does not apply Unicode
compatibility normalization, so ``H₂O``, ``x²``, ``ﬁ`` and full-width ``ＡＢＣ`` stay distinct
from ``H2O``, ``x2``, ``fi`` and ``ABC``; and it has no word segmentation for Chinese, Japanese or
Korean, so a whole run of CJK characters becomes a single token. Python's ``sqlite3`` cannot
register a custom tokenizer, so both are handled here, on text, before FTS5 sees it:

- NFKC, applied per character cluster so every normalized character maps back to the source
  characters it came from;
- each CJK run becomes its overlapping bigrams followed by its last character (``東京都`` ->
  `` 東京 京都 都 ``). Every character then starts at least one token, so a one-character query
  matches as a prefix, and a longer query is the phrase of its bigrams.

Only the FTS columns hold normalized text. Stored chunks and pages keep the source characters, and
the offset map lets search cut snippets from them.
"""

from __future__ import annotations

import re
import unicodedata

# Han (unified, extension A, compatibility and the supplementary planes), Hiragana, Katakana
# (without the middle dot U+30FB, which unicode61 treats as punctuation) and Hangul syllables.
_CJK_CLASS = (
    "぀-ゟァ-ヺー-ヿㇰ-ㇿ㐀-䶿一-鿿"
    "가-힯豈-﫿\U00020000-\U0003134f"
)
_CJK_RUN_RE = re.compile(f"[{_CJK_CLASS}]+")
_CJK_SPLIT_RE = re.compile(f"([{_CJK_CLASS}]+)")
# A non-ASCII run plus the ASCII character before it, which a combining mark may attach to.
_NON_ASCII_RUN_RE = re.compile(r"[\x00-\x7f]?[^\x00-\x7f]+")


def _combining_mark_class() -> str:
    r"""Every combining mark (categories Mn, Mc, Me), as regex class ranges.

    Python's \w excludes them, so a decomposed character (``ガ``, ``é``) would split a
    word in two before NFKC could compose it. All marks lie below U+20000 or in plane 14.
    """
    codes = [
        code
        for code in (*range(0x300, 0x20000), *range(0xE0000, 0xE1000))
        if unicodedata.category(chr(code))[0] == "M"
    ]
    ranges: list[tuple[int, int]] = []
    for code in codes:
        if ranges and code == ranges[-1][1] + 1:
            ranges[-1] = (ranges[-1][0], code)
        else:
            ranges.append((code, code))
    return "".join(
        re.escape(chr(low)) if low == high else f"{re.escape(chr(low))}-{re.escape(chr(high))}"
        for low, high in ranges
    )


COMBINING_MARKS = _combining_mark_class()
# A query word: word characters and the combining marks that belong to them.
_WORD_RE = re.compile(rf"(?:\w|[{COMBINING_MARKS}])+", flags=re.UNICODE)

# Recorded in the index so a reader knows its FTS text went through this normalization.
SEARCH_NORMALIZATION_VERSION = "nfkc-cjk-bigram-1"


def normalize_for_search(text: str) -> str:
    """The text FTS5 indexes for ``text``: NFKC, then CJK runs split into bigrams.

    Equal to ``normalize_with_offsets(text)[0]``, without building the offset lists, which the
    index build does not need and which dominate its cost on CJK text.
    """
    return _CJK_RUN_RE.sub(_cjk_tokens, _nfkc(text))


def _nfkc(text: str) -> str:
    """NFKC as the index applies it (see _clusters); queries use the same function."""
    return text if text.isascii() else _NON_ASCII_RUN_RE.sub(_nfkc_run, text)


def _nfkc_run(match: re.Match[str]) -> str:
    run = match.group()
    if unicodedata.is_normalized("NFKC", run):
        return run
    return "".join(unicodedata.normalize("NFKC", cluster) for cluster in _clusters(run))


def _clusters(run: str) -> list[str]:
    """Split ``run`` where NFKC of the two sides equals NFKC of the whole, as the offset path does.

    A character joins the cluster before it when normalizing them together differs from
    normalizing them apart: combining marks, but also Hangul conjoining jamo and the half-width
    katakana voicing marks, which have combining class 0 and still compose.
    """
    if not run:
        return []
    clusters: list[str] = []
    current = run[0]
    for char in run[1:]:
        joined = current + char
        if unicodedata.normalize("NFKC", joined) != unicodedata.normalize("NFKC", current) + unicodedata.normalize("NFKC", char):
            current = joined
        else:
            clusters.append(current)
            current = char
    clusters.append(current)
    return clusters


def _cjk_tokens(match: re.Match[str]) -> str:
    run = match.group()
    return " " + "".join(run[i : i + 2] + " " for i in range(len(run) - 1)) + run[-1] + " "


def normalize_with_offsets(text: str) -> tuple[str, list[int], list[int]]:
    """Normalize ``text`` and map each output character back to its source characters.

    Returns ``(normalized, starts, ends)``: ``normalized[i]`` derives from
    ``text[starts[i]:ends[i]]``. A separator inserted around CJK tokens maps to an empty span.
    """
    nfkc, starts, ends = _nfkc_with_offsets(text)
    return _split_cjk(nfkc, starts, ends)


def _nfkc_with_offsets(text: str) -> tuple[str, list[int], list[int]]:
    if text.isascii():
        return text, list(range(len(text))), list(range(1, len(text) + 1))
    parts: list[str] = []
    starts: list[int] = []
    ends: list[int] = []

    def copy(lo: int, hi: int) -> None:
        parts.append(text[lo:hi])
        starts.extend(range(lo, hi))
        ends.extend(range(lo + 1, hi + 1))

    pos = 0
    for match in _NON_ASCII_RUN_RE.finditer(text):
        lo, hi = match.span()
        copy(pos, lo)
        run = match.group()
        if unicodedata.is_normalized("NFKC", run):
            copy(lo, hi)
        else:
            # Per cluster (a character and the combining marks after it), so the output of each
            # cluster can be attributed to exactly that cluster.
            cluster_start = lo
            for cluster in _clusters(run):
                cluster_end = cluster_start + len(cluster)
                normalized = unicodedata.normalize("NFKC", cluster)
                parts.append(normalized)
                starts.extend([cluster_start] * len(normalized))
                ends.extend([cluster_end] * len(normalized))
                cluster_start = cluster_end
        pos = hi
    copy(pos, len(text))
    return "".join(parts), starts, ends


def _split_cjk(text: str, starts: list[int], ends: list[int]) -> tuple[str, list[int], list[int]]:
    if _CJK_RUN_RE.search(text) is None:
        return text, starts, ends
    parts: list[str] = []
    new_starts: list[int] = []
    new_ends: list[int] = []

    def emit(index: int) -> None:
        parts.append(text[index])
        new_starts.append(starts[index])
        new_ends.append(ends[index])

    def separator(at: int) -> None:
        parts.append(" ")
        new_starts.append(at)
        new_ends.append(at)

    pos = 0
    for match in _CJK_RUN_RE.finditer(text):
        lo, hi = match.span()
        for index in range(pos, lo):
            emit(index)
        separator(starts[lo])
        for index in range(lo, hi - 1):
            emit(index)
            emit(index + 1)
            separator(ends[index + 1])
        emit(hi - 1)
        separator(ends[hi - 1])
        pos = hi
    for index in range(pos, len(text)):
        emit(index)
    return "".join(parts), new_starts, new_ends


def query_term_tokens(term: str, *, followed: bool = False) -> tuple[list[str], bool]:
    """The FTS tokens a query word stands for in a normalized index, and whether to prefix-match.

    NFKC can split one query word into several (``1½`` -> ``11⁄2``). A CJK run of two or more
    characters becomes its bigrams, matched as an ordered phrase. In the index every run ends in
    its last character as a token of its own, so when more tokens follow the run in the same
    phrase (later in this word, or ``followed`` by the next word of a phrase search), the query
    includes that token too, or the phrase would not be adjacent. A run that ends the phrase
    leaves it out, because in the text the run may continue; a single CJK character there becomes
    a prefix, which matches every bigram it starts.
    """
    pieces = [
        piece
        for word in _WORD_RE.findall(_nfkc(term))
        for piece in _CJK_SPLIT_RE.split(word)
        if piece
    ]
    tokens: list[str] = []
    for index, piece in enumerate(pieces):
        if not _CJK_RUN_RE.fullmatch(piece):
            tokens.append(piece)
            continue
        tokens.extend(piece[i : i + 2] for i in range(len(piece) - 1))
        if len(piece) == 1 or index < len(pieces) - 1 or followed:
            tokens.append(piece[-1])
    prefix = bool(pieces) and not followed and len(pieces[-1]) == 1 and bool(_CJK_RUN_RE.fullmatch(pieces[-1]))
    return tokens, prefix
