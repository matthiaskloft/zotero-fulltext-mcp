# Data Dictionary

## Markdown YAML

Each converted Markdown file starts with front matter:

- `zotero_parent_key`
- `zotero_attachment_key`
- `title`
- `creators`
- `year`
- `doi`
- `citation_key`
- `source_path`
- `extraction_tool`
- `extractor_version`: the PDF library the conversion ran on, e.g. `"pymupdf 2.2"`; absent in
  files converted before it was recorded

## Conversion Manifest

`manifest.csv` and `manifest.jsonl` contain one row per requested conversion:

- `status`: `converted`, `skipped_existing`, or `error`. On a resumed run, a row reused from the
  run's conversion checkpoint (see below) keeps `converted` and the source hash recorded when it
  was extracted; `skipped_existing` means existing Markdown with no trustworthy provenance.
- `extraction_tool`: primary or fallback extractor
- Zotero keys, citation key, and bibliographic metadata
- `item_type`: Zotero item type used by verification heuristics.
- `source_path`
- `output_path`
- `page_count`
- `classification`
- `identity_status`
- `identity_rule`
- `has_math`: `true`/`false`, auto-detected from math fonts and Unicode math-symbol density.
- `source_sha256`: SHA-256 of the source PDF this text was extracted from, hashed at conversion
  time. Empty means *not known*, which is not the same as unchanged: a `skipped_existing` row
  reused Markdown converted from whatever the PDF was at the time, so hashing the file now would
  record confident provenance for text that may predate it. `audit-library` treats an empty value
  as unverifiable and never as evidence that the source is current.
- `error`

### Conversion Checkpoint

The manifest is written once, after every selected row has finished. `conversion_checkpoint.jsonl`
in the same run directory is written as work finishes: one JSON object per line, appended with
flush + fsync right after a row's Markdown is published atomically, so an entry never certifies a
partially written file. Only `converted` rows with a known source hash are recorded. A crash can
leave a torn final line; readers skip it (and any malformed line), and the next append starts on a
fresh line. When an output is recorded more than once, the last entry wins.

- `checkpoint_version`: `1`
- `output`: Markdown path relative to the run directory, POSIX separators
- `zotero_attachment_key`, `source_path`: the row the Markdown was extracted for
- `source_size`, `source_mtime_ns`: the source PDF's size and modification time at extraction
  (`null` if they could not be read)
- `source_sha256`: the source hash recorded at extraction time, never refreshed afterwards
- `output_sha256`: SHA-256 of the published Markdown file
- `body_sha256`: SHA-256 of the Markdown body without its YAML front matter. Absent (read as
  empty) in entries written before this field was added; such entries only match on
  `output_sha256`.
- `recorded_at`: UTC timestamp of the entry
- `result`: the manifest row recorded for this output

On `--resume`, existing Markdown is reused without re-extraction only when its latest entry names
the same attachment key, the same source (same `source_path`, or -- for a run directory resumed
where paths differ -- a PDF whose current bytes hash to the recorded `source_sha256`), and
unchanged Markdown: a byte-identical file (`output_sha256`) or an identical body
(`body_sha256`), so a front-matter refresh interrupted before its new entry was appended stays
reusable. The reused manifest row carries the recorded extraction-time
hash; today's PDF is never hashed into it, so a PDF modified since extraction surfaces as
`source_changed` in `audit-library` rather than being silently re-attested. If the entry names a
different attachment or source and the Markdown is unchanged, the existing Markdown is not this
row's text and is re-extracted (the old file stays in place until the new extraction succeeds).
If the entry names a different attachment or source *and* the Markdown was modified after it was
recorded, the row is a checkpoint conflict: the file is kept unchanged and the row is reported as
`error` (not re-extracted, not reused); rerun with `--force` to replace it. If the Markdown changed
after it was recorded for this same row, or no entry exists, the row stays `skipped_existing` with
an empty `source_sha256`. Metadata-only front-matter refreshes on a reused row append a new entry
with the new `output_sha256` and the unchanged source fields.

`summary.md` reports how many converted rows were reused from the checkpoint and, of those, how
many have a source PDF whose size or modification time differs from extraction time.

### Extraction Timeout and Fallback

`convert-verified`/`convert-sample`/`verify-unverified` try `pymupdf4llm.to_markdown` (the primary
extractor, which preserves structure and extracts images) before falling back to the plain-text
`pymupdf.get_text` on timeout or crash. The primary extractor's timeout scales with document length
and complexity so long or diagram-dense books are not needlessly demoted to the plain-text
fallback:

- Base budget: `page_count * 4` seconds (`SECONDS_PER_PAGE_TIMEOUT` in `converter.py`), floored at
  the `--timeout-seconds` CLI value (default 600s).
- That budget is further multiplied (up to 5x) based on a cheap page-sampled vector-drawing density
  scan, since `pymupdf4llm`'s layout parser walks every vector path and pages full of statistical
  plots/diagrams cost far more per page than plain text.
- The scaled budget is capped at 2 hours (`MAX_PAGE_SCALED_TIMEOUT_SECONDS`), because the page
  count is whatever the PDF declares. A `--timeout-seconds` above the cap, and the longer limit
  `retry-timeout` passes, still apply in full. A paper that needs more than the cap times out and
  is recorded as a timeout candidate.
- The density scan runs in a separate probe process (as does `dry-run`'s early-page text) and
  counts as density 0 when it fails or takes longer than 60 seconds.

A row's `error` field records `"Primary extractor failed; fallback used. Primary error: ..."` when
this happened, even though `status` is still `converted` — check `extraction_tool` and `error`
together, not `status` alone, to find rows that lost structure/images to the fallback.

### Timeout Candidates

Every row whose primary extractor genuinely timed out (not crashed — see `PrimaryExtractorTimeoutError`
in `converter.py`) is recorded as a "timeout candidate": once per run in `timeout_candidates.csv`/
`.jsonl` next to that run's `manifest.csv`, and merged into a persistent master file at
`<output_root>/review/timeout_candidates.jsonl`, deduped by `zotero_attachment_key` with a `status`
of `pending`, `skipped`, or `resolved` and an `occurrence_count` that increments on repeat timeouts.
A later automatic conversion run never reopens a `skipped`/`resolved` entry — only the commands
below change status.

Use `retry-timeout` to resolve a pending candidate, either permanently:

```powershell
& $python -m zotero_pdf_text retry-timeout --config .\config.json --key <attachment_key> --skip --reason "confirmed to exceed even the scaled timeout cap"
```

which records the decision in `<output_root>/review/timeout_skip_list.json` (not hardcoded in source, so
no code change/PR is needed) — future conversions of that attachment go straight to the plain-text
fallback. Or retry with more headroom:

```powershell
& $python -m zotero_pdf_text retry-timeout --config .\config.json --key <attachment_key> --retry
```

which defaults to the candidate's `suggested_next_timeout_seconds` (2x the last attempted budget,
capped at 6h); override with `--timeout-seconds` or `--multiplier` (hard-capped at 24h even by
explicit request). A successful retry converts in a fresh, isolated run directory — the originally
converted Markdown file from the earlier run is never overwritten — and only then promotes the
result into `zotero_text_index.jsonl`/`.sqlite`, updating the candidate's status to `resolved`. A
failed retry leaves the index and the candidate's status untouched (its `occurrence_count` still
refreshes, since the nested conversion detects the new timeout the same way any other run would).

Both the skip list and the master candidates file are fail-open: a missing or corrupt file just
means no entries are skipped/reported, same as the drawing-density scan. In one real library, a
long, plot-dense statistics textbook was added to `timeout_skip_list.json` after direct testing
showed it running past 13,540s / ~3.75h without finishing even at the drawing-density-scaled cap.

The MCP server exposes the same workflow: `list_timeout_candidates` (read-only, always available)
to see pending candidates, and `skip_timeout_extraction`/`retry_timeout_extraction` (opt-in via
`--enable-retry-timeout`, each gated behind its own literal `confirm` string) to act on one. See
`README.md`'s "Tool contract" section.

A candidate's recorded fields (`conversion_status`, `fallback_outcome`,
`attempted_timeout_seconds`, `detected_at`) describe the historical timeout attempt, not what the
index holds today. `list_timeout_candidates` therefore also reads the current published index
generation (read-only) and adds, per candidate:

- `current_index_state`: `structured_extraction` (indexed with the primary extractor or another
  structured extractor such as marker, including `+glm-ocr` enrichment), `fallback_extraction`
  (indexed with plain-text fallback only), `not_indexed` (no record in the current generation), or
  `unknown` (no published index, or it could not be read — the listing still succeeds).
- `current_extraction_tool`: that record's `extraction_tool`, or empty.
- `recorded_status`: the status stored in the master file.
- `status`: the effective status. A `pending` candidate counts as recovered through some other
  conversion/publication workflow, and is reported as `resolved` with
  `resolved_via: "current_index"`, only when all of these hold: the attachment is indexed with
  structured text; that record's `indexed_at` is later than the candidate's `last_detected_at`
  (candidate timestamps are naive local time, `indexed_at` carries a UTC offset; both are compared
  as absolute times); and the record's `source_sha256` does not differ from the candidate's
  `source_sha256` when both are known. Structured text indexed before the last timeout, or without
  a usable `indexed_at`, stays `pending` because it may be stale, though its `current_index_state`
  and tool are still reported. The `status` filter uses this effective value. Fallback-only text
  stays `pending`. `skipped`/`resolved` decisions are never changed.
- `resolved_via`: `retry` for a candidate resolved by `retry-timeout`, `current_index` for one
  derived as above, otherwise empty.

This derivation never rewrites `timeout_candidates.jsonl`: history, `occurrence_count` and the
stored status are kept as recorded. Candidates also record `source_sha256`, the PDF's hash when
the timed-out attempt started (empty in records written before this field existed).

### Link Report

`dry-run` writes `link_report.csv` and `link_report.jsonl` next to `mapping_report.*`. They list
Zotero PDF attachments whose path leads to no usable file on this machine. Every `mapping_report` row
stands for a file on disk, and several commands act on any row with an attachment key, so these
rows are kept out of it. Both files are written on every run, the
CSV with its header even when empty. `summary.md` counts them under "Link Problems".

A linked attachment is reported only when all of these hold:
- the attachment is a PDF, by content type or file extension;
- it was not matched to a file by any mapping method, including `basename_fallback` and the
  filename-metadata candidate. This includes a record that matched a file but lost that file's
  mapping row to another record;
- its path is an `attachments:` path or an absolute path.

A stored (`storage:`) PDF attachment of the personal library is reported when its own file cannot
be used, even if a same-named file in the linked folder was matched to it by name.

