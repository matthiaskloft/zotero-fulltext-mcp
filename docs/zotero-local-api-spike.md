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
| `import_doi_via_connector` | no identifier-import route exists in the 10.0.8 local API | Superseded: `import-doi` now posts the doi.org record to the connector's `/connector/import`, which runs Zotero's own import translators on Zotero 7 to 10 (see [DOI import through the connector](#doi-import-through-the-connector-2026-12-01)). |
| `attach_pdf_from_url` | no route downloads a URL into Zotero | Download and hash-check it ourselves (as today), then link it. Stored-file upload exists (`items/<key>/file`) but was not tested. |
| `find_available_pdf_for_item` | no local API route | Stays on debug-bridge, or becomes an optional feature. The connector's `/connector/hasAttachmentResolvers` and `saveAttachmentFromResolver` work on items being saved in a connector session, not on existing items, and were not tested. |

## Recommendation

Implement the `zotero_local_api.py` client from #135's plan, with three changes the spike forces:

1. **Authorization is an explicit user step.** `POST /api/local/authorize` opens a modal dialog
   in Zotero and answers only when the user clicks (Deny is the default button; Zotero allows
   5 requests a minute). So it runs only from `zotero-local-api authorize`, never inside a write
   or from the MCP server. Only an **Always Allow** key is stored, under the server ID it was
   granted by, outside the repository and the Zotero data directory, and never printed. A 401
   or an unknown server ID makes the write fail with "run `zotero-local-api authorize`".
2. **Capability probe** from one `GET /api/`: `X-Zotero-Version` for the version, the presence of
   `Zotero-Server-ID` for write support, 403 for "local API disabled" with instructions to enable
   it, and a connection error for "Zotero not running".
3. **No `DELETE` for user-facing removals.** `PATCH` with `deleted: true` moves an item to the
   trash (confirmed live on 10.0.8); erase only when the approved plan says so.

## Status

- **Reads (done, #195).** `src/zotero_pdf_text/zotero_local_api.py` holds the probe and the
  three reads; the call sites ask it before debug-bridge. Reads need no key and work from Zotero
  7.0 (the 7.0, 9.0.6 and 10.0.8 sources share the routes used), so they are not gated on
  `Zotero-Server-ID`. `tests/test_live_zotero_local_api_reads.py` compares each answer with
  debug-bridge's on 9.0.6 and 10.0.8. Source facts that shaped the client:
  `items/<key>/children` answers 200 with `[]` for an unknown key, so the parent is fetched
  first; without `includeTrashed=1` Zotero drops trashed children *and the children of a
  trashed parent*, so it is always sent and the attachment list filters on each child's own
  `deleted`; stored files carry `filename`, not `path`, so the client rebuilds
  `storage:<filename>`. The PDF check and the DOI search cover group libraries, as their SQL
  does, and a DOI quicksearch cannot be trusted with (whitespace, quotes, non-ASCII) is refused.
- **Write foundation (done).** `src/zotero_pdf_text/zotero_local_api_write.py`: the key store,
  `authorize`, and `LocalApiWriter` (`create_items`, `patch_item`, `trash_item`); CLI
  `zotero-local-api status|authorize|forget`. Every write failure says whether it certainly did
  not apply (`not_applied`: refused connection, 401, 403, 412, 428, other 4xx) or might have
  (`unknown`: timeout, reset, 5xx, an unreadable answer). Items get client keys sent with
  `version: 0`; resending them is refused per item with 412 (confirmed live), so a retry cannot
  duplicate, and an `unknown` batch's keys can be looked up. The authorize request itself needs
  `Zotero-Server-ID` (428 without). `tests/test_live_zotero_local_api_writes.py` exercises the
  real authorize endpoint with only the dialog's answer stubbed (Zotero's
  `_promptForAuthorization` hook): Deny, Allow (single-use: consumed by the first write, then
  401), Always Allow, creation, retry, trash and a stale-version PATCH.
- **`zotero-write apply` (done for create, update, trash and linked PDFs).** `zotero_write_local_api.py`
  ports the generated script's `findDuplicate`, `applyMetadata` and `splitCreators`, with field
  validity, venue fields and primary creator types from `GET /api/schema`, and the duplicate
  check against one `GET users/0/items/top`. The whole plan takes this path or none of it.
  `tests/test_live_zotero_apply_local_api.py` compares it with the script on 10.0.8 (created
  item JSON and result lines, duplicates, the two update scenarios the script tests pin, trash)
  and checks that 9.0.6 plans go to debug-bridge.
- **`zotero-write apply`: `link_pdf`, `create_item_with_linked_pdf` (done).** The script's
  `linkPdf` (`Zotero.Attachments.linkFromFile`, no copy, no ZotMoov call) becomes one `POST` of
  a `linked_file` attachment with the same path, title and content type, after the same skip
  check (an attachment not in the trash with that title or file). Live on 10.0.8 the attachment
  matches the script's (link mode, stored path, resolved path, title, content type) for a file
  inside the base directory (stored as `attachments:<name>`) and outside it (stored absolute),
  also after ZotMoov's delay has passed; the file stays where it is.
- **`link-pdf --file` (done, upload path).** `link_pdf_local_api.py` creates a stored
  attachment and uploads the file at once (MD5 computed first), then watches for ZotMoov's
  linked replacement (`attached`: a new linked file whose content has the uploaded MD5, read
  through `items/<key>/file/view/url`) for up to 15 s (`unsettled` otherwise); a refused upload
  erases the empty attachment, an unanswered one is `unknown`. Live parity on 10.0.8: the final
  attachment (link mode, folder, file name, title, content type) matches the debug-bridge path.
  A 10 MB file uploads in 1.7 s and is moved at ZotMoov's default delay; a 30 MB file goes to
  debug-bridge.
- **`link-pdf --url` (done).** The downloaded file takes the `--file` route; the final file's
  SHA-256 must still equal the download's. With the download mocked (the container has no
  network), the live test on 10.0.8 ends identically through both routes.

## Stored-file upload and ZotMoov (spike, 2026-12-01)

`link-pdf --file` depends on ZotMoov: it links the file and calls ZotMoov's `move()`, which
copies and renames it into ZotMoov's folder. The local API cannot call a plugin or read
preferences. The question was whether a stored copy uploaded through the local API is moved by
ZotMoov's own auto-move. `tests/test_live_zotero_local_api_upload.py` measured it on 10.0.8
with ZotMoov 1.2.32 (auto-move on, delay 1000 ms as `run.py` sets it):

| Steps | Result |
|---|---|
| `POST` an `imported_file` attachment, then the upload right away (3 runs) | moved: a linked file `/work/linked/<title>.pdf` replaces the stored copy within about 1.2 s |
| the same, upload after half of ZotMoov's delay | moved |
| the same, upload after ZotMoov's delay has passed | not moved: the stored copy stays in Zotero's storage |

The upload has three steps: `POST items/<key>/file` with `md5`, `filename`, `filesize`, `mtime`
(milliseconds) and `If-None-Match: *` returns an upload URL; the bytes go to
`/api/local/uploads/<uploadKey>` (no key or server ID; Zotero checks the MD5) and get 201; a
second `POST items/<key>/file` with `upload=<uploadKey>` registers the file and gets 204. A small
PDF took about 40 ms for all three.

Why the timing matters, from ZotMoov's `src/01-zotmoov-notify-callback.js`: an item's "add"
event queues it for a move after `auto_process_delay` (default 5000 ms), and every "modify"
event restarts that timer. Registering the upload saves the attachment, a "modify", so the move
runs after the file exists, provided the upload finishes before the timer first fires. If it does
not, ZotMoov handles the attachment while it has no file, drops it from its queue, and never
moves it. One read of `/children` during a move answered HTTP 500 once; reads must retry.

What this means for `link-pdf --file` on the local API path:

- It can work without debug-bridge: compute the MD5 first, create the attachment and upload at
  once, then watch through reads until a linked file replaces the stored copy.
- The end state depends on ZotMoov settings the local API cannot read (auto-move on, file
  behaviour, allowed extensions). When no move is observed, the PDF is attached as a stored
  copy: a successful write, but not the linked file the command promises. It must be reported
  as such (like `link-pdf --url`'s `unsettled`), never retried through debug-bridge.
- Unlike the current command, the source file stays where it is: the upload copies it.

## DOI import through the connector (2026-12-01)

The local API has no route that looks up an identifier, and porting Zotero's DOI translators to
Python would give thinner metadata to maintain by hand. `import-doi` therefore does what Zotero's
"DOI Content Negotiation" search translator does, split in two (`doi_import.py`):

1. Python requests `https://doi.org/<DOI>` with the translator's `Accept` header
   (DataCite JSON, Crossref Unixref XML, CSL JSON).
2. The answer goes to the connector's `/connector/import` as `text/plain` with
   `X-Zotero-Connector-API-Version: 3`. Zotero runs its own import translator on it, saves the
   item and answers `201` with the items' JSON, keys included.

Checked against the Zotero sources of 7.0.0, 7.0.32, 8.0.5, 9.0.6 and 10.0.8, and live on 9.0.6
and 10.0.8 (`tests/test_live_zotero_doi_import.py`, with recorded doi.org answers because the
container has no internet):

- The endpoint takes `translators[0]` from detection (priority, then label), where the DOI
  translator names one. For doi.org answers both agree (Crossref Unixref XML needs `<crossref>`
  within the first nine lines; CSL JSON rejects DataCite records, which have no top-level
  `type`). `import-doi` repeats both rules and refuses, unwritten, a record on which they differ.
  The live test compares each import with the item the named translator saves from the same
  record.
- The item goes where Zotero's window points (`getSaveTarget`). A read-only selection makes
  Zotero switch the window to My Library and import there; `import-doi` therefore checks
  `/connector/getSelectedCollection` (POST, body `{}`) first and refuses anything outside an
  editable My Library. `--collection` resolves a path among its `targets` and, after the import,
  sends `/connector/updateSession` with `C<id>`, which moves the session's items into that
  collection (same library, so the key stays).
- Content-Type matters: `application/json` is parsed, form data is decoded, and no Content-Type
  gives the translators nothing to detect. Without the API-version header Zotero 9+ drops a
  request that looks like a browser's.
- Not written: connection refused, `400` (no translator), `403`, `409`, `500 {libraryEditable:
  false}`. Unknown: any other `500`, a timeout or a dropped connection after sending.
- Compared with "Add by Identifier": no `libraryCatalog`, no CSL JSON control-character fix, and
  no automatic open-access PDF (the import saves without downloading files).

`zotero-write apply` uses the same import for `metadata_strategy: zotero_identifier` rows on its
local API path (`zotero_write_local_api._import`). Where the script's item lands in the library
root, the connector saves into the selected collection, so the item's collections are then
cleared with a local API `PATCH`. `/connector/updateSession` with an `L<id>` target would also
empty them (`SaveSession._updateItems` sets `collection ? [collection.id] : []`), but
`SaveSession.update` first selects the target in the user's collections pane and then the item,
so it would switch the user's view; the PATCH does not. A lookup with nothing to import (not a
DOI, doi.org 404 or a web page, no translator) falls back to the supplied metadata as the script
does; a passing failure (doi.org unreachable or busy) gives an `ERROR` and writes nothing, where
the script would fall back. Live test: `tests/test_live_zotero_apply_local_api.py` compares the
item with the named translator's, checks the library root, the linked PDF, the unchanged
selection and a rerun.

## Debug-bridge deprecation plan

Debug-bridge goes only when nothing needs it (ROADMAP Z5). Two facts set the pace: local API
writes need Zotero 10, and the support policy covers Zotero 7.0 to 10.0.9
([zotero-compatibility.md](zotero-compatibility.md)), so a Zotero 7 to 9 user can write only
through debug-bridge or the generated script run by hand.

| Call site | Zotero 10, local API on | Zotero 7 to 9, or local API off | Status |
|---|---|---|---|
| `list_file_attachments` | local API | debug-bridge | moved (#195) |
| `check_doi_duplicate` | local API | debug-bridge, then a copy of `zotero.sqlite` | moved (#195) |
| `check_existing_pdf` | local API | debug-bridge, then a copy | moved (#195) |
| `zotero-write apply`: `create_item`, `update_metadata`, `trash_item` | `LocalApiWriter` | debug-bridge, or the script run by hand | moved; a plan with any other row goes to debug-bridge whole |
| `zotero-write apply`: `link_pdf`, `create_item_with_linked_pdf` | `POST` a `linked_file` attachment | debug-bridge, or the script run by hand | moved |
| `zotero-write apply`: `metadata_strategy: zotero_identifier` | connector import, as `import-doi`, then a PATCH to the library root | debug-bridge | moved |
| `zotero-write apply`: `find_pdf_for_item`, `create_item_and_find_pdf` | no local API route | debug-bridge | stays with find-pdf |
| `link_local_pdf` (`link-pdf --file`) | upload a stored copy, then ZotMoov's auto-move | debug-bridge (also first for files over 15 MB) | moved; large files still prefer debug-bridge |
| `attach_pdf_from_url` (`link-pdf --url`) | download and hash-check here, then the `link-pdf --file` upload | debug-bridge (also first for files over 15 MB) | moved; large files still prefer debug-bridge |
| `import-doi` | connector import (`doi_import.py`), on Zotero 7 to 10 | none needed | moved |
| `find_available_pdf_for_item` | no local API route | debug-bridge | stays; candidate for an optional feature |
| live test harness (`run.py`, `agent_workflow.py`, live tests) | n/a | debug-bridge in the container only | stays as a test tool |

Rules while both paths exist:

- A write tries the local API first and falls back to debug-bridge only when the local API
  certainly did not apply it (`not_applied`) because it cannot write: Zotero 9 or older, API
  off, or no write access granted. An `unknown` outcome is never retried on another path.
- A refusal that concerns the data (412 on a changed item, a per-item failure) is reported, not
  handed to debug-bridge.

Stages:

1. **Now:** reads local-API first; write foundation in place.
2. **Migrate** the remaining rows one PR at a time, each with a live parity test on 9.0.6
   (bridge path) and 10.0.8 (local API path). Done for every row but find-pdf.
3. **Make debug-bridge optional** once every row but `find_available_pdf_for_item` has a local
   API path: setup docs recommend enabling the local API and running `zotero-local-api
   authorize`; debug-bridge is described as needed only for find-pdf and for writes on Zotero 7
   to 9; `check-setup` reports which of the two a machine can use. Done: the README leads with
   the local API, and `check-setup` has a `write_path` line. Next is stage 4.
4. **Remove the runtime fallbacks** only when both hold: the support policy no longer promises
   writes on Zotero 7 to 9, and find-pdf has another route or is declared optional. Decided
   2026-12-02: the fallbacks stay as long as a supported write version needs them, which the
   [version support rule](zotero-compatibility.md#when-support-ends) dates (Zotero 9 leaves
   the write window 183 days after Zotero 11 ships). The find-pdf route is decided then; one
   candidate is Zotero's open-access lookup (`services.zotero.org/oa/search`) feeding
   `link-pdf --url`, which covers open-access PDFs only. Debug-bridge then remains only in the
   live test container.

## Open

- Large files: Zotero receives upload bytes at about 6 MB/s (10.0.8, container) and answers no
  other request meanwhile, so a request that would restart ZotMoov's timer cannot get through
  (tried). A file whose upload outlasts ZotMoov's delay stays a stored copy; `link-pdf --file`
  therefore sends files over 15 MB to debug-bridge first. A chunked or streaming upload in
  Zotero would remove the limit.
- Stored-file upload (`items/<key>/file`) and the connector's attachment-resolver endpoints.
- A single-use key from "Allow" stays unused in Zotero's own key list when the client discards
  it; Zotero offers no way to revoke one key (only `clearAuthorizations`, which drops all).
- The spike test (`test_live_zotero_local_api.py`) provisions its key by writing Zotero's key
  file, because it predates the dialog hook. A real client must never do this; the write tests
  use `/api/local/authorize`.
