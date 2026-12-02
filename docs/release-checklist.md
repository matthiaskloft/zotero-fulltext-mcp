# Release review checklist

[Releasing](releasing.md) says how to cut a release, and CI checks what a machine can check: lint,
types, tests on three operating systems, the personal-data scan, version/changelog/pin
consistency and a clean wheel install. This page lists the review an agent does on top of that
while preparing the release PR. It does not repeat anything CI already enforces.

`vPREV` below is the previous release tag. Every check looks at `vPREV..HEAD`, not at the release
PR's own diff, which contains only metadata and the suite baseline.

## How the tiers work

The amount of review follows what changed, not the version number. Past patch releases have
carried new commands and index changes, and a minor release has removed an MCP tool, so the
version number says little about risk.

1. Every release gets the **base checks**.
2. List the changed files with `git diff --name-only vPREV..HEAD`. Each **add-on group** whose
   paths appear in that list applies as well.
3. The **periodic sweep** is not tied to a release.

## Base checks (every release)

| # | Check | Required output | Blocks |
|---|---|---|---|
| B1 | **Changelog is true.** List the PRs in `git log vPREV..HEAD`. | A table mapping each PR to its changelog entry or to "not user-visible". For each entry, one line confirming that the code does what the entry says. | Yes |
| B2 | **Existing gates ran.** The live Zotero test, the agent workflow suite and, if Zotero shipped a release, the compatibility matrix, as described in `AGENTS.md` "Release Convention" step 5. | The suite's `summary.md` and the live-test result. Every `regression` or `hard_fail` has an explanation. If `bibtex.py` changed, the commit that re-recorded the bridge fixtures. | Yes |
| B3 | **Upgrade notes.** Find every change that needs user action: an index rebuild, a re-registration, a removed or renamed tool, command or flag, an invalidated locator. | A list of such changes, each with the changelog line that tells the user what to do, or "none". A removal is labelled as breaking. | Yes |
| B4 | **Docs match the changed surface.** For each CLI command, MCP tool or server flag that changed, read its mentions in `README.md`, `mcp-tools.md`, `operations.md` and `troubleshooting.md`. Also check the facts that go stale on every release: the supported-versions table in `SECURITY.md`, and the Python versions in `pyproject.toml` against the ones CI runs. | A list of statements the code contradicts, with file and line, or "none". | No |
| B5 | **Cross-PR review.** Each PR was reviewed on its own, so review only the files that two or more PRs in the range changed. Use a fresh subagent that gets those files' `vPREV..HEAD` diff and no summary of the PRs. | Findings with file and line, or "none". | Only a confirmed bug |

## Add-on groups

### W: write paths

**Applies when the diff touches** `zotero_write.py`, `zotero_write_local_api.py`,
`zotero_local_api_write.py`, `link_pdf_local_api.py`, `doi_import.py`, `pre_write_checks.py`,
`pdf_fetch.py`, `bibtex.py`, `reconversion.py`, `provenance_reconvert.py`, `retry_timeout.py` or
`image_ocr.py` or `zotero_db.py` (all under `src/zotero_pdf_text/`). `cli.py` changes in most
releases, so it applies this group only when the diff adds or changes a command that writes.

| # | Check | Required output | Blocks |
|---|---|---|---|
| W1 | **Security review** of those files' diff by a fresh subagent that is given `AGENTS.md` "Data Safety Rules". | Findings with file and line, or "none". | Yes |
| W2 | **Write separation.** For each write capability that was added or changed, find where it is switched on and where the user approves it. | A table: capability, the flag or command that enables it, the approval step, and whether it writes Zotero, converted output or the index. Nothing writes by default, and the Zotero database is opened read-only. | Yes |
| W3 | **A write workflow was exercised.** The agent suite covers reads only. Run the changed write path against the isolated test profile, never a real library. | The command run and its outcome, with the dry-run output compared against what was actually written. | Yes |

### P: publication and index

**Applies when the diff touches** `artifacts.py`, `library.py`, `_library_publish.py`,
`index_repair.py`, `_atomic.py`, `lock.py`, `fts.py`, `indexer.py`, `checkpoint.py`, `pages.py`,
`sections.py`, `search_text.py` or `annotations.py`, or changes any `*_VERSION` constant.

