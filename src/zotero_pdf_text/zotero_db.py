from __future__ import annotations

import hashlib
import re
import shutil
import contextlib
import sqlite3
import tempfile
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

from .identity import extract_year, normalize_doi, resolve_attachment_paths


@dataclass(frozen=True)
class AttachmentRecord:
    attachment_item_id: int
    attachment_key: str
    parent_item_id: int | None
    parent_key: str | None
    link_mode: int | None
    content_type: str | None
    zotero_path: str | None
    item_type: str | None
    title: str
    doi: str
    citation_key: str
    year: str
    venue: str
    creators: list[str]
    creator_surnames: list[str]
    # The attachment's library ("user" or "group"); None when the database does not say.
    library_type: str | None = None


def read_only_uri(db_path: Path, *, immutable: bool) -> str:
    """Build a SQLite `file:` URI that actually applies its query parameters.

    Interpolating a path into `f"file:{path}?mode=ro"` is wrong in a way that fails silently and
    dangerously. `as_posix()` normalises separators but escapes nothing, so a `#` anywhere in the
    path -- a perfectly legal directory name -- ends the URI and turns `?mode=ro` into part of a
    fragment. SQLite then opens the *truncated* path with its default read-write/create mode:
    it creates a stray file inside the user's Zotero folder, fails with `no such table`, and the
    caller sees an ordinary query error rather than a breached read-only guarantee. A `?` in the
    path misparses the same way.

    `as_uri()` percent-encodes, so the parameters survive. It requires an absolute path, hence
    the `resolve()`.

    Note what `mode=ro` alone does *not* buy: SQLite still creates the `-shm` (and an empty
    `-wal`) sidecar it needs to read a WAL database, inside the database's own directory. Only
    `immutable=1` avoids that, at the cost of not seeing the WAL at all. Callers that must
    neither write nor miss recent commits want `snapshot_for_reading` instead.
    """
    uri = Path(db_path).resolve().as_uri()
    return f"{uri}?mode=ro&immutable=1" if immutable else f"{uri}?mode=ro"


DOI_ROWS_SQL = """
        SELECT i.key AS key, iv.value AS doi_value
        FROM items i
        JOIN itemData id ON id.itemID = i.itemID
        JOIN itemDataValues iv ON iv.valueID = id.valueID
        JOIN fields f ON f.fieldID = id.fieldID
        WHERE f.fieldName = 'DOI'
          AND i.itemID NOT IN (SELECT itemID FROM deletedItems)
        """

PDF_ATTACHMENTS_SQL = """
        SELECT ai.key AS attachment_key,
               ia.path AS path,
               ia.contentType AS content_type
        FROM items pi
        JOIN itemAttachments ia ON ia.parentItemID = pi.itemID
        JOIN items ai ON ai.itemID = ia.itemID
        WHERE pi.key = ?
          AND (
            lower(coalesce(ia.contentType, '')) = 'application/pdf'
            OR substr(lower(coalesce(ia.path, '')), -4) = '.pdf'
          )
        """


def match_doi_rows(rows: Iterable[Mapping[str, object]], doi: str) -> str | None:
    """Return the key of the first row whose `doi_value` normalizes to `doi`, else None.

    Rows are mappings with `key` and `doi_value`, as `DOI_ROWS_SQL` yields them (from SQLite or
    from Zotero through debug-bridge).
    """
    needle = normalize_doi(doi)
    if not needle:
        return None
    for row in rows:
        if normalize_doi(str(row["doi_value"])) == needle:
            return str(row["key"])
    return None


def pdf_attachment_result(parent_key: str, rows: Iterable[Mapping[str, object]]) -> dict[str, object]:
    """Shape `PDF_ATTACHMENTS_SQL` rows (attachment_key, path, content_type) as check-pdf output."""
    attachments = [
        {
            "key": row["attachment_key"],
            "path": row["path"] or "",
            "content_type": row["content_type"] or "",
        }
        for row in rows
    ]
    return {"parent_key": parent_key, "found": len(attachments) > 0, "attachments": attachments}


