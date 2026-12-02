# Development Roadmap

What to work on next, and why. Reviewed against local code on **2026-12-01**;
latest published release: **0.17.0** (2026-11-24); Zotero track work and section roles since then are unreleased. Status describes implementation, not live GitHub issue/alert state.

## Current capability

Read-only Zotero PDFs → Markdown → immutable SQLite FTS5 generations → MCP/CLI search.
Implemented: metadata filters, prefix, proximity and opt-in stemmed search, DOI/ISBN lookup (0.17.0),
section roles with an opt-in reference-list filter (unreleased),
quality/language heuristics, physical page maps where measured,
verified passage locators, passage images, library audits, crash-safe publication and retrieval
benchmark harnesses. Production chunks use structure-v1: 1500 characters with up to 150 overlap
within split paragraphs. Semantic retrieval and automatic context assembly remain planned.

Released in 0.16.0: Marker whole-paper reconversion and its ML dependencies removed (existing
Marker records remain readable; remove obsolete `--enable-reconvert` registration flags). Released
in 0.16.1: the E1 extraction-evaluation schemas, scorer and olmOCR-bench adapter, plus the E2 pilot
manifest and draft tooling. Released in 0.17.0: observation exporter, run harness and
agent-reviewed pilot labels for E2, and #77 prefix/`near`/stemmed search and `lookup_identifier`.

Updating the package does not rebuild existing indexes or backfill page maps. Re-chunking can
invalidate locators; older extractions need reconversion for measured pages. See
[architecture](docs/architecture.md), [data dictionary](docs/data-dictionary.md),
[operations](docs/operations.md) and [release notes](CHANGELOG.md).

## Next milestones

1. **E2 — extraction baseline:** the first pymupdf4llm baseline over the agent-reviewed pilot is
   in [extraction-baseline-2026-11.md](docs/extraction-baseline-2026-11.md). The crop-OCR run and
   the third whole paper (labels in #186) are included. Equations are scored as canonical LaTeX
   (scorer version 6). Remaining are a human spot-check of the labels and quality/language
   calibration. The baseline's ranked defects (font-encoding glyphs,
   inserted spaces, dropped real hyphens) are the first E3 candidates.
2. **S1a — retrieval evidence:** owner-reviewed judgments, broader agent trials and budget/overlap
   sweeps on frozen, hashed Markdown. The harness and initial measurements already exist.
