"""Check commit identities and messages against the personal-data guard's patterns.

File contents are checked by ``tests/test_no_personal_data.py``. Author and committer names and
addresses and commit messages are as public and as permanent as file contents, and a history rewrite
that replaces file contents leaves them untouched, so they get the same patterns here.

    python tools/check_commit_metadata.py --identity            # pre-commit hook: who is committing
    python tools/check_commit_metadata.py --message-file FILE   # commit-msg hook: the message
    python tools/check_commit_metadata.py --range BASE..HEAD    # CI: every commit of a pull request

Exits 1 and lists the problems when anything is found.
"""

from __future__ import annotations

import argparse
import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType

REPO_ROOT = Path(__file__).resolve().parents[1]

# Domains an author or committer address may use. The same idea as the guard's
# ALLOWED_EMAIL_DOMAINS, minus example.org, which nobody commits under.
ALLOWED_IDENTITY_DOMAINS = ("users.noreply.github.com", "noreply.github.com", "example.com")

# Exact service addresses that are no one's personal address. Allowed in identities and messages.
# Assembled at runtime, like every address in the guard's own tests: the file guard allows no
# address outside its domain list in committed text, and these are no exception there.
ALLOWED_SERVICE_ADDRESSES = frozenset(
    {
        "noreply" + "@github.com",     # committer of commits made through GitHub's web interface
        "support" + "@github.com",     # Dependabot's Signed-off-by trailer
        "noreply" + "@anthropic.com",  # Claude Code's Co-Authored-By trailer
    }
)


def load_guard() -> ModuleType:
    """The personal-data guard module, so both checks share one set of patterns."""
    path = REPO_ROOT / "tests" / "test_no_personal_data.py"
    spec = importlib.util.spec_from_file_location("personal_data_guard", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=Path.cwd(), capture_output=True, text=True, encoding="utf-8", check=True
    ).stdout


def identity_problems(guard: ModuleType, role: str, name: str, email: str) -> list[str]:
    problems = [f"{role} name: {problem}" for problem in guard.scan_text(name)]
    address = email.strip().lower()
    domain = address.rpartition("@")[2]
    if address and address not in ALLOWED_SERVICE_ADDRESSES and not guard.is_allowed_email_domain(
        domain, ALLOWED_IDENTITY_DOMAINS
    ):
        problems.append(
            f"{role} address '{email}' is not one this project commits under "
            f"(allowed domains: {', '.join(ALLOWED_IDENTITY_DOMAINS)}). Set your GitHub noreply "
            "address: git config user.email 'ID+USERNAME@users.noreply.github.com' (GitHub "
            "Settings > Emails > 'Keep my email addresses private')."
        )
    problems += [f"{role} address: {problem}" for problem in guard.institution_hits(email)]
    return problems


def message_problems(guard: ModuleType, message: str) -> list[str]:
    return [f"message: {problem}" for problem in guard.scan_text(message, ALLOWED_SERVICE_ADDRESSES)]


def _parse_ident(ident: str) -> tuple[str, str]:
    """``Name <email> 1700000000 +0100`` as (name, email)."""
    name, _, rest = ident.partition("<")
    return name.strip(), rest.partition(">")[0]


def check_identity(guard: ModuleType) -> list[str]:
    problems: list[str] = []
    for role, variable in (("author", "GIT_AUTHOR_IDENT"), ("committer", "GIT_COMMITTER_IDENT")):
        try:
            ident = _git("var", variable)
        except subprocess.CalledProcessError:
            continue  # No identity configured: git itself refuses the commit and says why.
        name, email = _parse_ident(ident)
        problems += identity_problems(guard, role, name, email)
    return problems


SCISSORS = "------------------------ >8 ------------------------"


def _comment_char() -> str:
    try:
        configured = _git("config", "core.commentChar").strip()
    except subprocess.CalledProcessError:
        return "#"
    return configured if configured and configured != "auto" else "#"


def published_message(raw: str, comment_char: str = "#") -> str:
    """The part of a COMMIT_EDITMSG file git records with the default cleanup.

    Everything from the scissors line on is the diff ``git commit -v`` shows for reference, and
    comment lines are dropped; neither is published. Scanning them would refuse a commit for the
    personal data it removes. (``git commit -m`` and ``--cleanup=verbatim`` keep comment lines;
    CI checks the recorded message, so those are still covered there.)
    """
    kept = []
    for line in raw.splitlines():
        if line.startswith(comment_char) and line.endswith(SCISSORS):
            break
        if not line.startswith(comment_char):
            kept.append(line)
    return "\n".join(kept)


def check_message_file(guard: ModuleType, path: Path) -> list[str]:
    raw = path.read_text(encoding="utf-8", errors="replace")
    return message_problems(guard, published_message(raw, _comment_char()))


def check_range(guard: ModuleType, revision_range: str) -> list[str]:
    problems: list[str] = []
    for sha in _git("rev-list", revision_range).split():
        fields = _git("show", "-s", "--format=%an%x00%ae%x00%cn%x00%ce%x00%B", sha).split("\0", 4)
        author, author_email, committer, committer_email, message = fields
        found = (
            identity_problems(guard, "author", author, author_email)
            + identity_problems(guard, "committer", committer, committer_email)
            + message_problems(guard, message)
        )
        problems += [f"{sha[:12]}: {problem}" for problem in found]
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--identity", action="store_true", help="check the author and committer git would use now")
    mode.add_argument("--message-file", type=Path, help="check a commit message file")
    mode.add_argument("--range", dest="revision_range", help="check every commit in a revision range")
    args = parser.parse_args(argv)

    guard = load_guard()
    if args.identity:
        problems = check_identity(guard)
    elif args.message_file is not None:
        problems = check_message_file(guard, args.message_file)
    else:
        problems = check_range(guard, args.revision_range)

    for problem in problems:
        print(f"commit metadata: {problem}", file=sys.stderr)
    if problems:
        print(
            "commit metadata: refused. Identities and messages are published with the commit and "
            "outlive a rewrite of its files; use placeholders as in the file guard.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
