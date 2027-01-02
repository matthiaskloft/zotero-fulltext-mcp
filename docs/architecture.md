# Architecture

## Sources Of Truth

- Zotero is the source of truth for bibliographic metadata, collections, tags,
  notes, and item relationships. Zotero's own account sync (zotero.org,
  metadata-only) is what reconciles this across machines if you use more than
  one. **The Zotero data directory (`zotero_data_directory` in your config)
  should always live locally on each machine — never inside a cloud-synced
  folder (Dropbox, Nextcloud, OneDrive, etc.).** `zotero.sqlite` is a live,
  actively-written database; syncing it as a plain file has been observed to
  produce sync-conflict corruption.
- PDFs that Zotero stores itself are read in place from `<zotero_data_directory>/storage`
  (personal library only) and are never moved or changed.
- `linked_attachments` (optional) is the source of truth for linked PDF files.
  These can be kept in a separate cloud-synced folder. Configure Zotero's Linked
  Attachment Base Directory on each machine and let sync finish before accessing files.
  Zotero's own file sync does not transfer linked PDFs.
- Converted Markdown and sidecar indexes are derived artifacts for LLM access.
  If shared across machines as a single output tree, designate one writer machine
  and let sync finish before reading on another. The `.pipeline.lock` prevents
  concurrent local writers, but cloud propagation cannot enforce a distributed lock;
  see [Multi-Machine Write Lock](operations.md#multi-machine-write-lock).

Generated Markdown and SQLite indexes can be rebuilt. They should not be treated
as primary library records.

## Keep The Search Index Out Of Synced Folders

Do not keep the index (`<output_root>/index/`) in a folder that a sync client manages. The sync
client can transfer the small files (`current.json`, `index.jsonl`, `artifact_manifest.json`)
without the large database, so the other computer has a pointer to a version without its
`index.sqlite`. Rebuilding inside the synced folder only moves the problem to the other computer,
which then receives the new version the same way.

If the converted text is synced, build a local index from the synced `index.jsonl` (in the
version folder that `current.json` names) and point the server at it:

```powershell
& $python -m zotero_pdf_text rebuild-index --output-root <local folder> --from-jsonl <synced index.jsonl>
zotero-fulltext-mcp --db <local folder>/index/zotero_text_index.sqlite --config <config>
```

The second line shows the server's arguments: use them in your MCP client's registration.
Limits of this setup:

- The server refuses to start with `--enable-retry-timeout`, because the database is not the one
  the config governs.
- The candidate lists and the annotation store are looked up beside the local index
  (`<local folder>`), not in the synced output folder.
- The recipe must be run again after the synced text data changes; the local index does not
  update itself.

The first run chunks with the default sizes. If your library uses others, add `--chunk-chars`
and `--overlap-chars`.

## Data Flow

1. `dry-run` snapshots `zotero.sqlite`, reads Zotero attachment metadata, scans the
   linked folder, looks up each stored attachment's file in `storage` (that folder is not
   walked), and writes mapping reports.
2. `convert-verified` converts `mapped_verified` PDFs to Markdown with YAML
   front matter.
3. `rebuild-index` reads a conversion manifest (or snapshots an existing JSONL sidecar) and
   stages a complete **index generation** under `<output_root>/index/versions/<id>/`: the
   JSONL sidecar (metadata, paths, checksums, conversion metadata, full text), a SQLite FTS5
   database with chunked searchable text, and an artifact manifest with checksums and build
   parameters. The generation is validated (checksums, `PRAGMA integrity_check`, record/chunk
   counts, attachment-key uniqueness) and only then published by atomically replacing the
   `current.json` pointer; the previous generation is retained for rollback. `update-index`
   publishes a successor generation from the current one plus a smaller manifest's new rows,
   skipping attachment keys already indexed; `convert-new` runs dry-run, conversion, and this
   update step together for new items. A publish journal makes an interrupted publication
   recoverable by the next writer run, which recovers before it reads the current generation
   (`stage_and_publish` refuses to publish a successor read before its own recovery); readers
   never observe a partially updated index because they resolve the pointer per request and
   open exactly one complete generation.
4. LLM tools use Zotero MCP for live Zotero metadata and the full-text sidecar
   for bounded text retrieval.
