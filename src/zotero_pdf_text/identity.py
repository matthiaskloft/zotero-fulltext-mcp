from __future__ import annotations

import os
import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

try:
    from rapidfuzz import fuzz
except Exception:  # pragma: no cover - exercised when dependency is absent
    fuzz = None  # type: ignore[assignment]


DOI_RE = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Z0-9]+\b", re.IGNORECASE)
YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")
# Quadratic over a long line of unterminated references: scan whole documents with
# markdown_image_spans or replace_markdown_images, which match the same spans in linear time.
MARKDOWN_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")

# A paper's own DOI stamp, author byline, and abstract normally land within the first page or two
# of converted Markdown. Reference lists and cited works can run for many more pages after that,
# so scanning the *whole* document for DOI/author/year evidence lets a document that merely cites a
# different-DOI work, or a bibliography entry sharing an author's surname, masquerade as identity
# evidence about the document itself. Bounding the scan to a leading window keeps this evidence
# self-referential. Title matching is intentionally NOT bounded: `title_score` uses partial-ratio
# fuzzy matching, and a title can legitimately appear after a long author list or abstract.
EVIDENCE_WINDOW_CHARS = 6000


def strip_front_matter(markdown: str) -> str:
    """Remove a leading YAML front-matter block (between ``---`` fences), if present."""
    if not markdown.startswith("---\n"):
        return markdown.strip()
    end = markdown.find("\n---\n", 4)
    if end == -1:
        return markdown.strip()
    return markdown[end + len("\n---\n") :].strip()


def front_matter_fields(markdown: str) -> dict[str, str]:
    """Read a leading flat YAML front-matter block as key/value pairs."""
    if not markdown.startswith("---\n"):
        return {}
    end = markdown.find("\n---\n", 4)
    if end == -1:
        return {}
    fields: dict[str, str] = {}
    for line in markdown[4:end].split("\n"):
        key, separator, value = line.partition(":")
        if separator and key.strip():
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = _yaml_unescape(value[1:-1]) if value[0] == '"' else value[1:-1]
            fields[key.strip()] = value
    return fields


_YAML_ESCAPE_RE = re.compile(r"\\(x[0-9A-Fa-f]{2}|u[0-9A-Fa-f]{4}|U[0-9A-Fa-f]{8}|.)", re.DOTALL)
_YAML_SIMPLE_ESCAPES = {
    "0": "\0", "a": "\a", "b": "\b", "t": "\t", "\t": "\t", "n": "\n", "v": "\v", "f": "\f", "r": "\r",
    "e": "\x1b", " ": " ", '"': '"', "/": "/", "\\": "\\", "N": "\x85", "_": "\xa0", "L": " ", "P": " ",
}


def _yaml_unescape(value: str) -> str:
    """Decode the escapes of a YAML double-quoted scalar (as converter._yaml_escape writes them).

    An escape YAML does not define (``\\U`` in a hand-written ``C:\\Users``) is kept as written
    rather than refused.
    """

    def decode(match: re.Match[str]) -> str:
        code = match.group(1)
        if len(code) > 1:
            try:
                return chr(int(code[1:], 16))
            except ValueError:  # beyond U+10FFFF
                return match.group(0)
        return _YAML_SIMPLE_ESCAPES.get(code, match.group(0))

    return _YAML_ESCAPE_RE.sub(decode, value)


def _evidence_window(text: str) -> str:
    return text[:EVIDENCE_WINDOW_CHARS]


def strip_markdown_images(text: str) -> str:
    """Remove Markdown image syntax (``![alt](path)``) before text is used as evidence.

    `pymupdf4llm.to_markdown` embeds image references like `![](.../A-Descriptive-Filename.png)`
    inline in the body text. `normalize_text` strips all non-alphanumeric characters, so an image
    filename that happens to echo a candidate's title reads as plain body prose to `title_score`
    (and would otherwise leak into DOI/author/year matching too) -- flattening a false-positive
    match into what looks like real full-text evidence. Stripping the image syntax first keeps
    only prose that was actually written by the article.
    """
    if not text:
        return ""
    return replace_markdown_images(text, " ")


def markdown_image_spans(text: str) -> Iterator[tuple[int, int]]:
    """Yield the spans ``MARKDOWN_IMAGE_RE.finditer`` matches, in linear time.

    The regex retries at every ``![``, and each attempt reads on to the next ``)``, so a long line
    of unterminated references costs quadratic time. Here the alt text ends at the first ``]``
    and the destination at the next ``)``, as in the regex, but a failed attempt skips every
    ``![`` that would fail the same way, and a missing ``]`` or ``)`` ends the search.
    """
    pos = 0
    while (start := text.find("![", pos)) != -1:
        alt_end = text.find("]", start + 2)
        if alt_end == -1:
            return
        if not text.startswith("(", alt_end + 1):
            pos = alt_end
            continue
        close = text.find(")", alt_end + 2)
        if close == -1:
            return
        yield start, close + 1
        pos = close + 1


