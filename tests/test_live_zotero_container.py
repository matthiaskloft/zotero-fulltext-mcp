"""Deterministic integration tests in real Zotero, with no publisher/DOI requests."""

from __future__ import annotations

import json
import importlib.util
import os
import subprocess
import sys
import time
import zipfile
from pathlib import Path

import pymupdf
import pytest

from test_end_to_end import _call_server, _fetch, _keys
from test_live_zotero import _cli, live as live  # noqa: F401 -- imported pytest fixture
from zotero_pdf_text.bibtex import execute_javascript
from zotero_pdf_text.config import load_config
from zotero_pdf_text.fts import chunk_sha256

pytestmark = [
    pytest.mark.live_zotero_container,
    pytest.mark.skipif(os.environ.get("ZOTERO_LIVE_CONTAINER") != "1", reason="run in the isolated Zotero container"),
]

PAPERS = (
    {"title": "Synthetic Zebrafinch Estimator", "doi": "10.1000/container.fixture.1",
     "author": "Doe", "year": "2020", "citation_key": "fixture2020",
     "body": "Heteroscedasticity drives the zebrafinch estimator. Known source evidence."},
    {"title": "Synthetic Quokka Comparison", "doi": "10.1000/container.fixture.2",
     "author": "Roe", "year": "2024", "citation_key": "fixture2024",
     "body": "A quokka appears only in this comparison. References: Jane Doe, Zebrafinch Estimator, 2020."},
)


@pytest.fixture(scope="module")
def seeded(live: dict) -> list[dict]:
    """Seed through Zotero's own API, after the existing profile guards have passed."""
    config = load_config(live["config_path"])
    source_dir = config.zotero_root / "seed-pdfs"
    source_dir.mkdir(exist_ok=True)
    results = []
    for index, paper in enumerate(PAPERS):
        pdf = source_dir / f"fixture-{index}.pdf"
        with pymupdf.open() as document:
            page = document.new_page()
            page.insert_text((72, 72), f"{paper['title']}\ndoi:{paper['doi']}\n{paper['body']}")
            document.save(pdf)
        script = """
const p = PAPER;
const search = new Zotero.Search();
search.libraryID = Zotero.Libraries.userLibraryID;
search.addCondition('DOI', 'is', p.doi);
const ids = await search.search();
if (ids.length > 1) throw new Error('Duplicate synthetic fixture items');
let item;
if (ids.length) {
    item = await Zotero.Items.getAsync(ids[0]);
} else {
    item = new Zotero.Item('journalArticle');
    item.setField('title', p.title);
    item.setField('DOI', p.doi);
    item.setField('date', p.year);
    item.setField('abstractNote', 'Synthetic abstract for retrieval evaluation.');
    // Better BibTeX 9 on Zotero 8+ keeps its keys in Zotero's own citationKey field and generates
    // one there, ignoring a `Citation Key:` line in Extra. Pin through the field it reads.
    item.setField('citationKey', p.citation_key);
    item.setField('extra', 'Citation Key: ' + p.citation_key);
    item.setCreators([{firstName: 'Jane', lastName: p.author, creatorType: 'author'}]);
    item.addTag('synthetic-test');
    await item.saveTx();
}
// A profile volume reused from before Better BibTeX was pinned holds items keyed only in Extra.
if (item.getField('citationKey') !== p.citation_key) {
    item.setField('citationKey', p.citation_key);
    await item.saveTx();
}
if (!item.getAttachments().length) {
    await Zotero.Attachments.importFromFile({file: PDF, parentItemID: item.id, contentType: 'application/pdf'});
}
return {key: item.key};
""".replace("PAPER", json.dumps(paper)).replace("PDF", json.dumps(str(pdf)))
        created = execute_javascript(script, timeout=30)
        assert created.ok, created.error
        key = created.result["key"]
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            rc, attached, output = _cli(live["config_path"], None, "check-pdf", "--key", key, "--json")
            assert rc == 0 and attached.get("source") == "debug_bridge", output
            attachments = attached.get("attachments", [])
            if len(attachments) == 1 and str(attachments[0].get("path", "")).startswith("attachments:"):
                break
            time.sleep(1)
        else:
            pytest.fail("ZotMoov did not settle the synthetic PDF as a linked attachment within 60 seconds")
        path = attachments[0]["path"]
        if path.startswith("attachments:"):
            path = str(config.linked_attachments / path.removeprefix("attachments:"))
        assert Path(path).resolve().is_relative_to(config.linked_attachments.resolve())
        assert Path(path).is_file()
        results.append({**paper, "parent_key": key, "attachment_key": attachments[0]["key"]})
    return results


