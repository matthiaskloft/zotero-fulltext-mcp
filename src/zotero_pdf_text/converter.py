from __future__ import annotations

import contextlib
import csv
import hashlib
import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from .config import ProjectConfig
from .identity import strip_front_matter
from .indexer import load_indexed_keys
from .layout import new_run_dir, review_root
from .library import (
    IMAGES_DIRNAME,
    canonical_library_root,
    canonical_markdown_path,
    images_dir_for,
    is_canonical_eligible,
    relative_image_links,
    validate_attachment_key,
)
from ._atomic import atomic_write_text, replace_with_retry
from .artifacts import ArtifactError, current_generation_jsonl
from .checkpoint import ConversionCheckpoint, body_sha256, classify_entry
from .pages import page_map_for_body, page_map_sidecar_path, write_page_map_sidecar
from .pdf_probe import sample_drawing_density
from .timeout_candidates import (
    TimeoutCandidate,
    append_master_candidates,
    suggested_next_timeout,
    write_run_candidates,
)

try:
    import pymupdf4llm
except Exception:  # pragma: no cover - exercised only if dependency is missing
    pymupdf4llm = None

PRIMARY_EXTRACTION_TOOL = "pymupdf4llm.to_markdown"
FALLBACK_EXTRACTION_TOOL = "pymupdf.get_text"
EXTRACTION_TOOL = PRIMARY_EXTRACTION_TOOL
# Front-matter key naming the PDF library a conversion ran on; see current_extractor_version().
EXTRACTOR_VERSION_KEY = "extractor_version"
SECONDS_PER_PAGE_TIMEOUT = 4

# pymupdf4llm's layout parser walks every vector path to reconstruct structure, so
# pages dense with vector drawings (statistical plots, diagrams) cost far more than
# plain text pages. A bounded page sample keeps this pre-scan cheap (same cost class
# as math_detection's font/text sampling) while still catching density outliers.
DRAWING_SAMPLE_PAGES = 40
DRAWING_DENSITY_DIVISOR = 10.0
MAX_DRAWING_TIMEOUT_MULTIPLIER = 5.0
# Upper bound on the timeout derived from page count and drawing density. The page count is
# whatever the PDF declares, so without a bound a small file claiming 100,000 pages would hold a
# worker for days. A paper that needs longer ends as a timeout candidate, and `retry-timeout`
# passes its larger budget as `timeout_seconds`, which this bound does not limit.
MAX_PAGE_SCALED_TIMEOUT_SECONDS = 7200

SKIP_LIST_FILENAME = "timeout_skip_list.json"
# Inside a `.conversion-*` staging directory: the previous images moved aside during a staged
# replacement, and the marker saying there were none.
SWAP_BACKUP_DIRNAME = "previous-images"
SWAP_NO_PREVIOUS_IMAGES = "no-previous-images"
# Names the images directory a staged replacement swaps, relative to its staging root, so
# recovery after a hard exit puts images back where they belong in either output layout.
SWAP_TARGET_FILENAME = "images-target"
NATIVE_CRASH_EXIT_STATUS = 0xC000070A


class PrimaryExtractorTimeoutError(RuntimeError):
    """Both the primary extractor and its fallback failed, and the primary failure was a timeout.

    Distinct from a plain RuntimeError (primary crashed rather than timed out) so _convert_row can
    tell a genuine timeout-driven failure apart from a crash when deciding whether to report a
    timeout candidate.
    """


@dataclass
class ConversionResult:
    status: str
    extraction_tool: str
    zotero_parent_key: str
    zotero_attachment_key: str
    item_type: str
    title: str
    creators: str
    year: str
    doi: str
    citation_key: str
    source_path: str
    output_path: str
    page_count: str
    classification: str
    identity_status: str
    identity_rule: str
    has_math: str = "false"
    error: str = ""
    # SHA-256 of the source PDF this text was actually extracted from, hashed at conversion time.
    # Empty means "not known", which is not the same as "unchanged": a `skipped_existing` row
    # reused Markdown converted from whatever the PDF was back then, and hashing the file now
    # would record confident provenance for text that may predate it. An audit reports an empty
    # hash as unverifiable rather than treating the source as current.
    source_sha256: str = ""


def convert_sample(
    config: ProjectConfig,
    mapping_report: Path,
    *,
    limit: int = 10,
    output_dir: Path | None = None,
    workers: int | None = None,
    timeout_seconds: int = 600,
    force: bool = False,
) -> Path:
    if pymupdf4llm is None:
        raise RuntimeError("pymupdf4llm is not installed")
    if limit < 1:
        raise ValueError("limit must be at least 1")
    if not mapping_report.exists():
        raise FileNotFoundError(mapping_report)

    run_dir = output_dir or new_run_dir(config.output_root, "convert-sample")
    return _convert_verified_rows(
        mapping_report,
        run_dir,
        limit=limit,
        exist_ok=force,
        workers=workers,
        timeout_seconds=timeout_seconds,
        force=force,
        output_root=config.output_root,
    )


def convert_verified(
    config: ProjectConfig,
    mapping_report: Path,
    *,
    limit: int | None = None,
    output_dir: Path | None = None,
    resume: bool = False,
    workers: int | None = None,
    timeout_seconds: int = 600,
    force: bool = False,
    canonical: bool = True,
) -> Path:
    """Convert the mapping report's verified rows; see ``_convert_mapping_rows``.

    ``canonical=False`` keeps every row's output in the run directory, for a caller that replaces
    an indexed record and must not touch the library file the current index reads before its own
    publication succeeds. Such callers publish the validated files with the successor index
    through ``stage_and_publish(..., publish_library=True)``.
    """
    if pymupdf4llm is None:
        raise RuntimeError("pymupdf4llm is not installed")
    if limit is not None and limit < 1:
        raise ValueError("limit must be at least 1")
    if not mapping_report.exists():
        raise FileNotFoundError(mapping_report)

    run_dir = output_dir or new_run_dir(config.output_root, "convert-verified")
    return _convert_mapping_rows(
        mapping_report,
        run_dir,
        limit=limit,
        exist_ok=resume or force,
        workers=workers,
        timeout_seconds=timeout_seconds,
        force=force,
        classifications={"mapped_verified"},
        output_root=config.output_root,
        library=config if canonical else None,
    )


def convert_unverified(
    config: ProjectConfig,
    mapping_report: Path,
    *,
    limit: int | None = None,
    output_dir: Path | None = None,
    resume: bool = False,
    workers: int | None = None,
    timeout_seconds: int = 600,
    force: bool = False,
    include_possible_mismatch: bool = False,
    index_jsonl: Path | None = None,
) -> Path:
    if pymupdf4llm is None:
        raise RuntimeError("pymupdf4llm is not installed")
    if limit is not None and limit < 1:
        raise ValueError("limit must be at least 1")
    if not mapping_report.exists():
        raise FileNotFoundError(mapping_report)

    run_dir = output_dir or new_run_dir(config.output_root, "verify-unverified")
    classifications = {"mapped_unverified"}
    if include_possible_mismatch:
        classifications.add("possible_mismatch")
    resolved_index_jsonl = index_jsonl or (config.output_root / "index" / "zotero_text_index.jsonl")
    already_indexed_keys = _load_indexed_keys_fail_open(resolved_index_jsonl)
    return _convert_mapping_rows(
        mapping_report,
        run_dir,
        limit=limit,
        exist_ok=resume or force,
        workers=workers,
        timeout_seconds=timeout_seconds,
        force=force,
        classifications=classifications,
        output_root=config.output_root,
        skip_attachment_keys=already_indexed_keys,
    )


