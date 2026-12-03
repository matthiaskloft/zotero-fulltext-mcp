"""`zotero-write apply` through the local API, against a fake Zotero 10 that keeps items in memory."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest

from zotero_pdf_text import doi_import
from zotero_pdf_text import zotero_local_api_write as writes
from zotero_pdf_text.ingestion import ImportCandidate
from zotero_pdf_text.zotero_write import WritePlanRecord, apply_write_plan, write_plan

SERVER_ID = "abcdefghijkl"
_KEY_DIGITS = str.maketrans("01", "QR")  # Zotero keys have no 0 or 1
TARGETS = [{"id": "L1", "name": "My Library", "level": 0}, {"id": "C7", "name": "Inbox", "level": 1},
           {"id": "L5", "name": "Group", "level": 0}]
GROUP_SELECTED = {"libraryID": 5, "libraryName": "Group", "libraryEditable": True, "editable": True,
                  "id": None, "name": "Group", "targets": TARGETS}
SCHEMA = {"itemTypes": [
    {"itemType": "journalArticle", "fields": [
        {"field": "title"}, {"field": "DOI"}, {"field": "date"}, {"field": "url"},
        {"field": "publicationTitle"}], "creatorTypes": [{"creatorType": "author", "primary": True},
                                                        {"creatorType": "editor"}]},
    {"itemType": "conferencePaper", "fields": [
        {"field": "title"}, {"field": "DOI"}, {"field": "date"},
        {"field": "proceedingsTitle", "baseField": "publicationTitle"}],
     "creatorTypes": [{"creatorType": "author", "primary": True}, {"creatorType": "editor"}]},
    {"itemType": "book", "fields": [{"field": "title"}, {"field": "date"}, {"field": "publisher"}],
     "creatorTypes": [{"creatorType": "author", "primary": True}]},
    {"itemType": "computerProgram", "fields": [{"field": "title"}],
     "creatorTypes": [{"creatorType": "programmer", "primary": True}, {"creatorType": "contributor"}]},
]}


class FakeZotero:
    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}
        self.version = 10
        self.posts: list[list[dict[str, Any]]] = []
        self.patches: list[tuple[str, dict[str, Any], str]] = []
        self.post_status = 200
        self.base = Path(".")  # the linked attachment base directory, for `attachments:` paths
        # The connector: the selection in Zotero's window, and what /connector/import saves.
        self.selected: dict[str, Any] = {"libraryID": 1, "libraryName": "My Library", "libraryEditable": True,
                                         "editable": True, "id": 7, "name": "Inbox", "targets": TARGETS}
        self.selected_after: dict[int, dict[str, Any]] = {}  # from the n-th call on, answer this
        self.selection_calls = 0
        self.imports: list[str] = []
        self.import_items: list[dict[str, Any]] | None = None  # None: one item from the CSL record
        self.import_delay = 0.0
        self.patch_status: dict[str, int] = {}  # key -> status a PATCH of it gets

    def add(self, key: str, **data: Any) -> None:
        self.version += 1
        self.items[key] = {"key": key, "version": self.version, **data}

    def top(self) -> list[dict[str, Any]]:
        return [{"key": k, "version": d["version"], "data": d} for k, d in self.items.items()
                if not d.get("deleted") and not d.get("parentItem")]


@pytest.fixture
def zotero() -> Iterator[tuple[FakeZotero, str]]:
    fake = FakeZotero()

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, status: int, payload: Any, headers: dict[str, str] | None = None) -> None:
            data = payload.encode() if isinstance(payload, str) else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("X-Zotero-Version", "10.0.8")
            self.send_header("Zotero-Server-ID", SERVER_ID)
            if isinstance(payload, list):
                self.send_header("Total-Results", str(len(payload)))
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            if path == "/api/":
                return self._reply(200, "ok")
            if path == "/api/schema":
                return self._reply(200, SCHEMA)
            if path == "/api/users/0/items/top":
                return self._reply(200, fake.top())
            if path.endswith("/children"):
                parent = path.rsplit("/", 2)[-2]
                if parent not in fake.items:
                    return self._reply(200, [])
                return self._reply(200, [{"key": k, "version": d["version"], "data": d}
                                         for k, d in fake.items.items() if d.get("parentItem") == parent])
            if path.endswith("/file/view/url"):
                data = fake.items.get(path.split("/")[-4], {})
                stored = str(data.get("path") or "")
                if stored.startswith("attachments:"):
                    return self._reply(200, (fake.base / stored.removeprefix("attachments:")).resolve().as_uri())
                if stored:
                    return self._reply(200, Path(stored).as_uri())
                return self._reply(404, "Not found")
            key = path.rsplit("/", 1)[-1]
            if path.startswith("/api/users/0/items/") and key in fake.items:
                data = fake.items[key]
                return self._reply(200, {"key": key, "version": data["version"], "data": data})
            return self._reply(404, "Not found")

        def _connector(self, path: str, raw: bytes) -> None:
            if path == "/connector/getSelectedCollection":
                fake.selection_calls += 1
                answer = fake.selected
                for since, selected in sorted(fake.selected_after.items()):
                    if fake.selection_calls >= since:
                        answer = selected
                return self._reply(200, answer)
            if path != "/connector/import":
                return self._reply(404, "Not found")
            fake.imports.append(raw.decode())
            time.sleep(fake.import_delay)
            if fake.selected["libraryID"] != 1:
                return self._reply(500, {"libraryEditable": False})
            record = json.loads(raw)
            entries = fake.import_items if fake.import_items is not None else [
                {"itemType": "journalArticle", "title": record["title"], "DOI": record["DOI"]}]
            collections = [f"COLL{fake.selected['id']:04d}"] if fake.selected.get("id") else []
            saved = []
            for entry in entries:
                key = f"IMP{len(fake.items):05d}".translate(_KEY_DIGITS)  # a valid Zotero key
                fake.add(key, collections=collections, **entry)
                saved.append(fake.items[key])
            return self._reply(201, saved)

        def do_POST(self) -> None:  # noqa: N802
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            path = urlsplit(self.path).path
            if path.startswith("/connector/"):
                return self._connector(path, raw)
            body = json.loads(raw)
            fake.posts.append(body)
            if fake.post_status != 200:
                return self._reply(fake.post_status, "boom")
            successful, failed = {}, {}
            for i, entry in enumerate(body):
                if entry["key"] in fake.items:
                    failed[str(i)] = {"key": entry["key"], "code": 412, "message": "item version mismatch"}
                    continue
                fake.add(entry["key"], **{k: v for k, v in entry.items() if k not in {"key", "version"}})
                successful[str(i)] = {"key": entry["key"], "version": fake.version}
            self._reply(200, {"successful": successful, "failed": failed, "unchanged": {}})

        def do_PATCH(self) -> None:  # noqa: N802
            key = urlsplit(self.path).path.rsplit("/", 1)[-1]
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            expected = self.headers["If-Unmodified-Since-Version"]
            fake.patches.append((key, body, expected))
            if key not in fake.items:
                return self._reply(404, "Not found")
            if key in fake.patch_status:
                return self._reply(fake.patch_status[key], "no")
            if fake.items[key]["version"] > int(expected):
                return self._reply(412, "modified since")
            fake.version += 1
            fake.items[key].update(body, version=fake.version)
            self._reply(204, "", {"Last-Modified-Version": str(fake.version)})

        def log_message(self, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    writes.store_key(SERVER_ID, "K" * 32, "10.0.8")
    try:
        yield fake, f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def _record(operation: str, *, target: dict[str, str] | None = None, risk: str = "low",
            metadata_strategy: str = "supplied_metadata", pdf_strategy: str = "metadata_only",
            **candidate: str) -> WritePlanRecord:
    return WritePlanRecord(
        operation=operation, approval_status="approved", risk_level=risk,
        candidate=ImportCandidate(**candidate), target=target or {}, dedupe={"action": "test"},
        metadata_strategy=metadata_strategy, pdf_strategy=pdf_strategy,
    )


def _csl_record(doi: str) -> doi_import.DoiRecord:
    """doi.org's answer for ``doi``: a CSL JSON record, which the fake connector imports."""
    record = {"type": "article-journal", "title": f"Imported {doi_import.clean_doi(doi)}", "DOI": doi_import.clean_doi(doi)}
    return doi_import.DoiRecord(text=json.dumps(record), content_type="application/vnd.citationstyles.csl+json")