def test_live_checks_see_committed_items_and_refuse_duplicate_imports(live: dict, seeded: list[dict]) -> None:
    for paper in seeded:
        rc, result, output = _cli(live["config_path"], None, "import-doi", "--doi", paper["doi"])
        assert rc == 0, output
        assert result["status"] == "already_in_library", result
        assert result["key"] == paper["parent_key"], result
        check = result["duplicate_check"]
        # The local API is off here (run.py pins it), so debug-bridge answers and says why.
        assert (check["source"], check["live"]) == ("debug_bridge", True), result
        assert "local API is disabled" in check["local_api_error"], result


def test_conversion_filters_citations_and_repeat_run(live: dict, seeded: list[dict]) -> None:
    config_path = live["config_path"]
    config = load_config(config_path)
    rc, _, output = _cli(config_path, None, "convert-new", "--workers", "1", timeout=900)
    assert rc == 0, output
    command = [sys.executable, "-m", "zotero_pdf_text.mcp_server", "--db",
               str(config.output_root / "index" / "zotero_text_index.sqlite"), "--config", str(config_path)]
    _, (body, author, year, citation) = _call_server(command, [
        ("search_fulltext", {"query": "heteroscedasticity"}),
        ("search_fulltext", {"author": "Doe"}),
        ("search_fulltext", {"title": "Synthetic", "year_from": 2024, "year_to": 2024}),
        ("lookup_citation_key", {"citation_key": "fixture2020"}),
    ])
    for result in (body, author, year, citation):
        assert not result.is_error, result
    assert _keys(body) == [seeded[0]["attachment_key"]]
    assert _keys(author) == [seeded[0]["attachment_key"]]
    assert _keys(year) == [seeded[1]["attachment_key"]]
    assert seeded[0]["attachment_key"] in json.dumps(citation.structured_content)
    hit = body.structured_content["results"][0]
    _, (passage,) = _call_server(command, [_fetch(hit)])
    assert not passage.is_error, passage
    assert seeded[0]["body"] in " ".join(passage.structured_content["text"].split())
    assert chunk_sha256(passage.structured_content["text"]) == hit["source_locator"]["chunk_sha256"]
    rc, _, output = _cli(config_path, None, "convert-new", "--workers", "1", timeout=900)
    assert rc == 0 and "Index is up to date" in output, output
    _, (unchanged,) = _call_server(command, [_fetch(hit)])
    assert not unchanged.is_error, unchanged
    assert unchanged.structured_content["text"] == passage.structured_content["text"]


def _pinned_better_bibtex() -> str:
    with zipfile.ZipFile("/opt/plugins/better-bibtex.xpi") as archive:
        return json.loads(archive.read("manifest.json"))["version"]


def _bibtex_cli(*args: str) -> tuple[int, dict, str]:
    """The bibtex-* commands talk to Zotero's port only; they take no --config, unlike _cli."""
    completed = subprocess.run(
        [sys.executable, "-m", "zotero_pdf_text", *args],
        capture_output=True, text=True, encoding="utf-8", timeout=120,
    )
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError:
        payload = {}
    return completed.returncode, payload, completed.stdout + completed.stderr