def find_item_by_doi(doi: str, zotero_sqlite: Path) -> str | None:
    """Return the Zotero parent key for an item with the given DOI, or None if not found.

    Reads a hash-verified throwaway copy (`snapshot_for_reading`), so rows still in the WAL are
    seen and nothing is created next to the live database. Raises `SnapshotUnstableError`,
    `SnapshotUnsafeError` or `sqlite3.Error` when no consistent copy can be read; callers must
    treat that as "not checked", never as "no duplicate". The live, preferred path is
    `pre_write_checks.check_doi_duplicate`.
    """
    if not normalize_doi(doi):
        return None
    with snapshot_for_reading(zotero_sqlite) as snap:
        con = sqlite3.connect(snap)
        try:
            con.row_factory = sqlite3.Row
            rows = con.execute(DOI_ROWS_SQL).fetchall()
        finally:
            con.close()
    return match_doi_rows(rows, doi)


def check_pdf_attachment(parent_key: str, zotero_sqlite: Path) -> dict[str, object]:
    """Return PDF attachment info for a Zotero item key, read from a verified copy of the SQLite file.

    Like `find_item_by_doi`, reads through `snapshot_for_reading` (sees the WAL, writes nothing
    beside the live database) and raises when no consistent copy can be read. Trashed
    attachments still count as found. The live, preferred path is
    `pre_write_checks.check_existing_pdf`.
    """
    with snapshot_for_reading(zotero_sqlite) as snap:
        con = sqlite3.connect(snap)
        try:
            con.row_factory = sqlite3.Row
            rows = con.execute(PDF_ATTACHMENTS_SQL, (parent_key,)).fetchall()
        finally:
            con.close()
    return pdf_attachment_result(parent_key, rows)


@dataclass(frozen=True)
class ParentCandidateRecord:
    parent_key: str
    item_type: str | None
    title: str
    doi: str
    citation_key: str
    year: str
    venue: str
    creators: list[str]
    creator_surnames: list[str]
    had_stale_attachment: bool = False


def _attachment_path_resolves(zotero_path: str | None, linked_root: Path | None) -> bool:
    """True if any path `resolve_attachment_paths` derives from this attachment row exists on disk.

    An attachment row this tool does not resolve here is treated as resolving, so it is not
    reported as a stale/broken path it may not be. That includes every `storage:` path, on purpose:
    a stored file that is missing may only be waiting for a download.
    """
    paths = resolve_attachment_paths(zotero_path, linked_root)
    if not paths:
        return True
    return any(path.exists() for path in paths)


def load_items_without_pdf_attachment(
    zotero_sqlite: Path,
    linked_attachments: Path | None,
) -> list[ParentCandidateRecord]:
    """Return every non-deleted Zotero item with no *working* PDF attachment of its own.

    An item qualifies either because it has zero PDF attachment rows at all, or because every PDF
    attachment row it does have points at a path that no longer resolves to a real file on disk
    (moved/renamed/deleted outside Zotero's own management) -- `had_stale_attachment` distinguishes
    the two cases on the returned record. These are the only items an orphan PDF could plausibly
    belong to, so orphan-candidate discovery scores against this set rather than the whole library.
    Reads a verified throwaway copy (`snapshot_for_reading`), so items still in the WAL -- added
    while Zotero is running -- are included and nothing is created next to the live database.
    Raises `SnapshotUnstableError` or `SnapshotUnsafeError` when no consistent copy can be taken.
    """
    with snapshot_for_reading(zotero_sqlite) as snapshot:
        with contextlib.closing(sqlite3.connect(snapshot)) as con:
            return _load_items_without_pdf_attachment(con, linked_attachments)


