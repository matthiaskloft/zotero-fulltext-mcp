"""`zotero-write apply` through the local API gives the generated script's results. Container only.

Write access is granted through the real `/api/local/authorize`, with only the dialog's answer
stubbed (as in `test_live_zotero_local_api_writes.py`). On Zotero 9 the plan must go to
debug-bridge.
"""

from __future__ import annotations

import json
import os
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from test_live_zotero import live as live  # noqa: F401 -- imported pytest fixture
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
