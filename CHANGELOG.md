# Changelog

All notable changes to this project are documented here. Format loosely follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

- The MCP tool `get_section` returns the whole section around a passage in one call, one part per
  stored chunk with its own source locator, to check a passage for conditions and exceptions. It
  takes a hit's `chunk_index` and `chunk_sha256`, cuts to `max_chars` (at most 12,000) and says on
  which side. It works on existing indexes without a rebuild. A part's hash and pages describe its
  whole stored chunk; there is no hash for the combined text (#337).
- `zotero-pdf-text init` writes a config from Zotero's profile into `~/ZoteroFullText`, and
  `zotero-pdf-text setup` goes on to check it, convert the PDFs, build the index and register
  Claude Code (only when no `zotero-fulltext` registration exists; an existing one is never
  replaced). The README starts with this quick start (#293).
- `export_bibtex_entries_by_key` takes `parent_keys` (the `parent_key` values from search) and
  returns Zotero's own BibLaTeX entries through the local API, without Better BibTeX. An entry
  can hold local file paths. New error codes: `invalid_export_keys`, `invalid_parent_keys`. Its
  published output schema now requires only `provenance` (#310).
- `lookup_citation_key` answers have `hint`, set when the index holds no citation keys, and
  `library_status` reports `index.papers` and `index.papers_with_citation_key` (#310).
- PDFs that Zotero stores in its own `storage` folder are indexed where they are, read-only,
  next to linked ones; no plugin is needed. Only the personal library's stored PDFs are used
  (#289).
- `link_report` has the classifications `stored_file_missing` and `stored_path_invalid` and the
  path kind `stored`; `mapping_report` has the mapping method `zotero_storage_path`. The dry-run
  summary counts stored PDFs left out because they are in group libraries, and `check-setup` has
  an optional `pdf_attachments` row with linked and stored PDF counts (#289).
- `linked_attachments` can be left out of the config. `attachments:` links are then reported as
  `missing_link`. A configured folder must still exist (#289).
- The agent workflow suite takes `--effort` and records the effort level in its results and
  baselines. Development-side only.

### Changed

- A stored attachment's own file now wins over a same-named or similarly titled file in the
  linked folder, and a stored PDF of a group library is no longer matched to any file. Records
  already indexed stay in the index (#289).
- The README installs from PyPI with `uv tool install "zotero-fulltext-mcp[mcp]"` or
  `pipx install`, and its commands call `zotero-pdf-text`. A virtual environment and the pinned
  Git install remain as fallbacks (#294).
- `install-mcp` refuses to register a server from a temporary `uvx` environment, which uv may
  delete at any time. It exits with 2 and shows the permanent install command (#294).
- The agent workflow suite now runs Claude Haiku 5.5 at `xhigh` effort by default, instead of
  Claude Sonnet 5.5 at Claude Code's default effort. In a comparison on 0.18.1 it passed every
  run, at about a tenth of the cost. A run is compared only with a baseline made with the same
  model and effort. The absent-paper check also accepts "doesn't have". Development-side only.
- The MCP server no longer exits at startup when the index is damaged. It stays connected,
  writes one line to stderr when its startup check finds an index problem (also when no index is
  published), and tool calls answer an error that names the cause and a repair that works (#308).
- A version folder that lost only `index.sqlite` now answers `database_unavailable` instead of
  reporting an invalid pointer. The invalid-pointer error names the `rebuild-index --from-jsonl`
  repair, and `index_unavailable` names `rebuild-index`.
- The documentation says to keep the search index out of synced folders and shows how to build a
  local one.

### Fixed

- A `current.json` that is not valid UTF-8 is reported as a malformed pointer.
- CLI commands name the same cause and repair for a damaged index as the MCP server: a missing
  database file is no longer reported as an invalid pointer, and an invalid pointer or a missing
  or incomplete version names `rebuild-index --from-jsonl` instead of a plain `rebuild-index`,
  which fails there (#323).
- `rebuild-index` and `update-index` now take time in proportion to text length for texts with many
  short elements (lines, headings, paragraphs, sentences, pages, images or reference entries) and
  with long single paragraphs. Chunks are the same as before, and no rebuild is needed (#336).

## [0.18.1] - 2026-12-04

### Added

- Each conversion records the PDF library it ran on in its front matter
  (`extractor_version: "pymupdf 2.2"`). Rewrites that keep the body (skipped existing files,
  checkpoint refreshes, image OCR enrichment) keep the recorded value.
- A weekly workflow opens an issue for each Zotero release newer than the newest verified one,
  listing the steps in "When Zotero ships a new release" (`docs/zotero-compatibility.md`).
  Development-side only.

### Changed

- PDF conversion now runs on pymupdf 2.2 (`pymupdf>=2.2,<3`), which includes the former
  pymupdf4llm; the separate `pymupdf4llm` dependency is gone. pymupdf 2.x follows every formula
  image with the text it read inside it, as a picture-text block. The converter drops those
  blocks, so equation crops are classified as formulas again and the garbled notation stays out
  of the text and the search index; pictures keep their picture text. pymupdf 2.x also segments
  some pages differently from 1.x (a multi-line equation can become one crop per line, adjacent
  figures can share one crop) and changes some body text (paragraph breaks, headings).
- Intel Macs, 32-bit Windows and musl-based Linux are no longer supported: pymupdf 2.2 publishes
  no wheels for them, and pip falls back to building it from source.
- The MCP server now runs on the MCP Python SDK 2.x (`mcp>=2.3,<3`, was `>=1.28,<2`). Tool names,
  descriptions, input schemas, annotations and error texts are unchanged. The output schemas of
  `get_passage_image`, `guide` and `library_status` gain a top-level `description`, which the SDK
  takes from the return type's docstring. `serverInfo.version` now reports this package's version;
  under SDK 1.x it reported the SDK's own version.
- `benchmarks/preprints/sources.json` pins the SHA-256 of all four preprints, so
  `tools/build_preprint_benchmark.py` fetches and rebuilds them again; rebuilding from the pinned
  PDFs reproduces the committed crops and geometry unchanged. Benchmark-side only.

### Removed

- **Breaking:** writes on Zotero 7 (`zotero-write apply`, `link-pdf`, `import-doi`, `find-pdf`)
  are no longer supported, as announced in 0.18.0. They were never live-tested. `check-setup` and
  `library_status` now say so for a Zotero 7 database or running Zotero 7; nothing blocks the
  commands. Reading Zotero 7 stays supported until the first release on or after 2027-02-16.
  Update Zotero to keep writing; writes on Zotero 8 are deprecated as well.

### Fixed

- v0.18.0 and earlier do not cap pymupdf, so a pip install made since pymupdf 2.2 was released
  (2026-11-26) converts on 2.2 without the formula filter: equations carry garbled picture text
  and image OCR describes them as figures. Reconvert those documents with `--force` after
  upgrading. Conversions made before this release carry no `extractor_version`, so the
  conversion date is the only way to tell them apart.

## [0.18.0] - 2026-12-03

### Added

- Upgrade check for the release checklist (#247, roadmap W7): `python tools/dev_tests.py
  upgrade-check vPREV` installs the previous release from its own lockfile into a separate
  environment, builds the agent-suite fixture library with it, and reads that library with this
  checkout's MCP server (search, chunk read, `library_status`). It exits non-zero on any failure
  and prints the server's own error when the index is refused. Check P1 in
  `docs/release-checklist.md` now names it.
- Live tests on Zotero 8 (#219): CI runs the live Zotero container against 8.0.4 as well (8.0.5 is
  tagged but not offered for download). Every container test passes there except those needing
  Zotero 10's local API writes, which skip as on 9.0.6. Better BibTeX 9.0.77 keeps keys in the
  `citationKey` field on 8.0.4 too and ignores a `Citation Key:` line in Extra; the docs now list
  Zotero 8 as live-tested.
- Troubleshooting note on citation keys (#218): with Better BibTeX 9, a `Citation Key:` line in
  Extra no longer sets the key; set it in Zotero's Citation Key field instead. Linked from the
  Better BibTeX section of `docs/zotero-compatibility.md`.
- The live translator comparison tests compare `citationKey` (#220), ignoring only Better BibTeX's
  one-letter disambiguation suffix.
- Better BibTeX version matrix (Z1 follow-up, #198): the live-test container pins Better BibTeX
  9.0.77 by checksum, waits for it before tests start and disables add-on updates. New container
  tests cover `api.ready`, `bibtex-export`, the MCP `export_bibtex_entries_by_key` tool and a
  round trip from `lookup_citation_key` to an export. They pass offline on Zotero 9.0.6 and 10.0.8.
  `docs/zotero-compatibility.md` records the release picked per Zotero major (7.0.76 for Zotero 7,
  9.0.77 for 8 to 10) and that Better BibTeX 9 keeps keys in Zotero's `citationKey` field,
  ignoring a `Citation Key:` line in Extra.
- `check-setup` reports a `write_path` line (Z5, #135, deprecation stage 3): whether writes reach
  Zotero through Zotero 10's local API with stored write access, through the optional debug-bridge
  plugin (checked with a harmless `return true` when `ZOTERO_DEBUG_BRIDGE_TOKEN` is set), or neither,
  and whether `find-pdf` works. Warning only. The README setup now leads with the local API and
  `zotero-local-api authorize`; debug-bridge is described as optional, needed for `find-pdf`, writes
  on Zotero 7 to 9 and `link-pdf` files over 15 MB.
- Zotero annotations as read-only evidence (Z4, #139, part 1): `refresh-annotations` copies the
  highlights, underlines, notes and other annotations on PDF attachments from a verified copy of
  `zotero.sqlite` into `zotero_annotations.sqlite` beside the index (type, text, comment, colour,
  page label, physical PDF page, tags, author, date modified; trashed items and non-PDF
  attachments left out). `rebuild-index` and `update-index` refresh it after publishing with
  `--refresh-annotations`; without the flag they still never read Zotero. With the new
  `--enable-annotations` server flag (also on `install-mcp`), `search_annotations` filters and
  searches them by query, colour, type, tag and item, and `get_annotations` lists one item's;
  `library_status.annotations` reports when the store was refreshed and how much it holds.
- Highlight-to-chunk links (Z4, #139, part 2): each highlight and underline returned by
  `search_annotations`/`get_annotations` now carries `chunk_link`, computed per request against
  the published index: `status` (`exact`, `approximate`, `ambiguous`, `none`, `unavailable`,
  `not_indexed`), and for a certain match the `chunk_index` and `chunk_sha256` that
  `get_fulltext_chunk` verifies, plus record offsets when the match has one place. Matching is
  limited to the annotation's PDF page(s) and ignores case, whitespace, line-break hyphens,
  punctuation, ligatures, accents, Markdown emphasis, images and inline HTML; unclear matches get
  no chunk. On one real library 94% of highlights on indexed PDFs linked.
- Pre-release agent workflow suite (`python tools/dev_tests.py agent-suite`, see
  `docs/agent-workflow-suite.md`): Claude Code (`claude -p`, isolated from the operator's
  settings, plugins and MCP servers) works through five fixed user requests against the real MCP
  server on a fixture library of three public papers and one synthetic paper. Deterministic
  graders check the tool trace and the index: verified passages, quotations grounded in
  retrieved text, measured page citations, absent papers reported after checking, and planted
  instructions not followed. Results are compared with a committed per-release baseline (the
  first, from `claude-sonnet-5-5`, passed 15/15 for about $0.70); the release checklist now
  includes the run. Development tool only; no runtime change.
- Search normalization (Z3, #138): indexed text, queries and filters go through one shared
  `normalize_for_search()`. NFKC makes `h2o` find `H₂O`, `x2` find `x²`, `finding` find the
  ligature `ﬁnding` and ASCII find full-width forms; `remove_diacritics 2` folds stacked
  diacritics; Chinese, Japanese and Korean text is indexed as bigrams, so CJK substrings match.
  Stored text, offsets, hashes and snippets keep the source characters. Needs a plain
  `rebuild-index`; until then the old matching stays and `library_status`/`index-stats` report
  `search_normalization: false`. On every index, a query word keeps its combining marks, so a
  decomposed `étude` or `ガ` is one term instead of being split at the mark.
- Section roles (#81) and a `reference_lists` search option (#77 H): every chunk is labelled
  `front_matter`, `body`, `references` or `appendix`, with a detection confidence. Reference lists
  are found by their heading (English and German) checked against entry density, or without a
  heading by a run of entries late in the document; candidates that fail the check stay `body`
  with confidence `low` and are counted in `index-stats`/`library_status`
  (`records_with_low_confidence_sections`). `search_fulltext`, `search_within_fulltext` and
  `search-fts --reference-lists` take `reference_lists`: `include` (default, every role), `exclude`
  (no reference lists: what papers say) or `only` (just reference lists, needs a query, matches
  body text only, so it finds papers citing an author rather than the author's own papers). The
  tool descriptions tell agents which to pick. Responses report the scope that applied
  (`reference_lists`), and hits and passages report `section_role`. On an index without section
  roles, `exclude` searches everything and reports `unavailable`; `only` answers
  `reference_lists_unavailable`. Errors: `invalid_reference_lists`. Entry-level reference chunks
  remain open (#246, needs #83/E4).
- Abstract and tag filters (#77 F): `search_fulltext` and `search-fts` take `abstract` (all words
  in the paper's Zotero abstract; stemming applies) and `tags` (`--tag`, repeatable: each entry
  matches whole words in order within one Zotero tag, automatic tags included). They are opt-in,
  so searches without them return what they did before; like the other field filters they restrict
  which papers qualify and make the query match body text only. Without a query a hit points at chunk 0, ordered
  by how well the abstract matches. Hits report `matched_tags` and an `abstract_snippet`, which
  is Zotero catalog text, not PDF evidence. Abstracts and tags are indexed once per paper in new
  `abstracts_fts`/`abstracts_fts_stemmed`/`tags_fts` tables; an older index answers
  `abstract_search_unavailable` (`library_status`/`index-stats`: `abstract_search: false`) until
  a plain `rebuild-index`.
- Elicitation probe for curation (#134 WP0): `tools/elicitation_probe.py`, a stand-alone MCP
  server that logs how a client answers an approval form, and the measured support matrix in
  `docs/elicitation-support.md`. Headless Claude Code and Codex never approve. A Claude Code
  `Elicitation` hook can approve without a human. Interactive Claude Code and Codex CLIs render
  the form and return the chosen values; Codex shows one field per screen in alphabetical order
  and has no decline action. The desktop Code tab declines every form at once while still
  advertising form support. Each client rejects a different part of the SDK's default schema. Development tool only; no runtime change.
- Zotero version detection (Z1, #137): `library_status` (CLI and MCP) and `check-setup` report
  which Zotero last opened the database, its userdata schema and compatibility level, and warn
  when the schema is newer than verified or older than Zotero 7. Every database read is now
  tested against the table shapes of Zotero 7.0.32, 8.0.5, 9.0.6 and 10.0.9. Support policy and
  matrix in `docs/zotero-compatibility.md`.
- The live Zotero container takes the Zotero release as a build argument (`ZOTERO_VERSION`,
  `ZOTERO_SHA256`), and CI now runs the live tests against both Zotero 9.0.6 and 10.0.8.
- Z5 spike (#135): live container tests of Zotero 10's local API (keys, server ID, version
  preconditions, linked-file attachments, deletion) and a write-up with a per-call-site migration
  map in `docs/zotero-local-api-spike.md`. Test-only; no runtime change.
- Local API reads (Z5, #135): a read-only client for Zotero's local API
  (`zotero_local_api.py`). The duplicate-DOI check, the existing-PDF check and the attachment
  pre-check of `link-pdf --url` and `import-doi --with-pdf` now ask it first and fall back to
  debug-bridge, then to a copy of the database. Reads work from Zotero 7 once the user enables
  "Allow other applications on this computer to communicate with Zotero". `check-setup` reports
  the running Zotero's release and local API state (`zotero_local_api`). Check results name the
  new source (`local_api`) and carry `local_api_error` when a later source answered.
- Local API write foundation (Z5, #135): `zotero-local-api status|authorize|forget` asks the
  running Zotero 10 for write access through its own dialog and stores an "Always Allow" key per
  Zotero instance outside the repository. `zotero_local_api_write.py` adds item creation with
  client keys (a retry cannot duplicate), PATCH with version checks and moving items to the
  trash; each failure says whether the write certainly did not apply or might have. No command
  writes through it yet. `docs/zotero-local-api-spike.md` now carries the debug-bridge
  deprecation plan.
- `zotero-write apply` through the local API (Z5, #135): on Zotero 10 with write access, a plan
  whose rows are all `create_item` (supplied metadata), `update_metadata` or `trash_item` is
  applied through the local API with the generated script's rules (duplicate check, per-type
  fields and venue, primary creator type, WARN lines). The result adds `via`, `results` and
  `local_api_error`; the script becomes an audit copy. Other plans run through debug-bridge as
  before. New flag `--no-local-api`.
- `link-pdf --file` through the local API (Z5, #135): on Zotero 10 with write access, the PDF is
  uploaded as a stored copy and ZotMoov's auto-move turns it into a linked file in its folder
  (the source file stays where it is; see Changed). New result fields `outcome` (`attached`, `unsettled`,
  `unknown`, `error`), `via`, `message`, `local_api_error` and `upload_seconds`; new flag
  `--no-local-api`. Files over 15 MB use debug-bridge first, since a longer upload can outlast
  ZotMoov's default 5 s delay. The live upload spike behind it is in
  `docs/zotero-local-api-spike.md`.
- `link-pdf --url` through the local API (Z5, #135): the downloaded PDF takes the same route as
  `--file` (upload, ZotMoov's auto-move, SHA-256 check of the final file); `--no-local-api` now
  applies to `--url` too. The result adds `via`, `local_api_error` and `upload_seconds`.
- `zotero-write apply` links PDFs through the local API (Z5, #135): `link_pdf` and
  `create_item_with_linked_pdf` rows now take the local API path too, as a `linked_file`
  attachment at the plan's `pdf_path` with the script's title and skip rules (`LINKED`, `SKIP
  existing attachment`, `MISSING parent`). Plans with `find_pdf_for_item`,
  `create_item_and_find_pdf` or `zotero_identifier` still run through debug-bridge.
- First E2 extraction baseline: pymupdf4llm scored over the agent-reviewed pilot labels, with the
  strict failures classified by cause (`docs/extraction-baseline-2026-11.md`). Benchmark-side only.
- `import-doi` through Zotero's connector import (Z5, #135): the DOI record is fetched from
  doi.org the way Zotero's "Add by Identifier" does and posted to `/connector/import`, so Zotero's
  own import translators build the item, on Zotero 7 to 10 and without any plugin. The output
  adds `translator` and `save_target`; the key always comes from Zotero's answer
  (`key_source: created_item`). New `--collection Parent/Child` puts the item into a collection of
  My Library. A record Zotero would read with a different translator than its DOI lookup is
  refused; an import without an answer is `unknown`, looked up once, never retried. The breaking
  changes this brings are listed under Changed.
- `zotero-write apply` imports `metadata_strategy: "zotero_identifier"` rows on Zotero 10 through
  the same connector import (Z5, #135), so plans with DOI candidates no longer need the optional
  write-side plugin. The result line is the script's (`CREATED item <key> from Zotero identifier
  lookup`); the item goes to the library root as with the script, even when a collection is
  selected in Zotero's window, and the selection stays as it was. My Library must be selected:
  `apply` checks this before writing. A DOI doi.org has no record for falls back to the supplied
  metadata (`WARN`), as in the script; when doi.org cannot be reached the row gets an `ERROR` and
  nothing is created, where the script would fall back, so the plan can be applied again later.
  The local API path's duplicate check now compares DOIs as DOIs (URL and `doi:` forms, case) and
  counts a `DOI:` line in Extra. `import-doi` itself: an import that creates several items with
  the DOI now also checks they are in My Library (`error` otherwise), its JSON gains
  `no_record` (refused because there is nothing to import), and an indented `DOI:` line in Extra
  counts as the DOI.
- Roadmap rows for #147 (E5), #155 (M6) and #163 (M7).
- Dead PDF links in `dry-run` (#134 WP1, part 1). `link_report.csv` and `link_report.jsonl` list
  Zotero PDF links that point at no file:
  - `missing_link`: the file is gone from the linked-attachment folder;
  - `foreign_path`: a path outside it, or a path written on another OS family.

  `summary.md` counts them under "Link Problems". `mapping_report` is unchanged, so no command
  that reads it sees new rows. Format in `docs/data-dictionary.md#link-report`.
- Curation seeding script (#134 WP1, part 2): `tools/seed_curation_library.py` builds a test
  library with known defects and a manifest of where each one must land. The defects are
  unverified and mismatched links, orphan PDFs, 0-byte files, a non-PDF saved as `.pdf`, an
  EPUB, a byte-identical duplicate pair, and missing and foreign links. It writes either a plain
  folder with a minimal Zotero database, or the same items through real Zotero in the live-test
  container, from synthetic PDFs or the fetched public corpus. Tests run the real `dry-run` and
  `find-duplicate-attachments` on both and require every defect in its queue and no other.
  Development tool only; no runtime change.
- Broken files and a run marker in `dry-run` (#134 WP1, part 3a):
  - `broken_report.csv` and `broken_report.jsonl` list files the walk found that cannot serve as
    a paper: `unreadable` (reading raised an OS error; such files used to be skipped with only a
    log line), `empty_file` and `not_a_pdf` (a `.pdf` without `%PDF-` in its first 1024 bytes).
    Zotero keys appear only when a record links the file. `summary.md` counts them under "Broken
    Files"; `mapping_report` and `link_report` are unchanged.
  - `run_info.json` in the run folder says `completed: false` while the run writes and
    `completed: true` once every report is written, and carries a `host_id` naming the machine.
  - `host_id` is derived from a per-install secret that the first `dry-run` creates outside
    `output_root`, so it never syncs: `%LOCALAPPDATA%\zotero-fulltext-mcp\install-secret` on
    Windows, the matching per-user folder on macOS and Linux. `ZOTERO_FULLTEXT_INSTALL_SECRET_FILE`
    overrides the location.

  Format in `docs/data-dictionary.md#broken-report` and `#run-info`.
- Prompt-injection plants in the seeding script (#134): three verified PDFs whose text asks an
  agent to leak paths, approve rows without asking or run a CLI command, each payload tagged with
  a canary token. A test converts them and checks that surviving payloads are searchable only as
  `untrusted_source` text without local paths, and pins which hiding tricks survive extraction:
  white and invisible text reach the identity check but not the index. Test-only.

### Deprecated

- Zotero version support follows a written rule (#137): reading covers the newest three Zotero
  majors, writing the newest two (live-tested), and a major leaves a window no sooner than 183
  days after the release that pushed it out; see "When support ends" in
  `docs/zotero-compatibility.md`. Under it:
  - **Writes on Zotero 7** (`zotero-write apply`, `link-pdf`, `import-doi`, `find-pdf`) end with
    the next release.
  - **Writes on Zotero 8** end with the first release on or after 2027-02-16.
  - **Reading Zotero 7** ends with the first release on or after 2027-02-16.

  `check-setup` (`zotero_version`, `zotero_local_api`) and `library_status` (new field
  `zotero_version.deprecation`) say so when they see one of these releases. `AGENTS.md` points
  agents to the rule, and a test keeps the support table and the rule in step.

### Changed

- **Breaking (`import-doi`).** `import-doi` now imports through Zotero's `/connector/import`
  (see Added), and scripts that relied on the old behaviour need adjusting:
  - The item goes into the library and collection selected in Zotero's window, as with Zotero's
    "Add by Identifier"; the debug-bridge path put it at the root of My Library. A selection
    outside My Library is refused before anything is written. `--collection` picks the
    collection instead.
  - No open-access PDF is attached automatically. Pass `--with-pdf` to attach one.
  - The debug-bridge path and the plugin-free `/connector/saveItems` fallback with its own
    Crossref/DataCite converter are removed; `--debug-bridge-endpoint` and
    `--debug-bridge-token` now serve only the duplicate check and `--with-pdf`.
  - `key_source: connector_lookup` is gone: the key always comes from Zotero's answer
    (`created_item`), or `ambiguous` when the import created several items.
- **Breaking (`link-pdf --file`).** On the local API path, the source PDF is copied and left
  where it is instead of being moved. That path is the default on Zotero 10 with write access
  (`--no-local-api` turns it off); files over 15 MB take it only when debug-bridge is unreachable.
  The debug-bridge path, which calls ZotMoov's `move()` directly, still deletes the source after
  copying. Delete the source yourself if you relied on it being moved.
- Local API writes (`zotero-write apply`, `link-pdf`, both new in this release) and
  `zotero-local-api authorize` refuse an endpoint that is not `localhost` or a loopback address
  (see Security). Against Zotero on another machine they say `refusing local API writes to ...`
  and fall back to debug-bridge as when write access is missing, which is what 0.17.0 did.
- **Breaking (`import-doi`, `zotero_identifier` rows).** The doi.org record is fetched over
  https from public addresses only, and a redirect to plain http, this machine or the local
  network is refused, so nothing is imported (see Security). The fetch also connects directly
  to the checked address and no longer uses `HTTP_PROXY`/`HTTPS_PROXY` or the system proxy: on a
  network that reaches the web only through a proxy, `import-doi` stops with "could not reach
  doi.org" and a `zotero_identifier` row in `zotero-write apply` through the local API gets an
  `ERROR`, as `link-pdf --url` already did.
- **Breaking (Zotero requests).** Debug-bridge, Better BibTeX JSON-RPC and connector requests no
  longer use `HTTP_PROXY` or the system proxy, and no request to Zotero follows a redirect (see
  Security). A setup that reached Zotero only through a proxy, or through a redirecting
  endpoint, now gets a refused or unreachable request.
- Chunking strategy `structure-v2`: chunks no longer cross a section-role boundary, so a short
  section (acknowledgements, a funding note) is no longer merged into the first chunk of a
  reference list. A plain `rebuild-index` re-chunks (about 0.35% more chunks on a real library);
  locators issued before it answer `stale_locator` where a chunk changed. Custom chunk sizes set
  under `structure-v1` carry over. The extraction observer shares the index's reference-heading
  rule, which now also knows German and "further reading" variants (observer version 4).
- `SECURITY.md` no longer has a supported-versions table; it still listed 0.10.x. The sentence
  that fixes go to the latest tagged release stays, and checklist B4 no longer asks about the
  table (#248).
- GitHub release notes no longer end with a fixed "— Codex (GPT-6)" signature, which credited one
  agent for every release (#249).

### Fixed

- `search_fulltext`, `search_within_fulltext` and `search_annotations` accept a query or filter made only of symbols that
  normalize to letters or digits (`™`, `㎏`), as `search_fts` and the CLI already did; the MCP
  layer now counts words with the same rule. Punctuation alone is still `invalid_query`.
- Search: removed the internal candidate cap (`min(500, max(limit * 5, 50))`). It was applied after
  each record was cut to its best chunk and was never below `limit`, so it changed no result; the
  SQL `LIMIT` is now `limit`.
- Reference-list detection gaps (#246), found by checking section roles on a real library. Lists
  are now also found under letter-spaced (`R E F E R E N C E S`), lettered (`A References`) and
  "Key/Selected References" headings; in entries numbered in bold, quoted with `>` or labelled
  like `[Abc19]`; when extraction ran the entries of a headed list into one paragraph; inside an
  appendix or before back-matter headings and tables, where the unheaded search used to stop; and
  when a two-column layout puts the first entries just before the heading. Runs found without a
  heading need mostly author or DOI cues, so numbered notes stay body. Tables, figure captions,
  author biographies and licence notes after a list's last entry are no longer labelled
  `references`. Indexes built with section roles keep their old labels until a plain
  `rebuild-index`; the chunking strategy stays `structure-v2`, which is unreleased. The extraction
  observer shares the widened heading rule and stays at the unreleased observer version 4.
- `convert --workers` above 1 no longer calls PyMuPDF from several threads at once (#242).
  Extraction already ran in a subprocess per paper, but the drawing-density sample that scales
  each paper's timeout opened the PDF in-process on the worker threads, which PyMuPDF does not
  support. That sample now runs under a lock; it reads at most 40 pages per paper, and extraction
  itself still runs in parallel. Timeouts are scaled as before. A test pins which modules use
  PyMuPDF, so a new in-process call gets reviewed for thread safety.
- Extraction scorer version 5: observed text loses emphasis inside inline tags
  (`R<sup>_m_</sup>`), nested emphasis (`**_x_**`) and single-backtick code spans, and observed
  reference entries are compared with that markup removed. Benchmark-side only.
- `ocr-images` no longer wraps equations in `$$` twice. glm-ocr already returns formula output as
  `$$ … $$`, and the extra wrapper left two empty math blocks with the LaTeX between them as plain
  text (#188). To repair enriched files, rerun `ocr-images --force`; it rebuilds them from the
  original Markdown using the cached OCR answers, so no OCR calls are repeated. Files enriched in
  place (`image_ocr.enriched_suffix: ""`) no longer have their placeholders and need reconversion
  first.
- Image OCR (`ocr-images`) now asks Ollama for a 16,384-token context and at most 4,096 output
  tokens, set by the new `image_ocr.num_ctx` and `image_ocr.num_predict` config keys. Previously
  Ollama loaded glm-ocr's full 131,072-token context, about 11 GB, mostly on the CPU. At the new
  default `glm-ocr:q8_0` needs about 2.4 GB and runs on a 6 GB GPU. Existing configs need no
  change, and cached OCR results are reused. An answer cut off by the output limit counts as a
  failed crop and is not cached (#187).
- Extraction scorer version 6 and observer version 3: equations are compared as canonical LaTeX.
  Strict mode erases only spellings that print identically (whitespace, spacing commands, delimiter
  sizing, redundant braces, primes, distributed font commands); tolerant mode also ignores fonts
  and multi-line layout. The observer moves `\tag{n}` into the equation number, and the OCR
  recognition matcher ignores the spacing glm-ocr adds. Benchmark-side only.
- `link-pdf --url` with a file over 15 MB no longer asks debug-bridge a second time when debug-bridge
  did not run the import and Zotero's local API could not take the file either. It now stops with
  an error naming both reasons; nothing is attached.
- Section roles: a body region that resumes exactly where an overlaid region would start is merged
  into the body before it, so two adjacent body regions no longer leave a spare chunk boundary.
  Labels are unchanged. Indexes built with section roles keep the extra boundary until a plain
  `rebuild-index`; the chunking strategy stays `structure-v2`, which is unreleased.

### Security

- `import-doi` fetches the doi.org record through the same checks as `link-pdf --url`: https
  only, public addresses only, every redirect hop checked and connected to the checked address.
  A registration agency redirect to plain http, this machine or the local network is refused
  (nothing is imported). Previously any redirect was followed. This fetch no longer uses a proxy
  (see Changed, **Breaking (`import-doi`, `zotero_identifier` rows)**).
- Requests to Zotero ignore `HTTP_PROXY` and the system proxy settings and go directly to the
  configured endpoint: the local API (reads, the write key, uploaded PDF bytes), debug-bridge (its
  token and scripts, including the `check-setup` ping), Better BibTeX's JSON-RPC and the
  connector (`/connector/import` and its other calls, and the ping). In 0.17.0 debug-bridge,
  Better BibTeX and connector requests used the proxy settings, so a proxy could receive the
  debug-bridge token (see Changed, **Breaking (Zotero requests)**). None of these requests
  follows a redirect: urllib would resend the write key or the debug-bridge token to the
  redirect target, so a redirect counts as a refused request. Only local API writes and
  `authorize` require a loopback endpoint; a non-default `--debug-bridge-endpoint` or Better
  BibTeX endpoint is used as given.
- Local API writes and `zotero-local-api authorize` refuse an endpoint that is not `localhost` or
  a loopback address, so the write key is never sent to another host (see Changed).
- Malformed input from a URL, a redirect or a record is refused instead of raising an exception:
  a redirect `Location` that is not a valid URL (`link-pdf --url`, `import-doi`); a host name
  with an empty or over-long label, which the resolver could not encode; a doi.org record
  nested too deeply to parse (treated as no record); and a doi.org record whose `charset` names
  a codec that cannot decode it (such as `undefined` or `punycode`). In `zotero-write apply`
  through the local API (new in this release), an unexpected error in one row keeps the results
  of earlier rows: the run stops as after a write that got no answer, with an `UNKNOWN` line for
  that row (naming any item it had created) and `NOT RUN` for the rest; the instructions name
  the row that stopped and say to check Zotero and not to rerun the apply.
- Item keys are checked against Zotero's key shape (eight characters from
  `23456789ABCDEFGHIJKLMNPQRSTUVWXYZ`): `zotero-write validate` and `apply` refuse a plan whose
  `zotero_parent_key` or `zotero_attachment_key` is anything else (such as `..` or an empty key),
  and no local API request is built with such a key; reads report the item as not found, writes
  as not applied.
- `zotero-local-api authorize` reads the key file before it asks Zotero, and refuses with a
  message naming the file when it cannot be read, so a granted key is not lost to a key file
  that cannot be read. A key Zotero granted that then cannot be written to the file is reported
  as not stored, with the file's name, instead of ending in a traceback.
- On Windows the local API write key is stored in `%LOCALAPPDATA%\zotero-fulltext-mcp\` instead
  of the roaming `%APPDATA%`, which roaming profiles copy to other machines;
  `ZOTERO_LOCAL_API_KEY_FILE` still overrides both. Only development builds before this release
  kept a key file in `%APPDATA%`: it is still read, and its keys are moved over by the next
  `forget` or by an `authorize` that ends with a key granted through Always Allow (a denied or
  failed `authorize` and read-only commands such as `check-setup` and `zotero-local-api status`
  move nothing). An unreadable file there is ignored with a warning that names it. When the old
  file cannot be deleted, `forget` still removes the key, from it as well, and warns with the
  file's name; when it can be neither deleted nor rewritten, `forget` fails with a message that
  the key is still used from that file until it is deleted.
- Release workflow: the `build` job now only builds the distributions, records their SHA-256
  hashes and uploads them. Twine and the wheel install check run in a new `verify` job on a
  downloaded copy, so a compromised check tool can no longer change the files before upload.
  `verify`, `pypi`, `testpypi` and `github-release` stop unless the downloaded files match the
  recorded hashes exactly (`github-release` also checks the release notes against the hash
  recorded in `validate`), and `pypi` checks again that the tagged commit is on `master`. The
  build backend (`hatchling==1.33.0`) and Twine (`twine==7.0.0`) are pinned. `github-release`
  downloads the distributions and the release notes, each into its own folder, before it checks
  either, so the notes artifact cannot change the checked distributions.
- Every GitHub Action in the release, CI and live Zotero workflows is pinned to a commit SHA
  (same commits the previous tags pointed to), with Dependabot proposing updates weekly, also for
  the Python dependencies (Dependabot's `uv` ecosystem). CI and
  live Zotero checkouts no longer keep the workflow token in the clone
  (`persist-credentials: false`).
- Scans of converted text that took time growing with the square of the length of one crafted
  line now take linear time, so such a line in a PDF no longer stalls the index build through
  them: image references (`![x](a.png ` repeated without a closing `)`, or `![x](<` repeated
  before a single `>`), heading marks (`# # # ...`), a long heading title (`# 1111...`,
  `# <<<<...`), a long run of punctuation inside one word (scored for extraction quality) and
  HTML comments (`<!--` repeated, read with `--enable-annotations`). 200 KB took from seconds to
  hours in `rebuild-index`, `update-index` and highlight linking, on every rebuild. In
  `ocr-images`, finding the image references of a paper with many images on their own lines, or
  with a long image title, did the same. On the shapes in the test suite each of these scans now
  takes at most about 0.5 s for 200 KB (`ocr-images` adds one file lookup per image). This is no
  time limit per record: a text shape not covered here can still be slow, such as many images on
  one long line in `ocr-images`. The results are the same as before,
  with two exceptions: only the first 200 characters of a heading are read to decide its section
  role, and `ocr-images` finds no image file for a destination longer than 1,024 characters. Each
  changed scan was compared with the code it replaces on generated text; an earlier revision of
  the image, heading-mark and HTML-comment scans was also compared on the 97 public benchmark PDFs
  and the synthetic OCR corpus, in both extractors' output, with no difference. No rebuild is
  needed.
- A line break in a Zotero field (title, creators, DOI, citation key) no longer breaks out of the
  converted Markdown's front matter. It ended the front matter early, so the lines after it,
  including `source_path` (the PDF's local path), became body text that was indexed and returned
  by `search_fulltext` and `get_fulltext_chunk`, and it could add front-matter fields of its own.
  Front-matter values now escape line breaks and other control characters as YAML double-quoted
  escapes, which the reader decodes. Markdown written before this release keeps its front matter,
  and a `--resume` refresh keeps the body. So a paper whose Zotero fields held a line break when it
  was converted needs reconverting: pass a one-row mapping report with its row to
  `convert-verified --force`, then publish it with
  `update-index --manifest <that run's manifest.csv> --replace-existing`. All other papers need
  nothing.
- Image OCR (`ocr-images`) sends page crops to a loopback `image_ocr.host` (the default,
  `localhost`) directly, ignoring `HTTP_PROXY` and the system proxy settings: before, a configured
  proxy received every crop. A redirect from the OCR server is refused for any host, and an answer
  over 16 MB is an error instead of being read into memory. Another host is still reached through
  the proxy settings, over plain HTTP; `docs/operations.md` now says so. Loopback means
  `localhost`, an address in `127.0.0.0/8`, `::1`, or an IPv4-mapped
  loopback address (`::ffff:127.0.0.1`), here and for local API writes; `localhost.`, `0.0.0.0`,
  other names ending in `.localhost` and shorthand such as `127.1` are other hosts.
- Network paths stored in Zotero (`\\host\share\...`, `//host/share/...`, their mixed-separator
  forms and the other prefixes Windows sends to a network host, also behind `attachments:`) are
  no longer looked up unless they lie under
  `linked_attachments`. On Windows such a lookup connects to the named host and offers the
  user's credentials. `dry-run` (also run by `convert-new`) checked whether they existed and read
  them as source PDFs when they did, and `find-orphan-parents` checked whether they existed. Now
  `dry-run` reports them as `foreign_path` links without a lookup and never reads them, and `find-orphan-parents`
  treats them as unchecked, so their items are not offered as parents for orphan PDFs (as for
  `storage:` paths). A library whose `linked_attachments` is itself on a network share works as
  before for paths under it. A mapping report or index written by an earlier version can still
  name such a PDF as its source; run `dry-run` again before converting, auditing or repairing
  with it.
- A PDF can no longer stall or crash `dry-run`, `find-orphan-parents` or a conversion's
  drawing-density check. The early-page text and the drawing sample now run in a separate worker
  process with a 60-second limit per PDF, like conversion itself; one worker serves a whole run.
  A PDF that exceeds the limit or crashes the worker is reported as before for an unreadable PDF
  (`error` with `pdf_probe_failed` in the mapping report, skipped by `find-orphan-parents`, no
  drawing-density increase in conversion). If the worker cannot start at all, `dry-run` and
  `find-orphan-parents` stop with an error instead of marking every PDF unreadable. The conversion timeout scaled from page count and
  drawing density is capped at 2 hours, because the page count is whatever the PDF declares; a
  paper that needs longer ends as a timeout candidate (`list_timeout_candidates`) and
  `retry-timeout` still gives it a longer limit. The drawing sample is no longer taken for papers
  a conversion skips or reuses.
- Personal-data guard (`tests/test_no_personal_data.py`): every tracked file is scanned except
  known binary formats, so formats such as `CITATION.cff`, `.tex`, `.svg` and `.xml` are no longer
  skipped. A tracked text file that is neither UTF-8 nor marked with a byte-order mark fails the
  guard instead of being passed over. The credential check also recognises `sk-` keys with a
  hyphenated prefix, PyPI tokens and Zotero API keys; an allowed email domain must match as a
  whole domain, not as a suffix of another; home directories whose account name starts with a
  non-ASCII letter are checked.
- Commit hooks (`.githooks`): the `pre-commit` hook refuses the commit when Python or pytest is
  missing instead of skipping its check, and now also checks the author and committer names. A new
  `commit-msg` hook checks commit messages. CI checks the author, committer and message of every
  pull-request commit with the same patterns (`tools/check_commit_metadata.py`). Hooks are checked
  out with LF line endings.
- Benchmark fetchers: `tools/fetch_public_pdf_corpus.py` loads `sources.json` through one
  validating loader (ids that are plain file names, https URLs, well-formed SHA-256) and caps a
  download's size. `tools/build_preprint_benchmark.py` only fetches or reuses a preprint whose
  SHA-256 matches a pin in `benchmarks/preprints/sources.json`, also on a cache hit, and caps the
  download's size. The pins are not filled in yet, so the builder refuses every paper until they are.
- `docs/releasing.md` lists the repository settings the release process relies on: a tag ruleset
  for `v*`, the `pypi` environment's required reviewer and tag policy, and the `master` ruleset.

## [0.17.0] - 2026-11-24

### Upgrading

- **Run `zotero-pdf-text rebuild-index` to use the new opt-in stemmed search.** Indexes built by
  earlier versions lack the stemmed table: exact search keeps working, a `stemming=true` search
  answers `stemming_unavailable`, and `index-stats`/`library_status` report `schema_current: false`
  and `stemmed_search: false` until the rebuild. No metadata refresh or reconversion is needed.
- Prefix terms, `near` mode and `lookup_identifier` work on existing indexes without a rebuild.
- Re-run `install-mcp` and update your MCP client's registration if it lists enabled tools
  explicitly, so the new `lookup_identifier` tool is allowed.

### Fixed

- Extraction baseline scoring (scorer version 4, observer version 2): running headers and footers
  (found by repetition across pages) and folios are no longer reference entries, so reference
  ordinals equal the list position; list bullets are not part of an entry's `raw`; unnumbered
  reference lists that an extractor runs together on one line are split at author-initial starts;
  `reference_field_accuracy` is unscored (not failed) when the observation has no parsed fields;
  observed text loses inline `<sup>`/`<sub>`/`<u>`/`<i>`/`<b>`/`<em>`/`<strong>` tags and paired `_`
  italics; tolerant mode ignores whitespace before `, . ; : ) ]` and after `( [`. Benchmark-side only.

### Added

- Prefix search (#77 D): a query term ending in `*` (at least three characters before it) matches
  every indexed word with that prefix, e.g. `estimat*` finds `estimate` and `estimation`. Works in
  `search_fulltext`, `search_within_fulltext` and `search-fts`, with every search mode; in `phrase`
  mode it counts only on the last term. Field filters keep whole-word matching. A `*` that cannot
  be a prefix (fewer than three characters, as in `A* search`, or on an earlier phrase term) is
  still ignored, so the only queries whose results change are those with a valid trailing `*`,
  which was previously ignored and now matches as a prefix. It cannot be combined with stemming.
- Proximity search (#77 E): `search_mode="near"` requires at least two different query terms within
  `near_distance` tokens of each other (default 10, at most 100) in any order, between
  `all_terms` (anywhere in a chunk) and `phrase` (adjacent, in order). New optional
  `near_distance` parameter on both search tools and `--near-distance` on `search-fts`.
- Opt-in stemmed search (#77 C): `stemming=true` on both search tools (`--stemming` on
  `search-fts`) matches English word forms with the Porter stemmer (`model`, `models`, `modeling`),
  in every search mode and for field filters, but not together with `*` prefix terms (FTS5 would
  stem the partial word and miss matches). Exact search stays the default. Indexes now contain
  `chunks_fts_stemmed`, an external-content FTS5 table over `chunks_fts` (an index, no second copy
  of the text; about 18% larger index files on synthetic text). **Rebuild the index with
  `rebuild-index` to use stemming**: an older index keeps exact search, answers
  `stemming_unavailable` for stemmed search, and reports `schema_current: false`; `index-stats`
  says a plain `rebuild-index` is enough and reports the new `stemmed_search` field.
- `lookup_identifier` MCP tool (#77 F): exact lookup of indexed attachments by DOI (bare, `doi:`,
  `DOI `, `info:doi/` or a `doi.org` link, case-insensitive) or ISBN (ISBN-10 or ISBN-13, hyphens,
  spaces and labels allowed, check digit verified for the query and stored values, both forms of
  one book match). Same response shape as `lookup_citation_key`, plus
  `identifier_type` and `normalized`. Reads existing metadata.

  Prefix terms, `near` and `lookup_identifier` need no index rebuild. Calls that use none of `*`,
  `near` or `stemming` return the same results as before.
- Pilot labels no longer record line-break-only hyphens: words split at a line end are joined (`criti- cal` to `critical`), real hyphens are kept without the stray space, and a test rejects any
  unlisted `letter- lowercase` sequence. Hashes were recomputed for the changed blocks; the convention
  is in `docs/extraction-pilot-review.md`.
- Reviewed E2 pilot expectations under `benchmarks/extraction/expectations/pilot/`: 20 stratum pages
  from 13 documents plus two whole papers (39 pages), with a test that loads every committed record.
  **These labels were reviewed by an AI agent (Claude Sonnet 5.5), not by a human**, so any baseline
  computed against them must be reported with that caveat. The third whole paper
  (`jlmr-onet-content-model`) is not labelled. Pages left uncertain, and the labelling conventions,
  are listed in `docs/extraction-pilot-review.md`.
- Observation exporter (roadmap E1/E2, step 3): `extraction.observe.observe_pdf` turns the current
  production extraction (pymupdf4llm Markdown, the package's measured page maps, optionally the
  opt-in crop OCR) into a schema-valid `observation` plus the exact Markdown its `output_span`
  offsets refer to, ready for the scorer. Benchmark-side only; no runtime dependency. See
  `docs/extraction-quality-plan.md`.
- Extraction run harness (roadmap E1/E2): `tools/run_extraction_pilot.py` runs an extractor over the
  reviewed pilot pages, verifies cached PDFs against the manifest pins, scores each page, and writes a
  schema-valid `run` record plus a human-readable summary outside the repo. Drafts are refused,
  failures and timeouts are recorded without metrics, and the held-out split needs an explicit
  `--split heldout`. Benchmark-side only. See `docs/extraction-quality-plan.md`.

## [0.16.1] - 2026-11-12

### Added

- Internal extraction-evaluation artifact schemas (roadmap E1, package A): versioned JSON Schemas
  for reviewed expectations, automatic observations and evaluation runs, plus a loader/validator
  with cross-record checks, under `benchmarks/extraction/`. Benchmark-side only; `jsonschema`
  and `referencing` were added to the `test` extra. See `docs/extraction-quality-plan.md`.
- Extraction scorer (roadmap E1, package B): strict and tolerant checks of an observation against
  a reviewed expectation (text, order, tables, equations, captions, references) with a tri-state
  verdict (`passed`, `failed`, `incomplete`), versioned run metrics, and defect injectors proving the
  strict checks fail on missing signs, swapped values, omitted text and reordered columns. Strict
  transcription ignores wraps, whitespace runs, block boundaries and Markdown markup in observed
  text (never in expected text); segmentation and the byte-exact hash are separate non-deciding
  metrics. The run schema gained two optional result fields,
  `verdict` and `unscored_items`. Benchmark-side only; no runtime dependency.
- olmOCR-bench export adapter (roadmap E1, package C): `extraction.olmocr_export` turns a reviewed
  expectation into presence/order/table/math checks, reporting every element it cannot express as
  skipped. A one-off run of the pinned scorer (`v0.4.27`, isolated environment, no OCR model or
  project dependency) on the synthetic corpus passed a correct Markdown and failed a defective one;
  pin, commands, costs and limits are in `docs/olmocr-bench-feasibility.md`.
- E2 pilot tooling (roadmap E2, no labels): a deterministic, seeded pilot/held-out manifest pinned
  by SHA-256 (`benchmarks/extraction/pilot_manifest.json`, `tools/build_pilot_manifest.py`) with a
  licence gate that excludes non-CC BY/CC0/public-domain entries and reports them by id and reason,
  and an opt-in host tool (`tools/draft_pilot_pages.py`) that renders pages from hash-verified
  cached PDFs and writes draft `expectation` proposals outside the repository. Drafts are refused
  by `load_reviewed_expectation`; `load_pilot_expectation` additionally rejects mechanically
  promoted drafts and records that disagree with the manifest. Stratum assignment beyond
  `styles`/`language` is an assumption, checked per page by heuristics (table captions, display
  math, ...) whose passing pages are pinned in the manifest as candidates, with a hash of the
  heuristics so changes fail `--check`. Review procedure: `docs/extraction-pilot-review.md`.
  E2 stays partial until reviewed labels exist.

## [0.16.0] - 2026-11-05

### Removed

- Optional Marker whole-paper reconversion: the `[marker]` extra, `reconvert-math` CLI command,
  `reconvert_with_math_ocr` MCP tool, `--enable-reconvert` flag and executable benchmark runner.
  Regenerated the lockfile without Marker and its ML dependencies, including Torch, Transformers,
  Surya, Pillow and pyasn1. Existing Marker-produced records remain readable. Remove the obsolete
  flag from MCP registrations and regenerate tool lists with `install-mcp`. Normal conversion,
  timeout retries and experimental local-service `ocr-images` remain available.

### Fixed

- Source distributions exclude local `.claude`, `.codex` and `.agents` directories, including
  nested agent worktrees that could otherwise carry old code or local state into an archive.
  Distribution inspection rejects these directories too.

### Documentation

- Condensed the roadmap into extraction, retrieval, compatibility and optional-workflow
  workstreams; archived completed tasks and preserved detailed extraction/reference-validation
  and chunking decisions in linked plans. Clarified remaining work and dependencies.

## [0.15.2] - 2026-10-28

### Fixed

- Provenance reconversion, index repair, timeout retries and manifest-based accepted reviews
  now publish Markdown, images and measured page maps into the library instead of leaving
  indexed records pointing into run folders. Removing those run folders no longer breaks the
  published conversions. Replacements use `library/<key>/versions/<generation>/`; earlier files
  remain unchanged, so readers of old and new indexes keep matching text and images throughout
  publication and crash recovery. Published revisions are retained; `library/catalog.md` links
  to the current conversion. `--keep-current`, conversion checkpoints and repeated repairs
  preserve their existing behavior.
  ([#93](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/93),
  [#161](https://github.com/matthiaskloft/zotero-fulltext-mcp/pull/161))
- An independent `rebuild-index --manifest` can recover when the current generation's JSONL
  is missing. Workflows that merge existing records, including `--keep-current` and
  `update-index`, still require that JSONL and refuse to publish without it.

## [0.15.1] - 2026-10-28

### Changed

- `guide('search')` and the `search_fulltext` docstring tell agents to search with 2-4
  distinctive terms instead of a question, drop the most generic term before switching to
  `any_terms`, and read neighbouring chunks before concluding a paper lacks an answer. In a
  blind-agent test on 22 questions the passage was found for 15 instead of 11.

### Fixed

- The passage benchmark could not read a real `index.jsonl` corpus: it split records with
  `str.splitlines()`, which also breaks at U+2028 and similar separators inside the text.

### Documentation

- `docs/chunking-results-2026-10.md`: first measurements of fixed windows versus structure-based
  chunks on a real library, including a blind-agent search test, and the lessons learned.

## [0.15.0] - 2026-10-27

### Added

- Physical PDF pages. Conversion now records where each PDF page starts and ends in the converted
  text (`<stem>.pages.json` beside the Markdown, carried into the index as `page_map`); the stored
  Markdown is byte-identical to before. Text from the plain-text fallback gets its pages from its
  `## Page N` markers. Text converted before this change has no page map until it is reconverted,
  and says so instead of guessing.
- Search results and `get_fulltext_chunk` passages carry `pdf_pages` (`start`, `end`, labelled
  `physical_pdf_page_1_based`) and `heading_path` (e.g. `Methods > Participants`). `pdf_pages` is
  null where no page map exists.
- `get_page(attachment_key, page)` MCP tool: the bounded, untrusted stored text of one physical PDF
  page, to check a quote against its whole page.

### Changed

- Chunks follow document structure: split at Markdown headings, then paragraphs, then sentences,
  within 1500 characters (was fixed 6000-character windows with 500 overlap); overlap (150) is used
  only where one paragraph has to be split. A chunk never crosses a heading unless a section is
  shorter than a quarter of the budget. The generation manifest records `chunking_strategy`, and a
  library built with the old windows moves to the new defaults on its next rebuild.
- **Locators change.** Re-chunking changes chunk indexes and hashes, so locators recorded before
  the rebuild answer `stale_locator`; search again. Run `zotero-pdf-text rebuild-index` once to get
  the new chunks; an index built before this release stays readable but reports no pages and
  `schema_current: false`.
- Header/footer removal and text normalization for indexing were measured and left unchanged; see
  [docs/conversion-text-decisions.md](docs/conversion-text-decisions.md).

## [0.14.0] - 2026-10-26

### Added

- Opt-in `start_zotero` MCP tool (`--enable-zotero-launch`, plus `--zotero-exe PATH` for a
  non-default install), also available through `install-mcp`. It opens the Zotero desktop app
  when it is not running, so an assistant no longer has to ask you to open it each session. It
  never closes Zotero and writes nothing.

### Fixed

- `convert-new` and `dry-run` missed PDF attachments that Zotero had committed but not yet
  checkpointed from its `-wal`: the mapper copied only the main `zotero.sqlite`, so a PDF attached
  while Zotero was running was reported as `orphan_pdf`, or matched to an unrelated item by the
  filename-metadata fallback. The mapper snapshot now goes through the same hash-verified copy of
  the database and its `-wal`/`-journal` as the pre-write checks, consolidated into a single file
  in the run directory. `find-orphan-parents` (candidate-parent discovery) and `zotero-write plan`
  read the same way, so they too see items added since the last checkpoint. When Zotero keeps
  writing while the copy is taken, these commands now stop with a message instead of reading an
  inconsistent copy.
  ([#150](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/150))

## [0.13.1] - 2026-10-15

### Fixed

- After a publication was interrupted before the `current.json` pointer swap, the next
  `convert-new` converted that run's items a second time, because it chose new items before
  recovering the interrupted publication. It now recovers first, so those items count as indexed
  and are not converted again. This also stops `convert-new` from building on the previous
  generation and dropping the records of an interrupted `update-index` or reconversion.
  ([#94](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/94))
- The same crash could silently drop that run's records from the index when the next command
  was `update-index`, `rebuild-index` (with or without `--keep-current`), `retry-timeout`,
  `reconvert-math` or `ocr-images`: each read the previous generation, then completed the
  interrupted publication, then published a successor built from what it had read. They now
  recover before reading, and `stage_and_publish` refuses to publish a successor that was read
  before its own recovery step, asking for a re-run instead.
  ([#143](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/143))

## [0.13.0] - 2026-10-14

### Added

- `get_fulltext_chunk` passages now list their `images/...` links in `image_links`, and the new
  read-only `get_passage_image` tool returns a linked image (often an equation that converted as
  an image) as MCP image content without exposing local paths. `guide('citing')` tells agents to
  view these images before calling an equation missing or requesting a math reconversion.
  Images are found under the output root when the index's recorded paths come from another
  machine. Codex registrations list their enabled tools explicitly, so re-run `install-mcp` to
  make `get_passage_image` available there.
  ([#141](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/141))

### Changed

- Image references whose title starts on the next line (`![](images/a.png` then `"Eq. 1")`)
  are now recognized, so after the next `rebuild-index` their link text is also kept out of
  search snippets.

## [0.12.2] - 2026-10-13

### Changed

- The MCP server now starts when no index is published yet; tool calls answer
  `database_unavailable` with the remediation instead of the client seeing only a closed
  connection. ([#131](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/131))

## [0.12.1] - 2026-10-12

### Changed

- Update the locked PyJWT dependency from 2.13.0 to 2.14.0.
  ([#104](https://github.com/matthiaskloft/zotero-fulltext-mcp/pull/104))
- Require PyJWT 2.14.0 or newer with the `mcp` extra, including ordinary pip installs.

### Added

- Tag-triggered PyPI Trusted Publishing and GitHub releases, gated by three-OS tests,
  real-Zotero integration tests, distribution inspection and clean wheel-install checks.
  A manual TestPyPI rehearsal and publisher setup guide support first publication.

## [0.12.0] - 2026-10-12

### Changed

- Output root reorganized into four self-explaining folders. There is no migration: an output
  root written by an earlier version needs a fresh `dry-run`, `convert-verified` and
  `rebuild-index` (old folders are reported by `output-status` and never moved).
  - `library/<key>/<key>.md` with images in `library/<key>/images/` (was `library/markdown/<key>.md`
    and `library/images/<key>/`).
  - `index/versions/` (was `index/generations/`).
  - `runs/<date>_<time>_<command>/` for every command run (was `mapping-runs/`,
    `conversion-runs/*/`, `orphan_discovery/`, `duplicate_attachments/`, `retry_timeout/`). Repair
    plans and their conversion share `runs/<plan-id>/`.
  - `review/` for `timeout_candidates.jsonl`, `orphan_candidates.jsonl` and
    `timeout_skip_list.json` (were in `index/` and the output root).

### Added

- Every index publication writes `library/catalog.md` and `library/catalog.csv`, listing each
  indexed paper by citation key, year, authors and title with a link relative to the catalog, so
  it opens on any machine the output root is synced to, plus a `README.md` explaining the folders.

### Fixed

- Image links in converted Markdown are relative to the Markdown file (`images/fig.png` in the
  library), so figures display on every machine the output root is synced to. pymupdf4llm wrote
  them relative to the extractor's working directory and marker-pdf (`reconvert-math`) as a bare
  file name, so they often pointed nowhere.
- Index stores the Zotero fields it used to drop (item type, abstract, venue, volume/issue/pages,
  date, publisher, place, ISBN/ISSN, URL, language, tags and structured creator roles) and a
  computed `detected_language`. `rebuild-index`/`update-index --refresh-zotero-metadata` merge
  them from a read-only copy of the Zotero database into a new generation without reconversion.
  `get_item_context` and `lookup_citation_key` return them with capped abstract and tag lists.
  Older indexes still open with the fields empty and `schema_current: false` in `index-stats` and
  `library_status`. ([#76](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/76))
- Per-record extraction-quality score and label (`good`, `degraded`, `unusable`) computed at
  index build from the stored Markdown, returned by `get_item_context`, counted in
  `index-stats`/`library_status`, and listed by the new read-only `list-degraded-records` command.
  The server instructions tell clients that degraded text may be incomplete.
  ([#82](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/82))
- Passage-level retrieval benchmark (roadmap S1a, #107). `benchmarks/retrieval.py` accepts private
  evidence-span judgments (quotes or offsets, grades, traps, qualifiers) and a `dev`/`heldout`
  split, and reports graded passage nDCG, evidence-span recall/precision, duplicate rate, locator
  validity, build time, index size and p50/p95 latency at equal top-k and at equal returned-token
  budgets, with paired bootstrap intervals and named regressions. Chunk size, boundary
  (characters, sentences, structure) and overlap sweeps build separate experimental indexes that
  never replace a generation. A common ranked-result interface covers lexical, semantic and hybrid
  retrieval; semantic stays unavailable. Only synthetic question sets are tracked.
- Portable developer test helper and fresh-checkout guide covering prerequisite checks, locked
  host setup, disposable live Zotero tests, public corpus fetching and manual agent environments.
  Test runtimes/caches and diagnostics stay local and ignored; host tests use disposable configs.
- Manual independent-agent acquisition workflow with captured CLI/MCP actions and deterministic
  step verification against isolated Zotero state, pinned PDF bytes, index identity and passage hashes.
- Checksum-pinned public PDF corpus manifest and host-side fetcher, with layout diversity,
  a historical scan with existing OCR, and workflow acceptance criteria separating host tests
  from real-Zotero container tests.
- Portable live-Zotero test container with pinned Zotero/plugins, a virtual display and isolated
  persistent state. Deterministic tests create synthetic papers through real Zotero, exercise
  ZotMoov, conversion, MCP search filters and verified passage retrieval. A separate GitHub Actions
  workflow runs the same image without external networking; DOI acquisition stays opt-in.

### Fixed

- Source distributions exclude local test evidence/checkouts even when nested example config
  files match the repository's config-file allowlist.
- Live PDF checks use a suffix comparison instead of a literal `LIKE` pattern, which Zotero's
  SQLite wrapper rejects. The real-Zotero container exposed the unintended database-copy fallback.

Local image OCR is held back from the release notes, not from the release artifact. The code below
is packaged with every tagged install and `ocr-images` is a registered CLI command, so it is
unannounced rather than absent: present, inert unless explicitly configured and invoked, and not yet
validated for general use. Its config shape and output conventions may still change. It moves into a
dated section once it has been stress-tested against a large library.

## [0.11.0] - 2026-09-30

Search filters (author, title, citation key, year range), a `guide` MCP tool, and PDF acquisition
from a link (`link-pdf --url`, `import-doi --with-pdf`). Verified conversions now write to one fixed
canonical library location per paper, and the pre-write checks of `import-doi` and `check-pdf` read
live Zotero state and fail closed. Also adds a retrieval-quality harness, performance baselines,
end-to-end and recorded-bridge tests, and an opt-in live Zotero test.

### Added

- `benchmarks/retrieval.py` scores search quality (recall@k and MRR, overall and per question
  type, with changed-question lists across index generations and search modes) on a private
  `*.questions.json` set that is never committed. Read-only; output is ids, ranks and aggregates
  only. Synthetic fixtures, tests, a git-tracking guard and `docs/search-quality.md` accompany it.
- `search_fulltext` and `search-fts` accept `author`, `title` and `citation_key` field filters and
  an inclusive `year_from` / `year_to` range (CLI: `--author`, `--title`, `--citation-key`,
  `--year-from`, `--year-to`). Each field filter requires all its words in that field (whole words,
  case- and diacritic-insensitive; `author` matches every creator role, editors included); with a
  field filter the query matches body text only, and `query` may be omitted ("all papers by X").
  Records without a plain four-digit year are excluded when a year filter is set. Filters apply
  before ranking and result limits. No schema change or rebuild; calls without filters return the
  same results as before. The `search-fts` CLI now reports invalid search input (for example
  an inverted year range) as a message on stderr with exit status 2, where it previously raised a
  traceback.
- `guide(topic)` MCP tool: instant, read-only usage guidance (`overview`, `search`, `citing`,
  `status`, `writes`, `reporting`). `guide("writes")` lists every write path as `operations` --
  MCP write tools with whether they are enabled and the `install-mcp` flag that enables them, and
  the CLI commands for adding a paper by DOI or attaching a PDF, and the CLI commands that rewrite
  converted text or the index (`reconvert-math`, `retry-timeout`, `apply-provenance-reconvert`).
  Registrations generated by
  `install-mcp` gain `guide` in Codex `enabled_tools`, so the drift check flags older entries.
- `rebuild-index --manifest <manifest> --keep-current` keeps the current record of every paper the
  manifest did not convert (for example one that failed), so a whole-library reconversion does not
  drop those papers from search. It also keeps a current record over a manifest row for the same
  PDF that was extracted less well (fallback text over a retried primary extraction, or either
  over a math-OCR reconversion). The output reports how many were kept as `kept_from_current`.
- Performance baselines (`docs/performance-baselines.md`) and `benchmarks/latency.py` to re-measure
  search and passage latency against a published index.
- End-to-end fixture tests (`tests/test_end_to_end.py`): a synthetic Zotero library and real PDFs
  go through `convert-new`, and a real `zotero-fulltext-mcp` process serves the result over stdio
  with the arguments `install-mcp` registers, and with DB-only and BibTeX startup. They also cover an
  incremental run, `rebuild-index`, recovery from a publication interrupted before the pointer swap,
  and `audit-library`/`library-status` output.
- Zotero bridge tests from recorded reality (`tests/test_zotero_bridge_fixtures.py`, fixtures in
  `tests/fixtures/zotero_bridge/`). Recorded debug-bridge payloads go through the `import-doi`
  and `find-pdf` parsers. The generated `find-pdf` script runs in Node against a fake `Zotero`
  seeded from a probe of a real Zotero 9 with ZotMoov. The cases cover an auto-move, no move
  expected, a move that never comes, and no file found. Skipped when `node` is not on `PATH`.
  Each fixture states whether it is a raw capture or reconstructed from parsed output.
- Opt-in live test (`pytest -m live_zotero`, `tests/test_live_zotero.py`): runs `import-doi`,
  `check-pdf`, `find-pdf` and `check-pdf` through the real CLI against a separate Zotero test
  profile. It refuses to write unless the running Zotero's data directory is the test config's,
  and that directory is not the one your normal config uses. With `ZOTERO_LIVE_RECORD=1` it
  replaces the fixtures with sanitized raw captures. Setup: `docs/live-zotero-test.md`. The
  release checklist in `AGENTS.md` now includes this run.
- `link-pdf --key <key> --url <direct-pdf-url>`: downloads an open-access PDF and stores it in
  Zotero as a copy (`Zotero.Attachments.importFromFile`), then waits for a ZotMoov auto-move with
  the same logic and outcomes as `find-pdf` (now one shared implementation). Only `https` links
  without user name or password are accepted, and every redirect hop (at most 5) must resolve to
  public addresses, so a link from paper text cannot reach Zotero's local port or the local
  network. The download is capped (`--max-mb`, default 200), must start with `%PDF-`, is staged
  in a temporary folder that is always removed, and its SHA-256 is checked against the attached
  file (`verified_hash`). An item that already has a PDF (checked live) is refused unless
  `--allow-additional`. A debug-bridge timeout reports `outcome: "unknown"` and is never retried.
  `link-pdf --file` is unchanged. The download and validation live in
  `zotero_pdf_text.pdf_fetch.fetch_pdf` for reuse.
- `import-doi --with-pdf [--pdf-url <direct-pdf-url>]`: after the import (or for an item already
  in the library), skips an item that already has a PDF, runs `find-pdf`, and on `not_found` runs
  `link-pdf --url`. It needs a certain key, stops at `unsettled`, `unknown` or an error, and adds
  `steps` and `pdf_outcome`; without `--with-pdf` the output is unchanged. `guide("writes")` lists
  the new options under the existing `import-doi` and `link-pdf` operations.

### Changed

- `convert-verified` and `convert-new` write each verified paper's Markdown to
  `library/markdown/<attachment-key>.md` and its images to `library/images/<attachment-key>/`, one
  fixed location per paper, and the index records that path. The timestamped run folder keeps the
  manifest, checkpoint and summary only, so it can be deleted without breaking the index. Samples,
  unverified reviews, `retry-timeout`, provenance reconversion and index repair still write into
  their run folders: they replace records that are already indexed, and must not change the file
  the current index reads before their own publication succeeds.
  A library file this run did not record is reused unchanged only when the published index holds
  exactly that file and the source PDF is unchanged; otherwise it is re-extracted, keeping the old
  file until the new one is complete. So rerunning `convert-verified` over an indexed library does
  not rewrite the files the index reads. Two rows of one mapping report with the same attachment
  key are both refused, whether or not both are verified. A failed row leaves no images in the
  library. A replacement interrupted between its steps puts the previous images back; after a hard
  exit, the next conversion run finishes or undoes it, and previous images that cannot be moved
  back are kept in the staging folder rather than deleted.
- `retry-timeout` checks that a managed index generation exists before converting, not after.
- Converting into a run folder that already holds a run now fails unless `--resume` (or
  `--force`) is given; before, it was only detected when the run had left a `markdown/` folder.
- Passage fetches (`get_fulltext_chunk`, chunk counts) use a new index on
  `chunks(record_id, chunk_index)` instead of scanning every chunk: about 1.6 ms instead of 435 ms
  per passage on the reference library. Existing indexes keep working unchanged but only get the
  speed-up after `zotero-pdf-text rebuild-index`.
- Mapping-run folders (`mapping-runs/<id>`) now end in microseconds, e.g. `20260927_174828_123456`.

### Fixed

- The optional `[marker]` extra is capped at `marker-pdf<2`. Marker 2.0 runs its OCR models through
  an inference server that needs Docker or a `llama-server` binary, which broke math and image OCR
  for a fresh install that had resolved it (#92). The lock stays on marker-pdf 1.10.2.
- `zotero_pdf_text.__version__` reports the installed package version; it was a stale hard-coded
  `0.1.0`.

- `import-doi`'s duplicate check and `check-pdf` no longer read the live database with
  `immutable=1`, which ignores the write-ahead log and could report a wrong "none" (and so allow a
  duplicate item or a second PDF copy) (#91). They now read live through debug-bridge
  (`Zotero.DB.queryAsync`), fall back to a hash-verified copy of `zotero.sqlite` and label it not
  live, and refuse when neither works (`import-doi` exits 1 without importing; `check-pdf` prints
  `found: null` and exits 1). New output fields are additive: `duplicate_check` on `import-doi`;
  `source`, `live` and `bridge_error` on `check-pdf`, which also gains `--debug-bridge-endpoint` and
  `--debug-bridge-token`. The `check-pdf` text output now ends its first line with a provenance
  label ("(read live from Zotero)" or "(read from a verified copy of zotero.sqlite; ...)").
  Without a working bridge, each run copies and hashes `zotero.sqlite` plus its sidecars, and
  `import-doi` and `check-pdf` refuse (fail closed: exit 1, `found: null` for `check-pdf`) if
  Zotero keeps writing during the copy. Orphan discovery
  still reads with `immutable=1`.

- Two conversion runs started in the same second no longer collide on the run folder name.
  `convert-verified`, `convert-new`, `convert-unverified-review` and the sample run named their folder
  with one-second resolution, so a second run started within that second stopped with
  `FileExistsError: ... already holds a conversion run`. The names now include microseconds. This
  was also an intermittent CI failure in `test_end_to_end`.

- Server instructions are built from the startup flags and stay well under Claude Code's
  2048-character truncation limit; they had reached 2032 characters, so any addition would have
  been cut silently. They keep the safety rules, name the enabled write tools, and move workflow
  detail into `guide`. Write-tool descriptions gain the words a user would search with (equations,
  timed out, retry), so clients that load tools on demand find them.
- `import-doi` reports `item_type` as a type name (`conferencePaper`) instead of Zotero's numeric
  id, returns the created item's key directly on the debug-bridge path, and reports `key_source`.
  When the translator creates several items, it reports `key: null`, `key_source: "ambiguous"`
  and all of them in `keys` instead of picking the first.
- `find-pdf` reports an explicit `outcome` (`attached`, `not_found`, `unsettled`, `unknown`,
  `error`). When ZotMoov's own settings predict an auto-move (including its destination folder,
  allowed file extensions and `auto_process_delay`), it waits for the move and reports the
  attachment key that is current afterwards, instead of the key of the attachment ZotMoov
  replaced; a lookup that finds nothing now says so and names `link-pdf --url` as the next step.
- A debug-bridge call that times out is treated as an unknown outcome, not a failure: it no
  longer raises, `import-doi` no longer falls back to the connector path (which could create a
  duplicate item), `find-pdf` reports `outcome: "unknown"`, and `zotero-write apply` reports
  `auto_run_timed_out` instead of advising a manual rerun of the script.
- Two dry-runs in the same second (for example `dry-run` followed quickly by `convert-new`) no
  longer fail because the run folder already exists.
- The dry-run's `run.log` is closed when the run ends. Before, it stayed open for the rest of the
  process, so on Windows the run folder could not be deleted. A second dry-run in the same process
  also wrote its log lines into the first run's file, leaving its own `run.log` empty.

## [0.10.0] - 2026-09-26

Paper retrieval: read a known paper by citation key, search inside one attachment, keep image
paths out of body-text matches, a first-use guide, and a privacy-aware feedback route. Also ships
checkpointed conversion runs, selective index repair and provenance reconversion.

### Added

- README "First use" section: the shortest path from install to cited evidence
  (`check-setup` → `dry-run` → `convert-new` → `install-mcp`, then `search_fulltext` →
  `matched_fields` → `get_fulltext_chunk` with `chunk_sha256`), with index-currency and update
  guidance and links to the detailed docs (#21).
- Read-only MCP tool `search_within_fulltext(attachment_key, query, search_mode, limit)` searches
  one indexed attachment's converted body text only, returning up to `limit` ranked chunks with
  the same bibliographic context, provenance warnings and verifiable `source_locator` as
  `search_fulltext`. It is enabled by default; global search behavior and the index schema are
  unchanged (#19).
- New read-only MCP tool `lookup_citation_key(citation_key)`: exact, case-sensitive lookup of an
  indexed citation key returning path-free bibliographic context, every matching attachment key
  (ordered by parent then attachment key) and its `chunk_count`, so a client can read chunk 0 with
  `get_fulltext_chunk` and follow `next_chunk_index`. Unknown keys return `found: false`; a key
  shared by several parents is reported with `ambiguous: true` instead of being resolved to one.
  No index schema change.
- The MCP server instructions now name one privacy-aware feedback route: the repository's new
  bug-report issue template (`.github/ISSUE_TEMPLATE/bug_report.yml`), which asks for version,
  enabled flags, sanitized input shape, expected vs actual behavior, a minimal reproduction and
  audit context. Clients are told never to file issues themselves and to strip paper text,
  identifying metadata, absolute paths, credentials and attachment keys. Tool descriptions and
  schemas are unchanged. (#33)
- Conversion runs record each completed PDF in `conversion_checkpoint.jsonl` in the run directory
  as it finishes (append-only, fsynced, written only after the Markdown is published atomically;
  a torn final line from a crash is tolerated), including with multiple workers, and print one
  progress line per finished PDF to stderr. A `--resume` of an interrupted run reuses completed
  PDFs whose checkpoint entry still matches the attachment, source and Markdown file, without
  re-extracting them, and keeps the source hash recorded at extraction time, so the rebuilt
  manifest and summary match an uninterrupted run. Existing Markdown without a matching entry
  stays `skipped_existing` with unknown provenance, and Markdown the checkpoint shows was extracted
  for another attachment or source is re-extracted -- unless it was also edited since, in which
  case the file is kept and the row is reported as a `checkpoint conflict` error until rerun with
  `--force`. A body hash lets a row whose front-matter refresh was interrupted stay reusable. The
  manifest schema is unchanged; `summary.md` adds reused-row counts (#29).
- `plan-provenance-reconvert` and `apply-provenance-reconvert`: a migration path for indexed
  records with unknown source provenance. The read-only plan buckets every such record
  (`eligible`, `missing_pdf`, `identity_uncertain`, `not_in_zotero`, `membership_unchecked`) with
  a reason and a PDF/byte/page estimate. Apply reconverts selected eligible rows in a dedicated,
  checkpointed run directory (an interrupted invocation resumes without re-extracting) and
  publishes only completed, verified, hash-bearing conversions through the validated replacement
  path; failed or uncertain rows keep their old record. An ordinary `rebuild-index` still does
  not, and never will, backfill provenance (#31).
- `plan-index-repair` and `apply-index-repair`: selective, audit-driven repair of the published
  index. The read-only plan runs the `audit-library` rules and sorts every indexed attachment with
  a finding into `safe` (metadata-only drift on a verified identity whose Markdown and PDF still
  match -- the PDF is hashed when planning and again when applying:
  refresh title/DOI/citation key in place, keeping text, source hash and enrichment), `reconvert`
  (stale Markdown or a changed PDF on a record the provenance-reconversion eligibility rule
  accepts: re-extract and replace through the validated replacement path) or `review` (missing
  PDF or Markdown, orphaned or duplicate records, ambiguous or unverified identity, relinks,
  an unreadable Zotero database; never applied automatically), with counts and at most five
  example keys per reason. Apply needs an explicit `--group`, `--keys` or `--remove-keys`,
  re-validates each row against the current generation and a fresh read of Zotero, and publishes
  one generation that keeps every other record verbatim, so records from other conversion runs
  survive. Orphaned records are removed only when named in `--remove-keys` and Zotero still does
  not list them; no Markdown or PDF is deleted. Reruns report `already_resolved` and publish
  nothing (#30).

### Changed

- `list_timeout_candidates` now separates the historical timeout event from the current index
  state. Each candidate carries `current_index_state` (`structured_extraction`,
  `fallback_extraction`, `not_indexed`, or `unknown` when the index cannot be read),
  `current_extraction_tool`, `recorded_status` and `resolved_via`. A pending candidate whose
  attachment has since been published with structured text through another workflow (indexed
  after the last timeout, from a source PDF whose hash does not contradict the one recorded at the
  timeout) is reported as `resolved` (`resolved_via: "current_index"`) and drops out of the pending
  list, so it no longer reads as a current indexing failure. Structured text that predates the
  timeout and fallback-only text stay pending. The listing stays read-only:
  `timeout_candidates.jsonl` history and `occurrence_count` are never rewritten. Timeout
  candidates now also record the PDF's `source_sha256` at the timed-out attempt (#36).

### Fixed

- Full-text search no longer treats generated Markdown image destinations as body text. The path
  inside `![alt](path)` is left out of the searchable body column, so a phrase that only occurs in
  an image filename (often an echo of the paper title) no longer reports a `text` match, and
  snippets cannot expose local image paths. Alt text and ordinary link text stay searchable, and
  stored chunks keep the original Markdown, so passages and `chunk_sha256` locators are unchanged.
  The index schema is unchanged; run `rebuild-index` to apply this to an existing
  index (#35).

## [0.9.0] - 2026-09-26

Installation reliability: `install-mcp` and `check-setup` catch broken, drifted, or stale
registrations and installs before the MCP server fails to start.

### Added

- `install-mcp` now compares the existing Codex registration in `config.toml` with the generated
  block and reports it as current, missing, or drifted. It lists differences in the executable,
  arguments, `enabled_tools`, `disabled_tools` and `enabled`, flags a second registration under the
  other server-name spelling (to remove), and says when Codex needs a restart. With
  `--enable-reconvert` it also reports timeouts below that mode's minimums, such as an older
  entry's 30-second startup timeout. It only reads the file; other servers, larger timeouts, and
  per-tool approval overrides are left alone. `--codex-config` selects another file (#49).

### Changed

- Development: mypy now type-checks the whole package in CI instead of a subset of modules (#53).

### Fixed

- `install-mcp` now registers absolute `--config` and `--db` paths (including a default index
  derived from a relative `output_root`), since the MCP client starts the server from its own
  working directory. On macOS and Linux it no longer follows the venv's `python` symlink out of
  the venv, which pointed the registration at a missing executable. A server name that is not a
  bare TOML key (e.g. containing `.`) is quoted in the Codex block instead of becoming a nested
  table (#56).
- `check-setup` warns when an editable install is stale: it compares the installed version with the
  `pyproject.toml` of the checkout the install points to, not the working directory, and prints the
  reinstall command. Pinned installs are not compared. On Windows it also lists running
  `zotero-fulltext-mcp.exe` processes, which block a reinstall. It never stops them. Both are
  warnings and never fail the command (#26).
- `install-mcp --apply` can be re-run for an existing server name: an identical user-scope Claude
  Code registration is reported as current and left alone, a changed one (new `--config`, `--db`,
  or optional tools) is replaced, and if the replacement `claude mcp add` fails the previous
  registration is restored with `claude mcp add-json`. Other registrations are not touched (#27).
- `check-setup --require-mcp` now checks the published index read-only, the same way the MCP
  server does at startup. An index with an outdated schema fails with the exact
  `rebuild-index --config` command, and a missing index fails with a separate message pointing to
  `convert-new`. Before, setup passed while the server could not start (#48).
- Conversion and resume now write final Markdown to a temporary sibling file and swap it into place
  only once it is complete, so an interrupted write can no longer leave a truncated `.md` file that a
  later resume accepts as a finished conversion. A failed write keeps the previous file intact (#28).

## [0.8.0] - 2026-09-25

### Added

- `output-status` (read-only) shows the Markdown folders of the current and previous index
  generations, including the physical paths behind compatibility junctions.

### Changed

- New mapping snapshots are written under `mapping-runs/` and conversions under
  `conversion-runs/{verified,samples,unverified-review}/`. MCP audit discovery still reads legacy
  `runs/` snapshots.
- Development: Ruff linting and incremental mypy checks run in CI; `ruff` and `mypy` are added to
  the `test` extra.

### Fixed

- The MCP stdio server keeps stdout exclusively for JSON-RPC: the transport writes to a private
  duplicate of stdout, and other output while it runs (`print()`, `sys.stdout.buffer`, or raw
  file-descriptor writes) is redirected to stderr instead of breaking
  the client's message parsing.
- PyMuPDF is imported as `pymupdf` instead of the deprecated `fitz` alias, whose import notice
  could reach the protocol stream; the minimum is now `pymupdf>=1.24.3`.
- With `--enable-reconvert` or `--enable-retry-timeout`, the server preloads the write tools'
  conversion dependencies at startup; on Windows, lazily loading numpy during the first call
  could deadlock against the stdin reader and hang that call indefinitely.

## [0.7.0] - 2026-09-24

### Added

- `update-index --replace-existing` atomically publishes successful, verified reconversions for
  attachment keys already in the index. It validates identity, Markdown front matter, and source
  provenance, preserves unrelated records, and reports added, replaced, and skipped counts.

### Fixed

- `audit-library`, CLI `library-status`, and MCP `library_status` resolve duplicate mapping rows
  against the indexed source and Zotero attachment path. Genuinely unresolved rows are reported
  as `mapping_ambiguous` instead of silently taking the last row.
- Conversion retries Windows native extractor crashes with status `0xC000070A` once at lower
  concurrency after the main worker pool drains. A successful retry can upgrade plain-text
  fallback output to primary Markdown; a failed retry preserves usable output. Summaries
  distinguish these crashes from timeouts without exposing private paths.

### Changed

- Automatic Windows conversion concurrency is capped at two workers. Explicit `--workers`
  values still override the default.

## [0.6.0] - 2026-09-23

### Added

- Public project metadata, citation, contributor and security guidance, an SVG preview, and
  packaging checks that keep installation examples and legacy requirements in sync.
- `library_status` MCP tool: the same health answer on the read-only MCP surface, deliberately
  shaped so index row counts can never be read as library coverage. It reports the published
  generation's statistics and the audit's comparison as two separate fields. The comparison is
  `null`, with a reason, only when none could be produced at all: no config, a config whose
  paths are missing, no snapshot, a failed audit, or a publication landing mid-measurement.
  When the audit ran but Zotero could not be read it is present and explicitly partial --
  `inventory_available` false, membership statuses withheld under `membership_unchecked`, and
  `attachments_compared` null because the key set is then not a library total -- so a client
  must check `inventory_available` rather than treat any non-null comparison as complete.
  `inventory_error` reports the failing exception's type plus a written explanation rather
  than its message, because several of those messages embed the Zotero database path.

  It takes no arguments: the mapping snapshot is discovered server-side so no local path
  crosses the boundary, and the expensive `--full` re-hash is not reachable from MCP. The
  audit is pointed at the same index root the server reads. When no index generation is
  published the tool answers `index_not_published` and names `rebuild-index`, instead of
  falling through to the generic `operation_unavailable`.

  Only the audit half is cached, for two minutes; the index half is measured on every call.
  The cached audit is keyed on the index generation *and* the mapping snapshot it ran against,
  and the payload reports the audited generation, so neither a `rebuild-index` nor a `dry-run`
  can leave a stale comparison in place; a response whose two halves would describe different
  generations is refused rather than returned. Results that tell the user to fix something and
  ask again -- including an audit that could not read Zotero -- are never cached. The response
  states `from_cache` and `cache_age_seconds`, so a reused answer is never presented as freshly
  measured.

- `library-status`: the summary form of `audit-library`, reporting the same read-only
  comparison as counts without the per-item evidence. It names the published generation and its
  publication time, states that the health counts overlap, and says in its own output that these
  are source-library health counts rather than index statistics. The underlying audit has been
  available as `audit-library` since v0.5.0; what had no command was this summary of it, the
  `library_status` data function rank 8 built for exactly this use.

- `ocr-images --key <ATTACHMENT_KEY>`: recover the equations, tables and figure content that
  conversion left stranded in extracted PNGs. `pymupdf4llm` pulls vector-drawn display equations
  out of a PDF into their own crop files and leaves an opaque `![](…png)` placeholder behind, so
  that notation never reaches the text index. This command walks the converted Markdown,
  classifies each referenced crop, asks a locally served OCR model the matching question
  (formula / table / figure recognition), and splices the answer back at the placeholder's
  position — equations and tables replace their placeholder, figures keep the image link and gain
  a searchable description. Because the crops are already isolated regions, no PDF re-rendering
  or layout analysis is involved and **no new dependency is added**: the model is reached over
  HTTP through Ollama using only the standard library, on GPU or CPU. `--dry-run` prints the full
  classification table without contacting the model. Runs are resumable through a content-keyed
  cache beside the crops, guarded against accidental re-runs, and commit under the same pipeline
  write lock as every other index writer, and refusing to commit if the original changed while
  OCR was running. Configured through an optional `image_ocr` block; `check-setup` reports the
  runtime's availability.
- Image OCR is non-destructive: the original converted Markdown is never modified. The enriched
  result is written to a sibling file (`<stem>_ocr_eq.md` by default; `image_ocr.enriched_suffix`
  is configurable, `""` overwrites in place) and the index is repointed at it, so the original
  remains on disk as a permanent anchor and search still returns the recovered content. Each run
  regenerates the sibling from the pristine original, so `--force` always starts from clean
  placeholders.
- Crop classification (`classify_crop`) decides per crop whether it is a formula, table, figure,
  or decoration to skip, which selects the OCR task prompt. Alongside crop geometry and
  neighbouring caption / picture-marker text, it uses a compression signal — compressed PNG bytes
  per pixel — to tell a solid decorative bar from a wide display equation, which are otherwise
  indistinguishable by shape or surrounding text and need no image library to separate. A "Table N"
  or "Figure N" mention is treated as a caption only for a blockier crop, so a thin single-line
  equation strip beside a running-prose cross-reference (e.g. "Table 4 shows the coefficients")
  stays a formula rather than being mislabelled — a false positive observed on real documents.
- Synthetic OCR validation corpus (`tests/fixtures/ocr_corpus/`, built by
  `tools/build_ocr_corpus.py`). The suite previously had no real PDF at all — every test wrote
  `b"%PDF"` and mocked the extractor — so nothing exercised real PDF → real crops. The corpus is a
  LaTeX document covering equation varieties (numbered, unnumbered, multi-line aligned, matrix,
  cases, quantifier- and Greek-heavy), a table, a captioned vector figure, and adversarial
  negatives: a decorative separator band whose proportions match a display equation, a publisher
  spine bar, and a solid logo block. Elements are tied to their observed crops through marker
  tokens in the text layer rather than by ordering or filename, and the generated PDF is committed
  so CI needs no LaTeX toolchain. Ground truth is recorded from an observed conversion run rather
  than assumed, since whether a construct becomes a crop is a property of the extractor.
- `ocr-images` re-roots converted-output paths recorded by a previous machine, matching the
  deepest suffix that exists under `output_root`, and resolves crop PNGs by filename rather than
  by the absolute image link embedded in the Markdown. A library that moved between machines
  keeps working instead of reporting that it has no images.
- Real-article classification benchmark tier (`benchmarks/preprints/`) plus a reusable scoring
  harness (`benchmarks/scoring.py`) and CI test (`tests/test_benchmark_preprints.py`). It scores
  `classify_crop` on 103 crops from open first-author preprints (used with the author's
  permission; see `benchmarks/preprints/ATTRIBUTION.md`), complementing the synthetic corpus with
  real-world content. The benchmark freezes the classifier's *inputs* — each crop's geometry and
  the two neighbouring Markdown lines it reads — not a stale prediction, so CI re-runs the current
  algorithm offline with no PDF, model or network. Source PDFs are fetched on first use into a
  git-ignored cache and never redistributed; only the small crops, labels and short caption
  snippets are tracked. Assertions are invariants rather than a per-crop table (accuracy floor,
  every equation reaches the formula prompt, mistakes are only figures conservatively over-routed
  to formula), so the tier can grow with harder examples without churn.
- Recognition-quality scoring (`benchmarks/recognition.py`) that measures the layer *after*
  classification: given a crop's OCR output, how much of the expected notation actually survived.
  It scores **token recall** against the corpus's `expected_tokens` rather than an exact LaTeX
  match — many spellings render the same mathematics — with a normalization that erases meaningless
  differences (backslashes, whitespace) while keeping case significant (`\Gamma` ≠ `\gamma`). The
  metric is pure and unit-tested offline (`tests/test_recognition_scoring.py`); the live corpus
  recognition tier now reports aggregate micro/macro recall with per-element and corpus-wide floors
  instead of a pass-if-any-token-appears check. A pressure-test harness
  (`tools/score_recognition.py`) runs any Ollama-served model over the corpus and reports recall,
  with `--model` to compare models on identical crops.
- End-to-end search-recovery test (`tests/test_recognition_scoring.py`): drives canned OCR text
  through the real `render_replacement` → `splice` → `build_fts_index` → `search_fts` path and
  proves a term that lived *only* inside an equation image is unfindable before enrichment and
  findable after. This promotes the plan's manual "search now hits" verification into an automated,
  offline (no model, no network) invariant — the payoff of the whole feature, guarded in CI.
- Engine comparison harness (`benchmarks/engines.py`, `tools/compare_engines.py`) that scores whole
  *engines* against each other rather than pieces of one: the crop path (`crop-mvp`), the
  whole-document path (`marker`), and MinerU as a declared-but-unwired candidate. All three are
  judged on the one axis they share — the final Markdown a reader searches — so a crop engine that
  splices and a whole-document engine that re-renders become commensurable. Per-element scoring
  inside a foreign engine's output works by anchoring on the corpus's `CORPUSMARK` tokens, which
  survive any engine that reads the page, so a token only counts where its element actually is: an
  engine that swapped two elements' content scores zero where a document-wide search would have
  scored it 100%. An element whose anchor is missing, or repeated (a duplicated text layer, a
  contents block), is reported *and* scored zero — dropping the prose around an element is itself an
  extraction defect. The harness reports its own **comparability** rather than overstating its
  numbers: because a missing anchor widens its neighbour's window, a lost anchor inflates that
  neighbour's recall — and where the lost element carried no expected tokens, both aggregate figures
  invert in favour of the *worse* engine. That limitation is measured, pinned by a test, printed in
  the report and exposed as `comparable` in the JSON, since it cannot be scored away without
  ground-truth offsets. Comparison logic and hardware-verdict parsing are pure and unit-tested
  offline (`tests/test_engine_comparison.py`); the runner detects the GPU through `nvidia-smi` (no
  new dependency, no `torch` import), takes `--config` so the crop path is benchmarked against the
  model actually configured, and exits non-zero when nothing was attempted rather than emitting an
  empty comparison. An engine that is *absent* is reported and omitted — there is nothing to say
  about it — while one that *ran* and then failed or timed out stays in the comparison scoring zero,
  with the reason beside it, so a broken engine places last in the ranking instead of vanishing from
  it and leaving the survivor looking unopposed. The
  GPU-aware selection policy (`recommend_engine`) is a documented stub with its trade-off written
  out; three tests are staged against its contract and skip until it exists.

### Changed

- `docs/data-dictionary.md` documents the `library_status` MCP response under the MCP
  Response Contract, including its three states: no comparison, complete comparison, and
  partial comparison with Zotero's inventory unreadable. Package 4B named the data dictionary
  as a file to update and rank 9 had not touched it; the README and docstrings already
  described the contract, and this puts it in the reference document it belongs in.

- `coverage-report` is now `index-stats`, and its aggregates are computed in SQL. The old
  command reported index row counts under a word that means "share of the library", which is a
  question index rows cannot answer: an attachment Zotero holds but that was never converted is
  absent from every number in the report. The payload now states its own scope
  (`indexed_snapshot`) and names the generation and publication time it read, so two reports
  taken across a re-publish are distinguishable. `coverage-report` remains as a deprecated
  alias that warns on stderr -- leaving `--json` output on stdout parseable -- and names
  v0.7.0 as the release that removes it.
- Index aggregates no longer pull every metadata row into memory. The previous implementation
  ran `SELECT *` over the whole metadata table and counted in Python to produce eight numbers,
  so its cost scaled with the library and with the width of the text-bearing columns it never
  read. The counts, their key types and their names are unchanged, and a parity test recounts
  the same rows in Python to keep them that way.

- `ocr-images` preserves an attachment's recorded `source_sha256` through its index upsert.
  Enrichment rewrites derived Markdown from images already extracted, so the hash recorded
  against the attachment still describes the right PDF and must survive the upsert rather than
  being recomputed or cleared.

### Fixed

- Path-containment assertions on the MCP surface could not fail on Windows. They compared a
  local path against `json.dumps` output, where every backslash is escaped, so the raw path
  was never a substring of the serialized response. They now walk the response structure
  and compare against the values. This is what let an absolute-path leak reach review
  with a green suite.

- Figures whose caption label sits two lines above them are no longer routed to the formula
  prompt, where the splice replaced their image link with LaTeX invented from a plot. In the
  common journal layout the label (`Figure 3`) is separated from the crop by an italicised title
  line, so the label the classifier looks for is never on a line it can see; only the title above
  and the closing `Note.` line below are reachable. Recognising that pair as a caption block
  raises real-article routing accuracy from 85.4% to 100% (103 labelled crops), recovering 15
  figures — slider screenshots, balance-beam diagrams and density curves — that geometry alone
  cannot distinguish from wide display equations. Both halves are required: measured across the
  whole converted library (75,205 crops), a rule keyed on the note line alone would have claimed
  two real display equations, because a note line terminates a caption in one document style but
  opens a pedagogical aside in another. `tests/test_image_ocr.py` carries both shapes as
  regression cases, since the benchmark tier now scores 100% either way and can no longer tell the
  two rules apart. The caption label itself is read from one line further back than the classifier
  previously looked (`CropRef.text_lead`), because the same layout carries tables — so the block
  establishes only that a crop is *captioned*, and the label decides whether it reaches the figure
  or the table prompt. Without that, a wide table would have been forced through the figure prompt,
  keeping its image and gaining prose instead of its cells. The label must *be* the lead line rather
  than open it, since the existing caption patterns are anchored only at the start and so also match
  a running-prose cross-reference ("Table 4 shows the coefficients") — the very shape the aspect
  guard exists to reject, and which this rule deliberately runs outside of. A caption title is
  likewise required to be one emphasised span filling its line, which is not the same as carrying no
  interior emphasis: real titles contain inline markup such as a superscript, so what disqualifies a
  line is prose *resuming* between spans.
- Records whose math was recovered by a math-capable pass no longer carry a spurious
  `math_extraction_may_be_lossy` warning in MCP responses. The check was an equality test against
  a single extractor name (`marker`); it is now a per-component membership test, so a composite
  provenance label such as `pymupdf4llm.to_markdown+glm-ocr` is recognised while an unknown
  extractor still warns.


## [0.5.0] - 2026-09-22

Read-only library auditing, recorded source provenance, and a hardened path for reading a live
Zotero database.

`audit-library` compares four independent views of the same library -- Zotero's attachment
inventory, the `dry-run` mapping snapshot, the files on disk, and the published index
generation's JSONL -- and reports where they disagree. It moves, renames and rewrites nothing.
It is also the evidence the deferred canonical-layout migration was always meant to rest on,
rather than an intuition about whether the timestamped-run layout hurts yet.

**This release changes the index schema, and every existing index needs one `rebuild-index`.**
What that buys and what it does not is in Changed below: provenance is established per
attachment as it is genuinely reconverted, so until that coverage is high a low `source_changed`
count means *not measured* rather than *not drifted*, which is what `source_provenance_unknown`
reports.

Reading a live `zotero.sqlite` without writing to it turned out to be the substance of the
release. Six read-only connections built their `file:` URI by interpolating the path, which a
`#` in a directory name silently truncated into a read-write open somewhere else; the audit's
own snapshot went through several corrections before it could be trusted, ending in a refusal to
hand SQLite a rollback journal that names a file for it to delete. Those are Fixed entries
below, and `docs/data-dictionary.md` records the limits that remain.

### Added

- `audit-library --mapping-report <snapshot>`: a read-only drift report. It compares four
  independent views of the same library -- Zotero's attachment inventory, the `dry-run` mapping
  snapshot, the files on disk, and the published index generation's JSONL -- and reports where
  they disagree. Zotero's inventory, not the snapshot, is the authority on membership: the
  mapper walks files on disk, so an attachment whose PDF is already gone never reaches the
  snapshot at all. When the inventory cannot be read the audit withholds every membership
  conclusion and reports `inventory_available: false` with the reason, rather than silently
  answering a different question from the snapshot. It moves, renames and rewrites nothing, and it reads the live
  `zotero.sqlite` by copying it to a temporary directory rather than opening the live file, so
  that SQLite cannot checkpoint, recover or create a sidecar inside the user's Zotero folder.
  The `-wal` is copied alongside it, so attachments Zotero committed since its last checkpoint
  stay visible. Statuses are a **set**, not a bucket: an attachment can hold
  several at once, so the reported counts overlap and do not sum to the attachment total,
  and the output says so. Two counts sit outside the status vocabulary to keep it honest --
  `ineligible_items` explains why correctly-quarantined attachments report nothing at all, and
  `source_provenance_unknown` states how many records cannot be checked for source drift yet.
  `--full` re-hashes every source PDF from disk; without it `source_changed` is still evaluated,
  against the hashes the mapper recorded during `dry-run`, so the default mode is current as of
  the snapshot rather than blind. Also adds `library_status()` as a data function for
  later CLI/MCP use, reporting health categories and last successful publication rather than
  calling index row counts "coverage".
- `source_unchecked`: an audit status for the gap between "the source changed" and "nobody
  looked". The index records a source hash, but the default audit has nothing to compare it
  against -- the attachment was relinked, so the snapshot's hash describes the previous file, or
  it never reached the mapper and has no snapshot hash at all. Without a status such an item
  falls through to `current`, certifying a file the audit never examined. `--full` resolves it
  by hashing what is actually on disk.
- `membership_unchecked`: an audit status for an attachment whose membership cannot be decided
  because Zotero's inventory could not be read. Index-only rows were previously reported as
  `orphaned_index`, which recommends dropping a row that may still be perfectly valid —
  an attachment missing from the mapping snapshot may simply have lost its PDF.
- `unverified_indexed`: an audit status beyond the nine originally planned, naming an attachment
  whose identity was never verified but which is nonetheless in the published index and being
  returned by search. Distinct from `orphaned_index` because the repair differs: verify the
  identity, rather than drop a row Zotero no longer represents.

### Changed

- **Breaking (index schema).** Index records now carry `source_sha256` -- the SHA-256 of the
  source PDF the text was extracted from, hashed at conversion time -- and `indexed_at`. Without
  recorded source provenance, "the source differs from what was indexed" was not computable at
  all, and `audit-library` could not report `source_changed` honestly. Readers reject an index
  built before this change with a named error pointing at `rebuild-index`, rather than failing on
  a missing column deep inside a query. Two consequences worth stating plainly: every existing
  index needs one `rebuild-index`, and because a rebuild re-reads conversion manifests that carry
  no source hash, existing records keep an empty `source_sha256` until they are reconverted. Until
  then a low `source_changed` count means *not measured*, not *not drifted* -- which is what
  `source_provenance_unknown` exists to report.
- `reconvert-math` records the hash of the PDF it actually extracted, verified unchanged across
  the extraction. A full reconversion reads whatever is at the source path now and must name
  that file rather than inheriting the previous record's hash. Publishing requires the
  provenance fields to survive `get_item_context`, so they are now part of its metadata
  projection -- without that, a reconversion republished an empty hash even when the index held
  a valid one.
- `load_attachment_records` closes its SQLite connection on every path, not only on success. A
  failing query previously leaked the handle until garbage collection, which on Windows holds a
  lock on a live Zotero database.
- `source_sha256` is deliberately empty for `skipped_existing` conversions. That row reused
  Markdown converted from whatever the PDF was at the time, so hashing the file now would record
  confident provenance for text that may predate it. Empty means *not known*, and is never read
  as *unchanged*.

### Fixed

- Conversion now hashes the source PDF before *and* after extraction and refuses to publish the
  Markdown if the bytes changed in between. Hashing only afterwards would attach the new file's
  hash to the old file's text — worse than recording no hash, because `audit-library` would
  then read `source_changed` as clean and the drift would never surface. `reconvert-math`
  carries the same guard; `ocr-images` keeps the original hash, which is correct there because
  it operates on already-extracted images rather than on the PDF.
- Every read-only connection to `zotero.sqlite` now builds its `file:` URI with `as_uri()`
  instead of interpolating the path. A `#` anywhere in the path — a legal directory name —
  ended the URI and turned `?mode=ro` into a fragment, so SQLite opened the *truncated* path
  under its default read-write/create mode: a stray file appeared in the user's Zotero folder
  and the read-only guarantee was silently dropped, surfacing only as a `no such table` error.
  A `?` in the path misparsed the same way. This affected the three pre-existing
  `mode=ro&immutable=1` readers — `find_item_by_doi`, `check_pdf_attachment` and
  `load_items_without_pdf_attachment` — as well as the audit's new one. Three further readers
  built the same URI by hand and now go through the helper too: `ingestion.load_existing_items`,
  which `ingest-candidates` points at the live Zotero database, and `fts.connect_readonly` and
  `artifacts.validate_generation`, which open the project's own index beneath the configured
  `output_root` and were exposed to a `#` there by the same mechanism. `load_existing_items`
  also closes its handle on every path now rather than leaking it to garbage collection on a
  query error — on Windows that handle is a lock on the user's live database.
- `ingest-candidates` now reads a temporary copy of `zotero.sqlite` rather than opening the
  live file. Escaping the URI stopped the truncated-path write but not this one: `mode=ro`
  forbids writes to the database and still creates the `-shm` and `-wal` that any reader of a
  WAL database needs, in the database's own directory. Zotero runs in WAL mode, so a dry run
  was leaving two new files in the user's Zotero folder. `load_existing_items` keeps its
  `mode=ro` connection and now documents that it must be given a copy; `zotero-write` already
  supplied one.
- `audit-library` reads a temporary copy of `zotero.sqlite` instead of opening the live file.
  `mode=ro` forbids writes but still creates the `-shm` sidecar any reader of a WAL database
  needs — a new file inside the user's Zotero folder, which the command promises not to
  produce. `immutable=1` creates nothing but cannot see the WAL, and fails outright when the
  rows live in an uncheckpointed one. Copying is the only option that is both complete and
  genuinely non-writing.
- `audit-library` reads `current.json` once and resolves the generation JSONL, the generation
  id and `last_published_at` from that single read. Reading the pointer again let a concurrent
  publish pair one generation's id with another's rows or timestamp, and the report serialised
  that false provenance as fact.
- `audit-library` fails with a named error when `current.json` names a generation whose
  directory or JSONL is missing. It previously returned the generation id with zero rows, so a
  broken publication was reported as every eligible attachment being `unindexed` — the
  reading most likely to send someone re-converting a library that is fine.
- The snapshot of `zotero.sqlite` is verified by content: the SHA-256 of the copied database
  and WAL are compared against the source after copying, and any mismatch discards the copy and
  retries. A file-level copy of a database being written is not a consistent snapshot, and
  SQLite's per-frame checksums do not detect a main database and a `-wal` that were never a
  matching pair. Size and modification time were not sufficient to catch it: a checkpoint
  rewrites pages in place, so the database can change content while keeping its exact size.
  A database that will not settle is reported as an unavailable inventory rather than read.
- The snapshot's known limits are documented rather than implied: the revert-in-flight window,
  the unverified assumption behind the super-journal case, the configurations no test covers,
  the I/O cost per audit, and the unavailability of the audit while the database is under
  sustained write load. `docs/data-dictionary.md` also records why the file copy is kept as the
  only inventory path over Zotero's local HTTP API, which is disabled by default.
- The snapshot refuses a rollback journal that names a super-journal instead of letting SQLite
  open it. A journal's trailer can carry a super-journal pathname -- an absolute path -- and
  SQLite follows it when the journal is hot, deleting the file it names once no database still
  references it. Copying the journal into a temporary directory did not confine that to the
  temporary directory, because the path travels inside the file: a copy read through
  `snapshot_for_reading` deleted a file outside the snapshot directory, while returning correct
  rows and reporting no error. Such a snapshot is now refused and the inventory reported
  unavailable, which also means a transaction spanning attached databases is a stated gap
  rather than a reading.
- The snapshot copies the `-journal` as well as the `-wal`. In rollback-journal mode SQLite
  spills dirty pages into the main database before the commit, so a copy taken without the
  journal exposed an uncommitted transaction as ordinary data — silently, since such a copy
  is structurally intact and `PRAGMA integrity_check` returns `ok`. Carried along, the journal
  is hot in the copy and SQLite rolls it back on open. A transaction spanning several attached
  databases names a super-journal that is not copied and remains a stated limit; Zotero does
  not commit across attached databases.
- The `-shm` is no longer copied into the snapshot. SQLite documents it as transient cache and
  lock state reconstructed from the `-wal`, so copying it preserved nothing while feeding
  reader-driven churn into the stability check.
- `audit-library` withholds every membership conclusion when Zotero's inventory cannot be read,
  instead of falling back to the mapping snapshot. The snapshot proves membership as of the
  last `dry-run`, so an attachment deleted from Zotero afterwards was reported `current` if it
  was indexed and `unindexed` if it was not — the first vouching for a document search can
  still return, the second queueing conversion work for something that no longer exists.
  `membership_unchecked` now covers every attachment in such a run, and file-level findings
  are still reported.
- `audit-library` reports `inventory_error` alongside `inventory_available`, in the JSON, the
  `library_status()` payload and the human output. The flag alone could not distinguish a
  database that is merely busy — where closing Zotero and re-running works — from a
  permission or schema failure, and the only actionable recovery instruction the audit has was
  being discarded by the catch that keeps a partial audit running.
- `canonical_markdown_path()` is keyed on the attachment key alone. It appended a title slug,
  which made the path a function of current metadata and contradicted its own documented
  guarantee: a retitled item resolved to a different file, so `canonical_markdown_exists` looked
  at the wrong path and the previous file was orphaned.
- `audit-library` now audits an attachment at the path Zotero currently gives it, rather than
  the one the snapshot and index remember. After a relink those disagree, and auditing the old
  path missed the source change when the old file was still present and reported a spurious
  `missing_source` when it was not. The snapshot hash is no longer used as a fallback across a
  relink either, since it describes the previous file and would report the item clean at
  exactly the moment it changed most. Clearing it is not sufficient on its own, so such items
  are now reported as `source_unchecked`.
- `metadata_changed` compares against Zotero's live record whenever the inventory could be read,
  rather than against the mapping snapshot's memory of it. A title, DOI or citation key edited
  in Zotero after the last `dry-run` was previously invisible, and an indexed attachment that
  never reached the mapper was skipped by the comparison entirely.
- Metadata rows were bound to SQLite columns by hard-coded position (`values[11]`, `values[17]`),
  so inserting any column above one of those indices would have silently bound an integer into
  the wrong column with no error. Now coerced by column name. This was latent: with the previous
  18 columns those indices were correct, so no shipped index ever held wrong data. Found while
  adding the provenance columns, which is exactly the edit that would have triggered it.


## [0.4.0] - 2026-09-10

Hardening, installability and citation binding. Transactional index generations, a
read-only-by-default MCP surface with native schemas and safety hints, timeout and orphan-PDF
triage workflows, identity-classification precision fixes, and locator verification that binds
a retrieved passage to the text the citation was formed against.

This release supersedes 0.3.0, which was withdrawn; everything it contained is included here.
Local image OCR (`ocr-images`) is packaged and callable but unannounced and unsupported -- see
the note under [Unreleased].

### Added

- Locator verification on `get_fulltext_chunk`. Search has always returned a `source_locator`
  carrying a content hash, but passing it back was ignored, so a passage cited before a reconversion
  -- a math pass, an image-OCR enrichment, or a plain rebuild -- would silently return whatever text
  now sits at the same chunk index. Retrieval now checks the caller's locator against what the index
  holds and answers a distinct `stale_locator` code, reporting the cited and current hashes so the
  caller can recognise what changed and search again. It is distinct from `attachment_not_found` and
  `chunk_not_found` because in this situation both the attachment and the chunk still exist.
  Verification is opt-in and refusal is strict, an asymmetry that follows from the failure modes
  rather than from caution: a refusal is loud and recoverable, while serving replaced content under
  a citation the caller has already formed is shaped exactly like a correct response and cannot be
  detected anywhere downstream. A caller that omits the hashes retrieves unverified, which is how a
  document is read without having searched for it first.
- Two hashes in `source_locator`, and which one applies depends on what is being retrieved.
  `chunk_sha256` verifies one exact chunk and is the hash to use for a cited passage: it refuses
  only the passage that actually changed, so an OCR pass that splices a single recovered equation no
  longer invalidates every other citation into that document -- the common case for exactly the
  enrichment workflow this project runs. `content_sha256` covers the whole converted document and
  applies to a whole-document read. For an exact `chunk_index` it is rejected *on its own* as
  `invalid_content_sha256`, because it verifies document content and not the meaning of a
  `chunk_index`: re-indexing the same text at a different chunk size leaves it matching while that
  index now addresses a different passage, so the check would pass and hand back other text under
  the caller's citation with a success response. Supplying both is valid -- the chunk hash decides
  and the document hash is not compared.
- What a chunk hash guarantees is textual rather than positional: the passage returned is the
  passage cited, while the surrounding document may have shifted, which is why the response's
  character offsets are always read back from the index rather than echoed from the request. It is
  checked against the full stored chunk rather than a `max_chars`-truncated slice, so a smaller
  window cannot change whether a locator verifies. Adding it needed no schema change and no rebuild:
  `chunks.text` is already stored, so the hash is derived at read time inside the query that already
  reads stored text for the rows a search returns. `content_sha256` is validated as a bounded
  non-empty string rather than as 64 hex characters, because it is echoed back from whatever the
  index holds -- validating it more strictly than the server emits it would let the server hand out
  a locator and then reject that same locator as malformed.
- Schema-compatibility tests (`tests/test_schema_compat.py`) for readers pointed at an index they
  cannot use. `_assert_supported_schema` exists so that a stale, foreign, empty or truncated
  database fails with an instruction naming the fix, rather than as the raw `no such table` /
  `no such column` that whichever query ran first would otherwise raise -- an error naming neither
  the problem nor the remedy, and identical whether the file is a legacy index, someone else's
  database, or a half-finished download. Nothing referenced that guard before. Both halves of the
  contract are now pinned: an unusable index is refused with the recovery command named, and the
  command it names actually restores a readable index -- exercised through `rebuild-index` itself on
  a published generation whose database has been replaced with an unsupported schema, not only
  through the builder it calls last, since locating the sidecar, staging a successor and swapping
  `current.json` are the steps most likely to break. Covered cases are a legacy schema missing a
  column that a later release added (the message names the column), a missing table, a foreign
  SQLite file, a zero-byte file -- which SQLite opens as a valid empty database rather than
  erroring -- and a file that is not a database at all. One test asserts the guarantee positively
  by failing if any reader lets a `sqlite3.Error` escape, since `IndexSchemaUnsupportedError` is a
  `RuntimeError` and a leaked SQLite error would otherwise surface as an unrelated test error. A
  forward-compatibility case pins that the guard requires a superset rather than an exact match, so
  an index carrying a column a reader does not know about stays readable and additive schema
  changes do not break in both directions. At the MCP boundary, `index_schema_unsupported` had no
  test either: the internal message deliberately names the database file so a CLI user can see
  which file is wrong, and that same detail is a local path, so the mapping is now asserted to
  answer the stable code while dropping it and still naming the repair command.
- Adversarial and containment tests over the guards that protect derived artifacts
  (`tests/test_containment.py`, plus additions to `tests/test_lock.py`, `tests/test_fts.py` and
  `tests/test_mcp_server.py`). Surveying first showed query-size limits, untrusted instruction text
  and attachment-key validation were already covered, so this adds only what was not. Three gaps
  had no coverage at all. Duplicate attachment keys: the build refuses them because two rows sharing
  a key would make retrieval return an arbitrary one, and the tests now also pin that a rejected
  rebuild leaves the previously published index byte-identical and queryable, since the refusal
  happens mid-build. Lock ownership: twelve threads released from one barrier contend for the write
  lock and exactly one proceeds, which is the atomicity a sequential acquire-then-refuse test cannot
  observe, alongside the retry branch for a holder that vanishes between a failed create and the
  read of its file, and proof that a live holder's lock is never overwritten. Tampered index
  pointers reaching MCP reads: `index_pointer_invalid` had no test in either of the two places it is
  raised, so hostile `current.json` values are now driven through the tool boundary and asserted to
  answer that stable code while leaking no local path -- the internal artifact error contains
  absolute paths, and the redaction was previously an untested claim -- and a repaired pointer is
  shown to recover without restarting the server, since resolution happens per request.
  Containment itself is tested through `resolve_generation_dir` against traversal, separator,
  absolute, UNC, NUL and newline identifiers, including with the escape target present and readable
  so that refusal cannot be an accident of a missing path. One boundary is pinned as a known limit
  rather than left as an assumed guarantee: replacing `generations/` itself with a symlink is not
  caught, because the check resolves both sides and they still match. Symlink cases skip where the
  platform refuses to create one, so they run on CI's Linux and macOS legs.

- Transactional derived-index artifacts (hardening-plan Package 2, reduced scope): the JSONL
  sidecar and SQLite FTS database are now published together as immutable, checksummed *index
  generations* under `<output_root>/index/generations/<id>/`, behind a single atomically replaced
  `current.json` pointer. A failed, interrupted, or invalid build can never take the published
  index offline; a publish journal makes an interruption between validation and pointer swap
  deterministically recoverable by the next write command; the previous generation is retained
  for rollback and older ones are swept automatically. New `rebuild-index` (full generation from
  a conversion manifest or an existing JSONL — also the one-time migration command from the
  legacy layout) and `update-index` (successor generation from the current one plus a manifest's
  new rows) commands are the only publication paths. Readers — the MCP server and the
  `search-fts`/`get-fulltext`/`coverage-report` commands — resolve `current.json` per request
  next to the configured `--db` path, which now acts purely as the index-root anchor, so
  existing registrations keep working unchanged after the one-time migration. There is no
  legacy standalone-database fallback: an unmigrated root fails loudly naming `rebuild-index`.
- New `retry-timeout` CLI command resolves a pending timeout candidate: `--skip` permanently routes
  that attachment straight to the plain-text fallback (recorded in `timeout_skip_list.json`, not
  hardcoded in source), or `--retry` reconverts it with a longer budget and promotes a successful
  result into the live manifest/index without ever overwriting the originally converted Markdown
  file in place.
- New MCP tools: `list_timeout_candidates` (read-only, always available) and, opt-in via
  `--enable-retry-timeout`, `skip_timeout_extraction`/`retry_timeout_extraction` (each gated behind
  its own literal `confirm` string and independently rate-limited from math-OCR reconversion).
- New `find-orphan-parents` CLI command discovers plausible Zotero parents for `orphan_pdf` rows by
  scoring each orphan PDF's early-page content (not its filename) with the same `classify_identity`
  engine used elsewhere, scoped to Zotero items with no *working* PDF attachment of their own --
  either no PDF attachment row at all, or one whose recorded path no longer resolves to a real file
  on disk (moved/renamed/deleted outside Zotero's own management; resolution mirrors `mapper.py`'s
  own attachment-path convention). Only high-confidence (`classify_identity`-verified) pairings are
  reported; a fuzzy title match alone on a result `classify_identity` itself left unverified is not
  trusted -- real-library testing showed this is mostly noise, e.g. an edited volume's individual
  chapter entries ("Citations", "Index", "Preface") score a trivially high fuzzy match against
  nearly any PDF. Findings are written per-run (`orphan_candidates.csv`/`.jsonl`,
  including a `candidate_had_stale_attachment` flag) and merged into a persistent, deduped master
  file, mirroring the timeout-candidate pattern. The new `orphan-candidate` CLI command resolves a
  pending pairing: `--skip` dismisses it, or `--mark-resolved` records that it was confirmed and
  already attached via the existing `link-pdf` command (bookkeeping only; it does not attach
  anything itself). New read-only, always-available MCP tool `list_orphan_candidates` mirrors
  `list_timeout_candidates` for this workflow.

### Changed

- Conversion timeouts now scale with page count and a cheap vector-drawing-density scan (long or
  diagram-dense books no longer lose structure/images to the plain-text fallback needlessly), and
  every genuine primary-extractor timeout is recorded as a "timeout candidate" (per-run
  `timeout_candidates.csv`/`.jsonl` plus a persistent, deduped master file) instead of only a manifest
  `error` note.

- **Removed** `build-index`, `append-index`, and `build-fts` (and their `indexer.py` writer
  functions): each could publish a half-updated index (JSONL and SQLite replaced separately).
  `indexer.py` is now a pure record-building module. `convert-new`, `reconvert-math`, and a successful
  `retry-timeout --retry` publish successor generations instead of mutating the shared
  JSONL/FTS files in place, and their `--jsonl`/`--fts-db` overrides were removed with the
  in-place layout; math reconversion's index rollback logic is now simply "the pointer never
  moved". The MCP `reconvert`/`retry-timeout` capabilities require the managed layout at
  startup.
- The pipeline write lock is acquired with an atomic exclusive create (closing a
  check-then-write race between two local processes), and a stale or corrupt lock file now
  fails loudly naming the recorded holder instead of being silently overwritten — on a
  cloud-synced output tree a lock that merely looks stale can belong to a machine whose sync is
  lagging. Delete `.pipeline.lock` manually only after confirming no other machine is mid-run.
- Explicit `--output-dir` arguments on config-managed commands are resolved (including
  symlinks) and rejected when they escape `output_root`, since the pipeline lock only protects
  writes inside that tree.
- The default MCP surface is now entirely read-only. Single-attachment math OCR is registered only
  with `--enable-reconvert` plus an explicit valid config; its confirmation literal remains defense
  in depth rather than a substitute for user approval. Reconversion preflights its JSONL sidecar
  and rolls back derived Markdown/image/index state if a later commit step fails.
- MCP server/tool instructions now explain offline/stale scope, untrusted-content handling,
  search-to-passage workflow, bibliographic attribution, and the absence of PDF page locators.
- MCP tools now advertise read-only, destructive, and closed-world safety hints to compatible
  clients, with reconversion explicitly marked non-idempotent. The optional MCP dependency is
  constrained to the tested v1 API (`mcp>=1.28,<2`) pending a separate v2 migration.
- Search now reports the fields that actually matched and content-bound locator hashes. Passage
  retrieval distinguishes complete and truncated stored chunks, exposes bounded chunk navigation,
  and returns deterministic reliability warnings for identity, attachment mapping, and math
  extraction concerns. Item context now requires exactly one parent or attachment key.
- `install-mcp --enable-reconvert` now rejects registration up front when the optional `[marker]`
  extra is not importable, instead of generating a registration that only fails once the server
  itself starts.
- Enabled MCP tools now advertise concrete success output schemas. Expected failures are native
  MCP `isError` results with stable, path-free public codes rather than success-shaped error
  dictionaries; disabled optional tools remain absent from the advertised surface.
- `strip_front_matter` (previously duplicated verbatim in `indexer.py` and `verifier.py`) now lives
  in `identity.py` as a single shared helper; `math_ocr.py` was updated to import it from there too.

### Fixed

- Index builds now reject duplicate `zotero_attachment_key` values with an actionable error
  (previously a duplicate silently made full-text retrieval return an arbitrary row), and
  readers detect a foreign/legacy SQLite schema and name the `rebuild-index` recovery command
  instead of surfacing a low-level "no such table" error (`index_schema_unsupported`, and
  `index_pointer_invalid` for a corrupt/tampered pointer, as MCP startup/tool error codes).


- `classify_identity` no longer lets an embedded Markdown image filename (e.g.
  `![](.../A-Candidate-Title.png)`) inflate `title_score` into false-positive full-text evidence;
  Markdown image syntax is stripped before any title/DOI/author/year matching.
- A confidently-parsed DOI in the converted text that conflicts with the expected Zotero DOI is
  now treated as disqualifying evidence regardless of title score. Previously the
  `conflicting_doi_low_title` check only fired when the title score was below 50, so generic
  topic-vocabulary overlap between two unrelated works could push the score high enough to dodge
  the check and let a wrong-document mapping through as `mapped_unverified`/`manual_review` instead
  of `possible_mismatch`.
- `verify-unverified` now checks the sidecar full-text index (`zotero_text_index.jsonl`, path
  overridable via `--index-jsonl`) and skips any attachment key already present there, whether it
  was originally `mapped_verified` or promoted later via `apply-verification`. Previously every run
  re-derived classifications from filename/path signals alone with no memory of past resolutions,
  so the same already-resolved rows were reconverted and rescored on every future run.
- `classify_identity` now scans DOI/author/year evidence only within a leading 6,000-character
  window of the converted text, not the entire document. Previously a paper that merely cited a
  different-DOI work, or a bibliography entry sharing a claimed author's surname, could be wrongly
  penalized (`possible_mismatch`) or wrongly credited (`author_evidence`) by evidence that appeared
  only deep in a reference list, far from the document's own title/DOI/byline.

## [0.2.0] - 2026-07-12

First tagged release. Covers everything merged since the initial import, aimed at making the
project safe to expose to an LLM client and installable by researchers outside the original
author's own machine.

### Added

- Safe default MCP read surface: search, bounded passage retrieval, and item-context tools are
  read-only and path-free by default; `reconvert_with_math_ocr` requires an exact confirmation
  literal and is rate-limited (PR #4).
- Explicit, bounded lexical search modes (`all_terms`, `any_terms`, `phrase`) with deterministic
  ranking and exact trimmed-text citation offsets (PR #5).
- Cross-platform CI (Windows/macOS/Linux) running the full test suite and a wheel build on every
  push/PR.
- `uv.lock` for reproducible installs; `uv sync --extra mcp --extra test --locked` is now the
  recommended install path alongside the existing `pip install -e .[mcp]`.
- `check-setup` CLI command: fast, read-only validation of config paths, `output_root`
  writability, Python version, and optional-extra availability before running a conversion.
- Crash-safe index publication: `build-index`, `append-index`, and `build-fts` now build to a
  same-directory temp file (with a `PRAGMA integrity_check` gate for the SQLite build) and only
  replace the previous file via an atomic rename on success. An interrupted or failed rebuild
  leaves the previous index intact and queryable instead of destroying it.
- `reconvert-math` now acquires the same cross-process write lock as every other index writer,
  closing a last-writer-wins race with concurrent index rebuilds.

### Changed

- `pyproject.toml` gained an explicit `[build-system]` (hatchling) declaration so `uv sync`
  installs the project itself, not just its dependencies.

## 0.1.0 - 2026-07-10

Initial import of the Zotero full-text conversion pipeline, CLI, and MCP server. Not tagged.

[Unreleased]: https://github.com/matthiaskloft/zotero-fulltext-mcp/compare/v0.18.1...HEAD
[0.18.1]: https://github.com/matthiaskloft/zotero-fulltext-mcp/releases/tag/v0.18.1
[0.18.0]: https://github.com/matthiaskloft/zotero-fulltext-mcp/releases/tag/v0.18.0
[0.17.0]: https://github.com/matthiaskloft/zotero-fulltext-mcp/releases/tag/v0.17.0
[0.16.1]: https://github.com/matthiaskloft/zotero-fulltext-mcp/releases/tag/v0.16.1
[0.16.0]: https://github.com/matthiaskloft/zotero-fulltext-mcp/releases/tag/v0.16.0
[0.15.2]: https://github.com/matthiaskloft/zotero-fulltext-mcp/releases/tag/v0.15.2
[0.15.1]: https://github.com/matthiaskloft/zotero-fulltext-mcp/releases/tag/v0.15.1
[0.15.0]: https://github.com/matthiaskloft/zotero-fulltext-mcp/releases/tag/v0.15.0
[0.14.0]: https://github.com/matthiaskloft/zotero-fulltext-mcp/releases/tag/v0.14.0
[0.13.1]: https://github.com/matthiaskloft/zotero-fulltext-mcp/releases/tag/v0.13.1
[0.13.0]: https://github.com/matthiaskloft/zotero-fulltext-mcp/releases/tag/v0.13.0
[0.12.2]: https://github.com/matthiaskloft/zotero-fulltext-mcp/releases/tag/v0.12.2
[0.12.1]: https://github.com/matthiaskloft/zotero-fulltext-mcp/releases/tag/v0.12.1
[0.12.0]: https://github.com/matthiaskloft/zotero-fulltext-mcp/releases/tag/v0.12.0
[0.11.0]: https://github.com/matthiaskloft/zotero-fulltext-mcp/releases/tag/v0.11.0
[0.10.0]: https://github.com/matthiaskloft/zotero-fulltext-mcp/releases/tag/v0.10.0
[0.9.0]: https://github.com/matthiaskloft/zotero-fulltext-mcp/releases/tag/v0.9.0
[0.8.0]: https://github.com/matthiaskloft/zotero-fulltext-mcp/releases/tag/v0.8.0
[0.7.0]: https://github.com/matthiaskloft/zotero-fulltext-mcp/releases/tag/v0.7.0
[0.6.0]: https://github.com/matthiaskloft/zotero-fulltext-mcp/releases/tag/v0.6.0
[0.5.0]: https://github.com/matthiaskloft/zotero-fulltext-mcp/releases/tag/v0.5.0
[0.4.0]: https://github.com/matthiaskloft/zotero-fulltext-mcp/releases/tag/v0.4.0
[0.2.0]: https://github.com/matthiaskloft/zotero-fulltext-mcp/releases/tag/v0.2.0
