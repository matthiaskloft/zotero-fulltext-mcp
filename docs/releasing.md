# Publishing releases

Release preparation stays in a reviewed PR. The `Release` workflow in
`.github/workflows/release.yml` runs automatically on a pushed `vX.Y.Z` tag.
It verifies the version, lockfile, citation, README pin and dated changelog, and refuses
commits outside `master`. Only stable three-part versions are supported.

The workflow reruns the three-OS CI and isolated real-Zotero tests against the actual
tagged commit. The jobs run in this order: `validate` → `ci`, `live-zotero` → `build` →
`verify` → `pypi` (tag push) or `testpypi` (manual run) → `github-release` (after `pypi`).
`build` only builds the wheel and sdist (with the hatchling version pinned in
`pyproject.toml`), records each file's SHA-256 as a job output and uploads `dist/`.
`verify` downloads that artifact, checks metadata with the pinned Twine, inspects the
archives for local runtime/config files, and installs the wheel with `[mcp]` into a clean
environment using ordinary pip resolution. Both console commands must run outside the
checkout and `pip check` must pass. Because these checks run in a separate job on a
downloaded copy, nothing they execute can change the files that are published. Publishing
downloads the same artifact; it does not rebuild it. `verify`, `pypi`, `testpypi` and
`github-release` each refuse to continue unless the downloaded files are exactly the files
and SHA-256 hashes `build` recorded. The `release-notes` artifact is written and hashed in
`validate`, and `github-release` checks that hash before using it. The `pypi` job also checks through the GitHub API that
the tagged commit is on `master` before uploading. Every action is pinned to a commit SHA;
Dependabot (`.github/dependabot.yml`) proposes updates weekly.

## One-time setup before the first upload

1. Create GitHub environments named `pypi` and `testpypi` under repository Settings →
   Environments. Require a reviewer for `pypi` and restrict production deployments to
   `v*` **tags**, not branches named `v*`. Allow only the `master` **branch** for `testpypi`.
   Check these settings against the list below when changing maintainers or copying this
   workflow elsewhere. The owner can approve their own
   production run, so a solo maintainer can still publish after explicitly reviewing it.
