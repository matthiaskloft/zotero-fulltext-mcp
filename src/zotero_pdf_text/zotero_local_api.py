"""Read-only client for Zotero's local API (`http://127.0.0.1:23119/api/`).

The local API has served reads since Zotero 7.0; Zotero 10 adds writes, which need a key and are
not implemented here (see docs/zotero-local-api-spike.md). It is off until the user enables
"Allow other applications on this computer to communicate with Zotero" in Zotero's settings.

Every failure to get a trustworthy answer raises `LocalApiUnavailable`, so callers can fall back
to debug-bridge or a copy of the database. A read must never turn "could not tell" into "nothing
there": a wrong empty answer is what lets a duplicate item or a second PDF be written.

Behaviour cited below is from Zotero's `chrome/content/zotero/xpcom/server/server_localAPI.js`
(tags 7.0, 9.0.6 and 10.0.8) and `xpcom/data/item.js` (`toJSON`, tag 10.0.8).
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from email.message import Message
from typing import Any

DEFAULT_LOCAL_API_ENDPOINT = "http://127.0.0.1:23119/api"


def endpoint_beside(debug_bridge_endpoint: str) -> str:
    """The local API of the Zotero that `debug_bridge_endpoint` points at (same scheme, host, port).

    Keeps both live sources on one Zotero when a non-default bridge endpoint is configured.
    """
    parts = urllib.parse.urlsplit(debug_bridge_endpoint)
    if not parts.scheme or not parts.netloc:
        return DEFAULT_LOCAL_API_ENDPOINT
    return f"{parts.scheme}://{parts.netloc}/api"
LOCAL_API_TIMEOUT_SECONDS = 10
_API_VERSION = "3"
_ENABLE_HINT = (
    "enable it in Zotero under Settings > Advanced > "
    "'Allow other applications on this computer to communicate with Zotero'"
)
# Zotero's quicksearch splits its input on whitespace and treats double quotes as phrase markers,
# and SQLite's LIKE folds case for ASCII only. A DOI containing any of these cannot be trusted to
# find every stored spelling of itself, so it is refused rather than searched.
_UNSAFE_QUERY_CHARS = frozenset('"')


class LocalApiUnavailable(RuntimeError):
    """The local API gave no trustworthy answer (off, unreachable, unexpected response)."""


class LocalApiItemNotFound(LocalApiUnavailable):
    """The API answered, and the requested item does not exist in the library."""


class LocalApiNotRunning(LocalApiUnavailable):
    """The connection was refused: Zotero is not running."""


class LocalApiDisabled(LocalApiUnavailable):
    """Zotero answered HTTP 403: its local API is turned off."""


class LocalApiResponseTooLarge(LocalApiUnavailable):
    """The answer is larger than the caller's limit."""