def convert_planned_rows(
    config: ProjectConfig,
    mapping_report: Path,
    run_dir: Path,
    *,
    ordinal_field: str,
    workers: int | None = None,
    timeout_seconds: int = 600,
) -> Path:
    """Convert every mapped_verified row of ``mapping_report`` into a reusable run directory.

    Each row's output number comes from its ``ordinal_field`` column rather than its position,
    so successive invocations over different subsets of one plan share a run directory without
    colliding, and an interrupted invocation resumes from the directory's checkpoint. Existing
    Markdown is only ever reused through a validated checkpoint entry; without one the row stays
    ``skipped_existing`` with unknown provenance.
    """
    if pymupdf4llm is None:
        raise RuntimeError("pymupdf4llm is not installed")
    if not mapping_report.exists():
        raise FileNotFoundError(mapping_report)
    return _convert_mapping_rows(
        mapping_report,
        run_dir,
        limit=None,
        exist_ok=True,
        workers=workers,
        timeout_seconds=timeout_seconds,
        force=False,
        classifications={"mapped_verified"},
        output_root=config.output_root,
        ordinal_field=ordinal_field,
    )


def _convert_verified_rows(
    mapping_report: Path,
    run_dir: Path,
    *,
    limit: int | None,
    exist_ok: bool,
    workers: int | None,
    timeout_seconds: int,
    force: bool,
    output_root: Path,
) -> Path:
    return _convert_mapping_rows(
        mapping_report,
        run_dir,
        limit=limit,
        exist_ok=exist_ok,
        workers=workers,
        timeout_seconds=timeout_seconds,
        force=force,
        classifications={"mapped_verified"},
        output_root=output_root,
    )


def _convert_mapping_rows(
    mapping_report: Path,
    run_dir: Path,
    *,
    limit: int | None,
    exist_ok: bool,
    workers: int | None,
    timeout_seconds: int,
    force: bool,
    classifications: set[str],
    output_root: Path,
    skip_attachment_keys: frozenset[str] = frozenset(),
    ordinal_field: str | None = None,
    library: ProjectConfig | None = None,
) -> Path:
    """Convert the selected rows of ``mapping_report``, recording the run in ``run_dir``.

    With ``library``, every canonical-eligible row writes its Markdown and images straight to the
    canonical library (``library/<key>/<key>.md``, ``library/<key>/images/``) and the run
    directory keeps only the manifest, checkpoint and summary. Nothing is copied or moved there
    later, so a whole-library conversion writes each file once. Rows that are not eligible, and
    every row without ``library``, keep their numbered output inside ``run_dir``.
    """
    if workers is None:
        workers = default_worker_count()
    if workers < 1:
        raise ValueError("workers must be at least 1")
    if timeout_seconds < 1:
        raise ValueError("timeout_seconds must be at least 1")
    markdown_dir = run_dir / "markdown"
    # The run directory itself, not its markdown/ folder: a run writing to the library leaves no
    # markdown/ behind, and reusing its directory without --resume would overwrite its manifest.
    if not exist_ok and run_dir.is_dir() and any(run_dir.iterdir()):
        raise FileExistsError(f"{run_dir} already holds a conversion run; pass --resume to continue it.")
    run_dir.mkdir(parents=True, exist_ok=True)
    images_root = run_dir / "images"
    skip_keys = _load_persisted_skip_keys(output_root)

    rows = _selected_rows(mapping_report, limit, classifications, skip_attachment_keys=skip_attachment_keys)
    if ordinal_field is None:
        indexed_rows = list(enumerate(rows, start=1))
    else:
        # A caller that converts changing subsets of one stable plan into the same run directory
        # numbers each row by its plan position, so a row keeps its output path -- and therefore
        # its checkpoint entry -- whichever subset it is converted in.
        indexed_rows = [(int(row[ordinal_field]), row) for row in rows]
        if len({index for index, _row in indexed_rows}) != len(indexed_rows):
            raise ValueError(f"Duplicate {ordinal_field} values in {mapping_report}")
    # Loaded before any row runs: entries from an interrupted earlier invocation of this run
    # directory let completed rows be reused with their extraction-time provenance.
    checkpoint = ConversionCheckpoint(run_dir)
    progress = _Progress(len(indexed_rows), checkpoint)
    targets = _output_targets(indexed_rows, markdown_dir, images_root, library)
    for target in targets.values():
        if target is not None:
            target[0].parent.mkdir(parents=True, exist_ok=True)
    for staging_root in {target[1] for target in targets.values() if target is not None}:
        _recover_interrupted_swaps(staging_root)
    indexed = _indexed_library_records(output_root, targets) if library is not None else {}

    def convert(item: tuple[int, dict[str, str]]) -> tuple[ConversionResult, TimeoutCandidate | None]:
        row_number, row = item
        target = targets[row_number]
        if target is None:
            outcome: tuple[ConversionResult, TimeoutCandidate | None] = (
                _result(
                    row,
                    Path(),
                    "error",
                    "Another row in this mapping report has the same attachment key; both would "
                    "write the same library file, so neither was converted. Resolve the duplicate "
                    "mapping and re-run.",
                ),
                None,
            )
        else:
            outcome = _convert_row(
                row, target[0], target[1], timeout_seconds,
                force=force, skip_keys=skip_keys, checkpoint=checkpoint,
                reuse_unrecorded=target[2], indexed_record=indexed.get(row.get("zotero_attachment_key", "")),
            )
        progress.report(outcome[0])
        return outcome

    if workers == 1:
        row_outcomes = [convert(item) for item in indexed_rows]
    else:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            row_outcomes = list(executor.map(convert, indexed_rows))
    retry_workers = min(2, workers - 1)
    retry_indexes = [
        index for index, (result, _) in enumerate(row_outcomes)
        if retry_workers > 0 and _has_native_crash(result.error)
    ]
    retry_counts: Counter[str] = Counter()
    if retry_indexes:
        retry_progress = _Progress(len(retry_indexes), checkpoint, label="native crash retry")

        def retry(index: int) -> tuple[ConversionResult, TimeoutCandidate | None]:
            row_number, row = indexed_rows[index]
            target = targets[row_number]
            assert target is not None  # a duplicate-key row errors without a native crash
            outcome = _convert_row(
                row, target[0], target[1], timeout_seconds,
                force=True, skip_keys=skip_keys, retry=True, checkpoint=checkpoint,
            )
            retry_progress.report(outcome[0])
            return outcome

        with ThreadPoolExecutor(max_workers=retry_workers) as executor:
            retried = list(executor.map(retry, retry_indexes))
        for index, retry_outcome in zip(retry_indexes, retried):
            initial_result, initial_candidate = row_outcomes[index]
            retry_result, retry_candidate = retry_outcome
            if retry_result.status == "converted" and retry_result.extraction_tool == PRIMARY_EXTRACTION_TOOL:
                retry_counts["recovered"] += 1
                row_outcomes[index] = retry_result, retry_candidate
            elif retry_result.status == "converted":
                retry_counts["fallback_only"] += 1
                if initial_result.status == "error":
                    row_outcomes[index] = retry_result, retry_candidate
            else:
                retry_counts["fallback_only" if initial_result.status == "converted" else "still_failed"] += 1
            if row_outcomes[index][0] is initial_result:
                initial_result.error += "; native crash retry: " + _retry_diagnostic(retry_result)
                if initial_result.status == "converted":
                    # Keep the checkpoint's copy of this row identical to the manifest row, so a
                    # resumed run reconstructs the same manifest.
                    kept = initial_result
                    _checkpoint_best_effort(
                        lambda: checkpoint.amend_result(Path(kept.output_path), asdict(kept))
                    )
    results = [result for result, _candidate in row_outcomes]
    candidates = [candidate for _result, candidate in row_outcomes if candidate is not None]
    _write_manifest(run_dir / "manifest.csv", results)
    _write_jsonl(run_dir / "manifest.jsonl", results)
    _write_summary(
        run_dir / "summary.md", mapping_report, results, workers, timeout_seconds,
        force, classifications, len(retry_indexes), retry_workers, retry_counts,
        reused=_count_reused(results, checkpoint),
    )
    write_run_candidates(run_dir, candidates)
    append_master_candidates(review_root(output_root) / "timeout_candidates.jsonl", candidates)
    return run_dir


