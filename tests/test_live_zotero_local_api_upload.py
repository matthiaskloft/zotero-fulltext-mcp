"""Z5 spike: does a stored-file upload through the local API end up moved by ZotMoov? Container only.

Measures, on Zotero 10 with ZotMoov's auto-move on (as `run.py` configures it):

1. `POST` a stored (`imported_file`) attachment item, then the three upload steps
   (authorize, bytes to `/api/local/uploads/<key>`, register), right away.
2. The same with a pause longer than ZotMoov's `auto_process_delay` between the attachment item
   and the upload, since ZotMoov queues the item on its "add" event and restarts its timer on
   every "modify" event (`src/01-zotmoov-notify-callback.js`, 1.2.32).

Each case records whether ZotMoov replaced the stored copy with a linked file in its folder, and
the timings, in /work/local_api_upload_findings.json. Write access is granted through the real
authorize endpoint with only the dialog's answer stubbed.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import pymupdf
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
FINDINGS_PATH = Path("/work/local_api_upload_findings.json")
FINDINGS: dict[str, Any] = {}


def _record(name: str, value: Any) -> None:
    FINDINGS[name] = value
    FINDINGS_PATH.write_text(json.dumps(FINDINGS, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _js(script: str) -> Any:
    result = execute_javascript(script, timeout=60)
    assert result.ok, result.error
    return result.result


def _request(method: str, url: str, *, data: bytes | None = None, headers: dict[str, str]) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


@pytest.fixture(scope="module")
def writer(live: dict, tmp_path_factory: pytest.TempPathFactory) -> Any:
    previous = os.environ.get(writes.KEY_FILE_ENV)
    os.environ[writes.KEY_FILE_ENV] = str(tmp_path_factory.mktemp("upload-keys") / "keys.json")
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
    if not caps.writes_supported:
        pytest.skip("local API writes need Zotero 10")
    assert writes.authorize(ENDPOINT).ok
    prefs = _js("""return {
        automove: Zotero.Prefs.get('extensions.zotmoov.enable_automove', true),
        behavior: Zotero.Prefs.get('extensions.zotmoov.file_behavior', true),
        delay: Zotero.Prefs.get('extensions.zotmoov.auto_process_delay', true),
        dst: Zotero.Prefs.get('extensions.zotmoov.dst_dir', true),
    };""")
    _record("zotmoov_prefs", prefs)
    yield writes.LocalApiWriter.connect(ENDPOINT), prefs, live
    _js(f"""
var L = Zotero.Server.LocalAPI;
if (L.__zfmOriginalPrompt) {{ L._promptForAuthorization = L.__zfmOriginalPrompt; delete L.__zfmOriginalPrompt; }}
await L.clearAuthorizations();
L._resetAuthorizeRateLimit();
Zotero.Prefs.set('httpServer.localAPI.enabled', {json.dumps(bool(was_enabled))});
return true;
""")
    if previous is None:
        os.environ.pop(writes.KEY_FILE_ENV, None)
    else:
        os.environ[writes.KEY_FILE_ENV] = previous


def _upload(w: writes.LocalApiWriter, attachment_key: str, pdf: Path) -> dict[str, Any]:
    """The three upload steps; returns each step's status and the elapsed time."""
    data = pdf.read_bytes()
    md5 = hashlib.md5(data).hexdigest()  # noqa: S324 -- Zotero's protocol uses MD5
    auth = {"Zotero-API-Key": w._api_key, "Zotero-Server-ID": w.server_id, "Zotero-API-Version": "3",
            "Content-Type": "application/x-www-form-urlencoded", "If-None-Match": "*"}
    started = time.monotonic()
    form = urllib.parse.urlencode({"md5": md5, "filename": pdf.name, "filesize": len(data),
                                   "mtime": int(pdf.stat().st_mtime * 1000), "contentType": "application/pdf"})
    status, body = _request("POST", f"{ENDPOINT}/users/0/items/{attachment_key}/file", data=form.encode(),
                            headers=auth)
    steps: dict[str, Any] = {"authorize": status}
    assert status == 200, body
    grant = json.loads(body)
    status, body = _request("POST", grant["url"], data=data, headers={"Content-Type": "application/pdf"})
    steps["bytes"] = status
    assert status == 201, body
    register = urllib.parse.urlencode({"upload": grant["uploadKey"]}).encode()
    status, body = _request("POST", f"{ENDPOINT}/users/0/items/{attachment_key}/file", data=register,
                            headers=auth)
    steps["register"] = status
    assert status == 204, body
    steps["upload_seconds"] = round(time.monotonic() - started, 3)
    return steps


