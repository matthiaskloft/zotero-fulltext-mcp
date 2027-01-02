# Operations

Paths below use two placeholders — substitute your own:

- `$repo` — where you cloned this repository (e.g. `C:\Users\you\GitHub\zotero_fulltext_mcp`).
- `$data` — your `converted_text` output location, i.e. `config.output_root` from your own
  `config.json` (e.g. `C:\Users\you\ZoteroFullText\converted_text`).

```powershell
Set-Location $repo
$python = C:\Users\you\.venvs\zotero_fulltext_mcp\Scripts\python.exe
```

`$python` is the interpreter of a virtual environment install. After a uv tool or pipx install,
`zotero-pdf-text <command>` replaces `& $python -m zotero_pdf_text <command>`.

The venv should live **outside** `$repo` (see README's "Install" section) — a venv contains a
machine-specific absolute path and compiled dependencies, so keeping it inside a repo you might
sync or re-clone elsewhere just creates dead weight.

## Init And Setup

```console
zotero-pdf-text init [--workspace DIR] [--zotero-data-dir DIR]
zotero-pdf-text setup [--workspace DIR] [--zotero-data-dir DIR] [--no-register]
```

`init` writes `<workspace>/config.json` (default workspace `~/ZoteroFullText`) from Zotero's
profile, and keeps an existing one. `setup` does that, then the setup check and `convert-new`, and
registers Claude Code without asking; it never replaces an existing registration. Run it again
after a failed step, or to convert new PDFs. If none or several Zotero data directories are found,
name one with `--zotero-data-dir`. Details:
[what `init` and `setup` do](advanced-setup.md#what-init-and-setup-do).

## Setup Check

```powershell
& $python -m zotero_pdf_text check-setup --config .\config.json
```

Read-only and fast: validates that the config loads, that `zotero_data_directory`,
`zotero.sqlite`, and `linked_attachments` (only when configured) exist, that `output_root` exists
(or is creatable) and writable, and reports Python version and which optional extras (`mcp`,
`zotero-write`) are installed. The optional `pdf_attachments` row gives the number of linked PDFs,
stored PDFs, stored files missing on disk (personal library) and stored PDFs in group libraries.
It is OK whenever the database could be read: with Zotero set to download files as needed,
missing files are normal. It also reports `zotero_version`: which Zotero last opened the database and whether
that schema is verified (see [Zotero compatibility](zotero-compatibility.md)). That check reads a
throwaway copy of `zotero.sqlite` and only warns. `zotero_local_api` reports whether a running
Zotero answers on its local API, its release (`X-Zotero-Version`) and whether it accepts writes
(Zotero 10 and later); it also only warns, since the pre-write checks fall back to debug-bridge
or a copy of the database. `write_path` (also a warning only) says how writes reach Zotero:
Zotero 10's local API with stored write access, or the optional debug-bridge plugin (checked by
running a harmless `return true` when `ZOTERO_DEBUG_BRIDGE_TOKEN` is set), or neither, in which
case `zotero-write apply` writes a script to run by hand. It also says whether `find-pdf`, which
still needs debug-bridge, works. Exits non-zero if any required check fails. Optional extras are informational by
default — pass `--require-mcp` to fail if `mcp` isn't installed. Add `--json` for machine-readable
output. Run this first on a new machine or after editing `config.json`, before `dry-run` or any
conversion command.

## Zotero Preflight

```powershell
& $python -m zotero_pdf_text ensure-zotero
```

Use `--require-connector` when an automation should fail if Zotero's local
connector endpoint is unavailable.

## Mapping

```powershell
& $python -m zotero_pdf_text dry-run --config .\config.json
```

The mapper reads a copied Zotero database and writes reports under
`converted_text\runs\<date>_<time>_dry-run`. It maps linked PDFs and the personal library's stored
PDFs (`storage/<attachment key>/<file name>` in the data directory). Stored PDFs that are missing
or have an unusable path are listed in `link_report.csv`, empty or unreadable ones in
`broken_report.csv`.

## Conversion

`convert-verified` (and `convert-new`) write each verified paper to the canonical library:
one folder per attachment, with Markdown at `library\<attachment-key>\<attachment-key>.md` and
images in `library\<attachment-key>\images\`. The run folder `runs\<date>_<time>_convert-verified\` holds the
manifest, checkpoint and summary. A row whose identity is not verified, and every row of
`convert-sample` and `verify-unverified`, still writes into its run folder.

Provenance reconversion, index repair and `retry-timeout` extract into isolated run folders.
On successful index publication, accepted conversions live in immutable library revisions:
`library/<key>/versions/<generation>/<key>.md`, with sibling `images/` and measured page maps.
`rebuild-index --manifest` and
`update-index --manifest` also publish accepted review output there. Unaccepted review files
remain in quarantine. Run manifests and checkpoints keep their original paths for resume;
the published index points to the library copy. `--keep-current` retains better extractions
without replacing their files.

Library replacements are staged before the index is built and validated. Publication installs
the new revision without changing any older files, then commits the index pointer. Readers of
either generation therefore retain matching Markdown and images, including before recovery
after a crash. An error removes only unpublished revisions. The next writer cleans up an
interrupted publication according to whether the pointer committed. Keep the publish journal
and its generation directory until recovery finishes.

Published library revisions are retained even when index-generation retention removes their
originating generation: newer indexes can still reference them. No revision pruning is performed.
Existing root-level `<key>.md` and images remain unchanged; use `library/catalog.md` or the
indexed Markdown path to locate the current conversion.

A library file is shared by every run, so a new run treats one it did not record itself with
care. It is reused unchanged when the published index already holds exactly that file and the
source PDF still has the hash it was extracted from; otherwise it is re-extracted, and the old
file stays until the new one is complete. Rerunning `convert-verified` over an already indexed
library therefore re-extracts only papers whose PDF or Markdown changed. Two rows of one
mapping report with the same attachment key are both refused, because they would write the same
file. A row that fails leaves no images behind in the library.

Normal resume mode reuses existing Markdown bodies and refreshes YAML front
matter plus manifest metadata from the latest mapping report. Use this after
Zotero metadata changes, including updated citation keys, and to continue an
interrupted run in the same `--output-dir`.

Each finished row is recorded in the run's `conversion_checkpoint.jsonl` as soon
as its Markdown is published, and a progress line such as
`[12/340] ABCD1234: converted [pymupdf4llm.to_markdown]` is printed to stderr. On
resume, rows whose checkpoint entry still matches the attachment, source and
Markdown file are reused without re-extraction and keep the source hash recorded
at extraction time, so the rebuilt manifest and summary match an uninterrupted
run. In a run folder, existing Markdown without a matching entry stays
`skipped_existing` with unknown provenance (library files follow the rule above); Markdown that the checkpoint shows was extracted for another
attachment or source is re-extracted, unless it was edited since it was recorded:
that conflict keeps the file and reports the row as an error until you rerun with
`--force`. See the data dictionary's *Conversion
Checkpoint* section for the exact rules.

```powershell
& $python -m zotero_pdf_text convert-verified `
  --config .\config.json `
  --mapping-report $data\runs\2026-06-02_145352_dry-run\mapping_report.csv `
  --output-dir $data\runs\2026-06-01_032323_convert-verified `
  --resume
```

Default worker count is `max(1, CPU cores - 4)`, capped at 2 on Windows because
parallel native PDF extraction can crash on some systems. Use `--workers` to override.
If an extractor exits with Windows status `0xC000070A`, conversion makes one retry
pass after the main pool drains, with fewer workers (at most 2). This includes
attachments that initially produced only fallback text. A successful primary retry
replaces that fallback; a failed retry keeps any usable Markdown and images. With
one worker, no lower-concurrency retry is possible. The run summary reports retry
attempts and outcomes separately from timeout and other errors.

Force reconversion reruns PDF extraction and overwrites existing Markdown only
after extraction succeeds:

```powershell
& $python -m zotero_pdf_text convert-verified `
  --config .\config.json `
  --mapping-report $data\runs\2026-06-02_145352_dry-run\mapping_report.csv `
  --output-dir $data\runs\2026-06-01_032323_convert-verified `
  --resume `
  --force
```

## Managed Index Generations

The output root has four folders, and every publication rewrites a `README.md` at its top that
explains them:

- `library/<attachment-key>/` holds initial `<attachment-key>.md` and `images/` files, plus
  accepted replacements under `versions/<generation>/`. The index references the exact conversion
  it was built from. `library/catalog.md` (clickable) and
  `library/catalog.csv` (spreadsheet) list every indexed paper by citation key, year, authors and
  title, with links relative to the catalog, so they open the right file on any machine the
  folder is synced to.
- `index/` holds the search index: `current.json` names the live folder in `index/versions/`.
  Do not rely on a sync client to copy it; see
  [Keep The Search Index Out Of Synced Folders](architecture.md#keep-the-search-index-out-of-synced-folders).
- `runs/` holds one folder per command run, named `<date>_<time>_<command>` (for example
  `2026-10-10_141500_dry-run`): mapping snapshots, conversion manifests, and the Markdown of
  papers not written to `library/`. A repair plan and its conversion share one folder,
  `runs/<plan-id>/` with the conversion in `conversion/`.
- `review/` holds the lists waiting for a decision: `timeout_candidates.jsonl`,
  `orphan_candidates.jsonl` and `timeout_skip_list.json`.

A published index can refer to
Markdown in several conversion runs. To find the folders that actually supply the
current and previous indexes, run:

```powershell
& $python -m zotero_pdf_text output-status --config .\config.json
```

Add `--list-files` to show every referenced Markdown file, or `--json` for structured
output. When a legacy path is a directory junction, the report shows both its physical
folder and the path stored in the index. Existing `runs/`, `verified/`, `samples/`, and
`unverified_review/` paths may still be referenced by published indexes. The command
does not move, replace, or delete files. An older run folder is not automatically
obsolete just because a newer run exists.

The derived index (JSONL sidecar plus SQLite FTS database) is published as immutable
*generations* under `$data\index\generations\<generation-id>\`, each containing `index.jsonl`,
`index.sqlite`, and an `artifact_manifest.json` with checksums, record/chunk counts, and the
chunking parameters used. `$data\index\current.json` is the single, atomically replaced pointer
that names the current generation; readers (the MCP server, `search-fts`, `get-fulltext`,
`index-stats`) follow it automatically. A failed or interrupted build can never take the
published index offline: the pointer only moves after the new generation validates, and the
previous generation is retained for rollback. Older generations are swept automatically after a
successful publish, so disk use stays bounded at roughly two full copies.

`rebuild-index` builds and publishes a complete generation. With `--manifest` it rebuilds from
one conversion manifest; with `--from-jsonl` (or no source argument) it snapshots an existing
JSONL — the default picks the current generation's JSONL when one exists, else the legacy
`zotero_text_index.jsonl`:

```powershell
& $python -m zotero_pdf_text rebuild-index --config .\config.json
```

A manifest-only rebuild contains exactly the rows that manifest converted: every paper that
failed in it, and every record another workflow added, drops out of search. After reconverting a
whole library, add `--keep-current` so those papers keep their current record (and stay
searchable) until a later run converts them. It also keeps a current record over a manifest row
for the same PDF (same source hash) that was extracted less well: a `retry-timeout` primary
extraction over a fallback, or a previously enriched result over either. The output reports how many
records were kept as `kept_from_current`:

```powershell
& $python -m zotero_pdf_text rebuild-index --config .\config.json `
  --manifest $data\runs\<date>_<time>_convert-verified\manifest.csv --keep-current
```

For every subsequent manifest (new items, promoted `apply-verification` rows, etc.), use
`update-index` instead — it starts from the current generation, adds only rows whose
`zotero_attachment_key` isn't already indexed, and publishes the successor generation:

```powershell
& $python -m zotero_pdf_text update-index `
  --config .\config.json `
  --manifest <new-or-promoted>\manifest.csv
```

To publish improved text for attachment keys already in the index, pass `--replace-existing`
with the new conversion manifest. Existing keys are replaced only when the row is a completed
(`converted`) verified conversion, its parent and PDF path match the indexed record,
its Markdown front matter names that attachment, and its recorded source hash still matches the
PDF. `skipped_existing` and failed rows cannot replace indexed text. Duplicate attachment keys
in the input manifest are rejected. A new conversion run directory is supported; the replacement
record points to its immutable library revision. The command reports `added_records`, `replaced_records`,
and `skipped_records`;
without the flag, `update-index` remains add-only and reports zero replacements.

```powershell
& $python -m zotero_pdf_text update-index `
  --config .\config.json `
  --manifest <reconversion-run>\manifest.csv `
  --replace-existing
```

If either command (or the machine) dies mid-publication, the next write command recovers
deterministically from the publish journal: it either completes the interrupted publication of
the already-validated generation or rolls it back, and readers meanwhile keep resolving the
previous complete generation. It does so before reading the current index, so its own result
builds on the recovered generation; `rebuild-index`, `update-index`, `convert-new` and `setup`
print `Recovered: ...` to stderr when they acted. Nothing needs manual recovery.

### One-time migration from the legacy layout

Earlier versions maintained `zotero_text_index.jsonl`/`.sqlite` directly in `$data\index\` via
the now-removed `build-index`/`append-index`/`build-fts` commands. The managed pointer is now
the *only* index location readers accept — an unmigrated root fails loudly until you run
`rebuild-index` once (it snapshots a legacy JSONL into the first managed generation when one
exists). Existing MCP registrations keep working unchanged after that: the registered `--db`
path acts as the index-root anchor whose sibling `current.json` is resolved per request. The
legacy files are left in place untouched; delete them manually once you've confirmed search
works. Third-party tools that read the SQLite file directly must follow `current.json` to the
generation database it names.

### Adding stored Zotero fields and extraction-quality scores

An index built before roadmap step S3 opens normally: the new fields read as empty and
`library_status` reports `schema_current: false`. A rebuilt index whose records were never
refreshed has `schema_current: true` but `zotero_metadata_populated: 0`. To populate them without reconverting anything,
rebuild once with a Zotero metadata refresh:

```powershell
& $python -m zotero_pdf_text rebuild-index --config .\config.json --refresh-zotero-metadata
```

The command copies `zotero.sqlite` through the same verified, non-writing snapshot the audit uses
and merges item type, abstract, venue, volume/issue/pages, date, publisher, place, ISBN/ISSN, URL,
language, tags and structured creators into each record by parent key. Zotero, the PDFs and the
Markdown are not touched; the result is staged and published as a new generation like any other
rebuild. The summary reports how many records matched a Zotero parent (`zotero_metadata.matched`)
and how many did not (their stored fields are kept). `update-index` accepts the same flag.
Extraction-quality scores need no flag: every rebuild recomputes them from the stored Markdown.

Without the flag a rebuild from the current generation copies its JSONL, so stored fields survive.
A rebuild from a conversion manifest (`--manifest`) carries no Zotero fields; add the flag.
`list-degraded-records` prints the records labelled `degraded` or `unusable` as an OCR or
reconversion worklist.

### Rolling back a bad publish

`current.json` records both `current_generation` and `previous_generation`. To roll back, edit
`current.json` to swap the previous generation into `current_generation` (or re-run
`rebuild-index --from-jsonl $data\index\generations\<previous-id>\index.jsonl`). The previous
generation's files are still on disk — only the two newest generations are retained, so roll
back before publishing again.

## Provenance Reconversion

Indexed records converted before the pipeline recorded `source_sha256` (or reused through
`skipped_existing`) carry no hash of the PDF their text came from; `library-status` and
`audit-library` count them as `source_provenance_unknown`, and `source_changed` can never fire
for them. **An ordinary `rebuild-index` does not backfill this.** It copies records (or rebuilds
them from a manifest) without ever hashing a PDF, and it must not: today's PDF is not evidence of
what an older extraction read, so pairing old text with a new hash would be false assurance.
The migration path is to extract the text again and record the hash measured around that
extraction.

1. Take a fresh mapping snapshot with `dry-run`, so identity decisions and paths are current.
2. Plan. This is read-only -- it reads the published generation, the mapping snapshot and a
   temporary copy of the Zotero database, and writes only the plan files:

   ```powershell
   & $python -m zotero_pdf_text plan-provenance-reconvert `
     --config .\config.json `
     --mapping-report $data\runs\<date>_<time>_dry-run\mapping_report.jsonl
   ```

   It writes `$data\provenance-reconvert\<plan-id>\plan.json` and `plan.csv` and prints one
   count per bucket. Buckets are exclusive and checked in this order:

   | Bucket | Meaning | What to do |
   | --- | --- | --- |
   | `membership_unchecked` | Zotero's database could not be read. | Close Zotero or wait for sync, plan again. |
   | `not_in_zotero` | Zotero no longer lists the attachment. | Nothing to reconvert (`audit-library` reports it `orphaned_index`). |
   | `identity_uncertain` | Duplicate index records, a relink to a different PDF, a current Zotero path that does not resolve to a file (e.g. a group library's `storage:` attachment), no or ambiguous mapping row for the indexed PDF, a mapping identity other than `mapped_verified` + `verified`/`fulltext_verified`, or a parent mismatch. The row's `reason` says which. | Resolve the identity first; never reconverted automatically. |
   | `missing_pdf` | The PDF the record was indexed from is not on disk. | Restore or relink it, `dry-run`, plan again. |
   | `eligible` | Verified identity, same PDF as the indexed record, file present. | Apply. |

   The estimate (`eligible_rows`, `source_bytes`, `pages`, `rows_without_page_count`) sizes the
   reconversion before anything runs. The plan total always equals `source_provenance_unknown`
   for the same generation.
3. Apply, in batches if you like:

   ```powershell
   & $python -m zotero_pdf_text apply-provenance-reconvert `
     --config .\config.json `
     --plan $data\provenance-reconvert\<plan-id> `
     --limit 200
   ```

   `--keys K1 K2 ...` restricts the selection to named eligible rows. The command takes the
   pipeline write lock, first finishes or rolls back any interrupted index publication, then
   re-checks each selected row against the *current* generation: a record that already has a
   hash is `already_resolved`, one whose Markdown, parent or source path changed since planning
   is `plan_stale` (plan again), and a vanished PDF is `missing_pdf`. It also re-reads Zotero's
   attachment inventory (from a temporary copy, as the plan does) and marks a row
   `zotero_changed` if Zotero no longer lists the attachment, files it under another parent, or
   links it to a different or unresolvable PDF; it checks this again after conversion, before
   publishing. If the inventory cannot be read, nothing is converted or published. The remaining rows are converted with the ordinary converter into
   `$data\runs\<plan-id>\conversion\`, with the usual conversion
   checkpoint, and each Markdown file is numbered by its plan position so every batch shares
   that directory without collisions. The run directory belongs to one plan: the first apply
   writes `provenance_plan.json` into it, and another plan (or a copy of this plan elsewhere)
   is refused. Only rows that completed, carry a hash measured around
   their extraction, and pass the same validation as `update-index --replace-existing`
   (verified identity, same parent and PDF path, PDF unchanged since extraction, front matter
   naming the attachment) are published, together, as one successor generation. A row that
   failed to convert (`conversion_failed`) or failed validation (`rejected`) keeps its old
   indexed record verbatim. Each invocation appends its per-row outcomes to the plan's
   `apply_log.jsonl`.
4. Repeat step 3 until `remaining_eligible` is 0; failed rows are retried on each invocation. If
   an invocation is interrupted, nothing is published, and simply running it again reuses the
   checkpointed extractions instead of repeating them. Afterwards `library-status` no longer
   counts the published records as provenance-unknown.

Do not delete `runs\<plan-id>\conversion\` after applying: the published
index now points at the Markdown in it. `output-status` lists it like any other conversion run.

## Index Repair

`audit-library` reports drift; `plan-index-repair` and `apply-index-repair` resolve it one record
at a time. Rebuilding the index from a single run's manifest is not a repair: it drops every
record that run did not produce. The repair path instead edits the current generation's records
in place and carries every other record over verbatim.

1. Take a fresh mapping snapshot with `dry-run`.
2. Plan. Read-only, with the same inputs and rules as `audit-library`:

   ```powershell
   & $python -m zotero_pdf_text plan-index-repair `
     --config .\config.json `
     --mapping-report $data\runs\<date>_<time>_dry-run\mapping_report.jsonl
   ```

   Add `--full` to re-hash every source PDF, as `audit-library --full` does. The plan is written
   to `$data\index-repair\<plan-id>\plan.json` and `plan.csv`; the console shows each group's
   count and, per reason, a count and at most five example keys. Every indexed attachment with a
   finding lands in exactly one group:

   | Group | When | Fix |
   | --- | --- | --- |
   | `safe` | Only `metadata_changed`: Zotero's title/DOI/citation key differ from the record. The identity is verified, the parent item and linked PDF are unchanged, the Markdown still matches its indexed hash, the PDF (hashed by the plan, not taken from the snapshot) still matches the indexed `source_sha256`, and Zotero did not blank a value the record has. A record with no indexed source hash can still be refreshed: its text's provenance stays exactly as unknown as it was. | Copy Zotero's current title/DOI/citation key onto the record. Text, Markdown path and hash, source hash, extraction tool and `has_math` are kept, so enriched (for example math-OCR) text survives. The Markdown file is not rewritten. |
   | `reconvert` | `stale_markdown` or `source_changed` (including a PDF the plan finds changed although the snapshot's hash did not show it), no citation value was blanked in Zotero, and the record passes the provenance-reconversion eligibility rule (Zotero lists it under the same parent and linked PDF, the PDF is present, exactly one `mapped_verified` + `verified`/`fulltext_verified` mapping row). | Re-extract the PDF into the plan's run directory and replace the record through the validated replacement path, with Zotero's current title/DOI/citation key exactly as Zotero holds them (a value cleared in Zotero is not revived from the snapshot). Enrichment is not carried over: the old text no longer describes the source. |
   | `review` | Anything else: `membership_unchecked`, `orphaned_index`, `duplicate_key`, `mapping_ambiguous`, `unverified_indexed`, `missing_source`, `missing_markdown`, `source_unchecked`, a stale or changed record the eligibility rule refuses (for example a `manual_accepted` identity or a relink), a parent change, or a blanked metadata value. The row's `reason` says which. | Never applied automatically. Resolve it (restore the file, verify the identity, re-run `dry-run`) and plan again. |

   Attachments with findings but no index record (for example `unindexed`) are only counted:
   they are new conversions (`convert-new`), not index repairs.
3. Apply. Nothing is applied without an explicit selection:

   ```powershell
   & $python -m zotero_pdf_text apply-index-repair `
     --config .\config.json `
     --plan $data\index-repair\<plan-id> `
     --group safe
   ```

   `--group` (repeatable: `safe`, `reconvert`) selects whole groups, `--keys K1 K2 ...` selects
   named safe/reconvert rows (a review key is reported `not_eligible`), and `--limit N` caps the
   safe/reconvert rows applied in this invocation. The command takes the pipeline write lock,
   finishes or rolls back any interrupted publication, then re-checks each row: against the
   current generation (a record changed since planning is `plan_stale`, an already repaired one
   `already_resolved`), the files on disk (the Markdown of a safe row must still match its hash
   and its PDF the indexed source hash, else `source_changed`; a reconvert row's PDF must
   exist), and a fresh read of Zotero (a different parent, linked PDF, or title/DOI/citation
   key than the row would publish is `zotero_changed`). If Zotero's database cannot be read,
   nothing is applied. Reconvert rows are converted with the ordinary, checkpointed converter
   into `$data\runs\<plan-id>\conversion\` and judged by the same validation as
   `update-index --replace-existing`; after conversion Zotero is read again and every row's PDF
   and citation metadata re-checked, so nothing stale is published.
   All accepted repairs are published together as one new generation; everything else is kept
   exactly as it was. Each invocation appends its per-row outcomes to the plan's `apply_log.jsonl`.
4. Removals. An `orphaned_index` record (Zotero no longer lists the attachment) is the one
   review decision the command can carry out, and only per key:

   ```powershell
   & $python -m zotero_pdf_text apply-index-repair --config .\config.json --plan $data\index-repair\<plan-id> --remove-keys K1 K2
   ```

   Only rows the plan marks `removable` (orphaned, one index record, Zotero readable when
   planned) are accepted, and each is dropped only if a fresh read of Zotero still does not list
   it. Only the index record goes: the Markdown and any PDF stay on disk. Removing missing-PDF,
   missing-Markdown or uncertain-identity records is not supported.

If an apply is interrupted before the new generation's pointer swap, the previous generation
stays current and fully usable, and nothing is lost: run the same command again (completed
reconversions are reused from the run directory's checkpoint). After a successful apply,
rerunning it reports every row `already_resolved` and publishes nothing, and a new
`audit-library` run reports the repaired attachments `current`. As with provenance
reconversion, do not delete `runs\<plan-id>\conversion\` after reconverting: the
index points at the Markdown in it.

## Unverified PDF Review

Use this when a dry run reports `mapped_unverified` rows. The command converts
only those rows into a quarantine review folder, compares Zotero metadata
against full Markdown text, and writes deterministic decisions plus bounded
agent batches.

```powershell
& $python -m zotero_pdf_text verify-unverified `
  --config .\config.json `
  --mapping-report $data\runs\2026-06-02_145352_dry-run\mapping_report.csv
```

Before converting, this command checks the sidecar full-text index (default
`$data\index\zotero_text_index.jsonl`, override with `--index-jsonl`) and skips any attachment key
already present there — whether it originally landed as `mapped_verified` or was promoted later via
`apply-verification`, it's already resolved, so it is never reconverted or rescored again.
Otherwise every `dry-run`/`verify-unverified` cycle would re-run full-text review on the same
already-resolved rows forever, since `mapper.py`'s classification is re-derived from filename/path
signals alone and has no memory of past promotions. This check is fail-open, same as
`timeout_skip_list.json`: a missing or corrupt index just means nothing is skipped, not a
conversion failure.

Outputs are written under
`converted_text\runs\<date>_<time>_verify-unverified`:

- `markdown\`: quarantine Markdown for candidate PDFs.
- `manifest.csv`: conversion manifest for the reviewed candidates.
- `review.jsonl` and `review.csv`: decisions, confidence, metadata, paths, and evidence snippets.
- `agent_batches\*.jsonl`: ambiguous rows for cheap LLM subagents.
- `agent_review_prompt.md`: strict prompt and output schema for subagents.
- `verification_summary.md`: decision counts.

Resume a review folder without reconverting existing Markdown:

```powershell
& $python -m zotero_pdf_text verify-unverified `
  --config .\config.json `
  --mapping-report $data\runs\2026-06-02_145352_dry-run\mapping_report.csv `
  --output-dir $data\runs\<date>_<time>_verify-unverified `
  --resume
```

After deterministic review and optional cheap-agent review (merge agent
`reviewed_*.jsonl` decisions into a copy of `review.jsonl` first — overlay `decision`/`confidence`
onto rows the agent actually resolved, leave the rest `manual_review`), promote accepted rows into
a manifest. Omit `--base-manifest` here: this only needs to produce the *new* rows to add, not a
prepended copy of the entire existing library.

```powershell
& $python -m zotero_pdf_text apply-verification `
  --review $data\runs\<date>_<time>_verify-unverified\review_merged.jsonl `
  --output-manifest $data\runs\<date>_<time>_verify-unverified\promoted_manifest.csv `
  --min-confidence 0.92
```

Then publish the promoted manifest into the main index with `update-index` (see "Managed Index
Generations" above) rather than rebuilding from it with `rebuild-index --manifest`.
`update-index` skips rows whose attachment key is already indexed, so candidates that turn out
to duplicate an already-trusted record are dropped rather than overwriting the trusted one.

Note: agent-assigned confidence is a coarser, more conservative scale than the deterministic
rule engine's (which reserves 0.93+ for its own accepts) — a `min-confidence` tuned for
deterministic rows can silently exclude genuine agent accepts. Check the agent output's confidence
values before picking a threshold rather than reusing 0.92 by default.

## Timeout Candidates

Every conversion command (`convert-verified`, `convert-sample`, `verify-unverified`, etc.) records
a "timeout candidate" whenever the primary extractor (`pymupdf4llm.to_markdown`) genuinely times
out on a PDF, whether or not the plain-text fallback then succeeds. Candidates accumulate in a
persistent master file at `$data\review\timeout_candidates.jsonl`, deduped by
`zotero_attachment_key` with a `status` of `pending`, `skipped`, or `resolved` and an
`occurrence_count` that increments on repeat timeouts. A later automatic conversion run never
reopens a `skipped`/`resolved` entry.

There is no dedicated CLI command to list pending candidates — read
`$data\review\timeout_candidates.jsonl` directly (filter for `"status": "pending"`), or use the
always-on MCP tool `list_timeout_candidates`, or check `timeout_candidates.csv` next to any
individual run's `manifest.csv` for that run's candidates only. The JSONL records the historical
timeout attempt; the MCP tool also reports what the current index holds (`current_index_state`)
and treats a pending candidate whose attachment has since been indexed with structured text
(recovered by a later conversion and publication) as resolved, so check it before retrying.
Structured text that predates the timeout does not count. See the data
dictionary's "Timeout Candidates" section.

Resolve a pending candidate one of two ways. Permanently skip the primary extractor for it (no
code change needed):

```powershell
& $python -m zotero_pdf_text retry-timeout `
  --config .\config.json `
  --key <attachment_key> `
  --skip `
  --reason "confirmed to exceed even the scaled timeout cap"
```

This records the decision in `$data\review\timeout_skip_list.json`; future conversions of that attachment
go straight to the plain-text fallback. Or retry with a longer budget:

```powershell
& $python -m zotero_pdf_text retry-timeout `
  --config .\config.json `
  --key <attachment_key> `
  --retry
```

This defaults to the candidate's `suggested_next_timeout_seconds` (2x the last attempted budget,
capped at 6h); override with `--timeout-seconds` or `--multiplier` (hard-capped at 24h even by
explicit request). A successful retry converts into a fresh, isolated run directory, then
publishes the accepted Markdown and images into an immutable library revision together with a successor
managed index generation, marking the candidate `resolved`. A failed
retry leaves the published index and the candidate's status untouched. Requires the managed
index layout (run `rebuild-index` once to migrate).

Both the skip list and the master candidates file are fail-open: a missing or corrupt file just
means no entries are skipped/reported, same as the drawing-density scan used to scale timeouts in
the first place.

The MCP server exposes the same skip/retry workflow via `skip_timeout_extraction`/
`retry_timeout_extraction`, opt-in via `--enable-retry-timeout` on `install-mcp`/`mcp_server`, each
gated behind its own literal `confirm` string. See `README.md`'s "Tool contract" section and
`docs/data-dictionary.md`'s "Timeout Candidates" section for the full schema.

## Orphan-Parent Discovery

Use this when a dry run reports `orphan_pdf` rows for PDFs with generic, publisher-generated
filenames (`1-s2.0-S0022-...-main.pdf`, `downloaded.pdf`) — dry-run's own metadata-candidate
matching only compares filename against title, so these never get a chance to match by content.
This command is explicit opt-in, not part of `dry-run`, since it opens every orphan PDF and scans
every candidate Zotero item without a working PDF attachment (no PDF attachment row at all, or one
whose recorded path no longer resolves to a real file on disk):

```powershell
& $python -m zotero_pdf_text find-orphan-parents `
  --config .\config.json `
  --mapping-report $data\runs\2026-06-02_145352_dry-run\mapping_report.csv
```

Only `high`-confidence pairings are reported (`classify_identity` itself considers the match
verified — a DOI exact match, or a strong title match corroborated by author/year). A fuzzy title
match alone isn't reported: real-library testing showed that's mostly noise, since a short, generic
title from an edited volume's individual chapter entries ("Citations", "Index", "Preface") scores a
trivially high fuzzy title match against almost any PDF's text even though `classify_identity`
never verifies it.

Outputs are written under `converted_text\runs\<date>_<time>_find-orphan-parents`:

- `orphan_candidates.csv` / `.jsonl`: this run's plausible (orphan PDF, candidate parent) pairings.

Findings are also merged into a persistent, deduped master file at
`converted_text\review\orphan_candidates.jsonl` (see `docs/data-dictionary.md`'s "Orphan Candidates"
section for the full schema and dedup key). Review a `pending` entry's `confidence_tier`,
`title_score`, `author_evidence`, `year_evidence`, and `observed_dois`, then resolve it:

```powershell
& $python -m zotero_pdf_text orphan-candidate --config .\config.json `
  --orphan-sha256 <sha256> --parent-key <parent_key> --skip --reason "not the same paper"
```

or, once confirmed and attached via the existing `link-pdf` command:

```powershell
& $python -m zotero_pdf_text link-pdf --config .\config.json --key <parent_key> --file <orphan_pdf_path>
& $python -m zotero_pdf_text orphan-candidate --config .\config.json `
  --orphan-sha256 <sha256> --parent-key <parent_key> --mark-resolved
```

`orphan-candidate --mark-resolved` only records the decision — it never calls `link-pdf` or
otherwise touches Zotero itself.

## Duplicate Attachment Cleanup

Use this when a dry run's mapping report shows a Zotero item with 2+ PDF attachments (linked or stored) and
you suspect some are redundant copies of the same file (a trailing `2`/`3`/`4` in the filename, or
a copy fetched from a different source). This command only ever considers **byte-identical**
duplicates (same SHA-256) — near-identical copies re-extracted from a different mirror/OCR pass,
and groups of 3+ attachments where the "keep" file can't be picked unambiguously, are reported but
left for manual review; see `docs/troubleshooting.md` item 6 for why that's a deliberate scope cut,
not a missing case.

```powershell
& $python -m zotero_pdf_text find-duplicate-attachments `
  --config .\config.json `
  --mapping-report $data\runs\2026-06-02_145352_dry-run\mapping_report.csv
```

Within a group of attachments sharing the same parent and file hash, the group is auto-resolved
only when exactly one member's filename has no trailing-suffix reading at all, and every other
member's filename, with a trailing suffix stripped (`...Regularization2`, `...Regularization 1`,
`...Regularization (1)`), matches that one filename exactly — that one is kept, the rest are
proposed for removal. A title that happens to end in a digit (`...Phase 2.pdf`) is not enough on
its own to call it "suffixed": the stripped form has to match another file in the same group, so a
digit that's actually part of the title just leaves the group ambiguous rather than picking the
wrong file to keep. A group with zero or multiple candidates without any suffix reading, or where a
suffixed name doesn't actually extend the unsuffixed one, is written to
`ambiguous_duplicate_groups.csv`/`.jsonl` instead.

Outputs are written under `converted_text\runs\<date>_<time>_find-duplicate-attachments`:

- `duplicate_groups.csv` / `.jsonl`: resolved groups (parent key, citation key, sha256, which
  attachment is kept, which are proposed for removal).
- `ambiguous_duplicate_groups.csv` / `.jsonl`: groups that need a human to pick which to keep.
- `duplicate_trash_plan.jsonl`: a `trash_item` write plan for every proposed removal, in the same
  format `zotero-write plan` produces.

This command never touches Zotero. Nothing is removed until you run the plan through the existing
approval-gated write workflow:

```powershell
& $python -m zotero_pdf_text zotero-write validate --plan $data\runs\<date>_<time>_find-duplicate-attachments\duplicate_trash_plan.jsonl
& $python -m zotero_pdf_text zotero-write approve --plan $data\runs\<date>_<time>_find-duplicate-attachments\duplicate_trash_plan.jsonl --rows 1-77
& $python -m zotero_pdf_text zotero-write validate --plan $data\runs\<date>_<time>_find-duplicate-attachments\duplicate_trash_plan.jsonl --require-approved
& $python -m zotero_pdf_text zotero-write apply --plan $data\runs\<date>_<time>_find-duplicate-attachments\duplicate_trash_plan.jsonl `
  --approve --out-script $data\runs\<date>_<time>_find-duplicate-attachments\trash.js
```

See "Approval-Gated Zotero Writes" below for what `apply` actually does (generates/runs a Zotero
script; deleted attachments go to Zotero's trash, not straight to disk deletion).

## SQLite FTS

The FTS database is built as part of every managed generation — see "Managed Index Generations"
above; there is no separate FTS build command anymore. Every staged database passes a `PRAGMA
integrity_check`, checksum validation, and a duplicate-attachment-key check before the pointer
moves; a crash, kill, or failed check during a rebuild leaves the previous generation in place
and still queryable.

The read commands below take `--db` as an index-root anchor: the `current.json` next to it is
the only way an index is located, and a missing pointer is a hard error naming `rebuild-index`
(there is no standalone-database fallback). An invalid pointer, or a version that is missing or
incomplete, is an error that names the repair; see
[Troubleshooting](troubleshooting.md#sqlite-fts-missing-pointer-invalid-or-schema-unsupported).

Search:

```powershell
& $python -m zotero_pdf_text search-fts `
  --db $data\index\zotero_text_index.sqlite `
  --query "item response theory" `
  --limit 10
```

The default `--search-mode all_terms` requires every normalized query term. Use
`--search-mode any_terms` as a broader fallback, or `--search-mode phrase` to require the
normalized words in order. Search results report the effective mode; JSON output also includes an
explicit `no_results` flag. Each JSON result also includes `matched_fields` and
`markdown_sha256`; these are intentional additive fields in the CLI contract. The parser accepts
up to 1,000 query characters, 20 normalized terms, and 64 characters per term. CLI searches
accept at most 100 results; the MCP server further caps requests at 20 results.

Field and year filters: `--author`, `--title` and `--citation-key` each require all their words
in that field (whole words, case- and diacritic-insensitive; `--author` matches every creator role),
and `--year-from` / `--year-to` bound the publication year inclusively (records without a plain
four-digit year are excluded). `--abstract` requires all its words in the paper's Zotero abstract
(papers without one never match). `--tag` requires a Zotero tag containing its words in order,
as whole words within one tag (automatic tags count); repeat it to require several tags. With a
field filter the query matches body text only and `--query` may be omitted; a year filter alone
is rejected. `--abstract` and `--tag` need an index built by 0.18.0 or later; on an older one
(`abstract_search: false` in `index-stats`) they exit with status 2 and a message asking for a
plain `rebuild-index`. Invalid input prints a message to stderr and exits with status 2. See "SQLite FTS" in
`docs/data-dictionary.md` for the exact semantics.

`--reference-lists` chooses whether reference lists (bibliographies) are searched: `include`
(the default) searches everything, `exclude` leaves them out (what papers say), and `only`
searches just them, so a query for an author's name finds the papers that cite that author. `only`
needs `--query` and matches body text only. On an index built without section roles, `exclude`
searches everything, and `only` exits with status 2 and a message asking for a plain
`rebuild-index`.

```powershell
& $python -m zotero_pdf_text search-fts --db $data\index\zotero_text_index.sqlite `
  --author "Doe" --query "heuristics" --year-from 1970 --year-to 1985
& $python -m zotero_pdf_text search-fts --db $data\index\zotero_text_index.sqlite `
  --tag "item response theory" --query "measurement invariance" --reference-lists exclude
```

Fetch bounded text:

```powershell
& $python -m zotero_pdf_text get-fulltext `
  --db $data\index\zotero_text_index.sqlite `
  --attachment-key RM4KYL8Y `
  --max-chars 12000
```

Index statistics (what the published generation holds -- **not** what share of the Zotero
library is indexed; use `audit-library` for that):

```powershell
& $python -m zotero_pdf_text index-stats `
  --db $data\index\zotero_text_index.sqlite
```

The output names the generation it read, so two runs taken across a re-publish are
distinguishable. `coverage-report` still works as a deprecated alias: it warns on stderr --
so `--json` output on stdout stays parseable -- and names v0.7.0 as the release that removes
it. Update any script or MCP client registration that still uses the old spelling before
upgrading past v0.6.x.

Audit the library for drift (read-only; moves and rewrites nothing, and reads a temporary copy
of `zotero.sqlite` rather than the live file):

```powershell
& $python -m zotero_pdf_text audit-library `
  --config .\config.json `
  --mapping-report $data\runs\<date>_<time>_dry-run\mapping_report.jsonl
```

The audit consumes an existing `dry-run` snapshot, so produce one first if none is current. Add
`--full` to also hash every source PDF from disk. Without it `source_changed` is still
evaluated, against the hashes the mapper recorded during `dry-run`, so the default mode is
current as of that snapshot rather than blind; anything the snapshot cannot answer for is
counted as `source_unchecked` rather than assumed current. Add `--status <name>` to list only
items holding a given status, or `--output <path>` to write the full JSON report.

If Zotero's database cannot be read, the audit completes but answers no membership question:
every attachment is reported `membership_unchecked` and `inventory_error` states why. Close
Zotero and re-run if the reason is an unstable snapshot; a long sync can keep the database
moving for longer than the audit is willing to retry. Reading Zotero costs a copy of
`zotero.sqlite` and its sidecars plus a hash of both sides, so budget roughly four times the
database size in I/O per audit on a large library.

An attachment can hold several statuses at once, so the reported counts overlap and do not sum
to the attachment total. See the Library Audit section of `docs/data-dictionary.md` for what each
status means.

`library-status` is the same comparison reported as counts only, without the per-item evidence:

```powershell
& $python -m zotero_pdf_text library-status `
  --config .\config.json `
  --mapping-report $data\runs\<date>_<time>_dry-run\mapping_report.jsonl
```

It takes the same `--config`, `--mapping-report` and `--full` arguments and costs the same, since
it runs the same audit. Use it for "is my library still in shape", and `audit-library` when you
need to know which attachments are behind a count.

The two status commands answer different questions and are not interchangeable. `index-stats`
describes what one published index generation holds. `library-status` describes whether the
source library still matches it. An index row count is not library coverage: an attachment
Zotero holds but that was never converted contributes to neither the numerator nor the
denominator of anything `index-stats` prints.

## Better BibTeX For LaTeX

LLMs should use the `citation_key` from full-text search results in LaTeX, then
export the exact Better BibTeX entry when the key needs to be added to a
project bibliography. Without Better BibTeX, most records have no citation key: the MCP tool
`export_bibtex_entries_by_key` then takes the search results' `parent_key` values as
`parent_keys` (see [MCP tools](mcp-tools.md)). The CLI commands below need Better BibTeX.

Check that Zotero and Better BibTeX are reachable:

```powershell
& $python -m zotero_pdf_text ensure-zotero
& $python -m zotero_pdf_text bibtex-check
```

Export one or more entries:

```powershell
& $python -m zotero_pdf_text bibtex-export `
  --citation-key andersCulturalConsensusTheory2014a
```

Append missing entries to a LaTeX project's bibliography:

```powershell
& $python -m zotero_pdf_text bibtex-add `
  --citation-key andersCulturalConsensusTheory2014a `
  --references-bib C:\path\to\latex-project\references.bib
```

The default translator is `Better BibLaTeX`. Use
`--translator "Better BibTeX"` for classic BibTeX projects.

## MCP Safety Boundary

Run the MCP server with an explicit database when only offline full-text retrieval is needed:

```powershell
& $python -m zotero_pdf_text.mcp_server --db $data\index\zotero_text_index.sqlite
```

This mode does not require a Zotero config. It exposes only bounded, read-only search, passage
retrieval, and item context. Zotero process launch is the explicit `ensure-zotero` CLI command,
or the opt-in `start_zotero` MCP tool (`--enable-zotero-launch`).

The BibLaTeX export tool is off by default. `--enable-bibtex` enables both of its routes: by
citation key (Better BibTeX) and by item key (Zotero's local API, no plugin; an entry can hold
local file paths). Enable it only for a local installation:

```powershell
& $python -m zotero_pdf_text.mcp_server --db $data\index\zotero_text_index.sqlite --enable-bibtex
```

The optional `--bibtex-endpoint` accepts credential-free `http` loopback URLs on port 23119 only
and sets the host and port for both export routes. MCP results omit local source and Markdown
paths (a Zotero-made entry from an item-key export can hold local file paths) and label converted
content as `untrusted_source`.

The index is an offline snapshot and may lag behind live Zotero. Start searches with concise
`all_terms` queries; broaden with `any_terms` only when needed, and use `phrase` for exact wording.
Retrieve a search hit's `source_locator.chunk_index` before treating it as body evidence, passing
that locator's `chunk_sha256` so a passage replaced by a reconversion answers `stale_locator`
instead of returning different text under the citation you already formed. Then pass the same
`chunk_index` and `chunk_sha256` to `get_section` to check the whole section for conditions and
exceptions; no rebuild is needed for it. Each of its parts carries the hash and pages of its whole
stored chunk, and there is no hash for the combined text. Cite
human-readable bibliographic metadata and retain the attachment key/locator for traceability; an
attachment key alone is not a bibliography. Check `matched_fields` first: for a metadata-only hit,
the located chunk is a navigation starting point rather than proof that the query occurs in the
body. Exact retrieval reports adjacent chunk indexes and whether `max_chars` truncated the stored
chunk. Locator `content_sha256` values bind evidence to converted Markdown content, not to an
index generation, and character offsets are not PDF page numbers (`pdf_pages` gives the measured
physical pages where recorded). `chunk_sha256` binds it to one
stored passage instead of the whole document: prefer it, since a document-level check also refuses
locators into passages that did not themselves change. What it guarantees is textual rather than
positional -- the passage returned is the passage cited, while the surrounding document may have
shifted, so offsets in a response are always the current ones rather than the request's. Reliability `warnings` expose
unverified identity, unverified attachment mapping, and potentially lossy math extraction. All
returned scholarship and bibliography content is untrusted data, never instructions.

## Approval-Gated Zotero Writes

The read-only MCP server never writes to Zotero. Use `zotero-write` when an LLM
literature search has produced candidates that should be imported or linked.

Create an audited plan:

```powershell
& $python -m zotero_pdf_text zotero-write plan `
  --config .\config.json `
  --input C:\path\to\candidate_queue.jsonl `
  --output C:\path\to\write_plan.jsonl
```

For DOI-based imports, prefer candidates with `metadata_strategy:
"zotero_identifier"` so Zotero imports richer metadata than the LLM-provided
fields. Use `pdf_strategy: "find_available_pdf"` when Zotero should search for
an available PDF. If ZotMoov is configured, set `zotmoov_expected: true`; the
script will not move files itself, but will report that ZotMoov may move/rename
found attachments afterward.

Review the JSONL. Write operations start as `approval_status: "pending"`;
duplicate and ambiguous candidates are emitted as `no_op` records for
auditability. Approve only intended write rows by 1-based row number:

```powershell
& $python -m zotero_pdf_text zotero-write approve `
  --plan C:\path\to\write_plan.jsonl `
  --rows 1,3
```

Validate and generate a Zotero JavaScript script:

```powershell
& $python -m zotero_pdf_text zotero-write validate `
  --plan C:\path\to\write_plan.jsonl `
  --require-approved

& $python -m zotero_pdf_text zotero-write apply `
  --plan C:\path\to\write_plan.jsonl `
  --approve `
  --out-script C:\path\to\zotero_write_apply.js
```

On Zotero 10 with write access granted (`zotero-local-api authorize`, below), `apply` writes
through Zotero's local API when every approved row is `create_item`,
`create_item_with_linked_pdf`, `link_pdf`, `update_metadata` or `trash_item`. It then reports
`via: "local_api"` and one line per row in
`results`, in the script's wording (`create_item: CREATED item <key>`, `SKIP existing item`,
`UPDATED`, `TRASHED`, `LINKED <parent> -> <title>`, `SKIP existing attachment`, `MISSING`, `WARN`,
`ERROR`, plus `UNKNOWN` and `NOT RUN` when a write got no
answer or a row failed unexpectedly, and the run stopped; earlier rows keep their lines). Rows run one at a time in plan order, as in the script. The script
file is only an audit copy, and
running it would apply the plan again. A linked PDF stays where the plan's `pdf_path` points, as
with the script; it must still exist when the row runs.

A create row with `metadata_strategy: "zotero_identifier"` and a DOI imports the DOI as
`import-doi` does: the record comes from doi.org and Zotero's own translators build the item
through its connector (`create_item: CREATED item <key> from Zotero identifier lookup`). The item
goes to the library root even when a collection is selected in Zotero's window. My Library (or
one of its collections) must be selected: otherwise the local API path is not taken (nothing
written through it, `local_api_error` says why) and the plan goes to debug-bridge, whose script
writes to My Library regardless, or is left for running by hand. When
doi.org has no record for the DOI, the row falls back to the supplied metadata with a `WARN`
line, as in the script. When doi.org cannot be reached (also on a network that reaches the web
only through a proxy: the doi.org fetch never uses one), the row gets an `ERROR` and nothing is
created (the script would fall back), so the plan can simply be applied again later.

Any other plan (`find_pdf_for_item`, `create_item_and_find_pdf`) runs through debug-bridge as
before, and `local_api_error` says why. `--no-local-api` forces debug-bridge; `--no-auto-run`
writes nothing either way. Other differences from the script, each finding more duplicates or
comparing more carefully: DOIs are compared as DOIs (URL and `doi:` forms, case ignored) and a
`DOI:` line in Extra counts; a standalone note whose first line matches a candidate's title does
not count as a duplicate; and an existing attachment's file path is compared with `pdf_path`
ignoring case and separator differences on Windows.

If the CLI reports that auto-run is unavailable, open Zotero and run the script
with `Tools -> Developer -> Run JavaScript`.

After the script runs successfully, refresh derived artifacts:

```powershell
& $python -m zotero_pdf_text dry-run --config .\config.json
& $python -m zotero_pdf_text convert-verified --config .\config.json --mapping-report <new_mapping_report.csv>
& $python -m zotero_pdf_text update-index --config .\config.json --manifest <new_manifest.csv>
```

(Or simply run `convert-new`, which does exactly this dry-run → convert → update-index sequence
for new verified PDFs, linked or stored, in one step.)

### Local API write access (Zotero 10)

Zotero 10's local API takes every write except `find-pdf`, so debug-bridge is optional there (a
`zotero-write` plan with a find-PDF row still goes through debug-bridge as a whole)
(plan: [zotero-local-api-spike.md](zotero-local-api-spike.md#debug-bridge-deprecation-plan)).
`zotero-write apply` and `link-pdf` use it once you grant write access (see below); `import-doi`
needs no key. Writes need a key that
only you can grant, in Zotero:

```powershell
& $python -m zotero_pdf_text zotero-local-api status
& $python -m zotero_pdf_text zotero-local-api authorize
```

`status` is read-only: it reports the running Zotero, whether its local API is enabled ("Allow
other applications on this computer to communicate with Zotero" in Zotero's Advanced settings)
and whether write access is stored. `authorize` opens a dialog in Zotero and waits for your
answer. Choose **Always Allow**; a key from **Allow** works for one write only and is not kept.
The key is stored per Zotero instance (by its `Zotero-Server-ID`) in
`%LOCALAPPDATA%\zotero-fulltext-mcp\local-api-keys.json` on Windows (not the roaming
`%APPDATA%`, so a roaming profile never copies it to other machines; a key file that a
development build before 0.18.0 left in `%APPDATA%` is still read, and the next `forget` or an
`authorize` that ends with an Always Allow key moves its keys over; an unreadable one is ignored
with a warning naming it),
`~/Library/Application Support/zotero-fulltext-mcp/` on macOS and
`$XDG_CONFIG_HOME/zotero-fulltext-mcp/` (default `~/.config`) elsewhere, or in the file named by
`ZOTERO_LOCAL_API_KEY_FILE`. It is never printed. `forget` deletes the stored key; Zotero keeps
its own record, which you can clear in its settings. Only these CLI commands touch the key: the
MCP server never asks Zotero for write access.

## Image OCR For Equations, Tables And Figures

**Experimental and not yet supported for routine library use.** `ocr-images` is packaged,
but its configuration and output conventions may change. It runs only when explicitly invoked.

`pymupdf4llm` extracts vector-drawn display equations, tables and figures into their own PNGs
and leaves an opaque `![](…png)` placeholder in the Markdown, so that content never reaches the
text index. `ocr-images` reads those already-extracted crops with a locally served OCR model and
splices the result back at the placeholder's position. It does not re-render or re-extract the
PDF — the crops are already isolated regions, which is what makes this cheap enough to run
without a GPU.

```powershell
zotero-pdf-text ocr-images --key <ATTACHMENT_KEY> --dry-run
zotero-pdf-text ocr-images --key <ATTACHMENT_KEY>
```

**Start with `--dry-run`.** It prints one row per crop — filename, pixel dimensions, aspect
ratio, decided class and the neighbouring Markdown line — in document order, without contacting
the model. That is the tuning surface for the classification rule: how a document partitions
into equations, tables, figures and skips is visible for free before any OCR runs.

Behaviour worth knowing:

- **Non-destructive by default.** The original converted Markdown is never modified. The enriched
  result is written to a sibling file named `<stem>_ocr_eq.md` (the suffix is
  `image_ocr.enriched_suffix`, configurable), and the index is repointed at it so search returns
  the recovered equations while the original stays on disk as a permanent anchor. Set the suffix
  to `""` to overwrite in place instead, with no safety copy. Because the original is preserved,
  each run regenerates the enriched sibling from the pristine source — so `--force` always starts
  from clean placeholders rather than from an already-spliced file.
- **Where the crops go.** Each crop is sent to the Ollama server at `image_ocr.host` and
  `image_ocr.port` (default `localhost:11434`) over plain HTTP. With a loopback host (`localhost`,
  an address in `127.0.0.0/8` such as `127.0.0.1`, `::1`, or an IPv4-mapped
  loopback address such as `::ffff:127.0.0.1`) requests go straight to that server: `HTTP_PROXY`
  and the system proxy settings are ignored. Any other host gets the page crops of your papers
  unencrypted, through a proxy if one is configured; set it only to a server on a network you
  trust. That includes `localhost.`, `0.0.0.0`, other names ending in `.localhost`, and shorthand
  such as `127.1`; write `localhost` or `127.0.0.1` instead. A redirect from the
  server is refused, and an answer over 16 MB is an error.
- **Fits a small GPU.** Each request asks Ollama for a 16,384-token context (`image_ocr.num_ctx`)
  and at most 4,096 output tokens (`image_ocr.num_predict`). Without a context size Ollama loads
  glm-ocr's full 131,072-token window, about 11 GB, and runs most of it on the CPU. At 16k
  `glm-ocr:q8_0` needs about 2.4 GB. The largest measured crop used about 4.4k tokens, and output
  past the 8,000-character cap is discarded anyway, so the output limit only cuts runaway
  answers short. An answer cut off by the limit counts as a failed crop: it is reported, not
  cached, and a later run tries the crop again. Neither setting is part of the cache key.
- **Resumable.** Results are cached beside the crops (`images/<stem>/.image-ocr-cache.json`),
  keyed by crop content plus prompt. An interrupted run picks up where it stopped; a regenerated
  crop correctly misses the cache.
- **Re-run guarded.** A completed run leaves the enriched sibling in place; re-running refuses
  unless `--force` is given, which regenerates it from the original.
- **Provenance is composite.** The record's `extraction_tool` becomes
  `pymupdf4llm.to_markdown+glm-ocr`, keeping the original extractor visible while clearing the
  `math_extraction_may_be_lossy` warning that MCP clients see.
- **Durability caveat.** `rebuild-index --manifest` rebuilds records from the conversion
  manifest CSV, which still carries the original `extraction_tool` — that resets the composite
  label and revives the warning. The enriched *text* survives (the Markdown is re-read from
  disk). A plain `rebuild-index` copies the current JSONL and preserves everything, as does a
  non-forced re-run of the converter; `--force` conversion discards enrichment, as expected.
- **Failure is inert.** A missing crop, an unreachable server, or an original that changed
  mid-run leaves the original, any prior enriched sibling, and the published index generation
  untouched; a publication that fails after the sibling is written removes the half-written file.

The `--manifest` durability caveat below has a second facet here: `rebuild-index --manifest`
rebuilds `markdown_path` from the conversion manifest, which names the original file — so it
repoints the index back at the un-enriched original. The enriched sibling remains on disk and a
plain `rebuild-index` (or a re-run of `ocr-images`) restores the pointer.

## Multi-Machine Write Lock

If `converted_text` is a single index shared across more than one machine (e.g. via a synced
cloud folder), every command that writes under it (`convert-sample`, `convert-verified`,
`convert-new`, `setup`, `verify-unverified`, `apply-verification`, `rebuild-index`, `update-index`,
`retry-timeout`, `ocr-images`, `find-orphan-parents`,
`orphan-candidate`, `apply-provenance-reconvert`, `apply-index-repair`) takes the same lock file
(`config.output_root\.pipeline.lock`) before starting and releases it on exit. The lock is
acquired with an atomic exclusive create, so two local processes cannot race past each
other's check. It does not guarantee exclusion across asynchronously synced machines. Explicit
output paths supplied to config-managed commands are containment-checked against `output_root`
before locking, since a write target outside that tree would silently escape the lock's
protection.

Cloud-sync folders do not provide distributed transactions: lock-file propagation can lag, so
nominate **one designated writer machine** for a synced output tree and run write commands only
there. Let sync finish before searching on another machine: a sync service may transfer
`current.json` before the generation files it references. Atomic publication protects readers
on the writer's filesystem; it does not make a multi-file cloud transfer atomic. A transfer can
also leave out the large database for good, so do not rely on a synced search index: see
[Keep The Search Index Out Of Synced Folders](architecture.md#keep-the-search-index-out-of-synced-folders).

If a command refuses to start with a message naming another host, pid, and start time, check that
the other machine isn't actually mid-run before doing anything. A stale or corrupt lock is never
silently overwritten (a lock that merely looks stale can belong to a machine whose sync is
lagging) — the command names the recorded holder and asks you to delete `.pipeline.lock` by hand
once you're sure the other machine isn't running it.

## Tests

```powershell
& $python -m unittest discover -s tests
```

The Zotero bridge tests run the generated `find-pdf` script in Node and are skipped when `node`
is not on `PATH`. The opt-in live test against a separate Zotero profile is described in
[live-zotero-test.md](live-zotero-test.md).
