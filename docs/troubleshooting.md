# Troubleshooting

Paths below use the same `$repo`/`$data` placeholders as `docs/operations.md` — substitute your
own repo checkout and `converted_text` location. Commands assume `$python` is set to your own
venv (see `docs/operations.md`) — not `.\.venv\...` inside the project folder, which is never
correct on any machine. After a uv tool or pipx install, `zotero-pdf-text <command>` replaces
`& $python -m zotero_pdf_text <command>`.

## Server Stops Starting After Registration Through uvx

Symptoms:

- The MCP client can no longer start `zotero-fulltext`.
- The registered command lies in uv's cache, in a folder such as `archive-v0`.

Older versions of `install-mcp` could register a server from a temporary `uvx` environment, which
uv may delete at any time. Install the server permanently, then register it again with the same
options (`--apply` replaces the Claude Code entry; for Codex, paste the new block):

```console
uv tool install "zotero-fulltext-mcp[mcp]"
zotero-pdf-text install-mcp --config <absolute-config-path> --apply
```

## `init` Or `setup` Finds No Data Directory, Or Several

Nothing is written, and the output lists the folders that were looked at. Take the folder shown in
Zotero under Settings → Advanced → Files and Folders → Data Directory Location (it holds
`zotero.sqlite`) and run:

```console
zotero-pdf-text setup --zotero-data-dir "<that folder>"
```

A custom data directory named by a profile but not present, for example on a disconnected drive, is
not replaced by `~/Zotero`: reconnect it, or name the folder to use. A kept
`~/ZoteroFullText/config.json` wins over `--zotero-data-dir`; edit it to change folders.

## `setup` Left The Claude Code Registration Unchanged

`setup` only adds a missing registration. When the existing `zotero-fulltext` entry has another
server command, index or config, it shows both values. To replace the entry, run the printed
`zotero-pdf-text install-mcp --config <path> --apply`, adding any optional flags you had (for
example `--enable-bibtex`).

## What Platform Support CI Actually Verifies

The [CI workflow](../.github/workflows/ci.yml) runs the full pytest suite on Windows, macOS, and
Linux for every push/PR, so that's the source of truth for whether the package installs and the
conversion/indexing/search logic works on a given OS. It does **not** verify Zotero executable
auto-detection or process-name checks (`ensure-zotero`) against a real Zotero installation on
macOS/Linux, since CI has no Zotero installed. Those remain best-effort defaults on non-Windows
platforms; pass `--zotero-exe` explicitly if `ensure-zotero` doesn't find your install.

## Zotero MCP Connection Refused

Symptoms:

- MCP tool returns connection refused.
- Zotero is closed.
- Stale `pyzotero-mcp` processes are running.

Steps:

1. Run `zotero-pdf-text ensure-zotero`.
2. Open Zotero manually once if Windows blocks first launch.
3. If MCP still fails, restart stale `pyzotero-mcp` processes.
4. Re-run the Zotero MCP search.

## MCP Server Shows Only A Closed Connection

Version 0.18.1 and earlier exit at startup when the published index is damaged, and the MCP
client shows only `CONNECTION_CLOSED` (or "connection closed"). Newer versions stay connected:
the tool call that needs the index answers an error that names the cause and the repair, and the
server writes one line with the same code and message to stderr when its startup check finds the
problem. Upgrade, or check
the index with `check-setup --require-mcp`. The server picks a repair up without a restart
(an older server that has exited must be restarted).

## SQLite FTS Missing, Pointer Invalid, or Schema Unsupported

### Database file missing, or schema unsupported

