"""tools/elicitation_probe.py: the server-side log is the record of how a client answered (#134 WP0)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

pytest.importorskip("mcp")

import anyio  # noqa: E402  (installed with the mcp extra)
from mcp import types  # noqa: E402
from mcp.shared.memory import create_connected_server_and_client_session  # noqa: E402

PROBE_PATH = Path(__file__).parent.parent / "tools" / "elicitation_probe.py"


def load_probe():
    spec = importlib.util.spec_from_file_location("elicitation_probe", PROBE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_form(
    tmp_path: Path, callback, rows: int = 2, form_timeout: float = 5.0
) -> tuple[dict, dict]:
    probe = load_probe()
    log = tmp_path / "probe.jsonl"
    server = probe.create_probe(log, form_timeout)
    seen: dict = {}

    async def scenario() -> None:
        async with create_connected_server_and_client_session(
            server, elicitation_callback=callback
        ) as client:
            result = await client.call_tool("probe_approval_form", {"rows": rows})
            seen["result"] = result

    anyio.run(scenario)
    entries = [
        json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
    ]
    assert len(entries) == 1
    return entries[0], seen


def test_accept_records_returned_fields_and_capability(tmp_path: Path) -> None:
    requests: list[types.ElicitRequestParams] = []

    async def accept(context, params):
        requests.append(params)
        return types.ElicitResult(
            action="accept", content={"row_1": True, "row_no_default": False}
        )

    entry, _ = run_form(tmp_path, accept)

    assert entry["event"] == "form"
    assert entry["outcome"] == "accept"
    assert entry["data"] == {
        "row_1": True,
        "row_2": False,
        "row_no_default": False,
        "apply_approved_now": False,
    }
    assert entry["elicitation"] == {"form": {}, "url": {}}
    schema = requests[0].requestedSchema
    # Every field is a plain boolean: no anyOf/null, which Claude Code rejects.
    assert {name: spec["type"] for name, spec in schema["properties"].items()} == {
        "row_1": "boolean",
        "row_2": "boolean",
        "row_no_default": "boolean",
        "apply_approved_now": "boolean",
    }
    assert schema["required"] == ["row_no_default"]
    assert "row_1: example item ABCD0001" in requests[0].message


def test_minimal_schema_has_only_the_keys_codex_parses(tmp_path: Path) -> None:
    requests: list[types.ElicitRequestParams] = []

    async def accept(context, params):
        requests.append(params)
        return types.ElicitResult(
            action="accept", content={"row_1": True, "row_no_default": False}
        )

    probe = load_probe()
    log = tmp_path / "probe.jsonl"

    async def scenario() -> None:
        async with create_connected_server_and_client_session(
            probe.create_probe(log, 5.0), elicitation_callback=accept
        ) as client:
            await client.call_tool("probe_approval_form", {"rows": 1, "minimal": True})

    anyio.run(scenario)
    schema = requests[0].requestedSchema
    assert set(schema) == {"type", "properties", "required"}
    assert all(
        set(spec) <= {"type", "description", "default"}
        for spec in schema["properties"].values()
    )
    entry = json.loads(log.read_text(encoding="utf-8"))
    assert entry["outcome"] == "accept"
    assert entry["data"] == {
        "row_1": True,
        "row_no_default": False,
        "apply_approved_now": False,
    }


def test_optional_field_variant_serializes_as_any_of() -> None:
    schema = (
        load_probe().approval_form_model(1, optional_field=True).model_json_schema()
    )

    assert schema["properties"]["row_optional"]["anyOf"] == [
        {"type": "boolean"},
        {"type": "null"},
    ]


@pytest.mark.parametrize("action", ["decline", "cancel"])
def test_decline_and_cancel_are_recorded_without_data(
    tmp_path: Path, action: str
) -> None:
    async def answer(context, params):
        return types.ElicitResult(action=action)

    entry, _ = run_form(tmp_path, answer)

    assert entry["outcome"] == action
    assert entry["data"] is None


def test_client_without_elicitation_is_recorded_as_error(tmp_path: Path) -> None:
    entry, _ = run_form(tmp_path, None)

    assert entry["elicitation"] is None
    assert entry["outcome"] == "error"


def test_unanswered_form_times_out_on_the_server(tmp_path: Path) -> None:
    async def never(context, params):
        await anyio.sleep(2)

    entry, _ = run_form(tmp_path, never, form_timeout=0.2)

    assert entry["outcome"] == "server_timeout"


def test_client_cancelled_call_is_recorded(tmp_path: Path) -> None:
    probe = load_probe()
    log = tmp_path / "probe.jsonl"

    async def never(context, params):
        await anyio.sleep(2)

    async def scenario() -> None:
        async with create_connected_server_and_client_session(
            probe.create_probe(log, 30.0), elicitation_callback=never
        ) as client:
            with anyio.move_on_after(0.3):
                await client.call_tool("probe_approval_form", {"rows": 1})
            await anyio.sleep(0.5)

    anyio.run(scenario)
    entries = [
        json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
    ]
    assert [entry["outcome"] for entry in entries] == ["client_cancelled_call"]


def test_optional_field_with_minimal_schema_is_refused_without_a_form(
    tmp_path: Path,
) -> None:
    probe = load_probe()
    log = tmp_path / "probe.jsonl"
    opened: list = []
    seen: dict = {}

    async def accept(context, params):
        opened.append(params)
        return types.ElicitResult(action="accept", content={})

    async def scenario() -> None:
        async with create_connected_server_and_client_session(
            probe.create_probe(log, 5.0), elicitation_callback=accept
        ) as client:
            seen["result"] = await client.call_tool(
                "probe_approval_form",
                {"rows": 1, "minimal": True, "optional_field": True},
            )

    anyio.run(scenario)
    assert seen["result"].isError
    assert opened == []
    assert not log.exists()
