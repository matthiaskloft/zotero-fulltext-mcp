import io
import json
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from zotero_pdf_text.artifacts import resolve_reader_db_path, stage_and_publish, write_jsonl_from_existing
from zotero_pdf_text.cli import (
    _check_output_root_writable,
    _shell_quote,
    main,
    run_setup_checks,
)
from zotero_pdf_text.install_health import InstallVersionStatus


def setUpModule():
    # Setup checks also inspect the installed package and running processes; keep these tests
    # independent of the machine they run on (a localized tasklist, a stale dev venv).
    for target, value in (
        ("zotero_pdf_text.cli.install_version_status", InstallVersionStatus("0.0.0", editable=False)),
        ("zotero_pdf_text.cli.running_server_count", None),
    ):
        patcher = patch(target, return_value=value)
        patcher.start()
        unittest.addModuleCleanup(patcher.stop)


def tearDownModule():
    # pytest calls tearDownModule but not unittest's module cleanups; without this the patches
    # above would stay active for every test module collected after this one.
    unittest.case.doModuleCleanups()


class RunSetupChecksTests(unittest.TestCase):
    def test_missing_config_fails_and_stops_early(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "does_not_exist.json"

            results = run_setup_checks(config_path)

            names = [result.name for result in results]
            self.assertIn("python_version", names)
            self.assertIn("config", names)
            config_result = next(result for result in results if result.name == "config")
            self.assertFalse(config_result.ok)
            self.assertTrue(config_result.required)
            # No path checks are attempted once config loading itself fails.
            self.assertNotIn("zotero_data_directory", names)

    def test_structurally_malformed_config_fails_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.json"
            # Syntactically valid JSON, wrong shape (array instead of object) -- load_config
            # indexes into it as a dict and raises TypeError, not a clean load_config error.
            config_path.write_text("[]", encoding="utf-8")

            results = run_setup_checks(config_path)

            config_result = next(result for result in results if result.name == "config")
            self.assertFalse(config_result.ok)
            self.assertTrue(config_result.required)

    def test_all_pass_for_valid_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_root = root / "project_root"
            project_root.mkdir()
            zotero_data = root / "zotero_data"
            zotero_data.mkdir()
            (zotero_data / "zotero.sqlite").write_text("")
            attachments = root / "attachments"
            attachments.mkdir()
            config_path = root / "config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "zotero_root": str(project_root),
                        "zotero_data_directory": str(zotero_data),
                        "linked_attachments": str(attachments),
                        "output_root": str(root / "output"),
                    }
                ),
                encoding="utf-8",
            )

            results = run_setup_checks(config_path)

            required_results = [result for result in results if result.required]
            self.assertTrue(all(result.ok for result in required_results))

    def test_low_python_version_fails_required_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "does_not_exist.json"

            with patch("zotero_pdf_text.cli.sys.version_info", (3, 10, 0)):
                results = run_setup_checks(config_path)

            version_result = next(result for result in results if result.name == "python_version")
            self.assertFalse(version_result.ok)
            self.assertTrue(version_result.required)

    def test_missing_paths_are_reported_individually(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = root / "config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "zotero_root": str(root / "project_root"),
                        "zotero_data_directory": str(root / "missing_zotero_data"),
                        "linked_attachments": str(root / "missing_attachments"),
                        "output_root": str(root / "output"),
                    }
                ),
                encoding="utf-8",
            )

            results = run_setup_checks(config_path)

            failed_names = {result.name for result in results if not result.ok}
            self.assertIn("zotero_data_directory", failed_names)
            self.assertIn("linked_attachments", failed_names)
            self.assertIn("zotero.sqlite", failed_names)

    def test_require_mcp_makes_missing_mcp_extra_a_required_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_root = root / "project_root"
            project_root.mkdir()
            zotero_data = root / "zotero_data"
            zotero_data.mkdir()
            (zotero_data / "zotero.sqlite").write_text("")
            attachments = root / "attachments"
            attachments.mkdir()
            config_path = root / "config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "zotero_root": str(project_root),
                        "zotero_data_directory": str(zotero_data),
                        "linked_attachments": str(attachments),
                        "output_root": str(root / "output"),
                    }
                ),
                encoding="utf-8",
            )

            with patch("zotero_pdf_text.cli.importlib.util.find_spec", return_value=None):
                without_require = run_setup_checks(config_path, require_mcp=False)
                with_require = run_setup_checks(config_path, require_mcp=True)

            mcp_without = next(r for r in without_require if r.name == "extra:mcp")
            mcp_with = next(r for r in with_require if r.name == "extra:mcp")
            self.assertFalse(mcp_without.required)
            self.assertTrue(mcp_with.required)
            self.assertFalse(mcp_with.ok)


