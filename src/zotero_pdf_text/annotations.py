"""Zotero PDF annotations (highlights, underlines, notes) as a read-only, searchable store.

Zotero keeps annotations in `itemAnnotations`, one row per annotation, as child items of the
attachment they mark. They are read here from a verified copy of `zotero.sqlite`
(`snapshot_for_reading`), never from the live database or Zotero's API, and written to a store of
their own beside the index pointer: `<index root>/zotero_annotations.sqlite`. Keeping them out of
the full-text index means annotations refresh on their own schedule (they change far more often
than PDFs) and the index schema does not change.

Only the columns every supported release has are read (Zotero 10 added `textNormalized` and
`commentNormalized`). Raw `position` JSON, ink paths and image annotations' pixels are never
stored: only the physical page the position names.

Annotation text and comments are the user's own notes, possibly other people's in a group
library: store and return them, but never put them in an error message or a log line.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ._atomic import replace_with_retry
from .fts import DEFAULT_NEAR_DISTANCE, FTS_TOKENIZER, _match_query, _normalized_terms, parse_query_terms
from .search_text import normalize_for_search
from .zotero_db import _load_fields, read_only_uri, snapshot_for_reading
from .zotero_version import read_zotero_db_version_at

ANNOTATION_STORE_NAME = "zotero_annotations.sqlite"
STORE_SCHEMA_VERSION = 1

# Zotero.Annotations.ANNOTATION_TYPE_* (chrome/content/zotero/xpcom/annotations.js).
ANNOTATION_TYPES = {1: "highlight", 2: "note", 3: "image", 4: "ink", 5: "underline", 6: "text"}
ANNOTATION_TYPE_NAMES = tuple(ANNOTATION_TYPES.values())
UNKNOWN_TYPE = "unknown"

# Zotero.Annotations.COLORS: the reader's built-in palette, so "yellow" can stand for its hex.
# A colour outside the palette (set by another tool, or imported) is still filterable by hex.
COLOR_NAMES = {
    "yellow": "#ffd400",
    "red": "#ff6666",
    "green": "#5fb236",
    "blue": "#2ea8e5",
    "purple": "#a28ae5",
    "magenta": "#e56eee",
    "orange": "#f19837",
    "gray": "#aaaaaa",
}
_HEX_COLOR_RE = re.compile(r"#?([0-9a-fA-F]{6})")

# Per-field cap, so one very long highlight or comment cannot crowd out the rest of a response.
MAX_ANNOTATION_FIELD_CHARS = 3_000
# 20 annotations at both caps stay well inside the MCP response limit even in multi-byte scripts.
MAX_ANNOTATION_RESULTS = 20
MAX_TAG_CHARS = 255

_ANNOTATIONS_SQL = """
    SELECT
        an.itemID AS annotation_item_id,
        ai.key AS annotation_key,
        ai.libraryID AS library_id,
        ai.dateModified AS date_modified,
        att.key AS attachment_key,
        ia.parentItemID AS parent_item_id,
        par.key AS parent_key,
        an.type AS type_code,
        an.authorName AS author_name,
        an.text AS text,
        an.comment AS comment,
        an.color AS color,
        an.pageLabel AS page_label,
        an.sortIndex AS sort_index,
        an.position AS position,
        an.isExternal AS is_external
    FROM itemAnnotations an
    JOIN items ai ON ai.itemID = an.itemID
    JOIN itemAttachments ia ON ia.itemID = an.parentItemID
    JOIN items att ON att.itemID = ia.itemID
    LEFT JOIN items par ON par.itemID = ia.parentItemID
    WHERE (
        lower(coalesce(ia.contentType, '')) = 'application/pdf'
        OR lower(coalesce(ia.path, '')) LIKE '%.pdf'
    )
      AND an.itemID NOT IN (SELECT itemID FROM deletedItems)
      AND ia.itemID NOT IN (SELECT itemID FROM deletedItems)
      AND (ia.parentItemID IS NULL OR ia.parentItemID NOT IN (SELECT itemID FROM deletedItems))
    ORDER BY ai.libraryID, att.key, an.sortIndex, an.itemID
