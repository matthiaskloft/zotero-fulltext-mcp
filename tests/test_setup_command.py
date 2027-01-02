"""``zotero-pdf-text setup``: from a plain Zotero install to a registered server (issue #293).

Every home folder and library is invented; ``claude`` is a fake command on a temporary PATH.
"""

from __future__ import annotations

import json
import os
import shlex
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from test_end_to_end import HAS_MCP, _call_server
from test_stored_pdfs import GROUP, snapshot_tree, write_pdf
from test_zotero_profile import HomeCase, Library

from zotero_pdf_text import artifacts, converter
from zotero_pdf_text.cli import build_parser

FAKE_CLAUDE = """
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
with open(os.environ["FAKE_CLAUDE_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(args) + "\\n")
if os.environ.get("FAKE_CLAUDE_FAIL"):
    sys.exit(1)
if args[:4] != ["mcp", "add", "--scope", "user"] or args[6] != "--":
    sys.exit(2)
path = Path(os.environ["CLAUDE_CONFIG_DIR"]) / ".claude.json"
data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
servers = data.setdefault("mcpServers", {})
if args[4] in servers:
    sys.exit(3)
servers[args[4]] = {"type": "stdio", "command": args[5], "args": args[7:], "env": {}}
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text(json.dumps(data), encoding="utf-8")
"""