def _apply(tmp_path: Path, origin: str, records: list[WritePlanRecord], *, fetch: Any = _csl_record,
           **kwargs: Any) -> Any:
    plan = tmp_path / "plan.jsonl"
    write_plan(plan, records)
    bridge = f"{origin}/debug-bridge/execute"
    with (
        patch("zotero_pdf_text.zotero_write.execute_javascript") as script,
        patch("zotero_pdf_text.doi_import.fetch_doi_record", side_effect=fetch),
    ):
        result = apply_write_plan(plan, tmp_path / "apply.js", approve=True, bbt_endpoint=bridge, **kwargs)
    return result, script


class TestCreate:
    def test_creates_with_schema_fields_and_creators(self, tmp_path: Path, zotero: tuple[FakeZotero, str]) -> None:
        fake, origin = zotero
        result, script = _apply(tmp_path, origin, [_record(
            "create_item", title="A Paper", doi="10.1000/a", year="2020", venue="Journal X",
            authors="Doe, Jane; Plato; Ann Marie Smith",
        )])
        script.assert_not_called()
        assert result.via == "local_api" and result.ok and not result.auto_run_timed_out
        [line] = result.results
        key = line.removeprefix("create_item: CREATED item ")
        item = fake.items[key]
        assert (item["itemType"], item["title"], item["DOI"], item["date"], item["publicationTitle"]) == (
            "journalArticle", "A Paper", "10.1000/a", "2020", "Journal X")
        assert item["creators"] == [
            {"creatorType": "author", "firstName": "Jane", "lastName": "Doe"},
            {"creatorType": "author", "name": "Plato"},
            {"creatorType": "author", "firstName": "Ann Marie", "lastName": "Smith"},
        ]
        assert "audit copy" in result.instructions and (tmp_path / "apply.js").is_file()

    def test_existing_and_in_run_duplicates_are_skipped(self, tmp_path: Path, zotero: tuple[FakeZotero, str]) -> None:
        fake, origin = zotero
        fake.add("PREVITM2", itemType="journalArticle", title="Old", DOI="10.1000/OLD")
        fake.add("TRASHED2", itemType="journalArticle", title="Binned", deleted=True)
        fake.add("NTEITM23", itemType="note", title="Twin")
        result, _ = _apply(tmp_path, origin, [
            _record("create_item", title="Different title", doi=" 10.1000/old "),
            _record("create_item", title="Twin", doi="10.1000/twin"),
            _record("create_item", title="twin ", doi=""),
            _record("create_item", title="Binned"),
        ])
        assert result.results[0] == "create_item: SKIP existing item PREVITM2"
        twin_key = result.results[1].removeprefix("create_item: CREATED item ")
        assert result.results[2] == f"create_item: SKIP existing item {twin_key}"
        assert result.results[3].startswith("create_item: CREATED item ")  # trashed items do not count
        assert sum(len(batch) for batch in fake.posts) == 2

    def test_invalid_field_and_venue_mapping_warn_like_the_script(
        self, tmp_path: Path, zotero: tuple[FakeZotero, str]
    ) -> None:
        fake, origin = zotero
        result, _ = _apply(tmp_path, origin, [
            _record("create_item", title="A Book", doi="10.1007/978-1-4613-8643-8", venue="Springer",
                    authors="Doe, Jane, Roe, Rick"),
        ])
        # The script's order: field checks first, then the author split.
        assert result.results[0] == 'WARN A Book: field "DOI" is not valid for item type book; skipped'
        assert result.results[1].startswith('WARN author entry "Doe, Jane, Roe, Rick" contains several commas')
        key = result.results[-1].removeprefix("create_item: CREATED item ")
        assert fake.items[key]["publisher"] == "Springer" and "DOI" not in fake.items[key]

    def test_unknown_outcome_sets_auto_run_timed_out(self, tmp_path: Path, zotero: tuple[FakeZotero, str]) -> None:
        fake, origin = zotero
        fake.post_status = 500
        result, script = _apply(tmp_path, origin, [_record("create_item", title="Maybe")])
        script.assert_not_called()
        assert result.via == "local_api" and result.auto_run_timed_out
        assert "do not rerun" in result.instructions and result.results[-1].startswith("UNKNOWN create_item:")

    def test_unknown_outcome_marks_later_rows_not_run(self, tmp_path: Path, zotero: tuple[FakeZotero, str]) -> None:
        fake, origin = zotero
        fake.post_status = 500
        result, _ = _apply(tmp_path, origin, [_record("create_item", title="Maybe"),
                                              _record("create_item", title="Later"),
                                              _record("trash_item", target={"zotero_parent_key": "ABCD2345"},
                                                      risk="destructive")])
        assert result.results[0].startswith("UNKNOWN create_item:")
        assert result.results[1:] == ["NOT RUN create_item (row 2)", "NOT RUN trash_item (row 3)"]
        assert len(fake.posts) == 1

    def test_an_unexpected_error_keeps_earlier_rows_and_stops_like_an_unknown_outcome(
        self, tmp_path: Path, zotero: tuple[FakeZotero, str]
    ) -> None:
        """Row 2 raises something no handler expects: row 1's result survives, row 3 is not run."""
        fake, origin = zotero

        def broken(doi: str, **_: Any) -> doi_import.DoiRecord:
            raise RuntimeError("something nobody planned for")

        result, script = _apply(tmp_path, origin, [
            _record("create_item", title="Row one"),
            _record("create_item", title="Row two", doi="10.1000/two", metadata_strategy="zotero_identifier"),
            _record("create_item", title="Row three"),
        ], fetch=broken)
        script.assert_not_called()
        assert result.via == "local_api" and result.auto_run_timed_out
        assert result.results[0].startswith("create_item: CREATED item ")
        assert result.results[1].startswith("UNKNOWN create_item: unexpected error (RuntimeError: something nobody")
        assert result.results[2] == "NOT RUN create_item (row 3)"
        assert sum(len(batch) for batch in fake.posts) == 1

    def test_an_unexpected_error_in_row_one_does_not_claim_anything_was_applied(
        self, tmp_path: Path, zotero: tuple[FakeZotero, str]
    ) -> None:
        fake, origin = zotero

        def broken(doi: str, **_: Any) -> doi_import.DoiRecord:
            raise RuntimeError("something nobody planned for")

        result, _ = _apply(tmp_path, origin, [
            _record("create_item", title="Row one", doi="10.1000/one", metadata_strategy="zotero_identifier"),
            _record("create_item", title="Row two"),
        ], fetch=broken)
        assert not fake.posts and result.auto_run_timed_out
        assert "Applied" not in result.instructions and "did not confirm" not in result.instructions
        assert "unexpected error in row 1 (RuntimeError: something nobody planned for)" in result.instructions
        assert result.instructions.count("unexpected error") == 1
        assert "check Zotero" in result.instructions and "do not rerun this apply" in result.instructions

    def test_an_unexpected_error_after_earlier_rows_says_which_row_stopped(
        self, tmp_path: Path, zotero: tuple[FakeZotero, str]
    ) -> None:
        _, origin = zotero

        def broken(doi: str, **_: Any) -> doi_import.DoiRecord:
            raise RuntimeError("something nobody planned for")

        result, _ = _apply(tmp_path, origin, [
            _record("create_item", title="Row one"),
            _record("create_item", title="Row two", doi="10.1000/two", metadata_strategy="zotero_identifier"),
        ], fetch=broken)
        assert "did not confirm" not in result.instructions
        assert "unexpected error in row 2" in result.instructions and "do not rerun this apply" in result.instructions

    def test_an_unexpected_error_names_the_item_its_row_created(
        self, tmp_path: Path, zotero: tuple[FakeZotero, str]
    ) -> None:
        _, origin = zotero
        pdf = tmp_path / "paper.pdf"
        pdf.write_bytes(b"%PDF-1.4")
        with patch("zotero_pdf_text.zotero_write_local_api._link", side_effect=RuntimeError("link broke")):
            result, _ = _apply(tmp_path, origin, [_record(
                "create_item_with_linked_pdf", pdf_strategy="link_local_pdf", title="New paper", pdf_path=str(pdf),
            )])
        created = result.results[0].removeprefix("create_item_with_linked_pdf: CREATED item ")
        assert result.results[1].startswith("UNKNOWN create_item_with_linked_pdf: unexpected error")
        assert result.results[1].endswith(f"Keys involved: {created}")

    def test_a_plan_key_that_is_not_an_item_key_is_refused_before_any_request(
        self, tmp_path: Path, zotero: tuple[FakeZotero, str]
    ) -> None:
        fake, origin = zotero
        with patch("zotero_pdf_text.zotero_local_api._request", side_effect=AssertionError("no request")):
            with pytest.raises(ValueError, match="not a Zotero item key"):
                _apply(tmp_path, origin, [_record("trash_item", target={"zotero_parent_key": ".."},
                                                  risk="destructive")])
        assert not fake.posts and not fake.patches

    def test_a_refused_create_is_an_error_row_and_the_run_goes_on(
        self, tmp_path: Path, zotero: tuple[FakeZotero, str]
    ) -> None:
        fake, origin = zotero
        fake.post_status = 401
        fake.add("BINME234", itemType="book", title="Bin me")
        result, _ = _apply(tmp_path, origin, [
            _record("create_item", title="Refused"), _record("create_item", title="Refused"),
            _record("trash_item", target={"zotero_parent_key": "BINME234"}, risk="destructive"),
        ])
        assert result.results[0].startswith("ERROR create_item:") and result.results[1].startswith("ERROR create_item:")
        assert result.results[2] == "TRASHED BINME234" and not result.auto_run_timed_out

    def test_only_stored_fields_count_for_later_rows(self, tmp_path: Path, zotero: tuple[FakeZotero, str]) -> None:
        """DOI is invalid for book, so two books sharing a DOI are both created, as by the script."""
        fake, origin = zotero
        result, _ = _apply(tmp_path, origin, [
            _record("create_item", title="Book one", doi="10.1007/978-1-4613-8643-8"),
            _record("create_item", title="Book two", doi="10.1007/978-1-4613-8643-8"),
        ])
        assert sum(line.startswith("create_item: CREATED item ") for line in result.results) == 2

    def test_rows_run_in_plan_order(self, tmp_path: Path, zotero: tuple[FakeZotero, str]) -> None:
        """A rename by an earlier row makes a later create of that title a duplicate."""
        fake, origin = zotero
        fake.add("RENAMEME", itemType="journalArticle", title="Old")
        fake.add("BINME234", itemType="journalArticle", title="Binned title")
        result, _ = _apply(tmp_path, origin, [
            _record("update_metadata", target={"zotero_parent_key": "RENAMEME"}, risk="medium", title="New"),
            _record("create_item", title="New"),
            _record("create_item", title="Old"),
            _record("trash_item", target={"zotero_parent_key": "BINME234"}, risk="destructive"),
            _record("create_item", title="Binned title"),
        ])
        assert result.results[:2] == ["UPDATED RENAMEME", "create_item: SKIP existing item RENAMEME"]
        assert result.results[2].startswith("create_item: CREATED item ")
        assert result.results[3] == "TRASHED BINME234"
        assert result.results[4].startswith("create_item: CREATED item ")


