"""Zotero version detection, the support policy, and the schema reads across supported majors.

The fixtures are hand-written, minimal databases: only the tables and columns this package reads,
plus the columns each Zotero major added to those tables, and the version stamps that release's
`schema.js` writes. They were checked against Zotero's own `resource/schema/userdata.sql` for
7.0.32, 8.0.5, 9.0.6 and 10.0.9, but copy none of it. `itemAnnotations`, `users` and
`groupItems` were checked against the same four releases; 10.x added the two normalized columns.
"""

from __future__ import annotations

import contextlib
import sqlite3
import tempfile
import unittest
from pathlib import Path

from zotero_pdf_text import ingestion, zotero_db, zotero_metadata
from zotero_pdf_text.cli import _check_zotero_version
from zotero_pdf_text.library import load_attachment_inventory_with_version
from zotero_pdf_text.zotero_version import (
    NEWER_THAN_VERIFIED,
    NEWEST_VERIFIED_COMPATIBILITY,
    NEWEST_VERIFIED_RELEASE,
    NEWEST_VERIFIED_USERDATA,
    OLDER_THAN_SUPPORTED,
    OLDEST_SUPPORTED_USERDATA,
    SUPPORTED,
    UNKNOWN,
    read_zotero_db_version,
    read_zotero_db_version_at,
)

# release -> (userdata schema, compatibility), as each release stamps a database it opens.
RELEASES: dict[str, tuple[int, int]] = {
    "7.0.32": (123, 7),
    "8.0.5": (123, 7),
    "9.0.6": (125, 7),
    "10.0.9": (131, 9),
}


def _major(release: str) -> int:
    return int(release.split(".", 1)[0])


def build_zotero_db(path: Path, release: str, *, stamp: bool = True) -> None:
    """A minimal database shaped like `release`'s, holding one article with a linked PDF."""
    major = _major(release)
    client_version = "clientVersion INT NOT NULL DEFAULT 0," if major >= 10 else ""
    value_normalized = ", valueNormalized TEXT" if major >= 10 else ""
    last_read = "lastRead INT," if major >= 9 else ""
    name_normalized = ", nameNormalized TEXT" if major >= 10 else ""
    creator_normalized = (
        "firstNameNormalized TEXT, lastNameNormalized TEXT," if major >= 10 else ""
    )
    annotation_normalized = (
        "textNormalized TEXT," if major >= 10 else "",
        "commentNormalized TEXT," if major >= 10 else "",
    )
    with contextlib.closing(sqlite3.connect(path)) as con:
        con.executescript(
            f"""
            CREATE TABLE settings (setting TEXT, key TEXT, value, PRIMARY KEY (setting, key));
            CREATE TABLE version (schema TEXT PRIMARY KEY, version INT NOT NULL);
            CREATE TABLE itemTypesCombined (
                itemTypeID INT NOT NULL PRIMARY KEY, typeName TEXT NOT NULL,
                display INT DEFAULT 1 NOT NULL, custom INT NOT NULL);
            CREATE TABLE fieldsCombined (
                fieldID INT NOT NULL PRIMARY KEY, fieldName TEXT NOT NULL, label TEXT,
                fieldFormatID INT, custom INT NOT NULL);
            CREATE TABLE fields (fieldID INTEGER PRIMARY KEY, fieldName TEXT, fieldFormatID INT);
            CREATE TABLE items (
                itemID INTEGER PRIMARY KEY, itemTypeID INT NOT NULL,
                dateAdded TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                dateModified TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                clientDateModified TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                libraryID INT NOT NULL,
                key TEXT NOT NULL, version INT NOT NULL DEFAULT 0, {client_version}
                synced INT NOT NULL DEFAULT 0);
            CREATE TABLE itemDataValues (valueID INTEGER PRIMARY KEY, value UNIQUE{value_normalized});
            CREATE TABLE itemData (itemID INT, fieldID INT, valueID, PRIMARY KEY (itemID, fieldID));
            CREATE TABLE itemAttachments (
                itemID INTEGER PRIMARY KEY, parentItemID INT, linkMode INT, contentType TEXT,
                charsetID INT, path TEXT, syncState INT DEFAULT 0, storageModTime INT,
                storageHash TEXT, {last_read} lastProcessedModificationTime INT);
            CREATE TABLE creators (
                creatorID INTEGER PRIMARY KEY, firstName TEXT, lastName TEXT, fieldMode INT,
                {creator_normalized} UNIQUE (lastName, firstName, fieldMode));
            CREATE TABLE creatorTypes (creatorTypeID INTEGER PRIMARY KEY, creatorType TEXT);
            CREATE TABLE itemCreators (
                itemID INT NOT NULL, creatorID INT NOT NULL, creatorTypeID INT NOT NULL DEFAULT 1,
                orderIndex INT NOT NULL DEFAULT 0,
                PRIMARY KEY (itemID, creatorID, creatorTypeID, orderIndex));
            CREATE TABLE tags (tagID INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE{name_normalized});
            CREATE TABLE itemTags (
                itemID INT NOT NULL, tagID INT NOT NULL, type INT NOT NULL,
                PRIMARY KEY (itemID, tagID));
            CREATE TABLE deletedItems (
                itemID INTEGER PRIMARY KEY, dateDeleted DEFAULT CURRENT_TIMESTAMP NOT NULL);
            CREATE TABLE itemAnnotations (
                itemID INTEGER PRIMARY KEY, parentItemID INT NOT NULL, type INTEGER NOT NULL,
                authorName TEXT, text TEXT, {annotation_normalized[0]} comment TEXT,
                {annotation_normalized[1]} color TEXT, pageLabel TEXT, sortIndex TEXT NOT NULL,
                position TEXT NOT NULL, isExternal INT NOT NULL);
            CREATE TABLE users (userID INTEGER PRIMARY KEY, name TEXT NOT NULL);
            CREATE TABLE groupItems (
                itemID INTEGER PRIMARY KEY, createdByUserID INT, lastModifiedByUserID INT);

            INSERT INTO itemTypesCombined VALUES (1, 'journalArticle', 1, 0), (2, 'attachment', 1, 0);
            INSERT INTO fieldsCombined VALUES (1, 'title', NULL, NULL, 0), (2, 'DOI', NULL, NULL, 0);
            INSERT INTO fields VALUES (1, 'title', NULL), (2, 'DOI', NULL);
            INSERT INTO creatorTypes VALUES (1, 'author');
            INSERT INTO items (itemID, itemTypeID, libraryID, key) VALUES
                (1, 1, 1, 'AAAA1111'), (2, 2, 1, 'BBBB2222');
            INSERT INTO itemDataValues (valueID, value) VALUES (1, 'A Synthetic Title'), (2, '10.1234/abc');
            INSERT INTO itemData VALUES (1, 1, 1), (1, 2, 2);
            INSERT INTO creators (creatorID, firstName, lastName, fieldMode) VALUES (1, 'Ann', 'Example', 0);
            INSERT INTO itemCreators VALUES (1, 1, 1, 0);
            INSERT INTO tags (tagID, name) VALUES (1, 'synthetic');
            INSERT INTO itemTags VALUES (1, 1, 0);
            INSERT INTO itemAttachments (itemID, parentItemID, linkMode, contentType, path)
                VALUES (2, 1, 2, 'application/pdf', 'attachments:example/paper.pdf');
            """
        )
        if stamp:
            userdata, compatibility = RELEASES[release]
            con.execute("INSERT INTO settings VALUES ('client', 'lastVersion', ?)", (release,))
            con.executemany(
                "INSERT INTO version VALUES (?, ?)",
                [("userdata", userdata), ("compatibility", compatibility)],
            )
        con.commit()


