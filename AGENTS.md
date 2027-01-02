# AGENTS.md

Guidance for agents working in this repository.

## Project Shape

This is a standalone, publishable project: a read-only-by-default pipeline that converts a
Zotero library's linked PDF attachments to Markdown, builds a sidecar full-text search index,
and exposes it through an MCP server (`zotero-fulltext-mcp`) plus a CLI (`zotero-pdf-text`).

- Source package: `src/zotero_pdf_text`.
- Tests: `tests`.
- Docs: `docs` (architecture, data dictionary, ingestion, operations, troubleshooting,
  library cleanup, debug-bridge setup, live Zotero test, planned figure extraction).
- What to work on next and why: `ROADMAP.md`. Each open issue with a `track:<name>` label is
  listed in its track's section, in order, with a one-line reason; no status is copied there. The
  `Roadmap` workflow checks it with the factory-tools roadmap action; running that check with
  `--fix` from a factory-tools checkout moves closed issues to `docs/roadmap-archive.md` and adds
  missing ones. Order and new tracks are the maintainer's call.
- User-facing install/setup instructions: `README.md`.

**This repository never contains anyone's actual Zotero data.** A researcher's converted
Markdown, FTS index, linked PDFs, and Zotero SQLite database all live in a separate location of
their own choosing, referenced only through a config file. `config.example.json` is the only
config file that belongs in this repo; real configs (`config.json`, `config.<hostname>.json`)
are gitignored and must never be committed.

## Configuration Contract

Do not invent a new config system — reuse what exists in `src/zotero_pdf_text/config.py`:

- `ProjectConfig` (frozen dataclass): `zotero_root`, `zotero_data_directory`,
  `linked_attachments`, `output_root`, plus tuning fields.
- `resolve_config_path()` resolution order: `ZOTERO_PDF_TEXT_CONFIG` env var →
  `config.<hostname>.json` (via `platform.node()`) next to cwd → `config.json`.
- `validate_config()` checks that all referenced paths exist on disk.

Because this repo's code and a researcher's config/data are expected to live in different
locations (the code is a git clone, the data is wherever they keep their Zotero workspace), do
not assume the config file lives next to the source tree. Prefer explicit `--config`/`--db` CLI
arguments or the `ZOTERO_PDF_TEXT_CONFIG` env var over cwd-relative assumptions. The
`install-mcp` CLI command (`cli.py:_install_mcp`) already generates MCP client registrations with
both `--db` and `--config` baked in explicitly for exactly this reason — follow that pattern in
any new code path that launches the server or CLI programmatically.

## Data Safety Rules

Any path resolved from a config file (`zotero_data_directory`, `linked_attachments`,
`output_root`, and the derived `zotero_sqlite`) is someone else's live data, not a fixture in
this repo. Treat it accordingly:

- Never move, delete, rename, or bulk-rewrite files under these paths unless a task explicitly
  asks for that operation.
- Keep Zotero database access read-only. Opt-in timeout retries and local image OCR write only
  derived conversion output and the sidecar index, never Zotero or source PDFs. Keep write
  capabilities explicitly separated, documented and user-approved. Marker whole-paper
  reconversion has been removed; do not reintroduce its optional ML dependency tree.
- Never hardcode a real absolute path (a personal home directory, a specific hostname, a real
  library size or paper count) into source, docstrings, or the MCP server's `instructions`
  string — those are read by everyone who installs this project, not just the original author.
  Prefer resolving such facts at runtime (e.g. via `coverage_report()`) or describing them
  qualitatively. This rule is enforced by `tests/test_no_personal_data.py`, which scans every
  tracked file except known binary formats (`BINARY_SUFFIXES`) for real home directories, real email
  addresses, institutional identifiers and credential shapes, and fails on a text file it cannot
  decode. Placeholders must stay obviously fake: the guard allows a short list of names
  (`you`, `jsmith`, `someone`, ...) and rejects everything else in that position, so introducing a
  new placeholder means adding it to `PLACEHOLDER_NAMES` rather than picking a realistic-looking
  name. Enable the matching pre-commit hook once per clone with
  `git config core.hooksPath .githooks` -- CI runs the same scan, but only after a push, and a push
  is what makes the content public. The hook also refuses a commit whose author or committer address
  is outside `users.noreply.github.com`, `noreply.github.com` or `example.com` (plus a few exact
  service addresses listed in `tools/check_commit_metadata.py`); identity headers are
  as public and as permanent as file contents, and a content-only history rewrite does not touch
  them. A `commit-msg` hook checks commit messages, and CI checks the identities and messages of
  every pull-request commit, with the same patterns (`tools/check_commit_metadata.py`). Without
  Python and pytest the hooks refuse the commit rather than skip the check.

