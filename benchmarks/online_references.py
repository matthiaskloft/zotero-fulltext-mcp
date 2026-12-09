"""Coverage of online reference lists for a sample of library DOIs (roadmap step S9, issue #302).

Samples DOIs from an ``index.jsonl``, asks OpenAlex (``referenced_works``) and Crossref
(``reference``) for each one's reference list, and counts how many references point at other
items of the same library. Writes nothing. Sends the sampled DOIs, and to OpenAlex every library
DOI (in batches of 50), to the two public APIs; add ``--openalex-key`` and ``--mailto`` only if
you choose to identify yourself to them.

    python benchmarks/online_references.py --corpus <output_root>/index/versions/<id>/index.jsonl \\
        [--n 20] [--seed 42] [--openalex-key KEY] [--mailto ADDRESS] [--json]

Item types come from the Zotero metadata the index build adds (`zotero_metadata.py`); records
without it are counted as ``(unknown)``, and a warning is printed when the whole sample is unknown.

Output contains years, item types and counts only: never DOIs, titles, keys or paths.
"""

from __future__ import annotations

import argparse
import json
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path

OPENALEX = "https://api.openalex.org/works"
CROSSREF = "https://api.crossref.org/works/"
BATCH = 50
USER_AGENT = "zotero-pdf-text-benchmark"


def _get(url: str, attempts: int = 3) -> dict:
    """GET JSON, retrying rate limits, server errors and network errors with backoff."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            if exc.code != 429 and exc.code < 500 or attempt == attempts - 1:
                raise
        except urllib.error.URLError:
            if attempt == attempts - 1:
                raise
        time.sleep(2 ** (attempt + 1))
    raise AssertionError("unreachable")


def _openalex(dois: list[str], select: str, key: str | None, mailto: str | None) -> list[dict]:
    params = {
        "filter": "doi:" + "|".join("https://doi.org/" + d for d in dois),
        "per_page": "100",
        "select": select,
    }
    if key:
        params["api_key"] = key
    if mailto:
        params["mailto"] = mailto
    return _get(OPENALEX + "?" + urllib.parse.urlencode(params, safe=":/|,"))["results"]


def _bare(doi: str | None) -> str:
    return (doi or "").lower().removeprefix("https://doi.org/")


def load_library(corpus: Path) -> dict[str, dict]:
    """One record per unique lower-cased DOI; the first attachment wins."""
    records: dict[str, dict] = {}
    with corpus.open(encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            doi = (rec.get("doi") or "").strip().lower()
            if doi:
                records.setdefault(doi, rec)
    return records


def run(corpus: Path, n: int, seed: int, key: str | None, mailto: str | None) -> dict:
    library = load_library(corpus)
    dois = sorted(library)
    sample = random.Random(seed).sample(dois, min(n, len(dois)))

    library_ids: set[str] = set()
    for i in range(0, len(dois), BATCH):
        library_ids.update(w["id"] for w in _openalex(dois[i : i + BATCH], "id", key, mailto))
        time.sleep(0.15)

    openalex: dict[str, dict] = {}
    for i in range(0, len(sample), BATCH):
        for w in _openalex(sample[i : i + BATCH], "id,doi,referenced_works", key, mailto):
            openalex[_bare(w.get("doi"))] = w

    rows = []
    for doi in sample:
        work = openalex.get(doi)
        refs = work["referenced_works"] if work else None
        url = CROSSREF + urllib.parse.quote(doi)
        if mailto:
            url += "?" + urllib.parse.urlencode({"mailto": mailto})
        try:
            cr = _get(url)["message"].get("reference", [])
            cr_refs, cr_with_doi = len(cr), sum(1 for r in cr if r.get("DOI"))
        except urllib.error.HTTPError as exc:
            # 404: Crossref has no record, a real "no data". Anything else is a failed lookup.
            cr_refs = cr_with_doi = "not in Crossref" if exc.code == 404 else f"failed: HTTP {exc.code}"
        except urllib.error.URLError as exc:
            cr_refs = cr_with_doi = f"failed: {exc.reason}"
        rec = library[doi]
        rows.append({
            "year": rec.get("year"),
            "item_type": rec.get("item_type") or "(unknown)",
            "openalex_refs": None if refs is None else len(refs),
            "openalex_refs_in_library": None if refs is None else sum(r in library_ids for r in refs),
            "crossref_refs": cr_refs,
            "crossref_refs_with_doi": cr_with_doi,
        })
        time.sleep(0.3)

    def nonempty(value: object) -> bool:
        return isinstance(value, int) and value > 0

    by_type: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for r in rows:
        by_type[r["item_type"]][0] += 1
        by_type[r["item_type"]][1] += nonempty(r["openalex_refs"]) or nonempty(r["crossref_refs"])
    return {
        "library_dois": len(dois),
        "library_dois_in_openalex": len(library_ids),
        "sample": len(sample),
        "found_openalex": sum(r["openalex_refs"] is not None for r in rows),
        "nonempty_openalex": sum(nonempty(r["openalex_refs"]) for r in rows),
        "nonempty_crossref": sum(nonempty(r["crossref_refs"]) for r in rows),
        # Failed lookups (after retries) are not counted as empty lists: when this is above 0 the
        # Crossref and "either" counts are lower bounds, not measurements.
        "crossref_failed": sum(str(r["crossref_refs"]).startswith("failed") for r in rows),
        "nonempty_either": sum(nonempty(r["openalex_refs"]) or nonempty(r["crossref_refs"]) for r in rows),
        "links_in_library": sum(r["openalex_refs_in_library"] or 0 for r in rows),
        "nonempty_by_item_type": {t: {"sample": s, "nonempty": k} for t, (s, k) in sorted(by_type.items())},
        "rows": rows,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--corpus", type=Path, required=True, help="An index.jsonl with a doi field.")
    parser.add_argument("--n", type=int, default=20, help="DOIs to sample (default 20).")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--openalex-key", default=None, help="Optional OpenAlex API key.")
    parser.add_argument("--mailto", default=None, help="Optional contact address for both APIs.")
    parser.add_argument("--json", action="store_true", help="Print the result as JSON.")
    args = parser.parse_args()
    result = run(args.corpus, args.n, args.seed, args.openalex_key, args.mailto)
    if args.json:
        print(json.dumps(result, indent=2))
        return
    print(f"library DOIs {result['library_dois']}, found in OpenAlex {result['library_dois_in_openalex']}")
    print(
        f"sample {result['sample']}: OpenAlex found {result['found_openalex']}; reference list not empty in "
        f"OpenAlex {result['nonempty_openalex']}, Crossref {result['nonempty_crossref']}, "
        f"either {result['nonempty_either']}; links to library items {result['links_in_library']}"
    )
    if result["crossref_failed"]:
        print(
            f"  warning: {result['crossref_failed']} Crossref lookups failed after retries; "
            "the Crossref, 'either' and per-type counts are lower bounds"
        )
    if set(result["nonempty_by_item_type"]) == {"(unknown)"}:
        print("  warning: no item types in this index; rebuild it with Zotero metadata to split by type")
    for item_type, counts in result["nonempty_by_item_type"].items():
        print(f"  {item_type}: {counts['nonempty']}/{counts['sample']} not empty")
    print("year | item type | OpenAlex refs | in library | Crossref refs | with DOI")
    for r in result["rows"]:
        print(" | ".join(str(r[k]) for k in r))


if __name__ == "__main__":
    main()