def _load_items_without_pdf_attachment(
    con: sqlite3.Connection,
    linked_attachments: Path | None,
) -> list[ParentCandidateRecord]:
    con.row_factory = sqlite3.Row
    cur = con.cursor()
    all_items = cur.execute(
        """
        SELECT i.itemID AS item_id, i.key AS parent_key, it.typeName AS item_type
        FROM items i
        LEFT JOIN itemTypesCombined it ON it.itemTypeID = i.itemTypeID
        WHERE i.itemID NOT IN (SELECT itemID FROM deletedItems)
          AND (it.typeName IS NULL OR it.typeName NOT IN ('attachment', 'note'))
        """
    ).fetchall()
    pdf_attachment_rows = cur.execute(
        """
        SELECT ia.parentItemID AS parent_item_id, ia.path AS path
        FROM itemAttachments ia
        JOIN items ai ON ai.itemID = ia.itemID
        WHERE ia.parentItemID IS NOT NULL
          AND ai.itemID NOT IN (SELECT itemID FROM deletedItems)
          AND (
              lower(coalesce(ia.contentType, '')) = 'application/pdf'
              OR lower(coalesce(ia.path, '')) LIKE '%.pdf'
          )
        """
    ).fetchall()

    pdf_paths_by_item: dict[int, list[str]] = {}
    for row in pdf_attachment_rows:
        pdf_paths_by_item.setdefault(int(row["parent_item_id"]), []).append(row["path"] or "")

    qualifying_rows: list[sqlite3.Row] = []
    stale_by_item: dict[int, bool] = {}
    for row in all_items:
        item_id = int(row["item_id"])
        attachment_paths = pdf_paths_by_item.get(item_id, [])
        if not attachment_paths:
            qualifying_rows.append(row)
            stale_by_item[item_id] = False
        elif all(not _attachment_path_resolves(path, linked_attachments) for path in attachment_paths):
            qualifying_rows.append(row)
            stale_by_item[item_id] = True

    item_ids = sorted({int(row["item_id"]) for row in qualifying_rows})
    fields = _load_fields(cur, item_ids)
    creators = _load_creators(cur, item_ids)

    records: list[ParentCandidateRecord] = []
    for row in qualifying_rows:
        item_id = int(row["item_id"])
        item_fields = fields.get(item_id, {})
        item_creators = creators.get(item_id, [])
        surnames = [creator.split()[-1] for creator in item_creators if creator.split()]
        title = item_fields.get("title", "")
        if not row["parent_key"] or not title:
            continue
        records.append(
            ParentCandidateRecord(
                parent_key=row["parent_key"],
                item_type=row["item_type"],
                title=title,
                doi=normalize_doi(item_fields.get("DOI", "")),
                citation_key=_citation_key(item_fields),
                year=extract_year(item_fields.get("date", "")),
                venue=item_fields.get("publicationTitle", "")
                or item_fields.get("conferenceName", "")
                or item_fields.get("publisher", ""),
                creators=item_creators,
                creator_surnames=surnames,
                had_stale_attachment=stale_by_item.get(item_id, False),
            )
        )
    return records


def snapshot_database(source: Path, run_dir: Path) -> Path:
    """Keep a self-contained copy of the database's committed state as `run_dir/zotero.sqlite`."""
    return copy_committed_database(source, run_dir / "zotero.sqlite")


