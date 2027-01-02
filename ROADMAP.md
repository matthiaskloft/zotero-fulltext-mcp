# Development Roadmap

What to work on next, and why. Each open issue with a `track:` label is listed in its track, in
the order it should be done, with the reason. State, progress and details live in the issue;
closed issues move to the [archive](docs/roadmap-archive.md) by month. The
[roadmap check](https://github.com/matthiaskloft/factory-tools/tree/main/actions/roadmap) keeps
this in line with GitHub. Latest release: **0.18.1** (2026-12-04).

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
   onboarding track (O1, O3): a plain Zotero install should reach a working server in a few commands.

Chunker prototypes can proceed now on frozen Markdown. Promote production extraction/chunking
defaults only after reviewed extraction evidence and downstream held-out retrieval checks.
Prefer lower-risk work and evidence-producing tasks first; coordinate schema rebuilds where useful.
Source PDFs and Zotero remain unchanged by the default workflow. Derived changes use staged
publication; optional Zotero writes remain explicitly separated.

## Tracks

Tracks follow pipeline order; testing and validation spans them. Task IDs (E2, S1a, Z7 …) are
kept as names in the reasons. GitHub milestones are finite batches within a track. Completed
foundations, release summaries and older task rows are in the [archive](docs/roadmap-archive.md).

## Extraction and reference quality `track:extraction`

PDF-to-Markdown and reference fidelity. Decisions and acceptance gates are in the
[extraction-quality plan](docs/extraction-quality-plan.md); corpus acquisition and rights in
[the corpus plan](docs/public-corpus-plan.md) and [workflow corpus](docs/workflow-test-corpus.md).

- #115 E2: human spot-check of the pilot labels and quality/language calibration finish the
  baseline every extraction change is measured against.
- #261 E8: closes the remaining network-path gap for indexes written before 0.18.0.
- #111 E3: source-preserving cleanup of the baseline's ranked defects (font-encoding glyphs,
  inserted spaces, dropped hyphens); needs E2, and S1a for retrieval impact.
- #281 Image OCR crops classified by the extractor's layout boxes.
- #168 M5: stress run on a large library decides whether image OCR is announced.
- #291 E10: on-demand page image for checking tables, equations and scans extraction missed.
- #290 E9: block-level provenance (page region and Markdown offsets per block); needs E2 pages.
- #83 E4: optional GROBID reference parsing and validation; needs reviewed reference expectations
  from E2.
- #147 E5: full-page OCR for scanned PDFs; needs E1/E2 to measure OCR quality.
- #174 E6: EPUB, HTML snapshot and PPTX attachments into the same index.

## Chunking and retrieval `track:retrieval`

Divide, retrieve and assemble fixed extraction outputs. See the
[chunking design](docs/chunking-research-proposal.md), [search evaluation](docs/search-quality.md)
and [initial measurements](docs/chunking-results-2026-10.md). Source spans and hashes are shared
across lexical and embedding views; derived context keeps its source mappings and counts toward
token budgets.

- #287 Tell agents not to quote from cut-off snippets: small, and prevents wrong citations now.
- #107 S1a: reviewed judgments, agent trials and size/overlap sweeps are the evidence every
  default change below needs.
- #254 S4-latency: p95 of 10-14 s for common-term queries on a real library.
- #260 S8: index build and `ocr-images` still slower than linear on some long inputs.
- #246 S5: reference-entry search and the rarer reference-list detection gaps; excluding
  bibliographies by default needs a question set built for it.
- #299 S7: in-library citation graph; needs E4 (#83) or S9 (#302).
- #302 S9: opt-in reference lists from OpenAlex/Crossref as a graph source; a 20-DOI trial found
  lists for 15 papers (journal articles well covered, books mostly not).
- #108 S4-structure and S4a: source-block hierarchy and production token budgets, then bounded
  context assembly with per-span citations; needs S1a.
- #1 S6: optional local semantic paper discovery.
- #109 S6a: leaf versus ancestor-context embeddings and hybrid ranking; needs S1a, S4a, S6.
- #110 S6b: late versus independent embeddings; needs S6a.

