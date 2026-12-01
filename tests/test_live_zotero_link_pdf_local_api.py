"""`link-pdf --file` through the local API ends like the debug-bridge path. Container only.

On Zotero 10 the same PDF is attached to the same parent twice, once through debug-bridge (link,
then ZotMoov's move()) and once through the local API (upload, then ZotMoov's auto-move), and the
final attachments are compared. With ZotMoov's default 5 s delay, a 10 MB PDF must still be
moved after a local API upload, and a 30 MB PDF must go through debug-bridge. On Zotero 9 the command must use debug-bridge. Write access is granted through
the real authorize endpoint with only the dialog's answer stubbed.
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
from zotero_pdf_text import zotero_local_api_write as writes
from zotero_pdf_text.bibtex import execute_javascript, link_local_pdf

pytestmark = [
    pytest.mark.live_zotero_container,
    pytest.mark.skipif(os.environ.get("ZOTERO_LIVE_CONTAINER") != "1", reason="run in the isolated Zotero container"),
]

ENDPOINT = zotero_local_api.DEFAULT_LOCAL_API_ENDPOINT
ZOTMOOV_DEFAULT_DELAY_MS = 5000


def _js(script: str) -> Any:
    result = execute_javascript(script, timeout=60)
    assert result.ok, result.error
    return result.result


def _write_pdf(path: Path, label: str, padding: int = 0) -> None:
    with pymupdf.open() as document:
        document.new_page().insert_text((72, 72), label)
        document.save(path)
    if padding:
        with path.open("ab") as handle:  # bytes after %%EOF: still a readable PDF, only bigger
            handle.write(b"%" + os.urandom(padding))


def _attachments(parent_key: str) -> list[dict[str, Any]]:
    return _js(f"""
var p = Zotero.Items.getByLibraryAndKey(Zotero.Libraries.userLibraryID, {json.dumps(parent_key)});
var out = [];
for (var id of p.getAttachments()) {{
    var a = Zotero.Items.get(id);
    out.push({{key: a.key, linkMode: a.attachmentLinkMode, path: await a.getFilePathAsync(),
               title: a.getField('title'), contentType: a.attachmentContentType}});
}}
return out;
""")


def _remove_attachments(parent_key: str) -> None:
    for attachment in _attachments(parent_key):
        if attachment["path"]:
            Path(attachment["path"]).unlink(missing_ok=True)
    _js(f"""
var p = Zotero.Items.getByLibraryAndKey(Zotero.Libraries.userLibraryID, {json.dumps(parent_key)});
for (var id of p.getAttachments()) {{ await Zotero.Items.get(id).eraseTx(); }}
return true;
""")


@pytest.fixture(scope="module")
def access(live: dict, tmp_path_factory: pytest.TempPathFactory) -> Any:
    previous = os.environ.get(writes.KEY_FILE_ENV)
    os.environ[writes.KEY_FILE_ENV] = str(tmp_path_factory.mktemp("link-keys") / "keys.json")
    before = _js("""return {
        api: Zotero.Prefs.get('httpServer.localAPI.enabled'),
        delay: Zotero.Prefs.get('extensions.zotmoov.auto_process_delay', true),
    };""")
    _js(f"""
Zotero.Prefs.set('httpServer.localAPI.enabled', true);
Zotero.Prefs.set('extensions.zotmoov.auto_process_delay', {ZOTMOOV_DEFAULT_DELAY_MS}, true);
var L = Zotero.Server.LocalAPI;
if (L && L._promptForAuthorization) {{
    if (!L.__zfmOriginalPrompt) {{ L.__zfmOriginalPrompt = L._promptForAuthorization; }}
    L._promptForAuthorization = async function () {{ return {{allow: true, remember: true}}; }};
    L._resetAuthorizeRateLimit();
}}
return true;
""")
    caps = zotero_local_api.probe(ENDPOINT)
    if caps.writes_supported:
        assert writes.authorize(ENDPOINT).ok
    parent = _js("""
const item = new Zotero.Item('journalArticle');
item.setField('title', 'Link parity paper');
item.setCreators([{firstName: 'Jane', lastName: 'Doe', creatorType: 'author'}]);
item.setField('date', '2022');
await item.saveTx();
return item.key;
""")
    yield {"caps": caps, "parent": parent, "folder": tmp_path_factory.mktemp("link-src")}
    _remove_attachments(parent)
    _js(f"""
