# Zotero compatibility

Which Zotero releases this package supports, how that is checked, and what to do when Zotero ships
a new release. Tracked in [#137](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/137).

## Support policy

Supported: **Zotero 7.0 through 10.0.9**, on Windows, macOS and Linux. Zotero 7, and writes
on Zotero 8, are deprecated; see [When support ends](#when-support-ends) for the dates.
"Supported" has two levels, and the matrix below says which one each release has reached:

- **Schema-verified:** every read this package makes from `zotero.sqlite` runs against a
  database with that release's table shapes. These tests run in CI on every pull request, on
  Windows, macOS and Linux.
- **Live-tested:** the [live Zotero test](live-zotero-test.md) passed against that release in a
  container, including the plugin-dependent paths (debug-bridge, ZotMoov, Better BibTeX).

Releases older than 7.0 are not supported. A newer release is not refused: its reads usually keep
working, and the version check reports it as `newer_than_verified` instead of failing.

### When support ends

Zotero ships a new major every few months, stops patching the previous one when it does, and
updates itself. Support is therefore counted in majors, with a minimum grace period:

1. **Reading** (conversion, indexing, search, `library_status`, BibTeX export): the newest three
   Zotero majors.
2. **Writing** (`zotero-write apply`, `link-pdf`, `import-doi`, `find-pdf`): the newest two
   majors, each live-tested in CI.
3. **Grace period:** a major leaves a window no sooner than 183 days (6 months) after the
   first release of the major that pushed it out.
4. **Announcement:** before support ends, the CHANGELOG lists it under "Deprecated", and
   `check-setup` and `library_status` (field `deprecation`) say when it ends. It is removed in a
   release of this package after both the grace period and at least one release with the
   announcement.
5. **debug-bridge:** its write fallbacks stay while a major in the write window has no local API
   writes (Zotero 9 and older). When none does, the
   [deprecation plan](zotero-local-api-spike.md#debug-bridge-deprecation-plan) moves to stage 4;
   `find-pdf` then needs its own route, decided at that point.

The decisions are recorded in one place, `ZOTERO_MAJORS` in `src/zotero_pdf_text/zotero_version.py`
(each major's first release date and whether its reads and writes are `supported`, `deprecated` or
`dropped`). The notices are generated from it, and `tests/test_zotero_support_policy.py` checks it
against this rule: it fails when a status is not allowed on today's date (so a grace period that
has run out turns CI red until the deprecation is announced), when writes are claimed for a major
without a live CI run, when the newest verified major is missing, and when a deprecation was
announced in a release before the newest one (its bold marker, e.g. `**Writes on Zotero 7**`)
and the newest release's date (from its CHANGELOG heading) is past the grace period, but the
major is still not `dropped`. That last check compares release dates, not today's date, so it
can only turn red on a release commit. Dates are UTC. Change support only by editing
that table, with the maintainer's approval.

| Zotero | first release | reads | writes | may be removed from |
|---|---|---|---|---|
| 7 | 2024-08-09 | deprecated | dropped | reads: 2027-02-16 |
| 8 | 2026-01-21 | supported | deprecated | writes: 2027-02-16 |
| 9 | 2026-04-10 | supported | supported | when Zotero 11 and 12 are out |
| 10 | 2026-08-17 | supported | supported | when Zotero 12 and 13 are out |

Writes on Zotero 7 were never live-tested and are dropped as of 0.18.1, on the maintainer's
decision of 2026-12-04. Writes on Zotero 8 run through debug-bridge in the
8.0.4 CI leg since 2026-12-02, but Zotero 8 is outside the write window, so they stay deprecated.
Reads on Zotero 7 were announced early, on the maintainer's decision of 2026-12-02.

## Matrix

| Zotero | userdata schema | compatibility | Schema-verified | Live-tested |
|---|---|---|---|---|
| 7.0.x (checked: 7.0.32) | 123 | 7 | yes | no |
| 8.0.x (checked: 8.0.5) | 123 | 7 | yes | yes, 8.0.4 (in CI) |
| 9.0.x (checked: 9.0.6) | 125 | 7 | yes | yes, 9.0.6 (in CI) |
| 10.0.x (checked: 10.0.8, 10.0.9) | 129 (10.0.0) to 131 (10.0.8 and 10.0.9) | 9 | yes | yes, 10.0.8 (in CI) |

The schema numbers come from Zotero's own `resource/schema/userdata.sql` and
`chrome/content/zotero/xpcom/schema.js` at each release tag. The compatibility column is the
value a database carries once that release has created or fully migrated it; migration steps
raise it to the same maximum. Every release from 7.0.32 to 10.0.9 writes the `settings` row
`client`/`lastVersion` read below. Zotero 9 added
`itemAttachments.lastRead`. Zotero 10 added normalized-text columns (`itemDataValues`, `creators`,
`tags`) and `clientVersion` columns, and dropped the `fulltextWords`/`fulltextItemWords` tables.
It also added `textNormalized` and `commentNormalized` to `itemAnnotations`, whose other columns are
unchanged from 7.0.32 to 10.0.9, as are `users` and `groupItems`. This package reads none of the
changed columns or the dropped tables. Annotation type codes and the colour palette come from
`chrome/content/zotero/xpcom/annotations.js`, and the 0-based `pageIndex` and `nextPageRects` of an
annotation's position from Zotero's PDF reader.

The live tests run in CI for every live-tested release (`.github/workflows/live-zotero.yml`). The
first 10.0.8 run (2026-11-30) passed all five container tests, and `check-setup` against the
database Zotero 10.0.8 created reported `last opened by 10.0.8 (userdata schema 131,
compatibility 9): supported`. 10.0.9 is tagged in Zotero's repository but was not yet offered for
download (the Linux tarball returned 403), so it is schema-verified only. The same holds for
8.0.5, so the Zotero 8 leg runs 8.0.4, the newest 8.0.x tarball on offer; 8.0.4 and 8.0.5 share
userdata schema 123. On 8.0.4 the container tests that need Zotero 10's local API writes skip, as
they do on 9.0.6, and the rest passed (2026-12-02).

Plugins, as pinned in the live-test container: debug-bridge 3.0.1 (declares Zotero 7 to 12.\*),
ZotMoov 1.2.32 (declares Zotero 7 to 10.\*) and Better BibTeX 9.0.77 (declares Zotero 8.0.1 to
11.\*), live-tested with 8.0.4, 9.0.6 and 10.0.8.

### Better BibTeX

Better BibTeX is installed by the user. The `bibtex-*` commands and the
`export_bibtex_entries_by_key` MCP tool with `citation_keys` use its JSON-RPC (`api.ready`,
`item.export`). The
releases picked per Zotero major are the newest whose manifest declares that major; there is no
Better BibTeX 8.x or 10.x line.

| Zotero | Better BibTeX | declares | Live-tested |
|---|---|---|---|
| 7.0.x | 7.0.76 | Zotero 7.0.15 to 8.\* | no |
| 8.0.x | 9.0.77 (7.0.76 on 8.0.0) | Zotero 8.0.1 to 11.\* | yes, with 8.0.4 (in CI) |
| 9.0.x | 9.0.77 | Zotero 8.0.1 to 11.\* | yes, with 9.0.6 (in CI) |
| 10.0.x | 9.0.77 | Zotero 8.0.1 to 11.\* | yes, with 10.0.8 (in CI) |

The live tests check `api.ready` (which must report the pinned release and the running Zotero),
a BibLaTeX export by citation key through `bibtex-export` and through the MCP tool, a refused
unknown key, and a round trip from `lookup_citation_key` in the index to an export of the same
entry. All of them passed offline on 9.0.6 and 10.0.8 (2026-12-01) and on 8.0.4 (2026-12-02).

Where the key lives matters for `lookup_citation_key`, which reads Zotero's own `citationKey`
field first and a `Citation Key:` line in Extra second. With Better BibTeX 9.0.77 on Zotero 8.0.4,
9.0.6 and 10.0.8, Better BibTeX keeps its keys in that `citationKey` field, generating one for every
item, and honours a key set there. It ignores a `Citation Key:` line in Extra. On those releases
the field therefore holds the same key Better BibTeX exports, and an Extra line no longer pins one.
Where Better BibTeX 7 keeps keys on Zotero 7 was not checked. What users should do instead is in
[Troubleshooting](troubleshooting.md#a-key-set-in-extra-is-not-used).

### BibLaTeX export by item key

`export_bibtex_entries_by_key` with `parent_keys` needs no plugin. It sends one
`GET /api/users/0/items?itemKey=…&format=json&include=biblatex` to Zotero's local API, which runs
Zotero's own BibLaTeX translator. This was checked in Zotero's source for 8.0.5, 9.0.6, 10.0.9
and 11.0.0, not for Zotero 7. It is not live-tested.

## Runtime detection

`library_status` (CLI and MCP) and `check-setup` report the version stamps Zotero writes into its
own database:

- `last_opened_by`: the `settings` row `client`/`lastVersion`, the release string of the last
  Zotero that opened this database. A database copied from another machine keeps that machine's
  stamp, so this is not necessarily the Zotero running now.
- `userdata_schema`, `compatibility`: the `version` table rows of the same names.
- `status`: `supported`, `newer_than_verified` (userdata above 131 or compatibility above 9),
  `older_than_supported` (userdata below 123, i.e. before Zotero 7) or `unknown` (no stamps).
- `warning`: a sentence explaining any status other than `supported`, otherwise null.
- `deprecation`: a sentence when the release's major is deprecated under "When support ends",
  otherwise null. A major marked `dropped` turns `status` into `older_than_supported`.

`check-setup` also asks a running Zotero for its release (`zotero_local_api`, from the
`X-Zotero-Version` header), which names the Zotero actually running rather than the last one to
open the database. It needs the local API enabled for anything beyond the version.

Schema support is judged on the schema numbers, not the release string, because the schema is
what the SQL depends on and several releases share one userdata step. The support policy is the
exception: deprecated and dropped majors are recognized from `last_opened_by` (7.x and 8.x share
userdata 123). The read uses the same throwaway
copy of the database as the rest of the audit; `check-setup` makes its own copy and only warns,
never fails.

## When Zotero ships a new release

A weekly workflow (`.github/workflows/zotero-release-watch.yml`, also runnable by hand) compares
Zotero's tags with `NEWEST_VERIFIED_RELEASE` and opens one issue, labelled `track:zotero`, for
each newer release that has none yet; the issue lists these steps.

1. Fetch `resource/schema/userdata.sql` for the new tag from github.com/zotero/zotero and diff it
   against the newest verified release. Check every changed table against the SQL in
   `zotero_db.py`, `zotero_metadata.py` and `ingestion.py`.
2. For a new major, add it to `ZOTERO_MAJORS` in `zotero_version.py` with its x.0.0 date, and
   update the table under "When support ends": the majors it pushes out get dates. Add the
   release to `RELEASES` in `tests/test_zotero_version.py`, with any added columns in
   `build_zotero_db`, and raise the constants in `zotero_version.py`. The drift-guard test fails
   until both agree.
3. Pin the new release's tarball checksum (Zotero publishes none: download it once and record its
   SHA-256), then run the live Zotero test against it:

   ```console
   ZOTERO_VERSION=<version> ZOTERO_SHA256=<sha256> docker compose -p zotero-<version> -f compose.live-zotero.yml run --build --rm zotero-test
   ```

   Add the pair to the matrix in `.github/workflows/live-zotero.yml`, check that the pinned
   plugins' `strict_max_version` still covers it (Better BibTeX's included), and record the
   result in both matrices above.
