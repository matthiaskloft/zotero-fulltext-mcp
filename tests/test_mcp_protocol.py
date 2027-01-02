from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import jsonschema
from mcp import Client

from zotero_pdf_text.artifacts import stage_and_publish, write_jsonl_from_existing
from zotero_pdf_text.bibtex import BibtexExport
from test_citation_key_lookup import _record
from test_mcp_server import _build_index
from zotero_pdf_text.mcp_contract import create_server


@unittest.skipUnless(importlib.util.find_spec("mcp"), "requires the optional MCP extra")
class McpProtocolTests(unittest.TestCase):
    def test_real_server_advertises_structured_success_schemas_and_protocol_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, sqlite_path, _ = _build_index(Path(tmp))
            server = create_server(sqlite_path)

            tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}
            self.assertEqual(
                set(tools),
                {"search_fulltext", "search_within_fulltext", "get_fulltext_chunk", "get_section", "get_page","get_passage_image", "get_item_context", "lookup_citation_key", "lookup_identifier", "list_timeout_candidates", "list_orphan_candidates", "library_status", "guide"},
            )
            for tool in tools.values():
                self.assertIsNotNone(tool.output_schema)
                self.assertEqual(tool.output_schema["type"], "object")
            self.assertEqual(
                set(tools["search_fulltext"].output_schema["required"]), {"search_mode", "reference_lists", "no_results", "results"}
            )
            for name, default in (("search_fulltext", "include"), ("search_within_fulltext", "include")):
                prop = tools[name].input_schema["properties"]["reference_lists"]
                self.assertEqual((prop["enum"], prop["default"]), (["exclude", "include", "only"], default))
                self.assertIn("bibliographies", prop["description"])
            self.assertIn("source_locator", tools["search_fulltext"].output_schema["$defs"]["SearchRecord"]["properties"])
            self.assertIn("provenance", tools["search_fulltext"].output_schema["$defs"]["SearchRecord"]["properties"])
            self.assertIn("text", tools["get_fulltext_chunk"].output_schema["properties"])
            self.assertIn("records", tools["get_item_context"].output_schema["properties"])
            self.assertEqual(tools["search_fulltext"].input_schema["properties"]["query"]["type"], "string")
            self.assertEqual(tools["search_fulltext"].input_schema["properties"]["limit"]["type"], "integer")
            self.assertEqual(tools["search_fulltext"].input_schema["properties"]["search_mode"]["enum"], ["all_terms", "any_terms", "near", "phrase"])
            near_schema = tools["search_fulltext"].input_schema["properties"]["near_distance"]
            self.assertEqual(near_schema["anyOf"][0], {"type": "integer", "minimum": 0, "maximum": 100})
            self.assertIn("near_distance", tools["search_within_fulltext"].input_schema["properties"])
            for name in ("search_fulltext", "search_within_fulltext"):
                self.assertEqual(tools[name].input_schema["properties"]["stemming"]["type"], "boolean")

            search_schema = tools["search_fulltext"].input_schema
            self.assertNotIn("query", search_schema.get("required", []))
            for name in ("author", "title", "citation_key"):
                self.assertEqual(search_schema["properties"][name]["type"], "string")
            for name in ("year_from", "year_to"):
                self.assertEqual(
                    search_schema["properties"][name]["anyOf"],
                    [{"type": "integer", "minimum": 1, "maximum": 9999}, {"type": "null"}],
                )
            filter_only = self._call(server, "search_fulltext", {"author": "disclose"})
            self.assertFalse(filter_only.is_error)
            self.assertTrue(filter_only.structured_content["results"])
            self._assert_schema(tools["search_fulltext"], filter_only.structured_content)
            string_year = self._call(server, "search_fulltext", {"query": "searchable", "year_from": "2020"})
            self.assertTrue(string_year.is_error)
            self.assertIn("invalid_year_from: ", string_year.content[0].text)
            self.assertNotIn("pydantic", string_year.content[0].text.lower())

            search = self._call(server, "search_fulltext", {"query": "searchable"})
            self.assertFalse(search.is_error)
            self.assertIsNotNone(search.structured_content)
            self.assertEqual(search.structured_content["search_mode"], "all_terms")
            self.assertTrue(search.structured_content["results"])
            self._assert_schema(tools["search_fulltext"], search.structured_content)

            no_results = self._call(server, "search_fulltext", {"query": "unfindable"})
            self.assertFalse(no_results.is_error)
            self.assertTrue(no_results.structured_content["no_results"])
            self.assertEqual(no_results.structured_content["results"], [])

            passage = self._call(server, "get_fulltext_chunk", {"attachment_key": "ATTACH1", "chunk_index": 0})
            self.assertFalse(passage.is_error)
            self.assertIn("text", passage.structured_content)
            self.assertIn("source_locator", passage.structured_content)
            self._assert_schema(tools["get_fulltext_chunk"], passage.structured_content)

            context = self._call(server, "get_item_context", {"attachment_key": "ATTACH1"})
            self.assertFalse(context.is_error)
            self.assertEqual(context.structured_content["records"][0]["attachment_key"], "ATTACH1")
            self._assert_schema(tools["get_item_context"], context.structured_content)

            invalid = self._call(server, "search_fulltext", {"query": " "})
            self.assertTrue(invalid.is_error)
            self.assertIsNone(invalid.structured_content)
            self.assertEqual(len(invalid.content), 1)
            self.assertIn("invalid_query: ", invalid.content[0].text)

            wrong_query_type = self._call(server, "search_fulltext", {"query": 123})
            self.assertTrue(wrong_query_type.is_error)
            self.assertIn("invalid_query: ", wrong_query_type.content[0].text)
            self.assertNotIn("input_value", wrong_query_type.content[0].text)

            invalid_limit = self._call(server, "search_fulltext", {"query": "topic", "limit": "bad"})
            self.assertTrue(invalid_limit.is_error)
            self.assertIn("invalid_limit: ", invalid_limit.content[0].text)
            self.assertNotIn("pydantic", invalid_limit.content[0].text.lower())

            invalid_mode = self._call(server, "search_fulltext", {"query": "topic", "search_mode": "bad"})
            self.assertTrue(invalid_mode.is_error)
            self.assertIn("invalid_search_mode: ", invalid_mode.content[0].text)

            invalid_chunk = self._call(server, "get_fulltext_chunk", {"attachment_key": "ATTACH1", "chunk_index": "bad"})
            self.assertTrue(invalid_chunk.is_error)
            self.assertIn("invalid_chunk_index: ", invalid_chunk.content[0].text)

            invalid_context = self._call(
                server,
                "get_item_context",
                {"parent_key": "PARENT1", "attachment_key": "ATTACH1"},
            )
            self.assertTrue(invalid_context.is_error)
            self.assertIn("invalid_context_key: ", invalid_context.content[0].text)

            missing_attachment = self._call(server, "get_fulltext_chunk", {"attachment_key": "MISSING"})
            self.assertTrue(missing_attachment.is_error)
            self.assertIn("attachment_not_found: ", missing_attachment.content[0].text)

            with patch("zotero_pdf_text.mcp_contract.search_reference_scope", side_effect=Exception("C:/private/secret.sqlite")):
                unexpected = self._call(server, "search_fulltext", {"query": "topic"})
            self.assertTrue(unexpected.is_error)
            self.assertIsNone(unexpected.structured_content)
            self.assertIn("internal_error: ", unexpected.content[0].text)
            self.assertNotIn("secret.sqlite", unexpected.content[0].text)

    def test_unavailable_index_is_a_redacted_protocol_error(self):
        missing = Path("private-missing-index.sqlite")
        server = create_server(missing)

        result = self._call(server, "search_fulltext", {"query": "topic"})

        self.assertTrue(result.is_error)
        self.assertIsNone(result.structured_content)
        self.assertIn("database_unavailable: ", result.content[0].text)
        self.assertNotIn(str(missing), result.content[0].text)

    def test_enabled_optional_tools_preserve_public_error_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, sqlite_path, config = _build_index(Path(tmp))
            server = create_server(sqlite_path, config=config, enable_bibtex=True)

            tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}
            self.assertEqual(
                set(tools),
                {
                    "search_fulltext",
                    "search_within_fulltext",
                    "get_fulltext_chunk",
                    "get_section",
                    "get_page",
                    "get_passage_image",
                    "get_item_context",
                    "lookup_citation_key",
                    "lookup_identifier",
                    "list_timeout_candidates",
                    "list_orphan_candidates",
                    "library_status",
                    "guide",
                    "export_bibtex_entries_by_key",
                },
            )
            self.assertEqual(tools["export_bibtex_entries_by_key"].output_schema["type"], "object")
            # GH-310 AC-3: one schema serves both answer shapes.
            self.assertEqual(
                set(tools["export_bibtex_entries_by_key"].output_schema["required"]), {"provenance"}
            )

            exported = BibtexExport(["smith2024"], "Better BibLaTeX", "@article{smith2024}", "private endpoint")
            with patch("zotero_pdf_text.mcp_contract.export_bibtex_entries", return_value=exported):
                bibtex_success = self._call(
                    server,
                    "export_bibtex_entries_by_key",
                    {"citation_keys": ["smith2024"]},
                )
            self.assertFalse(bibtex_success.is_error)
            self.assertEqual(bibtex_success.structured_content["citation_keys"], ["smith2024"])
            self._assert_schema(tools["export_bibtex_entries_by_key"], bibtex_success.structured_content)

            with patch("zotero_pdf_text.mcp_contract.export_bibtex_entries", side_effect=RuntimeError("private endpoint")):
                unavailable_integration = self._call(
                    server,
                    "export_bibtex_entries_by_key",
                    {"citation_keys": ["smith2024"]},
                )
            self.assertTrue(unavailable_integration.is_error)
            self.assertIn("integration_unavailable: ", unavailable_integration.content[0].text)
            self.assertNotIn("private endpoint", unavailable_integration.content[0].text)

    # GH-310 AC-14
    def test_citation_key_export_sends_the_same_request_and_answers_the_same_fields(self):
        sent = []

        def fake_open(request, timeout):
            sent.append((request.get_method(), request.full_url, json.loads(request.data)))
            return io.BytesIO(json.dumps({"jsonrpc": "2.0", "id": 1, "result": "@article{smith2024,}"}).encode())

        with tempfile.TemporaryDirectory() as tmp:
            _, sqlite_path, _ = _build_index(Path(tmp))
            server = create_server(sqlite_path, enable_bibtex=True)
            with patch("zotero_pdf_text.zotero_local_api.open_local", fake_open):
                result = self._call(server, "export_bibtex_entries_by_key", {"citation_keys": ["smith2024"]})

        self.assertEqual(
            sent,
            [
                (
                    "POST",
                    "http://127.0.0.1:23119/better-bibtex/json-rpc",
                    {"jsonrpc": "2.0", "method": "item.export", "params": [["smith2024"], "Better BibLaTeX"], "id": 1},
                )
            ],
        )
        self.assertEqual(
            result.structured_content,
            {
                "citation_keys": ["smith2024"],
                "translator": "Better BibLaTeX",
                "entry": "@article{smith2024,}\n",
                "provenance": {"content_trust": "untrusted_source", "source_kind": "bibliographic_metadata"},
            },
        )

    # GH-310 AC-18
    def test_library_status_counts_papers_and_those_with_a_citation_key(self):
        records = [
            _record("PARENTAA", "ATTACHA1", "", "Text."),
            _record("PARENTAA", "ATTACHA2", "smith2024", "Text."),
            _record("PARENTBB", "ATTACHB1", "  ", "Text."),
            _record("", "ATTACHC1", "loose2024", "Text."),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jsonl = root / "index.jsonl"
            jsonl.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
            stage_and_publish(root, write_jsonl_from_existing(jsonl), command="test")
            result = self._call(create_server(root / "index.sqlite"), "library_status", {})

        index = result.structured_content["index"]
        self.assertEqual((index["records"], index["papers"], index["papers_with_citation_key"]), (4, 2, 1))

    @staticmethod
    def _call(server, name: str, arguments: dict[str, object]):
        async def call():
            async with Client(server, mode="legacy") as client:
                return await client.call_tool(name, arguments)

        return asyncio.run(call())

    @staticmethod
    def _assert_schema(tool, content: dict[str, object]) -> None:
        jsonschema.validate(instance=content, schema=tool.output_schema)
