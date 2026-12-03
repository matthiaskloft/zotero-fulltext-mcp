"""The local API read client against a fake Zotero (an HTTP server on an ephemeral port)."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest

from zotero_pdf_text import zotero_local_api as api
from zotero_pdf_text.bibtex import list_file_attachments as bridge_list_file_attachments

PARENT = "PARENTKY"


def _item(key: str, **data: Any) -> dict[str, Any]:
    return {"key": key, "data": {"key": key, **data}}


def _attachment(key: str, link_mode: str, content_type: str = "application/pdf", **data: Any) -> dict[str, Any]:
    return _item(key, itemType="attachment", parentItem=PARENT, linkMode=link_mode, contentType=content_type, **data)


class FakeZotero:
    """Routes are (path, frozenset of query items) -> (status, body, extra headers)."""

    def __init__(self) -> None:
        self.routes: dict[str, Any] = {}
        self.requests: list[tuple[str, dict[str, list[str]], dict[str, str]]] = []
        self.version = "10.0.8"
        self.server_id = "abcdefghijkl"

    def route(self, path: str, body: Any, *, status: int = 200, query: dict[str, str] | None = None,
              headers: dict[str, str] | None = None) -> None:
        self.routes[(path, frozenset((query or {}).items()))] = (status, body, headers or {})


@pytest.fixture
def zotero() -> Iterator[tuple[FakeZotero, str]]:
    fake = FakeZotero()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            parts = urlsplit(self.path)
            query = {k: v[0] for k, v in parse_qs(parts.query).items()}
            fake.requests.append((parts.path, parse_qs(parts.query), {k.lower(): v for k, v in self.headers.items()}))
            status, body, extra = fake.routes.get((parts.path, frozenset(query.items())), (404, "Not found", {}))
            payload = body.encode() if isinstance(body, str) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("X-Zotero-Version", fake.version)
            if fake.server_id:
                self.send_header("Zotero-Server-ID", fake.server_id)
            self.send_header("Zotero-API-Version", "3")
            if isinstance(body, list) and "Total-Results" not in extra:
                self.send_header("Total-Results", str(len(body)))
            for name, value in extra.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield fake, f"http://127.0.0.1:{server.server_address[1]}/api"
    finally:
        server.shutdown()
        server.server_close()


def _children(
    fake: FakeZotero, children: list[dict[str, Any]], *, trashed: list[dict[str, Any]] = (),
    library: str = "users/0", groups: list[int] = (),
) -> None:
    """Zotero leaves trashed items out unless includeTrashed=1, which the client always sends."""
    fake.route("/api/users/0/groups", [{"id": g, "data": {"id": g}} for g in groups])
    fake.route(f"/api/{library}/items/{PARENT}", _item(PARENT, itemType="journalArticle"))
    fake.route(f"/api/{library}/items/{PARENT}/children", children)
    fake.route(f"/api/{library}/items/{PARENT}/children", [*children, *trashed], query={"includeTrashed": "1"})


class TestProbe:
    def test_enabled_zotero_10(self, zotero: tuple[FakeZotero, str]) -> None:
        fake, endpoint = zotero
        fake.route("/api/", "Nothing to see here.")
        caps = api.probe(endpoint)
        assert (caps.reachable, caps.enabled, caps.zotero_version, caps.writes_supported) == (True, True, "10.0.8", True)
        assert caps.server_id == "abcdefghijkl" and caps.api_version == "3" and caps.error == ""
        assert fake.requests[0][2].get("zotero-api-version") == "3"

    def test_pre_10_reads_but_cannot_write(self, zotero: tuple[FakeZotero, str]) -> None:
        fake, endpoint = zotero
        fake.version, fake.server_id = "9.0.6", ""
        fake.route("/api/", "Nothing to see here.")
        caps = api.probe(endpoint)
        assert (caps.enabled, caps.zotero_version, caps.writes_supported, caps.server_id) == (True, "9.0.6", False, None)

    def test_disabled_still_names_the_version(self, zotero: tuple[FakeZotero, str]) -> None:
        fake, endpoint = zotero
        fake.route("/api/", "Local API is not enabled", status=403)
        caps = api.probe(endpoint)
        assert (caps.reachable, caps.enabled, caps.zotero_version) == (True, False, "10.0.8")
        assert "Allow other applications" in caps.error

    def test_zotero_not_running(self) -> None:
        caps = api.probe("http://127.0.0.1:9/api", timeout=1)
        assert (caps.reachable, caps.enabled, caps.zotero_version) == (False, None, None)
        assert "unreachable" in caps.error


class TestFileAttachments:
    def test_lists_file_attachments_only(self, zotero: tuple[FakeZotero, str]) -> None:
        fake, endpoint = zotero
        _children(fake, [
            _attachment("STORED01", "imported_file", filename="a.pdf"),
            _attachment("LINKED01", "linked_file", path="attachments:b.pdf"),
            _attachment("WEBLINK1", "linked_url", "text/html"),
            _item("NOTE0001", itemType="note", parentItem=PARENT),
            _item("ANNOT001", itemType="annotation", parentItem="STORED01"),
            _attachment("EMBED001", "embedded_image", "image/png") | {"data": {
                "key": "EMBED001", "itemType": "attachment", "parentItem": "NOTE0001", "linkMode": "embedded_image"}},
        ], trashed=[_attachment("TRASHED1", "imported_file", filename="c.pdf", deleted=True)])
        assert api.list_file_attachments(PARENT, endpoint) == [
            {"key": "STORED01", "link_mode": "imported_file", "content_type": "application/pdf"},
            {"key": "LINKED01", "link_mode": "linked_file", "content_type": "application/pdf"},
        ]

    def test_children_of_a_trashed_parent_still_count(self, zotero: tuple[FakeZotero, str]) -> None:
        """Zotero drops them unless includeTrashed=1, though they are not in the trash themselves."""
        fake, endpoint = zotero
        _children(fake, [], trashed=[_attachment("STORED01", "imported_file", filename="a.pdf")])
        assert [a["key"] for a in api.list_file_attachments(PARENT, endpoint)] == ["STORED01"]
        assert [r["attachment_key"] for r in api.pdf_attachment_rows(PARENT, endpoint)] == ["STORED01"]

    def test_unknown_parent_is_not_an_empty_list(self, zotero: tuple[FakeZotero, str]) -> None:
        fake, endpoint = zotero
        fake.route(f"/api/users/0/items/{PARENT}/children", [])  # what Zotero answers for a missing key
        with pytest.raises(api.LocalApiItemNotFound):
            api.list_file_attachments(PARENT, endpoint)

    def test_bibtex_wrapper_prefers_the_local_api(self, zotero: tuple[FakeZotero, str]) -> None:
        fake, endpoint = zotero
        _children(fake, [_attachment("STORED01", "imported_file", filename="a.pdf")])
        with patch("zotero_pdf_text.bibtex.execute_javascript") as bridge:
            result = bridge_list_file_attachments(PARENT, local_api_endpoint=endpoint)
        assert result.ok and result.source == "local_api" and [a["key"] for a in result.pdfs] == ["STORED01"]
        bridge.assert_not_called()

    def test_bibtex_wrapper_reports_a_missing_parent_without_asking_the_bridge(
        self, zotero: tuple[FakeZotero, str]
    ) -> None:
        _, endpoint = zotero
        with patch("zotero_pdf_text.bibtex.execute_javascript") as bridge:
            result = bridge_list_file_attachments(PARENT, local_api_endpoint=endpoint)
        assert (result.ok, result.error) == (False, "item not found")
        bridge.assert_not_called()

    def test_bibtex_wrapper_falls_back_to_the_bridge(self, zotero: tuple[FakeZotero, str]) -> None:
        fake, endpoint = zotero
        fake.route(f"/api/users/0/items/{PARENT}", "Local API is not enabled", status=403)
        from zotero_pdf_text.bibtex import JavaScriptResult
        bridged = JavaScriptResult(
            ok=True, result={"attachments": [{"key": "K", "linkMode": 0, "contentType": "application/pdf"}]},
            error="", endpoint="http://x",
        )
        with patch("zotero_pdf_text.bibtex.execute_javascript", return_value=bridged):
            result = bridge_list_file_attachments(PARENT, local_api_endpoint=endpoint)
        assert result.ok and result.source == "debug_bridge"


class TestPdfAttachmentRows:
    def test_mirrors_the_sql(self, zotero: tuple[FakeZotero, str]) -> None:
        fake, endpoint = zotero
        _children(fake, [
            _attachment("STORED01", "imported_file", filename="a.pdf"),
            _attachment("LINKED01", "linked_file", "", path="attachments:b.PDF"),  # matched on the path
            _attachment("EPUB0001", "imported_file", "application/epub+zip", filename="c.epub"),
            _attachment("PDFURL01", "linked_url", "application/pdf"),
        ], trashed=[_attachment("TRASHED1", "imported_url", filename="d.pdf", deleted=True)])
        assert api.pdf_attachment_rows(PARENT, endpoint) == [
            {"attachment_key": "STORED01", "path": "storage:a.pdf", "content_type": "application/pdf"},
            {"attachment_key": "LINKED01", "path": "attachments:b.PDF", "content_type": ""},
            {"attachment_key": "PDFURL01", "path": "", "content_type": "application/pdf"},
            {"attachment_key": "TRASHED1", "path": "storage:d.pdf", "content_type": "application/pdf"},
        ]

    def test_unknown_parent_has_no_rows(self, zotero: tuple[FakeZotero, str]) -> None:
        fake, endpoint = zotero
        fake.route("/api/users/0/groups", [{"id": 42}])
        assert api.pdf_attachment_rows(PARENT, endpoint) == []

    def test_a_group_parent_is_found(self, zotero: tuple[FakeZotero, str]) -> None:
        """The SQL matches the key in every library, so the API path must look in groups too."""
        fake, endpoint = zotero
        _children(fake, [_attachment("GROUPPDF", "imported_file", filename="g.pdf")], library="groups/42", groups=[42])
        assert [r["attachment_key"] for r in api.pdf_attachment_rows(PARENT, endpoint)] == ["GROUPPDF"]


    def test_the_same_key_in_several_libraries_collects_every_pdf(self, zotero: tuple[FakeZotero, str]) -> None:
        """A user-library parent without PDFs must not hide a group parent's PDF under the same key."""
        fake, endpoint = zotero
        _children(fake, [_attachment("GROUPPDF", "imported_file", filename="g.pdf")], library="groups/42", groups=[42])
        fake.route(f"/api/users/0/items/{PARENT}", _item(PARENT, itemType="journalArticle"))
        fake.route(f"/api/users/0/items/{PARENT}/children", [], query={"includeTrashed": "1"})
        assert [r["attachment_key"] for r in api.pdf_attachment_rows(PARENT, endpoint)] == ["GROUPPDF"]


