from __future__ import annotations

import http.client
import json
import re
import shutil
import tempfile
import uuid
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, TypedDict, cast

from .pdf_fetch import DEFAULT_MAX_BYTES, PdfFetchError, check_url, fetch_pdf, sha256_file
from .zotero_db import DOI_ROWS_SQL, PDF_ATTACHMENTS_SQL
from . import zotero_local_api


DEFAULT_BBT_ENDPOINT = "http://127.0.0.1:23119/better-bibtex/json-rpc"
DEFAULT_BBT_TRANSLATOR = "Better BibLaTeX"
DEFAULT_CONNECTOR_ENDPOINT = "http://127.0.0.1:23119"
DEFAULT_DEBUG_BRIDGE_ENDPOINT = "http://127.0.0.1:23119/debug-bridge/execute"
_DEBUG_BRIDGE_TOKEN_ENV = "ZOTERO_DEBUG_BRIDGE_TOKEN"


@dataclass
class JavaScriptResult:
    ok: bool
    result: object
    error: str
    endpoint: str
    # The request reached debug-bridge but no answer arrived in time: the script may have run
    # (or may still be running) in Zotero, so its outcome is unknown rather than failed.
    timed_out: bool = False

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass
class BibtexExport:
    citation_keys: list[str]
    translator: str
    entry: str
    endpoint: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass
class BibtexAppendResult:
    references_bib: str
    citation_keys: list[str]
    added_keys: list[str]
    skipped_existing_keys: list[str]
    translator: str
    endpoint: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def export_bibtex_entries(
    citation_keys: list[str],
    *,
    translator: str = DEFAULT_BBT_TRANSLATOR,
    endpoint: str = DEFAULT_BBT_ENDPOINT,
    library_id: str | int | None = None,
    max_response_bytes: int | None = None,
) -> BibtexExport:
    keys = _clean_citation_keys(citation_keys)
    if not keys:
        raise ValueError("At least one citation key is required")
    params: list[Any] = [keys, translator]
    if library_id is not None:
        params.append(library_id)
    entry = _json_rpc(endpoint, "item.export", params, max_response_bytes=max_response_bytes)
    if not isinstance(entry, str):
        raise RuntimeError(f"Better BibTeX returned a non-string export: {type(entry).__name__}")
    return BibtexExport(citation_keys=keys, translator=translator, entry=entry.strip() + "\n", endpoint=endpoint)


def append_bibtex_entries(
    citation_keys: list[str],
    references_bib: Path,
    *,
    translator: str = DEFAULT_BBT_TRANSLATOR,
    endpoint: str = DEFAULT_BBT_ENDPOINT,
    library_id: str | int | None = None,
) -> BibtexAppendResult:
    keys = _clean_citation_keys(citation_keys)
    if not keys:
        raise ValueError("At least one citation key is required")
    existing_text = references_bib.read_text(encoding="utf-8") if references_bib.exists() else ""
    existing_keys = _bibtex_keys(existing_text)
    missing_keys = [key for key in keys if key not in existing_keys]
    skipped = [key for key in keys if key in existing_keys]

    if missing_keys:
        export = export_bibtex_entries(
            missing_keys,
            translator=translator,
            endpoint=endpoint,
            library_id=library_id,
        )
        references_bib.parent.mkdir(parents=True, exist_ok=True)
        with references_bib.open("a", encoding="utf-8", newline="\n") as handle:
            if existing_text and not existing_text.endswith("\n"):
                handle.write("\n")
            if existing_text.strip():
                handle.write("\n")
            handle.write(export.entry.rstrip() + "\n")

    return BibtexAppendResult(
        references_bib=str(references_bib),
        citation_keys=keys,
        added_keys=missing_keys,
        skipped_existing_keys=skipped,
        translator=translator,
        endpoint=endpoint,
    )


def check_better_bibtex(endpoint: str = DEFAULT_BBT_ENDPOINT) -> dict[str, object]:
    result = _json_rpc(endpoint, "api.ready", [])
    if not isinstance(result, dict):
        raise RuntimeError(f"Better BibTeX returned an unexpected readiness payload: {result!r}")
    return result


