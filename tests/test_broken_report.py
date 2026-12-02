"""dry-run's broken_report and run_info marker, and the install secret behind its host id (#134 WP1)."""

import json
from pathlib import Path

import pytest
from test_end_to_end import FIRST, Library

from zotero_pdf_text import install_secret, mapper
from zotero_pdf_text.config import load_config
from zotero_pdf_text.layout import RUN_INFO_FILENAME


def _rows(run_dir: Path, stem: str) -> list[dict]:
    return [json.loads(line) for line in (run_dir / f"{stem}.jsonl").read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def library(tmp_path: Path) -> Library:
    (tmp_path / "lib").mkdir()
    library = Library(tmp_path / "lib")
    library.add(FIRST)
    return library


def test_an_unreadable_linked_file_is_reported_with_its_key_and_no_path_in_the_reason(library, monkeypatch):
    locked = library.linked / f"{FIRST.attachment_key}.pdf"
    real_sha256 = mapper._sha256

    def sha256(path: Path) -> str:
        if path.name == locked.name:
            raise PermissionError(13, "Permission denied", str(path))
        return real_sha256(path)

    monkeypatch.setattr(mapper, "_sha256", sha256)
    run_dir = mapper.run_dry_run(load_config(library.config_path))

    # Before this report the file and its attachment appeared nowhere.
    assert _rows(run_dir, "mapping_report") == []
    assert _rows(run_dir, "link_report") == []
    [row] = _rows(run_dir, "broken_report")
    assert (row["classification"], row["zotero_attachment_key"], row["source_size"], row["error"]) == (
        "unreadable", FIRST.attachment_key, None, "PermissionError")
    assert "- `unreadable`: 1" in (run_dir / "summary.md").read_text(encoding="utf-8")


def test_empty_and_headerless_files_are_broken_and_a_late_header_is_not(library):
    (library.linked / "empty.pdf").write_bytes(b"")
    (library.linked / "login.pdf").write_bytes(b"<html>sign in</html>")
    (library.linked / "late-header.pdf").write_bytes(b"\0" * 1000 + b"%PDF-1.7\n")
    (library.linked / "too-late.pdf").write_bytes(b"\0" * mapper.PDF_HEADER_WINDOW + b"%PDF-1.7\n")
    (library.linked / "book.epub").write_bytes(b"")
    run_dir = mapper.run_dry_run(load_config(library.config_path))

    broken = {(r["source_name"], r["classification"], r["source_kind"]) for r in _rows(run_dir, "broken_report")}
    assert broken == {
        ("empty.pdf", "empty_file", "source_pdf"),
        ("book.epub", "empty_file", "unsupported_epub"),
        ("login.pdf", "not_a_pdf", "source_pdf"),
        ("too-late.pdf", "not_a_pdf", "source_pdf"),
    }
    # Orphans: no Zotero record links them, so no keys.
    assert all(r["zotero_attachment_key"] == "" for r in _rows(run_dir, "broken_report"))


def test_run_info_names_this_host_and_says_the_run_finished(library):
    run_dir = mapper.run_dry_run(load_config(library.config_path))
    info = json.loads((run_dir / RUN_INFO_FILENAME).read_text(encoding="utf-8"))
    assert info["completed"] is True
    assert info["host_id"] == install_secret.host_id(install_secret.read_install_secret())
    assert not (run_dir / (RUN_INFO_FILENAME + ".tmp")).exists()


def test_an_interrupted_run_is_marked_not_completed(library, monkeypatch):
    def crash(*args, **kwargs):
        raise RuntimeError("interrupted")

    monkeypatch.setattr(mapper, "build_link_rows", crash)
    with pytest.raises(RuntimeError):
        mapper.run_dry_run(load_config(library.config_path))
    [run_dir] = (library.output_root / "runs").iterdir()
    assert json.loads((run_dir / RUN_INFO_FILENAME).read_text(encoding="utf-8"))["completed"] is False


def test_a_run_without_an_install_secret_still_finishes_with_no_host(library, monkeypatch):
    def fail() -> bytes:
        raise PermissionError("read-only profile")

    monkeypatch.setattr(install_secret, "ensure_install_secret", fail)
    run_dir = mapper.run_dry_run(load_config(library.config_path))
    info = json.loads((run_dir / RUN_INFO_FILENAME).read_text(encoding="utf-8"))
    assert (info["completed"], info["host_id"]) == (True, None)


def test_install_secret_is_created_once_and_labels_derive_unrelated_values(tmp_path, monkeypatch):
    path = tmp_path / "nested" / "install-secret"
    monkeypatch.setenv(install_secret.SECRET_FILE_ENV, str(path))
    assert install_secret.read_install_secret() is None

    first = install_secret.ensure_install_secret()
    assert install_secret.ensure_install_secret() == first == install_secret.read_install_secret()
    assert len(first) == 32
    assert install_secret.derive(first, "host_id") != install_secret.derive(first, "foreign_root_salt")
    assert len(install_secret.host_id(first)) == 16


def test_secret_lives_in_local_not_roaming_app_data(monkeypatch):
    monkeypatch.delenv(install_secret.SECRET_FILE_ENV, raising=False)
    monkeypatch.setattr(install_secret.sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(Path("local-app-data")))
    monkeypatch.setenv("APPDATA", str(Path("roaming-app-data")))
    assert install_secret.secret_path().parts[0] == "local-app-data"


def test_owners_come_from_stored_paths_not_filename_matches(library):
    import contextlib
    import sqlite3

    (library.linked / "paper.pdf").write_bytes(b"")  # only its basename matches OLDPATH1's path
    (library.linked / "book.epub").write_bytes(b"")  # linked by EPUBKEY1, which has no mapping record
    with contextlib.closing(sqlite3.connect(library.root / "zotero.sqlite")) as con, con:
        for item_id, key, content_type, path in (
            (301, "OLDPATH1", "application/pdf", "attachments:old/paper.pdf"),
            (302, "EPUBKEY1", "application/epub+zip", "attachments:book.epub"),
        ):
            con.execute("INSERT INTO items VALUES (?, ?, 2)", (item_id, key))
            con.execute("INSERT INTO itemAttachments VALUES (?, 1, 2, ?, ?)", (item_id, content_type, path))

    run_dir = mapper.run_dry_run(load_config(library.config_path))
    owners = {r["source_name"]: r["zotero_attachment_key"] for r in _rows(run_dir, "broken_report")}
    assert owners == {"paper.pdf": "", "book.epub": "EPUBKEY1"}


def test_an_unreadable_file_outside_the_root_gets_one_row(library, monkeypatch, tmp_path):
    import contextlib
    import sqlite3

    outside = tmp_path / "elsewhere" / "outside.pdf"
    outside.parent.mkdir()
    outside.write_bytes(b"%PDF-1.7\n")
    with contextlib.closing(sqlite3.connect(library.root / "zotero.sqlite")) as con, con:
        for item_id, key in ((201, "ABSONE01"), (202, "ABSTWO02")):
            con.execute("INSERT INTO items VALUES (?, ?, 2)", (item_id, key))
            con.execute("INSERT INTO itemAttachments VALUES (?, 1, 2, 'application/pdf', ?)", (item_id, str(outside)))
    real_sha256 = mapper._sha256
    monkeypatch.setattr(mapper, "_sha256", lambda p: (_ for _ in ()).throw(PermissionError()) if p == outside else real_sha256(p))

    run_dir = mapper.run_dry_run(load_config(library.config_path))
    unreadable = [(r["source_name"], r["zotero_attachment_key"]) for r in _rows(run_dir, "broken_report")]
    # One row per linking record, not one more per record that looked the file up.
    assert sorted(unreadable) == [("outside.pdf", "ABSONE01"), ("outside.pdf", "ABSTWO02")]


def test_a_failed_final_marker_write_does_not_fail_the_run(library, monkeypatch):
    real_write = mapper._write_run_info

    def write(run_dir, host, *, completed):
        if completed:
            raise PermissionError("held open by a sync client")
        real_write(run_dir, host, completed=completed)

    monkeypatch.setattr(mapper, "_write_run_info", write)
    run_dir = mapper.run_dry_run(load_config(library.config_path))
    assert (run_dir / "broken_report.jsonl").exists()
    assert json.loads((run_dir / RUN_INFO_FILENAME).read_text(encoding="utf-8"))["completed"] is False


@pytest.mark.parametrize("content", ["", "not hex\n"])
def test_an_unusable_secret_file_is_replaced(tmp_path, monkeypatch, content):
    path = tmp_path / "install-secret"
    path.write_text(content, encoding="ascii")
    monkeypatch.setenv(install_secret.SECRET_FILE_ENV, str(path))
    value = install_secret.ensure_install_secret()
    assert len(value) == 32 and install_secret.read_install_secret() == value
    assert [p.name for p in tmp_path.iterdir()] == ["install-secret"]
