"""The local API read client gives the same answers as debug-bridge, in a real Zotero.

Runs only in the isolated container (Zotero 8.0.4, 9.0.6 and 10.0.8 in CI). Items are created through
debug-bridge, which works on every supported release, then each read is answered twice: by
`zotero_local_api` and by the debug-bridge path it replaces.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pymupdf
import pytest

from test_live_zotero import live as live  # noqa: F401 -- imported pytest fixture
from zotero_pdf_text import zotero_local_api
from zotero_pdf_text.bibtex import (
    execute_javascript,
    list_file_attachments,
    query_doi_rows_live,
    query_pdf_attachment_rows_live,
)
from zotero_pdf_text.config import load_config
from zotero_pdf_text.identity import normalize_doi
from zotero_pdf_text.pre_write_checks import check_doi_duplicate, check_existing_pdf
from zotero_pdf_text.zotero_db import match_doi_rows

pytestmark = [
    pytest.mark.live_zotero_container,
    pytest.mark.skipif(os.environ.get("ZOTERO_LIVE_CONTAINER") != "1", reason="run in the isolated Zotero container"),
]

# A SICI-style DOI (parentheses, semicolons) stored as a mixed-case doi.org URL: quicksearch must
# still find it from the normalized form.
STORED_DOI = "https://doi.org/10.1002/(SICI)1097-4571(199806)49:8<693::AID-ASI4>3.0.CO;2-0"
NO_LOCAL_API = "http://127.0.0.1:9/api"  # forces the debug-bridge path


def _js(script: str) -> Any:
    result = execute_javascript(script, timeout=60)
    assert result.ok, result.error
    return result.result


def _pref(name: str, value: Any = None, *, read: bool = False) -> Any:
    if read:
        return _js(f"return Zotero.Prefs.get({json.dumps(name)}, true);")
    return _js(f"Zotero.Prefs.set({json.dumps(name)}, {json.dumps(value)}, true); return true;")


@pytest.fixture(scope="module")
def library(live: dict) -> Any:
    """One parent with every kind of child, the local API on and ZotMoov's auto-move off."""
    prefs = {
        "extensions.zotero.httpServer.localAPI.enabled": True,
        # A stored PDF would otherwise be swapped for a linked copy under a new key mid-test.
        "extensions.zotmoov.enable_automove": False,
    }
    before = {name: _pref(name, read=True) for name in prefs}
    for name, value in prefs.items():
        _pref(name, value)
    config = load_config(live["config_path"])
    folder = config.linked_attachments
    files = {"stored": folder / "z5-reads-stored.pdf", "linked": folder / "z5-reads-linked.pdf",
             "trashed": folder / "z5-reads-trashed.pdf"}
    for path in files.values():
        with pymupdf.open() as document:
            document.new_page().insert_text((72, 72), path.stem)
            document.save(path)
    text_file = folder / "z5-reads-notes.txt"
    text_file.write_text("not a PDF\n", encoding="utf-8")
    keys = _js(f"""
var item = new Zotero.Item('journalArticle');
item.setField('title', 'Local API read parity');
item.setField('DOI', {json.dumps(STORED_DOI)});
await item.saveTx();
var A = Zotero.Attachments;
var stored = await A.importFromFile({{ file: {json.dumps(str(files["stored"]))}, parentItemID: item.id }});
var text = await A.importFromFile({{ file: {json.dumps(str(text_file))}, parentItemID: item.id }});
var linked = await A.linkFromFile({{ file: {json.dumps(str(files["linked"]))}, parentItemID: item.id }});
var web = await A.linkFromURL({{
    url: 'https://example.org/paper.pdf', parentItemID: item.id, contentType: 'application/pdf', title: 'Web PDF'
}});
var trashed = await A.importFromFile({{ file: {json.dumps(str(files["trashed"]))}, parentItemID: item.id }});
trashed.deleted = true;
await trashed.saveTx();
var note = new Zotero.Item('note');
note.parentID = item.id;
note.setNote('<p>a child note</p>');
await note.saveTx();
var binned = new Zotero.Item('journalArticle');
binned.setField('title', 'Local API read parity, parent in the trash');
await binned.saveTx();
var binnedPdf = await A.importFromFile({{ file: {json.dumps(str(files["stored"]))}, parentItemID: binned.id }});
binned.deleted = true;
await binned.saveTx();
return {{
    parent: item.key, stored: stored.key, text: text.key, linked: linked.key, web: web.key,
    trashed: trashed.key, note: note.key, binned: binned.key, binned_pdf: binnedPdf.key
}};
""")
    yield {"keys": keys, "config": config}
    _js(f"""
for (var key of {json.dumps([keys["parent"], keys["binned"]])}) {{
    var item = Zotero.Items.getByLibraryAndKey(Zotero.Libraries.userLibraryID, key);
    if (item) {{ await item.eraseTx(); }}
}}
return true;
""")
    for path in [*files.values(), text_file]:
        path.unlink(missing_ok=True)
    for name, value in before.items():
        if value is not None:
            _pref(name, value)


