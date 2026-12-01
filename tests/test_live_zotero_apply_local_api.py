"""`zotero-write apply` through the local API gives the generated script's results. Container only.

Write access is granted through the real `/api/local/authorize`, with only the dialog's answer
stubbed (as in `test_live_zotero_local_api_writes.py`). On Zotero 9 the plan must go to
debug-bridge.
"""

from __future__ import annotations

import json
import os
import urllib.request
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from test_live_zotero import live as live  # noqa: F401 -- imported pytest fixture
from test_live_zotero_doi_import import collections as collections  # noqa: F401 -- imported pytest fixture
from zotero_pdf_text import zotero_local_api
from zotero_pdf_text import zotero_local_api_write as writes
from zotero_pdf_text.bibtex import execute_javascript
from zotero_pdf_text.ingestion import ImportCandidate
from zotero_pdf_text.zotero_write import WritePlanRecord, apply_write_plan, generate_zotero_javascript, write_plan

pytestmark = [
    pytest.mark.live_zotero_container,
    pytest.mark.skipif(os.environ.get("ZOTERO_LIVE_CONTAINER") != "1", reason="run in the isolated Zotero container"),
]

ENDPOINT = zotero_local_api.DEFAULT_LOCAL_API_ENDPOINT
CANDIDATE = ImportCandidate(
    title="Apply parity paper", doi="10.1000/z5.apply.parity", year="2021", venue="Parity Journal",
    url="https://example.org/parity", authors="Doe, Jane; Plato; Ann Marie Smith",
)
COMPARED = ("itemType", "title", "DOI", "date", "publicationTitle", "url", "creators")


def _js(script: str) -> Any:
    result = execute_javascript(script, timeout=60)
    assert result.ok, result.error
    return result.result


def _erase(keys: list[str]) -> None:
    _js(f"""
for (var key of {json.dumps(keys)}) {{
    var item = Zotero.Items.getByLibraryAndKey(Zotero.Libraries.userLibraryID, key);
    if (item) {{ await item.eraseTx(); }}
}}
return true;
""")


def _item(key: str) -> dict[str, Any]:
    with urllib.request.urlopen(f"{ENDPOINT}/users/0/items/{key}", timeout=30) as response:
        return json.loads(response.read())["data"]


def _record(operation: str, candidate: ImportCandidate, target: dict[str, str] | None = None,
            risk: str = "low") -> WritePlanRecord:
    return WritePlanRecord(operation=operation, approval_status="approved", risk_level=risk,
                           candidate=candidate, target=target or {}, dedupe={"action": "live test"})


def _apply(tmp_path: Path, records: list[WritePlanRecord]) -> Any:
    plan = tmp_path / "plan.jsonl"
    write_plan(plan, records)
    return apply_write_plan(plan, tmp_path / "apply.js", approve=True)


def _created_key(line: str) -> str:
    assert "CREATED item " in line, line
    return line.rsplit(" ", 1)[-1]


@pytest.fixture(scope="module")
def access(live: dict, tmp_path_factory: pytest.TempPathFactory) -> Any:
    previous = os.environ.get(writes.KEY_FILE_ENV)
    os.environ[writes.KEY_FILE_ENV] = str(tmp_path_factory.mktemp("apply-keys") / "keys.json")
    was_enabled = _js("return Zotero.Prefs.get('httpServer.localAPI.enabled');")
    _js("""
Zotero.Prefs.set('httpServer.localAPI.enabled', true);
var L = Zotero.Server.LocalAPI;
if (L && L._promptForAuthorization) {
    if (!L.__zfmOriginalPrompt) { L.__zfmOriginalPrompt = L._promptForAuthorization; }
    L._promptForAuthorization = async function () { return {allow: true, remember: true}; };
    L._resetAuthorizeRateLimit();
}
return true;
""")
    caps = zotero_local_api.probe(ENDPOINT)
    if caps.writes_supported:
        assert writes.authorize(ENDPOINT).ok
    yield caps
    _js(f"""
var L = Zotero.Server.LocalAPI;
if (L && L.__zfmOriginalPrompt) {{ L._promptForAuthorization = L.__zfmOriginalPrompt; delete L.__zfmOriginalPrompt; }}
if (L && L.clearAuthorizations) {{ await L.clearAuthorizations(); }}
if (L && L._resetAuthorizeRateLimit) {{ L._resetAuthorizeRateLimit(); }}
Zotero.Prefs.set('httpServer.localAPI.enabled', {json.dumps(bool(was_enabled))});
return true;
""")
    if previous is None:
        os.environ.pop(writes.KEY_FILE_ENV, None)
    else:
        os.environ[writes.KEY_FILE_ENV] = previous