await Zotero.Items.getByLibraryAndKey(Zotero.Libraries.userLibraryID, {json.dumps(parent)}).eraseTx();
var L = Zotero.Server.LocalAPI;
if (L && L.__zfmOriginalPrompt) {{ L._promptForAuthorization = L.__zfmOriginalPrompt; delete L.__zfmOriginalPrompt; }}
if (L && L.clearAuthorizations) {{ await L.clearAuthorizations(); }}
if (L && L._resetAuthorizeRateLimit) {{ L._resetAuthorizeRateLimit(); }}
Zotero.Prefs.set('httpServer.localAPI.enabled', {json.dumps(bool(before["api"]))});
Zotero.Prefs.set('extensions.zotmoov.auto_process_delay', {json.dumps(before["delay"])}, true);
return true;
""")
    if previous is None:
        os.environ.pop(writes.KEY_FILE_ENV, None)
    else:
        os.environ[writes.KEY_FILE_ENV] = previous


def test_pre_10_links_through_debug_bridge(access: dict) -> None:
    if access["caps"].writes_supported:
        pytest.skip("Zotero 10+ links through the local API; covered below")
    source = access["folder"] / "paper.pdf"
    _write_pdf(source, "pre-10")
    result = link_local_pdf(access["parent"], str(source))
    try:
        assert (result.via, result.outcome, result.ok) == ("debug_bridge", "attached", True), result
    finally:
        _remove_attachments(access["parent"])


def test_local_api_ends_like_debug_bridge(access: dict) -> None:
    if not access["caps"].writes_supported:
        pytest.skip("local API writes need Zotero 10")
    parent, source = access["parent"], access["folder"] / "paper.pdf"
    finals = {}
    for via in ("debug_bridge", "local_api"):
        _write_pdf(source, "parity")  # the bridge path's ZotMoov move deletes the source
        result = link_local_pdf(parent, str(source), local_api=via == "local_api")
        assert (result.via, result.outcome, result.ok, result.moved) == (via, "attached", True, True), result
        [final] = _attachments(parent)
        assert final["key"] == result.key
        finals[via] = {"linkMode": final["linkMode"], "folder": str(Path(final["path"]).parent),
                       "name": Path(final["path"]).name, "title": final["title"],
                       "contentType": final["contentType"]}
        finals[via + "_source_kept"] = source.exists()
        _remove_attachments(parent)
    assert finals["local_api"] == finals["debug_bridge"], finals
    assert finals["local_api_source_kept"] and not finals["debug_bridge_source_kept"]


def test_a_10_mb_pdf_fits_zotmoovs_default_delay(access: dict) -> None:
    """Below the large-file threshold the local API path is used and ZotMoov still moves it."""
    if not access["caps"].writes_supported:
        pytest.skip("local API writes need Zotero 10")
    source = access["folder"] / "medium.pdf"
    _write_pdf(source, "medium", padding=10 * 1024 * 1024)
    try:
        result = link_local_pdf(access["parent"], str(source))
        print(f"Z5 10 MB upload: {result.upload_seconds} s", flush=True)
        assert (result.via, result.outcome, result.moved) == ("local_api", "attached", True), result
    finally:
        _remove_attachments(access["parent"])


def test_a_30_mb_pdf_goes_through_debug_bridge(access: dict) -> None:
    """Zotero needs about 5 s to receive 30 MB, ZotMoov's whole default delay: debug-bridge moves directly."""
    if not access["caps"].writes_supported:
        pytest.skip("local API writes need Zotero 10")
    source = access["folder"] / "large.pdf"
    _write_pdf(source, "large", padding=30 * 1024 * 1024)
    try:
        result = link_local_pdf(access["parent"], str(source))
        assert (result.via, result.outcome, result.moved) == ("debug_bridge", "attached", True), result
        assert "larger" in result.local_api_error
    finally:
        _remove_attachments(access["parent"])


def test_link_pdf_url_ends_like_debug_bridge(access: dict, tmp_path: Path) -> None:
    """`link-pdf --url` with the download mocked (the container has no network): both routes end alike."""
    if not access["caps"].writes_supported:
        pytest.skip("local API writes need Zotero 10")
    import hashlib
    from unittest.mock import patch

    from zotero_pdf_text.bibtex import attach_pdf_from_url
    from zotero_pdf_text.pdf_fetch import FetchedPdf

    source = tmp_path / "download.pdf"
    _write_pdf(source, "downloaded parity")
    content = source.read_bytes()

    def fake_fetch(url: str, staging: Path, max_bytes: int, file_name: str) -> FetchedPdf:
        path = staging / file_name
        path.write_bytes(content)
        return FetchedPdf(path=path, size=len(content), sha256=hashlib.sha256(content).hexdigest(),
                          final_url=url, content_type="application/pdf")

    parent, finals = access["parent"], {}
    for via in ("debug_bridge", "local_api"):
        with patch("zotero_pdf_text.bibtex.check_url"), patch("zotero_pdf_text.bibtex.fetch_pdf", side_effect=fake_fetch):
            result = attach_pdf_from_url(parent, "https://example.org/paper.pdf", local_api=via == "local_api")
        try:
            assert (result.via, result.outcome, result.ok, result.verified_hash) == (via, "attached", True, True), result
            [final] = _attachments(parent)
            assert final["key"] == result.key
            finals[via] = {"linkMode": final["linkMode"], "folder": str(Path(final["path"]).parent),
                           "name": Path(final["path"]).name, "title": final["title"],
                           "contentType": final["contentType"]}
        finally:
            _remove_attachments(parent)
    assert finals["local_api"] == finals["debug_bridge"], finals