def copy_committed_database(source: Path, destination: Path) -> Path:
    """Write the committed state of `source`, WAL included, to the single file `destination`.

    Copying only the main file misses every transaction Zotero has committed since its last WAL
    checkpoint -- attachments added while Zotero is running -- so a mapper reading such a copy
    reports them as orphans or matches their PDFs to the wrong item by metadata. This reads
    through `snapshot_for_reading` (verified copy of the main file plus `-wal`/`-journal`) and
    then uses SQLite's backup API on that private copy, so the result is one consolidated file
    that needs no sidecars and nothing is ever opened next to the live database. Raises what
    `snapshot_for_reading` raises when no consistent copy can be taken.
    """
    # Sidecars too: a stale `-wal` left by an earlier run beside the same path must not be
    # replayed onto the fresh copy.
    for suffix in ("", "-wal", "-shm", "-journal"):
        Path(f"{destination}{suffix}").unlink(missing_ok=True)
    with snapshot_for_reading(source) as snapshot:
        with contextlib.closing(sqlite3.connect(snapshot)) as src, contextlib.closing(
            sqlite3.connect(destination)
        ) as dst:
            src.backup(dst)
            # The backup copies Zotero's WAL journal mode with page 1. Rollback mode is what
            # makes the copy one file: a later `mode=ro` reader then creates no `-wal`/`-shm`.
            dst.execute("PRAGMA journal_mode=DELETE")
    return destination


# The `-wal` and the `-journal` are both here because a database is in one journalling mode or
# the other and the snapshot cannot assume which. They matter for opposite reasons: the `-wal`
# holds committed data the main file does not have yet, while the `-journal` holds the *undo*
# bytes for uncommitted data the main file already does have. In rollback mode SQLite spills
# dirty pages into the main database before the commit, so a copy taken without the journal
# exposes a transaction that may never land -- and passes `PRAGMA integrity_check`, because the
# file is structurally fine and only the data is wrong. Carried along, the journal is hot in the
# copy and SQLite rolls it back on open, which is exactly the committed state the audit wants.
#
# The `-shm` is deliberately absent. It is the WAL index: transient cache and lock state that
# SQLite reconstructs from the `-wal` whenever the first connection opens a database, so copying
# it preserves no content. It does, however, churn on plain *reader* activity, which would make
# a stability check on it fail for reasons that have nothing to do with the data.
_SNAPSHOT_SUFFIXES = ("", "-wal", "-journal")


# A rollback journal is not inert data. Its trailer can name a *super-journal*: the file SQLite
# uses to commit a transaction spanning several attached databases. When SQLite opens a database
# whose journal is hot it follows that name, and `pager_delmaster` deletes the file it points to
# once no database still references it. The name is an absolute path written by whoever wrote the
# journal, so it can point anywhere this process can reach, and copying the journal into a
# private staging directory does not confine the effect there -- the path travels inside the
# file. Reproduced against SQLite 3.45.1 through `snapshot_for_reading`: the copy read back
# correctly and a file outside the staging directory was deleted.
# https://sqlite.org/bugs/forumpost/0903b836fdae69784a53ebb31a697a6cf025b2c4f0232054fd992c74ee4aaefc
#
# So such a journal is refused rather than handed to SQLite. The layout is the one SQLite's own
# `readMasterJournal` reads, at the very end of the file:
#
#     [name][4-byte name length][4-byte checksum][8-byte journal magic]
_JOURNAL_MAGIC = b"\xd9\xd5\x05\xf9\x20\xa1\x63\xd7"


def _names_super_journal(journal: Path) -> bool:
    """Whether this rollback journal carries a super-journal pathname.

    The checksum is deliberately not validated and the name is never resolved. This is a
    refusal, not a parse: refusing a journal SQLite would have ignored costs one unavailable
    inventory, while accepting one it would have followed costs a deleted file. An unreadable
    journal is refused for the same reason -- not being able to look is not the same as
    having looked and found nothing.
    """
    try:
        size = journal.stat().st_size
    except FileNotFoundError:
        # No journal at all, which is the ordinary case for a WAL database.
        return False
    except OSError:
        return True
    if size < 16:
        return False
    try:
        with open(journal, "rb") as handle:
            handle.seek(size - 16)
            trailer = handle.read(16)
    except OSError:
        return True
    if len(trailer) != 16 or trailer[8:] != _JOURNAL_MAGIC:
        return False
    return int.from_bytes(trailer[:4], "big") != 0


