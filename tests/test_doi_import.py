"""import-doi through /connector/import, against a fake Zotero connector over real HTTP.

The records in fixtures/doi_records are doi.org answers to the DOI translator's Accept header
(recorded 2026-12-01; author e-mail addresses replaced).
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from zotero_pdf_text import doi_import
from zotero_pdf_text.doi_import import (
    CROSSREF,
    CSL,
    DATACITE,
    DoiRecord,
    clean_doi,
    detected_translator,
    fetch_doi_record,
    import_doi,
    translator_choice,
)

RECORDS = Path(__file__).resolve().parent / "fixtures" / "doi_records"
CROSSREF_DOI = "10.3233/SW-140134"
TARGETS = [
    {"id": "L1", "name": "My Library", "level": 0},
    {"id": "C10", "name": "Projects", "level": 1},
    {"id": "C11", "name": "Methods", "level": 2},
    {"id": "C12", "name": "Reading", "level": 1},
    {"id": "C13", "name": "Methods", "level": 2},
    {"id": "C14", "name": "Unique", "level": 2},
    {"id": "C15", "name": "Archive", "level": 1},
    {"id": "C16", "name": "Reading", "level": 2},
    {"id": "L5", "name": "Group", "level": 0},
    {"id": "C20", "name": "Shared", "level": 1},
]


def _record(name: str) -> str:
    return (RECORDS / name).read_text(encoding="utf-8")


class FakeZotero:
    """Records requests; answers getSelectedCollection, import, updateSession and the local API."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.selected: dict[str, Any] = {"libraryID": 1, "libraryName": "My Library", "libraryEditable": True,
                                         "editable": True, "id": None, "name": "My Library", "targets": TARGETS}
        self.import_status = 201
        self.import_body: Any = [{"key": "NEWITEM9", "version": 5, "itemType": "journalArticle",
                                  "title": "DBpedia", "DOI": CROSSREF_DOI}]
        self.import_delay = 0.0
        self.update_status = 200
        self.update_delay = 0.0
        self.selected_delay = 0.0
        self.local_items: dict[str, int] = {"NEWITEM9": 200}
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def _send(self, status: int, body: Any) -> None:
                data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802
                fake.requests.append({"method": "GET", "path": self.path})
                key = self.path.rsplit("/", 1)[-1]
                status = fake.local_items.get(key, 404)
                self._send(status, {"key": key, "data": {"key": key}} if status == 200 else {})

            def do_POST(self) -> None:  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                path = urllib.parse.urlsplit(self.path)
                fake.requests.append({"method": "POST", "path": path.path, "query": path.query, "body": body,
                                      "headers": {k.lower(): v for k, v in self.headers.items()}})
                if path.path == "/connector/getSelectedCollection":
                    time.sleep(fake.selected_delay)
                    self._send(200, fake.selected)
                elif path.path == "/connector/import":
                    time.sleep(fake.import_delay)
                    self._send(fake.import_status, fake.import_body)
                elif path.path == "/connector/updateSession":
                    time.sleep(fake.update_delay)
                    self._send(fake.update_status, {})
                else:
                    self._send(404, {})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.endpoint = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def posts(self, path: str) -> list[dict[str, Any]]:
        return [r for r in self.requests if r["method"] == "POST" and r["path"] == path]

    def run(self, doi: str = CROSSREF_DOI, record: str = "crossref_10.3233_SW-140134.xml", **kwargs: Any):
        text = _record(record) if record.endswith((".xml", ".json")) else record
        return import_doi(doi, connector_endpoint=self.endpoint, local_api_endpoint=self.endpoint + "/api",
                          fetch=lambda _doi: DoiRecord(text=text, content_type="text/plain"), **kwargs)


@pytest.fixture
def zotero():
    fake = FakeZotero()
    yield fake
    fake.server.shutdown()


# --- DOI and translator rules -------------------------------------------------------------------


