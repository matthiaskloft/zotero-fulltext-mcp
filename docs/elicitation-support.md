# MCP elicitation support (curation WP0)

[#134](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/134) plans to collect a user's
approval of curation plans through MCP form-mode elicitation (WP4). This page records how real
clients handle such a form, measured with `tools/elicitation_probe.py`, and what that means for
WP4. Measured on 2026-12-01 on Windows 11.

## How the probe measures

`tools/elicitation_probe.py` is a stdio MCP server, not part of the package. The server writes
every result to a JSONL log, so no result depends on what the model reports.

- `probe_capabilities` records the client's name, version and raw `capabilities.elicitation`.
- `probe_approval_form(rows, optional_field, minimal)` opens the form shape WP4 needs and records
  the action, the returned values and the elapsed time:
  - one boolean `row_<n>` per row, default `false`;
  - a required boolean without a default (`row_no_default`);
  - `apply_approved_now`, default `false`.

  `optional_field` adds a `bool | None` field. `minimal` sends a hand-reduced schema that has only
  `type`, `properties` and `required`, instead of the SDK's pydantic schema.

## Results

| Client | Advertised | Unattended answer | Notes |
|---|---|---|---|
| Claude Code 2.1.333, `claude -p` | `form`, `url` | `cancel` after 0.0 s | Rejects a schema with `anyOf`/`null` (`Invalid elicitation request`). |
| Claude Code 2.1.333, `claude -p` with an `Elicitation` hook | `form`, `url` | `accept` from the hook after 0.2 s; all rows set to `true` | No human involved. See below. |
| Codex CLI 0.172.0, `codex exec`, default policy | `form`, `url` | `decline` after 0.0 s | MCP tool calls need `default_tools_approval_mode = "approve"` per server, or they fail before the form opens. |
| Codex CLI 0.172.0, `codex exec`, `approval_policy.granular.mcp_elicitations = true` | `form`, `url` | `cancel` after 0.0 s | Rejects the SDK's pydantic schema (``unknown field `title` ``); the minimal schema parses. |
| Claude Code, interactive CLI | pending | pending | Owner run needed. |
| Claude desktop app, Code tab | pending | pending | Owner run needed. |
| Claude Desktop chat | pending | pending | Owner run needed. |
| Codex CLI, interactive | pending | pending | Owner run needed. |

In both clients, the headless modes never approve. They cancel or decline at once, so a headless
apply leaves every row pending, as WP4 requires.

## Findings for WP4

1. **Elicitation does not prove that a human answered.** A Claude Code `Elicitation` hook
   receives the form's message and schema, and it can answer `accept` with any content. The probe
   confirmed this in print mode with a hook from a `--settings` file: every row was approved in
   0.2 s, and the server could not tell a hook from a person. The same hook can also live in a
   user or project settings file. The gate therefore stops the model from approving through an MCP
   tool. It does not stop anyone who can write the client's settings. That includes an agent
   running as the same user with file access, so this is the same limit as design principle 7,
   which now covers the elicitation channel too. A challenge shown in the form does not help,
   because the hook sees the whole message. The docs and the audit record must not describe a form
   answer as a confirmed human decision. The audit log records the channel as `elicitation`.
2. **Build the schema by hand.** The SDK's pydantic path, `ctx.elicit(schema=Model)`, is not
   portable:
   - Claude Code rejects `Optional` fields, which serialize as `anyOf` with `null`.
   - Codex rejects the top-level `title`.

   The probe's minimal schema parsed in both clients (Claude Code answered it through the hook;
   Codex no longer reported a parse error). WP4 sends a schema with only `type`, `properties` and
   `required`, through `elicit_form`, and
   gives each property only `type`, `description` and `default`. "Missing counts as `false`"
   stays: it is enforced by the server, not by a field default.
3. **Codex needs explicit opt-ins.** A curation server needs `default_tools_approval_mode` and
   `mcp_elicitations` before Codex shows a form at all. `install-mcp` should write both only when
   the user enables curation, and document that `codex exec` cannot approve.
4. **Capability checks are not enough.** Every client tested advertises `form`, including the
   ones that cancel at once. `apply_plan` therefore treats `decline`, `cancel` and an
   immediate answer the same way: rows stay pending. It must not infer support from the
   capability alone.

## Manual protocol for the pending rows

Run this from a terminal that no agent controls. Replace the placeholders with your clone and a
scratch log path.

1. Register the probe in the client. For Claude Code, use a scratch config so your normal
   configuration stays unchanged:

   ```json
   {"mcpServers": {"probe": {"command": "<clone>/.venv/Scripts/python.exe",
     "args": ["<clone>/tools/elicitation_probe.py", "--log", "<scratch>/probe.jsonl"]}}}
   ```

   Start it with `claude --mcp-config <file> --strict-mcp-config`. For Codex, pass the same
   command and args as `-c mcp_servers.probe.*` overrides, together with the two opt-ins from
   finding 3.
2. Ask the agent: "Call probe_capabilities, then probe_approval_form with rows=3 and minimal=true."
   - In the form, tick `row_1` only.
   - Leave the other fields as they are.
   - Submit.
3. Repeat step 2 three more times:
   - press Decline;
   - press Cancel or Escape;
   - leave the form open for 3 minutes to see whether the client times out the tool call (Codex's
     `tool_timeout_sec` defaults to 60 s; `install-mcp` sets 120 s). A client that cancels the
     tool call is logged as `client_cancelled_call`, with the elapsed time.
4. Read the log. Each run adds one line with `outcome`, `data` and `elapsed_s`. That line is the
   result. The agent's summary is not.

Report the client name and version from the log, and the four outcomes, on #134.
