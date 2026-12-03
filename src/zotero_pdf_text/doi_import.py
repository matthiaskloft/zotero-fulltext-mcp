"""`import-doi` through Zotero's connector import: Zotero's own translators, no plugin.

Zotero's "Add by Identifier" for a DOI runs the "DOI Content Negotiation" search translator: it
requests ``https://doi.org/<DOI>`` with the Accept header below and hands the answer to one import
translator, chosen by content (Crossref Unixref XML, Datacite JSON, else CSL JSON). This module
does the request here and posts the answer to the connector's ``/connector/import``, which runs
Zotero's import translators on it and saves the item. That endpoint exists, with the same
behaviour, on Zotero 7.0 to 10 (checked against the release sources), needs no plugin and no
local API key, and answers with the created items, keys included.

Differences from "Add by Identifier", by design of the endpoint:

- The item is saved into the library and collection selected in Zotero's window. A selection
  outside My Library is refused before anything is written; ``collection`` moves the item into a
  named collection of My Library afterwards, through the same save session.
- ``/connector/import`` picks the first import translator whose detection accepts the text,
  where the DOI translator names one explicitly. ``translator_choice`` and ``detected_translator``
  repeat both rules, and a record on which they disagree is refused unwritten.
- No ``libraryCatalog``, no repair of control characters in CSL JSON records (the DOI translator's
  ``itemDone`` handler does both), and no automatic open-access PDF (the import saves without
  downloading).

Outcomes: ``imported`` (one item with the DOI; ``ok`` is False when a requested collection move
or the library check failed afterwards), ``ambiguous`` (several), ``refused`` (nothing written;
``no_record`` when the answer is that there is nothing to import, as opposed to a network or
Zotero problem worth retrying), ``error`` (Zotero saved items, but none with the DOI, or not in
My Library), ``unknown`` (Zotero may have saved it: check, never rerun).
"""

from __future__ import annotations

import http.client
import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from email.message import Message
from typing import Any

from . import pdf_fetch, zotero_local_api
from .bibtex import DEFAULT_CONNECTOR_ENDPOINT
from .identity import normalize_doi

# The DOI Content Negotiation translator's Accept header (zotero/translators, 2025-07-27).
DOI_ACCEPT = (
    "application/vnd.datacite.datacite+json, application/vnd.crossref.unixref+xml, "
    "application/vnd.citationstyles.csl+json"
)
USER_AGENT = "zotero-pdf-text"
FETCH_TIMEOUT_SECONDS = 20
MAX_RECORD_BYTES = 5 * 1024 * 1024
CONNECTOR_TIMEOUT_SECONDS = 15
# The import runs translators but no network request, so a slow answer means a busy Zotero.
IMPORT_TIMEOUT_SECONDS = 120
# Without this header Zotero 9+ drops a request that looks like it came from a browser.
CONNECTOR_HEADERS = {"X-Zotero-Connector-API-Version": "3"}

CROSSREF, DATACITE, CSL = "Crossref Unixref XML", "Datacite JSON", "CSL JSON"
# CSL JSON's detectImport accepts only these types.
_CSL_TYPES = frozenset({
    "article", "article-journal", "article-magazine", "article-newspaper", "bill", "book",
    "broadcast", "chapter", "classic", "collection", "dataset", "document", "entry",
    "entry-dictionary", "entry-encyclopedia", "event", "figure", "graphic", "hearing", "interview",
    "legal_case", "legislation", "manuscript", "map", "motion_picture", "musical_score", "pamphlet",
    "paper-conference", "patent", "performance", "personal_communication", "periodical", "post",
    "post-weblog", "regulation", "report", "review", "review-book", "song", "speech", "standard",
    "thesis", "treaty", "webpage",
})
_DOI_RE = re.compile(r"10\.[0-9]{4,}/\S*[^\s.,]")
_NOT_REGULAR = {"attachment", "note", "annotation"}


