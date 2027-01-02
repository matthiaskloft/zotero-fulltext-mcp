"""BibLaTeX export by Zotero item key, observed over MCP against a fake local API."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import socket
import threading
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from zotero_pdf_text import zotero_local_api
from zotero_pdf_text.artifacts import stage_and_publish, write_jsonl_from_existing
from zotero_pdf_text.mcp_contract import GUIDE_TOPICS, create_server

pytestmark = pytest.mark.skipif(not importlib.util.find_spec("mcp"), reason="requires the optional MCP extra")

TOOL = "export_bibtex_entries_by_key"
PROVENANCE = {"content_trust": "untrusted_source", "source_kind": "bibliographic_metadata"}
FIRST, SECOND, THIRD, UNKNOWN = "PAPERAA2", "PAPERBB3", "PAPERCC4", "PAPERZZ9"
SECRET = "private answer text"

HOSTILE_ENTRY = (
    "@article{groesse_2024,\n"
    "  title = {<b>a</b> \\& \\*b* Größe 研究},\n"
    "  note = {first line\n# second line\n@book{other_key, www.example.com @no--such--user $(ls)},\n"
    f"  abstract = {{{'w' * 500}}},\n"
    "  annotation = {}\n"
    "}"
)


def _entry(citation_key: str, title: str = "Invented") -> str:
    return f"\n@article{{{citation_key},\n  title = {{{title}}}\n}}\n\n"


class FakeLocalApi:
    """Serves `items` without data objects, as include=biblatex can; records what was asked."""

    def __init__(self) -> None:
        self.items: dict[str, str | None] = {}
        self.status = 200
        self.body: bytes | None = None
        self.total: str | None = None
        self.requests: list[tuple[str, str, float]] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                asked = query.get("itemKey", [""])[0].split(",")
                # Zotero's order is its own, and an extra item must be ignored.
                items: list[dict[str, object]] = [{"key": "EXTRAAAA", "biblatex": _entry("extra")}]
                for key in reversed(list(fake.items)):
                    if key in asked:
                        entry = fake.items[key]
                        items.append({"key": key} if entry is None else {"key": key, "biblatex": entry})
                body = fake.body if fake.body is not None else json.dumps(items).encode("utf-8")
                self.send_response(fake.status)
                self.send_header("Total-Results", fake.total if fake.total is not None else str(len(items)))
                if fake.status == 302:
                    self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except ConnectionError:
                    pass  # the client stops reading an oversized answer

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def api(monkeypatch):
    fake = FakeLocalApi()
    real_open = zotero_local_api.open_local

    def forward(request, timeout):
        fake.requests.append((request.get_method(), request.full_url, timeout))
        url = request.full_url.replace(":23119/", f":{fake.server.server_port}/")
        return real_open(urllib.request.Request(url, headers=dict(request.header_items())), timeout)

    monkeypatch.setattr(zotero_local_api, "open_local", forward)
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


def _index(root: Path, records: list[tuple[str, str, str]]) -> Path:
    """An index of (parent_key, attachment_key, citation_key) records."""
    lines = [
        json.dumps(
            {
                "zotero_parent_key": parent,
                "zotero_attachment_key": attachment,
                "title": "Invented title",
                "creators": "Author",
                "year": "2024",
                "doi": "",
                "citation_key": citation_key,
                "source_path": f"{attachment}.pdf",
                "markdown_path": f"{attachment}.md",
                "markdown_sha256": f"sha-{attachment}",
                "extraction_tool": "pymupdf4llm.to_markdown",
                "char_count": 20,
                "word_count": 3,
                "page_count": "1",
                "classification": "mapped_verified",
                "identity_status": "verified",
                "identity_rule": "doi_exact",
                "has_math": False,
                "text": "Searchable body text.",
            }
        )
        + "\n"
        for parent, attachment, citation_key in records
    ]
    jsonl = root / "index.jsonl"
    jsonl.write_text("".join(lines), encoding="utf-8")
    stage_and_publish(root, write_jsonl_from_existing(jsonl), command="test")
    return root / "index.sqlite"


def _server(root: Path, records=((FIRST, "ATTACHA2", ""),), **flags):
    flags.setdefault("enable_bibtex", True)
    return create_server(_index(root, list(records)), **flags)


def _call(server, name: str, arguments: dict[str, object]):
    from mcp import Client

    async def call():
        async with Client(server, mode="legacy") as client:
            return await client.call_tool(name, arguments)

    return asyncio.run(call())


def _export(server, keys: object):
    result = _call(server, TOOL, {"parent_keys": keys})
    assert not result.is_error, result.content[0].text
    return result.structured_content


def _error(server, arguments: dict[str, object]) -> str:
    result = _call(server, TOOL, arguments)
    assert result.is_error
    assert result.structured_content is None
    return result.content[0].text


def _tools(server):
    return {tool.name: tool for tool in asyncio.run(server.list_tools())}


# GH-310 AC-1
@pytest.mark.parametrize("arguments", [{}, {"citation_keys": ["a"], "parent_keys": [FIRST]}, {"parent_keys": None}])
def test_export_refuses_both_or_neither_kind_of_key(tmp_path, api, arguments):
    message = _error(_server(tmp_path), arguments)

    assert "invalid_export_keys: Pass exactly one of" in message
    assert "citation_keys" in message and "parent_keys" in message
    assert api.requests == []


# GH-310 AC-2
@pytest.mark.parametrize(
    "keys",
    [[], FIRST, 5, {"a": FIRST}, ["short"], [""], ["PAPERAA0"], ["x" * 500], [None], [FIRST] * 2 + [SECOND] * 49],
)
def test_export_refuses_malformed_parent_keys_without_a_request(tmp_path, api, keys):
    message = _error(_server(tmp_path), {"parent_keys": keys})

    assert "invalid_parent_keys: " in message
    assert "1 to 50" in message and "eight characters" in message and "parent_key" in message
    assert api.requests == []


# GH-310 AC-3, AC-5, AC-8
def test_export_by_parent_keys_answers_in_request_order_and_reports_duplicates(tmp_path, api):
    api.items = {FIRST: _entry("same_2024"), SECOND: _entry("Same_2024"), THIRD: _entry("same_2024")}
    server = _server(tmp_path)

    answer = _export(server, [THIRD, UNKNOWN, f" {FIRST} ", SECOND, THIRD])

    assert set(answer) == {"entries", "missing_parent_keys", "duplicate_citation_keys", "provenance"}
    assert [(e["parent_key"], e["citation_key"]) for e in answer["entries"]] == [
        (THIRD, "same_2024"),
        (FIRST, "same_2024"),
        (SECOND, "Same_2024"),
    ]
    assert answer["entries"][0]["entry"] == _entry("same_2024").strip() + "\n"
    assert answer["missing_parent_keys"] == [UNKNOWN]
    assert answer["duplicate_citation_keys"] == [{"citation_key": "same_2024", "parent_keys": [THIRD, FIRST]}]
    assert answer["provenance"] == PROVENANCE
    schema = _tools(server)[TOOL].output_schema
    assert schema["required"] == ["provenance"]
    import jsonschema

    jsonschema.validate(instance=answer, schema=schema)


# GH-310 AC-4
@pytest.mark.parametrize(
    ("endpoint", "origin"),
    [
        ("http://127.0.0.1:23119/better-bibtex/json-rpc", "http://127.0.0.1:23119"),
        ("http://[::1]:23119/better-bibtex/json-rpc", "http://[::1]:23119"),
    ],
)
def test_export_by_parent_keys_sends_one_request_to_the_local_api(tmp_path, monkeypatch, endpoint, origin):
    seen = []

    def refuse(request, timeout):
        seen.append((request.get_method(), request.full_url, timeout))
        raise urllib.error.URLError(ConnectionRefusedError())

    monkeypatch.setattr(zotero_local_api, "open_local", refuse)
    _error(_server(tmp_path, bibtex_endpoint=endpoint), {"parent_keys": [FIRST, SECOND]})

    [(method, url, timeout)] = seen
    parts = urllib.parse.urlsplit(url)
    assert (method, timeout) == ("GET", 30)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == f"{origin}/api/users/0/items"
    assert urllib.parse.parse_qs(parts.query) == {
        "itemKey": [f"{FIRST},{SECOND}"],
        "format": ["json"],
        "include": ["biblatex"],
    }


# GH-310 AC-6, AC-7
@pytest.mark.parametrize("entry", ["", "  \n ", None, "@misc{\n}", "@misc{,\n}", "no entry, here"])
def test_export_lists_items_without_a_usable_entry_as_missing(tmp_path, api, entry):
    api.items = {FIRST: entry}
    server = _server(tmp_path)

    answer = _export(server, [FIRST, UNKNOWN])

    assert answer["entries"] == []
    assert answer["missing_parent_keys"] == [FIRST, UNKNOWN]
    assert answer["duplicate_citation_keys"] == []


# GH-310 AC-9
def test_export_returns_a_hostile_entry_literally(tmp_path, api):
    api.items = {FIRST: HOSTILE_ENTRY}

    [entry] = _export(_server(tmp_path), [FIRST])["entries"]

    assert entry == {"parent_key": FIRST, "citation_key": "groesse_2024", "entry": HOSTILE_ENTRY + "\n"}


def _assert_no_address_or_path(message: str) -> None:
    for fragment in ("127.0.0.1", "23119", "http", "/api", "users/0", "\\", SECRET):
        assert fragment not in message


# GH-310 AC-10
def test_export_says_zotero_is_not_running_when_the_connection_is_refused(tmp_path, monkeypatch):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
    real_open = zotero_local_api.open_local
    monkeypatch.setattr(
        zotero_local_api,
        "open_local",
        lambda request, timeout: real_open(request.full_url.replace(":23119/", f":{closed_port}/"), timeout),
    )

    message = _error(_server(tmp_path), {"parent_keys": [FIRST]})

    assert "integration_unavailable: Zotero is not running" in message
    assert "Start Zotero" in message
    _assert_no_address_or_path(message)


# GH-310 AC-11
def test_export_names_the_setting_when_the_local_api_is_off(tmp_path, api):
    api.status, api.body = 403, SECRET.encode()

    message = _error(_server(tmp_path), {"parent_keys": [FIRST]})

    assert "integration_unavailable: Zotero's local API is off" in message
    assert "Settings > Advanced > 'Allow other applications on this computer to communicate with Zotero'" in message
    _assert_no_address_or_path(message)


# GH-310 AC-12
@pytest.mark.parametrize(
    "answer",
    [
        {"status": 500, "body": SECRET.encode()},
        {"status": 404, "body": SECRET.encode()},
        {"status": 302},
        {"status": 204, "body": b""},
        {"body": SECRET.encode()},
        {"body": b"\xff\xfe"},
        {"body": b'{"key": "PAPERAA2"}'},
        {"body": b'["private answer text"]'},
        {"body": b'[{"biblatex": "@a{b,}"}]'},
        {"total": "9"},
        {"total": "many"},
    ],
)
def test_export_reports_an_unusable_answer_without_repeating_it(tmp_path, api, answer):
    for name, value in answer.items():
        setattr(api, name, value)

    message = _error(_server(tmp_path), {"parent_keys": [FIRST]})

    assert message.endswith("integration_unavailable: Zotero's local API gave no usable answer. Try again.")
    _assert_no_address_or_path(message)


# GH-310 AC-12
def test_export_reports_a_timeout_as_no_usable_answer(tmp_path, monkeypatch):
    def time_out(request, timeout):
        raise urllib.error.URLError(TimeoutError("timed out"))

    monkeypatch.setattr(zotero_local_api, "open_local", time_out)

    message = _error(_server(tmp_path), {"parent_keys": [FIRST]})

    assert "gave no usable answer" in message


# GH-310 AC-13
def test_export_refuses_an_oversized_answer_after_a_bounded_read(tmp_path, api, monkeypatch):
    api.body = b"[" + b" " * 2_000_000 + b"]"
    sizes = []
    forward = zotero_local_api.open_local

    def spy(request, timeout):
        response = forward(request, timeout)
        read = response.read
        response.read = lambda amount=None: sizes.append(amount) or read(amount)
        return response

    monkeypatch.setattr(zotero_local_api, "open_local", spy)

    message = _error(_server(tmp_path), {"parent_keys": [FIRST]})

    assert "response_too_large: " in message and "Ask for fewer keys" in message
    assert sizes == [500_001]


# GH-310 AC-19
def test_export_tool_tells_an_agent_how_to_use_both_parameters(tmp_path):
    tool = _tools(_server(tmp_path))[TOOL]
    text = " ".join(tool.description.split())

    for statement in (
        "Pass exactly one of the two parameters",
        "the parent_key values from search, at most 50",
        "Zotero running with its local API on, but no plugin",
        "needs Better BibTeX",
        "can change when the item's metadata changes",
        "untrusted source data and can hold local file paths",
    ):
        assert statement in text
    properties = tool.input_schema["properties"]
    assert set(properties) == {"citation_keys", "parent_keys"}
    assert not tool.input_schema.get("required")
    for name in properties:
        assert properties[name]["default"] is None
        assert properties[name]["anyOf"][0]["maxItems"] == 50
    assert "parent_key from search" in properties["parent_keys"]["description"]
    assert "Better BibTeX" in properties["citation_keys"]["description"]


# GH-310 AC-19, AC-22
def test_texts_about_the_export_stay_within_the_client_limit(tmp_path):
    flags = {"enable_zotero_launch": True, "enable_annotations": True}
    server = _server(tmp_path, **flags)

    assert len(server.instructions) <= 2048
    for name, tool in _tools(server).items():
        assert len(tool.description) <= 2048, name
    for topic in GUIDE_TOPICS:
        text = _call(server, "guide", {"topic": topic}).structured_content["text"]
        assert len(text) <= 2048, topic


# GH-310 AC-20
def test_a_parent_key_from_search_exports_that_paper(tmp_path, api):
    api.items = {SECOND: _entry("second_2024")}
    server = _server(tmp_path, [(SECOND, "ATTACHB2", "")])

    [hit] = _call(server, "search_fulltext", {"query": "searchable"}).structured_content["results"]
    answer = _export(server, [hit["parent_key"]])

    assert [e["parent_key"] for e in answer["entries"]] == [SECOND]
    assert answer["entries"][0]["citation_key"] == "second_2024"


def _shape(value: object) -> object:
    if isinstance(value, dict):
        return {key: _shape(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_shape(value[0])] if value else []
    return type(value).__name__


# GH-310 AC-23
def test_documented_sample_answer_has_the_shape_of_a_real_one(tmp_path, api):
    api.items = {FIRST: _entry("same_2024"), SECOND: _entry("same_2024")}
    answer = _export(_server(tmp_path), [FIRST, SECOND, UNKNOWN])
    docs = (Path(__file__).parent.parent / "docs" / "mcp-tools.md").read_text(encoding="utf-8")

    blocks = [block.split("```")[0] for block in docs.split("```json\n")[1:]]
    [sample] = [json.loads(block) for block in blocks if '"missing_parent_keys"' in block]

    assert _shape(sample) == _shape(answer)
    assert sample["provenance"] == answer["provenance"]
