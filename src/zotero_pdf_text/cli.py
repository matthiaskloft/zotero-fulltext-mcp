from __future__ import annotations

import argparse
import csv
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import cast

from .bibtex import (
    DEFAULT_BBT_ENDPOINT,
    DEFAULT_BBT_TRANSLATOR,
    DEFAULT_CONNECTOR_ENDPOINT,
    DEFAULT_DEBUG_BRIDGE_ENDPOINT,
    append_bibtex_entries,
    attach_pdf_from_url,
    check_better_bibtex,
    export_bibtex_entries,
    find_available_pdf_for_item,
    link_local_pdf,
    list_file_attachments,
)
from .pre_write_checks import PreWriteCheckUnavailable, check_doi_duplicate, check_existing_pdf
from .doi_import import import_doi
from .zotero_local_api import DEFAULT_LOCAL_API_ENDPOINT, LocalApiCapabilities
from .annotations import refresh_annotation_store
from .artifacts import (
    ArtifactError,
    GenerationInfo,
    ManagedIndexMissingError,
    _DatabaseMissingError,
    _pointer_repair,
    current_generation_jsonl,
    recover_pending_publication,
    resolve_reader_db_path,
    resolve_reader_generation,
    stage_and_publish,
    write_jsonl_appending_manifest,
    write_jsonl_replacing_manifest,
    write_jsonl_from_conversion_manifest,
    write_jsonl_from_existing,
    write_jsonl_from_manifest_keeping_current,
)
from .config import ProjectConfig, load_config, resolve_config_path, validate_config
from .converter import convert_sample, convert_verified, default_worker_count
from .fts import (
    DEFAULT_CHUNK_CHARS,
    DEFAULT_OVERLAP_CHARS,
    ChunkNotFoundError,
    IndexSchemaUnsupportedError,
    IndexStatistics,
    SearchResult,
    connect_readonly,
    list_extraction_quality,
    index_statistics,
    get_fulltext,
    StemmingUnavailableError,
    AbstractSearchUnavailableError,
    SectionsUnavailableError,
    DEFAULT_REFERENCE_LISTS,
    REFERENCE_LISTS,
    search_reference_scope,
)
from .ingestion import dry_run_ingest, ingest_approved
from .zotero_db import SnapshotUnsafeError, SnapshotUnstableError, load_attachment_records, snapshot_for_reading
from .zotero_metadata import with_zotero_metadata
from .indexer import load_indexed_keys
from .library import (
    ALL_STATUSES,
    LibraryAudit,
    LibraryAuditError,
    LibraryStatus,
    audit_library,
    library_status,
)
from .install_health import (
    DIST_NAME,
    SERVER_EXECUTABLE,
    install_version_status,
    reinstall_command,
    running_server_count,
)
from .lock import PipelineLockedError, pipeline_write_lock
from .output_status import output_status
from . import index_repair, provenance_reconvert
from .identity import is_within
from .mapper import _is_pdf_record, _is_unused_stored, count_pdf_attachments, run_dry_run
from .zotero_profile import build_config, detect_zotero, linked_folder, write_new_config
from .pdf_probe import PdfProbeUnavailableError
from .mcp_contract import (
    ANNOTATION_MCP_TOOL_NAMES,
    BIBTEX_MCP_TOOL_NAME,
    DEFAULT_MCP_TOOL_NAMES,
    RETRY_TIMEOUT_MCP_TOOL_NAMES,
    ZOTERO_LAUNCH_MCP_TOOL_NAME,
    configured_index_path,
)
from .runtime import DEFAULT_ZOTERO_EXE, ensure_zotero_running
from . import duplicate_attachments as duplicate_attachments_module
from . import orphan_discovery as orphan_discovery_module
from . import retry_timeout as retry_timeout_module
from .verifier import apply_verification, verify_unverified
from .zotero_write import (
    apply_write_plan,
    approve_write_plan_rows,
    build_write_plan,
    validate_write_plan,
    write_plan_status,
)


def _default_fts_db() -> Path:
    """Best-effort default for --db/--output flags that don't otherwise take --config.

    Tries ZOTERO_FULLTEXT_DB, then the current machine's resolved project config, before
    falling back to a plain relative path -- never a different machine's absolute path.
    """
    env = os.environ.get("ZOTERO_FULLTEXT_DB")
    if env:
        return Path(env)
    try:
        config = load_config(resolve_config_path())
        return config.output_root / "index" / "zotero_text_index.sqlite"
    except (FileNotFoundError, KeyError, ValueError, OSError):
        return Path("converted_text") / "index" / "zotero_text_index.sqlite"


DEFAULT_FTS_DB = _default_fts_db()

# `coverage-report` reported index row counts under a word that means "share of the library".
# The command is kept as an alias so existing scripts and MCP client registrations keep working.
# argparse still lists the alias in --help (both in the choices metavar and beside the command),
# so the old spelling remains discoverable; what changes is which name the description teaches
# and that using it prints a deprecation warning.
DEPRECATED_INDEX_STATS_COMMAND = "coverage-report"
# The release that drops the alias. One tagged release carries the warning first: README
# pins an install tag, so a user upgrades deliberately and gets exactly one version in which
# the old spelling still works and says it is going away.
INDEX_STATS_ALIAS_REMOVED_IN = "0.7.0"


def _resolve_managed_root(args: argparse.Namespace) -> tuple[Path, Path]:
    """Resolve (output_root, index_root) for the managed index command family.

    ``--output-root`` is the explicit standalone escape hatch (tests, indexes managed outside a
    full project config); otherwise the project config supplies ``output_root``. Only the
    output root is needed here -- rebuild/update never touch Zotero paths, so this deliberately
    does not run validate_config() and works without a Zotero installation present.
    """
    if getattr(args, "output_root", None) is not None:
        output_root = args.output_root
    else:
        config_path = args.config if args.config is not None else resolve_config_path()
        config = load_config(config_path)
        output_root = config.output_root
    return output_root, output_root / "index"


REFRESH_METADATA_HELP = (
    "Merge current bibliographic fields (abstract, tags, venue, item type, creator roles, ...) "
    "from a read-only copy of the Zotero database into the staged records. No reconversion; "
    "Zotero and PDFs are not modified. Needs a config that resolves the Zotero data directory."
)
REFRESH_ANNOTATIONS_FLAG_HELP = (
    "After publishing, also run refresh-annotations: copy Zotero's PDF highlights and notes into "
    "the annotation store beside the index. A failure here is reported but does not undo the "
    "publication. Needs a config that resolves the Zotero data directory."
)


def _refresh_annotations(args: argparse.Namespace, index_root: Path) -> dict[str, object]:
    """Refresh the annotation store; on failure, a reason instead of an exception.

    The config is loaded only here, so rebuild-index and update-index without the flag keep
    working with --output-root alone and no Zotero installed.
    """
    try:
        config_path = args.config if args.config is not None else resolve_config_path()
        summary = refresh_annotation_store(load_config(config_path).zotero_sqlite, index_root)
    except (OSError, ValueError) + REFRESH_ERRORS as exc:
        return {"error": f"Annotations were not refreshed: {exc}"}
    return summary.to_dict()


# What a metadata refresh can raise from the Zotero snapshot, the database copy or the config.
REFRESH_ERRORS = (
    SnapshotUnstableError,
    SnapshotUnsafeError,
    sqlite3.DatabaseError,
    KeyError,
    TypeError,
)


def _with_metadata_refresh(args: argparse.Namespace, writer):
    """Wrap a staging writer so it also merges Zotero fields, when --refresh-zotero-metadata is set."""
    if not getattr(args, "refresh_zotero_metadata", False):
        return writer, None
    config_path = args.config if args.config is not None else resolve_config_path()
    return with_zotero_metadata(writer, load_config(config_path).zotero_sqlite)


def _default_rebuild_source(index_root: Path) -> Path | None:
    """Pick rebuild-index's default JSONL source: current generation, else the legacy sidecar."""
    current = current_generation_jsonl(index_root)
    if current is not None:
        return current
    legacy = index_root / "zotero_text_index.jsonl"
    return legacy if legacy.is_file() else None


