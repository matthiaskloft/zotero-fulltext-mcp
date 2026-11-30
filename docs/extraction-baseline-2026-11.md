# Extraction baseline: pymupdf4llm on the E2 pilot

Measured on 2026-11-30 with the run harness over every committed pilot expectation (roadmap E2,
[#115](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/115)). It is the first scored
evidence for the [extraction-quality plan](extraction-quality-plan.md). Only aggregates and block
IDs are recorded here; the observations and Markdown stay in the run directory outside the
repository, because they contain the papers' text.

**The labels were reviewed by an AI agent, not by a human** (see
[extraction-pilot-review.md](extraction-pilot-review.md#status-of-the-committed-pilot-labels-agent-review)).
Every number below inherits that limitation until the human spot-check is done.

## What was measured

| Item | Value |
|---|---|
| Extractor | `pymupdf4llm.to_markdown`, pymupdf4llm 1.28.0 / PyMuPDF 1.28.0, default options |
| Crop OCR (`--image-ocr`) | Not run: the `glm-ocr` model was not available on the measuring host |
| Scorer / observer / harness | Scorer version 5, observer version 2, harness version 1 |
| Manifest pin | `b1f658d0…5e669` (`pilot_manifest.sha256`) |
| Records | 15: 13 page-scoped records (20 stratum pages) and 2 whole papers (19 pages), 39 pages in all |
| Not covered | Whole paper `jlmr-onet-content-model` (20 pages, not yet labelled); the held-out split |

The summary's "pages scored" count is a count of records, not pages.

## Results

Pooled over all checks of all 15 records (micro average; `n` counts checks, or characters for
`text_precision`). Strict is exact characters with whitespace runs equal; tolerant additionally
applies NFKC, case folding and ignores whitespace before closing punctuation.

| Metric | n | Strict | Tolerant |
|---|---:|---:|---:|
| Text presence (body blocks found on their page) | 293 | 0.54 | 0.65 |
| Text precision (observed characters with an expected counterpart) | 96,145 | 0.48 | 0.63 |
| Text segmentation (one observed block equals the expected block) | 293 | 0.49 | 0.59 |
| Reading order | 147 | 1.00 | 1.00 |
| Reference segmentation recall | 142 | 0.81 | 0.89 |
| Reference segmentation precision | 144 | 0.80 | 0.88 |
| Reference ordinal | 115 | 1.00 | 1.00 |
| Printed DOI recovered | 9 | 0.89 | 0.89 |
| Absent DOI correctly reported absent | 106 | 1.00 | 1.00 |
| Table cells | 124 | 0.61 | 0.65 |
| Table exact (4 tables) | 4 | 0.00 | 0.00 |
| Figure present | 20 | 0.85 | 0.85 |
| Caption matched and linked | 22 | 0.14 | 0.18 |
| Equation (LaTeX, number, display) | 26 | 0.00 | 0.00 |

No record passes the strict verdict. Reading order and reference ordinals are perfect wherever the
blocks are found, so the losses are in the characters, not in the layout.

Strict failures per record (deciding checks only): `natcomm-metascape-whole` 74 of 484,
`ap-high-q-nanocavity-whole` 71/356, `crowdsourcing-survey` 27/34, `gaussian-coresets` 27/39,
`pmet-srmr-covariates` 26/63, `naca-lifting-surfaces-scan` 22/22, `plosmed-research-findings-false`
20/36, `sle-blockchain-education` 16/121, `data-sharing` 15/78, `chemsci-sers-review` 10/32,
`metapsych-lavaan-invariance` 5/10, `ecoaustral-vegetation-argentina` 4/8, `stam-iron-pnictides`
4/7, `crbiol-penicillium-domestication` 3/6, `fqs-participatory-health-research` 1/5. Extraction
took 3–13 s per PDF; `stam-iron-pnictides` (large tables) took 30–40 s.

## Why strict text presence fails

Each of the 135 body blocks that failed strict presence was aligned with the extractor's
markup-stripped output and every difference classified. A block can have several causes.

| Cause | Blocks | Sole cause | Example blocks |
|---|---:|---:|---|
| Space inserted before `, . ; : )` at a font change (superscripts, italics) | 55 | 28 | `natcomm-metascape-whole:p8-b6`, `ap-high-q-nanocavity-whole:p1-b4` |
| Real hyphen dropped where it falls at a line end (`two-dimensional` → `twodimensional`) | 23 | 10 | `ap-high-q-nanocavity-whole:p2-b2`, `natcomm-metascape-whole:p1-b7` |
| Missing, or garbled beyond recognition | 23 | 23 | 17 blocks of `naca-lifting-surfaces-scan` (scan, no text layer); `natcomm-metascape-whole:p9-b18`, `sle-blockchain-education:p10-b17` (publication-date line dropped); `stam-iron-pnictides:p6-b4`, `p6-b5` (a heading and legend on table pages, absent from the output) |
| Space inside a word (`scientifi c`, split subscripts such as `C λ`) | 21 | 8 | `plosmed-research-findings-false:p3-b2`, `gaussian-coresets:p18-b12` |
| Other spurious spaces (around sub/superscripts) | 20 | 0 | `ap-high-q-nanocavity-whole:p5-b3` |
| Font-encoding glyphs from a math font: `¼` for `=`, `ð Þ` for `( )`, `þ` for `+`, `∕` for `/` | 19 | 11 | 19 blocks of `ap-high-q-nanocavity-whole` |
| Words run together (missing spaces) | 11 | 1 | `ap-high-q-nanocavity-whole:p5-b3` |
| Private-use ligature glyphs (U+E103 for `fi`, U+E104 for `fl`, U+E09D for `ft`) | 8 | 6 | `chemsci-sers-review:p5-b11`, `p8-b4` |
| Other character differences (`Q` for `Θ`, `=` for `≠`) | 13 | 4 | `chemsci-sers-review:p8-b5`, `gaussian-coresets:p18-b9` |
| U+FFFD replacement character (`©`, `↦`, large parentheses) | 4 | 2 | `data-sharing:p1-b18`, `gaussian-coresets:p18-b11` |
| Markup the scorer does not strip (italics split across `<sup>` tags) | 8 | 2 | `gaussian-coresets:p20-b18` |

Much of the gap between strict and tolerant is the inserted spaces; the font-encoding glyphs,
private-use ligatures and dropped hyphens survive tolerant matching and would also break full-text
search for the affected words. The same causes explain the reference failures:
`crowdsourcing-survey` (13 of 14 entries) fails strict matching on a space before the comma after
an italicised venue, and two entries also on decomposed diacritics (`¨ı` for `ï`), the only ones
still failing tolerant matching; `ap-high-q-nanocavity-whole` and
`natcomm-metascape-whole` lose real hyphens; `sle-blockchain-education` loses en dashes.

Structural zeros: pymupdf4llm emits no LaTeX, so every equation check fails by construction, and
the scan pages yield no text without full-page OCR
([#147](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/147)).

## Measurement artefacts

Found by this run and fixed before the numbers above (scorer version 5): emphasis inside inline
tags (`R<sup>_m_</sup>`) and nested emphasis (`**_Penicillium_**`) were left in the observed text,
and observed reference entries were compared without their Markdown markup removed. The last fix
leaves every strict count unchanged; tolerant reference recall and precision on
`crowdsourcing-survey` rise from 1 to 12 of 14, because its italicised venues now align.

Still open, so read these metrics with care:

- **Captions** (13 of the 19 failures): the observer recognises a caption only when its label is
  emphasised or followed by `.`/`:`. Nature- and SPIE-style captions (`Fig. 1 Schematic …`) become
  paragraphs, so on `ap-high-q-nanocavity-whole` and `natcomm-metascape-whole` `caption_match`
  measures the observer, not the extractor. The other six fail on the extractor's text (for
  example dotted leaders appended to a table caption on `data-sharing`).
- **Page-scoped references:** the harness extracts only the scoped pages, so on
  `metapsych-lavaan-invariance` (page 18) the observer never sees the reference heading on an
  earlier page and reports the entries as list items. Its three reference failures are not
  extractor failures.
- `data-sharing:p1-b21` starts with a printed `*`, which the scorer strips from observed text as a
  bullet marker, a documented limit. The four blocks whose e-mail addresses were withheld are not
  scored for precision.

## What this suggests

In order of measured impact on exact text, and all to be tested as isolated changes against this
baseline (E3) before any default changes:

1. Repair known font-encoding and private-use glyph maps (`¼`→`=`, U+E103→`fi`), keeping the
   original mapping recorded, as the plan requires for selective Unicode repairs.
2. Stop inserting a space at font changes before closing punctuation and inside words.
3. Keep real hyphens at line ends; join only soft hyphens.
4. Full-page OCR for scans (#147) and an equation path (crop OCR, then a Docling comparison).
5. Make the observer recognise unpunctuated `Fig. N` captions, and extract from the first page so
   section state is known, before using caption or page-scoped reference metrics to compare
   extractors.

Remaining E2 work: the human spot-check of the agent labels, the `jlmr-onet-content-model` whole
paper, a crop-OCR run, and calibration of the quality/language heuristics against these labels.

## Reproducing

```console
uv run python tools/fetch_public_pdf_corpus.py --id <each pilot id>
uv run python tools/run_extraction_pilot.py --expectations benchmarks/extraction/expectations/pilot \
    --cache benchmarks/public_pdfs/.cache --out <directory outside the checkout>
```

Three publishers refuse scripted downloads (`pmet-srmr-covariates`, `sle-blockchain-education`,
`jlmr-onet-content-model`; save them from a browser). On 2026-11-30 the publisher's current
`pmet-srmr-covariates` file no longer matched the pinned SHA-256, so reproducing that record needs
the pinned copy; this run used it. The harness writes `run.json`, `summary.md` and the observations; the per-cause classification was
a one-off diff of each failing block against the stripped observed text and is not part of the
harness.
