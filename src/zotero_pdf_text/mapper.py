from __future__ import annotations

import contextlib
import csv
import hashlib
import json
import logging
import os
import re
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath, PureWindowsPath

from .config import ProjectConfig
from .identity import classify_identity, normalize_doi, normalize_text, resolve_attachment_paths, safe_folder_id
from .layout import new_run_dir
from .pdf_probe import extract_early_text
from .zotero_db import AttachmentRecord, load_attachment_records, snapshot_database

try:
    from rapidfuzz import fuzz
except Exception:  # pragma: no cover - exercised only if dependency is missing
    fuzz = None  # type: ignore[assignment]

# INFO so run.log gets the run's progress lines whatever the root logger's level is.
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


@dataclass
class SourceFile:
    path: Path
    suffix: str
    size: int
    modified: str
    sha256: str


@dataclass
class MappingRow:
    classification: str
    source_kind: str
    source_path: str
    source_name: str
    source_size: int
    source_mtime: str
    sha256: str
    logical_id: str
    safe_folder_id: str
    zotero_parent_key: str
    zotero_attachment_key: str
    item_type: str
    title: str
    creators: str
    year: str
    doi: str
    citation_key: str
    venue: str
    content_type: str
    zotero_path: str
    mapping_method: str
    candidate_count: int
    metadata_match_score: int
    identity_status: str
    identity_rule: str
    page_count: int
    title_score: int
    author_evidence: bool
    year_evidence: bool
    observed_dois: str
    error: str


LINK_CLASSIFICATIONS = ("missing_link", "foreign_path")
UNC_PREFIX = "\\\\"  # a Windows network path: \\server\share\...


@dataclass
class LinkRow:
    """A Zotero PDF link that points at no file on this machine.

    Kept out of ``mapping_report``: every row there stands for a file on disk, and several readers
    of that report act on any row with an attachment key.
    """

    classification: str
    path_kind: str
    link_basename: str
    zotero_attachment_key: str
    zotero_parent_key: str
    link_mode: int | None
    item_type: str
    title: str
    year: str
    doi: str
    citation_key: str
    zotero_path: str


def run_dry_run(config: ProjectConfig) -> Path:
    run_dir = new_run_dir(config.output_root, "dry-run")
    with _run_log(run_dir / "run.log"):
        logger.info("Starting dry-run mapper")
        logger.info("Linked attachments: %s", config.linked_attachments)

        db_snapshot = snapshot_database(config.zotero_sqlite, run_dir)
        records = load_attachment_records(db_snapshot)
        pdf_sources = _list_sources(config.linked_attachments, ".pdf")
        pdf_sources = _add_absolute_record_sources(pdf_sources, records, ".pdf")
        epub_sources = _list_sources(config.linked_attachments, ".epub")
        logger.info("Found %s PDFs and %s EPUBs", len(pdf_sources), len(epub_sources))

        rows = build_mapping_rows(config, records, pdf_sources, epub_sources)
        link_rows = build_link_rows(config, records, rows, pdf_sources)
        _write_reports(run_dir, rows, config, records, link_rows)
        logger.info("Finished dry-run mapper")
    return run_dir


def build_mapping_rows(
    config: ProjectConfig,
    records: list[AttachmentRecord],
    pdf_sources: list[SourceFile],
    epub_sources: list[SourceFile],
) -> list[MappingRow]:
    candidates_by_source = _candidates_by_source(config, records, pdf_sources)

    rows: list[MappingRow] = []
    for source in sorted(pdf_sources, key=lambda item: item.path.name.casefold()):
        candidates = candidates_by_source.get(source.path, [])
        if not candidates:
            metadata_candidates = _metadata_candidates(source, records)
            if metadata_candidates:
                record, score, count = metadata_candidates
                rows.append(_metadata_candidate_row(source, record, score, count, config))
            else:
                rows.append(_orphan_row(source))
            continue
        record, method = _choose_candidate(candidates)
        rows.append(_mapped_row(source, record, method, len(candidates), config))

    for source in sorted(epub_sources, key=lambda item: item.path.name.casefold()):
        rows.append(_unsupported_row(source))

    return rows


