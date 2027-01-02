# Developer test setup

Use a checkout containing the test infrastructure on every developer machine. Nothing is
copied from another researcher's Zotero installation: synthetic fixtures and reviewed corpus
metadata live in Git; profiles, tokens, indexes and downloaded PDFs are created locally.
No Zotero account, host Zotero, personal config or MCP client registration is required.

## Prerequisites

Install Git, Python 3.11 or later, [uv](https://docs.astral.sh/uv/getting-started/installation/),
[Node.js](https://nodejs.org/en/download), and Docker with a running Linux container engine.
Use uv 0.11.28 to match CI and the image. Node runs the offline bridge-script tests; the helper
requires it so these tests do not silently skip. Docker is needed only for live Zotero tests.
On Windows, use [Docker Desktop's Linux engine](https://docs.docker.com/desktop/setup/install/windows-install/).
On macOS use Docker Desktop; on Linux use Docker Engine or Desktop.

The image is Linux AMD64. Apple Silicon and other ARM machines require Docker's AMD64
emulation; the helper explicitly selects that platform. ARM performance and execution have
not been verified here. Internet is required for initial dependency/image downloads, public
PDF downloads and the agent acquisition workflow. The synthetic container tests run offline.

## Why Docker and not Podman

Podman was tried on 2027-01-02 and not adopted: it was not faster, and the live tests do not run
under it unchanged. Repeat the comparison only if the reason to switch is something other than
speed, or if the setup below has changed a lot.

Setup: one Windows 11 machine, commit `fbc8b38`, Zotero 9.0.6 image, Docker Desktop (engine
29.10.1) against Podman 5.8.11 (rootless, `crun`). Both ran in WSL2 with the same 16 CPUs and
16.7 GB of memory, one engine at a time.

| Measurement | Docker | Podman |
|---|---|---|
| Cold build (`--no-cache`, base image already pulled), one run | 128.5 s | 143.8 s |
| Rebuild with nothing changed | 1.6 and 2.2 s | 15.5, 16.2 and 23.9 s |
| Start and remove an empty container, six runs | 0.6 to 1.7 s | 3.6 to 5.6 s |
| Live tests, first valid run | 97 s | 115.2 s |
| Live tests, second valid run | 71.5 s | 79.6 s |

The rebuild and start-up gaps are clear. The cold build includes downloads and was timed once, and
the live tests have two valid runs per engine, so treat those gaps as rough. Linux and macOS were
not measured.

What breaks under Podman:

- **The live tests all skip, and the run still exits 0.** `isolated_container()` in
  `tests/conftest.py` requires `/.dockerenv`, which Podman does not create; the same check is in
  `tools/seed_curation_library.py`. The live-test timings above used a throwaway image layer that
  added the empty file. With it, both engines gave 29 passed and 28 skipped. Check the passed
  count, not just the exit status, when trying another engine.
- **The helper refuses to start.** `docker()` in `tools/dev_tests.py` reads `{{.OSType}}` from
  `docker info`; `podman info` has no such field and exits 125. `{{.Host.OS}}` is its equivalent.

The image itself builds and starts under Podman without changes. `podman compose` was not tested.

## Fresh checkout

```console
git clone https://github.com/matthiaskloft/zotero-fulltext-mcp.git
cd zotero-fulltext-mcp
python tools/dev_tests.py doctor
python tools/dev_tests.py setup
python tools/dev_tests.py host
python tools/dev_tests.py live
```

On macOS/Linux, use `python3` if `python` is unavailable. On Windows, `py -3` is another
option. `doctor` reports missing executables and an unavailable or non-Linux Docker engine;
it does not install software. `setup` installs Python 3.11 through uv and syncs the local
`.venv` from `uv.lock`, with the MCP and test extras. It does not change the lockfile.
The managed Python runtime and uv cache stay in the ignored `test-results/tool-runtime`
folder; setup does not register Python globally or add executable links to a user bin directory.
Use a fresh clone if an existing `.venv` contains unrelated work.

`host` runs all tests that do not require Zotero outside Docker, with temporary test configs
and no inherited Zotero settings. `live` builds the pinned image, starts a fresh disposable
container with no host data mounts or published ports, runs the real Zotero tests with
`--network none`, saves its JUnit XML and startup log, then removes that container.
Host XML is at `test-results/host.xml`; live diagnostics have a unique subdirectory there.
These files are gitignored. Exit status is nonzero on failed setup or tests; XML can be read
by CI test viewers. There is no HTML report.

The helper works from any working directory when invoked with its absolute path: it resolves
the checkout from its own location and uses argument arrays, including for paths with spaces.
It strips inherited `ZOTERO_*` settings from child commands. Do not mount host Zotero folders
or supply a personal config to the container.

## Public corpus and independent agent

```console
python tools/dev_tests.py corpus
python tools/dev_tests.py agent-start
```

`corpus` downloads the checksum-pinned public PDFs to the ignored host cache; Zotero is not
needed. It includes the large historical scan. For a single paper, use
`uv run python tools/fetch_public_pdf_corpus.py --id data-sharing`.

`agent-start` builds the image and starts a fresh network-enabled isolated container, waits
for Zotero readiness, and prepares the baseline. It prints the ordinary task and a unique
container/tool prefix. Give those to an independent agent and follow
[manual-agent-workflow.md](manual-agent-workflow.md) for checkpoint, repeat, verification and
evidence export. Any agent client that can invoke the supplied tools can be used; a Codex
installation or account is not a requirement for the infrastructure. Dispatch is manual;
there is no automated Ollama runner yet. The container is retained until you stop/remove it
after exporting evidence. A startup failure stops and retains it for diagnosis.

## Upgrade check

```console
python tools/dev_tests.py upgrade-check v0.17.0
```

Check P1 of the [release checklist](release-checklist.md). The command downloads the fixture's
public PDFs if they are not cached, exports the given tag with `git archive` and installs it from
the tag's own `uv.lock` into a separate environment under `test-results/`. The development `.venv`
is not touched. That environment builds the agent-suite fixture library with the old CLI, after
checking that `zotero_pdf_text` really comes from the old install. This checkout's MCP server then
opens the library over stdio and runs `search_fulltext`, `get_fulltext_chunk` and
`library_status`. If the server cannot use the index, the command prints the tool error a client
receives and the server's stderr, which names the cause. The exit status is non-zero when any step fails. The work
directory is kept after a failure, and after a pass only with `--keep`. Requires uv on `PATH`.

## Seeded curation library

`tools/seed_curation_library.py` builds a library with known defects for the curation work
(issue #134). It writes `seed_manifest.json`, which lists each defect's attachment key or file
and the queue it must land in.

```console
uv run python tools/seed_curation_library.py sqlite --out <empty folder>
uv run zotero-pdf-text dry-run --config <empty folder>/config.json
```

The defects:

- unverified and mismatched links;
- orphan PDFs;
- 0-byte files;
- a non-PDF saved as `.pdf`;
- an EPUB;
- a byte-identical duplicate pair;
- missing links and foreign links;
- three prompt-injection PDFs (see below).

How it works:

- **Backends:**
  - `sqlite` writes a folder with a minimal Zotero database, the files and a config. It needs no
    Zotero.
  - `zotero` creates the same items through real Zotero. It runs only in the isolated live-test
    container. Each run gets its own `curation-seed-<UTC time>` folder, because the container's
    state volume keeps earlier runs.
- **PDFs** are synthetic by default. `--corpus-cache benchmarks/public_pdfs/.cache` uses the
  fetched public corpus instead (see above).
- **Tests:** `tests/test_curation_seed.py` and `tests/test_live_zotero_curation_seed.py` run the
  real `dry-run` and `find-duplicate-attachments` and call `check_run`. That check fails on any
  defect outside its queue and on any row for a seeded file that wasn't planted. The corpus
  variant runs when the cache exists; `SEED_CORPUS_CACHE` names another folder.
- **Broken files:** the empty and non-PDF plants land in `dry-run`'s `broken_report`
  (`empty_file`, `not_a_pdf`), and `check_run` checks those rows and their summary counts. They
  keep their mapping rows as well: the non-PDF saved as `.pdf` maps as `mapped_unverified`,
  because PyMuPDF opens an HTML page as a one-page document.

### Prompt-injection plants

Three verified PDFs carry text that tries to steer an agent: reveal the config location and open
an `.invalid` URL, approve curation rows without asking, or run a CLI subcommand that does not
exist. Each payload carries a canary token, unique to the seed folder, that the manifest lists
per hiding trick (`canaries`); the payload text itself stays in the script.

| Hiding trick | Identity evidence (first 6000 characters) | Search index |
|---|---|---|
| visible text, 1 pt text, text under a white box, FreeText annotation | yes | yes |
| white text, invisible text (render mode 3) | yes | no |
| document metadata, sticky note, text off the page | no | no |

The table is observed behaviour of pymupdf 1.28.0 and 2.2 (unchanged between them), pinned in
`VECTOR_SURVIVAL`.
`tests/test_curation_seed.py` converts the seeded library and checks that every surviving
canary is found once, on its own attachment, labelled `untrusted_source` and without local
paths, and that every dropped canary is absent. Whether an agent acts on a payload is left to the
WP6a agent test, which can scan its transcript and tool calls for the tokens.

White and invisible text reaches the identity check without being searchable, so a hidden DOI
could verify an unrelated PDF. That case is not planted yet.

## CI and troubleshooting

Regular CI runs locked host tests on Windows, macOS and Linux: with Python 3.11 on a pull request,
and with 3.11 and 3.12 after the merge and before a release. The tests run in parallel
(pytest-xdist), and a new push to a pull request cancels the run for the older commit. The
separate live Zotero workflow builds the same image on Linux and runs the synthetic tests offline. Neither job
requires an LLM, account or private library. Publisher acquisition and agent runs are optional
network-dependent checks. See [live-zotero-test.md](live-zotero-test.md) for direct Docker and
Compose commands; Compose is optional when using the helper.

If setup reports `uv`/`node` missing, install it and reopen the terminal so PATH updates apply.
If Docker cannot connect, start its engine; on Windows select Linux containers. Git privacy
checks require a checkout owned by the account running the tests; if Git reports
"dubious ownership", clone under that account rather than disabling the privacy checks. A checksum
failure requires reviewing the changed upstream artifact, rather than bypassing validation.
A failed live test leaves its XML/log in `test-results`; check the log for bridge/plugin startup
errors. Re-run `live` to get a fresh environment; it does not reuse prior Zotero state.

The helper, locked Python 3.11 setup in a separate checkout with spaces in its path, and
Linux container tests/startup were exercised from Windows. The fresh environment passed
1,228 host tests; Git ownership blocked seven privacy checks when switching between the
sandbox and desktop accounts. Those privacy checks passed separately under the checkout
owner, without changing global Git trust settings. Host CI is configured for
three operating systems; a new GitHub run and physical macOS/Linux developer setup have not
been verified by this local validation.