def _reject_outside_output_root(output_root: Path, candidate: Path | None, flag: str) -> bool:
    """Return True (and print an error) when an explicit path escapes the managed output root.

    The pipeline write lock lives at ``output_root``; a write target outside that tree would be
    silently unprotected by the lock the command just took, so it is rejected up front. Symlinks
    are resolved before comparison so a link inside the root cannot smuggle writes outside it.
    """
    if candidate is None:
        return False
    resolved_root = output_root.resolve()
    resolved = candidate.resolve()
    if resolved != resolved_root and resolved_root not in resolved.parents:
        print(
            f"{flag} ({candidate}) resolves outside the configured output_root ({output_root}); "
            "the pipeline lock only covers writes inside output_root, so this path is refused.",
            file=sys.stderr,
        )
        return True
    return False


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="zotero-pdf-text")
    subparsers = parser.add_subparsers(dest="command", required=True)
    check_setup = subparsers.add_parser(
        "check-setup",
        help="Validate config paths and environment before running a conversion. Read-only.",
    )
    check_setup.add_argument("--config", type=Path, default=resolve_config_path(), help="Path to project config JSON. Default: resolved for this machine.")
    check_setup.add_argument(
        "--require-mcp",
        action="store_true",
        help="Fail if the mcp extra isn't installed. Informational-only by default.",
    )
    check_setup.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    dry_run = subparsers.add_parser("dry-run", help="Map Zotero metadata to linked and stored PDFs without conversion.")
    dry_run.add_argument("--config", type=Path, default=resolve_config_path(), help="Path to project config JSON. Default: resolved for this machine.")
    sample = subparsers.add_parser("convert-sample", help="Convert a small mapped_verified PDF sample to Markdown.")
    sample.add_argument("--config", type=Path, default=resolve_config_path(), help="Path to project config JSON. Default: resolved for this machine.")
    sample.add_argument("--mapping-report", type=Path, required=True, help="Path to mapping_report.csv from a dry-run.")
    sample.add_argument("--limit", type=int, default=10, help="Maximum number of mapped_verified PDFs to convert.")
    sample.add_argument("--output-dir", type=Path, default=None, help="Optional output folder for this sample run.")
    sample.add_argument("--force", action="store_true", help="Reconvert PDFs even when Markdown already exists.")
    sample.add_argument(
        "--workers",
        type=int,
        default=None,
        help=f"Number of parallel Markdown conversion workers. Default: max(1, CPU cores - 4), currently {default_worker_count()}.",
    )
    sample.add_argument("--timeout-seconds", type=int, default=600, help="Per-PDF extraction timeout in seconds.")
    reconvert = subparsers.add_parser("reconvert-library", help="Run a resumable, isolated full reconversion job.")
    reconvert.add_argument("--config", type=Path, default=resolve_config_path())
    reconvert.add_argument("--mapping-report", type=Path, help="Verified mapping CSV from dry-run; required for a new job.")
    reconvert.add_argument("--run-dir", type=Path, help="Run directory beneath output_root/runs; required for resume/publication retry.")
    reconvert.add_argument("--background", action="store_true", help="Detach the worker and append output to progress.log.")
    reconvert.add_argument("--resume", action="store_true", help="Resume an existing job using its saved request and checkpoints.")
    reconvert.add_argument("--publish", action="store_true", help="Publish a successor index after conversion, retaining existing records on failure.")
    reconvert.add_argument("--publish-only", action="store_true", help="Retry publication from a completed manifest without conversion.")
    reconvert.add_argument("--workers", type=int, default=None)
    reconvert.add_argument("--timeout-seconds", type=int, default=600)
    status = subparsers.add_parser("reconversion-status", help="Read job status and recorded conversion outcomes as JSON.")
    status.add_argument("--run-dir", type=Path, required=True)
    verified = subparsers.add_parser("convert-verified", help="Convert mapped_verified PDFs to Markdown.")
    verified.add_argument("--config", type=Path, default=resolve_config_path(), help="Path to project config JSON. Default: resolved for this machine.")
    verified.add_argument("--mapping-report", type=Path, required=True, help="Path to mapping_report.csv from a dry-run.")
    verified.add_argument("--limit", type=int, default=None, help="Optional maximum number of mapped_verified PDFs.")
    verified.add_argument("--output-dir", type=Path, default=None, help="Optional output folder for this conversion run.")
    verified.add_argument(
        "--resume",
        action="store_true",
        help="Reuse an existing output folder, reuse existing Markdown bodies, and refresh metadata front matter.",
    )
    verified.add_argument("--force", action="store_true", help="Reconvert PDFs even when Markdown already exists.")
    verified.add_argument(
        "--workers",
        type=int,
        default=None,
        help=f"Number of parallel Markdown conversion workers. Default: max(1, CPU cores - 4), currently {default_worker_count()}.",
    )
    verified.add_argument("--timeout-seconds", type=int, default=600, help="Per-PDF extraction timeout in seconds.")
    unverified = subparsers.add_parser(
        "verify-unverified",
        help="Convert mapped_unverified PDFs to quarantine Markdown and write full-text review decisions.",
    )
    unverified.add_argument("--config", type=Path, default=resolve_config_path(), help="Path to project config JSON. Default: resolved for this machine.")
    unverified.add_argument("--mapping-report", type=Path, required=True, help="Path to mapping_report.csv from a dry-run.")
    unverified.add_argument("--limit", type=int, default=None, help="Optional maximum number of mapped_unverified PDFs.")
    unverified.add_argument("--output-dir", type=Path, default=None, help="Optional output folder for this review run.")
    unverified.add_argument("--resume", action="store_true", help="Reuse an existing output folder and Markdown bodies.")
    unverified.add_argument("--force", action="store_true", help="Reconvert PDFs even when quarantine Markdown already exists.")
    unverified.add_argument(
        "--include-possible-mismatch",
        action="store_true",
        help="Also review possible_mismatch rows; default reviews only mapped_unverified.",
    )
    unverified.add_argument(
        "--workers",
        type=int,
        default=None,
        help=f"Number of parallel Markdown conversion workers. Default: max(1, CPU cores - 4), currently {default_worker_count()}.",
    )
    unverified.add_argument("--timeout-seconds", type=int, default=600, help="Per-PDF extraction timeout in seconds.")
    unverified.add_argument(
        "--agent-batch-size",
        type=int,
        default=25,
        help="Rows per agent_batches JSONL file for cheap LLM review of ambiguous cases; 0 disables batches.",
    )
    unverified.add_argument(
        "--index-jsonl",
        type=Path,
        default=None,
        help=(
            "Sidecar full-text index to check for already-resolved attachments, which are skipped "
            "rather than reconverted and rescored. Default: <output_root>/index/zotero_text_index.jsonl."
        ),
    )
    apply_review = subparsers.add_parser(
        "apply-verification",
        help="Promote accepted unverified reviews into a conversion-manifest-compatible trusted manifest.",
    )
    apply_review.add_argument("--review", type=Path, required=True, help="review.jsonl or reviewed JSONL from agents.")
    apply_review.add_argument(
        "--base-manifest",
        type=Path,
        default=None,
        help="Existing trusted manifest.csv to prepend before promoted rows.",
    )
    apply_review.add_argument("--output-manifest", type=Path, required=True, help="Manifest path to write.")
    apply_review.add_argument(
        "--min-confidence",
        type=float,
        default=0.92,
        help="Minimum confidence required to promote an accepted review row.",
    )
    rebuild_index = subparsers.add_parser(
        "rebuild-index",
        help=(
            "Build and atomically publish a complete managed index generation (JSONL + SQLite FTS) "
            "under <output_root>/index/versions/. Also the one-time migration command from the "
            "legacy standalone zotero_text_index.jsonl/.sqlite layout."
        ),
    )
    rebuild_index.add_argument("--config", type=Path, default=None, help="Path to project config JSON. Default: resolved for this machine.")
    rebuild_index.add_argument(
        "--output-root",
        type=Path,
        default=None,
        help="Explicit output root to manage instead of the config's output_root (advanced/standalone use).",
    )
    rebuild_index_source = rebuild_index.add_mutually_exclusive_group()
    rebuild_index_source.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="Conversion manifest.csv to rebuild the whole index from.",
    )
    rebuild_index_source.add_argument(
        "--from-jsonl",
        type=Path,
        default=None,
        help=(
            "Existing JSONL sidecar to snapshot into the first managed generation. Default when "
            "neither source is given: the current generation's JSONL (pure re-chunk rebuild), else "
            "the legacy <output_root>/index/zotero_text_index.jsonl (migration)."
        ),
    )
    rebuild_index.add_argument(
        "--keep-current",
        action="store_true",
        help=(
            "With --manifest: keep the current generation's record for every attachment the manifest "
            "did not convert (for example a row that failed), instead of dropping it."
        ),
    )
    rebuild_index.add_argument("--chunk-chars", type=int, default=None, help="Maximum characters per searchable chunk.")
    rebuild_index.add_argument("--overlap-chars", type=int, default=None, help="Characters of overlap between chunks.")
    rebuild_index.add_argument("--refresh-zotero-metadata", action="store_true", help=REFRESH_METADATA_HELP)
    rebuild_index.add_argument("--refresh-annotations", action="store_true", help=REFRESH_ANNOTATIONS_FLAG_HELP)
    refresh_annotations = subparsers.add_parser(
        "refresh-annotations",
        help=(
            "Read Zotero's PDF annotations (highlights, underlines, notes) from a read-only copy "
            "of the Zotero database into the annotation store beside the index. Writes nothing "
            "to Zotero or PDFs."
        ),
    )
    refresh_annotations.add_argument("--config", type=Path, default=None, help="Path to project config JSON. Default: resolved for this machine.")
    refresh_annotations.add_argument(
        "--output-root",
        type=Path,
        default=None,
        help="Explicit output root whose index folder receives the store, instead of the config's output_root.",
    )
    update_index = subparsers.add_parser(
        "update-index",
        help=(
            "Publish a successor managed generation: current generation's records plus a conversion "
            "manifest's new rows (already-indexed attachment keys are skipped)."
        ),
    )
    update_index.add_argument("--config", type=Path, default=None, help="Path to project config JSON. Default: resolved for this machine.")
    update_index.add_argument("--refresh-zotero-metadata", action="store_true", help=REFRESH_METADATA_HELP)
    update_index.add_argument("--refresh-annotations", action="store_true", help=REFRESH_ANNOTATIONS_FLAG_HELP)
    update_index.add_argument(
        "--output-root",
        type=Path,
        default=None,
        help="Explicit output root to manage instead of the config's output_root (advanced/standalone use).",
    )
    update_index.add_argument(
        "--manifest", type=Path, required=True,
        help="Conversion manifest.csv with rows to add or explicitly replace (e.g. from apply-verification).",
    )
    update_index.add_argument(
        "--replace-existing", action="store_true",
        help="Replace indexed keys from completed, verified conversions with matching source provenance.",
    )
    output_status_parser = subparsers.add_parser(
        "output-status",
        help="Show where the published index's converted Markdown files live. Read-only.",
    )
    output_status_parser.add_argument("--config", type=Path, default=None, help="Path to project config JSON.")
    output_status_parser.add_argument("--output-root", type=Path, default=None, help="Explicit output root instead of config.")
    output_status_parser.add_argument("--list-files", action="store_true", help="List every indexed Markdown path.")
    output_status_parser.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    ensure = subparsers.add_parser("ensure-zotero", help="Start Zotero if needed and report connector health.")
    ensure.add_argument("--zotero-exe", type=Path, default=DEFAULT_ZOTERO_EXE, help="Path to zotero.exe.")
    ensure.add_argument("--wait-seconds", type=int, default=15, help="Seconds to wait for Zotero startup.")
    ensure.add_argument("--no-launch", action="store_true", help="Only check status; do not launch Zotero.")
    ensure.add_argument("--require-connector", action="store_true", help="Return non-zero if the local connector ping fails.")
    ensure.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    search = subparsers.add_parser("search-fts", help="Search the SQLite FTS full-text index.")
    search.add_argument("--db", type=Path, default=DEFAULT_FTS_DB, help="SQLite FTS database path.")
    search.add_argument("--query", default=None, help="Search query (optional when --author, --title or --citation-key is given).")
    search.add_argument("--author", default=None, help="Require all these words in the creators field (any creator role).")
    search.add_argument("--title", default=None, help="Require all these words in the title.")
    search.add_argument("--citation-key", default=None, help="Require all these words in the citation key (whole words, case-insensitive).")
    search.add_argument(
        "--abstract", default=None, help="Require all these words in the Zotero abstract (records without one never match)."
    )
    search.add_argument(
        "--tag",
        action="append",
        default=None,
        help="Require a Zotero tag containing these words in order (whole words); can be repeated, all must match.",
    )
    search.add_argument("--year-from", type=int, default=None, help="Earliest publication year, inclusive.")
    search.add_argument("--year-to", type=int, default=None, help="Latest publication year, inclusive.")
    search.add_argument(
        "--search-mode",
        choices=("all_terms", "any_terms", "phrase", "near"),
        default="all_terms",
        help=(
            "Match all normalized terms (default), any term, the normalized phrase, or all terms "
            "within --near-distance tokens of each other. A term ending in * matches as a prefix."
        ),
    )
    search.add_argument(
        "--near-distance",
        type=int,
        default=None,
        help="With --search-mode near: maximum tokens between the terms (default 10, at most 100).",
    )
    search.add_argument(
        "--stemming",
        action="store_true",
        help="Match English word forms (model, models, modeling) using the stemmed index.",
    )
    search.add_argument(
        "--reference-lists",
        choices=REFERENCE_LISTS,
        default=DEFAULT_REFERENCE_LISTS,
        help=(
            "Search reference lists (bibliographies) too (include, the default), skip them (exclude: "
            "what papers say), or search only them (only: papers citing a work; needs --query and "
            "matches body text only)."
        ),
    )
    search.add_argument("--limit", type=int, default=10, help="Maximum results.")
    search.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    fulltext = subparsers.add_parser("get-fulltext", help="Fetch bounded converted full text for one attachment.")
    fulltext.add_argument("--db", type=Path, default=DEFAULT_FTS_DB, help="SQLite FTS database path.")
    fulltext.add_argument("--attachment-key", required=True, help="Zotero attachment key.")
    fulltext.add_argument("--chunk-index", type=int, default=None, help="Optional chunk index to fetch.")
    fulltext.add_argument("--max-chars", type=int, default=12000, help="Maximum text characters to print.")
    fulltext.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    degraded = subparsers.add_parser(
        "list-degraded-records",
        help="List indexed records whose extracted text looks degraded or unusable (read-only).",
        description=(
            "List records whose extraction-quality label is degraded or unusable, worst first. "
            "Their text may be incomplete or missing, so a search that does not find them is not "
            "evidence the paper lacks the passage. The list is a worklist for OCR or "
            "reconversion; this command changes nothing."
        ),
    )
    degraded.add_argument("--db", type=Path, default=DEFAULT_FTS_DB, help="SQLite FTS database path.")
    degraded.add_argument(
        "--label", choices=("degraded", "unusable", "all"), default="all",
        help="Which labels to list (default: both degraded and unusable).",
    )
    degraded.add_argument("--limit", type=int, default=None, help="Maximum records to list.")
    degraded.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    index_stats = subparsers.add_parser(
        "index-stats",
        aliases=[DEPRECATED_INDEX_STATS_COMMAND],
        help="Summarize the rows in the published index generation.",
        description=(
            "Statistics about one published index generation: how many records and chunks it "
            "holds and how they break down by classification, identity status and extraction "
            "tool. These describe the indexed snapshot, not what share of the Zotero library "
            "is indexed -- an attachment that was never converted appears in none of them. Use "
            "`audit-library` for source-library health."
        ),
    )
    index_stats.add_argument("--db", type=Path, default=DEFAULT_FTS_DB, help="SQLite FTS database path.")
    index_stats.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    audit_library_parser = subparsers.add_parser(
        "audit-library",
        help="Compare the Zotero mapping, converted files on disk, and the published index.",
        description=(
            "Read-only drift report. Consumes an existing dry-run mapping snapshot and compares "
            "it against the filesystem and the published index generation's JSONL. Moves, "
            "renames and rewrites nothing. An attachment can hold several statuses at once, so "
            "the reported counts overlap and do not sum to the item total."
        ),
    )
    audit_library_parser.add_argument(
        "--config", type=Path, default=resolve_config_path(), help="Path to project config JSON. Default: resolved for this machine."
    )
    audit_library_parser.add_argument(
        "--mapping-report",
        type=Path,
        required=True,
        help="Existing mapping_report.jsonl, or the run directory containing it. Produce one with 'dry-run'.",
    )
    audit_library_parser.add_argument(
        "--full",
        action="store_true",
        help=(
            "Re-hash every source PDF from disk. source_changed is evaluated either way -- the "
            "dry-run snapshot already carries a hash per PDF -- so this makes the comparison "
            "current rather than possible, and additionally covers index-only rows."
        ),
    )
    audit_library_parser.add_argument(
        "--status",
        action="append",
        choices=sorted(ALL_STATUSES),
        default=None,
        help="Only list items holding this status. Repeatable. Summary counts always cover the whole library.",
    )
    audit_library_parser.add_argument(
        "--output", type=Path, default=None, help="Write the full JSON report here instead of listing items on stdout."
    )
    plan_provenance = subparsers.add_parser(
        "plan-provenance-reconvert",
        help="Plan targeted reconversion of indexed records with unknown source provenance. Read-only.",
        description=(
            "Buckets every published record without a source_sha256 into eligible, missing_pdf, "
            "identity_uncertain, not_in_zotero or membership_unchecked, and writes plan.json and "
            "plan.csv with counts and a size/page estimate. Changes no Markdown, index or Zotero "
            "data. An ordinary rebuild-index never backfills provenance; only reconversion can."
        ),
    )
    plan_provenance.add_argument(
        "--config", type=Path, default=resolve_config_path(), help="Path to project config JSON. Default: resolved for this machine."
    )
    plan_provenance.add_argument(
        "--mapping-report",
        type=Path,
        required=True,
        help="Existing mapping_report.jsonl, or the run directory containing it. Produce one with 'dry-run'.",
    )
    plan_provenance.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Directory for the new plan. Default: <output_root>/runs/<date>_<time>_provenance-reconvert_<id>/.",
    )
    plan_provenance.add_argument("--json", action="store_true", help="Print the plan summary as JSON.")
    apply_provenance = subparsers.add_parser(
        "apply-provenance-reconvert",
        help="Reconvert selected eligible rows of a provenance plan and publish validated replacements.",
        description=(
            "Reconverts the plan's eligible rows (or --keys / --limit of them) in the plan's "
            "dedicated run directory, recording the source hash measured around each extraction, "
            "then publishes only completed, verified, hash-bearing results through the validated "
            "replacement path. Failed or uncertain rows keep their old indexed record. Re-running "
            "after an interruption resumes from the run directory's checkpoint."
        ),
    )
    apply_provenance.add_argument(
        "--config", type=Path, default=resolve_config_path(), help="Path to project config JSON. Default: resolved for this machine."
    )
    apply_provenance.add_argument("--plan", type=Path, required=True, help="plan.json, or the plan directory containing it.")
    apply_provenance.add_argument(
        "--keys", nargs="+", default=None, help="Only these attachment keys (must be eligible rows of the plan)."
    )
    apply_provenance.add_argument("--limit", type=int, default=None, help="Convert at most this many eligible rows.")
    apply_provenance.add_argument(
        "--workers",
        type=int,
        default=None,
        help=f"Number of parallel Markdown conversion workers. Default: max(1, CPU cores - 4), currently {default_worker_count()}.",
    )
    apply_provenance.add_argument("--timeout-seconds", type=int, default=600, help="Per-PDF extraction timeout in seconds.")
    apply_provenance.add_argument("--json", action="store_true", help="Print the full per-row report as JSON.")
    plan_repair = subparsers.add_parser(
        "plan-index-repair",
        help="Plan selective index repairs from the library audit's findings. Read-only.",
        description=(
            "Runs the audit-library rules and sorts every indexed attachment with a finding into "
            "safe (metadata-only refresh), reconvert (stale Markdown or changed PDF on a verified "
            "identity), or review (missing files, orphaned or duplicate records, uncertain "
            "identity; never applied automatically). Writes plan.json and plan.csv with counts and "
            "capped example keys. Changes no Markdown, index or Zotero data."
        ),
    )
    plan_repair.add_argument(
        "--config", type=Path, default=resolve_config_path(), help="Path to project config JSON. Default: resolved for this machine."
    )
    plan_repair.add_argument(
        "--mapping-report",
        type=Path,
        required=True,
        help="Existing mapping_report.jsonl, or the run directory containing it. Produce one with 'dry-run'.",
    )
    plan_repair.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Directory for the new plan. Default: <output_root>/runs/<date>_<time>_index-repair_<id>/.",
    )
    plan_repair.add_argument("--full", action="store_true", help="Re-hash every source PDF, as audit-library --full does. Slow.")
    plan_repair.add_argument("--json", action="store_true", help="Print the plan summary as JSON.")
    apply_repair = subparsers.add_parser(
        "apply-index-repair",
        help="Apply selected safe/reconvert rows of an index repair plan as one new index generation.",
        description=(
            "Re-validates each selected row against the current generation and Zotero, refreshes "
            "metadata in place (keeping text, source hash and enrichment), reconverts and replaces "
            "through the validated replacement path, removes explicitly approved orphaned records, "
            "and publishes one generation. Every other record is kept verbatim. Nothing is applied "
            "without --group, --keys or --remove-keys; review rows are never applied."
        ),
    )
    apply_repair.add_argument(
        "--config", type=Path, default=resolve_config_path(), help="Path to project config JSON. Default: resolved for this machine."
    )
    apply_repair.add_argument("--plan", type=Path, required=True, help="plan.json, or the plan directory containing it.")
    apply_repair.add_argument(
        "--group",
        action="append",
        choices=list(index_repair.APPLICABLE_GROUPS),
        default=None,
        help="Apply this group's rows (repeatable). review is never applied.",
    )
    apply_repair.add_argument("--keys", nargs="+", default=None, help="Only these attachment keys (safe or reconvert rows).")
    apply_repair.add_argument(
        "--remove-keys",
        nargs="+",
        default=None,
        help=(
            "Drop the index records of these orphaned_index review rows (Zotero no longer lists "
            "them). Re-checked against Zotero; no Markdown or PDF file is deleted."
        ),
    )
    apply_repair.add_argument("--limit", type=int, default=None, help="Apply at most this many safe/reconvert rows.")
    apply_repair.add_argument(
        "--workers",
        type=int,
        default=None,
        help=f"Number of parallel Markdown conversion workers. Default: max(1, CPU cores - 4), currently {default_worker_count()}.",
    )
    apply_repair.add_argument("--timeout-seconds", type=int, default=600, help="Per-PDF extraction timeout in seconds.")
    apply_repair.add_argument("--json", action="store_true", help="Print the full per-row report as JSON.")
    library_status_parser = subparsers.add_parser(
        "library-status",
        help="Summarize library health: what the index holds and whether the library still matches it.",
        description=(
            "The summary form of audit-library: the same read-only comparison, reported as "
            "counts without the per-item evidence. It deliberately does not present index row "
            "counts as library coverage -- an index row count describes the indexed snapshot "
            "and says nothing about whether the source library still matches it. Use "
            "`audit-library` when you need to know which attachments are involved, and "
            "`index-stats` for statistics about the indexed snapshot itself."
        ),
    )
    library_status_parser.add_argument(
        "--config", type=Path, default=resolve_config_path(), help="Path to project config JSON. Default: resolved for this machine."
    )
    library_status_parser.add_argument(
        "--mapping-report",
        type=Path,
        required=True,
        help="Existing mapping_report.jsonl, or the run directory containing it. Produce one with 'dry-run'.",
    )
    library_status_parser.add_argument(
        "--full",
        action="store_true",
        help=(
            "Re-hash every source PDF from disk, making source_changed current rather than "
            "as-of-the-snapshot. Same meaning as audit-library --full, and the same cost."
        ),
    )
    library_status_parser.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    audit_library_parser.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    bibtex_check = subparsers.add_parser("bibtex-check", help="Check Better BibTeX JSON-RPC availability.")
    bibtex_check.add_argument("--endpoint", default=DEFAULT_BBT_ENDPOINT, help="Better BibTeX JSON-RPC endpoint.")
    bibtex_export = subparsers.add_parser("bibtex-export", help="Export Better BibTeX/BibLaTeX entries by citation key.")
    _add_bibtex_key_args(bibtex_export)
    bibtex_export.add_argument("--translator", default=DEFAULT_BBT_TRANSLATOR, help="BBT translator name.")
    bibtex_export.add_argument("--endpoint", default=DEFAULT_BBT_ENDPOINT, help="Better BibTeX JSON-RPC endpoint.")
    bibtex_export.add_argument("--library-id", default=None, help="Optional Zotero library ID. Omit for My Library.")
    bibtex_export.add_argument("--output", type=Path, default=None, help="Optional .bib file to write instead of stdout.")
    bibtex_export.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    bibtex_add = subparsers.add_parser("bibtex-add", help="Append missing Better BibTeX entries to a references.bib file.")
    _add_bibtex_key_args(bibtex_add)
    bibtex_add.add_argument("--references-bib", type=Path, required=True, help="LaTeX project references.bib path.")
    bibtex_add.add_argument("--translator", default=DEFAULT_BBT_TRANSLATOR, help="BBT translator name.")
    bibtex_add.add_argument("--endpoint", default=DEFAULT_BBT_ENDPOINT, help="Better BibTeX JSON-RPC endpoint.")
    bibtex_add.add_argument("--library-id", default=None, help="Optional Zotero library ID. Omit for My Library.")
    bibtex_add.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    ingest = subparsers.add_parser("ingest-candidates", help="Dry-run dedupe for an LLM article import queue.")
    ingest.add_argument("--config", type=Path, default=resolve_config_path(), help="Path to project config JSON. Default: resolved for this machine.")
    ingest.add_argument("--input", type=Path, required=True, help="Candidate queue JSONL or JSON array.")
    ingest.add_argument("--output", type=Path, default=None, help="Optional JSONL dry-run report to write.")
    ingest_approved_parser = subparsers.add_parser(
        "ingest-approved",
        help="Deprecated guarded write entrypoint; use zotero-write plan/validate/apply.",
    )
    ingest_approved_parser.add_argument("--input", type=Path, required=True, help="Approved candidate JSONL.")
    zotero_write = subparsers.add_parser("zotero-write", help="Approval-gated Zotero write-plan workflow.")
    write_subparsers = zotero_write.add_subparsers(dest="write_command", required=True)
    write_plan = write_subparsers.add_parser("plan", help="Create an audited Zotero write plan from candidates.")
    write_plan.add_argument("--config", type=Path, default=resolve_config_path(), help="Path to project config JSON. Default: resolved for this machine.")
    write_plan.add_argument("--input", type=Path, required=True, help="Candidate queue JSONL or JSON array.")
    write_plan.add_argument("--output", type=Path, required=True, help="Write-plan JSONL to create.")
    write_validate = write_subparsers.add_parser("validate", help="Validate a Zotero write plan.")
    write_validate.add_argument("--plan", type=Path, required=True, help="Write-plan JSONL.")
    write_validate.add_argument(
        "--require-approved",
        action="store_true",
        help="Require approval_status='approved' for all write operations.",
    )
    write_approve = write_subparsers.add_parser("approve", help="Approve selected 1-based rows in a write plan.")
    write_approve.add_argument("--plan", type=Path, required=True, help="Write-plan JSONL to update in place.")
    write_approve.add_argument(
        "--rows",
        required=True,
        help="Comma-, semicolon-, or whitespace-separated 1-based row numbers to approve.",
    )
    write_apply = write_subparsers.add_parser("apply", help="Generate approved Zotero JavaScript from a write plan.")
    write_apply.add_argument("--plan", type=Path, required=True, help="Approved write-plan JSONL.")
    write_apply.add_argument("--approve", action="store_true", help="Required explicit approval gate.")
    write_apply.add_argument("--out-script", type=Path, required=True, help="Generated Zotero JavaScript path.")
    write_apply.add_argument(
        "--no-auto-run",
        action="store_true",
        help="Do not attempt local auto-run discovery; just write the JavaScript script.",
    )
    write_apply.add_argument(
        "--no-local-api",
        action="store_true",
        help="Do not apply through Zotero's local API; use debug-bridge (or the script by hand).",
    )
    write_status = write_subparsers.add_parser("status", help="Summarize a Zotero write plan.")
    write_status.add_argument("--plan", type=Path, required=True, help="Write-plan JSONL.")
    local_api = subparsers.add_parser(
        "zotero-local-api", help="Zotero's local API: write authorization and status (Zotero 10+ for writes)."
    )
    local_api_subparsers = local_api.add_subparsers(dest="local_api_command", required=True)
    for name, help_text in (
        ("status", "Report the running Zotero, its local API and whether write access is stored. Read-only."),
        ("authorize", "Ask Zotero for persistent write access. Opens a dialog in Zotero; choose 'Always Allow'."),
        ("forget", "Delete the stored write key for the running Zotero (Zotero keeps its own record)."),
    ):
        sub = local_api_subparsers.add_parser(name, help=help_text)
        sub.add_argument("--endpoint", default=DEFAULT_LOCAL_API_ENDPOINT, help="Local API base URL.")
        sub.add_argument("--json", action="store_true", help="Print JSON.")
    import_doi = subparsers.add_parser(
        "import-doi",
        help=(
            "Add a reference to Zotero by DOI: fetches the record from doi.org and has Zotero's own "
            "import translators save it through the connector (no plugins required). The item goes "
            "into the collection selected in Zotero's window (My Library only), or into --collection. "
            "Checks for an existing item first, live when possible, else a verified copy of "
            "zotero.sqlite; refuses to import if none can be read."
        ),
    )
    import_doi.add_argument("--doi", required=True, help="DOI to import (e.g. 10.1037/xge0001375).")
    import_doi.add_argument("--config", type=Path, default=resolve_config_path(), help="Path to project config JSON. Default: resolved for this machine.")
    import_doi.add_argument(
        "--connector-endpoint",
        default=DEFAULT_CONNECTOR_ENDPOINT,
        help="Zotero connector base URL.",
    )
    import_doi.add_argument(
        "--debug-bridge-endpoint",
        default=DEFAULT_DEBUG_BRIDGE_ENDPOINT,
        help="debug-bridge execute endpoint (requires plugin + ZOTERO_DEBUG_BRIDGE_TOKEN env var).",
    )
    import_doi.add_argument(
        "--debug-bridge-token",
        default="",
        help="debug-bridge Bearer token (overrides ZOTERO_DEBUG_BRIDGE_TOKEN env var).",
    )
    import_doi.add_argument(
        "--collection",
        default=None,
        help=(
            "Put the new item into this collection of My Library: its path as Parent/Child, or its "
            "name if unique. Checked before anything is written. Zotero's window then shows it."
        ),
    )
    import_doi.add_argument(
        "--with-pdf",
        action="store_true",
        help=(
            "After the import (or for the item already in the library), attach a PDF: skip when the "
            "item already has one, otherwise run find-pdf and, if it finds nothing and --pdf-url is "
            "given, link-pdf --url. Adds 'steps' and 'pdf_outcome' to the output. Requires debug-bridge."
        ),
    )
    import_doi.add_argument(
        "--pdf-url",
        default=None,
        help="Direct https link to the PDF, used only when find-pdf finds nothing (requires --with-pdf).",
    )
    check_pdf = subparsers.add_parser(
        "check-pdf",
        help=(
            "Check whether a Zotero item has a PDF attachment. Reads live from Zotero through "
            "debug-bridge when available, else a verified copy of zotero.sqlite (labelled as not "
            "live); exits 1 with found: null when neither can be read."
        ),
    )
    check_pdf.add_argument("--key", required=True, help="Zotero item key (8-character alphanumeric).")
    check_pdf.add_argument("--config", type=Path, default=resolve_config_path(), help="Path to project config JSON. Default: resolved for this machine.")
    check_pdf.add_argument("--json", action="store_true", help="Print machine-readable JSON.")
    check_pdf.add_argument(
        "--debug-bridge-endpoint",
        default=DEFAULT_DEBUG_BRIDGE_ENDPOINT,
        help="debug-bridge execute endpoint (requires plugin + ZOTERO_DEBUG_BRIDGE_TOKEN env var).",
    )
    check_pdf.add_argument(
        "--debug-bridge-token",
        default="",
        help="debug-bridge Bearer token (overrides ZOTERO_DEBUG_BRIDGE_TOKEN env var).",
    )
    find_pdf = subparsers.add_parser(
        "find-pdf",
        help=(
            "Trigger Zotero's own 'Find Available PDF' search for an item that has no PDF "
            "attachment yet (requires the debug-bridge plugin). Reports the final attachment key "
            "after a ZotMoov auto-move and outcome attached/not_found/unsettled/unknown; only "
            "'attached' yields a usable attachment_key."
        ),
    )
    find_pdf.add_argument("--key", required=True, help="Zotero item key (8-character alphanumeric).")
    find_pdf.add_argument("--config", type=Path, default=resolve_config_path(), help="Path to project config JSON. Default: resolved for this machine.")
    find_pdf.add_argument(
        "--debug-bridge-endpoint",
        default=DEFAULT_DEBUG_BRIDGE_ENDPOINT,
        help="debug-bridge execute endpoint (requires plugin + ZOTERO_DEBUG_BRIDGE_TOKEN env var).",
    )
    find_pdf.add_argument(
        "--debug-bridge-token",
        default="",
        help="debug-bridge Bearer token (overrides ZOTERO_DEBUG_BRIDGE_TOKEN env var).",
    )
    link_pdf = subparsers.add_parser(
        "link-pdf",
        help=(
            "--file: attach a local PDF to a Zotero item so that it ends up, copied and renamed by "
            "the ZotMoov plugin, as a linked file in the managed linked-attachments folder. Use this "
            "instead of manually attaching a PDF found outside Zotero's storage -- a plain link left "
            "at its original location becomes a dangling attachment if that location is ever cleaned "
            "up. On Zotero 10 with local API write access (zotero-local-api authorize) it uploads a "
            "copy and waits for ZotMoov's auto-move, leaving the source file in place; otherwise it "
            "uses debug-bridge, where ZotMoov moves the source file. Needs ZotMoov either way. --url: download the PDF from a direct https link (public hosts only, size cap, "
            "must be a PDF), store it in Zotero as a copy (a ZotMoov auto-move is awaited like "
            "find-pdf) and check its SHA-256; refuses when the item already has a PDF unless "
            "--allow-additional. Both use the same route: Zotero 10's local API when write access was "
            "granted (files over 15 MB prefer debug-bridge), otherwise debug-bridge."
        ),
    )
    link_pdf.add_argument("--key", required=True, help="Zotero parent item key (8-character alphanumeric).")
    link_pdf_source = link_pdf.add_mutually_exclusive_group(required=True)
    link_pdf_source.add_argument("--file", help="Absolute path to the local PDF to attach.")
    link_pdf_source.add_argument("--url", help="Direct https link to the PDF to download and attach.")
    link_pdf.add_argument(
        "--allow-additional",
        action="store_true",
        help="With --url: attach even when the item already has a PDF attachment.",
    )
    link_pdf.add_argument(
        "--max-mb",
        type=float,
        default=None,
        help="With --url: largest download accepted, in MB (default 200).",
    )
    link_pdf.add_argument(
        "--no-local-api",
        action="store_true",
        help="Do not use Zotero's local API; attach through debug-bridge.",
    )
    link_pdf.add_argument("--config", type=Path, default=resolve_config_path(), help="Path to project config JSON. Default: resolved for this machine.")
    link_pdf.add_argument(
        "--debug-bridge-endpoint",
        default=DEFAULT_DEBUG_BRIDGE_ENDPOINT,
        help="debug-bridge execute endpoint (requires plugin + ZOTERO_DEBUG_BRIDGE_TOKEN env var).",
    )
    link_pdf.add_argument(
        "--debug-bridge-token",
        default="",
        help="debug-bridge Bearer token (overrides ZOTERO_DEBUG_BRIDGE_TOKEN env var).",
    )
    convert_new = subparsers.add_parser(
        "convert-new",
        help=(
            "Incremental pipeline: run dry-run, detect new items not yet in the JSONL index, "
            "convert them, and merge into the index and FTS database."
        ),
    )
    convert_new.add_argument("--config", type=Path, default=resolve_config_path(), help="Path to project config JSON. Default: resolved for this machine.")
    convert_new.add_argument(
        "--workers",
        type=int,
        default=None,
        help=f"Parallel conversion workers. Default: {default_worker_count()}.",
    )
    convert_new.add_argument("--timeout-seconds", type=int, default=600, help="Per-PDF timeout in seconds.")
    ocr_images = subparsers.add_parser(
        "ocr-images",
        help=(
            "Read a single paper's already-extracted figure/equation PNGs with a locally served "
            "OCR model and splice the recognised content back into its markdown. Use when "
            "conversion left opaque image placeholders where display equations or tables used to "
            "be. Requires a running Ollama server with the configured OCR model pulled."
        ),
    )
    ocr_images.add_argument("--key", required=True, help="Zotero attachment key.")
    ocr_images.add_argument("--config", type=Path, default=resolve_config_path(), help="Path to project config JSON. Default: resolved for this machine.")
    ocr_images.add_argument(
        "--dry-run",
        action="store_true",
        help="Classify the crops and print the table without contacting the OCR model.",
    )
    ocr_images.add_argument(
        "--force",
        action="store_true",
        help="Re-enrich a paper that was already enriched (re-appends figure descriptions).",
    )
    retry_timeout = subparsers.add_parser(
        "retry-timeout",
        help=(
            "Resolve a recorded extraction-timeout candidate: either permanently skip the primary "
            "extractor for it (no source change needed) or reconvert it with a longer timeout and "
            "promote a successful result into the live manifest/index."
        ),
    )
    retry_timeout.add_argument("--key", required=True, help="Zotero attachment key from timeout_candidates.jsonl.")
    retry_timeout.add_argument("--config", type=Path, default=resolve_config_path(), help="Path to project config JSON. Default: resolved for this machine.")
    retry_timeout_mode = retry_timeout.add_mutually_exclusive_group(required=True)
    retry_timeout_mode.add_argument(
        "--skip",
        action="store_true",
        help="Permanently skip the primary extractor for this attachment (writes timeout_skip_list.json); does not reconvert.",
    )
    retry_timeout_mode.add_argument(
        "--retry",
        action="store_true",
        help="Reconvert with a longer timeout and promote a successful result into the live index.",
    )
    retry_timeout.add_argument(
        "--timeout-seconds",
        type=int,
        default=None,
        help=(
            "Explicit retry timeout in seconds (--retry only); defaults to the candidate's "
            f"suggested_next_timeout_seconds. Hard-capped at {retry_timeout_module.MAX_RETRY_TIMEOUT_SECONDS}."
        ),
    )
    retry_timeout.add_argument(
        "--multiplier",
        type=float,
        default=None,
        help="Multiply the candidate's last attempted timeout instead of --timeout-seconds (--retry only).",
    )
    retry_timeout.add_argument("--reason", default="", help="Free-text note stored with a --skip decision.")
    find_orphan_parents = subparsers.add_parser(
        "find-orphan-parents",
        help=(
            "Scan a dry-run's orphan_pdf rows for plausible Zotero parents by PDF content (title/DOI/"
            "author/year in the early pages), not filename -- the reverse of dry-run's own filename-"
            "based metadata-candidate matching. Explicit opt-in; not part of dry-run. Reports only "
            "high-confidence (classify_identity's own verified status) matches."
        ),
    )
    find_orphan_parents.add_argument("--config", type=Path, default=resolve_config_path(), help="Path to project config JSON. Default: resolved for this machine.")
    find_orphan_parents.add_argument("--mapping-report", type=Path, required=True, help="Path to mapping_report.csv from a dry-run.")
    find_orphan_parents.add_argument("--output-dir", type=Path, default=None, help="Optional output folder for this discovery run.")
    find_orphan_parents.add_argument("--limit", type=int, default=None, help="Optional maximum number of orphan_pdf rows to scan.")
    find_duplicate_attachments = subparsers.add_parser(
        "find-duplicate-attachments",
        help=(
            "Scan a dry-run's mapping report for Zotero items with 2+ linked PDF attachments that "
            "are byte-identical (same SHA-256), and write a trash write-plan for the redundant "
            "copies. Only auto-resolves a group when exactly one filename lacks a trailing numeric "
            "suffix; anything else is reported as ambiguous for manual review. Never touches Zotero "
            "itself -- the generated plan feeds into the existing zotero-write approve/validate/"
            "apply --approve gate."
        ),
    )
    find_duplicate_attachments.add_argument("--config", type=Path, default=resolve_config_path(), help="Path to project config JSON. Default: resolved for this machine.")
    find_duplicate_attachments.add_argument("--mapping-report", type=Path, required=True, help="Path to mapping_report.csv from a dry-run.")
    find_duplicate_attachments.add_argument("--output-dir", type=Path, default=None, help="Optional output folder for this discovery run.")
    orphan_candidate = subparsers.add_parser(
        "orphan-candidate",
        help=(
            "Resolve one suggested (orphan PDF, candidate parent) pairing from orphan_candidates.jsonl: "
            "either dismiss it, or record that you separately confirmed it and ran `link-pdf` yourself."
        ),
    )
    orphan_candidate.add_argument("--config", type=Path, default=resolve_config_path(), help="Path to project config JSON. Default: resolved for this machine.")
    orphan_candidate.add_argument("--orphan-sha256", required=True, help="orphan_sha256 from orphan_candidates.jsonl.")
    orphan_candidate.add_argument("--parent-key", required=True, help="candidate_parent_key from orphan_candidates.jsonl.")
    orphan_candidate_mode = orphan_candidate.add_mutually_exclusive_group(required=True)
    orphan_candidate_mode.add_argument("--skip", action="store_true", help="Dismiss this suggested pairing as not a match.")
    orphan_candidate_mode.add_argument(
        "--mark-resolved",
        action="store_true",
        help="Record that this pairing was confirmed and already attached via `link-pdf` (bookkeeping only; does not attach anything itself).",
    )
    orphan_candidate.add_argument("--reason", default="", help="Free-text note stored with a --skip decision.")
    orphan_candidate.add_argument("--note", default="", help="Free-text note stored with a --mark-resolved decision.")
    install_mcp = subparsers.add_parser(
        "install-mcp",
        help=(
            "Print (or apply) the MCP client registration for this machine's venv/config, "
            "generated from resolved paths instead of hand-edited JSON."
        ),
    )
    install_mcp.add_argument("--server-name", default="zotero-fulltext", help="MCP server name to register.")
    install_mcp.add_argument("--config", type=Path, default=None, help="Path to project config JSON. Default: resolved for this machine.")
    install_mcp.add_argument("--db", type=Path, default=None, help="SQLite FTS database path. Default: <output_root>/index/zotero_text_index.sqlite.")
    install_mcp.add_argument("--enable-bibtex", action="store_true", help="Enable the optional local BibLaTeX export MCP tool: by item key (Zotero's local API, no plugin) and by citation key (Better BibTeX).")
    install_mcp.add_argument(
        "--enable-retry-timeout",
        action="store_true",
        help="Enable timeout skip/retry decisions in MCP; the generated registration includes the explicit config.",
    )
    install_mcp.add_argument(
        "--enable-zotero-launch",
        action="store_true",
        help="Enable the MCP start_zotero tool, so an assistant can open Zotero instead of asking you to.",
    )
    install_mcp.add_argument(
        "--enable-annotations",
        action="store_true",
        help=(
            "Enable the MCP search_annotations and get_annotations tools, which read your Zotero "
            "highlights and notes from the store refresh-annotations writes."
        ),
    )
    install_mcp.add_argument(
        "--zotero-exe",
        type=Path,
        default=None,
        help="Zotero executable for start_zotero when it is not in the default location; requires --enable-zotero-launch.",
    )
    install_mcp.add_argument(
        "--bibtex-endpoint",
        default=None,
        help=(
            "Optional local Better BibTeX endpoint to pass at server startup; its host and port also "
            "serve the item-key export. Requires --enable-bibtex."
        ),
    )
    install_mcp.add_argument(
        "--apply",
        action="store_true",
        help="Also run 'claude mcp add' to register the server, instead of only printing it.",
    )
    install_mcp.add_argument(
        "--codex-config",
        type=Path,
        default=None,
        help="Codex config.toml to compare against (read-only). Default: $CODEX_HOME/config.toml or ~/.codex/config.toml.",
    )
    init = subparsers.add_parser(
        "init",
        help="Find Zotero's data directory and write a config into a workspace folder.",
    )
    setup = subparsers.add_parser(
        "setup",
        help=(
            "Take a plain Zotero install to a registered MCP server: init, check, convert and publish new "
            "PDFs, then register Claude Code (without asking; an existing registration is never replaced)."
        ),
    )
    for command in (init, setup):
        command.add_argument("--workspace", type=Path, default=None, help="Folder for config.json and converted text. Default: ~/ZoteroFullText.")
        command.add_argument("--zotero-data-dir", type=Path, default=None, help="Zotero data directory (holds zotero.sqlite). Default: read from Zotero's profile.")
    setup.add_argument("--no-register", action="store_true", help="Print the client registrations instead of registering Claude Code.")
    return parser


