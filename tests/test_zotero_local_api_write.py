"""Local API writes against a fake Zotero: key store, authorization and the write primitives."""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from zotero_pdf_text import zotero_local_api_write as writes

SERVER_ID = "abcdefghijkl"
KEY = "K" * 32


class Fake:
    def __init__(self) -> None:
        self.version = "10.0.8"
        self.server_id: str | None = SERVER_ID
        self.root_status = 200
        self.handlers: dict[tuple[str, str], Callable[[dict[str, str], Any], tuple[int, Any, dict[str, str]]]] = {}
        self.requests: list[tuple[str, str, dict[str, str], Any]] = []

    def on(self, method: str, path: str,
           handler: Callable[[dict[str, str], Any], tuple[int, Any, dict[str, str]]]) -> None:
        self.handlers[(method, path)] = handler


@pytest.fixture
def zotero() -> Iterator[tuple[Fake, str]]:
    fake = Fake()

    class Handler(BaseHTTPRequestHandler):
        def _serve(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            body = json.loads(raw) if raw else None
            headers = {k.lower(): v for k, v in self.headers.items()}
            fake.requests.append((self.command, self.path, headers, body))
            if (self.command, self.path) == ("GET", "/api/"):
                status, payload, extra = fake.root_status, "ok", {}
            elif self.command != "GET" and headers.get("zotero-server-id") != fake.server_id:
                status, payload, extra = 428, "Zotero-Server-ID not provided", {}  # as Zotero 10 does
            else:
                handler = fake.handlers.get((self.command, self.path.split("?")[0]))
                status, payload, extra = handler(headers, body) if handler else (404, "Not found", {})
            data = payload.encode() if isinstance(payload, str) else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("X-Zotero-Version", fake.version)
            if fake.server_id:
                self.send_header("Zotero-Server-ID", fake.server_id)
            for name, value in extra.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PATCH = _serve  # noqa: N815

        def log_message(self, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield fake, f"http://127.0.0.1:{server.server_address[1]}/api"
    finally:
        server.shutdown()
        server.server_close()


def _grant(remember: bool) -> Callable[[dict[str, str], Any], tuple[int, Any, dict[str, str]]]:
    return lambda headers, body: (200, {"key": KEY, "remember": remember}, {})


class TestKeyStore:
    def test_tests_never_touch_the_real_key_file(self, tmp_path: Path) -> None:
        assert writes.key_file_path() == tmp_path / "local-api-keys.json"

    def test_store_read_forget(self, tmp_path: Path) -> None:
        writes.store_key(SERVER_ID, KEY, "10.0.8")
        assert writes.stored_key(SERVER_ID) == KEY
        assert writes.stored_key("otherserver1") is None
        assert writes.forget_key(SERVER_ID) and not writes.forget_key(SERVER_ID)
        assert writes.stored_key(SERVER_ID) is None

    @pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
    def test_key_file_is_private(self) -> None:
        writes.store_key(SERVER_ID, KEY, "10.0.8")
        assert writes.key_file_path().stat().st_mode & 0o077 == 0

    def test_a_corrupt_key_file_is_an_error_not_an_empty_store(self) -> None:
        writes.key_file_path().write_text("{not json", encoding="utf-8")
        with pytest.raises(writes.LocalApiWriteError):
            writes.stored_key(SERVER_ID)


class TestAuthorize:
    def test_always_allow_stores_the_key_under_the_server_id(self, zotero: tuple[Fake, str]) -> None:
        fake, endpoint = zotero
        fake.on("POST", "/api/local/authorize", _grant(True))
        result = writes.authorize(endpoint)
        assert result.ok and result.server_id == SERVER_ID
        assert writes.stored_key(SERVER_ID) == KEY
        assert KEY not in result.message and KEY not in json.dumps(result.to_dict())
        assert fake.requests[-1][3] == {"appName": writes.APP_NAME}

    def test_allow_once_is_not_kept(self, zotero: tuple[Fake, str]) -> None:
        fake, endpoint = zotero
        fake.on("POST", "/api/local/authorize", _grant(False))
        result = writes.authorize(endpoint)
        assert result.outcome == "single_use" and "Always Allow" in result.message
        assert writes.stored_key(SERVER_ID) is None

    @pytest.mark.parametrize("status, outcome", [(403, "denied"), (429, "rate_limited"), (500, "unavailable")])
    def test_refusals(self, zotero: tuple[Fake, str], status: int, outcome: str) -> None:
        fake, endpoint = zotero
        fake.on("POST", "/api/local/authorize", lambda h, b: (status, "no", {"Retry-After": "42"}))
        result = writes.authorize(endpoint)
        assert result.outcome == outcome and writes.stored_key(SERVER_ID) is None
        if outcome == "rate_limited":
            assert "42" in result.message

    def test_zotero_9_is_refused_before_asking(self, zotero: tuple[Fake, str]) -> None:
        fake, endpoint = zotero
        fake.version, fake.server_id = "9.0.6", None
        result = writes.authorize(endpoint)
        assert result.outcome == "unavailable" and "Zotero 10" in result.message
        assert [r[0] for r in fake.requests] == ["GET"]

    def test_disabled_api_is_refused_before_asking(self, zotero: tuple[Fake, str]) -> None:
        fake, endpoint = zotero
        fake.root_status = 403
        assert writes.authorize(endpoint).outcome == "unavailable"
        assert [r[0] for r in fake.requests] == ["GET"]

    def test_no_answer_explains_the_open_dialog(self, zotero: tuple[Fake, str]) -> None:
        _, endpoint = zotero
        with patch.object(writes, "_send", side_effect=writes.LocalApiWriteError("t", outcome=writes.UNKNOWN)):
            result = writes.authorize(endpoint)
        assert result.outcome == "timed_out" and "Deny" in result.message


class TestConnect:
    def test_without_a_stored_key_names_the_command(self, zotero: tuple[Fake, str]) -> None:
        _, endpoint = zotero
        with pytest.raises(writes.LocalApiWriteError) as raised:
            writes.LocalApiWriter.connect(endpoint)
        assert raised.value.outcome == writes.NOT_APPLIED and writes.AUTHORIZE_COMMAND in str(raised.value)

    def test_a_key_for_another_zotero_is_not_used(self, zotero: tuple[Fake, str]) -> None:
        _, endpoint = zotero
        writes.store_key("otherserver1", KEY, "10.0.8")
        with pytest.raises(writes.LocalApiWriteError):
            writes.LocalApiWriter.connect(endpoint)

    def test_repr_hides_the_key(self, zotero: tuple[Fake, str]) -> None:
        _, endpoint = zotero
        writes.store_key(SERVER_ID, KEY, "10.0.8")
        assert KEY not in repr(writes.LocalApiWriter.connect(endpoint))


def _writer(zotero: tuple[Fake, str]) -> tuple[Fake, writes.LocalApiWriter]:
    fake, endpoint = zotero
    writes.store_key(SERVER_ID, KEY, "10.0.8")
    return fake, writes.LocalApiWriter.connect(endpoint)


class TestCreateItems:
    def test_keys_versions_and_headers(self, zotero: tuple[Fake, str]) -> None:
        fake, writer = _writer(zotero)

        def create(headers: dict[str, str], body: Any) -> tuple[int, Any, dict[str, str]]:
            successful = {str(i): {"key": e["key"], "version": 7} for i, e in enumerate(body)}
            return 200, {"successful": successful, "success": {}, "unchanged": {}, "failed": {}}, {}

        fake.on("POST", "/api/users/0/items", create)
        result = writer.create_items([{"itemType": "journalArticle", "title": "A"},
                                      {"itemType": "book", "key": "ABCD2345", "title": "B"}])
        assert result.ok and [i.status for i in result.items] == ["created", "created"]
        _, _, headers, body = fake.requests[-1]
        assert headers["zotero-api-key"] == KEY and headers["zotero-server-id"] == SERVER_ID
        assert "key=" not in fake.requests[-1][1]
        assert all(e["version"] == 0 and len(e["key"]) == 8 for e in body) and body[1]["key"] == "ABCD2345"
        assert set(body[0]["key"]) <= set(writes._KEY_ALPHABET)
        assert 5 <= len(headers["zotero-write-token"]) <= 32

    def test_batches_of_fifty(self, zotero: tuple[Fake, str]) -> None:
        fake, writer = _writer(zotero)
        sizes: list[int] = []

        def create(headers: dict[str, str], body: Any) -> tuple[int, Any, dict[str, str]]:
            sizes.append(len(body))
            return 200, {"successful": {str(i): {"version": 1} for i in range(len(body))}}, {}

        fake.on("POST", "/api/users/0/items", create)
        result = writer.create_items([{"itemType": "note"}] * 120)
        assert sizes == [50, 50, 20] and [i.index for i in result.items] == list(range(120))

    def test_a_failing_later_batch_keeps_earlier_results_and_keys(self, zotero: tuple[Fake, str]) -> None:
        fake, writer = _writer(zotero)
        calls: list[int] = []

        def create(headers: dict[str, str], body: Any) -> tuple[int, Any, dict[str, str]]:
            calls.append(len(body))
            if len(calls) == 2:
                return 401, "Invalid or expired API key", {}
            return 200, {"successful": {str(i): {"version": 1} for i in range(len(body))}}, {}

        fake.on("POST", "/api/users/0/items", create)
        items = writes.assign_item_keys([{"itemType": "note"}] * 120)
        with pytest.raises(writes.LocalApiWriteError) as raised:
            writer.create_items(items)
        error = raised.value
        keys = [item["key"] for item in items]
        assert error.outcome == writes.NOT_APPLIED and calls == [50, 50]
        assert [r.key for r in error.completed] == keys[:50] and all(r.status == "created" for r in error.completed)
        assert error.keys == keys[50:100] and error.unsent_keys == keys[100:]

    def test_assigned_keys_are_kept(self) -> None:
        items = writes.assign_item_keys([{"itemType": "book"}, {"itemType": "book", "key": "ABCD2345"}])
        assert len(items[0]["key"]) == 8 and items[1]["key"] == "ABCD2345"
        assert writes.assign_item_keys(items) == items

    def test_per_item_failure_is_reported_not_raised(self, zotero: tuple[Fake, str]) -> None:
        fake, writer = _writer(zotero)
        fake.on("POST", "/api/users/0/items", lambda h, b: (200, {
            "successful": {"0": {"version": 3}},
            "failed": {"1": {"key": b[1]["key"], "code": 412, "message": "item version mismatch"}},
        }, {}))
        result = writer.create_items([{"itemType": "book"}, {"itemType": "book", "key": "EXISTS23"}])
        assert not result.ok
        assert (result.items[1].status, result.items[1].code, result.items[1].key) == ("failed", 412, "EXISTS23")

    @pytest.mark.parametrize("status", [401, 403, 412, 428, 400])
    def test_refused_batch_is_not_applied(self, zotero: tuple[Fake, str], status: int) -> None:
        fake, writer = _writer(zotero)
        fake.on("POST", "/api/users/0/items", lambda h, b: (status, "refused", {}))
        with pytest.raises(writes.LocalApiWriteError) as raised:
            writer.create_items([{"itemType": "book"}])
        assert raised.value.outcome == writes.NOT_APPLIED and raised.value.status == status
        assert KEY not in str(raised.value)

    @pytest.mark.parametrize("answer", [
        (500, "boom", {}),
        (200, "not json", {}),
        (200, {"successful": {}}, {}),  # the item is not mentioned
    ])
    def test_unclear_answers_are_unknown_with_the_keys(self, zotero: tuple[Fake, str], answer: Any) -> None:
        fake, writer = _writer(zotero)
        fake.on("POST", "/api/users/0/items", lambda h, b: answer)
        with pytest.raises(writes.LocalApiWriteError) as raised:
            writer.create_items([{"itemType": "book", "key": "KNOWN234"}])
        assert raised.value.outcome == writes.UNKNOWN and raised.value.keys == ["KNOWN234"]

    def test_refused_connection_is_not_applied(self) -> None:
        writer = writes.LocalApiWriter("http://127.0.0.1:9/api", SERVER_ID, KEY, timeout=20)
        with pytest.raises(writes.LocalApiWriteError) as raised:
            writer.create_items([{"itemType": "book"}])
        assert raised.value.outcome == writes.NOT_APPLIED

    def test_timeout_is_unknown(self) -> None:
        writer = writes.LocalApiWriter("http://127.0.0.1:9/api", SERVER_ID, KEY)
        with patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
            with pytest.raises(writes.LocalApiWriteError) as raised:
                writer.create_items([{"itemType": "book", "key": "KNOWN234"}])
        assert raised.value.outcome == writes.UNKNOWN and raised.value.keys == ["KNOWN234"]


class TestPatchAndTrash:
    def test_trash_sends_deleted_with_the_version(self, zotero: tuple[Fake, str]) -> None:
        fake, writer = _writer(zotero)
        fake.on("PATCH", "/api/users/0/items/ITEMKEY2", lambda h, b: (204, "", {"Last-Modified-Version": "12"}))
        assert writer.trash_item("ITEMKEY2", 11) == 12
        _, _, headers, body = fake.requests[-1]
        assert body == {"deleted": True} and headers["if-unmodified-since-version"] == "11"

    def test_stale_version_is_not_applied(self, zotero: tuple[Fake, str]) -> None:
        fake, writer = _writer(zotero)
        fake.on("PATCH", "/api/users/0/items/ITEMKEY2", lambda h, b: (412, "modified since", {}))
        with pytest.raises(writes.LocalApiWriteError) as raised:
            writer.trash_item("ITEMKEY2", 1)
        assert (raised.value.outcome, raised.value.status) == (writes.NOT_APPLIED, 412)


class TestCli:
    def _run(self, *args: str) -> tuple[int, str]:
        import contextlib
        import io

        from zotero_pdf_text.cli import main

        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc = main(["zotero-local-api", *args])
        return rc, out.getvalue()

    def test_status_reports_access_without_the_key(self, zotero: tuple[Fake, str]) -> None:
        _, endpoint = zotero
        writes.store_key(SERVER_ID, KEY, "10.0.8")
        rc, out = self._run("status", "--endpoint", endpoint, "--json")
        payload = json.loads(out)
        assert rc == 0 and payload["write_access_stored"] is True and KEY not in out

    def test_authorize_then_forget(self, zotero: tuple[Fake, str]) -> None:
        fake, endpoint = zotero
        fake.on("POST", "/api/local/authorize", _grant(True))
        rc, out = self._run("authorize", "--endpoint", endpoint, "--json")
        assert rc == 0 and json.loads(out)["outcome"] == "authorized" and KEY not in out
        rc, out = self._run("forget", "--endpoint", endpoint, "--json")
        assert rc == 0 and json.loads(out)["forgotten"] is True
        assert writes.stored_key(SERVER_ID) is None

    def test_denied_authorize_exits_one(self, zotero: tuple[Fake, str]) -> None:
        fake, endpoint = zotero
        fake.on("POST", "/api/local/authorize", lambda h, b: (403, {"denied": True}, {}))
        rc, _ = self._run("authorize", "--endpoint", endpoint)
        assert rc == 1