class TestDoiRows:
    def test_searches_every_library(self, zotero: tuple[FakeZotero, str]) -> None:
        fake, endpoint = zotero
        query = {"q": "10.1000/x", "qmode": "everything"}
        fake.route("/api/users/0/groups", [{"id": 42, "data": {"id": 42}}])
        fake.route("/api/users/0/items", [
            _item("USERITEM", DOI="https://doi.org/10.1000/X"),
            _item("NODOI001", title="cites 10.1000/x in its full text"),
        ], query=query)
        fake.route("/api/groups/42/items", [_item("GROUPITM", DOI="10.1000/x")], query=query)
        assert api.doi_rows("10.1000/x", endpoint) == [
            {"key": "USERITEM", "doi_value": "https://doi.org/10.1000/X"},
            {"key": "GROUPITM", "doi_value": "10.1000/x"},
        ]

    @pytest.mark.parametrize("doi", ["", "10.1000/ß", "10.1000/a b", '10.1000/"x"'])
    def test_refuses_dois_quicksearch_cannot_be_trusted_with(self, doi: str) -> None:
        with pytest.raises(api.LocalApiUnavailable):
            api.doi_rows(doi, "http://127.0.0.1:9/api")


class TestUntrustworthyAnswers:
    @pytest.mark.parametrize("status, body, headers", [
        (403, "Local API is not enabled", {}),
        (500, "boom", {}),
        (200, "not json", {}),
        (200, [_item("A")], {"Total-Results": "2"}),
        (200, [{"no": "data"}], {}),
        (200, {"not": "a list"}, {}),
    ])
    def test_raise_instead_of_answering_empty(
        self, zotero: tuple[FakeZotero, str], status: int, body: Any, headers: dict[str, str]
    ) -> None:
        fake, endpoint = zotero
        fake.route("/api/users/0/groups", [])
        fake.route(f"/api/users/0/items/{PARENT}", _item(PARENT))
        fake.route(f"/api/users/0/items/{PARENT}/children", body, status=status, headers=headers,
                   query={"includeTrashed": "1"})
        with pytest.raises(api.LocalApiUnavailable) as raised:
            api.pdf_attachment_rows(PARENT, endpoint)
        assert not isinstance(raised.value, api.LocalApiItemNotFound)

    def test_the_real_zotero_port_is_blocked_in_host_tests(self) -> None:
        with pytest.raises(api.LocalApiUnavailable, match="unreachable"):
            api.pdf_attachment_rows(PARENT)