## Development Commands

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

Set the environment up with `uv sync --extra mcp --extra test --locked`, the same command CI runs.
Prefer it over `pip install -e`, which ignores `uv.lock` and resolves newer versions -- that has
produced local-only failures that look like regressions and are not.

If uv is unavailable, use Python 3.11+ and install dependencies from
`pyproject.toml` (`pip install -e .[mcp,test]` for MCP support plus pytest, add
`[zotero-write]` as needed).

The reproducible install path is `uv sync --extra mcp --extra test --locked` followed by
`uv run pytest -q` — this resolves the exact dependency versions pinned in `uv.lock`, the same
versions CI tests against on Windows, macOS, and Linux. Run `uv lock` to regenerate `uv.lock`
after changing `pyproject.toml` dependencies; commit the updated lockfile in the same change.

## Factory specs

`specs/` holds the task specs the software factory (`matthiaskloft/software-factory`) wrote and the
maintainer approved, one folder per issue (`specs/<issue>-<slug>/task.json`). An approved spec is
never edited or deleted: a changed requirement is a new spec that names the one it supersedes. Read
a spec as the agreed scope of its pull request.

## Release Convention

1. Update `CHANGELOG.md`: move relevant `[Unreleased]` entries under a new `## [X.Y.Z] - YYYY-MM-DD`
   heading, and add the corresponding link reference at the bottom of the file.
2. Bump `version` in `pyproject.toml` and `CITATION.cff` to match, and update the citation date.
3. Update the pinned install tag in `README.md` (the `git+https://…@vX.Y.Z` lines). README's
   primary install path is PyPI; the Git install is the fallback, pinned to the released tag
   rather than `HEAD`, so that pin is part of the release artifact — leaving it stale points
   everyone who uses the fallback at the previous version.