@dataclass
class DoiImportResult:
    ok: bool
    doi: str
    outcome: str
    error: str = ""
    message: str = ""
    item_key: str = ""
    item_keys: list[str] = field(default_factory=list)
    item_type: str = ""
    title: str = ""
    translator: str = ""
    save_target: dict[str, object] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    connector_endpoint: str = DEFAULT_CONNECTOR_ENDPOINT
    no_record: bool = False  # refused: not a DOI, unknown to doi.org, or no translator for it
    saved_keys: list[str] = field(default_factory=list)  # every top-level regular item Zotero saved

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass
class DoiRecord:
    text: str
    content_type: str


class _Refused(Exception):
    """Nothing was written; the message says why. ``no_record``: there is nothing to import."""

    def __init__(self, message: str, *, no_record: bool = False):
        super().__init__(message)
        self.no_record = no_record


def clean_doi(value: str) -> str:
    """The DOI in ``value``, found as Zotero's ``cleanDOI`` does, or "" when there is none.

    Stricter than ``cleanDOI``: a registrant of at least four digits is required, so short DOIs
    such as ``10/abc`` are refused rather than imported.
    """
    match = _DOI_RE.search(value or "")
    return match.group(0) if match else ""


def doi_key(value: str) -> str:
    """``value`` as a comparable DOI: URL and ``doi:`` forms, case and trailing punctuation ignored."""
    return normalize_doi(clean_doi(value) or value)


def item_dois(item: dict[str, Any]) -> list[str]:
    """The DOIs of item JSON: the DOI field and any "DOI:" line in Extra (types without the field)."""
    dois = [str(item.get("DOI") or "")]
    dois += [line.split(":", 1)[1] for line in str(item.get("extra") or "").splitlines()
             if line.strip().lower().startswith("doi:")]
    return [d.strip() for d in dois if d.strip()]


def translator_choice(text: str) -> str:
    """The import translator the DOI Content Negotiation translator sets for this answer."""
    if "<crossref" in text:
        return CROSSREF
    if "http://datacite.org/schema" in text or '"agency": "DataCite"' in text or '"providerId": ' in text:
        return DATACITE
    return CSL


def detected_translator(text: str) -> str:
    """The first of the three translators whose detectImport accepts ``text``, in Zotero's order.

    Detection runs by priority, then label: Crossref Unixref XML, CSL JSON, Datacite JSON. The
    import translators ahead of them (RDF, METS, MODS, Bookmarks, Citavi) need markers a doi.org
    answer does not carry. "" when none of the three accepts it.
    """
    seen = 0
    for line in text.splitlines():
        if line == "":
            continue
        if "<crossref>" in line:
            return CROSSREF
        seen += 1
        if seen > 8:
            break
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):  # RecursionError: nested too deeply to parse
        return ""
    items = data if isinstance(data, list) else [data]
    if items and all(isinstance(i, dict) and isinstance(i.get("type"), str) and i["type"] in _CSL_TYPES for i in items):
        return CSL
    if isinstance(data, dict) and (
        str(data.get("schemaVersion") or "").startswith("http://datacite.org/schema/")
        or re.search("datacite", str(data.get("agency") or ""), re.I)
    ):
        return DATACITE
    return ""


def fetch_doi_record(
    doi: str,
    *,
    timeout: float = FETCH_TIMEOUT_SECONDS,
    resolver: pdf_fetch.Resolver | None = None,
    connection_factory: pdf_fetch.ConnectionFactory | None = None,
) -> DoiRecord:
    """Ask doi.org for the record the way Zotero's DOI translator does. Raises _Refused.

    The request and every redirect hop go through `pdf_fetch.open_checked`: https only, public
    addresses only, so a registration agency's redirect cannot reach this machine or its network.
    """
    url = "https://doi.org/" + urllib.parse.quote(doi, safe="/")
    headers = {"Accept": DOI_ACCEPT, "User-Agent": USER_AGENT}
    try:
        with pdf_fetch.open_checked(
            url, headers, timeout=timeout, resolver=resolver, connection_factory=connection_factory
        ) as (response, _final_url):
            status = response.status
            body = response.read(MAX_RECORD_BYTES + 1) if status == 200 else b""
            content_header = Message()
            content_header["Content-Type"] = response.getheader("Content-Type") or "text/plain"
    except pdf_fetch.PdfFetchError as exc:
        raise _Refused(f"could not reach doi.org ({exc})") from exc
    except (OSError, http.client.HTTPException) as exc:
        raise _Refused(f"could not reach doi.org ({exc})") from exc
    if status == 404:
        raise _Refused(f"doi.org does not know the DOI {doi}", no_record=True)
    if status != 200:
        raise _Refused(f"doi.org answered HTTP {status} for {doi}")
    content_type = content_header.get_content_type()
    charset = content_header.get_content_charset() or "utf-8"
    if len(body) > MAX_RECORD_BYTES:
        raise _Refused(f"the record from doi.org is larger than {MAX_RECORD_BYTES // (1024 * 1024)} MB")
    if content_type == "text/html":
        raise _Refused(f"doi.org has no metadata record for {doi} (it answered with a web page)", no_record=True)
    try:
        text = body.decode(charset)
    except (LookupError, ValueError) as exc:  # ValueError: UnicodeError, also a NUL in the charset
        raise _Refused(f"the record from doi.org is not valid {charset} text") from exc
    return DoiRecord(text=text, content_type=content_type)


