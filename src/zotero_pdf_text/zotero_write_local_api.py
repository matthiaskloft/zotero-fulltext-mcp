"""Apply a write plan through Zotero's local API, with the generated script's semantics.

`zotero_write.apply_write_plan` uses this path only when every write record is one of
`LOCAL_API_OPERATIONS` (and creates use supplied metadata), Zotero 10 granted write access, and
auto-run is on. Everything else keeps using the generated JavaScript (debug-bridge or by hand).

Each step mirrors a function of the script in `zotero_write.generate_zotero_javascript`:

- `_duplicate` mirrors `findDuplicate`: exact, trimmed, lower-cased DOI or title against the
  user library's top-level items, not counting trashed ones and attachments, and also against
  items created earlier in the same run. One deliberate difference: the script compares a
  standalone note's derived title too; here notes (and annotations) are never duplicates.
- `_metadata_json` mirrors `applyMetadata`, with field validity, venue fields and primary creator
  types taken from Zotero's own schema (`GET /api/schema`).
- `_split_creators` mirrors `splitCreators`.
- `_link` mirrors `linkPdf`: `Zotero.Attachments.linkFromFile` becomes a `POST` of a
  `linked_file` attachment with the same path, title and content type. The skip check looks at
  the parent's attachments that are not in the trash, by title or by file path. Paths are
  compared after `os.path.normcase` and `os.path.normpath` (the script compares the strings
  exactly). A PDF file that no longer exists, or an existing base-relative link whose file
  Zotero cannot resolve (so the check is incomplete), gives an `ERROR` line instead of a link.

Result lines use the script's wording, so readers of `results` need not know which path ran.
"""

from __future__ import annotations

import json
import os
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

from . import zotero_local_api
from .zotero_local_api_write import (
    UNKNOWN,
    LocalApiWriteError,
    LocalApiWriter,
    assign_item_keys,
)

CREATE_OPERATIONS = {"create_item", "create_item_with_linked_pdf"}
LOCAL_API_OPERATIONS = CREATE_OPERATIONS | {"link_pdf", "update_metadata", "trash_item"}
PDF_CONTENT_TYPE = "application/pdf"
_VENUE_FIELDS = {"book": "publisher", "bookSection": "bookTitle"}
_NOT_DUPLICATES = {"attachment", "note", "annotation"}
_SCHEMA_TIMEOUT_SECONDS = 30
_LIBRARY_TIMEOUT_SECONDS = 120


def unsupported_reason(specs: list[dict[str, Any]]) -> str:
    """Why this plan cannot go through the local API, or "" when it can."""
    for spec in specs:
        operation = spec["operation"]
        if operation not in LOCAL_API_OPERATIONS:
            return f"operation {operation} is not available through the local API yet"
        if operation in CREATE_OPERATIONS and spec.get("metadata_strategy") == "zotero_identifier":
            return "metadata_strategy zotero_identifier needs Zotero's translators (debug-bridge)"
    return ""


@dataclass
class LocalApiApplyResult:
    results: list[str] = field(default_factory=list)
    outcome_unknown: bool = False  # a write may have applied: check Zotero, never rerun blindly
    error: str = ""


def _norm(value: object) -> str:
    return str(value or "").strip().lower()


class _Schema:
    def __init__(self, schema: dict[str, Any]):
        self.fields: dict[str, list[dict[str, Any]]] = {}
        self.primary_creator: dict[str, str] = {}
        for item_type in schema.get("itemTypes") or []:
            name = item_type.get("itemType")
            if not isinstance(name, str):
                continue
            self.fields[name] = [f for f in item_type.get("fields") or [] if isinstance(f, dict)]
            primary = [c.get("creatorType") for c in item_type.get("creatorTypes") or [] if c.get("primary")]
            if primary and isinstance(primary[0], str):
                self.primary_creator[name] = primary[0]
        if not self.fields:
            raise LocalApiWriteError("Zotero's schema lists no item types", outcome="not_applied")

    def valid(self, item_type: str, field_name: str) -> bool:
        return any(f.get("field") == field_name for f in self.fields.get(item_type, []))

    def venue_field(self, item_type: str) -> str:
        if item_type in _VENUE_FIELDS:
            return _VENUE_FIELDS[item_type]
        for entry in self.fields.get(item_type, []):
            if entry.get("baseField") == "publicationTitle" and isinstance(entry.get("field"), str):
                return str(entry["field"])
        return "publicationTitle"


