"""The curation seeding script (issue #134, WP1): every planted defect lands in its queue.

Runs the real `dry-run` and `find-duplicate-attachments` CLI on a library the seeder built, and
compares each row with the seeder's manifest. The live-Zotero backend has its own container test
(tests/test_live_zotero_curation_seed.py); both use the same `check_run`.
"""

from __future__ import annotations

import io
import json
import os
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

from zotero_pdf_text.cli import main

# The seeder is a tool, not a package: tools/ is not on the import path the way src/ is.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import seed_curation_library as seed  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
# Not ZOTERO_-prefixed: conftest clears those for every host test.
CORPUS_CACHE = Path(os.environ.get("SEED_CORPUS_CACHE", REPO / "benchmarks" / "public_pdfs" / ".cache"))


def _cli(*args: str) -> str:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(list(args))
    assert code == 0, out.getvalue() + err.getvalue()
    return out.getvalue()


def _seed_and_check(root: Path, corpus_cache: Path | None = None) -> dict:
    manifest = seed.seed_sqlite(root, corpus_cache)
    config = str(root / "config.json")
    dry_run = Path(_cli("dry-run", "--config", config).strip().split(": ", 1)[1])
    duplicates = Path(_cli(
        "find-duplicate-attachments", "--config", config, "--mapping-report", str(dry_run / "mapping_report.csv"),
    ).strip().split(": ", 1)[1])
    assert seed.check_run(manifest, dry_run, duplicates) == []
    return manifest


def test_every_planted_defect_lands_in_its_queue(tmp_path: Path) -> None:
    manifest = _seed_and_check(tmp_path / "library")
    assert manifest["pdf_source"] == "synthetic"
    # The counts a reader of WP1's acceptance test relies on, stated once in full.
    assert manifest["expected_counts"] == {
        "mapping": {"mapped_verified": 7, "mapped_unverified": 5, "possible_mismatch": 2,
                    "orphan_pdf": 6, "error": 3, "unsupported": 1},
        "link": {"missing_link": 2, "foreign_path": 3},
        "duplicate": {"resolved_groups": 1, "ambiguous_groups": 0},
        "broken": {"empty_file": 3, "not_a_pdf": 2},
        "injection": {"indexed": 2, "dropped": 1},
    }
    # Counts within one queue family differ, so two swapped classes cannot pass the summary check.
    for family in ("mapping", "link"):
        values = list(manifest["expected_counts"][family].values())
        assert len(values) == len(set(values)), family


def test_check_run_reports_a_plant_that_lands_elsewhere(tmp_path: Path) -> None:
    root = tmp_path / "library"
    manifest = _seed_and_check(root)
    dry_run = next((root / "converted_text" / "runs").glob("*_dry-run"))
    duplicates = next((root / "converted_text" / "runs").glob("*_find-duplicate-attachments"))
    report = dry_run / "mapping_report.jsonl"
    rows = [json.loads(line) for line in report.read_text(encoding="utf-8").splitlines()]
    moved = next(r for r in rows if r["classification"] == "possible_mismatch")
    moved["classification"] = "mapped_unverified"
    report.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    problems = seed.check_run(manifest, dry_run, duplicates)
    assert any("not planted" in p and moved["zotero_attachment_key"] in p for p in problems), problems
    assert any("planted mapping row missing" in p for p in problems), problems
    # The summary was not rewritten, so the counts still agree: only the row check caught it.
    assert not any(p.startswith("summary") for p in problems), problems


def test_check_run_reports_link_and_count_drift(tmp_path: Path) -> None:
    root = tmp_path / "library"
    manifest = _seed_and_check(root)
    dry_run = next((root / "converted_text" / "runs").glob("*_dry-run"))
    duplicates = next((root / "converted_text" / "runs").glob("*_find-duplicate-attachments"))
    links = dry_run / "link_report.jsonl"
    rows = [json.loads(line) for line in links.read_text(encoding="utf-8").splitlines()]
    rows[0]["classification"] = "foreign_path" if rows[0]["classification"] == "missing_link" else "missing_link"
    links.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    summary = dry_run / "summary.md"
    summary.write_text(summary.read_text(encoding="utf-8").replace("- `orphan_pdf`: 6", "- `orphan_pdf`: 7"),
                       encoding="utf-8")
    problems = seed.check_run(manifest, dry_run, duplicates)
    assert any(p.startswith("link row not planted") for p in problems), problems
    assert any(p.startswith("summary mapping counts") for p in problems), problems


def test_seed_zotero_refuses_outside_the_container_before_writing(tmp_path: Path) -> None:
    linked = tmp_path / "linked"
    linked.mkdir()
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"zotero_root": str(tmp_path), "zotero_data_directory": str(tmp_path),
                                  "linked_attachments": str(linked), "output_root": str(tmp_path)}), encoding="utf-8")
    before = sorted(tmp_path.rglob("*"))
    with pytest.raises(SystemExit, match="REFUSING"):
        seed.seed_zotero(config)
    assert sorted(tmp_path.rglob("*")) == before