def _stamped(userdata: int | None, compatibility: int | None) -> sqlite3.Connection:
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE settings (setting TEXT, key TEXT, value, PRIMARY KEY (setting, key))")
    con.execute("CREATE TABLE version (schema TEXT PRIMARY KEY, version INT NOT NULL)")
    if userdata is not None:
        con.execute("INSERT INTO version VALUES ('userdata', ?)", (userdata,))
    if compatibility is not None:
        con.execute("INSERT INTO version VALUES ('compatibility', ?)", (compatibility,))
    return con


class SupportedReleaseTests(unittest.TestCase):
    """Every read this package makes, against each supported major's table shape."""

    def test_every_read_works_on_every_supported_release(self) -> None:
        for release in RELEASES:
            with self.subTest(release=release), tempfile.TemporaryDirectory() as tmp:
                db = Path(tmp) / "zotero.sqlite"
                build_zotero_db(db, release)

                records = zotero_db.load_attachment_records(db)
                self.assertEqual([r.attachment_key for r in records], ["BBBB2222"])
                self.assertEqual(records[0].doi, "10.1234/abc")
                self.assertEqual(records[0].creators, ["Ann Example"])
                self.assertEqual(zotero_db.find_item_by_doi("10.1234/abc", db), "AAAA1111")
                self.assertEqual(
                    zotero_db.check_pdf_attachment("AAAA1111", db)["attachments"][0]["key"], "BBBB2222"
                )
                # The fixture's PDF is not on disk, so its parent counts as having a stale one.
                [candidate] = zotero_db.load_items_without_pdf_attachment(db, Path(tmp))
                self.assertEqual(candidate.parent_key, "AAAA1111")
                self.assertTrue(candidate.had_stale_attachment)
                metadata = zotero_metadata.load_parent_metadata(db)
                self.assertEqual(metadata["AAAA1111"]["tags"][0]["name"], "synthetic")
                self.assertEqual(
                    [item.zotero_parent_key for item in ingestion.load_existing_items(db)], ["AAAA1111"]
                )

    def test_each_release_is_detected_and_supported(self) -> None:
        for release, (userdata, compatibility) in RELEASES.items():
            with self.subTest(release=release), tempfile.TemporaryDirectory() as tmp:
                db = Path(tmp) / "zotero.sqlite"
                build_zotero_db(db, release)
                version = read_zotero_db_version_at(db)
                self.assertEqual(version.last_opened_by, release)
                self.assertEqual(version.userdata_schema, userdata)
                self.assertEqual(version.compatibility, compatibility)
                self.assertEqual(version.status, SUPPORTED)
                self.assertIsNone(version.warning)

    def test_the_inventory_reports_the_version_from_the_same_copy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "zotero.sqlite"
            build_zotero_db(db, "10.0.9")
            inventory, version = load_attachment_inventory_with_version(db)
        self.assertEqual(list(inventory), ["BBBB2222"])
        self.assertEqual(version["last_opened_by"], "10.0.9")
        self.assertEqual(version["status"], SUPPORTED)
        self.assertEqual(
            set(version), {"last_opened_by", "userdata_schema", "compatibility", "status", "warning", "deprecation"}
        )


