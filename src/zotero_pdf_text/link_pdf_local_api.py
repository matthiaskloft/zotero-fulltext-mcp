"""`link-pdf --file` through Zotero's local API: upload a stored copy, let ZotMoov move it.

The debug-bridge path links the file and calls ZotMoov's `move()` directly. The local API can
call no plugin, so this path relies on ZotMoov's auto-move instead (measured in
docs/zotero-local-api-spike.md, "Stored-file upload and ZotMoov"): ZotMoov queues a new
attachment on its "add" event and moves it once its timer fires, and every "modify" event
restarts the timer. The attachment is created and its file uploaded back to back, with the
MD5 computed beforehand, so the upload's final "modify" lands inside ZotMoov's delay (default
5 s). Zotero answers nothing else while it receives the bytes (about 0.16 s per MB measured), so
a large file can outlast the delay; `bibtex.link_local_pdf` sends files above
`LARGE_FILE_BYTES` to debug-bridge first.

Outcomes, in `link-pdf --url`'s words: ``attached`` (a new linked file whose content has the
uploaded file's MD5 replaced the stored copy; its key is final, its path absolute), ``unsettled`` (the stored copy was still there when the wait ended; ZotMoov
may move it later, so the key can change), ``unknown`` (a write got no answer: check Zotero,
never rerun) and ``error`` (nothing attached). The source file is copied, never removed.
"""

from __future__ import annotations

import hashlib
import os
import time
import urllib.parse
import urllib.request
from pathlib import Path
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from . import zotero_local_api
from .zotero_local_api_write import UNKNOWN, LocalApiWriteError, LocalApiWriter

if TYPE_CHECKING:
    from .bibtex import LinkPdfResult

# ZotMoov's default auto_process_delay is 5 s; its move then takes about a second.
SETTLE_SECONDS = 15.0
# Uploads above this size prefer debug-bridge when it answers. Measured on 10.0.8: Zotero takes
# about 0.16 s per MB to receive the bytes and serves no other request meanwhile, so a file of
# about 30 MB already outlasts ZotMoov's default 5 s delay and stays unmoved. 15 MB leaves a 2x margin.
LARGE_FILE_BYTES = 15 * 1024 * 1024
POLL_SECONDS = 0.5
PDF_CONTENT_TYPE = "application/pdf"


def link_via_local_api(
    parent_key: str, file_path: str, endpoint: str, *, settle_seconds: float | None = None,
    poll_seconds: float | None = None, refuse_existing_pdf: bool = False,
) -> LinkPdfResult | str:
    """Attach ``file_path`` to ``parent_key``, or say why the local API cannot (nothing written).

    A string return means: use debug-bridge. Once this function has sent a write, it returns a
    result and never hands over. With ``refuse_existing_pdf`` a parent that already has a PDF gets
    outcome ``refused_existing_pdf`` (nothing written), as debug-bridge's import refuses it.
    """
    from .bibtex import LinkPdfResult

    settle = SETTLE_SECONDS if settle_seconds is None else settle_seconds
    poll = POLL_SECONDS if poll_seconds is None else poll_seconds

    try:
        writer = LocalApiWriter.connect(endpoint)
    except LocalApiWriteError as exc:
        return str(exc)

    def result(outcome: str, *, ok: bool, key: str = "", path: str = "", moved: bool = False,
               warning: str = "", error: str = "", message: str = "") -> LinkPdfResult:
        return LinkPdfResult(
            ok=ok, key=key, attachment_key=key, path=path, moved=moved, warning=warning, error=error,
            endpoint=endpoint, outcome=outcome, via="local_api", message=message,
            upload_seconds=round(upload_seconds, 3),
        )

    upload_seconds = 0.0
    source = Path(file_path)
    if not source.is_file():
        return result("error", ok=False, error=f"source file does not exist: {file_path}")
    try:
        parent = _get(endpoint, f"users/0/items/{zotero_local_api.quoted_key(parent_key)}")
        existing = zotero_local_api.list_file_attachments(parent_key, endpoint)
    except zotero_local_api.LocalApiItemNotFound:
        return result("error", ok=False, error="parent item not found")
    except zotero_local_api.LocalApiUnavailable as exc:
        return str(exc)
    if parent.get("itemType") in {"attachment", "note", "annotation"}:
        return result("error", ok=False, error=f"{parent_key} is a {parent.get('itemType')}, not a parent item")
    before = {c["key"] for c in existing}
    pdfs = [c for c in existing if c["content_type"] == PDF_CONTENT_TYPE]
    if refuse_existing_pdf and pdfs:
        refused = result("refused_existing_pdf", ok=False, message="Nothing was attached.",
                         error=f"item {parent_key} already has a PDF attachment")
        refused.existing_pdfs = pdfs
        return refused

    data = source.read_bytes()
    md5 = hashlib.md5(data).hexdigest()  # noqa: S324 -- Zotero's upload protocol identifies files by MD5
    mtime_ms = int(source.stat().st_mtime * 1000)

    started = time.monotonic()
    try:
        [created] = writer.create_items([{
            "itemType": "attachment", "parentItem": parent_key, "linkMode": "imported_file",
            "contentType": PDF_CONTENT_TYPE,
        }]).items
    except LocalApiWriteError as exc:
        if exc.outcome == UNKNOWN:
            return result("unknown", ok=False, error=str(exc), message=_check_zotero(parent_key))
        return result("error", ok=False, error=str(exc), message="Nothing was attached.")
    if created.status != "created":
        return result("error", ok=False, error=f"Zotero refused the attachment ({created.code}: {created.message})",
                      message="Nothing was attached.")
    attachment_key = created.key
    try:
        writer.upload_attachment_file(attachment_key, data, source.name, md5=md5, mtime_ms=mtime_ms,
                                      content_type=PDF_CONTENT_TYPE)
    except LocalApiWriteError as exc:
        if exc.outcome == UNKNOWN:
            return result("unknown", ok=False, key=attachment_key, error=str(exc), message=_check_zotero(parent_key))
        return _roll_back(writer, endpoint, attachment_key, exc, result)
    upload_seconds = time.monotonic() - started

    deadline = time.monotonic() + settle
    rejected: set[str] = set()  # new linked files that are not this upload (another attachment's move)
    while True:
        try:
            children = zotero_local_api.list_file_attachments(parent_key, endpoint)
        except zotero_local_api.LocalApiUnavailable:
            children = []  # a read can fail while ZotMoov swaps the attachment; try again
        stored_left = any(c["key"] == attachment_key for c in children)
        for candidate in [c["key"] for c in children
                          if c["key"] not in before | rejected and c["link_mode"] == "linked_file"]:
            path = _local_path(endpoint, candidate)
            if path is None:
                continue  # not readable yet; look again on the next round
            if _md5_of(path) != md5:
                rejected.add(candidate)
                continue
            warning = ""
            if stored_left:
                warning = (f"ZotMoov copied the file and kept the stored copy too ({attachment_key}); "
                           "its file behaviour is probably set to copy.")
            return result("attached", ok=True, key=candidate, path=path, moved=True, warning=warning,
                          message=f"Uploaded in {upload_seconds:.1f} s; ZotMoov moved it into its folder.")
        if time.monotonic() >= deadline:
            break
        time.sleep(poll)
    return result(
        "unsettled", ok=True, key=attachment_key, path="", moved=False,
        warning=(
            f"ZotMoov did not replace the uploaded copy within {settle:g} s, so the PDF is a stored "
            "copy in Zotero's storage folder. Until it is moved to the linked attachments folder it will not "
            "be converted or indexed. ZotMoov may still move it (then the key changes); check ZotMoov's "
            "auto-move setting, or use its 'Move to Attachment Folder' on the item."
        ),
        message=f"Do not rerun link-pdf, which would attach a second copy; check the item in Zotero "
                f"(or run check-pdf --key {parent_key}).",
    )