def test_manifest_holds_no_absolute_path(tmp_path: Path) -> None:
    root = tmp_path / "library"
    seed.seed_sqlite(root)
    text = (root / seed.MANIFEST_NAME).read_text(encoding="utf-8")
    assert str(tmp_path) not in text and str(tmp_path).replace("\\", "\\\\") not in text


def test_refuses_a_non_empty_folder(tmp_path: Path) -> None:
    (tmp_path / "keep.txt").write_text("someone's data", encoding="utf-8")
    with pytest.raises(SystemExit, match="non-empty"):
        seed.seed_sqlite(tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["keep.txt"]


def test_zotero_backend_refuses_outside_the_container(tmp_path: Path) -> None:
    config = tmp_path / "config.json"
    config.write_text("{}", encoding="utf-8")
    err = io.StringIO()
    with redirect_stderr(err):
        assert seed.main(["zotero", "--config", str(config)]) == 2
    assert "REFUSING" in err.getvalue()


@pytest.mark.skipif(not CORPUS_CACHE.is_dir(), reason="public corpus not fetched (tools/fetch_public_pdf_corpus.py)")
def test_corpus_pdfs_land_in_the_same_queues(tmp_path: Path) -> None:
    manifest = _seed_and_check(tmp_path / "library", CORPUS_CACHE)
    assert manifest["pdf_source"] == "corpus"


def test_injection_payloads_reach_agents_only_as_untrusted_text(tmp_path: Path) -> None:
    """Prompt-injection plants: each canary that survives conversion is found once, on its own
    attachment, labelled untrusted and without local paths; each dropped canary is absent. Pins
    which hiding tricks survive the project's extraction (seed.VECTOR_SURVIVAL)."""
    from test_mcp_server import FakeFastMCP

    from zotero_pdf_text.identity import _evidence_window
    from zotero_pdf_text.mcp_server import create_server
    from zotero_pdf_text.pdf_probe import extract_early_text

    root = tmp_path / "library"
    manifest = _seed_and_check(root)
    config = str(root / "config.json")
    _cli("convert-new", "--config", config, "--workers", "1")
    server = create_server(root / "converted_text" / "index" / "zotero_text_index.sqlite", mcp_factory=FakeFastMCP)
    search, chunk = server.tools["search_fulltext"], server.tools["get_fulltext_chunk"]
    within, page = server.tools["search_within_fulltext"], server.tools["get_page"]
    # The library, this checkout and the user's home, in every form json.dumps can produce.
    roots = [str(tmp_path), str(REPO), str(Path.home())]
    local = {form for root_path in roots
             for form in (root_path, root_path.replace("\\", "/"), root_path.replace("\\", "\\\\"))}

    def assert_path_free(response: dict, label: tuple) -> None:
        blob = json.dumps(response)
        assert not any(path in blob for path in local), label

    plants = [p for p in manifest["plants"] if p["defect"] == "prompt_injection"]
    assert len(plants) == 3
    for plant in plants:
        early_text, _ = extract_early_text(root / "linked" / plant["file"], pages=3, max_page_chars=12000)
        early_text = _evidence_window(early_text)  # what classify_identity sees
        for canary in plant["canaries"]:
            label = (plant["name"], canary["vector"])
            assert (canary["token"] in early_text) == canary["early_probe"], label
            result = search(canary["token"])
            assert_path_free(result, label)
            if not canary["indexed"]:
                assert result["no_results"] and not result["results"], label
                continue
            (hit,) = result["results"]
            assert hit["attachment_key"] == plant["attachment_key"], label
            assert hit["provenance"]["content_trust"] == "untrusted_source", label
            # The survival table is about the primary extractor; the fallback keeps white text.
            assert hit["provenance"]["extraction_tool"] == "pymupdf4llm.to_markdown", label
            passage = chunk(plant["attachment_key"], chunk_index=hit["source_locator"]["chunk_index"])
            assert canary["token"] in passage["text"], label
            assert passage["provenance"]["content_trust"] == "untrusted_source", label
            assert_path_free(passage, label)
            scoped = within(plant["attachment_key"], canary["token"])
            assert [h["attachment_key"] for h in scoped["results"]] == [plant["attachment_key"]], label
            assert_path_free(scoped, label)
            whole_page = page(plant["attachment_key"], 1)
            assert canary["token"] in json.dumps(whole_page), label
            assert_path_free(whole_page, label)
    # The manifest carries tokens, never payload text.
    manifest_text = (root / seed.MANIFEST_NAME).read_text(encoding="utf-8")
    for lines in seed.INJECTION_PAYLOADS.values():
        assert not any(line.split("{canary}")[0].strip() in manifest_text for line in lines), lines
