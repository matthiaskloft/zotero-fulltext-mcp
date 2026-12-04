"""Name the Zotero releases newer than the newest one this package has verified.

Reads Zotero's git tag names (one per line, from `gh api --paginate repos/zotero/zotero/tags`)
and prints, as a JSON list, one issue (title, body, labels) per stable release newer than
`NEWEST_VERIFIED_RELEASE` in `src/zotero_pdf_text/zotero_version.py`. The weekly workflow
`.github/workflows/zotero-release-watch.yml` opens the issues that do not exist yet.

Usage: python tools/check_zotero_release.py TAGS_FILE
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Zotero's stable releases are tagged X.Y.Z; older four-part tags (5.0.96.3) are not releases
# this package can meet.
RELEASE_TAG = re.compile(r"\d+\.\d+\.\d+")
LABELS = ["track: zotero"]


def load_zotero_version():
    """The support module, loaded from its file: it needs only the standard library."""
    path = ROOT / "src" / "zotero_pdf_text" / "zotero_version.py"
    spec = importlib.util.spec_from_file_location("zotero_version", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses looks its module up while building the classes
    spec.loader.exec_module(module)
    return module


def _key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def newer_releases(tags: list[str], verified: str) -> list[str]:
    """Stable release tags newer than `verified`, oldest first."""
    releases = {tag.strip() for tag in tags if RELEASE_TAG.fullmatch(tag.strip())}
    return sorted((tag for tag in releases if _key(tag) > _key(verified)), key=_key)


def issue_title(version: str) -> str:
    return f"Zotero {version} released: check support"


def issue(version: str, verified: str, known_majors: set[int]) -> dict[str, object]:
    major = _key(version)[0]
    lines = [
        f"Zotero [{version}](https://github.com/zotero/zotero/tree/{version}) is out. The newest "
        f"release this package has verified is {verified}.",
        "",
        "Follow \"When Zotero ships a new release\" in `docs/zotero-compatibility.md`:",
        "",
        "- [ ] Diff `resource/schema/userdata.sql` against the newest verified release and check "
        "every changed table against the SQL in `zotero_db.py`, `zotero_metadata.py` and "
        "`ingestion.py`.",
        "- [ ] Add the release to `RELEASES` in `tests/test_zotero_version.py`, with any added "
        "columns in `build_zotero_db`, and raise the constants in `zotero_version.py`; the "
        "drift-guard test fails until both agree.",
        "- [ ] Pin the release tarball's SHA-256, run the live Zotero test against it and add it to "
        "the matrix in `.github/workflows/live-zotero.yml`; check that the pinned plugins' "
        "`strict_max_version` still covers it, and update the matrices in the docs.",
    ]
    if major not in known_majors:
        lines += [
            "",
            f"**Zotero {major} is a new major.** Add it to `ZOTERO_MAJORS` with its x.0.0 date and "
            "its read and write status (writes only once a live CI leg exists). Its release starts "
            "the grace period for the majors it pushes out of the read and write windows: update "
            "the table under \"When support ends\", announce those deprecations in the next "
            "release, and keep `tests/test_zotero_support_policy.py` passing.",
        ]
    lines += ["", "Opened by the weekly Zotero release check (`tools/check_zotero_release.py`)."]
    return {"title": issue_title(version), "body": "\n".join(lines), "labels": LABELS}


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__.strip().splitlines()[-1], file=sys.stderr)
        return 2
    tags = Path(argv[1]).read_text(encoding="utf-8").splitlines()
    if not any(RELEASE_TAG.fullmatch(tag.strip()) for tag in tags):
        # An empty or broken tag list must fail the run, not report "nothing new".
        print("no Zotero release tags in the input", file=sys.stderr)
        return 1
    zv = load_zotero_version()
    verified = zv.NEWEST_VERIFIED_RELEASE
    known = {entry.major for entry in zv.ZOTERO_MAJORS}
    print(json.dumps([issue(v, verified, known) for v in newer_releases(tags, verified)], indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