class _Progress:
    """One concise stderr line per finished row, so a long run shows it is advancing."""

    def __init__(self, total: int, checkpoint: ConversionCheckpoint, *, label: str = "") -> None:
        self.total = total
        self.checkpoint = checkpoint
        self.prefix = f"{label} " if label else ""
        self.done = 0
        self._lock = threading.Lock()

    def report(self, result: ConversionResult) -> None:
        status = result.status
        if result.status == "converted":
            source_modified = _reuse_state(result, self.checkpoint)
            if source_modified is not None:
                status = "reused from checkpoint" + (" (source PDF modified since extraction)" if source_modified else "")
            status += f" [{result.extraction_tool}]"
        elif result.status == "skipped_existing":
            status = "skipped_existing (source provenance unknown)"
        with self._lock:
            self.done += 1
            line = f"{self.prefix}[{self.done}/{self.total}] {result.zotero_attachment_key or '-'}: {status}"
            print(line, file=sys.stderr, flush=True)


def _reuse_state(result: ConversionResult, checkpoint: ConversionCheckpoint) -> bool | None:
    """None if the row was not reused from the checkpoint, else whether its source was modified."""
    if not result.output_path:
        return None
    return checkpoint.reused.get(checkpoint.relative(Path(result.output_path)))


def _count_reused(results: list[ConversionResult], checkpoint: ConversionCheckpoint) -> Counter[str]:
    counts: Counter[str] = Counter()
    for result in results:
        source_modified = _reuse_state(result, checkpoint) if result.status == "converted" else None
        if source_modified is not None:
            counts["reused"] += 1
            counts["source_modified"] += int(source_modified)
    return counts