def test_better_bibtex_ready_reports_pinned_release(live: dict) -> None:
    rc, ready, output = _bibtex_cli("bibtex-check")
    assert rc == 0, output
    assert ready.get("betterbibtex") == _pinned_better_bibtex(), ready
    running = execute_javascript("return Zotero.version;", timeout=10)
    assert running.ok, running.error
    assert ready.get("zotero") == running.result, ready


def test_better_bibtex_export_and_citation_key_round_trip(live: dict, seeded: list[dict]) -> None:
    """A key from the index resolves in Better BibTeX, through the CLI and the MCP tool alike."""
    paper = seeded[0]
    rc, export, output = _bibtex_cli("bibtex-export", "--citation-key", paper["citation_key"], "--json")
    assert rc == 0, output
    assert export["entry"].startswith("@article{" + paper["citation_key"] + ","), export
    assert paper["title"] in export["entry"] and paper["doi"] in export["entry"], export
    rc, _, output = _bibtex_cli("bibtex-export", "--citation-key", "noSuchKey1999", "--json")
    assert rc != 0 and "not found" in output, output

    # The lookup reads the index; converting is a no-op when an earlier test already built it.
    rc, _, output = _cli(live["config_path"], None, "convert-new", "--workers", "1", timeout=900)
    assert rc == 0, output
    config = load_config(live["config_path"])
    command = [sys.executable, "-m", "zotero_pdf_text.mcp_server", "--db",
               str(config.output_root / "index" / "zotero_text_index.sqlite"), "--config",
               str(live["config_path"]), "--enable-bibtex"]
    tools, (lookup,) = _call_server(command, [("lookup_citation_key", {"citation_key": paper["citation_key"]})])
    assert "export_bibtex_entries_by_key" in tools
    assert not lookup.is_error, lookup
    records = lookup.structured_content["records"]
    assert [record["attachment_key"] for record in records] == [paper["attachment_key"]], records
    _, (exported,) = _call_server(command, [("export_bibtex_entries_by_key", {"citation_keys": [records[0]["citation_key"]]})])
    assert not exported.is_error, exported
    assert exported.structured_content["citation_keys"] == [paper["citation_key"]]
    assert exported.structured_content["entry"] == export["entry"]


def test_manual_agent_harness_reads_live_state_and_refuses_nonempty_baseline(live: dict, seeded: list[dict], tmp_path, monkeypatch) -> None:
    path = Path(__file__).resolve().parents[1] / "containers/live-zotero/agent_workflow.py"
    spec = importlib.util.spec_from_file_location("agent_workflow", path)
    assert spec and spec.loader
    harness = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(harness)
    monkeypatch.setattr(harness, "ROOT", tmp_path / "agent-task")
    monkeypatch.setattr(harness, "ARTICLE", seeded[0])
    state = harness.snapshot(seeded[0])
    assert len(state["items"]) == 1
    assert state["items"][0]["key"] == seeded[0]["parent_key"]
    assert state["items"][0]["attachments"][0]["linked"]
    assert state["items"][0]["attachments"][0]["pages"] == 1
    with pytest.raises(RuntimeError, match="already present"):
        harness.main(["prepare"])