5. Better BibTeX supplies authoritative BibTeX/BibLaTeX entries by
   `citation_key` through its local JSON-RPC endpoint. Without that plugin, the MCP export takes
   Zotero item keys and returns Zotero's own BibLaTeX export through the local API.
6. `find-orphan-parents` (explicit opt-in, not part of `dry-run`) re-scans a prior dry-run's
   `orphan_pdf` rows by PDF content instead of filename: it extracts early-page text from each
   orphan and scores it with the same `classify_identity` engine against Zotero items that have no
   *working* PDF attachment of their own -- either no PDF attachment row at all, or one whose
   recorded path no longer resolves to a real file on disk (moved/renamed/deleted outside Zotero's
   own management) -- since those are the only items an orphan PDF could plausibly belong to. Only
   high-confidence (`classify_identity`-verified) pairings are reported: a fuzzy title match alone,
   without `classify_identity` itself verifying the pairing, isn't trusted, since a short generic
   Zotero item title (an edited volume's individual chapter entries -- "Citations", "Index",
   "Preface") scores a trivially high fuzzy match against nearly any PDF's text. Plausible pairings
   are written to `orphan_candidates.csv`/`.jsonl` and a deduped master file, mirroring the
   timeout-candidate reporting pattern below. A confirmed pairing is still attached the existing
   way, via `link-pdf`.
7. `refresh-annotations` (or `rebuild-index`/`update-index --refresh-annotations`) reads the
   highlights, underlines and notes on PDF attachments from a verified copy of `zotero.sqlite`
   and replaces `<output_root>/index/zotero_annotations.sqlite` in one step. The store sits beside
   the index pointer, outside the generations; nothing is written to Zotero or the PDFs.

## Access Layers

- Zotero MCP: live metadata, collections, tags, child attachments, notes, and
  Zotero URIs. Zotero must be running.
- Full-text MCP: the default surface is bounded, read-only search (`search_fulltext`, and
  `search_within_fulltext` for one attachment), passage retrieval (`get_fulltext_chunk`,
  `get_section` for the whole section around a passage, with boundaries found at read time from the
  stored chunks so no rebuild is needed, and
  `get_passage_image` for the extracted images a passage links to), item
  context (`get_item_context`, `lookup_citation_key`, `lookup_identifier` for a DOI or ISBN) and index status (`library_status`) over
  converted Markdown. It never launches Zotero or exposes local paths; returned
  library material is labelled untrusted. Search results identify the fields that matched, and
  search/passage locators bind attachment/chunk/character identity to the converted Markdown
  SHA-256 and to a per-chunk SHA-256 derived at read time. Those hashes are not only descriptive:
  passing one back to `get_fulltext_chunk` has it verified against the index, and a passage
  replaced since the locator was issued answers `stale_locator` rather than returning different
  text under a citation the caller already formed. `get_section` verifies the passage's chunk hash
  the same way; each of its parts carries the hash and pages of its whole stored chunk, and there
  is no hash for the combined text. Exact passage reads expose bounded chunk
  navigation and distinguish the returned span from a larger stored chunk; leading previews are
  explicitly not exact chunk cursors, and carry no chunk hash because they span several. Listing
  timeout candidates (`list_timeout_candidates`) and orphan-parent candidates
  (`list_orphan_candidates`) is always available and read-only; both identify the underlying PDF
  by hash/attachment key rather than local path, and neither tool ever triggers discovery,
  conversion, or a Zotero write itself. The optional timeout tools
  (`skip_timeout_extraction`, `retry_timeout_extraction`, enabled with `--enable-retry-timeout`)
  require startup opt-in, an explicit valid config governing the selected index and a confirmation
  literal; they never write Zotero. Retrying is also rate-limited; skipping only records a persisted
  skip-list entry. The annotation tools (`search_annotations`, `get_annotations`) are registered
  only with `--enable-annotations` and read the annotation store; highlights and underlines carry
  a `chunk_link` to the indexed passage, computed per request.
- Full-text CLI: maintenance and operational commands, including Zotero process startup and
  image OCR, remain explicit local workflows.
