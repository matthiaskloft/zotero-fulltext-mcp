"""Minimal MCP server that measures how clients handle form-mode elicitation (#134 WP0).

The server, not the model, records the result: every initialize and every form appends one JSON
line to the log file, so the support matrix never depends on what an agent reports.

Run it as a stdio MCP server:

    python tools/elicitation_probe.py --log probe.jsonl [--form-timeout 600]

Tools:
- ``probe_capabilities``: logs and returns the client's name, version and raw elicitation
  capability (``form``/``url`` keys or an empty object from older clients).
- ``probe_approval_form(rows)``: opens one flat form of the kind WP4 needs (one boolean per row,
  evidence in the message) and logs the action, the returned data and the elapsed time.
"""

from __future__ import annotations

import argparse
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import anyio
from mcp.server.mcpserver import Context, MCPServer
from pydantic import BaseModel, Field, create_model

MAX_ROWS = 20


def approval_form_model(rows: int, optional_field: bool = False) -> type[BaseModel]:
    """Flat schema: ``row_1`` .. ``row_n`` booleans default ``False``, plus variants.

    ``row_no_default`` is a required boolean without a default, so the log shows what a client
    returns for a field the user may never touch; ``apply_approved_now`` mirrors WP4's early-apply
    switch. ``optional_field`` adds ``row_optional: bool | None``: the Python SDK accepts it, but it
    serializes as ``anyOf`` with ``null``, which the spec's primitive field definitions do not allow.
    """
    fields: dict[str, Any] = {
        f"row_{index}": (bool, Field(default=False, description=f"Approve row {index}"))
        for index in range(1, rows + 1)
    }
    fields["row_no_default"] = (bool, Field(description="Required, no default"))
    if optional_field:
        fields["row_optional"] = (
            bool | None,
            Field(default=None, description="Optional boolean"),
        )
    fields["apply_approved_now"] = (
        bool,
        Field(default=False, description="Apply approved rows now"),
    )
    return create_model("ApprovalPage", **fields)


def minimal_schema(model: type[BaseModel]) -> dict[str, Any]:
    """The pydantic schema reduced to ``type``/``properties``/``required`` with plain fields.

    Codex 0.172's typed parser rejects any other top-level key, including pydantic's ``title``.
    """
    full = model.model_json_schema()
    keep = ("type", "description", "default")
    properties = {
        name: {key: spec[key] for key in keep if key in spec}
        for name, spec in full["properties"].items()
    }
    return {
        "type": "object",
        "properties": properties,
        "required": full.get("required", []),
    }


def form_message(rows: int) -> str:
    lines = ["Probe for zotero-fulltext-mcp #134 WP0. Nothing is changed by answering."]
    lines += [
        f"row_{index}: example item ABCD{index:04d}, evidence text {index}"
        for index in range(1, rows + 1)
    ]
    return "\n".join(lines)


def elicitation_capability(ctx: Context) -> dict[str, Any] | None:
    capabilities = ctx.session.client_capabilities
    if capabilities is None or capabilities.elicitation is None:
        return None
    return capabilities.elicitation.model_dump(exclude_none=True)


def client_info(ctx: Context) -> dict[str, Any]:
    params = ctx.session.client_params
    if params is None:
        return {}
    return {"name": params.client_info.name, "version": params.client_info.version}


def create_probe(log_path: Path, form_timeout: float) -> MCPServer:
    server = MCPServer("elicitation-probe")

    def record(event: str, **payload: Any) -> dict[str, Any]:
        entry = {
            "event": event,
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            **payload,
        }
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
        return entry

    @server.tool()
    async def probe_capabilities(ctx: Context) -> dict[str, Any]:
        """Report the client's elicitation capability as the server received it."""
        return record(
            "capabilities",
            client=client_info(ctx),
            elicitation=elicitation_capability(ctx),
        )

    @server.tool()
    async def probe_approval_form(
        ctx: Context, rows: int = 3, optional_field: bool = False, minimal: bool = False
    ) -> dict[str, Any]:
        """Open one approval form with a boolean per row and record how the client answers.

        ``minimal`` sends the hand-reduced schema instead of the SDK's pydantic one. It cannot be
        combined with ``optional_field``: the reduced schema has no way to express ``bool | None``,
        so the field would go out untyped and the result would not measure optional support.
        """
        if minimal and optional_field:
            raise ValueError("optional_field cannot be combined with minimal")
        rows = max(1, min(rows, MAX_ROWS))
        common = {
            "client": client_info(ctx),
            "elicitation": elicitation_capability(ctx),
            "rows": rows,
            "optional_field": optional_field,
            "minimal": minimal,
        }
        model = approval_form_model(rows, optional_field)
        started = time.monotonic()
        try:
            with anyio.fail_after(form_timeout):
                if minimal:
                    raw = await ctx.session.elicit_form(
                        form_message(rows),
                        minimal_schema(model),
                        related_request_id=ctx.request_id,
                    )
                    data = (
                        model.model_validate(raw.content).model_dump()
                        if raw.action == "accept"
                        else None
                    )
                    action = raw.action
                else:
                    result = await ctx.elicit(message=form_message(rows), schema=model)
                    data = (
                        result.data.model_dump() if result.action == "accept" else None
                    )
                    action = result.action
        except anyio.get_cancelled_exc_class():
            # The client cancelled the tool call (for example its tool timeout) or disconnected:
            # record that before letting the cancellation propagate.
            record(
                "form",
                outcome="client_cancelled_call",
                elapsed_s=round(time.monotonic() - started, 1),
                **common,
            )
            raise
        except TimeoutError:
            return record(
                "form",
                outcome="server_timeout",
                elapsed_s=round(time.monotonic() - started, 1),
                **common,
            )
        except Exception as error:  # noqa: BLE001 - the probe records every failure mode
            return record(
                "form",
                outcome="error",
                error_type=type(error).__name__,
                error=" ".join(str(error).split())[:600],
                elapsed_s=round(time.monotonic() - started, 1),
                **common,
            )
        return record(
            "form",
            outcome=action,
            data=data,
            elapsed_s=round(time.monotonic() - started, 1),
            **common,
        )

    return server


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--log",
        type=Path,
        required=True,
        help="JSONL file the server appends results to",
    )
    parser.add_argument(
        "--form-timeout",
        type=float,
        default=600.0,
        help="seconds before the server gives up",
    )
    args = parser.parse_args(argv)
    create_probe(args.log, args.form_timeout).run("stdio")


if __name__ == "__main__":
    main()