@dataclass(frozen=True)
class LocalApiCapabilities:
    """What one `GET /api/` says about the running Zotero.

    ``enabled`` is None when Zotero did not answer at all. ``writes_supported`` reflects the
    `Zotero-Server-ID` header, which Zotero sends from 10.0 on, the release that added writes.
    """

    endpoint: str
    reachable: bool
    enabled: bool | None
    zotero_version: str | None
    api_version: str | None
    server_id: str | None
    writes_supported: bool
    error: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: urllib would resend the request's headers (the write key, the
    debug-bridge token) to the new location. The 3xx answer is raised as `HTTPError` instead."""

    def redirect_request(
        self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Message, newurl: str
    ) -> urllib.request.Request | None:
        return None


# Requests to the local Zotero (local API, debug-bridge, Better BibTeX, connector) carry the write
# key, the debug-bridge token, scripts and PDF bytes, so they never go through a proxy, not even
# one named by HTTP_PROXY or the system settings, and never follow a redirect.
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _RefuseRedirects())


def open_local(request: urllib.request.Request | str, timeout: float) -> Any:
    """Open ``request`` directly, ignoring proxy settings and refusing redirects (a 3xx answer
    raises `urllib.error.HTTPError`). Otherwise raises what `urllib.request.urlopen` does."""
    return _LOCAL_OPENER.open(request, timeout=timeout)


def is_loopback_endpoint(endpoint: str) -> bool:
    """True when ``endpoint``'s host is ``localhost`` or a loopback IP literal (no DNS lookup).

    An IPv4-mapped IPv6 literal counts when the IPv4 address is loopback (``::ffff:127.0.0.1``).
    Not loopback: other names under ``.localhost``, which
    resolvers should but need not answer with a loopback address (RFC 6761), so they may reach
    another host; ``0.0.0.0``, the unspecified address, not a loopback one; and spellings
    ``ipaddress`` does not parse as an IP literal (``localhost.``, ``127.1``, ``127.0.0.1.``), which a
    resolver may look up as names. The answer also decides where the local API write key may be sent.
    """
    try:
        host = urllib.parse.urlsplit(endpoint).hostname or ""
    except ValueError:
        return False
    if host.lower() == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped.is_loopback
    return address.is_loopback


# Zotero.Utilities.allowedKeyChars (zotero/utilities); isValidObjectKey takes exactly eight of them.
ITEM_KEY_CHARS = "23456789ABCDEFGHIJKLMNPQRSTUVWXYZ"
_ITEM_KEY = re.compile(f"[{ITEM_KEY_CHARS}]{{8}}")


def is_item_key(key: object) -> bool:
    """Whether ``key`` has the shape of a Zotero item key."""
    return isinstance(key, str) and _ITEM_KEY.fullmatch(key) is not None


def quoted_key(key: str) -> str:
    """An item key as one URL path segment.

    Anything that is not a Zotero item key (``..``, an empty string, a path) raises
    `LocalApiItemNotFound` before a request is built: no item can have it.
    """
    if not is_item_key(key):
        raise LocalApiItemNotFound(f"{key!r} is not a Zotero item key (eight characters from {ITEM_KEY_CHARS})")
    return urllib.parse.quote(key, safe="")


def _url(endpoint: str, path: str, params: Mapping[str, str] | None = None) -> str:
    url = endpoint.rstrip("/") + "/" + path.lstrip("/")
    if params:
        url += "?" + urllib.parse.urlencode(params)
    return url


def _request(url: str, timeout: float) -> tuple[int, Message, bytes]:
    request = urllib.request.Request(
        url, headers={"Accept": "application/json", "Zotero-API-Version": _API_VERSION}, method="GET"
    )
    try:
        with open_local(request, timeout) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as exc:
        body = exc.read() if exc.fp else b""
        return exc.code, exc.headers, body
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        raise LocalApiUnavailable(f"Zotero's local API is unreachable ({reason})") from exc


def _get_json(endpoint: str, path: str, params: Mapping[str, str] | None, timeout: float) -> Any:
    status, headers, body = _request(_url(endpoint, path, params), timeout)
    if status == 403:
        raise LocalApiUnavailable(f"Zotero's local API is disabled; {_ENABLE_HINT}")
    if status == 404:
        raise LocalApiItemNotFound(f"not found: {path}")
    if status != 200:
        text = " ".join(body.decode("utf-8", errors="replace").split())[:200]
        raise LocalApiUnavailable(f"Zotero's local API answered HTTP {status} for {path}: {text}")
    try:
        data = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LocalApiUnavailable(f"Zotero's local API sent invalid JSON for {path}") from exc
    if isinstance(data, list):
        # The local API returns every result unless `limit` is sent, and reports the full count in
        # Total-Results. A mismatch means a partial answer, which must not pass for a complete one.
        total = headers.get("Total-Results")
        if total is None or not total.isdigit() or int(total) != len(data):
            raise LocalApiUnavailable(
                f"Zotero's local API returned {len(data)} results for {path} but Total-Results={total!r}"
            )
    return data


def probe(endpoint: str = DEFAULT_LOCAL_API_ENDPOINT, *, timeout: float = 5) -> LocalApiCapabilities:
    """Ask the running Zotero what it is, with one `GET /api/`. Never raises.

    Every local API response carries `X-Zotero-Version`, even the 403 sent while the API is
    disabled, so the version is known whenever Zotero answers.
    """

    def result(**fields: object) -> LocalApiCapabilities:
        base: dict[str, Any] = {
            "endpoint": endpoint, "reachable": False, "enabled": None, "zotero_version": None,
            "api_version": None, "server_id": None, "writes_supported": False, "error": "",
        }
        base.update(fields)
        return LocalApiCapabilities(**base)

    try:
        status, headers, _ = _request(_url(endpoint, ""), timeout)
    except LocalApiUnavailable as exc:
        return result(error=str(exc))
    version = headers.get("X-Zotero-Version") or None
    if status == 403:
        return result(
            reachable=True, enabled=False, zotero_version=version,
            error=f"Zotero's local API is disabled; {_ENABLE_HINT}",
        )
    if status != 200:
        return result(reachable=True, zotero_version=version, error=f"GET /api/ answered HTTP {status}")
    server_id = headers.get("Zotero-Server-ID") or None
    return result(
        reachable=True, enabled=True, zotero_version=version,
        api_version=headers.get("Zotero-API-Version") or None,
        server_id=server_id, writes_supported=bool(server_id),
    )


def biblatex_entries(
    keys: list[str],
    endpoint: str = DEFAULT_LOCAL_API_ENDPOINT,
    *,
    max_response_bytes: int,
    timeout: float = 30,
) -> dict[str, str]:
    """Zotero's own BibLaTeX export per item key, from one request to the user's own library.

    A key Zotero does not return is absent from the result; a returned item without an export maps
    to "". Raises `LocalApiNotRunning`, `LocalApiDisabled`, `LocalApiResponseTooLarge`, and
    `LocalApiUnavailable` for every other failure, an incomplete list included.
    """
    params = {"itemKey": ",".join(keys), "format": "json", "include": "biblatex"}
    request = urllib.request.Request(
        _url(endpoint, "users/0/items", params),
        headers={"Accept": "application/json", "Zotero-API-Version": _API_VERSION},
        method="GET",
    )
    try:
        with open_local(request, timeout) as response:
            status, headers, body = response.status, response.headers, response.read(max_response_bytes + 1)
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            raise LocalApiDisabled(f"Zotero's local API is disabled; {_ENABLE_HINT}") from exc
        raise LocalApiUnavailable(f"Zotero's local API answered HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as exc:
        if isinstance(getattr(exc, "reason", exc), ConnectionRefusedError):
            raise LocalApiNotRunning("Zotero's local API refused the connection") from exc
        raise LocalApiUnavailable("Zotero's local API gave no answer") from exc
    if status != 200:
        raise LocalApiUnavailable(f"Zotero's local API answered HTTP {status}")
    if len(body) > max_response_bytes:
        raise LocalApiResponseTooLarge("Zotero's local API answer exceeds the size limit")
    try:
        data = json.loads(body.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise LocalApiUnavailable("Zotero's local API sent invalid JSON") from exc
    # With include=biblatex an item may come without its data object, so the top-level key counts.
    if not isinstance(data, list) or not all(isinstance(i, dict) and isinstance(i.get("key"), str) for i in data):
        raise LocalApiUnavailable("Zotero's local API returned no list of items with keys")
    total = headers.get("Total-Results")
    if total is None or not total.isdigit() or int(total) != len(data):
        raise LocalApiUnavailable("Zotero's local API returned an incomplete list")
    return {i["key"]: i["biblatex"] if isinstance(i.get("biblatex"), str) else "" for i in data}


def _item_data(entry: object) -> dict[str, Any]:
    data = entry.get("data") if isinstance(entry, dict) else None
    if not isinstance(data, dict) or not isinstance(data.get("key"), str):
        raise LocalApiUnavailable("Zotero's local API returned an item without data or key")
    return data


def _libraries(endpoint: str, timeout: float) -> list[str]:
    """The user library and every group library, as API path prefixes."""
    groups = _get_json(endpoint, "users/0/groups", None, timeout)
    if not isinstance(groups, list):
        raise LocalApiUnavailable("Zotero's local API returned no list of groups")
    libraries = ["users/0"]
    for group in groups:
        group_id = group.get("id") if isinstance(group, dict) else None
        if not isinstance(group_id, int) or isinstance(group_id, bool):
            raise LocalApiUnavailable("Zotero's local API returned a group without an id")
        libraries.append(f"groups/{group_id}")
    return libraries


def _child_attachments(parent_key: str, endpoint: str, library: str, timeout: float) -> list[dict[str, Any]]:
    """Direct attachment children of `parent_key` in `library`, trashed ones included.

    `items/<key>/children` searches for the key and drops the parent, so a missing parent gives
    200 with an empty list, not 404. The parent is therefore fetched first; a missing one raises
    `LocalApiItemNotFound`. `includeTrashed=1` is always sent: without it the search also drops
    the children of a trashed parent, which are not trashed themselves. Each child carries
    `deleted: true` only when it is in the trash itself.
    """
    quoted = quoted_key(parent_key)
    _item_data(_get_json(endpoint, f"{library}/items/{quoted}", None, timeout))
    entries = _get_json(endpoint, f"{library}/items/{quoted}/children", {"includeTrashed": "1"}, timeout)
    if not isinstance(entries, list):
        raise LocalApiUnavailable("Zotero's local API returned no list of children")
    children = [_item_data(entry) for entry in entries]
    # The search behind /children also returns grandchildren (annotations, a note's embedded
    # images); keep the item's own attachments only.
    return [c for c in children if c.get("itemType") == "attachment" and c.get("parentItem") == parent_key]


def _stored_path(data: Mapping[str, Any]) -> str:
    """The attachment's path as `itemAttachments.path` stores it.

    The API sends `path` for linked files only and `filename` for stored files, whose database
    path is `storage:<filename>`. Linked URLs have neither.
    """
    if data.get("linkMode") == "linked_file":
        return str(data.get("path") or "")
    filename = data.get("filename")
    return f"storage:{filename}" if filename else ""


def list_file_attachments(
    parent_key: str, endpoint: str = DEFAULT_LOCAL_API_ENDPOINT, *, timeout: float = LOCAL_API_TIMEOUT_SECONDS
) -> list[dict[str, str]]:
    """The parent's file attachments (every link mode but `linked_url`), not counting trashed ones.

    Matches debug-bridge's `item.getAttachments()` filtered by `isFileAttachment()`, in the user
    library as debug-bridge reads it. Each entry has `key`, `link_mode` and `content_type`. Raises
    `LocalApiItemNotFound` for an unknown parent.
    """
    children = _child_attachments(parent_key, endpoint, "users/0", timeout)
    return [
        {
            "key": c["key"],
            "link_mode": str(c.get("linkMode") or ""),
            "content_type": str(c.get("contentType") or ""),
        }
        for c in children
        if c.get("linkMode") != "linked_url" and not c.get("deleted")
    ]


def pdf_attachment_rows(
    parent_key: str, endpoint: str = DEFAULT_LOCAL_API_ENDPOINT, *, timeout: float = LOCAL_API_TIMEOUT_SECONDS
) -> list[dict[str, object]]:
    """`PDF_ATTACHMENTS_SQL` rows (`attachment_key`, `path`, `content_type`) read from the local API.

    Same rule as the SQL: content type `application/pdf` or a stored path ending in `.pdf`,
    trashed attachments included. Like the SQL, which matches the key in every library, the
    children of every library's item with this key are collected; a key found nowhere gives no rows.
    """
    children: list[dict[str, Any]] = []
    for library in _libraries(endpoint, timeout):
        try:
            children.extend(_child_attachments(parent_key, endpoint, library, timeout))
        except LocalApiItemNotFound:
            continue
    rows: list[dict[str, object]] = []
    for c in children:
        path = _stored_path(c)
        content_type = str(c.get("contentType") or "")
        if content_type.lower() == "application/pdf" or path.lower().endswith(".pdf"):
            rows.append({"attachment_key": c["key"], "path": path, "content_type": content_type})
    return rows


def doi_rows(
    doi: str, endpoint: str = DEFAULT_LOCAL_API_ENDPOINT, *, timeout: float = LOCAL_API_TIMEOUT_SECONDS
) -> list[dict[str, object]]:
    """Candidate `DOI_ROWS_SQL` rows (`key`, `doi_value`) for one DOI, from every library.

    Quicksearch (`q`, `qmode=everything`) narrows the items; the caller must still compare DOIs
    exactly (`zotero_db.match_doi_rows`), since the search matches substrings and full text.
    Trashed items are left out, as in the SQL. `doi` must already be normalized (lower case, no
    `https://doi.org/` prefix), so that it is a substring of every stored spelling of it.
    Callers must refuse a non-ASCII DOI before normalizing it (casefold can make it ASCII). A
    stored DOI whose non-ASCII characters casefold to ASCII ("ß" to "ss") is still not found from
    the ASCII form; registered DOIs are ASCII in practice.
    """
    if not doi or not doi.isascii() or any(ch.isspace() or ch in _UNSAFE_QUERY_CHARS for ch in doi):
        raise LocalApiUnavailable("this DOI cannot be searched reliably through Zotero's quicksearch")
    libraries = _libraries(endpoint, timeout)
    rows: list[dict[str, object]] = []
    for library in libraries:
        entries = _get_json(endpoint, f"{library}/items", {"q": doi, "qmode": "everything"}, timeout)
        if not isinstance(entries, list):
            raise LocalApiUnavailable(f"Zotero's local API returned no list of items for {library}")
        for entry in entries:
            data = _item_data(entry)
            value = data.get("DOI")
            if isinstance(value, str) and value:
                rows.append({"key": data["key"], "doi_value": value})
    return rows