def _split_creators(authors: str, warnings: list[str]) -> list[dict[str, str]]:
    """`splitCreators` of the script: "Last, First; Single Name; First Last" (semicolon-separated)."""
    creators: list[dict[str, str]] = []
    for part in str(authors or "").split(";"):
        name = part.strip()
        if not name:
            continue
        comma = name.find(",")
        if comma >= 0 and name.find(",", comma + 1) >= 0:
            warnings.append(
                f'WARN author entry "{name}" contains several commas; it looks like a comma-separated '
                "list. Separate authors with semicolons"
            )
        if comma >= 0:
            last, first = name[:comma].strip(), name[comma + 1:].strip()
            creators.append({"firstName": first, "lastName": last} if last and first else {"name": last or first})
            continue
        bits = name.split()
        if len(bits) == 1:
            creators.append({"name": bits[0]})
        else:
            creators.append({"firstName": " ".join(bits[:-1]), "lastName": bits[-1]})
    return creators


def _metadata_json(
    schema: _Schema, item_type: str, metadata: dict[str, Any], label: str,
    existing_creators: list[dict[str, Any]], warnings: list[str],
) -> dict[str, Any]:
    """The fields `applyMetadata` would set, as item JSON (no `itemType`, no unchanged fields)."""
    data: dict[str, Any] = {}

    def set_if_valid(field_name: str, value: object) -> None:
        if not schema.valid(item_type, field_name):
            warnings.append(f'WARN {label}: field "{field_name}" is not valid for item type {item_type}; skipped')
            return
        data[field_name] = value or ""

    for field_name, value in metadata.items():
        if field_name in {"itemType", "authors", "metadata_strategy", "publicationTitle"} or value in ("", None):
            continue
        set_if_valid(field_name, value)
    if metadata.get("publicationTitle"):
        set_if_valid(schema.venue_field(item_type), metadata["publicationTitle"])
    creators = _split_creators(str(metadata.get("authors") or ""), warnings)
    if creators:
        primary = schema.primary_creator.get(item_type, "author")
        kept = [c for c in existing_creators if c.get("creatorType") != primary]
        data["creators"] = [{"creatorType": primary, **c} for c in creators] + kept
    return data


def _get_item(endpoint: str, key: str) -> dict[str, Any] | None:
    """The item's response JSON, or None when it does not exist."""
    try:
        entry = zotero_local_api._get_json(
            endpoint, f"users/0/items/{urllib.parse.quote(key, safe='')}", None, _SCHEMA_TIMEOUT_SECONDS
        )
    except zotero_local_api.LocalApiItemNotFound:
        return None
    if not isinstance(entry, dict) or not isinstance(entry.get("data"), dict):
        raise zotero_local_api.LocalApiUnavailable(f"Zotero's local API returned no item data for {key}")
    return entry


