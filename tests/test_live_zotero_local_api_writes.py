"""Local API writes in a real Zotero: authorization, item creation, trash. Container only.

Authorization goes through the real `POST /api/local/authorize`. Only the dialog's answer is
stubbed, through Zotero's own test hook `Zotero.Server.LocalAPI._promptForAuthorization`, because
the container has no one to click. The hook, the rate limit and Zotero's key list are restored
afterwards. On Zotero 9 the tests check that nothing is attempted.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from test_live_zotero import live as live  # noqa: F401 -- imported pytest fixture
from zotero_pdf_text import zotero_local_api
from zotero_pdf_text import zotero_local_api_write as writes
from zotero_pdf_text.bibtex import execute_javascript

pytestmark = [
    pytest.mark.live_zotero_container,
    pytest.mark.skipif(os.environ.get("ZOTERO_LIVE_CONTAINER") != "1", reason="run in the isolated Zotero container"),
]

ENDPOINT = zotero_local_api.DEFAULT_LOCAL_API_ENDPOINT
# Zotero.Prompt.confirm's button index: 0 Allow, 1 Always Allow, 2 Deny.
ANSWERS = {"allow": "{allow: true, remember: false}", "always": "{allow: true, remember: true}",
           "deny": "{allow: false, remember: false}"}


def _js(script: str) -> Any:
    result = execute_javascript(script, timeout=60)
    assert result.ok, result.error
    return result.result


def _answer_dialog(choice: str) -> None:
    _js(f"""
var L = Zotero.Server.LocalAPI;
if (!L.__zfmOriginalPrompt) {{ L.__zfmOriginalPrompt = L._promptForAuthorization; }}
L._promptForAuthorization = async function () {{ return {ANSWERS[choice]}; }};
L._resetAuthorizeRateLimit();
return true;
""")


def _get(path: str) -> tuple[int, Any]:
    try:
        with urllib.request.urlopen(f"{ENDPOINT}/{path}", timeout=30) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, None


@pytest.fixture(scope="module")
def zotero(live: dict, tmp_path_factory: pytest.TempPathFactory) -> Any:
    key_file = tmp_path_factory.mktemp("local-api") / "keys.json"
    previous_key_file = os.environ.get(writes.KEY_FILE_ENV)
    os.environ[writes.KEY_FILE_ENV] = str(key_file)
    was_enabled = _js("return Zotero.Prefs.get('httpServer.localAPI.enabled');")
    _js("Zotero.Prefs.set('httpServer.localAPI.enabled', true); return true;")
    caps = zotero_local_api.probe(ENDPOINT)
    yield {"caps": caps, "key_file": key_file}
    _js(f"""
var L = Zotero.Server.LocalAPI;
if (L.__zfmOriginalPrompt) {{ L._promptForAuthorization = L.__zfmOriginalPrompt; delete L.__zfmOriginalPrompt; }}
if (L.clearAuthorizations) {{ await L.clearAuthorizations(); }}
if (L._resetAuthorizeRateLimit) {{ L._resetAuthorizeRateLimit(); }}
Zotero.Prefs.set('httpServer.localAPI.enabled', {json.dumps(bool(was_enabled))});
return true;
""")
    if previous_key_file is None:
        os.environ.pop(writes.KEY_FILE_ENV, None)
    else:
        os.environ[writes.KEY_FILE_ENV] = previous_key_file


@pytest.fixture(scope="module")
def created_keys(zotero: dict) -> Any:
    keys: list[str] = []
    yield keys
    if keys:
        _js(f"""