class TestUpdateAndTrash:
    def test_update_keeps_blank_fields_maps_venue_and_keeps_other_creators(
        self, tmp_path: Path, zotero: tuple[FakeZotero, str]
    ) -> None:
        fake, origin = zotero
        fake.add("CNFPAP23", itemType="conferencePaper", title="Old", date="2019-05-06", creators=[
            {"creatorType": "author", "firstName": "Old", "lastName": "Author"},
            {"creatorType": "editor", "firstName": "Ed", "lastName": "Itor"}])
        result, _ = _apply(tmp_path, origin, [_record(
            "update_metadata", target={"zotero_parent_key": "CNFPAP23"}, risk="medium",
            title="Updated title", authors="Smith, John", venue="Fixture Venue",
        )])
        assert result.results == ["UPDATED CNFPAP23"]
        item = fake.items["CNFPAP23"]
        assert (item["title"], item["date"], item["proceedingsTitle"]) == ("Updated title", "2019-05-06", "Fixture Venue")
        assert [(c["creatorType"], c["lastName"]) for c in item["creators"]] == [("author", "Smith"), ("editor", "Itor")]
        key, body, _ = fake.patches[-1]
        assert "itemType" not in body and "date" not in body

    def test_update_uses_the_primary_creator_type(self, tmp_path: Path, zotero: tuple[FakeZotero, str]) -> None:
        fake, origin = zotero
        fake.add("PRGRAMS2", itemType="computerProgram", title="P", creators=[
            {"creatorType": "programmer", "lastName": "Old"}, {"creatorType": "contributor", "lastName": "Tributor"}])
        _apply(tmp_path, origin, [_record("update_metadata", target={"zotero_parent_key": "PRGRAMS2"},
                                          risk="medium", title="P", authors="Smith, John")])
        assert [(c["creatorType"], c["lastName"]) for c in fake.items["PRGRAMS2"]["creators"]] == [
            ("programmer", "Smith"), ("contributor", "Tributor")]

    def test_missing_and_trash(self, tmp_path: Path, zotero: tuple[FakeZotero, str]) -> None:
        fake, origin = zotero
        fake.add("BINME234", itemType="book", title="Bin me")
        result, _ = _apply(tmp_path, origin, [
            _record("update_metadata", target={"zotero_parent_key": "VANISH23"}, risk="medium", title="x"),
            _record("trash_item", target={"zotero_parent_key": "BINME234"}, risk="destructive"),
            _record("trash_item", target={"zotero_parent_key": "VANISH23"}, risk="destructive"),
        ])
        assert result.results == [
            "MISSING item VANISH23 for update", "TRASHED BINME234",
            'MISSING item for trash: {"zotero_parent_key":"VANISH23"}',
        ]
        assert fake.items["BINME234"]["deleted"] is True