"""

# PDF attachment keys held by more than one library (trashed ones included: they still exist).
_SHARED_ATTACHMENT_KEYS_SQL = """
    SELECT att.key
    FROM itemAttachments ia
    JOIN items att ON att.itemID = ia.itemID
    WHERE lower(coalesce(ia.contentType, '')) = 'application/pdf'
       OR lower(coalesce(ia.path, '')) LIKE '%.pdf'
    GROUP BY att.key
    HAVING count(DISTINCT att.libraryID) > 1
"""


class AnnotationStoreUnavailableError(LookupError):
    """No annotation store exists beside the index: annotations were never refreshed."""


class AnnotationStoreUnsupportedError(RuntimeError):
    """The annotation store was written by a different schema version; refresh it."""


@dataclass(frozen=True)
class AnnotationRecord:
    annotation_key: str
    library_id: int
    attachment_key: str
    parent_key: str
    title: str
    type: str
    text: str
    text_truncated: bool
    comment: str
    comment_truncated: bool
    color: str
    page_label: str
    pdf_page_start: int | None
    pdf_page_end: int | None
    sort_index: str
    tags: tuple[str, ...]
    author: str
    date_modified: str
    external: bool
    # Zotero keys are unique only within one library, and the full-text index records no library.
    # True when another library has a PDF attachment with the same key, so index membership (and
    # which PDF the key names there) cannot be established from the key alone.
    attachment_key_shared: bool = False


@dataclass(frozen=True)
class AnnotationRefreshSummary:
    store: str
    annotations: int
    attachments: int
    refreshed_at: str
    zotero_version: dict[str, object]

    def to_dict(self) -> dict[str, object]:
        return {
            "store": self.store,
            "annotations": self.annotations,
            "attachments": self.attachments,
            "refreshed_at": self.refreshed_at,
            "zotero_version": self.zotero_version,
        }


@dataclass(frozen=True)
class AnnotationStoreStatus:
    refreshed_at: str
    annotations: int
    attachments: int


def annotation_store_path(index_root: Path) -> Path:
    """The one place the store's location is decided, for the CLI and the server alike."""
    return Path(index_root) / ANNOTATION_STORE_NAME


def pdf_pages_from_position(position: object) -> tuple[int | None, int | None]:
    """Physical 1-based PDF pages from Zotero's position JSON, or (None, None) when it has none.

    `pageIndex` is 0-based; a highlight that runs onto the next page carries `nextPageRects`.
    EPUB and snapshot annotations use other position shapes and have no page.
    """
    try:
        data = json.loads(position) if isinstance(position, str) else None
    except ValueError:
        return None, None
    if not isinstance(data, dict):
        return None, None
    index = data.get("pageIndex")
    if isinstance(index, bool) or not isinstance(index, int) or index < 0:
        return None, None
    start = index + 1
    return start, start + 1 if data.get("nextPageRects") else start