def _connector_post(endpoint: str, path: str, body: bytes, content_type: str,
                    timeout: float) -> tuple[int, bytes]:
    request = urllib.request.Request(
        endpoint.rstrip("/") + path, data=body, method="POST",
        headers={"Content-Type": content_type, **CONNECTOR_HEADERS},
    )
    try:
        with zotero_local_api.open_local(request, timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read() if exc.fp else b""


def _post_json(endpoint: str, path: str, payload: dict[str, object]) -> tuple[int, Any]:
    status, body = _connector_post(endpoint, path, json.dumps(payload).encode("utf-8"),
                                   "application/json", CONNECTOR_TIMEOUT_SECONDS)
    try:
        return status, json.loads(body.decode("utf-8")) if body else None
    except (UnicodeDecodeError, ValueError):
        return status, None


def _target_paths(targets: list[dict[str, Any]]) -> tuple[int | None, list[tuple[str, str]]]:
    """My Library's numeric ID and its collections as (treeViewID, "Parent/Child") pairs.

    ``targets`` is flat and tree-ordered with a ``level``; libraries are level 0 and My Library,
    the user library, comes first (``Zotero.Libraries.getAll``).
    """
    user_library: int | None = None
    paths: list[tuple[str, str]] = []
    stack: list[str] = []
    for target in targets:
        level = int(target.get("level") or 0)
        tree_id = str(target.get("id") or "")
        if level == 0:
            if user_library is not None:
                break
            if tree_id.startswith("L") and tree_id[1:].isdigit():
                user_library = int(tree_id[1:])
            stack = []
            continue
        del stack[level - 1:]
        stack.append(str(target.get("name") or ""))
        paths.append((tree_id, "/".join(stack)))
    return user_library, paths


def _resolve_collection(wanted: str, paths: list[tuple[str, str]]) -> tuple[str, str]:
    wanted = wanted.strip().strip("/")
    exact = [p for p in paths if p[1] == wanted]
    if "/" not in wanted:
        # A bare name: a top-level collection and a nested one of that name are ambiguous.
        exact += [p for p in paths if p[1] != wanted and p[1].rsplit("/", 1)[-1] == wanted]
    if len(exact) == 1:
        return exact[0]
    if not exact:
        raise _Refused(f"My Library has no collection {wanted!r}; give its path as Parent/Child")
    names = ", ".join(sorted(p[1] for p in exact))
    raise _Refused(f"collection name {wanted!r} is ambiguous ({names}); give its full path")


def _save_target(endpoint: str, collection: str | None) -> tuple[dict[str, object], str]:
    """Check the selection (and resolve ``collection``) before any write. Raises _Refused."""
    try:
        status, selected = _post_json(endpoint, "/connector/getSelectedCollection", {})
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        raise _Refused(f"Zotero's connector is unreachable ({getattr(exc, 'reason', exc)}); is Zotero running?") from exc
    if status != 200 or not isinstance(selected, dict):
        raise _Refused(f"Zotero's connector answered HTTP {status} when asked for the selected library")
    user_library, paths = _target_paths(list(selected.get("targets") or []))
    if user_library is None or selected.get("libraryID") != user_library:
        raise _Refused(
            f"Zotero's window has the library {selected.get('libraryName')!r} selected, and the import "
            "would go there; select My Library (or a collection in it) in Zotero and run again"
        )
    if not selected.get("libraryEditable") or selected.get("editable") is False:
        raise _Refused("the selection in Zotero's window is read-only; select My Library or one of its collections")
    selected_path = None
    if selected.get("id") is not None:
        selected_path = next((p for t, p in paths if t == f"C{selected['id']}"), str(selected.get("name") or ""))
    target: dict[str, object] = {"library": str(selected.get("libraryName") or "My Library"),
                                 "collection": selected_path}
    tree_id = ""
    if collection:
        tree_id, path = _resolve_collection(collection, paths)
        target["collection"] = path
    return target, tree_id


def save_target_problem(endpoint: str) -> str:
    """Why an import now would not land in My Library (or "" when it would). Writes nothing."""
    try:
        _save_target(endpoint, None)
    except _Refused as exc:
        return str(exc)
    return ""


def _regular_items_with_doi(items: Any, doi: str) -> tuple[list[dict[str, Any]], list[str]]:
    """Top-level regular items whose DOI (field, or a "DOI:" line in Extra) is ``doi``."""
    wanted = normalize_doi(doi)
    regular = [i for i in items if isinstance(i, dict) and i.get("key")
               and i.get("itemType") not in _NOT_REGULAR and not i.get("parentItem")] if isinstance(items, list) else []
    matching = [item for item in regular if any(normalize_doi(d) == wanted for d in item_dois(item))]
    return matching, [str(i["key"]) for i in regular]


def import_doi(
    doi: str,
    *,
    connector_endpoint: str = DEFAULT_CONNECTOR_ENDPOINT,
    collection: str | None = None,
    local_api_endpoint: str | None = None,
    fetch: Callable[[str], DoiRecord] | None = None,
) -> DoiImportResult:
    """Import ``doi`` into Zotero through ``/connector/import``. Never retries a write."""
    result = DoiImportResult(ok=False, doi=doi, outcome="refused", connector_endpoint=connector_endpoint)
    cleaned = clean_doi(doi)
    if not cleaned:
        result.error = f"{doi!r} is not a DOI (expected 10.<registrant>/<suffix>)"
        result.no_record = True
        return result
    result.doi = cleaned
    try:
        result.save_target, collection_tree_id = _save_target(connector_endpoint, collection)
        record = (fetch or fetch_doi_record)(cleaned)
        result.translator = translator_choice(record.text)
        detected = detected_translator(record.text)
        if detected != result.translator:
            raise _Refused(
                f"Zotero would read this record with {detected or 'no translator'!s}, but its DOI lookup "
                f"uses {result.translator}; nothing was imported, so the metadata cannot differ from "
                "Zotero's own lookup",
                no_record=True,
            )
    except _Refused as exc:
        result.error = str(exc)
        result.no_record = exc.no_record
        result.message = "Nothing was imported."
        return result

    session = f"zotero-pdf-text-{uuid.uuid4().hex}"
    try:
        status, body = _connector_post(
            connector_endpoint, f"/connector/import?session={session}", record.text.encode("utf-8"),
            "text/plain", IMPORT_TIMEOUT_SECONDS,
        )
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ConnectionRefusedError):
            result.error = f"Zotero's connector is unreachable ({exc.reason})"
            result.message = "Nothing was imported."
            return result
        return _unknown(result, f"the import got no answer ({exc.reason})")
    except (TimeoutError, socket.timeout, ConnectionError, http.client.HTTPException, OSError) as exc:
        return _unknown(result, f"the import got no answer ({exc})")

    text = body.decode("utf-8", errors="replace")
    if status != 201:
        not_written = status in (400, 403, 404, 409) or (status == 500 and '"libraryEditable":false' in text.replace(" ", ""))
        if not not_written:
            return _unknown(result, f"Zotero answered HTTP {status} to the import: {' '.join(text.split())[:200]}")
        result.no_record = status == 400
        result.error = ("Zotero found no translator for the record (HTTP 400)" if status == 400
                        else f"Zotero refused the import (HTTP {status}): {' '.join(text.split())[:200]}")
        result.message = "Nothing was imported."
        return result

    try:
        items = json.loads(text)
    except ValueError:
        return _unknown(result, "Zotero confirmed the import but its answer was not JSON")
    matching, regular_keys = _regular_items_with_doi(items, cleaned)
    result.saved_keys = regular_keys
    if not matching:
        result.outcome = "error"
        result.item_keys = regular_keys
        result.error = (f"Zotero imported {len(regular_keys)} item(s) ({', '.join(regular_keys) or 'none'}), "
                        f"none with the DOI {cleaned}")
        result.message = "Check these items in Zotero; do not rerun import-doi."
        return result
    result.item_keys = [str(i["key"]) for i in matching]
    first = matching[0]
    result.item_type, result.title = str(first.get("itemType") or ""), str(first.get("title") or "")
    if len(matching) > 1:
        result.ok, result.outcome = True, "ambiguous"
        result.message = "Zotero created several items with this DOI; check them in Zotero."
    else:
        result.ok, result.outcome, result.item_key = True, "imported", result.item_keys[0]

    if result.item_keys:
        # Before any move: moving an item between libraries would give it a new key.
        _confirm_library(result, local_api_endpoint or connector_endpoint.rstrip("/") + "/api")
    if collection_tree_id and result.outcome != "error":
        _move_to_collection(result, connector_endpoint, session, collection_tree_id)
    return result