def _checkpoint_best_effort(write: Callable[[], object]) -> None:
    """Run a checkpoint write; a failure costs resumability, never the conversion itself.

    The Markdown is already published and the manifest still records the row, so turning a
    failed ledger append into a row error would discard a good conversion.
    """
    try:
        write()
    except OSError as exc:
        print(f"warning: could not update conversion checkpoint: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)


def default_worker_count() -> int:
    workers = max(1, (os.cpu_count() or 1) - 4)
    # PDF extraction runs in separate native-code processes. On Windows, high
    # concurrency has produced STATUS_THREADPOOL_HANDLE_EXCEPTION child crashes;
    # keep the automatic setting conservative while allowing explicit overrides.
    return min(workers, 2) if sys.platform == "win32" else workers


def _has_native_crash(error: str) -> bool:
    return f"NativeExtractorCrash: exit status {NATIVE_CRASH_EXIT_STATUS}" in error


def _retry_diagnostic(result: ConversionResult) -> str:
    if result.status == "converted":
        return "fallback only"
    if _has_native_crash(result.error):
        return f"native exit status {NATIVE_CRASH_EXIT_STATUS}"
    if "timed out" in result.error.lower() or "TimeoutExpired" in result.error:
        return "timeout"
    return "extractor error"


def _verified_rows(mapping_report: Path, limit: int | None) -> list[dict[str, str]]:
    return _selected_rows(mapping_report, limit, {"mapped_verified"})


def _selected_rows(
    mapping_report: Path,
    limit: int | None,
    classifications: set[str],
    *,
    skip_attachment_keys: frozenset[str] = frozenset(),
) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    with mapping_report.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            if row.get("classification") not in classifications:
                continue
            if not row.get("source_path"):
                continue
            attachment_key = row.get("zotero_attachment_key")
            if attachment_key and attachment_key in skip_attachment_keys:
                continue
            rows.append(row)
            if limit is not None and len(rows) >= limit:
                break
    return rows


def _output_targets(
    indexed_rows: list[tuple[int, dict[str, str]]],
    markdown_dir: Path,
    images_root: Path,
    library: ProjectConfig | None,
) -> dict[int, tuple[Path, Path, bool] | None]:
    """Per row number: its Markdown path, the root its image replacements are staged under, and
    whether unrecorded Markdown already at that path may be reused as ``skipped_existing``.

    Canonical rows never reuse unrecorded Markdown: the library file is shared by every run, so
    without an entry in this run's checkpoint nothing says which extraction wrote it, and it is
    re-extracted instead (the old file stays until the new one is complete). With ``library``, a
    row whose attachment key another selected row shares maps to None, whether or not either row
    is eligible: one of them would take the library file and the pair would then collide in the
    index.
    """
    canonical_keys = {number: _canonical_key(row, library) for number, row in indexed_rows}
    key_counts = Counter(row.get("zotero_attachment_key", "") for _number, row in indexed_rows)
    targets: dict[int, tuple[Path, Path, bool] | None] = {}
    for number, row in indexed_rows:
        key = canonical_keys[number]
        raw_key = row.get("zotero_attachment_key", "")
        if library is not None and raw_key and key_counts[raw_key] > 1:
            targets[number] = None
        elif library is not None and key:
            targets[number] = (canonical_markdown_path(library, key), canonical_library_root(library), False)
        else:
            targets[number] = (markdown_dir / f"{number:04d}_{_output_stem(row)}.md", images_root, True)
    return targets


def _canonical_key(row: dict[str, str], library: ProjectConfig | None) -> str:
    """The row's attachment key if it publishes to the canonical library, else ""."""
    if library is None or not is_canonical_eligible(row):
        return ""
    try:
        return validate_attachment_key(row.get("zotero_attachment_key", ""))
    except ValueError:
        return ""


def _convert_row(
    row: dict[str, str],
    output_path: Path,
    staging_root: Path,
    timeout_seconds: int,
    *,
    force: bool,
    skip_keys: frozenset[str] = frozenset(),
    retry: bool = False,
    checkpoint: ConversionCheckpoint | None = None,
    reuse_unrecorded: bool = True,
    indexed_record: dict[str, object] | None = None,
) -> tuple[ConversionResult, TimeoutCandidate | None]:
    source_path = Path(row["source_path"])
    raw_output_path = output_path.with_name(f"{output_path.stem}.raw.tmp")
    images_dir = images_dir_for(output_path)
    staged_images_root: Path | None = None
    extraction_images_dir = images_dir
    math_sidecar_path = raw_output_path.with_suffix(".math.json")
    pages_sidecar_path = raw_output_path.with_suffix(".pages.json")
    # Raised to the page- and density-scaled budget just before extraction, so rows that end
    # as skipped or reused never run the density probe. Sampled once: a timeout candidate
    # records the same value, and a PDF that hangs the probe costs one probe timeout, not two.
    density = 0.0
    effective_timeout = timeout_seconds
    source_sha256_before = ""
    # Set once this row has cleared a fresh images_dir for its own extraction: from then on the
    # directory holds only this attempt's images, and they are removed unless the row publishes
    # primary-extractor Markdown that references them.
    owns_images = False
    keep_images = False
    published = False
    try:
        if output_path.exists() and not force and checkpoint is not None:
            resumed, foreign = _resume_from_checkpoint(row, output_path, checkpoint)
            if resumed is not None:
                return resumed, None
            # A checkpoint entry for this output path that names another attachment or source
            # proves the existing Markdown is not this row's text. Reusing it would publish
            # another document's text under this key, so re-extract it (the old file is kept
            # until the new extraction succeeds) instead of treating it as skipped_existing.
            force = foreign
        if output_path.exists() and not force and not reuse_unrecorded:
            reused = _reuse_indexed(row, output_path, indexed_record, checkpoint)
            if reused is not None:
                return reused, None
            force = True
        if output_path.exists() and not force:
            extraction_tool = _existing_extraction_tool(output_path)
            has_math = _existing_has_math(output_path)
            body = _existing_markdown_body(output_path)
            atomic_write_text(
                output_path,
                _with_front_matter(
                    row, body, extraction_tool, has_math=has_math,
                    extractor_version=_existing_front_matter_value(output_path, EXTRACTOR_VERSION_KEY),
                ),
            )
            return (
                _result(
                    row,
                    output_path,
                    "skipped_existing",
                    extraction_tool=extraction_tool,
                    has_math=has_math,
                ),
                None,
            )
        if force and output_path.exists():
            staging_root.mkdir(parents=True, exist_ok=True)
            staged_images_root = Path(tempfile.mkdtemp(prefix=".conversion-", dir=staging_root))
            atomic_write_text(staged_images_root / SWAP_TARGET_FILENAME, images_dir.relative_to(staging_root).as_posix())
            extraction_images_dir = staged_images_root / output_path.stem
        else:
            # No Markdown exists at output_path, so nothing references images_dir; anything in
            # it is left over from an interrupted attempt and must not mix with this one.
            shutil.rmtree(images_dir, ignore_errors=True)
            owns_images = True
        skip_primary = row.get("zotero_attachment_key") in skip_keys
        density = _sample_drawing_density(source_path)
        effective_timeout = _effective_timeout(row, timeout_seconds, density)
        # Hash before and after extraction, not only after. The extractor reads the PDF at
        # `source_path` over a long window; if the file is replaced while it runs, hashing only
        # afterwards pairs PDF A's text with PDF B's hash. That is worse than no provenance,
        # because `source_changed` then reads as clean and no audit can ever surface the drift.
        # This detects the race rather than preventing it -- a replace-and-restore inside the
        # window still slips through -- but it narrows "silently wrong forever" to a
        # pathological write pattern.
        source_sha256_before = _source_sha256(source_path)
        extraction_tool, fallback_note, primary_timed_out = _extract_markdown(
            source_path, raw_output_path, extraction_images_dir, effective_timeout, skip_primary=skip_primary
        )
        source_sha256 = _source_sha256(source_path)
        source_stat = _stat_or_none(source_path)
        if source_sha256 != source_sha256_before:
            # Return before writing output_path. An error row is retried; a written Markdown
            # file is accepted, so publishing text whose source is unknown is the worse failure.
            # The enclosing `finally` removes the raw and sidecar temporaries either way.
            return (
                _result(
                    row,
                    output_path,
                    "error",
                    f"The source PDF changed while {extraction_tool} was extracting it; "
                    "no Markdown was written. Re-run the conversion for this attachment.",
                ),
                None,
            )
        if output_path.exists() and (_has_native_crash(fallback_note) or (retry and fallback_note)):
            # A native primary crash must not replace an already usable conversion
            # with fallback text while the lower-concurrency retry is pending.
            return _result(row, output_path, "error", fallback_note + "; existing Markdown retained"), None
        raw_markdown = raw_output_path.read_text(encoding="utf-8")
        page_texts = _read_page_texts(pages_sidecar_path, raw_markdown)
        if extraction_tool == PRIMARY_EXTRACTION_TOOL:
            # Per page, so the page boundaries survive the rewrite; no image link spans two pages.
            page_texts = [(page, relative_image_links(text, output_path)) for page, text in page_texts]
            markdown = relative_image_links(raw_markdown, output_path)
        else:
            markdown = raw_markdown
        has_math = _read_math_sidecar(math_sidecar_path)
        if staged_images_root is not None:
            staged_markdown = staged_images_root / output_path.name
            staged_markdown.write_text(
                _with_front_matter(
                    row, markdown, extraction_tool, has_math=has_math, extractor_version=current_extractor_version()
                ),
                encoding="utf-8",
                newline="\n",
            )
            backup_images = staged_images_root / SWAP_BACKUP_DIRNAME
            if not images_dir.exists():
                # Tells recovery after a hard exit that images_dir held nothing of the old
                # Markdown's, so whatever it holds then belongs to this attempt.
                (staged_images_root / SWAP_NO_PREVIOUS_IMAGES).touch()
            try:
                if images_dir.exists():
                    replace_with_retry(images_dir, backup_images)
                if extraction_tool == PRIMARY_EXTRACTION_TOOL and extraction_images_dir.exists():
                    replace_with_retry(extraction_images_dir, images_dir)
                replace_with_retry(staged_markdown, output_path)
                published = True
            except BaseException as exc:
                # BaseException: an interrupt between the moves must put the old images back
                # too, not only an error.
                try:
                    _undo_image_swap(staged_images_root, images_dir)
                except OSError:
                    raise RuntimeError(
                        f"{type(exc).__name__}: {exc}; the previous images could not be restored "
                        f"and were kept at {backup_images}"
                    ) from exc
                raise
        else:
            atomic_write_text(
                output_path,
                _with_front_matter(
                    row, markdown, extraction_tool, has_math=has_math, extractor_version=current_extractor_version()
                ),
            )
        _publish_page_map(output_path, page_texts)
        keep_images = extraction_tool == PRIMARY_EXTRACTION_TOOL
        result = _result(
            row,
            output_path,
            "converted",
            extraction_tool=extraction_tool,
            has_math=has_math,
            error=fallback_note,
            source_sha256=source_sha256,
        )
        if checkpoint is not None and source_sha256:
            # Recorded only now, after the Markdown was published atomically, so an entry never
            # certifies a partially written file.
            ledger = checkpoint
            _checkpoint_best_effort(
                lambda: _record_completion(ledger, output_path, result, source_stat, source_sha256)
            )
        candidate = (
            _build_timeout_candidate(
                row, density, effective_timeout, "fallback_used", "converted", source_sha256_before
            )
            if primary_timed_out
            else None
        )
        return result, candidate
    except PrimaryExtractorTimeoutError as exc:
        result = _result(row, output_path, "error", str(exc))
        candidate = _build_timeout_candidate(
            row, density, effective_timeout, "fallback_failed", "error", source_sha256_before
        )
        return result, candidate
    except subprocess.TimeoutExpired:
        return _result(row, output_path, "error", f"TimeoutExpired: exceeded {effective_timeout} seconds"), None
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or "").strip()
        message = stderr[-1000:] if stderr else f"exit status {exc.returncode}"
        return _result(row, output_path, "error", f"CalledProcessError: {message}"), None
    except Exception as exc:
        return _result(row, output_path, "error", f"{type(exc).__name__}: {exc}"), None
    finally:
        raw_output_path.unlink(missing_ok=True)
        math_sidecar_path.unlink(missing_ok=True)
        pages_sidecar_path.unlink(missing_ok=True)
        # A staging directory still holding the previous images is kept unless the new Markdown
        # was published: they are the only copy the old Markdown can still reference.
        if staged_images_root is not None and (published or not (staged_images_root / SWAP_BACKUP_DIRNAME).exists()):
            shutil.rmtree(staged_images_root, ignore_errors=True)
        if owns_images and not keep_images:
            shutil.rmtree(images_dir, ignore_errors=True)


