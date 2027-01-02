"""Reading Zotero's profile files, and the ``init`` command built on it (issue #293).

Every home folder, profile and library here is invented and built in a temporary folder.
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from test_stored_pdfs import StoredLibrary, snapshot_tree

from zotero_pdf_text.cli import main
from zotero_pdf_text.install_health import InstallVersionStatus
from zotero_pdf_text.zotero_profile import detect_zotero, write_new_config


class Library(StoredLibrary):
    """A Zotero data folder at a chosen place, without a config."""

    def __init__(self, data: Path):
        data.mkdir(parents=True, exist_ok=True)
        self.data = data
        self.linked = data.parent / "linked"
        self.attachments = []
        self._write_db()


class HomeCase(unittest.TestCase):
    """An invented home folder; no test sees the developer's profile or client configs."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.appdata = self.root / "appdata"
        environment = patch.dict(
            "os.environ",
            {
                "HOME": str(self.home),
                "USERPROFILE": str(self.home),
                "APPDATA": str(self.appdata),
                "CLAUDE_CONFIG_DIR": str(self.root / "claude"),
                "CODEX_HOME": str(self.root / "codex"),
            },
        )
        environment.start()
        self.addCleanup(environment.stop)
        self.workspace = self.home / "ZoteroFullText"
        self.profile_root = self.home / ".zotero" / "zotero"

    def profile(self, *prefs: dict, root: Path | None = None, extra: str = "") -> None:
        """Write ``profiles.ini`` and one profile per dict of preferences."""
        root = root or self.profile_root
        sections = []
        for number, values in enumerate(prefs):
            folder = root / "Profiles" / f"p{number}.default"
            folder.mkdir(parents=True, exist_ok=True)
            lines = ["// Mozilla User Preferences", 'user_pref("app.update.enabled", false);', extra]
            lines += [
                f'user_pref("extensions.zotero.{name}", {json.dumps(value, ensure_ascii=False)});'
                for name, value in values.items()
            ]
            (folder / "prefs.js").write_text("\n".join(lines) + "\n", encoding="utf-8")
            sections.append(f"[Profile{number}]\nName=p{number}\nIsRelative=1\nPath=Profiles/p{number}.default\n")
        root.mkdir(parents=True, exist_ok=True)
        (root / "profiles.ini").write_text("[General]\nStartWithLastProfile=1\n\n" + "\n".join(sections), encoding="utf-8")

    def custom(self, data: Path, **more) -> dict:
        return {"useDataDir": True, "dataDir": str(data), **more}

    def run_cli(self, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out), patch(
            "zotero_pdf_text.cli.install_version_status", return_value=InstallVersionStatus("0.0.0", editable=False)
        ), patch("zotero_pdf_text.cli.running_server_count", return_value=None):
            code = main(list(args))
        return code, out.getvalue()

    def written(self, workspace: Path | None = None) -> dict:
        return json.loads(((workspace or self.workspace) / "config.json").read_text(encoding="utf-8"))


