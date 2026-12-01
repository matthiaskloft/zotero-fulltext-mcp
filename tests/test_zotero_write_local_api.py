"""`zotero-write apply` through the local API, against a fake Zotero 10 that keeps items in memory."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest

from zotero_pdf_text import zotero_local_api_write as writes
from zotero_pdf_text.ingestion import ImportCandidate
from zotero_pdf_text.zotero_write import WritePlanRecord, apply_write_plan, write_plan

SERVER_ID = "abcdefghijkl"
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

        def do_POST(self) -> None:  # noqa: N802
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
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


def _apply(tmp_path: Path, origin: str, records: list[WritePlanRecord], **kwargs: Any) -> Any:
    plan = tmp_path / "plan.jsonl"
    write_plan(plan, records)
    bridge = f"{origin}/debug-bridge/execute"
    with patch("zotero_pdf_text.zotero_write.execute_javascript") as script:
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
        fake.add("OLDITEM2", itemType="journalArticle", title="Old", DOI="10.1000/OLD")
        fake.add("TRASHED2", itemType="journalArticle", title="Binned", deleted=True)
        fake.add("NOTEITM2", itemType="note", title="Twin")
        result, _ = _apply(tmp_path, origin, [
            _record("create_item", title="Different title", doi=" 10.1000/old "),
            _record("create_item", title="Twin", doi="10.1000/twin"),
            _record("create_item", title="twin ", doi=""),
            _record("create_item", title="Binned"),
        ])
        assert result.results[0] == "create_item: SKIP existing item OLDITEM2"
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
        fake.add("CONFPAP2", itemType="conferencePaper", title="Old", date="2019-05-06", creators=[
            {"creatorType": "author", "firstName": "Old", "lastName": "Author"},
            {"creatorType": "editor", "firstName": "Ed", "lastName": "Itor"}])
        result, _ = _apply(tmp_path, origin, [_record(
            "update_metadata", target={"zotero_parent_key": "CONFPAP2"}, risk="medium",
            title="Updated title", authors="Smith, John", venue="Fixture Venue",
        )])
        assert result.results == ["UPDATED CONFPAP2"]
        item = fake.items["CONFPAP2"]
        assert (item["title"], item["date"], item["proceedingsTitle"]) == ("Updated title", "2019-05-06", "Fixture Venue")
        assert [(c["creatorType"], c["lastName"]) for c in item["creators"]] == [("author", "Smith"), ("editor", "Itor")]
        key, body, _ = fake.patches[-1]
        assert "itemType" not in body and "date" not in body

    def test_update_uses_the_primary_creator_type(self, tmp_path: Path, zotero: tuple[FakeZotero, str]) -> None:
        fake, origin = zotero
        fake.add("PROGRAM2", itemType="computerProgram", title="P", creators=[
            {"creatorType": "programmer", "lastName": "Old"}, {"creatorType": "contributor", "lastName": "Tributor"}])
        _apply(tmp_path, origin, [_record("update_metadata", target={"zotero_parent_key": "PROGRAM2"},
                                          risk="medium", title="P", authors="Smith, John")])
        assert [(c["creatorType"], c["lastName"]) for c in fake.items["PROGRAM2"]["creators"]] == [
            ("programmer", "Smith"), ("contributor", "Tributor")]

    def test_missing_and_trash(self, tmp_path: Path, zotero: tuple[FakeZotero, str]) -> None:
        fake, origin = zotero
        fake.add("BINME234", itemType="book", title="Bin me")
        result, _ = _apply(tmp_path, origin, [
            _record("update_metadata", target={"zotero_parent_key": "GONE2345"}, risk="medium", title="x"),
            _record("trash_item", target={"zotero_parent_key": "BINME234"}, risk="destructive"),
            _record("trash_item", target={"zotero_parent_key": "GONE2345"}, risk="destructive"),
        ])
        assert result.results == [
            "MISSING item GONE2345 for update", "TRASHED BINME234",
            'MISSING item for trash: {"zotero_parent_key":"GONE2345"}',
        ]
        assert fake.items["BINME234"]["deleted"] is True


class TestRouting:
    @pytest.mark.parametrize("record", [
        _record("create_item", title="T", doi="10.1/x", metadata_strategy="zotero_identifier"),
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
        fake.add("OLD23456", itemType="attachment", parentItem="PARENT23", **existing)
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
        fake.add("OLD23456", itemType="attachment", parentItem="PARENT23", title="Other",
                 linkMode="linked_file", path="attachments:papers/paper.pdf")
        with patch("zotero_pdf_text.link_pdf_local_api._local_path", return_value=None):
            result, _ = _apply(tmp_path, origin, [
                _record("link_pdf", target={"zotero_parent_key": "PARENT23"}, pdf_strategy="link_local_pdf",
                        pdf_path=str(pdf)),
            ])
        assert result.results[0].startswith("ERROR link_pdf: could not resolve the file of attachment OLD23456")
        assert len(self._attachments(fake, "PARENT23")) == 1 and fake.posts == []

    def test_a_trashed_attachment_does_not_count(
        self, tmp_path: Path, zotero: tuple[FakeZotero, str], pdf: Path
    ) -> None:
        fake, origin = zotero
        fake.add("PARENT23", itemType="journalArticle", title="Paper")
        fake.add("OLD23456", itemType="attachment", parentItem="PARENT23", title="paper.pdf",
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
            _record("link_pdf", target={"zotero_parent_key": "GONE2345"}, pdf_strategy="link_local_pdf",
                    pdf_path=str(pdf)),
            _record("link_pdf", target={"zotero_parent_key": "PARENT23"}, pdf_strategy="link_local_pdf",
                    pdf_path=str(pdf)),
        ]
        with patch("zotero_pdf_text.zotero_write_local_api.os.path.isfile", return_value=False):
            result, _ = _apply(tmp_path, origin, rows)
        assert result.results[0] == "MISSING parent GONE2345 for paper.pdf"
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

    def test_identifier_import_with_linked_pdf_goes_to_the_bridge(
        self, tmp_path: Path, zotero: tuple[FakeZotero, str], pdf: Path
    ) -> None:
        fake, origin = zotero
        result, script = _apply(tmp_path, origin, [
            _record("create_item_with_linked_pdf", pdf_strategy="link_local_pdf", title="T", doi="10.1/x",
                    metadata_strategy="zotero_identifier", pdf_path=str(pdf)),
        ])
        script.assert_called_once()
        assert result.via == "debug_bridge" and fake.posts == []
