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
| Claude desktop app, Code tab (claude-code 2.1.330) | `form`, `url` | `decline` after 0.0–0.1 s, three times, no form shown | Same result in auto mode and in default (Ask permissions) mode. The probe was registered with `--scope user`. The desktop app runs Claude Code through the Agent SDK, whose TypeScript API declines elicitations when the host provides no `onElicitation` callback; that this is the cause is unverified. The pydantic schema (`minimal=false`) was not tried. This contradicts Claude Code's documentation, which says the desktop app shows a form as a card with Submit and Decline. Re-test on newer desktop builds. WP4 must decide on the fallback from the observed answer at runtime, not from the client name. |
| Claude Desktop chat | pending | pending | Needs a GUI run. |

In both clients, the headless modes never approve. They cancel or decline at once, so a headless
apply leaves every row pending, as WP4 requires.

### Interactive CLIs

Both CLIs were run interactively in a Windows pseudo-console, with the minimal schema and 3 rows.
Each form was answered four ways, and every outcome below comes from the server log.

| Answer | Claude Code 2.1.333 | Codex CLI 0.172.0 |
|---|---|---|
| Tick `row_1`, set `row_no_default` to false, submit | `accept`; `row_1` true, every other field false | `accept`; `row_1` true, every other field false |
| Decline | `decline` | no decline action exists |
| Cancel (Escape) | `cancel` | `cancel` |
| Leave the form open | still open at 400 s; the server's own limit ended it (`server_timeout`) | still open at 400 s, well past the 60 s default `tool_timeout_sec`; `server_timeout` |

How each client renders the form:

- **Claude Code** shows the message and every field on one page, in schema order, with
  Accept and Decline buttons. A required field without a default shows as "not set". Accept is
  refused until the field has a value ("This field is required"). Fields the user never touched
  come back with their defaults.
- **Codex** shows one field per screen ("Field 1/5"), with the message repeated each time. The
  fields come in alphabetical order, not schema order: `apply_approved_now` came before `row_1`.
  Each field's default is preselected. Pressing Enter on the last field submits the whole form,
  without a summary screen. Escape is the only way out without accepting.

Both forms were answered by an agent sending keystrokes to the pseudo-console. A human was not
involved, which is another instance of finding 1.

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
4. **Design the page for both renderings.** Codex sorts fields by name and shows one per screen.
   - Name rows `row_01`, `row_02` and so on, so they sort in plan order.
   - Give the early-apply switch a name that sorts after the rows, such as `rows_apply_now`
     (`_` sorts before `s`).
   - Keep Codex pages short, because a 20-row page means 21 screens.
   - Codex has no decline action, so `cancel` must mean the same as `decline`. WP4 already
     leaves rows pending on both.
5. **Set a server-side form timeout.** Neither client gave up on an open form within 400 s, and
   Codex's tool timeout does not cover the time a form is open. `apply_plan` must bound the wait
   itself and leave rows pending when that time runs out.
6. **A required field forces an answer.** Both clients refuse to submit until a required field
   without a default has a value. That suits an explicit per-page "approve all shown" field. Rows
   keep a `false` default, so not touching a row means not approving it.
7. **The desktop Code tab cannot approve in the conversation.** It declined every form at once,
   so on that client `apply_plan` has to take the CLI fallback. Because the client still
   advertises `form`, the fallback cannot be triggered by the capability check. It must also take
   effect after an instant decline: report `approval_unavailable` and leave the rows pending.
8. **Capability checks are not enough.** Every client tested advertises `form`, including the
   ones that cancel or decline at once. `apply_plan` must not infer support from the capability
   alone:
   - `decline` and `cancel` leave rows pending.
   - An instant `decline` also reports `approval_unavailable`, which points to the CLI fallback.
   - An `accept` is never judged by its timing. A hook can wait before it answers, so timing
     cannot tell a hook from a human. A fast accept is not rejected, and a slow one does not prove
     a person answered (finding 1).

## Manual protocol

These are the steps used for the CLI rows. For the desktop Code tab or Desktop chat, register the
same command and args in that app's MCP configuration, and remove the entry afterwards. For the
Code tab that means `claude mcp add probe --scope user -- <command> <args>`. In Windows
PowerShell 5.1, call `claude.cmd`: the `claude.ps1` wrapper loses the `--`, and Claude Code then
refuses `--log` as an unknown option. Run this
from a terminal that no agent controls. Replace the placeholders with your clone and a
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
   - Set `row_no_default` to `false`. It is required and has no default, so the client refuses to
     submit until it has a value.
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
