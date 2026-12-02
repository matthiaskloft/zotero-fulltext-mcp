"""import-doi through /connector/import against a real Zotero. Container only.

The container has no internet, so doi.org's answer comes from fixtures/doi_records (real records).
Each import is compared with the item Zotero's own import translator makes from the same record
when debug-bridge names the translator explicitly, as the DOI Content Negotiation translator does.
That checks the two things the connector route adds: Zotero's detection picks the same translator,
and the connector saves the same fields.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from test_live_zotero import live as live  # noqa: F401 -- imported pytest fixture
from zotero_pdf_text import doi_import
from zotero_pdf_text.bibtex import execute_javascript
from zotero_pdf_text.doi_import import DoiRecord, import_doi

pytestmark = [
    pytest.mark.live_zotero_container,
    pytest.mark.skipif(os.environ.get("ZOTERO_LIVE_CONTAINER") != "1", reason="run in the isolated Zotero container"),
]

RECORDS = Path(__file__).resolve().parent / "fixtures" / "doi_records"
TRANSLATOR_IDS = {
    doi_import.CROSSREF: "93514073-b541-4e02-9180-c36d2f3bb401",
    doi_import.DATACITE: "b5b5808b-1c61-473d-9a02-e1f5ba7b8eef",
    doi_import.CSL: "bc03b4fe-436d-4a1f-ba59-de4d2d7a63f7",
}
CASES = [
    ("10.3233/SW-140134", "crossref_10.3233_SW-140134.xml"),
    ("10.48550/arXiv.1706.03762", "datacite_10.48550_arXiv.1706.03762.json"),
    ("10.1400/228054", "csl_10.1400_228054.json"),
    ("10.2788/14231", "csl_10.2788_14231.json"),
]
# Differ by construction: identity, timestamps, where the item is filed.
IGNORED = {"key", "version", "dateAdded", "dateModified", "libraryCatalog", "collections", "relations"}


def _js(script: str) -> Any:
    result = execute_javascript(script, timeout=60)
    assert result.ok, result.error
    return result.result


def _fetch(name: str):
    text = (RECORDS / name).read_text(encoding="utf-8")
    return lambda _doi: DoiRecord(text=text, content_type="text/plain")


def _select(tree_id: str) -> None:
    """Select a row in Zotero's window, or set the target the connector uses when none is open."""
    _js(f"""
var zp = Zotero.getActiveZoteroPane();
if (zp && zp.collectionsView) {{ await zp.collectionsView.selectByID({json.dumps(tree_id)}); }}
else {{ Zotero.Prefs.set('lastViewedFolder', {json.dumps(tree_id)}); }}
return true;
""")


def _item_json(key: str) -> dict[str, Any]:
    return _js(f"""
var item = Zotero.Items.getByLibraryAndKey(Zotero.Libraries.userLibraryID, {json.dumps(key)});
if (!item) return null;
var json = item.toJSON();
json.collectionIDs = item.getCollections();
json.childNotes = item.getNotes().length;
return json;
""")


def _reference(text: str, translator: str) -> dict[str, Any]:
    """Save the record with the named import translator, return its JSON, erase it again."""
    return _js(f"""
var t = new Zotero.Translate.Import();
t.setString({json.dumps(text)});
t.setTranslator({json.dumps(TRANSLATOR_IDS[translator])});
var items = await t.translate({{ libraryID: Zotero.Libraries.userLibraryID, forceTagType: 1 }});
var item = items.find(function (i) {{ return i.isRegularItem(); }});
var json = item.toJSON();
json.childNotes = item.getNotes().length;
for (var i of items) {{ await i.eraseTx(); }}
return json;
""")


def _erase(key: str) -> None:
    _js(f"""
var item = Zotero.Items.getByLibraryAndKey(Zotero.Libraries.userLibraryID, {json.dumps(key)});
if (item) {{ for (var id of item.getNotes()) {{ await Zotero.Items.get(id).eraseTx(); }} await item.eraseTx(); }}
return true;
""")


