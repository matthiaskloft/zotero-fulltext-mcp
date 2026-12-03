"""Writes through Zotero's local API (Zotero 10 and later): key store, authorization, primitives.

Writes need a local API key. Zotero hands one out only when the user approves a dialog that
`POST /api/local/authorize` opens, so authorization is an explicit user step (`authorize`, behind
the `zotero-local-api authorize` command), never a side effect of a write.

Unlike the reads in `zotero_local_api`, a failed write must not simply fall through to another
path. Every failure says whether the write certainly did not apply (``not_applied``) or might
have (``unknown``). Only ``not_applied`` may be retried or handed to debug-bridge; ``unknown``
means: check Zotero before doing anything else. Items get client-generated keys sent with
``version: 0``, so a retry of the same items is refused (412) instead of creating duplicates, and
the keys of an ``unknown`` batch can be looked up afterwards.

Behaviour cited below is from Zotero's `server_localAPI.js` at tags 10.0.0 and 10.0.8.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import secrets
import socket
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from email.message import Message
from pathlib import Path
from typing import Any

from . import zotero_local_api
from .zotero_local_api import DEFAULT_LOCAL_API_ENDPOINT

logger = logging.getLogger(__name__)

APP_NAME = "zotero-fulltext-mcp"
KEY_FILE_ENV = "ZOTERO_LOCAL_API_KEY_FILE"
AUTHORIZE_COMMAND = "zotero-pdf-text zotero-local-api authorize"
# Zotero answers /api/local/authorize only after the user clicks, through a modal dialog.
AUTHORIZE_TIMEOUT_SECONDS = 300
WRITE_TIMEOUT_SECONDS = 60
MAX_WRITE_OBJECTS = 50  # Zotero refuses larger batches with 413
_KEY_ALPHABET = zotero_local_api.ITEM_KEY_CHARS

NOT_APPLIED = "not_applied"
UNKNOWN = "unknown"
_NOT_LOOPBACK = (
    "refusing local API writes to {endpoint}: the write key is only sent to Zotero on this computer "
    "(localhost or a loopback address)"
)


class LocalApiWriteError(RuntimeError):
    """A write that did not complete. ``outcome`` is ``not_applied`` or ``unknown``.

    ``keys`` lists the item keys the failing request carried, so an ``unknown`` outcome can be
    checked. For `LocalApiWriter.create_items`, ``completed`` holds the results of earlier batches
    (applied) and ``unsent_keys`` the keys of later batches (never sent). The message never
    contains the API key.
    """

    def __init__(self, message: str, *, outcome: str, status: int | None = None, keys: list[str] | None = None):
        super().__init__(message)
        self.outcome = outcome
        self.status = status
        self.keys = list(keys or [])
        self.completed: list[ItemWriteResult] = []
        self.unsent_keys: list[str] = []


def new_item_key() -> str:
    return "".join(secrets.choice(_KEY_ALPHABET) for _ in range(8))


def assign_item_keys(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copies of ``items``, each with a ``key`` (kept if present, else new).

    Record these before calling `LocalApiWriter.create_items`, and retry with the same copies:
    the keys make a retry of an already created item fail with 412 instead of duplicating it.
    """
    return [{**item, "key": item.get("key") or new_item_key()} for item in items]


# ---------------------------------------------------------------------------
# Key store
# ---------------------------------------------------------------------------


def key_file_path() -> Path:
    """Where granted keys are kept: per user, outside the repository and Zotero's data directory.

    On Windows the local (not roaming) app-data folder, so a roaming profile never copies the key
    to another machine.
    """
    override = os.environ.get(KEY_FILE_ENV)
    if override:
        return Path(override)
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / APP_NAME / "local-api-keys.json"


def _legacy_key_file_path() -> Path | None:
    """Where development builds before 0.18.0 kept the keys on Windows: the roaming app-data folder."""
    if sys.platform != "win32" or os.environ.get(KEY_FILE_ENV):
        return None
    base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    return base / APP_NAME / "local-api-keys.json"