The MCP server answers `database_unavailable` ("the database file of the published full-text
index is missing") when the version folder named by `current.json` has lost only
`index.sqlite`, for example because a sync client transferred the small files and not the large
database. It answers `index_schema_unsupported` for a database of another schema or a file that
is not a SQLite database. For the missing database file, `check-setup --require-mcp` and
`search-fts` say that the database file is missing and name the same repair. Publish a fresh
version:

```powershell
& $python -m zotero_pdf_text rebuild-index --config .\config.json
```

This snapshots the current (or legacy) JSONL sidecar into a validated generation and atomically
repoints `current.json` at it. If the index lives in a synced folder, see
[Keep The Search Index Out Of Synced Folders](architecture.md#keep-the-search-index-out-of-synced-folders).

### Pointer invalid, or version missing or incomplete (`index_pointer_invalid`)

`current.json` is malformed, or the version folder it names is missing or incomplete. A plain
`rebuild-index` does **not** repair this, because it reads its source and chunk sizes through
the pointer. A corrupt or hand-edited `current.json` is never silently ignored in favor of stale
data.

1. Copy `index.jsonl` out of a version folder in `index\versions` to a place outside the index
   folder (usually the newest one: the names start with a UTC timestamp). Do this first:
   publishing removes the version folders that the new pointer does not name.
2. Rebuild from the copy, giving both chunk sizes:

```powershell
& $python -m zotero_pdf_text rebuild-index --config .\config.json --from-jsonl <copy of index.jsonl> --chunk-chars 1500 --overlap-chars 150
```

1500 and 150 are the defaults. If you built the index with other sizes, use yours; each version
folder's `artifact_manifest.json` records them. CLI commands such as `check-setup` and
`search-fts` name this same cause and repair.

A version that still has `index.sqlite` but lost `index.jsonl` or a readable
`artifact_manifest.json` can still be searched, but a plain `rebuild-index` fails and names the
same repair. Take the copy of `index.jsonl` from another version folder or a backup if this one
has none.

## Index Schema Unsupported After Upgrading (`source_sha256`, `indexed_at`)

Adding source provenance to index records changed the index schema. An index built before that
change is missing the `source_sha256` and `indexed_at` columns, and every reader fails loudly
rather than querying a schema it does not understand:

```
... is not a supported full-text index (missing: indexed_at, source_sha256).
```

Republish a generation from the current sidecar:

```powershell
& $python -m zotero_pdf_text rebuild-index --config .\config.json
```

A rebuild restores search immediately. The command above copies the current generation's JSONL
verbatim, so pre-upgrade records keep an empty `source_sha256` simply because they never had one.
`audit-library` counts those under `source_provenance_unknown` and cannot evaluate
`source_changed` for them; a low `source_changed` count then means *not measured*, not *not
drifted*.

Prefer that plain form over `rebuild-index --manifest <manifest.csv>` when provenance matters.
The manifest path rebuilds every record from the manifest, and a manifest row for an attachment
that was skipped rather than reconverted (`skipped_existing`) carries no source hash -- so a
manifest rebuild can *replace* recorded hashes with empty ones. Provenance is re-established for
an attachment when it is genuinely reconverted. Rows a resumed run reuses from its
`conversion_checkpoint.jsonl` are the exception: they keep the hash recorded at extraction time
(status `converted`), so only Markdown that predates the checkpoint, or was edited after it was
recorded, loses its hash this way.

## MCP Retrieval Reports `stale_locator`

A locator carries the hash of the converted text its offsets were measured against.
`get_fulltext_chunk` and `get_section` answer `stale_locator` when that text has been replaced
since the locator was issued -- by `ocr-images` or an ordinary reconversion of that attachment.
A `get_section` part's `chunk_sha256` (and `pdf_pages`) describe its whole stored chunk; there is
no hash for the combined text, and no rebuild is needed to use the tool.

Unlike the errors above, **nothing is broken and there is nothing to repair.** The index is
healthy; the cited passage simply no longer exists in the form it was cited. Search again for that
attachment and use the fresh locator the hit returns. There is no command to run.

Refusal is deliberate: retrieving the chunk at the same index out of replaced content would return
different text under a citation already formed, and no later check could detect that. If a caller
does not need the guarantee, omitting the hash retrieves unverified.

Two things make this fire more often than expected:

- **Document-level over-refusal.** `content_sha256` covers the whole converted document, so any
  reconversion invalidates a whole-document read even when the passage you cited did not change.
  Pass `chunk_sha256` with the `chunk_index` instead -- it refuses only the passage that actually
  changed. (For an exact `chunk_index`, `content_sha256` *alone* is refused as
  `invalid_content_sha256`, for the reason in the next item; sending it alongside `chunk_sha256` is
  fine, and the chunk hash decides.)
- **A locator held across a rebuild.** An ordinary `rebuild-index` from unchanged Markdown changes
  neither hash: chunking parameters are inherited from the current generation, so chunk boundaries
  and therefore chunk hashes are reproduced exactly. Passing `--chunk-chars` or `--overlap-chars`
  is the exception — it re-chunks the same text, so chunk hashes may change while `content_sha256`
  stays the same. Not all of them necessarily do: an overlap-only change leaves the first chunk
  untouched, and a document short enough to be a single chunk stays identical.

  Search again and use the new locator. Falling back to `content_sha256` is not an option here, and
  the server enforces that rather than trusting callers to know it: an unchanged document hash
  verifies the document's content but says nothing about what an old `chunk_index` now addresses, so
  after re-chunking the same index can select a different passage while the hash still matches. That
  would return other text under a citation you already formed *and report success* -- the exact
  failure this verification exists to prevent. So a document hash offered as the *only* check on an
  exact chunk is rejected up front as `invalid_content_sha256`, and the `stale_locator` refusal you
  get from `chunk_sha256` is the correct answer even though the document text never changed.

## Fresh Build Cannot Import the Converter or PDF Dependencies

Use the project environment configured as `$python`, not a system Python, a generic assistant
runtime, or a repository-local `.venv`. Confirm it before starting a long rebuild:

```powershell
& $python -c "import zotero_pdf_text, fitz, pymupdf4llm; print('converter environment ready')"
```

If this reports `No module named zotero_pdf_text`, `$python` points to the wrong environment. If
it reports a missing `fitz` or `pymupdf4llm`, install this project's runtime dependencies into the
selected environment before retrying. Do not start a second conversion while diagnosing the
environment: a pipeline lock prevents concurrent writers, but any partially created run directory
still needs to be kept separate from the next fresh run.

## Fresh Mapping Reports Many Unreadable Linked Files

`dry-run` can warn about linked attachment paths that no longer exist locally, for example after a
folder move or a library previously used on another computer. These paths are skipped; the mapper
can still finish and write `mapping_report.csv`. Inspect its classification counts before conversion
and continue only with `mapped_verified` rows. Do not edit the live Zotero database or bulk-change
linked files merely to silence these warnings; repair paths through Zotero when the attachments are
actually needed.

## A PDF Stored By Zotero Is Not Indexed

Run `dry-run` and look in that run's reports:

- `link_report.csv`, `stored_file_missing`: the file is not in `storage/<attachment key>/` on this
  computer. With Zotero set to download files as needed, open the PDF in Zotero once (or change the
  setting under Settings → Sync), then run `convert-new` again.
- `link_report.csv`, `stored_path_invalid`: Zotero's database holds a path that is not a single
  file name, which is never looked up. Re-attach the file in Zotero.
- `broken_report.csv`: the file is empty, unreadable or not a PDF.
- `mapping_report.csv`, `mapped_unverified` or `possible_mismatch`: the PDF's text does not
  confirm the Zotero entry; see [Library cleanup](library-cleanup.md).
- `summary.md` counts stored PDFs of group libraries, which are not indexed.

`check-setup` gives the totals in its `pdf_attachments` row.

## `import-doi` Returns No Item Key

`import-doi` prints `status`, `doi`, `title`, `item_type` (a Zotero type name such as
`journalArticle`), `key`, `key_source` and `keys`:

- `key_source: "created_item"` -- Zotero's connector imported the record with Zotero's own
  translator and returned the item's key.
- `key: null`, `key_source: "ambiguous"` -- the translator created more than one item with the
  DOI. `keys` lists all of them; check them in Zotero and decide which one is the paper (and
  whether to trash the others) before chaining `check-pdf`/`find-pdf`/`link-pdf`.
- `outcome: "error"` on stderr -- Zotero saved items, but none carries the DOI (`item_keys` lists
  them). Check them in Zotero; do not rerun.
- `outcome: "refused"` on stderr -- nothing was written. The usual causes: Zotero's window has a
  group library selected (select My Library or one of its collections), `--collection` names no
  collection or several (give the full `Parent/Child` path), or doi.org has no metadata record.

If Zotero does not answer the import, `import-doi` exits with `outcome: "unknown"`: Zotero may
still have created the item, and a second import would duplicate it. The command then looks the
DOI up once (read-only) and reports `found_key` if the item is there. Check Zotero for the DOI
before importing again; do not rerun `import-doi` blindly.

doi.org can transiently fail; retry once before assuming a DOI is bad.

To find the key, query the **live** `zotero.sqlite` (the one at `zotero_data_directory` in your
config) — not any other `zotero.sqlite` that might exist elsewhere in an old/backup location, which
can be stale and missing the newest items. The live DB is normally locked by the running Zotero
(`mode=ro` fails with "database is locked"); open it with `immutable=1` instead to bypass the lock
and WAL:

```python
import sqlite3
c = sqlite3.connect(
    "file:C:/path/to/zotero_data_directory/zotero.sqlite?immutable=1", uri=True)
q = ("SELECT i.key FROM items i "
     "JOIN itemData d ON d.itemID=i.itemID "
     "JOIN itemDataValues v ON v.valueID=d.valueID "
     "JOIN fields f ON f.fieldID=d.fieldID "
     "WHERE f.fieldName='DOI' AND v.value LIKE '%<doi-tail>%'")
print(list(c.execute(q)))
c.close()
```

Caveat: `immutable=1` ignores the WAL, so a very recently connector-created item may not appear
until Zotero checkpoints (usually visible within seconds in practice).

## `find-pdf` Reports A Missing Or Stale Attachment Key

`find-pdf` runs Zotero's "Find Available PDF" lookup and reports an `outcome` alongside the
older fields (`ok`, `found`, `attachment_key`, `error`). Only `outcome == "attached"` means
`attachment_key` is usable; `found: true` alone is not enough, because an `unsettled` result also
has `found: true`.

- `attached` -- `attachment_key` is the current attachment, observed after the lookup finished.
  With ZotMoov's auto-move enabled, Zotero first stores the download and ZotMoov replaces it
  `extensions.zotmoov.auto_process_delay` (default 5 s) later with a linked-file attachment under a
  new key. `find-pdf` predicts that move from ZotMoov's own conditions (auto-move on, file behavior
  `move`, a non-empty `dst_dir`, the file extension in `allowed_fileext` unless that list is empty,
  a stored rather than linked file), waits for it until the delay plus 5 s after the file was
  attached (at most 75 s into the run), and reports the new key with `moved: true` and
  `link_mode: "linked_file"`. `find-pdf` never triggers a ZotMoov move itself.
- `unsettled` -- a file was attached, but a predicted move was not observed before the wait ended
  (for example because Zotero was syncing, which makes ZotMoov postpone). `attachment_key` is
  empty and `attachments` lists only the last observed state. Do not rerun `find-pdf`, which could
  attach a second copy; check the item in Zotero (or with `check-pdf --key`) after a moment.
- `not_found` -- Zotero's resolvers found no openly available PDF. If an open-access copy exists
  (publisher OA page, arXiv, a repository), attach it from its direct PDF link with
  `link-pdf --key <ITEM_KEY> --url <direct-pdf-url>` (see below), or from a local copy with
  `link-pdf --key <ITEM_KEY> --file <path-to-pdf>`.
- `unknown` (`ok: false`) -- the debug-bridge call did not answer within 90 s. Zotero may still
  have attached a file, so the outcome is unknown: do not rerun `find-pdf`; check the item in
  Zotero (or with `check-pdf --key`) first.
- `error` (`ok: false`) -- the bridge was unavailable or the Zotero-side script failed; see
  `error`.

A `zotero-write apply` whose debug-bridge auto-run times out, or whose local API write got no
answer, likewise reports `auto_run_timed_out: true`: the plan may have been applied, so check
Zotero for the planned changes and do not rerun the apply or run the script by hand.

## `link-pdf --url` Or `import-doi --with-pdf` Did Not Attach A PDF

`link-pdf --key <ITEM_KEY> --url <direct-pdf-url>` downloads the file in Python, then stores it in
Zotero with `Zotero.Attachments.importFromFile` and waits for a ZotMoov auto-move the same way
`find-pdf` does. Read `outcome`:

- `refused_existing_pdf` -- the item already has a PDF attachment (checked live through
  debug-bridge, listed in `existing_pdfs`); nothing was downloaded. The check runs again after the
  download, so a PDF added meanwhile is refused too (the message then says nothing was attached).
  Pass `--allow-additional` only if you really want a second PDF.
- `error` with a URL message -- the link was refused before anything was attached: it is not
  `https`, contains a user name or password, resolves (directly or after a redirect) to a
  loopback, private, link-local or otherwise non-public address, or needs more than 5 redirects.
  These checks keep a link taken from paper text away from Zotero's local port and your network.
- `error` with "not a PDF" -- the server returned something that does not start with `%PDF-`,
  usually a publisher landing page, a login page or a cookie wall. Find the direct link to the
  PDF file itself; logins and cookies are not supported.
- `error` with a size message -- the file is larger than `--max-mb` (default 200).
- `attached` with `verified_hash: false` (`ok: false`) -- the attachment exists, but the file at
  its final path could not be read or its SHA-256 differs from the download. Check the attachment
  in Zotero; do not rerun, which would attach a second copy.
- `unsettled` / `unknown` -- as for `find-pdf` above: a file was, or may have been, attached. Do
  not rerun; check the item in Zotero (or `check-pdf --key`). A rerun would be refused anyway once
  the PDF shows up, because of the existing-PDF check.

The download is staged in a temporary folder that is always removed; if removal fails, `warning`
names the folder. Nothing is written to `output_root`.

`import-doi --with-pdf` reports each step in `steps` and the result in `pdf_outcome`:
`already_has_pdf` (nothing to do), `attached`, `not_found` (no `--pdf-url` was given; the
`pdf_message` names the `link-pdf --url` command), `unsettled`, `unknown`, `error`,
`refused_existing_pdf`, or `skipped_no_key` when the import produced no certain key
(`key_source` `ambiguous` or null). It stops at the first uncertain step and never retries.

## Stale Full-Text Index

Rebuild in this order:

1. `dry-run`
2. `convert-verified --resume`
3. `rebuild-index --manifest <that run's manifest.csv>`

`convert-verified --resume` refreshes YAML/front matter and manifest metadata
for existing Markdown files. It does not rerun PDF extraction, except for a file its
`conversion_checkpoint.jsonl` shows was extracted for a different attachment or source PDF and
has not been edited since. If such a file *was* edited, the row is reported as a `checkpoint
conflict` error and the file is left alone; rerun with `--force` to replace it.

Use `--force` only when the Markdown body itself should be regenerated:

```powershell
& $python -m zotero_pdf_text convert-verified `
  --mapping-report <mapping_report.csv> `
  --output-dir <existing conversion folder> `
  --resume `
  --force
```

## Stale Citation Keys Or Metadata

If `citation_key`, title, DOI, or creator metadata looks stale, run:

1. `dry-run`
2. `convert-verified --resume`
3. `rebuild-index --manifest <that run's manifest.csv>`

Force reconversion is not required for metadata-only changes.

### A key set in Extra is not used

Recent Zotero releases have their own Citation Key field. Better BibTeX 9 keeps its keys in that
field and fills it for every item. It ignores a `Citation Key: smith2024` line in Extra (tested with
Better BibTeX 9.0.77 on Zotero 8.0.4, 9.0.6 and 10.0.8). Lookups read the field first and Better
BibTeX exports its own key, so both show Better BibTeX's key, not the one in Extra.

To choose a key yourself, type it into the item's Citation Key field in Zotero; Better BibTeX keeps a
key set there. Then refresh the index as above. Lookups fall back to the Extra line only where the
field is empty, which with Better BibTeX 9 installed does not happen. See [Zotero compatibility](zotero-compatibility.md#better-bibtex).

## Failed PDF Extraction

The converter first tries `pymupdf4llm.to_markdown`. If that fails, it falls
back to `pymupdf.get_text`. Fallback files remain searchable but should be
spot-checked when quality matters.

## Unverified PDFs

The current trusted full-text baseline indexes only `mapped_verified` PDFs.
Review `mapped_unverified` rows with `verify-unverified`, then promote accepted
rows with `apply-verification`.

Do not edit the old mapping report and rerun `convert-verified` into an
existing verified output folder after adding newly verified rows. The four-digit
Markdown prefixes are row-order based, so inserted rows can shift filenames and
create duplicate or mismatched paths.

Accepted unverified rows should enter the trusted index through a combined
manifest produced by `apply-verification`. Use cheap-agent decisions only as
review input; keep ambiguous rows as `manual_review`.

## Ingest Approved Refuses To Run

`ingest-approved` is deprecated. Use:

```powershell
& $python -m zotero_pdf_text zotero-write plan --config .\config.json --input <candidates.jsonl> --output <write_plan.jsonl>
& $python -m zotero_pdf_text zotero-write approve --plan <write_plan.jsonl> --rows <row_numbers>
& $python -m zotero_pdf_text zotero-write validate --plan <write_plan.jsonl> --require-approved
& $python -m zotero_pdf_text zotero-write apply --plan <write_plan.jsonl> --approve --out-script <zotero_write_apply.js>
```

## Zotero Write Script Was Generated But Not Auto-Run

This is the expected v1 fallback when no supported local Zotero JavaScript
execution route is detected. Open Zotero and run the generated script with
`Tools -> Developer -> Run JavaScript`.

If Zotero reports a JavaScript error:

- Check that every `pdf_path` still exists locally.
- Check that exact Zotero keys in `target` still exist.
- Re-run `zotero-write validate --require-approved`.
- Recreate the plan from a fresh `dry-run` if Zotero changed since approval.

If an older generated script reports `items is not iterable`, regenerate the
script with the current `zotero-write apply` command. The duplicate check uses
Zotero's async item-list API and older script artifacts may not include that
fix.

`trash_item` sets Zotero's deleted flag. It does not permanently delete files or
records.

## Zotero Metadata Lookup Or PDF Search Fails

`metadata_strategy: "zotero_identifier"` imports the DOI with Zotero's own translators. On
Zotero 10 with write access, `apply` does this through Zotero's connector, as `import-doi` does:
a DOI doi.org does not know falls back to the supplied metadata with a `WARN` line; when doi.org
cannot be reached the row gets an `ERROR` and nothing is created, so apply the plan again once
the network is back; a group library selected in Zotero's window keeps the plan off the local API path before any
write (select My Library and apply again; with debug-bridge installed the script applies it
instead, into My Library). Otherwise the generated JavaScript uses a guarded Zotero internal
identifier-import call; if that API is unavailable or fails, the script falls back to the
supplied candidate metadata and reports a warning.

`pdf_strategy: "find_available_pdf"` uses a guarded
`Zotero.Attachments.addAvailablePDF` call. If Zotero does not expose that
function, the script reports an explicit error for that item. This is not an
indexing failure; it means the PDF must be added manually or linked with
`pdf_path`.

If ZotMoov is enabled, a found PDF may be moved/renamed after Zotero creates the
attachment. Run `dry-run` after ZotMoov finishes so the mapper sees the final
attachment path.

## Reference Index PDF Paths Do Not Resolve

Some external project reference indexes may point to stale relative PDF folders,
for example `docs\references\litreview\fulltexts\...`, while the actual PDFs
live elsewhere in another project's own tree (e.g. a sibling repository's
`litreview\fulltexts_pdf` folder). Resolve the actual absolute path for your
own setup before proceeding.

Before creating a Zotero write candidate, normalize the PDF path and confirm it
exists with `Test-Path`; `zotero-write validate --require-approved` will reject
missing local PDFs.

## Converted Output Paths Recorded By A Previous Machine

Index records store the absolute `markdown_path` written by whichever machine ran the
conversion, and converted Markdown embeds absolute image links the same way. Move the library —
a new machine, a renamed sync folder, a different cloud provider — and search keeps working
(the text lives in the index) while every recorded path silently stops resolving on disk.

`ocr-images` handles both cases: it re-roots a stale `markdown_path` by matching the deepest
suffix that exists under `output_root`, and it locates crop PNGs by filename against the images
directory derived from the Markdown's own location rather than trusting the embedded link. If
it reports that no matching file was found under `output_root`, the recorded path shares no
suffix with the current tree — check that `output_root` in your config points at the directory
that actually contains `markdown/` and `images/`.

Republishing the index from the current tree (`rebuild-index`) rewrites the
stored paths.

## Image OCR Runtime Is Unavailable

`ocr-images` and the `image-ocr runtime` row in `check-setup` report three distinct states, each
with its own fix:

- **"Ollama is not reachable at …"** — the server is not running, or is on a different host/port
  than the `image_ocr` block in your config. Start Ollama and retry.
- **"no `glm-ocr` model is installed"** — run `ollama pull glm-ocr:q8_0`.
- **"`glm-ocr:q8_0` is not pulled. Installed tags: …"** — a different tag of the same model is
  already present. Either pull the configured tag or set `image_ocr.model` to one listed.

The probe never runs an inference, so it stays fast even on a CPU-only machine where a real OCR
call takes minutes.

If OCR is slow on a machine with a GPU, run `ollama ps` while it works. A `CONTEXT` of 131072 or a
`PROCESSOR` column showing mostly CPU means the request carried no context size, as in versions
before `image_ocr.num_ctx` existed. With the default (16384), `glm-ocr:q8_0` should show about
2.4 GB on the GPU. On a GPU with less memory, lower `image_ocr.num_ctx`, keeping it above about
8,192.

## Better BibTeX Export Fails

`bibtex-export`, `bibtex-add`, and `export_bibtex_entries_by_key` with `citation_keys` require
Zotero with Better BibTeX running locally.

`export_bibtex_entries_by_key` with `parent_keys` needs no plugin, only Zotero running with its
local API on. Its errors:

- `integration_unavailable`, "Zotero is not running": start Zotero.
- `integration_unavailable`, "local API is off": turn on Settings > Advanced > "Allow other
  applications on this computer to communicate with Zotero".
- `integration_unavailable`, "no usable answer": Zotero timed out or answered unexpectedly; try
  again.
- `response_too_large`: ask for fewer keys.
- A key in `missing_parent_keys`: the item is in a group library or the trash, no longer exists,
  or has no bibliography entry.

If `lookup_citation_key` finds nothing and its `hint` says the index holds no citation keys,
export by `parent_keys` or look the paper up by DOI.

Check Better BibTeX:

```powershell
& $python -m zotero_pdf_text ensure-zotero
& $python -m zotero_pdf_text bibtex-check
```

The expected endpoint is:

```text
http://127.0.0.1:23119/better-bibtex/json-rpc
```

Use the default `Better BibLaTeX` translator for BibLaTeX projects. Use
`--translator "Better BibTeX"` only for classic BibTeX projects.

## Claude MCP Reports "Failed To Connect"

This can be a genuine broken registration, not just a sandbox artifact — check
both:

1. **Real breakage**: the registered `command` path points at a venv that
   doesn't work on this machine. This can happen if a venv created on one
   machine gets synced (e.g. via Dropbox/Nextcloud) into another machine's
   repo checkout under the same folder name — venvs contain a machine-specific
   absolute Python path and compiled dependencies, so a synced venv is
   non-functional on any other machine. Fix by re-running
   `zotero-pdf-text install-mcp --apply` (or applying its printed command)
   from the current machine's own working venv, then re-check:

   ```powershell
   claude mcp get zotero-fulltext
   ```

2. **Sandbox false negative**: Claude Code can also report `Failed to connect`
   when `claude mcp get` runs inside Codex's filesystem sandbox, because the
   health probe can't launch/read the project-local server normally. Re-run the
   health check from a normal terminal or with sandbox escalation before
   assuming the registration itself is broken.

## MCP Client Reports "Failed To Parse JSONRPC Message" Or A Write Tool Hangs

The stdio server reserves stdout for JSON-RPC. While it runs, the transport writes to a private
duplicate of the stdout handle, and everything else written to stdout -- `print()`,
`sys.stdout.buffer`, or the raw file descriptor, e.g. a dependency's diagnostic during a lazy
import -- is redirected to stderr, so a
non-JSON line on the protocol stream indicates an older install; update it. The project imports
PyMuPDF as `pymupdf` (not the deprecated `fitz` alias), which requires `pymupdf>=1.24.3`.

When `--enable-retry-timeout` is set, the server imports those tools'
conversion dependencies at startup rather than on the first call. On Windows, loading native
extensions such as numpy while the transport is blocked reading stdin can otherwise hang the first
write-tool call indefinitely. Startup with those flags is therefore a second or two slower.

## Zotero Sync Stalls With "Cannot Change Attachment LinkMode"

This can occur if you sync the same Zotero library across multiple machines via Zotero's own
account sync (zotero.org). It means the server already has a record under that item's key with
a different attachment link mode than the local one — Zotero's API can create or delete an
attachment record but never convert one type to another via sync. Fix: trash *and permanently
erase* the conflicting attachment (trash alone still fails, since it still pushes a blocked
update), then re-link the PDF fresh via `link-pdf` if it had a real parent item, so it gets a new
key with no stale server history.

## Installing / Registering On A New Machine — Known Roadblocks

Run `zotero-pdf-text check-setup --config .\config.json` first — it catches a bad path, a
missing `zotero.sqlite`, an unwritable `output_root`, or a missing extra in seconds, before any of
the roadblocks below have a chance to surface as a confusing mid-command failure.

Snags hit while installing the MCP server on a fresh Windows machine. All three
are now fixed as of the roadblock-fix pass below; kept here in case an older
checkout or a different platform still hits the underlying issue.

1. **Fixed.** `install-mcp --apply` used to print `'claude' was not found on
   PATH` even though `claude` worked in the same shell, because on Windows the
   Claude Code CLI is an npm shim (`claude.cmd`), not a `claude.exe`, and
   `subprocess.run(["claude", ...])` without `shell=True` does not resolve
   `.cmd`/extensionless shims the way an interactive shell does. `install-mcp`
   now resolves the executable via `shutil.which("claude")` first, which
   applies `PATHEXT` resolution the same way a shell would. If `which` still
   can't find it, the command reports the failure and falls back to the printed
   command for you to run manually — `--apply` remains a convenience, not the
   only path.

2. **Fixed.** `claude mcp add-json '<json>'` used to fail with `Invalid
   configuration: : Invalid input` under Git Bash / other POSIX shells, because
   the single-quoted JSON payload got mangled before `claude` saw it.
   `install-mcp` now prints (and applies) the equivalent positional form
   instead of JSON entirely, which is quoting-robust across PowerShell, cmd, and
   Git Bash alike:

   ```powershell
   claude mcp add --scope user zotero-fulltext `
     C:\path\to\venv\Scripts\zotero-fulltext-mcp.exe `
     -- --db <converted_text>\index\zotero_text_index.sqlite `
        --config <config path>
   ```

   The `--` separates the server executable from the flags passed to it, and the
   resulting stdio registration is identical to the old `add-json` one.

3. **Fixed.** `pytest` used to not be installed by `pip install -e .[mcp]`,
   since the `[mcp]` extra pulls only runtime deps — `python -m pytest -q` would
   fail with `No module named 'pytest'` in a fresh MCP-only venv. A `test` extra
   now bundles it: install with `pip install -e .[mcp,test]` before running the
   suite. Expected result: `107 passed`.

### Updating An Existing Install (2026-07-13)

Snags hit while updating an existing install to the latest version (2026-07-13). Still open
unless marked fixed:

4. **Fixed.** Editable installs go stale silently. `pip show zotero-fulltext-mcp` can report an
   old version (e.g. `0.1.0`) even after the source repo has advanced past it (e.g. to `0.2.0`),
   because editable-install metadata is only refreshed on reinstall, not on `git pull`.
   `check-setup` now reads the checkout the install itself records (its `direct_url.json`, never
   the working directory) and warns `install_version` with the exact reinstall command when that
   checkout's `pyproject.toml` declares another version. Pinned, non-editable installs are not
   compared against any checkout. The warning never fails the command.

5. **TODO.** `claude mcp list` reports a generic `Failed to connect` for the `zotero-fulltext`
   server regardless of root cause — a broken/stale install and a missing FTS index (i.e. the
   conversion pipeline was never run for the given `--db` path) look identical from that output.
   The server's stdio entrypoint could fail fast with a clearer stderr message when `--db` points
   to a nonexistent file or an empty index (e.g. "no FTS index found at <path> — run
   `zotero-pdf-text convert` first"), so the failure is actionable instead of generic.

6. **Partially fixed.** Duplicate Zotero attachments inflate the fulltext index. Found 2026-07-15
   while auditing conversion timeouts: 70 Zotero parent items have 2+ linked PDF attachments (mostly
   the same paper saved twice under slightly different filenames — a trailing `2`/`3`/`4`, or a
   legitimate copy alongside a `z-lib.org` copy), producing 77 redundant converted/indexed rows out
   of 1604 (~4.8%). `find-duplicate-attachments` (see `docs/operations.md`'s "Duplicate Attachment
   Cleanup") now covers the safe subset: byte-identical duplicates within the same Zotero item,
   auto-resolved only when exactly one filename lacks a trailing numeric suffix, written as a
   `trash_item` write-plan gated by the existing `zotero-write approve`/`validate --require-approved`/
   `apply --approve` flow — nothing is ever removed without that explicit approval step. Groups that
   aren't byte-identical (same paper re-extracted from a different mirror/OCR pass, near-identical
   text) or where the "keep" filename can't be picked unambiguously (3+ attachments, genuinely
   different editions) are still a per-item judgment call and are reported as ambiguous rather than
   guessed — see `ambiguous_duplicate_groups.csv` in the command's output directory.

### Updating An Existing Install With Write Extras (2026-07-15)

Snags hit while reinstalling the stable venv to the latest version and adding the `zotero-write`
extra (marker deliberately excluded). All still open unless noted.

6. **Detected, recovery is manual — Windows: the console-script `.exe` is locked while the MCP
   server is running.** `pip install -e .[...]` into the stable venv fails partway with
   `[WinError 32] The process cannot access the file ... zotero-fulltext-mcp.exe ... used by
   another process`. Claude Code and Codex keep `zotero-fulltext-mcp.exe` processes alive for
   the registered server, and on Windows pip cannot replace the script shim while it executes.
   Worse, pip has already uninstalled the old dist-info by the time it hits the lock, leaving the
   package **half-uninstalled** (`pip show` reports no version) plus a leftover
   `~otero_fulltext_mcp-<ver>.dist-info` directory in `site-packages`.

   `check-setup` reports running server processes as `running_server` (a warning when the install
   is also stale, since that is when you are about to reinstall). It never stops them. Safe
   upgrade sequence:

   1. Quit the MCP clients (Claude Code, Codex, ...) so no `zotero-fulltext-mcp.exe` is left
      running; `Get-Process zotero-fulltext-mcp -ErrorAction SilentlyContinue` should print nothing.
   2. Reinstall with the command `check-setup` printed, for example
      `& $python -m pip install -e "<repo>[mcp,zotero-write]"`.
   3. Rerun `check-setup`; `install_version` should report the source version.

   Recovery from an install that already failed this way:

   ```powershell
   Get-Process zotero-fulltext-mcp -ErrorAction SilentlyContinue | Stop-Process -Force
   & $python -m pip install -e "<repo>[mcp,zotero-write]"
   # then remove the stray leftover if present:
   Get-ChildItem <venv>\Lib\site-packages -Filter "~*" -Directory | Remove-Item -Recurse -Force
   ```

   Claude Code respawns the server from the freshly installed exe on next use.

7. **Fixed.** `install-mcp --apply` used to fail with
   `MCP server zotero-fulltext already exists in user config` when the server name was already
   registered. It now reads the existing user-scope entry from Claude Code's config
   (`~/.claude.json`, or `$CLAUDE_CONFIG_DIR/.claude.json`) and:
   - reports that the registration is current and changes nothing if it already matches;
   - otherwise runs `claude mcp remove --scope user <name>` and then `claude mcp add`, so
     repointing `--config`/`--db` or changing optional tools is a single command:

     ```powershell
     & $python -m zotero_pdf_text install-mcp --config <new config path> --apply
     ```
   - if that `add` fails, re-adds the previous entry with `claude mcp add-json --scope user` and
     says so; if the restore also fails, it prints the exact `add-json` command to run manually.

   Only the user-scope entry with the given `--server-name` is touched. Optional tools come only
   from the flags you pass, so rerun with the same `--enable-*` flags to keep them enabled.

8. **Fixed.** Only `install-mcp` used to auto-resolve the config; every other subcommand defaulted
   to a literal `config.json` next to cwd instead of calling `resolve_config_path()` (env var →
   `config.<hostname>.json` → `config.json`). A config kept outside the checkout (e.g.
   `~/.config/zotero_fulltext_mcp/config.json`) was **not** auto-found by those commands even
   though the MCP server found it — you had to pass `--config <abs path>` explicitly or set
   `ZOTERO_PDF_TEXT_CONFIG`. All subcommands' `--config` defaults now call `resolve_config_path()`.

9. **TODO — `config.<hostname>.json` uses `platform.node()` (the hostname), not the username.**
   A per-machine config named after the OS user (e.g. `config.<username>.json`) is silently
   ignored by `resolve_config_path()` because it looks for `config.{platform.node()}.json`. On a
   box where the hostname (`WORKSTATION-01`) differs from the username (`jsmith`), a
   `config.jsmith.json` never auto-resolves and the registration has to bake in an explicit
   `--config`. Confirm the expected filename with
   `python -c "import platform; print('config.'+platform.node()+'.json')"`.

10. **Marker reconversion was removed.** The `[marker]` extra, `reconvert-math` command and
    `--enable-reconvert` server flag are no longer supported. Remove that flag from existing
    registrations and regenerate their tool lists with `install-mcp`. Historical converted text
    remains readable. Normal conversion, timeout retries and local-service `ocr-images` remain
    available without Marker.