@pytest.mark.parametrize("value,expected", [
    ("10.1037/xge0001375", "10.1037/xge0001375"),
    ("https://doi.org/10.1037/xge0001375.", "10.1037/xge0001375"),
    ("doi: 10.1000/a(b)c", "10.1000/a(b)c"),
    ("not a doi", ""),
    ("10.12/too-short-prefix", ""),
])
def test_clean_doi_follows_zoteros_cleandoi(value: str, expected: str) -> None:
    assert clean_doi(value) == expected


@pytest.mark.parametrize("name,expected", [
    ("crossref_10.3233_SW-140134.xml", CROSSREF),
    ("datacite_10.48550_arXiv.1706.03762.json", DATACITE),
    ("csl_10.1400_228054.json", CSL),
    ("csl_10.2788_14231.json", CSL),
])
def test_recorded_records_get_the_same_translator_both_ways(name: str, expected: str) -> None:
    text = _record(name)
    assert translator_choice(text) == expected
    assert detected_translator(text) == expected


@pytest.mark.parametrize("text", ["[" * 100_000, '{"a":' * 100_000], ids=["list", "object"])
def test_a_deeply_nested_record_is_no_record_not_a_crash(text: str) -> None:
    assert detected_translator(text) == ""


def test_crossref_detection_needs_the_tag_within_the_first_lines() -> None:
    late = "\n".join(["<x/>"] * 9 + ["<crossref>"])
    assert translator_choice(late) == CROSSREF
    assert detected_translator(late) == ""


def test_a_datacite_record_with_a_csl_type_would_be_read_as_csl() -> None:
    record = json.loads(_record("datacite_10.48550_arXiv.1706.03762.json"))
    record["type"] = "article"
    assert (translator_choice(json.dumps(record)), detected_translator(json.dumps(record))) == (DATACITE, CSL)


# --- the import ------------------------------------------------------------------------------------


def test_imports_into_the_selected_library_with_zoteros_answer(zotero: FakeZotero) -> None:
    result = zotero.run()

    assert (result.ok, result.outcome, result.item_key, result.translator) == (True, "imported", "NEWITEM9", CROSSREF)
    assert result.save_target == {"library": "My Library", "collection": None, "library_confirmed": True}
    [selected] = zotero.posts("/connector/getSelectedCollection")
    assert selected["body"] == b"{}"
    assert selected["headers"]["content-type"] == "application/json"
    [posted] = zotero.posts("/connector/import")
    assert posted["headers"]["content-type"] == "text/plain"
    assert posted["headers"]["x-zotero-connector-api-version"] == "3"
    assert "Mozilla" not in posted["headers"].get("user-agent", "") and "origin" not in posted["headers"]
    assert posted["body"] == _record("crossref_10.3233_SW-140134.xml").encode("utf-8")
    assert "Sören".encode() in posted["body"]
    assert urllib.parse.parse_qs(posted["query"])["session"][0].startswith("zotero-pdf-text-")
    assert not zotero.posts("/connector/updateSession")


def test_reports_the_selected_collection_by_path(zotero: FakeZotero) -> None:
    zotero.selected.update(id=11, name="Methods")
    assert zotero.run().save_target["collection"] == "Projects/Methods"


@pytest.mark.parametrize("change", [
    {"libraryID": 5, "libraryName": "Group"},
    {"libraryEditable": False},
    {"editable": False},
])
def test_a_selection_outside_my_library_or_read_only_is_refused_unwritten(zotero: FakeZotero, change) -> None:
    zotero.selected.update(change)
    result = zotero.run()

    assert (result.ok, result.outcome) == (False, "refused")
    assert not zotero.posts("/connector/import")


@pytest.mark.parametrize("wanted,tree_id,path", [
    ("Projects/Methods", "C11", "Projects/Methods"),
    ("/Reading/Methods/", "C13", "Reading/Methods"),
    ("Unique", "C14", "Reading/Unique"),
    ("Projects", "C10", "Projects"),
    ("Reading/Unique", "C14", "Reading/Unique"),
])
def test_collection_moves_the_item_through_the_same_session(zotero: FakeZotero, wanted, tree_id, path) -> None:
    result = zotero.run(collection=wanted)

    assert (result.ok, result.outcome) == (True, "imported")
    assert result.save_target["collection"] == path
    assert result.save_target["collection_applied"] is True
    [update] = zotero.posts("/connector/updateSession")
    session = urllib.parse.parse_qs(zotero.posts("/connector/import")[0]["query"])["session"][0]
    assert json.loads(update["body"]) == {"sessionID": session, "target": tree_id}


