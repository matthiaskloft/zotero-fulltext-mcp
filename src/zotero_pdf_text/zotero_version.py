"""Which Zotero last opened a database, and whether this package has verified that schema.

Zotero stamps its own database: `settings` row (`client`, `lastVersion`) holds the release string
of the last client that opened it, and the `version` table holds the `userdata` schema step and
the `compatibility` level that older clients refuse to open past. Both are written by
`chrome/content/zotero/xpcom/schema.js` in every release from 7.0 to 10.0.9.

The release string is reported as-is. Support is judged on the schema numbers alone, because
they are what the SQL in this package depends on and because several releases share one
userdata step (7.0.x and 8.0.x both stamp 123), so the step cannot name a release.
"""

from __future__ import annotations

import contextlib
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path

# Verified against Zotero's own schema files: every read in this package runs against databases
# built from the userdata/system schema of 7.0.32 (userdata 123), 8.0.5 (123), 9.0.6 (125) and
# 10.0.9 (131). Raise these only after repeating that check against the newer release.
OLDEST_SUPPORTED_USERDATA = 123
NEWEST_VERIFIED_USERDATA = 131
NEWEST_VERIFIED_COMPATIBILITY = 9
NEWEST_VERIFIED_RELEASE = "10.0.9"

SUPPORTED = "supported"
NEWER_THAN_VERIFIED = "newer_than_verified"
OLDER_THAN_SUPPORTED = "older_than_supported"
UNKNOWN = "unknown"


@dataclass(frozen=True)
class ZoteroDbVersion:
    # The release string of the last Zotero that opened this database, not necessarily the one
    # running now: a database copied from another machine keeps that machine's stamp.
    last_opened_by: str | None
    userdata_schema: int | None
    compatibility: int | None
    status: str
    warning: str | None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def read_zotero_db_version(con: sqlite3.Connection) -> ZoteroDbVersion:
    """Read Zotero's own version stamps from an open connection. Never raises for a bad schema."""
    last_opened_by = _scalar(
        con, "SELECT value FROM settings WHERE setting = 'client' AND key = 'lastVersion'"
    )
    userdata = _as_int(_scalar(con, "SELECT version FROM version WHERE schema = 'userdata'"))
    compatibility = _as_int(
        _scalar(con, "SELECT version FROM version WHERE schema = 'compatibility'")
    )
    status, warning = classify(userdata, compatibility)
    return ZoteroDbVersion(
        last_opened_by=str(last_opened_by) if last_opened_by is not None else None,
        userdata_schema=userdata,
        compatibility=compatibility,
        status=status,
        warning=warning,
    )


def classify(userdata: int | None, compatibility: int | None) -> tuple[str, str | None]:
    if userdata is None:
        return UNKNOWN, (
            "Zotero's database records no userdata schema version, so it cannot be matched "
            "against the versions this package supports."
        )
    if userdata > NEWEST_VERIFIED_USERDATA or (
        compatibility is not None and compatibility > NEWEST_VERIFIED_COMPATIBILITY
    ):
        return NEWER_THAN_VERIFIED, (
            f"This Zotero database (userdata schema {userdata}, compatibility "
            f"{compatibility}) is newer than the newest one this package has verified "
            f"(Zotero {NEWEST_VERIFIED_RELEASE}: {NEWEST_VERIFIED_USERDATA}, "
            f"{NEWEST_VERIFIED_COMPATIBILITY}). Reads usually keep working across Zotero "
            "releases; if one fails with an SQL error, report it with these numbers."
        )
    if userdata < OLDEST_SUPPORTED_USERDATA:
        return OLDER_THAN_SUPPORTED, (
            f"This Zotero database (userdata schema {userdata}) predates Zotero 7, the oldest "
            "supported release. Update Zotero."
        )
    return SUPPORTED, None


def read_zotero_db_version_at(db_path: Path) -> ZoteroDbVersion:
    """Read the version stamps from a snapshot copy made by `snapshot_for_reading`.

    Opens read-write, like `zotero_db.load_attachment_records`, so the copied `-wal` is
    replayed; never pass a user's live database.
    """
    with contextlib.closing(sqlite3.connect(db_path)) as con:
        return read_zotero_db_version(con)


def _scalar(con: sqlite3.Connection, sql: str) -> object:
    try:
        row = con.execute(sql).fetchone()
    except sqlite3.DatabaseError:
        # A missing `settings` or `version` table is a fact about the database, reported as an
        # unknown version rather than as a failed read of everything else.
        return None
    return row[0] if row else None


def _as_int(value: object) -> int | None:
    if not isinstance(value, (int, str)):
        return None
    try:
        return int(value)
    except ValueError:
        return None
