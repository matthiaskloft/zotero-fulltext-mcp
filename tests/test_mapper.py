import json
import os
import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from zotero_pdf_text.config import ProjectConfig
from zotero_pdf_text.mapper import SourceFile, _add_absolute_record_sources, build_mapping_rows
from zotero_pdf_text.zotero_db import AttachmentRecord


class MapperTests(unittest.TestCase):
    def test_orphan_pdf_is_reported_without_zotero_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = SourceFile(
                path=root / "orphan.pdf",
                suffix=".pdf",
                size=1,
                modified="2026-05-29T12:00:00",
                sha256="abc",
            )
            config = ProjectConfig(root, root, root, root)
            rows = build_mapping_rows(config, [], [source], [])
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].classification, "orphan_pdf")

    def test_epub_is_reported_as_unsupported(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = SourceFile(
                path=root / "book.epub",
                suffix=".epub",
                size=1,
                modified="2026-05-29T12:00:00",
                sha256="abc",
            )
            config = ProjectConfig(root, root, root, root)
            rows = build_mapping_rows(config, [], [], [source])
            self.assertEqual(rows[0].classification, "unsupported")
            self.assertEqual(rows[0].identity_rule, "epub_excluded_v1")

    def test_orphan_pdf_can_get_unverified_metadata_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = SourceFile(
                path=root / "Smith - 2024 - A Very Specific Research Title.pdf",
                suffix=".pdf",
                size=1,
                modified="2026-05-29T12:00:00",
                sha256="abc",
            )
            record = AttachmentRecord(
                attachment_item_id=1,
                attachment_key="ATTACH",
                parent_item_id=2,
                parent_key="PARENT",
                link_mode=2,
                content_type="application/pdf",
                zotero_path="attachments:elsewhere.pdf",
                item_type="journalArticle",
                title="A Very Specific Research Title",
                doi="",
                citation_key="smithSpecific2024",
                year="2024",
                venue="",
                creators=["Jane Smith"],
                creator_surnames=["Smith"],
            )
            config = ProjectConfig(root, root, root, root)
            with patch("zotero_pdf_text.mapper.extract_early_text", return_value=("A Very Specific Research Title", 1)):
                rows = build_mapping_rows(config, [record], [source], [])
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].classification, "mapped_unverified")
            self.assertEqual(rows[0].mapping_method, "filename_metadata_candidate")
            self.assertEqual(rows[0].identity_status, "candidate")
            self.assertGreaterEqual(rows[0].metadata_match_score, 90)
            self.assertEqual(rows[0].zotero_parent_key, "PARENT")
            self.assertEqual(rows[0].citation_key, "smithSpecific2024")

    def test_manual_accept_promotes_possible_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = SourceFile(
                path=root / "attached.pdf",
                suffix=".pdf",
                size=1,
                modified="2026-05-29T12:00:00",
                sha256="abc",
            )
            record = AttachmentRecord(
                attachment_item_id=1,
                attachment_key="ATTACH",
                parent_item_id=2,
                parent_key="PARENT",
                link_mode=2,
                content_type="application/pdf",
                zotero_path="attachments:attached.pdf",
                item_type="journalArticle",
                title="A Very Specific Research Title",
                doi="10.1000/expected",
                citation_key="smithSpecific2024",
                year="2024",
                venue="",
                creators=["Jane Smith"],
                creator_surnames=["Smith"],
            )
            config = ProjectConfig(
                root,
                root,
                root,
                root,
                manually_accepted_mappings=frozenset({("ATTACH", "attached.pdf")}),
            )
            with patch("zotero_pdf_text.mapper.extract_early_text", return_value=("10.1000/other", 1)):
                rows = build_mapping_rows(config, [record], [source], [])
            self.assertEqual(rows[0].classification, "mapped_verified")
            self.assertEqual(rows[0].identity_status, "manual_accepted")
            self.assertEqual(rows[0].identity_rule, "manual_accept:conflicting_doi_low_title")

    def test_absolute_record_source_outside_linked_root_is_added(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_path = root / "outside.pdf"
            source_path.write_bytes(b"%PDF-1.4\n")
            record = AttachmentRecord(
                attachment_item_id=1,
                attachment_key="ATTACH",
                parent_item_id=2,
                parent_key="PARENT",
                link_mode=2,
                content_type="application/pdf",
                zotero_path=str(source_path),
                item_type="journalArticle",
                title="Outside Linked File",
                doi="",
                citation_key="outsideLinked2026",
                year="2026",
                venue="",
                creators=["Jane Smith"],
                creator_surnames=["Smith"],
            )
            sources = _add_absolute_record_sources([], [record], ".pdf", linked_root=root / "lib")
            self.assertEqual(len(sources), 1)
            self.assertEqual(sources[0].path, source_path)
            self.assertEqual(sources[0].suffix, ".pdf")


if __name__ == "__main__":
    unittest.main()


class DryRunTests(unittest.TestCase):
    def test_back_to_back_runs_get_their_own_folder_and_log_and_release_it(self):
        from test_end_to_end import FIRST, Library

        from zotero_pdf_text.config import load_config
        from zotero_pdf_text.mapper import run_dry_run

        with tempfile.TemporaryDirectory() as tmp:
            library = Library(Path(tmp))
            library.add(FIRST)
            config = load_config(library.config_path)
            root = logging.getLogger()
            root_state = (list(root.handlers), root.level)

            first, second = run_dry_run(config), run_dry_run(config)

            self.assertEqual((list(root.handlers), root.level), root_state)
            self.assertNotEqual(first, second)
            for run_dir in (first, second):
                log = (run_dir / "run.log").read_text(encoding="utf-8")
                self.assertEqual(log.count("Starting dry-run mapper"), 1)
                self.assertIn("Finished dry-run mapper", log)
                # Deleting the log fails on Windows while a handler still holds it open.
                (run_dir / "run.log").unlink()


def _record(key: str, zotero_path: str | None, *, content_type: str = "application/pdf", link_mode: int = 2):
    return AttachmentRecord(
        attachment_item_id=hash(key) % 10_000,
        attachment_key=key,
        parent_item_id=1,
        parent_key=f"P{key}",
        link_mode=link_mode,
        content_type=content_type,
        zotero_path=zotero_path,
        item_type="journalArticle",
        title=f"Title {key}",
        doi="",
        citation_key="",
        year="2024",
        venue="",
        creators=[],
        creator_surnames=[],
    )


class LinkReportTests(unittest.TestCase):
    """build_link_rows: PDF links with no file behind them, kept out of mapping_report (#134 WP1)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "lib"
        self.root.mkdir()
        self.config = ProjectConfig(self.root, self.root, self.root, self.base / "out")

    def classify(self, *records, mapping_rows=()):
        from zotero_pdf_text.mapper import build_link_rows

        return {row.zotero_attachment_key: row.classification for row in build_link_rows(self.config, list(records), list(mapping_rows))}

    def test_path_kind_is_decided_from_the_string_alone(self):
        from zotero_pdf_text.mapper import link_path_kind

        self.assertEqual(link_path_kind("attachments:sub/a.pdf"), "attachments_relative")
        self.assertEqual(link_path_kind(r"C:\Users\someone\a.pdf"), "windows_absolute")
        self.assertEqual(link_path_kind("D:/papers/a.pdf"), "windows_absolute")
        self.assertEqual(link_path_kind("/home/someone/a.pdf"), "posix_absolute")
        for out_of_scope in ("storage:a.pdf", "", "a.pdf", "https://example.com/a.pdf"):
            self.assertIsNone(link_path_kind(out_of_scope))

    def test_missing_and_foreign_links_are_classified(self):
        (self.root / "present.pdf").write_bytes(b"%PDF")
        outside = self.base / "elsewhere"
        rows = self.classify(
            _record("REL", "attachments:gone/paper.pdf"),
            _record("INSIDE", str(self.root / "sub" / "gone.pdf")),
            _record("OUTSIDE", str(outside / "gone.pdf")),
            _record("PRESENT", "attachments:present.pdf"),
        )
        self.assertEqual(rows, {"REL": "missing_link", "INSIDE": "missing_link", "OUTSIDE": "foreign_path"})

    def test_root_prefix_is_not_inside(self):
        sibling = self.base / "lib2" / "gone.pdf"
        self.assertEqual(self.classify(_record("SIB", str(sibling))), {"SIB": "foreign_path"})

    def test_other_os_family_paths_are_foreign_without_a_lookup(self):
        other = "/home/someone/paper.pdf" if os.name == "nt" else r"C:\Users\someone\paper.pdf"
        with patch("zotero_pdf_text.mapper.Path.is_file", side_effect=AssertionError("looked up")):
            self.assertEqual(self.classify(_record("OTHER", other)), {"OTHER": "foreign_path"})

    def test_storage_url_empty_and_non_pdf_links_are_out_of_scope(self):
        rows = self.classify(
            _record("STORED", "storage:paper.pdf", link_mode=0),
            _record("URL", None, link_mode=3),
            _record("EMPTY", ""),
            _record("EPUB", "attachments:book.epub", content_type="application/epub+zip"),
        )
        self.assertEqual(rows, {})

    def test_record_matched_by_basename_fallback_is_not_reported(self):
        moved = self.root / "moved" / "paper.pdf"
        moved.parent.mkdir()
        moved.write_bytes(b"%PDF")
        source = SourceFile(path=moved, suffix=".pdf", size=4, modified="2026-12-01T12:00:00", sha256="abc")
        record = _record("MOVED", "attachments:old/paper.pdf")
        with patch("zotero_pdf_text.mapper.extract_early_text", return_value=("", 1)):
            mapping_rows = build_mapping_rows(self.config, [record], [source], [])
        self.assertEqual(mapping_rows[0].mapping_method, "basename_fallback")
        self.assertEqual(self.classify(record, mapping_rows=mapping_rows), {})

    def test_record_that_lost_its_mapping_row_to_another_match_is_not_reported(self):
        from zotero_pdf_text.mapper import build_link_rows

        paper = self.root / "paper.pdf"
        paper.write_bytes(b"%PDF")
        source = SourceFile(path=paper, suffix=".pdf", size=4, modified="2026-12-01T12:00:00", sha256="abc")
        winner = _record("WINNER", "attachments:paper.pdf")
        loser = _record("LOSER", "attachments:old/paper.pdf")
        with patch("zotero_pdf_text.mapper.extract_early_text", return_value=("", 1)):
            mapping_rows = build_mapping_rows(self.config, [winner, loser], [source], [])
        self.assertEqual([row.zotero_attachment_key for row in mapping_rows], ["WINNER"])
        self.assertEqual(build_link_rows(self.config, [winner, loser], mapping_rows, [source]), [])

    def test_basename_and_kind_follow_the_stored_path_syntax(self):
        from zotero_pdf_text.mapper import build_link_rows, link_path_kind

        unc = r"\\server\share\papers\net.pdf"
        self.assertEqual(link_path_kind(unc), "windows_absolute")
        records = [
            _record("WIN", r"C:\Users\someone\gone.pdf"),
            _record("UNC", unc),
            _record("POSIX", "/home/someone/posix.pdf"),
            _record("REL", r"attachments:sub\rel.pdf"),
        ]
        with patch("zotero_pdf_text.mapper.Path.is_file", return_value=False):
            rows = {row.zotero_attachment_key: row for row in build_link_rows(self.config, records, [])}
        self.assertEqual(
            {key: (row.path_kind, row.link_basename) for key, row in rows.items()},
            {
                "WIN": ("windows_absolute", "gone.pdf"),
                "UNC": ("windows_absolute", "net.pdf"),
                "POSIX": ("posix_absolute", "posix.pdf"),
                "REL": ("attachments_relative", "rel.pdf"),
            },
        )
        self.assertEqual(rows["UNC"].classification, "foreign_path")


class LinkReportDryRunTests(unittest.TestCase):
    def test_dead_links_leave_the_mapping_report_unchanged(self):
        import contextlib
        import sqlite3

        from test_end_to_end import FIRST, Library

        from zotero_pdf_text.config import load_config
        from zotero_pdf_text.mapper import run_dry_run

        with tempfile.TemporaryDirectory() as tmp:
            library = Library(Path(tmp))
            library.add(FIRST)
            config = load_config(library.config_path)
            before = run_dry_run(config)

            foreign = "/home/someone/gone.pdf" if os.name == "nt" else r"C:\Users\someone\gone.pdf"
            with contextlib.closing(sqlite3.connect(library.root / "zotero.sqlite")) as con, con:
                for item_id, key, path in (
                    (101, "DEADREL1", "attachments:gone.pdf"),
                    (102, "FOREIGN1", foreign),
                ):
                    con.execute("INSERT INTO items VALUES (?, ?, 2)", (item_id, key))
                    con.execute("INSERT INTO itemAttachments VALUES (?, 1, 2, 'application/pdf', ?)", (item_id, path))
            after = run_dry_run(config)

            for name in ("mapping_report.jsonl", "mapping_report.csv"):
                self.assertEqual((before / name).read_bytes(), (after / name).read_bytes(), name)
            links = [json.loads(line) for line in (after / "link_report.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(
                [(row["zotero_attachment_key"], row["classification"]) for row in links],
                [("FOREIGN1", "foreign_path"), ("DEADREL1", "missing_link")],
            )
            summary = (after / "summary.md").read_text(encoding="utf-8")
            self.assertIn("- `missing_link`: 1", summary)
            self.assertIn("- `foreign_path`: 1", summary)
            self.assertEqual((before / "link_report.jsonl").read_text(encoding="utf-8"), "")
            self.assertTrue((before / "link_report.csv").read_text(encoding="utf-8-sig").startswith("classification,"))