class TestSetupCheck:
    @staticmethod
    def _caps(**fields: Any) -> api.LocalApiCapabilities:
        base: dict[str, Any] = {
            "endpoint": api.DEFAULT_LOCAL_API_ENDPOINT, "reachable": True, "enabled": True,
            "zotero_version": "10.0.8", "api_version": "3", "server_id": "abcdefghijkl",
            "writes_supported": True, "error": "",
        }
        return api.LocalApiCapabilities(**{**base, **fields})

    @pytest.mark.parametrize("caps, ok, phrase", [
        ({}, True, "writes available"),
        ({"zotero_version": "9.0.6", "server_id": None, "writes_supported": False}, True, "read-only"),
        ({"enabled": False, "error": "disabled; enable it"}, False, "pre-write checks use"),
        ({"reachable": False, "enabled": None, "zotero_version": None, "error": "refused"}, False, "not running"),
    ])
    def test_warns_never_fails(self, caps: dict[str, Any], ok: bool, phrase: str) -> None:
        from zotero_pdf_text.cli import _check_zotero_local_api

        with patch("zotero_pdf_text.zotero_local_api.probe", return_value=self._caps(**caps)):
            result = _check_zotero_local_api()
        assert (result.name, result.ok, result.required) == ("zotero_local_api", ok, False)
        assert phrase in result.detail