def replace_markdown_images(text: str, replacement: str) -> str:
    """``MARKDOWN_IMAGE_RE.sub(replacement, text)``, in linear time (see markdown_image_spans)."""
    parts: list[str] = []
    pos = 0
    for start, end in markdown_image_spans(text):
        parts += [text[pos:start], replacement]
        pos = end
    if not parts:
        return text
    parts.append(text[pos:])
    return "".join(parts)


def normalize_text(value: str | None) -> str:
    if not value:
        return ""
    value = unicodedata.normalize("NFKD", value)
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = value.casefold()
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def normalize_doi(value: str | None) -> str:
    if not value:
        return ""
    value = value.strip()
    value = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:\s*)", "", value, flags=re.I)
    value = value.strip().rstrip(".,;)")
    return value.casefold()


# ISBN-10 (nine digits and a digit or X check character) or ISBN-13 (978/979 prefix), once
# hyphens and spaces inside the number are removed.
_ISBN_CANDIDATE_RE = re.compile(r"(?<![0-9Xx])(?:97[89][0-9]{10}|[0-9]{9}[0-9Xx])(?![0-9Xx])")
# The "10"/"13" after "ISBN" counts only when a separator or colon follows it, so the leading
# digits of an ISBN-10 such as "ISBN 1032123451" are not taken for the label.
_ISBN_LABEL_RE = re.compile(r"^\s*isbn(?:[\s\-\u2010-\u2015]*1[03](?=[\s:\-\u2010-\u2015]))?\s*:?\s*", flags=re.I)
# The same label anywhere in a stored field, so "ISBN-13 978 0 ..." does not glue "13" onto the
# number that follows it.
_ISBN_LABEL_ANYWHERE_RE = re.compile(r"isbn(?:[\s\-\u2010-\u2015]*1[03](?=[\s:\-\u2010-\u2015]))?\s*:?", flags=re.I)
# A run of digits possibly grouped by spaces or hyphens and ending in a digit or X: one ISBN, or
# several separated by spaces, as Zotero's ISBN field can hold.
_ISBN_RUN_RE = re.compile(r"[0-9](?:[0-9Xx\s\-\u2010-\u2015]*[0-9Xx])?")
_DOI_LOOKUP_PREFIX_RE = re.compile(
    r"^(?:(?:https?://)?(?:www\.|dx\.)?doi\.org/|info:doi/|doi\s*:?\s+|doi:\s*)", flags=re.I
)


def _isbn13_check_digit(first12: str) -> str:
    total = sum(int(ch) * (1 if index % 2 == 0 else 3) for index, ch in enumerate(first12))
    return str((10 - total % 10) % 10)


def _isbn10_is_valid(value: str) -> bool:
    total = sum((10 - index) * (10 if ch in "Xx" else int(ch)) for index, ch in enumerate(value))
    return total % 11 == 0


def _as_isbn13(value: str) -> str:
    """ISBN-13 form of a 10- or 13-character candidate; an ISBN-10 gets the 978 prefix."""
    if len(value) == 13:
        return value
    first12 = "978" + value[:9]
    return first12 + _isbn13_check_digit(first12)


def normalize_isbn(value: str | None) -> str:
    """Return the ISBN-13 form of one ISBN, or "" when value is not a valid ISBN-10 or ISBN-13.

    Accepts an optional "ISBN", "ISBN-10:" or "ISBN-13:" label and hyphens or spaces between the
    digits. The check digit must be valid, so a mistyped number is not silently matched.
    """
    if not value:
        return ""
    compact = re.sub(r"[\s\-\u2010-\u2015]", "", _strip_isbn_qualifier(_ISBN_LABEL_RE.sub("", value, count=1)))
    if not _ISBN_CANDIDATE_RE.fullmatch(compact):
        return ""
    if len(compact) == 13:
        return compact if _isbn13_check_digit(compact[:12]) == compact[12] else ""
    return _as_isbn13(compact.upper()) if _isbn10_is_valid(compact) else ""


def _strip_isbn_qualifier(value: str) -> str:
    """Drop a trailing binding qualifier ("(pbk.)", "(hardcover)") and full stops after an ISBN.

    Plain string operations, not a regex: stored fields are unbounded library content, and an
    unanchored pattern with optional whitespace runs took cubic time on long blank runs.
    """
    value = value.rstrip().rstrip(".").rstrip()
    # Several qualifiers can follow ("(pbk.) (alk. paper)"); each pass drops one, so this is linear.
    while value.endswith(")") and (opening := value.rfind("(")) != -1:
        value = value[:opening].rstrip().rstrip(".").rstrip()
    return value


