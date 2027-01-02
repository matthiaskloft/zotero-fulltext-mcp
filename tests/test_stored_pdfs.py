"""PDFs that Zotero stores in its own storage folder, indexed in place (issue #289).

Every library here is invented and built in a temporary folder.
"""

from __future__ import annotations

import contextlib
import csv
import hashlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pymupdf
from test_end_to_end import HAS_MCP, _call_server

from zotero_pdf_text import artifacts, provenance_reconvert, reconversion
from zotero_pdf_text.cli import main
from zotero_pdf_text.config import load_config
from zotero_pdf_text.identity import resolve_attachment_paths
from zotero_pdf_text.install_health import InstallVersionStatus
from zotero_pdf_text.library import audit_library
from zotero_pdf_text.mapper import run_dry_run
from zotero_pdf_text.mcp_contract import LibraryHealth, LibraryStatusResponse
from zotero_pdf_text.zotero_db import load_attachment_records, load_items_without_pdf_attachment

USER, GROUP = 1, 2


@dataclass
class Attachment:
    key: str
    path: str
    title: str
    doi: str
    library: int
    content_type: str


class StoredLibrary:
    """A Zotero data folder with a storage folder, a linked folder, and a config."""

    def __init__(self, root: Path, *, linked: bool = True):
        self.root = root
        self.data = root / "zotero"
        self.data.mkdir()
        self.linked = root / "linked"
        self.linked.mkdir()
        self.output_root = root / "converted_text"
        self.config_path = root / "config.json"
        settings = {
            "zotero_root": str(root),
            "zotero_data_directory": str(self.data),
            "output_root": str(self.output_root),
        }
        if linked:
            settings["linked_attachments"] = str(self.linked)
        self.config_path.write_text(json.dumps(settings), encoding="utf-8")
        self.attachments: list[Attachment] = []
        self._write_db()

    @property
    def config(self):
        return load_config(self.config_path)

    def add(self, key, path, *, title=None, doi=None, library=USER, content_type="application/pdf"):
        title = title if title is not None else f"Synthetic Study {key}"
        doi = doi if doi is not None else f"10.1000/{key.lower()}"
        self.attachments.append(Attachment(key, path, title, doi, library, content_type))
        self._write_db()
        return self.attachments[-1]

    def stored_file(self, key, name="paper.pdf") -> Path:
        return self.data / "storage" / key / name

    def add_stored(self, key, name="paper.pdf", *, on_disk=True, text=None, **kwargs):
        attachment = self.add(key, f"storage:{name}", **kwargs)
        if on_disk:
            write_pdf(self.stored_file(key, name), text or matching_text(attachment))
        return attachment

    def add_linked(self, key, name, **kwargs):
        attachment = self.add(key, f"attachments:{name}", **kwargs)
        write_pdf(self.linked / name, matching_text(attachment))
        return attachment

    def _write_db(self) -> None:
        db = self.data / "zotero.sqlite"
        db.unlink(missing_ok=True)
        with contextlib.closing(sqlite3.connect(db)) as con, con:
            con.executescript(
                """
                CREATE TABLE libraries (libraryID INTEGER PRIMARY KEY, type TEXT);
                CREATE TABLE items (itemID INTEGER PRIMARY KEY, key TEXT, itemTypeID INTEGER, libraryID INTEGER);
                CREATE TABLE itemAttachments (
                    itemID INTEGER PRIMARY KEY, parentItemID INTEGER, linkMode INTEGER,
                    contentType TEXT, path TEXT
                );
                CREATE TABLE deletedItems (itemID INTEGER PRIMARY KEY);
                CREATE TABLE itemTypesCombined (itemTypeID INTEGER PRIMARY KEY, typeName TEXT);
                CREATE TABLE fieldsCombined (fieldID INTEGER PRIMARY KEY, fieldName TEXT);
                CREATE TABLE itemData (itemID INTEGER, fieldID INTEGER, valueID INTEGER);
                CREATE TABLE itemDataValues (valueID INTEGER PRIMARY KEY, value TEXT);
                CREATE TABLE itemCreators (itemID INTEGER, creatorID INTEGER, orderIndex INTEGER);
                CREATE TABLE creators (creatorID INTEGER PRIMARY KEY, firstName TEXT, lastName TEXT);
                INSERT INTO libraries VALUES (1, 'user'), (2, 'group');
                INSERT INTO itemTypesCombined VALUES (1, 'journalArticle'), (2, 'attachment');
                INSERT INTO fieldsCombined VALUES (1, 'title'), (2, 'DOI');
                """
            )
            for n, item in enumerate(self.attachments):
                parent_id, attachment_id = 2 * n + 1, 2 * n + 2
                con.execute("INSERT INTO items VALUES (?, ?, 1, ?)", (parent_id, f"PARENT{n:02d}", item.library))
                for field_id, value in ((1, item.title), (2, item.doi)):
                    value_id = 10 * n + field_id
                    con.execute("INSERT INTO itemDataValues VALUES (?, ?)", (value_id, value))
                    con.execute("INSERT INTO itemData VALUES (?, ?, ?)", (parent_id, field_id, value_id))
                con.execute("INSERT INTO items VALUES (?, ?, 2, ?)", (attachment_id, item.key, item.library))
                con.execute(
                    "INSERT INTO itemAttachments VALUES (?, ?, 0, ?, ?)",
                    (attachment_id, parent_id, item.content_type, item.path),
                )

    def cli(self, *args) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), patch(
            "zotero_pdf_text.cli.install_version_status", return_value=InstallVersionStatus("0.0.0", editable=False)
        ), patch("zotero_pdf_text.cli.running_server_count", return_value=None):
            code = main([args[0], "--config", str(self.config_path), *args[1:]])
        return code, out.getvalue() + err.getvalue()

    def convert_new(self) -> str:
        code, output = self.cli("convert-new", "--workers", "1")
        if code != 0:
            raise AssertionError(output)
        return output

    def indexed(self) -> dict[str, dict]:
        jsonl = artifacts.current_generation_jsonl(self.output_root / "index")
        if jsonl is None:
            return {}
        rows = [json.loads(line) for line in jsonl.read_text(encoding="utf-8").splitlines()]
        return {row["zotero_attachment_key"]: row for row in rows}

    def dry_run(self) -> Path:
        return run_dry_run(self.config)