def apply_through_local_api(specs: list[dict[str, Any]], writer: LocalApiWriter) -> LocalApiApplyResult:
    """Apply the plan's write specs (`zotero_write._js_spec`) one row at a time, in plan order.

    As in the script, each row sees the library as the earlier rows left it: the duplicate check
    knows items created, renamed or trashed by earlier rows, by the fields Zotero stored. Reads
    that fail before any write leave the plan unapplied (``error``, no ``results``). A row Zotero
    refuses gets an ``ERROR`` line and the run goes on. An ``unknown`` outcome stops the run with
    ``outcome_unknown``; every later row gets a ``NOT RUN`` line.
    """
    out = LocalApiApplyResult()
    endpoint = writer.endpoint
    try:
        schema = _Schema(zotero_local_api._get_json(endpoint, "schema", None, _SCHEMA_TIMEOUT_SECONDS))
        library = zotero_local_api._get_json(endpoint, "users/0/items/top", None, _LIBRARY_TIMEOUT_SECONDS)
    except (zotero_local_api.LocalApiUnavailable, LocalApiWriteError, AttributeError, TypeError) as exc:
        out.error = f"could not read Zotero before writing: {exc}"
        return out
    # key -> (normalized DOI, normalized title) of every item that counts for duplicates.
    known: dict[str, tuple[str, str]] = {}
    for entry in library if isinstance(library, list) else []:
        data = entry.get("data") if isinstance(entry, dict) else None
        if isinstance(data, dict) and data.get("itemType") not in _NOT_DUPLICATES and data.get("key"):
            known[str(data["key"])] = (_norm(data.get("DOI")), _norm(data.get("title")))

    def duplicate(metadata: dict[str, Any]) -> str | None:
        doi, title = _norm(metadata.get("DOI")), _norm(metadata.get("title"))
        for key, (item_doi, item_title) in known.items():
            if (doi and item_doi == doi) or (title and item_title == title):
                return key
        return None

    for index, spec in enumerate(specs):
        operation = spec["operation"]
        try:
            if operation in CREATE_OPERATIONS:
                parent_key = _create(spec, schema, writer, out.results, known, duplicate)
                if parent_key and operation == "create_item_with_linked_pdf":
                    _link(spec, parent_key, writer, out.results)
            elif operation == "link_pdf":
                _link(spec, spec["target"].get("zotero_parent_key", ""), writer, out.results)
            elif operation == "update_metadata":
                _update(spec, schema, writer, out.results, known)
            elif operation == "trash_item":
                _trash(spec, writer, out.results, known)
        except LocalApiWriteError as exc:  # only an unknown outcome gets here
            out.outcome_unknown = True
            out.error = str(exc)
            out.results.append(f"UNKNOWN {operation}: {exc} Keys involved: {', '.join(exc.keys) or 'none'}")
            out.results.extend(f"NOT RUN {later['operation']} (row {later_index + 1})"
                               for later_index, later in enumerate(specs) if later_index > index)
            return out
    return out


def _create(
    spec: dict[str, Any], schema: _Schema, writer: LocalApiWriter, lines: list[str],
    known: dict[str, tuple[str, str]], duplicate: Any,
) -> str | None:
    """Create the row's item; return its key, or the duplicate's key (as `createItem`), or None."""
    operation, metadata = spec["operation"], spec["metadata"]
    existing = duplicate(metadata)
    if existing:
        lines.append(f"{operation}: SKIP existing item {existing}")
        return str(existing)
    item_type = str(metadata.get("itemType") or "journalArticle")
    label = str(metadata.get("title") or "(new item)")
    item = {"itemType": item_type, **_metadata_json(schema, item_type, metadata, label, [], lines)}
    try:
        [result] = writer.create_items(assign_item_keys([item])).items
    except LocalApiWriteError as exc:
        if exc.outcome == UNKNOWN:
            raise
        lines.append(f"ERROR {operation}: {exc}")
        return None
    if result.status != "created":
        lines.append(f"ERROR {operation}: Zotero refused item {result.key} ({result.code}: {result.message})")
        return None
    # Only what Zotero stored counts for later rows (an invalid field was never written).
    known[result.key] = (_norm(item.get("DOI")), _norm(item.get("title")))
    lines.append(f"{operation}: CREATED item {result.key}")
    return result.key


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def _attachment_file(endpoint: str, child: dict[str, Any]) -> str | None:
    """The child's file on this machine, as `getFilePath()` gives it; None for a linked URL."""
    from .link_pdf_local_api import _local_path

    path = str(child.get("path") or "")
    if child.get("linkMode") == "linked_file" and path and not path.startswith("attachments:"):
        return path
    if child.get("linkMode") not in {"linked_file", "imported_file", "imported_url"}:
        return None
    # A base-relative link (`attachments:…`) or a stored file: Zotero resolves it.
    resolved = _local_path(endpoint, str(child.get("key")))
    if resolved is None and child.get("linkMode") == "linked_file" and path:
        # A base-relative link may be the very file this row would link: without its path the
        # duplicate check is incomplete. (A stored file lives in Zotero's storage, never at a
        # plan's pdf_path.)
        raise zotero_local_api.LocalApiUnavailable(
            f"could not resolve the file of attachment {child.get('key')} ({path}), so the check for "
            "an existing link is incomplete; nothing was linked"
        )
    return resolved