def _print_provenance_plan(summary: dict[str, object]) -> None:
    print(f"Provenance reconversion plan written: {summary['plan_path']}")
    print(f"Records without source provenance: {summary['source_provenance_unknown']}")
    if not summary["inventory_available"]:
        print(f"Zotero inventory unavailable: {summary['inventory_error']}")
    for bucket, count in cast("dict[str, int]", summary["counts"]).items():
        print(f"  {bucket:<22} {count}")
    estimate = cast("dict[str, int]", summary["estimate"])
    print(
        f"Eligible estimate: {estimate['eligible_rows']} PDFs, {estimate['source_bytes'] / 1_000_000:.1f} MB, "
        f"{estimate['pages']} pages ({estimate['rows_without_page_count']} without a page count)"
    )
    for bucket, advice in cast("dict[str, str]", summary["advice"]).items():
        print(f"- {bucket}: {advice}")
    print("Rebuilding the index does not backfill provenance; only apply-provenance-reconvert does.")


def _print_index_repair_plan(summary: dict[str, object]) -> None:
    print(f"Index repair plan written: {summary['plan_path']}")
    print(f"Generation: {summary['generation_id']}")
    if not summary["inventory_available"]:
        print(f"Zotero inventory unavailable: {summary['inventory_error']}")
    for group, info in cast("dict[str, dict[str, object]]", summary["diagnostics"]).items():
        print(f"{group}: {info['count']}")
        for reason, entry in cast("dict[str, dict[str, object]]", info["by_reason"]).items():
            examples = cast("list[str]", entry["examples"])
            more = " ..." if cast(int, entry["count"]) > len(examples) else ""
            print(f"  {reason:<24} {entry['count']:>6}  e.g. {', '.join(examples)}{more}")
    if summary["removable"]:
        print(f"Orphaned records removable with --remove-keys: {summary['removable']}")
    estimate = cast("dict[str, int]", summary["estimate"])
    if estimate["reconvert_rows"]:
        print(
            f"Reconvert estimate: {estimate['reconvert_rows']} PDFs, {estimate['source_bytes'] / 1_000_000:.1f} MB, "
            f"{estimate['pages']} pages ({estimate['rows_without_page_count']} without a page count)"
        )
    not_indexed = cast("dict[str, int]", summary["not_indexed"])
    if not_indexed:
        counts = ", ".join(f"{status} {count}" for status, count in not_indexed.items())
        print(f"Findings on attachments with no index record (not index repairs; see convert-new): {counts}")
    for group, advice in cast("dict[str, str]", summary["advice"]).items():
        print(f"- {group}: {advice}")


def _print_index_repair_apply(payload: dict[str, object]) -> None:
    generation = payload["generation_id"]
    print(f"Plan {payload['plan_id']}: applied {payload['selected']}, {payload['remaining']} selectable rows remain.")
    print(f"Published generation: {generation}" if generation else "Nothing published; the index is unchanged.")
    for outcome, count in sorted(cast("dict[str, int]", payload["counts"]).items()):
        print(f"  {outcome:<20} {count}")
    applied = {provenance_reconvert.OUTCOME_PUBLISHED, index_repair.OUTCOME_METADATA_REFRESHED, index_repair.OUTCOME_REMOVED}
    for row in cast("list[dict[str, str]]", payload["rows"]):
        if row["outcome"] not in applied:
            print(f"  {row['attachment_key']}: {row['outcome']} -- {row['reason']}")


def _print_provenance_apply(payload: dict[str, object]) -> None:
    generation = payload["generation_id"]
    print(f"Plan {payload['plan_id']}: selected {payload['selected']}, {payload['remaining_eligible']} eligible rows remain.")
    print(f"Published generation: {generation}" if generation else "Nothing published; the index is unchanged.")
    for outcome, count in sorted(cast("dict[str, int]", payload["counts"]).items()):
        print(f"  {outcome:<18} {count}")
    for row in cast("list[dict[str, str]]", payload["rows"]):
        if row["outcome"] != provenance_reconvert.OUTCOME_PUBLISHED:
            print(f"  {row['attachment_key']}: {row['outcome']} -- {row['reason']}")


# Keys certain enough to attach a PDF to: the created item itself, the item the duplicate check
# found by DOI, or a connector lookup filtered by the same DOI. Not "ambiguous", never null.
_PDF_CHAIN_KEY_SOURCES = {"created_item", "already_in_library"}


