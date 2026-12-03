"""Requests to the local Zotero skip every proxy and never follow a redirect.

They carry the debug-bridge token, the local API write key, scripts, records and PDF bytes, so
neither a proxy named by HTTP_PROXY nor a redirect target may receive them.
"""

from __future__ import annotations

import threading
import urllib.request
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from zotero_pdf_text import bibtex, doi_import, runtime
from zotero_pdf_text import zotero_local_api as local_api
from zotero_pdf_text import zotero_local_api_write as writes

TOKEN = "T" * 24
KEY = "K" * 32


class Recorder:
    """A loopback listener that records each request and answers ``status`` (with ``location``)."""

    def __init__(self, status: int = 200, location: str | None = None) -> None:
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        recorder = self

        class Handler(BaseHTTPRequestHandler):
            def _serve(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                recorder.requests.append((self.command, self.path, {k.lower(): v for k, v in self.headers.items()}))
                body = b'{"result": 1}'
                self.send_response(status)
                if location:
                    self.send_header("Location", location)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_PATCH = do_DELETE = _serve  # noqa: N815

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.origin = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def listeners() -> Iterator[Callable[..., Recorder]]:
    made: list[Recorder] = []

    def make(status: int = 200, location: str | None = None) -> Recorder:
        made.append(Recorder(status, location))
        return made[-1]

    yield make
    for recorder in made:
        recorder.close()


def _debug_bridge(origin: str) -> object:
    return bibtex.execute_javascript("return 1;", endpoint=f"{origin}/debug-bridge/execute", token=TOKEN, timeout=5)


def _better_bibtex(origin: str) -> object:
    try:
        return bibtex._json_rpc(f"{origin}/better-bibtex/json-rpc", "item.citationkey", [])
    except RuntimeError as exc:
        return exc


def _connector(origin: str) -> object:
    return doi_import._connector_post(origin, "/connector/import?session=s", b"record", "text/plain", 5)


def _connector_ping(origin: str) -> object:
    return runtime.probe_zotero_connector(url=f"{origin}/connector/ping", timeout_seconds=5)


def _local_api_read(origin: str) -> object:
    try:
        return local_api._get_json(f"{origin}/api", "users/0/items/top", None, 5)
    except local_api.LocalApiUnavailable as exc:
        return exc


def _local_api_write(origin: str) -> object:
    writer = writes.LocalApiWriter(f"{origin}/api", "abcdefghijkl", KEY, timeout=5)
    try:
        return writer.create_items(writes.assign_item_keys([{"itemType": "book"}]))
    except writes.LocalApiWriteError as exc:
        return exc


CALLS: list[Callable[[str], object]] = [
    _debug_bridge, _better_bibtex, _connector, _connector_ping, _local_api_read, _local_api_write,
]


@pytest.mark.parametrize("call", CALLS, ids=lambda call: call.__name__.strip("_"))
def test_zotero_requests_skip_the_proxy(
    call: Callable[[str], object], listeners: Callable[..., Recorder], monkeypatch: pytest.MonkeyPatch
) -> None:
    proxy, zotero = listeners(), listeners()
    # Drop urlopen's cached global opener, so a call through urlopen reads this proxy setting (and
    # the opener it builds here is discarded afterwards).
    monkeypatch.setattr(urllib.request, "_opener", None)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    for name in ("HTTP_PROXY", "http_proxy"):
        monkeypatch.setenv(name, proxy.origin)
    call(zotero.origin)
    assert proxy.requests == []
    assert len(zotero.requests) == 1


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("call", CALLS, ids=lambda call: call.__name__.strip("_"))
def test_zotero_requests_do_not_follow_redirects(
    call: Callable[[str], object], status: int, listeners: Callable[..., Recorder]
) -> None:
    other = listeners()
    zotero = listeners(status, f"http://localhost:{other.origin.rsplit(':', 1)[1]}/elsewhere")
    result: Any = call(zotero.origin)
    assert other.requests == [], f"followed the {status} with {other.requests}"
    assert len(zotero.requests) == 1
    if call is _debug_bridge:
        assert not result.ok and f"HTTP {status}" in result.error
    if call is _local_api_write:
        assert isinstance(result, writes.LocalApiWriteError)