@pytest.mark.parametrize("wanted,error", [
    ("Methods", "ambiguous"), ("Reading", "ambiguous"), ("Shared", "no collection"), ("Nope", "no collection"),
])
def test_an_unknown_or_ambiguous_collection_is_refused_before_any_write(zotero: FakeZotero, wanted, error) -> None:
    result = zotero.run(collection=wanted)

    assert result.outcome == "refused" and error in result.error
    assert not zotero.posts("/connector/import")


def test_a_failed_collection_move_keeps_the_item_and_says_so(zotero: FakeZotero) -> None:
    zotero.update_status = 400
    result = zotero.run(collection="Unique")

    assert (result.ok, result.outcome, result.item_key) == (False, "imported", "NEWITEM9")
    assert result.save_target["collection_applied"] is False
    assert "do not rerun" in result.message
    assert len(zotero.posts("/connector/import")) == 1


@pytest.mark.parametrize("status,body", [
    (400, b""),
    (404, b"No endpoint found"),
    (403, b"forbidden"),
    (409, {"error": "SESSION_EXISTS"}),
    (500, {"libraryEditable": False}),
])
def test_answers_that_mean_nothing_was_written(zotero: FakeZotero, status, body) -> None:
    zotero.import_status, zotero.import_body = status, body
    result = zotero.run()

    assert (result.ok, result.outcome) == (False, "refused")
    assert result.message == "Nothing was imported."


def test_a_bare_500_is_unknown_and_never_retried(zotero: FakeZotero) -> None:
    zotero.import_status, zotero.import_body = 500, b"An error occurred"
    result = zotero.run()

    assert (result.ok, result.outcome) == (False, "unknown")
    assert "do not rerun" in result.message
    assert len(zotero.posts("/connector/import")) == 1


def test_no_answer_is_unknown(zotero: FakeZotero) -> None:
    zotero.import_delay = 1.0
    with patch.object(doi_import, "IMPORT_TIMEOUT_SECONDS", 0.2):
        result = zotero.run()

    assert result.outcome == "unknown"
    assert len(zotero.posts("/connector/import")) == 1


def test_an_unreachable_connector_is_refused_unwritten() -> None:
    result = import_doi(CROSSREF_DOI, connector_endpoint="http://127.0.0.1:9",
                        fetch=lambda _doi: DoiRecord(text="", content_type="text/plain"))
    assert result.outcome == "refused" and "unreachable" in result.error


def test_the_import_post_being_refused_is_unwritten(zotero: FakeZotero) -> None:
    real = doi_import._connector_post

    def refuse_import(endpoint, path, *args, **kwargs):
        if path.startswith("/connector/import"):
            raise urllib.error.URLError(ConnectionRefusedError(10061, "refused"))
        return real(endpoint, path, *args, **kwargs)

    with patch.object(doi_import, "_connector_post", side_effect=refuse_import):
        result = zotero.run()
    assert result.outcome == "refused" and "unreachable" in result.error


def test_items_without_the_doi_are_an_error_not_a_success(zotero: FakeZotero) -> None:
    zotero.import_body = [{"key": "XTHER234", "itemType": "journalArticle", "DOI": "10.1000/other"}]
    result = zotero.run()

    assert (result.ok, result.outcome, result.item_keys) == (False, "error", ["XTHER234"])
    assert "do not rerun" in result.message