def _link(spec: dict[str, Any], parent_key: str, writer: LocalApiWriter, lines: list[str]) -> None:
    """`linkPdf` of the script: link `pdf_path` to the parent unless an attachment already matches."""
    operation, title, pdf_path = spec["operation"], spec["attachment_title"], spec["pdf_path"]
    try:
        children = zotero_local_api._child_attachments(
            parent_key, writer.endpoint, "users/0", _SCHEMA_TIMEOUT_SECONDS
        ) if parent_key else None
    except zotero_local_api.LocalApiItemNotFound:
        children = None
    except zotero_local_api.LocalApiUnavailable as exc:
        lines.append(f"ERROR {operation}: {exc}")
        return
    if children is None:
        lines.append(f"MISSING parent {parent_key} for {title}")
        return
    try:
        for child in children:
            if child.get("deleted"):
                continue  # parent.getAttachments() leaves trashed attachments out
            existing = _attachment_file(writer.endpoint, child) if child.get("title") != title else None
            if child.get("title") == title or (existing and _same_path(existing, pdf_path)):
                lines.append(f"SKIP existing attachment {parent_key} -> {title}")
                return
    except zotero_local_api.LocalApiUnavailable as exc:
        lines.append(f"ERROR {operation}: {exc}")
        return
    if not os.path.isabs(pdf_path) or not os.path.isfile(pdf_path):
        lines.append(f"ERROR {operation}: the PDF is not an existing file with an absolute path: {pdf_path}")
        return
    attachment = {
        "itemType": "attachment", "parentItem": parent_key, "linkMode": "linked_file",
        "path": os.path.normpath(pdf_path), "title": title, "contentType": PDF_CONTENT_TYPE,
    }
    try:
        [result] = writer.create_items(assign_item_keys([attachment])).items
    except LocalApiWriteError as exc:
        if exc.outcome == UNKNOWN:
            raise
        lines.append(f"ERROR {operation}: {exc}")
        return
    if result.status != "created":
        lines.append(f"ERROR {operation}: Zotero refused the attachment ({result.code}: {result.message})")
        return
    lines.append(f"LINKED {parent_key} -> {title}")


def _update(
    spec: dict[str, Any], schema: _Schema, writer: LocalApiWriter, lines: list[str],
    known: dict[str, tuple[str, str]],
) -> None:
    key = spec["target"].get("zotero_parent_key", "")
    try:
        entry = _get_item(writer.endpoint, key)
    except zotero_local_api.LocalApiUnavailable as exc:
        lines.append(f"ERROR update_metadata: {exc}")
        return
    if entry is None:
        lines.append(f"MISSING item {key} for update")
        return
    data = entry["data"]
    changes = _metadata_json(
        schema, str(data.get("itemType")), spec["metadata"], key, list(data.get("creators") or []), lines
    )
    if changes:
        try:
            writer.patch_item(key, changes, int(entry.get("version") or data.get("version") or 0))
        except LocalApiWriteError as exc:
            if exc.outcome == UNKNOWN:
                raise
            lines.append(f"ERROR update_metadata: {exc}")
            return
    if key in known:
        merged = {**data, **changes}
        known[key] = (_norm(merged.get("DOI")), _norm(merged.get("title")))
    lines.append(f"UPDATED {key}")


def _trash(
    spec: dict[str, Any], writer: LocalApiWriter, lines: list[str], known: dict[str, tuple[str, str]]
) -> None:
    target = spec["target"]
    key = target.get("zotero_parent_key") or target.get("zotero_attachment_key") or ""
    try:
        entry = _get_item(writer.endpoint, key) if key else None
    except zotero_local_api.LocalApiUnavailable as exc:
        lines.append(f"ERROR trash_item: {exc}")
        return
    if entry is None:
        # JSON.stringify's compact form, as in the script's line.
        lines.append(f"MISSING item for trash: {json.dumps(target, separators=(',', ':'))}")
        return
    try:
        writer.trash_item(key, int(entry.get("version") or entry["data"].get("version") or 0))
    except LocalApiWriteError as exc:
        if exc.outcome == UNKNOWN:
            raise
        lines.append(f"ERROR trash_item: {exc}")
        return
    known.pop(key, None)  # trashed items are not duplicates
    lines.append(f"TRASHED {key}")