class TestRouting:
    @pytest.mark.parametrize("record", [
        _record("find_pdf_for_item", target={"zotero_parent_key": "ABCD2345"}, pdf_strategy="find_available_pdf"),
    ])
    def test_plans_the_local_api_cannot_do_go_to_the_bridge_whole(
        self, tmp_path: Path, zotero: tuple[FakeZotero, str], record: WritePlanRecord
    ) -> None:
        fake, origin = zotero
        result, script = _apply(tmp_path, origin, [_record("create_item", title="Plain"), record])
        script.assert_called_once()
        assert result.via == "debug_bridge" and fake.posts == [] and result.local_api_error

    def test_no_auto_run_writes_nothing(self, tmp_path: Path, zotero: tuple[FakeZotero, str]) -> None:
        fake, origin = zotero
        result, script = _apply(tmp_path, origin, [_record("create_item", title="Plain")], auto_run=False)
        script.assert_not_called()
        assert result.via == "manual" and fake.posts == [] and not fake.items

    def test_local_api_can_be_turned_off(self, tmp_path: Path, zotero: tuple[FakeZotero, str]) -> None:
        fake, origin = zotero
        result, script = _apply(tmp_path, origin, [_record("create_item", title="Plain")], local_api=False)
        script.assert_called_once()
        assert result.via == "debug_bridge" and fake.posts == []

    def test_without_write_access_the_bridge_runs(self, tmp_path: Path, zotero: tuple[FakeZotero, str]) -> None:
        fake, origin = zotero
        writes.forget_key(SERVER_ID)
        result, script = _apply(tmp_path, origin, [_record("create_item", title="Plain")])
        script.assert_called_once()
        assert result.via == "debug_bridge" and writes.AUTHORIZE_COMMAND in result.local_api_error


