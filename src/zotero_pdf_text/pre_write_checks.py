"""Read-only checks that gate a Zotero write (duplicate DOI, existing PDF).

A wrong "nothing there" from one of these can cause a duplicate item or a second PDF copy, so the
answer must come from a source that sees recent commits, and an unanswered check must never look
like an empty one:

1. Live, through Zotero's local API (`zotero_local_api`; off unless the user enabled it), on the
   same host and port as the debug-bridge endpoint.
2. Live, through debug-bridge (`Zotero.DB.queryAsync`: sees the WAL; the script waits for any open
   Zotero write transaction first).
3. Otherwise a hash-verified copy of `zotero.sqlite` (`zotero_db.snapshot_for_reading`), reported
   with ``live: False`` so the caller can say so.
4. Otherwise `PreWriteCheckUnavailable`: fail closed, never report "no duplicate"/"no PDF".

Whenever a later source answered, the result says why each earlier one did not:
``local_api_error`` and, when not live, ``bridge_error``. A write landing between the check and
the import is still a race on every path.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from . import zotero_local_api
from .bibtex import (
    DEFAULT_DEBUG_BRIDGE_ENDPOINT,
    query_doi_rows_live,
    query_pdf_attachment_rows_live,
)
from .identity import normalize_doi
from .zotero_db import (
    SnapshotUnsafeError,
    SnapshotUnstableError,
    check_pdf_attachment,
    find_item_by_doi,
    match_doi_rows,
    pdf_attachment_result,
)

SOURCE_LOCAL_API = "local_api"
SOURCE_DEBUG_BRIDGE = "debug_bridge"
SOURCE_DB_COPY = "zotero_db_copy"


class PreWriteCheckUnavailable(RuntimeError):
    """No live source and no verified copy of the database could answer the check."""


def _copy_failure(local_api_error: str, bridge_error: str, exc: Exception) -> PreWriteCheckUnavailable:
    return PreWriteCheckUnavailable(
        f"local API unavailable ({local_api_error}), debug-bridge unavailable ({bridge_error}) "
        f"and no consistent copy of zotero.sqlite could be read ({exc})"
    )


def check_doi_duplicate(
    doi: str,
    zotero_sqlite: Path,
    *,
    debug_bridge_endpoint: str = DEFAULT_DEBUG_BRIDGE_ENDPOINT,
    debug_bridge_token: str = "",
    local_api_endpoint: str | None = None,
) -> dict[str, object]:
    """Find an existing item with this DOI: ``{"key", "source", "live"[, ...errors]}``.

    ``key`` is None only when the DOI was really checked and is absent.
    """
    try:
        if not doi.isascii():
            # Checked before normalize_doi, whose casefold can turn a character such as "ß" into
            # ASCII ("ss") that Zotero's search would not match against the stored original.
            raise zotero_local_api.LocalApiUnavailable(
                "a non-ASCII DOI cannot be searched reliably through Zotero's quicksearch"
            )
        endpoint = local_api_endpoint or zotero_local_api.endpoint_beside(debug_bridge_endpoint)
        rows = zotero_local_api.doi_rows(normalize_doi(doi), endpoint)
    except zotero_local_api.LocalApiUnavailable as exc:
        local_api_error = str(exc)
    else:
        return {"key": match_doi_rows(rows, doi), "source": SOURCE_LOCAL_API, "live": True}
    live = query_doi_rows_live(debug_bridge_endpoint=debug_bridge_endpoint, debug_bridge_token=debug_bridge_token)
    if live.ok:
        return {
            "key": match_doi_rows(live.rows, doi), "source": SOURCE_DEBUG_BRIDGE, "live": True,
            "local_api_error": local_api_error,
        }
    try:
        key = find_item_by_doi(doi, zotero_sqlite)
    except (SnapshotUnstableError, SnapshotUnsafeError, sqlite3.Error, OSError) as exc:
        raise _copy_failure(local_api_error, live.error, exc) from exc
    return {
        "key": key, "source": SOURCE_DB_COPY, "live": False,
        "local_api_error": local_api_error, "bridge_error": live.error,
    }


def check_existing_pdf(
    parent_key: str,
    zotero_sqlite: Path,
    *,
    debug_bridge_endpoint: str = DEFAULT_DEBUG_BRIDGE_ENDPOINT,
    debug_bridge_token: str = "",
    local_api_endpoint: str | None = None,
) -> dict[str, object]:
    """PDF attachments of an item, in the `check_pdf_attachment` shape plus ``source``/``live``.

    ``local_api_error`` is added when a later source answered, ``bridge_error`` only when a
    verified copy did.
    """
    try:
        endpoint = local_api_endpoint or zotero_local_api.endpoint_beside(debug_bridge_endpoint)
        rows = zotero_local_api.pdf_attachment_rows(parent_key, endpoint)
    except zotero_local_api.LocalApiUnavailable as exc:
        local_api_error = str(exc)
    else:
        return {**pdf_attachment_result(parent_key, rows), "source": SOURCE_LOCAL_API, "live": True}
    live = query_pdf_attachment_rows_live(
        parent_key, debug_bridge_endpoint=debug_bridge_endpoint, debug_bridge_token=debug_bridge_token
    )
    if live.ok:
        return {
            **pdf_attachment_result(parent_key, live.rows), "source": SOURCE_DEBUG_BRIDGE, "live": True,
            "local_api_error": local_api_error,
        }
    try:
        copy_result = check_pdf_attachment(parent_key, zotero_sqlite)
    except (SnapshotUnstableError, SnapshotUnsafeError, sqlite3.Error, OSError) as exc:
        raise _copy_failure(local_api_error, live.error, exc) from exc
    return {
        **copy_result, "source": SOURCE_DB_COPY, "live": False,
        "local_api_error": local_api_error, "bridge_error": live.error,
    }