def matching_text(attachment: Attachment) -> str:
    return f"{attachment.title}\ndoi:{attachment.doi}\nInvented body of {attachment.key}."


def write_pdf(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open()
    doc.new_page().insert_text((72, 72), text)
    doc.save(path)
    doc.close()


def report(run_dir: Path, stem: str) -> list[dict[str, str]]:
    with (run_dir / f"{stem}.csv").open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def rows_for(run_dir: Path, stem: str, key: str) -> list[dict[str, str]]:
    return [row for row in report(run_dir, stem) if row["zotero_attachment_key"] == key]


class LibraryCase(unittest.TestCase):
    linked = True

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.library = StoredLibrary(Path(tmp.name).resolve(), linked=self.linked)


class StoredPdfIndexingTests(LibraryCase):
    # GH-289 AC-1
    def test_convert_new_indexes_linked_and_stored_pdfs_under_their_own_keys(self):
        self.library.add_linked("LINKED01", "linked.pdf")
        self.library.add_stored("STORED01")

        self.library.convert_new()

        indexed = self.library.indexed()
        self.assertEqual(set(indexed), {"LINKED01", "STORED01"})
        self.assertEqual(Path(indexed["STORED01"]["source_path"]), self.library.stored_file("STORED01"))

    # GH-289 AC-3
    def test_second_convert_new_converts_only_the_added_stored_pdf(self):
        first = self.library.add_linked("FIRST001", "first.pdf")
        self.library.convert_new()
        # Zotero now stores the file that was indexed from the linked folder.
        (self.library.linked / "first.pdf").unlink()
        first.path = "storage:first.pdf"
        write_pdf(self.library.stored_file("FIRST001", "first.pdf"), matching_text(first))
        self.library.add_stored("SECOND02")

        output = self.library.convert_new()

        self.assertIn("New items to convert: 1", output)
        self.assertEqual(set(self.library.indexed()), {"FIRST001", "SECOND02"})

    # GH-289 AC-1
    def test_stored_pdf_without_pdf_file_ending_is_indexed(self):
        self.library.add_stored("NOSUFFIX", "download")

        self.library.convert_new()

        self.assertEqual(set(self.library.indexed()), {"NOSUFFIX"})

    # GH-289 AC-7
    def test_missing_stored_file_is_reported_and_the_others_are_converted(self):
        self.library.add_stored("PRESENT1")
        self.library.add_stored("GONE0001", "gone.pdf", on_disk=False)

        self.library.convert_new()

        self.assertEqual(set(self.library.indexed()), {"PRESENT1"})
        (run,) = (self.library.output_root / "runs").glob("*_dry-run")
        (row,) = report(run, "link_report")
        self.assertEqual(
            (row["classification"], row["path_kind"], row["zotero_attachment_key"], row["link_basename"]),
            ("stored_file_missing", "stored", "GONE0001", "gone.pdf"),
        )

    # GH-289 AC-10
    def test_group_library_stored_pdf_is_matched_to_no_file(self):
        self.library.add_stored("GROUP001", "shared.pdf", library=GROUP, title="Shared Group Study Of Invented Things")
        write_pdf(self.library.linked / "shared.pdf", "Something else.")
        write_pdf(self.library.linked / "Shared Group Study Of Invented Things.pdf", "Something else.")

        self.library.convert_new()

        self.assertEqual(self.library.indexed(), {})
        run = self.library.dry_run()
        self.assertEqual(rows_for(run, "mapping_report", "GROUP001"), [])
        self.assertEqual(report(run, "link_report"), [])
        self.assertEqual({row["classification"] for row in report(run, "mapping_report")}, {"orphan_pdf"})

    # GH-289 AC-13
    def test_mismatched_and_empty_stored_pdfs_are_reported_and_not_indexed(self):
        self.library.add_stored("WRONG001", text="An unrelated leaflet.\ndoi:10.1000/unrelated")
        self.library.add_stored("EMPTY001", on_disk=False)
        self.library.stored_file("EMPTY001").parent.mkdir(parents=True)
        self.library.stored_file("EMPTY001").write_bytes(b"")

        self.library.convert_new()

        self.assertEqual(self.library.indexed(), {})
        run = self.library.dry_run()
        (wrong,) = rows_for(run, "mapping_report", "WRONG001")
        self.assertIn(wrong["classification"], {"possible_mismatch", "mapped_unverified"})
        (empty,) = rows_for(run, "broken_report", "EMPTY001")
        self.assertEqual(empty["classification"], "empty_file")

    def test_unreadable_stored_file_is_broken_rather_than_missing(self):
        self.library.add_stored("LOCKED01")

        with patch("zotero_pdf_text.mapper._sha256", side_effect=PermissionError("locked")):
            run = self.library.dry_run()

        (row,) = rows_for(run, "broken_report", "LOCKED01")
        self.assertEqual(row["classification"], "unreadable")
        self.assertEqual(report(run, "link_report"), [])

    def test_linked_folder_containing_the_data_folder_lists_a_stored_pdf_once(self):
        self.library.config_path.write_text(
            json.dumps(
                {
                    "zotero_root": str(self.library.root),
                    "zotero_data_directory": str(self.library.data),
                    "linked_attachments": str(self.library.data),
                    "output_root": str(self.library.output_root),
                }
            ),
            encoding="utf-8",
        )
        self.library.add_stored("STORED01")

        run = self.library.dry_run()

        (row,) = report(run, "mapping_report")
        self.assertEqual(row["mapping_method"], "zotero_storage_path")


class StoredAndLinkedNameTests(LibraryCase):
    # GH-289 AC-5
    def test_own_stored_file_wins_over_a_linked_file_with_the_same_name(self):
        self.library.add_stored("STORED01")
        write_pdf(self.library.linked / "paper.pdf", "A different copy.")

        run = self.library.dry_run()

        (row,) = rows_for(run, "mapping_report", "STORED01")
        self.assertEqual(Path(row["source_path"]), self.library.stored_file("STORED01"))
        self.assertEqual(row["mapping_method"], "zotero_storage_path")

    def test_group_attachment_with_the_same_key_does_not_hide_the_own_stored_file(self):
        # Zotero keys are unique only within one library.
        self.library.add_stored("SAMEKEY1", "paper.pdf")
        self.library.add_stored("SAMEKEY1", "paper.pdf", library=GROUP, on_disk=False)
        write_pdf(self.library.linked / "paper.pdf", "Invented other text")
        rows = rows_for(self.library.dry_run(), "mapping_report", "SAMEKEY1")
        self.assertEqual([row["mapping_method"] for row in rows], ["zotero_storage_path"])
        self.assertEqual(Path(rows[0]["source_path"]), self.library.stored_file("SAMEKEY1"))

    # GH-289 AC-24
    def test_linked_file_resembling_the_title_is_an_orphan_when_the_own_file_exists(self):
        title = "Invented Measurement Invariance Of Synthetic Scales"
        self.library.add_stored("STORED01", title=title)
        write_pdf(self.library.linked / f"{title}.pdf", "A different copy.")

        run = self.library.dry_run()

        (copy,) = [row for row in report(run, "mapping_report") if row["source_name"] == f"{title}.pdf"]
        self.assertEqual((copy["classification"], copy["zotero_attachment_key"]), ("orphan_pdf", ""))

    # GH-289 AC-6
    def test_missing_stored_file_keeps_the_match_by_name_and_is_reported(self):
        self.library.add_stored("MOVED001", "moved.pdf", on_disk=False)
        write_pdf(self.library.linked / "moved.pdf", "Moved without telling Zotero.")

        run = self.library.dry_run()

        (mapped,) = rows_for(run, "mapping_report", "MOVED001")
        self.assertEqual(mapped["mapping_method"], "basename_fallback")
        (link,) = rows_for(run, "link_report", "MOVED001")
        self.assertEqual(link["classification"], "stored_file_missing")

    # GH-289 AC-25
    def test_unusable_stored_path_keeps_the_match_by_name_and_is_reported(self):
        self.library.add("BADPATH1", "storage:sub/nested.pdf")
        write_pdf(self.library.linked / "nested.pdf", "A copy in the linked folder.")

        run = self.library.dry_run()

        (mapped,) = rows_for(run, "mapping_report", "BADPATH1")
        self.assertEqual(mapped["mapping_method"], "basename_fallback")
        (link,) = rows_for(run, "link_report", "BADPATH1")
        self.assertEqual((link["classification"], link["link_basename"]), ("stored_path_invalid", "nested.pdf"))

    # GH-289 AC-6
    def test_another_attachments_stored_file_is_never_a_match_by_name(self):
        self.library.add_stored("OWNER001", "same.pdf")
        self.library.add_stored("OTHER001", "same.pdf", on_disk=False)

        run = self.library.dry_run()

        self.assertEqual(rows_for(run, "mapping_report", "OTHER001"), [])
        self.assertEqual(len(rows_for(run, "mapping_report", "OWNER001")), 1)


class StoredPathTests(LibraryCase):
    # GH-289 AC-8
    def test_stored_path_that_is_not_one_file_name_is_never_looked_up(self):
        paths = [
            "storage:../escape.pdf",
            "storage:sub/nested.pdf",
            "storage:sub\\nested.pdf",
            "storage:..",
            "storage:.",
            "storage:",
            "storage:C:drive.pdf",
            "storage:C:\\drive.pdf",
            "storage:\\\\host\\share\\net.pdf",
            "storage://host/share/net.pdf",
        ]
        keys = [f"BADPATH{n}" for n in range(len(paths))]
        for key, path in zip(keys, paths):
            self.library.add(key, path)
        storage = self.library.data / "storage"
        # Files where the paths would lead.
        write_pdf(storage / "escape.pdf", "Outside the attachment folder.")
        write_pdf(storage / keys[1] / "sub" / "nested.pdf", "Nested.")
        write_pdf(storage / keys[2] / "sub\\nested.pdf", "A backslash in a POSIX file name.")
        if os.name != "nt":  # on Windows the join would leave the temporary folder
            write_pdf(storage / keys[6] / "C:drive.pdf", "A colon in a POSIX file name.")
        for key, path in zip(keys, paths):
            self.assertEqual(
                resolve_attachment_paths(
                    path, None, data_directory=self.library.data, attachment_key=key, library_type="user"
                ),
                [],
                path,
            )

        run = self.library.dry_run()

        links = {row["zotero_attachment_key"]: row["classification"] for row in report(run, "link_report")}
        self.assertEqual(links, dict.fromkeys(keys, "stored_path_invalid"))
        self.assertEqual(report(run, "mapping_report"), [])

    # GH-289 AC-8
    def test_attachment_key_that_is_not_one_folder_name_is_an_unusable_path(self):
        self.library.add("../OUT", "storage:paper.pdf")
        write_pdf(self.library.data / "OUT" / "paper.pdf", "Outside storage.")

        run = self.library.dry_run()

        (row,) = report(run, "link_report")
        self.assertEqual(row["classification"], "stored_path_invalid")

    # GH-289 AC-9
    def test_summary_counts_group_and_unusable_stored_pdfs(self):
        empty_summary = (self.library.dry_run() / "summary.md").read_text(encoding="utf-8")
        self.library.add_stored("GROUP001", library=GROUP)
        self.library.add_stored("GROUP002", library=GROUP)
        self.library.add_stored("GONE0001", on_disk=False)
        self.library.add("BADPATH1", "storage:a/b.pdf")

        summary = (self.library.dry_run() / "summary.md").read_text(encoding="utf-8")

        group_line = "- Stored PDFs not used because they are in group libraries: "
        self.assertIn(f"{group_line}0\n", empty_summary)
        self.assertIn(f"{group_line}2\n", summary)
        problems = summary.split("## Link Problems")[1].split("## Broken Files")[0]
        self.assertIn("- `stored_file_missing`: 1\n", problems)
        self.assertIn("- `stored_path_invalid`: 1\n", problems)

    # GH-289 AC-14
    def test_link_report_keeps_names_and_titles_exactly(self):
        samples = [
            ("<b>a & *b*.pdf", "<b>a</b> & \\*b*, \"quoted\"; semi"),
            ("two lines.pdf", "First line\n# Second line"),
            ("a" * 500 + ".pdf", "b" * 500),
            ("Größe 研究.pdf", "Größe 研究"),
            ("www.example.com @no--such--user $(ls).pdf", "www.example.com @no--such--user $(ls)"),
        ]
        for n, (name, title) in enumerate(samples):
            self.library.add(f"SAMPLE{n}", f"storage:{name}", title=title)

        run = self.library.dry_run()

        lines = (run / "link_report.jsonl").read_text(encoding="utf-8").split("\n")
        parsed_json = [json.loads(line) for line in lines if line]
        for rows in (report(run, "link_report"), parsed_json):
            found = {row["zotero_attachment_key"]: (row["link_basename"], row["title"]) for row in rows}
            self.assertEqual(found, {f"SAMPLE{n}": sample for n, sample in enumerate(samples)})
            self.assertEqual({row["classification"] for row in rows}, {"stored_file_missing"})

    def test_database_without_library_information_does_not_use_stored_files(self):
        self.library.add_stored("STORED01")
        self.library.add_linked("LINKED01", "linked.pdf")
        db = self.library.data / "zotero.sqlite"
        with contextlib.closing(sqlite3.connect(db)) as con, con:
            con.execute("DROP TABLE libraries")

        records = load_attachment_records(db)
        run = self.library.dry_run()

        self.assertEqual({record.library_type for record in records}, {None})
        self.assertEqual([row["zotero_attachment_key"] for row in report(run, "mapping_report")], ["LINKED01"])

    # GH-289 AC-18
    def test_orphan_search_does_not_offer_an_item_whose_stored_file_is_missing(self):
        self.library.add_stored("GONE0001", on_disk=False)

        candidates = load_items_without_pdf_attachment(self.library.data / "zotero.sqlite", self.library.linked)

        self.assertEqual(candidates, [])


class WithoutLinkedFolderTests(LibraryCase):
    linked = False

    # GH-289 AC-2
    def test_convert_new_indexes_stored_pdfs_without_a_linked_folder(self):
        self.library.add_stored("STORED01")

        self.library.convert_new()

        self.assertEqual(set(self.library.indexed()), {"STORED01"})

    # GH-289 AC-4
    def test_dry_run_reports_relative_links_as_missing(self):
        self.library.add("LINKED01", "attachments:paper.pdf")

        run = self.library.dry_run()

        (row,) = report(run, "link_report")
        self.assertEqual(row["classification"], "missing_link")
        self.assertIn("- Linked attachments: not configured\n", (run / "summary.md").read_text(encoding="utf-8"))

    # GH-289 AC-15
    def test_check_setup_passes_without_a_linked_folder(self):
        code, output = self.library.cli("check-setup", "--json")

        self.assertEqual(code, 0, output)
        self.assertNotIn("linked_attachments", {row["name"] for row in json.loads(output)})

    # GH-289 AC-16
    def test_check_setup_counts_linked_and_stored_pdfs(self):
        self.library.add("LINKED01", "attachments:linked.pdf")
        self.library.add_stored("STORED01")
        self.library.add_stored("STORED02")
        self.library.add_stored("GONE0001", on_disk=False)
        self.library.add_stored("GROUP001", library=GROUP)
        self.library.add_stored("SNAPSHOT", "page.html", content_type="text/html", on_disk=False)
        expected = (
            "linked PDFs: 1; stored PDFs: 4; stored files missing on disk (personal library): 1; "
            "stored PDFs in group libraries (not indexed): 1"
        )

        code, text = self.library.cli("check-setup")
        _, as_json = self.library.cli("check-setup", "--json")

        self.assertEqual(code, 0, text)
        (line,) = [line for line in text.splitlines() if "pdf_attachments" in line]
        self.assertIn(expected, line)
        (row,) = [row for row in json.loads(as_json) if row["name"] == "pdf_attachments"]
        self.assertEqual(row, {"name": "pdf_attachments", "ok": True, "detail": expected, "required": False})

    # GH-289 AC-16
    def test_unreadable_database_does_not_change_the_check_setup_exit_code(self):
        (self.library.data / "zotero.sqlite").write_bytes(b"")

        code, output = self.library.cli("check-setup", "--json")

        self.assertEqual(code, 0, output)
        (row,) = [row for row in json.loads(output) if row["name"] == "pdf_attachments"]
        self.assertFalse(row["ok"])
        self.assertTrue(row["detail"].startswith("could not read: "))

    # GH-289 AC-17
    def test_reconversion_job_saves_and_reloads_a_config_without_a_linked_folder(self):
        self.library.add_stored("STORED01")
        run = self.library.dry_run()
        args = SimpleNamespace(
            config=self.library.config_path, workers=1, timeout_seconds=10, run_dir=None,
            mapping_report=run / "mapping_report.csv", resume=False, publish_only=False,
        )

        with patch.object(reconversion, "_launch"):
            job = reconversion.start_job(args)

        saved = job / "config.snapshot.json"
        self.assertNotIn("linked_attachments", json.loads(saved.read_text(encoding="utf-8")))
        _, loaded = reconversion._saved_config(job)  # loads and validates the copy
        self.assertIsNone(loaded.linked_attachments)


class MissingLinkedFolderTests(LibraryCase):
    # GH-289 AC-19
    def test_configured_linked_folder_that_does_not_exist_is_still_an_error(self):
        self.library.linked.rmdir()

        dry_run_error = None
        try:
            self.library.cli("dry-run")
        except FileNotFoundError as exc:
            dry_run_error = str(exc)
        code, output = self.library.cli("check-setup", "--json")

        self.assertIn(str(self.library.linked), dry_run_error or "")
        self.assertEqual(code, 1)
        (row,) = [row for row in json.loads(output) if row["name"] == "linked_attachments"]
        self.assertEqual((row["ok"], row["required"]), (False, True))


def snapshot_tree(root: Path) -> dict[str, tuple[int, str]]:
    return {
        str(path.relative_to(root)): (
            path.stat().st_mtime_ns,
            hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "",
        )
        for path in sorted(root.rglob("*"))
    }


class StoredPdfAuditTests(LibraryCase):
    # GH-289 AC-11
    def test_audit_counts_a_stored_pdf_as_current_until_its_file_is_deleted(self):
        self.library.add_stored("STORED01")
        self.library.convert_new()
        run = self.library.dry_run()

        before = audit_library(self.library.config, run).status_counts
        self.library.stored_file("STORED01").unlink()
        after = audit_library(self.library.config, run).status_counts

        self.assertEqual((before.get("current", 0), before.get("missing_source", 0)), (1, 0))
        self.assertEqual((after.get("current", 0), after.get("missing_source", 0)), (0, 1))

    # GH-289 AC-12
    def test_provenance_plan_finds_a_stored_pdf_eligible(self):
        self.library.add_stored("STORED01")
        self.library.convert_new()
        index_root = self.library.output_root / "index"
        records = list(self.library.indexed().values())
        for record in records:
            record.pop("source_sha256")

        def write(jsonl: Path) -> None:
            jsonl.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")

        artifacts.stage_and_publish(index_root, write, command="test")
        run = self.library.dry_run()

        plan = provenance_reconvert.build_plan(self.library.config, run)

        (row,) = plan.rows
        self.assertEqual(row.bucket, provenance_reconvert.BUCKET_ELIGIBLE, row.reason)

    # GH-289 AC-21
    def test_commands_leave_the_zotero_data_folder_untouched(self):
        self.library.add_stored("STORED01")
        self.library.add_stored("GONE0001", on_disk=False)
        before = snapshot_tree(self.library.data)

        self.library.dry_run()
        self.library.convert_new()
        run = sorted((self.library.output_root / "runs").glob("*_dry-run"))[-1]
        audit_code, audit_output = self.library.cli("audit-library", "--mapping-report", str(run))
        setup_code, setup_output = self.library.cli("check-setup")

        self.assertEqual((audit_code, setup_code), (0, 0), audit_output + setup_output)
        self.assertEqual(snapshot_tree(self.library.data), before)

    # GH-289 AC-20
    @unittest.skipUnless(HAS_MCP, "requires the optional MCP extra")
    def test_library_status_counts_stored_pdfs_over_the_protocol(self):
        self.library.add_stored("PRESENT1")
        self.library.add_stored("GONE0001")
        self.library.convert_new()
        self.library.stored_file("GONE0001").unlink()
        # install-mcp reads Codex's config.toml; never the developer's own.
        with patch.dict("os.environ", {"CODEX_HOME": str(self.library.root / "codex")}), patch(
            "zotero_pdf_text.cli._in_temporary_uvx_environment", return_value=False
        ):
            code, output = self.library.cli("install-mcp")
        self.assertEqual(code, 0, output)
        command = _registered_command(output)

        _, (result,) = _call_server(command, [("library_status", {})])

        self.assertFalse(result.is_error, result.content[0].text)
        status = result.structured_content
        # The MCP result carries the audit's health counts as `library.counts`.
        counts = status["library"]["counts"]
        self.assertEqual((counts["current"], counts["missing_source"]), (1, 1))
        self.assertEqual(set(status), set(LibraryStatusResponse.__annotations__))
        self.assertEqual(set(status["library"]), set(LibraryHealth.__annotations__))


def _registered_command(install_output: str) -> list[str]:
    import tomllib

    block = install_output[install_output.index("[mcp_servers.") :].split("\n\n")[0]
    (entry,) = tomllib.loads(block)["mcp_servers"].values()
    return [entry["command"], *entry["args"]]


if __name__ == "__main__":
    unittest.main()
