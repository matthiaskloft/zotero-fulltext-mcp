"""The Zotero support table (`zotero_version.ZOTERO_MAJORS`) follows the written support policy.

These tests are how the policy is enforced: they fail when the table claims support the rule does
not allow, when a write-supported major is not live-tested in CI, when a verified release is
missing from the table, and when a major's grace period has run out but it is still supported.
The last one fails on a date, not on a code change: it is the reminder to announce the
deprecation (see "Support policy" in docs/zotero-compatibility.md).
"""

from __future__ import annotations

import dataclasses
import re
import sqlite3
from datetime import date
from pathlib import Path

import pytest

from zotero_pdf_text import zotero_version as zv
from zotero_pdf_text.zotero_version import DEPRECATED, DROPPED, SUPPORTED, ZOTERO_MAJORS

ROOT = Path(__file__).resolve().parents[1]


def allowed(major: int, window: int, today: date) -> set[str]:
    """Statuses the policy allows for `major` in a window of the newest `window` majors."""
    when = zv.earliest_drop(major, window)
    if when is None:
        return {SUPPORTED}
    if today < when:
        return {SUPPORTED, DEPRECATED}
    return {DEPRECATED, DROPPED}


def test_majors_are_ordered_and_complete() -> None:
    majors = [entry.major for entry in ZOTERO_MAJORS]
    assert majors == sorted(majors) and majors == list(range(majors[0], majors[-1] + 1))
    releases = [entry.first_release for entry in ZOTERO_MAJORS]
    assert releases == sorted(releases)
    assert majors[-1] == int(zv.NEWEST_VERIFIED_RELEASE.split(".")[0]), (
        "add the newest verified Zotero major to ZOTERO_MAJORS"
    )


@pytest.mark.parametrize("entry", ZOTERO_MAJORS, ids=lambda e: f"zotero{e.major}")
def test_each_major_follows_the_rule(entry: zv.MajorSupport) -> None:
    today = zv.today()
    for kind, status, window in (("reads", entry.reads, zv.READ_WINDOW), ("writes", entry.writes, zv.WRITE_WINDOW)):
        ok = allowed(entry.major, window, today)
        assert status in ok, (
            f"Zotero {entry.major} {kind} is {status!r}, but the support policy allows {sorted(ok)} on "
            f"{today}. Follow 'Support policy' in docs/zotero-compatibility.md: announce the "
            "deprecation (or drop it after one release), with the maintainer's approval."
        )
    order = [SUPPORTED, DEPRECATED, DROPPED]
    assert order.index(entry.writes) >= order.index(entry.reads), "writes cannot outlive reads"


def _newest_release() -> tuple[date | None, str]:
    """The newest release's date and the CHANGELOG text of every release before it.

    A deprecation is due for removal only in a release made after the one that announced it: the
    release convention moves `[Unreleased]` under a new dated version heading, so the announcing
    release is always the newest one and is not counted. The deadline is compared with that
    newest release's date, not today's, so this check can only change when a release heading is
    added, never on a calendar day.
    """
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    releases = list(
        re.finditer(r"^## \[\d+\.\d+\.\d+\](?: - (\d{4}-\d{2}-\d{2}))?", text, flags=re.MULTILINE)
    )
    if not releases:
        return None, ""
    newest = date.fromisoformat(releases[0].group(1)) if releases[0].group(1) else None
    return newest, text[releases[1].start():] if len(releases) > 1 else ""


@pytest.mark.parametrize("entry", ZOTERO_MAJORS, ids=lambda e: f"zotero{e.major}")
def test_an_announced_deprecation_is_carried_out(entry: zv.MajorSupport) -> None:
    """Announced in an earlier release, and the newest release is dated past the grace period."""
    released_on, earlier = _newest_release()
    for kind, status, window, marker in (
        ("reads", entry.reads, zv.READ_WINDOW, f"**Reading Zotero {entry.major}**"),
        ("writes", entry.writes, zv.WRITE_WINDOW, f"**Writes on Zotero {entry.major}**"),
    ):
        when = zv.earliest_drop(entry.major, window)
        if marker in earlier and when is not None and released_on is not None and when <= released_on:
            assert status == DROPPED, (
                f"Zotero {entry.major} {kind}: announced in an earlier release, and the newest release "
                f"({released_on}) is on or after {when}, so this release removes it. Mark it "
                f"{DROPPED!r} in ZOTERO_MAJORS and remove its code paths, tests and CI entries "
                "(with the maintainer's approval)."
            )


def test_write_supported_majors_are_live_tested_in_ci() -> None:
    workflow = (ROOT / ".github" / "workflows" / "live-zotero.yml").read_text(encoding="utf-8")
    live = {int(v.split(".")[0]) for v in re.findall(r"zotero:\s*([0-9][0-9.]*)", workflow)}
    writable = {entry.major for entry in ZOTERO_MAJORS if entry.writes == SUPPORTED}
    assert writable <= live, f"writes supported on Zotero {sorted(writable - live)} without a live CI run"


def test_the_rule_itself() -> None:
    """Window and grace arithmetic on the recorded dates, so a broken `allowed` cannot pass silently."""
    assert allowed(10, zv.READ_WINDOW, date(2026, 12, 2)) == {SUPPORTED}
    assert allowed(7, zv.READ_WINDOW, date(2026, 7, 1)) == {SUPPORTED, DEPRECATED}  # 10.0.0 not out yet
    # 7 left the read window when 10.0.0 came out (2026-08-17); grace ends 2027-02-16.
    assert allowed(7, zv.READ_WINDOW, date(2026, 12, 2)) == {SUPPORTED, DEPRECATED}
    assert allowed(7, zv.READ_WINDOW, date(2027, 3, 1)) == {DEPRECATED, DROPPED}
    # 8 left the write window when 10.0.0 came out as well.
    assert allowed(8, zv.WRITE_WINDOW, date(2027, 3, 1)) == {DEPRECATED, DROPPED}
    # 7 left the write window when 9.0.0 came out (2026-04-10); grace ended 2026-10-10.
    assert zv.earliest_drop(7, zv.WRITE_WINDOW) == date(2026, 10, 10)
    assert zv.earliest_drop(7, zv.READ_WINDOW) == date(2027, 2, 16)