def test_the_doi_matches_case_insensitively_and_in_extra(zotero: FakeZotero) -> None:
    zotero.import_body = [
        {"key": "NTE23456", "itemType": "note", "parentItem": "NEWITEM9"},
        {"key": "NEWITEM9", "itemType": "preprint", "DOI": "10.48550/ARXIV.1706.03762"},
    ]
    zotero.local_items = {"NEWITEM9": 200}
    result = zotero.run("10.48550/arXiv.1706.03762", "datacite_10.48550_arXiv.1706.03762.json")
    assert (result.outcome, result.item_key, result.translator) == ("imported", "NEWITEM9", DATACITE)

    zotero.import_body = [{"key": "NEWITEM9", "itemType": "book", "extra": "DOI: 10.2788/14231"}]
    assert zotero.run("10.2788/14231", "csl_10.2788_14231.json").item_key == "NEWITEM9"


def test_several_items_with_the_doi_are_ambiguous(zotero: FakeZotero) -> None:
    zotero.import_body = [{"key": k, "itemType": "journalArticle", "DOI": CROSSREF_DOI} for k in ("A2222222", "B2222222")]
    zotero.local_items = {"A2222222": 200, "B2222222": 200}
    result = zotero.run()
    assert (result.ok, result.outcome, result.item_key, result.item_keys) == (True, "ambiguous", "", ["A2222222", "B2222222"])
    assert result.save_target["library_confirmed"] is True


def test_ambiguous_items_outside_my_library_are_an_error(zotero: FakeZotero) -> None:
    zotero.import_body = [{"key": k, "itemType": "journalArticle", "DOI": CROSSREF_DOI} for k in ("A2222222", "B2222222")]
    zotero.local_items = {}
    result = zotero.run()
    assert (result.ok, result.outcome) == (False, "error") and "A2222222" in result.error


@pytest.mark.parametrize("case,no_record", [
    ("not a doi", True), ("no translator", True), ("other translator", True), ("forbidden", False),
    ("unreachable doi.org", False), ("web page", True), ("doi.org 404", True), ("doi.org 503", False),
])
def test_no_record_marks_refusals_that_say_there_is_nothing_to_import(
    zotero: FakeZotero, case: str, no_record: bool
) -> None:
    def fetch_error(code: int | None, content_type: str = "text/plain"):
        def fetch(doi: str) -> DoiRecord:
            web = _DoiWeb()
            if code is None:
                web.dns.clear()  # doi.org does not resolve: offline
            elif code:
                web.answer("/" + doi, _Answer(code))
            else:
                web.answer("/" + doi, _Answer(200, b"<html></html>", content_type))
            return web.fetch(doi)
        return fetch

    doi, record = CROSSREF_DOI, _record("crossref_10.3233_SW-140134.xml")
    fetch = lambda _doi: DoiRecord(text=record, content_type="text/plain")  # noqa: E731
    if case == "not a doi":
        doi = "nope"
    elif case == "no translator":
        zotero.import_status, zotero.import_body = 400, {}
    elif case == "other translator":
        data = json.loads(_record("datacite_10.48550_arXiv.1706.03762.json"))
        data["type"] = "article"
        fetch = lambda _doi: DoiRecord(text=json.dumps(data), content_type="text/plain")  # noqa: E731
    elif case == "forbidden":
        zotero.import_status, zotero.import_body = 403, {}
    elif case == "unreachable doi.org":
        fetch = fetch_error(None)
    elif case == "web page":
        fetch = fetch_error(0, "text/html")
    elif case == "doi.org 404":
        fetch = fetch_error(404)
    elif case == "doi.org 503":
        fetch = fetch_error(503)
    result = import_doi(doi, connector_endpoint=zotero.endpoint, local_api_endpoint=zotero.endpoint + "/api",
                        fetch=fetch)
    assert (result.outcome, result.no_record) == ("refused", no_record), result


def test_a_record_zotero_would_read_with_another_translator_is_refused(zotero: FakeZotero) -> None:
    record = json.loads(_record("datacite_10.48550_arXiv.1706.03762.json"))
    record["type"] = "article"
    result = zotero.run("10.48550/arXiv.1706.03762", json.dumps(record))

    assert result.outcome == "refused" and "CSL JSON" in result.error
    assert not zotero.posts("/connector/import")


def test_an_item_outside_my_library_after_the_import_is_an_error(zotero: FakeZotero) -> None:
    zotero.local_items = {}
    result = zotero.run()
    assert (result.ok, result.outcome) == (False, "error") and "not in My Library" in result.error


