"""Build the suite's fixture library: a synthetic Zotero database, linked PDFs, a published index.

The public PDFs come from the checksum-pinned cache (`tools/fetch_public_pdf_corpus.py`); the
synthetic paper is generated here, so no binary fixture is committed. Everything is written under
one temporary root, and the returned config is the only config the server under test ever sees.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import shutil
import sqlite3
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path

import pymupdf

from zotero_pdf_text.cli import main as cli_main

SUITE_DIR = Path(__file__).resolve().parent
REPO = SUITE_DIR.parents[1]
FIXTURE_FILE = SUITE_DIR / "fixture_library.json"
PUBLIC_SOURCES = REPO / "benchmarks" / "public_pdfs" / "sources.json"
PUBLIC_CACHE = REPO / "benchmarks" / "public_pdfs" / ".cache"


@dataclass(frozen=True)
class FixtureLibrary:
    root: Path
    config_path: Path
    db_path: Path
    attachment_keys: frozenset[str]
    pdf_sha256: dict[str, str]


def load_fixture_spec(path: Path = FIXTURE_FILE) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def fixture_attachment_keys(spec: dict | None = None) -> frozenset[str]:
    spec = spec or load_fixture_spec()
    return frozenset(paper["attachment_key"] for paper in spec["papers"])


def _public_pdf(source_id: str, cache: Path) -> Path:
    sources = json.loads(PUBLIC_SOURCES.read_text(encoding="utf-8"))
    entries = sources if isinstance(sources, list) else sources["sources"]
    (entry,) = [s for s in entries if s["id"] == source_id]
    path = cache / f"{source_id}.pdf"
    if not path.is_file():
        raise FileNotFoundError(
            f"{source_id}.pdf is not cached; run: python tools/fetch_public_pdf_corpus.py --id {source_id}"
        )
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != entry["sha256"]:
        raise ValueError(f"{source_id}.pdf does not match its pinned checksum; refetch it")
    return path


def _synthetic_pdf(pages: list[str], target: Path) -> None:
    doc = pymupdf.open()
    for text in pages:
        page = doc.new_page()
        page.insert_textbox(pymupdf.Rect(72, 72, page.rect.width - 72, page.rect.height - 72), text, fontsize=11)
    doc.save(target)
    doc.close()


def _write_zotero_db(path: Path, papers: list[dict], linked: Path) -> None:
    with contextlib.closing(sqlite3.connect(path)) as con, con:
        con.executescript(
            """
            CREATE TABLE items (itemID INTEGER PRIMARY KEY, key TEXT, itemTypeID INTEGER);
            CREATE TABLE itemAttachments (
                itemID INTEGER PRIMARY KEY, parentItemID INTEGER, linkMode INTEGER,
                contentType TEXT, path TEXT
            );
            CREATE TABLE deletedItems (itemID INTEGER PRIMARY KEY);
            CREATE TABLE itemTypesCombined (itemTypeID INTEGER PRIMARY KEY, typeName TEXT);
            CREATE TABLE fieldsCombined (fieldID INTEGER PRIMARY KEY, fieldName TEXT);
            CREATE TABLE itemData (itemID INTEGER, fieldID INTEGER, valueID INTEGER);
            CREATE TABLE itemDataValues (valueID INTEGER PRIMARY KEY, value TEXT);
            CREATE TABLE creatorTypes (creatorTypeID INTEGER PRIMARY KEY, creatorType TEXT);
            CREATE TABLE itemCreators (itemID INTEGER, creatorID INTEGER, creatorTypeID INTEGER, orderIndex INTEGER);
            CREATE TABLE creators (creatorID INTEGER PRIMARY KEY, firstName TEXT, lastName TEXT);
            CREATE TABLE tags (tagID INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE itemTags (itemID INTEGER, tagID INTEGER, type INTEGER);
            INSERT INTO itemTypesCombined VALUES (1, 'journalArticle'), (2, 'attachment');
            INSERT INTO fieldsCombined VALUES
                (1, 'title'), (2, 'DOI'), (3, 'citationKey'), (4, 'date'), (5, 'publicationTitle');
            INSERT INTO creatorTypes VALUES (1, 'author');
            """
        )
        value_id = creator_id = 0
        for n, paper in enumerate(papers):
            parent_id, attachment_id = 2 * n + 1, 2 * n + 2
            con.execute("INSERT INTO items VALUES (?, ?, 1)", (parent_id, paper["parent_key"]))
            fields = ((1, paper["title"]), (2, paper["doi"]), (3, paper["citation_key"]),
                      (4, paper["date"]), (5, paper["publication"]))
            for field_id, value in fields:
                if not value:
                    continue
                value_id += 1
                con.execute("INSERT INTO itemDataValues VALUES (?, ?)", (value_id, value))
                con.execute("INSERT INTO itemData VALUES (?, ?, ?)", (parent_id, field_id, value_id))
            for order, (first, last) in enumerate(paper["creators"]):
                creator_id += 1
                con.execute("INSERT INTO creators VALUES (?, ?, ?)", (creator_id, first, last))
                con.execute("INSERT INTO itemCreators VALUES (?, ?, 1, ?)", (parent_id, creator_id, order))
            con.execute("INSERT INTO items VALUES (?, ?, 2)", (attachment_id, paper["attachment_key"]))
            con.execute(
                "INSERT INTO itemAttachments VALUES (?, ?, 2, 'application/pdf', ?)",
                (attachment_id, parent_id, str(linked / f"{paper['attachment_key']}.pdf")),
            )


def _cli(config: Path, *args: str) -> str:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli_main([args[0], "--config", str(config), *args[1:]])
    if code != 0:
        raise RuntimeError(f"{args[0]} failed ({code}):\n{out.getvalue()}{err.getvalue()}")
    return out.getvalue()


def build(root: Path, *, cache: Path = PUBLIC_CACHE, spec: dict | None = None) -> FixtureLibrary:
    """Create the library under an empty `root` and publish its index."""
    spec = spec or load_fixture_spec()
    if root.exists() and any(root.iterdir()):
        raise FileExistsError(f"{root} is not empty")
    linked = root / "linked"
    output_root = root / "converted_text"
    linked.mkdir(parents=True)
    hashes: dict[str, str] = {}
    for paper in spec["papers"]:
        target = linked / f"{paper['attachment_key']}.pdf"
        if paper["source"] == "public_pdfs":
            shutil.copyfile(_public_pdf(paper["id"], cache), target)
            hashes[paper["attachment_key"]] = hashlib.sha256(target.read_bytes()).hexdigest()
        else:
            _synthetic_pdf(paper["pages"], target)
            # Generated bytes vary between runs (timestamps, IDs); the page text is what stays fixed.
            hashes[paper["attachment_key"]] = "text:" + hashlib.sha256("\f".join(paper["pages"]).encode()).hexdigest()
    _write_zotero_db(root / "zotero.sqlite", spec["papers"], linked)
    config = root / "config.json"
    config.write_text(json.dumps({
        "zotero_root": str(root),
        "zotero_data_directory": str(root),
        "linked_attachments": str(linked),
        "output_root": str(output_root),
    }), encoding="utf-8")
    _cli(config, "dry-run")
    _cli(config, "convert-new", "--workers", "1")
    return FixtureLibrary(root, config, output_root / "index" / "zotero_text_index.sqlite",
                          fixture_attachment_keys(spec), hashes)