class SnapshotUnsafeError(RuntimeError):
    """The database's journal would make SQLite touch files outside the snapshot."""


class SnapshotUnstableError(RuntimeError):
    """The database would not hold still long enough to be copied coherently."""


@contextlib.contextmanager
def snapshot_for_reading(db_path: Path, *, attempts: int = 3) -> Iterator[Path]:
    """Yield a throwaway copy of a SQLite database, leaving the original's directory untouched.

    The only way to read a live Zotero database without writing anything near it. Neither URI
    mode is sufficient on its own:

    * `mode=ro` forbids writes to the database but still creates the `-shm` (and an empty
      `-wal`) that any reader of a WAL database needs -- new files inside the user's Zotero
      folder, which `audit-library` promises not to produce.
    * `mode=ro&immutable=1` creates nothing, but ignores the WAL entirely. That is not merely
      staler: when the data lives in an uncheckpointed WAL, the query fails outright.

    Copying sidesteps both. The copy is opened read-write, where recovery, rollback and
    checkpointing are harmless because the file is ours and about to be deleted -- and are in
    fact the point, since they are what turns the copied files into committed state. The `-wal`
    and `-journal` are copied alongside the main database: see `_SNAPSHOT_SUFFIXES` for why both
    are needed and why the `-shm` is not.

    A file-level copy of a database being written is *not* a transactionally consistent
    snapshot. The files are copied one after another, so a checkpoint landing between them can
    leave a main database and a `-wal` that were never a matching pair, and SQLite's per-frame
    checksums do not detect that -- they validate each frame, not that the frames apply to the
    base they were copied beside. The result can be wrong rather than merely unreadable.

    So the copy is verified rather than assumed: after copying, the copy's bytes are hashed and
    compared against the source's, and any mismatch discards the copy and retries. Size and
    modification time are not enough. A checkpoint rewrites existing pages in place, so the main
    database can change content while keeping its exact size, and timestamp granularity is a
    filesystem property rather than a guarantee. Equal digests for both files establish what is
    actually needed: that the copy holds the same bytes the source held.

    The residual window is narrow and worth naming. The two hashes are taken one after another,
    so a source that changed and changed back between them would pass; and the comparison is
    against the source as it stood after the copy, which is the state the copy is required to
    match. SQLite's backup API or `VACUUM INTO` would hold a proper read transaction and remove
    it, but both require opening the live database, which creates the `-shm` this whole
    approach exists to avoid. Given a read-only audit of someone's library, a revert-in-flight
    window is the better trade than a guaranteed write into their Zotero folder.

    A journal naming a super-journal is refused outright rather than read: see
    `_names_super_journal` for why giving one to SQLite is not a stale-data problem but a
    file-deletion one. A transaction spanning attached databases is therefore reported as an
    unavailable inventory rather than read as though it had committed.

    The Library Audit section of `docs/data-dictionary.md` carries the full list, including the
    configurations no test here covers and why this path is kept over the alternatives.

    If the database will not hold still, this raises rather than returning a copy it could not
    vouch for, and the audit reports the inventory as unavailable -- a stated gap, never a quiet
    guess.
    """
    staging = Path(tempfile.mkdtemp(prefix="zotero-snapshot-"))
    try:
        destination = staging / "zotero.sqlite"
        for _attempt in range(attempts):
            for suffix in _SNAPSHOT_SUFFIXES:
                sidecar = Path(f"{db_path}{suffix}")
                if sidecar.is_file():
                    shutil.copy2(sidecar, Path(f"{destination}{suffix}"))
            # Before anything opens the copy. The journal in staging is the one SQLite would
            # act on, so it is the one that has to be cleared -- checking the source instead
            # would leave a window between the look and the copy.
            if _names_super_journal(Path(f"{destination}-journal")):
                raise SnapshotUnsafeError(
                    f"{db_path} has a rollback journal that names a super-journal. Opening a "
                    "copy of it would make SQLite follow that name and delete the file it "
                    "points to, which need not be inside the snapshot, so no copy was taken. "
                    "Close Zotero and re-run; if it persists, that journal is not one an "
                    "ordinary Zotero session wrote."
                )
            if _digests(destination) == _digests(db_path):
                yield destination
                return
            # The copy does not hold the bytes the source holds, so it may pair a main database
            # and a WAL that never belonged together. Discard it rather than query it.
            for suffix in _SNAPSHOT_SUFFIXES:
                Path(f"{destination}{suffix}").unlink(missing_ok=True)
        raise SnapshotUnstableError(
            f"{db_path} kept changing while it was being copied ({attempts} attempts), so no "
            "copy could be verified against it. Close Zotero, or re-run when it is idle."
        )
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _digests(db_path: Path) -> dict[str, str | None]:
    """SHA-256 of the database and its journalling sidecars, or None where a file is absent.

    `None` is a meaningful value rather than a gap: a `-wal` present on one side and absent on
    the other is exactly the checkpoint that would make a copy incoherent, so it has to compare
    unequal rather than be skipped.

    The `-journal` is hashed for consistency rather than because it catches anything on its own.
    A rollback journal only matters in conjunction with dirty pages already spilled into the
    main database, and any such spill, commit or rollback moves the main file's digest too --
    which is the comparison that actually detects the tear. Removing the journal from this
    comparison alone does not fail any test here, and no fixture was invented to pretend
    otherwise.
    """
    marks: dict[str, str | None] = {}
    for suffix in _SNAPSHOT_SUFFIXES:
        digest = hashlib.sha256()
        try:
            with open(f"{db_path}{suffix}", "rb") as handle:
                for block in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(block)
        except OSError:
            marks[suffix] = None
        else:
            marks[suffix] = digest.hexdigest()
    return marks


