"""Transactional derived-index artifacts: immutable generations plus an atomic pointer.

Derived full-text output (the JSONL sidecar and its SQLite FTS database) is published as an
immutable *generation* directory under ``<index_root>/versions/<generation-id>/`` containing
``index.jsonl``, ``index.sqlite``, and an ``artifact_manifest.json`` with checksums and build
parameters. ``<index_root>/current.json`` is the sole publication pointer: it names exactly one
validated generation (plus the prior one retained for rollback) and is only ever replaced
atomically. Readers resolve the pointer and open that generation's SQLite database; a failed or
interrupted build therefore can never take the previously published index offline.

The pointer stores only a strictly validated relative generation ID, never a filesystem path, and
every reader containment-checks the resolved directory beneath ``versions/`` before opening
SQLite. Writers record a small publish journal immediately before swapping the pointer so an
interruption between "generation validated" and "pointer replaced" is recovered deterministically
by the next writer run (readers never attempt recovery).

Manifest-based publications can also install accepted conversions as immutable library revisions.
Previously indexed files remain unchanged before and after the pointer commits. Writer recovery
removes only unpublished revisions when the old generation is still current.
"""

from __future__ import annotations

import contextlib
import csv
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, cast

from ._atomic import replace_with_retry
from .catalog import write_output_guides
from .zotero_db import read_only_uri
from .fts import CHUNKING_STRATEGY, COMPATIBLE_CHUNKING_STRATEGIES, DEFAULT_CHUNK_CHARS, DEFAULT_OVERLAP_CHARS, FtsBuildSummary, build_fts_index
from .identity import front_matter_fields
from .indexer import TextIndexRecord, _converted_rows, _record_from_manifest_row, _sha256
from .zotero_metadata import ZOTERO_METADATA_KEYS

ARTIFACT_SCHEMA_VERSION = 1
GENERATIONS_DIRNAME = "versions"
LEGACY_GENERATIONS_DIRNAME = "generations"
CURRENT_POINTER_FILENAME = "current.json"
JOURNAL_FILENAME = "publish_journal.json"
GENERATION_JSONL_FILENAME = "index.jsonl"
GENERATION_DB_FILENAME = "index.sqlite"
GENERATION_MANIFEST_FILENAME = "artifact_manifest.json"

# Generation IDs are the only value current.json may name and are interpolated into filesystem
# paths, so the accepted alphabet is deliberately narrow: a UTC timestamp plus a short random
# suffix, nothing that could encode a path separator, drive letter, or parent-directory step.
_GENERATION_ID_PATTERN = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{8}$")


class ArtifactError(RuntimeError):
    """Base class for managed-artifact failures with user-actionable messages."""


class GenerationValidationError(ArtifactError):
    """A staged or recorded generation is incomplete, corrupt, or fails its checksums."""


class CurrentPointerError(ArtifactError):
    """current.json exists but is unreadable, malformed, or names an invalid generation."""


class _DatabaseMissingError(CurrentPointerError):
    """The named version lacks only its database, so a plain rebuild-index can restore it."""


class ManagedIndexMissingError(ArtifactError):
    """No current.json exists next to the requested database path: no index is published here."""


def _pointer_repair(options: str = "") -> str:
    """The repair for a pointer or version that a plain rebuild-index cannot read through."""
    return (
        "Copy index.jsonl out of the version folder first (usually the newest one under versions), "
        "then run 'zotero-pdf-text rebuild-index --from-jsonl <copy of index.jsonl> "
        f"--chunk-chars N --overlap-chars M{options}' "
        f"(defaults: {DEFAULT_CHUNK_CHARS} and {DEFAULT_OVERLAP_CHARS})."
    )


def _jsonl_missing_error(generation_id: str) -> CurrentPointerError:
    return CurrentPointerError(
        f"current.json names generation '{generation_id}' but its JSONL file is missing: the "
        f"version is missing or may be incomplete. {_pointer_repair()}"
    )


class StalePublicationBaseError(ArtifactError):
    """Recovery published an interrupted generation after the caller had read the previous one."""


@dataclass(frozen=True)
class IndexPaths:
    """Resolved locations of the managed layout beneath one index root."""

    index_root: Path

    @property
    def generations_dir(self) -> Path:
        return self.index_root / GENERATIONS_DIRNAME

    @property
    def pointer_path(self) -> Path:
        return self.index_root / CURRENT_POINTER_FILENAME

    @property
    def journal_path(self) -> Path:
        return self.index_root / JOURNAL_FILENAME

    def generation_dir(self, generation_id: str) -> Path:
        return resolve_generation_dir(self.index_root, generation_id)


@dataclass(frozen=True)
class GenerationInfo:
    generation_id: str
    directory: Path
    jsonl_path: Path
    db_path: Path
    manifest_path: Path
    summary: FtsBuildSummary


def new_generation_id(now: datetime | None = None) -> str:
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{secrets.token_hex(4)}"


def is_valid_generation_id(generation_id: object) -> bool:
    return isinstance(generation_id, str) and bool(_GENERATION_ID_PATTERN.fullmatch(generation_id))


