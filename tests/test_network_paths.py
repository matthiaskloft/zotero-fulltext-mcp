"""Stored network (UNC) attachment paths are classified by form, never looked up (S4).

On Windows, touching ``\\\\host\\share\\...`` opens an SMB connection to that host. A path stored
in Zotero may name any host, so outside ``linked_attachments`` it is never stat'ed or opened.
Every lookup of a path naming the test host raises, so a regression fails here instead of
dialling out; the host is under ``.invalid``, which never resolves.
"""

from __future__ import annotations

import contextlib
import os
import tempfile
import unittest
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

from zotero_pdf_text.config import ProjectConfig
from zotero_pdf_text.identity import resolve_attachment_paths
from zotero_pdf_text.mapper import _add_absolute_record_sources, build_link_rows
from zotero_pdf_text.zotero_db import AttachmentRecord, _attachment_path_resolves

HOST = "unc-host.invalid"
NETWORK_PATHS = (
    f"//{HOST}/share/paper.pdf",
    f"\\\\{HOST}\\share\\paper.pdf",
    f"/\\{HOST}\\share\\paper.pdf",  # mixed separators: still a UNC path to Windows
    f"attachments://{HOST}/share/paper.pdf",  # an anchored path joined onto the root replaces it
    f"attachments:\\\\{HOST}\\share\\paper.pdf",
)


@contextlib.contextmanager
def _no_lookup_of_host() -> Iterator[None]:
    def guard(name: str, real):
        def method(self, *args, **kwargs):
            if HOST in str(self).lower():
                raise AssertionError(f"Path.{name} looked up {self}")
            return real(self, *args, **kwargs)

        return method

    real_stat = os.stat

    def guarded_stat(path, *args, **kwargs):
        if not isinstance(path, int) and HOST in os.fsdecode(path).lower():
            raise AssertionError(f"os.stat looked up {path}")
        return real_stat(path, *args, **kwargs)

    names = ("exists", "is_file", "is_dir", "stat", "open", "read_bytes", "resolve")
    with contextlib.ExitStack() as stack:
        for name in names:
            stack.enter_context(patch.object(Path, name, guard(name, getattr(Path, name))))
        stack.enter_context(patch("os.stat", guarded_stat))
        yield


def _record(key: str, zotero_path: str) -> AttachmentRecord:
    return AttachmentRecord(
        attachment_item_id=1,
        attachment_key=key,
        parent_item_id=2,
        parent_key=f"P{key}",
        link_mode=2,
        content_type="application/pdf",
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


class NetworkPathTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "lib"
        self.root.mkdir()

    def test_network_paths_outside_the_root_resolve_to_nothing(self):
        with _no_lookup_of_host():
            for stored in NETWORK_PATHS:
                with self.subTest(stored=stored):
                    self.assertEqual(resolve_attachment_paths(stored, self.root), [])

    def test_stale_attachment_check_does_not_look_up_network_paths(self):
        # Not checked means not reported stale, as for every path the tool does not resolve.
        with _no_lookup_of_host():
            for stored in NETWORK_PATHS:
                with self.subTest(stored=stored):
                    self.assertTrue(_attachment_path_resolves(stored, self.root))

    def test_dry_run_does_not_read_network_paths_as_sources(self):
        records = [_record(f"N{index}", stored) for index, stored in enumerate(NETWORK_PATHS)]
        with _no_lookup_of_host():
            self.assertEqual(_add_absolute_record_sources([], records, ".pdf", linked_root=self.root), [])

    def test_link_report_classifies_network_paths_as_foreign_without_lookup(self):
        config = ProjectConfig(self.root, self.root, self.root, self.root.parent / "out")
        records = [_record(f"N{index}", stored) for index, stored in enumerate(NETWORK_PATHS)]
        with _no_lookup_of_host():
            rows = build_link_rows(config, records, [])
        # Every form that names a path at all is reported foreign; the mixed-separator form has
        # no path kind of its own on either OS family and is left out, as before.
        classified = {row.zotero_attachment_key: row.classification for row in rows}
        self.assertTrue(classified)
        self.assertEqual(set(classified.values()), {"foreign_path"})

    def test_network_paths_under_a_network_root_are_still_resolved(self):
        root = Path(f"//{HOST}/zotero/linked")
        self.assertEqual(resolve_attachment_paths("attachments:sub/a.pdf", root), [root / "sub" / "a.pdf"])
        stored = f"//{HOST}/zotero/linked/a.pdf"
        self.assertEqual(resolve_attachment_paths(stored, root), [Path(stored)])
        self.assertEqual(resolve_attachment_paths(f"//{HOST}/zotero/other/a.pdf", root), [])
        self.assertEqual(resolve_attachment_paths(f"//{HOST}/zotero/linked/../other/a.pdf", root), [])


if __name__ == "__main__":
    unittest.main()