def _get(endpoint: str, path: str) -> dict[str, Any]:
    entry = zotero_local_api._get_json(endpoint, path, None, zotero_local_api.LOCAL_API_TIMEOUT_SECONDS)
    data = entry.get("data") if isinstance(entry, dict) else None
    if not isinstance(data, dict):
        raise zotero_local_api.LocalApiUnavailable(f"Zotero's local API returned no item data for {path}")
    return {**data, "version": entry.get("version", data.get("version"))}


def _local_path(endpoint: str, key: str) -> str | None:
    """The attachment's file on this machine, from `items/<key>/file/view/url` (a file:// URL)."""
    try:
        status, _, body = zotero_local_api._request(
            zotero_local_api._url(endpoint, f"users/0/items/{zotero_local_api.quoted_key(key)}/file/view/url"),
            zotero_local_api.LOCAL_API_TIMEOUT_SECONDS,
        )
    except zotero_local_api.LocalApiUnavailable:
        return None
    url = urllib.parse.urlsplit(body.decode("utf-8", errors="replace").strip())
    if status != 200 or url.scheme != "file":
        return None
    # A file on a network share (\\server\share) keeps its host in netloc. Built by hand because
    # url2pathname refuses a non-local host on POSIX from Python 3.14.
    if url.netloc and url.netloc != "localhost":
        return os.path.normpath(f"//{url.netloc}{urllib.parse.unquote(url.path)}")
    return urllib.request.url2pathname(url.path)


def _md5_of(path: str) -> str | None:
    digest = hashlib.md5()  # noqa: S324 -- compared with the MD5 Zotero checked on upload
    try:
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _check_zotero(parent_key: str) -> str:
    return (f"Zotero did not confirm the write, so a PDF may or may not be attached: check the item in "
            f"Zotero (or run check-pdf --key {parent_key}) and do not rerun link-pdf.")


def _roll_back(writer: LocalApiWriter, endpoint: str, attachment_key: str, cause: LocalApiWriteError,
               result: Callable[..., LinkPdfResult]) -> LinkPdfResult:
    """Erase the empty attachment this run created after its upload was refused.

    Erasing (not trashing) is right here: the item is this program's own, seconds old, and has
    no file. ZotMoov, which queued it on its "add" event, skips ids it can no longer load
    (`Zotero.DataObjects.get` ignores unknown ids).
    """
    try:
        version = int(_get(endpoint, f"users/0/items/{zotero_local_api.quoted_key(attachment_key)}").get("version") or 0)
        writer.erase_item(attachment_key, version)
    except (LocalApiWriteError, zotero_local_api.LocalApiUnavailable) as exc:
        return result(
            "error", ok=False, key=attachment_key, error=f"upload refused ({cause}); removing the empty "
            f"attachment {attachment_key} failed too ({exc})",
            message=f"Delete the empty attachment {attachment_key} in Zotero; no file was attached.",
        )
    return result(
        "error", ok=False, error=f"upload refused: {cause}", message="Nothing was attached.",
    )
