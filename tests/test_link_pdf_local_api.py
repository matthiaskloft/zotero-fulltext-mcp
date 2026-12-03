"""`link-pdf --file` through the local API, against a fake Zotero 10 with a simulated ZotMoov."""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest

from zotero_pdf_text import zotero_local_api_write as writes
from zotero_pdf_text.bibtex import JavaScriptResult, link_local_pdf

SERVER_ID = "abcdefghijkl"
PARENT = "PARENTKY"


class FakeZotero:
    """Items in memory; ``zotmoov`` is "move", "copy" or "off" and acts when a file is registered."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.files: dict[str, Path] = {}  # attachment key -> its file on disk
        self.stranger = False  # another attachment's move lands under the parent during the wait
        self.items: dict[str, dict[str, Any]] = {PARENT: {"key": PARENT, "itemType": "journalArticle", "version": 1}}
        self.zotmoov = "move"
        self.uploads: dict[str, dict[str, Any]] = {}
        self.refuse_bytes = False
        self.register_status = 204
        self.erased: list[str] = []
        self.counter = 0

    def children(self) -> list[dict[str, Any]]:
        return [{"key": k, "version": d["version"], "data": d} for k, d in self.items.items()
                if d.get("parentItem") == PARENT]

    def _linked(self, content: bytes) -> str:
        self.counter += 1
        linked = f"LINKED{self.counter:02d}"
        path = self.folder / f"Moved-{self.counter}.pdf"
        path.write_bytes(content)
        self.files[linked] = path
        self.items[linked] = {"key": linked, "itemType": "attachment", "parentItem": PARENT, "version": 9,
                              "linkMode": "linked_file", "contentType": "application/pdf",
                              "path": f"attachments:{path.name}"}
        return linked

    def registered(self, key: str, filename: str, content: bytes) -> None:
        self.items[key]["filename"] = filename
        if self.stranger:
            self._linked(b"%PDF-1.4 someone else's paper")
        if self.zotmoov == "off":
            return
        self._linked(content)
        if self.zotmoov == "move":
            del self.items[key]


@pytest.fixture
def zotero(tmp_path: Path) -> Iterator[tuple[FakeZotero, str]]:
    folder = tmp_path / "linked"
    folder.mkdir()
    fake = FakeZotero(folder)

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, status: int, payload: Any = "") -> None:
            data = payload.encode() if isinstance(payload, str) else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("X-Zotero-Version", "10.0.8")
            self.send_header("Zotero-Server-ID", SERVER_ID)
            if isinstance(payload, list):
                self.send_header("Total-Results", str(len(payload)))
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _body(self) -> bytes:
            return self.rfile.read(int(self.headers.get("Content-Length") or 0))

        def do_GET(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            if path == "/api/":
                return self._reply(200, "ok")
            if path == f"/api/users/0/items/{PARENT}/children":
                return self._reply(200, fake.children())
            if path.endswith("/file/view/url"):
                key = path.split("/")[-4]
                if key in fake.files:
                    return self._reply(200, fake.files[key].resolve().as_uri())
                return self._reply(404, "Not found")
            key = path.rsplit("/", 1)[-1]
            if path.startswith("/api/users/0/items/") and key in fake.items:
                data = fake.items[key]
                return self._reply(200, {"key": key, "version": data["version"], "data": data})
            return self._reply(404, "Not found")

        def do_POST(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            body = self._body()
            if path == "/api/users/0/items":
                [entry] = json.loads(body)
                fake.items[entry["key"]] = {**{k: v for k, v in entry.items() if k != "version"}, "version": 5}
                return self._reply(200, {"successful": {"0": {"key": entry["key"], "version": 5}}})
            if path.startswith("/api/local/uploads/"):
                upload = fake.uploads[path.rsplit("/", 1)[-1]]
                if fake.refuse_bytes or hashlib.md5(body).hexdigest() != upload["md5"]:  # noqa: S324
                    return self._reply(400, "File MD5 does not match expected")
                upload["uploaded"], upload["content"] = True, body
                return self._reply(201)
            if path.endswith("/file"):
                key = path.split("/")[-2]
                form = {k: v[0] for k, v in parse_qs(body.decode()).items()}
                if "upload" in form:
                    if fake.register_status != 204:
                        return self._reply(fake.register_status, "boom")
                    upload = fake.uploads[form["upload"]]
                    assert upload["uploaded"] and self.headers["If-None-Match"] == "*"
                    fake.registered(key, upload["filename"], upload["content"])
                    return self._reply(204)
                upload_key = f"U{len(fake.uploads):031d}"
                fake.uploads[upload_key] = {**form, "uploaded": False}
                return self._reply(200, {"url": f"http://localhost:23119/api/local/uploads/{upload_key}",
                                         "uploadKey": upload_key, "prefix": "", "suffix": ""})
            return self._reply(404, "Not found")

        def do_DELETE(self) -> None:  # noqa: N802
            key = urlsplit(self.path).path.rsplit("/", 1)[-1]
            fake.items.pop(key, None)
            fake.erased.append(key)
            self._reply(204)

        def log_message(self, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    writes.store_key(SERVER_ID, "K" * 32, "10.0.8")
    try:
        yield fake, f"http://127.0.0.1:{server.server_address[1]}/debug-bridge/execute"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def pdf(tmp_path: Path) -> Path:
    path = tmp_path / "paper.pdf"
    path.write_bytes(b"%PDF-1.4\n" + b"x" * 1000)
    return path


def _link(bridge: str, pdf: Path, **kwargs: Any) -> Any:
    with patch("zotero_pdf_text.link_pdf_local_api.SETTLE_SECONDS", 1.0), \
            patch("zotero_pdf_text.link_pdf_local_api.POLL_SECONDS", 0.05), \
            patch("zotero_pdf_text.bibtex.execute_javascript") as script:
        result = link_local_pdf(PARENT, str(pdf), debug_bridge_endpoint=bridge, **kwargs)
    return result, script


def test_upload_then_zotmoov_move_is_attached(zotero: tuple[FakeZotero, str], pdf: Path) -> None:
    fake, bridge = zotero
    result, script = _link(bridge, pdf)
    script.assert_not_called()
    assert (result.ok, result.outcome, result.via, result.moved) == (True, "attached", "local_api", True)
    assert (result.key, result.attachment_key) == ("LINKED01", "LINKED01")
    assert Path(result.path) == (fake.folder / "Moved-1.pdf").resolve()  # absolute, like debug-bridge
    [upload] = fake.uploads.values()
    assert upload["md5"] == hashlib.md5(pdf.read_bytes()).hexdigest()  # noqa: S324
    assert upload["filename"] == "paper.pdf" and int(upload["mtime"]) > 10_000_000_000  # milliseconds
    assert pdf.is_file()  # the source stays


def test_no_move_is_unsettled_with_the_stored_key(zotero: tuple[FakeZotero, str], pdf: Path) -> None:
    fake, bridge = zotero
    fake.zotmoov = "off"
    result, _ = _link(bridge, pdf)
    stored = next(k for k, d in fake.items.items() if d.get("linkMode") == "imported_file")
    assert (result.ok, result.outcome, result.key, result.moved) == (True, "unsettled", stored, False)
    assert "will not be converted" in result.warning and "Do not rerun" in result.message


def test_zotmoov_copy_is_attached_with_a_warning(zotero: tuple[FakeZotero, str], pdf: Path) -> None:
    fake, bridge = zotero
    fake.zotmoov = "copy"
    result, _ = _link(bridge, pdf)
    assert result.outcome == "attached" and result.key == "LINKED01" and "copy" in result.warning


def test_refused_bytes_roll_back_the_empty_attachment(zotero: tuple[FakeZotero, str], pdf: Path) -> None:
    fake, bridge = zotero
    fake.refuse_bytes = True
    result, script = _link(bridge, pdf)
    script.assert_not_called()
    assert (result.ok, result.outcome) == (False, "error") and result.message == "Nothing was attached."
    assert len(fake.erased) == 1 and fake.children() == []


def test_unanswered_register_is_unknown_and_kept(zotero: tuple[FakeZotero, str], pdf: Path) -> None:
    fake, bridge = zotero
    fake.register_status = 500
    result, script = _link(bridge, pdf)
    script.assert_not_called()
    assert (result.ok, result.outcome) == (False, "unknown") and result.key and not fake.erased
    assert "do not rerun" in result.message


def test_missing_parent_and_source_are_errors_without_writes(zotero: tuple[FakeZotero, str], pdf: Path,
                                                             tmp_path: Path) -> None:
    fake, bridge = zotero
    del fake.items[PARENT]
    result, script = _link(bridge, pdf)
    assert (result.outcome, result.error) == ("error", "parent item not found")
    result, _ = _link(bridge, tmp_path / "missing.pdf")
    assert result.outcome == "error" and "does not exist" in result.error
    script.assert_not_called()
    assert fake.uploads == {}


def test_without_write_access_debug_bridge_links(zotero: tuple[FakeZotero, str], pdf: Path) -> None:
    fake, bridge = zotero
    writes.forget_key(SERVER_ID)
    bridged = JavaScriptResult(ok=True, result={"linked": True, "moved": True, "key": "BRIDGED1", "path": "/x.pdf"},
                               error="", endpoint=bridge)
    with patch("zotero_pdf_text.bibtex.execute_javascript", return_value=bridged):
        result = link_local_pdf(PARENT, str(pdf), debug_bridge_endpoint=bridge)
    assert (result.via, result.outcome, result.key) == ("debug_bridge", "attached", "BRIDGED1")
    assert writes.AUTHORIZE_COMMAND in result.local_api_error and fake.uploads == {}


def test_local_api_can_be_turned_off(zotero: tuple[FakeZotero, str], pdf: Path) -> None:
    fake, bridge = zotero
    result, script = _link(bridge, pdf, local_api=False)
    script.assert_called_once()
    assert fake.uploads == {}


def test_a_large_file_prefers_debug_bridge(zotero: tuple[FakeZotero, str], pdf: Path) -> None:
    fake, bridge = zotero
    bridged = JavaScriptResult(ok=True, result={"linked": True, "moved": True, "key": "BRIDGED1", "path": "/x.pdf"},
                               error="", endpoint=bridge)
    with patch("zotero_pdf_text.link_pdf_local_api.LARGE_FILE_BYTES", 10), \
            patch("zotero_pdf_text.bibtex.execute_javascript", return_value=bridged) as script:
        result = link_local_pdf(PARENT, str(pdf), debug_bridge_endpoint=bridge)
    script.assert_called_once()
    assert (result.via, result.outcome, result.key) == ("debug_bridge", "attached", "BRIDGED1")
    assert "larger" in result.local_api_error and fake.uploads == {}


def test_a_large_file_uploads_when_debug_bridge_is_unreachable(zotero: tuple[FakeZotero, str], pdf: Path) -> None:
    fake, bridge = zotero
    down = JavaScriptResult(ok=False, result=None, error="debug-bridge unreachable: refused", endpoint=bridge)
    with patch("zotero_pdf_text.link_pdf_local_api.LARGE_FILE_BYTES", 10), \
            patch("zotero_pdf_text.link_pdf_local_api.SETTLE_SECONDS", 1.0), \
            patch("zotero_pdf_text.link_pdf_local_api.POLL_SECONDS", 0.05), \
            patch("zotero_pdf_text.bibtex.execute_javascript", return_value=down) as script:
        result = link_local_pdf(PARENT, str(pdf), debug_bridge_endpoint=bridge)
    script.assert_called_once()
    assert (result.via, result.outcome) == ("local_api", "attached") and "unreachable" in result.warning


def test_a_large_file_with_neither_path_asks_debug_bridge_once(zotero: tuple[FakeZotero, str], pdf: Path) -> None:
    fake, bridge = zotero
    writes.forget_key(SERVER_ID)
    down = JavaScriptResult(ok=False, result=None, error="debug-bridge unreachable: refused", endpoint=bridge)
    with patch("zotero_pdf_text.link_pdf_local_api.LARGE_FILE_BYTES", 10), \
            patch("zotero_pdf_text.bibtex.execute_javascript", return_value=down) as script:
        result = link_local_pdf(PARENT, str(pdf), debug_bridge_endpoint=bridge)
    script.assert_called_once()
    assert (result.ok, result.via, result.outcome) == (False, "debug_bridge", "error")
    assert writes.AUTHORIZE_COMMAND in result.local_api_error


def test_an_unrelated_linked_file_is_not_taken_for_this_upload(zotero: tuple[FakeZotero, str], pdf: Path) -> None:
    fake, bridge = zotero
    fake.stranger, fake.zotmoov = True, "off"
    result, _ = _link(bridge, pdf)
    assert (result.outcome, result.moved) == ("unsettled", False)  # the stranger's key is not reported
    assert result.key != "LINKED01"


def test_the_matching_file_wins_over_an_unrelated_one(zotero: tuple[FakeZotero, str], pdf: Path) -> None:
    fake, bridge = zotero
    fake.stranger = True
    result, _ = _link(bridge, pdf)
    assert (result.outcome, result.key) == ("attached", "LINKED02")


@pytest.mark.parametrize("error", ["HTTP 401: Unauthorized", "HTTP 404: Not Found", "HTTP 403: Forbidden"])
def test_a_large_file_uploads_when_debug_bridge_refuses_before_running(
    zotero: tuple[FakeZotero, str], pdf: Path, error: str
) -> None:
    fake, bridge = zotero
    refused = JavaScriptResult(ok=False, result=None, error=error, endpoint=bridge)
    with patch("zotero_pdf_text.link_pdf_local_api.LARGE_FILE_BYTES", 10),             patch("zotero_pdf_text.link_pdf_local_api.SETTLE_SECONDS", 1.0),             patch("zotero_pdf_text.link_pdf_local_api.POLL_SECONDS", 0.05),             patch("zotero_pdf_text.bibtex.execute_javascript", return_value=refused):
        result = link_local_pdf(PARENT, str(pdf), debug_bridge_endpoint=bridge)
    assert (result.via, result.outcome) == ("local_api", "attached")


def test_a_large_file_stops_when_debug_bridge_timed_out(zotero: tuple[FakeZotero, str], pdf: Path) -> None:
    fake, bridge = zotero
    timed_out = JavaScriptResult(ok=False, result=None, error="debug-bridge did not answer", endpoint=bridge,
                                 timed_out=True)
    with patch("zotero_pdf_text.link_pdf_local_api.LARGE_FILE_BYTES", 10),             patch("zotero_pdf_text.bibtex.execute_javascript", return_value=timed_out):
        result = link_local_pdf(PARENT, str(pdf), debug_bridge_endpoint=bridge)
    assert (result.via, result.outcome) == ("debug_bridge", "unknown") and fake.uploads == {}


@pytest.mark.parametrize("url, expected", [
    ("file://fileserver/papers/My%20paper.pdf", "//fileserver/papers/My paper.pdf"),
    ("file:///tmp/papers/paper.pdf", "/tmp/papers/paper.pdf"),
    ("file://localhost/tmp/paper.pdf", "/tmp/paper.pdf"),
])
def test_file_urls_keep_a_network_share_host(url: str, expected: str) -> None:
    import os

    from zotero_pdf_text import link_pdf_local_api

    with patch("zotero_pdf_text.zotero_local_api._request", return_value=(200, {}, url.encode())):
        # normpath: \\fileserver\papers\... on Windows, //fileserver/papers/... kept on POSIX
        assert link_pdf_local_api._local_path("http://127.0.0.1:9/api", "LINKED01") == os.path.normpath(expected)


def test_item_keys_in_read_urls_are_one_path_segment() -> None:
    from zotero_pdf_text import doi_import, link_pdf_local_api, zotero_local_api
    from zotero_pdf_text.doi_import import DoiImportResult

    endpoint, key, quoted = "http://127.0.0.1:9/api", "../x?y", "..%2Fx%3Fy"
    with patch("zotero_pdf_text.zotero_local_api._request", return_value=(404, {}, b"")) as request:
        link_pdf_local_api._local_path(endpoint, key)
    assert request.call_args.args[0] == f"{endpoint}/users/0/items/{quoted}/file/view/url"

    paths: list[str] = []

    def get_json(endpoint: str, path: str, params: Any, timeout: float) -> Any:
        paths.append(path)
        raise zotero_local_api.LocalApiUnavailable("off")

    with patch("zotero_pdf_text.zotero_local_api._get_json", side_effect=get_json):
        link_pdf_local_api._roll_back(writes.LocalApiWriter(endpoint, "abcdefghijkl", "K" * 32), endpoint, key,
                                      writes.LocalApiWriteError("refused", outcome=writes.NOT_APPLIED),
                                      lambda *args, **kwargs: None)
        doi_import._confirm_library(DoiImportResult(ok=True, doi="10.1/x", outcome="created", item_keys=[key]),
                                    endpoint)
    assert paths == [f"users/0/items/{quoted}"] * 2


# ---------------------------------------------------------------------------
# link-pdf --url: the downloaded file takes the same upload path
# ---------------------------------------------------------------------------

def _url(bridge: str, content: bytes, *, large_limit: int | None = None, bridge_result: Any = None,
         during_fetch: Any = None, bridge_calls: list[Any] | None = None, **kwargs: Any) -> Any:
    import hashlib as _hashlib

    from zotero_pdf_text.bibtex import attach_pdf_from_url
    from zotero_pdf_text.pdf_fetch import FetchedPdf

    def fake_fetch(url: str, staging: Path, max_bytes: int, file_name: str) -> FetchedPdf:
        path = staging / file_name
        path.write_bytes(content)
        if during_fetch is not None:
            during_fetch()
        return FetchedPdf(path=path, size=len(content), sha256=_hashlib.sha256(content).hexdigest(),
                          final_url=url, content_type="application/pdf")

    patches = [
        patch("zotero_pdf_text.bibtex.check_url"),
        patch("zotero_pdf_text.bibtex.fetch_pdf", side_effect=fake_fetch),
        patch("zotero_pdf_text.link_pdf_local_api.SETTLE_SECONDS", 1.0),
        patch("zotero_pdf_text.link_pdf_local_api.POLL_SECONDS", 0.05),
        patch("zotero_pdf_text.bibtex.execute_javascript",
              side_effect=lambda *a, **k: (bridge_calls.append(a) if bridge_calls is not None else None)
              or bridge_result),
    ]
    if large_limit is not None:
        patches.append(patch("zotero_pdf_text.link_pdf_local_api.LARGE_FILE_BYTES", large_limit))
    for p in patches:
        p.start()
    try:
        return attach_pdf_from_url(PARENT, "https://example.org/paper.pdf", debug_bridge_endpoint=bridge, **kwargs)
    finally:
        for p in reversed(patches):
            p.stop()


PDF_BYTES = b"%PDF-1.4\n" + b"y" * 2000


def test_url_upload_is_attached_and_hash_verified(zotero: tuple[FakeZotero, str]) -> None:
    fake, bridge = zotero
    result = _url(bridge, PDF_BYTES)
    assert (result.via, result.outcome, result.ok, result.verified_hash) == ("local_api", "attached", True, True)
    assert result.key == "LINKED01" and result.link_mode == "linked_file" and result.moved


def test_url_upload_unsettled_keeps_key_empty(zotero: tuple[FakeZotero, str]) -> None:
    fake, bridge = zotero
    fake.zotmoov = "off"
    result = _url(bridge, PDF_BYTES)
    assert (result.via, result.outcome, result.ok, result.key) == ("local_api", "unsettled", True, "")
    assert result.attachment_key and "Do not rerun" in result.message


def test_url_existing_pdf_is_refused_before_download(zotero: tuple[FakeZotero, str]) -> None:
    fake, bridge = zotero
    fake.items["OLDPDF23"] = {"key": "OLDPDF23", "itemType": "attachment", "parentItem": PARENT, "version": 2,
                              "linkMode": "imported_file", "contentType": "application/pdf", "filename": "a.pdf"}
    result = _url(bridge, PDF_BYTES)
    assert result.outcome == "refused_existing_pdf" and fake.uploads == {}


def _add_pdf_during_download(fake: FakeZotero) -> Any:
    def add() -> None:
        fake.items["NEWPDF45"] = {"key": "NEWPDF45", "itemType": "attachment", "parentItem": PARENT, "version": 3,
                                  "linkMode": "imported_file", "contentType": "application/pdf",
                                  "filename": "b.pdf"}
    return add


def test_url_pdf_added_during_download_is_refused(zotero: tuple[FakeZotero, str]) -> None:
    fake, bridge = zotero
    result = _url(bridge, PDF_BYTES, during_fetch=_add_pdf_during_download(fake))
    assert (result.via, result.outcome, result.ok) == ("local_api", "refused_existing_pdf", False)
    assert [p["key"] for p in result.existing_pdfs] == ["NEWPDF45"] and fake.uploads == {}
    assert "Nothing was attached." in result.message


def test_url_allow_additional_attaches_beside_a_pdf_added_during_download(zotero: tuple[FakeZotero, str]) -> None:
    fake, bridge = zotero
    result = _url(bridge, PDF_BYTES, during_fetch=_add_pdf_during_download(fake), allow_additional=True)
    assert (result.via, result.outcome, result.verified_hash) == ("local_api", "attached", True)


def test_url_large_file_uses_debug_bridge_import(zotero: tuple[FakeZotero, str]) -> None:
    fake, bridge = zotero
    timed_out = JavaScriptResult(ok=False, result=None, error="no answer", endpoint=bridge, timed_out=True)
    result = _url(bridge, PDF_BYTES, large_limit=10, bridge_result=timed_out)
    assert (result.via, result.outcome) == ("debug_bridge", "unknown") and fake.uploads == {}
    assert "larger" in result.local_api_error


def test_url_large_file_uploads_when_debug_bridge_never_ran(zotero: tuple[FakeZotero, str]) -> None:
    fake, bridge = zotero
    refused = JavaScriptResult(ok=False, result=None, error="HTTP 401: Unauthorized", endpoint=bridge)
    result = _url(bridge, PDF_BYTES, large_limit=10, bridge_result=refused)
    assert (result.via, result.outcome, result.verified_hash) == ("local_api", "attached", True)


def test_url_large_file_fails_fast_when_neither_bridge_nor_local_api_can_take_it(
    zotero: tuple[FakeZotero, str]
) -> None:
    fake, bridge = zotero
    writes.forget_key(SERVER_ID)
    down = JavaScriptResult(ok=False, result=None, error="debug-bridge unreachable: refused", endpoint=bridge)
    calls: list[Any] = []
    result = _url(bridge, PDF_BYTES, large_limit=10, bridge_result=down, bridge_calls=calls)
    assert len(calls) == 1 and fake.uploads == {}
    assert (result.ok, result.outcome, result.message) == (False, "error", "Nothing was attached.")
    assert "debug-bridge unreachable" in result.error and writes.AUTHORIZE_COMMAND in result.error


def test_url_without_write_access_imports_through_debug_bridge(zotero: tuple[FakeZotero, str]) -> None:
    fake, bridge = zotero
    writes.forget_key(SERVER_ID)
    down = JavaScriptResult(ok=False, result=None, error="debug-bridge unreachable: refused", endpoint=bridge)
    result = _url(bridge, PDF_BYTES, bridge_result=down)
    assert (result.via, result.outcome) == ("debug_bridge", "error") and fake.uploads == {}
    assert writes.AUTHORIZE_COMMAND in result.local_api_error
