# Advanced setup and maintenance

For the recommended first-time setup, start with the [README](../README.md).
The examples below use `$python` for the installed environment's Python interpreter;
replace example config paths with your own absolute path. After a uv tool or pipx install,
`zotero-pdf-text <command>` replaces `& $python -m zotero_pdf_text <command>`.

## What `init` and `setup` do

Both take `--workspace DIR` (default `~/ZoteroFullText`) and `--zotero-data-dir DIR`. They use only
`<workspace>/config.json`: `ZOTERO_PDF_TEXT_CONFIG`, `config.<hostname>.json` and a `config.json`
in the current folder are not looked up (a set variable that names another file is mentioned).
An existing config is kept byte for byte; one that does not load is reported and left alone.

For a new config they read `profiles.ini` and `prefs.js` in Zotero's profile folder, without
writing there. A profile with a custom data directory counts only that folder, even when it is
unusable; otherwise `~/Zotero` is meant. If none or several folders with `zotero.sqlite` result,
nothing is written: the output lists them and the command with `--zotero-data-dir`.
`linked_attachments` is written only when the chosen directory's profiles name one existing Linked
Attachment Base Directory. A workspace inside the data directory is refused.

`setup` then runs the setup check, converts and publishes new PDFs (as `convert-new` does, with its
default workers and timeout), prints a summary and registers the server last. `--no-register`
(`setup` only) prints the registrations instead. It adds the user-scope Claude Code entry
`zotero-fulltext` **without asking** when there is none, with no optional flags. An existing entry
is never changed: if its server command, `--db` or `--config` differ, both values and the
`install-mcp --apply` command that would replace it are shown. Codex's config is never edited.
`setup` refuses a temporary `uvx` environment and an install without the `mcp` extra.

Exit codes: `init` 0 or 2. `setup` 0 when the index is ready, 1 when no PDF could be indexed (the
client is not registered), 2 when it refused or a step failed; running it again is safe.

## Configure

From a checkout, copy the [template](../config.example.json) to your private workspace and fill in your own absolute paths:

```powershell
Copy-Item config.example.json C:\path\to\workspace\config.json
```

Edit the copied `config.json`. Examples using `.\config.json` below assume you are in that workspace; otherwise pass its absolute path:

- `zotero_root` — the existing workspace folder for this project's data; reports and converted files go under `output_root`.
- `zotero_data_directory` — **your local, non-synced** Zotero data directory (where
  `zotero.sqlite` lives). Never point this at a cloud-synced folder (Dropbox, Nextcloud,
  OneDrive, etc.) — see `architecture.md` for why.