class TestWritePathCheck:
    """`check-setup`'s write_path line: local API key first, the optional plugin second, else none."""

    @staticmethod
    def _run(monkeypatch: pytest.MonkeyPatch, caps: dict[str, Any], *, key: object = None,
             bridge: bool | None = None) -> Any:
        from zotero_pdf_text import zotero_local_api_write as writes
        from zotero_pdf_text.bibtex import JavaScriptResult
        from zotero_pdf_text.cli import _check_write_path

        if bridge is None:
            monkeypatch.delenv("ZOTERO_DEBUG_BRIDGE_TOKEN", raising=False)
        else:
            monkeypatch.setenv("ZOTERO_DEBUG_BRIDGE_TOKEN", "t")
        ping = JavaScriptResult(ok=bool(bridge), result=True if bridge else None,
                                error="" if bridge else "debug-bridge unreachable: refused", endpoint="e")

        def stored(_server_id: str) -> str | None:
            if isinstance(key, Exception):
                raise key
            return key  # type: ignore[return-value]

        with (
            patch("zotero_pdf_text.bibtex.execute_javascript", return_value=ping) as run,
            patch.object(writes, "stored_key", side_effect=stored),
        ):
            result = _check_write_path(TestSetupCheck._caps(**caps))
        assert (result.name, result.required) == ("write_path", False)
        assert run.call_count == (0 if bridge is None or not caps.get("reachable", True) else 1)
        if run.called:
            assert run.call_args.args == ("return true",)
        return result

    ZOTERO_9 = {"zotero_version": "9.0.6", "server_id": None, "writes_supported": False}
    OFF = {"enabled": False, "server_id": None, "writes_supported": False, "error": "disabled"}

    @pytest.mark.parametrize("caps, key, bridge, ok, phrases", [
        ({}, "k", None, True, ["local API with write access", "find-pdf needs debug-bridge"]),
        ({}, "k", True, True, ["local API with write access", "find-pdf works", "over 15 MB"]),
        ({}, None, True, True, ["debug-bridge answers, writes go through it", "zotero-local-api authorize"]),
        ({}, None, None, False, ["no write access stored", "zotero-local-api authorize", "not configured"]),
        ({}, None, False, False, ["not answering", "find-pdf needs debug-bridge"]),
        ({}, "k", False, True, ["local API with write access", "find-pdf needs debug-bridge (debug-bridge configured but not answering"]),
        ({"server_id": None}, None, None, False, ["no server ID"]),
        (ZOTERO_9, None, True, True, ["writes go through it", "9.0.6 has no local API writes"]),
        (ZOTERO_9, None, None, False, ["none:", "script to run in Zotero by hand"]),
        (OFF, None, None, False, ["none:", "local API is off", "zotero-local-api authorize"]),
        ({"reachable": False, "enabled": None}, None, True, False, ["start Zotero"]),
    ])
    def test_reports_the_write_path(self, monkeypatch: pytest.MonkeyPatch, caps: dict[str, Any], key: object,
                                    bridge: bool | None, ok: bool, phrases: list[str]) -> None:
        result = self._run(monkeypatch, caps, key=key, bridge=bridge)
        assert result.ok is ok, result.detail
        for phrase in phrases:
            assert phrase in result.detail, result.detail

    def test_an_unreadable_key_file_is_named(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from zotero_pdf_text.zotero_local_api_write import NOT_APPLIED, LocalApiWriteError

        result = self._run(monkeypatch, {}, key=LocalApiWriteError("cannot read the local API key file x", outcome=NOT_APPLIED))
        assert not result.ok and "cannot read the local API key file x" in result.detail


@pytest.mark.parametrize("bridge, expected", [
    ("http://127.0.0.1:23119/debug-bridge/execute", "http://127.0.0.1:23119/api"),
    ("http://127.0.0.1:23120/debug-bridge/execute", "http://127.0.0.1:23120/api"),
    ("not a url", api.DEFAULT_LOCAL_API_ENDPOINT),
])
def test_local_api_follows_the_bridge_endpoint(bridge: str, expected: str) -> None:
    assert api.endpoint_beside(bridge) == expected


@pytest.mark.parametrize("key", [".", "..", "", "ABCD/234", "%2e%2e", "ABCD2345\n", "LINKED01"])
def test_a_key_that_is_not_an_item_key_is_refused_before_any_request(key: str) -> None:
    with patch.object(api, "_request", side_effect=AssertionError("no request may be sent")):
        with pytest.raises(api.LocalApiItemNotFound, match="not a Zotero item key"):
            api.list_file_attachments(key, "http://127.0.0.1:9/api")
    assert not api.is_item_key(key)


def test_item_keys_use_zoteros_alphabet() -> None:
    assert api.is_item_key("ABCD2345") and api.quoted_key("ABCD2345") == "ABCD2345"
    assert not api.is_item_key("ABCD234O")  # Zotero leaves out 0, 1 and O