def _resume_from_checkpoint(
    row: dict[str, str], output_path: Path, checkpoint: ConversionCheckpoint
) -> tuple[ConversionResult | None, bool]:
    """Reuse a checkpointed completion for existing Markdown, or say why it cannot be reused.

    Returns ``(result, False)`` when the entry is validated and reused, or an ``error`` result when
    the Markdown was edited after being recorded for another attachment or source (a conflict
    only ``--force`` may resolve); ``(None, True)`` when the entry proves the unmodified Markdown
    belongs to another attachment or source; and ``(None, False)`` when there is no usable entry
    (the caller keeps the provenance-unknown ``skipped_existing`` path).

    The reused row carries the source hash recorded at extraction time. Today's PDF is only
    hashed to compare against that recorded hash (when the source path differs), never to supply
    a hash for text that was extracted earlier.
    """
    entry = checkpoint.lookup(output_path)
    if entry is None:
        return None, False
    row_source = row.get("source_path", "")
    current_source_hash = _source_sha256(Path(row_source)) if entry.source_path != row_source else None
    body = _existing_markdown_body(output_path)
    verdict = classify_entry(
        entry,
        attachment_key=row.get("zotero_attachment_key", ""),
        source_path=row_source,
        output_sha256=_source_sha256(output_path),
        current_source_sha256=current_source_hash,
        body_sha256=body_sha256(body),
    )
    if verdict == "conflict":
        # Re-extracting would overwrite someone's edits; reusing would publish text that is
        # neither this row's nor the recorded one. Keep the file and fail the row visibly.
        return (
            _result(
                row,
                output_path,
                "error",
                "checkpoint conflict: existing Markdown was modified after it was recorded and its "
                "checkpoint names another attachment/source; the file was kept unchanged. Rerun "
                "with --force to replace it.",
            ),
            False,
        )
    if verdict == "foreign":
        return None, True
    if verdict != "reuse":
        return None, False
    extraction_tool = entry.result.get("extraction_tool") or EXTRACTION_TOOL
    has_math = entry.result.get("has_math", "false") == "true"
    refreshed = _with_front_matter(
        row, body, extraction_tool, has_math=has_math,
        extractor_version=_existing_front_matter_value(output_path, EXTRACTOR_VERSION_KEY),
    )
    if output_path.read_bytes() != refreshed.encode("utf-8"):
        # Metadata-only refresh (e.g. an updated citation key); the body, and therefore the
        # extraction-time provenance, is unchanged.
        atomic_write_text(output_path, refreshed)
    result = _result(
        row,
        output_path,
        "converted",
        error=entry.result.get("error", ""),
        extraction_tool=extraction_tool,
        has_math=has_math,
        source_sha256=entry.source_sha256,
    )
    output_sha256 = _source_sha256(output_path)
    current_body_sha256 = body_sha256(_existing_markdown_body(output_path))
    if (
        output_sha256 != entry.output_sha256
        or current_body_sha256 != entry.body_sha256
        or asdict(result) != entry.result
    ):
        _checkpoint_best_effort(
            lambda: checkpoint.record(
                output_path,
                result=asdict(result),
                source_size=entry.source_size,
                source_mtime_ns=entry.source_mtime_ns,
                source_sha256=entry.source_sha256,
                output_sha256=output_sha256,
                body_sha256=current_body_sha256,
            )
        )
    source_modified = (
        entry.source_path == row_source
        and entry.source_size is not None
        and _stat_or_none(Path(row_source)) != (entry.source_size, entry.source_mtime_ns)
    )
    checkpoint.mark_reused(output_path, source_modified=source_modified)
    return result, False


def _undo_image_swap(staging: Path, images_dir: Path) -> None:
    """Return ``images_dir`` to its state before a staged replacement began.

    Decided from what is on disk, so it is correct wherever the swap stopped: moved-aside previous
    images go back in place of anything this attempt moved there; with none moved aside, the
    directory is this attempt's only if it held nothing before (the marker says so), and is
    otherwise still the untouched original.
    """
    backup = staging / SWAP_BACKUP_DIRNAME
    if backup.exists():
        if images_dir.exists():
            shutil.rmtree(images_dir)
        replace_with_retry(backup, images_dir)
    elif (staging / SWAP_NO_PREVIOUS_IMAGES).exists() and images_dir.exists():
        shutil.rmtree(images_dir)


def _recover_interrupted_swaps(staging_root: Path) -> None:
    """Finish what a hard exit left of staged replacements under ``staging_root``.

    A staging directory that still holds its staged Markdown never published it, so the old
    Markdown is current and gets its images back. One without staged Markdown either published
    (the moved-aside images are obsolete) or stopped before touching the images; either way
    only the staging directory itself is left to remove. Best effort: a staging directory that
    cannot be recovered is kept and reported, never deleted.
    """
    for staging in sorted(staging_root.glob(".conversion-*")):
        if not staging.is_dir():
            continue
        try:
            staged_markdown = [path for path in staging.glob("*.md") if path.is_file()]
            if len(staged_markdown) == 1:
                _undo_image_swap(staging, _swap_target(staging, staging_root, staged_markdown[0].stem))
            elif staged_markdown:
                raise OSError("more than one staged Markdown file")
            shutil.rmtree(staging)
        except OSError as exc:
            print(
                f"warning: could not recover interrupted replacement in {staging}: {type(exc).__name__}: {exc}",
                file=sys.stderr,
                flush=True,
            )