- BibTeX CLI/MCP bridge: the CLI returns or appends full `.bib` entries by citation key through
  Better BibTeX. The MCP export bridge is disabled by default and, when explicitly enabled
  (`--enable-bibtex`), exports by citation key (Better BibTeX) or by item key (Zotero's local
  API, no plugin). It only calls the credential-free loopback host and port of
  `--bibtex-endpoint` on Zotero's local port. An item-key entry can hold local file paths.
- Ingestion queue: dry-run dedupe for LLM literature-search imports.
- Zotero write CLI: approval-gated write plans for creating items, linking local PDFs, updating
  exact-key metadata, triggering Zotero identifier/PDF lookup, or moving exact keys to trash. It
  is separate from MCP and never writes directly to `zotero.sqlite`. Writes take one of three
  routes into the running Zotero:
  - Zotero 10's local API, once `zotero-local-api authorize` has stored write access:
    `zotero-write apply` for plans of supplied-metadata items, metadata updates, trashing and
    PDF links, and `link-pdf` (`--file`, `--url`).
  - The connector's `/connector/import` (Zotero 7 to 10, no plugin): `import-doi`, and
    `zotero_identifier` rows of `zotero-write apply` on Zotero 10.
  - Local Zotero JavaScript run by the optional debug-bridge plugin: everything else (`find-pdf`,
    find-PDF plan rows, `zotero-write apply` and `link-pdf` on Zotero 8 and 9, `link-pdf` files
    over 15 MB). `apply` also
    writes this script as an audit copy when the local API applies the plan.
- ZotMoov: optional Zotero-side file-management layer. It can move/rename PDFs
  found or stored by Zotero into the linked attachment folder; this project only
  records whether ZotMoov is expected and refreshes derived indexes afterward.

MCP tool annotations describe this split to compatible clients: index reads and the loopback
BibTeX bridge are read-only, non-destructive, closed-world operations; math reconversion is a
non-idempotent destructive update to derived content. These annotations are presentation/risk
hints, while startup-time capability registration is the enforcement boundary.

## Search Architecture