def _legacy_keys() -> tuple[Path | None, dict[str, dict[str, Any]]]:
    """The roaming key file and its keys, or (None, {}) when there is none to use.

    A roaming file that cannot be read is ignored with a warning naming it, so it cannot make
    every key read fail; it is left in place for the user to delete.
    """
    legacy = _legacy_key_file_path()
    if legacy is None or legacy == key_file_path() or not legacy.is_file():
        return None, {}
    try:
        return legacy, _load_keys(legacy)
    except LocalApiWriteError as exc:
        logger.warning("Ignoring the old local API key file (delete it): %s", exc)
        return None, {}


def _move_legacy_keys() -> tuple[Path, Path | None, OSError | None]:
    """Move the keys of a roaming key file into `key_file_path` (its own keys win).

    Returns the key file and, when the roaming file was copied but could not be removed, that
    file and the error. The keys are copied first, then the roaming file is removed, so a failure
    leaves them readable in one of the two places.

    Not guarded across processes: one that read the roaming file just before another moved it
    and forgot a key can write that key back. Both need two commands racing on an old file.
    """
    path = key_file_path()
    legacy, keys = _legacy_keys()
    if legacy is None:
        return path, None, None
    _save_keys(path, {**keys, **_load_keys(path)})
    try:
        legacy.unlink(missing_ok=True)  # another process may have moved it in between
    except OSError as exc:
        return path, legacy, exc
    return path, None, None


def _writable_key_file() -> Path:
    """`key_file_path`, after moving the keys of a roaming key file into it.

    Only writes move the file; reads use the roaming keys where they are.
    """
    path, legacy, error = _move_legacy_keys()
    if legacy is not None:
        raise LocalApiWriteError(
            f"copied the local API keys to {path} but could not remove the roaming copy {legacy}: {error}",
            outcome=NOT_APPLIED,
        ) from error
    return path


def _load_keys(path: Path) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise LocalApiWriteError(f"cannot read the local API key file {path}: {exc}", outcome=NOT_APPLIED) from exc
    keys = data.get("keys") if isinstance(data, dict) else None
    return {k: v for k, v in keys.items() if isinstance(v, dict)} if isinstance(keys, dict) else {}