class SetupCase(HomeCase):
    def setUp(self):
        super().setUp()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        script = self.root / "fake_claude.py"
        script.write_text(FAKE_CLAUDE, encoding="utf-8")
        if os.name == "nt":
            (self.bin / "claude.cmd").write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
        else:
            claude = self.bin / "claude"
            claude.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
            claude.chmod(0o755)
        self.log = self.root / "claude.log"
        self.claude_config = self.root / "claude" / ".claude.json"
        for patcher in (
            patch.dict("os.environ", {"PATH": str(self.bin), "FAKE_CLAUDE_LOG": str(self.log)}),
            patch("zotero_pdf_text.cli._in_temporary_uvx_environment", return_value=False),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.data = self.home / "Zotero"

    def library(self, *keys: str) -> Library:
        library = Library(self.data)
        for key in keys:
            library.add_stored(key)
        return library

    def setup_cli(self, *args: str, expect: int = 0) -> str:
        code, output = self.run_cli("setup", *args)
        self.assertEqual(code, expect, output)
        self.assertNotIn("Traceback", output)
        return output

    def claude_calls(self) -> list[list[str]]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def entry(self) -> dict:
        return json.loads(self.claude_config.read_text(encoding="utf-8"))["mcpServers"]["zotero-fulltext"]

    def register(self, entry: dict) -> bytes:
        self.claude_config.parent.mkdir(exist_ok=True)
        self.claude_config.write_text(json.dumps({"mcpServers": {"zotero-fulltext": entry}}), encoding="utf-8")
        return self.claude_config.read_bytes()

    def indexed(self, workspace: Path | None = None) -> set[str]:
        index = (workspace or self.workspace) / "converted_text" / "index"
        jsonl = artifacts.current_generation_jsonl(index)
        if jsonl is None:
            return set()
        lines = jsonl.read_text(encoding="utf-8").splitlines()
        return {json.loads(line)["zotero_attachment_key"] for line in lines}


class SetupRegistrationTests(SetupCase):
    # GH-293 AC-9
    def test_setup_without_options_writes_the_default_workspace_and_registers_once(self):
        self.library("STORED01")

        output = self.setup_cli()

        written = self.written()
        self.assertEqual(written["zotero_root"], str(self.home / "ZoteroFullText"))
        self.assertEqual(written["output_root"], str(self.home / "ZoteroFullText" / "converted_text"))
        self.assertEqual(len(self.claude_calls()), 1, output)
        servers = json.loads(self.claude_config.read_text(encoding="utf-8"))["mcpServers"]
        self.assertEqual(list(servers), ["zotero-fulltext"])
        db = self.workspace / "converted_text" / "index" / "zotero_text_index.sqlite"
        self.assertEqual(
            self.entry()["args"], ["--db", str(db), "--config", str(self.workspace / "config.json")]
        )
        self.assertEqual(self.indexed(), {"STORED01"})

    # GH-293 AC-10
    @unittest.skipUnless(HAS_MCP, "requires the optional MCP extra")
    def test_registered_server_finds_the_stored_paper(self):
        self.library("STORED01")
        self.setup_cli()
        entry = self.entry()

        _, (result,) = _call_server([entry["command"], *entry["args"]], [("search_fulltext", {"query": "Invented"})])

        self.assertFalse(result.is_error, result.content[0].text)
        self.assertEqual([hit["attachment_key"] for hit in result.structured_content["results"]], ["STORED01"])

    # GH-293 AC-11
    def test_second_setup_converts_only_the_added_pdf(self):
        library = self.library("STORED01")
        self.setup_cli()
        library.add_stored("SECOND02")

        output = self.setup_cli()

        self.assertIn("New items to convert: 1\n", output)
        self.assertEqual(self.indexed(), {"STORED01", "SECOND02"})
        self.assertIn("PDFs indexed: 2\n", output)

    # GH-293 AC-12
    def test_setup_leaves_a_matching_registration_with_extra_flags_alone(self):
        self.library("STORED01")
        self.setup_cli()
        entry = self.entry()
        entry["args"] += ["--enable-bibtex"]
        entry["env"] = {"INVENTED_TOKEN": "not-a-secret"}
        before = self.register(entry)
        self.log.unlink()

        output = self.setup_cli()

        self.assertEqual(self.claude_calls(), [])
        self.assertEqual(self.claude_config.read_bytes(), before)
        self.assertIn("already points at this index", output)

    # GH-293 AC-13
    def test_setup_shows_each_difference_and_leaves_the_registration_alone(self):
        self.library("STORED01")
        before = self.register(
            {
                "type": "stdio",
                "command": "/elsewhere/zotero-fulltext-mcp",
                "args": ["--db", "/elsewhere/index.sqlite", "--enable-bibtex"],
                "env": {"INVENTED_TOKEN": "hidden-environment-value"},
            }
        )

        output = self.setup_cli()

        config = self.workspace / "config.json"
        db = self.workspace / "converted_text" / "index" / "zotero_text_index.sqlite"
        self.assertEqual(self.claude_calls(), [])
        self.assertEqual(self.claude_config.read_bytes(), before)
        self.assertIn("command\n    registered: /elsewhere/zotero-fulltext-mcp\n", output)
        self.assertIn(f"--db\n    registered: /elsewhere/index.sqlite\n    expected:   {db}\n", output)
        self.assertIn(f"--config\n    registered: (missing)\n    expected:   {config}\n", output)
        (command,) = [line for line in output.splitlines() if "zotero-pdf-text install-mcp" in line]
        self.assertTrue(command.endswith("--apply"), command)
        self.assertIn("flags such as --enable-bibtex again", output)
        self.assertNotIn("hidden-environment-value", output)

    def test_setup_treats_a_non_stdio_registration_as_different(self):
        self.library("STORED01")
        before = self.register({"type": "http", "url": "http://invented.invalid/hidden"})

        output = self.setup_cli()

        self.assertIn("registered: http\n    expected:   stdio", output)
        self.assertNotIn("invented.invalid", output)
        self.assertEqual(self.claude_config.read_bytes(), before)

    # GH-293 AC-18
    def test_setup_without_claude_prints_what_install_mcp_prints(self):
        self.library("STORED01")
        with patch.dict("os.environ", {"PATH": str(self.root / "empty")}):
            output = self.setup_cli()
            code, installed = self.run_cli("install-mcp", "--config", str(self.workspace / "config.json"))

        self.assertEqual(code, 0, installed)
        block = installed[installed.index("# Claude Code registration:"):]
        claude, codex = block.split("\n\n")[0], block[block.index("# Codex registration --"):]
        self.assertIn(claude + "\n", output)
        self.assertIn(codex, output)
        self.assertFalse(self.claude_config.exists())

    # GH-293 AC-19
    def test_setup_with_no_register_only_prints(self):
        self.library("STORED01")
        claude_before = self.register({"command": "/elsewhere/server"})
        codex = self.root / "codex" / "config.toml"
        codex.parent.mkdir()
        codex.write_text('[mcp_servers.other]\ncommand = "x"\n', encoding="utf-8")
        codex_before = codex.read_bytes()

        output = self.setup_cli("--no-register")
        _, installed = self.run_cli("install-mcp", "--config", str(self.workspace / "config.json"))

        self.assertEqual(self.claude_calls(), [])
        self.assertEqual(self.claude_config.read_bytes(), claude_before)
        self.assertEqual(codex.read_bytes(), codex_before)
        claude = installed[installed.index("# Claude Code registration:"):].split("\n\n")[0]
        self.assertIn(claude + "\n", output)
        self.assertIn(installed[installed.index("# Codex registration --"):], output)


class SetupRefusalTests(SetupCase):
    # GH-293 AC-14
    def test_setup_refuses_a_temporary_environment_or_a_missing_mcp_extra_before_writing(self):
        self.library("STORED01")
        patches = {
            "uvx": lambda: patch("zotero_pdf_text.cli._in_temporary_uvx_environment", return_value=True),
            "no mcp": lambda: patch("importlib.util.find_spec", return_value=None),
        }
        for name, patcher in patches.items():
            for options in ((), ("--no-register",)):
                with self.subTest(name, options=options), patcher():
                    output = self.setup_cli(*options, expect=2)

                    self.assertIn('uv tool install "zotero-fulltext-mcp[mcp]"', output)
                    self.assertFalse(self.workspace.exists())

    # GH-293 AC-15
    def test_setup_names_the_failed_step_and_stops_before_registration(self):
        library = self.library("STORED01")
        config = self.workspace / "config.json"
        output_root = self.workspace / "converted_text"
        resume = "zotero-pdf-text setup --workspace"

        with self.subTest("config"):
            with patch("zotero_pdf_text.cli.write_new_config", side_effect=PermissionError("denied")):
                output = self.setup_cli(expect=2)
            self.assertIn("setup failed at step: config\n", output)
            self.assertIn("denied", output)
            self.assertIn(resume, output)
            self.assertFalse(output_root.exists())

        with self.subTest("check"):
            self.workspace.mkdir()
            config.write_text(
                json.dumps(
                    {"zotero_root": str(self.workspace), "zotero_data_directory": str(self.root / "gone"),
                     "output_root": str(output_root)}
                ),
                encoding="utf-8",
            )
            output = self.setup_cli(expect=2)
            self.assertIn("setup failed at step: check\n", output)
            self.assertIn("zotero_data_directory", output)
            self.assertIn(resume, output)
            self.assertFalse(output_root.exists())
            config.unlink()

        with self.subTest("conversion"):
            output_root.mkdir()
            lock = output_root / ".pipeline.lock"
            lock.write_text(json.dumps({"hostname": "elsewhere", "command": "convert-new"}), encoding="utf-8")
            output = self.setup_cli(expect=2)
            self.assertIn("setup failed at step: conversion\n", output)
            self.assertIn("is held by host 'elsewhere'", output)
            self.assertIn(resume, output)
            self.assertNotIn("PDFs indexed", output)
            lock.unlink()

        self.assertEqual(self.claude_calls(), [])
        self.assertFalse(self.claude_config.exists())

        with self.subTest("unreadable Claude config"):
            self.claude_config.parent.mkdir()
            self.claude_config.write_bytes(b"{broken")
            output = self.setup_cli(expect=2)
            self.assertIn("setup failed at step: registration\n", output)
            self.assertIn(resume, output)
            self.assertEqual(self.claude_config.read_bytes(), b"{broken")
            self.assertEqual(self.claude_calls(), [])
            self.claude_config.unlink()

        with self.subTest("claude mcp add"):
            with patch.dict("os.environ", {"FAKE_CLAUDE_FAIL": "1"}):
                output = self.setup_cli(expect=2)
            self.assertIn("setup failed at step: registration\n", output)
            self.assertIn("claude mcp add failed (exit code 1)", output)
            self.assertIn("claude mcp add --scope user zotero-fulltext", output)
            self.assertIn(resume, output)
            self.assertFalse(self.claude_config.exists())
            self.assertEqual(self.indexed(), {library.attachments[0].key})


class SetupSummaryTests(SetupCase):
    def assert_nothing_indexed(self, output: str, *reasons: str) -> None:
        self.assertIn("No PDF could be indexed", output)
        for reason in reasons:
            self.assertIn(f"  {reason}\n", output)
        (report,) = [line for line in output.splitlines() if line.startswith("Full report: ")]
        self.assertTrue(Path(report.removeprefix("Full report: ")).is_file())
        self.assertEqual(self.claude_calls(), [])
        self.assertFalse(self.claude_config.exists())

    # GH-293 AC-16
    def test_setup_exits_1_without_registering_for_a_library_without_pdfs(self):
        self.library()

        output = self.setup_cli(expect=1)

        self.assert_nothing_indexed(output)
        self.assertIn("Zotero lists no PDF attachment", output)

    # GH-293 AC-16
    def test_setup_exits_1_when_every_pdf_is_unconfirmed(self):
        library = self.library()
        library.add_stored("WRONG001", text="An unrelated leaflet.\ndoi:10.1000/unrelated")

        self.assert_nothing_indexed(self.setup_cli(expect=1), "identity not confirmed: 1")

    # GH-293 AC-16
    def test_setup_exits_1_when_every_conversion_fails(self):
        self.library("STORED01", "STORED02")

        def fail(row, *args, **kwargs):
            return converter._result(row, Path(), "error", "invented failure"), None

        with patch("zotero_pdf_text.converter._convert_row", side_effect=fail):
            output = self.setup_cli(expect=1)

        self.assert_nothing_indexed(output, "conversion failed: 2")
        (report,) = [line for line in output.splitlines() if line.startswith("Conversion report: ")]
        self.assertTrue(Path(report.removeprefix("Conversion report: ")).is_file())

    # GH-293 AC-17
    def test_setup_summary_counts_each_pdf_once_without_naming_papers(self):
        linked = self.root / "linked"
        linked.mkdir()
        self.profile({"baseAttachmentPath": str(linked)})
        library = self.library("STORED01")
        library.linked = linked
        library.add_linked("LINKED01", "linked.pdf")
        library.add_stored("WRONG001", text="An unrelated leaflet.\ndoi:10.1000/unrelated")
        library.add_stored("GONE0001", on_disk=False)
        library.add("NOLINK01", "attachments:not-there.pdf")
        library.add_stored("EMPTY001", on_disk=False)
        library.stored_file("EMPTY001").parent.mkdir(parents=True)
        library.stored_file("EMPTY001").write_bytes(b"")
        library.add_stored("GROUP001", library=GROUP)
        write_pdf(linked / "stray file.pdf", "Nothing Zotero knows about.")
        (linked / "stray empty.pdf").write_bytes(b"")

        output = self.setup_cli()

        summary = output[output.index("PDFs indexed:"):output.index("# Codex registration")]
        self.assertTrue(
            summary.startswith(
                "PDFs indexed: 2\n"
                "Left out:\n"
                "  identity not confirmed: 1\n"
                "  no matching Zotero item: 1\n"
                "  file missing or its link unusable: 2\n"
                "  damaged or empty file: 2\n"
                "  group library: 1\n"
                "Full report: "
            ),
            summary,
        )
        self.assertTrue(Path(summary.split("Full report: ")[1].splitlines()[0]).is_file())
        for name in ("Synthetic Study", "linked.pdf", "paper.pdf", "stray", "not-there"):
            self.assertNotIn(name, summary)

    def test_indexed_record_whose_file_is_gone_counts_as_indexed_only(self):
        library = self.library("STORED01")
        self.setup_cli()
        library.stored_file("STORED01").unlink()

        output = self.setup_cli()

        self.assertIn("PDFs indexed: 1\n", output)
        self.assertNotIn("Left out:", output)


class SetupOutputTests(SetupCase):
    # GH-293 AC-20
    def test_every_printed_command_parses_and_names_the_config_or_workspace(self):
        self.data = self.root / "Zotero data"
        self.workspace = self.root / "work space"
        self.library("STORED01")
        options = ("--workspace", str(self.workspace), "--zotero-data-dir", str(self.data))
        outputs = [self.run_cli("init", "--workspace", str(self.workspace))[1]]
        outputs.append(self.run_cli("init", *options)[1])
        legacy = self.workspace / "converted_text" / "index" / "zotero_text_index.jsonl"
        legacy.parent.mkdir(parents=True)
        legacy.write_text("", encoding="utf-8")
        outputs.append(self.setup_cli(*options, "--no-register", expect=2))
        legacy.unlink()
        self.register({"command": "/elsewhere/server"})
        outputs.append(self.setup_cli(*options))

        commands = []
        for line in "".join(outputs).splitlines():
            start = line.find("zotero-pdf-text ")
            if start >= 0:
                commands.append(shlex.split(line[start:].split("'")[0]))

        self.assertEqual(
            {command[1] for command in commands}, {"init", "setup", "check-setup", "rebuild-index", "install-mcp"}
        )
        for command in commands:
            args = build_parser().parse_args(command[1:])
            if args.command in {"init", "setup"}:
                self.assertEqual(args.workspace, self.workspace, command)
            else:
                self.assertEqual(args.config, self.workspace / "config.json", command)

    # GH-293 AC-20
    def test_index_repair_commands_printed_by_setup_parse_and_name_the_config(self):
        self.workspace = self.root / "work space"
        self.library("STORED01")
        options = ("--workspace", str(self.workspace), "--zotero-data-dir", str(self.data), "--no-register")
        self.setup_cli(*options)
        pointer = self.workspace / "converted_text" / "index" / "current.json"
        damaged = {
            "damaged pointer": "{broken",
            "missing version folder": json.dumps({"current_generation": "20000101T000000Z-00000000"}),
        }
        for name, content in damaged.items():
            with self.subTest(name):
                pointer.write_text(content, encoding="utf-8")

                output = self.setup_cli(*options, expect=2)

                self.assertIn("setup failed at step: conversion\n", output)
                (line,) = [line for line in output.splitlines() if "zotero-pdf-text rebuild-index" in line]
                command = shlex.split(line[line.index("zotero-pdf-text rebuild-index"):].split("'")[0])
                args = build_parser().parse_args(command[1:])
                self.assertEqual(args.config, self.workspace / "config.json")

    # GH-293 AC-23
    def test_init_and_setup_leave_zotero_folders_untouched(self):
        self.data = self.root / "data"
        self.library("STORED01").add_stored("GONE0001", on_disk=False)
        self.profile(self.custom(self.data))
        before = (snapshot_tree(self.profile_root), snapshot_tree(self.data))

        self.assertEqual(self.run_cli("init")[0], 0)
        self.setup_cli()

        self.assertEqual((snapshot_tree(self.profile_root), snapshot_tree(self.data)), before)


if __name__ == "__main__":
    unittest.main()