How a search request becomes ranked results. Function names refer to `fts.py` unless another
module is named. Parameters and their meaning are in [mcp-tools.md](mcp-tools.md), table
columns in the [data dictionary](data-dictionary.md#sqlite-fts), and measuring a ranking change
in [search-quality.md](search-quality.md).

### From JSONL to the index

Every publishing command goes through `stage_and_publish` (`artifacts.py`), whose
`stage_generation` writes the JSONL sidecar and calls `build_fts_index` on it. For each JSONL
record the build inserts one `metadata` row, the record-level search rows
(`_insert_record_search`), the page rows, and one row per chunk from `chunk_document` (default
budget 1,500 characters, 150 overlap where a paragraph must be split) into `chunks` and both
chunk FTS tables (`_insert_chunk`). The database is built in a temporary file, checked and then
moved into place. A [generation](data-dictionary.md#managed-index-generations) is never edited
afterwards: changed metadata, abstracts or tags reach search only through a new generation.
The server resolves `current.json` on every request (`_resolve_request_db` in `mcp_contract.py`).

| FTS5 table | One row per | Indexed columns | Tokenizer |
|---|---|---|---|
| `chunks_fts` | chunk | `title`, `creators`, `text`, `citation_key` | `unicode61 remove_diacritics 2` |
| `chunks_fts_stemmed` | chunk | the same, `content='chunks_fts'` | `porter unicode61 remove_diacritics 2` |
| `abstracts_fts` | record with an abstract | `abstract` | `unicode61 remove_diacritics 2` |
| `abstracts_fts_stemmed` | record with an abstract | the same, `content='abstracts_fts'` | `porter unicode61 remove_diacritics 2` |
| `tags_fts` | tag of a record | `name` | `unicode61 remove_diacritics 2` |

Every chunk row repeats its record's title, creators and citation key, so a metadata term
matches all chunks of a record. The stemmed tables are external-content tables: they hold a
second index over the same rows and rowids, not a second copy of the text. Indexed columns hold
[search-normalized](data-dictionary.md#search-normalization) text, with image markup blanked out
of chunk text (`fts_body_text`); `chunks.text` keeps the source characters.

### Query path

`search_fulltext` (`mcp_contract.py`) validates its input, calls `search_reference_scope`, which
maps `reference_lists` onto a section filter and calls `search_fts`, and serializes each hit with
`serialize_search_result`.

1. **Validation.** The MCP layer checks types and bounds and answers a specific code
   (`invalid_query`, `invalid_limit`, `invalid_search_mode`, `invalid_near_distance`,
   `invalid_stemming`, `invalid_reference_lists`, `invalid_year_range`, `invalid_<filter>`).
   `_validate_search_request` repeats the checks for other callers; a `ValueError` that reaches
   `_public_call` becomes the generic `invalid_input`. Limits: query and filters at most 1,000
   characters, 20 terms and 64 characters per term; `limit` 1-20 over MCP (`search_fts` itself
   accepts up to 100); `near_distance` 0-100, default 10; a `*` prefix needs 3 characters; `tags`
   at most 10 entries over MCP (20 in `search_fts`). At least one of query, `author`, `title`,
   `citation_key`, `abstract`, `tags` is required, so a year filter alone is rejected.
2. **Table choice.** `stemming=true` reads `chunks_fts_stemmed` and `abstracts_fts_stemmed`
   instead of the exact tables. Nothing falls back from one to the other: an index without the
   stemmed table raises `StemmingUnavailableError` (`stemming_unavailable`). Tags are never
   stemmed.
3. **MATCH expression.** On a normalized index, terms are rewritten by `_normalized_terms`.
   `_match_query` quotes every term and joins them by mode: `AND` (`all_terms`), `OR`
   (`any_terms`), one quoted phrase (`phrase`) or `NEAR(..., n)` (`near`).
   `_compose_match_query` adds each of `author`, `title` and `citation_key` as a column filter
   (`creators : (...)`, all words required) and then restricts the query to `text : (...)`.
   The query is restricted to `text` as well when `abstract` or `tags` is given or when the
   section filter includes `references`. Otherwise it matches all four columns.
4. **SQL filters.** Outside the MATCH expression: the year range (`_year_filter_sql`, records
   without a plain four-digit year drop out), `abstract` and each `tags` entry as
   `record_id IN (SELECT ...)` subqueries on the record tables (`_prepare_record_filters`, `_record_filter_sql`; the
   abstract needs all its words, a tags entry is a phrase within one tag row), and
   `section_role IN (...)`. `reference_lists="exclude"` is the roles `appendix`, `body`,
   `front_matter`; `"only"` is `references`; `"include"` and any search without a query apply
   none.
5. **Scoring.** Each matching chunk row gets `bm25(fts, 8.0, 1.0, 1.0, 6.0)`: title 8,
   creators 1, text 1, citation key 6, in the column order of `_create_schema`. Lower is better.
6. **One chunk per record.** `ROW_NUMBER() OVER (PARTITION BY record_id ...)` keeps one row per
   record: a chunk whose body text matched comes first, then the best score, then the lowest
   `chunk_index`. Without a query, it is chunk 0. All matching chunk rows are ranked in this
   step, so a very common term scans every chunk that contains it.
7. **Final order.** Records are ordered by score, attachment key, chunk index, and the SQL
   `LIMIT` is `limit`. It applies after step 6, to records and not to chunk rows.
8. **Facts for the returned rows only.** `_chunk_facts_for_chunks` runs the same MATCH again for
   the selected chunk ids and compares `highlight()` of each column with its indexed value to
   fill `matched_fields`; it also hashes the stored chunk text (`chunk_sha256`). The snippet is
   FTS5's `snippet()` on the `text` column (32 tokens, matches in `[ ]`), re-cut from the source
   characters on a normalized index (`_source_snippet`). With `abstract` or `tags`,
   `_record_facts` and `_with_record_facts` add `"abstract"`/`"tags"` to `matched_fields`,
   `matched_tags` and an `abstract_snippet` (32 tokens).

### Searches without a query

- **Field filters only** (`author`, `title`, `citation_key`): the path above with a MATCH
  expression of column filters only. Records are ordered by the bm25 of those metadata matches
  and each hit points at chunk 0.
- **`abstract` or `tags` without a query**: `_search_records` selects from `metadata` joined to
  chunk 0. The score is the unweighted `bm25` of the abstract match, or `0.0` without an
  `abstract` filter, so records tie and come back by attachment key. Field filters apply as a
  subquery on the chunk FTS table, year filters as above; no section filter applies. The snippet
  is the first 32 words of chunk 0 (`_leading_snippet`). The SQL `LIMIT` is `limit` itself.

Such hits are navigation starts, not evidence that anything occurs in the body text.

### Search within one attachment

`search_within_fulltext` passes `attachment_key` to the same `search_fts`. The key is resolved
to its `record_id` (`KeyError`, `attachment_not_found`, if absent). The query is always
restricted to `text`, the FTS scan is bounded to the record's `chunk_id` range, and the
per-record step is skipped: up to `limit` chunks come back ordered by score, then chunk index.
Field, record and year filters are rejected; `reference_lists` still applies.

### What changes ranking

- **Query terms and `search_mode`** decide which rows match and what bm25 scores.
- **`author`, `title`, `citation_key`** are part of the MATCH expression: their terms are scored
  too, and the query no longer scores title or citation-key matches.
- **`abstract`, `tags`, `reference_lists="only"`** select rows in SQL and add nothing to the
  score, but they restrict the query to `text`. A record matching only by title drops out and
  the order can differ from the unfiltered query. The abstract's own bm25 is used only in
  `_search_records`.
- **Year range** only removes records. **`reference_lists="exclude"`** removes chunk rows before
  the per-record step without changing any score, so a record whose best chunk was in its
  reference list is ranked by another chunk, or drops out.
- **`stemming`** changes which tokens match and therefore the scores; the weights are the same.

### Known limits

- A record without chunks is never returned, even when its metadata, abstract or tags match:
  both paths join `chunks`.
- `tags` without `abstract` and without a query has no relevance order.
- An index built before stemming, section roles or the record tables refuses the matching
  option until a rebuild; see [mcp-tools.md](mcp-tools.md) for the codes.

## Confidence Model

The trusted baseline is `mapped_verified`. Unverified mappings should not be
silently mixed into verified search results. If they are indexed later, they
must carry explicit `classification` and `identity_status` fields.

`classify_identity` (`identity.py`) strips Markdown image syntax (`![alt](path)`) from converted
text before scoring, so an embedded image filename that happens to echo a candidate's title can't
be mistaken for real article prose by `title_score`. A confidently-parsed DOI in the text that
conflicts with the expected one is treated as disqualifying evidence regardless of title score —
that check runs before, and takes precedence over, the title/author/year accept rule, so generic
topic-vocabulary overlap can never let a wrong-document mapping through just because a real,
different DOI was also present.

DOI, author-surname, and year evidence is scanned only within a leading `EVIDENCE_WINDOW_CHARS`
(6,000 characters) window of the converted text, not the whole document — a paper's own DOI stamp
and byline normally land within the first page or two, while reference lists and cited works can
run for many more pages after that. This keeps a document that merely cites a different-DOI work,
or a bibliography entry sharing a claimed author's surname, from being penalized (or credited) for
evidence that isn't actually about the document itself. Title matching is intentionally not
windowed, since `title_score`'s fuzzy partial-ratio matching can find a title anywhere in the text.

## External ingestion and chunking reuse (planned)

The [2026-11-05 implementation review](chunking-research-proposal.md#open-source-implementation-review-2026-11-05)
informs the remaining S4/S4a/S6 work. Prefer focused parsing/tokenizer libraries where they
reduce implementation work while preserving exact source spans. Attachment identity, source
hashes, page mappings and atomic sidecar publication remain authoritative project boundaries.

RAGFlow is not a required dependency: the inspected chunkers are Go internal packages and the
application runs as a separate service stack. An optional explicitly configured local conversion
adapter may be evaluated if complex-layout extraction warrants it, separately from retrieval
experiments. It must preserve provenance, write only derived artifacts, and leave ordinary
conversion and lexical search available without that service. API/source-map compatibility and
platform/resource costs have not been validated. No adapter or new dependency is implemented.

## Deferred Memory Layer

Obsidian-style memory is out of scope for this implementation. If added later,
it should summarize and cite Zotero/full-text evidence, not duplicate all PDF
text.