def _save_keys(path: Path, keys: dict[str, dict[str, Any]]) -> None:
    """Write atomically, readable by the owner only on POSIX (Windows keeps LOCALAPPDATA per user)."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".local-api-keys-", dir=path.parent)
    except OSError as exc:
        raise LocalApiWriteError(f"cannot write the local API key file {path}: {exc}", outcome=NOT_APPLIED) from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"keys": keys}, handle, indent=2, sort_keys=True)
            handle.write("\n")
        if os.name == "posix":
            os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException as exc:
        Path(tmp).unlink(missing_ok=True)
        if isinstance(exc, OSError):
            raise LocalApiWriteError(f"cannot write the local API key file {path}: {exc}",
                                     outcome=NOT_APPLIED) from exc
        raise


def stored_key(server_id: str, path: Path | None = None) -> str | None:
    """The key stored for ``server_id``, or None. Reads only: never moves the roaming key file."""
    if path is None:
        keys = {**_legacy_keys()[1], **_load_keys(key_file_path())}
    else:
        keys = _load_keys(path)
    entry = keys.get(server_id)
    key = entry.get("key") if entry else None
    return key if isinstance(key, str) and key else None


def store_key(server_id: str, key: str, zotero_version: str | None, path: Path | None = None) -> None:
    path = path or _writable_key_file()
    keys = _load_keys(path)
    keys[server_id] = {
        "key": key,
        "zotero_version": zotero_version or "",
        "granted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    _save_keys(path, keys)


def forget_key(server_id: str, path: Path | None = None, *, warnings: list[str] | None = None) -> bool:
    """Remove the key stored for ``server_id``; whether one was stored.

    Without ``path`` the roaming key file is moved first (`_move_legacy_keys`). When it cannot
    be removed, the key is still taken out of it, and ``warnings`` gets a line naming the file;
    when it can neither be removed nor rewritten, `LocalApiWriteError` says the key is still used.
    """
    if path is not None:
        legacy, move_error = None, None
    else:
        path, legacy, move_error = _move_legacy_keys()
    keys = _load_keys(path)
    forgotten = keys.pop(server_id, None) is not None
    if forgotten:
        _save_keys(path, keys)
    if legacy is None:
        return forgotten
    try:
        legacy_keys = _load_keys(legacy)
    except LocalApiWriteError:  # unreadable now: reads ignore it, so the key is not used from it
        legacy_keys = {}
    taken_out = legacy_keys.pop(server_id, None) is not None
    try:
        if taken_out:
            # In place: a file that cannot be removed may still be writable, and a torn write
            # leaves an unreadable file, which is ignored.
            legacy.write_text(json.dumps({"keys": legacy_keys}, indent=2, sort_keys=True) + "\n",
                              encoding="utf-8")
            forgotten = True
    except OSError as exc:
        raise LocalApiWriteError(
            f"removed the key from {path}, but it is still stored in the old roaming key file {legacy}, "
            f"which could be neither removed ({move_error}) nor rewritten ({exc}); it is still used "
            "until you delete that file",
            outcome=NOT_APPLIED,
        ) from exc
    message = (f"could not remove the old roaming key file {legacy} ({move_error}); its keys were copied "
               f"to {path}{' and this key was taken out of it' if taken_out else ''}. Delete that file.")
    logger.warning("%s", message)
    if warnings is not None:
        warnings.append(message)
    return forgotten


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


def _send(
    method: str, url: str, body: Any, headers: dict[str, str], timeout: float, keys: list[str]
) -> tuple[int, Message, bytes]:
    """Send one request and classify transport failures by whether it may have applied.

    ``body`` is sent as JSON, or as is when it is bytes (then ``headers`` names the content type).

    Only a refused connection proves nothing reached Zotero. A timeout, a reset or any other
    error after connecting leaves the outcome unknown.
    """
    raw = isinstance(body, (bytes, bytearray))
    data = bytes(body) if raw else (json.dumps(body).encode("utf-8") if body is not None else None)
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Zotero-API-Version", "3")
    if data is not None and not raw:
        request.add_header("Content-Type", "application/json")
    for name, value in headers.items():
        request.add_header(name, value)
    try:
        with zotero_local_api.open_local(request, timeout) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read() if exc.fp else b""
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ConnectionRefusedError):
            raise LocalApiWriteError(
                f"Zotero is not reachable ({exc.reason})", outcome=NOT_APPLIED, keys=keys
            ) from exc
        outcome_error = exc.reason
    except (TimeoutError, socket.timeout, OSError, http.client.HTTPException) as exc:
        outcome_error = exc
    raise LocalApiWriteError(
        f"Zotero did not answer the {method} ({type(outcome_error).__name__}: {outcome_error}); it may "
        "have applied it. Check Zotero before retrying.",
        outcome=UNKNOWN, keys=keys,
    )


def _quoted(key: str) -> str:
    """`zotero_local_api.quoted_key` for a write: a key that is not one is refused, nothing sent."""
    try:
        return zotero_local_api.quoted_key(key)
    except zotero_local_api.LocalApiItemNotFound as exc:
        raise LocalApiWriteError(str(exc), outcome=NOT_APPLIED, keys=[key]) from exc


def _text(body: bytes) -> str:
    return " ".join(body.decode("utf-8", errors="replace").split())[:300]


# ---------------------------------------------------------------------------
# Authorization
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AuthorizeResult:
    """``outcome``: authorized, single_use, denied, rate_limited, timed_out or unavailable."""

    outcome: str
    message: str
    zotero_version: str | None = None
    server_id: str | None = None
    key_file: str = ""

    @property
    def ok(self) -> bool:
        return self.outcome == "authorized"

    def to_dict(self) -> dict[str, object]:
        return {**asdict(self), "ok": self.ok}


def authorize(
    endpoint: str = DEFAULT_LOCAL_API_ENDPOINT,
    *,
    app_name: str = APP_NAME,
    key_file: Path | None = None,
    timeout: float = AUTHORIZE_TIMEOUT_SECONDS,
) -> AuthorizeResult:
    """Ask the running Zotero for a persistent write key and store it under its server ID.

    Opens a dialog in Zotero and waits until the user answers it. Only an "Always Allow" key is
    stored. An "Allow" key works for a single write, so it is discarded (it remains unused in
    Zotero's own key list).
    """
    path = key_file or key_file_path()
    if not zotero_local_api.is_loopback_endpoint(endpoint):
        return AuthorizeResult("unavailable", _NOT_LOOPBACK.format(endpoint=endpoint), key_file=str(path))
    try:  # a key granted now must not be lost to a key file that cannot be read
        _load_keys(path)
    except LocalApiWriteError as exc:
        return AuthorizeResult("unavailable", f"{exc}. Fix or delete that file, then run `{AUTHORIZE_COMMAND}` "
                               "again; Zotero was not asked.", key_file=str(path))
    caps = zotero_local_api.probe(endpoint)
    if not caps.enabled:
        return AuthorizeResult("unavailable", caps.error or "Zotero's local API is not enabled",
                               caps.zotero_version, key_file=str(path))
    if not caps.writes_supported or not caps.server_id:
        return AuthorizeResult(
            "unavailable", f"Zotero {caps.zotero_version or '(unknown version)'} has no local API writes; "
            "they need Zotero 10 or later", caps.zotero_version, key_file=str(path),
        )
    url = endpoint.rstrip("/") + "/local/authorize"
    try:
        # Like every local API POST, the authorize request must name the instance (428 without).
        status, headers, body = _send(
            "POST", url, {"appName": app_name}, {"Zotero-Server-ID": caps.server_id}, timeout, []
        )
    except LocalApiWriteError as exc:
        if exc.outcome == UNKNOWN:
            return AuthorizeResult(
                "timed_out",
                f"No answer from Zotero within {timeout:g} s. If its dialog is still open, choose Deny "
                f"and run `{AUTHORIZE_COMMAND}` again: a key granted now would never reach this program.",
                caps.zotero_version, caps.server_id, str(path),
            )
        return AuthorizeResult("unavailable", str(exc), caps.zotero_version, caps.server_id, str(path))
    if status == 429:
        return AuthorizeResult(
            "rate_limited",
            f"Zotero allows few authorization requests per minute; retry in {headers.get('Retry-After', '60')} s",
            caps.zotero_version, caps.server_id, str(path),
        )
    if status == 403:
        return AuthorizeResult("denied", "Authorization was denied in Zotero", caps.zotero_version,
                               caps.server_id, str(path))
    if status != 200:
        return AuthorizeResult("unavailable", f"Zotero answered HTTP {status}: {_text(body)}",
                               caps.zotero_version, caps.server_id, str(path))
    try:
        granted = json.loads(body.decode("utf-8"))
        key, remember = granted["key"], granted.get("remember")
    except (ValueError, KeyError, TypeError) as exc:
        return AuthorizeResult("unavailable", f"Zotero sent an unexpected authorization answer ({exc})",
                               caps.zotero_version, caps.server_id, str(path))
    if not isinstance(key, str) or not key:
        return AuthorizeResult("unavailable", "Zotero sent no key", caps.zotero_version, caps.server_id, str(path))
    if remember is not True:
        return AuthorizeResult(
            "single_use",
            "The key granted with 'Allow' works for one write only and was not kept. Run the command "
            "again and choose 'Always Allow'.",
            caps.zotero_version, caps.server_id, str(path),
        )
    note = ""
    try:
        try:
            store_key(caps.server_id, key, caps.zotero_version, key_file)  # None: the default, after a move
        except LocalApiWriteError as exc:  # e.g. the roaming file could not be moved: keep the key anyway
            store_key(caps.server_id, key, caps.zotero_version, path)
            note = f" ({exc})"
    except LocalApiWriteError as exc:
        return AuthorizeResult(
            "unavailable", f"Zotero granted write access, but the key was not stored ({exc}). Fix {path}, then "
            f"run `{AUTHORIZE_COMMAND}` again.", caps.zotero_version, caps.server_id, str(path),
        )
    return AuthorizeResult(
        "authorized", f"Write access granted by Zotero {caps.zotero_version}; key stored in {path}{note}",
        caps.zotero_version, caps.server_id, str(path),
    )


# ---------------------------------------------------------------------------
# Writer
# ---------------------------------------------------------------------------


@dataclass
class ItemWriteResult:
    """``status``: created, updated, unchanged or failed (then ``code`` and ``message``)."""

    index: int
    key: str
    status: str
    version: int | None = None
    code: int | None = None
    message: str = ""


@dataclass
class CreateItemsResult:
    items: list[ItemWriteResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(item.status != "failed" for item in self.items)

    def to_dict(self) -> dict[str, object]:
        return {"ok": self.ok, "items": [asdict(item) for item in self.items]}


class LocalApiWriter:
    """Writes to the user library of one Zotero instance, pinned by its `Zotero-Server-ID`."""

    def __init__(self, endpoint: str, server_id: str, api_key: str, zotero_version: str | None = None,
                 *, timeout: float = WRITE_TIMEOUT_SECONDS):
        if not zotero_local_api.is_loopback_endpoint(endpoint):
            raise LocalApiWriteError(_NOT_LOOPBACK.format(endpoint=endpoint), outcome=NOT_APPLIED)
        self.endpoint = endpoint.rstrip("/")
        self.server_id = server_id
        self.zotero_version = zotero_version
        self._api_key = api_key
        self.timeout = timeout

    def __repr__(self) -> str:  # never show the key
        return f"LocalApiWriter({self.endpoint!r}, server_id={self.server_id!r})"

    @classmethod
    def connect(cls, endpoint: str = DEFAULT_LOCAL_API_ENDPOINT, *, key_file: Path | None = None) -> LocalApiWriter:
        """A writer for the running Zotero, or `LocalApiWriteError` (``not_applied``) saying why not."""
        caps = zotero_local_api.probe(endpoint)
        if not caps.enabled:
            raise LocalApiWriteError(caps.error or "Zotero's local API is not enabled", outcome=NOT_APPLIED)
        if not caps.writes_supported or not caps.server_id:
            raise LocalApiWriteError(
                f"Zotero {caps.zotero_version or '(unknown version)'} has no local API writes (Zotero 10+)",
                outcome=NOT_APPLIED,
            )
        key = stored_key(caps.server_id, key_file)
        if not key:
            raise LocalApiWriteError(
                f"this Zotero (server ID {caps.server_id}) has not granted write access; run `{AUTHORIZE_COMMAND}`",
                outcome=NOT_APPLIED,
            )
        return cls(endpoint, caps.server_id, key, caps.zotero_version)

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        return {"Zotero-API-Key": self._api_key, "Zotero-Server-ID": self.server_id, **(extra or {})}

    def _refusal(self, status: int, body: bytes, keys: list[str]) -> LocalApiWriteError:
        """A whole request Zotero refused before writing anything."""
        reasons = {
            401: f"Zotero rejected the stored write key; run `{AUTHORIZE_COMMAND}` again",
            403: "Zotero's local API is disabled",
            412: "Zotero refused the write: a precondition failed (another Zotero instance, or the item changed)",
            428: "Zotero refused the write: a required precondition header was missing",
        }
        message = reasons.get(status, f"Zotero refused the write (HTTP {status})")
        return LocalApiWriteError(f"{message}: {_text(body)}", outcome=NOT_APPLIED, status=status, keys=keys)

    def create_items(self, items: list[dict[str, Any]]) -> CreateItemsResult:
        """POST new items (Zotero item JSON) in batches of up to 50, each with a client key.

        Items without a ``key`` get one (`assign_item_keys`); callers that may retry should assign
        and record keys first. Every item is sent with ``version: 0``, so an item whose key already
        exists fails with 412 instead of being overwritten. Per-item failures are reported in the
        result. A refused or unanswered batch raises `LocalApiWriteError` carrying that batch's
        ``keys``, the earlier batches' results in ``completed`` and the later batches' keys in
        ``unsent_keys``.
        """
        prepared = [{**item, "version": 0} for item in assign_item_keys(items)]
        result = CreateItemsResult()
        batches = [prepared[i:i + MAX_WRITE_OBJECTS] for i in range(0, len(prepared), MAX_WRITE_OBJECTS)]
        for number, batch in enumerate(batches):
            try:
                result.items.extend(self._create_batch(batch, number * MAX_WRITE_OBJECTS))
            except LocalApiWriteError as exc:
                exc.completed = list(result.items)
                exc.unsent_keys = [entry["key"] for later in batches[number + 1:] for entry in later]
                raise
        return result

    def _create_batch(self, batch: list[dict[str, Any]], offset: int) -> list[ItemWriteResult]:
        keys = [entry["key"] for entry in batch]
        status, _, body = _send(
            "POST", f"{self.endpoint}/users/0/items", batch,
            self._headers({"Zotero-Write-Token": secrets.token_hex(16)}), self.timeout, keys,
        )
        if status >= 500:
            raise LocalApiWriteError(
                f"Zotero failed while writing (HTTP {status}); some items may exist. Check Zotero.",
                outcome=UNKNOWN, status=status, keys=keys,
            )
        if status != 200:
            raise self._refusal(status, body, keys)
        try:
            answer = json.loads(body.decode("utf-8"))
        except ValueError as exc:
            raise LocalApiWriteError(
                "Zotero answered the write with invalid JSON; check Zotero.", outcome=UNKNOWN, keys=keys
            ) from exc
        return _item_results(answer, batch, offset)

    def patch_item(self, key: str, changes: dict[str, Any], version: int) -> int:
        """PATCH one user-library item if it is still at ``version``. Returns the new version."""
        status, headers, body = _send(
            "PATCH", f"{self.endpoint}/users/0/items/{_quoted(key)}", changes,
            self._headers({"If-Unmodified-Since-Version": str(version)}), self.timeout, [key],
        )
        if status >= 500:
            raise LocalApiWriteError(f"Zotero failed while patching {key} (HTTP {status}); check Zotero.",
                                     outcome=UNKNOWN, status=status, keys=[key])
        if status != 204:
            raise self._refusal(status, body, [key])
        new_version = headers.get("Last-Modified-Version")
        return int(new_version) if new_version and new_version.isdigit() else version

    def trash_item(self, key: str, version: int) -> int:
        """Move an item to Zotero's trash (``deleted: true``); recoverable, unlike DELETE."""
        return self.patch_item(key, {"deleted": True}, version)

    def erase_item(self, key: str, version: int) -> None:
        """Erase an item (DELETE: not recoverable from the trash).

        Only for rolling back an item this program created moments before and that holds nothing
        of the user's, such as an attachment whose upload failed. User-facing removals trash.
        """
        status, _, body = _send(
            "DELETE", f"{self.endpoint}/users/0/items/{_quoted(key)}", None,
            self._headers({"If-Unmodified-Since-Version": str(version)}), self.timeout, [key],
        )
        if status >= 500:
            raise LocalApiWriteError(f"Zotero failed while erasing {key} (HTTP {status}); check Zotero.",
                                     outcome=UNKNOWN, status=status, keys=[key])
        if status != 204:
            raise self._refusal(status, body, [key])

    def upload_attachment_file(
        self, key: str, data: bytes, filename: str, *, md5: str, mtime_ms: int, content_type: str
    ) -> None:
        """Give a new stored attachment (no file yet) its file, in Zotero's three upload steps.

        1. `POST items/<key>/file` (form: md5, filename, filesize, mtime in ms; `If-None-Match: *`)
           returns an upload URL; ``exists: 1`` would mean the item already has this file.
        2. The bytes go to that URL (`/api/local/uploads/<uploadKey>`), which checks the MD5: 201.
        3. `POST items/<key>/file` with ``upload=<uploadKey>`` registers the file: 204.

        Until step 3 nothing of the item changes, so a refusal there or earlier is
        ``not_applied``; an unanswered step 3 is ``unknown``.
        """
        form_headers = self._headers({"Content-Type": "application/x-www-form-urlencoded", "If-None-Match": "*"})
        url = f"{self.endpoint}/users/0/items/{_quoted(key)}/file"
        form = urllib.parse.urlencode({
            "md5": md5, "filename": filename, "filesize": str(len(data)), "mtime": str(mtime_ms),
            "contentType": content_type,
        }).encode("ascii")
        status, _, body = _send("POST", url, form, form_headers, self.timeout, [key])
        if status != 200:
            raise self._refusal(status, body, [key])
        try:
            grant = json.loads(body.decode("utf-8"))
        except ValueError as exc:
            raise LocalApiWriteError("Zotero answered the upload request with invalid JSON",
                                     outcome=NOT_APPLIED, keys=[key]) from exc
        if not isinstance(grant, dict) or grant.get("exists") or not isinstance(grant.get("url"), str):
            raise LocalApiWriteError(f"Zotero did not grant an upload for {key}: {_text(body)}",
                                     outcome=NOT_APPLIED, keys=[key])
        upload_url, upload_key = grant["url"], str(grant.get("uploadKey") or "")
        if urllib.parse.urlsplit(upload_url).path != f"/api/local/uploads/{upload_key}":
            raise LocalApiWriteError("Zotero granted an unexpected upload URL", outcome=NOT_APPLIED, keys=[key])
        # The upload URL uses the request's Host; send the bytes to this writer's own Zotero.
        bytes_url = f"{self.endpoint}/local/uploads/{urllib.parse.quote(upload_key, safe='')}"
        status, _, body = _send("POST", bytes_url, data, {"Content-Type": content_type}, self.timeout, [key])
        if status != 201:
            raise LocalApiWriteError(f"Zotero refused the file bytes (HTTP {status}): {_text(body)}",
                                     outcome=NOT_APPLIED, status=status, keys=[key])  # item untouched until step 3
        register = urllib.parse.urlencode({"upload": upload_key}).encode("ascii")
        status, _, body = _send("POST", url, register, form_headers, self.timeout, [key])
        if status >= 500:
            raise LocalApiWriteError(f"Zotero failed while registering the file for {key} (HTTP {status})",
                                     outcome=UNKNOWN, status=status, keys=[key])
        if status != 204:
            raise self._refusal(status, body, [key])


def _item_results(answer: object, batch: list[dict[str, Any]], offset: int) -> list[ItemWriteResult]:
    """Per-item outcome from a multi-object write answer (`successful`, `unchanged`, `failed`)."""
    if not isinstance(answer, dict):
        raise LocalApiWriteError("Zotero answered the write with an unexpected shape; check Zotero.",
                                 outcome=UNKNOWN, keys=[e["key"] for e in batch])
    successful = answer.get("successful") or {}
    unchanged = answer.get("unchanged") or {}
    failed = answer.get("failed") or {}
    results: list[ItemWriteResult] = []
    for index, entry in enumerate(batch):
        position = str(index)
        if position in successful:
            data = successful[position] if isinstance(successful[position], dict) else {}
            version = data.get("version")
            results.append(ItemWriteResult(offset + index, entry["key"], "created",
                                           version if isinstance(version, int) else None))
        elif position in unchanged:
            results.append(ItemWriteResult(offset + index, entry["key"], "unchanged"))
        elif position in failed:
            failure = failed[position] if isinstance(failed[position], dict) else {}
            code = failure.get("code")
            results.append(ItemWriteResult(
                offset + index, entry["key"], "failed", code=code if isinstance(code, int) else None,
                message=str(failure.get("message") or ""),
            ))
        else:
            raise LocalApiWriteError(
                f"Zotero's answer does not mention item {entry['key']}; check Zotero.",
                outcome=UNKNOWN, keys=[e["key"] for e in batch],
            )
    return results
