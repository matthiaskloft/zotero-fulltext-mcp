"""Fetch checksum-pinned public PDFs; originals remain in an ignored local cache."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "benchmarks" / "public_pdfs"

# An id names a file in the cache, so it may not name anything else: no separators, no leading dot,
# no "..". Ids arrive through pull requests to sources.json like any other contribution.
SOURCE_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")
SHA256_HEX = re.compile(r"[0-9a-f]{64}")

# Larger than any paper in the corpus by a wide margin; a response past this is not one of them.
MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024


def _check_id(source_id: object) -> str:
    if not isinstance(source_id, str) or not SOURCE_ID.fullmatch(source_id) or ".." in source_id:
        raise ValueError(f"invalid source id {source_id!r}: use letters, digits, '.', '_', '-' only")
    return source_id


def _check_url(url: object) -> str:
    parsed = urllib.parse.urlsplit(url) if isinstance(url, str) else None
    if parsed is None or parsed.scheme != "https" or not parsed.netloc:
        raise ValueError(f"invalid source url {url!r}: only https URLs are fetched")
    return url  # type: ignore[return-value]


def _source_problems(source: dict) -> list[str]:
    problems = []
    for check, value in ((_check_id, source.get("id")), (_check_url, source.get("url"))):
        try:
            check(value)
        except ValueError as error:
            problems.append(str(error))
    if not isinstance(source.get("sha256"), str) or not SHA256_HEX.fullmatch(source["sha256"]):
        problems.append(f"{source.get('id')!r}: sha256 must be 64 lowercase hex digits")
    return problems


def load_sources(path: Path = ROOT / "sources.json") -> list[dict]:
    """The manifest's sources, refused as a whole if any entry is malformed."""
    sources = json.loads(path.read_text(encoding="utf-8"))["sources"]
    problems = [problem for source in sources for problem in _source_problems(source)]
    seen: set[str] = set()
    for source in sources:
        if source.get("id") in seen:
            problems.append(f"duplicate source id {source['id']!r}")
        seen.add(source.get("id"))
    if problems:
        raise ValueError(f"{path}: " + "; ".join(problems))
    return sources


def _download(url: str) -> bytes:
    request = urllib.request.Request(_check_url(url), headers={"User-Agent": "zotero-pdf-text-corpus/1"})
    with urllib.request.urlopen(request, timeout=120) as response:
        data = response.read(MAX_DOWNLOAD_BYTES + 1)
    if len(data) > MAX_DOWNLOAD_BYTES:
        raise ValueError(f"{url}: response is larger than {MAX_DOWNLOAD_BYTES} bytes; not a corpus PDF")
    return data


def fetch(source: dict, cache: Path) -> Path:
    source_id = _check_id(source.get("id"))
    target = cache / f"{source_id}.pdf"
    if target.exists():
        data = target.read_bytes()
    else:
        data = _download(source.get("url"))  # type: ignore[arg-type]
        if not data.startswith(b"%PDF-"):
            raise ValueError(f"{source_id}: server returned no PDF; save it manually as {target} (see the source's note)")
    if hashlib.sha256(data).hexdigest() != source["sha256"]:
        raise ValueError(f"Checksum mismatch for {source_id}; review upstream changes before updating the manifest")
    if not target.exists():
        cache.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return target


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--id", action="append", help="Select source ID (repeatable); default: all")
    parser.add_argument("--cache", type=Path, default=ROOT / ".cache")
    args = parser.parse_args()
    sources = load_sources()
    known = {source["id"] for source in sources}
    if args.id and set(args.id) - known:
        parser.error(f"Unknown source IDs: {sorted(set(args.id) - known)}")
    failed = []
    for source in sources:
        if not args.id or source["id"] in args.id:
            try:
                print(fetch(source, args.cache))
            except (OSError, ValueError) as error:
                print(f"FAILED {error}")
                failed.append(source["id"])
    if failed:
        raise SystemExit(f"{len(failed)} source(s) not fetched: {', '.join(failed)}")


if __name__ == "__main__":
    main()