def _require_writes(access: Any) -> None:
    if not access.writes_supported:
        pytest.skip("local API writes need Zotero 10")


def test_pre_10_plans_go_to_debug_bridge(access: Any, tmp_path: Path) -> None:
    if access.writes_supported:
        pytest.skip("Zotero 10+ applies through the local API; covered below")
    result = _apply(tmp_path, [_record("create_item", CANDIDATE)])
    assert result.via == "debug_bridge", result
    key = _created_key(str(result.instructions))
    _erase([key])


def test_create_matches_the_script(access: Any, tmp_path: Path) -> None:
    _require_writes(access)
    record = _record("create_item", CANDIDATE)
    script_lines = _js(generate_zotero_javascript([record])).splitlines()
    script_key = _created_key(script_lines[-1])
    by_script = _item(script_key)
    _erase([script_key])
    result = _apply(tmp_path, [record])
    assert result.via == "local_api" and not result.auto_run_timed_out, result
    api_key = _created_key(result.results[-1])
    try:
        by_api = _item(api_key)
        assert {f: by_api.get(f) for f in COMPARED} == {f: by_script.get(f) for f in COMPARED}
        assert [line.replace(api_key, "K") for line in result.results] == [
            line.replace(script_key, "K") for line in script_lines]
    finally:
        _erase([api_key])


def test_duplicates_are_skipped_in_the_library_and_within_the_run(access: Any, tmp_path: Path) -> None:
    _require_writes(access)
    first = _apply(tmp_path, [_record("create_item", CANDIDATE)])
    key = _created_key(first.results[-1])
    try:
        again = _apply(tmp_path, [
            _record("create_item", CANDIDATE),
            _record("create_item", ImportCandidate(title="Apply twin")),
            _record("create_item", ImportCandidate(title=" apply TWIN")),
        ])
        assert again.results[0] == f"create_item: SKIP existing item {key}"
        twin = _created_key(again.results[1])
        assert again.results[2] == f"create_item: SKIP existing item {twin}"
        _erase([twin])
    finally:
        _erase([key])


def test_update_metadata_matches_the_script_rules(access: Any, tmp_path: Path) -> None:
    """The container's script tests, through the local API: blank fields kept, venue per type,
    other creator types kept, the primary creator type used."""
    _require_writes(access)
    made = _js("""
const made = {};
for (const [name, type, creators] of [
    ["conference", "conferencePaper", [["Old", "Author", "author"], ["Ed", "Itor", "editor"]]],
    ["book", "book", [["Old", "Author", "author"], ["Ed", "Itor", "editor"]]],
    ["program", "computerProgram", [["Old", "Programmer", "programmer"], ["Con", "Tributor", "contributor"]]],
]) {
    const item = new Zotero.Item(type);
    item.setField('title', 'Update fixture ' + name);
    item.setField('date', '2019-05-06');
    item.setCreators(creators.map(([f, l, t]) => ({firstName: f, lastName: l, creatorType: t})));
    await item.saveTx();
    made[name] = item.key;
}
return made;
""")
    try:
        result = _apply(tmp_path, [
            _record("update_metadata", ImportCandidate(title="Updated title", authors="Smith, John",
                                                       venue="Fixture Venue"),
                    target={"zotero_parent_key": key}, risk="medium")
            for key in made.values()
        ])
        assert result.via == "local_api", result
        program = made["program"]
        # computerProgram has no venue field; the script warns the same way.
        assert result.results == [
            f"UPDATED {made['conference']}", f"UPDATED {made['book']}",
            f'WARN {program}: field "publicationTitle" is not valid for item type computerProgram; skipped',
            f"UPDATED {program}",
        ], result.results
        state = {name: _item(key) for name, key in made.items()}
        for name in ("conference", "book"):
            item = state[name]
            assert item["title"] == "Updated title" and item["date"].startswith("2019-05-06"), item
            assert (item.get("proceedingsTitle") or item.get("publisher")) == "Fixture Venue", item
            assert [(c["creatorType"], c["lastName"]) for c in item["creators"]] == [
                ("author", "Smith"), ("editor", "Itor")], item
        assert [(c["creatorType"], c["lastName"]) for c in state["program"]["creators"]] == [
            ("programmer", "Smith"), ("contributor", "Tributor")]
    finally:
        _erase(list(made.values()))


def test_trash_item_moves_to_the_trash(access: Any, tmp_path: Path) -> None:
    _require_writes(access)
    key = _js("""
const item = new Zotero.Item('book');
item.setField('title', 'Apply trash fixture');
await item.saveTx();
return item.key;
""")
    try:
        result = _apply(tmp_path, [_record("trash_item", ImportCandidate(),
                                           target={"zotero_parent_key": key}, risk="destructive")])
        assert result.results == [f"TRASHED {key}"], result
        assert _item(key).get("deleted") is True
    finally:
        _erase([key])