| # | Check | Required output | Blocks |
|---|---|---|---|
| P1 | **Upgrade from the previous release.** Build the fixture library with `vPREV` installed, then open it with `HEAD`: search, read a chunk, run `library_status`. There is no command for this yet; `benchmarks/agent_suite/fixture.py` builds the library for the current checkout only. | Either the calls succeed, or the error names the command that fixes it and B3 lists that step. | Yes |
| P2 | **Schema changes are documented.** For each changed schema or version constant, check `data-dictionary.md`. | The constant, its old and new value, and the line in the data dictionary, or "none changed". | No |

### M: MCP surface

**Applies when the diff touches** `mcp_server.py` or `mcp_contract.py`, or when the suite's
`instructions_sha256` or `tools_sha256` differs from the previous baseline.

| # | Check | Required output | Blocks |
|---|---|---|---|
| M1 | **Tool reference is complete.** Compare the tools the server registers, with every opt-in flag on, against `mcp-tools.md`. | Tools missing from the doc and tools documented but not registered, or "none". | No |
| M2 | **Descriptions match behaviour.** For each tool whose description or schema changed, call it against the fixture library. | Per tool: the claim in the description and what the call returned. | No |
| M3 | **Existing registrations still start.** `install-mcp` writes server flags into client configs, so a removed or renamed flag breaks them. | The removed or renamed flags, each listed under B3, or "none". | Yes |
| M4 | **Companion boundary.** No new tool reads live Zotero collections, tags or notes. The only exception is annotations, behind `--enable-annotations`. | The new tools and the data source of each. | No |

### D: dependencies and workflows

**Applies when the diff touches** the dependency tables in `pyproject.toml`, `uv.lock`,
`.github/workflows/`, `tools/release_notes.py` or `tools/check_distribution.py`.

| # | Check | Required output | Blocks |
|---|---|---|---|
| D1 | **Known vulnerabilities.** Audit the locked versions (`uv export --format requirements-txt --no-emit-project --extra mcp --extra zotero-write`, then `pip-audit -r` on the result). Pip users do not get the lockfile, so also check that each declared lower bound excludes the vulnerable versions found. | The audit output, and any lower bound that needs raising. | A vulnerability that is reachable in this project |
| D2 | **New dependencies are justified.** | For each dependency added since `vPREV`: what it is used for and why the standard library or an existing dependency does not do it. | No |
| D3 | **Workflow permissions.** Only the upload jobs have `id-token: write`, they do not check out code, and no new job gets write permissions it does not use. | The jobs with non-default permissions and the reason for each. | No |
| D4 | **Action references.** List every `uses:` line that was added or changed. | Each action with its reference, marking any that points at a branch instead of a tag or commit. | No |

### A: architecture

**Applies when the diff** adds a module under `src/zotero_pdf_text/`, adds a CLI command or MCP
tool, or touches `config.py`.

| # | Check | Required output | Blocks |
|---|---|---|---|
| A1 | **The architecture document is still true.** Read `architecture.md` "Sources Of Truth", "Data Flow" and "Access Layers" against the code. | Statements the code contradicts, with file and line, or "none". | No |
| A2 | **One config system.** Anything new that needs a path or a setting gets it from `ProjectConfig` or an explicit CLI argument. | New code that reads configuration another way, or "none". | No |

## Periodic sweep

These look at the whole repository and find things no single release introduced, so they are not
release checks. Run the sweep before 1.0 and whenever the maintainer asks for it.

- **Slop:** comments that narrate the code, handling for cases that cannot occur, duplicated
  helpers, tests that would pass without the behaviour they name, padded prose in the docs.
- **Simplification:** dead code, flags nobody sets, deprecated paths whose removal date has
  passed.
- **Test quality:** skipped and `xfail` tests whose reason no longer holds.
- **Docs, read in full:** every page in `docs/` against the code, plus the README install path
  followed from scratch.
- **Hygiene:** `ROADMAP.md` against the open issues, and plan files in the repository root whose
  work has shipped.

Each finding becomes an issue. The sweep changes no code itself.

## Recording the result

Add a "Release review" section to the release PR with one line per check that applied: the
check, the result and the evidence. State which add-on groups applied and which did not.

- **Evidence must be safe to publish.** Use the fixture library or the test profile. If a check
  ran against a real config, use read-only commands and summarise the result. Never paste real
  paths, paper titles or config contents.
- **Fixes to docs and release metadata** go into the release PR.
- **Fixes to code** go into their own PR, which merges first. Then rerun the checks the fix
  affects, including the agent suite, because the baseline was recorded before the fix.
- **Findings that do not block** become issues and are linked from the PR.