def resolve_generation_dir(index_root: Path, generation_id: str) -> Path:
    """Validate a generation ID and containment-check its directory beneath versions/.

    The strict ID pattern already excludes separators and traversal, but the resolved-parent
    check below keeps holding even if the pattern is ever loosened, and it also rejects a
    ``generations`` entry that is itself a symlink escaping the index root.

    The containment check compares fully resolved paths, but the *returned* path keeps the
    caller's original (unresolved) spelling: ``.resolve()`` also rewrites harmless
    platform indirections — macOS's ``/var`` -> ``/private/var`` symlink, Windows 8.3 short
    names like ``RUNNER~1`` — which would make the result no longer comparable to sibling
    paths derived from the same ``index_root``.
    """
    if not is_valid_generation_id(generation_id):
        raise CurrentPointerError(
            f"'{generation_id}' is not a valid index generation ID; refusing to resolve it. "
            f"If current.json was edited or corrupted: {_pointer_repair()}"
        )
    dirname = GENERATIONS_DIRNAME
    if not (index_root / dirname / generation_id).exists() and (index_root / LEGACY_GENERATIONS_DIRNAME / generation_id).exists():
        # Published before the folder was renamed. Read in place, never moved: a pointer into
        # the old folder keeps working, so the next publication can inherit its settings and
        # write the new version under versions/.
        dirname = LEGACY_GENERATIONS_DIRNAME
    generations_dir = (index_root / dirname).resolve()
    candidate = index_root / dirname / generation_id
    if candidate.resolve().parent != generations_dir:
        raise CurrentPointerError(
            f"Generation '{generation_id}' resolves outside the managed generations directory; "
            f"refusing to open it. {_pointer_repair()}"
        )
    return candidate