def _candidates_by_source(
    config: ProjectConfig,
    records: list[AttachmentRecord],
    pdf_sources: list[SourceFile],
) -> dict[Path, list[tuple[AttachmentRecord, str]]]:
    source_by_norm = {_norm_path(source.path): source for source in pdf_sources}
    basename_index: dict[str, list[SourceFile]] = {}
    for source in pdf_sources:
        basename_index.setdefault(source.path.name.casefold(), []).append(source)

    candidates_by_source: dict[Path, list[tuple[AttachmentRecord, str]]] = {}
    for record in records:
        if not _is_pdf_record(record):
            continue
        for path, method in _candidate_paths(record, config.linked_attachments):
            matched_source = source_by_norm.get(_norm_path(path))
            if matched_source is not None:
                candidates_by_source.setdefault(matched_source.path, []).append((record, method))
                break
        else:
            basename = _record_basename(record)
            matches = basename_index.get(basename.casefold(), []) if basename else []
            if len(matches) == 1:
                candidates_by_source.setdefault(matches[0].path, []).append((record, "basename_fallback"))
    return candidates_by_source


def build_link_rows(
    config: ProjectConfig,
    records: list[AttachmentRecord],
    mapping_rows: list[MappingRow],
    pdf_sources: list[SourceFile] | None = None,
) -> list[LinkRow]:
    """Report PDF links that resolve to no file and were not matched to a file by any method.

    ``missing_link``: an ``attachments:`` path, or an absolute path inside ``linked_attachments``,
    with no file behind it. ``foreign_path``: an absolute path outside ``linked_attachments`` with
    no file behind it, including any path written for the other OS family, which is never looked
    up. A readable absolute path outside the root is a normal source and maps as before. Records
    matched by basename or filename metadata are not reported. ``storage:`` paths, linked URLs,
    empty paths and EPUB links are out of scope.
    """
    # Every record matched to a file, not only the one that won its mapping row: several records
    # can match the same source, and the others are not dead links either.
    matched = {row.zotero_attachment_key for row in mapping_rows if row.zotero_attachment_key}
    for candidates in _candidates_by_source(config, records, pdf_sources or []).values():
        matched.update(record.attachment_key for record, _ in candidates)
    link_rows: list[LinkRow] = []
    for record in records:
        if not _is_pdf_record(record) or record.attachment_key in matched:
            continue
        zotero_path = record.zotero_path or ""
        kind = link_path_kind(zotero_path)
        if kind is None:
            continue
        classification = _link_problem(zotero_path, kind, config.linked_attachments)
        if classification is None:
            continue
        link_rows.append(
            LinkRow(
                classification=classification,
                path_kind=kind,
                link_basename=_link_basename(zotero_path, kind),
                zotero_attachment_key=record.attachment_key,
                zotero_parent_key=record.parent_key or "",
                link_mode=record.link_mode,
                item_type=record.item_type or "",
                title=record.title or "",
                year=record.year or "",
                doi=record.doi or "",
                citation_key=record.citation_key or "",
                zotero_path=zotero_path,
            )
        )
    return sorted(link_rows, key=lambda row: (row.classification, row.zotero_attachment_key))


def link_path_kind(zotero_path: str) -> str | None:
    """Classify a stored Zotero path by its form alone, without touching the filesystem."""
    if zotero_path.startswith("attachments:"):
        return "attachments_relative"
    if re.match(r"^[A-Za-z]:[\\/]", zotero_path) or zotero_path.startswith(UNC_PREFIX):
        return "windows_absolute"
    if zotero_path.startswith("/"):
        return "posix_absolute"
    return None


_NATIVE_ABSOLUTE_KIND = "windows_absolute" if os.name == "nt" else "posix_absolute"