# ---------------------------------------------------------------------------
# link_pdf and create_item_with_linked_pdf: a POSTed linked_file vs. linkFromFile
# ---------------------------------------------------------------------------

LINK_SETTLE_SECONDS = 4  # past the container's 1 s ZotMoov delay: did ZotMoov touch the link?


def _parent(title: str) -> str:
    return str(_js(f"""
const item = new Zotero.Item('journalArticle');
item.setField('title', {json.dumps(title)});
await item.saveTx();
return item.key;
"""))


def _links(parent_key: str) -> list[dict[str, Any]]:
    return list(_js(f"""
var p = Zotero.Items.getByLibraryAndKey(Zotero.Libraries.userLibraryID, {json.dumps(parent_key)});
var out = [];
for (var id of p.getAttachments()) {{
    var a = Zotero.Items.get(id);
    out.push({{linkMode: a.attachmentLinkMode, stored: a.attachmentPath, path: a.getFilePath(),
               title: a.getField('title'), contentType: a.attachmentContentType}});
}}
return out;
"""))


@pytest.mark.parametrize("where", ["base_dir", "outside"])
def test_link_pdf_matches_link_from_file(access: Any, tmp_path: Path, where: str) -> None:
    """Inside the linked base directory Zotero stores `attachments:…`; outside, the absolute path."""
    import time

    _require_writes(access)
    folder = Path("/work/linked") if where == "base_dir" else tmp_path
    pdf = folder / f"apply-link-{where}.pdf"
    pdf.write_bytes(b"%PDF-1.4\n% apply link parity\n%%EOF\n")
    states, keys = {}, []
    try:
        for via in ("script", "local_api"):
            parent = _parent(f"Apply link parity {where} {via}")
            keys.append(parent)
            record = _record("link_pdf", replace(CANDIDATE, pdf_path=str(pdf)),
                             target={"zotero_parent_key": parent})
            record = replace(record, pdf_strategy="link_local_pdf")
            if via == "script":
                lines = str(_js(generate_zotero_javascript([record]))).splitlines()
            else:
                result = _apply(tmp_path, [record])
                assert result.via == "local_api", result
                lines = result.results
            assert lines == [f"LINKED {parent} -> {pdf.name}"], lines
            time.sleep(LINK_SETTLE_SECONDS)
            states[via] = _links(parent)
            assert pdf.exists(), "the linked file must stay where it is"
            again = _apply(tmp_path, [record])  # same title and file: skipped on either route
            assert again.results == [f"SKIP existing attachment {parent} -> {pdf.name}"], again
        assert states["local_api"] == states["script"], states
        [link] = states["script"]
        assert link["linkMode"] == 2 and link["path"] == str(pdf)
        assert link["stored"] == (f"attachments:{pdf.name}" if where == "base_dir" else str(pdf))
    finally:
        _erase(keys)
        pdf.unlink(missing_ok=True)


def test_create_item_with_linked_pdf(access: Any, tmp_path: Path) -> None:
    _require_writes(access)
    pdf = Path("/work/linked/apply-create-link.pdf")
    pdf.write_bytes(b"%PDF-1.4\n% apply create link\n%%EOF\n")
    record = replace(_record("create_item_with_linked_pdf", replace(CANDIDATE, pdf_path=str(pdf))),
                     pdf_strategy="link_local_pdf")
    result = _apply(tmp_path, [record])
    key = _created_key(result.results[0])
    try:
        assert result.via == "local_api" and result.results == [
            f"create_item_with_linked_pdf: CREATED item {key}", f"LINKED {key} -> {pdf.name}"], result
        [link] = _links(key)
        assert (link["linkMode"], link["path"], link["title"]) == (2, str(pdf), pdf.name)
    finally:
        _erase([key])
        pdf.unlink(missing_ok=True)


def test_pre_10_link_pdf_goes_to_debug_bridge(access: Any, tmp_path: Path) -> None:
    if access.writes_supported:
        pytest.skip("Zotero 10+ links through the local API; covered above")
    pdf = tmp_path / "pre10.pdf"
    pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
    parent = _parent("Apply link pre-10")
    try:
        record = replace(_record("link_pdf", replace(CANDIDATE, pdf_path=str(pdf)),
                                 target={"zotero_parent_key": parent}), pdf_strategy="link_local_pdf")
        result = _apply(tmp_path, [record])
        assert result.via == "debug_bridge" and f"LINKED {parent}" in str(result.instructions), result
    finally:
        _erase([parent])