3. **Z5 — local API writes:** creates, updates, trash, linked PDFs in write plans and
   `link-pdf` go through Zotero 10's local API, and `import-doi` through Zotero's connector
   import, also for `zotero-write apply`'s identifier rows. Debug-bridge is now
   optional in setup (stage 3 of the deprecation plan). `find-pdf`, PDFs over 15 MB
   and every write on Zotero 7–9 keep needing debug-bridge (see the
   [deprecation plan](docs/zotero-local-api-spike.md#debug-bridge-deprecation-plan)).

Chunker prototypes can proceed now on frozen Markdown. Promote production extraction/chunking
defaults only after reviewed extraction evidence and downstream held-out retrieval checks.
Prefer lower-risk work and evidence-producing tasks first; coordinate schema rebuilds where useful.
Source PDFs and Zotero remain unchanged by the default workflow. Derived changes use staged
publication; optional Zotero writes remain explicitly separated.

## Open work

Four workstreams follow pipeline order; a fifth, testing and validation, spans them. Existing
task IDs are retained; E2/S3b and E3/S3a are aliases. S4's remaining work is split into
S4-structure and S4-lexical; S4a still means context assembly. Completed foundations are in the
[archive](docs/roadmap-archive.md).

Status: **planned**, **partial**, **validation pending**, or **implemented, unreleased**.
Dependencies name remaining prerequisites; completed S1/S2/S3/M1 foundations are not blockers.

### Extraction and reference quality

Ownership: PDF-to-Markdown/reference fidelity. Detailed decisions and acceptance gates are in the
[extraction-quality plan](docs/extraction-quality-plan.md); corpus acquisition and rights are in
[the corpus plan](docs/public-corpus-plan.md) and [workflow corpus](docs/workflow-test-corpus.md).

| ID | Deliverable | Status | Dependencies | Issue |
|---|---|---|---|---|
| **E1** | Internal artifact schema, strict fidelity checks and thin external benchmark adapter | Implemented (0.16.1): schemas, validator, scorer with defect-sensitivity tests, olmOCR-bench adapter; #166's human-review acceptance is met through E2 | — | [#166](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/166) |
| **E2 / S3b** | Reviewed page/reference expectations, quality/language calibration and extraction baseline | Partial: manifest, exporter, run harness, agent-reviewed pilot labels (20 pages + 3 whole papers, the third in #186) and the [first baseline](docs/extraction-baseline-2026-11.md) with a crop-OCR run done; human spot-check and calibration pending | — | [#115](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/115) |
| **E3 / S3a** | Source-preserving cleanup and isolated extractor comparisons | Partial: initial experiments retained defaults; new transforms/comparisons planned | E1, E2; S1a for retrieval impact | [#111](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/111) |
| **E4** | Optional GROBID reference parsing and artifact-based validation | Planned | E1, reviewed reference expectations from E2 | [#83](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/83) extraction scope |
| **E5** | Full-page OCR for scanned PDFs without a text layer | Planned | E1/E2 to measure OCR quality | [#147](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/147) |

### Chunking and retrieval

Ownership: divide, retrieve and assemble fixed extraction outputs. See the
[chunking design and experiment contract](docs/chunking-research-proposal.md),
[search evaluation](docs/search-quality.md) and [initial measurements](docs/chunking-results-2026-10.md).
Keep authoritative source spans/hashes shared across lexical and embedding views; derived prefixes,
repeated headers and assembled context retain source mappings and count toward complete token budgets.

| ID | Deliverable | Status | Dependencies | Issue |
|---|---|---|---|---|
| **S1a** | Reviewed evidence judgments, agent trials and size/boundary/overlap sweeps | Validation pending: harness and first measurements shipped | Frozen Markdown; E1/E2 baseline before default promotion | [#107](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/107) |
| **S4-structure** | Source-block IDs, hierarchy, neighbor links, section labels and production token budgets; preserve equations/captions/table rows | Partial: pages, spans, heading paths, character chunks and section roles (front matter/body/references/appendix with confidence, `structure-v2`, unreleased) shipped | S1a; E1/E2 before default promotion | [#108](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/108) prerequisites; [#81](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/81) section scope |
| **S4-lexical** | Abstract/tag FTS columns, stemming and prefix/proximity search | Partial (0.17.0): opt-in `*` prefix terms, `near` mode, opt-in Porter stemming via an external-content table, and DOI/ISBN lookup (#77 C–E, part of F); abstract/tag FTS columns (F) planned; making stemming the default needs S1a evidence | S1a for default changes and new columns; independent of hierarchy where possible | [#77](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/77) C–F |
| **S4a** | Bounded parent/neighbor/caption context and deduplicated path assembly, with per-span citations and explicit gaps | Planned: manual navigation exists | S1a, S4-structure | [#108](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/108) assembly scope |
| **S5** | Section filtering and reference-entry search; raw bibliography search may precede parsed-entry search | Partial (unreleased): opt-in `sections` filter, including raw reference-list search; excluding references by default needs S1a judged evidence: a proxy on 296 queries of three random words from body chunks (so unable to show losses where the answer is in a reference list) removed 1.6% of hits that were reference chunks and improved the target's rank in 4 queries, worsening none; `benchmarks/retrieval.py --sections` runs the judged comparison; parsed entry-level search planned | S4-structure section labels; E4 for parsed entries | [#77](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/77) H; [#81](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/81) |
| **S6** | Optional semantic paper discovery with an independently published local embedding index/tool | Planned: no production backend | Existing metadata/evaluation; S4-structure for passage extension | [#1](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/1) |
| **S6a** | Fixed-span leaf versus ancestor-context embeddings and lexical/semantic/hybrid passage ranking | Planned, conditional on passage-retrieval benefit | S1a, S4a, S6 | [#109](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/109) |
| **S6b** | Late versus independent embeddings on fixed spans/model weights, keeping assembly fixed | Planned experiment | S1a, S6a | [#110](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/110) |
| **S7** | Citation graph construction and queries; distinguish authorship, shared references and co-citation | Planned | E4; source structure for passage-linked graph evidence | [#83](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/83) graph scope |

### Zotero compatibility and evidence

Ownership: tested Zotero integration and source-linked annotation evidence. Current container tests
run Zotero 8.0.4, 9.0.6 and 10.0.8; the [support matrix](docs/zotero-compatibility.md) records what is verified. Keep search normalization (Z3) distinct
from transcription repair (E3), and coordinate index rebuilds with S4-lexical where useful.

| ID | Deliverable | Status | Dependencies | Issue |
|---|---|---|---|---|
| **Z1** | Zotero 7/10, plugin and OS support matrix; runtime version detection and versioned fixture/live tests | Done: runtime version detection (including `X-Zotero-Version` in `check-setup`), schema fixtures for 7.0–10.0.9, live tests on 8.0.4, 9.0.6 and 10.0.8 in CI, and a [support matrix](docs/zotero-compatibility.md), including Better BibTeX 9.0.77 live-tested on each ([#198](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/198)); a written [version support rule](docs/zotero-compatibility.md#when-support-ends) (reads: newest three majors, writes: newest two, 183-day grace), recorded in `ZOTERO_MAJORS` and checked by a test; Zotero 7 and writes on Zotero 8 announced as deprecated; Extra-line citation keys documented ([#218](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/218)) and `citationKey` compared again in translator tests ([#220](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/220)); Zotero 8 live leg with Better BibTeX 9.0.77 on 8.0.4 ([#219](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/219)) | — | [#137](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/137) (closed), [#198](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/198) |
| **Z2** | Investigate synced full-text as fallback/cross-check; deliver a recommendation | Done: [write-up and recommendation](docs/zotero-fulltext-exploration.md); coverage count on a real library deferred | Z1 | [#136](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/136) (closed) |
| **Z3** | Evaluate broader Unicode/typographic normalization and CJK matching | Done: shared `normalize_for_search()` (NFKC, CJK bigrams) for indexed text, queries and filters, `remove_diacritics 2`; snippets keep source characters; old indexes keep their matching and report `search_normalization: false` until a plain rebuild; [measurements](docs/conversion-text-decisions.md) | Retrieval regression evidence | [#138](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/138) (closed), PR [#207](https://github.com/matthiaskloft/zotero-fulltext-mcp/pull/207) |
| **Z4** | Searchable read-only highlights/annotation notes/colours linked to source chunks | Done (unreleased): annotations read from a database snapshot into a store beside the index (`refresh-annotations`) and served through `search_annotations`/`get_annotations` behind `--enable-annotations`; highlights link to chunks per request against the current index (`chunk_link`), so links never wait for S4-structure stable spans; 94% of highlights on indexed PDFs linked on a real library | Z1 | [#139](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/139) |
| **Z5** | Migrate writes to the local API; deprecate debug-bridge only if no remaining consumer | Partial: [spike](docs/zotero-local-api-spike.md) done on Zotero 10.0.8 (linked files, keys, server ID and version checks work; writes need a user-approved key); the read client and the pre-write reads moved to the local API; write foundation (authorization, key store, keyed creation, trash) live-tested on 10.0.8; [deprecation plan](docs/zotero-local-api-spike.md#debug-bridge-deprecation-plan) written; `zotero-write apply` creates, updates, trashes and links PDFs through it; `link-pdf --file` and `--url` upload through it (ZotMoov's auto-move relocates; files over 15 MB still prefer debug-bridge); `import-doi` needs no plugin on Zotero 7–10 (connector import with Zotero's translators); `zotero-write apply`'s `zotero_identifier` rows import the same way on Zotero 10; debug-bridge is optional in setup (deprecation stage 3: the README leads with the local API, and `check-setup` reports the write path); stage 4 decided: the fallbacks stay until no supported write version needs them (dated by the version support rule), find-pdf's route is decided then; remaining on debug-bridge: find-pdf, other Zotero 7–9 writes | Z1; existing safe pre-write checks | [#135](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/135) |

### Optional writes and user workflows

Ownership: explicitly enabled mutations and reader-owned sidecars. Default MCP remains read-only.
Live collection/tag/note browsing belongs to the companion Zotero MCP server.

| ID | Deliverable | Status | Dependencies | Issue |
|---|---|---|---|---|
| **M3** | Opt-in curation group on the existing server: state, jobs, review/approval and guarded apply; default remains read-only | Partial: WP0 done, see the [elicitation support matrix](docs/elicitation-support.md). WP4 amended to two approval channels writing one record store: `curation approve` (primary, built first) and in-conversation forms (convenience; the desktop Code tab declines them). Neither channel proves a human decided. WP1 parts 1–2 done: `dry-run` reports missing and foreign links, and a seeding script builds a library with known defects (plain SQLite or real Zotero). Part 3 next: `curation_status`, `list_curation_items`, `guide('curation')`; #34 superseded | #134 WP1–WP6; coordinate Z5 before write implementation where practical | [#134](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/134) |
| **M4** | Reader comments in a sidecar, linked to verified source passages | Planned | Stable locators/lifecycle across S4-structure; embeddings optional | [#2](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/2), [#3](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/3) |
| **M5** | Large-library stress validation of opt-in image OCR and announcement decision | Validation pending: implementation packaged, unannounced | Reviewed stress run | [#168](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/168) |
| **M6** | Approval-gated writing of text highlights and comments into Zotero PDF attachments | Planned | Z5 write path; M3 approval gates | [#155](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/155) |
| **M7** | Export a citation-key-to-PDF link map for evidence-ledger-mcp | Planned | — | [#163](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/163) |

### Testing and validation

Ownership: release checks that cut across the pipeline, run by an agent client against the real
MCP server. Feature-specific validation (live Zotero tests, extraction benchmarks, the OCR stress
run) stays with its feature's track.

| ID | Deliverable | Status | Dependencies | Issue |
|---|---|---|---|---|
| **W1** | Pre-release agent workflow suite: fixed user requests, Claude Code against the real MCP server, graded from the tool trace and index | Implemented, unreleased: harness, five scenarios, grader tests, [docs](docs/agent-workflow-suite.md), first baseline (15/15 on Sonnet) and three mutation checks, each caught in every run. Follow-ups in W2–W6 | Signed-in Claude Code for runs | [#209](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/209) |
| **W2** | Stronger absent-paper check (the current one is a narrow text rule) | Planned | — | [#222](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/222) |
| **W3** | GitHub Copilot CLI driver, so the suite can run with a GitHub account only | Planned: spike first (event shape, isolation, request use) | Copilot plan | [#223](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/223) |
| **W4** | Codex CLI driver | Planned | — | [#224](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/224) |
| **W5** | Zotero-container acquisition task through the suite driver | Planned | — | [#225](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/225) |
| **W6** | Approval-gated write scenarios | Planned | M3/#134 headless approval channel; probably W5 | [#226](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/226) |

## Completed work and decision records

- [Roadmap archive](docs/roadmap-archive.md): completed S1/S2/S3/M1/M2, retired hardening track,
  dropped migration and historical PRs. Completed #79/#80 work stays complete.
- [Changelog](CHANGELOG.md): release history and unreleased maintenance, including packaging exclusions.
- [Extraction-quality plan](docs/extraction-quality-plan.md): internal schema, benchmark/model strategy,
  reference expectations and dependency decisions; evidence-ledger adoption remains deferred.
- [Chunking proposal](docs/chunking-research-proposal.md): research, seven-project source review,
  block/tokenizer candidates, embedding identity and evaluation gates. No mandatory RAGFlow or Marker tree.
- [Status audit](docs/roadmap-review-2026-11.md): code evidence behind this reorganization.
