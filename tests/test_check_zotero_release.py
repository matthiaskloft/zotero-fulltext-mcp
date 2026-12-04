"""The weekly Zotero release check (tools/check_zotero_release.py) names exactly the new releases."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from zotero_pdf_text import zotero_version as zv

TOOL = Path(__file__).resolve().parents[1] / "tools" / "check_zotero_release.py"
spec = importlib.util.spec_from_file_location("check_zotero_release", TOOL)
assert spec is not None and spec.loader is not None
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)

TAGS = ["10.0.10", "5.0.96.3", "10.0.9", "11.0.0", "9.0.6", "10.0.10-beta.1", "  10.1.0  ", "10.0.8"]


def test_only_stable_releases_newer_than_the_verified_one_count() -> None:
    assert check.newer_releases(TAGS, "10.0.9") == ["10.0.10", "10.1.0", "11.0.0"]
    assert check.newer_releases(TAGS, "11.0.0") == []


def test_versions_compare_as_numbers_not_text() -> None:
    assert check.newer_releases(["9.0.10", "10.0.0"], "9.0.9") == ["9.0.10", "10.0.0"]


def test_a_new_major_says_so_and_a_new_minor_does_not() -> None:
    known = {7, 8, 9, 10}
    new_major = check.issue("11.0.0", "10.0.9", known)
    same_major = check.issue("10.0.10", "10.0.9", known)
    assert "new major" in str(new_major["body"]) and "ZOTERO_MAJORS" in str(new_major["body"])
    assert "new major" not in str(same_major["body"])
    assert same_major["title"] == "Zotero 10.0.10 released: check support"
    assert same_major["labels"] == ["track: zotero"]


def test_it_reads_the_package_record(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    newer = f"{int(zv.NEWEST_VERIFIED_RELEASE.split('.')[0]) + 1}.0.0"
    tags = tmp_path / "tags.txt"
    tags.write_text(f"{zv.NEWEST_VERIFIED_RELEASE}\n{newer}\n", encoding="utf-8")
    assert check.main(["check_zotero_release.py", str(tags)]) == 0
    issues = json.loads(capsys.readouterr().out)
    assert [i["title"] for i in issues] == [check.issue_title(newer)]


def test_an_empty_tag_list_fails_instead_of_reporting_nothing_new(tmp_path: Path) -> None:
    tags = tmp_path / "tags.txt"
    tags.write_text("", encoding="utf-8")
    assert check.main(["check_zotero_release.py", str(tags)]) == 1