def extract_isbns(value: str | None) -> list[str]:
    """ISBN-13 forms of every valid ISBN in a stored field (Zotero may hold several).

    Each number goes through normalize_isbn, the same validation a lookup query gets, so a stored
    ISBN with a wrong check digit matches nothing rather than the book its first digits name.
    Digits grouped by spaces or hyphens are one number when they form a valid ISBN; otherwise the
    run is split at whitespace into separate numbers.
    """
    if not value:
        return []
    found: set[str] = set()
    value = _ISBN_LABEL_ANYWHERE_RE.sub(" ", value)
    for run in _ISBN_RUN_RE.finditer(value):
        whole = normalize_isbn(run.group(0))
        if whole:
            found.add(whole)
        else:
            found.update(_isbns_in_groups(run.group(0).split()))
    return sorted(found)


def _isbns_in_groups(groups: list[str]) -> list[str]:
    """Valid ISBNs formed by consecutive whitespace-separated digit groups, left to right.

    Handles several space-grouped numbers in one field ("978 0 306 40615 7 978 0 8044 2957 3").
    From each start, the longest run of groups that is a valid ISBN (13 before 10) is taken and
    scanning resumes after it; a start with none moves on by one group. Groups are at most a few
    characters and a candidate stops past 13 digits, so this is linear in the field.
    """
    isbns: list[str] = []
    start = 0
    while start < len(groups):
        best_end, best = start, ""
        digits = 0
        for end in range(start, len(groups)):
            digits += len(re.sub(r"[\-\u2010-\u2015]", "", groups[end]))
            if digits > 13:
                break
            if digits in (10, 13) and (isbn := normalize_isbn(" ".join(groups[start : end + 1]))):
                best_end, best = end, isbn
        if best:
            isbns.append(best)
            start = best_end + 1
        else:
            start += 1
    return isbns


def normalize_doi_identifier(value: str | None) -> str:
    """normalize_doi for lookups, also accepting doi.org without a scheme, www.doi.org,
    "DOI 10...", info:doi/ and a percent-encoded slash; used for the query and stored values alike.
    """
    if not value:
        return ""
    value = re.sub(r"%2f", "/", value.strip(), flags=re.I)
    return normalize_doi(_DOI_LOOKUP_PREFIX_RE.sub("", value, count=1))


def extract_year(value: str | None) -> str:
    if not value:
        return ""
    match = YEAR_RE.search(value)
    return match.group(0) if match else ""


def extract_dois(text: str) -> list[str]:
    found = {normalize_doi(match.group(0)) for match in DOI_RE.finditer(text or "")}
    return sorted(doi for doi in found if doi)


STORAGE_PREFIX = "storage:"  # a file Zotero keeps in its own storage folder


def _is_single_component(name: str) -> bool:
    # Decided from the string with both separators, so every OS gives the same answer.
    return name not in ("", ".", "..") and "/" not in name and "\\" not in name and not re.match(r"[A-Za-z]:", name)


def stored_file_name(zotero_path: str, attachment_key: str) -> str | None:
    """The file name of a ``storage:`` path, or None when it must not be looked up.

    Both the name and the attachment key become one path component each below the storage folder,
    so anything that could lead elsewhere is refused.
    """
    name = zotero_path.removeprefix(STORAGE_PREFIX)
    return name if _is_single_component(name) and _is_single_component(attachment_key) else None


def resolve_attachment_paths(
    zotero_path: str | None,
    linked_root: Path | None,
    *,
    data_directory: Path | None = None,
    attachment_key: str = "",
    library_type: str | None = None,
) -> list[Path]:
    """Resolve a Zotero attachment's raw stored `path` to the filesystem location(s) it names.

    Shared by `mapper.py` (matching PDFs found on disk to Zotero attachment rows) and
    `zotero_db.py` (checking whether an attachment row's path still resolves to a real file), so
    both apply the exact same convention for Zotero's `attachments:`-relative paths (resolved
    against `linked_root`, i.e. `config.linked_attachments`) and absolute paths. `zotero_path`
    reflects whatever OS Zotero itself ran on when the attachment was linked, not the OS this tool
    happens to run on -- both a Windows drive-letter path and a POSIX absolute path are recognized
    regardless of the current platform.

    A ``storage:`` path resolves to ``<data_directory>/storage/<attachment_key>/<file name>``, only
    for the personal library (``library_type`` ``"user"``) and only when `data_directory` is given.

    Returns an empty list for ``attachments:`` paths without a `linked_root`, network paths
    outside `linked_root` (see `is_network_path`), or anything else this tool does not attempt to
    resolve on disk.
    """
    zotero_path = zotero_path or ""
    if zotero_path.startswith(STORAGE_PREFIX):
        name = stored_file_name(zotero_path, attachment_key)
        if data_directory is None or library_type != "user" or name is None:
            return []
        return [data_directory / "storage" / attachment_key / name]
    if zotero_path.startswith("attachments:"):
        if linked_root is None:
            return []
        relative = zotero_path.split(":", 1)[1].replace("/", os.sep).replace("\\", os.sep)
        # An anchored `relative` replaces linked_root in the join, so check the joined path.
        path = linked_root / relative
    elif re.match(r"^[A-Za-z]:[\\/]", zotero_path) or zotero_path.startswith("/"):
        path = Path(zotero_path)
    else:
        return []
    if is_network_path(str(path)) and (linked_root is None or not is_within(path, linked_root)):
        return []
    return [path]