def _swap_target(staging: Path, staging_root: Path, stem: str) -> Path:
    """The images directory a staged replacement swaps, or OSError when it cannot be trusted.

    Recovery deletes and replaces this directory, so it must sit strictly inside `staging_root` in
    one of the two layouts: `library/<key>/images` or `<run>/images/<stem>`. A staging directory without a target file predates it and only ever existed
    in the run layout (`<run>/images/<stem>`); under the library such a guess would name a whole
    paper folder, so it is refused and the staging directory is kept.
    """
    target_file = staging / SWAP_TARGET_FILENAME
    if target_file.is_file():
        relative = target_file.read_text(encoding="utf-8").strip()
        candidate = staging_root / relative
        root = staging_root.resolve()
        resolved = candidate.resolve()
        if staging_root.name == IMAGES_DIRNAME:
            layout_ok = candidate.parent == staging_root  # <run>/images/<stem>
        else:
            layout_ok = candidate.name == IMAGES_DIRNAME and candidate.parent.parent == staging_root  # library/<key>/images
        if relative and layout_ok and resolved != root and resolved.is_relative_to(root):
            return candidate
        raise OSError(f"untrusted swap target {relative!r}")
    if staging_root.name == IMAGES_DIRNAME:
        return staging_root / stem
    raise OSError("no swap target recorded")