def _settle(parent_key: str, stored_key: str, wait: float) -> dict[str, Any]:
    deadline = time.monotonic() + wait
    started = time.monotonic()
    read_errors: list[str] = []  # reads can fail while ZotMoov swaps the attachment
    children: list[dict[str, str]] = []
    while True:
        try:
            children = zotero_local_api.list_file_attachments(parent_key, ENDPOINT)
        except zotero_local_api.LocalApiUnavailable as exc:
            read_errors.append(f"{round(time.monotonic() - started, 2)}s: {str(exc)[:120]}")
            children = []
        linked = [c for c in children if c["link_mode"] == "linked_file"]
        stored_left = any(c["key"] == stored_key for c in children)
        if (linked and not stored_left) or time.monotonic() > deadline:
            return {"children": children, "moved": bool(linked) and not stored_left,
                    "settle_seconds": round(time.monotonic() - started, 3), "read_errors": read_errors}
        time.sleep(0.25)


def _case(writer: Any, tmp_path: Path, name: str, pause: float) -> dict[str, Any]:
    w, prefs, live = writer
    pdf = tmp_path / f"z5-upload-{name}.pdf"
    with pymupdf.open() as document:
        document.new_page().insert_text((72, 72), f"Z5 upload spike {name}")
        document.save(pdf)
    [parent] = w.create_items([{"itemType": "journalArticle", "title": f"Z5 upload {name}"}]).items
    keys = [parent.key]
    try:
        created = w.create_items([{"itemType": "attachment", "parentItem": parent.key, "linkMode": "imported_file",
                                   "title": "PDF", "contentType": "application/pdf"}])
        [attachment] = created.items
        assert attachment.status == "created", created.to_dict()
        keys.append(attachment.key)
        time.sleep(pause)
        steps = _upload(w, attachment.key, pdf)
        outcome = _settle(parent.key, attachment.key, wait=(prefs["delay"] or 1000) / 1000 + 15)
        paths = _js(f"""
var p = Zotero.Items.getByLibraryAndKey(Zotero.Libraries.userLibraryID, {json.dumps(parent.key)});
var out = [];
for (var id of p.getAttachments()) {{
    var a = Zotero.Items.get(id);
    out.push({{key: a.key, linkMode: a.attachmentLinkMode, path: await a.getFilePathAsync()}});
}}
return out;
""")
        result = {"pause_seconds": pause, **steps, **outcome, "file_paths": paths}
        _record(name, result)
        print(f"Z5 upload spike {name}: {json.dumps(result)}", flush=True)
        keys.extend(c["key"] for c in outcome["children"])
        return result
    finally:
        _js(f"""
for (var key of {json.dumps(sorted(set(keys)))}) {{
    var item = Zotero.Items.getByLibraryAndKey(Zotero.Libraries.userLibraryID, key);
    if (item) {{ await item.eraseTx(); }}
}}
return true;
""")


@pytest.mark.parametrize("run", [1, 2, 3])
def test_upload_right_after_creating_the_attachment(writer: Any, tmp_path: Path, run: int) -> None:
    result = _case(writer, tmp_path, f"immediate-{run}", pause=0)
    assert result["register"] == 204
    assert result["moved"], result  # ZotMoov replaced the stored copy with a linked file


def test_upload_at_half_zotmoovs_delay(writer: Any, tmp_path: Path) -> None:
    _, prefs, _ = writer
    result = _case(writer, tmp_path, "half-delay", pause=(prefs["delay"] or 1000) / 2000)
    assert result["register"] == 204
    assert result["moved"], result


def test_upload_after_zotmoovs_delay_has_passed(writer: Any, tmp_path: Path) -> None:
    """Measured, not asserted: on 10.0.8 with ZotMoov 1.2.32 the stored copy stays unmoved."""
    _, prefs, _ = writer
    result = _case(writer, tmp_path, "delayed", pause=(prefs["delay"] or 1000) / 1000 + 2)
    assert result["register"] == 204