def is_network_path(path: str) -> bool:
    """True for a path Windows reads as a network (UNC) or device path, decided from the string.

    Any two leading separators of either kind qualify (``\\\\host\\share``, ``//host/share``,
    ``/\\host``), and so does the NT object-namespace prefix ``\\??\\`` (``/??/UNC/host/...``),
    which Windows passes through to the network redirector. Looking such a path up on Windows
    connects to the named host and offers the user's credentials, so a path stored in Zotero in
    this form is never looked up unless it lies under `linked_attachments`. The rule is applied on
    every OS, so classification does not depend on where the tool runs.
    """
    head = path[:4].replace("/", "\\")
    return head.startswith("\\\\") or head == "\\??\\"


def is_within(path: Path, root: Path) -> bool:
    """True if `path` is `root` or below it, compared lexically without touching the filesystem.

    ``os.path.abspath`` only rewrites the string (``..`` included); it never resolves links or
    asks the filesystem, so this is safe for network paths.
    """
    candidate = os.path.normcase(os.path.abspath(path))
    base = os.path.normcase(os.path.abspath(root)).rstrip("\\/")
    return candidate == base or candidate.startswith(base + os.sep)


def safe_folder_id(logical_id: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", logical_id)
    safe = re.sub(r"_+", "_", safe).strip("._")
    return safe[:160] or "unknown"


def title_score(title: str | None, text: str) -> int:
    title_norm = normalize_text(title)
    text_norm = normalize_text(text)
    if not title_norm or not text_norm:
        return 0
    if fuzz is not None:
        return int(fuzz.partial_ratio(title_norm, text_norm))
    # Dependency-free fallback for tests or emergency runs.
    title_words = set(title_norm.split())
    text_words = set(text_norm.split())
    if not title_words:
        return 0
    return int(100 * len(title_words & text_words) / len(title_words))


@dataclass(frozen=True)
class IdentityEvidence:
    status: str
    rule: str
    title_score: int
    author_evidence: bool
    year_evidence: bool
    observed_dois: list[str]


def classify_identity(
    *,
    title: str | None,
    doi: str | None,
    year: str | None,
    author_surnames: list[str],
    item_type: str | None,
    text: str,
) -> IdentityEvidence:
    text = strip_markdown_images(text)
    evidence_text = _evidence_window(text)
    expected_doi = normalize_doi(doi)
    observed = extract_dois(evidence_text)
    observed_set = set(observed)
    score = title_score(title, text)
    normalized_evidence = normalize_text(evidence_text)
    author_hit = any(normalize_text(name) in normalized_evidence for name in author_surnames if name)
    year_hit = bool(year and year in evidence_text)

    if expected_doi and expected_doi in observed_set:
        return IdentityEvidence("verified", "doi_exact", score, author_hit, year_hit, observed)

    # A confidently-parsed DOI that conflicts with the expected one is strong disqualifying
    # evidence on its own -- e.g. two different books can share enough generic topic vocabulary
    # to push the title score past the title_author_or_year accept threshold below. This check
    # must therefore run before that accept rule (a conflicting DOI must never be silently
    # overridden by a merely-good title score) and must not be gated on a low title score.
    if expected_doi and observed and expected_doi not in observed_set:
        return IdentityEvidence("possible_mismatch", "conflicting_doi_low_title", score, author_hit, year_hit, observed)

    if score >= 86 and (author_hit or year_hit):
        return IdentityEvidence("verified", "title_author_or_year", score, author_hit, year_hit, observed)

    strict_types = {"journalArticle", "conferencePaper", "preprint", "report"}
    if (item_type or "") in strict_types and title and score < 35 and not author_hit and not year_hit:
        return IdentityEvidence("unverified", "weak_text_evidence", score, author_hit, year_hit, observed)

    return IdentityEvidence("unverified", "insufficient_evidence", score, author_hit, year_hit, observed)