def execute_javascript(
    code: str,
    *,
    endpoint: str = DEFAULT_DEBUG_BRIDGE_ENDPOINT,
    token: str = "",
    timeout: float = 30,
) -> JavaScriptResult:
    """Execute JavaScript inside Zotero via the debug-bridge plugin.

    Requires the debug-bridge XPI to be installed in Zotero and a Bearer token configured
    at extensions.zotero.debug-bridge.token in Zotero's Config Editor.
    Token can also be provided via the ZOTERO_DEBUG_BRIDGE_TOKEN environment variable.

    Returns JavaScriptResult with ok=False when the plugin is not installed or token is wrong,
    and additionally timed_out=True when no answer arrived within ``timeout`` seconds.
    """
    import os
    resolved_token = token or os.environ.get(_DEBUG_BRIDGE_TOKEN_ENV, "")
    headers: dict[str, str] = {"Content-Type": "text/plain"}
    if resolved_token:
        headers["Authorization"] = f"Bearer {resolved_token}"
    request = urllib.request.Request(
        endpoint,
        data=code.encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8")
        try:
            result = json.loads(body)
        except json.JSONDecodeError:
            result = body
        return JavaScriptResult(ok=True, result=result, error="", endpoint=endpoint)
    except urllib.error.HTTPError as exc:
        error_body = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        return JavaScriptResult(ok=False, result=None, error=f"HTTP {exc.code}: {error_body}", endpoint=endpoint)
    except urllib.error.URLError as exc:
        return JavaScriptResult(ok=False, result=None, error=f"debug-bridge unreachable: {exc}", endpoint=endpoint)
    except TimeoutError:
        # urllib wraps failures while connecting or sending (h.request) in URLError above, so a bare
        # TimeoutError means the request was sent and the answer never came. A send-phase timeout
        # after a partial POST is still classified as unreachable; for these small bodies that is
        # far less likely than a bridge that accepts connections and hangs.
        return JavaScriptResult(
            ok=False, result=None, endpoint=endpoint, timed_out=True,
            error=(
                f"debug-bridge did not answer within {timeout:g} s; the script may still be running "
                "in Zotero, so its outcome is unknown -- check Zotero before rerunning."
            ),
        )


# ---------------------------------------------------------------------------
# Zotero connector-based import
# ---------------------------------------------------------------------------


@dataclass
class ConnectorImportResult:
    ok: bool
    doi: str
    item_type: str
    title: str
    error: str
    connector_endpoint: str
    item_key: str = ""  # key of the created item, when the import path reports it (debug-bridge only)
    item_keys: list[str] = field(default_factory=list)  # every item the debug-bridge translator created
    outcome: str = ""  # "unknown" when a debug-bridge timeout left the import's result undetermined

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def find_item_key_via_connector(
    doi: str,
    title_hint: str = "",
    *,
    connector_endpoint: str = DEFAULT_CONNECTOR_ENDPOINT,
) -> str | None:
    """Search the Zotero local REST API for a newly imported item and return its key.

    Uses title_hint for the search query and filters results by DOI. This reads from
    Zotero's live in-process data (no WAL lag), making it suitable for post-import lookups.
    """
    from .identity import normalize_doi
    needle = normalize_doi(doi)
    query = (title_hint or doi).replace("/", " ")
    url = (
        f"{connector_endpoint}/api/users/0/items"
        f"?q={urllib.parse.quote(query[:100])}&limit=20"
    )
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            items = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    for item in items:
        item_doi = item.get("data", {}).get("DOI", "") or item.get("DOI", "")
        if normalize_doi(str(item_doi)) == needle:
            return str(item.get("key", ""))
    return None


def import_doi_via_connector(
    doi: str,
    *,
    connector_endpoint: str = DEFAULT_CONNECTOR_ENDPOINT,
    debug_bridge_endpoint: str = DEFAULT_DEBUG_BRIDGE_ENDPOINT,
    debug_bridge_token: str = "",
) -> ConnectorImportResult:
    """Import a paper by DOI into Zotero.

    Strategy (tried in order):
    1. debug-bridge plugin: runs createItemsFromIdentifier(doi) inside Zotero using its own
       translators — the same lookup as "Add by Identifier". Requires the debug-bridge XPI
       and ZOTERO_DEBUG_BRIDGE_TOKEN env var (or debug_bridge_token kwarg).
    2. CrossRef/DataCite + /connector/saveItems: fetches external metadata and posts directly.
       Works without any plugins; metadata quality depends on CrossRef/DataCite.

    Returns ConnectorImportResult. Strategy 1 reports the created items' keys in item_keys and,
    when exactly one item was created, in item_key; strategy 2 leaves both empty, so the caller
    must poll to find the new item key. Strategy 2 runs only when debug-bridge is unavailable: a
    debug-bridge timeout returns outcome="unknown" instead, because the translator may still have
    created the item and a second import would duplicate it.
    """
    # Strategy 1: debug-bridge (Zotero's own translator lookup)
    # NOTE: return plain JS values, not JSON.stringify(...) -- debug-bridge already
    # serializes the return value once. Returning an already-stringified JSON string
    # here would get serialized a second time, producing a string that execute_javascript
    # cannot distinguish from a plain string result.
    js = f"""
var doi = {json.dumps(doi)};
var translate = new Zotero.Translate.Search();
translate.setIdentifier({{ DOI: doi }});
var translators = await translate.getTranslators();
if (!translators || translators.length === 0) {{
    return {{ error: 'no translators found for DOI' }};
}}
translate.setTranslator(translators);
var items = await translate.translate({{ libraryID: Zotero.Libraries.userLibraryID }});
if (items && items.length > 0) {{
    var item = items[0];
    return {{
        key: item.key,
        keys: items.map(function (i) {{ return i.key; }}),
        title: item.getField('title'),
        itemType: Zotero.ItemTypes.getName(item.itemTypeID)
    }};
}}
return {{ error: 'no items created' }};
"""
    bridge_result = execute_javascript(
        js, endpoint=debug_bridge_endpoint, token=debug_bridge_token
    )
    if bridge_result.timed_out:
        return ConnectorImportResult(
            ok=False, doi=doi, item_type="", title="",
            error=(
                f"{bridge_result.error} The import may still have created the item: check Zotero for "
                "this DOI before importing again; do not rerun import-doi blindly."
            ),
            connector_endpoint=debug_bridge_endpoint, outcome="unknown",
        )
    if bridge_result.ok:
        payload = bridge_result.result
        if isinstance(payload, dict) and "key" in payload:
            keys = [str(k) for k in payload.get("keys") or [payload.get("key")] if k]
            return ConnectorImportResult(
                ok=True, doi=doi,
                item_type=str(payload.get("itemType", "")),
                title=str(payload.get("title", "")),
                error="", connector_endpoint=debug_bridge_endpoint,
                item_key=keys[0] if len(keys) == 1 else "",
                item_keys=keys,
            )
        if isinstance(payload, dict) and "error" in payload:
            return ConnectorImportResult(
                ok=False, doi=doi, item_type="", title="",
                error=f"debug-bridge JS error: {payload['error']}",
                connector_endpoint=debug_bridge_endpoint,
            )

    # Strategy 2: CrossRef/DataCite metadata → /connector/saveItems
    try:
        meta = _fetch_doi_metadata(doi)
    except Exception as exc:
        return ConnectorImportResult(
            ok=False, doi=doi, item_type="", title="",
            error=f"Metadata fetch failed: {exc}", connector_endpoint=connector_endpoint,
        )

    zotero_item = _doi_meta_to_zotero(meta, doi)
    session_id = f"import-doi-{uuid.uuid4().hex[:12]}"
    payload_bytes = json.dumps({
        "sessionID": session_id,
        "items": [zotero_item],
        "uri": f"https://doi.org/{doi}",
        "detectedDataType": "item",
    }).encode("utf-8")

    request = urllib.request.Request(
        f"{connector_endpoint}/connector/saveItems",
        data=payload_bytes,
        headers={
            "Content-Type": "application/json",
            "X-Zotero-Connector-API-Version": "3",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as resp:
            status = resp.status
    except urllib.error.URLError as exc:
        return ConnectorImportResult(
            ok=False, doi=doi, item_type=zotero_item["itemType"], title=zotero_item["title"],
            error=f"Connector unreachable: {exc}. Ensure Zotero is running.",
            connector_endpoint=connector_endpoint,
        )

    if status in (200, 201):
        return ConnectorImportResult(
            ok=True, doi=doi, item_type=zotero_item["itemType"], title=zotero_item["title"],
            error="", connector_endpoint=connector_endpoint,
        )
    return ConnectorImportResult(
        ok=False, doi=doi, item_type=zotero_item["itemType"], title=zotero_item["title"],
        error=f"Connector returned HTTP {status}", connector_endpoint=connector_endpoint,
    )


# Zotero.Attachments.LINK_MODE_* values (chrome/content/zotero/xpcom/attachments.js).
_LINK_MODE_NAMES = {0: "imported_file", 1: "imported_url", 2: "linked_file", 3: "linked_url", 4: "embedded_image"}
# find-pdf's debug-bridge HTTP timeout: addAvailableFile's resolver lookups and download plus the
# wait for a ZotMoov auto-move must fit inside it.
FIND_PDF_TIMEOUT_SECONDS = 90
# The auto-move wait ends extensions.zotmoov.auto_process_delay plus this margin after the file was
# attached, and never later than FIND_PDF_SETTLE_CAP_SECONDS after the script started.
FIND_PDF_SETTLE_MARGIN_SECONDS = 5
FIND_PDF_SETTLE_CAP_SECONDS = 75

# Shared by find-pdf and link-pdf --url. Needs `item` (the parent) in scope.
_FILE_CHILDREN_JS = """
var fileChildren = async function () {
    var children = await Zotero.Items.getAsync(item.getAttachments());
    return children.filter(function (a) { return a.isFileAttachment(); });
};
"""

# Shared settle logic, run right after a new file attachment was added to `item`. Needs
# `scriptStart`, `A` (Zotero.Attachments), `fileChildren`, `before` (file-child ids before the add)
# and `attachment` (the new attachment) in scope. It never triggers a ZotMoov move itself; when
# ZotMoov's own conditions predict an auto-move it waits for the replacement, and it reports only a
# key it observed as current. `_parse_settled` reads the returned object.
_SETTLE_JS = f"""
var attachedAt = Date.now();
// Mirrors ZotMoov's auto-move (src/01-zotmoov-notify-callback.js, move() in src/02-zotmoov.js):
// it skips linked files, an empty dst_dir, and extensions outside a non-empty allowed_fileext.
var P = function (name) {{ return Zotero.Prefs.get('extensions.zotmoov.' + name, true); }};
var filePath = attachment.getFilePath();
var allowedExt = [];
try {{
    allowedExt = JSON.parse(P('allowed_fileext') || '[]');
}} catch (e) {{
    allowedExt = [];
}}
var extAllowed = !Array.isArray(allowedExt) || !allowedExt.length
    || (!!filePath && allowedExt.map(function (x) {{ return String(x).toLowerCase(); }})
        .indexOf(Zotero.File.getExtension(filePath).toLowerCase()) !== -1);
var autoMove = !!Zotero.ZotMoov
    && !!P('enable_automove')
    && P('file_behavior') === 'move'
    && !!P('dst_dir')
    && !!filePath
    && extAllowed
    && (attachment.attachmentLinkMode === A.LINK_MODE_IMPORTED_FILE
        || attachment.attachmentLinkMode === A.LINK_MODE_IMPORTED_URL);
var moveDelay = Number(P('auto_process_delay'));
if (!(moveDelay >= 0)) {{
    moveDelay = 5000;
}}
var deadline = Math.min(
    attachedAt + moveDelay + {FIND_PDF_SETTLE_MARGIN_SECONDS * 1000},
    scriptStart + {FIND_PDF_SETTLE_CAP_SECONDS * 1000}
);
var added = [];
var final = null;
while (true) {{
    added = (await fileChildren()).filter(function (a) {{ return before.indexOf(a.id) === -1; }});
    var originalExists = Zotero.Items.exists(attachment.id);
    if (!autoMove && originalExists) {{
        final = attachment;
    }} else if (autoMove && !originalExists && added.length === 1
        && added[0].attachmentLinkMode === A.LINK_MODE_LINKED_FILE) {{
        final = added[0];
    }}
    if (final || Date.now() >= deadline) {{
        break;
    }}
    await Zotero.Promise.delay(500);
}}
return {{
    found: true,
    settled: !!final,
    originalKey: attachment.key,
    attachmentKey: final ? final.key : '',
    linkMode: final ? final.attachmentLinkMode : null,
    path: final ? (final.getFilePath() || '') : '',
    attachments: added.map(function (a) {{
        return {{ key: a.key, linkMode: a.attachmentLinkMode, contentType: a.attachmentContentType }};
    }})
}};
"""


@dataclass
class _Settled:
    settled: bool
    original_key: str
    final_key: str  # empty unless settled
    moved: bool
    link_mode: str
    path: str
    attachments: list[dict[str, str]]


def _parse_settled(payload: dict[str, Any]) -> _Settled:
    """Read the object `_SETTLE_JS` returns."""
    attachments = [
        {
            "key": str(entry.get("key", "")),
            "link_mode": _link_mode_name(entry.get("linkMode")),
            "content_type": str(entry.get("contentType") or ""),
        }
        for entry in payload.get("attachments") or []
        if isinstance(entry, dict)
    ]
    original_key = str(payload.get("originalKey", ""))
    final_key = str(payload.get("attachmentKey") or "")
    settled = bool(payload.get("settled")) and bool(final_key)
    return _Settled(
        settled=settled,
        original_key=original_key,
        final_key=final_key if settled else "",
        moved=settled and final_key != original_key,
        link_mode=_link_mode_name(payload.get("linkMode")) if settled else "",
        path=str(payload.get("path") or "") if settled else "",
        attachments=attachments,
    )


@dataclass
class FindPdfResult:
    ok: bool
    key: str
    found: bool
    attachment_key: str  # final attachment key; empty unless outcome == "attached"
    error: str
    endpoint: str
    outcome: str = ""  # "attached", "not_found", "unsettled", "unknown" (bridge timeout), or "error"
    moved: bool = False  # ZotMoov replaced the downloaded attachment with a linked file
    link_mode: str = ""
    attachments: list[dict[str, str]] = field(default_factory=list)  # new file attachments last observed
    message: str = ""

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def find_available_pdf_for_item(
    key: str,
    *,
    debug_bridge_endpoint: str = DEFAULT_DEBUG_BRIDGE_ENDPOINT,
    debug_bridge_token: str = "",
) -> FindPdfResult:
    """Trigger Zotero's own "Find Available PDF" search for an existing library item.

    Runs Zotero.Attachments.addAvailableFile (addAvailablePDF on older Zotero) via
    debug-bridge -- the same lookup Zotero's own "Find Available PDF" context-menu action
    uses (OA repositories, publisher pages, etc.). Requires the debug-bridge plugin; use this
    as a fallback when check-pdf finds no local PDF attachment, before resorting to link-pdf.

    With ZotMoov's auto-move active, the downloaded attachment is replaced a few seconds later
    (extensions.zotmoov.auto_process_delay) by a linked-file attachment under a new key. When
    ZotMoov's own conditions predict that move, this waits for the replacement (without
    triggering a move itself) and reports only a key it observed as current; otherwise the
    outcome is "unsettled". A debug-bridge timeout gives outcome "unknown".
    """
    js = f"""
var scriptStart = Date.now();
var item = await Zotero.Items.getByLibraryAndKeyAsync(Zotero.Libraries.userLibraryID, {json.dumps(key)});
if (!item) {{
    return {{ error: 'item not found' }};
}}
var A = Zotero.Attachments;
var addFile = A && (A.addAvailableFile || A.addAvailablePDF);
if (typeof addFile !== 'function') {{
    return {{ error: 'Zotero.Attachments.addAvailableFile is not available' }};
}}
{_FILE_CHILDREN_JS}
var before = (await fileChildren()).map(function (a) {{ return a.id; }});
var attachment = await addFile.call(A, item);
if (!attachment) {{
    return {{ found: false }};
}}
{_SETTLE_JS}
"""
    result = execute_javascript(
        js, endpoint=debug_bridge_endpoint, token=debug_bridge_token, timeout=FIND_PDF_TIMEOUT_SECONDS
    )
    if result.timed_out:
        return FindPdfResult(
            ok=False, key=key, found=False, attachment_key="", error=result.error,
            endpoint=debug_bridge_endpoint, outcome="unknown",
            message=(
                "Zotero may have attached a file after all. Do not rerun find-pdf, which could attach "
                f"a second copy; check the item in Zotero (or run check-pdf --key {key}) first."
            ),
        )
    if not result.ok:
        return FindPdfResult(
            ok=False, key=key, found=False, attachment_key="", error=result.error,
            endpoint=debug_bridge_endpoint, outcome="error",
        )
    payload = result.result
    if isinstance(payload, dict) and payload.get("error"):
        return FindPdfResult(
            ok=False, key=key, found=False, attachment_key="", error=str(payload["error"]),
            endpoint=debug_bridge_endpoint, outcome="error",
        )
    if not (isinstance(payload, dict) and payload.get("found")):
        return FindPdfResult(
            ok=True, key=key, found=False, attachment_key="", error="", endpoint=debug_bridge_endpoint,
            outcome="not_found",
            message=(
                "Zotero's PDF resolvers (the same lookup as 'Find Available PDF') found no PDF for "
                "this item. If an open-access copy exists (e.g. the publisher's open-access page or "
                f"arXiv), attach it from its direct PDF link with: link-pdf --key {key} --url "
                "<direct-pdf-url> (or --file <path-to-pdf> for a local copy)"
            ),
        )
    settled = _parse_settled(payload)
    if settled.settled:
        return FindPdfResult(
            ok=True, key=key, found=True, attachment_key=settled.final_key, error="",
            endpoint=debug_bridge_endpoint, outcome="attached", moved=settled.moved,
            link_mode=settled.link_mode, attachments=settled.attachments,
            message=_moved_message(settled),
        )
    original_key = settled.original_key
    return FindPdfResult(
        ok=True, key=key, found=True, attachment_key="", error="", endpoint=debug_bridge_endpoint,
        outcome="unsettled", attachments=settled.attachments,
        message=(
            f"Zotero attached a file (initial attachment {original_key}), but the item's attachments "
            "had not settled by the end of the wait -- ZotMoov's auto-move may still be "
            "running, so 'attachments' is only the last observed state and its keys may be stale. "
            "Do not rerun find-pdf, which could attach a second copy; check the item in Zotero "
            f"(or run check-pdf --key {key}) after a moment."
        ),
    )


def _moved_message(settled: _Settled) -> str:
    if not settled.moved:
        return ""
    return (
        f"ZotMoov replaced the downloaded attachment {settled.original_key} with a linked file; "
        f"{settled.final_key} is the current attachment key."
    )


def _link_mode_name(value: object) -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        return _LINK_MODE_NAMES.get(value, str(value))
    return ""


@dataclass
class LinkPdfResult:
    ok: bool
    key: str
    attachment_key: str
    path: str
    moved: bool
    warning: str
    error: str
    endpoint: str
    # "attached", "unsettled" (stored copy not yet moved; key may change), "unknown" (no answer:
    # check Zotero, never rerun) or "error" (nothing attached)
    outcome: str = ""
    via: str = ""  # "local_api" or "debug_bridge"
    message: str = ""
    local_api_error: str = ""  # why the local API path was not taken
    upload_seconds: float = 0.0  # local API: attachment creation to registered upload
    existing_pdfs: list[dict[str, str]] = field(default_factory=list)  # outcome refused_existing_pdf

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _bridge_never_ran(error: str) -> bool:
    """True when a debug-bridge error proves the script did not run inside Zotero.

    Unreachable (nothing reached Zotero), or refused before execution: 401/403 (missing or wrong
    token) and 404 (plugin not installed). A timeout or any answer from the script is not.
    """
    return error.startswith("debug-bridge unreachable") or re.match(r"HTTP (401|403|404)(?!\d)", error) is not None


def link_local_pdf(
    parent_key: str,
    file_path: str,
    *,
    debug_bridge_endpoint: str = DEFAULT_DEBUG_BRIDGE_ENDPOINT,
    debug_bridge_token: str = "",
    local_api: bool = True,
) -> LinkPdfResult:
    """Attach a local PDF to a Zotero item so that it ends up as a linked file in ZotMoov's folder.

    On Zotero 10 with write access granted, the local API path (`link_pdf_local_api`) uploads a
    stored copy and lets ZotMoov's auto-move relocate it; the source file stays where it is.
    Otherwise, or with ``local_api=False``, the debug-bridge path below runs.

    Debug-bridge path: link a local PDF to a Zotero item and relocate it via the ZotMoov plugin.

    Runs Zotero.Attachments.linkFromFile, then immediately triggers ZotMoov's own move()
    (the same logic behind its "Move to Attachment Folder" menu action) so the file ends
    up copied and renamed into the configured extensions.zotmoov.dst_dir, instead of
    staying linked at its original location. Calling linkFromFile alone (without this
    follow-up) leaves the file wherever it started -- if that location is later deleted
    (e.g. a sibling project's cleanup), the Zotero attachment becomes a dangling link.
    Requires the debug-bridge plugin and the ZotMoov plugin, both active in Zotero. ZotMoov's
    move() deletes the source file after copying it.
    """
    local_api_error = ""
    if local_api:
        from . import link_pdf_local_api

        endpoint = zotero_local_api.endpoint_beside(debug_bridge_endpoint)
        try:
            large = Path(file_path).stat().st_size > link_pdf_local_api.LARGE_FILE_BYTES
        except OSError:
            large = False
        bridged: LinkPdfResult | None = None
        if large:
            # The upload could outlast ZotMoov's auto-move delay; debug-bridge moves directly.
            bridged = link_local_pdf(parent_key, file_path, debug_bridge_endpoint=debug_bridge_endpoint,
                                     debug_bridge_token=debug_bridge_token, local_api=False)
            if not _bridge_never_ran(bridged.error):
                bridged.local_api_error = "file larger than ZotMoov's auto-move window allows; used debug-bridge"
                return bridged
            local_api_error = bridged.error
        attempt = link_pdf_local_api.link_via_local_api(parent_key, file_path, endpoint)
        if not isinstance(attempt, str):
            if local_api_error:
                attempt.warning = " ".join(filter(None, [attempt.warning, (
                    "The file is large, so the upload may have outlasted ZotMoov's auto-move delay, and "
                    f"debug-bridge, which moves directly, was unreachable ({local_api_error})."
                )]))
            return attempt
        if bridged is not None:  # debug-bridge was already found unreachable: do not ask it again
            bridged.local_api_error = attempt
            return bridged
        local_api_error = attempt
    js = f"""
var parentItem = await Zotero.Items.getByLibraryAndKeyAsync(Zotero.Libraries.userLibraryID, {json.dumps(parent_key)});
if (!parentItem) {{
    return {{ error: 'parent item not found' }};
}}
var filePath = {json.dumps(file_path)};
if (!(await IOUtils.exists(filePath))) {{
    return {{ error: 'source file does not exist: ' + filePath }};
}}
var attachment = await Zotero.Attachments.linkFromFile({{ file: filePath, parentItemID: parentItem.id }});
if (!attachment) {{
    return {{ error: 'linkFromFile failed' }};
}}
if (!Zotero.ZotMoov) {{
    return {{ linked: true, moved: false, key: attachment.key, path: attachment.getFilePath(), warning: 'ZotMoov not installed/active -- file left at its original location' }};
}}
var core = Zotero.ZotMoov.Menus._zotmoov;
var dstPath = Zotero.Prefs.get('extensions.zotmoov.dst_dir', true);
if (!dstPath) {{
    return {{ linked: true, moved: false, key: attachment.key, path: attachment.getFilePath(), warning: 'extensions.zotmoov.dst_dir pref is empty' }};
}}
var allowedExt = JSON.parse(Zotero.Prefs.get('extensions.zotmoov.allowed_fileext', true));
var pref = {{
    ignore_linked: false,
    into_subfolder: Zotero.Prefs.get('extensions.zotmoov.enable_subdir_move', true),
    subdir_str: Zotero.Prefs.get('extensions.zotmoov.subdirectory_string', true),
    rename_title: Zotero.Prefs.get('extensions.zotmoov.rename_title', true),
    allowed_file_ext: allowedExt.length ? allowedExt : null,
    preferred_collection: null,
    undefined_str: Zotero.Prefs.get('extensions.zotmoov.undefined_str', true),
    allow_group_libraries: Zotero.Prefs.get('extensions.zotmoov.copy_group_libraries', true),
    custom_wc: JSON.parse(Zotero.Prefs.get('extensions.zotmoov.cwc_commands', true)),
    add_zotmoov_tag: Zotero.Prefs.get('extensions.zotmoov.add_zotmoov_tag', true),
    tag_str: Zotero.Prefs.get('extensions.zotmoov.tag_str', true),
    rename_file: Zotero.Attachments.shouldAutoRenameFile() && !Zotero.Prefs.get('extensions.zotmoov.no_rename_file', true),
    max_io: Zotero.Prefs.get('extensions.zotmoov.max_io_concurrency', true),
    strip_diacritics: Zotero.Prefs.get('extensions.zotmoov.strip_diacritics', true),
    copy_overwrite: Zotero.Prefs.get('extensions.zotmoov.copy_overwrite', true)
}};
var results = await core.move([attachment], dstPath, pref);
if (!results || !results.length) {{
    return {{ linked: true, moved: false, key: attachment.key, path: attachment.getFilePath() }};
}}
var moved = results[0];
return {{ linked: true, moved: true, key: moved.key, path: moved.getFilePath() }};
"""
    result = execute_javascript(js, endpoint=debug_bridge_endpoint, token=debug_bridge_token)
    if not result.ok:
        return LinkPdfResult(
            ok=False, key="", attachment_key="", path="", moved=False, warning="",
            error=result.error, endpoint=debug_bridge_endpoint,
            outcome="unknown" if result.timed_out else "error", via="debug_bridge", local_api_error=local_api_error,
        )
    payload = result.result
    if isinstance(payload, dict) and payload.get("error"):
        return LinkPdfResult(
            ok=False, key="", attachment_key="", path="", moved=False, warning="",
            error=str(payload["error"]), endpoint=debug_bridge_endpoint,
            outcome="error", via="debug_bridge", local_api_error=local_api_error,
        )
    if isinstance(payload, dict) and payload.get("linked"):
        return LinkPdfResult(
            ok=True,
            key=str(payload.get("key", "")),
            attachment_key=str(payload.get("key", "")),
            path=str(payload.get("path", "")),
            moved=bool(payload.get("moved", False)),
            warning=str(payload.get("warning", "")),
            error="",
            endpoint=debug_bridge_endpoint,
            outcome="attached", via="debug_bridge", local_api_error=local_api_error,
        )
    return LinkPdfResult(
        ok=False, key="", attachment_key="", path="", moved=False, warning="",
        error="unexpected response from debug-bridge", endpoint=debug_bridge_endpoint,
        outcome="error", via="debug_bridge", local_api_error=local_api_error,
    )


# ---------------------------------------------------------------------------
# link-pdf --url: download, validate, import as a stored copy, settle
# ---------------------------------------------------------------------------

PDF_CONTENT_TYPE = "application/pdf"
# The read-only pre-check lists attachments only; it needs no long wait.
LIST_ATTACHMENTS_TIMEOUT_SECONDS = 30


@dataclass
class FileAttachmentList:
    ok: bool
    attachments: list[dict[str, str]]  # every file attachment: key, link_mode, content_type
    error: str
    source: str = ""  # "local_api" or "debug_bridge" when ok

    @property
    def pdfs(self) -> list[dict[str, str]]:
        return [a for a in self.attachments if a["content_type"] == PDF_CONTENT_TYPE]


def list_file_attachments(
    parent_key: str,
    *,
    debug_bridge_endpoint: str = DEFAULT_DEBUG_BRIDGE_ENDPOINT,
    debug_bridge_token: str = "",
    local_api_endpoint: str | None = None,
) -> FileAttachmentList:
    """Read the parent's file attachments live from Zotero (read-only), trashed ones left out.

    Asks Zotero's local API first and debug-bridge when the local API gives no answer (disabled,
    unreachable, unexpected response). Unlike a read of the SQLite file, both see attachments
    added seconds ago. An unknown parent is an error, never an empty list. The local API defaults
    to the one beside ``debug_bridge_endpoint``, so both answers come from the same Zotero.
    """
    endpoint = local_api_endpoint or zotero_local_api.endpoint_beside(debug_bridge_endpoint)
    try:
        entries = zotero_local_api.list_file_attachments(parent_key, endpoint)
    except zotero_local_api.LocalApiItemNotFound:
        return FileAttachmentList(ok=False, attachments=[], error="item not found")
    except zotero_local_api.LocalApiUnavailable as exc:
        local_api_error = str(exc)
    else:
        return FileAttachmentList(ok=True, attachments=entries, error="", source="local_api")
    js = f"""
var item = await Zotero.Items.getByLibraryAndKeyAsync(Zotero.Libraries.userLibraryID, {json.dumps(parent_key)});
if (!item) {{
    return {{ error: 'item not found' }};
}}
{_FILE_CHILDREN_JS}
return {{
    attachments: (await fileChildren()).map(function (a) {{
        return {{ key: a.key, linkMode: a.attachmentLinkMode, contentType: a.attachmentContentType }};
    }})
}};
"""
    result = execute_javascript(
        js, endpoint=debug_bridge_endpoint, token=debug_bridge_token, timeout=LIST_ATTACHMENTS_TIMEOUT_SECONDS
    )
    if not result.ok:
        return FileAttachmentList(ok=False, attachments=[], error=f"{result.error} (local API: {local_api_error})")
    payload = result.result
    if not isinstance(payload, dict) or payload.get("error") or not isinstance(payload.get("attachments"), list):
        error = payload.get("error") if isinstance(payload, dict) else None
        return FileAttachmentList(
            ok=False, attachments=[], error=str(error or "unexpected response from debug-bridge")
        )
    return FileAttachmentList(
        ok=True, attachments=_attachment_entries(payload["attachments"]), error="", source="debug_bridge"
    )


def _attachment_entries(entries: list[Any]) -> list[dict[str, str]]:
    return [
        {
            "key": str(entry.get("key", "")),
            "link_mode": _link_mode_name(entry.get("linkMode")),
            "content_type": str(entry.get("contentType") or ""),
        }
        for entry in entries
        if isinstance(entry, dict)
    ]


# ---------------------------------------------------------------------------
# Live pre-write reads: the SQL of check-pdf / the import-doi duplicate check, run inside Zotero
# ---------------------------------------------------------------------------


@dataclass
class LiveRows:
    ok: bool
    rows: list[dict[str, object]]
    error: str


def _short_error(message: object, limit: int = 200) -> str:
    """One line, bounded: a bridge error can carry a whole HTTP body."""
    text = " ".join(str(message).split()) or "debug-bridge call failed"
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _query_rows_live(
    sql: str,
    params: list[str],
    columns: tuple[str, ...],
    *,
    debug_bridge_endpoint: str,
    debug_bridge_token: str,
) -> LiveRows:
    """Run a SELECT with `Zotero.DB.queryAsync` inside Zotero (sees the WAL, needs no file copy).

    The script first awaits `Zotero.DB.waitForTransaction()`, so it does not read in the middle of
    a Zotero write transaction; queryAsync itself shares the write connection and does not wait.

    Only a payload of exactly ``{"rows": [...]}`` whose rows are objects carrying every expected
    column counts as success. Anything else is a failure, never "no rows": a wrong empty answer
    is what lets a duplicate be written.

    The SQL is stripped because `Zotero.DB.queryAsync` returns rows only when the statement's first
    token is `select`/`pragma`, judged on a match that keeps leading whitespace; an indented
    statement returns undefined and would silently never succeed.
    """
    sql = sql.strip()
    projection = ", ".join(f"{json.dumps(column)}: r[{json.dumps(column)}]" for column in columns)
    js = f"""
await Zotero.DB.waitForTransaction();
var rows = await Zotero.DB.queryAsync({json.dumps(sql)}, {json.dumps(params)});
if (!Array.isArray(rows)) {{
    return {{ error: 'unexpected' }};
}}
return {{ rows: rows.map(function (r) {{ return {{ {projection} }}; }}) }};
"""
    try:
        result = execute_javascript(
            js, endpoint=debug_bridge_endpoint, token=debug_bridge_token, timeout=LIST_ATTACHMENTS_TIMEOUT_SECONDS
        )
    except (OSError, http.client.HTTPException, ValueError) as exc:
        # execute_javascript only maps HTTPError/URLError/TimeoutError; a dropped connection or a
        # short read escapes as something else. It is still just "the bridge did not answer".
        return LiveRows(ok=False, rows=[], error=_short_error(f"debug-bridge failed: {type(exc).__name__}: {exc}"))
    if not result.ok:
        if result.timed_out:
            # execute_javascript's own text warns that the script may still be running; for a
            # read-only SELECT that advice is wrong, so report the plain fact.
            return LiveRows(
                ok=False, rows=[], error=f"debug-bridge did not answer within {LIST_ATTACHMENTS_TIMEOUT_SECONDS} s"
            )
        return LiveRows(ok=False, rows=[], error=_short_error(result.error))
    payload = result.result
    if not isinstance(payload, dict) or set(payload) != {"rows"} or not isinstance(payload["rows"], list):
        error = payload.get("error") if isinstance(payload, dict) else None
        return LiveRows(ok=False, rows=[], error=_short_error(error or "unexpected response from debug-bridge"))
    rows = payload["rows"]
    if not all(isinstance(row, dict) and all(column in row for column in columns) for row in rows):
        return LiveRows(ok=False, rows=[], error="unexpected row shape from debug-bridge")
    return LiveRows(ok=True, rows=rows, error="")


def query_doi_rows_live(
    *,
    debug_bridge_endpoint: str = DEFAULT_DEBUG_BRIDGE_ENDPOINT,
    debug_bridge_token: str = "",
) -> LiveRows:
    """Every non-deleted DOI row (`key`, `doi_value`), read live; normalize and match in Python."""
    return _query_rows_live(
        DOI_ROWS_SQL, [], ("key", "doi_value"),
        debug_bridge_endpoint=debug_bridge_endpoint, debug_bridge_token=debug_bridge_token,
    )


def query_pdf_attachment_rows_live(
    parent_key: str,
    *,
    debug_bridge_endpoint: str = DEFAULT_DEBUG_BRIDGE_ENDPOINT,
    debug_bridge_token: str = "",
) -> LiveRows:
    """The parent's PDF attachment rows (`attachment_key`, `path`, `content_type`), read live."""
    return _query_rows_live(
        PDF_ATTACHMENTS_SQL, [parent_key], ("attachment_key", "path", "content_type"),
        debug_bridge_endpoint=debug_bridge_endpoint, debug_bridge_token=debug_bridge_token,
    )


@dataclass
class LinkPdfUrlResult:
    ok: bool
    key: str  # final attachment key, as in LinkPdfResult; empty unless outcome == "attached"
    attachment_key: str
    path: str  # final attachment's file path as Zotero reports it
    moved: bool  # ZotMoov replaced the stored copy with a linked file
    warning: str
    error: str
    endpoint: str
    # "attached", "refused_existing_pdf", "unsettled", "unknown" (bridge timeout) or "error"
    outcome: str
    parent_key: str
    source_url: str
    final_url: str = ""
    content_type: str = ""  # as the server declared it; recorded, not trusted
    size: int = 0
    sha256: str = ""
    verified_hash: bool = False  # the final file's SHA-256 equals the downloaded file's
    link_mode: str = ""
    attachments: list[dict[str, str]] = field(default_factory=list)
    existing_pdfs: list[dict[str, str]] = field(default_factory=list)
    message: str = ""
    via: str = ""  # "local_api" or "debug_bridge" once an import was attempted
    local_api_error: str = ""  # why the local API path was not taken
    upload_seconds: float = 0.0

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def attach_pdf_from_url(
    parent_key: str,
    url: str,
    *,
    allow_additional: bool = False,
    max_bytes: int = DEFAULT_MAX_BYTES,
    debug_bridge_endpoint: str = DEFAULT_DEBUG_BRIDGE_ENDPOINT,
    debug_bridge_token: str = "",
    local_api: bool = True,
) -> LinkPdfUrlResult:
    """Download a PDF from ``url`` and attach it to ``parent_key`` as a stored copy.

    Step 4 goes through Zotero's local API when it can write (Zotero 10, access granted) and the
    file is at most `link_pdf_local_api.LARGE_FILE_BYTES`: the downloaded file is uploaded as
    `link-pdf --file` does, and ZotMoov's auto-move relocates it. Larger files, or no local API,
    use debug-bridge's `importFromFile`; a large file goes to the local API only when debug-bridge
    never ran the script.

    1. URL policy (https, no userinfo); the host checks run per redirect hop inside fetch_pdf.
    2. Live, read-only pre-check of the parent's file attachments: refuse when it already has a
       PDF unless ``allow_additional``. This also makes a rerun after an unknown outcome safe.
    3. fetch_pdf into a fresh temporary directory (size cap, ``%PDF-`` check, SHA-256).
    4. Zotero.Attachments.importFromFile, which copies the file into Zotero's storage, then the
       same settle wait as find-pdf (a ZotMoov auto-move replaces the stored copy by a linked file).
    5. Re-hash the file at the final attachment's path and require the downloaded SHA-256.

    The temporary directory is always removed; nothing is written to output_root. A bridge
    timeout during the import gives outcome "unknown" and is never retried.
    """
    res = LinkPdfUrlResult(
        ok=False, key="", attachment_key="", path="", moved=False, warning="", error="",
        endpoint=debug_bridge_endpoint, outcome="error", parent_key=parent_key, source_url=url,
    )

    def finish(outcome: str, error: str, message: str) -> LinkPdfUrlResult:
        res.outcome, res.error, res.message = outcome, error, message
        return res

    def refuse(pdfs: list[dict[str, str]], downloaded: bool) -> LinkPdfUrlResult:
        res.existing_pdfs = pdfs
        return finish(
            "refused_existing_pdf",
            f"item {parent_key} already has a PDF attachment ({', '.join(a['key'] for a in pdfs)})",
            ("Nothing was attached." if downloaded else "Nothing was downloaded or attached.")
            + " Pass --allow-additional to attach another PDF anyway.",
        )

    try:
        check_url(url)
    except PdfFetchError as exc:
        return finish("error", str(exc), "Nothing was downloaded or attached.")

    existing = list_file_attachments(
        parent_key, debug_bridge_endpoint=debug_bridge_endpoint, debug_bridge_token=debug_bridge_token
    )
    if not existing.ok:
        return finish(
            "error", f"pre-check of the item's attachments failed: {existing.error}",
            "Nothing was downloaded or attached.",
        )
    if existing.pdfs and not allow_additional:
        return refuse(existing.pdfs, downloaded=False)

    staging = Path(tempfile.mkdtemp(prefix="zotero-pdf-text-"))
    try:
        try:
            fetched = fetch_pdf(url, staging, max_bytes, file_name=f"{_safe_name(parent_key)}.pdf")
        except PdfFetchError as exc:
            return finish("error", str(exc), "Nothing was attached.")
        res.final_url, res.content_type = fetched.final_url, fetched.content_type
        res.size, res.sha256 = fetched.size, fetched.sha256
        uploaded: LinkPdfResult | None = None
        result: JavaScriptResult | None = None
        if local_api:
            from . import link_pdf_local_api

            endpoint = zotero_local_api.endpoint_beside(debug_bridge_endpoint)
            if fetched.size > link_pdf_local_api.LARGE_FILE_BYTES:
                result = execute_javascript(
                    _import_file_js(parent_key, str(fetched.path), allow_additional),
                    endpoint=debug_bridge_endpoint, token=debug_bridge_token, timeout=FIND_PDF_TIMEOUT_SECONDS,
                )
                if not result.ok and not result.timed_out and _bridge_never_ran(result.error):
                    res.local_api_error = f"debug-bridge did not run ({result.error}); uploaded instead"
                    result = None
                else:
                    res.local_api_error = "file larger than ZotMoov's auto-move window allows; used debug-bridge"
            if result is None:
                # The parent's PDFs are checked again after the download, as debug-bridge's import does.
                attempt = link_pdf_local_api.link_via_local_api(
                    parent_key, str(fetched.path), endpoint, refuse_existing_pdf=not allow_additional,
                )
                if isinstance(attempt, str):
                    res.local_api_error = attempt
                else:
                    uploaded = attempt
        if uploaded is None and result is None:
            result = execute_javascript(
                _import_file_js(parent_key, str(fetched.path), allow_additional),
                endpoint=debug_bridge_endpoint, token=debug_bridge_token, timeout=FIND_PDF_TIMEOUT_SECONDS,
            )
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        if staging.exists():
            res.warning = f"the temporary download folder could not be removed: {staging}"

    if uploaded is not None:
        if uploaded.outcome == "refused_existing_pdf":
            res.via = "local_api"
            return refuse(uploaded.existing_pdfs, downloaded=True)
        return _finish_uploaded(res, uploaded, fetched.sha256, finish)
    assert result is not None
    res.via = "debug_bridge"
    if result.timed_out:
        return finish(
            "unknown", result.error,
            "Zotero may have attached the file after all. Do not rerun link-pdf, which could attach a "
            f"second copy; check the item in Zotero (or run check-pdf --key {parent_key}) first.",
        )
    payload = result.result
    if not result.ok or not isinstance(payload, dict):
        return finish("error", result.error or "unexpected response from debug-bridge", "")
    if payload.get("refused"):
        return refuse(_attachment_entries(payload.get("attachments") or []), downloaded=True)
    if not payload.get("found"):
        return finish("error", str(payload.get("error") or "unexpected response from debug-bridge"), "")

    settled = _parse_settled(payload)
    res.attachments = settled.attachments
    if not settled.settled:
        res.ok = True
        return finish(
            "unsettled", "",
            f"Zotero stored the file (initial attachment {settled.original_key}), but the item's "
            "attachments had not settled by the end of the wait -- ZotMoov's auto-move may still be "
            "running, so 'attachments' is only the last observed state and its keys may be stale. "
            "Do not rerun link-pdf, which could attach a second copy; check the item in Zotero "
            f"(or run check-pdf --key {parent_key}) after a moment.",
        )

    res.key = res.attachment_key = settled.final_key
    res.path, res.moved, res.link_mode = settled.path, settled.moved, settled.link_mode
    verified, verify_error = _verify_hash(settled.path, fetched.sha256)
    res.ok = res.verified_hash = verified
    if not verified:
        return finish(
            "attached", verify_error,
            f"{verify_error} The attachment exists in Zotero ({settled.final_key}); check it there "
            "and do not rerun link-pdf, which would attach a second copy.",
        )
    return finish("attached", "", _moved_message(settled))


def _finish_uploaded(
    res: LinkPdfUrlResult, uploaded: LinkPdfResult, sha256: str, finish: Any
) -> LinkPdfUrlResult:
    """Fill a `link-pdf --url` result from the local API upload of the downloaded file."""
    res.via, res.upload_seconds = "local_api", uploaded.upload_seconds
    res.warning = " ".join(filter(None, [res.warning, uploaded.warning]))
    if uploaded.outcome == "attached":
        res.key = res.attachment_key = uploaded.key
        res.path, res.moved, res.link_mode = uploaded.path, uploaded.moved, "linked_file"
        verified, verify_error = _verify_hash(uploaded.path, sha256)
        res.ok = res.verified_hash = verified
        if not verified:
            return finish(
                "attached", verify_error,
                f"{verify_error} The attachment exists in Zotero ({uploaded.key}); check it there "
                "and do not rerun link-pdf, which would attach a second copy.",
            )
        return finish("attached", "", uploaded.message)
    if uploaded.outcome == "unsettled":
        res.ok, res.attachment_key = True, uploaded.key  # the stored copy; `key` stays empty until final
        return finish("unsettled", "", uploaded.message)
    res.attachment_key = uploaded.key
    return finish(uploaded.outcome, uploaded.error, uploaded.message)


def _verify_hash(path: str, expected: str) -> tuple[bool, str]:
    if not path:
        return False, "Zotero reported no file path for the attachment, so its hash could not be checked."
    try:
        actual = sha256_file(Path(path))
    except OSError as exc:
        return False, f"could not read the attached file to check its hash: {exc}."
    if actual != expected:
        return False, "the attached file's SHA-256 does not match the downloaded file."
    return True, ""


def _safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", value)[:64] or "download"


def _import_file_js(parent_key: str, file_path: str, allow_additional: bool) -> str:
    # Zotero.Attachments.importFromFile({file, parentItemID, contentType, fileBaseName}) copies the
    # file into the attachment's storage directory (LINK_MODE_IMPORTED_FILE) and returns the new
    # item (chrome/content/zotero/xpcom/attachments.js, Zotero 9.0.6 and main). It does not rename
    # on its own, so the name follows Zotero's auto-rename setting the way importFromURL does.
    return f"""
var scriptStart = Date.now();
var item = await Zotero.Items.getByLibraryAndKeyAsync(Zotero.Libraries.userLibraryID, {json.dumps(parent_key)});
if (!item) {{
    return {{ error: 'item not found' }};
}}
var A = Zotero.Attachments;
if (typeof A.importFromFile !== 'function') {{
    return {{ error: 'Zotero.Attachments.importFromFile is not available' }};
}}
{_FILE_CHILDREN_JS}
var existing = await fileChildren();
var before = existing.map(function (a) {{ return a.id; }});
var pdfs = existing.filter(function (a) {{ return a.attachmentContentType === {json.dumps(PDF_CONTENT_TYPE)}; }});
if (pdfs.length && !{json.dumps(allow_additional)}) {{
    return {{
        refused: true,
        attachments: pdfs.map(function (a) {{
            return {{ key: a.key, linkMode: a.attachmentLinkMode, contentType: a.attachmentContentType }};
        }})
    }};
}}
var sourcePath = {json.dumps(file_path)};
if (!(await IOUtils.exists(sourcePath))) {{
    return {{ error: 'downloaded file is missing: ' + sourcePath }};
}}
var fileBaseName;
if (typeof A.shouldAutoRenameFile === 'function' && typeof A.getFileBaseNameFromItem === 'function'
        && A.shouldAutoRenameFile(false, item.libraryID)) {{
    fileBaseName = A.getFileBaseNameFromItem(item) || undefined;
}}
var attachment = await A.importFromFile({{
    file: sourcePath,
    parentItemID: item.id,
    contentType: {json.dumps(PDF_CONTENT_TYPE)},
    fileBaseName: fileBaseName
}});
if (!attachment) {{
    return {{ error: 'importFromFile returned no attachment' }};
}}
{_SETTLE_JS}
"""


def _fetch_doi_metadata(doi: str) -> dict[str, object]:
    """Fetch DOI metadata from CrossRef (journals) or DataCite (arXiv, Zenodo, etc.)."""
    crossref_url = f"https://api.crossref.org/works/{doi}"
    try:
        req = urllib.request.Request(
            crossref_url,
            headers={"User-Agent": "zotero-pdf-text/1.0"},
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8"))
        return {"source": "crossref", "data": data["message"]}
    except Exception:
        pass

    datacite_url = f"https://api.datacite.org/dois/{doi}"
    req = urllib.request.Request(
        datacite_url,
        headers={"User-Agent": "zotero-pdf-text/1.0"},
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.loads(r.read().decode("utf-8"))
    return {"source": "datacite", "data": data["data"]["attributes"]}


_HTML_TAG_RE = re.compile(r"<[^>]+>")


class _ZoteroCreator(TypedDict):
    firstName: str
    lastName: str
    creatorType: str


class _ZoteroConnectorItem(TypedDict):
    itemType: str
    title: str
    DOI: str
    url: str
    date: str
    abstractNote: str
    publicationTitle: str
    volume: str
    issue: str
    pages: str
    publisher: str
    creators: list[_ZoteroCreator]
    tags: list[object]
    relations: dict[str, object]


def _doi_meta_to_zotero(meta: dict[str, object], doi: str) -> _ZoteroConnectorItem:
    """Convert CrossRef or DataCite metadata dict to a Zotero connector item JSON."""
    source: str = meta["source"]  # type: ignore[assignment]
    d: dict[str, object] = meta["data"]  # type: ignore[assignment]

    if source == "crossref":
        _type_map = {
            "journal-article": "journalArticle",
            "proceedings-article": "conferencePaper",
            "book-chapter": "bookSection",
            "book": "book",
            "dataset": "dataset",
            "posted-content": "preprint",
        }
        item_type = _type_map.get(str(d.get("type", "")), "journalArticle")
        creators: list[_ZoteroCreator] = [
            {
                "firstName": str(a.get("given", "")),
                "lastName": str(a.get("family", "")),
                "creatorType": "author",
            }
            for a in cast(list[dict[str, Any]], d.get("author") or [])
        ]
        titles: list = d.get("title") or [""]  # type: ignore[assignment]
        title = str(titles[0]) if titles else ""
        date_parts = (cast(dict[str, Any], d.get("published") or {}).get("date-parts") or [[""]])[0]
        year = str(date_parts[0]) if date_parts else ""
        abstract = _HTML_TAG_RE.sub("", str(d.get("abstract") or ""))
        containers: list = d.get("container-title") or [""]  # type: ignore[assignment]
        pub_title = str(containers[0]) if containers else ""
        volume = str(d.get("volume") or "")
        issue = str(d.get("issue") or "")
        pages = str(d.get("page") or "")
        publisher_raw = d.get("publisher")
        publisher = str(publisher_raw) if publisher_raw else ""
    else:  # datacite
        types: dict = d.get("types") or {}  # type: ignore[assignment]
        resource_type = str(types.get("resourceTypeGeneral", ""))
        _dc_type_map = {"Preprint": "preprint", "JournalArticle": "journalArticle", "Dataset": "dataset"}
        item_type = _dc_type_map.get(resource_type, "journalArticle")
        creators = [
            {
                "firstName": str(a.get("givenName", "")),
                "lastName": str(a.get("familyName", "")),
                "creatorType": "author",
            }
            for a in cast(list[dict[str, Any]], d.get("creators") or [])
        ]
        dc_titles: list = d.get("titles") or [{}]  # type: ignore[assignment]
        title = str((dc_titles[0] if dc_titles else {}).get("title", ""))
        year = str(d.get("publicationYear") or "")
        descs: list = d.get("descriptions") or []  # type: ignore[assignment]
        abstract_raw = next(
            (str(desc.get("description", "")) for desc in descs if desc.get("descriptionType") == "Abstract"),
            "",
        )
        abstract = _HTML_TAG_RE.sub("", abstract_raw)
        pub_title = ""
        volume = ""
        issue = ""
        pages = ""
        pub_raw = d.get("publisher")
        publisher = str(pub_raw.get("name", "")) if isinstance(pub_raw, dict) else str(pub_raw or "")

    return {
        "itemType": item_type,
        "title": title,
        "DOI": doi,
        "url": f"https://doi.org/{doi}",
        "date": year,
        "abstractNote": abstract,
        "publicationTitle": pub_title,
        "volume": volume,
        "issue": issue,
        "pages": pages,
        "publisher": publisher,
        "creators": creators,
        "tags": [],
        "relations": {},
    }


def _json_rpc(
    endpoint: str,
    method: str,
    params: list[Any] | dict[str, Any],
    *,
    max_response_bytes: int | None = None,
) -> Any:
    payload = json.dumps({"jsonrpc": "2.0", "method": method, "params": params, "id": 1}).encode("utf-8")
    request = urllib.request.Request(
        endpoint,
        data=payload,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = _read_bounded(response, max_response_bytes)
            data = json.loads(raw.decode("utf-8"))
    except urllib.error.URLError as exc:
        raise RuntimeError(
            "Could not reach Better BibTeX JSON-RPC. Ensure Zotero is running and Better BibTeX is installed."
        ) from exc
    if "error" in data:
        message = data["error"].get("message", data["error"]) if isinstance(data["error"], dict) else data["error"]
        raise RuntimeError(f"Better BibTeX JSON-RPC error: {message}")
    return data.get("result")


def _read_bounded(response: Any, max_response_bytes: int | None) -> bytes:
    """Read a response body, refusing to buffer more than max_response_bytes into memory."""
    if max_response_bytes is None:
        return response.read()
    body = response.read(max_response_bytes + 1)
    if len(body) > max_response_bytes:
        raise RuntimeError("Better BibTeX response exceeds the allowed size limit.")
    return body


def _clean_citation_keys(citation_keys: list[str]) -> list[str]:
    keys: list[str] = []
    seen: set[str] = set()
    for raw in citation_keys:
        for key in re.split(r"[\s,;]+", raw or ""):
            key = key.strip()
            if not key or key in seen:
                continue
            keys.append(key)
            seen.add(key)
    return keys


def _bibtex_keys(text: str) -> set[str]:
    return {
        match.group(1).strip()
        for match in re.finditer(r"@\w+\s*\{\s*([^,\s]+)\s*,", text or "", flags=re.MULTILINE)
    }