def read_annotations(snapshot: Path) -> list[AnnotationRecord]:
    """Every live annotation on a PDF attachment, from a *copy* of zotero.sqlite.

    Opens read-write (recovery on open is what makes a copied WAL readable), so never pass the
    user's live database: `refresh_annotation_store` passes a `snapshot_for_reading` copy.
    """
    with contextlib.closing(sqlite3.connect(snapshot)) as con:
        con.row_factory = sqlite3.Row
        # sqlite3's own decode error quotes the offending value, which here is the user's
        # annotation text; replacing undecodable bytes keeps that text out of every message.
        con.text_factory = lambda value: value.decode("utf-8", "replace")
        tables ={row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if "itemAnnotations" not in tables:
            return []
        rows = con.execute(_ANNOTATIONS_SQL).fetchall()
        if not rows:
            return []
        cur = con.cursor()
        parent_ids = sorted({int(row["parent_item_id"]) for row in rows if row["parent_item_id"] is not None})
        titles = {
            item_id: fields.get("title", "")
            for chunk in _chunks(parent_ids)
            for item_id, fields in _load_fields(cur, chunk).items()
        }
        annotation_ids = [int(row["annotation_item_id"]) for row in rows]
        tags = _load_tags(cur, annotation_ids)
        group_authors = _load_group_authors(cur, annotation_ids, tables)
        shared_keys = {str(key) for (key,) in con.execute(_SHARED_ATTACHMENT_KEYS_SQL)}

    records: list[AnnotationRecord] = []
    for row in rows:
        item_id = int(row["annotation_item_id"])
        text, text_truncated = _capped(row["text"])
        comment, comment_truncated = _capped(row["comment"])
        start, end = pdf_pages_from_position(row["position"])
        parent_id = row["parent_item_id"]
        records.append(
            AnnotationRecord(
                annotation_key=row["annotation_key"] or "",
                library_id=int(row["library_id"]),
                attachment_key=row["attachment_key"] or "",
                parent_key=row["parent_key"] or "",
                title=titles.get(int(parent_id), "") if parent_id is not None else "",
                type=ANNOTATION_TYPES.get(row["type_code"], UNKNOWN_TYPE),
                text=text,
                text_truncated=text_truncated,
                comment=comment,
                comment_truncated=comment_truncated,
                color=normalize_color(row["color"] or "") or "",
                page_label=str(row["page_label"] or ""),
                pdf_page_start=start,
                pdf_page_end=end,
                sort_index=str(row["sort_index"] or ""),
                tags=tuple(tags.get(item_id, ())),
                # Zotero's own rule (Zotero.Annotations.toJSON): an imported annotation names its
                # author; one made in a group library is credited to the user who created it.
                author=str(row["author_name"] or group_authors.get(item_id, "")),
                date_modified=str(row["date_modified"] or ""),
                external=bool(row["is_external"]),
                attachment_key_shared=(row["attachment_key"] or "") in shared_keys,
            )
        )
    return records


def refresh_annotation_store(zotero_sqlite: Path, index_root: Path) -> AnnotationRefreshSummary:
    """Read annotations from a verified copy of zotero.sqlite and replace the store in one step.

    Writes only the store beside the index pointer; Zotero's folder gets nothing (see
    `snapshot_for_reading`). A failure leaves the previous store untouched.
    """
    if not Path(zotero_sqlite).is_file():
        # sqlite3.connect would create the file: never let that happen inside a Zotero folder.
        raise FileNotFoundError(f"No Zotero database at {zotero_sqlite}")
    with snapshot_for_reading(Path(zotero_sqlite)) as snapshot:
        records = read_annotations(snapshot)
        version = read_zotero_db_version_at(snapshot).to_dict()
        # The deprecation sentence depends on today's date; library_status reports it fresh.
        version.pop("deprecation", None)
    store = annotation_store_path(index_root)
    store.parent.mkdir(parents=True, exist_ok=True)
    refreshed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    attachments = len({(record.library_id, record.attachment_key) for record in records})
    tmp_path = store.with_name(f".{store.name}.tmp-{os.getpid()}")
    tmp_path.unlink(missing_ok=True)
    try:
        with contextlib.closing(sqlite3.connect(tmp_path)) as con:
            _write_store(con, records)
            con.executemany(
                "INSERT INTO store_info (key, value) VALUES (?, ?)",
                [
                    ("schema_version", str(STORE_SCHEMA_VERSION)),
                    ("refreshed_at", refreshed_at),
                    ("annotations", str(len(records))),
                    ("attachments", str(attachments)),
                    ("zotero_version", json.dumps(version, sort_keys=True)),
                ],
            )
            con.commit()
        replace_with_retry(tmp_path, store)
    finally:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
    return AnnotationRefreshSummary(
        store=str(store),
        annotations=len(records),
        attachments=attachments,
        refreshed_at=refreshed_at,
        zotero_version=version,
    )


def annotation_store_status(index_root: Path) -> AnnotationStoreStatus:
    with _connect_store(index_root) as con:
        info = _store_info(con)
    return AnnotationStoreStatus(
        refreshed_at=info.get("refreshed_at", ""),
        annotations=int(info.get("annotations") or 0),
        attachments=int(info.get("attachments") or 0),
    )


def normalize_color(value: str) -> str | None:
    """A palette name or a six-digit hex (with or without '#') as Zotero's lowercase '#rrggbb'."""
    value = value.strip().lower()
    if value in COLOR_NAMES:
        return COLOR_NAMES[value]
    match = _HEX_COLOR_RE.fullmatch(value)
    return f"#{match.group(1).lower()}" if match else None


def color_name(hex_color: str) -> str:
    """The palette name of a colour, or '' when it is not one of Zotero's built-in colours."""
    for name, value in COLOR_NAMES.items():
        if value == hex_color:
            return name
    return ""


def search_annotations(
    index_root: Path,
    *,
    query: str | None = None,
    search_mode: str = "all_terms",
    colors: tuple[str, ...] = (),
    types: tuple[str, ...] = (),
    tags: tuple[str, ...] = (),
    attachment_key: str | None = None,
    parent_key: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[AnnotationRecord], bool, str]:
    """Annotations matching every given filter, whether more follow, and the store's refresh time.

    The refresh time is read on the same connection as the rows, so it describes them even when
    a refresh replaces the store mid-request.

    With a query, text and comment are matched through the same term handling as the full-text
    index and results are ranked; without one, they come in document order per attachment.
    `colors` must already be normalised hex values, `types` names from ANNOTATION_TYPE_NAMES.
    """
    where: list[str] = []
    params: list[object] = []
    if colors:
        where.append(f"a.color IN ({','.join('?' for _ in colors)})")
        params.extend(colors)
    if types:
        where.append(f"a.type IN ({','.join('?' for _ in types)})")
        params.extend(types)
    for tag in tags:
        where.append("EXISTS (SELECT 1 FROM annotation_tags t WHERE t.annotation_id = a.annotation_id AND t.tag = ?)")
        params.append(tag.casefold())
    if attachment_key:
        where.append("a.attachment_key = ?")
        params.append(attachment_key)
    if parent_key:
        where.append("a.parent_key = ?")
        params.append(parent_key)
    order = "a.library_id, a.attachment_key, a.sort_index, a.annotation_id"
    source = "annotations a"
    if query is not None:
        terms, _ = _normalized_terms(parse_query_terms(query, search_mode), search_mode, {})
        source = "annotations_fts f JOIN annotations a ON a.annotation_id = f.rowid"
        where.insert(0, "annotations_fts MATCH ?")
        params.insert(0, _match_query(terms, search_mode, near_distance=DEFAULT_NEAR_DISTANCE))
        order = f"bm25(annotations_fts), {order}"
    sql = f"SELECT a.* FROM {source}"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += f" ORDER BY {order} LIMIT ? OFFSET ?"
    params.extend([limit + 1, offset])
    with _connect_store(index_root) as con:
        rows = con.execute(sql, params).fetchall()
        records = [_record_from_row(con, row) for row in rows[:limit]]
        refreshed_at = _store_info(con).get("refreshed_at", "")
    return records, len(rows) > limit, refreshed_at


# -- store layout -------------------------------------------------------------------------------


def _write_store(con: sqlite3.Connection, records: list[AnnotationRecord]) -> None:
    con.executescript(
        """
        CREATE TABLE store_info (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE annotations (
            annotation_id INTEGER PRIMARY KEY,
            annotation_key TEXT NOT NULL,
            library_id INTEGER NOT NULL,
            attachment_key TEXT NOT NULL,
            parent_key TEXT NOT NULL,
            title TEXT NOT NULL,
            type TEXT NOT NULL,
            text TEXT NOT NULL,
            text_truncated INTEGER NOT NULL,
            comment TEXT NOT NULL,
            comment_truncated INTEGER NOT NULL,
            color TEXT NOT NULL,
            page_label TEXT NOT NULL,
            pdf_page_start INTEGER,
            pdf_page_end INTEGER,
            sort_index TEXT NOT NULL,
            author TEXT NOT NULL,
            date_modified TEXT NOT NULL,
            external INTEGER NOT NULL,
            attachment_key_shared INTEGER NOT NULL
        );
        CREATE INDEX annotations_attachment_idx ON annotations(attachment_key);
        CREATE INDEX annotations_parent_idx ON annotations(parent_key);
        CREATE TABLE annotation_tags (
            annotation_id INTEGER NOT NULL REFERENCES annotations(annotation_id),
            tag TEXT NOT NULL,
            display TEXT NOT NULL
        );
        CREATE INDEX annotation_tags_idx ON annotation_tags(tag, annotation_id);
        """
    )
    # Same tokenizer and normalization as chunks_fts, so a query matches here as it does there.
    con.execute(f"CREATE VIRTUAL TABLE annotations_fts USING fts5(text, comment, tokenize='{FTS_TOKENIZER}')")
    for annotation_id, record in enumerate(records, start=1):
        con.execute(
            "INSERT INTO annotations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                annotation_id,
                record.annotation_key,
                record.library_id,
                record.attachment_key,
                record.parent_key,
                record.title,
                record.type,
                record.text,
                int(record.text_truncated),
                record.comment,
                int(record.comment_truncated),
                record.color,
                record.page_label,
                record.pdf_page_start,
                record.pdf_page_end,
                record.sort_index,
                record.author,
                record.date_modified,
                int(record.external),
                int(record.attachment_key_shared),
            ),
        )
        con.executemany(
            "INSERT INTO annotation_tags VALUES (?, ?, ?)",
            [(annotation_id, tag.casefold(), tag) for tag in record.tags],
        )
        con.execute(
            "INSERT INTO annotations_fts (rowid, text, comment) VALUES (?, ?, ?)",
            (annotation_id, normalize_for_search(record.text), normalize_for_search(record.comment)),
        )