# ---------------------------------------------------------------------------
# metadata_strategy zotero_identifier: Zotero's translators through the connector
# ---------------------------------------------------------------------------

IDENTIFIER_DOI, IDENTIFIER_RECORD = "10.3233/SW-140134", "crossref_10.3233_SW-140134.xml"


def _selected_row() -> str:
    return str(_js("""
var zp = Zotero.getActiveZoteroPane();
return zp && zp.collectionsView ? zp.collectionsView.selectedTreeRow.id : Zotero.Prefs.get('lastViewedFolder');
"""))


def _identifier_record(pdf: Path) -> WritePlanRecord:
    candidate = ImportCandidate(title="Supplied identifier title", doi=f"https://doi.org/{IDENTIFIER_DOI}",
                                authors="Supplied, Author", pdf_path=str(pdf))
    return replace(_record("create_item_with_linked_pdf", candidate), pdf_strategy="link_local_pdf",
                   metadata_strategy="zotero_identifier")


def test_identifier_row_imports_with_zoteros_translator(access: Any, tmp_path: Path, collections: dict) -> None:
    """The item equals Zotero's own import of the record, sits in the library root although a
    collection is selected, gets the PDF, and the selection in Zotero's window stays as it was."""
    from test_live_zotero_doi_import import _comparable, _fetch, _reference, _select

    _require_writes(access)
    _select(f"C{collections['parent']}")
    pdf = Path("/work/linked/apply-identifier.pdf")
    pdf.write_bytes(b"%PDF-1.4\n% apply identifier\n%%EOF\n")
    record = _identifier_record(pdf)
    keys: list[str] = []
    try:
        with patch("zotero_pdf_text.doi_import.fetch_doi_record", side_effect=_fetch(IDENTIFIER_RECORD)):
            result = _apply(tmp_path, [record])
        assert result.via == "local_api" and not result.local_api_error, result
        key = result.results[0].split()[3]
        keys.append(key)
        assert result.results == [
            f"create_item_with_linked_pdf: CREATED item {key} from Zotero identifier lookup",
            f"LINKED {key} -> {pdf.name}",
        ], result.results
        assert _selected_row() == f"C{collections['parent']}"
        imported = _item(key)
        assert imported["collections"] == []
        assert imported["title"] != "Supplied identifier title"
        [link] = _links(key)
        assert (link["linkMode"], link["path"]) == (2, str(pdf))

        reference = _reference((Path(__file__).parent / "fixtures" / "doi_records" / IDENTIFIER_RECORD)
                               .read_text(encoding="utf-8"), "Crossref Unixref XML")
        by_import = _js(f"""
var item = Zotero.Items.getByLibraryAndKey(Zotero.Libraries.userLibraryID, {json.dumps(key)});
var json = item.toJSON(); json.childNotes = item.getNotes().length; return json;
""")
        assert _comparable(by_import) == _comparable(reference)

        with patch("zotero_pdf_text.doi_import.fetch_doi_record", side_effect=AssertionError("imported twice")):
            again = _apply(tmp_path, [record])
        assert again.results == [f"create_item_with_linked_pdf: SKIP existing item {key}",
                                 f"SKIP existing attachment {key} -> {pdf.name}"], again.results
    finally:
        for key in keys:
            _js(f"""
var item = Zotero.Items.getByLibraryAndKey(Zotero.Libraries.userLibraryID, {json.dumps(key)});
if (item) {{ for (var id of item.getNotes().concat(item.getAttachments())) {{ await Zotero.Items.get(id).eraseTx(); }}
             await item.eraseTx(); }}
return true;
""")
        pdf.unlink(missing_ok=True)


def test_identifier_row_without_record_falls_back(access: Any, tmp_path: Path) -> None:
    from zotero_pdf_text import doi_import

    _require_writes(access)

    def unknown(doi: str) -> Any:
        raise doi_import._Refused(f"doi.org does not know the DOI {doi}", no_record=True)

    record = replace(_record("create_item", ImportCandidate(title="Apply fallback paper", doi="10.1000/z5.no.record")),
                     metadata_strategy="zotero_identifier")
    with patch("zotero_pdf_text.doi_import.fetch_doi_record", side_effect=unknown):
        result = _apply(tmp_path, [record])
    assert result.via == "local_api", result
    key = _created_key(result.results[-1])
    try:
        assert result.results[0].startswith("WARN identifier lookup returned no item for 10.1000/z5.no.record")
        assert _item(key)["title"] == "Apply fallback paper"
    finally:
        _erase([key])