class TestLinkPdf:
    @pytest.fixture
    def pdf(self, tmp_path: Path) -> Path:
        path = tmp_path / "papers" / "paper.pdf"
        path.parent.mkdir()
        path.write_bytes(b"%PDF-1.4 test")
        return path

    def _attachments(self, fake: FakeZotero, parent: str) -> list[dict[str, Any]]:
        return [d for d in fake.items.values() if d.get("parentItem") == parent]

    def test_links_the_file_like_link_from_file(
        self, tmp_path: Path, zotero: tuple[FakeZotero, str], pdf: Path
    ) -> None:
        fake, origin = zotero
        fake.add("PARENT23", itemType="journalArticle", title="Paper")
        result, script = _apply(tmp_path, origin, [
            _record("link_pdf", target={"zotero_parent_key": "PARENT23"}, pdf_strategy="link_local_pdf",
                    pdf_path=str(pdf)),
        ])
        script.assert_not_called()
        assert result.via == "local_api" and result.results == ["LINKED PARENT23 -> paper.pdf"]
        [attachment] = self._attachments(fake, "PARENT23")
        assert {k: attachment[k] for k in ("itemType", "linkMode", "path", "title", "contentType")} == {
            "itemType": "attachment", "linkMode": "linked_file", "path": str(pdf), "title": "paper.pdf",
            "contentType": "application/pdf"}

    @pytest.mark.parametrize("existing", [
        {"title": "paper.pdf", "linkMode": "linked_url"},
        {"title": "Other", "linkMode": "linked_file", "path": "SAME"},
        {"title": "Other", "linkMode": "linked_file", "path": "attachments:papers/paper.pdf"},
    ])
    def test_an_attachment_with_the_title_or_file_is_skipped(
        self, tmp_path: Path, zotero: tuple[FakeZotero, str], pdf: Path, existing: dict[str, str]
    ) -> None:
        fake, origin = zotero
        fake.base = tmp_path
        fake.add("PARENT23", itemType="journalArticle", title="Paper")
        if existing.get("path") == "SAME":
            existing = {**existing, "path": str(pdf)}
        fake.add("PREV2345", itemType="attachment", parentItem="PARENT23", **existing)
        result, _ = _apply(tmp_path, origin, [
            _record("link_pdf", target={"zotero_parent_key": "PARENT23"}, pdf_strategy="link_local_pdf",
                    pdf_path=str(pdf)),
        ])
        assert result.results == ["SKIP existing attachment PARENT23 -> paper.pdf"]
        assert len(self._attachments(fake, "PARENT23")) == 1

    def test_an_unresolvable_base_relative_link_stops_the_row(
        self, tmp_path: Path, zotero: tuple[FakeZotero, str], pdf: Path
    ) -> None:
        fake, origin = zotero
        fake.add("PARENT23", itemType="journalArticle", title="Paper")
        fake.add("PREV2345", itemType="attachment", parentItem="PARENT23", title="Other",
                 linkMode="linked_file", path="attachments:papers/paper.pdf")
        with patch("zotero_pdf_text.link_pdf_local_api._local_path", return_value=None):
            result, _ = _apply(tmp_path, origin, [
                _record("link_pdf", target={"zotero_parent_key": "PARENT23"}, pdf_strategy="link_local_pdf",
                        pdf_path=str(pdf)),
            ])
        assert result.results[0].startswith("ERROR link_pdf: could not resolve the file of attachment PREV2345")
        assert len(self._attachments(fake, "PARENT23")) == 1 and fake.posts == []

    def test_a_trashed_attachment_does_not_count(
        self, tmp_path: Path, zotero: tuple[FakeZotero, str], pdf: Path
    ) -> None:
        fake, origin = zotero
        fake.add("PARENT23", itemType="journalArticle", title="Paper")
        fake.add("PREV2345", itemType="attachment", parentItem="PARENT23", title="paper.pdf",
                 linkMode="linked_file", path=str(pdf), deleted=True)
        result, _ = _apply(tmp_path, origin, [
            _record("link_pdf", target={"zotero_parent_key": "PARENT23"}, pdf_strategy="link_local_pdf",
                    pdf_path=str(pdf)),
        ])
        assert result.results == ["LINKED PARENT23 -> paper.pdf"]

    def test_missing_parent_and_vanished_file(
        self, tmp_path: Path, zotero: tuple[FakeZotero, str], pdf: Path
    ) -> None:
        fake, origin = zotero
        fake.add("PARENT23", itemType="journalArticle", title="Paper")
        rows = [
            _record("link_pdf", target={"zotero_parent_key": "VANISH23"}, pdf_strategy="link_local_pdf",
                    pdf_path=str(pdf)),
            _record("link_pdf", target={"zotero_parent_key": "PARENT23"}, pdf_strategy="link_local_pdf",
                    pdf_path=str(pdf)),
        ]
        with patch("zotero_pdf_text.zotero_write_local_api.os.path.isfile", return_value=False):
            result, _ = _apply(tmp_path, origin, rows)
        assert result.results[0] == "MISSING parent VANISH23 for paper.pdf"
        assert result.results[1].startswith("ERROR link_pdf: the PDF is not an existing file")
        assert self._attachments(fake, "PARENT23") == []

    def test_create_with_linked_pdf_links_to_the_new_or_the_duplicate_item(
        self, tmp_path: Path, zotero: tuple[FakeZotero, str], pdf: Path
    ) -> None:
        fake, origin = zotero
        fake.add("DUPE2345", itemType="journalArticle", title="Known paper")
        result, _ = _apply(tmp_path, origin, [
            _record("create_item_with_linked_pdf", pdf_strategy="link_local_pdf", title="New paper",
                    pdf_path=str(pdf)),
            _record("create_item_with_linked_pdf", pdf_strategy="link_local_pdf", title="Known paper",
                    pdf_path=str(pdf)),
        ])
        new_key = result.results[0].rsplit(" ", 1)[-1]
        assert result.results == [
            f"create_item_with_linked_pdf: CREATED item {new_key}", f"LINKED {new_key} -> paper.pdf",
            "create_item_with_linked_pdf: SKIP existing item DUPE2345", "LINKED DUPE2345 -> paper.pdf",
        ]
        assert len(self._attachments(fake, new_key)) == len(self._attachments(fake, "DUPE2345")) == 1