def _unknown(result: DoiImportResult, error: str) -> DoiImportResult:
    result.ok, result.outcome, result.error = False, "unknown", error
    result.message = (f"Zotero may have imported {result.doi}: check Zotero for this DOI "
                      "before importing it again; do not rerun import-doi blindly.")
    return result


def _move_to_collection(result: DoiImportResult, endpoint: str, session: str, tree_id: str) -> None:
    where = result.save_target.get("collection")
    result.ok = False
    try:
        status, answer = _post_json(endpoint, "/connector/updateSession", {"sessionID": session, "target": tree_id})
    except urllib.error.URLError as exc:
        if not isinstance(exc.reason, ConnectionRefusedError):
            return _move_unknown(result, where, str(exc.reason))
        status, answer = 0, str(exc.reason)
    except (TimeoutError, ConnectionError, http.client.HTTPException, OSError) as exc:
        return _move_unknown(result, where, str(exc))
    if status == 200:
        result.ok = True
        result.save_target["collection_applied"] = True
        return
    result.save_target["collection_applied"] = False
    result.error = f"the item was imported, but moving it into {where!r} failed (HTTP {status}: {answer})"
    result.message = ("The item is where Zotero's selection put it. Move it in Zotero; do not rerun "
                      "import-doi, which would find the item and stop.")