class CheckOutputRootWritableTests(unittest.TestCase):
    def test_existing_writable_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            ok, detail = _check_output_root_writable(Path(tmp))
            self.assertTrue(ok)
            self.assertIn(tmp, detail)

    def test_nonexistent_but_creatable_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "nested" / "output"
            ok, detail = _check_output_root_writable(target)
            self.assertTrue(ok)
            self.assertIn("does not exist yet", detail)

    def test_existing_path_that_is_a_file_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "not_a_dir"
            target.write_text("x")
            ok, detail = _check_output_root_writable(target)
            self.assertFalse(ok)
            self.assertIn("not a directory", detail)

    def test_probe_leaves_no_stray_file_behind(self):
        with tempfile.TemporaryDirectory() as tmp:
            _check_output_root_writable(Path(tmp))
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_creation_failure_is_reported_as_not_writable(self):
        # os.access can report a directory as writable while an actual write still fails --
        # Windows ACLs, controlled-folder protection, quotas, network filesystems. Simulate that
        # by making the real write probe itself fail.
        with tempfile.TemporaryDirectory() as tmp:
            with patch("zotero_pdf_text.cli.tempfile.mkstemp", side_effect=OSError("access denied")):
                ok, detail = _check_output_root_writable(Path(tmp))
            self.assertFalse(ok)
            self.assertIn("Cannot create files", detail)

    def test_cleanup_failure_fails_the_check_and_reports_the_leftover_path(self):
        # Unlike the atomic-write helpers (where a stray temp file next to a successfully
        # published index is harmless), this check's entire point is to prove nothing gets left
        # behind -- a cleanup failure must fail the check, not be silently reported as success.
        with tempfile.TemporaryDirectory() as tmp:
            with patch("pathlib.Path.unlink", side_effect=OSError("cleanup failed")):
                ok, detail = _check_output_root_writable(Path(tmp))
            self.assertFalse(ok)
            self.assertIn("failed to remove", detail)


class CheckSetupCliTests(unittest.TestCase):
    def test_dispatch_returns_zero_for_valid_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_root = root / "project_root"
            project_root.mkdir()
            zotero_data = root / "zotero_data"
            zotero_data.mkdir()
            (zotero_data / "zotero.sqlite").write_text("")
            attachments = root / "attachments"
            attachments.mkdir()
            config_path = root / "config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "zotero_root": str(project_root),
                        "zotero_data_directory": str(zotero_data),
                        "linked_attachments": str(attachments),
                        "output_root": str(root / "output"),
                    }
                ),
                encoding="utf-8",
            )

            with patch("zotero_pdf_text.cli.importlib.util.find_spec", return_value=None):
                buffer = io.StringIO()
                with redirect_stdout(buffer):
                    exit_code = main(["check-setup", "--config", str(config_path)])

            # Missing optional extras are WARN, not FAIL, and must not affect the exit code.
            self.assertEqual(exit_code, 0)
            self.assertIn("[OK] config:", buffer.getvalue())
            self.assertIn("[WARN] extra:zotero-write:", buffer.getvalue())
            self.assertNotIn("extra:marker", buffer.getvalue())

    def test_require_mcp_flag_reaches_run_setup_checks_through_the_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_root = root / "project_root"
            project_root.mkdir()
            zotero_data = root / "zotero_data"
            zotero_data.mkdir()
            (zotero_data / "zotero.sqlite").write_text("")
            attachments = root / "attachments"
            attachments.mkdir()
            config_path = root / "config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "zotero_root": str(project_root),
                        "zotero_data_directory": str(zotero_data),
                        "linked_attachments": str(attachments),
                        "output_root": str(root / "output"),
                    }
                ),
                encoding="utf-8",
            )

            with patch("zotero_pdf_text.cli.importlib.util.find_spec", return_value=None):
                buffer = io.StringIO()
                with redirect_stdout(buffer):
                    exit_code = main(["check-setup", "--config", str(config_path), "--require-mcp"])

            self.assertEqual(exit_code, 1)
            self.assertIn("[FAIL] extra:mcp:", buffer.getvalue())

    def test_dispatch_returns_nonzero_for_missing_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "does_not_exist.json"

            buffer = io.StringIO()
            with redirect_stdout(buffer):
                exit_code = main(["check-setup", "--config", str(config_path)])

            self.assertEqual(exit_code, 1)
            self.assertIn("[FAIL] config:", buffer.getvalue())

    def test_json_output_is_valid_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "does_not_exist.json"

            buffer = io.StringIO()
            with redirect_stdout(buffer):
                main(["check-setup", "--config", str(config_path), "--json"])

            payload = json.loads(buffer.getvalue())
            self.assertIsInstance(payload, list)
            self.assertTrue(any(entry["name"] == "config" for entry in payload))