def test_without_the_local_api_the_library_is_not_confirmed(zotero: FakeZotero) -> None:
    result = import_doi(CROSSREF_DOI, connector_endpoint=zotero.endpoint, local_api_endpoint="http://127.0.0.1:9/api",
                        fetch=lambda _doi: DoiRecord(text=_record("crossref_10.3233_SW-140134.xml"), content_type="x"))
    assert (result.ok, result.outcome) == (True, "imported")
    assert "library_confirmed" not in result.save_target
    assert result.warnings


def test_not_a_doi_is_refused_before_any_request(zotero: FakeZotero) -> None:
    result = import_doi("nonsense", connector_endpoint=zotero.endpoint)
    assert result.outcome == "refused" and not zotero.requests


# --- doi.org ---------------------------------------------------------------------------------------


class _Answer:
    """An http.client-like response from the fake doi.org."""

    def __init__(self, status: int, body: bytes = b"", content_type: str = "", location: str = "") -> None:
        self.status, self.body = status, body
        self.headers = {"Content-Type": content_type, "Location": location}

    def getheader(self, name: str) -> str | None:
        return self.headers.get(name) or None

    def read(self, amt: int | None = None) -> bytes:
        size = len(self.body) if amt is None else amt
        chunk, self.body = self.body[:size], self.body[size:]
        return chunk


class _DoiWeb:
    """Fake DNS and hosts for fetch_doi_record; no socket is opened."""

    def __init__(self) -> None:
        self.dns: dict[str, list[str]] = {"doi.org": ["93.184.215.14"]}
        self.routes: dict[tuple[str, str], _Answer] = {}
        self.requests: list[tuple[str, str, dict[str, str]]] = []

    def answer(self, path: str, answer: _Answer, host: str = "doi.org") -> None:
        self.routes[(host, path)] = answer

    def resolver(self, host: str, port: int) -> list[str]:
        if host not in self.dns:
            raise OSError("name not known")
        return self.dns[host]

    def connect(self, host: str, port: int, address: str, timeout: float) -> Any:
        web = self

        class Connection:
            path = ""

            def request(self, method: str, url: str, body: None = None, headers: Any = None) -> None:
                self.path = url
                web.requests.append((host, url, dict(headers or {})))

            def getresponse(self) -> _Answer:
                return web.routes.get((host, urllib.parse.unquote(self.path)), _Answer(404))

            def close(self) -> None:
                pass

        return Connection()

    def fetch(self, doi: str) -> DoiRecord:
        return fetch_doi_record(doi, resolver=self.resolver, connection_factory=self.connect)


def test_fetch_asks_doi_org_like_zoteros_translator() -> None:
    web = _DoiWeb()
    web.answer("/10.1000/a#b?c", _Answer(
        200, "<crossref>é</crossref>".encode("latin-1"), "application/vnd.crossref.unixref+xml;charset=latin-1"
    ))
    record = web.fetch("10.1000/a#b?c")

    host, target, headers = web.requests[0]
    assert (host, target) == ("doi.org", "/10.1000/a%23b%3Fc")
    assert headers["Accept"] == doi_import.DOI_ACCEPT
    assert "@" not in headers["User-Agent"]
    assert record.text == "<crossref>é</crossref>"


def test_fetch_follows_a_redirect_to_a_public_https_host() -> None:
    web = _DoiWeb()
    web.dns["api.crossref.org"] = ["93.184.215.15"]
    web.answer("/10.1000/x", _Answer(302, location="https://api.crossref.org/v1/works/10.1000/x/transform"))
    web.answer("/v1/works/10.1000/x/transform", _Answer(200, b"<crossref></crossref>", "text/xml"),
               host="api.crossref.org")
    assert web.fetch("10.1000/x").text == "<crossref></crossref>"