Stored attachments of group libraries, linked URLs, empty paths and EPUB links are out of scope.
Trashed items are excluded, as in the mapping report. `summary.md` gives the number of stored PDFs
not used because they are in group libraries (a database that does not record the library type
counts them there too).

- `classification`:
  - `missing_link`: an `attachments:` path, or an absolute path inside `linked_attachments`, with
    no file at the resolved location. Without `linked_attachments` in the config, every
    `attachments:` path is `missing_link`.
  - `stored_file_missing`: no file at `<zotero_data_directory>/storage/<attachment key>/<file name>`,
    for example because Zotero has not downloaded it.
  - `stored_path_invalid`: the stored path is not a single file name (it contains `/` or `\`, is
    `.`, `..` or empty, or starts with a drive letter), or the attachment key is not a single
    folder name. It is never looked up.
  - `foreign_path`: an absolute path outside `linked_attachments` with no file there, or any
    absolute path written for the other OS family (a POSIX path on Windows, a drive-letter path on
    macOS/Linux), which is never looked up. A network path (`\\host\share\...` or
    `//host/share/...`) outside `linked_attachments` is `foreign_path` too and is never looked up,
    whether or not a file is there: on Windows a lookup connects to the named host and offers the
    user's credentials.

  A readable absolute path outside `linked_attachments` is not a link problem; it is mapped as a
  normal source, unless it is a network path.
- `path_kind`: `attachments_relative`, `windows_absolute` (drive-letter or UNC network path),
  `posix_absolute` or `stored`, decided from the stored string alone.
- `link_basename`: the file name in the stored path, parsed with that path's own syntax, so a
  Windows path gives the right name on macOS/Linux too. For `stored` paths it is the stored file
  name, or the last path component of an unusable path.
- `zotero_attachment_key`, `zotero_parent_key`, `link_mode`, `item_type`, `title`, `year`, `doi`,
  `citation_key`: from the Zotero record.
- `zotero_path`: the stored path, unchanged. It can contain another machine's user name. That is
  fine in this local report, but anything that exposes these rows over MCP must not pass the path
  through (#134 WP1).

### Stored PDFs In The Mapping Report

A stored PDF of the personal library has a `mapping_report` row with `mapping_method`
`zotero_storage_path` and the file's location under `<zotero_data_directory>/storage` as
`source_path`. It passes the same identity check as a linked PDF. While an attachment's own stored
file exists, no other file is matched to that attachment, and that file is not matched by name to
another attachment. Without its own file (missing or unusable path), a same-named file in the
linked folder can still be matched with `basename_fallback`. The storage folder itself is never
walked.

### Broken Report

`dry-run` writes `broken_report.csv` and `broken_report.jsonl` next to `mapping_report.*`, on
every run, the CSV with its header even when empty. They list files the walk of
`linked_attachments` found (plus readable or unreadable absolute-path sources outside it, and
stored PDFs that attachment records name) that
cannot serve as a paper, whether or not a Zotero record links them. `summary.md` counts them under
"Broken Files". A file's mapping row, if it has one, stays in `mapping_report`.

- `classification`:
  - `unreadable`: reading the file raised an OS error, such as a file locked by another program
    or a cloud placeholder that does not download. Such a file has no mapping row and no link row,
    so this report is the only place it appears. A file that disappears during the walk is not
    reported.
  - `empty_file`: 0 bytes, `.pdf` or `.epub`.
  - `not_a_pdf`: a `.pdf` with no `%PDF-` header in its first 1024 bytes, such as a saved login
    page. A header later than byte 0 but within that window is accepted. PyMuPDF can still open
    some of these (an HTML page opens as one page), so the mapping row may say
    `mapped_unverified`.
- `source_kind`: `source_pdf` or `unsupported_epub`, as in `mapping_report`.
- `source_name`, `source_path`: the file. `source_path` is a local absolute path, as in
  `mapping_report`; anything exposing these rows over MCP must not pass it through.
- `source_size`: bytes; empty (null in JSONL) for `unreadable`.
- `zotero_attachment_key`, `zotero_parent_key`, `title`: from each Zotero record whose stored path
  resolves to the file, one row per record (PDF records for a `.pdf`). Empty for a file no record
  links. A mapping row's filename matches (`basename_fallback`, `filename_metadata_candidate`) only
  suggest an item, so they do not count.
- `error`: for `unreadable`, the exception's type name only (for example `PermissionError`),
  because its message carries the path.

### Run Info

`dry-run` writes `run_info.json` into its run folder twice: first with `completed: false`, then,
after every report is written, with `completed: true`. A run folder whose marker says `false` is
still being written or was interrupted; a run folder without the file predates the marker. Each
write replaces the file atomically.

- `format`: `1`.
- `command`: `dry-run`.
- `host_id`: 16 hex characters naming the machine that wrote the run, derived from the install
  secret below, so it reveals no host or user name. `null` when the secret could not be created.
  `output_root` may be synced between machines; a reader compares this with its own `host_id`
  before trusting the run's local paths and file times.
- `completed`: see above. If the final write fails (for example, a sync client holds the file
  open), the command still succeeds with a warning in `run.log`, and the marker stays `false`.
- `written_at`: UTC time of this write.

**Install secret.** 32 random bytes, hex-encoded, created by the first `dry-run` on a machine and
kept per user outside `output_root`, so it never syncs: `%LOCALAPPDATA%\zotero-fulltext-mcp\install-secret`
on Windows, `~/Library/Application Support/zotero-fulltext-mcp/install-secret` on macOS,
`$XDG_STATE_HOME/zotero-fulltext-mcp/install-secret` (default `~/.local/state`) elsewhere.
`ZOTERO_FULLTEXT_INSTALL_SECRET_FILE` overrides the location. Each use derives its own value with
a labelled HMAC-SHA256, so `host_id` reveals nothing about values derived for other purposes.
Deleting the file gives the machine a new `host_id`; earlier runs then count as another machine's.

### Orphan Candidates

`mapper.py`'s own `_metadata_candidates` fallback only matches an `orphan_pdf` row's *filename*
against Zotero item titles -- it never opens the PDF at that stage, so a generically-named file
(`1-s2.0-S0022-...-main.pdf`, `downloaded.pdf`) falls through to `orphan_pdf` even when its actual
first-page content would trivially identify a Zotero item already in the library. The explicit,
opt-in `find-orphan-parents` command closes that gap the other way around: it extracts each orphan
PDF's early-page text (the same window/config the rest of the pipeline uses) and scores it with
`classify_identity` -- the same deterministic engine used everywhere else in this codebase -- against
every Zotero item that has no *working* PDF attachment of its own: either no PDF attachment row at
all, or a PDF attachment row whose recorded path no longer resolves to a real file on disk (moved,
renamed, or deleted outside Zotero's own management). These are the only items an orphan PDF could
plausibly belong to. Path resolution for the stale-attachment check mirrors `mapper.py`'s own
attachment-path convention exactly (shared via `identity.resolve_attachment_paths`): Zotero's
`attachments:`-relative paths resolve against `config.linked_attachments`, and both Windows
drive-letter and POSIX absolute paths are recognized regardless of the OS this tool runs on. A
stored (`storage:`) attachment counts as working even when its file is missing, so an item waiting
for a download is not offered an orphan PDF.

Only `high`-confidence pairings are reported -- `classify_identity`'s own `verified` status (a DOI
exact match, or a strong title match corroborated by an author/year hit). A fuzzy title-match score
alone, on a result `classify_identity` itself left `unverified`, is not trusted: real-library smoke
testing found this to be almost pure noise, since an edited volume's individual chapter/section
entries ("Citations", "Index", "Preface", each its own Zotero item with no PDF of its own) get a
trivially high `fuzz.partial_ratio` score against almost any academic PDF's text once the title is
one or two common words, regardless of the specific threshold chosen.

Findings are written once per run in `orphan_candidates.csv`/`.jsonl` next to that run's own output
folder (`<output_root>/runs/<date>_<time>_find-orphan-parents`), and merged into a persistent master file at
`<output_root>/review/orphan_candidates.jsonl`, deduped by the pair (`orphan_sha256`,
`candidate_parent_key`) with a `status` of `pending`, `skipped`, or `resolved` and an
`occurrence_count` that increments on repeat discovery. A later automatic run never reopens a
`skipped`/`resolved` entry. Each record carries the orphan's `orphan_sha256`/`orphan_safe_folder_id`
(never its local path), the candidate parent's key/title/DOI/creators,
`candidate_had_stale_attachment` (true when the candidate qualified because its existing PDF
attachment path went stale, rather than because it never had one -- useful for deciding relink vs.
attach fresh), `title_score`, `author_evidence`, `year_evidence`, `observed_dois`, a `confidence_tier` (always
`high`, derived from `classify_identity`'s own `verified` status rather than a second scoring
algorithm), and `identity_rule`.

Use `orphan-candidate` to resolve a pending pairing, either dismissing it:

```powershell
& $python -m zotero_pdf_text orphan-candidate --config .\config.json --orphan-sha256 <sha256> --parent-key <parent_key> --skip --reason "not the same paper"
```

or recording that it was confirmed and already attached:

```powershell
& $python -m zotero_pdf_text link-pdf --config .\config.json --key <parent_key> --file <orphan_pdf_path>
& $python -m zotero_pdf_text orphan-candidate --config .\config.json --orphan-sha256 <sha256> --parent-key <parent_key> --mark-resolved
```

`orphan-candidate --mark-resolved` is bookkeeping only -- it never calls `link-pdf` itself and never
touches Zotero; `link-pdf` (or a human, directly in Zotero) is what actually attaches the file.

The master file is fail-open, same as `timeout_candidates.jsonl`: a missing or corrupt file just
means no candidates are reported.

The MCP server exposes `list_orphan_candidates` (read-only, always available) to see pending
candidates. There is no MCP tool that discovers candidates or attaches anything -- discovery is
CLI-only (`find-orphan-parents`), and attachment stays gated behind the existing CLI-only
`link-pdf` command. See `README.md`'s "Tool contract" section.

### Duplicate Attachment Groups

`find-duplicate-attachments` groups a dry-run's mapping-report rows by `(zotero_parent_key,
sha256)` -- attachments on the same Zotero item with byte-identical file content. Within a group,
exactly one filename with no trailing-suffix reading (`Name.pdf` vs. `Name2.pdf`/`Name 1.pdf`/
`Name (1).pdf`) is required, and every other filename must strip down to that exact filename, to
auto-resolve; anything else (a genuinely different edition, an unexpected naming scheme, or a
filename that merely ends in a digit as part of its own title without another group member
matching its stripped form) is written as ambiguous instead of guessed. This is deliberately
narrower than the fuzzy/near-identical-text matching explored manually for this problem (see
`docs/troubleshooting.md` item 6) -- byte-identical content plus an unambiguous filename pairing is
the only case safe to resolve without a human looking at it.

`duplicate_groups.csv`/`.jsonl` (resolved) and `ambiguous_duplicate_groups.csv`/`.jsonl` are written
per-run under `<output_root>/runs/<date>_<time>_find-duplicate-attachments`, alongside `duplicate_trash_plan.jsonl`
-- a `trash_item` write plan (same schema as `zotero-write plan`'s output) covering every resolved
group's "drop" attachments, with `approval_status="pending"`. This command never calls Zotero itself;
running the plan through `zotero-write approve`/`validate --require-approved`/`apply --approve` is
what actually trashes the redundant attachments (see `docs/operations.md`'s "Duplicate Attachment
Cleanup" and "Approval-Gated Zotero Writes" sections).

## Managed Index Generations

Under `<output_root>/index/`, the managed layout consists of:

- `versions/<generation-id>/` (one folder per index version) — one immutable, complete publication of the derived index:
  `index.jsonl` (the JSONL sidecar), `index.sqlite` (the FTS database), and
  `artifact_manifest.json`. Generation IDs match `YYYYMMDDTHHMMSSZ-<8 hex>`; anything else is
  rejected on read, and resolved directories are containment-checked beneath `versions/`.
- `current.json` — the single atomically replaced publication pointer:
  `schema_version` (currently 1), `current_generation`, `previous_generation` (retained for
  rollback, `null` on the first publish), and `published_at` (UTC ISO-8601). It stores only
  validated relative generation IDs, never filesystem paths.
- `publish_journal.json` — transient; exists only between "generation validated" and "pointer
  replaced" during a publication. Fields: `schema_version`, `state` (`publishing`),
  `generation_id`, `previous_pointer` (the full prior pointer object or `null`), `started_at`.
  The next write command consumes it deterministically: it completes the publication if the
  named generation validates, otherwise removes the partial staging and leaves the prior
  pointer untouched.

`artifact_manifest.json` fields: `schema_version`, `generation_id`, `created_at`, `command`
(the publishing command), `chunk_chars`/`overlap_chars` (build parameters, preserved by
successor generations), `records`/`chunks`/`total_chars`/`total_words`, and `files` — a map of
`index.jsonl`/`index.sqlite` to `{sha256, bytes}`. Validation before every publish re-derives
the checksums and DB counts and refuses on any mismatch. Builds also refuse duplicate
`zotero_attachment_key` values, which would otherwise make full-text retrieval return an
arbitrary row.

There is no legacy fallback: readers and writers both require the managed layout, and a root
without `current.json` yields a hard error directing you to the one-time `rebuild-index`
migration (which snapshots a legacy `zotero_text_index.jsonl` when present).

## JSONL Sidecar

The JSONL sidecar (`index.jsonl` inside a generation; legacy `zotero_text_index.jsonl`)
contains one record per available converted full text:

- Zotero keys
- title, creators, year, DOI, citation key
- source PDF and Markdown paths
- Markdown SHA-256
- extraction tool
- character and word counts
- page count
- mapping classification and identity status
- `has_math`: boolean, carried from the manifest
- `source_sha256`: carried through from the conversion manifest, never recomputed at index time.
  Re-hashing the PDF here would record today's file against text extracted from an older one.
- `indexed_at`: UTC timestamp of when this record was built
- full Markdown-derived `text`

When `has_math` is true, inspect linked equation images with `get_passage_image` before
assuming notation is missing. Experimental `ocr-images` can enrich extracted crops through a
separately served local OCR model. Historical `marker` extraction labels remain readable.

## SQLite FTS

The FTS database (`index.sqlite` inside a generation; legacy `zotero_text_index.sqlite`)
contains:

- `metadata`: one record per indexed attachment
- `chunks`: bounded text chunks with character ranges
- `chunks_fts`: FTS5 search table over title, creators, citation key, and chunk text
  (`unicode61 remove_diacritics 2` tokenizer: case- and diacritic-insensitive, no stemming). Its
  columns hold search-normalized text, see "Search normalization" below.
- `search_normalization`: one row naming the normalization the FTS columns went through
  (`nfkc-cjk-bigram-1`). Absent from indexes built before it.
- `chunks_fts_stemmed`: the same columns and rowids tokenized with `porter unicode61` (English
  Porter stemmer), used only by `stemming=true` searches. It is an external-content table
  (`content='chunks_fts'`), so it stores an index but no second copy of the text, and snippets
  and highlights come from the same stored text. Indexes built before it existed lack it: exact
  search works, stemmed search answers `stemming_unavailable`, and `schema_current` is false
  until a rebuild. `index-stats --json` and MCP `library_status` report `stemmed_search: false`,
  and plain `index-stats` says a plain `rebuild-index` is enough. Prefix terms (`*`) are refused with stemming, because FTS5 would
  stem the partial word. On synthetic text it added about 18% to the index file.
- `abstracts_fts`: one row per record with a non-empty Zotero abstract (`rowid` = `record_id`).
  `abstract` holds the search-normalized text and `source` (unindexed) the plain text it came
  from: `metadata.abstract` with markup tags (`<p>`, `<i>`, `<jats:p>`) and HTML entities removed
  and whitespace collapsed, from which `abstract_snippet` is cut. `abstracts_fts_stemmed` is its
  Porter-stemmed external-content sibling (`content='abstracts_fts'`), like `chunks_fts_stemmed`.
- `tags_fts`: one row per distinct tag name of a record (manual and automatic tags), with the
  search-normalized `name`, `record_id` and the tag as written in Zotero (`display`, unindexed).
  One row per tag is what keeps a tag phrase from matching across two tags. Every tag is
  indexed, although record output (`get_item_context`) shows at most 30.
  These three tables serve the `abstract` and `tags` search filters (#77 F). They are indexed once
  per record rather than repeated on every chunk row, and are rebuilt with the rest of the index;
  nothing edits `metadata` in place. An index built before them lacks them: other searches work,
  the two filters raise `AbstractSearchUnavailableError` (MCP `abstract_search_unavailable`),
  `schema_current` is false, and `index-stats --json` and `library_status` report
  `abstract_search: false` until a plain `rebuild-index`.

### Search normalization

Indexed FTS text and every query term and filter go through one function,
`normalize_for_search()` in `search_text.py`, so both sides of a match are normalized the same way
(#138, for parity with Zotero 10's search):

- **NFKC.** Compatibility characters become their plain forms: `H₂O` → `H2O`, `x²` → `x2`, the
  ligature `ﬁ` → `fi`, full-width `ＡＢＣ１２３` → `ABC123`. It is applied per character cluster,
  so each normalized character maps back to the source characters it came from.
- **CJK bigrams.** `unicode61` has no word segmentation for Chinese, Japanese or Korean and would
  index a whole run of Han, kana or Hangul as one token. Each run is indexed as its overlapping
  bigrams followed by its last character (`東京都` → `東京 京都 都`), as Zotero's own
  `fulltextContentCJK` table uses CJK 2-grams. A query run of two or more characters becomes the
  ordered phrase of its bigrams, so `京都` and `東京都` match inside `東京都庁` but `京東` does
  not. When more words follow the run in the same phrase (`编程Python`, or `学习 machine` in
  `phrase` mode), the query includes the run's last character too, as the index does. A one-character query run is a prefix query, which matches every bigram that starts with
  it; the trailing single character makes that cover the last character of a run too. A `phrase`
  search across query words separated by a space (`東京 都庁`) does not match text where they
  are adjacent without one; write the run without the space.
- **Symbols.** A symbol whose NFKC form holds letters or digits (`㎏`, `℃`, `™`) is part of a
  query word rather than a separator, so `10㎏` finds `10㎏` (indexed as `10kg`). On an index
  built before normalization such a symbol is still a separator, so a query of only `™` finds
  nothing there instead of being rejected as having no searchable term.
- **Clusters.** NFKC is applied per cluster, where a cluster also joins characters that compose
  without a combining class: half-width katakana voicing marks (`ｶﾞ` → `ガ`) and Hangul
  conjoining jamo, so decomposed and composed Hangul match.
- **Diacritics.** `remove_diacritics 2` also folds letters with stacked diacritics
  (Vietnamese `ộ` → `o`), which level 1 leaves alone.
- Typographic quotes, dashes and apostrophes need no mapping: `unicode61` already treats them as
  separators, so `it's` and `it’s` both index as `it`, `s`.

`chunks.text`, `pages.text`, character offsets, `chunk_sha256` and `markdown_sha256` keep the
source characters, so locators issued before a rebuild stay valid. Snippets are cut from the
source text too: FTS5 picks the window on the normalized column, and search maps that window
and its highlights back through the normalization's offsets. A snippet that cannot be mapped
exactly (image markup that only the whole record identifies, or control characters FTS5 uses
as markers) falls back to the normalized text. A one-character CJK query highlights the bigram
it matched.

An index built before normalization has no `search_normalization` table. Its queries keep the
old, unnormalized matching, `schema_current` is false, `index-stats --json` and MCP
`library_status` report `search_normalization: false`, and plain `index-stats` says a plain
`rebuild-index` adds it (no Zotero metadata refresh needed).

`metadata` also stores Zotero fields the first schema dropped. All are optional: a record or index
without them holds empty values, never a guess, and a reader opens an older index with these
fields empty (`index-stats` and `library_status` report `schema_current: false` until a rebuild).
`schema_current` only says the columns exist; `zotero_metadata_populated` counts the records that
actually hold Zotero fields and stays 0 until a `--refresh-zotero-metadata` rebuild has run.
Populate them with `rebuild-index --refresh-zotero-metadata`; see "Adding stored Zotero fields"
in `docs/operations.md`.

| Column | Zotero source |
|---|---|
| `item_type` | item type name (`journalArticle`, `bookSection`, ...) |
| `abstract` | `abstractNote` (returned capped at 2,000 characters) |
| `venue` | `publicationTitle`, else `proceedingsTitle`, `bookTitle`, `conferenceName`, `publisher` |
| `journal_abbreviation`, `volume`, `issue`, `pages`, `date`, `publisher`, `place`, `isbn`, `issn`, `url`, `language` | the same-named Zotero fields; `date` is Zotero's raw string alongside the derived `year` |
| `tags` | JSON list of `{name, type}` (`manual` or `automatic`); returned capped at 30 |
| `creators_structured` | JSON list of `{role, first, last, order}` for every creator role (author, editor, translator, ...); returned capped at 100. The flat `creators` string is unchanged |
| `detected_language` | computed from the Markdown by a small stopword heuristic (`en`, `de`, `fr`, `es`, else empty); separate from Zotero's `language` and never written back |

Not stored here: collections, `extra` beyond the citation-key parse, notes and annotations.
Annotations live in a store of their own (see [Zotero Annotations](#zotero-annotations)). The fields
are not part of the `metadata_changed` audit comparison, which still watches only `title`, `doi`
and `citation_key`. They are carried in the JSONL sidecar only; the conversion manifest and the
Markdown front matter do not carry them, so writing them never requires reconversion. Replacing
a record through reconversion keeps the Zotero fields of the record it replaces.

### Extraction quality

Each record is scored at index build from its stored Markdown and `page_count`, so the score
needs a rebuild but no reconversion. The score is the product of three components in 0..1:

- density: characters per page over 800 (over 4,000 total characters when the page count is unknown)
- word-like: share of tokens that are two or more letters, over 0.55
- clean: one minus the rate of U+FFFD and private-use characters, scaled so 5% or more scores 0

Label: `unusable` below 200 characters or a score under 0.15, `degraded` under 0.6, otherwise `good`.
`metadata` stores `quality_score`, `quality_label` and `quality_signals` (the raw measurements as
JSON). The thresholds are starting defaults chosen on synthetic fixtures, not tuned on a real
library, and share of near-empty pages needs the page map the chunking work will add, so it is not
measured yet. `get_item_context` returns `extraction_quality` (`label`, `score`, `signals`; empty
and null for an unscored index), `library_status` counts records by label under
`by_extraction_quality`, and `list-degraded-records` lists the `degraded` and `unusable` records
without any paths. A degraded record may be missing from search because extraction failed.

Chunks follow document structure (`chunking_strategy: "structure-v2"` in the generation
manifest): the text is split at Markdown headings, each section's paragraphs are packed whole up to
`chunk_chars` (default 1,500), and a paragraph longer than that is split at sentence ends with up to
`overlap_chars` (default 150) of overlap. A chunk never crosses a heading, except that a section
shorter than `chunk_chars / 4` (a heading followed directly by a subheading) is merged into the next,
and never crosses a section-role boundary (below), not even by that merge. `structure-v1` was the
same without role boundaries; a library built with custom `chunk_chars`/`overlap_chars` under v1
keeps them on rebuild.

Each chunk has a `section_role` and `section_confidence` (#81, `sections.py`):

| Role | What it covers | How it is found |
|---|---|---|
| `front_matter` | Text before the first heading, a short title section, abstract and keyword sections | Only with evidence: an abstract/keywords heading in the opening, or an introduction-like heading ending it; at most 30% of the text |
| `references` | Reference lists and bibliographies | A reference heading (English or German: References, Bibliography, Literature, Works Cited, Literatur, Literaturverzeichnis, Zitierte/Weiterführende Literatur, Further Reading, Key/Selected References, ...; also letter-spaced as `R E F E R E N C E S` or lettered as `A References`) over a section where at least 30% of paragraphs read as entries (a year plus an author pattern, an entry number or a DOI; a paragraph that runs several entries together counts as that many). The list continues over following headings whose sections are at least 50% entries (page-number and other junk headings), and ends after its last entry when what follows is at least 500 characters of non-list text (tables, captions, author biographies, licence notes) with few years or DOIs. Without a heading: a run of at least 8 entry paragraphs, mostly with an author or DOI cue, starting in the last 60% of the text, in a body or appendix section; or a run of at least 3 ending just before a headed list (two-column layouts put part of a list before its heading) |
| `appendix` | Appendices, supplementary material and back-of-book indexes (Appendix, Anhang, Supplementary Material, Supporting Information, Index, Stichwortverzeichnis, ...) | The heading, plus deeper subheadings |
| `body` | Everything else, including acknowledgements, notes and glossaries | |

Confidence is `high` (a reference heading over entries; an abstract heading) or `medium` (other
detected roles). A candidate that failed its check -- a reference heading over prose, an annotated
reading list, an unheaded list of 5-7 entries -- stays `body` with confidence `low`, so a wrong
exclusion is visible: `index-stats` and `library_status` count such records under
`records_with_low_confidence_sections`. Plain body text has an empty confidence. An index built
before section roles has neither column; search reports an empty `section_role`, `reference_lists="exclude"` searches everything
(reported as `"unavailable"`), and `reference_lists="only"` answers `reference_lists_unavailable`
until a plain `rebuild-index`.

Measured on the maintainer's library (2,166 records, 2026-12-01, before the detector changes of
#246): 1,881 records have a detected
reference list and 116 a low-confidence candidate; by chunks, 89% are body, 7.6% references, 2.8%
appendix and 0.4% front matter, and role boundaries add 0.35% chunks. A headed section is
decided as a whole, so a section mixing prose with a short reading list takes the label of its
majority; only runs of entries without a heading, and non-list text after a list's last entry,
split a section.
Each chunk stores `heading_path` (enclosing headings joined by ` > `) and `page_start`/`page_end`,
the physical, 1-based PDF pages its characters fall on, computed from the record's `page_map`; both
page columns are null when the record has no page map. The `pages` table holds each mapped page's
stored text (`record_id`, `page`, `start_char`, `end_char`, `text`) for `get_page`.

`page_map` in the index JSONL is a list of `[page, start_char, end_char]` over the record's `text`:
contiguous, in order, reconstructing `text` exactly, with no entry for pages without text. It comes
from `<stem>.pages.json` beside the Markdown, which binds the map to the hash of the body it was
measured on, so text rewritten later (equation OCR, figure enrichment) is indexed without pages.
Fallback-extractor records without that file take the map from their `## Page N` markers. Pages are
indices into the PDF file, never printed journal page numbers (see `pages` in the metadata table).
Stored chunk character ranges refer exactly to their trimmed stored text. FTS ranking deliberately
weights title matches most strongly, citation-key matches next, and body text as the baseline.
Search results include `markdown_sha256` and `matched_fields`. The latter is an ordered subset of
`title`, `creators`, `text`, and `citation_key`, determined by comparing FTS5-highlighted field
values with their original values. A metadata-only match still selects a representative chunk for
navigation, but does not claim that the query occurs in that chunk's body text.

Search normalizes query text into at most 20 word terms. `all_terms` is the default mode,
`any_terms` matches any normalized term, `phrase` requires the normalized terms in order, and
`near` requires at least two terms within `near_distance` tokens (FTS5 `NEAR`). A query term
ending in `*` (at least three characters first) is an FTS5 prefix query. With `stemming=true` the
same MATCH expression (query and filters) runs against `chunks_fts_stemmed` instead. A
`reference_lists` choice maps to a section filter (`chunks.section_role IN (...)`): `exclude` to
front matter, body and appendix, `only` to references, `include` to none. With `only` the query is
also restricted to the `text` column, because every chunk's row repeats the paper's own title and
creators.

Optional filters (no schema change; they read existing columns) narrow the search before ranking
and the result limit:

- `author` matches `chunks_fts.creators`, the flat `First Last; First Last` string, which holds
  every creator role. Editors therefore match too until structured creators exist.
- `title` matches `chunks_fts.title`; `citation_key` matches `chunks_fts.citation_key`.
- Each filter is normalized like a query (at most 20 terms, 64 characters per term, 1,000
  characters) and requires all of its words in that one column, in any order, and the
  column is flat, so `John Smith` matches a paper by `Jane Smith; John Doe`. Matching is whole-word only (`Kah` does not match
  `Kahneman`), case-insensitive and diacritic-insensitive under `unicode61` (`muller` matches
  `Müller`; `Mueller` does not), and normalized like the indexed text (`h2o` matches `H₂O`; a
  CJK filter word matches as a substring, see "Search normalization"). The `citation_key` filter therefore differs from the
  case-sensitive exact `lookup_citation_key`.
- When any field filter is present, the query is restricted to the body `text` column and may be
  omitted. `search_mode` applies to the query only. `matched_fields` includes the filtered
  columns (query plus author gives `["creators", "text"]`; a filter alone gives `["creators"]`),
  and a filter-only hit selects chunk 0 as a navigation starting point, not as evidence.
- `year_from` / `year_to` (1-9999, inclusive) compare `metadata.year` as an integer, applied before
  ranking and limits. Only a plain four-digit year qualifies: records with an empty or malformed
  year (such as `2020-05` or `n.d.`) are excluded whenever a year filter is set. A year filter alone
  is rejected; combine it with a query or a field filter.
- `abstract` and `tags` match the record tables above, not `chunks_fts`: a record qualifies when
  `abstracts_fts` matches all abstract words and `tags_fts` matches every tags entry as a phrase
  within one tag row. With a query these are `record_id IN (...)` restrictions inside the chunk
  search, applied before ranking and limits, and the query matches body text only, so bm25 scores
  the text column alone, as with the other field filters. Without a query the search starts from the records, takes chunk 0 of each, and
  orders by the abstract's `bm25` (tags alone tie) and then attachment key; author, title and
  citation-key filters then apply as a restriction to records with a matching chunk row.
  `stemming=true` uses `abstracts_fts_stemmed`; tags always match exactly. `matched_fields` gains
  `abstract` and `tags`, and `matched_tags` and `abstract_snippet` are computed for the returned
  records only.

## Zotero Annotations

`refresh-annotations` (or `rebuild-index`/`update-index --refresh-annotations`) writes
`<index root>/zotero_annotations.sqlite`, beside the index pointer and outside the generations
folder, so publishing and pruning generations never touch it. The MCP server reads the store in
the folder of the `--db` it was given (`db_path.parent`), which is the same folder the CLI writes
for a config's `output_root`. A refresh builds a new file and replaces the store in one step; a
failed refresh leaves the previous store in place. Readers open it read-only per request.

Source: Zotero's `itemAnnotations` table, read from a verified copy of `zotero.sqlite`
(`snapshot_for_reading`, as for the library audit), never from the live database or an API. Only
the columns every supported release has are read; Zotero 10's `textNormalized` and
`commentNormalized` are ignored. Included: annotations on PDF attachments (content type
`application/pdf` or a `.pdf` path) in every library, personal and group. Left out: trashed
annotations, annotations on a trashed attachment or under a trashed parent, and annotations on
EPUB and web-snapshot attachments, whose positions name no PDF page.

Annotations inside a PDF file that Zotero has imported (it does so when the PDF is opened in its
reader) are rows like any other, with `external = 1`. Annotations in a PDF Zotero never imported
are not in its database and so not in the store.

`annotations` table, one row per annotation:

| Column | Source |
|---|---|
| `annotation_key` | the annotation item's key |
| `library_id` | `items.libraryID`; keys are unique only within one library |
| `attachment_key`, `parent_key` | the PDF attachment and its parent item (`''` for a standalone PDF) |
| `title` | the parent item's `title` field (`''` without a parent) |
| `type` | `highlight` (1), `note` (2), `image` (3), `ink` (4), `underline` (5), `text` (6), else `unknown` (Zotero's `ANNOTATION_TYPE_*`) |
| `text`, `comment` | the annotated text and the user's comment, each capped at 3,000 characters, with `text_truncated` / `comment_truncated` |
| `color` | lowercase `#rrggbb` |
| `page_label` | the label Zotero shows, taken from the PDF; not a physical page |
| `pdf_page_start`, `pdf_page_end` | `position.pageIndex + 1`, the physical 1-based PDF page; `pdf_page_end` is one more when `position.nextPageRects` shows the annotation continues on the next page; `NULL` when the position has no page index. The rest of `position` (rectangles, ink paths) is not stored |
| `sort_index` | Zotero's `sortIndex`, which orders annotations as they appear in the document |
| `author` | `authorName` (set on imported annotations), else the group member who created it (`groupItems.createdByUserID` to `users.name`), else `''` |
| `date_modified` | `items.dateModified` (UTC, as Zotero stores it) |
| `external` | `isExternal`: imported from the PDF file rather than made in Zotero |
| `attachment_key_shared` | another library also has a PDF attachment with this key. The full-text index records no library, so the MCP tools then report `indexed: null` instead of matching the key to an index record that may be a different PDF |

`annotation_tags` holds each annotation's tags (`display` as in Zotero, `tag` casefolded for
matching). `annotations_fts` is an FTS5 table over `normalize_for_search()` of `text` and `comment`, with
the same tokenizer as `chunks_fts`; queries go through the same term parsing, normalization and
quoting as `search_fts`. `store_info`
holds `schema_version` (1), `refreshed_at` (UTC), the `annotations` and `attachments` counts and
the `zotero_version` stamps of the database copy. A store with another schema version is refused
(`annotations_store_unsupported`) until it is refreshed.

### Highlight-to-chunk links

`chunk_link` is not stored: each `search_annotations`/`get_annotations` response computes it
against the published index, in the same read-only connection that answers `indexed`, so a
rebuild that moves chunk boundaries can never leave a stale link behind. Only highlights and
underlines with text are linked, and only on an attachment key no other library shares.

The search covers the annotation's PDF pages (`pdf_page_start` to `pdf_page_end`) in the index's
`pages` table. Both texts are reduced to a skeleton of letters and digits, case-folded and
compatibility-decomposed per character (so ligatures, accents, `ß`, whitespace, line-break
hyphens, punctuation and Markdown emphasis do not matter); images (alt text included) and inline
HTML tags and comments, and the fallback extractor's `## Page N` markers are blanked out of the
page text first. Each skeleton character keeps its offset in the stored text (a decomposed accent
after the last letter is included), so a match maps back to record offsets. A match is `exact`
only where the stored text has a word boundary on both sides. A single match that starts or ends
inside a word is `approximate` for a highlight of at least 8 skeleton characters and ignored for
a shorter one, so short highlights in scripts written without spaces (Chinese, Japanese) are not
linked. A highlight whose text was capped at 3,000 characters is at best `approximate`, its
offsets covering the capped part. When the whole highlight is not found, `approximate` needs a highlight of at least 72 skeleton characters whose
first and last 24 each occur exactly once on the page, in order, spanning within 20% of the
highlight's length.

The linked chunk is the lowest `chunk_index` that holds the whole match (chunks overlap), else
the chunk where the match starts, and the link is kept only if that chunk's own text contains the
match (or its opening). Several matches in one chunk still link that chunk, without offsets;
matches in different chunks are `ambiguous`. On one real library (Zotero 10.0.8, 2,743
highlights on indexed PDFs), 94% linked (2,542 `exact`, 25 `approximate`), 98 were `ambiguous`
(mostly highlights of a few words), 77 `none` (about half on one PDF) and 1 `unavailable`; on
that library every `exact` offset pair cut out exactly the highlighted text.

Annotation text and comments are the user's own notes, and in a group library other people's.
They are returned only by `search_annotations` and `get_annotations` on a server started with
`--enable-annotations`; `library_status` reports only the refresh time and counts, and errors
never repeat annotation content.

## Library Audit

`audit-library` compares four independent views of the same library -- Zotero's own attachment
inventory, the mapper snapshot, the filesystem, and the published index generation's JSONL --
and reports where they disagree. It is read-only: it moves, renames and rewrites nothing, and it
never opens the live `zotero.sqlite` at all: it copies the database and its journalling
sidecars to a temporary directory and reads the copy. No connection mode achieves the same
thing. A read-write connection runs recovery or a checkpoint on open and on close, rewriting the
main database and deleting an outstanding WAL even when every statement issued is a `SELECT`.
`mode=ro` forbids those writes but still creates the `-shm` that any reader of a WAL database
needs, which is a new file in the user's Zotero folder. `mode=ro&immutable=1` creates nothing
but cannot see the WAL at all, and fails outright when the rows live in an uncheckpointed one.
Copying costs one file copy per audit and is the only option that is both complete and
genuinely non-writing.

Both the `-wal` and the `-journal` are copied, because a database is in one journalling mode or
the other and the audit cannot assume which. They matter for opposite reasons. The `-wal` holds
committed data the main file does not have yet. The `-journal` holds the bytes that *undo*
uncommitted data the main file already does have: in rollback mode SQLite spills dirty pages
into the main database before the commit, so a copy taken without the journal exposes a
transaction that may never land, and does so silently — such a copy is structurally intact
and `PRAGMA integrity_check` returns `ok`. Carried along, the journal is hot in the copy and
SQLite rolls it back on open, which is the committed state the audit wants.

The `-shm` is deliberately not copied. It is the WAL index: transient cache and lock state that
SQLite reconstructs from the `-wal` when a database is first opened, so leaving it behind loses
nothing, including rows that live only in an uncheckpointed WAL. It also changes on plain reader
activity, which would feed unrelated churn into the check below.

A file-level copy of a database being written is not a transactionally consistent snapshot, so
the copy is verified rather than assumed: after copying, the SHA-256 of the copied database and
WAL are compared against the source's, and any mismatch discards the copy and retries. Size and
modification time are not sufficient, because a checkpoint rewrites existing pages in place and
can change the database's content while leaving its size identical, and timestamp granularity is
a filesystem property rather than a guarantee. A database that will not hold still is reported
as an unavailable inventory rather than read, with the reason in `inventory_error`.

### Known limits of the snapshot

Copying a live database is a deliberate trade, and its edges are stated here rather than left
implied. None of them is crash-shaped: every defect found in this area so far produced a file
that passed `PRAGMA integrity_check`, so the failure mode is a wrong answer rather than an
error. That is also why the list is worth keeping current -- nothing else would announce it.

- **Revert in flight.** The two digests are taken one after another, so a source that changed
  and changed back between them would pass. SQLite's backup API or `VACUUM INTO` would hold a
  real read transaction and close this, but both require opening the live database, which
  creates the `-shm` the whole approach exists to avoid.
- **Super-journal (refused, not read).** A rollback journal can name a *super-journal*: the
  file SQLite uses to commit a transaction spanning several attached databases. That name is an
  absolute path stored inside the journal, and opening a database whose journal is hot makes
  SQLite follow it and delete the file it names once no database still references it. Copying
  the journal into a temporary directory does not confine that to the temporary directory,
  because the path travels inside the file. The snapshot therefore inspects the copied
  journal's trailer and refuses to open a copy whose journal names one, reporting the inventory
  unavailable instead. The cost is that a genuine multi-database transaction becomes a gap
  rather than a reading; the alternative was a deletion anywhere the process can reach.
- **Untested configurations.** `PRAGMA locking_mode=EXCLUSIVE`, a rollback journal under
  `journal_mode=TRUNCATE` or `PERSIST` part-way through a transaction, and a `zotero_sqlite`
  that is a symlink or sits on a network mount are all plausible, and none of them is covered
  by a test here.
- **Cost.** Each audit copies the database and its sidecars, then reads both the copy and the
  source again to hash them -- roughly four times the database size in I/O per run. On a large
  library that is not free.
- **Availability under load.** A database being written continuously, during a long sync for
  instance, can fail all three attempts; the audit then reports the inventory unavailable. That
  is a stated gap rather than a wrong answer, but it does leave the audit unusable mid-sync.

Within those limits the audit does not touch the library: it writes nothing, and its report
drives no action automatically, so a bad read costs bad evidence -- a phantom attachment, a
false `orphaned_index` -- rather than data. That claim is worth only as much as the refusals
above. An earlier revision of this section made it unconditionally, while the snapshot was
still handing super-journal-bearing journals to SQLite; that combination could delete a file
outside the snapshot directory entirely. The guarantee holds because that path is closed, not
because copying a database is inherently harmless.

### Why the copy is the only inventory path

Two alternatives were weighed, and neither replaces the copy today. Zotero's local HTTP API
would answer from live, transactionally coherent state with no file handling at all, but it is
off by default and returns `403` until the user enables it in Zotero's advanced settings, so it
could only ever be an opportunistic fast path layered over this one. Requiring Zotero to be
closed would remove the problem outright, at the cost of an audit that cannot run while the
user is working -- which is most of the time it is wanted. The copy is kept because it is the
only option that is complete, genuinely non-writing and available unconditionally. The limits
above are what that costs.

Membership comes from Zotero, not from the snapshot. The mapper walks source *files*, so an
attachment whose PDF has been moved or deleted produces no mapping row at all; reading membership
off the snapshot would make `missing_source` nearly unreachable and would report such an
attachment as `orphaned_index`, claiming Zotero dropped it when the file is what went missing.
A successfully read inventory is the authority *outright*, not merely an additional source: a
mapping row proves membership as of the last `dry-run`, so unioning the two would let a stale row
vouch for an attachment the user has since deleted from Zotero and report it `current` when the
honest answer is `orphaned_index`. If Zotero's database cannot be read the audit still runs, but it answers no membership question
at all: every attachment is reported `membership_unchecked`, and `current`, `unindexed` and
`orphaned_index` are withheld rather than guessed. The mapping snapshot is not a fallback
authority here, because it proves membership as of the last `dry-run` and the question is
membership *now*. File-level findings are unaffected and still reported, since a changed PDF or
a stale Markdown file is a fact about disk regardless of who owns the attachment. The report
carries `inventory_available: false` and `inventory_error`, the failing call's own message:
a database that will not settle is resolved by closing Zotero and re-running, a permission or
schema failure is not, and the flag alone cannot tell those apart.

The canonical layout is recorded per item as evidence (`canonical_markdown_exists`) but is not
classified: only `convert-verified` and `convert-new` write to `library/`, so an attachment last
converted by another command, or before the layout existed, legitimately has no library file, and
a status derived from that would read as drift. The audit reads the generation JSONL only and never
opens the SQLite index, so a JSONL/FTS divergence within one generation is out of its scope.

**Statuses are a set, not a bucket.** An attachment can hold several at once (a PDF that moved
*and* whose metadata changed *and* whose Markdown predates the current source holds three), so
the reported counts overlap and do not sum to the attachment total. Only `total_items` partitions
the library.

- `current`: indexed, eligible, source and Markdown present, no other status. The only status
  that excludes all the others.
- `unindexed`: mapped and library-eligible, but absent from the published index.
- `stale_markdown`: the Markdown on disk differs from what the index holds, so search returns
  text that no longer matches the file.
- `source_changed`: the source PDF differs from the one this text was extracted from. Compared
  against the mapping snapshot's hash by default and against a freshly computed hash under
  `--full`; either way it fires only when the indexed record actually carries a source hash.
- `source_unchecked`: the index records a source hash and this audit had nothing to compare it
  against, so the item was never examined. Fires when the attachment was relinked -- the
  snapshot's hash then describes the previous file -- or when it never reached the mapper and so
  has no snapshot hash at all. It exists because the alternative is silence, and silence here is
  read as `current`: a clean bill of health for a file nobody looked at. Suppressed when
  `missing_source` already says the same thing more precisely, and resolved by `--full`, which
  hashes the file the audit can actually see. Distinct from `source_provenance_unknown`, which
  counts the opposite gap -- records with no *indexed* hash, converted before the field existed.
- `metadata_changed`: title, DOI or citation key differ between Zotero and the index. Compared
  against Zotero's live record whenever the inventory could be read, falling back to the
  snapshot only when it could not: the snapshot's copy is only as current as the last `dry-run`,
  so an edit made in Zotero afterwards is invisible to it, and an attachment that never reached
  the mapper carries no snapshot metadata at all. Creators
  and year are deliberately excluded -- they change during ordinary bibliographic tidying and
  would fire across a large share of the library without indicating real drift.
- `missing_source`: the source PDF is gone from disk.
- `missing_markdown`: the converted Markdown is gone from disk.
- `orphaned_index`: the index holds a row for an attachment Zotero no longer represents. Decided
  against Zotero's inventory, so an attachment Zotero still lists whose PDF has vanished is
  reported as `missing_source` instead.
- `membership_unchecked`: Zotero's inventory could not be read, so the audit cannot say whether
  the library still contains this attachment. It applies to *every* attachment in such a run,
  not only to index-only rows, and that is the point: when the count equals `total_items` it
  says plainly that this run could not check membership for anything. Distinct from
  `orphaned_index` because the advice is opposite: that one says the row can go, this one says
  do not act until Zotero can be consulted. The mapping snapshot cannot settle it either way
  — it proves the attachment existed at the last `dry-run`, not that it exists now, and an
  attachment whose PDF went missing never reaches the snapshot in the first place.
- `unverified_indexed`: Zotero represents the attachment but its identity was never verified, yet
  it is in the published index and is being returned by search. Distinct from `orphaned_index`:
  the repair is to verify the identity, not to drop the row.
- `duplicate_key`: more than one index row shares an attachment key.
- `mapping_ambiguous`: multiple mapping snapshot rows remain plausible for the attachment after
  comparing the indexed source path and Zotero attachment path. The audit preserves all rows
  rather than choosing whichever appeared last. Inspect the mapping report for that key before
  treating the attachment as current; `mapping_row_count` and `mapping_match_count` in CLI audit
  JSON evidence show how many rows existed and how many remained plausible. An ambiguous item is
  not certified as `canonical_eligible` based on the index's older identity fields.

Two counts sit outside the status vocabulary and explain it:

- `ineligible_items`: attachments that are unverified or unmapped and therefore correctly absent
  from the library. They report no status at all, and this count is what distinguishes that
  intended silence from a broken rule.
- `source_provenance_unknown`: indexed records carrying no `source_sha256`, for which
  `source_changed` cannot be evaluated at all. Until those records are reconverted, a low
  `source_changed` count means *not measured*, not *not drifted*.

`audit-library --json` also carries `zotero_version`, the same object `library_status` reports
(see [library_status](#library_status)): which Zotero last opened the database and whether its
schema is verified. It is null when Zotero's database could not be read.

### Provenance Reconversion Plan

`plan-provenance-reconvert` writes `plan.json` (and `plan.csv`, one row per record with `bucket`,
`attachment_key`, `ordinal`, `reason`, `title`, `source_path`, `source_bytes`, `page_count`) to
`<output_root>/runs/<plan-id>/`. It describes published records whose
`source_sha256` is empty; records that already carry a hash are not in it.

Top-level fields of `plan.json`:

- `plan_version`: `1`.
- `plan_id`, `created_at`: plan identifier (`YYYYMMDD_HHMMSS_<8 hex>`, also the run-directory
  name) and UTC creation time.
- `mapping_report`, `generation_id`: the snapshot and the published generation the plan was built from.
- `inventory_available`, `inventory_error`: whether Zotero's database could be read, and why not.
- `run_dir`: `<output_root>/runs/<plan-id>/conversion`, where
  `apply-provenance-reconvert` converts.
- `source_provenance_unknown`: number of rows; equals `library_status.source_provenance_unknown`
  for the same generation.
- `counts`: rows per bucket (`eligible`, `missing_pdf`, `identity_uncertain`, `not_in_zotero`,
  `membership_unchecked`). Buckets are exclusive, so the counts sum to the total.
- `estimate`: `eligible_rows`, `source_bytes` (sum of eligible PDF sizes), `pages` (sum of known
  page counts) and `rows_without_page_count`.
- `advice`: the recommended action per non-empty bucket.
- `rows`: one object per record, sorted by attachment key, with `attachment_key`, `bucket`,
  `reason` (empty when eligible), `ordinal` (1-based position among eligible rows, fixed for the
  plan's life and used as the Markdown number in the run directory; `null` otherwise),
  `zotero_parent_key`, `title`, `source_path` (the PDF the record was indexed from),
  `source_exists`, `source_bytes`, `page_count`, `indexed_markdown_path`,
  `indexed_markdown_sha256` (with the parent key and source path, used to detect a record that
  changed after planning), `indexed_at`,
  and `conversion_row` (the mapping fields handed to the converter; eligible rows only).

`apply_log.jsonl` in the plan directory gains one line per `apply-provenance-reconvert`
invocation: `logged_at`, `plan_id`, `run_dir`, `previous_generation_id`, `generation_id` (null
when nothing was published), `published`, `selected`, `remaining_eligible`, `counts`, and `rows`
(`attachment_key`, `outcome`, `reason`, `markdown_path`, `source_sha256`). Outcomes:
`published`, `conversion_failed`, `rejected`, `already_resolved`, `plan_stale`, `missing_pdf`,
`zotero_changed`, `not_eligible`, `not_in_plan`. The `selections/` subdirectory keeps each invocation's input
mapping CSV and, when something was published, the manifest handed to the replacement path. The
run directory itself is an ordinary conversion run (`manifest.csv`, `conversion_checkpoint.jsonl`,
`markdown/`) plus `provenance_plan.json` (`plan_id`, `created_at`, and `plan_dir` relative to
the output root), which claims it for one plan; its manifest describes the most recent
invocation's selection only.

### Index Repair Plan

`plan-index-repair` writes `plan.json` (and `plan.csv`, one row per attachment with `group`,
`attachment_key`, `reason_code`, `statuses` (`;`-separated), `removable`, `ordinal`, `reason`,
`title`, `source_path`) to `<output_root>/runs/<plan-id>/`. It holds one row per
*indexed* attachment that `audit-library` reports with any status other than `current`, computed
with the audit's own rules, so a row's `statuses` are exactly the audit's for the same inputs.

Top-level fields of `plan.json`:

- `plan_version`: `1`.
- `plan_id`, `created_at`: plan identifier (`YYYYMMDD_HHMMSS_<8 hex>`, also the run-directory
  name) and UTC creation time.
- `mapping_report`, `generation_id`, `full_audit`: the snapshot, the published generation and the
  audit mode (`--full`) the plan was built from.
- `inventory_available`, `inventory_error`: whether Zotero's database could be read, and why not.
  When it could not, every row is `review`/`membership_unchecked`.
- `run_dir`: `<output_root>/runs/<plan-id>/conversion`, where reconvert rows are converted.
- `counts`: rows per group (`safe`, `reconvert`, `review`). Groups are exclusive.
- `removable`: number of `orphaned_index` review rows `apply-index-repair --remove-keys` may drop.
- `diagnostics`: per group, `count` and `by_reason` (`{reason_code: {count, examples}}`), where
  `examples` lists at most five attachment keys. `plan.csv` and `rows` hold the full list.
- `estimate`: `reconvert_rows`, `source_bytes`, `pages`, `rows_without_page_count`.
- `not_indexed`: status counts for attachments with no index record (typically `unindexed`).
  They are not index repairs (`convert-new` handles new attachments) and have no rows.
- `advice`: the recommended action per non-empty group.
- `rows`: one object per attachment, sorted by key, with `attachment_key`, `group`, `statuses`,
  `reason_code`, `reason`, `action` (`refresh_metadata`, `reconvert`, or empty for review),
  `removable`, `ordinal` (1-based among reconvert rows; numbers the Markdown in the run directory),
  `zotero_parent_key`, `title`, `source_path` (the PDF the record was indexed from),
  `source_bytes`, `page_count`, `indexed_markdown_path`, `indexed_markdown_sha256`,
  `indexed_source_sha256`, `indexed_metadata` (the record's `title`/`doi`/`citation_key` when
  planned), `target_metadata` (Zotero's current values; safe rows only) and `conversion_row`
  (the mapping fields handed to the converter, with Zotero's current title/DOI/citation key
  copied as Zotero holds them, empty values included; reconvert rows only).

Reason codes: `safe` rows are `metadata_changed`; `reconvert` rows are `stale_markdown` or
`source_changed` (also used when the audit saw only `metadata_changed` but the plan, hashing the
PDF, found it no longer matches the indexed `source_sha256` -- the reason then says "measured
now"); `review` rows carry the first applicable of `membership_unchecked`,
`orphaned_index`, `duplicate_key`, `mapping_ambiguous`, `unverified_indexed`, `missing_source`,
`missing_markdown`, `source_unchecked`, then `reconvert_blocked` (a stale or changed record that
`plan-provenance-reconvert`'s eligibility rule refuses -- the reason names its bucket),
`parent_changed`, `relinked`, `metadata_value_removed` (Zotero's record lost a value the index
has; applies to reconvert candidates too), `source_unreadable` (the PDF could not be hashed) or
`markdown_unverified`.

A safe refresh overwrites only `title`, `doi` and `citation_key` in the record; every other
field -- `text`, `markdown_path`, `markdown_sha256`, `source_sha256`, `extraction_tool`,
`has_math`, `indexed_at`, `creators`, `year` -- is kept, and the Markdown file (including its
front matter) is not rewritten. A reconvert replacement is an ordinary new record built from the
conversion, exactly as `update-index --replace-existing` builds it. A removal drops the record only.

`apply_log.jsonl` in the plan directory gains one line per `apply-index-repair` invocation:
`logged_at`, `plan_id`, `run_dir`, `previous_generation_id`, `generation_id` (null when nothing
was published), `published`, `selected`, `remaining` (selectable safe/reconvert rows left out by
`--limit`), `counts`, and `rows` (`attachment_key`, `group`, `outcome`, `reason`). Outcomes:
`metadata_refreshed`, `published` (reconverted and replaced), `removed`, `conversion_failed`,
`rejected`, `already_resolved`, `plan_stale`, `missing_pdf`, `source_changed` (a safe row whose
PDF no longer has the indexed hash), `zotero_changed`, `not_eligible`, `not_in_plan`. `selections/` keeps each invocation's conversion input. The run directory is an
ordinary conversion run claimed for one plan by `provenance_plan.json`, as for provenance
reconversion.

## Confidence Fields

- `classification`: mapper decision such as `mapped_verified` or
  `mapped_unverified`.
- `identity_status`: evidence status such as `verified`, `manual_accepted`, or
  `candidate`.
- `identity_rule`: rule that produced the status.

MCP search and passage responses derive normalized warning codes from these fields:

- `identity_unverified` unless `identity_status` is `verified`, `manual_accepted`, or
  `fulltext_verified` (unknown future values warn conservatively).
- `attachment_match_unverified` unless `classification` is `mapped_verified`.
- `math_extraction_may_be_lossy` when `has_math` is true and the extraction tool has no math-capable component (`glm-ocr` or historical `marker`).

LLM tools should show these fields in search results.

## Unverified Review

`verify-unverified` writes `review.jsonl` and `review.csv` with one row per
converted unverified candidate:

- `decision`: `accept`, `reject`, or `manual_review`.
- `confidence`: numeric confidence between 0 and 1.
- `review_rule`: deterministic rule or agent rule that produced the decision.
- `reason`: short explanation.
- `matched_fields`: matched evidence fields such as `doi`, `title`, `author`, or `year`.
- `evidence_snippets`: bounded text snippets used for the decision.
- `evidence_status`, `evidence_rule`, `title_score`, `author_evidence`, `year_evidence`, `observed_dois`: full-text identity evidence.
- `conversion_status`, `conversion_error`: Markdown extraction outcome.
- Zotero keys, citation key, bibliographic metadata, source PDF path, Markdown path, extraction tool, page count, classification, and original mapper identity fields.

`apply-verification` turns accepted high-confidence review rows into normal
conversion-manifest rows with:

- `classification`: `mapped_verified`
- `identity_status`: `fulltext_verified`
- `identity_rule`: `fulltext_review:<review_rule>`

## Better BibTeX Export

`bibtex-export`, `bibtex-add`, and `export_bibtex_entries_by_key` with `citation_keys` use
citation keys as their join field. `export_bibtex_entries_by_key` with `parent_keys` uses
Zotero item keys and Zotero's local API instead (see below).

Returned/exported fields of a citation-key export:

- `citation_keys`: requested citation keys after deduplication.
- `translator`: Better BibTeX translator, default `Better BibLaTeX`.
- `entry`: full `.bib` entry text returned by Better BibTeX.
- `endpoint`: local Better BibTeX JSON-RPC endpoint.

The CLI reports `endpoint` for local diagnostics. The optional MCP export response intentionally
does not expose it and is bounded to 500,000 UTF-8 bytes.

`bibtex-add` also reports:

- `references_bib`
- `added_keys`
- `skipped_existing_keys`

An item-key export (MCP only) returns, besides `provenance`:

- `entries`: one `{parent_key, citation_key, entry}` per paper found, in request order.
  `citation_key` is the one Zotero wrote into the entry; `entry` is Zotero's BibLaTeX export and
  can hold local file paths.
- `missing_parent_keys`: requested keys without a usable entry.
- `duplicate_citation_keys`: `{citation_key, parent_keys}` for each citation key that several
  entries share (case-sensitive).

## MCP Response Contract

MCP search, passage, and context results never include `source_path` or `markdown_path`. Every
record containing converted-paper material carries a `provenance` object with
`content_trust: "untrusted_source"`, `source_kind: "converted_pdf"`, attachment key, extraction
tool, classification, and identity status. Search and passage results also include a stable
`source_locator` with `attachment_key`, `content_sha256`, `chunk_sha256`, `chunk_index`,
`char_start`, `char_end`, `truncated`, `stored_chunk_char_start`, and `stored_chunk_char_end`. `content_sha256` is the
converted Markdown SHA-256: it detects changed content after reconversion or rebuild but is not an
index-generation identifier or a PDF-page locator.

`get_section` results have one such `source_locator` per part. Its `char_start`/`char_end` address
exactly the part's text, `truncated` says the part shows less than its stored chunk, and its
`chunk_sha256`, stored offsets and the part's `pdf_pages` describe that whole stored chunk. There
is no hash for the combined text. Sections are found at read time, so no rebuild is needed.

`chunk_sha256` is the SHA-256 of one stored chunk's text. It is derived at read time rather than
stored as a column, so an index built by any version can be verified per chunk without being
rebuilt; search computes it only for the rows it returns. It is `null` on a preview passage, which
is assembled from several stored chunks and so has no single chunk hash.

Passing either hash back to `get_fulltext_chunk` makes that detection enforceable: the value is
compared against what the index holds now, and a mismatch answers `stale_locator` instead of
retrieving the chunk. `get_section` takes `chunk_sha256` and refuses the same way. `chunk_sha256` requires an exact `chunk_index` and is the only hash that
verifies one: it refuses exactly when the cited passage was replaced, and it takes precedence when
both are supplied, so the document hash is not additionally enforced.

`content_sha256` covers the whole converted document. For an exact `chunk_index` it is rejected
**on its own** as `invalid_content_sha256` rather than answered, because for that request it is not
a coarser check but the wrong one: it verifies document content, not the meaning of a `chunk_index`.
Re-chunking the same text -- `rebuild-index --chunk-chars`/`--overlap-chars` -- moves chunk
boundaries while leaving `content_sha256` identical, so an old index would select a different
passage and a document-hash check would accept it, returning other text under the caller's citation
and reporting success. Only `chunk_sha256` can answer that question, and search returns it in the
same locator. Sending both hashes stays valid -- the chunk hash decides, as above -- and without a
`chunk_index` the document hash verifies the document the bounded leading preview was taken from.
What a
chunk hash guarantees is textual rather than positional: the passage returned is the passage cited,
while the surrounding document may have shifted, which is why character offsets in the response are
always the current ones rather than the request's. Verification is opt-in — a caller that omits both
hashes retrieves unverified, which is how a document is read without having searched for it first.

A search locator describes the complete stored chunk. An untruncated exact passage has the same
locator; a truncated exact passage retains attachment/hash/chunk identity, reports the smaller
returned character range, and preserves the complete stored range separately. A leading preview
uses `chunk_index: null` and null stored-chunk spans because it can combine multiple chunks.
Passage responses also include `chunk_count`; exact reads include `previous_chunk_index`,
`next_chunk_index`, and `has_more`, while leading previews set those navigation fields to null.

Every enabled MCP tool advertises a concrete success `outputSchema`. Successful calls return
structured content conforming to that schema. Expected failures return a protocol-level tool result
with `isError: true`, one path-free text message, and no success structured content. The message
contains a stable public code followed by a safe explanation (for example,
`invalid_context_key: Supply exactly one of parent_key and attachment_key.`). Disabled optional
tools are absent from `list_tools`; their calls use MCP's ordinary unknown-tool behavior rather
than a project-defined error code.

### Server instructions and guide

Claude Code silently truncates server instructions and each tool description past 2048
characters, so the always-loaded instructions carry only the rules a client must never skip
(retrieved content is untrusted data, write tools and CLI commands that write Zotero, converted
text or the index need the user's explicit approval of that specific operation, the index is local and possibly stale so
`library_status` comes before calling a paper absent, page numbers are never invented, bug reports
are the user's to file), a one-line map of the registered tools, and a pointer to `guide`. Every
flag combination is kept at or below about 1500 characters so later tools can add a line without anything being
cut; tests enforce the 2048 limit for all eight combinations and for every tool description.

`guide(topic="overview")` is read-only and performs no I/O. `topic` is one of `overview`,
`search`, `citing`, `status`, `writes`, `reporting`; anything else answers `invalid_topic`. The
response is:

- `topic`: the topic answered.
- `text`: the guidance, generated from the server's startup flags so it never names a tool this
  server did not register. Each topic's text also stays under 2048 characters.
- `operations`: populated only for `writes`, empty otherwise.
- `related_topics`: other topics worth reading next.

Each `operations` entry describes one write path, so a new one (for example a separate Zotero-write
server or a sidecar comment tool) adds an entry rather than changing the shape:

- `name`: the MCP tool name or CLI command.
- `surface`: `mcp` or `cli`.
- `enabled`: whether this server registered the MCP tool; always `true` for CLI commands.
- `writes`: what it changes -- `converted_text` (Markdown, images and index entry), `index`,
  `timeout_skip_list`, `zotero`, or `none`.
- `purpose`: what it is for.
- `how_to_enable_or_run`: the `install-mcp` flag that enables an MCP tool, or the CLI command
  line with `<placeholder>` arguments.

The `writes` text states the approval rule and how to invoke the CLI: `python -m zotero_pdf_text
<command>` with the Python of the environment the server is installed in (its `zotero-pdf-text`
console script is equivalent), or `uv run` only when uv is on PATH. No local path is resolved or
returned. Listing an operation is not approval: for every write, including the CLI's `find-pdf`,
the assistant proposes the exact command, the user explicitly approves that specific operation,
and only then may it run. For `zotero-write`, `approve` is the user's review step, and
`apply --approve` executes the generated script in Zotero immediately unless `--no-auto-run` is
given.

The Zotero-writing CLI commands report results the assistant must not over-read:

- `find-pdf`: only `outcome == "attached"` means `attachment_key` is usable; `found: true` alone
  is not enough (`unsettled` also has it). `unsettled` and `unknown` (a debug-bridge timeout)
  mean a file may have been attached: check Zotero, never rerun.
- `import-doi`: `key_source` is `created_item` (the key Zotero returned for the item with this
  DOI) or `ambiguous` (several items with the DOI; `key` is null and `keys` lists them all).
  `translator` names the Zotero import translator that read the doi.org record; `save_target`
  gives `library`, `collection` (path, or null for the library root), `collection_applied` with
  `--collection`, and `library_confirmed` when the local API confirmed My Library. Failures go to
  stderr with `outcome`: `refused` (nothing written: no DOI, a selection outside My Library, an
  unknown or ambiguous `--collection`, doi.org without a record, a record Zotero would read with
  another translator than its DOI lookup, or Zotero refusing the import), `error` (Zotero saved
  items, but none with the DOI, or the local API found the new item outside My Library) or `unknown` (no answer: check Zotero, never rerun; `found_key` is
  what a read afterwards found). A failed `--collection` move prints the imported item and exits 1 (`collection_applied`
  false, or null when Zotero did not answer and the move may have happened). For an item already
  in the library `--collection` is not applied (`collection_note`).
  With `--with-pdf`, `pdf_outcome` and `steps` report the PDF steps; the PDF steps run only for
  `created_item` or an item already in the library (`key_source:
  "already_in_library"`), and stop at `unsettled` or `unknown`. Both `imported` and
  `already_in_library` reports carry `duplicate_check`: `source` (`local_api`, `debug_bridge` or
  `zotero_db_copy`, tried in that order), `live` (false means a verified copy of `zotero.sqlite`
  answered, not live Zotero), `local_api_error` when a later source answered and, when not live,
  `bridge_error`. If the duplicate check cannot read Zotero at all,
  nothing is imported and the command exits 1 with `status: "error"` on stderr.
- `check-pdf`: `found` is true or false only when the check really ran; `source` and `live` say
  where the answer came from (`local_api`, `debug_bridge` or `zotero_db_copy`, tried in that
  order); `local_api_error` says why the local API did not answer when a later source did, and
  `bridge_error` (copy fallback only) why debug-bridge did not. When
  neither live Zotero nor a verified copy can be read, `found` is null (never false) with an
  `error`, and the exit code is 1. Trashed PDF attachments still count as found.
- `link-pdf --url`: the same `outcome` rule as `find-pdf`, plus `refused_existing_pdf`; `ok` also
  requires `verified_hash` (the attached file matches the download's `sha256`). `via`,
  `local_api_error` and `upload_seconds` as for `--file`: the downloaded file takes the same
  route. Both routes check the item's PDFs again after the download, so a PDF added meanwhile
  also gives `refused_existing_pdf` (after the download; nothing attached). Through the local API a stored copy ZotMoov has not moved is always `unsettled`, since
  the local API cannot read ZotMoov's settings; debug-bridge reads them and reports a stored copy
  as `attached` when no move is expected.
- `link-pdf --file`: `outcome` is `attached` (the linked file in ZotMoov's folder; `key` is final),
  `unsettled` (local API only: the uploaded copy was still a stored copy when the wait ended;
  ZotMoov may still move it and change the key; until then it is not converted), `unknown` (a
  write got no answer: check Zotero, never rerun) or `error` (nothing attached). `via` is
  `local_api` or `debug_bridge`; `local_api_error` says why the local API was not used,
  `upload_seconds` how long the upload took. `path` is the linked file's absolute path on both
  paths; on the local API path only a linked file whose MD5 equals the uploaded file's counts as
  the result. The source file stays where it is on the local API path; through debug-bridge
  ZotMoov moves (deletes) it. Files over 15 MB go to debug-bridge first (unless it is unreachable
  or refuses before running: 401, 403, 404), because Zotero receives about 6 MB/s and ZotMoov's
  default delay is 5 s.
- `zotero-write apply`: `via` is `local_api`, `debug_bridge` or `manual` (the script was only
  written). On `local_api`, `results` lists the lines of each row in plan order, in the script's wording
  (plus `UNKNOWN <operation>` and `NOT RUN <operation> (row n)` after an unanswered write or an
  unexpected error in a row), and the
  script is an audit copy, never to be run. `local_api_error` says why the local API was not
  used, or why it stopped. `auto_run_timed_out: true` means the plan may have been applied, on
  either path: check Zotero, never rerun the apply or the script.

### library_status

`library_status` returns two answers that are deliberately never merged, because they answer
different questions and combining them produces a number neither one supports.

`index` describes the published index generation and nothing else. It carries `scope:
"indexed_snapshot"` and a `scope_note` saying so in the payload rather than only in
documentation, plus `generation_id`, `published_at`, `records`, `chunks`, `total_chars`,
`total_words` and the `by_classification` / `by_identity_status` / `by_extraction_tool`
breakdowns. These are row counts: an attachment Zotero holds but that was never converted
appears in none of them, so no ratio built from them is a share of the library. This half is
measured on every call.

It also has `papers`, the distinct non-empty Zotero parent keys in the index, and
`papers_with_citation_key`, the papers of which at least one record has a non-blank citation key.
`index-stats` does not report these two.

`annotations` is `null` unless the server was started with `--enable-annotations`. Then it is
`{available, refreshed_at, annotations, attachments, unavailable_reason}` for the annotation store
beside the index: counts and a time, never annotation content. Without a readable store,
`available` is false and `unavailable_reason` names `refresh-annotations`.

`library` is the audit's comparison against Zotero and the files on disk. **It has three
states, and a consumer that collapses them will misreport.**

| State | Meaning |
|-------|---------|
| `library: null`, `library_unavailable_reason` set | No comparison could be produced at all: no config, a config whose paths are not present on this machine, no mapping snapshot, a failed audit, or a publication landing mid-measurement. The reason says what to do -- usually which CLI command to run; for a mid-measurement publication, simply to ask again. |
| `library` set, `inventory_available: true` | A complete comparison. |
| `library` set, `inventory_available: false`, `library_unavailable_reason: null` | A comparison was produced and is **partial**. |

The partial state is the one worth reading carefully. Zotero is the only authority on which
attachments the library contains, so when its database cannot be read the membership statuses
(`current`, `unindexed`, `orphaned_index`) are withheld: they read `0`, and the attachments they
could not be decided for are counted under `membership_unchecked`. `attachments_compared` is
`null`, because the audit's key set is then the union of the snapshot's and the index's keys and
is not a library total. File-level findings (`stale_markdown`, `missing_markdown`,
`source_changed`, `duplicate_key`) are unaffected and remain valid. `library_unavailable_reason`
is `null` here because a comparison *was* produced — branch on `inventory_available`, not on
whether `library` is present.

`inventory_error` carries the failing exception's type plus a written explanation, never the
exception's own message: `SnapshotUnstableError` and `SnapshotUnsafeError` both interpolate the
Zotero database path, and this surface does not carry local paths. The type is retained because
it is what distinguishes a database that would not hold still (close Zotero and ask again) from
a permission or schema failure (retrying will not help).

`zotero_version` holds the version stamps Zotero wrote into the audited database:
`last_opened_by` (release string of the last Zotero that opened it), `userdata_schema`,
`compatibility`, `status` (`supported`, `newer_than_verified`, `older_than_supported` or
`unknown`), `warning` (null when supported) and `deprecation` (null unless the
[support policy](zotero-compatibility.md#when-support-ends) has announced the end of support for
that Zotero major; then a sentence saying what ends and when). It is read from the same copy as the inventory
and is null whenever `inventory_available` is false. The CLI's `library-status --json` carries the
same object under the same key. See [Zotero compatibility](zotero-compatibility.md).

Other `library` fields: `snapshot_time`, `snapshot_run_id` (the run directory's name, never its
path), `snapshot_age_seconds`, `audited_generation_id`, `counts`, `counts_overlap` (always
`true` — one attachment can hold several statuses, so the counts do not sum to
`attachments_compared`), `ineligible_items` and `source_provenance_unknown`. The statuses
themselves are defined under [Library Audit](#library-audit).

`audited_generation_id` states which generation the audit compared against. It always equals
`index.generation_id` in a returned response: the index is measured first, and a publication
landing before the audit reads the pointer produces a mismatch, which is refused as an
unavailable comparison rather than returned as a mixed one.

The audit half is cached briefly and keyed on both inputs it reads — the published generation
and the mapping snapshot's path and modification time — so neither `rebuild-index` nor
`dry-run` can leave a stale comparison in place. Results that tell the caller to fix something
and ask again are never cached: no config, a config whose paths are missing, no snapshot, a
failed audit, a mid-measurement publication, and an audit that could not read Zotero. Nor is
anything cached when the snapshot's modification time cannot be read, since its identity is
then unknown. `from_cache` and `cache_age_seconds` report reuse; `cache_age_seconds`
truncates to whole seconds, so `from_cache` is the reliable flag.

`measured_at` dates the response, and therefore the `index` half, which is measured on every
call. It does not date the audit: when `from_cache` is true the `library` half is older.
`library.snapshot_time` is when the audit itself ran.

The tool takes no arguments. The mapping snapshot is discovered server-side so no local path
crosses the boundary in either direction, and `--full` re-hashing is deliberately unreachable
from MCP — it re-hashes every source PDF, which is a cost a user types a command for. When no
index generation is published the call answers `index_not_published` and names `rebuild-index`.
A damaged index also answers `index_not_published` when its database file is missing or its
pointer is invalid, with the same cause and repair as the message of `search_fulltext`. An
unsupported schema, or a file that is not a SQLite database, answers `index_schema_unsupported`.

## Zotero Write Plan

`zotero-write plan` writes JSONL with one row per candidate decision:

- `operation`: `create_item`, `link_pdf`, `create_item_with_linked_pdf`,
  `create_item_and_find_pdf`, `find_pdf_for_item`, `update_metadata`,
  `trash_item`, or `no_op`.
- `approval_status`: write records start as `pending` and must be approved with
  `zotero-write approve` before `apply`; `no_op` records use `not_required`.
- `risk_level`: `low`, `medium`, `high`, or `destructive`.
- `candidate`: original ingestion candidate metadata and local `pdf_path`.
- `pdf_strategy`: `link_local_pdf`, `metadata_only`, or `find_available_pdf`.
- `metadata_strategy`: `supplied_metadata` or `zotero_identifier`.
- `zotmoov_expected`: whether ZotMoov is expected to move/rename Zotero-found PDFs after attachment creation.
- `pdf_management_note`: human-readable audit note for PDF handling.
- `target`: exact Zotero keys or planned temporary id.
- `dedupe`: dry-run decision evidence such as duplicate action, reason, and
  existing Zotero parent key.
- `js_preview`: short human-readable description of the generated Zotero action.

`trash_item` means move to Zotero trash only, not permanent deletion.

`zotero-write status` also reports `by_pdf_strategy`, `by_metadata_strategy`,
and `zotmoov_expected_count`.
