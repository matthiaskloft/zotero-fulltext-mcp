"""The curation seeding script against real Zotero (issue #134, WP1; reused by WP6a).

Seeds every planted defect through Zotero's own API in the isolated container, then runs the real
`dry-run` and `find-duplicate-attachments` and compares with the manifest, exactly as
tests/test_curation_seed.py does for the plain-SQLite backend. The container's state volume keeps
earlier runs' items, so summary counts are compared as growth over a dry-run taken just before.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest

from test_live_zotero import _cli, live as live  # noqa: F401 -- imported pytest fixture

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import seed_curation_library as seed  # noqa: E402

pytestmark = [
    pytest.mark.live_zotero_container,
    pytest.mark.skipif(os.environ.get("ZOTERO_LIVE_CONTAINER") != "1", reason="run in the isolated Zotero container"),
]


def _run_dir(config_path: Path, *args: str) -> Path:
    # Zotero keeps writing its database for a while after startup and after new attachments
    # (indexing them), and dry-run refuses a copy it cannot verify; it says to re-run when idle.
    deadline = time.monotonic() + 300
    while True:
        rc, _, output = _cli(config_path, None, *args, timeout=600)
        if rc == 0 or "kept changing while it was being copied" not in output or time.monotonic() > deadline:
            break
        time.sleep(5)
    assert rc == 0, output
    # _cli appends stderr after stdout, so a warning can follow the line that names the run folder.
    done = [line for line in output.splitlines() if " complete: " in line]
    assert len(done) == 1, output
    return Path(done[0].split(" complete: ", 1)[1].strip())


def test_seeded_defects_land_in_their_queues_in_real_zotero(live: dict) -> None:
    config_path: Path = live["config_path"]
    baseline = seed.summary_counts(_run_dir(config_path, "dry-run") / "summary.md")

    manifest = seed.seed_zotero(config_path)
    keys = [p["attachment_key"] for p in manifest["plants"] if p["attachment_key"]]
    stored = seed.wait_for_settled_paths(keys)
    # Zotero kept every path the scenario stored (ZotMoov moved nothing): otherwise the rows below
    # would be checked against files that are no longer where the manifest says.
    for plant in manifest["plants"]:
        if plant["file"] and plant["attachment_key"]:
            assert stored[plant["attachment_key"]].replace("\\", "/").endswith(plant["file"]), (plant, stored)

    dry_run = _run_dir(config_path, "dry-run")
    duplicates = _run_dir(
        config_path, "find-duplicate-attachments", "--mapping-report", str(dry_run / "mapping_report.csv"),
    )
    assert seed.check_run(manifest, dry_run, duplicates, baseline) == []
