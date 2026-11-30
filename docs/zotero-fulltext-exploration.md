# Zotero's own full text as a fallback and cross-check (issue #136)

> **Status: source reading only.** Everything below comes from reading Zotero's public source at
> the release tags named in each reference. No real library was inspected. The coverage and
> quality comparison on a real library (questions 3–4 of #136) is **pending**, so the
> recommendation at the end is provisional.

References have the form `tag:path#function`. Paths are relative to the `zotero/zotero`
repository unless they name another one. The PDF text extractor is the `document-worker`
submodule (`zotero/document-worker`), which tag 10.0.9 pins at commit `8fb70af`. Zotero is AGPL
and this repository is MIT, so this note paraphrases the code and does not copy it.

## Summary

- The setting is **not new in Zotero 10**. The pref `extensions.zotero.sync.fulltext.enabled`
  defaults to `true` in 7.0.32, 9.0.6 and 10.0.9 (`defaults/preferences/zotero.js`), and the
  "Sync full-text content" checkbox binds to it
  (`10.0.9:chrome/content/zotero/preferences/preferences_account.xhtml`).
  `syncFullTextEngine.js` is identical in 9.0.6 and 10.0.9. Zotero 10 changes how the text is
  *indexed* and *processed*, not how it is synced.
- The text itself is still a plain-text **`.zotero-ft-cache` file in `<dataDir>/storage/<attachmentKey>/`**.
  Zotero 10 replaced the word tables in `zotero.sqlite` with a contentless FTS5 index in a
  separate `fulltext.sqlite`. That index holds no text that can be read back.
- Synced text **is stored locally when the attachment file is absent**. It also works for
  **linked files**, because their cache lives in the same `storage/<key>/` directory.
- Pages are separated by a form feed (`\f`). PDFs are cut at `fulltext.pdfMaxPages` pages
  (default 100). Zotero runs **no OCR of its own**: a PDF without a text layer yields no text.
- The cheapest reliable read path is the same one we already use: a snapshot of `zotero.sqlite`
  for the `fulltextItems` stats plus plain-file reads of the cache. It works offline and does
  not need Zotero to be running.

## Q1: Where is it stored, and did the schema change?

**Text on disk.** `getItemCacheFile` returns `<storage>/<attachmentKey>/.zotero-ft-cache`
(`10.0.9:chrome/content/zotero/xpcom/fulltext.js#getItemCacheFile`). The storage directory is
flat and keyed only by the attachment key, whatever the library
(`10.0.9:chrome/content/zotero/xpcom/attachments.js#getStorageDirectoryByLibraryAndKey`). Group
libraries therefore share the same layout.

- **PDF**: `indexPDF` writes the extracted text to the cache file. For a linked file it writes
  into the item's storage directory, not next to the PDF. Since 10.x it creates that directory
  only if it is missing. 9.0.6 used `createDirectoryForItem`, which recreated the directory.
- **EPUB and HTML snapshots**: `indexEPUB` and `indexDocument` write the cache the same way.
- **Plain-text attachments** (`text/*` other than `text/html`) have no cache file. Zotero reads the file itself
  (`isCachedMIMEType` covers only PDF, HTML and EPUB).
- **Synced text not yet processed** goes first to `<storage>/<key>/.zotero-ft-unprocessed`, a
  JSON object with `text`, `indexedChars`, `totalChars`, `indexedPages`, `totalPages` and
  `version` (`fulltext.js#setItemContent`). The background processor later moves the text into
  `.zotero-ft-cache`, records the stats and deletes the JSON file (`#indexSyncedContent`,
  `indexString`).
- The cache is read back as UTF-8 (`fulltext.js#_readContentForIndex`).

**Schema.** `fulltextItems` is unchanged between 9.0.6 and 10.0.9 (`resource/schema/userdata.sql`).
Its columns are `itemID`, `indexedPages`, `totalPages`, `indexedChars`, `totalChars`, `version`
and `synced`. Userdata step 127 drops `fulltextWords` and `fulltextItemWords`. In 10.0.9 that step
is folded into step 131 (`10.0.9:chrome/content/zotero/xpcom/schema.js`, the `i == 131` branch).
Its comment says the words are also in the cache files and will be rewritten into
`fulltext.sqlite`. None of the other steps from 126 to 131 touch full text. They add normalized
search columns (126), rewrite `storage:` paths (128) and add `clientVersion` (129).

**The replacement index.** `Zotero.Fulltext.init` attaches `<dataDir>/fulltext.sqlite` as
`ftindex` (`fulltext.js#init`, `dataDirectory.js#getDatabase`). It holds the following:

- FTS5 tables `fulltextContent`, which uses the `unicode61` tokenizer, and `fulltextContentCJK`,
  which uses CJK 2-grams. Both are declared `content=''`, so they are **contentless** and the text
  cannot be read back out of them.
- Note tables (`fulltextNotes*`, `noteText`).
- `fulltextIndexState(itemID, version)`.
- `fulltextIndexMeta`, which stamps the index with the `localUserKey`.

The index is disposable. Zotero rebuilds it from the cache files when its version or user key
changes, or when it is corrupt. All of this was already present in 10.0.0.

**Other cache files.** 10.x adds a `.zotero-sdt-cache` file in the same directory. It is a binary
"structured document text" pack for PDF, EPUB and snapshot attachments
(`10.0.9:chrome/content/zotero/xpcom/sdt.js`). It is generated on demand only when the
attachment file is readable, because it is keyed by a hash of the source file. No sync code in
the files read here refers to it. It cannot help with missing files. Whether it carries page or
section structure worth cross-checking against our Markdown is **unverified**: its pack format
was not read. Treat it as an open lead.

**When the file is not downloaded.** `setItemContent` creates the storage directory if needed and
writes the unprocessed JSON. It does not check whether the attachment file exists. The processor
then writes `.zotero-ft-cache`. So in on-demand file mode, the synced text lands on disk without
the file. `processSyncedContentNow` was added in 10.x to process it right after each sync, and
its comment says this is the only searchable source in that mode.

**Linked files.** They are covered in both directions:

- **Upload.** `getUnsyncedContent` selects on the item's sync state and MIME type, not on link
  mode.
- **Download.** The text goes to `storage/<key>/` whatever the link mode.

Whether the Zotero server accepts full text for linked-file attachments is **unverified**, because
the server code was not read.

**`synced` states** (constants at the top of `fulltext.js`), as a reader of `fulltextItems` sees them:

| value | meaning for us |
|---|---|
| 0 unsynced | extracted on this device, not uploaded yet; text is in `.zotero-ft-cache` |
| 1 in sync | uploaded from here *or* downloaded from another device. The two cannot be told apart |
| 2 to process | synced text waiting in `.zotero-ft-unprocessed` (JSON), not yet in `.zotero-ft-cache` |
| 3 to download | legacy state, used only by the pre-API `getUndownloadedPostData` |
| 4 missing | no local file and no cache, or extraction produced no text, for example a scan |

`fulltextItems.version` is the **server library version** of the text (`setItemSynced`,
`indexSyncedContent`). It is not a version of the extractor.

## Q2: How can we read it?

| path | offline | Zotero running | notes |
|---|---|---|---|
| snapshot of `zotero.sqlite`, plus reading the cache files | yes | no | uses our existing `snapshot_for_reading`; the cache files are plain files and opening them creates nothing in the data directory |
| local API `GET /api/users/0/items/{key}/fulltext` | yes | **yes** | needs `extensions.zotero.httpServer.localAPI.enabled` (default `false`) on port 23119 |
| Web API v3 full-text endpoints | no | no | needs an API key and network access; not evaluated here |
| `fulltext.sqlite` | — | — | contentless FTS5, so it holds no text. Do not read it |

**The local API** (`10.0.9:chrome/content/zotero/xpcom/server/server_localAPI.js`, class
`Zotero.Server.LocalAPI.ItemFullText`):

- `GET` returns `{content, indexedPages, totalPages, indexedChars, totalChars}` with a
  `Last-Modified-Version` header.
- It returns 404 unless the item is a file attachment (linked files count, since
  `isFileAttachment` excludes only linked URLs) with a cached MIME type (PDF, HTML or EPUB) and
  an existing `.zotero-ft-cache`.
- It never serves the unprocessed JSON or plain-text attachments.
- `GET /api/users/0/fulltext?since=N` lists `{key: version}` from `fulltextItems`.
- **10.x adds write methods.** `PUT` on the item route and bulk `POST` on the library route
  (`storeItemFullText`) write the cache and the index. 9.0.6 had only `GET`. Any client of ours
  must never use them.

The local API adds nothing over reading the files directly, and it needs Zotero to be running
with a non-default pref. The file path is the one that fits our read-only, offline model.

## Q3: What is in it? (source-level answer; the sample comparison is pending)

- **Format.** For PDFs (`document-worker@8fb70af:src/pdf/index.js#getFulltext`):
  - The text comes from the text layer, one character at a time.
  - Paragraph breaks become `\n`.
  - Each page ends in `\n\n`, and pages are separated by `\f`.
  - The whole text is NFC-normalized and trimmed.

  It has no Markdown, no headings and no math markup. Splitting on `\f` should therefore give a
  page map, and the number of `\f` plus 1 should equal `indexedPages`. This is **unverified** for
  text synced from older clients. 9.0.6 also extracts with the PDF worker, but older
  worker versions were not read.
- **OCR.** Zotero has no OCR step. The only OCR reference in `src/pdf/text.js` is a comment about
  PDFs that are already OCRed. An existing OCR text layer is used as is. A scan without one yields
  no text, so the item is recorded as `synced=4` with empty stats (`fulltext.js#recordMissingContent`).
- **Truncation**:
  - **PDFs** are cut by page count only, at `fulltext.pdfMaxPages` (default 100). The stats
    are `indexedPages`/`totalPages`, and the char columns are NULL.
  - **EPUB and HTML** are cut at `fulltext.textMaxLength` characters (default 500000). The stats
    are `indexedChars`/`totalChars`, and the page columns are NULL.
  - So `indexedPages < totalPages` (or the char equivalent) marks truncated text. Zotero's own
    `getIndexedState` calls this state "partial".
  - In 10.x, raising either limit re-extracts only the affected items (`#reindexTruncated`).
- **Coverage on the device itself.** 10.x adds `processAttachmentExtractionQueue`. On idle and at
  startup, it extracts every PDF, EPUB or text attachment that has a local file and no
  `fulltextItems` row. This step does not depend on the sync pref. On a Zotero 10 install, most
  local text-layer PDFs should therefore have a cache, including ones our converter timed out on.
  This needs to be measured.
- **Unknowns.** The text quality against our converter, the share of scans, and how much of the
  text is cut by the 100-page cap are all **pending** (Q3 sample, Q4).

## Q5: What changes with "Sync full-text content" on or off?

When the pref is **off**:

- `syncRunner.js#_doFullTextSync` returns early, so nothing is uploaded or downloaded.
- `registerSyncContentProcessor` does nothing, so no idle processing of unprocessed JSON happens.
- Local extraction and indexing still run, because the extraction queue and FTS drain do not
  depend on the pref (comment in `fulltext.js#init`).
- Attachments without a local file get an empty `synced=4` row.
- Text downloaded earlier stays in `.zotero-ft-cache`.

When the pref is **on**:

- Text extracted on any device is uploaded in batches of 10 items or 500000 characters
  (`syncFullTextEngine.js`).
- Other devices download it as unprocessed JSON and process it right after the sync, or later
  when idle.
- A row that was `synced=4` moves to `2` and then to `1` once its text arrives.

For us, the pref only matters for attachments that have **no local file** on the machine we read
from. For local files, Zotero 10 extracts the text itself either way.

## Provisional recommendation: implement, narrowly, after a coverage count

The source makes this cheap and safe to read:

- plain UTF-8 files in a known place;
- stats in a table we can already snapshot;
- no write path needed;
- a usable page separator.

Its value depends on Q4, which is not yet known. Proposed order:

1. **Coverage count first** (answers Q4, read-only). From a `zotero.sqlite` snapshot, join
   `fulltextItems` to `itemAttachments`/`items` and check for `storage/<key>/.zotero-ft-cache`.
   Count how many of our missing, timed-out, failed and orphan candidates have Zotero text, and
   how many of those are partial or `synced=4`. Report counts only. If the coverage is small,
   **park** the issue.
2. **Then implement** as a fallback and cross-check source:
   - **Provenance.** A new `source_kind: "zotero_fulltext_cache"` next to `converted_pdf`, plus a
     `zotero_fulltext` object with these fields:
     - `synced_state`
     - `indexed_pages`/`total_pages` (or the char pair)
     - `zotero_text_version` (the server library version)
     - `truncated`

     `extraction_tool` should be `"zotero"` with no version. The extractor version and the device
     that produced the text are unknowable.
   - **`extraction_quality`.**
     - Run the existing `quality_signals` on the cache text, with `indexedPages` as the page count.
     - **Cap the label at `degraded`**, so that fallback text is never `good`. It has no
       structure or math, and it may come from another device.
     - Apply the existing `unusable` thresholds unchanged.
     - Add a `truncated` signal when indexed is less than total.
   - **Index fit.** Index the text only for attachments with **no converted Markdown**, as a
     fallback record with its own `source_kind`. For converted records, store only the cross-check
     numbers: Zotero's character count and the ratio of our Markdown length to it. Flag records
     where our text is much shorter. Derive `pdf_pages` from the `\f` split only when the count
     matches `indexedPages`. Otherwise leave pages unmeasured, as the MCP contract already
     requires.
   - **Read path.**
     - Read `fulltextItems` through `snapshot_for_reading` (`src/zotero_pdf_text/zotero_db.py`).
     - Read `.zotero-ft-cache` as a plain file, opened read-only. Optionally also read
       `.zotero-ft-unprocessed` JSON for `synced=2` rows, taking its `text` field.
     - Never open `fulltext.sqlite`, call the local API's `PUT`/`POST`, or trigger reindexing.
     - Re-read the cache when the file's mtime changes, the same way we treat source drift.

**Drop** the idea only if the coverage count shows that Zotero's cache rarely exists where our
conversion is missing or failed.

## Unverified / open

- Whether the Zotero server accepts and serves full text for **linked-file** attachments. The
  client uploads it, but the server code was not read.
- Whether text **synced from older clients** has the same `\f` page separators and the same
  NFC normalization.
- The pack format of `.zotero-sdt-cache`, and whether it carries usable page or section
  structure.
- Web API v3 full-text endpoints: not evaluated beyond the issue's reference.
- Everything empirical: coverage, quality against our converter, the share of scans, and the
  effect of the 100-page truncation (Q3 sample, Q4).