- `linked_attachments` — optional: the folder your Zotero library links PDFs from
  (`baseAttachmentPath` in Zotero's settings). Leave the key out if you have no linked files;
  PDFs stored by Zotero are found under `zotero_data_directory` either way.
- `output_root` — where converted Markdown and the search index get written.

If you run this from more than one machine, name each machine's config
`config.<hostname>.json` (Python's `platform.node()`) instead of hand-maintaining separate
files — `zotero-pdf-text` picks the right one automatically. You can also point at any config
file explicitly via the `ZOTERO_PDF_TEXT_CONFIG` environment variable, which takes priority over
both the hostname-based file and the plain `config.json` fallback. This is the mechanism to use
when your config/data live somewhere other than next to this repo checkout.

Before running anything else, validate the config and environment:

```powershell
& $python -m zotero_pdf_text check-setup --config .\config.json
```

This is read-only and fast — it checks that the config parses, that `zotero_root`, `zotero_data_directory`,
`zotero.sqlite`, and a configured `linked_attachments` exist, that `output_root` exists (or is
creatable) and is writable, counts linked and stored PDFs (`pdf_attachments`), and reports which
optional extras (`mcp`, `zotero-write`) are installed.
Catching a bad path or a missing extra here takes seconds; catching it 40 minutes into a `dry-run`
or `convert-new` does not. Add `--require-mcp` before registering the MCP server: it also fails
if the `mcp` extra isn't installed, if no index generation is published yet (run `convert-new`),
or if the published index predates the current schema (run `rebuild-index --config`). Each failure
prints the exact recovery command.

## Register the MCP server

```powershell
& $python -m zotero_pdf_text install-mcp --config .\config.json
```

This resolves the current venv's `zotero-fulltext-mcp` executable, your config, and the FTS
database path, then prints a ready-to-paste `claude mcp add` command and a Codex
`config.toml` block — no manual path editing. Add `--apply` to also run the Claude Code
registration for you (falls back to printing the command if `claude` isn't on PATH). Re-running
`--apply` is safe: an identical user-scope registration is left unchanged, and a changed one (for
example a new `--config`, `--db`, or optional-tool flag) replaces the old entry, restoring it if
the new registration fails. To update a registration, rerun `install-mcp` with the new options
and `--apply`. Codex's
`config.toml` is never edited automatically; paste the printed block in yourself. `install-mcp`
does read it (`$CODEX_HOME/config.toml`, else `~/.codex/config.toml`, or `--codex-config PATH`)
and reports whether the existing Codex entry is current, missing, or differs in executable,
arguments, `enabled_tools`, `disabled_tools`, or `enabled`, including a second entry under the
hyphenated name. Per-tool approval overrides are yours and are not compared. A
project-scoped `.codex/config.toml` can override the user entry and is not checked; an
`omit_tools_from` setting is shown as a note, not as drift. After
changing the entry, restart Codex.

The generated registration enables the safe default MCP surface. To additionally expose the
local BibLaTeX export bridge, opt in at registration time with `--enable-bibtex`. It enables both
export routes: by citation key (needs Better BibTeX) and by item key (needs Zotero's local API,
no plugin; an entry can hold local file paths). Its endpoint (`--bibtex-endpoint`, which sets the
host and port for both) is fixed at server startup and must be a credential-free loopback HTTP
URL on Zotero's local port. The server itself enforces this boundary; the generated client tool list is only
deployment hygiene.

Conversion also records "timeout candidates" -- attachments whose primary extractor exceeded its
scaled timeout budget and fell back to plain-text extraction (see [Timeout Candidates](operations.md#timeout-candidates)). Listing
them (`list_timeout_candidates`) is always available; acting on one (skip permanently, or retry
with a longer budget) is opt-in:

```powershell
& $python -m zotero_pdf_text install-mcp --config .\config.json --enable-retry-timeout
```

This requires no optional extra -- retries use the same `pymupdf4llm`/`pymupdf` extractors as
ordinary conversion. The selected database must likewise be the sidecar index
governed by that config. The generated registration adds `skip_timeout_extraction` and
`retry_timeout_extraction`; both require their own literal `confirm` string and should be called
only after the user approves that specific decision.

Opening Zotero from the assistant is opt-in too, so it can start Zotero when a task needs it
instead of asking you to:

```powershell
& $python -m zotero_pdf_text install-mcp --config .\config.json --enable-zotero-launch
```

The registration adds `start_zotero`. It opens Zotero only when its local connector does not
answer, launches it detached from the MCP server (so it keeps running after the client exits),
waits up to 60 seconds for the connector, and never closes Zotero or writes anything. Pass
`--zotero-exe PATH` when Zotero is not in the default location below. Its MCP annotations do not
mark it read-only, because it starts a process, so some clients still ask before each call; allow
the tool in your client if you want it to run without asking.

Conversion also makes one automatic lower-concurrency retry when a child extractor
exits with Windows native crash status `0xC000070A`. The run summary separates
recovered, fallback-only, and still-failed retries. Ordinary errors and timeouts
do not trigger this retry.

Verify:

```powershell
claude mcp list
```

Check that `zotero-fulltext` is listed as connected. In other clients, inspect the MCP server status and tool list.

## Optional dependencies and upgrades

The `[mcp]` extra installs the server. A base install provides conversion and the CLI only.
Other extras are `[zotero-write]` for the audited write-plan workflow and `[test]` for development.
The ordinary `import-doi`, `find-pdf`, and `link-pdf` commands do not need `[zotero-write]`.
To add an extra to a uv tool or pipx install, install again with the full list of extras:

```console
uv tool install "zotero-fulltext-mcp[mcp,zotero-write]"
pipx install --force "zotero-fulltext-mcp[mcp,zotero-write]"
```

Run the line for your installer. In a virtual environment, the fallback, install with its
interpreter: `& $python -m pip install "zotero-fulltext-mcp[mcp,zotero-write]"`. If you installed
from Git, use the README's tagged command with `[mcp,zotero-write]` in place of `[mcp]`. In a
checkout, use `uv sync --extra mcp --extra test --locked` as appropriate.
Experimental `ocr-images` uses a local HTTP OCR service and needs no extra; see
[Image OCR](operations.md#image-ocr-for-equations-tables-and-figures).

Before upgrading on Windows, quit MCP clients using this server. A running
`zotero-fulltext-mcp.exe` can block installation. Upgrade a uv tool or pipx install with the
line for your installer:

```console
uv tool upgrade zotero-fulltext-mcp
pipx upgrade zotero-fulltext-mcp
```

For a virtual environment, install the chosen release with the same interpreter, for example
`& $python -m pip install --upgrade "zotero-fulltext-mcp[mcp]"`. Then run
`check-setup --config <absolute-config-path>` and follow any recovery
instructions. Read the [changelog](../CHANGELOG.md) for migrations. See
[upgrade troubleshooting](troubleshooting.md#updating-an-existing-install-with-write-extras-2026-07-15)
if an installation is left incomplete.

For editable installs, `git pull` alone does not update installed package metadata. Sync or
reinstall after pulling; `check-setup` reports an `install_version` warning when it detects
that the installed version differs from the checkout. For reproducible local development and testing,
use the locked environment in [Developer test setup](dev-test-setup.md).

## Cross-platform notes

- Zotero executable auto-detection (`--zotero-exe` default) and process-name checks
  (`ensure_zotero_running`, also behind `start_zotero`) are Windows-verified. macOS (`/Applications/Zotero.app/...`) and
  Linux (`/usr/lib/zotero/zotero`) defaults are best-effort, untested guesses — pass
  `--zotero-exe` explicitly if the default doesn't match your install.
- Most dependencies (`pyproject.toml`) are minimum-pinned (`>=`). Two are held to one major
  version, because a new major version changes behaviour the code relies on: the MCP SDK
  (`>=2.3,<3`) and pymupdf (`>=2.2,<3`), whose major versions produce different text and image
  crops from the same PDF. `uv.lock` pins exact resolved versions for reproducible installs —
  see [Developer setup](dev-test-setup.md).
- pymupdf 2.2 publishes wheels for Windows x64, Linux x86_64 and aarch64 (glibc) and macOS on
  Apple silicon only. Intel Macs, 32-bit Windows and musl-based Linux (Alpine) have no wheel and
  are not supported; pip would try to build pymupdf from source there.