def _write_setup_config(root: Path) -> Path:
    for name in ("project_root", "zotero_data", "attachments"):
        (root / name).mkdir()
    (root / "zotero_data" / "zotero.sqlite").write_text("")
    config_path = root / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "zotero_root": str(root / "project_root"),
                "zotero_data_directory": str(root / "zotero_data"),
                "linked_attachments": str(root / "attachments"),
                "output_root": str(root / "output"),
            }
        ),
        encoding="utf-8",
    )
    return config_path


def _publish_fixture_generation(output_root: Path) -> Path:
    index_root = output_root / "index"
    index_root.mkdir(parents=True)
    jsonl_path = output_root / "fixture.jsonl"
    jsonl_path.write_text(
        json.dumps(
            {
                "zotero_parent_key": "PARENT1",
                "zotero_attachment_key": "ATTACH1",
                "title": "Fixture paper",
                "creators": "Someone",
                "year": "2026",
                "source_path": str(output_root / "fixture.pdf"),
                "markdown_path": str(output_root / "fixture.md"),
                "markdown_sha256": "abc123",
                "extraction_tool": "pymupdf4llm.to_markdown",
                "classification": "mapped_verified",
                "identity_status": "verified",
                "text": "Searchable fixture text.",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    stage_and_publish(index_root, write_jsonl_from_existing(jsonl_path), command="test")
    return resolve_reader_db_path(index_root / "zotero_text_index.sqlite")


class PublishedIndexCheckTests(unittest.TestCase):
    def _index_result(self, config_path: Path, *, require_mcp: bool = True):
        results = run_setup_checks(config_path, require_mcp=require_mcp)
        return next((r for r in results if r.name == "published_index"), None)

    def test_only_checked_with_require_mcp(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = _write_setup_config(Path(tmp))
            self.assertIsNone(self._index_result(config_path, require_mcp=False))

    def test_current_schema_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = _write_setup_config(root)
            _publish_fixture_generation(root / "output")

            result = self._index_result(config_path)

            self.assertTrue(result.ok, result.detail)
            self.assertTrue(result.required)
            self.assertNotIn(str(root / "output"), result.detail)

    def test_old_schema_fails_with_rebuild_index_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = _write_setup_config(root)
            db_path = _publish_fixture_generation(root / "output")
            # Reproduce a generation published before these columns existed.
            con = sqlite3.connect(db_path)
            try:
                con.execute("ALTER TABLE metadata DROP COLUMN source_sha256")
                con.execute("ALTER TABLE metadata DROP COLUMN indexed_at")
                con.commit()
            finally:
                con.close()
            before = db_path.read_bytes()

            result = self._index_result(config_path)

            self.assertFalse(result.ok)
            self.assertTrue(result.required)
            self.assertIn(f"zotero-pdf-text rebuild-index --config {_shell_quote(str(config_path))}", result.detail)
            self.assertNotIn(str(root / "output"), result.detail)
            self.assertEqual(db_path.read_bytes(), before)

    # GH-323 AC-1
    def test_missing_database_file_is_named_without_blaming_the_pointer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "My Library"
            root.mkdir()
            config_path = _write_setup_config(root)
            _publish_fixture_generation(root / "output").unlink()

            result = self._index_result(config_path)

            self.assertFalse(result.ok)
            self.assertEqual(
                result.detail,
                "the database file of the published index is missing; re-publish with "
                f"'zotero-pdf-text rebuild-index --config \"{config_path}\"'",
            )

    def test_missing_generation_fails_with_distinct_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path = _write_setup_config(root)

            result = self._index_result(config_path)

            self.assertFalse(result.ok)
            self.assertIn("no published index generation", result.detail)
            self.assertIn(f"zotero-pdf-text convert-new --config {_shell_quote(str(config_path))}", result.detail)
            self.assertNotIn("rebuild-index", result.detail)
            self.assertFalse((root / "output").exists())

    def test_recovery_command_quotes_config_path_with_spaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "My Library"
            root.mkdir()
            config_path = _write_setup_config(root)

            result = self._index_result(config_path)

            self.assertIn(f'convert-new --config "{config_path}"', result.detail)


_REPAIR = "rebuild-index --from-jsonl <copy of index.jsonl> --chunk-chars N --overlap-chars M"
_COPY_STEP = "Copy index.jsonl out of the version folder first"
_MISSING_ID = "20260101T000000Z-00000000"
# States in which a plain rebuild-index cannot read its source through current.json.
_POINTER_STATES = {
    "invalid JSON": b"{not json",
    "not UTF-8": b"\xff\xfe{",
    "no valid version id": b'{"current_generation": "latest"}',
    "missing version": json.dumps({"current_generation": _MISSING_ID}).encode(),
}


class DamagedIndexRepairTests(unittest.TestCase):
    """check-setup and the commands reading the same index name one cause and a working repair."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "My Library"
        self.root.mkdir()
        self.config_path = _write_setup_config(self.root)
        self.index_root = self.root / "output" / "index"
        self.db_anchor = self.index_root / "zotero_text_index.sqlite"
        self.version_dir = _publish_fixture_generation(self.root / "output").parent

    def _cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def _search(self) -> tuple[int, str, str]:
        return self._cli("search-fts", "--db", str(self.db_anchor), "--query", "searchable")

    def _rebuild(self, *extra: str) -> tuple[int, str, str]:
        return self._cli("rebuild-index", "--config", str(self.config_path), *extra)

    def _check(self):
        results = run_setup_checks(self.config_path, require_mcp=True)
        return next(r for r in results if r.name == "published_index")

    def _damage_pointer(self, content: bytes) -> None:
        (self.index_root / "current.json").write_bytes(content)

    def _assert_names_repair(self, text: str, *, check_setup: bool = False) -> None:
        option = f' --config "{self.config_path}"' if check_setup else ""
        self.assertIn(_COPY_STEP, text)
        self.assertIn(f"'zotero-pdf-text {_REPAIR}{option}' (defaults: 1500 and 150)", text)
        self.assertNotRegex(text, r"rebuild-index(?! --from-jsonl)")

    def _assert_repaired(self) -> None:
        code, out, err = self._search()
        self.assertEqual(code, 0, err)
        self.assertIn("ATTACH1", out)
        result = self._check()
        self.assertTrue(result.ok, result.detail)

    # GH-323 AC-3, AC-4, AC-8
    def test_invalid_pointer_or_missing_version_names_the_from_jsonl_repair(self):
        for state, content in _POINTER_STATES.items():
            with self.subTest(state=state):
                self._damage_pointer(content)
                cause = "missing or may be incomplete" if state == "missing version" else "pointer is invalid"

                result = self._check()
                self.assertFalse(result.ok)
                self.assertIn(
                    "pointer is invalid, or the version it names is missing or may be incomplete",
                    result.detail,
                )
                self._assert_names_repair(result.detail, check_setup=True)

                code, _, err = self._search()
                self.assertEqual(code, 2)
                self.assertIn(cause, err)
                self._assert_names_repair(err)

                code, _, err = self._rebuild()
                self.assertEqual(code, 2)
                self._assert_names_repair(err)
                self.assertEqual((self.index_root / "current.json").read_bytes(), content)

                # Giving a source without chunk sizes still reads the pointer.
                code, _, err = self._rebuild("--from-jsonl", str(self.version_dir / "index.jsonl"))
                self.assertEqual(code, 2)
                self._assert_names_repair(err)

    # GH-323 AC-7
    def test_named_from_jsonl_repair_restores_search_and_setup_check(self):
        for state, content in _POINTER_STATES.items():
            with self.subTest(state=state):
                current = resolve_reader_db_path(self.db_anchor).parent
                copy = self.root / "copy.jsonl"
                shutil.copyfile(current / "index.jsonl", copy)
                self._damage_pointer(content)
                self.assertEqual(self._search()[0], 2)

                code, _, err = self._rebuild(
                    "--from-jsonl", str(copy), "--chunk-chars", "1500", "--overlap-chars", "150"
                )

                self.assertEqual(code, 0, err)
                self._assert_repaired()

    # GH-323 AC-6
    def test_plain_rebuild_restores_a_missing_database_file(self):
        (self.version_dir / "index.sqlite").unlink()
        self.assertEqual(self._search()[0], 2)

        code, _, err = self._rebuild()

        self.assertEqual(code, 0, err)
        self._assert_repaired()

    # GH-323 AC-1
    def test_legacy_generations_folder_without_database_names_a_plain_rebuild(self):
        legacy = self.index_root / "generations"
        self.version_dir.parent.rename(legacy)
        (legacy / self.version_dir.name / "index.sqlite").unlink()

        self.assertIn("database file of the published index is missing", self._check().detail)

    # GH-323 AC-5
    def test_missing_database_in_an_incomplete_version_names_the_from_jsonl_repair(self):
        (self.version_dir / "index.sqlite").unlink()
        jsonl = self.version_dir / "index.jsonl"
        manifest = self.version_dir / "artifact_manifest.json"
        originals = {jsonl: jsonl.read_bytes(), manifest: manifest.read_bytes()}
        for path, content in ((jsonl, None), (manifest, None), (manifest, b"{"), (manifest, b"\xff")):
            with self.subTest(file=path.name, content=content):
                if content is None:
                    path.unlink()
                else:
                    path.write_bytes(content)

                self._assert_names_repair(self._check().detail, check_setup=True)
                code, _, err = self._search()
                self.assertEqual(code, 2)
                self.assertIn("missing or may be incomplete", err)
                self._assert_names_repair(err)

                path.write_bytes(originals[path])

    # GH-323 AC-9
    def test_plain_rebuild_names_the_unreadable_file_of_a_searchable_version(self):
        jsonl = self.version_dir / "index.jsonl"
        manifest = self.version_dir / "artifact_manifest.json"
        originals = {jsonl: jsonl.read_bytes(), manifest: manifest.read_bytes()}
        for path, content, named in (
            (jsonl, None, "JSONL file is missing"),
            (manifest, None, "no readable artifact_manifest.json"),
            (manifest, b"{", "no readable artifact_manifest.json"),
            (manifest, b"\xff", "no readable artifact_manifest.json"),
        ):
            with self.subTest(file=path.name, content=content):
                if content is None:
                    path.unlink()
                else:
                    path.write_bytes(content)

                code, _, err = self._rebuild()

                self.assertEqual(code, 2)
                self.assertIn(named, err)
                self._assert_names_repair(err)
                self.assertEqual(self._search()[0], 0)
                path.write_bytes(originals[path])

    # GH-323 AC-10
    def test_other_commands_name_the_from_jsonl_repair(self):
        db = str(self.db_anchor)
        config = str(self.config_path)
        commands = (
            ("get-fulltext", "--db", db, "--attachment-key", "ATTACH1"),
            ("index-stats", "--db", db),
            ("update-index", "--config", config, "--manifest", str(self.root / "manifest.csv")),
            ("output-status", "--config", config),
        )
        for state in ("invalid JSON", "missing version"):
            self._damage_pointer(_POINTER_STATES[state])
            for argv in commands:
                with self.subTest(state=state, command=argv[0]):
                    code, _, err = self._cli(*argv)
                    self.assertEqual(code, 2)
                    self._assert_names_repair(err)

    # GH-323 AC-12
    def test_hostile_version_id_is_not_shown(self):
        for value in (
            "<b>a</b> & \\*b*",
            "first line\n# second line",
            "w" * 500,
            "Gr\u00f6\u00dfe \u6570\u636e",
            "$(ls)",
            "../outside/place",
            "",
        ):
            with self.subTest(value=value[:30]):
                self._damage_pointer(json.dumps({"current_generation": value}).encode())
                detail = self._check().detail
                code, _, err = self._search()

                self.assertEqual(code, 2)
                self._assert_names_repair(detail, check_setup=True)
                self._assert_names_repair(err)
                if value:
                    self.assertNotIn(value, detail)
                    self.assertNotIn(value, err)

    # GH-323 AC-13
    def test_unsupported_schema_and_unpublished_messages_are_unchanged(self):
        db_path = resolve_reader_db_path(self.db_anchor)
        con = sqlite3.connect(db_path)
        try:
            con.execute("ALTER TABLE metadata DROP COLUMN source_sha256")
            con.commit()
        finally:
            con.close()
        option = f'--config "{self.config_path}"'

        self.assertEqual(
            self._check().detail,
            f"generation {self.version_dir.name} uses an unsupported index schema; upgrade it with "
            f"'zotero-pdf-text rebuild-index {option}'",
        )
        code, _, err = self._search()
        self.assertEqual(code, 2)
        self.assertEqual(
            err,
            f"{db_path} is not a supported full-text index (missing: source_sha256). It may predate "
            "the current index schema or be a different SQLite file entirely. Rebuild it with "
            "'zotero-pdf-text rebuild-index'.\n",
        )

        (self.index_root / "current.json").unlink()

        self.assertEqual(
            self._check().detail,
            "no published index generation yet; convert and publish one with "
            f"'zotero-pdf-text convert-new {option}'",
        )
        code, _, err = self._search()
        self.assertEqual(code, 2)
        self.assertEqual(
            err,
            f"No managed index generation is published under {self.index_root} (no current.json). "
            "Publish one with 'zotero-pdf-text rebuild-index'.\n",
        )


if __name__ == "__main__":
    unittest.main()