class TestIdentifier:
    """`metadata_strategy: zotero_identifier` rows import through the connector (`doi_import`)."""

    @pytest.fixture
    def pdf(self, tmp_path: Path) -> Path:
        path = tmp_path / "papers" / "paper.pdf"
        path.parent.mkdir()
        path.write_bytes(b"%PDF-1.4 test")
        return path

    def _row(self, doi: str, operation: str = "create_item", **candidate: str) -> WritePlanRecord:
        candidate.setdefault("title", "Supplied title")
        return _record(operation, metadata_strategy="zotero_identifier", doi=doi, **candidate)

    def test_imports_into_the_library_root_and_links_the_pdf(
        self, tmp_path: Path, zotero: tuple[FakeZotero, str], pdf: Path
    ) -> None:
        fake, origin = zotero
        result, script = _apply(tmp_path, origin, [self._row(
            "10.1000/abc", "create_item_with_linked_pdf", pdf_strategy="link_local_pdf", pdf_path=str(pdf))])
        script.assert_not_called()
        assert result.via == "local_api" and not result.local_api_error, result
        key = result.results[0].split()[3]
        assert result.results == [
            f"create_item_with_linked_pdf: CREATED item {key} from Zotero identifier lookup",
            f"LINKED {key} -> paper.pdf",
        ]
        item = fake.items[key]
        assert (item["title"], item["DOI"], item["collections"]) == ("Imported 10.1000/abc", "10.1000/abc", [])
        assert fake.posts and all(entry["itemType"] == "attachment" for batch in fake.posts for entry in batch)

    def test_applying_the_plan_again_creates_nothing(self, tmp_path: Path, zotero: tuple[FakeZotero, str]) -> None:
        fake, origin = zotero
        first, _ = _apply(tmp_path, origin, [self._row("10.1000/abc")])
        key = first.results[0].split()[3]
        again, _ = _apply(tmp_path, origin, [self._row("10.1000/abc")])
        assert again.results == [f"create_item: SKIP existing item {key}"]
        assert len(fake.imports) == 1

    def test_doi_forms_are_one_doi(self, tmp_path: Path, zotero: tuple[FakeZotero, str]) -> None:
        fake, origin = zotero
        fake.add("EXTRA234", itemType="dataset", title="Data", extra="Type: x\nDOI: 10.1000/EXTRA")
        result, _ = _apply(tmp_path, origin, [
            self._row("10.1000/abc", title="One"),
            self._row("https://doi.org/10.1000/ABC", title="Two"),
            self._row("doi:10.1000/extra", title="Three"),
        ])
        key = result.results[0].split()[3]
        assert result.results[1:] == [
            f"create_item: SKIP existing item {key}", "create_item: SKIP existing item EXTRA234"]
        assert len(fake.imports) == 1

    def test_a_doi_with_no_record_falls_back_to_the_supplied_metadata(
        self, tmp_path: Path, zotero: tuple[FakeZotero, str]
    ) -> None:
        fake, origin = zotero

        def unknown(doi: str) -> doi_import.DoiRecord:
            raise doi_import._Refused(f"doi.org does not know the DOI {doi}", no_record=True)

        result, _ = _apply(tmp_path, origin, [self._row("10.1000/gone", title="Kept")], fetch=unknown)
        assert result.results[0] == ("WARN identifier lookup returned no item for 10.1000/gone (doi.org does not "
                                     "know the DOI 10.1000/gone); falling back to supplied metadata")
        key = result.results[1].removeprefix("create_item: CREATED item ")
        assert fake.items[key]["title"] == "Kept" and not fake.imports

    def test_an_unreachable_doi_org_creates_nothing_and_the_run_goes_on(
        self, tmp_path: Path, zotero: tuple[FakeZotero, str]
    ) -> None:
        fake, origin = zotero

        def offline(_doi: str) -> doi_import.DoiRecord:
            raise doi_import._Refused("could not reach doi.org (offline)")

        result, _ = _apply(tmp_path, origin, [self._row("10.1000/abc"), _record("create_item", title="Plain")],
                           fetch=offline)
        assert result.results[0] == ("ERROR create_item: identifier lookup for 10.1000/abc failed (could not reach "
                                     "doi.org (offline)); nothing was created")
        assert result.results[1].startswith("create_item: CREATED item ")
        assert [d["title"] for d in fake.items.values()] == ["Plain"]

    def test_a_group_library_selected_leaves_the_plan_unapplied(
        self, tmp_path: Path, zotero: tuple[FakeZotero, str]
    ) -> None:
        fake, origin = zotero
        fake.selected = GROUP_SELECTED
        result, script = _apply(tmp_path, origin, [_record("create_item", title="Plain"), self._row("10.1000/abc")])
        assert "could not import by identifier" in result.local_api_error and "Group" in result.local_api_error
        assert result.via == "debug_bridge" and not fake.items and not fake.imports
        script.assert_called_once()

    def test_a_selection_changed_mid_run_stops_only_that_row(
        self, tmp_path: Path, zotero: tuple[FakeZotero, str]
    ) -> None:
        fake, origin = zotero
        fake.selected_after = {3: GROUP_SELECTED}  # call 1: pre-flight, 2: first row, 3: second row
        result, _ = _apply(tmp_path, origin, [
            self._row("10.1000/one", title="One"), self._row("10.1000/two", title="Two"),
            _record("create_item", title="Plain"),
        ])
        assert result.results[0].endswith("from Zotero identifier lookup")
        assert result.results[1].startswith("ERROR create_item: identifier lookup for 10.1000/two failed (")
        assert "Group" in result.results[1]
        assert result.results[2].startswith("create_item: CREATED item ")
        assert len(fake.imports) == 1

    def test_an_import_without_answer_stops_the_run(self, tmp_path: Path, zotero: tuple[FakeZotero, str]) -> None:
        fake, origin = zotero
        fake.import_delay = 1.0
        with patch.object(doi_import, "IMPORT_TIMEOUT_SECONDS", 0.2):
            result, _ = _apply(tmp_path, origin, [self._row("10.1000/abc"), _record("create_item", title="Plain")])
        assert result.via == "local_api" and result.auto_run_timed_out
        assert result.results[0].startswith("UNKNOWN create_item: identifier lookup for 10.1000/abc: ")
        assert result.results[1] == "NOT RUN create_item (row 2)"

    def test_several_items_with_the_doi_use_the_first(self, tmp_path: Path, zotero: tuple[FakeZotero, str]) -> None:
        fake, origin = zotero
        fake.import_items = [{"itemType": "journalArticle", "title": t, "DOI": "10.1000/abc"} for t in ("A", "B")]
        result, _ = _apply(tmp_path, origin, [self._row("10.1000/abc")])
        first, second = sorted(k for k, d in fake.items.items() if d["title"] in {"A", "B"})
        assert result.results == [
            f"create_item: CREATED item {first} from Zotero identifier lookup",
            f"WARN identifier lookup created several items for 10.1000/abc: {first}, {second}",
        ]
        assert fake.items[first]["collections"] == fake.items[second]["collections"] == []

    def test_items_without_the_doi_are_an_error_and_count_as_duplicates(
        self, tmp_path: Path, zotero: tuple[FakeZotero, str]
    ) -> None:
        fake, origin = zotero
        fake.import_items = [{"itemType": "journalArticle", "title": "Twin", "DOI": "10.1000/other"}]
        result, _ = _apply(tmp_path, origin, [self._row("10.1000/abc"), _record("create_item", title="Twin")])
        [key] = list(fake.items)
        assert result.results[0].startswith("ERROR create_item: Zotero imported 1 item(s)")
        assert f"Keys involved: {key}. Check these items in Zotero before applying this plan again" in result.results[0]
        assert result.results[1] == f"create_item: SKIP existing item {key}"

    @pytest.mark.parametrize("status,warning", [(412, "could not be moved to the library root"),
                                                (500, "may still be in the collection")])
    def test_a_failed_move_to_the_library_root_only_warns(
        self, tmp_path: Path, zotero: tuple[FakeZotero, str], pdf: Path, status: int, warning: str
    ) -> None:
        fake, origin = zotero
        key = "IMPQQQQQ"  # the fake's first imported key
        fake.patch_status[key] = status
        result, _ = _apply(tmp_path, origin, [self._row(
            "10.1000/abc", "create_item_with_linked_pdf", pdf_strategy="link_local_pdf", pdf_path=str(pdf))])
        assert result.results[0] == f"create_item_with_linked_pdf: CREATED item {key} from Zotero identifier lookup"
        assert result.results[1].startswith(f"WARN {key} ") and warning in result.results[1]
        assert "Inbox" in result.results[1]
        assert result.results[2] == f"LINKED {key} -> paper.pdf"
        assert not result.auto_run_timed_out

    def test_every_item_the_import_saved_counts_for_later_rows(
        self, tmp_path: Path, zotero: tuple[FakeZotero, str]
    ) -> None:
        fake, origin = zotero
        fake.import_items = [{"itemType": "journalArticle", "title": "Main", "DOI": "10.1000/abc"},
                             {"itemType": "journalArticle", "title": "Companion", "DOI": "10.1000/other"}]
        result, _ = _apply(tmp_path, origin, [self._row("10.1000/abc"), _record("create_item", title="Companion")])
        main, companion = (k for k, d in fake.items.items() if d["title"] in {"Main", "Companion"})
        assert result.results == [f"create_item: CREATED item {main} from Zotero identifier lookup",
                                  f"create_item: SKIP existing item {companion}"]
        assert fake.items[companion]["collections"] == []