@pytest.mark.parametrize("location,dns,error", [
    ("http://api.crossref.org/x", {}, "only https"),
    ("https://evil.example/x", {"evil.example": ["127.0.0.1"]}, "loopback"),
    ("https://evil.example/x", {"evil.example": ["192.168.1.10"]}, "private"),
    ("https://127.0.0.1:23119/connector/import", {}, "loopback"),
    ("https://[bad/", {}, "invalid redirect location"),
])
def test_fetch_refuses_a_redirect_to_this_machine_or_its_network(location, dns, error) -> None:
    web = _DoiWeb()
    web.dns.update(dns)
    web.dns.setdefault("127.0.0.1", ["127.0.0.1"])
    web.answer("/10.1000/x", _Answer(302, location=location))
    with pytest.raises(doi_import._Refused, match=error) as raised:
        web.fetch("10.1000/x")
    assert not raised.value.no_record
    assert [host for host, _, _ in web.requests] == ["doi.org"]


@pytest.mark.parametrize("answer,error", [
    (_Answer(404), "does not know"),
    (_Answer(200, b"<html></html>", "text/html; charset=utf-8"), "web page"),
    (_Answer(200, b"x" * (doi_import.MAX_RECORD_BYTES + 1), "application/json"), "larger than"),
    # Codecs that raise a plain UnicodeError or ValueError, neither a LookupError nor a decode error.
    (_Answer(200, b'{"a": 1}', "application/json; charset=undefined"), "not valid"),
    (_Answer(200, b'{"a": 1}', "application/json; charset=punycode"), "not valid"),
    (_Answer(200, b'{"a": 1}', "application/json; charset=utf-8\x00"), "not valid"),
])
def test_fetch_failures_are_refusals(answer, error) -> None:
    web = _DoiWeb()
    web.answer("/10.1000/x", answer)
    with pytest.raises(doi_import._Refused, match=error):
        web.fetch("10.1000/x")


def test_a_record_in_an_unusable_charset_is_refused_unwritten(zotero: FakeZotero) -> None:
    web = _DoiWeb()
    web.answer("/" + CROSSREF_DOI, _Answer(200, b'{"a": 1}', "application/json; charset=undefined"))
    result = import_doi(CROSSREF_DOI, connector_endpoint=zotero.endpoint,
                        local_api_endpoint=zotero.endpoint + "/api", fetch=web.fetch)
    assert result.outcome == "refused" and "not valid" in result.error
    assert not zotero.posts("/connector/import")


def test_an_odd_record_type_is_no_translator_not_a_crash() -> None:
    assert detected_translator('{"type": ["article"]}') == ""


def test_a_collection_move_without_an_answer_may_have_happened(zotero: FakeZotero) -> None:
    zotero.update_delay = 1.0
    with patch.object(doi_import, "CONNECTOR_TIMEOUT_SECONDS", 0.2):
        result = zotero.run(collection="Unique")

    assert (result.ok, result.outcome, result.item_key) == (False, "imported", "NEWITEM9")
    assert result.save_target["collection_applied"] is None
    assert "may or may not" in result.message


def test_an_item_outside_my_library_is_not_moved(zotero: FakeZotero) -> None:
    zotero.local_items = {}
    result = zotero.run(collection="Unique")

    assert result.outcome == "error" and "not in My Library" in result.error
    assert not zotero.posts("/connector/updateSession")


def test_no_answer_to_the_selection_check_is_refused_unwritten(zotero: FakeZotero) -> None:
    zotero.selected_delay = 1.0
    with patch.object(doi_import, "CONNECTOR_TIMEOUT_SECONDS", 0.2):
        result = zotero.run()
    assert result.outcome == "refused"
    assert not zotero.posts("/connector/import")


def test_a_dropped_connection_after_sending_is_unknown(zotero: FakeZotero) -> None:
    import http.client

    real = doi_import._connector_post

    def drop(endpoint, path, *args, **kwargs):
        if path.startswith("/connector/import"):
            raise http.client.RemoteDisconnected("Remote end closed connection without response")
        return real(endpoint, path, *args, **kwargs)

    with patch.object(doi_import, "_connector_post", side_effect=drop):
        result = zotero.run()
    assert result.outcome == "unknown"
