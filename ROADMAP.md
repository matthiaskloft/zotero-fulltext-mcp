# Development Roadmap

What to work on next, and why. Reviewed against local code on **2026-12-04**;
latest release: **0.18.1** (released 2026-12-04). Status describes implementation, not live GitHub issue/alert state.

## Current capability

Read-only Zotero PDFs → Markdown → immutable SQLite FTS5 generations → MCP/CLI search.
Implemented: metadata filters, prefix, proximity and opt-in stemmed search, DOI/ISBN lookup (0.17.0),
section roles with an opt-in reference-list filter and opt-in abstract and tag filters (0.18.0),
opt-in read-only Zotero annotations and Zotero writes through the local API (0.18.0),
quality/language heuristics, physical page maps where measured,
verified passage locators, passage images, library audits, crash-safe publication and retrieval
benchmark harnesses. Production chunks use structure-v2: 1500 characters with up to 150 overlap
within split paragraphs, never crossing a section-role boundary. Semantic retrieval and automatic context assembly remain planned.

Released in 0.16.0: Marker whole-paper reconversion and its ML dependencies removed (existing
Marker records remain readable; remove obsolete `--enable-reconvert` registration flags). Released
in 0.16.1: the E1 extraction-evaluation schemas, scorer and olmOCR-bench adapter, plus the E2 pilot
manifest and draft tooling. Released in 0.17.0: observation exporter, run harness and
agent-reviewed pilot labels for E2, and #77 prefix/`near`/stemmed search and `lookup_identifier`.
Released in 0.18.0: Z1–Z5 (Zotero 8–10 live tests, version support rule, search normalization,
read-only annotations, writes through Zotero 10's local API), section roles with `structure-v2`
and the `reference_lists` option, abstract and tag filters, the first E2 baseline, the agent
workflow suite (W1) and upgrade check (W7), `dry-run` link and broken-file reports (M3 WP1
parts 1–3a), and security hardening of requests, the release workflow and text scans.
Released in 0.18.1: PDF conversion on pymupdf 2.2 (the separate pymupdf4llm dependency is gone),
the MCP Python SDK 2.x, and writes on Zotero 7 dropped as announced in 0.18.0.

Updating the package does not rebuild existing indexes or backfill page maps. Re-chunking can
invalidate locators; older extractions need reconversion for measured pages. See
[architecture](docs/architecture.md), [data dictionary](docs/data-dictionary.md),
[operations](docs/operations.md) and [release notes](CHANGELOG.md).

## Next milestones

1. **E2 — extraction baseline:** the first pymupdf4llm baseline over the agent-reviewed pilot is
   in [extraction-baseline-2026-11.md](docs/extraction-baseline-2026-11.md). It predates the
   move to pymupdf 2.2 in 0.18.1, which segments some pages and body text differently. The crop-OCR run and
   the third whole paper (labels in #186) are included. Equations are scored as canonical LaTeX
   (scorer version 6). Remaining are a human spot-check of the labels and quality/language
   calibration. The baseline's ranked defects (font-encoding glyphs,
   inserted spaces, dropped real hyphens) are the first E3 candidates.
2. **S1a — retrieval evidence:** owner-reviewed judgments, broader agent trials and budget/overlap
   sweeps on frozen, hashed Markdown. The harness and initial measurements already exist.
3. **Z7 — stored PDFs in place:** index the PDFs in Zotero's own storage folder, read-only, with
   per-attachment coverage reporting, so a fresh Zotero install works without moving files.
   A better ranker cannot help with papers that never reach the index. Z7 opens the
   onboarding track (O1, O2): a plain Zotero install should reach a working server in a few commands.

Chunker prototypes can proceed now on frozen Markdown. Promote production extraction/chunking
defaults only after reviewed extraction evidence and downstream held-out retrieval checks.
Prefer lower-risk work and evidence-producing tasks first; coordinate schema rebuilds where useful.
Source PDFs and Zotero remain unchanged by the default workflow. Derived changes use staged
publication; optional Zotero writes remain explicitly separated.

## Open work

Five workstreams follow pipeline order; a sixth, testing and validation, spans them. Existing
task IDs are retained, also when a row moves to another track (M5, M8); E2/S3b and E3/S3a are aliases. S4's remaining work is
S4-structure (S4-lexical is done); S4a still means context assembly. Completed foundations are in the
[archive](docs/roadmap-archive.md).

Status: **planned**, **partial**, **validation pending**, or **implemented, unreleased**.
Dependencies name remaining prerequisites; completed S1/S2/S3/M1 foundations are not blockers.

Each workstream is a standing track: a section here and a `track:` label on GitHub, and every
issue belongs to exactly one. A GitHub milestone is a finite batch of work within a track and is
closed when its issues are; open issues may wait in their track without one. Rows that are done
move to the [archive](docs/roadmap-archive.md) when their milestone closes.

### Extraction and reference quality

Ownership: PDF-to-Markdown/reference fidelity. Detailed decisions and acceptance gates are in the
[extraction-quality plan](docs/extraction-quality-plan.md); corpus acquisition and rights are in
[the corpus plan](docs/public-corpus-plan.md) and [workflow corpus](docs/workflow-test-corpus.md).

| ID | Deliverable | Status | Dependencies | Issue |
|---|---|---|---|---|
| **E1** | Internal artifact schema, strict fidelity checks and thin external benchmark adapter | Done (0.16.1): schemas, validator, scorer with defect-sensitivity tests, olmOCR-bench adapter; #166 closed. Its human review of expectations is not done (the pilot labels are agent-reviewed) and moved to E2/#115 | — | [#166](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/166) |
| **E2 / S3b** | Reviewed page/reference expectations, quality/language calibration and extraction baseline | Partial: manifest, exporter, run harness, agent-reviewed pilot labels (20 pages + 3 whole papers, the third in #186) and the [first baseline](docs/extraction-baseline-2026-11.md) with a crop-OCR run done; human spot-check and calibration pending | — | [#115](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/115) |
| **E3 / S3a** | Source-preserving cleanup and isolated extractor comparisons | Partial: initial experiments retained defaults; new transforms/comparisons planned | E1, E2; S1a for retrieval impact | [#111](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/111) |
| **E4** | Optional GROBID reference parsing and artifact-based validation | Planned | E1, reviewed reference expectations from E2 | [#83](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/83) extraction scope |
| **E5** | Full-page OCR for scanned PDFs without a text layer | Planned | E1/E2 to measure OCR quality | [#147](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/147) |
| **E6** | Convert non-PDF attachments (EPUB, HTML snapshots, PPTX) into the same Markdown and index | Planned | E1/E2 to measure conversion quality | [#174](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/174) |
| **E7** | Keep PyMuPDF off `convert`'s worker threads: the drawing-density sample opened PDFs in-process from several threads, which PyMuPDF does not support | Implemented (0.18.0): the sample runs under a lock, and a test pins which modules use PyMuPDF | — | [#242](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/242) |
| **E8** | Apply the v0.18.0 network-path guard to `source_path` values read from mapping reports and indexes written by earlier versions (conversion, audit, repair, provenance reconversion) | Planned: today the CHANGELOG asks users to rerun `dry-run` | — | [#261](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/261) |
| **E9** | Block-level provenance: page region (bounding box) and Markdown offsets per source block, kept through cleanup and invalidated when the text changes | Planned | E2 pages for the reviewed sample | [#290](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/290) |
| **E10** | On-demand image of one physical PDF page for checking tables, equations and scans that extraction missed; first deliverable of the [figure design](docs/planned-figure-extraction.md) | Planned | — | [#291](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/291) |
| **M5** | Large-library stress validation of opt-in image OCR and announcement decision | Validation pending: implementation packaged, unannounced | Reviewed stress run | [#168](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/168) |

### Chunking and retrieval

Ownership: divide, retrieve and assemble fixed extraction outputs. See the
[chunking design and experiment contract](docs/chunking-research-proposal.md),
[search evaluation](docs/search-quality.md) and [initial measurements](docs/chunking-results-2026-10.md).
Keep authoritative source spans/hashes shared across lexical and embedding views; derived prefixes,
repeated headers and assembled context retain source mappings and count toward complete token budgets.

| ID | Deliverable | Status | Dependencies | Issue |
|---|---|---|---|---|
| **S1a** | Reviewed evidence judgments, agent trials and size/boundary/overlap sweeps | Validation pending: harness and first measurements shipped. Also the evidence for making stemming the default or searching abstracts without the filter (from the archived S4-lexical) | Frozen Markdown; E1/E2 baseline before default promotion | [#107](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/107) |
| **S4-structure** | Source-block IDs, hierarchy, neighbor links, section labels and production token budgets; preserve equations/captions/table rows | Partial: pages, spans, heading paths, character chunks and section roles (front matter/body/references/appendix with confidence, `structure-v2`, 0.18.0) shipped | S1a; E1/E2 before default promotion | [#108](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/108) prerequisites |
| **S4a** | Bounded parent/neighbor/caption context and deduplicated path assembly, with per-span citations and explicit gaps | Planned: manual navigation exists | S1a, S4-structure | [#108](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/108) assembly scope |
| **S4-latency** | Bound the cost of common-term queries (every matching chunk is ranked before the per-record step) without changing results | Planned: p50 about 75 ms but p95 about 10-14 s on a real library; options in the issue | — | [#254](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/254) |
| **S8** | Linear-time chunking, index build and `ocr-images` crop-reference finding on the long-input text shapes still slower than linear; decide on a per-record time budget for the index build | Planned: slow shapes already predate 0.18.0; the `ocr-images` fix needs a cap that changes results | — | [#260](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/260) |
| **S5** | Section filtering and reference-entry search; raw bibliography search may precede parsed-entry search | Partial (0.18.0): `reference_lists` option (include/exclude/only) for agents, including raw reference-list search; default stays `include`. A reviewed draft question set (42 questions; owner review pending) shows that about a third of the top-20 passages for topic queries are other papers' bibliography entries, that `exclude` removes nearly all of them, and that "who cites X" needs `only`. It cannot show whether those entries push the right paper down, so excluding by default needs a set built for that question (rules in #107). The most common reference-list detection gaps found on a real library (lists labelled `body`/`appendix`, non-list text labelled `references`) are fixed (#246); rarer patterns remain open there. `benchmarks/retrieval.py --sections` runs the comparison. Parsed entry-level search is planned. | S4-structure section labels; E4 for parsed entries | [#246](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/246) |
| **S6** | Optional semantic paper discovery with an independently published local embedding index/tool | Planned: no production backend | Existing metadata/evaluation; S4-structure for passage extension | [#1](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/1) |
| **S6a** | Fixed-span leaf versus ancestor-context embeddings and lexical/semantic/hybrid passage ranking | Planned, conditional on passage-retrieval benefit | S1a, S4a, S6 | [#109](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/109) |
| **S6b** | Late versus independent embeddings on fixed spans/model weights, keeping assembly fixed | Planned experiment | S1a, S6a | [#110](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/110) |
| **S7** | Citation graph construction and queries; distinguish authorship, shared references and co-citation | Planned | E4; source structure for passage-linked graph evidence | [#83](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/83) graph scope |

### Setup and onboarding

Ownership: install and first-run experience for a plain Zotero install without ZotMoov, Better
BibTeX or the debug bridge. Order: Z7 (stored PDFs, the blocker), then O1, then O2.

| ID | Deliverable | Status | Dependencies | Issue |
|---|---|---|---|---|
| **O1** | Zero-plugin quick start: `init` auto-detects the Zotero data directory and writes the config (`linked_attachments` optional); one command checks, converts, indexes and registers the client with an indexed/skipped summary; README leads with a plain-Zotero quick start | Planned | Z7 | [#293](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/293) |
| **O2** | Publish releases to PyPI so install is one `uvx`/`pipx` command | Planned | Hash-pinned build dependencies ([#259](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/259)) | [#294](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/294) |

### Zotero compatibility and evidence

Ownership: tested Zotero integration and source-linked annotation evidence. Current container tests
run Zotero 8.0.4, 9.0.6 and 10.0.8; the [support matrix](docs/zotero-compatibility.md) records what is verified. Keep search normalization (Z3) distinct
from transcription repair (E3), and coordinate index rebuilds with other index-schema changes where useful.

| ID | Deliverable | Status | Dependencies | Issue |
|---|---|---|---|---|
| **Z7** | Index PDFs stored in Zotero's own storage folder in place (read-only), with per-attachment coverage reporting; personal library first, group libraries as a follow-up | Planned | — | [#289](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/289) |
| **Z6** | Read annotations embedded in the PDF file itself, not only those stored in Zotero's database | Planned (idea) | Z4 | [#228](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/228) |
| **M8** | Remove the debug-bridge runtime fallbacks and decide find-pdf's route (stage 4 of the deprecation plan) | Planned; not before Zotero 9 leaves the write window (183 days after Zotero 11 ships), which `tests/test_zotero_support_policy.py` flags | Version support rule ([zotero-compatibility.md](docs/zotero-compatibility.md#when-support-ends)) | [#231](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/231) |

Z1–Z5 are done; see the [archive](docs/roadmap-archive.md#completed-task-rows-since-the-2026-11-reorganization).

### Zotero writes and curation

Ownership: anything that changes Zotero, or publishes derived output, on the user's approval,
and the approval gates themselves. Default MCP remains read-only. Live collection/tag/note
browsing belongs to the companion Zotero MCP server. M3 ships in two batches, each a GitHub
milestone: WP1–WP3 (#234–#236: read-only state, jobs and proposals; no write reachable from
MCP), then WP4–WP6 (#237–#240: approval, apply, repair actions and end-to-end tests).

| ID | Deliverable | Status | Dependencies | Issue |
|---|---|---|---|---|
| **M3** | Opt-in curation group on the existing server: state, jobs, review/approval and guarded apply; default remains read-only | Partial: WP0 done, see the [elicitation support matrix](docs/elicitation-support.md). WP4 amended to two approval channels writing one record store: `curation approve` (primary, built first) and in-conversation forms (convenience; the desktop Code tab declines them). Neither channel proves a human decided. WP1 parts 1–2 done: `dry-run` reports missing and foreign links, and a seeding script builds a library with known defects (plain SQLite or real Zotero). Part 3 started: `dry-run` writes a broken-file report (unreadable, empty, not a PDF) and a run marker naming the machine and whether the run finished. Next: `curation_status`, `list_curation_items`, `guide('curation')`, then staleness; #34 superseded | #134 WP1–WP6; coordinate Z5 before write implementation where practical | [#134](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/134) |
| **M6** | Approval-gated writing of text highlights and comments into Zotero PDF attachments | Planned | Z5 write path; M3 approval gates | [#155](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/155) |

### Reader notes and exports

Ownership: files the reader owns that sit beside the index and never touch Zotero: their own
comments linked to source passages, and exports for other tools.

| ID | Deliverable | Status | Dependencies | Issue |
|---|---|---|---|---|
| **M4** | Reader comments in a sidecar, linked to verified source passages | Planned | Stable locators/lifecycle across S4-structure; embeddings optional | [#2](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/2), [#3](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/3) |
| **M7** | Export a citation-key-to-PDF link map for evidence-ledger-mcp | Planned | — | [#163](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/163) |

### Testing and validation

Ownership: release checks that cut across the pipeline, run by an agent client against the real
MCP server. Feature-specific validation (live Zotero tests, extraction benchmarks, the OCR stress
run) stays with its feature's track.

| ID | Deliverable | Status | Dependencies | Issue |
|---|---|---|---|---|
| **W1** | Pre-release agent workflow suite: fixed user requests, Claude Code against the real MCP server, graded from the tool trace and index | Implemented (0.18.0): harness, five scenarios, grader tests, [docs](docs/agent-workflow-suite.md), first baseline (15/15 on Sonnet) and three mutation checks, each caught in every run. v0.18.1 baseline 15/15 on Sonnet. An `--effort` option and a model and effort comparison are in [#285](https://github.com/matthiaskloft/zotero-fulltext-mcp/pull/285) (open). Follow-ups in W2–W6 | Signed-in Claude Code for runs | [#209](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/209) |
| **W2** | Stronger absent-paper check (the current one is a narrow text rule) | Planned | — | [#222](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/222) |
| **W3** | GitHub Copilot CLI driver, so the suite can run with a GitHub account only | Planned: spike first (event shape, isolation, request use) | Copilot plan | [#223](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/223) |
| **W4** | Codex CLI driver | Planned | — | [#224](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/224) |
| **W5** | Zotero-container acquisition task through the suite driver | Planned | — | [#225](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/225) |
| **W6** | Approval-gated write scenarios | Planned | M3/#134 headless approval channel; probably W5 | [#226](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/226) |
| **W7** | Upgrade check for the [release checklist](docs/release-checklist.md) (P1): one command that builds the fixture library with the previous release and reads it with the current checkout | Implemented (0.18.0): `python tools/dev_tests.py upgrade-check vPREV` | — | [#247](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/247) |
| **W8** | Hash-pin the build backend and its dependencies in the release workflow's trusted `build` job; decide how the uv, Twine and build pins are kept current | Planned; verify with a TestPyPI rehearsal | — | [#259](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/259) |

## Completed work and decision records

- [Roadmap archive](docs/roadmap-archive.md): completed S1/S2/S3/M1/M2 and Z1–Z5, retired hardening track,
  dropped migration and historical PRs. Completed #79/#80 work stays complete.
- [Changelog](CHANGELOG.md): release history and unreleased maintenance, including packaging exclusions.
- [Extraction-quality plan](docs/extraction-quality-plan.md): internal schema, benchmark/model strategy,
  reference expectations and dependency decisions; evidence-ledger adoption remains deferred.
- [Chunking proposal](docs/chunking-research-proposal.md): research, seven-project source review,
  block/tokenizer candidates, embedding identity and evaluation gates. No mandatory RAGFlow or Marker tree.
- [Status audit](docs/roadmap-review-2026-11.md): code evidence behind this reorganization.
