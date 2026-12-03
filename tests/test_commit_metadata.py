"""Commit identities and messages get the personal-data guard's patterns (tools/check_commit_metadata.py).

Samples are assembled at runtime so this file never contains what it tests for.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools" / "check_commit_metadata.py"
spec = importlib.util.spec_from_file_location("check_commit_metadata", TOOL)
assert spec is not None and spec.loader is not None
metadata = importlib.util.module_from_spec(spec)
spec.loader.exec_module(metadata)
guard = metadata.load_guard()

PRIVATE_ADDRESS = "someone@" + "mail.example.net"
LOOKALIKE_ADDRESS = "someone@my" + "example.com"
REAL_LOOKING_HOME = "/home/" + "private_account_demo" + "/notes"


@pytest.mark.parametrize(
    "email",
    [
        "12345+someone@users." + "noreply.github.com",
        "49699333+dependabot[bot]@users." + "noreply.github.com",
        "noreply@" + "github.com",
        "dev@" + "example.com",
    ],
)
def test_allowed_identities_pass(email):
    assert metadata.identity_problems(guard, "author", "Some Body", email) == []


@pytest.mark.parametrize("email", [PRIVATE_ADDRESS, LOOKALIKE_ADDRESS])
def test_private_identity_addresses_are_refused(email):
    problems = metadata.identity_problems(guard, "committer", "Some Body", email)
    assert len(problems) == 1 and "committer address" in problems[0]


def test_identity_name_is_scanned():
    asset_tag = "LIF-" + "9" * 6
    problems = metadata.identity_problems(guard, "author", f"build {asset_tag}", "dev@" + "example.com")
    assert problems and "institutional identifier" in problems[0]


def test_service_trailers_in_messages_pass():
    message = (
        "Fix a thing\n\n"
        "Signed-off-by: dependabot[bot] <support@" + "github.com>\n"
        "Co-Authored-By: Claude <noreply@" + "anthropic.com>\n"
        "Co-authored-by: Copilot <1+Copilot@users." + "noreply.github.com>\n"
    )
    assert metadata.message_problems(guard, message) == []


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (f"Reported by {PRIVATE_ADDRESS}", "email address"),
        (f"Reproduced with {REAL_LOOKING_HOME}", "home directory"),
        ("Rotated the key " + "gh" + "p_" + "A" * 36, "credential"),
    ],
)
def test_messages_with_personal_data_are_refused(message, expected):
    problems = metadata.message_problems(guard, message)
    assert problems and expected in problems[0]
    assert "A" * 36 not in " ".join(problems), "a credential must never be echoed back"


def test_message_file_ignores_comment_lines(tmp_path):
    message = tmp_path / "COMMIT_EDITMSG"
    message.write_text(f"Clean subject\n# {REAL_LOOKING_HOME} in a git comment\n", encoding="utf-8")
    assert metadata.check_message_file(guard, message) == []
    message.write_text(f"Subject\n\nSee {REAL_LOOKING_HOME}\n", encoding="utf-8")
    assert metadata.check_message_file(guard, message)


def test_verbose_diff_below_the_scissors_is_not_scanned(tmp_path):
    """``git commit -v`` appends the staged diff; a commit removing personal data must pass."""
    message = tmp_path / "COMMIT_EDITMSG"
    message.write_text(
        "Remove a personal path\n\n"
        "# Please enter the commit message for your changes.\n"
        "# ------------------------ >8 ------------------------\n"
        "# Do not modify or remove the line above.\n"
        "diff --git a/notes.md b/notes.md\n"
        f"-see {REAL_LOOKING_HOME}\n"
        "+see /home/you/notes\n",
        encoding="utf-8",
    )
    assert metadata.check_message_file(guard, message) == []


def test_custom_comment_char_is_honoured():
    raw = f"Subject\n; {REAL_LOOKING_HOME} in a comment\n; ------------------------ >8 ------------------------\n"
    assert metadata.published_message(raw, ";") == "Subject"
    assert REAL_LOOKING_HOME in metadata.published_message(raw, "#")


def _commit(root: Path, message: str, email: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_AUTHOR_NAME="Some Body", GIT_AUTHOR_EMAIL=email,
        GIT_COMMITTER_NAME="Some Body", GIT_COMMITTER_EMAIL=email,
    )
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "--no-verify", "-m", message],
        cwd=root, env=env, check=True,
    )
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, env=env, text=True).strip()


def test_range_reports_each_offending_commit(tmp_path, monkeypatch):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, env=env, check=True)
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(name, raising=False)
    base = _commit(tmp_path, "seed", "dev@" + "example.com")
    clean = _commit(tmp_path, "clean change", "dev@" + "example.com")
    bad_message = _commit(tmp_path, f"see {REAL_LOOKING_HOME}", "dev@" + "example.com")
    bad_identity = _commit(tmp_path, "fine message", PRIVATE_ADDRESS)
    monkeypatch.chdir(tmp_path)

    problems = metadata.check_range(guard, f"{base}..HEAD")

    flagged = {problem.split(":", 1)[0] for problem in problems}
    assert flagged == {bad_message[:12], bad_identity[:12]}
    assert clean[:12] not in flagged
    assert metadata.main(["--range", f"{base}..HEAD"]) == 1
    assert metadata.main(["--range", f"{base}..{clean}"]) == 0
