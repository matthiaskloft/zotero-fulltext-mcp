import io
import json
import os
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from zotero_pdf_text.cli import main

EXE_NAME = "zotero-fulltext-mcp.exe" if os.name == "nt" else "zotero-fulltext-mcp"


class InstallMcpPathTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # resolve(): on macOS the temp dir is under /var, a symlink that os.getcwd() reports resolved.
        self.root = Path(tmp.name).resolve()
        (self.root / "config.json").write_text(
            json.dumps(
                {
                    "zotero_root": str(self.root),
                    "zotero_data_directory": str(self.root),
                    "linked_attachments": str(self.root),
                    "output_root": "converted_text",
                }
            ),
            encoding="utf-8",
        )
        self.codex_config = self.root / "codex.toml"
        cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, cwd)

    def _run(self, *args: str, executable: str | None = None) -> str:
        stdout = io.StringIO()
        with patch("sys.executable", executable or str(self.root / "Scripts" / "python.exe")), redirect_stdout(
            stdout
        ), redirect_stderr(io.StringIO()):
            exit_code = main(["install-mcp", "--codex-config", str(self.codex_config), *args])
        self.assertEqual(exit_code, 0)
        return stdout.getvalue()

    def _codex_servers(self, output: str) -> dict:
        lines = output.splitlines()
        start = next(i for i, line in enumerate(lines) if line.startswith("[mcp_servers."))
        end = next(i for i in range(start, len(lines)) if not lines[i].strip())
        return tomllib.loads("\n".join(lines[start:end]))["mcp_servers"]

    def _interpreter(self, *folders: str) -> Path:
        tail = ("Scripts", "python.exe") if os.name == "nt" else ("bin", "python")
        return self.root.joinpath(*folders, *tail)

    def _refused(self, executable: Path, *args: str) -> str:
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("sys.executable", str(executable)), redirect_stdout(stdout), redirect_stderr(stderr):
            exit_code = main(["install-mcp", "--codex-config", str(self.codex_config), *args])
        self.assertEqual(exit_code, 2)
        self.assertEqual(stdout.getvalue(), "")
        return stderr.getvalue()

    # GH-294 AC-1, AC-2, AC-4
    def test_uvx_environment_is_refused_with_the_permanent_install_command(self):
        for folder in ("archive-v0", "environments-v2"):
            with self.subTest(folder=folder):
                errors = self._refused(self._interpreter("cache", folder, "a1b2c3"), "--config", "config.json")

                self.assertIn("temporary uvx environment", errors)
                self.assertIn("uv may delete", errors)
                self.assertIn("Nothing was registered", errors)
                self.assertIn('uv tool install "zotero-fulltext-mcp[mcp]"', errors)
                self.assertIn("'zotero-pdf-text install-mcp' again with the same options", errors)
                self.assertNotIn("Traceback", errors)
                self.assertNotIn(str(self.root), errors)

    # GH-294 AC-3
    def test_refused_apply_starts_no_claude_and_leaves_client_configs_unchanged(self):
        claude_config = self.root / ".claude.json"
        claude_bytes = b'{"mcpServers": {"zotero-fulltext": {"type": "stdio", "command": "old"}}}\r\n'
        codex_bytes = b'[mcp_servers.zotero_fulltext]\r\ncommand = "old"\r\n'
        for folder in ("archive-v0", "environments-v2"):
            with self.subTest(folder=folder):
                claude_config.write_bytes(claude_bytes)
                self.codex_config.write_bytes(codex_bytes)
                with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.root)}), patch(
                    "zotero_pdf_text.cli.shutil.which", return_value="claude"
                ), patch("zotero_pdf_text.cli.subprocess.run") as run:
                    self._refused(self._interpreter("cache", folder, "a1b2c3"), "--config", "config.json", "--apply")

                run.assert_not_called()
                self.assertEqual(claude_config.read_bytes(), claude_bytes)
                self.assertEqual(self.codex_config.read_bytes(), codex_bytes)

    # GH-294 AC-4
    def test_uvx_refusal_comes_before_the_missing_config_message(self):
        errors = self._refused(self._interpreter("cache", "archive-v0", "a1b2c3"), "--config", "missing.json")

        self.assertIn("temporary uvx environment", errors)
        self.assertNotIn("No project config", errors)

    # GH-294 AC-5
    def test_lasting_environments_register_the_server_next_to_the_interpreter(self):
        environments = {
            "virtual environment": ("venvs", "zotero_fulltext_mcp"),
            "uv tool": ("data", "uv", "tools", "zotero-fulltext-mcp"),
            "pipx": ("data", "pipx", "venvs", "zotero-fulltext-mcp"),
        }
        for name, folders in environments.items():
            with self.subTest(name):
                executable = self._interpreter(*folders)

                output = self._run("--config", "config.json", executable=str(executable))

                command = self._codex_servers(output)["zotero_fulltext"]["command"]
                self.assertEqual(command, str(executable.parent / EXE_NAME))

    # GH-294 AC-6
    def test_folder_names_resembling_the_uv_cache_are_not_refused(self):
        for folder in ("my-archive-v0", "archive-vault", "archive-v0-old"):
            with self.subTest(folder=folder):
                self._run("--config", "config.json", executable=str(self._interpreter(folder, "venv")))

    # GH-294 AC-5
    def test_config_and_db_below_a_cache_like_folder_are_not_refused(self):
        folder = self.root / "archive-v1"
        folder.mkdir()
        (folder / "config.json").write_bytes((self.root / "config.json").read_bytes())

        self._run("--config", str(folder / "config.json"), "--db", str(folder / "index.sqlite"))

    def test_relative_config_db_and_output_root_are_registered_absolute(self):
        output = self._run("--config", "config.json", "--db", os.path.join("idx", "..", "custom.sqlite"))

        args = self._codex_servers(output)["zotero_fulltext"]["args"]
        self.assertEqual(args[args.index("--config") + 1], str(self.root / "config.json"))
        self.assertEqual(args[args.index("--db") + 1], str(self.root / "custom.sqlite"))

    def test_relative_output_root_gives_absolute_default_db(self):
        output = self._run("--config", "config.json")

        args = self._codex_servers(output)["zotero_fulltext"]["args"]
        expected = self.root / "converted_text" / "index" / "zotero_text_index.sqlite"
        self.assertEqual(args[args.index("--db") + 1], str(expected))

    def test_dotted_server_name_is_a_quoted_key_and_found_by_the_drift_check(self):
        output = self._run("--config", "config.json", "--server-name", "zotero.fulltext")
        servers = self._codex_servers(output)
        self.assertIn("zotero.fulltext", servers)
        self.assertNotIn("zotero", servers)

        block_start = output.index("[mcp_servers.")
        block = output[block_start : output.index("\n\n", block_start)] + "\n"
        self.codex_config.write_text(block, encoding="utf-8")
        rerun = self._run("--config", "config.json", "--server-name", "zotero.fulltext")

        self.assertIn("is current", rerun)

    @unittest.skipIf(os.name == "nt", "POSIX venvs symlink bin/python; Windows venvs copy python.exe")
    def test_symlinked_venv_interpreter_keeps_the_venv_scripts_dir(self):
        base_bin = self.root / "base" / "bin"
        venv_bin = self.root / "venv" / "bin"
        base_bin.mkdir(parents=True)
        venv_bin.mkdir(parents=True)
        (base_bin / "python3").write_text("")
        (venv_bin / "python").symlink_to(base_bin / "python3")

        output = self._run("--config", "config.json", executable=str(venv_bin / "python"))

        self.assertEqual(self._codex_servers(output)["zotero_fulltext"]["command"], str(venv_bin / EXE_NAME))


if __name__ == "__main__":
    unittest.main()