@contextlib.contextmanager
def _connect_store(index_root: Path):
    """Open the store read-only for one request and close it, so a refresh can replace it."""
    store = annotation_store_path(index_root)
    if not store.is_file():
        raise AnnotationStoreUnavailableError(ANNOTATION_STORE_NAME)
    con = sqlite3.connect(read_only_uri(store, immutable=False), uri=True)
    try:
        con.row_factory = sqlite3.Row
        try:
            version = _store_info(con).get("schema_version")
        except sqlite3.DatabaseError:
            version = None
        if version != str(STORE_SCHEMA_VERSION):
            raise AnnotationStoreUnsupportedError(ANNOTATION_STORE_NAME)
        yield con
    finally:
        con.close()


def _store_info(con: sqlite3.Connection) -> dict[str, str]:
    return {row[0]: row[1] for row in con.execute("SELECT key, value FROM store_info")}


def _record_from_row(con: sqlite3.Connection, row: sqlite3.Row) -> AnnotationRecord:
    tags = tuple(
        tag
        for (tag,) in con.execute(
            "SELECT display FROM annotation_tags WHERE annotation_id = ? ORDER BY display",
            (row["annotation_id"],),
        )
    )
    return AnnotationRecord(
        annotation_key=row["annotation_key"],
        library_id=int(row["library_id"]),
        attachment_key=row["attachment_key"],
        parent_key=row["parent_key"],
        title=row["title"],
        type=row["type"],
        text=row["text"],
        text_truncated=bool(row["text_truncated"]),
        comment=row["comment"],
        comment_truncated=bool(row["comment_truncated"]),
        color=row["color"],
        page_label=row["page_label"],
        pdf_page_start=row["pdf_page_start"],
        pdf_page_end=row["pdf_page_end"],
        sort_index=row["sort_index"],
        tags=tags,
        author=row["author"],
        date_modified=row["date_modified"],
        external=bool(row["external"]),
        attachment_key_shared=bool(row["attachment_key_shared"]),
    )


