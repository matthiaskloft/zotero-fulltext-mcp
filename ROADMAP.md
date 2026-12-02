# Development Roadmap

What to work on next, and why. Reviewed against local code on **2026-12-02**;
latest published release: **0.17.0** (2026-11-24); Zotero track work and section roles since then are unreleased. Status describes implementation, not live GitHub issue/alert state.

## Current capability

Read-only Zotero PDFs → Markdown → immutable SQLite FTS5 generations → MCP/CLI search.
Implemented: metadata filters, prefix, proximity and opt-in stemmed search, DOI/ISBN lookup (0.17.0),
section roles with an opt-in reference-list filter (unreleased),
opt-in read-only Zotero annotations and Zotero writes through the local API (unreleased),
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

Chunker prototypes can proceed now on frozen Markdown. Promote production extraction/chunking
defaults only after reviewed extraction evidence and downstream held-out retrieval checks.
Prefer lower-risk work and evidence-producing tasks first; coordinate schema rebuilds where useful.
Source PDFs and Zotero remain unchanged by the default workflow. Derived changes use staged
publication; optional Zotero writes remain explicitly separated.

## Open work

Five workstreams follow pipeline order; a sixth, testing and validation, spans them. Existing
task IDs are retained, also when a row moves to another track (M5, M8); E2/S3b and E3/S3a are aliases. S4's remaining work is split into
S4-structure and S4-lexical; S4a still means context assembly. Completed foundations are in the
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
| **E1** | Internal artifact schema, strict fidelity checks and thin external benchmark adapter | Implemented (0.16.1): schemas, validator, scorer with defect-sensitivity tests, olmOCR-bench adapter; #166's human-review acceptance is met through E2 | — | [#166](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/166) |
| **E2 / S3b** | Reviewed page/reference expectations, quality/language calibration and extraction baseline | Partial: manifest, exporter, run harness, agent-reviewed pilot labels (20 pages + 3 whole papers, the third in #186) and the [first baseline](docs/extraction-baseline-2026-11.md) with a crop-OCR run done; human spot-check and calibration pending | — | [#115](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/115) |
| **E3 / S3a** | Source-preserving cleanup and isolated extractor comparisons | Partial: initial experiments retained defaults; new transforms/comparisons planned | E1, E2; S1a for retrieval impact | [#111](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/111) |
| **E4** | Optional GROBID reference parsing and artifact-based validation | Planned | E1, reviewed reference expectations from E2 | [#83](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/83) extraction scope |
| **E5** | Full-page OCR for scanned PDFs without a text layer | Planned | E1/E2 to measure OCR quality | [#147](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/147) |
| **E6** | Convert non-PDF attachments (EPUB, HTML snapshots, PPTX) into the same Markdown and index | Planned | E1/E2 to measure conversion quality | [#174](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/174) |
| **E7** | Keep PyMuPDF off `convert`'s worker threads: the drawing-density sample still opens PDFs in-process from several threads, which PyMuPDF does not support | Planned (bug) | — | [#242](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/242) |
| **M5** | Large-library stress validation of opt-in image OCR and announcement decision | Validation pending: implementation packaged, unannounced | Reviewed stress run | [#168](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/168) |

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
| **S4-lexical** | Abstract/tag FTS columns, stemming and prefix/proximity search | Partial: opt-in `*` prefix terms, `near` mode, opt-in Porter stemming via an external-content table and DOI/ISBN lookup (0.17.0, #77 C–E); opt-in `abstract` and `tags` filters over record-level FTS tables (unreleased, #77 F). Making stemming the default, or searching abstracts without the filter, needs S1a evidence | S1a for default changes and new columns; independent of hierarchy where possible | [#77](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/77) C–F |
| **S4a** | Bounded parent/neighbor/caption context and deduplicated path assembly, with per-span citations and explicit gaps | Planned: manual navigation exists | S1a, S4-structure | [#108](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/108) assembly scope |
| **S5** | Section filtering and reference-entry search; raw bibliography search may precede parsed-entry search | Partial (unreleased): `reference_lists` option (include/exclude/only) for agents, including raw reference-list search; default stays `include`. A reviewed draft question set (42 questions; owner review pending) shows that about a third of the top-20 passages for topic queries are other papers' bibliography entries, that `exclude` removes nearly all of them, and that "who cites X" needs `only`. It cannot show whether those entries push the right paper down, so excluding by default needs a set built for that question (rules in #107). Reference-list detection gaps (lists labelled `body`/`appendix`, prose labelled `references`) are open in #246. `benchmarks/retrieval.py --sections` runs the comparison. Parsed entry-level search is planned. | S4-structure section labels; E4 for parsed entries | [#77](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/77) H; [#81](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/81) (done); [#246](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/246) |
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
| **W1** | Pre-release agent workflow suite: fixed user requests, Claude Code against the real MCP server, graded from the tool trace and index | Implemented, unreleased: harness, five scenarios, grader tests, [docs](docs/agent-workflow-suite.md), first baseline (15/15 on Sonnet) and three mutation checks, each caught in every run. Follow-ups in W2–W6 | Signed-in Claude Code for runs | [#209](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/209) |
| **W2** | Stronger absent-paper check (the current one is a narrow text rule) | Planned | — | [#222](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/222) |
| **W3** | GitHub Copilot CLI driver, so the suite can run with a GitHub account only | Planned: spike first (event shape, isolation, request use) | Copilot plan | [#223](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/223) |
| **W4** | Codex CLI driver | Planned | — | [#224](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/224) |
| **W5** | Zotero-container acquisition task through the suite driver | Planned | — | [#225](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/225) |
| **W6** | Approval-gated write scenarios | Planned | M3/#134 headless approval channel; probably W5 | [#226](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/226) |
| **W7** | Upgrade check for the [release checklist](docs/release-checklist.md) (P1): one command that builds the fixture library with the previous release and reads it with the current checkout | Implemented, unreleased: `python tools/dev_tests.py upgrade-check vPREV` | — | [#247](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/247) |

## Completed work and decision records

- [Roadmap archive](docs/roadmap-archive.md): completed S1/S2/S3/M1/M2 and Z1–Z5, retired hardening track,
  dropped migration and historical PRs. Completed #79/#80 work stays complete.
- [Changelog](CHANGELOG.md): release history and unreleased maintenance, including packaging exclusions.
- [Extraction-quality plan](docs/extraction-quality-plan.md): internal schema, benchmark/model strategy,
  reference expectations and dependency decisions; evidence-ledger adoption remains deferred.
- [Chunking proposal](docs/chunking-research-proposal.md): research, seven-project source review,
  block/tokenizer candidates, embedding identity and evaluation gates. No mandatory RAGFlow or Marker tree.
- [Status audit](docs/roadmap-review-2026-11.md): code evidence behind this reorganization.