def load_attachment_records(db_path: Path) -> list[AttachmentRecord]:
    """Load every PDF attachment Zotero knows about.

    Opens read-write, so callers must pass a copy rather than a user's live database --
    `mapper` passes its own snapshot, and the audit uses `snapshot_for_reading`. A read-write
    connection is not made harmless by issuing only SELECTs: SQLite checkpoints and recovers on
    open and on close, rewriting the main database and discarding the WAL.
    """
    # Closed on every path, not just the happy one. A query that raises here -- an empty file, a
    # schema this build does not know -- previously leaked the handle until garbage collection,
    # which on Windows keeps a lock on someone's live Zotero database.
    with contextlib.closing(sqlite3.connect(db_path)) as con:
        return _load_attachment_records(con)


def _load_attachment_records(con: sqlite3.Connection) -> list[AttachmentRecord]:
    con.row_factory = sqlite3.Row
    cur = con.cursor()
    # Real Zotero databases have both; a database without them still loads, type unknown.
    has_libraries = "libraryID" in _columns(cur, "items") and {"libraryID", "type"} <= _columns(cur, "libraries")
    library_type = "lib.type" if has_libraries else "NULL"
    library_join = "LEFT JOIN libraries lib ON lib.libraryID = ai.libraryID" if has_libraries else ""
    rows = cur.execute(
        f"""
        SELECT
            {library_type} AS library_type,
            ia.itemID AS attachment_item_id,
            ai.key AS attachment_key,
            ia.parentItemID AS parent_item_id,
            pi.key AS parent_key,
            ia.linkMode AS link_mode,
            ia.contentType AS content_type,
            ia.path AS zotero_path,
            it.typeName AS item_type
        FROM itemAttachments ia
        JOIN items ai ON ai.itemID = ia.itemID
        LEFT JOIN items pi ON pi.itemID = ia.parentItemID
        LEFT JOIN itemTypesCombined it ON it.itemTypeID = pi.itemTypeID
        {library_join}
        WHERE (
            lower(coalesce(ia.contentType, '')) IN ('application/pdf', 'application/epub+zip')
            OR lower(coalesce(ia.path, '')) LIKE '%.pdf'
            OR lower(coalesce(ia.path, '')) LIKE '%.epub'
        )
          AND ai.itemID NOT IN (SELECT itemID FROM deletedItems)
          AND (ia.parentItemID IS NULL OR ia.parentItemID NOT IN (SELECT itemID FROM deletedItems))
        """
    ).fetchall()

    parent_ids = sorted({row["parent_item_id"] for row in rows if row["parent_item_id"] is not None})
    fields = _load_fields(cur, parent_ids)
    creators = _load_creators(cur, parent_ids)

    records: list[AttachmentRecord] = []
    for row in rows:
        parent_id = row["parent_item_id"]
        item_fields = fields.get(parent_id, {})
        item_creators = creators.get(parent_id, [])
        surnames = [creator.split()[-1] for creator in item_creators if creator.split()]
        date = item_fields.get("date", "")
        records.append(
            AttachmentRecord(
                attachment_item_id=int(row["attachment_item_id"]),
                attachment_key=row["attachment_key"] or "",
                parent_item_id=parent_id,
                parent_key=row["parent_key"],
                link_mode=row["link_mode"],
                content_type=row["content_type"],
                zotero_path=row["zotero_path"],
                item_type=row["item_type"],
                title=item_fields.get("title", ""),
                doi=normalize_doi(item_fields.get("DOI", "")),
                citation_key=_citation_key(item_fields),
                year=extract_year(date),
                venue=item_fields.get("publicationTitle", "")
                or item_fields.get("conferenceName", "")
                or item_fields.get("publisher", ""),
                creators=item_creators,
                creator_surnames=surnames,
                library_type=row["library_type"],
            )
        )
    return records