for (var key of {json.dumps(keys)}) {{
    var item = Zotero.Items.getByLibraryAndKey(Zotero.Libraries.userLibraryID, key);
    if (item) {{ await item.eraseTx(); }}
}}
return true;
""")


def _require_writes(zotero: dict) -> None:
    if not zotero["caps"].writes_supported:
        pytest.skip("local API writes need Zotero 10")


def test_pre_10_refuses_before_sending_anything(zotero: dict) -> None:
    if zotero["caps"].writes_supported:
        pytest.skip("Zotero 10+ supports writes; covered below")
    assert writes.authorize(ENDPOINT).outcome == "unavailable"
    with pytest.raises(writes.LocalApiWriteError) as raised:
        writes.LocalApiWriter.connect(ENDPOINT)
    assert raised.value.outcome == writes.NOT_APPLIED
    assert not Path(zotero["key_file"]).exists()


def test_deny_and_allow_once_store_nothing(zotero: dict) -> None:
    _require_writes(zotero)
    _answer_dialog("deny")
    assert writes.authorize(ENDPOINT).outcome == "denied"
    _answer_dialog("allow")
    result = writes.authorize(ENDPOINT)
    assert result.outcome == "single_use", result
    assert writes.stored_key(zotero["caps"].server_id) is None


def test_single_use_key_is_consumed_by_its_first_write(zotero: dict, created_keys: list[str]) -> None:
    """Zotero's own behaviour, which is why only 'Always Allow' keys are kept."""
    _require_writes(zotero)
    _answer_dialog("allow")
    request = urllib.request.Request(
        f"{ENDPOINT}/local/authorize", data=json.dumps({"appName": "z5 single-use check"}).encode(),
        headers={"Content-Type": "application/json", "Zotero-Server-ID": zotero["caps"].server_id}, method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        key = json.loads(response.read())["key"]
    writer = writes.LocalApiWriter(ENDPOINT, zotero["caps"].server_id, key, zotero["caps"].zotero_version)
    first = writer.create_items([{"itemType": "note", "note": "<p>z5 single-use</p>"}])
    created_keys.extend(item.key for item in first.items)
    assert first.ok, first.to_dict()
    with pytest.raises(writes.LocalApiWriteError) as raised:
        writer.create_items([{"itemType": "note", "note": "<p>z5 second</p>"}])
    assert (raised.value.outcome, raised.value.status) == (writes.NOT_APPLIED, 401)


def test_always_allow_is_stored_and_connects(zotero: dict) -> None:
    _require_writes(zotero)
    _answer_dialog("always")
    result = writes.authorize(ENDPOINT)
    assert result.ok, result
    assert writes.stored_key(zotero["caps"].server_id)
    writer = writes.LocalApiWriter.connect(ENDPOINT)
    assert writer.server_id == zotero["caps"].server_id


def test_create_items_and_a_retry_cannot_duplicate(zotero: dict, created_keys: list[str]) -> None:
    _require_writes(zotero)
    writer = writes.LocalApiWriter.connect(ENDPOINT)
    items = [
        {"itemType": "journalArticle", "title": "Z5 write A", "DOI": "10.1000/z5.write.a",
         "creators": [{"creatorType": "author", "firstName": "Ann", "lastName": "Example"}]},
        {"itemType": "book", "title": "Z5 write B"},
    ]
    first = writer.create_items(items)
    keys = [item.key for item in first.items]
    created_keys.extend(keys)
    assert first.ok and [i.status for i in first.items] == ["created", "created"], first.to_dict()
    retry = writer.create_items([{**item, "key": key} for item, key in zip(items, keys)])
    assert [(i.status, i.code) for i in retry.items] == [("failed", 412), ("failed", 412)], retry.to_dict()
    for key, item in zip(keys, items):
        status, data = _get(f"users/0/items/{key}")
        assert status == 200 and data["data"]["title"] == item["title"]
    status, found = _get("users/0/items?q=Z5%20write%20A")
    assert status == 200 and [entry["key"] for entry in found].count(keys[0]) == 1


def test_trash_is_recoverable_and_stale_versions_are_refused(zotero: dict, created_keys: list[str]) -> None:
    _require_writes(zotero)
    writer = writes.LocalApiWriter.connect(ENDPOINT)
    [item] = writer.create_items([{"itemType": "book", "title": "Z5 trash me"}]).items
    created_keys.append(item.key)
    status, data = _get(f"users/0/items/{item.key}")
    assert status == 200
    version = int(data["version"])
    writer.trash_item(item.key, version)
    status, data = _get(f"users/0/items/{item.key}")
    assert status == 200 and data["data"].get("deleted") is True, data
    status, trash = _get("users/0/items/trash")
    assert item.key in [entry["key"] for entry in trash]
    with pytest.raises(writes.LocalApiWriteError) as raised:
        writer.patch_item(item.key, {"title": "stale"}, version)
    assert (raised.value.outcome, raised.value.status) == (writes.NOT_APPLIED, 412)