class InitDetectionTests(HomeCase):
    # GH-293 AC-1
    def test_init_uses_the_custom_data_directory_from_each_systems_profile_folder(self):
        roots = {
            "windows": self.appdata / "Zotero" / "Zotero",
            "macos": self.home / "Library" / "Application Support" / "Zotero",
            "linux": self.home / ".zotero" / "zotero",
        }
        for system, profile_root in roots.items():
            with self.subTest(system):
                data = Library(self.root / f"{system} data 'Größe'").data
                Library(self.home / "Zotero")
                self.profile(self.custom(data), root=profile_root)
                workspace = self.root / f"workspace-{system}"

                code, output = self.run_cli("init", "--workspace", str(workspace))

                self.assertEqual(code, 0, output)
                self.assertEqual(self.written(workspace)["zotero_data_directory"], str(data))
                (profile_root / "profiles.ini").unlink()

    # GH-293 AC-2
    def test_init_uses_the_home_zotero_folder_unless_a_custom_directory_is_switched_on(self):
        default = Library(self.home / "Zotero").data
        other = Library(self.root / "other").data
        cases = {
            "no profile": None,
            "useDataDir missing": {"dataDir": str(other)},
            "useDataDir false": {"useDataDir": False, "dataDir": str(other)},
        }
        for number, (name, prefs) in enumerate(cases.items()):
            with self.subTest(name):
                if prefs is not None:
                    self.profile(prefs)
                workspace = self.root / f"workspace{number}"

                code, output = self.run_cli("init", "--workspace", str(workspace))

                self.assertEqual(code, 0, output)
                self.assertEqual(self.written(workspace)["zotero_data_directory"], str(default))

    # GH-293 AC-3
    def test_init_writes_nothing_and_lists_the_folders_when_several_data_directories_are_found(self):
        first = Library(self.root / "first data").data
        second = Library(self.root / "second data").data
        self.profile(self.custom(first), self.custom(second))

        code, output = self.run_cli("init")

        self.assertEqual(code, 2, output)
        self.assertFalse(self.workspace.exists())
        for data in (first, second):
            self.assertIn(f"{data}: holds zotero.sqlite", output)
            self.assertIn(f'--zotero-data-dir "{data}"', output)

    # GH-293 AC-3
    def test_init_does_not_fall_back_to_home_zotero_for_an_unusable_custom_directory(self):
        Library(self.home / "Zotero")
        missing = self.root / "disconnected drive"
        self.profile(self.custom(missing))

        code, output = self.run_cli("init")

        self.assertEqual(code, 2, output)
        self.assertFalse(self.workspace.exists())
        self.assertIn(f"{missing}: no zotero.sqlite", output)
        self.assertNotIn(f"{self.home / 'Zotero'}: ", output)
        self.assertIn("--zotero-data-dir", output)

    # GH-293 AC-2
    def test_init_names_an_unusable_custom_directory_when_another_profile_gives_one(self):
        default = Library(self.home / "Zotero").data
        missing = self.root / "disconnected drive"
        self.profile(self.custom(missing), {})

        code, output = self.run_cli("init")

        self.assertEqual(code, 0, output)
        self.assertEqual(self.written()["zotero_data_directory"], str(default))
        self.assertIn(f"Warning: a Zotero profile names {missing}", output)
        self.assertIn("holds no zotero.sqlite", output)

    # GH-293 AC-3
    def test_init_writes_nothing_when_there_is_no_data_directory(self):
        code, output = self.run_cli("init")

        self.assertEqual(code, 2, output)
        self.assertEqual(list(self.home.iterdir()), [])
        self.assertIn(f"{self.home / 'Zotero'}: no zotero.sqlite", output)
        self.assertIn("zotero-pdf-text init --workspace", output)
        self.assertIn("--zotero-data-dir", output)

    def test_one_folder_written_differently_counts_once_and_relative_profiles_are_resolved(self):
        data = Library(self.root / "data").data
        elsewhere = self.root / "absolute profile"
        elsewhere.mkdir()
        self.profile(self.custom(data))
        (elsewhere / "prefs.js").write_text(
            f'user_pref("extensions.zotero.useDataDir", true);\n'
            f'user_pref("extensions.zotero.dataDir", {json.dumps(str(data / ".." / "data") + os.sep)});\n',
            encoding="utf-8",
        )
        with (self.profile_root / "profiles.ini").open("a", encoding="utf-8") as ini:
            ini.write(f"\n[Profile1]\nName=other\nIsRelative=0\nPath={elsewhere}\n")

        detection = detect_zotero()

        self.assertEqual(len(detection.profiles), 2)
        self.assertEqual(detection.data_directories, (data,))
        self.assertEqual(detection.problems, ())

    def test_preference_paths_keep_escaped_and_non_ascii_characters(self):
        data = Library(self.root / 'quote " and Größe 研究').data if os.name != "nt" else Library(self.root / "Größe").data
        self.profile(
            self.custom(data),
            extra='// user_pref("extensions.zotero.dataDir", "/commented/out");',
        )

        self.assertEqual(detect_zotero().data_directories, (data,))

    def test_unreadable_or_malformed_profile_files_are_reported_without_a_traceback(self):
        Library(self.home / "Zotero")
        self.profile({})
        prefs = self.profile_root / "Profiles" / "p0.default" / "prefs.js"
        broken = {
            "prefs.js encoding": (prefs, b"\xff\xfe\x00broken"),
            "prefs.js value": (prefs, b'user_pref("extensions.zotero.useDataDir", tr'),
            "profiles.ini": (self.profile_root / "profiles.ini", b"no section header"),
        }
        for name, (path, content) in broken.items():
            with self.subTest(name):
                original = path.read_bytes()
                path.write_bytes(content)

                code, output = self.run_cli("init")

                self.assertEqual(code, 2, output)
                self.assertIn(f"Warning: {path}", output)
                self.assertFalse(self.workspace.exists())
                path.write_bytes(original)