def _import_doi_attach_pdf(args: argparse.Namespace, report: dict[str, object]) -> int:
    """import-doi --with-pdf: existing-PDF check, find-pdf, then link-pdf --url on not_found.

    Stops at the first step whose outcome is not a clear go-ahead (unsettled, unknown, error), so
    it never chains past an uncertain Zotero state.
    """
    steps: list[dict[str, object]] = []
    report["steps"] = steps
    bridge = {"debug_bridge_endpoint": args.debug_bridge_endpoint, "debug_bridge_token": args.debug_bridge_token}

    def done(pdf_outcome: str, rc: int, message: str = "") -> int:
        report["pdf_outcome"] = pdf_outcome
        if message:
            report["pdf_message"] = message
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return rc

    key = report.get("key")
    if not isinstance(key, str) or not key or report.get("key_source") not in _PDF_CHAIN_KEY_SOURCES:
        return done(
            "skipped_no_key", 1,
            "No certain item key, so no PDF step ran. Confirm the item in Zotero, then run "
            "find-pdf --key <key> (or link-pdf --key <key> --url <direct-pdf-url>).",
        )

    existing = list_file_attachments(key, **bridge)
    if not existing.ok:
        steps.append({"step": "check-existing-pdf", "outcome": "error", "error": existing.error})
        return done("error", 1)
    steps.append({
        "step": "check-existing-pdf",
        "outcome": "has_pdf" if existing.pdfs else "no_pdf",
        "attachments": existing.pdfs,
    })
    if existing.pdfs:
        return done("already_has_pdf", 0)

    found = find_available_pdf_for_item(key, **bridge)
    steps.append({"step": "find-pdf", **found.to_dict()})
    if found.outcome != "not_found":
        return done(found.outcome, 0 if found.ok else 1)
    if not args.pdf_url:
        return done(
            "not_found", 0,
            f"No PDF found. If a direct open-access PDF link exists, run: link-pdf --key {key} --url <direct-pdf-url>",
        )

    linked = attach_pdf_from_url(key, args.pdf_url, **bridge)
    steps.append({"step": "link-pdf --url", **linked.to_dict()})
    return done(linked.outcome, 0 if linked.ok else 1)


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "check-setup":
        results = run_setup_checks(args.config, require_mcp=args.require_mcp)
        if args.json:
            print(json.dumps([asdict(result) for result in results], ensure_ascii=False, indent=2))
        else:
            _print_setup_check_results(results)
        failed_required = [result for result in results if result.required and not result.ok]
        return 1 if failed_required else 0
    if args.command == "dry-run":
        config = load_config(args.config)
        validate_config(config)
        try:
            run_dir = run_dry_run(config)
        except (SnapshotUnsafeError, SnapshotUnstableError, PdfProbeUnavailableError) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(f"Dry-run complete: {run_dir}")
        return 0
    if args.command == "convert-sample":
        config = load_config(args.config)
        validate_config(config)
        if _reject_outside_output_root(config.output_root, args.output_dir, "--output-dir"):
            return 2
        try:
            with pipeline_write_lock(config.output_root, command="convert-sample"):
                run_dir = convert_sample(
                    config,
                    args.mapping_report,
                    limit=args.limit,
                    output_dir=args.output_dir,
                    workers=args.workers,
                    timeout_seconds=args.timeout_seconds,
                    force=args.force,
                )
        except PipelineLockedError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(f"Sample conversion complete: {run_dir}")
        return 0
    if args.command in {"reconvert-library", "reconversion-status"}:
        from .reconversion import read_status, start_job

        try:
            if args.command == "reconversion-status":
                print(json.dumps(read_status(args.run_dir), indent=2))
            else:
                if (args.resume or args.publish_only) and args.run_dir is None:
                    raise ValueError("--run-dir is required for --resume or --publish-only")
                run = start_job(args)
                print(json.dumps({"run_id": run.name, "run_dir": str(run), "background": args.background}, indent=2))
        except (OSError, ValueError, KeyError, RuntimeError) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        return 0
    if args.command == "convert-verified":
        config = load_config(args.config)
        validate_config(config)
        if _reject_outside_output_root(config.output_root, args.output_dir, "--output-dir"):
            return 2
        try:
            with pipeline_write_lock(config.output_root, command="convert-verified"):
                run_dir = convert_verified(
                    config,
                    args.mapping_report,
                    limit=args.limit,
                    output_dir=args.output_dir,
                    resume=args.resume,
                    workers=args.workers,
                    timeout_seconds=args.timeout_seconds,
                    force=args.force,
                )
        except PipelineLockedError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(f"Verified conversion complete: {run_dir}")
        return 0
    if args.command == "verify-unverified":
        config = load_config(args.config)
        validate_config(config)
        if _reject_outside_output_root(config.output_root, args.output_dir, "--output-dir"):
            return 2
        index_root = config.output_root / "index"
        # Prefer the managed current generation's JSONL for already-resolved detection; fall
        # back to the module's own legacy default when no generation is published yet.
        index_jsonl = args.index_jsonl
        if index_jsonl is None:
            try:
                index_jsonl = current_generation_jsonl(index_root)
            except ArtifactError as exc:
                print(str(exc), file=sys.stderr)
                return 2
        try:
            with pipeline_write_lock(config.output_root, command="verify-unverified"):
                run_dir = verify_unverified(
                    config,
                    args.mapping_report,
                    limit=args.limit,
                    output_dir=args.output_dir,
                    resume=args.resume,
                    workers=args.workers,
                    timeout_seconds=args.timeout_seconds,
                    force=args.force,
                    include_possible_mismatch=args.include_possible_mismatch,
                    agent_batch_size=args.agent_batch_size,
                    index_jsonl=index_jsonl,
                )
        except PipelineLockedError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(f"Unverified full-text review complete: {run_dir}")
        return 0
    if args.command == "apply-verification":
        try:
            with pipeline_write_lock(args.output_manifest.parent, command="apply-verification"):
                summary = apply_verification(
                    args.review,
                    args.output_manifest,
                    base_manifest=args.base_manifest,
                    min_confidence=args.min_confidence,
                )
        except PipelineLockedError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    if args.command == "rebuild-index":
        try:
            output_root, index_root = _resolve_managed_root(args)
        except (FileNotFoundError, KeyError, TypeError, ValueError, OSError) as exc:
            print(f"Could not resolve an output root: {exc}", file=sys.stderr)
            return 2
        if args.keep_current and args.manifest is None:
            print("--keep-current requires --manifest.", file=sys.stderr)
            return 2
        kept: int | None = None
        merge_stats = None
        try:
            with pipeline_write_lock(output_root, command="rebuild-index"):
                # Recover before reading the current generation (--keep-current and the default
                # source both do), or the successor drops an interrupted publication's records.
                _report_recovery(recover_pending_publication(index_root))
                current_for_keep = current_generation_jsonl(index_root) if args.keep_current else None
                if current_for_keep is not None:
                    writer, kept = write_jsonl_from_manifest_keeping_current(args.manifest, current_for_keep)
                elif args.manifest is not None:
                    writer = write_jsonl_from_conversion_manifest(args.manifest)
                else:
                    source = args.from_jsonl or _default_rebuild_source(index_root)
                    if source is None:
                        print(
                            "No index source found: supply --manifest or --from-jsonl, or run "
                            "against an output root that already has a managed generation or a "
                            "legacy zotero_text_index.jsonl.",
                            file=sys.stderr,
                        )
                        return 2
                    writer = write_jsonl_from_existing(source)
                writer, merge_stats = _with_metadata_refresh(args, writer)
                info = stage_and_publish(
                    index_root,
                    writer,
                    command="rebuild-index",
                    chunk_chars=args.chunk_chars,
                    overlap_chars=args.overlap_chars,
                    publish_library=args.manifest is not None,
                )
        except PipelineLockedError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        except (ArtifactError, OSError, ValueError) + REFRESH_ERRORS as exc:
            print(str(exc), file=sys.stderr)
            return 2
        result = info.summary.to_dict()
        result["generation_id"] = info.generation_id
        if kept is not None:
            result["kept_from_current"] = kept
        if merge_stats is not None:
            result["zotero_metadata"] = {"matched": merge_stats.matched, "unmatched": merge_stats.unmatched}
        if args.refresh_annotations:
            result["annotations"] = _refresh_annotations(args, index_root)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command == "refresh-annotations":
        try:
            _, index_root = _resolve_managed_root(args)
        except (FileNotFoundError, KeyError, TypeError, ValueError, OSError) as exc:
            print(f"Could not resolve an output root: {exc}", file=sys.stderr)
            return 2
        refreshed = _refresh_annotations(args, index_root)
        if "error" in refreshed:
            print(refreshed["error"], file=sys.stderr)
            return 2
        print(json.dumps(refreshed, ensure_ascii=False, indent=2))
        return 0
    if args.command == "update-index":
        try:
            output_root, index_root = _resolve_managed_root(args)
        except (FileNotFoundError, KeyError, TypeError, ValueError, OSError) as exc:
            print(f"Could not resolve an output root: {exc}", file=sys.stderr)
            return 2
        try:
            with pipeline_write_lock(output_root, command="update-index"):
                _report_recovery(recover_pending_publication(index_root))
                current_jsonl = current_generation_jsonl(index_root)
                if current_jsonl is None:
                    print(
                        "No managed index generation exists yet. Run 'zotero-pdf-text "
                        "rebuild-index' once to publish the first generation (it migrates a "
                        "legacy zotero_text_index.jsonl automatically), then retry.",
                        file=sys.stderr,
                    )
                    return 2
                if args.replace_existing:
                    writer, added, replaced, skipped = write_jsonl_replacing_manifest(current_jsonl, args.manifest)
                else:
                    writer, added = write_jsonl_appending_manifest(current_jsonl, args.manifest)
                    replaced = 0
                    with args.manifest.open("r", encoding="utf-8-sig", newline="") as handle:
                        skipped = sum(1 for _ in csv.DictReader(handle)) - added
                writer, merge_stats = _with_metadata_refresh(args, writer)
                info = stage_and_publish(index_root, writer, command="update-index", publish_library=True)
        except PipelineLockedError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        except (ArtifactError, OSError, ValueError) + REFRESH_ERRORS as exc:
            print(str(exc), file=sys.stderr)
            return 2
        result = info.summary.to_dict()
        result["generation_id"] = info.generation_id
        result["new_records"] = added
        result["added_records"] = added
        result["replaced_records"] = replaced
        result["skipped_records"] = skipped
        if merge_stats is not None:
            result["zotero_metadata"] = {"matched": merge_stats.matched, "unmatched": merge_stats.unmatched}
        if args.refresh_annotations:
            result["annotations"] = _refresh_annotations(args, index_root)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command == "output-status":
        try:
            output_root, _ = _resolve_managed_root(args)
            report = output_status(output_root, list_files=args.list_files)
        except (ArtifactError, OSError, ValueError, KeyError, TypeError) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(f"Output root: {report['output_root']}")
            print(f"Converted papers: {report['library']}")
            print(f"Command runs: {report['runs']}")
            print(f"Waiting for review: {report['review']}")
            if report["legacy_roots"]:
                print("Older run roots (kept in place):")
                for path in cast("list[str]", report["legacy_roots"]):
                    print(f"  {path}")
            print(f"Active index pointer: {report['index_pointer']}")
            for label in ("current", "previous"):
                generation = cast("dict[str, object] | None", report[label])
                if generation is None:
                    continue
                if "error" in generation:
                    print(f"{label.title()} generation: {generation['generation_id']} ({generation['error']})")
                    continue
                print(f"{label.title()} generation: {generation['generation_id']} "
                      f"({generation['records']} records; {generation['missing_markdown']} missing Markdown files)")
                for folder in cast("list[dict[str, object]]", generation["folders"]):
                    print(f"  {folder['records']:>5}  {folder['physical_path']}")
                    if folder["path"] != folder["physical_path"]:
                        print(f"         indexed via: {folder['path']}")
                if args.list_files:
                    for path in cast("list[str]", generation["markdown_files"]):
                        print(f"    {path}")
        return 0
    if args.command == "ensure-zotero":
        status = ensure_zotero_running(
            zotero_exe=args.zotero_exe,
            wait_seconds=args.wait_seconds,
            launch=not args.no_launch,
            require_connector=args.require_connector,
        )
        if args.json:
            print(json.dumps(status.to_dict(), ensure_ascii=False, indent=2))
        else:
            _print_zotero_status(status.to_dict())
        return 0 if status.running and (status.connector_ok or not args.require_connector) else 1
    if args.command == "search-fts":
        try:
            db_path = resolve_reader_db_path(args.db)
            search_results, scope = search_reference_scope(
                db_path,
                args.query,
                reference_lists=args.reference_lists,
                limit=args.limit,
                search_mode=args.search_mode,
                author=args.author,
                title=args.title,
                citation_key=args.citation_key,
                year_from=args.year_from,
                year_to=args.year_to,
                near_distance=args.near_distance,
                stemming=args.stemming,
                abstract=args.abstract,
                tags=args.tag,
            )
        except (
            ArtifactError,
            IndexSchemaUnsupportedError,
            StemmingUnavailableError,
            SectionsUnavailableError,
            AbstractSearchUnavailableError,
            ValueError,
        ) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if args.json:
            print(
                json.dumps(
                    {
                        "search_mode": args.search_mode,
                        "reference_lists": scope,
                        "no_results": not search_results,
                        "results": [result.to_dict() for result in search_results],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            _print_search_results(
                search_results,
                search_mode=args.search_mode,
                filters={
                    name: value
                    for name, value in (
                        ("author", args.author),
                        ("title", args.title),
                        ("citation_key", args.citation_key),
                        ("abstract", args.abstract),
                        ("tags", "; ".join(args.tag) if args.tag else None),
                        ("year_from", args.year_from),
                        ("year_to", args.year_to),
                        ("reference_lists", scope if scope != "include" else None),
                    )
                    if value is not None and str(value).strip()
                },
            )
        return 0
    if args.command == "get-fulltext":
        try:
            fulltext_result = get_fulltext(
                resolve_reader_db_path(args.db),
                attachment_key=args.attachment_key,
                max_chars=args.max_chars,
                chunk_index=args.chunk_index,
            )
        except (ChunkNotFoundError, ArtifactError, IndexSchemaUnsupportedError) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(fulltext_result.to_dict(), ensure_ascii=False, indent=2))
        else:
            _print_fulltext_result(fulltext_result.to_dict())
        return 0
    if args.command == "list-degraded-records":
        labels = ("degraded", "unusable") if args.label == "all" else (args.label,)
        try:
            records = list_extraction_quality(
                resolve_reader_db_path(args.db), labels=labels, limit=args.limit
            )
        except (ArtifactError, IndexSchemaUnsupportedError) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps({"records": records}, ensure_ascii=False, indent=2))
        else:
            for record in records:
                print(
                    f"{record['label']:<9} {record['score']:.3f}  {record['attachment_key']}  "
                    f"{record['extraction_tool']}  pages={record['page_count'] or '?'}  {record['title']}"
                )
            print(f"{len(records)} record(s).")
        return 0
    if args.command in {"index-stats", DEPRECATED_INDEX_STATS_COMMAND}:
        if args.command == DEPRECATED_INDEX_STATS_COMMAND:
            _warn_deprecated_command(
                DEPRECATED_INDEX_STATS_COMMAND, "index-stats",
                removed_in=INDEX_STATS_ALIAS_REMOVED_IN,
            )
        try:
            resolved = resolve_reader_generation(args.db)
            stats = index_statistics(
                resolved.db_path,
                generation_id=resolved.generation_id,
                published_at=resolved.published_at,
            )
        except (ArtifactError, IndexSchemaUnsupportedError) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(stats, ensure_ascii=False, indent=2))
        else:
            _print_index_statistics(stats)
        return 0
    if args.command == "library-status":
        config = load_config(args.config)
        validate_config(config)
        try:
            library_report = library_status(config, args.mapping_report, full_audit=args.full)
        except (LibraryAuditError, ArtifactError, IndexSchemaUnsupportedError) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(library_report, ensure_ascii=False, indent=2))
        else:
            _print_library_status(library_report)
        return 0
    if args.command == "plan-provenance-reconvert":
        config = load_config(args.config)
        validate_config(config)
        if _reject_outside_output_root(config.output_root, args.output_dir, "--output-dir"):
            return 2
        try:
            plan = provenance_reconvert.build_plan(config, args.mapping_report)
            plan_dir = args.output_dir or provenance_reconvert.default_plan_dir(config, plan.plan_id)
            plan_path = provenance_reconvert.write_plan(plan, plan_dir)
        except (LibraryAuditError, ArtifactError, provenance_reconvert.ProvenancePlanError, OSError) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        summary = {key: value for key, value in plan.to_dict().items() if key != "rows"}
        summary["plan_path"] = str(plan_path)
        if args.json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            _print_provenance_plan(summary)
        return 0
    if args.command == "apply-provenance-reconvert":
        config = load_config(args.config)
        validate_config(config)
        try:
            apply_report = provenance_reconvert.apply_plan(
                config,
                args.plan,
                keys=args.keys,
                limit=args.limit,
                workers=args.workers,
                timeout_seconds=args.timeout_seconds,
            )
        except PipelineLockedError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        except (LibraryAuditError, ArtifactError, provenance_reconvert.ProvenancePlanError, OSError, ValueError, RuntimeError) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        payload = apply_report.to_dict()
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            _print_provenance_apply(payload)
        return 0
    if args.command == "plan-index-repair":
        config = load_config(args.config)
        validate_config(config)
        if _reject_outside_output_root(config.output_root, args.output_dir, "--output-dir"):
            return 2
        try:
            repair_plan = index_repair.build_plan(config, args.mapping_report, full_audit=args.full)
            repair_dir = args.output_dir or index_repair.default_plan_dir(config, repair_plan.plan_id)
            repair_path = index_repair.write_plan(repair_plan, repair_dir)
        except (LibraryAuditError, ArtifactError, index_repair.IndexRepairError, OSError) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        repair_summary = repair_plan.summary()
        repair_summary["plan_path"] = str(repair_path)
        if args.json:
            print(json.dumps(repair_summary, ensure_ascii=False, indent=2))
        else:
            _print_index_repair_plan(repair_summary)
        return 0
    if args.command == "apply-index-repair":
        config = load_config(args.config)
        validate_config(config)
        try:
            repair_report = index_repair.apply_plan(
                config,
                args.plan,
                groups=args.group,
                keys=args.keys,
                remove_keys=args.remove_keys,
                limit=args.limit,
                workers=args.workers,
                timeout_seconds=args.timeout_seconds,
            )
        except (
            PipelineLockedError,
            LibraryAuditError,
            ArtifactError,
            index_repair.IndexRepairError,
            provenance_reconvert.ProvenancePlanError,
            OSError,
            ValueError,
            RuntimeError,
        ) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        repair_payload = repair_report.to_dict()
        if args.json:
            print(json.dumps(repair_payload, ensure_ascii=False, indent=2))
        else:
            _print_index_repair_apply(repair_payload)
        return 0
    if args.command == "audit-library":
        config = load_config(args.config)
        validate_config(config)
        try:
            audit = audit_library(config, args.mapping_report, full_audit=args.full)
        except (LibraryAuditError, ArtifactError, IndexSchemaUnsupportedError) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        payload = audit.to_dict()
        if args.output is not None:
            # --output means the report goes to the file, not to stdout, whatever --json says.
            # Printing both would leave stdout holding a status line followed by the whole
            # report: neither readable nor parseable.
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n"
            )
            if not args.json:
                print(f"Audit report written: {args.output}")
                _print_library_audit(audit, statuses=args.status, list_items=False)
            return 0
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            _print_library_audit(audit, statuses=args.status)
        return 0
    if args.command == "bibtex-check":
        print(json.dumps(check_better_bibtex(args.endpoint), ensure_ascii=False, indent=2))
        return 0
    if args.command == "bibtex-export":
        export = export_bibtex_entries(
            _citation_keys_from_args(args),
            translator=args.translator,
            endpoint=args.endpoint,
            library_id=args.library_id,
        )
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(export.entry, encoding="utf-8", newline="\n")
        if args.json:
            print(json.dumps(export.to_dict(), ensure_ascii=False, indent=2))
        elif not args.output:
            print(export.entry, end="")
        else:
            print(f"BibTeX export complete: {args.output}")
        return 0
    if args.command == "bibtex-add":
        bibtex_result = append_bibtex_entries(
            _citation_keys_from_args(args),
            args.references_bib,
            translator=args.translator,
            endpoint=args.endpoint,
            library_id=args.library_id,
        )
        if args.json:
            print(json.dumps(bibtex_result.to_dict(), ensure_ascii=False, indent=2))
        else:
            print(f"references.bib: {bibtex_result.references_bib}")
            print(f"added: {', '.join(bibtex_result.added_keys) if bibtex_result.added_keys else '(none)'}")
            print(
                "skipped_existing: "
                + (", ".join(bibtex_result.skipped_existing_keys) if bibtex_result.skipped_existing_keys else "(none)")
            )
        return 0
    if args.command == "ingest-candidates":
        config = load_config(args.config)
        validate_config(config)
        try:
            decisions = dry_run_ingest(args.input, config.zotero_sqlite, args.output)
        except (SnapshotUnsafeError, SnapshotUnstableError) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(json.dumps([decision.to_dict() for decision in decisions], ensure_ascii=False, indent=2))
        return 0
    if args.command == "ingest-approved":
        try:
            ingest_approved(args.input)
        except NotImplementedError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        return 0
    if args.command == "zotero-local-api":
        return _run_zotero_local_api(args)
    if args.command == "zotero-write":
        if args.write_command == "plan":
            config = load_config(args.config)
            validate_config(config)
            try:
                build_write_plan(args.input, config.zotero_sqlite, args.output)
            except (SnapshotUnsafeError, SnapshotUnstableError) as exc:
                print(str(exc), file=sys.stderr)
                return 2
            print(json.dumps(write_plan_status(args.output), ensure_ascii=False, indent=2))
            print(f"Write plan created: {args.output}")
            print(
                "Approve intended write rows with zotero-write approve --rows <row_numbers>, then run "
                "zotero-write validate --require-approved and zotero-write apply --approve."
            )
            return 0
        if args.write_command == "validate":
            validation_result = validate_write_plan(args.plan, require_approved=args.require_approved)
            print(json.dumps(validation_result.to_dict(), ensure_ascii=False, indent=2))
            return 0 if validation_result.ok else 1
        if args.write_command == "approve":
            try:
                result = approve_write_plan_rows(args.plan, _row_numbers_from_arg(args.rows))
            except (ValueError, FileNotFoundError) as exc:
                print(str(exc), file=sys.stderr)
                return 2
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.write_command == "apply":
            try:
                apply_result = apply_write_plan(
                    args.plan,
                    args.out_script,
                    approve=args.approve,
                    auto_run=not args.no_auto_run,
                    local_api=not args.no_local_api,
                )
            except (PermissionError, ValueError, FileNotFoundError) as exc:
                print(str(exc), file=sys.stderr)
                return 2
            print(json.dumps(apply_result.to_dict(), ensure_ascii=False, indent=2))
            return 0
        if args.write_command == "status":
            print(json.dumps(write_plan_status(args.plan), ensure_ascii=False, indent=2))
            return 0
    if args.command == "import-doi":
        if args.pdf_url and not args.with_pdf:
            parser.error("--pdf-url requires --with-pdf")
        config = load_config(args.config)
        validate_config(config)
        doi = args.doi.strip()

        try:
            duplicate = check_doi_duplicate(
                doi,
                config.zotero_sqlite,
                debug_bridge_endpoint=args.debug_bridge_endpoint,
                debug_bridge_token=args.debug_bridge_token,
            )
        except PreWriteCheckUnavailable as exc:
            print(
                json.dumps(
                    {
                        "status": "error",
                        "doi": doi,
                        "error": f"duplicate check could not read Zotero ({exc}). Nothing was imported.",
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                file=sys.stderr,
            )
            return 1
        duplicate_check: dict[str, object] = {"source": duplicate["source"], "live": duplicate["live"]}
        if "local_api_error" in duplicate:
            duplicate_check["local_api_error"] = duplicate["local_api_error"]
        if not duplicate["live"]:
            duplicate_check["bridge_error"] = duplicate["bridge_error"]
            print(
                "Note: duplicate check read a verified copy of zotero.sqlite, not live Zotero "
                f"(local API unavailable: {duplicate['local_api_error']}; "
                f"debug-bridge unavailable: {duplicate['bridge_error']}).",
                file=sys.stderr,
            )
        existing_key = duplicate["key"]
        if existing_key:
            existing_report: dict[str, object] = {
                "status": "already_in_library",
                "doi": doi,
                "key": existing_key,
                "duplicate_check": duplicate_check,
            }
            if args.collection:
                existing_report["collection_note"] = (
                    "--collection was not applied: the item was already in the library, so nothing was imported."
                )
            if not args.with_pdf:
                print(json.dumps(existing_report, ensure_ascii=False, indent=2))
                return 0
            existing_report.update({"key_source": "already_in_library", "item_type": None, "title": None})
            return _import_doi_attach_pdf(args, existing_report)

        import_result = import_doi(
            doi,
            connector_endpoint=args.connector_endpoint,
            collection=args.collection,
            local_api_endpoint=args.connector_endpoint.rstrip("/") + "/api",
        )
        if import_result.outcome == "unknown":
            # A read, never a second import: did Zotero save the item after all?
            failed_report = import_result.to_dict()
            try:
                found = check_doi_duplicate(
                    doi, config.zotero_sqlite,
                    debug_bridge_endpoint=args.debug_bridge_endpoint,
                    debug_bridge_token=args.debug_bridge_token,
                )
            except PreWriteCheckUnavailable as exc:
                failed_report["lookup_error"] = str(exc)
            else:
                failed_report["found_key"] = found["key"]
                failed_report["found_live"] = found["live"]
            print(json.dumps(failed_report, ensure_ascii=False, indent=2), file=sys.stderr)
            return 1
        if import_result.outcome not in {"imported", "ambiguous"}:
            print(json.dumps(import_result.to_dict(), ensure_ascii=False, indent=2), file=sys.stderr)
            return 1

        new_key: str | None = import_result.item_key or None
        key_source: str | None = "created_item" if new_key else "ambiguous"
        imported_report: dict[str, object] = {
            "status": "imported",
            "doi": import_result.doi,
            "title": import_result.title,
            "item_type": import_result.item_type,
            "key": new_key,
            "key_source": key_source,
            "keys": import_result.item_keys,
            "translator": import_result.translator,
            "save_target": import_result.save_target,
            "duplicate_check": duplicate_check,
        }
        if import_result.warnings:
            imported_report["warnings"] = import_result.warnings
        if not import_result.ok:
            imported_report["error"] = import_result.error
            imported_report["message"] = import_result.message
            print(json.dumps(imported_report, ensure_ascii=False, indent=2))
            return 1
        if args.with_pdf:
            return _import_doi_attach_pdf(args, imported_report)
        print(json.dumps(imported_report, ensure_ascii=False, indent=2))
        return 0
    if args.command == "check-pdf":
        config = load_config(args.config)
        validate_config(config)
        try:
            result = check_existing_pdf(
                args.key,
                config.zotero_sqlite,
                debug_bridge_endpoint=args.debug_bridge_endpoint,
                debug_bridge_token=args.debug_bridge_token,
            )
        except PreWriteCheckUnavailable as exc:
            message = f"PDF check could not read Zotero ({exc})."
            if args.json:
                print(
                    json.dumps(
                        {
                            "parent_key": args.key,
                            "found": None,
                            "attachments": [],
                            "source": None,
                            "live": False,
                            "error": message,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                print(f"Could not check {args.key}: {message}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            if result["live"]:
                provenance = "(read live from Zotero)"
            else:
                provenance = (
                    "(read from a verified copy of zotero.sqlite; "
                    f"local API unavailable: {result['local_api_error']}; "
                    f"debug-bridge unavailable: {result['bridge_error']})"
                )
            if result["found"]:
                print(f"PDF attachment found for {args.key} {provenance}:")
                for att in cast("list[dict[str, object]]", result["attachments"]):
                    print(f"  key={att['key']}  path={att['path']}")
            else:
                print(f"No PDF attachment found for {args.key} {provenance}.")
        return 0
    if args.command == "find-pdf":
        find_result = find_available_pdf_for_item(
            args.key,
            debug_bridge_endpoint=args.debug_bridge_endpoint,
            debug_bridge_token=args.debug_bridge_token,
        )
        print(json.dumps(find_result.to_dict(), ensure_ascii=False, indent=2))
        return 0 if find_result.ok else 1
    if args.command == "link-pdf":
        if args.file is not None and (args.allow_additional or args.max_mb is not None):
            parser.error("--allow-additional and --max-mb apply only to --url")
        if args.url is not None:
            max_mb = 200.0 if args.max_mb is None else args.max_mb
            if not 0 < max_mb < float("inf"):
                parser.error("--max-mb must be a positive number")
            url_result = attach_pdf_from_url(
                args.key,
                args.url,
                allow_additional=args.allow_additional,
                max_bytes=int(max_mb * 1024 * 1024),
                debug_bridge_endpoint=args.debug_bridge_endpoint,
                debug_bridge_token=args.debug_bridge_token,
                local_api=not args.no_local_api,
            )
            print(json.dumps(url_result.to_dict(), ensure_ascii=False, indent=2))
            return 0 if url_result.ok else 1
        link_result = link_local_pdf(
            args.key,
            args.file,
            debug_bridge_endpoint=args.debug_bridge_endpoint,
            debug_bridge_token=args.debug_bridge_token,
            local_api=not args.no_local_api,
        )
        print(json.dumps(link_result.to_dict(), ensure_ascii=False, indent=2))
        return 0 if link_result.ok else 1
    if args.command == "convert-new":
        config = load_config(args.config)
        validate_config(config)
        try:
            converted = _convert_new(config, workers=args.workers, timeout_seconds=args.timeout_seconds)
        except (PipelineLockedError, SnapshotUnsafeError, SnapshotUnstableError, _LegacyIndexError) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        except ArtifactError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        if converted.info is not None:
            result = converted.info.summary.to_dict()
            result["generation_id"] = converted.info.generation_id
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.command == "ocr-images":
        from .image_ocr import CropPlan, ocr_images_for_attachment

        config = load_config(args.config)
        validate_config(config)
        plans: list[CropPlan] = []
        ocr_result = ocr_images_for_attachment(
            args.key,
            index_root=config.output_root / "index",
            lock_root=config.output_root,
            output_root=config.output_root,
            settings=config.image_ocr,
            force=args.force,
            dry_run=args.dry_run,
            plans_out=plans,
        )
        if args.dry_run and ocr_result.ok:
            _print_crop_table(plans)
        print(json.dumps(ocr_result.to_dict(), ensure_ascii=False, indent=2))
        return 0 if ocr_result.ok else 1
    if args.command == "retry-timeout":
        if args.timeout_seconds is not None and args.multiplier is not None:
            print("--timeout-seconds and --multiplier are mutually exclusive.", file=sys.stderr)
            return 2
        config = load_config(args.config)
        validate_config(config)
        if args.skip:
            retry_result = retry_timeout_module.skip_timeout_candidate(args.key, config=config, reason=args.reason)
        else:
            retry_result = retry_timeout_module.retry_timeout_candidate(
                args.key,
                config=config,
                timeout_seconds=args.timeout_seconds,
                multiplier=args.multiplier,
            )
        print(json.dumps(retry_result.to_dict(), ensure_ascii=False, indent=2))
        return 0 if retry_result.ok else 1
    if args.command == "find-orphan-parents":
        config = load_config(args.config)
        validate_config(config)
        if _reject_outside_output_root(config.output_root, args.output_dir, "--output-dir"):
            return 2
        try:
            with pipeline_write_lock(config.output_root, command="find-orphan-parents"):
                run_dir = orphan_discovery_module.run_orphan_discovery(
                    config,
                    args.mapping_report,
                    output_dir=args.output_dir,
                    limit=args.limit,
                )
        except (PipelineLockedError, SnapshotUnsafeError, SnapshotUnstableError) as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(f"Orphan-parent discovery complete: {run_dir}")
        return 0
    if args.command == "find-duplicate-attachments":
        config = load_config(args.config)
        validate_config(config)
        if _reject_outside_output_root(config.output_root, args.output_dir, "--output-dir"):
            return 2
        try:
            with pipeline_write_lock(config.output_root, command="find-duplicate-attachments"):
                run_dir = duplicate_attachments_module.run_duplicate_discovery(
                    config,
                    args.mapping_report,
                    output_dir=args.output_dir,
                )
        except PipelineLockedError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(f"Duplicate-attachment discovery complete: {run_dir}")
        return 0
    if args.command == "orphan-candidate":
        config = load_config(args.config)
        validate_config(config)
        if args.skip:
            orphan_result = orphan_discovery_module.skip_orphan_candidate(
                config, args.orphan_sha256, args.parent_key, reason=args.reason
            )
        else:
            orphan_result = orphan_discovery_module.mark_orphan_candidate_resolved(
                config, args.orphan_sha256, args.parent_key, note=args.note
            )
        print(json.dumps(orphan_result.to_dict(), ensure_ascii=False, indent=2))
        return 0 if orphan_result.ok else 1
    if args.command == "install-mcp":
        return _install_mcp(args)
    if args.command == "init":
        return _init(args)
    if args.command == "setup":
        return _setup(args)
    parser.error(f"Unknown command: {args.command}")
    return 2


def _in_temporary_uvx_environment(executable: str) -> bool:
    """Whether the interpreter lies in uv's cache, whose environments uv may delete at any time."""
    # Folder names only, because the cache can be moved anywhere. Not resolve(): the path checked
    # must be the unresolved one that would be registered.
    folders = Path(os.path.abspath(executable)).parent.parts
    return any(re.fullmatch(r"(?:archive|environments)-v[0-9]+", folder) for folder in folders)


def _install_mcp(args: argparse.Namespace) -> int:
    """Generate this machine's MCP client registration from resolved paths.

    Replaces a hand-edit-the-JSON-paths workflow: every path here comes from the current venv
    (sys.executable) and this machine's own resolved config, so a new machine is a run of this
    command, not a find-and-replace across a doc.

    Both --db and --config are baked into the generated registration explicitly. This matters
    once the server code and the config/data it points at live in different locations (e.g. the
    server installed from a cloned repo, config and converted-text data in a separate Zotero
    workspace folder) -- the server subprocess must not depend on inheriting the right cwd from
    whatever process launches it.
    """
    if _in_temporary_uvx_environment(sys.executable):
        print(
            "install-mcp is running from a temporary uvx environment, which uv may delete at any time.\n"
            "Nothing was registered. Install the server permanently:\n\n"
            '  uv tool install "zotero-fulltext-mcp[mcp]"\n\n'
            "Then run 'zotero-pdf-text install-mcp' again with the same options.",
            file=sys.stderr,
        )
        return 2
    config_path = args.config if args.config is not None else resolve_config_path()
    if not config_path.exists():
        print(f"No project config found at {config_path}.", file=sys.stderr)
        print("Set ZOTERO_PDF_TEXT_CONFIG, pass --config, or create config.json for this machine.", file=sys.stderr)
        return 2
    # The client starts the server from its own working directory, so a relative path that works
    # here would not resolve there. abspath, not resolve(): no symlink or 8.3-name rewriting.
    config_path = Path(os.path.abspath(config_path))
    config = load_config(config_path)
    expected_db_path = Path(os.path.abspath(configured_index_path(config)))
    db_path = Path(os.path.abspath(args.db)) if args.db is not None else expected_db_path
    if args.enable_retry_timeout:
        try:
            validate_config(config)
        except (OSError, TypeError, ValueError):
            print("--enable-retry-timeout requires a valid project config.", file=sys.stderr)
            return 2
        if db_path.resolve(strict=False) != expected_db_path.resolve(strict=False):
            print("--enable-retry-timeout requires --db to be the index governed by the project config.", file=sys.stderr)
            return 2

    server_exe = _server_executable()

    server_name = args.server_name
    server_args = ["--db", str(db_path), "--config", str(config_path)]
    if args.enable_bibtex:
        server_args.append("--enable-bibtex")
    if args.enable_retry_timeout:
        server_args.append("--enable-retry-timeout")
    if args.bibtex_endpoint:
        if not args.enable_bibtex:
            print("--bibtex-endpoint requires --enable-bibtex.", file=sys.stderr)
            return 2
        server_args.extend(["--bibtex-endpoint", args.bibtex_endpoint])
    if args.enable_zotero_launch:
        server_args.append("--enable-zotero-launch")
    if args.enable_annotations:
        server_args.append("--enable-annotations")
    if args.zotero_exe is not None:
        if not args.enable_zotero_launch:
            print("--zotero-exe requires --enable-zotero-launch.", file=sys.stderr)
            return 2
        server_args.extend(["--zotero-exe", os.path.abspath(args.zotero_exe)])
    enabled_tools = list(DEFAULT_MCP_TOOL_NAMES)
    if args.enable_bibtex:
        enabled_tools.append(BIBTEX_MCP_TOOL_NAME)
    if args.enable_retry_timeout:
        enabled_tools.extend(RETRY_TIMEOUT_MCP_TOOL_NAMES)
    if args.enable_zotero_launch:
        enabled_tools.append(ZOTERO_LAUNCH_MCP_TOOL_NAME)
    if args.enable_annotations:
        enabled_tools.extend(ANNOTATION_MCP_TOOL_NAMES)
    registration = _build_registration(server_name, server_exe, server_args, enabled_tools)

    print(f"Resolved config: {config_path}")
    print(f"Resolved db: {db_path}")
    print(f"Resolved server executable: {server_exe}")
    print()
    _print_claude_command(registration)
    print()
    _print_codex_block(registration, args.codex_config)

    if args.apply:
        print()
        print(f"Applying Claude Code registration for '{server_name}'...")
        # shutil.which resolves PATHEXT (e.g. claude.cmd) the way an interactive shell does;
        # subprocess.run(["claude", ...]) without shell=True does not, and fails with
        # FileNotFoundError on Windows even though "claude" works fine in the same shell.
        claude_exe = shutil.which("claude")
        if claude_exe is None:
            print("'claude' was not found on PATH -- run the printed command manually instead.", file=sys.stderr)
            return 2
        return _apply_claude_registration(
            claude_exe, server_name, registration.command, server_args, registration.claude_add_args
        )
    return 0


@dataclass(frozen=True)
class _Registration:
    server_name: str
    command: str
    server_args: list[str]
    enabled_tools: list[str]

    @property
    def claude_add_args(self) -> list[str]:
        return ["mcp", "add", "--scope", "user", self.server_name, self.command, "--", *self.server_args]


def _server_executable() -> Path:
    # Not resolve(): a POSIX venv's bin/python is a symlink to the base interpreter, whose bin/
    # has no zotero-fulltext-mcp. The console script lives next to the venv's own interpreter.
    venv_scripts_dir = Path(os.path.abspath(sys.executable)).parent
    exe_name = "zotero-fulltext-mcp.exe" if os.name == "nt" else "zotero-fulltext-mcp"
    server_exe = venv_scripts_dir / exe_name
    if not server_exe.exists():
        print(f"Warning: {server_exe} does not exist yet -- install with 'pip install -e .[mcp]' first.", file=sys.stderr)
    return server_exe


def _build_registration(
    server_name: str, server_exe: Path, server_args: list[str], enabled_tools: list[str]
) -> _Registration:
    return _Registration(server_name, str(server_exe), server_args, enabled_tools)


def _print_claude_command(registration: _Registration) -> None:
    print("# Claude Code registration:")
    print("claude " + " ".join(_shell_quote(a) for a in registration.claude_add_args))


def _print_codex_block(registration: _Registration, codex_config: Path | None) -> None:
    """Print the Codex block and how the existing Codex config differs from it. Writes nothing."""
    server_name = registration.server_name
    toml_name = server_name.replace("-", "_")
    # A bare TOML key may only hold [A-Za-z0-9_-]; any other name (e.g. with ".") must be quoted,
    # or `[mcp_servers.a.b]` becomes a nested table instead of the server "a.b".
    toml_key = toml_name if re.fullmatch(r"[A-Za-z0-9_-]+", toml_name) else json.dumps(toml_name)
    # Use json.dumps for every embedded string, not Python repr(): repr() renders a backslash
    # as two characters, but TOML single-quoted (literal) strings treat backslashes literally,
    # so repr() output silently doubles every backslash in a Windows path once TOML parses it.
    # json.dumps's backslash/quote escaping matches TOML basic (double-quoted) string escaping.
    toml_args = ", ".join(json.dumps(arg) for arg in registration.server_args)
    toml_tools = ", ".join(json.dumps(tool) for tool in registration.enabled_tools)
    codex_block = (
        f"[mcp_servers.{toml_key}]\n"
        f"command = {json.dumps(registration.command)}\n"
        f"args = [{toml_args}]\n"
        "enabled = true\n"
        "startup_timeout_sec = 30\n"
        "tool_timeout_sec = 120\n"
        f"enabled_tools = [{toml_tools}]"
    )

    print("# Codex registration -- paste into your config.toml (this command does not edit it for you):")
    print(codex_block)
    print()
    _print_codex_registration_drift(
        _codex_config_path(codex_config),
        (toml_name, server_name),
        registration.command,
        registration.server_args,
        registration.enabled_tools,
        explicit_path=codex_config is not None,
    )


def _codex_config_path(override: Path | None) -> Path:
    if override is not None:
        return override
    codex_home = os.environ.get("CODEX_HOME")
    return (Path(codex_home) if codex_home else Path.home() / ".codex") / "config.toml"


def _print_codex_registration_drift(
    config_path: Path,
    names: tuple[str, str],
    command: str,
    args: list[str],
    tools: list[str],
    *,
    explicit_path: bool = False,
) -> None:
    """Compare the existing Codex registration with the generated one. Never writes.

    Command, args, enabled/disabled tools, `enabled` and, when a mode needs them, minimum
    timeouts are compared; larger timeouts and per-tool approval overrides are the user's to keep
    and are not reported as drift.
    """
    try:
        with config_path.open("rb") as handle:
            servers = tomllib.load(handle).get("mcp_servers", {})
    except FileNotFoundError:
        if explicit_path:
            print(f"# Codex registration check: --codex-config {config_path} does not exist; nothing compared.")
            return
        servers = {}
    # ValueError covers TOMLDecodeError and UnicodeDecodeError (e.g. a config saved as cp1252).
    except (OSError, ValueError) as exc:
        print(f"# Codex registration check: could not read {config_path} ({exc}); nothing compared.")
        return
    if not isinstance(servers, dict):
        print(f"# Codex registration check: mcp_servers in {config_path} is not a table; Codex rejects it.")
        return
    misshapen = [n for n in dict.fromkeys(names) if n in servers and not isinstance(servers[n], dict)]
    for name in misshapen:
        print(
            f"# Codex registration check: mcp_servers.{name} in {config_path} is not a single table "
            f"(e.g. [[...]]); replace it with the block above."
        )
    # The generated block uses the TOML-safe name; a hand-written entry may use the original one.
    # Codex launches every entry, so a second, stale one under the other name is reported too.
    found = [(n, servers[n]) for n in dict.fromkeys(names) if isinstance(servers.get(n), dict)]
    if not found:
        if not misshapen:
            print(f"# Codex registration check: no [mcp_servers.{names[0]}] in {config_path}.")
            print("# Paste the block above, then restart Codex.")
        return
    if len(found) > 1:
        # Only the generated name is compared; every other spelling is a second server to remove.
        for name, _ in found[1:]:
            print(
                f"# Codex registration check: [mcp_servers.{name}] in {config_path} registers this server "
                f"a second time; remove it and restart Codex."
            )
        found = found[:1]
    name, entry = found[0]
    # A deliberate per-surface choice, not drift, but it explains tools missing from those surfaces.
    omitted_from = entry.get("omit_tools_from")
    if omitted_from:
        print(f"# Codex registration check: note: [mcp_servers.{name}] omits its tools from {omitted_from!r}.")
    differences = _codex_entry_differences(entry, command, args, tools)
    if not differences:
        print(f"# Codex registration check: [mcp_servers.{name}] in {config_path} is current.")
        return
    print(f"# Codex registration check: [mcp_servers.{name}] in {config_path} differs from the generated block:")
    for difference in differences:
        print(f"#   {difference}")
    print(f"# Update [mcp_servers.{name}] to match the block above, then restart Codex.")


def _codex_entry_differences(
    entry: dict, command: str, args: list[str], tools: list[str]
) -> list[str]:
    differences = []
    existing_command = entry.get("command")
    if not isinstance(existing_command, str) or _normalized_path(existing_command) != _normalized_path(command):
        differences.append(f"command: {existing_command!r} -> {command!r}")
    if entry.get("args") != args:
        differences.append(f"args: {entry.get('args')!r} -> {args!r}")
    existing_tools = entry.get("enabled_tools")
    if existing_tools is not None:
        if not isinstance(existing_tools, list) or not all(isinstance(t, str) for t in existing_tools):
            differences.append(f"enabled_tools: unexpected value {existing_tools!r}")
        elif set(existing_tools) != set(tools):
            missing = sorted(set(tools) - set(existing_tools))
            removed = sorted(set(existing_tools) - set(tools))
            if missing:
                differences.append(f"enabled_tools missing: {', '.join(missing)}")
            if removed:
                differences.append(f"enabled_tools no longer provided: {', '.join(removed)}")
    # Codex applies disabled_tools after enabled_tools, so it can hide a tool the block enables.
    disabled_tools = entry.get("disabled_tools")
    if disabled_tools is not None:
        if not isinstance(disabled_tools, list) or not all(isinstance(t, str) for t in disabled_tools):
            differences.append(f"disabled_tools: unexpected value {disabled_tools!r}")
        else:
            hidden = sorted(set(disabled_tools) & set(tools))
            if hidden:
                differences.append(f"disabled_tools hides: {', '.join(hidden)}")
    enabled = entry.get("enabled", True)
    if enabled is False:
        differences.append("enabled = false")
    elif not isinstance(enabled, bool):
        differences.append(f"enabled: unexpected value {enabled!r} (Codex needs true or false)")
    return differences


def _normalized_path(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def _claude_user_config_path() -> Path:
    """Claude Code's user-scope config file (holds user-scope ``mcpServers``)."""
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(config_dir) if config_dir else Path.home()) / ".claude.json"


def _read_claude_user_registration(server_name: str) -> dict | None:
    """Return the existing user-scope registration for ``server_name``, or None if absent.

    Read-only: `claude mcp get` has no machine-readable output, so the entry is read directly
    from Claude Code's config file. Raises OSError/ValueError if the file cannot be parsed.
    """
    path = _claude_user_config_path()
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    entry = servers.get(server_name) if isinstance(servers, dict) else None
    return entry if isinstance(entry, dict) else None


def _registration_matches(entry: dict, command: str, args: list[str]) -> bool:
    return (
        entry.get("type", "stdio") == "stdio"
        and entry.get("command") == command
        and entry.get("args", []) == args
        and not entry.get("env")
    )


def _run_claude(claude_exe: str, claude_args: list[str]) -> int:
    try:
        return subprocess.run([claude_exe, *claude_args], check=False).returncode
    except FileNotFoundError:
        print(
            f"'{claude_exe}' was found via PATH lookup but could not be launched -- "
            "run the printed command manually instead.",
            file=sys.stderr,
        )
        return 2


def _apply_claude_registration(
    claude_exe: str, server_name: str, command: str, server_args: list[str], claude_add_args: list[str]
) -> int:
    """Add, keep, or replace the user-scope Claude registration for ``server_name``.

    Only the user-scope entry with this exact name is touched. If replacing it fails after the
    old entry was removed, the old entry is re-added verbatim with `claude mcp add-json`.
    """
    try:
        existing = _read_claude_user_registration(server_name)
    except (OSError, ValueError) as exc:
        print(f"Could not read Claude Code config {_claude_user_config_path()}: {exc}", file=sys.stderr)
        print("No changes made; run the printed command manually.", file=sys.stderr)
        return 2

    if existing is not None and _registration_matches(existing, command, server_args):
        print(f"Claude Code registration '{server_name}' is already current; no changes made.")
        return 0

    if existing is not None:
        print(f"Replacing existing user-scope Claude Code registration '{server_name}'...")
        returncode = _run_claude(claude_exe, ["mcp", "remove", "--scope", "user", server_name])
        if returncode != 0:
            print(
                f"claude mcp remove failed; the existing '{server_name}' registration was left unchanged.",
                file=sys.stderr,
            )
            return returncode

    returncode = _run_claude(claude_exe, claude_add_args)
    if returncode != 0:
        print("claude mcp add failed; run the printed command manually.", file=sys.stderr)
        if existing is not None:
            restore_args = ["mcp", "add-json", "--scope", "user", server_name, json.dumps(existing)]
            if _run_claude(claude_exe, restore_args) == 0:
                print(f"Restored the previous '{server_name}' registration.", file=sys.stderr)
            else:
                print(
                    f"Could not restore the previous '{server_name}' registration; re-add it with:\n"
                    + _manual_restore_command(server_name, existing),
                    file=sys.stderr,
                )
        return returncode
    action = "Updated" if existing is not None else "Applied"
    print(f"{action}. Verify with: claude mcp get {server_name}")
    return 0


def _manual_restore_command(server_name: str, entry: dict) -> str:
    """A pasteable command that re-creates ``entry``.

    A stdio entry is rendered as plain `claude mcp add` arguments, which `_shell_quote` handles in
    every supported shell; inline JSON for `add-json` cannot be quoted portably across them.
    """
    command = entry.get("command")
    args = entry.get("args", [])
    env = entry.get("env") or {}
    if (
        entry.get("type", "stdio") == "stdio"
        and isinstance(command, str)
        and isinstance(args, list)
        and isinstance(env, dict)
        and set(entry) <= {"type", "command", "args", "env"}
    ):
        parts = ["mcp", "add", "--scope", "user"]
        for key, value in env.items():
            parts += ["-e", f"{key}={value}"]
        parts += [server_name, command, "--", *map(str, args)]
        return "claude " + " ".join(_shell_quote(a) for a in parts)
    return (
        f"claude mcp add-json --scope user {_shell_quote(server_name)} '<json>'\n"
        f"with this JSON as <json>: {json.dumps(entry)}"
    )


_SHELL_SAFE_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.:/\\-"
)


def _shell_quote(value: str) -> str:
    """Quote an arg for the printed command if it contains anything shell-meaningful.

    Double quotes are used rather than shlex.quote's POSIX single-quoting because the printed
    command is meant to be pasteable into PowerShell, cmd, or Git Bash alike -- all three accept
    double-quoted arguments with the same semantics for plain paths. Quoting on a safe-charset
    allowlist (rather than only whitespace) also covers shell metacharacters that are legal in
    Windows paths/server names, e.g. '&', '(', ')', which cmd and PowerShell both treat as command
    separators/operators when unquoted.
    """
    if value and all(c in _SHELL_SAFE_CHARS for c in value):
        return value
    return f'"{value}"'


_SERVER_NAME = "zotero-fulltext"


class _LegacyIndexError(RuntimeError):
    """A pre-generation index exists, so convert-new cannot tell what is already indexed."""


@dataclass(frozen=True)
class _ConvertNewRun:
    dry_run_dir: Path
    conversion_run_dir: Path | None = None  # None: there was nothing to convert
    info: GenerationInfo | None = None


def _convert_new(config: ProjectConfig, *, workers: int | None, timeout_seconds: int) -> _ConvertNewRun:
    """Dry-run, convert the verified PDFs that are not indexed yet, and publish the index."""
    index_root = config.output_root / "index"
    with pipeline_write_lock(config.output_root, command="convert-new"):
        # Finish or roll back an interrupted publication before deciding what is new.
        # Otherwise the items that publication already converted read as missing from
        # the old generation and are converted a second time.
        _report_recovery(recover_pending_publication(index_root))
        current_jsonl = current_generation_jsonl(index_root)
        legacy_jsonl = index_root / "zotero_text_index.jsonl"
        if current_jsonl is None and legacy_jsonl.is_file():
            raise _LegacyIndexError(
                "A legacy zotero_text_index.jsonl exists but no managed generation does. "
                "Run 'zotero-pdf-text rebuild-index' once to migrate it, then retry."
            )
        print("Running dry-run to regenerate mapping report...")
        run_dir = run_dry_run(config)
        mapping_report = run_dir / "mapping_report.csv"
        indexed_keys = load_indexed_keys(current_jsonl) if current_jsonl is not None else set()
        print(f"Existing index: {len(indexed_keys)} records")
        new_rows = _filter_new_mapping_rows(mapping_report, indexed_keys)
        if not new_rows:
            print("No new mapped_verified items detected. Index is up to date.")
            return _ConvertNewRun(run_dir)
        print(f"New items to convert: {len(new_rows)}")
        filtered_report = run_dir / "new_items_mapping_report.csv"
        _write_filtered_mapping_csv(mapping_report, filtered_report, new_rows)
        conv_run_dir = convert_verified(
            config,
            filtered_report,
            workers=workers,
            timeout_seconds=timeout_seconds,
        )
        print(f"Conversion complete: {conv_run_dir}")
        new_manifest = conv_run_dir / "manifest.csv"
        if current_jsonl is None:
            writer = write_jsonl_from_conversion_manifest(new_manifest)
        else:
            writer, _new_count = write_jsonl_appending_manifest(current_jsonl, new_manifest)
        info = stage_and_publish(index_root, writer, command="convert-new")
    return _ConvertNewRun(run_dir, conv_run_dir, info)


class _StepFailed(Exception):
    """Why ``init`` or a ``setup`` step stopped, and the commands that continue from there."""

    def __init__(self, reason: str, commands: list[str] | None = None) -> None:
        super().__init__(reason)
        self.commands = commands


def _absolute(path: Path) -> Path:
    return Path(os.path.abspath(os.path.expanduser(str(path))))


def _init_or_setup_command(
    name: str, workspace: Path, data_directory: str | None, *, no_register: bool = False
) -> str:
    parts = ["zotero-pdf-text", name, "--workspace", str(workspace)]
    if data_directory is not None:
        parts += ["--zotero-data-dir", data_directory]
    if no_register:
        parts.append("--no-register")
    return " ".join(_shell_quote(part) for part in parts)


def _print_step_failure(failure: _StepFailed, resume: str, *, step: str | None = None) -> None:
    sys.stdout.flush()
    if step is not None:
        print(f"setup failed at step: {step}", file=sys.stderr)
    print(failure, file=sys.stderr)
    print("\nTo continue, run:", file=sys.stderr)
    for command in failure.commands or [resume]:
        print(f"  {command}", file=sys.stderr)


def _prepare_config(args: argparse.Namespace, workspace: Path) -> Path:
    """Keep a loadable ``<workspace>/config.json`` or write one from Zotero's profile."""
    config_path = workspace / "config.json"
    named = os.environ.get("ZOTERO_PDF_TEXT_CONFIG")
    if named and _normalized_path(os.path.abspath(named)) != _normalized_path(str(config_path)):
        print(
            f"Note: ZOTERO_PDF_TEXT_CONFIG names {named}; {args.command} uses {config_path} instead. "
            "Commands run without --config still use the former."
        )
    if config_path.exists():
        _keep_config(args, workspace, config_path)
        return config_path

    chosen = _absolute(args.zotero_data_dir) if args.zotero_data_dir is not None else None
    detection = detect_zotero()
    for problem in detection.problems:
        print(f"Warning: {problem}")
    if chosen is None and len(detection.data_directories) == 1:
        chosen = detection.data_directories[0]
    elif chosen is None or not (chosen / "zotero.sqlite").is_file():
        no_register = getattr(args, "no_register", False)

        def command(directory: str) -> str:
            return _init_or_setup_command(args.command, workspace, directory, no_register=no_register)

        placeholder = command("<folder that holds zotero.sqlite>")
        if chosen is not None:
            raise _StepFailed(f"--zotero-data-dir {chosen} holds no zotero.sqlite.", [placeholder])
        found = "Several Zotero data directories" if detection.data_directories else "No Zotero data directory"
        lines = [f"{found} found. Folders looked at:"]
        lines += [
            f"  {folder.path}: {'holds zotero.sqlite' if folder.has_database else 'no zotero.sqlite'}"
            for folder in detection.looked_at
        ] or ["  none"]
        lines.append("Name the one to use with --zotero-data-dir.")
        raise _StepFailed(
            "\n".join(lines), [command(str(path)) for path in detection.data_directories] or [placeholder]
        )
    _refuse_workspace_in(args, workspace, chosen)
    for folder in detection.looked_at:
        # Said although another folder serves: a disconnected library must not be replaced unnoticed.
        if not folder.has_database and folder.path != Path.home() / "Zotero":
            print(
                f"Warning: a Zotero profile names {folder.path} as its data directory, "
                "but it holds no zotero.sqlite; it is not used."
            )

    linked, why_not = linked_folder(detection, chosen)
    try:
        write_new_config(config_path, build_config(workspace, chosen, linked))
    except FileExistsError:
        if not config_path.exists():  # e.g. the workspace is a file, or the config a dangling link
            raise _StepFailed(
                f"Could not write {config_path}: something in the way of it or of the workspace is not "
                "a usable file or folder."
            ) from None
        _keep_config(args, workspace, config_path)
        return config_path
    except (OSError, ValueError) as exc:
        raise _StepFailed(f"Could not write {config_path}: {type(exc).__name__}: {exc}") from None
    print(f"Zotero data directory: {chosen}")
    print(f"Linked attachment folder: {linked if linked is not None else f'none ({why_not})'}")
    print(f"Wrote config: {config_path}")
    return config_path


def _keep_config(args: argparse.Namespace, workspace: Path, config_path: Path) -> None:
    try:
        config = load_config(config_path)
    except (OSError, KeyError, ValueError, TypeError, AttributeError) as exc:
        raise _StepFailed(
            f"The config {config_path} does not load and was left unchanged: {type(exc).__name__}: {exc}\n"
            "Correct the file, or move it aside to have a new one written."
        ) from None
    _refuse_workspace_in(args, workspace, config.zotero_data_directory)
    print(f"Kept the existing config: {config_path}")
    print(f"Zotero data directory: {config.zotero_data_directory}")
    if args.zotero_data_dir is not None:
        named = _absolute(args.zotero_data_dir)
        if os.path.realpath(named) != os.path.realpath(config.zotero_data_directory):
            print(
                f"Note: --zotero-data-dir names {named}, but the existing config is used as it is. "
                "Edit it to change the data directory."
            )


def _refuse_workspace_in(args: argparse.Namespace, workspace: Path, data_directory: Path) -> None:
    if is_within(Path(os.path.realpath(workspace)), Path(os.path.realpath(data_directory))):
        command = _init_or_setup_command(
            args.command,
            Path.home() / "ZoteroFullText",
            str(data_directory),
            no_register=getattr(args, "no_register", False),  # init has no such option
        )
        raise _StepFailed(
            f"The workspace {workspace} is or lies inside the Zotero data directory {data_directory}. "
            "Nothing is written there; choose another folder with --workspace.",
            [command],
        )


def _workspace_from(args: argparse.Namespace) -> Path:
    return _absolute(args.workspace if args.workspace is not None else Path.home() / "ZoteroFullText")


def _init(args: argparse.Namespace) -> int:
    workspace = _workspace_from(args)
    data_directory = str(_absolute(args.zotero_data_dir)) if args.zotero_data_dir is not None else None
    try:
        _prepare_config(args, workspace)
    except _StepFailed as failure:
        _print_step_failure(failure, _init_or_setup_command("init", workspace, data_directory))
        return 2
    print("\nNext, build the index and register your assistant:")
    print(f"  {_init_or_setup_command('setup', workspace, None)}")
    return 0


def _setup(args: argparse.Namespace) -> int:
    workspace = _workspace_from(args)
    data_directory = str(_absolute(args.zotero_data_dir)) if args.zotero_data_dir is not None else None
    resume = _init_or_setup_command("setup", workspace, data_directory, no_register=args.no_register)
    temporary = _in_temporary_uvx_environment(sys.executable)
    if temporary or importlib.util.find_spec("mcp") is None:
        problem = (
            "setup is running from a temporary uvx environment, which uv may delete at any time."
            if temporary
            else "setup needs the MCP server, and the mcp extra is not installed."
        )
        print(
            f"{problem}\nNothing was written. Install the server permanently:\n\n"
            '  uv tool install "zotero-fulltext-mcp[mcp]"\n\n'
            f"Then run:\n  {resume}",
            file=sys.stderr,
        )
        return 2

    step = "config"
    try:
        config_path = _prepare_config(args, workspace)
        config_option = f"--config {_shell_quote(str(config_path))}"

        step = "check"
        print("\nChecking the setup...")
        results = run_setup_checks(config_path)
        failed = [f"{result.name}: {result.detail}" for result in results if result.required and not result.ok]
        if failed:
            raise _StepFailed("\n".join(failed))
        for result in results:
            if result.name == "zotero_version" and not result.ok:
                print(f"Warning: {result.detail}")
        print(f"Setup checks passed. Details: zotero-pdf-text check-setup {config_option}")

        step = "conversion"
        print("\nConverting new PDFs...", flush=True)
        config = load_config(config_path)
        try:
            run = _convert_new(config, workers=None, timeout_seconds=600)
        except Exception as exc:  # any failure is reported as a step, never as a traceback
            reason = _name_config_in_repairs(str(exc), config_path)
            explained = (PipelineLockedError, ArtifactError, _LegacyIndexError, SnapshotUnsafeError, SnapshotUnstableError)
            if not isinstance(exc, explained):
                reason = f"{type(exc).__name__}: {reason}"
            raise _StepFailed(reason) from None

        step = "summary"
        indexed = _print_setup_summary(config, run)
        if not indexed:
            return 1

        step = "registration"
        _register_from_setup(config, config_path, register=not args.no_register)
    except _StepFailed as failure:
        _print_step_failure(failure, resume, step=step)
        return 2
    except Exception as exc:  # as above
        reason = _name_config_in_repairs(f"{type(exc).__name__}: {exc}", workspace / "config.json")
        _print_step_failure(_StepFailed(reason), resume, step=step)
        return 2
    return 0


def _name_config_in_repairs(reason: str, config_path: Path) -> str:
    """Make the index code's ``rebuild-index`` repairs runnable: name the config, fill in the sizes."""

    def command(match: re.Match[str]) -> str:
        options = (
            match[1]
            .replace("<copy of index.jsonl>", '"<copy of index.jsonl>"')
            .replace("--chunk-chars N", f"--chunk-chars {DEFAULT_CHUNK_CHARS}")
            .replace("--overlap-chars M", f"--overlap-chars {DEFAULT_OVERLAP_CHARS}")
        )
        return f"'zotero-pdf-text rebuild-index --config {_shell_quote(str(config_path))}{options}'"

    return re.sub(r"'zotero-pdf-text rebuild-index([^']*)'", command, reason)


def _print_setup_summary(config: ProjectConfig, run: _ConvertNewRun) -> int:
    """Print how many PDFs are indexed and why the others are not; return the indexed count."""
    jsonl = current_generation_jsonl(config.output_root / "index")
    records: list[dict] = []
    if jsonl is not None:
        with jsonl.open("r", encoding="utf-8") as handle:
            records = [json.loads(line) for line in handle if line.strip()]
    indexed = {str(record.get("zotero_attachment_key", "")): str(record.get("source_path", "")) for record in records}
    left_out = _left_out_pdfs(run, indexed)
    print()
    if indexed:
        print(f"PDFs indexed: {len(indexed)}")
    else:
        print("No PDF could be indexed, so no client was registered.")
    if left_out:
        print("Left out:")
        for reason in _LEFT_OUT_REASONS:
            if left_out[reason]:
                print(f"  {reason}: {left_out[reason]}")
    elif not indexed:
        print("Zotero lists no PDF attachment, and there is none in a linked folder.")
    print(f"Full report: {run.dry_run_dir / 'summary.md'}")
    if run.conversion_run_dir is not None and left_out["conversion failed"]:
        print(f"Conversion report: {run.conversion_run_dir / 'manifest.csv'}")
    return len(indexed)


_LEFT_OUT_REASONS = (
    "identity not confirmed",
    "no matching Zotero item",
    "file missing or its link unusable",
    "damaged or empty file",
    "group library",
    "conversion failed",
    "other",
)


def _left_out_pdfs(run: _ConvertNewRun, indexed: dict[str, str]) -> Counter[str]:
    """Count, once each, the PDF attachments and unclaimed linked-folder PDFs without an index record.

    ``indexed`` maps the indexed attachment keys to their source paths. Reads only this run's
    reports and its copy of the database.
    """

    def rows(path: Path) -> list[dict[str, str]]:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            return list(csv.DictReader(handle))

    mapping = [row for row in rows(run.dry_run_dir / "mapping_report.csv") if row["source_kind"] == "source_pdf"]
    broken = [row for row in rows(run.dry_run_dir / "broken_report.csv") if row["source_kind"] == "source_pdf"]
    links = {row["zotero_attachment_key"] for row in rows(run.dry_run_dir / "link_report.csv")}
    failed: set[str] = set()
    if run.conversion_run_dir is not None:
        failed = {
            row["zotero_attachment_key"]
            for row in rows(run.conversion_run_dir / "manifest.csv")
            if row["status"] not in {"converted", "skipped_existing"}
        }
    broken_keys = {row["zotero_attachment_key"] for row in broken} - {""}
    broken_paths = {row["source_path"] for row in broken}

    # A filename suggestion does not make the file that item's, unless it was accepted by hand.
    own: dict[str, list[dict[str, str]]] = {}
    unclaimed: list[dict[str, str]] = []
    for row in mapping:
        suggestion = row["mapping_method"] == "filename_metadata_candidate" and row["classification"] != "mapped_verified"
        if row["zotero_attachment_key"] and not suggestion:
            own.setdefault(row["zotero_attachment_key"], []).append(row)
        else:
            unclaimed.append(row)

    counts: Counter[str] = Counter()
    for record in load_attachment_records(run.dry_run_dir / "zotero.sqlite"):
        if not _is_pdf_record(record):
            continue
        key = record.attachment_key
        found = own.get(key, [])
        classifications = {row["classification"] for row in found}
        if _is_unused_stored(record):
            counts["group library"] += 1
        elif key in indexed:
            continue
        elif key in broken_keys or "error" in classifications or any(row["source_path"] in broken_paths for row in found):
            counts["damaged or empty file"] += 1
        elif key in failed:
            counts["conversion failed"] += 1
        elif classifications & {"mapped_unverified", "possible_mismatch"}:
            counts["identity not confirmed"] += 1
        elif key in links and not found:
            counts["file missing or its link unusable"] += 1
        else:
            counts["other"] += 1

    claimed = {row["source_path"] for found in own.values() for row in found} | set(indexed.values())
    for row in unclaimed:
        if row["source_path"] in claimed:
            continue
        if row["source_path"] in broken_paths or row["classification"] == "error":
            counts["damaged or empty file"] += 1
        elif row["classification"] == "orphan_pdf":
            counts["no matching Zotero item"] += 1
        else:
            counts["identity not confirmed"] += 1
    # Unreadable files that no item names appear in the broken report only.
    listed = {row["source_path"] for row in mapping}
    counts["damaged or empty file"] += len(
        {row["source_path"] for row in broken if not row["zotero_attachment_key"]} - listed
    )
    return +counts


def _register_from_setup(config: ProjectConfig, config_path: Path, *, register: bool) -> None:
    """Add the Claude Code registration if there is none; never change an existing one."""
    db_path = Path(os.path.abspath(configured_index_path(config)))
    server_args = ["--db", str(db_path), "--config", str(config_path)]
    registration = _build_registration(
        _SERVER_NAME, _server_executable(), server_args, list(DEFAULT_MCP_TOOL_NAMES)
    )
    print()
    _print_codex_block(registration, None)
    print()
    claude_exe = shutil.which("claude") if register else None
    if claude_exe is None:
        if register:
            print("'claude' was not found on PATH; register Claude Code with the command below.")
        _print_claude_command(registration)
        return
    try:
        existing = _read_claude_user_registration(_SERVER_NAME)
    except (OSError, ValueError) as exc:
        raise _StepFailed(
            f"Could not read Claude Code config {_claude_user_config_path()}: {type(exc).__name__}: {exc}\n"
            "Nothing was changed."
        ) from None
    if existing is not None:
        differences = _claude_entry_differences(existing, registration)
        if not differences:
            print(f"Claude Code registration '{_SERVER_NAME}' already points at this index; left unchanged.")
            return
        print(f"Claude Code registration '{_SERVER_NAME}' differs and was left unchanged:")
        for name, registered, expected in differences:
            print(f"  {name}\n    registered: {registered}\n    expected:   {expected}")
        print("To replace it, run the command below. It replaces the whole entry, so add optional")
        print("flags such as --enable-bibtex again.")
        print(f"  zotero-pdf-text install-mcp --config {_shell_quote(str(config_path))} --apply")
        return
    sys.stdout.flush()
    returncode = _run_claude(claude_exe, registration.claude_add_args)
    if returncode != 0:
        sys.stdout.flush()
        _print_claude_command(registration)
        raise _StepFailed(
            f"claude mcp add failed (exit code {returncode}); the index is published. "
            "The registration command is printed above."
        )
    print(f"Registered '{_SERVER_NAME}' with Claude Code. Restart it; verify with: claude mcp get {_SERVER_NAME}")


def _claude_entry_differences(entry: dict, registration: _Registration) -> list[tuple[str, str, str]]:
    """Server command, ``--db`` and ``--config`` that differ; other arguments and env are ignored."""
    kind = entry.get("type", "stdio")
    if kind != "stdio":
        return [("type", str(kind), "stdio")]
    args = entry.get("args")
    registered_args = [str(arg) for arg in args] if isinstance(args, list) else []
    command = entry.get("command")
    values: list[tuple[str, str | None, str | None]] = [
        ("command", command if isinstance(command, str) else None, registration.command)
    ]
    for option in ("--db", "--config"):
        values.append((option, _option_value(registered_args, option), _option_value(registration.server_args, option)))
    return [
        (name, registered if registered is not None else "(missing)", str(expected))
        for name, registered, expected in values
        if registered is None or _normalized_path(registered) != _normalized_path(str(expected))
    ]


def _option_value(args: list[str], option: str) -> str | None:
    value = None
    for position, arg in enumerate(args):
        if arg == option and position + 1 < len(args):
            value = args[position + 1]
        elif arg.startswith(f"{option}="):
            value = arg.partition("=")[2]
    return value


def _print_zotero_status(status: dict[str, object]) -> None:
    print(f"Zotero executable: {status['zotero_exe']}")
    print(f"Running: {status['running']}")
    print(f"Launched: {status['launched']}")
    print(f"Connector OK: {status['connector_ok']}")
    print(f"Connector message: {status['connector_message']}")
    troubleshooting = cast("list[str]", status.get("troubleshooting") or [])
    if troubleshooting:
        print("Troubleshooting:")
        for item in troubleshooting:
            print(f"- {item}")


def _add_bibtex_key_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--citation-key", action="append", default=[], help="Citation key to export; can be repeated.")
    parser.add_argument(
        "--citation-keys",
        default="",
        help="Comma-, semicolon-, or whitespace-separated citation keys.",
    )


def _citation_keys_from_args(args: argparse.Namespace) -> list[str]:
    return [*args.citation_key, args.citation_keys]


def _row_numbers_from_arg(value: str) -> list[int]:
    normalized = value.replace(",", " ").replace(";", " ")
    rows: list[int] = []
    for token in normalized.split():
        rows.append(int(token))
    return rows


def _configure_stdio() -> None:
    for stream in [sys.stdout, sys.stderr]:
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def _print_search_results(
    results: list[SearchResult], *, search_mode: str, filters: dict[str, object] | None = None
) -> None:
    print(f"search_mode: {search_mode}")
    if filters:
        print("filters: " + ", ".join(f"{name}={value}" for name, value in filters.items()))
    if not results:
        print("No results.")
        return
    for index, result in enumerate(results, start=1):
        data = result.to_dict()
        print(f"{index}. {data['title']} ({data['year']})")
        print(f"   creators: {data['creators']}")
        print(f"   keys: parent={data['zotero_parent_key']} attachment={data['zotero_attachment_key']}")
        print(f"   citation_key: {data['citation_key']}")
        print(f"   score: {data['score']} chunk={data['chunk_index']} chars={data['start_char']}-{data['end_char']}")
        if data.get("section_role"):
            print(f"   section: {data['section_role']}")
        print(f"   extraction: {data['extraction_tool']} confidence={data['classification']}/{data['identity_status']}")
        print(f"   snippet: {data['snippet']}")
        if data.get("matched_tags"):
            print(f"   matched tags: {'; '.join(cast('list[str]', data['matched_tags']))}")
        if data.get("abstract_snippet"):
            print(f"   abstract (Zotero): {data['abstract_snippet']}")
        print(f"   markdown: {data['markdown_path']}")


def _print_fulltext_result(result: dict[str, object]) -> None:
    print(f"# {result['title']}")
    print(f"zotero_parent_key: {result['zotero_parent_key']}")
    print(f"zotero_attachment_key: {result['zotero_attachment_key']}")
    print(f"citation_key: {result['citation_key']}")
    print(f"chunk_index: {result['chunk_index']}")
    print(f"chars: {result['start_char']}-{result['end_char']} of {result['total_chars']}")
    print(f"extraction_tool: {result['extraction_tool']}")
    print("")
    print(result["text"])


def _warn_deprecated_command(used: str, replacement: str, *, removed_in: str) -> None:
    """Tell a caller that `used` is a deprecated spelling of `replacement`.

    Warns and runs the command normally. It goes to stderr so `--json` output on stdout stays
    parseable, and it names the release that removes the old spelling: README tells users to
    install a pinned tag rather than HEAD, so an upgrade is a deliberate act and a deadline they
    can read is worth more than a warning that never resolves. The command still works until
    that release -- refusing it now would break existing scripts and MCP client registrations to
    make a point the warning already makes.
    """
    print(
        f"warning: '{used}' is deprecated and will be removed in v{removed_in}; "
        f"use '{replacement}' instead.",
        file=sys.stderr,
    )


def _print_index_statistics(report: IndexStatistics) -> None:
    """Render index statistics, naming the generation and what the numbers are about.

    The generation line is not decoration: without it two runs taken across a re-publish are
    indistinguishable, and a number that moved looks like library drift rather than a different
    snapshot being read.
    """
    print(f"Generation: {report.get('generation_id') or '(unknown)'}")
    print(f"Published: {report.get('published_at') or '(unknown)'}")
    print(f"Records: {report['records']}")
    print(f"Chunks: {report['chunks']}")
    print(f"Total characters: {report['total_chars']}")
    print(f"Total words: {report['total_words']}")
    for field in ("by_classification", "by_identity_status", "by_extraction_tool", "by_extraction_quality"):
        print(field + ":")
        for key, count in sorted(dict(report[field]).items()):
            print(f"- {key}: {count}")
    print("")
    print(str(report["scope_note"]))
    print(f"Records with Zotero fields: {report['zotero_metadata_populated']} of {report['records']}")
    section_roles = bool(report.get("section_roles", True))
    if section_roles:
        print("chunks_by_section_role:")
        for key, count in sorted(dict(report.get("chunks_by_section_role") or {}).items()):
            print(f"- {key}: {count}")
        print(f"Records with a detected reference list: {report.get('records_with_references', 0)}")
        print(
            "Records with a low-confidence section candidate kept as body: "
            f"{report.get('records_with_low_confidence_sections', 0)}"
        )
    # schema_current also covers the stemmed search table, chunk section roles and search
    # normalization, which a plain rebuild adds without touching Zotero; only missing fields or
    # scores need the metadata refresh.
    stemmed_search = bool(report.get("stemmed_search", True))
    search_normalization = bool(report.get("search_normalization", True))
    abstract_search = bool(report.get("abstract_search", True))
    plain_rebuild = not stemmed_search or not section_roles or not search_normalization or not abstract_search
    fields_stale = report["zotero_metadata_populated"] < report["records"] or (
        not report["schema_current"] and not plain_rebuild
    )
    if fields_stale:
        print(
            "Some records lack stored Zotero fields or extraction-quality scores; run "
            "'zotero-pdf-text rebuild-index --refresh-zotero-metadata' to add them."
        )
    elif missing := [
        name
        for name, ok in (
            ("--stemming", stemmed_search),
            ("--reference-lists only", section_roles),
            ("--abstract and --tag", abstract_search),
        )
        if not ok
    ]:
        print(
            "This index predates stemmed search, section roles or abstract and tag search; run 'zotero-pdf-text "
            f"rebuild-index' to enable {' and '.join(missing)} (no Zotero metadata refresh needed)."
        )
    if not fields_stale and not search_normalization:
        print(
            "This index predates normalized search matching (subscripts, ligatures, CJK substrings); run "
            "'zotero-pdf-text rebuild-index' to add it (no Zotero metadata refresh needed)."
        )


def _print_library_status(status: LibraryStatus) -> None:
    """Render library health, keeping the indexed snapshot and the source library apart.

    The two are different questions and the old `coverage-report` conflated them. What the index
    holds is a fact about a published generation; whether the library still matches it is a fact
    about the source, and only an audit can produce the comparison.
    """
    # No one-line verdict is printed. Deciding which statuses mean "needs attention" is a real
    # judgment call -- `missing_source` is breakage, `unindexed` is pending work,
    # `source_provenance_unknown` means part of the answer is not computable yet -- and a wrong
    # headline is worse than none, because a reader told "all current" stops before the detail.
    # The inventory-unavailable warning below is the one case that does get stated up front.
    health = dict(status.get("health") or {})
    print(f"Snapshot: {status['snapshot_time']}")
    print(f"Mapping report: {status['mapping_report']}")
    print(f"Published generation: {status.get('generation_id') or '(none published)'}")
    print(f"Last published: {status.get('last_published_at') or '(unknown)'}")
    print(f"Mode: {'full (source PDFs hashed)' if status.get('full_audit') else 'metadata only'}")
    zotero_version = status.get("zotero_version")
    if zotero_version:
        print(f"Zotero database: {_describe_zotero_version(zotero_version)}")
    if status.get("inventory_available"):
        print(f"Attachments compared: {status['total_items']}")
    else:
        # Without Zotero's inventory this is the union of the snapshot's and the index's keys,
        # not a library total -- and it reads as one precisely when the command has just said
        # membership could not be checked. Naming what it counts stops it being divided into
        # a "share of the library" that nothing here measured.
        print(
            f"Attachments compared: {status['total_items']} "
            "(snapshot and index keys only; not a library total -- see below)"
        )
    print("")
    print("Health (an attachment can hold several statuses; these overlap and do not sum):")
    for name in ALL_STATUSES:
        print(f"- {name}: {health.get(name, 0)}")
    print("")
    if not status.get("inventory_available"):
        print(
            "Zotero's attachment inventory could not be read, so no membership question could "
            "be answered: current, unindexed and orphaned_index are withheld rather than "
            "guessed. File-level findings are unaffected."
        )
        if status.get("inventory_error"):
            print(f"  Reason: {status['inventory_error']}")
    if zotero_version and zotero_version.get("warning"):
        print(f"Warning: {zotero_version['warning']}")
    if zotero_version and zotero_version.get("deprecation"):
        print(f"Warning: {zotero_version['deprecation']}")
    if status.get("ineligible_items"):
        print(
            f"{status['ineligible_items']} attachment(s) are unverified or unmapped and are "
            "correctly absent from the index; they carry no finding."
        )
    if status.get("source_provenance_unknown"):
        print(
            f"{status['source_provenance_unknown']} indexed record(s) carry no source hash, so "
            "source_changed cannot be evaluated for them and a low count is weak evidence."
        )
    print("")
    print(
        "These are source-library health counts, not index statistics. For what the published "
        "generation itself holds, run `index-stats`; for the attachments behind each count, run "
        "`audit-library`."
    )


def _describe_zotero_version(version: dict[str, object]) -> str:
    release = version.get("last_opened_by") or "an unrecorded Zotero version"
    return (
        f"last opened by {release} (userdata schema {version.get('userdata_schema')}, "
        f"compatibility {version.get('compatibility')}): {version.get('status')}"
    )


def _print_library_audit(
    audit: LibraryAudit, *, statuses: list[str] | None = None, list_items: bool = True
) -> None:
    """Render an audit, leading with what the numbers do and do not mean.

    The overlap note is not decoration. Every other count this CLI prints partitions its
    population, so a reader has every reason to assume these do too and to conclude the audit
    lost items when they fail to add up.
    """
    print(f"Snapshot: {audit.snapshot_time}")
    print(f"Mapping report: {audit.mapping_report}")
    print(f"Published generation: {audit.generation_id or '(none published)'}")
    print(f"Mode: {'full (source PDFs hashed)' if audit.full_audit else 'metadata only'}")
    print(f"Attachments: {audit.total_items}")
    print("")
    print("Status counts (an attachment can hold several; these overlap and do not sum):")
    for status in ALL_STATUSES:
        print(f"- {status}: {audit.status_counts.get(status, 0)}")
    print("")
    if not audit.inventory_available:
        print(
            "Zotero's attachment inventory could not be read, so no membership question could "
            "be answered: every attachment is reported membership_unchecked, and current, "
            "unindexed and orphaned_index are withheld rather than guessed. File-level "
            "findings below are unaffected."
        )
        if audit.inventory_error:
            # The distinction that decides what the user does next: a database that would not
            # hold still is fixed by closing Zotero and re-running, a permission or schema
            # failure is not.
            print(f"  Reason: {audit.inventory_error}")
    if audit.ineligible_items:
        print(
            f"{audit.ineligible_items} attachment(s) are unverified or unmapped and are correctly "
            "absent from the library; they report no status."
        )
    if audit.source_provenance_unknown:
        print(
            f"{audit.source_provenance_unknown} indexed record(s) carry no source hash, so "
            "source_changed cannot be evaluated for them. Reconvert to establish provenance."
        )
    if not audit.full_audit:
        print(
            "source_changed was compared against the mapping snapshot's hashes, so it reflects "
            "the library as of that dry-run. Anything the snapshot could not answer for is "
            "counted as source_unchecked rather than assumed current. Re-run with --full to "
            "hash source PDFs as of now."
        )
    if not list_items:
        return
    selected = [
        item
        for item in audit.items
        if item.statuses and (not statuses or any(item.has(s) for s in statuses))
    ]
    if not selected:
        return
    print("")
    print("Items:")
    for item in selected:
        flag = "" if item.canonical_eligible else " [not library-eligible]"
        print(f"- {item.attachment_key}: {', '.join(item.statuses)}{flag}")


@dataclass(frozen=True)
class SetupCheckResult:
    name: str
    ok: bool
    detail: str
    required: bool


def run_setup_checks(config_path: Path, *, require_mcp: bool = False) -> list[SetupCheckResult]:
    """Validate config, paths, and environment without performing any conversion work.

    Fails fast on the first missing piece a first-time user is likely to hit, rather than letting
    a bad path or missing dependency surface as a confusing failure partway through a long
    dry-run/conversion. Read-only: never writes to output_root beyond the writability probe in
    `_check_output_root_writable`, which itself never leaves a stray file behind.
    """
    results: list[SetupCheckResult] = [
        SetupCheckResult(
            "python_version",
            sys.version_info >= (3, 11),
            f"Python {'.'.join(str(part) for part in sys.version_info[:3])} (requires >=3.11)",
            required=True,
        )
    ]
    results.extend(_install_health_checks())

    try:
        config = load_config(config_path)
    # TypeError covers structurally-malformed-but-syntactically-valid JSON: a top-level array
    # instead of an object, a non-dict entry in manually_accepted_mappings, a path field given as
    # a number, etc. -- load_config indexes/constructs Path() without validating shape first.
    except (FileNotFoundError, KeyError, ValueError, OSError, TypeError) as exc:
        results.append(SetupCheckResult("config", False, f"Failed to load {config_path}: {exc}", required=True))
        return results
    results.append(SetupCheckResult("config", True, f"Loaded {config_path}", required=True))

    # validate_config() covers everything below except output_root, which it doesn't check at
    # all since it's a write target rather than a required-to-exist input.
    for name, path in (
        ("zotero_root", config.zotero_root),
        ("zotero_data_directory", config.zotero_data_directory),
        ("linked_attachments", config.linked_attachments),
        ("zotero.sqlite", config.zotero_sqlite),
    ):
        if path is not None:  # linked_attachments may be left out
            results.append(SetupCheckResult(name, path.exists(), str(path), required=True))
    if config.zotero_sqlite.is_file():
        results.append(_check_zotero_version(config.zotero_sqlite))
        results.append(_check_pdf_attachments(config))
    from .zotero_local_api import probe as probe_local_api

    caps = probe_local_api()
    local_api = _check_zotero_local_api(caps)
    # The running Zotero is usually the one that last opened the database: say its notice once.
    db_detail = next((r.detail for r in results if r.name == "zotero_version"), "")
    notice = local_api.detail.partition(". ")[2] if not local_api.ok else ""
    if notice and notice in db_detail:
        local_api = SetupCheckResult(
            local_api.name, False, local_api.detail.replace(notice, "The same deprecation notice as zotero_version applies."),
            required=False,
        )
    results.append(local_api)
    results.append(_check_write_path(caps))

    output_ok, output_detail = _check_output_root_writable(config.output_root)
    results.append(SetupCheckResult("output_root", output_ok, output_detail, required=True))

    for extra_name, module_name in _EXTRA_MODULES:
        available = importlib.util.find_spec(module_name) is not None
        detail = "installed" if available else "not installed (optional extra)"
        required = require_mcp and extra_name == "mcp"
        results.append(SetupCheckResult(f"extra:{extra_name}", available, detail, required=required))

    if require_mcp:
        index_ok, index_detail = _check_published_index(config_path, configured_index_path(config))
        results.append(SetupCheckResult("published_index", index_ok, index_detail, required=True))

    # Informational: 'ocr-images' needs a running server rather than an installed package, so a
    # missing runtime is reported like an absent optional extra, never as a setup failure.
    from ._ollama_client import probe

    status = probe(config.image_ocr.base_url, config.image_ocr.model)
    results.append(
        SetupCheckResult("image-ocr runtime", status.ok, status.detail, required=False)
    )

    return results


_EXTRA_MODULES = (("mcp", "mcp"), ("zotero-write", "pyzotero"))


def _check_pdf_attachments(config: ProjectConfig) -> SetupCheckResult:
    """Count linked and stored PDFs; missing files are normal with download-as-needed, not a fault."""
    try:
        with snapshot_for_reading(config.zotero_sqlite) as snapshot:
            records = load_attachment_records(snapshot)
    except (SnapshotUnsafeError, SnapshotUnstableError, OSError, sqlite3.DatabaseError) as exc:
        return SetupCheckResult(
            "pdf_attachments", False, f"could not read: {type(exc).__name__}: {exc}", required=False
        )
    counts = count_pdf_attachments(records, config.zotero_data_directory)
    detail = (
        f"linked PDFs: {counts['linked']}; stored PDFs: {counts['stored']}; "
        f"stored files missing on disk (personal library): {counts['stored_missing']}; "
        f"stored PDFs in group libraries (not indexed): {counts['stored_group']}"
    )
    return SetupCheckResult("pdf_attachments", True, detail, required=False)


def _check_zotero_version(zotero_sqlite: Path) -> SetupCheckResult:
    """Report which Zotero last opened the database; warn, never fail.

    Reads a throwaway copy, like the audit, so nothing is written next to the live database.
    """
    from .zotero_version import SUPPORTED, read_zotero_db_version_at

    try:
        with snapshot_for_reading(zotero_sqlite) as snapshot:
            version = read_zotero_db_version_at(snapshot)
    except (SnapshotUnsafeError, SnapshotUnstableError, OSError, sqlite3.DatabaseError) as exc:
        return SetupCheckResult(
            "zotero_version", False, f"could not read: {type(exc).__name__}: {exc}", required=False
        )
    detail = _describe_zotero_version(version.to_dict())
    if version.warning:
        detail = f"{detail}. {version.warning}"
    if version.deprecation:
        detail = f"{detail}. {version.deprecation}"
    ok = version.status == SUPPORTED and not version.deprecation
    return SetupCheckResult("zotero_version", ok, detail, required=False)


def _run_zotero_local_api(args: argparse.Namespace) -> int:
    """`zotero-local-api status|authorize|forget`. Never prints the key itself."""
    from . import zotero_local_api_write as writes
    from .zotero_local_api import probe

    def emit(payload: dict[str, object], text: str, rc: int) -> int:
        print(json.dumps(payload, ensure_ascii=False, indent=2) if args.json else text)
        return rc

    caps = probe(args.endpoint)
    key_file = writes.key_file_path()
    if args.local_api_command == "authorize":
        print(
            "Asking Zotero for write access: a dialog titled for local API access will open in Zotero. "
            "Choose 'Always Allow' to keep access for later writes, or 'Deny'. Waiting for your answer...",
            file=sys.stderr,
        )
        try:
            result = writes.authorize(args.endpoint)
        except writes.LocalApiWriteError as exc:
            return emit({"ok": False, "outcome": "unavailable", "error": str(exc)}, str(exc), 1)
        return emit(result.to_dict(), result.message, 0 if result.ok else 1)
    if not caps.server_id:
        detail = caps.error or f"Zotero {caps.zotero_version} has no local API writes (Zotero 10+)"
        if args.local_api_command == "forget":
            return emit({"ok": False, "forgotten": False, "error": detail}, f"Nothing to forget: {detail}", 1)
        payload = {**caps.to_dict(), "write_access_stored": False, "key_file": str(key_file)}
        return emit(payload, f"No write access possible: {detail}", 0)
    try:
        if args.local_api_command == "forget":
            warnings: list[str] = []
            forgotten = writes.forget_key(caps.server_id, warnings=warnings)
            message = (f"Stored write key for server {caps.server_id} deleted from {key_file}" if forgotten
                       else f"No write key was stored for server {caps.server_id}")
            message += "".join(f"\nWarning: {warning}" for warning in warnings)
            return emit({"ok": True, "forgotten": forgotten, "key_file": str(key_file), "warnings": warnings},
                        message, 0)
        stored = writes.stored_key(caps.server_id) is not None
    except writes.LocalApiWriteError as exc:
        return emit({"ok": False, "error": str(exc)}, str(exc), 1)
    payload = {**caps.to_dict(), "write_access_stored": stored, "key_file": str(key_file)}
    access = "write access stored" if stored else f"no write access stored; run `{writes.AUTHORIZE_COMMAND}`"
    return emit(payload, f"Zotero {caps.zotero_version}, local API enabled, writes supported; {access}.", 0)


def _check_zotero_local_api(caps: LocalApiCapabilities | None = None) -> SetupCheckResult:
    """Report whether the running Zotero's local API answers; warn, never fail.

    The pre-write checks read through it first and fall back to debug-bridge or a copy of
    zotero.sqlite, so a Zotero that is closed or has the API turned off is not an error.
    """
    from .zotero_local_api import probe

    caps = caps or probe()
    fallback = "pre-write checks use debug-bridge if installed, otherwise a copy of zotero.sqlite"
    if not caps.reachable:
        return SetupCheckResult(
            "zotero_local_api", False, f"Zotero not running or not reachable ({caps.error}); {fallback}",
            required=False,
        )
    running = f"Zotero {caps.zotero_version or '(version not reported)'} running"
    if not caps.enabled:
        return SetupCheckResult("zotero_local_api", False, f"{running}; {caps.error}; {fallback}", required=False)
    writes = "writes available (Zotero 10+)" if caps.writes_supported else "read-only (writes need Zotero 10)"
    detail = f"{running}; local API enabled, {writes}"
    from .zotero_version import deprecation_notice, major_support

    support = major_support(caps.zotero_version)
    notice = deprecation_notice(support) if support else None
    if notice:
        return SetupCheckResult("zotero_local_api", False, f"{detail}. {notice}", required=False)
    return SetupCheckResult("zotero_local_api", True, detail, required=False)


# A harmless script: proves the bridge is installed and the token matches, changes nothing.
_BRIDGE_PING_TIMEOUT_SECONDS = 5


def _check_write_path(caps: LocalApiCapabilities) -> SetupCheckResult:
    """Report which way writes reach Zotero on this machine; warn, never fail.

    Zotero 10's local API with a stored write key comes first; debug-bridge is the optional
    plugin, still needed for find-pdf and for writes on Zotero 8 and 9. Without either,
    `zotero-write apply` writes a script to run by hand in Zotero.
    """
    from . import zotero_local_api_write as writes
    from .bibtex import _DEBUG_BRIDGE_TOKEN_ENV, DEFAULT_DEBUG_BRIDGE_ENDPOINT, execute_javascript

    if not caps.reachable:
        return SetupCheckResult(
            "write_path", False, "unknown: start Zotero, then run check-setup again", required=False
        )
    key_problem = ""
    has_key = False
    if caps.enabled and caps.writes_supported and caps.server_id:
        try:
            has_key = writes.stored_key(caps.server_id) is not None
        except writes.LocalApiWriteError as exc:
            key_problem = str(exc)
    if not os.environ.get(_DEBUG_BRIDGE_TOKEN_ENV):
        bridge_ok, bridge = False, f"debug-bridge not configured ({_DEBUG_BRIDGE_TOKEN_ENV} not set)"
    else:
        ping = execute_javascript(
            "return true", endpoint=DEFAULT_DEBUG_BRIDGE_ENDPOINT, timeout=_BRIDGE_PING_TIMEOUT_SECONDS
        )
        bridge_ok = ping.ok
        bridge = "debug-bridge answers" if ping.ok else f"debug-bridge configured but not answering ({ping.error})"
    find_pdf = "find-pdf works" if bridge_ok else "find-pdf needs debug-bridge"

    if has_key:
        detail = f"Zotero's local API with write access; {find_pdf}"
        if not bridge_ok and os.environ.get(_DEBUG_BRIDGE_TOKEN_ENV):
            detail += f" ({bridge})"
        if bridge_ok:
            detail += ", and link-pdf uses it for files over 15 MB"
        return SetupCheckResult("write_path", True, detail, required=False)
    if caps.enabled and caps.writes_supported:
        if caps.server_id:
            missing = key_problem or "no write access stored"
            hint = f"{missing}; run `{writes.AUTHORIZE_COMMAND}` to write without a plugin"
        else:
            hint = "Zotero sent no server ID, so local API writes cannot be used"
        if bridge_ok:
            return SetupCheckResult("write_path", True, f"{bridge}, writes go through it; {hint}", required=False)
        return SetupCheckResult("write_path", False, f"{hint}; {bridge}; {find_pdf}", required=False)
    if not caps.enabled:
        hint = (f"Zotero's local API is off; on Zotero 10, turn it on and run `{writes.AUTHORIZE_COMMAND}` "
                "to write without a plugin")
    else:
        hint = f"Zotero {caps.zotero_version or '(version not reported)'} has no local API writes (Zotero 10+)"
    if bridge_ok:
        return SetupCheckResult("write_path", True, f"{bridge}, writes go through it; {hint}", required=False)
    return SetupCheckResult(
        "write_path", False,
        f"none: {hint}; {bridge}. zotero-write apply writes a script to run in Zotero by hand; {find_pdf}",
        required=False,
    )


def _install_health_checks() -> list[SetupCheckResult]:
    """Warn, never fail, about an editable install that has drifted from its source checkout.

    Runs before the config is loaded so a stale install is reported even when the config is the
    thing that's broken. On Windows, running server executables are reported alongside, since
    they make the recommended reinstall fail partway (WinError 32) and leave it half-uninstalled.
    """
    status = install_version_status()
    if status.installed_version is None:
        version_result = SetupCheckResult(
            "install_version", True, f"{DIST_NAME} package metadata not found (running from source)", required=False
        )
    elif not status.editable:
        version_result = SetupCheckResult(
            "install_version", True, f"{status.installed_version} (not an editable install)", required=False
        )
    elif status.source_is_other_project:
        version_result = SetupCheckResult(
            "install_version",
            True,
            f"{status.installed_version} (editable); its source checkout now holds another project, not compared",
            required=False,
        )
    elif status.source_version is None:
        version_result = SetupCheckResult(
            "install_version",
            False,
            f"{status.installed_version} (editable); could not read this project's version from its "
            f"source checkout {status.source_dir}",
            required=False,
        )
    elif status.stale:
        # The test extra has no setup row but is part of the documented development install;
        # leaving it out would reinstall without the tooling the developer has.
        extras = [
            extra
            for extra, module in (*_EXTRA_MODULES, ("test", "pytest"))
            if importlib.util.find_spec(module) is not None
        ]
        shell_note = " (PowerShell)" if sys.platform == "win32" else ""
        version_result = SetupCheckResult(
            "install_version",
            False,
            f"installed metadata says {status.installed_version} but the editable source checkout declares "
            f"{status.source_version}; refresh with{shell_note}: {reinstall_command(status, extras)}",
            required=False,
        )
    else:
        version_result = SetupCheckResult(
            "install_version", True, f"{status.installed_version} (editable, matches source checkout)", required=False
        )
    results = [version_result]

    running = running_server_count()
    if running:
        results.append(
            SetupCheckResult(
                "running_server",
                # Harmless in normal use; only a problem for the reinstall a stale install needs.
                not status.stale,
                f"{running} {SERVER_EXECUTABLE} process(es) running (from any environment); quit the MCP "
                "clients (Claude Code, Codex, ...) using this environment before reinstalling or upgrading, "
                "or Windows keeps its executable locked",
                required=False,
            )
        )
    return results


def _check_published_index(config_path: Path, db_path: Path) -> tuple[bool, str]:
    """Check, read-only, that the MCP server would accept the current published generation.

    Reuses the server's own lookup -- pointer resolution, then a read-only connection whose
    schema assertion is what makes the server's tools answer index_schema_unsupported -- so setup
    and server cannot disagree. The detail names the generation id, never the index location.
    """
    try:
        resolved = resolve_reader_generation(db_path)
    except ManagedIndexMissingError:
        return False, (
            "no published index generation yet; convert and publish one with "
            f"'zotero-pdf-text convert-new --config {_shell_quote(str(config_path))}'"
        )
    except _DatabaseMissingError:
        return False, (
            "the database file of the published index is missing; re-publish with "
            f"'zotero-pdf-text rebuild-index --config {_shell_quote(str(config_path))}'"
        )
    except ArtifactError:
        return False, (
            "the current index pointer is invalid, or the version it names is missing or may be "
            f"incomplete. {_pointer_repair(f' --config {_shell_quote(str(config_path))}')}"
        )
    try:
        connect_readonly(resolved.db_path).close()
    except IndexSchemaUnsupportedError:
        return False, (
            f"generation {resolved.generation_id} uses an unsupported index schema; upgrade it with "
            f"'zotero-pdf-text rebuild-index --config {_shell_quote(str(config_path))}'"
        )
    except (sqlite3.DatabaseError, OSError) as exc:
        return False, f"generation {resolved.generation_id} could not be opened ({type(exc).__name__})"
    return True, f"generation {resolved.generation_id} (supported schema)"


def _console_safe(text: str) -> str:
    """Drop characters the active console encoding cannot render.

    Crop context lines are full of mathematical notation, and a Windows console defaulting to
    cp1252 raises UnicodeEncodeError on the first one. A diagnostic table is not worth crashing
    the command over, so unrenderable characters degrade to '?' instead.
    """
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    return text.encode(encoding, errors="replace").decode(encoding, errors="replace")


def _print_crop_table(plans: list) -> None:
    """Print one row per crop reference: what it is on disk, and what it was classified as.

    This is the tuning surface for classify_crop() -- it runs without contacting the OCR model,
    so a rule can be iterated against a whole real document for free.
    """
    print(f"{'#':>4}  {'crop':<24} {'pixels':>11} {'aspect':>7}  {'class':<8} context")
    for position, plan in enumerate(plans, start=1):
        ref = plan.ref
        name = ref.png_path.name if ref.png_path else f"(unresolved) {_link_basename_display(ref.link)}"
        # Crop filenames carry the whole source PDF name; only the page/index tail distinguishes
        # them, so keep the tail rather than the head when the column overflows.
        display_name = name if len(name) <= 24 else "..." + name[-21:]
        pixels = f"{ref.width}x{ref.height}" if ref.exists else "-"
        aspect = f"{ref.aspect:.2f}" if ref.exists else "-"
        context = _console_safe((ref.text_after or ref.text_before)[:52])
        print(
            f"{position:>4}  {_console_safe(display_name):<24} {pixels:>11} {aspect:>7}  "
            f"{plan.crop_class:<8} {context}"
        )
    print()


def _link_basename_display(link: str) -> str:
    from .image_ocr import link_basename

    return link_basename(link) or link[:40]


def _check_output_root_writable(output_root: Path) -> tuple[bool, str]:
    """Probe writability by actually creating and removing a file, not just os.access.

    os.access(path, os.W_OK) doesn't guarantee file creation will succeed -- Windows ACLs,
    controlled-folder protection, quotas, and network filesystems can all permit the access-check
    bit while still rejecting a real write. Never creates output_root itself if it doesn't exist
    yet; the probe file is created in (and immediately removed from) the nearest existing
    ancestor instead, so this stays read-only with respect to the directory tree.
    """
    if output_root.exists() and not output_root.is_dir():
        return False, f"{output_root} exists but is not a directory"

    target = output_root
    while not target.exists():
        if target.parent == target:
            return False, f"{output_root} does not exist and no existing ancestor directory was found"
        target = target.parent

    try:
        fd, tmp_name = tempfile.mkstemp(dir=target, prefix=".zotero_pdf_text_write_check_")
    except OSError as exc:
        return False, f"Cannot create files under {target}: {exc}"
    os.close(fd)
    # Unlike the fts.py/indexer.py atomic-write cleanup (where a stray temp file next to a
    # successfully published index is harmless), a cleanup failure here is itself the finding:
    # this check's whole point is to prove nothing gets left behind, so failing to remove the
    # probe file must fail the check and report the leftover path -- not be silently suppressed.
    try:
        Path(tmp_name).unlink()
    except OSError as exc:
        return False, f"Created a write-check file under {target} but failed to remove it: {tmp_name} ({exc})"

    if output_root.exists():
        return True, f"{output_root} exists and is writable"
    return True, f"{output_root} does not exist yet but is creatable under {target}"


def _print_setup_check_results(results: list[SetupCheckResult]) -> None:
    for result in results:
        status = "OK" if result.ok else ("FAIL" if result.required else "WARN")
        print(f"[{status}] {result.name}: {result.detail}")


def _report_recovery(recovered: str | None) -> None:
    # stderr, so commands whose stdout is a JSON summary stay parseable.
    if recovered is not None:
        print(f"Recovered: {recovered}", file=sys.stderr)


def _filter_new_mapping_rows(mapping_report: Path, indexed_keys: set[str]) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    with mapping_report.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            if row.get("classification") != "mapped_verified":
                continue
            key = row.get("zotero_attachment_key", "")
            if key and key not in indexed_keys:
                rows.append(row)
    return rows


def _write_filtered_mapping_csv(source: Path, output: Path, rows: list[dict[str, str]]) -> None:
    with source.open("r", encoding="utf-8-sig", newline="") as handle:
        fieldnames = csv.DictReader(handle).fieldnames or []
    with output.open("w", encoding="utf-8", newline="\n") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    sys.exit(main())
