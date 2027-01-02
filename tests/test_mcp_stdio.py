from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from test_mcp_server import _build_index, _write_config

# Simulates a dependency that prints diagnostics when an optional tool lazily imports it (the
# PyMuPDF `fitz` deprecation notice): a Python-level print, a binary
# ``sys.stdout.buffer`` write, and a raw fd-1 write.
NOISY_SERVER = textwrap.dedent(
    """
    import os, sys
    from zotero_pdf_text import mcp_contract, mcp_server

    original = mcp_contract.validate_config

    def noisy_validate_config(config):
        print("noise from a lazily imported dependency")
        sys.stdout.flush()
        os.write(1, b"raw fd noise\\n")
        sys.stdout.buffer.write(b"binary buffer noise\\n")
        sys.stdout.buffer.flush()
        return original(config)

    mcp_contract.validate_config = noisy_validate_config
    sys.exit(mcp_server.main(sys.argv[1:]))
    """
)


def _server_env() -> dict[str, str]:
    src = str(Path(__file__).resolve().parents[1] / "src")
    return {**os.environ, "PYTHONPATH": src + os.pathsep + os.environ.get("PYTHONPATH", "")}


@unittest.skipUnless(importlib.util.find_spec("mcp"), "requires the optional MCP extra")
class McpStdioTests(unittest.TestCase):
    def test_lazy_dependency_output_stays_off_the_protocol_stream(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        with tempfile.TemporaryDirectory() as tmp:
            root, sqlite_path, config = _build_index(Path(tmp))
            config_path = root / "config.json"
            _write_config(config_path, config)
            script = root / "noisy_server.py"
            script.write_text(NOISY_SERVER, encoding="utf-8")
            env = _server_env()
            args = [str(script), "--db", str(sqlite_path), "--config", str(config_path), "--enable-retry-timeout"]
            calls = {
                "skip_timeout_extraction": {"attachment_key": "NOSUCHKEY", "reason": "test", "confirm": "skip_timeout"},
                "retry_timeout_extraction": {"attachment_key": "NOSUCHKEY", "confirm": "retry_timeout"},
            }
            params = StdioServerParameters(command=sys.executable, args=args, env=env)
            stderr_path = root / "stderr.log"

            async def run():
                with stderr_path.open("w", encoding="utf-8") as errlog:
                    async with stdio_client(params, errlog=errlog) as (read, write):
                        async with ClientSession(read, write) as session:
                            await session.initialize()
                            return {name: await session.call_tool(name, arguments) for name, arguments in calls.items()}

            # The client logs every stdout line that is not a JSON-RPC message on this logger.
            with self.assertNoLogs("mcp.client.stdio", level="ERROR"):
                results = asyncio.run(asyncio.wait_for(run(), timeout=60))
            stderr = stderr_path.read_text(encoding="utf-8")

        self.assertEqual(set(results), set(calls))
        for name, result in results.items():
            self.assertTrue(result.is_error, name)
            self.assertNotIn(str(root), str(result.content), name)
        self.assertIn("noise from a lazily imported dependency", stderr)
        self.assertIn("raw fd noise", stderr)
        self.assertIn("binary buffer noise", stderr)


REPAIR = "rebuild-index --from-jsonl <copy of index.jsonl> --chunk-chars N --overlap-chars M"
# The states of a damaged index and the code search_fulltext answers in each.
DAMAGED_STATES = {
    "missing_database": "database_unavailable",
    "missing_version": "index_pointer_invalid",
    "malformed_pointer": "index_pointer_invalid",
    "unsupported_schema": "index_schema_unsupported",
    "not_sqlite": "index_schema_unsupported",
}
MISSING_VERSION = "20000101T000000Z-00000000"


def _version_dir(index_root: Path) -> Path:
    pointer = json.loads((index_root / "current.json").read_text(encoding="utf-8"))
    return index_root / "versions" / pointer["current_generation"]


def _break_index(index_root: Path, state: str) -> None:
    pointer_path = index_root / "current.json"
    database = _version_dir(index_root) / "index.sqlite"
    if state == "missing_database":
        database.unlink()
    elif state == "missing_version":
        pointer_path.write_text(json.dumps({"current_generation": MISSING_VERSION}), encoding="utf-8")
    elif state == "malformed_pointer":
        pointer_path.write_text('{"current_generation": ', encoding="utf-8")
    elif state == "not_utf8_pointer":
        pointer_path.write_bytes(b"\xff\xfe\x00pointer")
    elif state == "unsupported_schema":
        database.unlink()
        con = sqlite3.connect(database)
        con.execute("CREATE TABLE unrelated (value TEXT)")
        con.commit()
        con.close()
    elif state == "not_sqlite":
        database.write_bytes(b"this is not a SQLite database " * 100)
    elif state == "query_fails":
        # The schema check reads only table names and columns; a search needs this one.
        con = sqlite3.connect(database)
        con.execute("DROP TABLE chunks_fts_data")
        con.commit()
        con.close()
    else:
        raise AssertionError(state)


def _error_text(result) -> str:
    assert result.is_error, result
    return result.content[0].text


def _message(result, code: str) -> str:
    return _error_text(result).split(f"{code}: ", 1)[1]


def _rebuild(*args: str) -> None:
    completed = subprocess.run(
        [sys.executable, "-m", "zotero_pdf_text", "rebuild-index", *args],
        env=_server_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr


def _serve_once(*args: str) -> subprocess.CompletedProcess[str]:
    """Run the server with a closed stdin, so that it ends after its startup."""
    return subprocess.run(
        [sys.executable, "-m", "zotero_pdf_text.mcp_server", *args],
        env=_server_env(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )


@unittest.skipUnless(importlib.util.find_spec("mcp"), "requires the optional MCP extra")
class DamagedIndexStdioTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "library"
        _, self.db_path, self.config = _build_index(self.root)
        self.index_root = self.db_path.parent

    def _session(self, body, *server_args: str):
        """Run ``body(session)`` against a server subprocess; return its value and the stderr."""
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        args = ["-m", "zotero_pdf_text.mcp_server", *(server_args or ("--db", str(self.db_path)))]
        params = StdioServerParameters(command=sys.executable, args=args, env=_server_env())
        stderr_path = self.root / "stderr.log"

        async def run():
            with stderr_path.open("w", encoding="utf-8") as errlog:
                async with stdio_client(params, errlog=errlog) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        return await body(session)

        # The client logs every stdout line that is not a JSON-RPC message on this logger.
        with self.assertNoLogs("mcp.client.stdio", level="ERROR"):
            value = asyncio.run(asyncio.wait_for(run(), timeout=120))
        return value, stderr_path.read_text(encoding="utf-8")

    @staticmethod
    async def _search(session):
        return await session.call_tool("search_fulltext", {"query": "searchable"})

    def _restore(self, pristine: Path) -> None:
        shutil.rmtree(self.index_root)
        shutil.copytree(pristine, self.index_root)

    def _pointer_values(self) -> list[str]:
        pointer = json.loads((self.index_root / "current.json").read_text(encoding="utf-8"))
        return [value for value in pointer.values() if isinstance(value, str)]

    def _assert_redacted(self, texts: list[str], pointer_values: list[str]) -> None:
        for text in texts:
            # The temporary folder's name is part of every path below it, however it is escaped.
            for private in (self.root.parent.name, MISSING_VERSION, *pointer_values):
                self.assertNotIn(private, text)

    def _startup_line(self, stderr: str) -> dict[str, str]:
        lines = stderr.splitlines()
        self.assertEqual(len(lines), 1, stderr)
        line = json.loads(lines[0])
        self.assertIs(line["ok"], False)
        return line["error"]

    # GH-308 AC-1, AC-2, AC-6, AC-8, AC-9, AC-12, AC-24
    def test_damaged_index_keeps_the_server_connected_and_explains_each_state(self):
        pristine = self.root / "pristine-index"
        shutil.copytree(self.index_root, pristine)

        async def body(session):
            tools = {tool.name for tool in (await session.list_tools()).tools}
            search = await self._search(session)
            status = await session.call_tool("library_status", {})
            guide = await session.call_tool("guide", {})
            return tools, search, status, guide

        pointer_values = self._pointer_values()
        for state, code in DAMAGED_STATES.items():
            with self.subTest(state=state):
                self._restore(pristine)
                _break_index(self.index_root, state)

                (tools, search, status, guide), stderr = self._session(body)

                self.assertIn("search_fulltext", tools)
                self.assertFalse(guide.is_error)
                message = _message(search, code)
                self.assertIn("rebuild-index", message)
                status_code = code if code == "index_schema_unsupported" else "index_not_published"
                self.assertEqual(_message(status, status_code), message)
                self.assertEqual(self._startup_line(stderr), {"code": code, "message": message})
                if code == "index_schema_unsupported":
                    self.assertIn("not a supported full-text index", message)
                self._assert_redacted([_error_text(search), _error_text(status), stderr], pointer_values)

    # GH-308 AC-3, AC-12
    def test_missing_database_and_unpublished_index_are_told_apart(self):
        _break_index(self.index_root, "missing_database")
        search, _ = self._session(self._search)
        missing = _message(search, "database_unavailable")

        (self.index_root / "current.json").unlink()
        search, stderr = self._session(self._search)
        unpublished = _message(search, "database_unavailable")

        self.assertIn("database file of the published full-text index is missing", missing)
        self.assertIn("rebuild-index", missing)
        self.assertNotIn("pointer", missing)
        self.assertNotEqual(missing, unpublished)
        self.assertIn("No local full-text index is published", unpublished)
        self.assertEqual(self._startup_line(stderr), {"code": "database_unavailable", "message": unpublished})

    # GH-308 AC-4, AC-5, AC-8, AC-9, AC-12
    def test_invalid_pointer_or_incomplete_version_names_the_from_jsonl_repair(self):
        pristine = self.root / "pristine-index"
        shutil.copytree(self.index_root, pristine)
        version = _version_dir(self.index_root).relative_to(self.index_root)

        def incomplete(name, content):
            def damage():
                (self.index_root / version / "index.sqlite").unlink()
                path = self.index_root / version / name
                path.unlink() if content is None else path.write_bytes(content)

            return damage

        damages = {
            "invalid JSON": lambda: _break_index(self.index_root, "malformed_pointer"),
            "not UTF-8": lambda: _break_index(self.index_root, "not_utf8_pointer"),
            "no valid version id": lambda: (self.index_root / "current.json").write_text("[1]", encoding="utf-8"),
            "missing version": lambda: _break_index(self.index_root, "missing_version"),
            "no index.jsonl": incomplete("index.jsonl", None),
            "no manifest": incomplete("artifact_manifest.json", None),
            "manifest not JSON": incomplete("artifact_manifest.json", b"{"),
            "manifest not UTF-8": incomplete("artifact_manifest.json", b"\xff\xfe"),
        }

        async def body(session):
            results = {}
            for name, damage in damages.items():
                self._restore(pristine)
                damage()
                results[name] = await self._search(session), await session.call_tool("library_status", {})
            return results

        pointer_values = self._pointer_values()
        results, _ = self._session(body)

        for name, (search, status) in results.items():
            with self.subTest(damage=name):
                self._restore(pristine)
                damages[name]()
                stderr = _serve_once("--db", str(self.db_path)).stderr
                message = _message(search, "index_pointer_invalid")
                self.assertEqual(_message(status, "index_not_published"), message)
                self.assertEqual(self._startup_line(stderr), {"code": "index_pointer_invalid", "message": message})
                self._assert_redacted([_error_text(search), _error_text(status), stderr], pointer_values)
                self.assertIn("pointer is invalid, or the version it names is missing", message)
                self.assertIn("may be incomplete", message)
                self.assertIn(REPAIR, message)

    # GH-308 AC-7, AC-8
    def test_query_failure_names_rebuild_index_without_paths(self):
        _break_index(self.index_root, "query_fails")
        pointer_values = self._pointer_values()

        async def body(session):
            return await self._search(session), await session.call_tool("library_status", {})

        (search, status), stderr = self._session(body)

        self.assertIn("rebuild-index", _message(search, "index_unavailable"))
        # The schema check passes, but the startup check also reads the search table.
        line = self._startup_line(stderr)
        self.assertEqual(line["code"], "index_unavailable")
        self.assertEqual(line["message"], _message(search, "index_unavailable"))
        # library_status reads no table the search needs, so it answers no error here.
        self.assertFalse(status.is_error, status.content)
        self.assertNotIn(self.root.parent.name, str(status.content))
        self._assert_redacted([_error_text(search), stderr], pointer_values)

    # GH-308 AC-8
    def test_hostile_pointer_values_reach_neither_errors_nor_the_startup_line(self):
        marker = "hostilemarker"
        values = [
            f"<b>{marker}</b> & \\*b*",
            f"{marker}\n# second line",
            marker + "w" * 500,
            f"{marker} Größe Ελληνικά",
            f"{marker} $(ls) www.example.com",
            f"../../{marker}/index.sqlite",
        ]
        pointer_path = self.index_root / "current.json"

        async def body(session):
            results = []
            for value in values:
                pointer_path.write_text(json.dumps({"current_generation": value}), encoding="utf-8")
                results.append(await self._search(session))
                results.append(await session.call_tool("library_status", {}))
            return results

        results, stderr = self._session(body)
        for value in values:
            pointer_path.write_text(json.dumps({"current_generation": value}), encoding="utf-8")
            stderr += _serve_once("--db", str(self.db_path)).stderr

        self.assertEqual(len(stderr.splitlines()), len(values))
        for text in [_error_text(result) for result in results] + [stderr]:
            self.assertNotIn(marker, text)
            self.assertNotIn(self.root.parent.name, text)

    # GH-308 AC-10
    def test_plain_rebuild_repairs_the_open_session(self):
        for state in ("missing_database", "unsupported_schema", "not_sqlite"):
            with self.subTest(state=state):
                _break_index(self.index_root, state)

                async def body(session):
                    before = await self._search(session)
                    _rebuild("--output-root", str(self.config.output_root))
                    return before, await self._search(session)

                (before, after), _ = self._session(body)

                self.assertTrue(before.is_error)
                self.assertFalse(after.is_error, after.content)
                self.assertTrue(after.structured_content["results"])

    # GH-308 AC-11
    def test_from_jsonl_rebuild_repairs_an_invalid_pointer_in_the_open_session(self):
        copy = self.root / "index-copy.jsonl"
        shutil.copyfile(_version_dir(self.index_root) / "index.jsonl", copy)
        pristine = self.root / "pristine-index"
        shutil.copytree(self.index_root, pristine)

        for state in ("malformed_pointer", "not_utf8_pointer", "missing_version"):
            with self.subTest(state=state):
                self._restore(pristine)
                _break_index(self.index_root, state)

                async def body(session):
                    before = await self._search(session)
                    _rebuild(
                        "--output-root", str(self.config.output_root), "--from-jsonl", str(copy),
                        "--chunk-chars", "1500", "--overlap-chars", "150",
                    )
                    return before, await self._search(session)

                (before, after), _ = self._session(body)

                self.assertTrue(before.is_error)
                self.assertFalse(after.is_error, after.content)
                self.assertTrue(after.structured_content["results"])

    # GH-308 AC-13
    def test_healthy_index_writes_nothing_to_stderr_at_startup(self):
        search, stderr = self._session(self._search)

        self.assertFalse(search.is_error)
        self.assertEqual(stderr, "")

    # GH-308 AC-14
    def test_option_errors_still_stop_a_server_on_a_damaged_index(self):
        _break_index(self.index_root, "missing_database")
        cases = {
            ("--no-such-option",): (2, "--no-such-option"),
            ("--enable-retry-timeout",): (1, "config_required"),
            ("--bibtex-endpoint", "http://127.0.0.1:23119/x"): (1, "invalid_bibtex_endpoint"),
        }
        for options, (returncode, expected) in cases.items():
            with self.subTest(options=options):
                completed = _serve_once("--db", str(self.db_path), *options)

                self.assertEqual(completed.returncode, returncode)
                self.assertIn(expected, completed.stderr)
                self.assertNotIn("database_unavailable", completed.stderr)

    # GH-308 AC-15
    def test_unusable_config_still_stops_a_server_on_a_damaged_index(self):
        _break_index(self.index_root, "missing_database")
        invalid = self.root / "invalid.json"
        invalid.write_text("{", encoding="utf-8")

        for config_path in (invalid, self.root / "absent.json"):
            with self.subTest(config=config_path.name):
                completed = _serve_once("--db", str(self.db_path), "--config", str(config_path))

                self.assertEqual(completed.returncode, 1)
                self.assertEqual(self._startup_line(completed.stderr)["code"], "config_unavailable")

    # GH-308 AC-16
    def test_local_index_recipe_serves_results_from_a_synced_jsonl(self):
        config_path = self.root / "config.json"
        _write_config(config_path, self.config)
        synced_jsonl = _version_dir(self.index_root) / "index.jsonl"
        _break_index(self.index_root, "missing_database")
        local = self.root / "local folder"

        _rebuild("--output-root", str(local), "--from-jsonl", str(synced_jsonl))
        search, stderr = self._session(
            self._search,
            "--db", str(local / "index" / "zotero_text_index.sqlite"), "--config", str(config_path),
        )

        self.assertFalse(search.is_error, search.content)
        self.assertTrue(search.structured_content["results"])
        self.assertEqual(stderr, "")

    # GH-308 AC-2
    def test_index_that_breaks_after_a_healthy_start_answers_the_same_error(self):
        async def body(session):
            healthy = await self._search(session)
            _break_index(self.index_root, "missing_database")
            return healthy, await self._search(session)

        (healthy, broken), _ = self._session(body)

        self.assertFalse(healthy.is_error)
        self.assertIn("database file", _message(broken, "database_unavailable"))

    # GH-308 AC-1
    def test_retry_timeout_server_starts_on_a_damaged_index(self):
        config_path = self.root / "config.json"
        _write_config(config_path, self.config)
        _break_index(self.index_root, "missing_database")

        search, _ = self._session(
            self._search, "--db", str(self.db_path), "--config", str(config_path), "--enable-retry-timeout"
        )

        self.assertTrue(search.is_error)
