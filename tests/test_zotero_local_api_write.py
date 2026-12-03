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

from zotero_pdf_text import zotero_local_api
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


class TestWindowsKeyFileLocation:
    """The key lives in %LOCALAPPDATA% (not synced by roaming profiles); a roaming file moves there."""

    @pytest.fixture
    def windows(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
        monkeypatch.delenv(writes.KEY_FILE_ENV, raising=False)
        monkeypatch.setattr(writes.sys, "platform", "win32")
        monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
        return (tmp_path / "Roaming" / writes.APP_NAME / "local-api-keys.json",
                tmp_path / "Local" / writes.APP_NAME / "local-api-keys.json")

    def test_new_keys_go_to_local_app_data(self, windows: tuple[Path, Path]) -> None:
        roaming, local = windows
        assert writes.key_file_path() == local
        writes.store_key(SERVER_ID, KEY, "10.0.8")
        assert local.is_file() and not roaming.exists()

    def test_a_read_uses_a_roaming_key_file_without_moving_it(self, windows: tuple[Path, Path]) -> None:
        """check-setup and `zotero-local-api status` only read, so they must not move files."""
        roaming, local = windows
        writes._save_keys(roaming, {SERVER_ID: {"key": KEY}})
        writes._save_keys(local, {"otherserver1": {"key": "OTHER"}})
        assert writes.stored_key(SERVER_ID) == KEY and writes.stored_key("otherserver1") == "OTHER"
        assert roaming.is_file() and writes.stored_key(SERVER_ID, local) is None

    def test_a_write_moves_the_roaming_key_file(self, windows: tuple[Path, Path]) -> None:
        roaming, local = windows
        writes._save_keys(roaming, {SERVER_ID: {"key": "OLD"}, "otherserver1": {"key": "OTHER"}})
        writes._save_keys(local, {SERVER_ID: {"key": KEY}})
        writes.store_key("thirdserver1", "THIRD", "10.0.8")
        assert not roaming.exists()
        assert [writes.stored_key(s, local) for s in (SERVER_ID, "otherserver1", "thirdserver1")] == [
            KEY, "OTHER", "THIRD"]

    def test_authorize_moves_the_roaming_key_file(self, windows: tuple[Path, Path], zotero: tuple[Fake, str]) -> None:
        roaming, local = windows
        writes._save_keys(roaming, {"otherserver1": {"key": "OTHER"}})
        fake, endpoint = zotero
        fake.on("POST", "/api/local/authorize", _grant(True))
        assert writes.authorize(endpoint).ok
        assert not roaming.exists()
        assert (writes.stored_key(SERVER_ID, local), writes.stored_key("otherserver1", local)) == (KEY, "OTHER")

    def test_authorize_keeps_the_key_when_the_roaming_file_cannot_be_removed(
        self, windows: tuple[Path, Path], zotero: tuple[Fake, str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        roaming, local = windows
        writes._save_keys(roaming, {"otherserver1": {"key": "OTHER"}})
        unlink = Path.unlink

        def locked(self: Path, missing_ok: bool = False) -> None:
            if self == roaming:
                raise PermissionError("in use")
            unlink(self, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", locked)
        fake, endpoint = zotero
        fake.on("POST", "/api/local/authorize", _grant(True))
        result = writes.authorize(endpoint)
        assert result.ok and str(roaming) in result.message
        assert writes.stored_key(SERVER_ID, local) == KEY and roaming.is_file()

    def test_a_corrupt_roaming_file_is_ignored_with_a_warning(
        self, windows: tuple[Path, Path], caplog: pytest.LogCaptureFixture
    ) -> None:
        roaming, local = windows
        roaming.parent.mkdir(parents=True)
        roaming.write_text("{not json", encoding="utf-8")
        writes._save_keys(local, {"otherserver1": {"key": "OTHER"}})
        assert writes.stored_key("otherserver1") == "OTHER" and writes.stored_key(SERVER_ID) is None
        writes.store_key(SERVER_ID, KEY, "10.0.8")
        assert writes.stored_key(SERVER_ID) == KEY
        assert roaming.read_text(encoding="utf-8") == "{not json"  # left for the user to delete
        assert str(roaming) in caplog.text

    def test_a_roaming_file_another_process_moved_first_is_no_error(
        self, windows: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        roaming, local = windows
        writes._save_keys(roaming, {SERVER_ID: {"key": KEY}})
        save = writes._save_keys

        def save_then_lose_the_race(path: Path, keys: dict[str, dict[str, Any]]) -> None:
            save(path, keys)
            roaming.unlink(missing_ok=True)  # the other process removed it in between

        monkeypatch.setattr(writes, "_save_keys", save_then_lose_the_race)
        writes.store_key("otherserver1", "OTHER", "10.0.8")
        assert writes.stored_key(SERVER_ID, local) == KEY

    def test_forget_also_removes_the_roaming_copy(self, windows: tuple[Path, Path]) -> None:
        roaming, local = windows
        writes._save_keys(roaming, {SERVER_ID: {"key": KEY}, "otherserver1": {"key": "OTHER"}})
        assert writes.forget_key(SERVER_ID)
        assert not roaming.exists() and writes.stored_key(SERVER_ID) is None
        assert writes.stored_key("otherserver1") == "OTHER"

    @staticmethod
    def _lock(monkeypatch: pytest.MonkeyPatch, roaming: Path, *, rewrite: bool) -> None:
        """Make the roaming file undeletable and, unless ``rewrite``, unwritable too."""
        unlink, write_text = Path.unlink, Path.write_text

        def locked_unlink(self: Path, missing_ok: bool = False) -> None:
            if self == roaming:
                raise PermissionError("in use")
            unlink(self, missing_ok=missing_ok)

        def locked_write(self: Path, *args: Any, **kwargs: Any) -> int:
            if self == roaming and not rewrite:
                raise PermissionError("read-only")
            return write_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", locked_unlink)
        monkeypatch.setattr(Path, "write_text", locked_write)

    def test_forget_works_when_the_roaming_file_cannot_be_removed(
        self, windows: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        roaming, local = windows
        writes._save_keys(roaming, {SERVER_ID: {"key": KEY}, "otherserver1": {"key": "OTHER"}})
        self._lock(monkeypatch, roaming, rewrite=True)
        warnings: list[str] = []
        assert writes.forget_key(SERVER_ID, warnings=warnings)
        assert writes.stored_key(SERVER_ID) is None and writes.stored_key("otherserver1") == "OTHER"
        assert roaming.is_file() and writes.stored_key(SERVER_ID, roaming) is None
        assert len(warnings) == 1 and str(roaming) in warnings[0]

    def test_the_forget_warning_does_not_claim_a_key_it_did_not_find(
        self, windows: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        roaming, local = windows
        writes._save_keys(roaming, {"otherserver1": {"key": "OTHER"}})
        writes._save_keys(local, {SERVER_ID: {"key": KEY}})
        self._lock(monkeypatch, roaming, rewrite=False)
        warnings: list[str] = []
        assert writes.forget_key(SERVER_ID, warnings=warnings)
        assert writes.stored_key(SERVER_ID) is None
        assert len(warnings) == 1 and str(roaming) in warnings[0] and "taken out" not in warnings[0]

    def test_forget_says_so_when_the_key_stays_in_the_roaming_file(
        self, windows: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        roaming, local = windows
        writes._save_keys(roaming, {SERVER_ID: {"key": KEY}})
        self._lock(monkeypatch, roaming, rewrite=False)
        with pytest.raises(writes.LocalApiWriteError, match="still") as raised:
            writes.forget_key(SERVER_ID)
        assert str(roaming) in str(raised.value)
        assert writes.stored_key(SERVER_ID, local) is None  # gone from the local file all the same

    def test_cli_forget_reports_the_roaming_file_it_could_not_remove(
        self, windows: tuple[Path, Path], zotero: tuple[Fake, str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        roaming, _ = windows
        writes._save_keys(roaming, {SERVER_ID: {"key": KEY}})
        self._lock(monkeypatch, roaming, rewrite=True)
        rc, out = TestCli()._run("forget", "--endpoint", zotero[1], "--json")
        payload = json.loads(out)
        assert rc == 0 and payload["forgotten"] is True
        assert any(str(roaming) in warning for warning in payload["warnings"])

    def test_the_override_is_used_as_is(self, windows: tuple[Path, Path], tmp_path: Path,
                                        monkeypatch: pytest.MonkeyPatch) -> None:
        roaming, _ = windows
        writes._save_keys(roaming, {SERVER_ID: {"key": KEY}})
        monkeypatch.setenv(writes.KEY_FILE_ENV, str(tmp_path / "chosen.json"))
        assert writes.stored_key(SERVER_ID) is None and roaming.is_file()


class TestLocalOnly:
    def test_proxy_settings_are_ignored(self, zotero: tuple[Fake, str], monkeypatch: pytest.MonkeyPatch) -> None:
        """The key and PDF bytes must not go to a proxy named by HTTP_PROXY (here a closed port)."""
        for name in ("NO_PROXY", "no_proxy"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
        monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
        fake, writer = _writer(zotero)
        fake.on("PATCH", "/api/users/0/items/ITEMKEY2", lambda h, b: (204, "", {"Last-Modified-Version": "12"}))
        assert writer.trash_item("ITEMKEY2", 11) == 12
        assert fake.requests[-1][2]["zotero-api-key"] == KEY

    @pytest.mark.parametrize("endpoint", ["http://192.168.1.20:23119/api", "http://zotero.example:23119/api",
                                          "http://0.0.0.0:23119/api"])
    def test_a_writer_refuses_a_non_loopback_endpoint(self, endpoint: str) -> None:
        with pytest.raises(writes.LocalApiWriteError, match="refusing") as raised:
            writes.LocalApiWriter(endpoint, SERVER_ID, KEY)
        assert raised.value.outcome == writes.NOT_APPLIED and KEY not in str(raised.value)

    @pytest.mark.parametrize("endpoint", ["http://127.0.0.1:23119/api", "http://localhost:23119/api",
                                          "http://[::1]:23119/api", "http://127.0.0.2:23119/api"])
    def test_loopback_endpoints_are_accepted(self, endpoint: str) -> None:
        writes.LocalApiWriter(endpoint, SERVER_ID, KEY)

    def test_authorize_refuses_a_non_loopback_endpoint(self) -> None:
        result = writes.authorize("http://192.168.1.20:23119/api")
        assert result.outcome == "unavailable" and "refusing" in result.message

    def test_a_path_is_not_an_item_key(self, zotero: tuple[Fake, str]) -> None:
        fake, writer = _writer(zotero)
        sent = len(fake.requests)
        with pytest.raises(writes.LocalApiWriteError, match="not a Zotero item key"):
            writer.trash_item("../../x?y", 1)
        assert len(fake.requests) == sent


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

    def test_an_unreadable_key_file_is_refused_before_asking(self, zotero: tuple[Fake, str]) -> None:
        fake, endpoint = zotero
        fake.on("POST", "/api/local/authorize", _grant(True))
        writes.key_file_path().write_text("{not json", encoding="utf-8")
        result = writes.authorize(endpoint)
        assert result.outcome == "unavailable" and str(writes.key_file_path()) in result.message
        assert not [r for r in fake.requests if r[1] == "/api/local/authorize"]

    def test_a_key_that_cannot_be_saved_is_reported_not_raised(
        self, zotero: tuple[Fake, str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake, endpoint = zotero
        fake.on("POST", "/api/local/authorize", _grant(True))

        def disk_full(*args: Any, **kwargs: Any) -> Any:
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(writes.tempfile, "mkstemp", disk_full)
        result = writes.authorize(endpoint)
        assert not result.ok and "not" in result.message and str(writes.key_file_path()) in result.message
        assert KEY not in result.message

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
        with patch.object(zotero_local_api._LOCAL_OPENER, "open", side_effect=TimeoutError("timed out")):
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

    @pytest.mark.parametrize("key", [".", "..", "", "ABCD/234", "%2e%2e"])
    def test_a_key_that_is_not_an_item_key_is_refused_unsent(self, zotero: tuple[Fake, str], key: str) -> None:
        fake, writer = _writer(zotero)
        sent = len(fake.requests)
        for write in (lambda: writer.trash_item(key, 1), lambda: writer.erase_item(key, 1),
                      lambda: writer.upload_attachment_file(key, b"x", "a.pdf", md5="0", mtime_ms=0,
                                                            content_type="application/pdf")):
            with pytest.raises(writes.LocalApiWriteError, match="not a Zotero item key") as raised:
                write()
            assert raised.value.outcome == writes.NOT_APPLIED
        assert len(fake.requests) == sent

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

    def test_authorize_with_an_unreadable_key_file_exits_one_without_asking(
        self, zotero: tuple[Fake, str]
    ) -> None:
        fake, endpoint = zotero
        fake.on("POST", "/api/local/authorize", _grant(True))
        writes.key_file_path().write_text("{not json", encoding="utf-8")
        rc, out = self._run("authorize", "--endpoint", endpoint, "--json")
        assert rc == 1 and str(writes.key_file_path()) in json.loads(out)["message"]
        assert not [r for r in fake.requests if r[1] == "/api/local/authorize"]

    def test_authorize_reports_a_key_store_error(self, zotero: tuple[Fake, str]) -> None:
        _, endpoint = zotero
        failure = writes.LocalApiWriteError("cannot write the local API key file X", outcome=writes.NOT_APPLIED)
        with patch.object(writes, "authorize", side_effect=failure):
            rc, out = self._run("authorize", "--endpoint", endpoint, "--json")
        assert rc == 1 and "cannot write" in json.loads(out)["error"]

    def test_denied_authorize_exits_one(self, zotero: tuple[Fake, str]) -> None:
        fake, endpoint = zotero
        fake.on("POST", "/api/local/authorize", lambda h, b: (403, {"denied": True}, {}))
        rc, _ = self._run("authorize", "--endpoint", endpoint)
        assert rc == 1