2. Sign in to [PyPI](https://pypi.org/manage/account/publishing/) and register a pending
   Trusted Publisher (or add a publisher to the existing project if you own it):
   - Project: `zotero-fulltext-mcp`
   - Owner: `matthiaskloft`
   - Repository: `zotero-fulltext-mcp`
   - Workflow filename: `release.yml`
   - Environment: `pypi`
3. Register the same publisher on [TestPyPI](https://test.pypi.org/manage/account/publishing/),
   using environment `testpypi`. PyPI and TestPyPI accounts/publisher registrations are separate.
   A pending publisher does not reserve a package name; confirm availability or ownership.
4. Once the workflow PR is merged, run `Release` manually from `master` to rehearse the
   current version on TestPyPI. This runs all checks and uploads only to TestPyPI;
   it does not create a tag or GitHub release. Do not run from a release tag.

The publisher values must match exactly. The workflow filename is `release.yml`, not its
full repository path; the account/environment registrations are separate for each index.
No PyPI credentials are needed for build/test jobs.

## Repository settings this release process relies on

A tag push runs the `release.yml` of the tagged commit, so the checks in that file protect a
release only as far as these settings, which live outside the repository, stop a tag that should
not exist. Read them with `gh api --method GET` (`repos/OWNER/REPO/rulesets`,
`repos/OWNER/REPO/environments/pypi`, `.../environments/pypi/deployment-branch-policies`):

- **Tag ruleset for `v*`** (target `tag`, include `refs/tags/v*`): rules `creation`, `update`
  and `deletion`, with only the maintainer as bypass actor. Without it anyone with write access
  can push a release tag, or move or delete one.
- **`pypi` environment**: the maintainer as required reviewer, and a deployment policy allowing
  only `v*` **tags**. The reviewer is the last human check before an upload; the tag policy keeps
  branches named `v*` out.
- **`testpypi` environment**: a deployment policy allowing only the `master` **branch**.
- **Trusted Publishers** on PyPI and TestPyPI bound to `release.yml` and the matching environment
  (see above).
- **`master` branch ruleset**: pull requests, linear history, no force pushes or deletion, and the
  required checks `test (ubuntu-latest)`, `test (windows-latest)` and `test (macos-latest)`. The
  `pypi` job's ancestor check relies on `master` only moving through reviewed pull requests.

## First-publication rehearsal

Authenticate GitHub CLI for the repository, then dispatch the merged workflow:

```console
gh workflow run release.yml --ref master -f destination=testpypi
gh run list --workflow release.yml --limit 5
```

Use `gh run watch RUN_ID` or open that run in GitHub Actions. `validate`, `ci`, `live-zotero`,
`build`, `verify` and `testpypi` must succeed. `pypi` and `github-release` are skipped for a rehearsal.
Confirm the expected version's wheel and source archive appear on TestPyPI.

To test the uploaded wheel, use a fresh virtual environment. Download the package itself
from TestPyPI without dependencies, then install that local wheel with dependencies from
normal PyPI. This avoids mixing dependency resolution between two indexes:

```console
python -m pip download --no-deps --only-binary=:all: --index-url https://test.pypi.org/simple/ --dest test-results/testpypi-wheel "zotero-fulltext-mcp==X.Y.Z"
python -m pip install "test-results/testpypi-wheel/zotero_fulltext_mcp-X.Y.Z-py3-none-any.whl[mcp]"
python -m pip check
zotero-pdf-text --help
zotero-fulltext-mcp --help
```

Replace `X.Y.Z` with the prepared package version. Run the installed commands outside the
source checkout; they should print help without requiring a Zotero config. The first rehearsal
must succeed before the production tag is pushed. Repeating an upload with different bytes
under the same version is refused: prepare a new version if an uploaded artifact needs fixing.

Trusted Publishing uses short-lived OIDC credentials. No API token belongs in repository
secrets. Only the isolated upload jobs have `id-token: write`; they do not check out code
or execute the build. Configure environment protection in GitHub Settings: declaring an
environment in YAML alone does not create reviewer rules. If your account/repository plan
does not support required reviewers, resolve the production approval policy before publishing.

## Each release

1. Prepare the changelog, `pyproject.toml` version, `uv.lock` (`uv lock`), `CITATION.cff`
   version/date and README's pinned install examples in a PR. On that branch, run the
   [agent workflow suite](agent-workflow-suite.md) (`python tools/dev_tests.py agent-suite
   --write-baseline vX.Y.Z`), paste its `summary.md` into the PR and commit the baseline. A
   regression or hard failure blocks the release until it is explained. Then work through the
   [release review checklist](release-checklist.md) and record its result in the PR.
2. Merge after review and green CI, then wait for green `master` CI.
3. Tag that merged commit and push the tag: `git tag vX.Y.Z <merged-commit>` then
   `git push origin vX.Y.Z`. A human/normal Git credential tag push triggers the workflow;
   a tag pushed using a workflow's `GITHUB_TOKEN` does not start another workflow.
4. Review the completed checks and approve the `pypi` deployment. After PyPI accepts the
   upload, the workflow creates the GitHub release from that version's changelog and attaches
   the wheel and sdist. No second workflow is triggered by the release.

In GitHub Actions, open the release run, select **Review deployments**, select `pypi`, and
approve it. All checks must have passed before this gate appears. After the run completes,
verify the version on PyPI and the GitHub release's tag, notes and attached distributions.
Test a fresh `python -m pip install "zotero-fulltext-mcp[mcp]==X.Y.Z"`, followed by
`python -m pip check` and both commands' `--help` outside the checkout. After the first
successful production publication, update README's installation guidance to make PyPI the
primary install path, while retaining tagged Git installation for users who need it.

TestPyPI is an optional rehearsal, not a dependency of every production release. Version
uploads cannot be replaced on either index; use a new version for changed artifacts. If PyPI
has accepted an upload but GitHub release creation fails, rerun only the failed GitHub release
job, or create it manually using the same tag, artifacts and notes. Do not re-upload a changed
build under the same version or move a published tag. Existing GitHub releases are preserved.

## Failure recovery

| Failure | Action |
| --- | --- |
| `validate` rejects the tag or metadata | Fix the release PR and prepare a correctly matching new tag; do not move a published tag. Manual rehearsals must use `master`. |
| CI, live Zotero, metadata or wheel-install checks fail | Inspect that job's logs. Fix and review the cause before publishing; upload jobs remain blocked. |
| A hash check fails (`verify`, `pypi`, `testpypi` or `github-release`) | A downloaded artifact (`release-distributions`, or `release-notes` in `github-release`) differs from what `build` or `validate` recorded. Do not rerun only the failed job and do not upload by hand. Investigate the run (which file, which hash) and treat it as possible tampering. Before PyPI accepted anything, rerun the whole workflow from the same tag once the cause is understood. If `pypi` already succeeded, do not rerun it: create the GitHub release manually from the files PyPI published and the dated changelog entry. |
| `pypi` reports that the tagged commit is not on `master` | The tag points outside `master`, although `validate` passed. Do not approve or rerun; investigate how the tag and workflow were changed. |
| Production waits for approval | Approve the `pypi` environment deployment after reviewing the checks. A queued approval is not a failed upload. |
| Trusted Publishing authentication fails | Check the index account's publisher owner, repository, `release.yml` filename and environment. Verify that the project name is available or belongs to that account. Fix the registration, then rerun the failed upload job if no files were accepted. |
| Index rejects an existing version/file | Check which files were accepted before retrying. Do not enable blanket skip-existing behavior to conceal differing artifacts; resolve partial uploads or use a new version. |
| PyPI succeeds but GitHub release creation fails | If the failure was a hash check, follow the hash-check row instead. Otherwise use `gh run rerun RUN_ID --failed` to retry failed jobs only. The successful PyPI job must not be rerun. Alternatively create the GitHub release manually with the same tag, notes and published artifacts. |
| A GitHub release draft already exists | The workflow fails rather than treating the draft as a completed release. Inspect the draft's tag, notes and assets; finish uploading the checked distributions and publish it manually. An interrupted asset upload may have left only some files attached. Do not repeat the successful PyPI upload. |

Build artifacts are named `release-distributions` (from `build`) and `release-notes` (from
`validate`) on the workflow run.
Real-Zotero diagnostics are in `live-zotero-results-<zotero version>`, one per tested release. Keep these available when investigating
failures. Do not merge unrelated fixes or replace artifacts while an existing release run is
waiting for approval; cancel that run and prepare another reviewed version if the release changes.

Until the first PyPI upload succeeds, use README's tagged Git install. After publication,
users can install `python -m pip install "zotero-fulltext-mcp[mcp]==X.Y.Z"`. Pip does not
use `uv.lock`; the `mcp` extra declares `PyJWT>=2.14.0` to enforce that minimum for pip users.

References: [PyPA publishing guide](https://packaging.python.org/en/latest/guides/publishing-package-distribution-releases-using-github-actions-ci-cd-workflows/),
[PyPI Trusted Publishing](https://docs.pypi.org/trusted-publishers/),
[GitHub workflow triggers](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/trigger-a-workflow).