def _link_problem(zotero_path: str, kind: str, linked_root: Path) -> str | None:
    if kind not in {"attachments_relative", _NATIVE_ABSOLUTE_KIND}:
        # Written on the other OS family: on Windows a POSIX path would resolve against the
        # current drive, and on POSIX a drive-letter path is a relative filename.
        return "foreign_path"
    if kind == "attachments_relative":
        path = resolve_attachment_paths(zotero_path, linked_root)[0]
    else:
        path = Path(zotero_path)
    try:
        if path.is_file():
            return None
    except OSError:
        return None
    if kind == "attachments_relative" or _is_inside(path, linked_root):
        return "missing_link"
    return "foreign_path"


def _link_basename(zotero_path: str, kind: str) -> str:
    """The file name in a stored path, parsed with that path's own syntax, not the host's."""
    if kind == "attachments_relative":
        return PureWindowsPath(zotero_path.split(":", 1)[1]).name
    if kind == "windows_absolute":
        return PureWindowsPath(zotero_path).name
    return PurePosixPath(zotero_path).name


def _is_inside(path: Path, root: Path) -> bool:
    candidate, base = _norm_path(path), _norm_path(root).rstrip("\\/")
    return candidate == base or candidate.startswith(base + os.sep)


def _list_sources(root: Path, suffix: str) -> list[SourceFile]:
    sources: list[SourceFile] = []
    for path in root.rglob(f"*{suffix}"):
        if not path.is_file() or "_maintenance" in path.parts:
            continue
        source = _source_file(path, suffix)
        if source is not None:
            sources.append(source)
    return sources


def _add_absolute_record_sources(
    sources: list[SourceFile],
    records: list[AttachmentRecord],
    suffix: str,
) -> list[SourceFile]:
    seen = {_norm_path(source.path) for source in sources}
    combined = list(sources)
    for record in records:
        if not _is_pdf_record(record):
            continue
        for path, method in _candidate_paths(record, Path()):
            if method != "absolute_path" or path.suffix.casefold() != suffix:
                continue
            norm = _norm_path(path)
            if norm in seen:
                continue
            source = _source_file(path, suffix)
            if source is None:
                logger.warning("Skipping unreadable Zotero linked file: %s", path)
                continue
            combined.append(source)
            seen.add(norm)
    return combined


def _source_file(path: Path, suffix: str) -> SourceFile | None:
    try:
        if not path.is_file() or "_maintenance" in path.parts:
            return None
        stat = path.stat()
        return SourceFile(
            path=path,
            suffix=suffix,
            size=int(stat.st_size),
            modified=datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
            sha256=_sha256(path),
        )
    except OSError as exc:
        logger.warning("Unable to read source file %s: %s", path, exc)
        return None


def _mapped_row(
    source: SourceFile,
    record: AttachmentRecord,
    method: str,
    candidate_count: int,
    config: ProjectConfig,
) -> MappingRow:
    logical_id = _logical_id(record, source)
    try:
        text, page_count = extract_early_text(
            source.path,
            pages=config.early_pages,
            max_page_chars=config.max_page_chars,
        )
        evidence = classify_identity(
            title=record.title,
            doi=record.doi,
            year=record.year,
            author_surnames=record.creator_surnames,
            item_type=record.item_type,
            text=text,
        )
        manually_accepted = _is_manually_accepted(record, source, config)
        if evidence.status == "verified" or manually_accepted:
            classification = "mapped_verified"
        elif evidence.status == "possible_mismatch":
            classification = "possible_mismatch"
        else:
            classification = "mapped_unverified"
        return _row(
            classification=classification,
            source=source,
            logical_id=logical_id,
            record=record,
            mapping_method=method,
            candidate_count=candidate_count,
            identity_status="manual_accepted" if manually_accepted else evidence.status,
            identity_rule=_manual_identity_rule(evidence.rule) if manually_accepted else evidence.rule,
            page_count=page_count,
            title_score=evidence.title_score,
            author_evidence=evidence.author_evidence,
            year_evidence=evidence.year_evidence,
            observed_dois=";".join(evidence.observed_dois),
        )
    except Exception as exc:
        return _row(
            classification="error",
            source=source,
            logical_id=logical_id,
            record=record,
            mapping_method=method,
            candidate_count=candidate_count,
            identity_status="error",
            identity_rule="pdf_probe_failed",
            error=f"{type(exc).__name__}: {exc}",
        )


