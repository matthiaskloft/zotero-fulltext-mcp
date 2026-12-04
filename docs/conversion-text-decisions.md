# Conversion text decisions

Decisions about what the primary extractor's text contains, and what the index does to it, made
for issue #79 and backed by a measurement on a real library. Only aggregate counts are recorded
here; no paper text, keys or paths.

## Page offsets

`pymupdf4llm.to_markdown(..., page_chunks=True)` returns one string per page. Without
`page_chunks`, the output is exactly those strings concatenated with no separator, so splitting
by page changes nothing. The converter then makes one change per page: it drops the picture text
pymupdf 2.x writes after each formula image (see below), and the stored Markdown is the filtered
pages concatenated in order. `tests/test_extract_markdown.py` checks both steps on the committed
OCR corpus PDF, and checks that the per-page lengths add up to the whole output. pymupdf 2.2 is
the version this was verified on; an upgrade that breaks it fails that test.

### Formula picture text

From 2.x, pymupdf's Markdown writer follows each formula image with the text it read inside the
formula's box, between `<!-- Start of picture text -->` and `<!-- End of picture text -->`, as
it does for pictures. In 1.x only pictures got this block. Formula text read this way is
garbled notation, and the marker is what the image classifier takes as proof of a figure, so
every equation would be sent to the figure prompt. `drop_formula_picture_text` in
`_extract_markdown.py` removes the block from each box the extractor labels `formula`, using the
page's `page_boxes` offsets, and keeps the image link. Pictures keep their picture text.

Pages are physical, 1-based indices into the PDF file. Printed journal page numbers are a
separate concern (the `pages` metadata field).

## Header and footer removal: unchanged

pymupdf4llm's defaults (`header=True, footer=True`) keep running headers and footers. A sample of
12 randomly chosen papers from a library of about 2,000, converted with and without
`header=False, footer=False` (11 converted; one failed for an unrelated console-encoding reason
in the measurement script):

- Every paper lost lines, 2 to 956 per paper. No line was ever added.
- Most removed lines are page furniture: page numbers, running heads (journal name and issue,
  author names, book or chapter titles), copyright lines, and repository download banners
  repeated on every page.
- Some removed lines are real content: a bold appendix heading, a footnote, and a full body
  sentence at the top of a book chapter page.

Because removal deletes real text in a small sample, the default is not switched. Page furniture
adds noise to search but does not hide anything; deleting a sentence hides it permanently, and
nothing tells the reader it is gone. To revisit, compare a larger sample and check whether the
lost content follows a pattern that a narrower rule could keep.

## Normalization for indexing: hyphenation not added; compatibility characters normalized for search

Search normalization (#138, see "Search normalization" in `data-dictionary.md`) now folds
compatibility characters (ligatures, sub- and superscripts, full-width forms) and splits CJK text,
but only in the FTS columns: stored text, offsets and snippets keep the source characters. The
ligature finding below stands as a count; what changed is that the transform no longer touches
stored text, so rarity is no longer a reason to skip it. The hyphenation decision is unchanged.

Measured for #138 on the same library's current index (2,166 records, 384,006 chunks), building
the index from the same JSONL with and without normalization:

| Characters | Records | Occurrences |
| --- | ---: | ---: |
| Any text NFKC changes (also no-break spaces and similar) | 1,526 | |
| Sub- and superscript digits and letters | 52 | 1,086 |
| Ligatures (U+FB00 to U+FB06) | 3 | 5,324 |
| Full-width ASCII forms | 7 | 91 |
| CJK (Han, kana, Hangul) | 45 | 19,053 |

- Index file: +0.01% (2,184,269,824 to 2,184,478,720 bytes); build time 267 s to 284 s.
- Search latency (`benchmarks/latency.py`, two rounds): median 191 to 219 ms and 213 to 219 ms,
  p95 equal within noise (dominated by the stopword query `the`, about 15 s on both). The
  snippet mapping takes under 0.3% of search time in a profile.
- Top-10 results for the 15 latency and control queries are identical, snippets included. Only
  a query containing a ligature (2 to 10 hits) and `R²` (now also matching `R2`) change.
- The library holds little CJK text, so the CJK cost was measured on synthetic text (100
  records of random Han sentences, 800,586 characters): the index grows from 11.1 to 27.3 MB
  and its build from 0.6 to 3.3 s, because each CJK character becomes about one token instead
  of a whole run being one. Latin-only synthetic text is unchanged in size and build time.

### Earlier measurement (#79): not added

Measured on the full text of the same library's current index (2,033 records):

| Problem | Records affected | Occurrences |
| --- | ---: | ---: |
| Ligature characters (U+FB00 to U+FB06) | 2 | 5,255 |
| Lowercase, `-`, line break, lowercase | 7 | 1,726 |
| Lowercase, `-`, space, lowercase | 1,019 | 31,833 |

- **Ligatures** are concentrated in 2 records. Too rare to justify an indexing transform.
- **Hyphen at a line break** barely occurs, because pymupdf4llm joins the lines of a paragraph
  with a space, not a newline. The matches it does find are mostly code listings.
- **Hyphen then space** is the form a line-break split takes in this extractor's output, and it
  is common. But in a random sample of 153 matches almost all are legitimate: suspended compounds
  (`Denk- und`, `short- and`, `self- or`; the most frequent following words are `und`, `oder`,
  `and`, `bzw`, `or`) and real hyphenated compounds broken at the line end (`self- report`,
  `cross- sectional`). Joining them would produce non-words (`selfreport`, `Denkund`). Without a
  dictionary, a rule cannot tell `be- yond` from `self- report`, and the real word splits are a
  small minority. The FTS tokenizer already splits `self- report` and `self-report` into the same
  two tokens, so leaving the text alone loses nothing for real compounds.

So the indexed text stays identical to the stored text, apart from the existing image-link
blanking. Revisit this if embeddings (#1) prove sensitive to word splits, ideally with a
dictionary-backed rule.