def _indexed_library_records(
    output_root: Path, targets: dict[int, tuple[Path, Path, bool] | None]
) -> dict[str, dict[str, object]]:
    """Current-generation records of the attachments whose library Markdown already exists.

    Read only when some canonical target is already on disk, since the JSONL carries every
    record's full text. An unreadable index means nothing can be reused, never a failed run.
    """
    existing = {
        target[0].stem for target in targets.values() if target is not None and not target[2] and target[0].exists()
    }
    if not existing:
        return {}
    records: dict[str, dict[str, object]] = {}
    try:
        jsonl = current_generation_jsonl(output_root / "index")
        if jsonl is None:
            return {}
        with jsonl.open("r", encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                record = json.loads(line)
                key = record.get("zotero_attachment_key") if isinstance(record, dict) else None
                if isinstance(key, str) and key in existing:
                    records[key] = record
    except (OSError, ValueError, ArtifactError):
        return {}
    return records


def _reuse_indexed(
    row: dict[str, str],
    output_path: Path,
    record: dict[str, object] | None,
    checkpoint: ConversionCheckpoint | None,
) -> ConversionResult | None:
    """Reuse library Markdown the published index already holds, or None to re-extract it.

    Reused only when the current generation's record for this attachment names this very file,
    the file is byte-identical to what was indexed, and the source PDF still has the hash the
    record was extracted from. The file is left untouched (its front matter is not refreshed),
    so the index and the library stay in step and the previous generation still describes it.
    """
    if record is None:
        return None
    source_sha256 = str(record.get("source_sha256") or "")
    indexed_path = os.path.normcase(os.path.abspath(str(record.get("markdown_path") or "")))
    if (
        not source_sha256
        or indexed_path != os.path.normcase(os.path.abspath(output_path))
        or str(record.get("source_path") or "") != row.get("source_path", "")
        or _source_sha256(output_path) != record.get("markdown_sha256")
        or _source_sha256(Path(row["source_path"])) != source_sha256
    ):
        return None
    result = _result(
        row,
        output_path,
        "converted",
        extraction_tool=str(record.get("extraction_tool") or EXTRACTION_TOOL),
        has_math=bool(record.get("has_math")),
        source_sha256=source_sha256,
    )
    if checkpoint is not None:
        source_stat = _stat_or_none(Path(row["source_path"]))
        ledger = checkpoint
        _checkpoint_best_effort(lambda: _record_completion(ledger, output_path, result, source_stat, source_sha256))
        checkpoint.mark_reused(output_path, source_modified=False)
    return result


def _record_completion(
    checkpoint: ConversionCheckpoint,
    output_path: Path,
    result: ConversionResult,
    source_stat: tuple[int, int] | None,
    source_sha256: str,
) -> None:
    output_sha256 = _source_sha256(output_path)
    if not output_sha256:
        return
    checkpoint.record(
        output_path,
        result=asdict(result),
        source_size=source_stat[0] if source_stat else None,
        source_mtime_ns=source_stat[1] if source_stat else None,
        source_sha256=source_sha256,
        output_sha256=output_sha256,
        body_sha256=body_sha256(_existing_markdown_body(output_path)),
    )


def _stat_or_none(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return stat.st_size, stat.st_mtime_ns


def _build_timeout_candidate(
    row: dict[str, str],
    density: float,
    effective_timeout: int,
    fallback_outcome: str,
    conversion_status: str,
    source_sha256: str = "",
) -> TimeoutCandidate:
    return TimeoutCandidate(
        zotero_parent_key=row.get("zotero_parent_key", ""),
        zotero_attachment_key=row.get("zotero_attachment_key", ""),
        item_type=row.get("item_type", ""),
        title=row.get("title", ""),
        creators=row.get("creators", ""),
        year=row.get("year", ""),
        doi=row.get("doi", ""),
        citation_key=row.get("citation_key", ""),
        source_path=row.get("source_path", ""),
        page_count=row.get("page_count", ""),
        classification=row.get("classification", ""),
        identity_status=row.get("identity_status", ""),
        identity_rule=row.get("identity_rule", ""),
        safe_folder_id=row.get("safe_folder_id", ""),
        drawing_density=density,
        attempted_timeout_seconds=effective_timeout,
        suggested_next_timeout_seconds=suggested_next_timeout(effective_timeout),
        fallback_outcome=fallback_outcome,
        conversion_status=conversion_status,
        detected_at=datetime.now().isoformat(timespec="seconds"),
        source_sha256=source_sha256,
    )


def _effective_timeout(row: dict[str, str], timeout_seconds: int, density: float) -> int:
    try:
        page_count = int(row.get("page_count") or 0)
    except ValueError:
        page_count = 0
    multiplier = 1.0 + min(density / DRAWING_DENSITY_DIVISOR, MAX_DRAWING_TIMEOUT_MULTIPLIER - 1.0)
    seconds_per_page = SECONDS_PER_PAGE_TIMEOUT * multiplier
    page_scaled = min(int(page_count * seconds_per_page), MAX_PAGE_SCALED_TIMEOUT_SECONDS)
    return max(timeout_seconds, page_scaled)


def _sample_drawing_density(source_path: Path) -> float:
    """Average vector-drawing count per page, from a bounded page sample.

    A best-effort signal like math_detection's font/text sampling: any failure (unreadable
    PDF, probe crash or timeout) must not block conversion, so it just falls back to 0 density,
    i.e. the plain page-count timeout. The sample runs in the probe worker process, never in
    this one (#242, S3).
    """
    try:
        return sample_drawing_density(source_path, sample_pages=DRAWING_SAMPLE_PAGES)
    except Exception:
        return 0.0


def _load_persisted_skip_keys(output_root: Path) -> frozenset[str]:
    """Attachment keys that skip straight to the fallback extractor, per timeout_skip_list.json.

    Replaces a prior hardcoded frozenset: a document confirmed to exceed even the
    drawing-density-scaled timeout gets added here (see `docs/data-dictionary.md`) instead of
    requiring a source change. Best-effort like the drawing-density scan: a missing or corrupt
    file just means no skip entries, not a conversion failure.
    """
    skip_list_path = review_root(output_root) / SKIP_LIST_FILENAME
    try:
        data = json.loads(skip_list_path.read_text(encoding="utf-8"))
        return frozenset(data.get("entries", {}).keys())
    except (OSError, ValueError):
        return frozenset()


def _load_indexed_keys_fail_open(jsonl_path: Path) -> frozenset[str]:
    """Attachment keys already present in the sidecar full-text index (zotero_text_index.jsonl).

    An attachment reaches the index either as an original `mapped_verified` conversion or via a
    later `apply-verification` promotion; either way it is already resolved, so `verify-unverified`
    should not reconvert or rescore it again on a future run. Fail-open like
    `_load_persisted_skip_keys`: a missing or corrupt index just means nothing is skipped.
    """
    try:
        return frozenset(load_indexed_keys(jsonl_path))
    except (OSError, ValueError):
        return frozenset()


def _read_math_sidecar(sidecar_path: Path) -> bool:
    try:
        data = json.loads(sidecar_path.read_text(encoding="utf-8"))
        return bool(data.get("has_math", False))
    except (OSError, ValueError):
        return False


def _read_page_texts(sidecar_path: Path, raw_markdown: str) -> list[tuple[int, str]]:
    """Split the extractor's raw output into its pages using the per-page lengths it recorded.

    Returns [] when the lengths are missing or do not add up to the output, which publishes the
    Markdown without a page map rather than with a wrong one.
    """
    try:
        lengths = json.loads(sidecar_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(lengths, list):
        return []
    pages: list[tuple[int, str]] = []
    offset = 0
    for entry in lengths:
        if not (isinstance(entry, list) and len(entry) == 2 and all(type(v) is int and v >= 0 for v in entry)):
            return []
        page, length = entry
        pages.append((page, raw_markdown[offset : offset + length]))
        offset += length
    return pages if offset == len(raw_markdown) else []


def _publish_page_map(output_path: Path, page_texts: list[tuple[int, str]]) -> None:
    """Record the page map of the Markdown just published at output_path, or remove a stale one.

    The map addresses the stored body exactly as the indexer reads it back, so it is computed
    from the published file rather than from the extractor output it came from.
    """
    # The Markdown is already published, so a failure here costs only the page map, never the row.
    try:
        body = strip_front_matter(output_path.read_text(encoding="utf-8"))
        page_map = page_map_for_body(page_texts, body) if page_texts else None
        if page_map is not None:
            write_page_map_sidecar(output_path, body, page_map)
            return
    except OSError:
        pass
    with contextlib.suppress(OSError):
        page_map_sidecar_path(output_path).unlink(missing_ok=True)


def _extract_markdown(
    source_path: Path, raw_output_path: Path, images_dir: Path, timeout_seconds: int, *, skip_primary: bool = False
) -> tuple[str, str, bool]:
    primary_timed_out = False
    if skip_primary:
        primary_error = "primary extractor skipped: known to exceed the drawing-density timeout cap"
    else:
        try:
            _run_extractor(source_path, raw_output_path, PRIMARY_EXTRACTION_TOOL, timeout_seconds, image_dir=images_dir)
            return PRIMARY_EXTRACTION_TOOL, "", False
        except subprocess.TimeoutExpired:
            primary_error = f"TimeoutExpired: exceeded {timeout_seconds} seconds"
            primary_timed_out = True
        except subprocess.CalledProcessError as exc:
            primary_error = f"CalledProcessError: {_stderr_tail(exc)}"

    raw_output_path.unlink(missing_ok=True)
    try:
        _run_extractor(source_path, raw_output_path, FALLBACK_EXTRACTION_TOOL, timeout_seconds)
        return (
            FALLBACK_EXTRACTION_TOOL,
            f"Primary extractor failed; fallback used. Primary error: {primary_error}",
            primary_timed_out,
        )
    except subprocess.TimeoutExpired:
        message = f"Primary extractor failed ({primary_error}); fallback timed out after {timeout_seconds} seconds"
        if primary_timed_out:
            raise PrimaryExtractorTimeoutError(message)
        raise RuntimeError(message)
    except subprocess.CalledProcessError as exc:
        message = f"Primary extractor failed ({primary_error}); fallback failed: {_stderr_tail(exc)}"
        if primary_timed_out:
            raise PrimaryExtractorTimeoutError(message)
        raise RuntimeError(message)


def _run_extractor(
    source_path: Path,
    raw_output_path: Path,
    extraction_tool: str,
    timeout_seconds: int,
    *,
    image_dir: Path | None = None,
) -> None:
    argv = [
        sys.executable,
        "-m",
        "zotero_pdf_text._extract_markdown",
        str(source_path),
        str(raw_output_path),
        "--tool",
        extraction_tool,
    ]
    if image_dir is not None:
        argv += ["--image-dir", str(image_dir)]
    subprocess.run(
        argv,
        check=True,
        capture_output=True,
        text=True,
        timeout=timeout_seconds,
    )


def _stderr_tail(exc: subprocess.CalledProcessError) -> str:
    if exc.returncode & 0xFFFFFFFF == NATIVE_CRASH_EXIT_STATUS:
        return f"NativeExtractorCrash: exit status {NATIVE_CRASH_EXIT_STATUS}"
    stderr = (exc.stderr or "").strip()
    if stderr:
        return stderr[-1000:].replace("NativeExtractorCrash:", "extractor stderr:")
    return f"exit status {exc.returncode}"


def _with_front_matter(
    row: dict[str, str],
    markdown: str,
    extraction_tool: str = EXTRACTION_TOOL,
    *,
    has_math: bool = False,
    extractor_version: str = "",
    extra_fields: dict[str, str] | None = None,
) -> str:
    lines = [
        "---",
        f'zotero_parent_key: "{_yaml_escape(row.get("zotero_parent_key", ""))}"',
        f'zotero_attachment_key: "{_yaml_escape(row.get("zotero_attachment_key", ""))}"',
        f'title: "{_yaml_escape(row.get("title", ""))}"',
        f'creators: "{_yaml_escape(row.get("creators", ""))}"',
        f'year: "{_yaml_escape(row.get("year", ""))}"',
        f'doi: "{_yaml_escape(row.get("doi", ""))}"',
        f'citation_key: "{_yaml_escape(row.get("citation_key", ""))}"',
        f'source_path: "{_yaml_escape(row.get("source_path", ""))}"',
        f'extraction_tool: "{_yaml_escape(extraction_tool)}"',
        f'has_math: {"true" if has_math else "false"}',
    ]
    if extractor_version:
        lines.append(f'{EXTRACTOR_VERSION_KEY}: "{_yaml_escape(extractor_version)}"')
    for key, value in (extra_fields or {}).items():
        lines.append(f'{key}: "{_yaml_escape(value)}"')
    lines += ["---", ""]
    return "\n".join(lines) + markdown.rstrip() + "\n"


def _existing_extraction_tool(output_path: Path) -> str:
    try:
        for line in output_path.read_text(encoding="utf-8", errors="replace").splitlines()[:20]:
            if line.startswith("extraction_tool:"):
                return line.split(":", 1)[1].strip().strip('"')
    except OSError:
        pass
    return EXTRACTION_TOOL


def current_extractor_version() -> str:
    """The PDF library the extractor subprocess runs on, e.g. "pymupdf 2.2", or "" if unknown.

    The subprocess runs on this interpreter (sys.executable), so this process sees the same
    installation. Recorded per conversion because the library's major versions produce different
    text and crops from the same PDF; without it a library converted across an upgrade cannot be
    told apart afterwards.
    """
    try:
        return f"pymupdf {importlib.metadata.version('pymupdf')}"
    except importlib.metadata.PackageNotFoundError:
        return ""


def _existing_front_matter_value(output_path: Path, key: str) -> str:
    try:
        for line in output_path.read_text(encoding="utf-8", errors="replace").splitlines()[:20]:
            if line.startswith(f"{key}:"):
                return line.split(":", 1)[1].strip().strip('"')
    except OSError:
        pass
    return ""


def _existing_has_math(output_path: Path) -> bool:
    try:
        for line in output_path.read_text(encoding="utf-8", errors="replace").splitlines()[:20]:
            if line.startswith("has_math:"):
                return line.split(":", 1)[1].strip().strip('"').lower() == "true"
    except OSError:
        pass
    return False


def _existing_markdown_body(output_path: Path) -> str:
    markdown = output_path.read_text(encoding="utf-8", errors="replace")
    if not markdown.startswith("---\n"):
        return markdown.rstrip()
    end = markdown.find("\n---\n", 4)
    if end == -1:
        return markdown.rstrip()
    return markdown[end + len("\n---\n") :].lstrip("\n").rstrip()


def _source_sha256(source_path: Path) -> str:
    """Hash the source PDF, returning "" if it cannot be read.

    A hash failure must not fail a conversion that otherwise succeeded, so this degrades to
    "not known" rather than raising. Callers treat "" as unverifiable, never as unchanged.
    """
    try:
        digest = hashlib.sha256()
        with source_path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()
    except OSError:
        return ""


def _result(
    row: dict[str, str],
    output_path: Path,
    status: str,
    error: str = "",
    extraction_tool: str = EXTRACTION_TOOL,
    has_math: bool = False,
    source_sha256: str = "",
) -> ConversionResult:
    return ConversionResult(
        status=status,
        extraction_tool=extraction_tool,
        has_math="true" if has_math else "false",
        source_sha256=source_sha256,
        zotero_parent_key=row.get("zotero_parent_key", ""),
        zotero_attachment_key=row.get("zotero_attachment_key", ""),
        item_type=row.get("item_type", ""),
        title=row.get("title", ""),
        creators=row.get("creators", ""),
        year=row.get("year", ""),
        doi=row.get("doi", ""),
        citation_key=row.get("citation_key", ""),
        source_path=row.get("source_path", ""),
        output_path=str(output_path) if status in {"converted", "skipped_existing"} else "",
        page_count=row.get("page_count", ""),
        classification=row.get("classification", ""),
        identity_status=row.get("identity_status", ""),
        identity_rule=row.get("identity_rule", ""),
        error=error,
    )


def _output_stem(row: dict[str, str]) -> str:
    base = row.get("safe_folder_id") or row.get("zotero_attachment_key") or Path(row.get("source_path", "pdf")).stem
    return re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._")[:120] or "pdf"


_YAML_NAMED_ESCAPES = {
    "\\": "\\\\", '"': '\\"', "\n": "\\n", "\r": "\\r", "\t": "\\t", "\x85": "\\N", "\u2028": "\\L", "\u2029": "\\P",
}
# Backslash, quote, C0 and C1 controls, DEL and the Unicode line separators: anything that could
# end a front-matter line, for "\n" splitting and for str.splitlines() alike.
_YAML_ESCAPED_CHARS_RE = re.compile(r'[\\"\x00-\x1f\x7f-\x9f\u2028\u2029]')


def _yaml_escape(value: str) -> str:
    """Escape ``value`` for a YAML double-quoted scalar on one line.

    Zotero fields are written into the front matter as they are, and a line break in a title would
    otherwise end the front matter early, turning the lines after it (``source_path`` among them)
    into indexed body text, or add fields of its own. identity.front_matter_fields decodes these.
    """
    return _YAML_ESCAPED_CHARS_RE.sub(
        lambda match: _YAML_NAMED_ESCAPES.get(match.group(), f"\\x{ord(match.group()):02x}"), value
    )


def _write_manifest(path: Path, results: list[ConversionResult]) -> None:
    fieldnames = list(asdict(results[0]).keys()) if results else list(ConversionResult.__dataclass_fields__)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for result in results:
            writer.writerow(asdict(result))


def _write_jsonl(path: Path, results: list[ConversionResult]) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for result in results:
            handle.write(json.dumps(asdict(result), ensure_ascii=False) + "\n")


def _write_summary(
    path: Path,
    mapping_report: Path,
    results: list[ConversionResult],
    workers: int,
    timeout_seconds: int,
    force: bool,
    classifications: set[str],
    retry_attempted: int = 0,
    retry_workers: int = 0,
    retry_counts: Counter[str] | None = None,
    reused: Counter[str] | None = None,
) -> None:
    retry_counts = retry_counts or Counter()
    reused = reused or Counter()
    markdown_folders = sorted({str(Path(result.output_path).parent) for result in results if result.output_path})
    converted = sum(1 for result in results if result.status == "converted")
    skipped = sum(1 for result in results if result.status == "skipped_existing")
    errors = sum(1 for result in results if result.status == "error")
    tool_counts = Counter(result.extraction_tool for result in results)
    exit_counts = Counter(
        code for result in results for code in set(re.findall(r"\bexit status (\d+)\b", result.error))
    )
    unresolved_native = sum(result.status == "error" and _has_native_crash(result.error) for result in results)
    timeout_errors = sum(
        result.status == "error" and not _has_native_crash(result.error)
        and ("TimeoutExpired" in result.error or "timed out" in result.error.lower())
        for result in results
    )
    lines = [
        "# Markdown Conversion Summary",
        "",
        f"- Run created: {datetime.now().isoformat(timespec='seconds')}",
        f"- Mapping report: `{mapping_report}`",
        f"- Requested rows: {len(results)}",
        f"- Converted: {converted}",
        f"  - Reused from checkpoint without re-extraction: {reused['reused']}",
        f"  - Of those, source PDF modified since extraction: {reused['source_modified']}",
        f"- Skipped existing (source provenance unknown): {skipped}",
        f"- Errors: {errors}",
        f"- Unresolved native crash errors: {unresolved_native}",
        f"- Timeout errors: {timeout_errors}",
        f"- Other errors: {errors - unresolved_native - timeout_errors}",
        f"- Native crash retries attempted: {retry_attempted} (workers: {retry_workers})",
        f"- Native crash retries recovered: {retry_counts['recovered']}",
        f"- Native crash retries fallback-only: {retry_counts['fallback_only']}",
        f"- Native crash retries still-failed: {retry_counts['still_failed']}",
        *[f"- Child process exit status {code}: {count} attachments" for code, count in sorted(exit_counts.items())],
        "- Extraction tools:",
        *[f"  - `{tool}`: {count}" for tool, count in sorted(tool_counts.items())],
        f"- Workers: {workers}",
        f"- Per-PDF timeout seconds: {timeout_seconds}",
        f"- Force reconversion: {force}",
        f"- Source classifications: {', '.join(sorted(classifications))}",
        *[f"- Markdown folder: `{folder}`" for folder in markdown_folders],
        "",
        "## Outputs",
        "",
        "- `manifest.csv`: spreadsheet-friendly conversion manifest",
        "- `manifest.jsonl`: line-delimited manifest for tools",
        "- `markdown/`: converted Markdown files with Zotero front matter, for rows not written to the canonical library",
        "- `conversion_checkpoint.jsonl`: per-row completion ledger used to resume an interrupted run",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