def _move_unknown(result: DoiImportResult, where: object, reason: str) -> None:
    result.save_target["collection_applied"] = None
    result.error = f"the item was imported, but moving it into {where!r} got no answer ({reason})"
    result.message = ("Zotero may or may not have moved it: check the item's collections in Zotero; do "
                      "not rerun import-doi, which would find the item and stop.")


def _confirm_library(result: DoiImportResult, endpoint: str) -> None:
    """Check through the local API (readable from Zotero 7 once enabled) that the item is in My Library.

    One item stands for the import: all items of one import go to the same library.
    """
    key = result.item_keys[0]
    try:
        zotero_local_api._get_json(endpoint, f"users/0/items/{zotero_local_api.quoted_key(key)}", None,
                                   zotero_local_api.LOCAL_API_TIMEOUT_SECONDS)
    except zotero_local_api.LocalApiItemNotFound:
        result.ok, result.outcome = False, "error"
        result.error = (f"Zotero created {key}, but not in My Library: the selection in Zotero's "
                        "window changed during the import")
        result.message = "Find the item in Zotero and move it; do not rerun import-doi."
    except zotero_local_api.LocalApiUnavailable:
        result.warnings.append("The library of the new item could not be confirmed (Zotero's local API is not on).")
    else:
        result.save_target["library_confirmed"] = True
