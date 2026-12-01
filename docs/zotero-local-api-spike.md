# Zotero local API writes: spike findings (Z5, #135)

Can Zotero 10's local API (`http://127.0.0.1:23119/api/`) replace the debug-bridge plugin for this
project's Zotero writes? This note records step 1 of
[#135](https://github.com/matthiaskloft/zotero-fulltext-mcp/issues/135): what was measured, what
it means for each debug-bridge call site, and what is still open.

**Evidence.** `tests/test_live_zotero_local_api.py` runs in the isolated live-test container
([live-zotero-test.md](live-zotero-test.md)) against a throwaway profile, never a real library.
Each observation is written to `/work/local_api_findings.json`. It ran on 2026-12-01 against
**Zotero 10.0.8** (13 passed) and **Zotero 9.0.6** (write tests skipped, pre-10 checks passed), and
CI runs it for both releases. Statements about behaviour not exercised there cite Zotero's source
at tag 10.0.8 (`chrome/content/zotero/xpcom/server/server_localAPI.js`, `server.js`).

## Summary

- **Linked-file attachments work.** A `POST /api/users/0/items` with `linkMode: "linked_file"` and
  a `path` creates a real linked file (link mode 2) whose file resolves. Both a base-relative
  path (`attachments:name.pdf`) and an absolute path inside the base directory work. Zotero stores
  the absolute one as base-relative too. This package's own reader then finds the attachment. The
  open question that #135 said decides most of the deprecation is answered: yes.
- **Writes need a local API key, which needs a click.** The issue assumed the local API had no
  authentication. In 10.x every write needs a key, sent as `Zotero-API-Key` (or `?key=`, or
  `Authorization: Bearer`). The key comes from `POST /api/local/authorize`, which opens a dialog
  in Zotero with **Allow** (single-use key), **Always Allow** (persistent key) and **Deny**.
  This exists from 10.0.0 on. Reads need no key.
- **Instance pinning works as documented.** Every 10.x response has a 12-character
  `Zotero-Server-ID`. A write without it gets 428 and a mismatched one gets 412.
- **Optimistic concurrency works.** `PATCH` with the current `If-Unmodified-Since-Version` gives
  204; repeating it with the now-stale version gives 412.
- **Client-supplied keys work on 10.0.8**, but only with `"version": 0` in the item JSON (or an
  `If-Unmodified-Since-Version` header). Without either, Zotero refuses that item with 428 inside
  a 200 response (`failed` map), as the web API does.
- **`DELETE` erases, it does not trash.** After `DELETE /api/users/0/items?itemKey=…` the item no
  longer exists. Anything that removes items for the user (#134's WP5 duplicate cleanup) should
  move them to the trash with a `PATCH` setting `deleted: 1` instead, unless permanent deletion is
  what the user approved. `deleted` is an item field the item JSON accepts, but trashing through
  the local API was not exercised in this spike.
- **Pre-10 is easy to detect.** On 9.0.6 a write returns 400 "Endpoint does not support method",
  and responses carry no `Zotero-Server-ID`.
- **Every response names the running Zotero** in `X-Zotero-Version`, even the 403 returned while
  the local API is disabled. This is the HTTP-header version detection #137 asks for.

## Measured behaviour

| Request | 10.0.8 | 9.0.6 |
|---|---|---|
| any `/api/` request, local API disabled | 403 `Local API is not enabled` | same |
| `GET /api/` | 200, `Zotero-API-Version: 3`, `Zotero-Server-ID` (12 chars) | 200, no server ID |
| `Host: example.com` | 400 | 400 |
| write, no key | 401, `WWW-Authenticate: Zotero-API-Key realm="Zotero Local API"` | — |
| write, unknown key | 401 | — |
| write, no `Zotero-Server-ID` | 428 | — |
| write, wrong `Zotero-Server-ID` | 412 | — |
| `POST` items, key without `version` | 200 with item in `failed`, code 428 | — |
| `POST` items, key with `version: 0` | 200, key kept | 400 `Endpoint does not support method` |
| `POST` linked-file attachment, relative or absolute path | 200, link mode 2, file resolves | — |
| `PATCH` with current / stale version | 204 / 412 | — |
| `GET items?q=<DOI>&qmode=everything` | finds the parent | — |
| `GET items/<key>/children` | both linked files | — |
| `DELETE items?itemKey=…` | 204, items erased (not in trash) | — |

The local API is off by default (`extensions.zotero.httpServer.localAPI.enabled`, default `false`
in `defaults/preferences/zotero.js`; confirmed on a fresh 9.0.6 profile). Users must turn on
"Allow other applications on this computer to communicate with Zotero".

## What this means per debug-bridge call site

| Call site (`bibtex.py` unless noted) | Local API path | Verdict |
|---|---|---|
| `list_file_attachments` | `GET items/<key>/children` | Move. Read-only, no key needed. |
| `query_doi_rows_live` → `pre_write_checks.check_doi_duplicate` | `GET items?q=<doi>&qmode=everything`, then match the DOI field exactly | Move. The `q` search is fuzzy, so keep the exact DOI comparison on the results. |
| `query_pdf_attachment_rows_live` → `check_existing_pdf` | `GET items/<key>/children` | Move. |
| `zotero_write.apply_write_plan` (item creation) | `POST items`, batches of at most 50 | Move. Send `version: 0` with client keys, or let Zotero assign keys. |
| `link_local_pdf` | `POST` a `linked_file` attachment | Move the link; **open:** it also calls ZotMoov's move so the PDF lands in ZotMoov's folder. Whether ZotMoov's auto-move fires for API-created attachments was not tested (the spike's PDF was already in the base directory). |
| `import_doi_via_connector` | no identifier-import route exists in the 10.0.8 local API | Resolve the DOI ourselves, then `POST` the item. `_fetch_doi_metadata` and `_doi_meta_to_zotero` already build Zotero item data from DOI metadata. Alternative: `/connector/import`, which runs Zotero's import translators on posted text (RIS, BibTeX) but saves into whatever library and collection is selected in Zotero's window, so it cannot target a library reliably. |
| `attach_pdf_from_url` | no route downloads a URL into Zotero | Download and hash-check it ourselves (as today), then link it. Stored-file upload exists (`items/<key>/file`) but was not tested. |
| `find_available_pdf_for_item` | no local API route | Stays on debug-bridge, or becomes an optional feature. The connector's `/connector/hasAttachmentResolvers` and `saveAttachmentFromResolver` work on items being saved in a connector session, not on existing items, and were not tested. |

## Recommendation

Implement the `zotero_local_api.py` client from #135's plan, with three changes the spike forces:

1. **Authorization flow.** The first write asks Zotero for a key through
   `/api/local/authorize`, telling the user that a dialog will appear in Zotero, and asking them
   to choose **Always Allow**. Store the key with the server ID it was granted under, outside the
   repository and the Zotero data directory, and never print it. On a 401 or a changed server
   ID, ask again instead of failing silently.
2. **Capability probe** from one `GET /api/`: `X-Zotero-Version` for the version, the presence of
   `Zotero-Server-ID` for write support, 403 for "local API disabled" with instructions to enable
   it, and a connection error for "Zotero not running".
3. **No `DELETE` for user-facing removals.** Use `PATCH deleted: 1` (trash, to be confirmed
   live) unless the approved plan says erase.

Migrate the reads first (`list_file_attachments`, the two live pre-write checks), then item
creation and `link_local_pdf`.

**Status (reads done).** `src/zotero_pdf_text/zotero_local_api.py` holds the capability probe and
the three reads, and the call sites ask it before debug-bridge. Reads need no key and work from
Zotero 7.0 (the 7.0, 9.0.6 and 10.0.8 sources share the routes used), so they are not gated on
`Zotero-Server-ID`. `tests/test_live_zotero_local_api_reads.py` compares each answer with
debug-bridge's in the container, on 9.0.6 and 10.0.8. Three source facts shaped the client:
`items/<key>/children` answers 200 with `[]` for an unknown key, so the parent is fetched first;
children in the trash are left out unless `includeTrashed=1` (sent for the PDF check, whose SQL
counts trashed attachments, and not for the attachment list); and stored files carry `filename`,
not `path`, so the client rebuilds `storage:<filename>`. The DOI search covers group libraries,
as the SQL does, and refuses a DOI with whitespace, quotes or non-ASCII characters, which
quicksearch cannot be trusted to find. Keep debug-bridge only for `find_available_pdf_for_item` and as a
fallback for Zotero 9 and earlier. Decide on the debug-bridge deprecation once those land.

## Open

- Whether ZotMoov's auto-move fires for attachments created through the local API, and how
  `link_local_pdf` should relocate files if it does not.
- A linked file outside the base directory (absolute path stored as absolute).
- Stored-file upload (`items/<key>/file`) and the connector's attachment-resolver endpoints.
- Single-use keys ("Allow") are consumed by the first successful write. A multi-write plan needs
  "Always Allow", or a fresh authorization per write.
- The test provisions its key by writing Zotero's key file (`<profile>/localAPIKeys.json`)
  before the first keyed request, because the container has no one to click the dialog. A real
  client must never do this; it has to go through `/api/local/authorize`.