def test_reads_go_through_the_local_api(library: dict) -> None:
    caps = zotero_local_api.probe()
    assert caps.enabled is True, caps
    assert caps.writes_supported == (int(str(caps.zotero_version).split(".")[0]) >= 10), caps


def test_file_attachments_match_debug_bridge(library: dict) -> None:
    keys = library["keys"]
    via_api = list_file_attachments(keys["parent"])
    via_bridge = list_file_attachments(keys["parent"], local_api_endpoint=NO_LOCAL_API)
    assert via_api.ok and via_api.source == "local_api", via_api
    assert via_bridge.ok and via_bridge.source == "debug_bridge", via_bridge

    def by_key(entries: list[dict[str, str]]) -> list[tuple[str, str, str]]:
        return sorted((e["key"], e["link_mode"], e["content_type"]) for e in entries)

    assert by_key(via_api.attachments) == by_key(via_bridge.attachments)
    assert {e["key"] for e in via_api.attachments} == {keys["stored"], keys["text"], keys["linked"]}


def test_children_of_a_trashed_parent_match_debug_bridge(library: dict) -> None:
    """The local API hides them unless includeTrashed=1; debug-bridge still lists them."""
    keys = library["keys"]
    via_api = list_file_attachments(keys["binned"])
    via_bridge = list_file_attachments(keys["binned"], local_api_endpoint=NO_LOCAL_API)
    assert via_api.ok and via_api.source == "local_api", via_api
    assert [a["key"] for a in via_api.attachments] == [a["key"] for a in via_bridge.attachments] == [keys["binned_pdf"]]
    rows = zotero_local_api.pdf_attachment_rows(keys["binned"])
    bridge_rows = query_pdf_attachment_rows_live(keys["binned"])
    assert [r["attachment_key"] for r in rows] == [r["attachment_key"] for r in bridge_rows.rows] == [keys["binned_pdf"]]


def test_unknown_parent_is_an_error_on_both_paths(library: dict) -> None:
    for endpoint in (zotero_local_api.DEFAULT_LOCAL_API_ENDPOINT, NO_LOCAL_API):
        result = list_file_attachments("ZZZZ9999", local_api_endpoint=endpoint)
        assert (result.ok, result.error) == (False, "item not found"), endpoint


def test_pdf_rows_match_debug_bridge(library: dict) -> None:
    keys = library["keys"]
    via_api = zotero_local_api.pdf_attachment_rows(keys["parent"])
    via_bridge = query_pdf_attachment_rows_live(keys["parent"])
    assert via_bridge.ok, via_bridge.error

    def rows(entries: list[dict[str, object]]) -> list[tuple[str, str, str]]:
        return sorted((str(r["attachment_key"]), str(r["path"] or ""), str(r["content_type"] or "")) for r in entries)

    assert rows(via_api) == rows(via_bridge.rows)
    assert {r["attachment_key"] for r in via_api} == {keys["stored"], keys["linked"], keys["web"], keys["trashed"]}
    result = check_existing_pdf(keys["parent"], library["config"].zotero_sqlite)
    assert (result["source"], result["live"], result["found"]) == ("local_api", True, True), result


def test_doi_check_matches_debug_bridge(library: dict) -> None:
    keys = library["keys"]
    doi = normalize_doi(STORED_DOI)
    via_bridge = query_doi_rows_live()
    assert via_bridge.ok, via_bridge.error
    assert match_doi_rows(zotero_local_api.doi_rows(doi), doi) == match_doi_rows(via_bridge.rows, doi) == keys["parent"]
    result = check_doi_duplicate(doi.upper(), library["config"].zotero_sqlite)
    assert result == {"key": keys["parent"], "source": "local_api", "live": True}, result
    absent = check_doi_duplicate("10.1000/not.in.this.library", library["config"].zotero_sqlite)
    assert absent == {"key": None, "source": "local_api", "live": True}, absent


def test_stored_attachment_was_not_moved(library: dict) -> None:
    """Guards the fixture: had ZotMoov moved the stored PDF, the comparisons above would be moot."""
    key = library["keys"]["stored"]
    mode = _js(f"""
var a = Zotero.Items.getByLibraryAndKey(Zotero.Libraries.userLibraryID, {json.dumps(key)});
return a ? a.attachmentLinkMode : null;
""")
    assert mode == 0
    assert Path(library["config"].zotero_data_directory, "storage", key).is_dir()
