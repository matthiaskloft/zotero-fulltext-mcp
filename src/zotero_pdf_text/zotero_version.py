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
from datetime import date, datetime, timedelta, timezone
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

# Support policy (docs/zotero-compatibility.md#support-policy). Reads cover the newest
# READ_WINDOW Zotero majors, writes the newest WRITE_WINDOW, each live-tested in CI. A major that
# drops out of a window stays until GRACE_DAYS after the release that pushed it out, is then
# announced as deprecated for one release of this package, and removed in the next.
# ZOTERO_MAJORS is the single record of these decisions: change support only by editing it,
# with the maintainer's approval. tests/test_zotero_support_policy.py checks it against the rule.
READ_WINDOW = 3
WRITE_WINDOW = 2
GRACE_DAYS = 183
DEPRECATED = "deprecated"
DROPPED = "dropped"


@dataclass(frozen=True)
class MajorSupport:
    major: int
    first_release: date  # the x.0.0 tag in github.com/zotero/zotero
    reads: str  # SUPPORTED, DEPRECATED or DROPPED
    writes: str


ZOTERO_MAJORS: tuple[MajorSupport, ...] = (
    MajorSupport(7, date(2024, 8, 9), reads=DEPRECATED, writes=DEPRECATED),
    MajorSupport(8, date(2026, 1, 21), reads=SUPPORTED, writes=DEPRECATED),
    MajorSupport(9, date(2026, 4, 10), reads=SUPPORTED, writes=SUPPORTED),
    MajorSupport(10, date(2026, 8, 17), reads=SUPPORTED, writes=SUPPORTED),
)

WRITE_COMMANDS = "zotero-write apply, link-pdf, import-doi and find-pdf"


@dataclass(frozen=True)
class ZoteroDbVersion:
    # The release string of the last Zotero that opened this database, not necessarily the one
    # running now: a database copied from another machine keeps that machine's stamp.
    last_opened_by: str | None
    userdata_schema: int | None
    compatibility: int | None
    status: str
    warning: str | None
    # Set when the policy has announced the end of support for this release's major.
    deprecation: str | None = None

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
    release = str(last_opened_by) if last_opened_by is not None else None
    status, warning = classify(userdata, compatibility)
    deprecation = None
    support = major_support(release)
    if status == SUPPORTED and support is not None:
        if support.reads == DROPPED:
            status, warning = OLDER_THAN_SUPPORTED, (
                f"This database was last opened by Zotero {release}; Zotero {support.major} is no "
                "longer supported. Update Zotero."
            )
        else:
            deprecation = deprecation_notice(support)
    return ZoteroDbVersion(
        last_opened_by=release,
        userdata_schema=userdata,
        compatibility=compatibility,
        status=status,
        warning=warning,
        deprecation=deprecation,
    )


def major_support(release: str | None) -> MajorSupport | None:
    """The policy entry for a release string such as "8.0.5", or None if unknown."""
    try:
        major = int(str(release).split(".", 1)[0])
    except ValueError:
        return None
    return next((entry for entry in ZOTERO_MAJORS if entry.major == major), None)


def earliest_drop(major: int, window: int) -> date | None:
    """When the policy first allows dropping `major` from a window of the newest `window` majors.

    None while `major` is inside the window. The date is the release that pushed it out plus
    GRACE_DAYS.
    """
    newer = sorted((entry for entry in ZOTERO_MAJORS if entry.major > major), key=lambda entry: entry.major)
    if len(newer) < window:
        return None
    return newer[window - 1].first_release + timedelta(days=GRACE_DAYS)


def _ends(major: int, window: int) -> str:
    when = earliest_drop(major, window)
    if when is None:
        return "a later release of this package"
    if when <= today():
        return "the next release of this package"
    return f"the first release of this package on or after {when.isoformat()}"


def today() -> date:
    """The policy's calendar day, in UTC so CI and every machine agree on a boundary date."""
    return datetime.now(timezone.utc).date()


def deprecation_notice(support: MajorSupport) -> str | None:
    """What has ended or will end for this major, or None when it is fully supported."""
    if support.reads == SUPPORTED and support.writes == SUPPORTED:
        return None
    parts = []
    if support.reads == DEPRECATED:
        parts.append(f"Support for Zotero {support.major} is deprecated and ends with "
                     f"{_ends(support.major, READ_WINDOW)}.")
    if support.writes == DEPRECATED and not (
        support.reads == DEPRECATED
        and earliest_drop(support.major, WRITE_WINDOW) == earliest_drop(support.major, READ_WINDOW)
    ):
        reading = " Reading stays supported." if support.reads == SUPPORTED else ""
        parts.append(f"Writes on Zotero {support.major} ({WRITE_COMMANDS}) are deprecated and end with "
                     f"{_ends(support.major, WRITE_WINDOW)}.{reading}")
    if support.writes == DROPPED:
        parts.append(f"Writes on Zotero {support.major} ({WRITE_COMMANDS}) are no longer supported.")
    return " ".join(parts + ["Update Zotero."])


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