## Setup and onboarding `track:onboarding`

Install and first run for a plain Zotero install without ZotMoov, Better BibTeX or the debug
bridge. Z7 (#289, Zotero track) comes first: papers that never reach the index cannot be found.

- #293 O1: `init` detects the Zotero data directory and one command checks, converts, indexes and
  registers the client; needs Z7.
- #310 O3: citation keys and BibTeX export without Better BibTeX, through Zotero's local API
  export; key lookup and export find nothing on a plain install today.
- #328 `bibtex-export` by Zotero item key: the command-line side of O3, split from it; needs #310.

## Zotero compatibility and evidence `track:zotero`

Tested Zotero integration and source-linked annotation evidence. The
[support matrix](docs/zotero-compatibility.md) records what is verified. Search normalization
stays distinct from transcription repair (E3).

- #289 Z7: index PDFs in Zotero's own storage folder, read-only, with coverage reporting; unblocks
  onboarding.
- #311 Z8: stored PDFs in group libraries, where linked files are not supported; needs Z7.
- #319 Check support for Zotero 11.0: a new major, so it starts the grace period for the majors it
  pushes out of the read and write windows.
- #318 Check support for Zotero 10.0.11.
- #298 Check support for Zotero 10.0.10.
- #228 Z6: annotations embedded in the PDF file itself; idea.
- #231 M8: remove the debug-bridge fallbacks; not before Zotero 9 leaves the write window, which
  `tests/test_zotero_support_policy.py` flags.

## Zotero writes and curation `track:writes`

Anything that changes Zotero or publishes derived output on the user's approval, and the approval
gates themselves. The default MCP server stays read-only. M3 ships as two milestones: WP1-WP3
(read-only state, jobs, proposals; no write reachable from MCP), then WP4-WP6.

- #315 A `trash_item` row that names an attachment and its parent trashes the parent; small, and
  prevents trashing the wrong item.
- #313 Check that an attached PDF is the paper; small, independent of M3, and prevents reading the
  wrong file.
- #134 M3 umbrella: opt-in curation with review, approval and guarded apply.
- #234 WP1: read-only curation state; `dry-run` reports are done, `curation_status` and
  `list_curation_items` are next.
- #235 WP2: job runner.
- #236 WP3: review queues, proposals only.
- #237 WP4: approval (CLI first, in-conversation forms second) and apply.
- #238 WP5: Zotero-side repair actions.
- #239 WP6a: seeded container agent test.
- #240 WP6b: live chained-action test.
- #314 Web page and software items through the existing plan and approval steps; no M3 prerequisite.
- #155 M6: approval-gated highlights and comments into PDF attachments; needs M3 gates.

## Reader notes and exports `track:reader`

Files the reader owns beside the index that never touch Zotero.

- #163 M7: citation-key-to-PDF link map for evidence-ledger-mcp; no prerequisites.
- #2 M4: reader comments in a sidecar linked to verified passages; needs stable locators.
- #3 Research-memory umbrella: semantic discovery and linked comments.

## Testing and validation `track:testing`

Release checks across the pipeline, run by an agent client against the real MCP server.
Feature-specific validation stays with its feature's track.

- #259 W8: hash-pin the release build's dependencies; PyPI is now the README's main install path.
- #209 W1 follow-ups umbrella for W2-W6.
- #222 W2: stronger absent-paper check.
- #224 W4: Codex CLI driver.
- #223 W3: GitHub Copilot CLI driver; spike first.
- #225 W5: Zotero-container acquisition task.
- #226 W6: approval-gated write scenarios; needs the M3 approval channel.

## Completed work and decision records

- [Roadmap archive](docs/roadmap-archive.md): closed issues by month, and the earlier task rows
  and release summaries.
- [Changelog](CHANGELOG.md): release history.
- [Extraction-quality plan](docs/extraction-quality-plan.md) and
  [chunking proposal](docs/chunking-research-proposal.md): design decisions.
- [Status audit](docs/roadmap-review-2026-11.md): evidence behind the 2026-11 reorganization.
