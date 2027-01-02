"""Explain which converted files the published index actually uses."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from .artifacts import _jsonl_missing_error, read_current_pointer, resolve_generation_dir
from .layout import review_root, runs_root
from .library import LIBRARY_DIRNAME

# Folders earlier versions wrote run output to. Reported, never moved: renaming folders inside a
# synced output root is how converted text gets lost.
LEGACY_ROOTS = (
    "mapping-runs", "conversion-runs", "orphan_discovery", "duplicate_attachments", "retry_timeout",
    "provenance-reconvert", "index-repair", "verified", "samples", "unverified_review",
)


def output_status(output_root: Path, *, list_files: bool = False) -> dict[str, object]:
    index_root = output_root / "index"
    pointer = read_current_pointer(index_root)
    if pointer is None:
        raise ValueError(f"No published index exists under {index_root}; run rebuild-index first.")

    def describe(generation_id: str) -> dict[str, object]:
        jsonl_path = resolve_generation_dir(index_root, generation_id) / "index.jsonl"
        folders: Counter[tuple[str, str]] = Counter()
        paths: set[str] = set()
        missing = 0
        with jsonl_path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                    raw_path = record["markdown_path"]
                    if not isinstance(raw_path, str) or not raw_path:
                        raise ValueError("markdown_path must be a nonempty string")
                except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                    raise ValueError(
                        f"Index generation {generation_id} has an invalid record at line {line_number}: {exc}"
                    ) from exc
                path = Path(raw_path)
                folders[(str(path.parent), str(path.parent.resolve()))] += 1
                paths.add(str(path))
                if not path.is_file():
                    missing += 1
        result: dict[str, object] = {
            "generation_id": generation_id,
            "records": sum(folders.values()),
            "missing_markdown": missing,
            "folders": [
                {"path": stored, "physical_path": physical, "records": count}
                for (stored, physical), count in sorted(folders.items())
            ],
        }
        if list_files:
            result["markdown_files"] = sorted(paths)
        return result

    current_id = str(pointer["current_generation"])
    try:
        current = describe(current_id)
    except FileNotFoundError as exc:
        raise _jsonl_missing_error(current_id) from exc
    previous_id = pointer.get("previous_generation")
    previous = None
    if previous_id:
        try:
            previous = describe(str(previous_id))
        except OSError:
            previous = {"generation_id": str(previous_id), "error": "previous generation unavailable"}
    return {
        "output_root": str(output_root),
        "library": str(output_root / LIBRARY_DIRNAME),
        "runs": str(runs_root(output_root)),
        "review": str(review_root(output_root)),
        "legacy_roots": [str(output_root / name) for name in LEGACY_ROOTS if (output_root / name).exists()],
        "index_pointer": str(index_root / "current.json"),
        "current": current,
        "previous": previous,
    }
