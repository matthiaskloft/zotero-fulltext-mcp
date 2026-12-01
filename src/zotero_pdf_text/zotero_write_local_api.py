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

Result lines use the script's wording, so readers of `results` need not know which path ran.
"""

from __future__ import annotations

import json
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

CREATE_OPERATIONS = {"create_item"}
LOCAL_API_OPERATIONS = CREATE_OPERATIONS | {"update_metadata", "trash_item"}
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
    """Apply the plan's write specs (`zotero_write._js_spec`) in order; never raises for a row.

    Reads that fail before any write leave the plan unapplied (``error``). Once writing has
    started, a row's refusal is an ``ERROR`` line and the run goes on; an ``unknown`` outcome
    stops the run with ``outcome_unknown``.
    """
    out = LocalApiApplyResult()
    endpoint = writer.endpoint
    try:
        schema = _Schema(zotero_local_api._get_json(endpoint, "schema", None, _SCHEMA_TIMEOUT_SECONDS))
        library = zotero_local_api._get_json(endpoint, "users/0/items/top", None, _LIBRARY_TIMEOUT_SECONDS)
    except (zotero_local_api.LocalApiUnavailable, LocalApiWriteError, AttributeError, TypeError) as exc:
        out.error = f"could not read Zotero before writing: {exc}"
        return out
    by_doi: dict[str, str] = {}
    by_title: dict[str, str] = {}
    for entry in library if isinstance(library, list) else []:
        data = entry.get("data") if isinstance(entry, dict) else None
        if not isinstance(data, dict) or data.get("itemType") in _NOT_DUPLICATES:
            continue
        key = str(data.get("key") or "")
        if _norm(data.get("DOI")):
            by_doi.setdefault(_norm(data.get("DOI")), key)
        if _norm(data.get("title")):
            by_title.setdefault(_norm(data.get("title")), key)

    def duplicate(metadata: dict[str, Any]) -> str | None:
        doi, title = _norm(metadata.get("DOI")), _norm(metadata.get("title"))
        return (by_doi.get(doi) if doi else None) or (by_title.get(title) if title else None)

    # Rows in plan order: each line list is filled when its row is decided or written.
    lines: list[list[str]] = [[] for _ in specs]
    creates: list[tuple[int, dict[str, Any]]] = []
    for index, spec in enumerate(specs):
        if spec["operation"] not in CREATE_OPERATIONS:
            continue
        metadata = spec["metadata"]
        existing = duplicate(metadata)
        if existing:
            lines[index].append(f"{spec['operation']}: SKIP existing item {existing}")
            continue
        item_type = str(metadata.get("itemType") or "journalArticle")
        label = str(metadata.get("title") or "(new item)")
        item = {"itemType": item_type,
                **_metadata_json(schema, item_type, metadata, label, [], lines[index])}
        [keyed] = assign_item_keys([item])
        creates.append((index, keyed))
        # Later rows of this run see it, as the script's findDuplicate would.
        if _norm(metadata.get("DOI")):
            by_doi.setdefault(_norm(metadata.get("DOI")), keyed["key"])
        if _norm(metadata.get("title")):
            by_title.setdefault(_norm(metadata.get("title")), keyed["key"])

    try:
        if creates:
            created = writer.create_items([item for _, item in creates])
            for (index, _), result in zip(creates, created.items):
                operation = specs[index]["operation"]
                if result.status == "created":
                    lines[index].append(f"{operation}: CREATED item {result.key}")
                else:
                    lines[index].append(f"ERROR {operation}: Zotero refused item {result.key} "
                                        f"({result.code}: {result.message})")
        for index, spec in enumerate(specs):
            if spec["operation"] == "update_metadata":
                _update(spec, schema, writer, lines[index])
            elif spec["operation"] == "trash_item":
                _trash(spec, writer, lines[index])
    except LocalApiWriteError as exc:
        if exc.outcome == UNKNOWN:
            out.outcome_unknown = True
            out.error = str(exc)
            out.results = [line for row in lines for line in row]
            out.results.append(f"UNKNOWN: {exc} Keys involved: {', '.join(exc.keys) or 'none'}")
            return out
        out.error = str(exc)
        out.results = [line for row in lines for line in row]
        out.results.append(f"ERROR: {exc}")
        return out
    out.results = [line for row in lines for line in row]
    return out


def _update(spec: dict[str, Any], schema: _Schema, writer: LocalApiWriter, lines: list[str]) -> None:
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
    if not changes:
        lines.append(f"UPDATED {key}")
        return
    try:
        writer.patch_item(key, changes, int(entry.get("version") or data.get("version") or 0))
    except LocalApiWriteError as exc:
        if exc.outcome == UNKNOWN:
            raise
        lines.append(f"ERROR update_metadata: {exc}")
        return
    lines.append(f"UPDATED {key}")


def _trash(spec: dict[str, Any], writer: LocalApiWriter, lines: list[str]) -> None:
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
    lines.append(f"TRASHED {key}")