def _metadata_candidate_row(
    source: SourceFile,
    record: AttachmentRecord,
    metadata_match_score: int,
    candidate_count: int,
    config: ProjectConfig,
) -> MappingRow:
    logical_id = _logical_id(record, source)
    try:
        text, page_count = extract_early_text(
            source.path,
            pages=config.early_pages,
            max_page_chars=config.max_page_chars,
        )
        evidence = classify_identity(
            title=record.title,
            doi=record.doi,
            year=record.year,
            author_surnames=record.creator_surnames,
            item_type=record.item_type,
            text=text,
        )
        manually_accepted = _is_manually_accepted(record, source, config)
        if manually_accepted:
            classification = "mapped_verified"
        elif evidence.status == "possible_mismatch":
            classification = "possible_mismatch"
        else:
            classification = "mapped_unverified"
        return _row(
            classification=classification,
            source=source,
            logical_id=logical_id,
            record=record,
            mapping_method="filename_metadata_candidate",
            candidate_count=candidate_count,
            metadata_match_score=metadata_match_score,
            identity_status="manual_accepted" if manually_accepted else "candidate",
            identity_rule=_manual_identity_rule(f"metadata_candidate_{evidence.rule}")
            if manually_accepted
            else f"metadata_candidate_{evidence.rule}",
            page_count=page_count,
            title_score=evidence.title_score,
            author_evidence=evidence.author_evidence,
            year_evidence=evidence.year_evidence,
            observed_dois=";".join(evidence.observed_dois),
        )
    except Exception as exc:
        return _row(
            classification="error",
            source=source,
            logical_id=logical_id,
            record=record,
            mapping_method="filename_metadata_candidate",
            candidate_count=candidate_count,
            metadata_match_score=metadata_match_score,
            identity_status="error",
            identity_rule="pdf_probe_failed",
            error=f"{type(exc).__name__}: {exc}",
        )


def _row(
    *,
    classification: str,
    source: SourceFile,
    logical_id: str,
    record: AttachmentRecord | None = None,
    source_kind: str = "source_pdf",
    mapping_method: str = "",
    candidate_count: int = 0,
    metadata_match_score: int = 0,
    identity_status: str = "",
    identity_rule: str = "",
    page_count: int = 0,
    title_score: int = 0,
    author_evidence: bool = False,
    year_evidence: bool = False,
    observed_dois: str = "",
    error: str = "",
) -> MappingRow:
    return MappingRow(
        classification=classification,
        source_kind=source_kind,
        source_path=str(source.path),
        source_name=source.path.name,
        source_size=source.size,
        source_mtime=source.modified,
        sha256=source.sha256,
        logical_id=logical_id,
        safe_folder_id=safe_folder_id(logical_id),
        zotero_parent_key=(record.parent_key if record else "") or "",
        zotero_attachment_key=(record.attachment_key if record else "") or "",
        item_type=(record.item_type if record else "") or "",
        title=(record.title if record else "") or "",
        creators="; ".join(record.creators) if record else "",
        year=(record.year if record else "") or "",
        doi=(record.doi if record else "") or "",
        citation_key=(record.citation_key if record else "") or "",
        venue=(record.venue if record else "") or "",
        content_type=(record.content_type if record else "") or "",
        zotero_path=(record.zotero_path if record else "") or "",
        mapping_method=mapping_method,
        candidate_count=candidate_count,
        metadata_match_score=metadata_match_score,
        identity_status=identity_status,
        identity_rule=identity_rule,
        page_count=page_count,
        title_score=title_score,
        author_evidence=author_evidence,
        year_evidence=year_evidence,
        observed_dois=observed_dois,
        error=error,
    )