def test_update_metadata_script_in_real_zotero(live: dict, seeded: list[dict]) -> None:
    """The generated update_metadata script keeps blank fields, validates per type and keeps editors."""
    from zotero_pdf_text.ingestion import ImportCandidate
    from zotero_pdf_text.zotero_write import WritePlanRecord, generate_zotero_javascript

    setup = """
const made = {};
for (const [name, type] of [["conference", "conferencePaper"], ["book", "book"]]) {
    const item = new Zotero.Item(type);
    item.setField('title', 'Update fixture ' + name);
    item.setField('date', '2019-05-06');
    item.setCreators([
        {firstName: 'Old', lastName: 'Author', creatorType: 'author'},
        {firstName: 'Ed', lastName: 'Itor', creatorType: 'editor'},
    ]);
    await item.saveTx();
    made[name] = item.key;
}
return made;
"""
    made = execute_javascript(setup, timeout=30)
    assert made.ok, made.error
    keys = made.result
    try:
        records = [
            WritePlanRecord(
                operation="update_metadata", approval_status="approved", risk_level="medium",
                candidate=ImportCandidate(title="Updated title", authors="Smith, John", venue="Fixture Venue"),
                dedupe={"action": "update_existing"}, target={"zotero_parent_key": key},
            )
            for key in keys.values()
        ]
        applied = execute_javascript(generate_zotero_javascript(records), timeout=60)
        assert applied.ok, applied.error
        assert "ERROR" not in applied.result, applied.result
        read = execute_javascript(
            "const out = {}; for (const k of KEYS) { const i = await Zotero.Items.getByLibraryAndKeyAsync("
            "Zotero.Libraries.userLibraryID, k); out[k] = {type: Zotero.ItemTypes.getName(i.itemTypeID), "
            "title: i.getField('title'), date: i.getField('date'), "
            "venue: i.getField('proceedingsTitle') || i.getField('publisher'), "
            "creators: i.getCreators().map(c => c.creatorTypeID && Zotero.CreatorTypes.getName(c.creatorTypeID) + ':' + c.lastName)}; } return out;"
            .replace("KEYS", json.dumps(list(keys.values()))),
            timeout=30,
        )
        assert read.ok, read.error
        for key in keys.values():
            state = read.result[key]
            assert state["title"] == "Updated title", state
            assert state["date"].startswith("2019-05-06"), state
            assert state["venue"] == "Fixture Venue", state
            assert state["creators"] == ["author:Smith", "editor:Itor"], state
    finally:
        execute_javascript(
            "for (const k of KEYS) { const i = await Zotero.Items.getByLibraryAndKeyAsync("
            "Zotero.Libraries.userLibraryID, k); if (i) await i.eraseTx(); }"
            .replace("KEYS", json.dumps(list(keys.values()))),
            timeout=30,
        )


def test_update_metadata_uses_primary_creator_type_in_real_zotero(live: dict, seeded: list[dict]) -> None:
    """On a type whose primary creator is not `author`, an update must not duplicate it."""
    from zotero_pdf_text.ingestion import ImportCandidate
    from zotero_pdf_text.zotero_write import WritePlanRecord, generate_zotero_javascript

    made = execute_javascript(
        """
const item = new Zotero.Item('computerProgram');
item.setField('title', 'Primary creator fixture');
item.setCreators([
    {firstName: 'Old', lastName: 'Programmer', creatorType: 'programmer'},
    {firstName: 'Con', lastName: 'Tributor', creatorType: 'contributor'},
]);
await item.saveTx();
return item.key;
""",
        timeout=30,
    )
    assert made.ok, made.error
    key = made.result
    try:
        record = WritePlanRecord(
            operation="update_metadata", approval_status="approved", risk_level="medium",
            candidate=ImportCandidate(title="Primary creator fixture", authors="Smith, John"),
            dedupe={"action": "update_existing"}, target={"zotero_parent_key": key},
        )
        applied = execute_javascript(generate_zotero_javascript([record]), timeout=60)
        assert applied.ok, applied.error
        assert "ERROR" not in applied.result, applied.result
        read = execute_javascript(
            "const i = await Zotero.Items.getByLibraryAndKeyAsync(Zotero.Libraries.userLibraryID, KEY);"
            "return i.getCreators().map(c => Zotero.CreatorTypes.getName(c.creatorTypeID) + ':' + c.lastName);"
            .replace("KEY", json.dumps(key)),
            timeout=30,
        )
        assert read.ok, read.error
        assert read.result == ["programmer:Smith", "contributor:Tributor"], read.result
    finally:
        execute_javascript(
            "const i = await Zotero.Items.getByLibraryAndKeyAsync(Zotero.Libraries.userLibraryID, KEY);"
            "if (i) await i.eraseTx();".replace("KEY", json.dumps(key)),
            timeout=30,
        )
