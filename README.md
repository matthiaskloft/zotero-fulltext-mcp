# zotero-fulltext-mcp

[![CI](https://github.com/matthiaskloft/zotero-fulltext-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/matthiaskloft/zotero-fulltext-mcp/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/matthiaskloft/zotero-fulltext-mcp?display_name=tag)](https://github.com/matthiaskloft/zotero-fulltext-mcp/releases)
[![PyPI](https://img.shields.io/pypi/v/zotero-fulltext-mcp)](https://pypi.org/project/zotero-fulltext-mcp/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

![zotero-fulltext-mcp: local full-text search for a Zotero library](docs/assets/zotero-fulltext-mcp-social-preview.svg)

Search and read the full text of your Zotero papers from an AI assistant. This project
converts your PDFs, stored by Zotero or linked, to Markdown and builds a local search index,
available through an MCP server for clients such as Claude Code and Codex.

## Quick start (plain Zotero)

A Zotero install without plugins is enough for the PDFs Zotero stores itself. You need
**Python 3.11 or later**, [uv](https://docs.astral.sh/uv/) and an MCP client such as Claude Code.

```console
uv tool install "zotero-fulltext-mcp[mcp]"
zotero-pdf-text setup
```

`setup` does the rest:

1. Reads Zotero's profile (never writes to it) to find your data directory, and writes
   `config.json` into the workspace `~/ZoteroFullText`.
2. Checks the setup, converts your PDFs into `~/ZoteroFullText/converted_text` and builds the
   search index. The first run can take a while.
3. Shows how many PDFs were indexed, why the others were left out, and where the full report is.
4. Registers the server with Claude Code as `zotero-fulltext`, **without asking first**, and
   prints the block to paste into Codex's `config.toml`. It does not edit the Codex config. Without
   the `claude` command, or with `--no-register`, it only prints the registrations.

Restart your assistant and ask about your papers.

`setup` can be run again at any time: it keeps your config, converts only new PDFs, and never
replaces an existing registration (it shows what differs and how to replace it). If Zotero's
profile names no usable data directory, or several, nothing is written; name the folder that holds
`zotero.sqlite` with `--zotero-data-dir`. `--workspace` chooses another workspace folder; pass it
on later runs too. `zotero-pdf-text init` takes the same two options and only writes the config.
`setup` exits with 1 if no PDF could be indexed, and 2 if a step failed; it then names the step and
the command to continue.

The sections from [Install](#install) on describe the same steps one by one.

## What you can do

- **Search across your papers' full text** and narrow results by author, title, citation key,
  abstract, Zotero tags or publication year. Match word beginnings (`psychometr*`), English word forms
  (`model` finds `models` and `modeling` with stemming on), or terms close together in any
  order (`near` mode). Leave reference lists out of a search, or search only reference lists to
  find the papers that cite an author or title.
- **Read the passages behind an answer**, search within one paper, and retrieve papers by
  their Better BibTeX citation keys, DOIs or ISBNs. Source locators let your assistant check that a cited
  passage has not changed.
- **Export BibTeX/BibLaTeX references** for the papers you use, with the export enabled and
  Zotero running: by Zotero item key through Zotero's local API, with no plugin, or by citation
  key with Better BibTeX.
- **Add papers by DOI and attach PDFs** through explicit CLI commands, using Zotero's PDF
  lookup, a direct PDF URL, or a local file with the recommended ZotMoov setup.
- **Keep a readable Markdown library** with extracted images, add new PDFs to the
  index, and check for missing or outdated conversions.
- **Search locally with Zotero closed** once the index is built. Your MCP client can give an
  assistant access to retrieved text without uploading the whole library.

Conversion and search read your Zotero library and write to a separate output folder.
Optional CLI commands can add items or attachments through Zotero; they are explicit actions.
The MCP server never writes to Zotero, and tools that change converted text are disabled by default.

> **Active development (0.x).** Releases may change commands or output formats. Read the
> [changelog](CHANGELOG.md) before upgrading. Converted text and the index can be rebuilt from
> your PDFs.

## Setup with plugins

Supported Zotero releases: 7.0 through 10.0.9; see the
[compatibility matrix](docs/zotero-compatibility.md) for what is schema-verified and live-tested.
`check-setup` and `library_status` report which Zotero last opened your database.

**PDFs stored by Zotero work without a plugin.** That is Zotero's default: the files sit in the
`storage` folder of your data directory, are read there and are never moved or changed. You can
then leave `linked_attachments` out of the config. Only stored PDFs of your personal library are
indexed, not those of group libraries; a file that Zotero has not downloaded to this computer is
reported as missing.

**For linked files, the recommended setup** is a personal Zotero library with linked PDF
attachments, managed by ZotMoov, plus Better BibTeX and Zotero's local API. This gives you an
everyday workflow for adding papers, organizing PDFs in your own folder, searching their text,
and exporting citations. Linked and stored PDFs are indexed side by side.

1. **Install [ZotMoov](https://github.com/wileyyugioh/zotmoov/releases/latest).** In its settings,
   set **Directory to Move Files To** to a dedicated PDF folder, choose **Move** as the file
   behavior, and enable **Automatically Move/Copy Files When Added**. Move creates linked
   attachments; Copy creates external backups rather than linked attachments. See the
   [ZotMoov settings](https://github.com/wileyyugioh/zotmoov/blob/master/docs/SETTINGS_INFO.md).
2. **Set Zotero's Linked Attachment Base Directory** to that same PDF folder under
   Settings → Advanced → Files and Folders. This lets Zotero resolve relative attachment paths;
   ZotMoov's destination setting controls where new files go. For existing stored PDFs,
   back up your library first, then use ZotMoov's **Move Selected to Directory** action.
3. **Install [Better BibTeX](https://retorque.re/zotero-better-bibtex/installation/)** for stable
   citation keys and BibTeX/BibLaTeX export by citation key.
4. **Turn on Zotero's local API**: Settings → Advanced → "Allow other applications on this
   computer to communicate with Zotero". The duplicate and existing-PDF checks then read live
   from Zotero without a plugin. On Zotero 10, also run `zotero-local-api authorize` once: it
   asks Zotero for write access through Zotero's own dialog (choose "Always Allow"). With that
   access, `zotero-write apply` and `link-pdf` change your library without any plugin;
   `import-doi` needs neither the key nor a plugin. `zotero-local-api status` shows what the running Zotero supports, and
   `zotero-local-api forget` deletes the stored key. See
   [local API write access](docs/operations.md#local-api-write-access-zotero-10).

Install each XPI in Zotero through Tools → Plugins → gear menu → Install Plugin From File.
`check-setup` reports, on its `write_path` line, how writes reach Zotero on your machine.

**Optional: the debug-bridge plugin.** A development plugin from the Better BibTeX project,
separate from the regular Better BibTeX installation. You need it only for:

- `find-pdf` (Zotero's "Find Available PDF"), `import-doi --with-pdf` (which runs it first, also
  with `--pdf-url`), and any `zotero-write` plan with a find-PDF row: such a plan goes through the
  plugin as a whole;
- writes on Zotero 8 and 9, which have no local API writes (writes on Zotero 7 are no longer
  supported);
- `link-pdf` with files over 15 MB, which it prefers over the local API.

To use it, install the [debug-bridge XPI](https://github.com/retorquere/zotero-better-bibtex/releases/tag/debug-bridge),
generate a token with `python -c "import secrets; print(secrets.token_urlsafe(32))"`,
set it as the String preference `extensions.zotero.debug-bridge.token` in Zotero's Config Editor,
and set the same value in the `ZOTERO_DEBUG_BRIDGE_TOKEN` environment variable. Restart Zotero.
Follow the [bridge setup guide](docs/debug-bridge-setup.md) for exact commands and a read-only
verification. The bridge can execute JavaScript inside Zotero; keep its token private.
Without the local API writes or the bridge, `zotero-write apply` writes a script for you to run in
Zotero by hand.

For multiple computers, use this split:

- **Zotero database and internal indexes:** keep the entire `zotero_data_directory` local on
  each computer, outside Dropbox, OneDrive, Nextcloud, or other sync folders. Use Zotero's
  own online sync for metadata, collections, tags, and notes. Syncing the database files
  directly risks corruption; see [Zotero's guidance](https://www.zotero.org/support/kb/data_directory_in_cloud_storage_folder).
- **Linked PDFs:** sync the separate `linked_attachments` folder with your preferred file-sync
  tool. Set Zotero's Linked Attachment Base Directory on each computer to its local copy.
  Zotero's online file sync does not transfer linked PDFs.
- **Converted text and this project's search index:** you can sync `output_root` separately.
  Choose one computer to run conversion and index updates, and let file sync finish before
  searching on another computer. A synced lock file cannot prevent simultaneous writers
  across computers. See [Multi-machine operation](docs/operations.md#multi-machine-write-lock).
  A sync client can transfer the index's small files without its large database, so keep the
  search index itself local:
  [how to build a local index](docs/architecture.md#keep-the-search-index-out-of-synced-folders).

Linked files are not supported in group libraries or Zotero's mobile apps; see
[Zotero's linked-file documentation](https://www.zotero.org/support/attaching_files#linked_files).

ZotMoov and Better BibTeX are recommended for this workflow. If you only want conversion and
search, of stored or linked PDFs, those plugins are optional.

## Install

You need **Python 3.11 or later** and an MCP client. Install from
[PyPI](https://pypi.org/project/zotero-fulltext-mcp/) with [uv](https://docs.astral.sh/uv/):

```console
uv tool install "zotero-fulltext-mcp[mcp]"
```

Alternatively, use [pipx](https://pipx.pypa.io/):

```console
pipx install "zotero-fulltext-mcp[mcp]"
```

Both put the `zotero-pdf-text` command on your PATH. If your terminal does not find it, run
`uv tool update-shell` or `pipx ensurepath` and open a new terminal. Do not register the server
through `uvx`: its environment is temporary, so `install-mcp` refuses it.

### Without uv or pipx

Create a dedicated virtual environment outside any folder you sync between computers.

Windows (PowerShell):

```powershell
$venv = "$env:USERPROFILE\.venvs\zotero_fulltext_mcp"
py -3.11 -m venv $venv
$python = "$venv\Scripts\python.exe"
& $python -m pip install "zotero-fulltext-mcp[mcp]"
```

macOS/Linux:

```bash
python3 -m venv ~/.venvs/zotero_fulltext_mcp
python=~/.venvs/zotero_fulltext_mcp/bin/python
"$python" -m pip install 'zotero-fulltext-mcp[mcp]'
```

To install from the tagged Git repository into that environment instead, you also need **Git**.

Windows (PowerShell):

```powershell
& $python -m pip install "zotero-fulltext-mcp[mcp] @ git+https://github.com/matthiaskloft/zotero-fulltext-mcp.git@v0.18.1"
```

macOS/Linux:

```bash
"$python" -m pip install 'zotero-fulltext-mcp[mcp] @ git+https://github.com/matthiaskloft/zotero-fulltext-mcp.git@v0.18.1'
```

Use a published tag from the [releases page](https://github.com/matthiaskloft/zotero-fulltext-mcp/releases).
The examples pin the version documented by this checkout. For reproducible installs and local
testing with `uv`, see [Developer setup](docs/dev-test-setup.md).

## Configure

This and the next two sections are the step-by-step way; [`setup`](#quick-start-plain-zotero)
does them in one command. `zotero-pdf-text init` writes the config below for you.

Create a workspace folder for this project's data and save a `config.json` there.
Start with the paths below, or use the [full example](config.example.json). Three are required;
leave out `linked_attachments` if you have no linked files. Replace the examples with
**absolute paths** on your computer; create the workspace folder, and the linked PDF folder if
you name one, before continuing.

```json
{
  "zotero_root": "C:/Users/you/ZoteroFullText",
  "zotero_data_directory": "C:/Users/you/Zotero",
  "linked_attachments": "C:/Users/you/ZoteroFullText/linked_pdfs",
  "output_root": "C:/Users/you/ZoteroFullText/converted_text"
}
```

| Setting | What to choose |
| --- | --- |
| `zotero_root` | The workspace folder you created for this project's data. |
| `zotero_data_directory` | Zotero's actual data directory, containing `zotero.sqlite`. Find it in Zotero's advanced settings. |
| `linked_attachments` | Optional. The PDF folder configured in ZotMoov and as Zotero's Linked Attachment Base Directory. A folder named here must exist. |
| `output_root` | A separate folder for converted Markdown, images, reports, and the index. |

On macOS/Linux, use paths such as `/home/you/ZoteroFullText` instead. Keep your real config
private and outside the source checkout. The commands below pass its path explicitly, so
neither the config nor your data needs to live beside the installed code.

## Build the index

The remaining examples use PowerShell. If you installed into a virtual environment, replace
`zotero-pdf-text` in them with `& $python -m zotero_pdf_text` (PowerShell) or
`"$python" -m zotero_pdf_text` (bash), using the `$python` variable from installation.
Set `$config` to the file you just created:

```powershell
$config = "C:\Users\you\ZoteroFullText\config.json"
zotero-pdf-text check-setup --config $config
zotero-pdf-text dry-run --config $config
zotero-pdf-text convert-new --config $config
zotero-pdf-text check-setup --require-mcp --config $config
```

In bash, set `config=/path/to/config.json` and use
`zotero-pdf-text <command> --config "$config"` for each command above and below.

`check-setup` checks paths and installed dependencies. `dry-run` writes a mapping report
without converting PDFs or changing Zotero. Inspect its summary; if it reports unmatched
PDFs or uncertain matches, follow [Library cleanup](docs/library-cleanup.md).
`convert-new` converts new, verified PDFs, stored or linked, and publishes the search index.
The first conversion can take a while; later runs add new papers.

Converted papers live under `output_root/library/`; reports are under `output_root/runs/`.
Repair, reconversion and timeout-retry commands stage in run folders, then publish accepted
Markdown and images into immutable library revisions with the index. Accepted reviews follow the same path
through `rebuild-index --manifest` or `update-index --manifest`; unaccepted files stay in quarantine.
For interrupted runs, selective repairs, and index maintenance, see
[Operations](docs/operations.md).

### Full-library reconversion jobs

Use a fresh `dry-run` mapping report to reconvert all verified PDFs in an isolated run.
Existing timeout/skip policies still apply. Unverified PDFs are excluded.

```powershell
zotero-pdf-text reconvert-library --config $config --mapping-report "path/to/mapping_report.csv" --background --publish
# Use the run_dir printed by the start command:
zotero-pdf-text reconversion-status --run-dir "path/to/run"
zotero-pdf-text reconvert-library --config $config --run-dir "path/to/run" --resume --background --publish
# Retry only index publication after a completed conversion:
zotero-pdf-text reconvert-library --config $config --run-dir "path/to/run" --publish-only --background
```

Each job stores its mapping and configuration snapshots, request settings, atomic `job.json`, append-only
`progress.log`, and existing conversion checkpoints under `output_root/runs/`.
Status reports the current attempt's processed count when available and recorded outcomes;
live checkpoint outcomes cover successful conversions, while the final manifest includes
failures and skips. A heartbeat older than 90 seconds is reported as `unresponsive`,
including on another machine reading synced output. Background startup acknowledges launch;
check status/logs for completion or failure. Foreground mode also logs to `progress.log`.

Without `--publish`, the job ends as `converted` and leaves the index unchanged.
Publication retains current records where the existing merge policy prefers them, preserves
the current chunk settings, and atomically publishes validated files and the successor index.
`--resume` uses the saved configuration, worker/timeout settings and validated checkpoints;
conversion and publication use the configuration snapshot, so later edits to the original config
cannot redirect a running job. The snapshot's checksum is checked at worker startup.
For existing jobs, `--run-dir` identifies the saved configuration; the original config file is
not required for resume or publication retry.
`--publish-only` requires that the last attempt finalized its manifest and never extracts PDFs.
An exclusive `attempt.lock` reserves a job before launch and prevents simultaneous resumes
from overwriting status. After a killed worker, confirm no worker is still running before
manually removing its stale `attempt.lock` and any shared pipeline lock to resume.
These commands are CLI features; they do not add MCP write tools or adopt older custom jobs.
If the child interpreter fails before the worker can initialize, status becomes `unresponsive`;
inspect `progress.log` before removing its reservation and retrying.

## Connect your assistant

Generate the registration after building the index:

```powershell
zotero-pdf-text install-mcp --config $config --enable-bibtex
```

This prints a Claude Code command and a Codex `config.toml` block with your environment,
config, and index paths already filled in:

- **Claude Code:** run the printed command, or rerun `install-mcp` with `--apply` to register it.
- **Codex:** paste the printed block into your user `config.toml`, replacing an existing entry
  for this server if present.

Restart your MCP client and check that `zotero-fulltext` connects and its tools are available.
`--enable-bibtex` adds citation export, which requires Zotero running. By item key (the
`parent_key` of a search result) it needs only Zotero's local API, no plugin; by citation key it
needs Better BibTeX. An entry exported by item key can hold local file paths, which your
assistant then sees. `--bibtex-endpoint` sets the host and port for both routes.
Omit that flag for search and reading alone. Add `--enable-zotero-launch` to let your
assistant open Zotero itself (the `start_zotero` tool) instead of asking you to; pass
`--zotero-exe PATH` if Zotero is not installed in the default location. The debug bridge is
used by the CLI and does not need to be registered as an MCP server.

Add `--enable-annotations` to let your assistant search your own highlights, underlines and
notes from Zotero's PDF reader (the `search_annotations` and `get_annotations` tools). They are
copied from a read-only copy of your Zotero database into a store beside the index, so run this
first and again whenever you want new annotations to show up:

```powershell
zotero-pdf-text refresh-annotations --config $config
```

`rebuild-index` and `update-index` take `--refresh-annotations` to do the same after publishing.
Your comments are private notes: the assistant reads them only when this flag is on.

For registration updates, optional OCR tools, and client configuration details, see
[Advanced setup](docs/advanced-setup.md).

## Everyday use

Try asking your assistant:

- “Find papers about measurement invariance and show the passages supporting your answer.”
- “Find papers by this author from 2018 to 2024.”
- “Read the methods section of the paper with citation key `smith2024`.”
- “Do I have the paper with DOI 10.1000/xyz123 indexed? Summarize its sample.”
- “Export the BibTeX entries for the papers we used.”
- “Which passages did I highlight in yellow about attrition?” (needs `--enable-annotations`)

Read the retrieved passages before relying on an answer. PDF extraction can lose equations
or misread scanned pages; equations that converted as images stay viewable through
`get_passage_image`. Passages give their physical PDF pages when they were recorded at conversion,
and `get_page` shows a whole page to check a quote. `get_section` returns the whole section around
a passage, to check it for conditions and exceptions (no index rebuild needed; each part's hash and
pages describe its whole stored chunk, and there is no hash for the combined text). Search covers the **converted index**, so a missing hit does not
prove a paper is absent from Zotero. Ask the assistant to check `library_status` when coverage
or freshness matters. The [MCP tool reference](docs/mcp-tools.md) explains retrieval,
source locators, citation handling, and guidance for agents.

After adding PDFs in Zotero (and, with ZotMoov, letting it finish moving them), update the index:

```powershell
zotero-pdf-text convert-new --config $config
```

With Zotero running, you can also import a paper by DOI. `--with-pdf` then asks Zotero to
find an available PDF, which needs the optional debug-bridge plugin:

```powershell
zotero-pdf-text import-doi --doi "<DOI>" --with-pdf --config $config
```

This command changes your Zotero library. If no PDF is found, attach one you can access
and rerun `convert-new`. If a bridge operation times out or reports `unknown` or `unsettled`,
check Zotero before retrying: it may already have made the change. See
[Adding papers and attaching PDFs](docs/debug-bridge-setup.md#adding-papers-and-attaching-pdfs)
for local-file and direct-PDF-URL workflows.

This server focuses on full-text search, plus your PDF annotations when enabled. For live
collections, notes, and metadata editing, you can pair it with a separate Zotero metadata MCP
server; that is optional for this setup.

Marker-based whole-paper reconversion has been removed, including the `[marker]` extra,
`reconvert-math` and `--enable-reconvert`. Existing conversions remain readable. If an older MCP
registration includes that flag or tool, regenerate it with `install-mcp` and update your client.
Normal PDF conversion, timeout retries and experimental local-service image OCR remain available.

## Further reading

- [Troubleshooting](docs/troubleshooting.md) — setup failures, upgrades, and extraction problems.
- [Operations](docs/operations.md) — CLI commands, resume, audits, repairs, and experimental image OCR.
- [MCP tool reference](docs/mcp-tools.md) — tool contracts and agent guidance.
- [Architecture](docs/architecture.md) and [data dictionary](docs/data-dictionary.md) — pipeline design and schemas.
- [Zotero compatibility](docs/zotero-compatibility.md) — supported Zotero releases and how they are verified.
- [Elicitation support](docs/elicitation-support.md) — how MCP clients answer approval forms (curation groundwork).
- [Contribution policy](CONTRIBUTING.md) — issues welcome; pull requests by invitation only.
- [Developer guide](docs/contributing.md) — development, test workflows, privacy checks, and repository history.
- [Releasing](docs/releasing.md) — maintainer release procedure.
- [Release review checklist](docs/release-checklist.md) — what an agent reviews before a release, by what changed.
- [Extraction run harness](docs/extraction-quality-plan.md#run-harness-e1e2-step-4) — `tools/run_extraction_pilot.py`, a
  benchmark tool for maintainers (not part of the installed package). It needs reviewed pilot expectations and the
  hash-pinned PDF cache, and writes its run record outside the repository.

For problems, use the
[bug report template](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/new?template=bug_report.yml).
Issues are public; remove private paper text, identifying metadata, local paths, and credentials.

## License

[MIT](LICENSE).