def _orphan_row(source: SourceFile) -> MappingRow:
    return _row(classification="orphan_pdf", source=source, logical_id=f"sha256:{source.sha256}")


def _unsupported_row(source: SourceFile) -> MappingRow:
    return _row(
        classification="unsupported",
        source=source,
        source_kind="unsupported_epub",
        logical_id=f"sha256:{source.sha256}",
        identity_status="unsupported",
        identity_rule="epub_excluded_v1",
    )


def _is_manually_accepted(record: AttachmentRecord, source: SourceFile, config: ProjectConfig) -> bool:
    if record.attachment_key in config.manually_accepted_attachment_keys:
        return True
    return (record.attachment_key, source.path.name) in config.manually_accepted_mappings


def _manual_identity_rule(rule: str) -> str:
    return f"manual_accept:{rule}"


def _logical_id(record: AttachmentRecord, source: SourceFile) -> str:
    doi = normalize_doi(record.doi)
    if doi:
        return f"doi:{doi}"
    if record.parent_key:
        return f"zotero:{record.parent_key}"
    return f"sha256:{source.sha256}"


def _choose_candidate(candidates: list[tuple[AttachmentRecord, str]]) -> tuple[AttachmentRecord, str]:
    priority = {"zotero_attachments_path": 0, "absolute_path": 1, "basename_fallback": 2}
    return sorted(candidates, key=lambda item: priority.get(item[1], 9))[0]


def _metadata_candidates(source: SourceFile, records: list[AttachmentRecord]) -> tuple[AttachmentRecord, int, int] | None:
    scored: list[tuple[int, bool, bool, AttachmentRecord]] = []
    filename = normalize_text(source.path.stem)
    if not filename:
        return None

    seen: set[tuple[str, str, str]] = set()
    for record in records:
        if not _is_pdf_record(record) or not record.title:
            continue
        identity = (record.parent_key or "", normalize_doi(record.doi), normalize_text(record.title))
        if identity in seen:
            continue
        seen.add(identity)

        title = normalize_text(record.title)
        if not title:
            continue
        score = _filename_title_score(filename, title)
        author_hit = any(normalize_text(name) in filename for name in record.creator_surnames if name)
        year_hit = bool(record.year and record.year in source.path.stem)

        if score >= 97 or (score >= 90 and (author_hit or year_hit)):
            scored.append((score, author_hit, year_hit, record))

    if not scored:
        return None

    scored.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    top_score, _, _, top_record = scored[0]
    if len(scored) > 1 and scored[1][0] >= top_score - 2:
        return None
    return top_record, top_score, len(scored)


def _filename_title_score(filename: str, title: str) -> int:
    if not filename or not title:
        return 0
    if fuzz is not None:
        return int(fuzz.token_set_ratio(filename, title))
    title_words = set(title.split())
    filename_words = set(filename.split())
    if not title_words:
        return 0
    return int(100 * len(title_words & filename_words) / len(title_words))


def _candidate_paths(record: AttachmentRecord, linked_root: Path) -> list[tuple[Path, str]]:
    # Path resolution itself is shared with zotero_db.py's stale-attachment check via
    # identity.resolve_attachment_paths; this just tags the resolved path with the mapping
    # method the rest of build_mapping_rows already keys on.
    zotero_path = record.zotero_path or ""
    paths = resolve_attachment_paths(zotero_path, linked_root)
    if not paths:
        return []
    method = "zotero_attachments_path" if zotero_path.startswith("attachments:") else "absolute_path"
    return [(paths[0], method)]


def _record_basename(record: AttachmentRecord) -> str:
    zotero_path = record.zotero_path or ""
    if zotero_path.startswith("attachments:") or zotero_path.startswith("storage:"):
        return Path(zotero_path.split(":", 1)[1]).name
    return Path(zotero_path).name if zotero_path else ""