def _columns(cur: sqlite3.Cursor, table: str) -> set[str]:
    return {row[1] for row in cur.execute(f"PRAGMA table_info({table})").fetchall()}


def _load_fields(cur: sqlite3.Cursor, item_ids: list[int]) -> dict[int, dict[str, str]]:
    if not item_ids:
        return {}
    placeholders = ",".join("?" for _ in item_ids)
    rows = cur.execute(
        f"""
        SELECT id.itemID, f.fieldName, v.value
        FROM itemData id
        JOIN fieldsCombined f ON f.fieldID = id.fieldID
        JOIN itemDataValues v ON v.valueID = id.valueID
        WHERE id.itemID IN ({placeholders})
        """,
        item_ids,
    ).fetchall()
    result: dict[int, dict[str, str]] = {}
    for row in rows:
        result.setdefault(int(row["itemID"]), {})[row["fieldName"]] = row["value"] or ""
    return result


def _citation_key(item_fields: dict[str, str]) -> str:
    citation_key = (item_fields.get("citationKey") or "").strip()
    if citation_key:
        return citation_key
    extra = item_fields.get("extra") or ""
    match = re.search(r"(?im)^\s*Citation Key:\s*(\S+)\s*$", extra)
    return match.group(1).strip() if match else ""


def _load_creators(cur: sqlite3.Cursor, item_ids: list[int]) -> dict[int, list[str]]:
    if not item_ids:
        return {}
    placeholders = ",".join("?" for _ in item_ids)
    rows = cur.execute(
        f"""
        SELECT ic.itemID, c.firstName, c.lastName
        FROM itemCreators ic
        JOIN creators c ON c.creatorID = ic.creatorID
        WHERE ic.itemID IN ({placeholders})
        ORDER BY ic.itemID, ic.orderIndex
        """,
        item_ids,
    ).fetchall()
    result: dict[int, list[str]] = {}
    for row in rows:
        name = " ".join(part for part in [row["firstName"], row["lastName"]] if part).strip()
        if name:
            result.setdefault(int(row["itemID"]), []).append(name)
    return result
