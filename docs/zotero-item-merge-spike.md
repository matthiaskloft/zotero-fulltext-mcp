# Merging duplicate Zotero items: spike findings (M3, #134)

Can this project merge two Zotero items that describe the same paper, without the debug bridge,
and leave Zotero in the state its own merge leaves? This note records a spike run on 2026-12-03
in the isolated test container (`compose.live-zotero.yml`) with **Zotero 10.0.8** and **Better
BibTeX 9.0.77**, against synthetic items only. Nothing here is implemented yet; it informs the
duplicate-item part of the curation work in #134.

The project today handles duplicate *attachments* (`find-duplicate-attachments`, see
[library-cleanup.md](library-cleanup.md)) and blocks duplicate DOI imports
(`pre_write_checks.py`). It has no detector or write for duplicate *items*.

## Summary

- **A merge built only from local API `PATCH`es reproduces what Zotero's merge leaves behind**
  for everything checked: the `dc:replaces` relation, trash state, moved notes (trashed ones
  too), tags, collections, related-item links, attachments and annotations. Our existing
  `LocalApiWriter.patch_item` was enough for every step.
- **Old keys keep resolving.** Zotero records a merge as `dc:replaces <old item URI>` on the
  kept item. Word/LibreOffice integration (`integration.js`) and note citations
  (`editorInstance.js`) find the kept item through
  `Zotero.Relations.getByPredicateAndObject('item', 'dc:replaces', uri)`. The spike checked that
  lookup, not a real word-processor document.
- **Item URIs can be built without the bridge.** For an unsynced library the URI is
  `http://zotero.org/users/local/<localUserKey>/items/<KEY>`; the key came from the `settings`
  table (`setting='account'`, `key='localUserKey'`) of a copy of `zotero.sqlite` and matched
  `Zotero.URI.getItemURI` exactly. A synced library uses `users/<userID>`; **not tested**. A
  wrong prefix fails silently: the relation is stored but resolves nothing.
- **Better BibTeX keeps the old citekey only on the deprecated path.** Its "merge citation keys"
  option (`extraMergeCitekeys`, off by default) patches `Zotero.Items.merge`. Since Zotero 9 the
  Duplicate Items pane calls `mergeItems.mjs` directly, and calling that function wrote no alias
  even with the option on. The pane itself was not clicked. A local-API merge must write the
  alias (`tex.ids` in Extra) itself.
- **Not atomic, not undoable by untrash.** See [Limits](#limits).

## The three routes

| Route | How | Zotero | `dc:replaces` resolves | Better BibTeX alias written |
|---|---|---|---|---|
| A | debug-bridge: `Zotero.Items.merge` (deprecated shim) | any with the bridge | yes | yes (`tex.ids`) |
| B | debug-bridge: `mergeItems()` from `chrome://zotero/content/mergeItems.mjs` (what the pane calls, Zotero 9+) | 9+ | yes | no |
| C | local API `PATCH`es only | 10+ | yes | no (ours to add) |

The debug bridge is being retired (ROADMAP M8), and local API writes need Zotero 10, so on Zotero 9
routes A/B are the only option.

## What Zotero's merge does (10.0.9 source, `mergeItems.mjs`)

1. PDF attachments: an attachment of the other item is merged into one of the kept item's if the
   MD5 matches, else if a hash of its 50 most common words matches. Each kept attachment absorbs
   at most one, in the other item's child order. Different content types or link modes, or both
   having embedded annotations, keep both. Merging moves annotations, sets `dc:replaces` on the
   kept attachment and trashes the other.
2. Web attachments: matched by title (and URL); other attachments are moved.
3. Child notes are moved, with item keys inside the note replaced by `Zotero.Notes.replaceItemKey`.
4. Relations are copied to the kept item; relations elsewhere in the library that point at the
   old item are repointed; `dc:replaces <old URI>` is added.
5. Collections and tags are added to the kept item; the kept item gets the earliest `dateAdded`.
6. The old item is trashed. One transaction, one undo-history entry.

Field values are not merged: the pane lets the user choose field versions before calling merge.
Restoring an item from the trash removes every `dc:replaces` pointing at it (`item.js`, save of
`deleted: false`).

## Observed (Zotero 10.0.8)

Run 1, item-level fixture (child note, tag, collection, related item R → old item):

| Check | A | B | C |
|---|---|---|---|
| `dc:replaces` lookup finds the kept item | yes | yes | yes |
| old item trashed | yes | yes | yes |
| note, tags, collection on the kept item | yes | yes | yes |
| R's `dc:relation` repointed to the kept item | yes | yes | yes |
| Better BibTeX alias in Extra | `tex.ids= <old key>` | empty | empty |
| restoring the old item removes `dc:replaces` | — | — | yes (note, tags, collection and R stay moved) |

Run 2, attachment fixture (kept item: `a.pdf`; old item: `b.pdf` byte-identical to `a.pdf` with a
highlight annotation, `c.pdf` with the same text but different bytes, a note linking to the old
item, a trashed note):

- **B (Zotero):** merged `c.pdf` into `a.pdf` on the text hash (trashed it) and moved the
  byte-identical `b.pdf` across as a second attachment, because `a.pdf` had already absorbed one.
  The annotation stayed on `b.pdf`. The `zotero://select` link in the note was not rewritten.
- **C (local API):** with a rule of "byte-identical wins", annotation moved to `a.pdf` with a
  `parentItem` PATCH, `dc:replaces` set on `a.pdf`, `b.pdf` trashed, `c.pdf` reparented, both
  notes moved, the note link rewritten, `dateAdded` set. Nine PATCHes, all 204.
- Reading the kept item back over the local API shows `dc:replaces`, and a later unrelated
  PATCH (Extra) keeps it.

## Limits

- **No transaction.** Route C is a sequence of PATCHes; a failure midway leaves a half-merged
  library. A plan must record each step and be safe to resume or roll back.
- **Untrash is not an undo.** It drops `dc:replaces` but leaves moved children, tags, collections
  and repointed relations. A real undo needs the pre-merge state recorded in the plan.
- **The local API does not give everything needed:** linked-file attachments have no `md5` in
  item JSON, and `items/<attachment>/children` did not list annotations. Byte hashes come from
  our own index; annotations from the `zotero.sqlite` copy.
- **Not tested:** synced libraries (URI form), group libraries, My Publications, PDF-embedded
  annotations, web attachments, notes with embedded citations, a real Word/LibreOffice document,
  clicking the Duplicate Items pane, Zotero versions other than 10.0.8.

## Implications for #134

1. Detection and the choice of which item to keep are read-only and deterministic (DOI/ISBN
   first, then title/year/first author; keep by a fixed rule such as indexed verified PDF, cited
   citekey, metadata completeness, oldest `dateAdded`). Agents judge only what the rule can't:
   preprint vs. published version, errata, editions.
2. A merge plan row names the kept item, the folded items, the attachment decisions and the
   evidence, and is applied only after approval, through route C, writing the Better BibTeX alias
   and recording the pre-merge state.
3. After applying, the index must be refreshed: attachments change parent keys.

## Reproducing

The spike scripts ran inside the container in `serve` mode (`docker exec -i <container> python -`),
creating synthetic items through the debug bridge as setup only and authorizing the local API
with the same dialog stub as `tests/test_live_zotero_local_api_writes.py`. They were not added to
the repository; turning them into a live test is part of implementing route C.