def read_current_pointer(index_root: Path) -> dict[str, object] | None:
    """Return the parsed current.json pointer, or None when the layout is legacy/unmanaged.

    A pointer that exists but cannot be parsed or validated raises CurrentPointerError rather
    than silently falling back to a legacy database: a corrupt pointer means the managed layout
    is in an unknown state, and quietly serving older data would hide that.
    """
    paths = IndexPaths(index_root)
    if not paths.pointer_path.exists():
        return None
    try:
        data = json.loads(paths.pointer_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:  # ValueError: invalid JSON or not UTF-8
        raise CurrentPointerError(
            f"The index pointer is invalid: {paths.pointer_path} is unreadable or not valid JSON "
            f"({exc}). {_pointer_repair()}"
        ) from exc
    if not isinstance(data, dict) or not is_valid_generation_id(data.get("current_generation")):
        raise CurrentPointerError(
            f"The index pointer is invalid: {paths.pointer_path} does not name a valid current "
            f"generation. {_pointer_repair()}"
        )
    previous = data.get("previous_generation")
    if previous is not None and not is_valid_generation_id(previous):
        raise CurrentPointerError(
            f"The index pointer is invalid: {paths.pointer_path} names an invalid previous "
            f"generation. {_pointer_repair()}"
        )
    return data


@dataclass(frozen=True)
class ResolvedGeneration:
    """The database a reader should open, together with the identity of what it contains."""

    db_path: Path
    generation_id: str
    published_at: str | None


def resolve_reader_generation(db_path: Path) -> ResolvedGeneration:
    """Resolve the reader database *and* the identity of the generation holding it.

    One ``current.json`` read answers both. A caller that resolved the path first and then read
    the pointer again for its id would, if a publication landed between the two reads, label
    generation A's numbers with generation B's identity -- the same mixed-generation race
    ``load_index_records`` documents. Generation directories are immutable once published, so a
    single read cannot mix an identity with someone else's contents; the answer is then merely
    a moment old, which is what a snapshot is.
    """
    index_root = db_path.parent
    pointer = read_current_pointer(index_root)
    if pointer is None:
        raise ManagedIndexMissingError(
            f"No managed index generation is published under {index_root} (no current.json). "
            "Publish one with 'zotero-pdf-text rebuild-index'."
        )
    generation_id = str(pointer["current_generation"])
    generation_dir = resolve_generation_dir(index_root, generation_id)
    resolved = generation_dir / GENERATION_DB_FILENAME
    if not resolved.is_file():
        error: CurrentPointerError = CurrentPointerError(
            f"current.json names generation '{generation_id}', but that version is missing or may "
            f"be incomplete (no database file). {_pointer_repair()}"
        )
        if (generation_dir / GENERATION_JSONL_FILENAME).is_file():
            with contextlib.suppress(ArtifactError, ValueError):
                read_generation_manifest(index_root, generation_id)
                error = _DatabaseMissingError(
                    f"current.json names generation '{generation_id}' but its database "
                    "file is missing. Re-publish with 'zotero-pdf-text rebuild-index'."
                )
        raise error
    raw_published = pointer.get("published_at")
    return ResolvedGeneration(
        db_path=resolved,
        generation_id=generation_id,
        published_at=str(raw_published) if raw_published is not None else None,
    )


def resolve_reader_db_path(db_path: Path) -> Path:
    """Resolve the SQLite file a reader should open for a configured/registered DB path.

    The managed ``current.json`` next to ``db_path`` is the only way an index is located: the
    ``--db`` argument is effectively an index-root anchor whose sibling pointer names the current
    generation. There is no legacy standalone-database fallback — a missing pointer means no
    index is published here, and the caller gets a clear error naming ``rebuild-index`` instead
    of silently opening whatever file happens to sit at ``db_path``.

    Callers that also need to report *which* generation they read should use
    ``resolve_reader_generation`` instead of resolving the id from the returned path.
    """
    return resolve_reader_generation(db_path).db_path


def current_generation_jsonl(index_root: Path, *, allow_missing: bool = False) -> Path | None:
    """Return the current JSONL, optionally tolerating its absence for comparison-only reads."""
    pointer = read_current_pointer(index_root)
    if pointer is None:
        return None
    generation_dir = resolve_generation_dir(index_root, str(pointer["current_generation"]))
    jsonl_path = generation_dir / GENERATION_JSONL_FILENAME
    if not jsonl_path.is_file():
        if allow_missing:
            return None
        raise _jsonl_missing_error(str(pointer["current_generation"]))
    return jsonl_path


def read_generation_manifest(index_root: Path, generation_id: str) -> dict[str, object]:
    manifest_path = resolve_generation_dir(index_root, generation_id) / GENERATION_MANIFEST_FILENAME
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise GenerationValidationError(
            f"Generation '{generation_id}' has no readable artifact manifest ({exc})."
        ) from exc
    if not isinstance(data, dict):
        raise GenerationValidationError(f"Generation '{generation_id}' has a malformed artifact manifest.")
    return data


def stage_generation(
    index_root: Path,
    write_jsonl: Callable[[Path], None],
    *,
    command: str,
    chunk_chars: int = DEFAULT_CHUNK_CHARS,
    overlap_chars: int = DEFAULT_OVERLAP_CHARS,
) -> GenerationInfo:
    """Stage one complete generation: JSONL, SQLite FTS build, and artifact manifest.

    ``write_jsonl`` receives the staged JSONL path and must write the complete sidecar content
    there. Any failure removes the partially staged directory; nothing outside the new
    generation directory is touched, so the currently published generation is never at risk.
    Callers must already hold the pipeline write lock for the tree containing ``index_root``.
    """
    generation_id = new_generation_id()
    generation_dir = index_root / GENERATIONS_DIRNAME / generation_id
    generation_dir.mkdir(parents=True, exist_ok=False)
    try:
        jsonl_path = generation_dir / GENERATION_JSONL_FILENAME
        write_jsonl(jsonl_path)
        db_path = generation_dir / GENERATION_DB_FILENAME
        summary = build_fts_index(jsonl_path, db_path, chunk_chars=chunk_chars, overlap_chars=overlap_chars)
        manifest = {
            "schema_version": ARTIFACT_SCHEMA_VERSION,
            "generation_id": generation_id,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "command": command,
            "chunking_strategy": CHUNKING_STRATEGY,
            "chunk_chars": chunk_chars,
            "overlap_chars": overlap_chars,
            "records": summary.records,
            "chunks": summary.chunks,
            "total_chars": summary.total_chars,
            "total_words": summary.total_words,
            "files": {
                GENERATION_JSONL_FILENAME: _file_stamp(jsonl_path),
                GENERATION_DB_FILENAME: _file_stamp(db_path),
            },
        }
        manifest_path = generation_dir / GENERATION_MANIFEST_FILENAME
        _atomic_write_json(manifest_path, manifest)
    except BaseException:
        shutil.rmtree(generation_dir, ignore_errors=True)
        raise
    return GenerationInfo(
        generation_id=generation_id,
        directory=generation_dir,
        jsonl_path=jsonl_path,
        db_path=db_path,
        manifest_path=manifest_path,
        summary=summary,
    )


def validate_generation(index_root: Path, generation_id: str) -> dict[str, object]:
    """Verify a generation is complete: files present, checksums match, DB counts match.

    Returns the parsed artifact manifest on success. This runs before every pointer publication
    and during writer recovery, so only a generation that fully round-trips its recorded state
    can ever become current.
    """
    generation_dir = resolve_generation_dir(index_root, generation_id)
    manifest = read_generation_manifest(index_root, generation_id)
    if manifest.get("schema_version") != ARTIFACT_SCHEMA_VERSION:
        raise GenerationValidationError(
            f"Generation '{generation_id}' has artifact schema "
            f"{manifest.get('schema_version')!r}; this build supports {ARTIFACT_SCHEMA_VERSION}. "
            "Re-publish with 'zotero-pdf-text rebuild-index'."
        )
    if manifest.get("generation_id") != generation_id:
        raise GenerationValidationError(
            f"Generation directory '{generation_id}' contains a manifest for "
            f"{manifest.get('generation_id')!r}."
        )
    files = manifest.get("files")
    if not isinstance(files, dict):
        raise GenerationValidationError(f"Generation '{generation_id}' manifest lists no files.")
    for filename in (GENERATION_JSONL_FILENAME, GENERATION_DB_FILENAME):
        expected = files.get(filename)
        actual_path = generation_dir / filename
        if not isinstance(expected, dict) or not actual_path.is_file():
            raise GenerationValidationError(
                f"Generation '{generation_id}' is missing {filename} or its recorded checksum."
            )
        actual = _file_stamp(actual_path)
        if actual != expected:
            raise GenerationValidationError(
                f"Generation '{generation_id}': {filename} does not match its recorded checksum; "
                "the generation is corrupt or was modified after staging."
            )
    db_path = generation_dir / GENERATION_DB_FILENAME
    con = sqlite3.connect(read_only_uri(db_path, immutable=False), uri=True)
    try:
        records = con.execute("SELECT COUNT(*) FROM metadata").fetchone()[0]
        chunks = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    except sqlite3.DatabaseError as exc:
        raise GenerationValidationError(
            f"Generation '{generation_id}': database is unreadable ({exc})."
        ) from exc
    finally:
        con.close()
    if records != manifest.get("records") or chunks != manifest.get("chunks"):
        raise GenerationValidationError(
            f"Generation '{generation_id}': database contains {records} records/{chunks} chunks "
            f"but the manifest records {manifest.get('records')}/{manifest.get('chunks')}."
        )
    return manifest


def publish_generation(index_root: Path, generation_id: str) -> dict[str, object]:
    """Atomically make a validated generation current; returns the new pointer content.

    The journal written immediately before the pointer swap is what makes an interruption here
    deterministic: recovery either completes this exact publication or leaves the prior pointer
    untouched. Callers must hold the pipeline write lock. After a successful swap, generations
    no longer referenced by the pointer are swept, keeping current + previous for rollback.

    The pointer swap is the non-rollbackable commit point: once it succeeds, this function
    returns success no matter what post-commit cleanup does. A journal-unlink or retention-sweep
    failure must not escape as an exception, because callers (e.g. math reconversion) treat an
    exception as "publication failed" and roll back their source artifacts while readers already
    resolve the new generation. A leftover journal that names the now-current generation is
    harmless — the next writer's recovery pass simply deletes it.
    """
    paths = IndexPaths(index_root)
    validate_generation(index_root, generation_id)
    try:
        previous_pointer = read_current_pointer(index_root)
    except CurrentPointerError:
        # Publishing a freshly validated generation is the documented recovery path for a
        # corrupt pointer, so an unreadable prior pointer must not block it. The prior current
        # generation cannot be preserved as rollback state because the corrupt pointer no longer
        # says which generation that was.
        previous_pointer = None
    from ._library_publish import PUBLICATION_DIR, install_library_files, rollback_library_files

    generation_dir = resolve_generation_dir(index_root, generation_id)
    has_library_files = (generation_dir / PUBLICATION_DIR / "plan.json").exists()
    journal = {
        "schema_version": ARTIFACT_SCHEMA_VERSION,
        "state": "publishing",
        "generation_id": generation_id,
        "previous_pointer": previous_pointer,
        "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "library_publication": has_library_files,
    }
    _atomic_write_json(paths.journal_path, journal)
    pointer = {
        "schema_version": ARTIFACT_SCHEMA_VERSION,
        "current_generation": generation_id,
        "previous_generation": (previous_pointer or {}).get("current_generation"),
        "published_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    try:
        install_library_files(index_root, resolve_generation_dir(index_root, generation_id))
        _atomic_write_json(paths.pointer_path, pointer)
    except BaseException:
        # Do not leave a recoverable index-only journal after undoing the corresponding files.
        # If rollback itself fails, keep the journal so the next writer retries revision cleanup.
        if _current_generation_id(index_root) != generation_id:
            generation_dir = resolve_generation_dir(index_root, generation_id)
            if has_library_files:
                rollback_library_files(index_root, generation_dir)
                paths.journal_path.unlink(missing_ok=True)
            raise
    _post_commit_cleanup(paths, keep={generation_id, pointer.get("previous_generation")})
    return pointer


def _post_commit_cleanup(paths: IndexPaths, keep: set[object]) -> None:
    """Best-effort journal removal and retention sweep after a successful pointer swap.

    Nothing here may raise: the publication is already committed, and an escaping exception
    would make callers believe it failed. Failures leave at most a stale journal (cleaned by the
    next recovery pass) or an extra retained generation directory (swept on the next publish).
    """
    from ._library_publish import cleanup_library_files

    with contextlib.suppress(OSError, ArtifactError):
        current = read_current_pointer(paths.index_root)
        if current is not None:
            cleanup_library_files(resolve_generation_dir(paths.index_root, str(current["current_generation"])))
        paths.journal_path.unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        _sweep_unreferenced_generations(paths, keep=keep)


def _current_generation_id(index_root: Path) -> object:
    try:
        pointer = read_current_pointer(index_root)
    except CurrentPointerError:
        return None
    return None if pointer is None else pointer.get("current_generation")


def recover_pending_publication(index_root: Path) -> str | None:
    """Deterministically finish or roll back an interrupted publication; writers only.

    Returns a short description of the action taken, or None when there was nothing to recover.
    Callers must hold the pipeline write lock. Readers never call this: until the pointer is
    replaced they keep resolving the prior complete generation, which is always safe.
    """
    paths = IndexPaths(index_root)
    if not paths.journal_path.exists():
        _sweep_incomplete_stagings(paths)
        return None
    try:
        journal = json.loads(paths.journal_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ArtifactError(
            f"{paths.journal_path} is unreadable or not valid JSON ({exc}); refusing to guess at "
            "recovery. Inspect the file, then delete it and re-publish with "
            "'zotero-pdf-text rebuild-index'."
        ) from exc
    generation_id = journal.get("generation_id") if isinstance(journal, dict) else None
    if not is_valid_generation_id(generation_id):
        raise ArtifactError(
            f"{paths.journal_path} does not name a valid generation; refusing to guess at "
            "recovery. Inspect the file, then delete it and re-publish with "
            "'zotero-pdf-text rebuild-index'."
        )
    generation_id = str(generation_id)
    try:
        pointer = read_current_pointer(index_root)
    except CurrentPointerError:
        pointer = None
    if pointer is not None and pointer.get("current_generation") == generation_id:
        # The swap completed; only the journal cleanup was interrupted.
        _post_commit_cleanup(paths, keep={generation_id, pointer.get("previous_generation")})
        return f"completed interrupted publication of generation '{generation_id}'"
    from ._library_publish import PUBLICATION_DIR, rollback_library_files

    generation_dir = resolve_generation_dir(index_root, generation_id)
    library_plan = generation_dir / PUBLICATION_DIR / "plan.json"
    if journal.get("library_publication") and not library_plan.is_file():
        raise ArtifactError("Interrupted library publication has no recovery plan; refusing to guess.")
    if library_plan.exists():
        rollback_library_files(index_root, generation_dir)
        paths.journal_path.unlink(missing_ok=True)
        shutil.rmtree(generation_dir)
        return f"rolled back interrupted library publication of generation '{generation_id}'"
    try:
        validate_generation(index_root, generation_id)
    except (GenerationValidationError, CurrentPointerError):
        # The staged generation never became valid; the pointer was never replaced (the swap is
        # atomic), so dropping the journal and the partial staging restores the prior state.
        generation_dir = paths.generations_dir / generation_id
        if is_valid_generation_id(generation_id):
            shutil.rmtree(generation_dir, ignore_errors=True)
        paths.journal_path.unlink(missing_ok=True)
        _sweep_incomplete_stagings(paths)
        return f"rolled back incomplete publication of generation '{generation_id}'"
    pointer = {
        "schema_version": ARTIFACT_SCHEMA_VERSION,
        "current_generation": generation_id,
        "previous_generation": ((journal.get("previous_pointer") or {}) or {}).get("current_generation"),
        "published_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    _atomic_write_json(paths.pointer_path, pointer)
    _post_commit_cleanup(paths, keep={generation_id, pointer.get("previous_generation")})
    return f"completed interrupted publication of generation '{generation_id}'"


def stage_and_publish(
    index_root: Path,
    write_jsonl: Callable[[Path], None],
    *,
    command: str,
    chunk_chars: int | None = None,
    overlap_chars: int | None = None,
    publish_library: bool = False,
) -> GenerationInfo:
    """Recover any pending publication, then stage, validate, and publish one generation.

    This is the single write path every publishing command goes through. Chunking parameters
    default to the current generation's recorded values so successor generations preserve the
    chunking the library was deliberately built with. Callers must hold the pipeline write lock
    for the tree containing ``index_root``, and must call recover_pending_publication before
    reading the current generation to build ``write_jsonl``; if recovery here has to publish an
    interrupted generation, this raises StalePublicationBaseError instead of publishing a
    successor that drops its records.

    ``publish_library`` stages newly accepted records as immutable revisions beneath their
    attachment's library folder. Retained records (including --keep-current winners) are left
    untouched. Failed commits remove only the new, unpublished revisions.
    """
    generation_before = _current_generation_id(index_root)
    recovered = recover_pending_publication(index_root)
    if recovered is not None and _current_generation_id(index_root) != generation_before:
        # The caller built ``write_jsonl`` from the generation that was current before this
        # recovery, so publishing it would silently drop the records the interrupted publication
        # added. Writers must call recover_pending_publication before reading the index.
        raise StalePublicationBaseError(
            f"Before publishing, {recovered}, but '{command}' had already read the previous "
            "generation. Nothing from this run was published; re-run the command."
        )
    if chunk_chars is None or overlap_chars is None:
        default_chunk, default_overlap = chunking_params_from_current(index_root)
        chunk_chars = default_chunk if chunk_chars is None else chunk_chars
        overlap_chars = default_overlap if overlap_chars is None else overlap_chars
    if publish_library:
        from ._library_publish import stage_library_files

        original_writer = write_jsonl
        # This comparison only avoids recopying retained assets. Merge writers still require
        # the current JSONL themselves; an independent manifest rebuild must not depend on it.
        current_jsonl = current_generation_jsonl(index_root, allow_missing=True)

        def write_jsonl(path: Path) -> None:
            original_writer(path)
            stage_library_files(index_root, path, current_jsonl)

    info = stage_generation(
        index_root, write_jsonl, command=command, chunk_chars=chunk_chars, overlap_chars=overlap_chars
    )
    publish_generation(index_root, info.generation_id)
    # Best effort: the catalog and README are conveniences derived from what was just published,
    # and failing to refresh them must never turn a successful publication into an error.
    try:
        write_output_guides(index_root.parent, info.jsonl_path)
    except (OSError, ValueError) as exc:
        print(f"warning: could not refresh library catalog: {type(exc).__name__}: {exc}", file=sys.stderr)
    return info


# ---------------------------------------------------------------------------
# High-level staging flows used by the managed CLI command family.
# ---------------------------------------------------------------------------


def write_jsonl_from_conversion_manifest(manifest_csv: Path) -> Callable[[Path], None]:
    """Return a stage_generation writer that builds the JSONL from a conversion manifest."""
    if not manifest_csv.exists():
        raise FileNotFoundError(manifest_csv)

    def _write(jsonl_path: Path) -> None:
        with jsonl_path.open("w", encoding="utf-8", newline="\n") as handle:
            for row in _converted_rows(manifest_csv):
                record = _record_from_manifest_row(row)
                handle.write(json.dumps(_record_dict(record), ensure_ascii=False) + "\n")

    return _write


# Extraction quality, lowest first. Any other non-empty label is an explicit reconversion (math OCR
# with marker, an image-OCR enrichment) and outranks both; an empty label ranks lowest.
_EXTRACTION_RANK = {"": -1, "pymupdf.get_text": 0, "pymupdf4llm.to_markdown": 1}


def _extraction_rank(tool: object) -> int:
    return _EXTRACTION_RANK.get(str(tool or ""), 2)


def write_jsonl_from_manifest_keeping_current(
    manifest_csv: Path, current_jsonl: Path
) -> tuple[Callable[[Path], None], int]:
    """Writer for a whole-index rebuild from a manifest that keeps what the manifest lacks.

    Every attachment the manifest converted gets a new record, as with
    ``write_jsonl_from_conversion_manifest``, with one exception: a manifest row never replaces a
    current record extracted from the same source PDF (same non-empty source hash) by a better
    extractor, such as a retried primary extraction over a fallback, or a math-OCR reconversion
    over either. Every current-generation record the manifest does not replace (a failed row, a
    record added by another workflow, a better extraction) is copied verbatim instead of being
    dropped. Returns the writer and the number of records kept that way.
    """
    if not manifest_csv.exists():
        raise FileNotFoundError(manifest_csv)
    current: dict[str, tuple[int, str]] = {}
    with current_jsonl.open("r", encoding="utf-8") as source:
        for line in source:
            if line.strip():
                record = json.loads(line)
                if isinstance(record, dict) and record.get("zotero_attachment_key"):
                    current[str(record["zotero_attachment_key"])] = (
                        _extraction_rank(record.get("extraction_tool")),
                        str(record.get("source_sha256") or ""),
                    )

    def keeps_current(row: dict[str, str]) -> bool:
        rank, source_sha256 = current.get(row.get("zotero_attachment_key", ""), (-1, ""))
        return bool(source_sha256) and source_sha256 == row.get("source_sha256") and rank > _extraction_rank(
            row.get("extraction_tool")
        )

    rows = [row for row in _converted_rows(manifest_csv) if not keeps_current(row)]
    converted_keys = {row.get("zotero_attachment_key", "") for row in rows}
    kept = len(set(current) - converted_keys)

    def _write(jsonl_path: Path) -> None:
        old_records: dict[str, dict[str, object]] = {}
        with current_jsonl.open("r", encoding="utf-8") as source:
            for line in source:
                if line.strip():
                    old = json.loads(line)
                    if isinstance(old, dict) and old.get("zotero_attachment_key") in converted_keys:
                        old_records[str(old["zotero_attachment_key"])] = old
        with jsonl_path.open("w", encoding="utf-8", newline="\n") as handle:
            for row in rows:
                record = _record_from_manifest_row(row)
                merged = _carry_zotero_metadata(
                    _record_dict(record), old_records.get(row.get("zotero_attachment_key", ""))
                )
                handle.write(json.dumps(merged, ensure_ascii=False) + "\n")
            with current_jsonl.open("r", encoding="utf-8") as source:
                for line in source:
                    if not line.strip():
                        continue
                    record = json.loads(line)
                    if isinstance(record, dict) and record.get("zotero_attachment_key") not in converted_keys:
                        handle.write(line.rstrip("\n") + "\n")

    return _write, kept


def write_jsonl_from_existing(jsonl_source: Path) -> Callable[[Path], None]:
    """Return a stage_generation writer that copies an existing JSONL sidecar.

    This is the one-time migration path from the legacy standalone layout: the cumulative
    ``zotero_text_index.jsonl`` is not reproducible from any single conversion manifest, so the
    first managed generation snapshots it as-is.
    """
    if not jsonl_source.exists():
        raise FileNotFoundError(jsonl_source)

    def _write(jsonl_path: Path) -> None:
        shutil.copyfile(jsonl_source, jsonl_path)

    return _write


def write_jsonl_appending_manifest(
    current_jsonl: Path, manifest_csv: Path
) -> tuple[Callable[[Path], None], int]:
    """Writer that appends a conversion manifest's new records to the current JSONL.

    Returns the writer plus the number of records that will actually be appended (rows whose
    attachment key is already indexed are skipped, matching the long-standing append semantics).
    """
    if not manifest_csv.exists():
        raise FileNotFoundError(manifest_csv)
    existing_keys = _jsonl_attachment_keys(current_jsonl)
    new_rows = [
        row
        for row in _converted_rows(manifest_csv)
        if row.get("zotero_attachment_key", "") not in existing_keys
    ]

    def _write(jsonl_path: Path) -> None:
        with jsonl_path.open("w", encoding="utf-8", newline="\n") as handle:
            content = current_jsonl.read_text(encoding="utf-8")
            if content:
                handle.write(content)
                if not content.endswith("\n"):
                    handle.write("\n")
            for row in new_rows:
                record = _record_from_manifest_row(row)
                handle.write(json.dumps(_record_dict(record), ensure_ascii=False) + "\n")

    return _write, len(new_rows)


# Identity states the validated replacement path accepts. Narrower than the canonical-library
# eligibility set: a `manual_accepted` identity may publish a new record but never overwrite one.
REPLACEABLE_IDENTITY_STATUSES = frozenset({"verified", "fulltext_verified"})


def replacement_rejection(row: dict[str, str], old: dict[str, object]) -> str | None:
    """Why a completed conversion may not replace the indexed record ``old``, or None if it may.

    The single definition of a validated replacement: a completed conversion of a verified
    identity, for the same parent and source path as the record it replaces, carrying the source
    hash measured around its extraction, whose source PDF still has that hash, and whose Markdown
    names this attachment. Callers that must keep going past one bad row (for example a batch
    reconversion) use the reason; ``write_jsonl_replacing_manifest`` raises it.
    """
    key = row.get("zotero_attachment_key", "")
    if row.get("status") != "converted" or not row.get("output_path"):
        return "conversion did not complete."
    if row.get("classification") != "mapped_verified" or row.get("identity_status") not in REPLACEABLE_IDENTITY_STATUSES:
        return "conversion identity is not verified."
    if not row.get("source_path") or not old.get("source_path") or (
        row.get("zotero_parent_key") != old.get("zotero_parent_key")
        or Path(row["source_path"]).resolve() != Path(str(old["source_path"])).resolve()
    ):
        return "attachment parent or source path changed."
    source_hash = row.get("source_sha256", "")
    if not isinstance(source_hash, str) or len(source_hash) != 64 or any(
        c not in "0123456789abcdef" for c in source_hash
    ):
        return "completed conversion has no valid source hash."
    try:
        current_source_hash = _sha256(Path(row["source_path"]))
    except OSError:
        return "source PDF cannot be read."
    if current_source_hash != source_hash:
        return "source PDF changed since conversion."
    try:
        fields = front_matter_fields(Path(row["output_path"]).read_text(encoding="utf-8"))
    except OSError:
        return "converted Markdown cannot be read."
    if fields.get("zotero_attachment_key") != key:
        return "Markdown front matter does not identify this attachment."
    return None


def write_jsonl_replacing_manifest(
    current_jsonl: Path, manifest_csv: Path
) -> tuple[Callable[[Path], None], int, int, int]:
    """Merge completed conversions into a generation, retaining untouched records verbatim."""
    if not manifest_csv.exists():
        raise FileNotFoundError(manifest_csv)
    with manifest_csv.open("r", encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    seen: set[str] = set()
    for row in rows:
        key = row.get("zotero_attachment_key", "")
        if key and key in seen:
            raise ValueError(f"Manifest has a duplicate attachment key: {key}.")
        if key:
            seen.add(key)
    selected_keys = seen
    existing: dict[str, dict[str, object]] = {}
    with current_jsonl.open("r", encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                record = json.loads(line)
                key = str(record["zotero_attachment_key"])
                if key in selected_keys:
                    existing[key] = record

    additions: dict[str, TextIndexRecord] = {}
    replacements: dict[str, TextIndexRecord] = {}
    skipped = 0
    for row in rows:
        key = row.get("zotero_attachment_key", "")
        if row.get("status") not in {"converted", "skipped_existing"} or not row.get("output_path"):
            skipped += 1
            continue
        if not key:
            raise ValueError("Manifest has a conversion row without an attachment key.")
        old = existing.get(key)
        if old is None:
            additions[key] = _record_from_manifest_row(row)
            continue
        if row["status"] != "converted":
            skipped += 1
            continue
        rejection = replacement_rejection(row, old)
        if rejection:
            raise ValueError(f"Cannot replace {key}: {rejection}")
        replacements[cast(str, key)] = _record_from_manifest_row(row)

    def _write(jsonl_path: Path) -> None:
        with current_jsonl.open("r", encoding="utf-8") as source, jsonl_path.open(
            "w", encoding="utf-8", newline="\n"
        ) as target:
            for line in source:
                if not line.strip():
                    continue
                key = json.loads(line)["zotero_attachment_key"]
                record = replacements.get(key)
                if record:
                    merged = _carry_zotero_metadata(_record_dict(record), json.loads(line))
                    target.write(json.dumps(merged, ensure_ascii=False) + "\n")
                else:
                    target.write(line.rstrip("\n") + "\n")
            for record in additions.values():
                target.write(json.dumps(_record_dict(record), ensure_ascii=False) + "\n")

    return _write, len(additions), len(replacements), skipped


def write_jsonl_applying_repairs(
    current_jsonl: Path,
    *,
    replacements: dict[str, TextIndexRecord] | None = None,
    metadata_updates: dict[str, dict[str, str]] | None = None,
    removals: set[str] | None = None,
) -> Callable[[Path], None]:
    """Writer that applies selected per-key repairs and copies every other record verbatim.

    ``replacements`` swap a whole record (a validated reconversion), ``metadata_updates`` overwrite
    only the named fields of the existing record -- its text, Markdown path and hash, source hash
    and extraction tool stay exactly as they were, which is what keeps enriched text -- and
    ``removals`` drop a record. Each key may appear in one of the three only, and must occur
    exactly once in ``current_jsonl``; anything else raises while staging, so the currently
    published generation is never replaced by a partial repair.
    """
    replacements = replacements or {}
    metadata_updates = metadata_updates or {}
    removals = removals or set()
    targeted = [*replacements, *metadata_updates, *removals]
    targeted_keys = set(targeted)
    if len(targeted) != len(targeted_keys):
        raise ValueError("A key may be replaced, updated or removed, but only one of these at a time.")

    def _write(jsonl_path: Path) -> None:
        seen: dict[str, int] = {}
        with current_jsonl.open("r", encoding="utf-8") as source, jsonl_path.open(
            "w", encoding="utf-8", newline="\n"
        ) as target:
            for line in source:
                if not line.strip():
                    continue
                record = json.loads(line)
                key = str(record.get("zotero_attachment_key") or "") if isinstance(record, dict) else ""
                if key in targeted_keys:
                    seen[key] = seen.get(key, 0) + 1
                if key in removals:
                    continue
                if key in replacements:
                    merged = _carry_zotero_metadata(_record_dict(replacements[key]), record)
                    target.write(json.dumps(merged, ensure_ascii=False) + "\n")
                elif key in metadata_updates:
                    record.update(metadata_updates[key])
                    target.write(json.dumps(record, ensure_ascii=False) + "\n")
                else:
                    target.write(line.rstrip("\n") + "\n")
        wrong = sorted(key for key in targeted if seen.get(key, 0) != 1)
        if wrong:
            raise ArtifactError(
                f"Repair targets must each hold exactly one record in the current generation; "
                f"these do not: {', '.join(wrong[:10])}. Nothing was published."
            )

    return _write


def write_jsonl_upserting_record(
    current_jsonl: Path, attachment_key: str, new_record: TextIndexRecord
) -> Callable[[Path], None]:
    """Writer that replaces (or appends) one attachment's record in the current JSONL."""

    def _write(jsonl_path: Path) -> None:
        # Split on the literal "\n" the writer uses, not str.splitlines() -- splitlines() also
        # breaks on Unicode line/paragraph separators (U+2028/U+2029), which can legitimately
        # appear inside a record's extracted text and would otherwise fragment that JSON line.
        content = current_jsonl.read_text(encoding="utf-8")
        lines = content.split("\n")
        if lines and lines[-1] == "":
            lines = lines[:-1]
        replaced = False
        with jsonl_path.open("w", encoding="utf-8", newline="\n") as handle:
            for line in lines:
                if line.strip():
                    record = json.loads(line)
                    if isinstance(record, dict) and record.get("zotero_attachment_key") == attachment_key:
                        merged = _carry_zotero_metadata(_record_dict(new_record), record)
                        handle.write(json.dumps(merged, ensure_ascii=False) + "\n")
                        replaced = True
                        continue
                handle.write(line + "\n")
            if not replaced:
                handle.write(json.dumps(_record_dict(new_record), ensure_ascii=False) + "\n")

    return _write


def chunking_params_from_current(index_root: Path) -> tuple[int, int]:
    """Read chunking parameters from the current generation's manifest, else the defaults.

    Successor generations must preserve the chunking a library was deliberately built with;
    falling back to the defaults only happens when no managed generation exists yet, or when
    the current generation was chunked by another strategy, whose sizes do not carry over (the
    fixed 6000-character windows that predate chunking_strategy would make oversized
    structure-based chunks).
    """
    pointer = read_current_pointer(index_root)
    if pointer is None:
        return DEFAULT_CHUNK_CHARS, DEFAULT_OVERLAP_CHARS
    generation_id = str(pointer["current_generation"])
    try:
        manifest = read_generation_manifest(index_root, generation_id)
    except (GenerationValidationError, UnicodeDecodeError) as exc:
        raise GenerationValidationError(
            f"Generation '{generation_id}' has no readable {GENERATION_MANIFEST_FILENAME} ({exc}). "
            f"{_pointer_repair()}"
        ) from exc
    if manifest.get("chunking_strategy") not in COMPATIBLE_CHUNKING_STRATEGIES:
        return DEFAULT_CHUNK_CHARS, DEFAULT_OVERLAP_CHARS
    chunk_chars = manifest.get("chunk_chars")
    overlap_chars = manifest.get("overlap_chars")
    if isinstance(chunk_chars, int) and isinstance(overlap_chars, int):
        return chunk_chars, overlap_chars
    return DEFAULT_CHUNK_CHARS, DEFAULT_OVERLAP_CHARS


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


def _record_dict(record: TextIndexRecord) -> dict[str, object]:
    return asdict(record)


def _carry_zotero_metadata(new: dict[str, object], old: object) -> dict[str, object]:
    """Keep the Zotero-derived fields of a record that is being replaced.

    A reconversion rebuilds its record from the conversion row, which carries none of them, so
    without this a replaced record would silently lose its abstract and tags until the next
    metadata refresh.
    """
    # Only the same Zotero parent: an attachment moved to another item must not inherit the
    # previous item's abstract and tags.
    if isinstance(old, dict) and old.get("zotero_parent_key") == new.get("zotero_parent_key"):
        for key in ZOTERO_METADATA_KEYS:
            if not new.get(key) and old.get(key):
                new[key] = old[key]
    return new


def _jsonl_attachment_keys(jsonl_path: Path) -> set[str]:
    keys: set[str] = set()
    if not jsonl_path.exists():
        return keys
    with jsonl_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            record = json.loads(line)
            if isinstance(record, dict):
                key = record.get("zotero_attachment_key", "")
                if key:
                    keys.add(str(key))
    return keys


def _file_stamp(path: Path) -> dict[str, object]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
            size += len(block)
    return {"sha256": digest.hexdigest(), "bytes": size}


def _atomic_write_json(path: Path, payload: dict[str, object]) -> None:
    tmp_path = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        replace_with_retry(tmp_path, path)
    finally:
        # Suppress cleanup failures so they never shadow a real exception from the write/replace.
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)


def _sweep_unreferenced_generations(paths: IndexPaths, keep: set[object]) -> None:
    """Delete generation directories not referenced by the pointer being published.

    Retention is deliberately bounded at current + previous: each generation holds a complete
    JSONL/SQLite copy of the library text, so unbounded history would silently multiply disk
    use on every publish. Sweeping only runs after a successful atomic pointer swap.
    """
    if not paths.generations_dir.is_dir():
        return
    for entry in paths.generations_dir.iterdir():
        if entry.name in keep:
            continue
        if not is_valid_generation_id(entry.name):
            # Not something this module created; leave unknown files/directories alone.
            continue
        shutil.rmtree(entry, ignore_errors=True)


def _sweep_incomplete_stagings(paths: IndexPaths) -> None:
    """Delete crash-orphaned staging directories that never completed their manifest.

    Only directories with a valid generation-ID name, no artifact manifest, and no reference
    from the current pointer are removed. Runs only under the writer lock during recovery.
    """
    if not paths.generations_dir.is_dir():
        return
    try:
        pointer = read_current_pointer(paths.index_root)
    except CurrentPointerError:
        return
    referenced = set()
    if pointer is not None:
        referenced = {pointer.get("current_generation"), pointer.get("previous_generation")}
    for entry in paths.generations_dir.iterdir():
        if entry.name in referenced or not is_valid_generation_id(entry.name):
            continue
        if not (entry / GENERATION_MANIFEST_FILENAME).is_file():
            shutil.rmtree(entry, ignore_errors=True)