# -- Zotero reads -------------------------------------------------------------------------------


def _capped(value: object) -> tuple[str, bool]:
    text = str(value or "")
    if len(text) > MAX_ANNOTATION_FIELD_CHARS:
        return text[:MAX_ANNOTATION_FIELD_CHARS], True
    return text, False


def _load_tags(cur: sqlite3.Cursor, item_ids: list[int]) -> dict[int, list[str]]:
    result: dict[int, list[str]] = {}
    for chunk in _chunks(item_ids):
        rows = cur.execute(
            f"""
            SELECT it.itemID, t.name
            FROM itemTags it JOIN tags t ON t.tagID = it.tagID
            WHERE it.itemID IN ({','.join('?' for _ in chunk)})
            ORDER BY it.itemID, t.name
            """,
            chunk,
        ).fetchall()
        for item_id, name in rows:
            if name:
                result.setdefault(int(item_id), []).append(str(name)[:MAX_TAG_CHARS])
    return result


def _load_group_authors(cur: sqlite3.Cursor, item_ids: list[int], tables: set[str]) -> dict[int, str]:
    if not {"groupItems", "users"} <= tables:
        return {}
    result: dict[int, str] = {}
    for chunk in _chunks(item_ids):
        rows = cur.execute(
            f"""
            SELECT gi.itemID, u.name
            FROM groupItems gi JOIN users u ON u.userID = gi.createdByUserID
            WHERE gi.itemID IN ({','.join('?' for _ in chunk)})
            """,
            chunk,
        ).fetchall()
        result.update({int(item_id): str(name) for item_id, name in rows if name})
    return result


def _chunks(values: list[int], size: int = 500) -> list[list[int]]:
    """Batches below SQLite's host-parameter limit (999 on older builds)."""
    return [values[i : i + size] for i in range(0, len(values), size)]