def _is_pdf_record(record: AttachmentRecord) -> bool:
    return (record.content_type or "").casefold() == "application/pdf" or _record_basename(record).casefold().endswith(".pdf")


def _norm_path(path: Path) -> str:
    return os.path.normcase(os.path.abspath(path))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_reports(
    run_dir: Path,
    rows: list[MappingRow],
    config: ProjectConfig,
    records: list[AttachmentRecord],
    link_rows: list[LinkRow] | None = None,
) -> None:
    link_rows = link_rows or []
    csv_path = run_dir / "mapping_report.csv"
    jsonl_path = run_dir / "mapping_report.jsonl"
    fieldnames = list(asdict(rows[0]).keys()) if rows else [field.name for field in MappingRow.__dataclass_fields__.values()]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(asdict(row))
    with jsonl_path.open("w", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            handle.write(json.dumps(asdict(row), ensure_ascii=False) + "\n")
    _write_link_report(run_dir, link_rows)
    _write_summary(run_dir / "summary.md", rows, config, records, link_rows)


def _write_link_report(run_dir: Path, link_rows: list[LinkRow]) -> None:
    fieldnames = [field.name for field in LinkRow.__dataclass_fields__.values()]
    with (run_dir / "link_report.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in link_rows:
            writer.writerow(asdict(row))
    with (run_dir / "link_report.jsonl").open("w", encoding="utf-8", newline="\n") as handle:
        for row in link_rows:
            handle.write(json.dumps(asdict(row), ensure_ascii=False) + "\n")


def _write_summary(
    path: Path,
    rows: list[MappingRow],
    config: ProjectConfig,
    records: list[AttachmentRecord],
    link_rows: list[LinkRow] | None = None,
) -> None:
    counts: dict[str, int] = {}
    for row in rows:
        counts[row.classification] = counts.get(row.classification, 0) + 1
    pdf_count = sum(1 for row in rows if row.source_kind == "source_pdf")
    epub_count = sum(1 for row in rows if row.source_kind == "unsupported_epub")
    lines = [
        "# Zotero PDF Dry-Run Summary",
        "",
        f"- Run created: {datetime.now().isoformat(timespec='seconds')}",
        f"- Linked attachments: `{config.linked_attachments}`",
        f"- Output run folder: `{path.parent}`",
        f"- Source PDFs seen: {pdf_count}",
        f"- EPUBs excluded as unsupported: {epub_count}",
        f"- Zotero attachment records inspected: {len(records)}",
        "",
        "## Classification Counts",
        "",
    ]
    for name in sorted(counts):
        lines.append(f"- `{name}`: {counts[name]}")
    link_counts = dict.fromkeys(LINK_CLASSIFICATIONS, 0)
    for link_row in link_rows or []:
        link_counts[link_row.classification] += 1
    lines.extend(["", "## Link Problems", "", "Zotero PDF links with no file behind them (`link_report.csv`):", ""])
    lines.extend(f"- `{name}`: {link_counts[name]}" for name in LINK_CLASSIFICATIONS)
    lines.extend(
        [
            "",
            "## Safety",
            "",
            "- Source PDFs were opened read-only for hashing and early text probing.",
            "- The live Zotero database was copied to this run folder before querying.",
            "- No Zotero paths or attachment files were modified by the mapper.",
        ]
    )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


@contextlib.contextmanager
def _run_log(path: Path) -> Iterator[None]:
    """Write this module's log records to the run's run.log for the duration of the run only.

    `logging.basicConfig` used to do this, which left the file open for the rest of the process
    (Windows then cannot delete the run folder) and, being a no-op once the root logger has a
    handler, sent a second run's log lines to the first run's file. The handler goes on the
    module logger, so neither the root logger's handlers nor its level are touched. Callers run
    one dry-run at a time; runs overlapping in one process would each log to both files.
    """
    handler = logging.FileHandler(path, mode="w", encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    try:
        yield
    finally:
        logger.removeHandler(handler)
        handler.close()