class InitConfigTests(HomeCase):
    # GH-293 AC-4
    def test_init_config_in_a_named_workspace_passes_check_setup(self):
        data = Library(self.root / "Zotero & Größe data").data
        workspace = self.root / "work space & Größe"

        code, output = self.run_cli("init", "--workspace", str(workspace), "--zotero-data-dir", str(data))
        self.assertEqual(code, 0, output)
        check_code, check_output = self.run_cli("check-setup", "--config", str(workspace / "config.json"))

        self.assertEqual(check_code, 0, check_output)
        self.assertNotIn("[FAIL]", check_output)
        self.assertEqual(
            self.written(workspace),
            {
                "zotero_root": str(workspace),
                "zotero_data_directory": str(data),
                "output_root": str(workspace / "converted_text"),
            },
        )
        self.assertFalse(self.workspace.exists())
        self.assertEqual(list(workspace.iterdir()), [workspace / "config.json"])

    # GH-293 AC-5
    def test_init_writes_the_linked_folder_only_when_zotero_names_an_existing_one(self):
        data = Library(self.home / "Zotero").data
        linked = self.root / "linked pdfs"
        linked.mkdir()
        cases = {
            "existing": ({"baseAttachmentPath": str(linked)}, str(linked)),
            "missing": ({"baseAttachmentPath": str(self.root / "gone")}, None),
            "unset": ({}, None),
        }
        for number, (name, (prefs, expected)) in enumerate(cases.items()):
            with self.subTest(name):
                self.profile(prefs)
                workspace = self.root / f"workspace{number}"

                code, output = self.run_cli("init", "--workspace", str(workspace), "--zotero-data-dir", str(data))

                self.assertEqual(code, 0, output)
                self.assertEqual(self.written(workspace).get("linked_attachments"), expected)
                self.assertEqual("linked_attachments" in self.written(workspace), expected is not None)

    def test_init_leaves_the_linked_folder_out_when_profiles_disagree_or_none_uses_the_directory(self):
        data = Library(self.home / "Zotero").data
        folders = [self.root / "one", self.root / "two"]
        for folder in folders:
            folder.mkdir()
        self.profile(*[{"baseAttachmentPath": str(folder)} for folder in folders])
        code, output = self.run_cli("init")
        self.assertEqual(code, 0, output)
        self.assertNotIn("linked_attachments", self.written())
        self.assertIn("name different linked attachment folders", output)

        unused = Library(self.root / "unused").data
        workspace = self.root / "second"
        code, output = self.run_cli("init", "--workspace", str(workspace), "--zotero-data-dir", str(unused))
        self.assertEqual(code, 0, output)
        self.assertNotIn("linked_attachments", self.written(workspace))
        self.assertIn("no Zotero profile uses this data directory", output)
        self.assertEqual(self.written(workspace)["zotero_data_directory"], str(unused))
        self.assertNotEqual(data, unused)

    def test_init_writes_relative_and_home_paths_as_absolute_paths(self):
        Library(self.home / "data")
        before = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, before)

        code, output = self.run_cli("init", "--workspace", "relative space", "--zotero-data-dir", "~/data")

        self.assertEqual(code, 0, output)
        written = self.written(self.root / "relative space")
        self.assertEqual(written["zotero_data_directory"], str(self.home / "data"))
        self.assertEqual(written["zotero_root"], str(self.root / "relative space"))

    def test_init_rejects_a_named_data_directory_without_a_database(self):
        Library(self.home / "Zotero")

        code, output = self.run_cli("init", "--zotero-data-dir", str(self.root))

        self.assertEqual(code, 2, output)
        self.assertIn("holds no zotero.sqlite", output)
        self.assertFalse(self.workspace.exists())

    # GH-293 AC-6
    def test_init_keeps_a_loadable_config_unchanged_and_names_its_data_directory(self):
        data = Library(self.home / "Zotero").data
        self.assertEqual(self.run_cli("init")[0], 0)
        config = self.workspace / "config.json"
        config.write_bytes(config.read_bytes() + b"\r\n\r\n")
        before = config.read_bytes()
        other = Library(self.root / "other").data

        code, output = self.run_cli("init", "--zotero-data-dir", str(other))

        self.assertEqual(code, 0, output)
        self.assertEqual(config.read_bytes(), before)
        self.assertIn(f"Kept the existing config: {config}", output)
        self.assertIn(f"Zotero data directory: {data}", output)
        self.assertIn(f"--zotero-data-dir names {other}", output)

    # GH-293 AC-7
    def test_init_and_setup_leave_a_config_that_does_not_load_unchanged(self):
        self.workspace.mkdir()
        config = self.workspace / "config.json"
        for content in (b"{not json", b"[]", b'{"zotero_root": 1}', b"\xff"):
            for command in ("init", "setup"):
                with self.subTest(command=command, content=content):
                    config.write_bytes(content)

                    with patch("zotero_pdf_text.cli._in_temporary_uvx_environment", return_value=False), patch(
                        "importlib.util.find_spec", return_value=object()
                    ):
                        code, output = self.run_cli(command)

                    self.assertEqual(code, 2, output)
                    self.assertEqual(config.read_bytes(), content)
                    self.assertIn(str(config), output)
                    self.assertIn("does not load", output)
                    self.assertNotIn("Traceback", output)

    # GH-293 AC-8
    def test_init_and_setup_refuse_a_workspace_inside_the_data_directory(self):
        data = Library(self.home / "Zotero").data
        before = snapshot_tree(data)
        for command in ("init", "setup"):
            for workspace in (data, data / "deeper" / "workspace"):
                with self.subTest(command=command, workspace=workspace):
                    with patch("zotero_pdf_text.cli._in_temporary_uvx_environment", return_value=False), patch(
                        "importlib.util.find_spec", return_value=object()
                    ):
                        code, output = self.run_cli(command, "--workspace", str(workspace))

                    self.assertEqual(code, 2, output)
                    self.assertIn("inside the Zotero data directory", output)
                    self.assertEqual(snapshot_tree(data), before)

    # GH-293 AC-8, AC-15
    def test_refused_workspace_keeps_no_register_in_the_command_to_continue(self):
        data = Library(self.home / "Zotero").data

        with patch("zotero_pdf_text.cli._in_temporary_uvx_environment", return_value=False), patch(
            "importlib.util.find_spec", return_value=object()
        ):
            code, output = self.run_cli("setup", "--workspace", str(data), "--no-register")

        self.assertEqual(code, 2, output)
        (command,) = [line for line in output.splitlines() if "zotero-pdf-text setup" in line]
        self.assertTrue(command.endswith(" --no-register"), command)

    def test_write_new_config_never_replaces_a_file_or_leaves_a_partial_one(self):
        path = self.workspace / "config.json"
        with patch("zotero_pdf_text.zotero_profile.os.link", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                write_new_config(path, {"a": "b"})
        self.assertEqual(list(self.workspace.iterdir()), [])

        path.write_text("kept", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            write_new_config(path, {"a": "b"})
        with patch("zotero_pdf_text.zotero_profile.os.link", side_effect=PermissionError):
            with self.assertRaises(FileExistsError):
                write_new_config(path, {"a": "b"})
        self.assertEqual(path.read_text(encoding="utf-8"), "kept")
        self.assertEqual(list(self.workspace.iterdir()), [path])


if __name__ == "__main__":
    unittest.main()