4. Run `uv lock` if dependencies changed since the last release; commit the updated `uv.lock`.
5. Run the live Zotero test against the test profile (`pytest -m live_zotero`, see
   `docs/live-zotero-test.md`). If the Zotero bridge code in `bibtex.py` changed since the last
   release, run it with `ZOTERO_LIVE_RECORD=1` and commit the re-recorded, reviewed fixtures.
   If Zotero has shipped a release since the last one, follow "When Zotero ships a new release"
   in `docs/zotero-compatibility.md` and update its matrix. Check `ZOTERO_MAJORS`: a major marked
   `deprecated` whose date in the table under "When support ends" is on or before this release's
   date, and that was announced in an earlier release, is removed in this one (with the
   maintainer's approval); the support-policy test compares release dates and fails on the
   release commit (the one adding the new dated version heading) until it is. The test also fails on the day a grace period ends for a major still marked
   `supported`: announce the deprecation then.
   Then run the agent workflow suite (`python tools/dev_tests.py agent-suite --write-baseline
   vX.Y.Z`, see `docs/agent-workflow-suite.md`), paste its `summary.md` into the release PR and
   commit the new baseline. A regression or hard failure blocks the release until explained.
   Then work through `docs/release-checklist.md`: the base checks apply to every release, the
   add-on groups apply when the diff since the previous tag touches their paths. Record the
   result in the release PR.
6. Once merged to `master` and CI is green, tag the merged release commit and push the tag:
   `git tag vX.Y.Z <merged-commit>` then `git push origin vX.Y.Z`. The release workflow reruns
   CI/live tests, validates the built distributions, and waits for the `pypi` environment approval
   before publishing to PyPI and creating the GitHub release. Set up the Trusted Publishers and
   rehearse on TestPyPI first; see `docs/releasing.md`.
7. Anyone not actively developing this project should install a release from PyPI, or, for a Git
   install, a pinned tag rather than `HEAD` — see README's install section for the exact commands.

## Zotero Version Support

Which Zotero majors are supported for reading and writing is decided by the rule in
`docs/zotero-compatibility.md` ("When support ends") and recorded only in `ZOTERO_MAJORS` in
`src/zotero_pdf_text/zotero_version.py`. Read both before adding, changing or removing any
version-specific code path, test, CI matrix entry or debug-bridge fallback. Never drop or extend
support on your own: propose the table change and get the maintainer's approval.
`tests/test_zotero_support_policy.py` fails when the table and the rule disagree, including on
the day a grace period runs out; fix that by announcing the deprecation, never by editing the
test, the dates or the window and grace constants (`READ_WINDOW`, `WRITE_WINDOW`,
`GRACE_DAYS`).

## Implementation Guidelines

- Keep paths `pathlib.Path`-based and cross-platform where practical. Zotero executable
  detection (`runtime.py`) and process-name checks are Windows-verified; macOS/Linux defaults
  are best-effort and documented as such — don't silently assume Windows elsewhere.
- Preserve manifest, report, and index schemas when changing conversion behavior.
- For long-running conversion commands, support resume behavior and avoid rerunning completed
  PDFs unnecessarily.
- For new CLI commands or MCP tools, update `README.md` (the user-facing entry point for anyone
  installing this project fresh).
- Keep unverified filename-based matches clearly separated from verified Zotero
  attachment-path matches when touching matching logic.

## Companion MCP Server

This project's MCP server (`zotero-fulltext-mcp`) is deliberately scoped to offline full-text
search over the sidecar index — it does not talk to Zotero's live API for collections, tags, or
notes. Do not add that functionality here; it duplicates the maintained official Zotero MCP
server, which is the intended companion for live-metadata access. See `README.md` for how the
two are meant to be paired.

One exception, sanctioned by ROADMAP Z4: PDF annotations (highlights, underlines, annotation
notes) are offered as evidence tied to the converted text. They are copied from a snapshot of
`zotero.sqlite` into a store beside the index by an explicit CLI command, and served only when
the server runs with `--enable-annotations`. This does not open the door to child notes,
collections, or any live Zotero read from the server.

## Synthetic OCR Validation Corpus

Most tests write `b"%PDF"` and mock the extractor subprocess. `tests/fixtures/ocr_corpus/` is the
exception: a LaTeX-generated document that runs the *real* conversion path, so image-OCR
classification can be scored against known ground truth without shipping anyone's library.

- `corpus.tex` — equation varieties (numbered, unnumbered, aligned, matrix, cases, symbol-heavy,
  text-in-equation, norm, product, nested radical), a captioned figure, deliberately adversarial
  negatives, and cross-reference traps (equations preceded by "Table N …" / "Figure N …" prose
  that must not be mistaken for captions). Each element is preceded by a `CORPUSMARK-*` token
  (single `[A-Z]+` segment, no internal hyphen) that lands in the text layer, which is how an
  observed crop is tied back to the element that produced it — never by crop ordering or filename.
  Elements that produce no crop (inline math, a plain tabular, a thin rule) are asserted `no_crop`.
- `corpus.pdf` — committed, because CI has no LaTeX toolchain. Regenerate with
  `python tools/build_ocr_corpus.py`; `--report` re-runs the observation without recompiling.
- `expected.json` — ground truth, **recorded from an observed run and reviewed, not written
  blind**. Whether a construct becomes a crop is a property of the extractor: LaTeX tabular
  content stays text and produces none, while a decorative separator band produces one shaped
  exactly like a display equation.

If a change makes the corpus geometrically tidy, a test fails on purpose. The corpus must keep
containing content that geometry misclassifies in both directions — decoration inside the equation
aspect band, and a real equation outside every band — because that is the evidence that
classification needs more than crop dimensions.

pymupdf4llm converts every `tabular` to Markdown text, so a table *crop* cannot be produced
synthetically; the corpus documents that as `no_crop`, and the table-classification path is
covered by direct `CropRef` unit tests in `tests/test_image_ocr.py` using geometry observed in a
real library (a blocky crop under a "Table N" caption is a table; a thin equation strip beside a
"Table N …" cross-reference is not).

## Verification

For source changes, run the focused pytest suite first. If changes touch CLI or MCP-tool
behavior, exercise the relevant command against a real (local, non-committed) config and inspect
actual output rather than assuming success from a clean exit code.