class SchemaDriftGuardTests(unittest.TestCase):
    """Raising the verified ceiling is a deliberate act: it needs a fixture for that release."""

    def test_the_newest_fixture_is_the_newest_verified_release(self) -> None:
        newest = max(RELEASES, key=lambda r: tuple(int(p) for p in r.split(".")))
        self.assertEqual(newest, NEWEST_VERIFIED_RELEASE)
        self.assertEqual(
            RELEASES[newest], (NEWEST_VERIFIED_USERDATA, NEWEST_VERIFIED_COMPATIBILITY)
        )

    def test_the_oldest_fixture_is_the_oldest_supported_schema(self) -> None:
        self.assertEqual(min(u for u, _ in RELEASES.values()), OLDEST_SUPPORTED_USERDATA)


class ClassificationTests(unittest.TestCase):
    def test_a_newer_userdata_schema_warns(self) -> None:
        version = read_zotero_db_version(_stamped(NEWEST_VERIFIED_USERDATA + 1, 9))
        self.assertEqual(version.status, NEWER_THAN_VERIFIED)
        self.assertIn(str(NEWEST_VERIFIED_USERDATA + 1), version.warning or "")

    def test_a_newer_compatibility_level_warns_even_on_a_known_schema(self) -> None:
        version = read_zotero_db_version(_stamped(NEWEST_VERIFIED_USERDATA, 10))
        self.assertEqual(version.status, NEWER_THAN_VERIFIED)

    def test_a_pre_zotero_7_schema_is_older_than_supported(self) -> None:
        version = read_zotero_db_version(_stamped(OLDEST_SUPPORTED_USERDATA - 1, 6))
        self.assertEqual(version.status, OLDER_THAN_SUPPORTED)
        self.assertIn("Zotero 7", version.warning or "")

    def test_missing_stamps_are_unknown_not_an_error(self) -> None:
        self.assertEqual(read_zotero_db_version(_stamped(None, None)).status, UNKNOWN)
        empty = read_zotero_db_version(sqlite3.connect(":memory:"))
        self.assertEqual(empty.status, UNKNOWN)
        self.assertIsNone(empty.last_opened_by)

    def test_an_unstamped_release_shape_is_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "zotero.sqlite"
            build_zotero_db(db, "10.0.9", stamp=False)
            self.assertEqual(read_zotero_db_version_at(db).status, UNKNOWN)


class SetupCheckTests(unittest.TestCase):
    """`check-setup` reports the version as a warning-only check, never a failure."""

    def test_a_supported_database_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "zotero.sqlite"
            build_zotero_db(db, "9.0.6")
            result = _check_zotero_version(db)
        self.assertEqual(result.name, "zotero_version")
        self.assertTrue(result.ok)
        self.assertFalse(result.required)
        self.assertIn("last opened by 9.0.6", result.detail)

    def test_a_newer_database_warns_without_failing_setup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "zotero.sqlite"
            build_zotero_db(db, "10.0.9")
            with contextlib.closing(sqlite3.connect(db)) as con:
                con.execute("UPDATE version SET version = 999 WHERE schema = 'userdata'")
                con.commit()
            result = _check_zotero_version(db)
        self.assertFalse(result.ok)
        self.assertFalse(result.required)
        self.assertIn("newer than the newest one this package has verified", result.detail)

    def test_an_empty_file_is_reported_not_raised(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "zotero.sqlite"
            db.write_bytes(b"")
            result = _check_zotero_version(db)
        self.assertFalse(result.ok)
        self.assertFalse(result.required)


if __name__ == "__main__":
    unittest.main()