def _comparable(item: dict[str, Any]) -> dict[str, Any]:
    data = {k: v for k, v in item.items() if k not in IGNORED | {"collectionIDs", "tags"}}
    data["tags"] = sorted(tag["tag"] for tag in item.get("tags", []))
    # Better BibTeX keeps keys unique, so the reference copy of a paper gets "...2015a" while the
    # imported one still exists. Compare without that suffix, so a wrong key still fails. Only a
    # letter after the year counts as suffix; every fixture record has a year.
    data["citationKey"] = re.sub(r"(?<=\d)[a-z]$", "", item.get("citationKey", ""))
    return data


@pytest.fixture
def collections(live: dict) -> Any:
    ids = _js("""
var parent = new Zotero.Collection({ name: 'ZFM DOI parent', libraryID: Zotero.Libraries.userLibraryID });
await parent.saveTx();
var child = new Zotero.Collection({ name: 'ZFM DOI child', libraryID: Zotero.Libraries.userLibraryID, parentID: parent.id });
await child.saveTx();
return { parent: parent.id, child: child.id };
""")
    yield ids
    _select(f"L{_js('return Zotero.Libraries.userLibraryID;')}")
    _js(f"""
for (var id of [{ids['child']}, {ids['parent']}]) {{ var c = Zotero.Collections.get(id); if (c) {{ await c.eraseTx(); }} }}
return true;
""")


@pytest.mark.parametrize("doi,record", CASES, ids=[c[1].split("_")[0] + "-" + c[0] for c in CASES])
def test_connector_import_equals_zoteros_translator(live: dict, doi: str, record: str) -> None:
    _select(f"L{_js('return Zotero.Libraries.userLibraryID;')}")
    text = (RECORDS / record).read_text(encoding="utf-8")
    result = import_doi(doi, fetch=_fetch(record))
    try:
        assert (result.outcome, bool(result.item_key)) == ("imported", True), result
        assert result.save_target["collection"] is None
        imported = _item_json(result.item_key)
        assert imported["title"] and imported["creators"] and imported["DOI" if "DOI" in imported else "extra"]
        reference = _reference(text, result.translator)
        assert _comparable(imported) == _comparable(reference)
        assert imported["collectionIDs"] == []
    finally:
        if result.item_key:
            _erase(result.item_key)


def test_selected_collection_and_collection_option(live: dict, collections: dict) -> None:
    doi, record = CASES[0]
    _select(f"C{collections['parent']}")
    first = import_doi(doi, fetch=_fetch(record))
    try:
        assert first.outcome == "imported", first
        assert first.save_target["collection"] == "ZFM DOI parent"
        assert _item_json(first.item_key)["collectionIDs"] == [collections["parent"]]
    finally:
        if first.item_key:
            _erase(first.item_key)

    second = import_doi(doi, fetch=_fetch(record), collection="ZFM DOI parent/ZFM DOI child")
    try:
        assert (second.ok, second.outcome, second.save_target.get("collection_applied")) == (True, "imported", True), second
        assert second.save_target["collection"] == "ZFM DOI parent/ZFM DOI child"
        item = _item_json(second.item_key)
        assert item is not None and item["collectionIDs"] == [collections["child"]]
        assert item["key"] == second.item_key
    finally:
        if second.item_key:
            _erase(second.item_key)


def test_cli_imports_and_finds_the_item_again(live: dict, tmp_path: Path) -> None:
    from contextlib import redirect_stdout
    import io

    from zotero_pdf_text.cli import main

    doi, record = CASES[1]
    _select(f"L{_js('return Zotero.Libraries.userLibraryID;')}")
    config = live["config_path"]
    out = io.StringIO()
    with (
        patch("zotero_pdf_text.doi_import.fetch_doi_record", side_effect=_fetch(record)),
        redirect_stdout(out),
    ):
        rc = main(["import-doi", "--doi", doi, "--config", str(config)])
    report = json.loads(out.getvalue())
    try:
        assert rc == 0, report
        assert (report["status"], report["key_source"], report["translator"]) == ("imported", "created_item", doi_import.DATACITE)
        again = io.StringIO()
        with (
            patch("zotero_pdf_text.doi_import.fetch_doi_record", side_effect=AssertionError("imported twice")),
            redirect_stdout(again),
        ):
            assert main(["import-doi", "--doi", doi, "--config", str(config)]) == 0
        assert json.loads(again.getvalue())["key"] == report["key"]
    finally:
        _erase(report["key"])