def _stamped(release: str) -> sqlite3.Connection:

    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE settings (setting TEXT, key TEXT, value, PRIMARY KEY (setting, key))")
    con.execute("CREATE TABLE version (schema TEXT PRIMARY KEY, version INT NOT NULL)")
    con.execute("INSERT INTO settings VALUES ('client', 'lastVersion', ?)", (release,))
    con.executemany("INSERT INTO version VALUES (?, ?)", [("userdata", 123 if release[0] in "78" else 131),
                                                          ("compatibility", 7)])
    return con


@pytest.mark.parametrize("release, phrase", [
    ("7.0.32", "Support for Zotero 7 is deprecated"),
    ("8.0.5", "Writes on Zotero 8"),
    ("10.0.8", None),
    ("not a release", None),
])
def test_the_database_version_carries_the_notice(release: str, phrase: str | None) -> None:
    version = zv.read_zotero_db_version(_stamped(release))
    assert version.status == SUPPORTED
    if phrase is None:
        assert version.deprecation is None
    else:
        assert version.deprecation is not None and phrase in version.deprecation


def test_a_dropped_major_is_older_than_supported(monkeypatch: pytest.MonkeyPatch) -> None:
    dropped = tuple(zv.MajorSupport(e.major, e.first_release, DROPPED, DROPPED) if e.major == 7 else e
                    for e in ZOTERO_MAJORS)
    monkeypatch.setattr(zv, "ZOTERO_MAJORS", dropped)
    version = zv.read_zotero_db_version(_stamped("7.0.32"))
    assert version.status == zv.OLDER_THAN_SUPPORTED and "no longer supported" in (version.warning or "")
    assert version.deprecation is None


def test_check_setup_warns_about_the_running_zotero() -> None:
    from unittest.mock import patch

    from zotero_pdf_text.cli import _check_zotero_local_api
    from zotero_pdf_text.zotero_local_api import DEFAULT_LOCAL_API_ENDPOINT, LocalApiCapabilities

    caps = LocalApiCapabilities(DEFAULT_LOCAL_API_ENDPOINT, True, True, "8.0.5", "3", None, False, "")
    with patch("zotero_pdf_text.zotero_local_api.probe", return_value=caps):
        result = _check_zotero_local_api()
    assert not result.ok and "Writes on Zotero 8" in result.detail


def test_a_shipped_deprecation_past_its_date_must_be_dropped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Only the release after the announcing one must drop it; the announcing release passes."""
    import test_zotero_support_policy as module

    # Writes on Zotero 7 are dropped in the table now; the rule is checked on the state before that.
    entry = dataclasses.replace(next(e for e in ZOTERO_MAJORS if e.major == 7), writes=DEPRECATED)
    announcing = "## [0.18.0] - 2026-12-10\n\n### Deprecated\n\n- **Writes on Zotero 7** end ...\n"
    changelog = "# Changelog\n\n## [Unreleased]\n\n" + announcing + "\n## [0.17.0] - 2026-11-24\n"
    monkeypatch.setattr(module, "ROOT", tmp_path)

    (tmp_path / "CHANGELOG.md").write_text(changelog, encoding="utf-8")
    test_an_announced_deprecation_is_carried_out(entry)  # the announcing release itself passes

    next_release = changelog.replace("## [0.18.0]", "## [0.19.0] - 2027-01-10\n\n## [0.18.0]")
    (tmp_path / "CHANGELOG.md").write_text(next_release, encoding="utf-8")
    with pytest.raises(AssertionError, match="so this release removes it"):
        test_an_announced_deprecation_is_carried_out(entry)

    # Writes on Zotero 8 may end on or after 2027-02-16: a release dated before that keeps them
    # deprecated whatever today's date is, and one dated after it must drop them.
    eight = next(e for e in ZOTERO_MAJORS if e.major == 8)
    if eight.writes == DROPPED:
        return
    eight_announced = next_release.replace("**Writes on Zotero 7**", "**Writes on Zotero 8**")
    (tmp_path / "CHANGELOG.md").write_text(eight_announced, encoding="utf-8")
    test_an_announced_deprecation_is_carried_out(eight)
    (tmp_path / "CHANGELOG.md").write_text(eight_announced.replace("2027-01-10", "2027-03-01"), encoding="utf-8")
    with pytest.raises(AssertionError, match="so this release removes it"):
        test_an_announced_deprecation_is_carried_out(eight)


@pytest.mark.parametrize("reads, writes, phrases, absent", [
    (DEPRECATED, DROPPED, ["Support for Zotero 7 is deprecated", "Writes on Zotero 7", "no longer supported"], []),
    (SUPPORTED, DEPRECATED, ["Writes on Zotero 7", "Reading stays supported"], ["Support for"]),
    (DEPRECATED, DEPRECATED, ["Support for Zotero 7 is deprecated", "Writes on Zotero 7"], []),
])
def test_the_notice_names_everything_that_ends(reads: str, writes: str, phrases: list[str], absent: list[str]) -> None:
    notice = zv.deprecation_notice(zv.MajorSupport(7, date(2024, 8, 9), reads, writes)) or ""
    for phrase in phrases:
        assert phrase in notice, notice
    for phrase in absent:
        assert phrase not in notice, notice
    assert notice.endswith("Update Zotero.")
