"""Guard against committing real identities, personal paths, or credentials.

`AGENTS.md` already states the rule -- never hardcode a real absolute path, a personal home
directory, a specific hostname -- but prose is not enforcement. This file makes the rule executable,
because the failure it prevents is one that cannot be undone by a follow-up commit: anything pushed
to a public repository is public from that moment, and removing it afterwards means rewriting
history, which breaks every clone and, where pull-request refs pin the old commits, means deleting
and recreating the repository outright.

Deliberately NOT a generic secret scanner. Tools that key on token shapes and entropy catch API
keys, and they would not have caught the identifiers that actually leaked here: a machine name and
an OS account name are ordinary-looking words with no distinguishing entropy. So the checks below
come in two halves -- a small credential net for the obvious cases, and a project-specific identity
net for the ones no off-the-shelf tool can know about.

Placeholders must stay obviously fake. That is what keeps the identity check cheap: rather than
recognising which names are real, it recognises the short list that is allowed and refuses the rest.
"""

import codecs
import hashlib
import json
import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Names that may legitimately appear in an example path. Anything else in that position is treated
# as somebody's real account until a maintainer says otherwise by adding it here.
PLACEHOLDER_NAMES = frozenset(
    {
        "you", "user", "username", "<username>", "someone", "jsmith", "jane", "johndoe",
        "researcher", "a-researcher", "example", "test", "me", "your-user", "youruser",
        "someoneelse",   # used as a deliberate stand-in for another machine's user in test_image_ocr
        "runner",        # GitHub Actions' home directory on Linux runners
        "runneradmin",   # ... and on Windows runners
    }
)

# Domains an email address may use in committed text. Real correspondence addresses do not belong in
# a public repository, and GitHub's noreply form exists precisely so commits need not carry one.
# A domain matches exactly or as a parent domain (``sub.example.org``), never as a bare suffix
# (``myexample.com`` is somebody's real domain).
ALLOWED_EMAIL_DOMAINS = (
    "example.com",
    "example.org",
    "users.noreply.github.com",
    "noreply.github.com",
)


def is_allowed_email_domain(domain: str, allowed: tuple[str, ...] = ALLOWED_EMAIL_DOMAINS) -> bool:
    domain = domain.lower()
    return any(domain == entry or domain.endswith("." + entry) for entry in allowed)

CREDENTIAL_PATTERNS = {
    "GitHub personal access token": re.compile(r"gh[pousr]_[A-Za-z0-9]{16,}"),
    "GitHub fine-grained token": re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    # Up to three short lowercase prefix segments (``sk-<vendor>-api03-...``, ``sk-proj-...``),
    # then a long run without hyphens, so kebab-case CSS classes and slugs do not match.
    "sk- style API key": re.compile(r"\bsk-(?:[a-z0-9]+-){0,3}[A-Za-z0-9_]{20,}"),
    "PyPI API token": re.compile(r"\bpypi-AgE[A-Za-z0-9_-]{50,}"),  # base64 of a macaroon
    # Zotero web API keys are 24 ASCII letters and digits. Requiring upper case, lower case and a
    # digit, delimited on both sides, keeps CamelCase identifiers, hex digests and item keys out
    # (no hits on this repository when it was added); the price is that a key without a digit is
    # missed.
    "Zotero API key": re.compile(
        r"(?<![A-Za-z0-9_-])(?=[A-Za-z0-9]*[a-z])(?=[A-Za-z0-9]*[A-Z])(?=[A-Za-z0-9]*[0-9])"
        r"[A-Za-z0-9]{24}(?![A-Za-z0-9_-])"
    ),
    "AWS access key id": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "Slack token": re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"),
    "private key block": re.compile(r"-----BEGIN (?:RSA |OPENSSH |EC |DSA |PGP )?PRIVATE KEY-----"),
}

# A Windows or POSIX home directory naming somebody. The captured group is the account name, which
# is checked against PLACEHOLDER_NAMES rather than rejected outright -- documented example paths are
# useful and should stay legal. ``\w`` is Unicode-aware, so an account name that starts with a
# non-ASCII letter is captured too.
HOME_DIRECTORY_PATTERNS = (
    re.compile(r"[A-Za-z]:[\\/]+Users[\\/]+([\w.-]+)"),
    re.compile(r"/home/([\w.-]+)"),
    re.compile(r"/Users/([\w.-]+)"),
)

EMAIL_PATTERN = re.compile(r"\b[\w.%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")  # \w: non-ASCII local parts

# Institution-specific identifiers. This is the half a generic scanner cannot supply: only a
# maintainer knows that an asset tag of this shape names a real machine.
INSTITUTION_PATTERNS = {
    "institutional asset-tag hostname": re.compile(r"\bLIF-\d{4,}\b"),
}

# Forbidden whole words, stored as digests rather than literals.
#
# A regex that forbids a word has to contain that word, which made this module the one place in the
# repository allowed to hold exactly what the repository must not -- and it did: an earlier revision
# carried the real machine name in a test sample, invisible because the module exempted itself from
# its own scan. Digests remove the need for that exemption. The guard still matches the words in CI;
# the words are no longer here to leak, and no future edit can reintroduce one without its digest
# ceasing to match.
#
# Whole words only, which is why the asset-tag pattern above stays a regex.
#
# This is obfuscation, not secrecy: the digests are unsalted SHA-256 of single dictionary words, so
# anyone with a wordlist can recover them offline. They keep the words out of the source and out of
# search results; they do not hide them from someone who wants to know.
#
# To add a word:  python -c "import hashlib;print(hashlib.sha256(b'theword').hexdigest())"
FORBIDDEN_WORD_DIGESTS = {
    "institution name": "899f6c267119bf3a4ec940ca1caafcfacdefe40060b6e80f6613472fc1064a9b",
    "institution city": "021279569379206221415512c26bcad47c3b3e4ca3e5684b146a4b5368ae9079",
}

WORD_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9]{2,}")


def _forbidden_words_in(text: str, digests: dict[str, str]) -> set[str]:
    """Labels of any forbidden word appearing in ``text``, matched case-insensitively."""
    wanted = {digest: label for label, digest in digests.items()}
    found = set()
    for word in WORD_PATTERN.findall(text):
        label = wanted.get(hashlib.sha256(word.lower().encode("utf-8")).hexdigest())
        if label is not None:
            found.add(label)
    return found


def credential_hits(text: str) -> list[str]:
    """Labels of the credential shapes found in ``text``; the match itself is never echoed."""
    return [label for label, pattern in CREDENTIAL_PATTERNS.items() if pattern.search(text)]


def home_directory_hits(text: str) -> list[str]:
    """Home-directory paths in ``text`` whose account name is not a known placeholder."""
    return [
        match.group(0)
        for pattern in HOME_DIRECTORY_PATTERNS
        for match in pattern.finditer(text)
        if match.group(1).lower() not in PLACEHOLDER_NAMES
    ]


def email_hits(text: str, allowed_addresses: frozenset[str] = frozenset()) -> list[str]:
    """Addresses in ``text`` outside the allowed domains and the given exact addresses."""
    return [
        match.group(0)
        for match in EMAIL_PATTERN.finditer(text)
        if not is_allowed_email_domain(match.group(1))
        and match.group(0).lower() not in allowed_addresses
    ]


def institution_hits(text: str) -> list[str]:
    """Labels of institutional identifiers and forbidden words in ``text``."""
    labels = [label for label, pattern in INSTITUTION_PATTERNS.items() if pattern.search(text)]
    return labels + sorted(_forbidden_words_in(text, FORBIDDEN_WORD_DIGESTS))


def scan_text(text: str, allowed_addresses: frozenset[str] = frozenset()) -> list[str]:
    """Every problem the guard finds in one piece of text, as short descriptions.

    Used outside this module by ``tools/check_commit_metadata.py``. Credentials and forbidden words
    are reported by label only, so a description never repeats them.
    """
    return (
        [f"credential: {label}" for label in credential_hits(text)]
        + [f"home directory: {hit}" for hit in home_directory_hits(text)]
        + [f"email address: {hit}" for hit in email_hits(text, allowed_addresses)]
        + [f"institutional identifier: {label}" for label in institution_hits(text)]
    )

# Nothing is exempt. Every forbidden literal in this module is either built by concatenation at
# runtime or stored as a digest, so the module passes its own scan. That is deliberate: the former
# exemption is exactly how the real machine name came to sit here unnoticed.
EXEMPT: frozenset[str] = frozenset()

# Everything tracked is scanned except these binary formats. A denylist rather than a list of text
# suffixes, so a new text format (``.cff``, ``.tex``, ``.svg``, ...) is covered the day it is added;
# a new binary format fails test_every_scanned_file_decodes until it is listed here.
BINARY_SUFFIXES = frozenset(
    {
        ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".tif", ".tiff",
        ".pdf",
        ".zip", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".tar", ".whl",
        ".woff", ".woff2", ".ttf", ".otf", ".eot",
    }
)

# Byte-order marks, longest first: the UTF-32 LE mark begins with the UTF-16 LE one.
_BYTE_ORDER_MARKS = (
    (codecs.BOM_UTF32_LE, "utf-32"),
    (codecs.BOM_UTF32_BE, "utf-32"),
    (codecs.BOM_UTF8, "utf-8-sig"),
    (codecs.BOM_UTF16_LE, "utf-16"),
    (codecs.BOM_UTF16_BE, "utf-16"),
)


def decode_text(data: bytes) -> str:
    """Decode a text file as its byte-order mark says, else as UTF-8.

    Raises UnicodeDecodeError rather than guessing: a file the guard cannot read is a file it has
    not checked, and that has to fail loudly instead of passing as clean.
    """
    for mark, encoding in _BYTE_ORDER_MARKS:
        if data.startswith(mark):
            return data.decode(encoding)
    return data.decode("utf-8")


def _git(repo_root: Path, *args: str, text: bool = True, check: bool = True) -> subprocess.CompletedProcess:
    env = None
    if repo_root != REPO_ROOT:
        # Hooks export repository-local Git variables; clear them for temporary repos.
        local_vars = subprocess.check_output(
            ["git", "rev-parse", "--local-env-vars"], cwd=REPO_ROOT, text=True
        ).splitlines()
        env = os.environ.copy()
        for name in local_vars:
            if not name.startswith("GIT_CONFIG"):
                env.pop(name, None)
    return subprocess.run(
        ["git", *args], cwd=repo_root, env=env, capture_output=True, text=text, check=check
    )


def _tracked_text_files(repo_root: Path = REPO_ROOT) -> list[str]:
    """Every git-tracked file not known to be binary, as repo-relative POSIX paths."""
    result = _git(repo_root, "ls-files", "-z")
    return [
        line
        for line in result.stdout.split("\0")
        if line and Path(line).suffix.lower() not in BINARY_SUFFIXES and line not in EXEMPT
    ]


def _paths_staged_differently(repo_root: Path = REPO_ROOT) -> list[str]:
    """Tracked paths whose staged blob differs from the file on disk.

    A commit publishes the index, not the working tree, and the two can disagree: stage a file,
    edit it again without re-staging, and the version on disk is not the version about to become
    public. Everywhere they agree the working tree already speaks for the blob, so only the
    disagreements need reading out of the index -- usually none, and never many.
    """
    result = _git(repo_root, "diff", "--name-only", "-z")
    return [path for path in result.stdout.split("\0") if path]


def _read_worktree(repo_root: Path, relative_path: str) -> bytes | None:
    path = repo_root / relative_path
    if path.is_dir():
        return None  # A submodule or a symlink to a directory: no file content of its own.
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None  # Deleted on disk but still tracked; the staged copy is read separately.


def _read_staged(repo_root: Path, relative_path: str) -> bytes | None:
    """The stage-0 blob for a path, or None if there isn't one to read."""
    result = _git(repo_root, "show", f":{relative_path}", text=False, check=False)
    if result.returncode != 0:
        return None  # Staged as deleted, or an unmerged path with no stage 0.
    return result.stdout


def scan_repository(repo_root: Path = REPO_ROOT) -> tuple[dict[str, str], list[str]]:
    """Every text a commit from this repository could publish, and the labels it could not decode.

    Texts are keyed by a human-readable label. Scans both the working tree and, where it differs,
    the index. Scanning only one of them leaves a hole: the working tree alone lets a partial stage
    publish a string that was edited away afterwards, and the index alone stops reporting a
    forbidden string the moment you type it, which is the point at which it is cheapest to fix.
    Labels for staged blobs are suffixed so a failure says which of the two it came from.
    """
    contents: dict[str, str] = {}
    undecodable: list[str] = []

    def add(label: str, data: bytes | None) -> None:
        if data is None:
            return
        try:
            contents[label] = decode_text(data)
        except UnicodeDecodeError:
            undecodable.append(label)

    text_files = _tracked_text_files(repo_root)
    for path in text_files:
        add(path, _read_worktree(repo_root, path))

    scannable = set(text_files)
    for path in _paths_staged_differently(repo_root):
        if path in scannable:
            add(f"{path} (staged)", _read_staged(repo_root, path))
    return contents, undecodable


def collect_scannable_contents(repo_root: Path = REPO_ROOT) -> dict[str, str]:
    """The decodable texts from :func:`scan_repository`."""
    return scan_repository(repo_root)[0]


QUESTION_SET_SUFFIX = ".questions.json"
SYNTHETIC_QUESTION_DIR = "tests/fixtures/retrieval/"


def _is_allowed_question_set_path(path: str) -> bool:
    """A retrieval question set is private library data; only the synthetic fixtures may be tracked."""
    return path.startswith(SYNTHETIC_QUESTION_DIR) and "/" not in path[len(SYNTHETIC_QUESTION_DIR):]


class NoPersonalDataTests(unittest.TestCase):
    """The repository must not carry anyone's real identity, machine, or credentials."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.contents, cls.undecodable = scan_repository()
        if not cls.contents:
            raise AssertionError("No tracked text files found -- the guard would pass vacuously.")

    def test_every_scanned_file_decodes(self):
        """A file the guard cannot read is a file it has not checked."""
        self.assertEqual(
            self.undecodable,
            [],
            "These tracked files are neither UTF-8 nor marked with a byte-order mark, so the guard "
            "cannot read them. Re-save them as UTF-8, or, if they are binary, add their suffix to "
            "BINARY_SUFFIXES.",
        )

    def test_no_credentials_are_committed(self):
        """The obvious half: token shapes a generic scanner would also catch."""
        for path, text in self.contents.items():
            for label in credential_hits(text):
                with self.subTest(check=label, file=path):
                    self.fail(
                        f"{path} appears to contain a {label}. Remove it, rotate the credential, "
                        "and do not commit the replacement.",
                    )

    def test_no_real_home_directories(self):
        """Example paths are fine; somebody's actual account name inside one is not."""
        for path, text in self.contents.items():
            for pattern in HOME_DIRECTORY_PATTERNS:
                for match in pattern.finditer(text):
                    name = match.group(1)
                    with self.subTest(file=path, account=name):
                        self.assertIn(
                            name.lower(),
                            PLACEHOLDER_NAMES,
                            f"{path} contains the home directory '{match.group(0)}', which names a "
                            f"real account. Use a placeholder such as 'you' or 'jsmith', or add "
                            f"'{name}' to PLACEHOLDER_NAMES if it genuinely is one.",
                        )

    def test_no_real_email_addresses(self):
        for path, text in self.contents.items():
            for address in email_hits(text):
                with self.subTest(file=path, address=address):
                    self.fail(
                        f"{path} contains the address '{address}'. Use an example.com "
                        "address in documentation, or the GitHub noreply form for authorship.",
                    )

    def test_no_institutional_identifiers(self):
        """The half no off-the-shelf scanner can supply.

        A machine name shaped like an asset tag is an ordinary-looking string with no entropy
        signature, so nothing generic flags it. It is also exactly what leaked here before, which is
        why the list is explicit rather than heuristic.
        """
        for path, text in self.contents.items():
            for label, pattern in INSTITUTION_PATTERNS.items():
                with self.subTest(check=label, file=path):
                    match = pattern.search(text)
                    self.assertIsNone(
                        match,
                        f"{path} contains what looks like an {label}"
                        + (f" ({match.group(0)})" if match else "")
                        + ". Replace it with a placeholder.",
                    )
            with self.subTest(check="forbidden words", file=path):
                found = _forbidden_words_in(text, FORBIDDEN_WORD_DIGESTS)
                self.assertEqual(
                    found,
                    set(),
                    f"{path} names something this project does not publish ({', '.join(sorted(found))}). "
                    "The word is stored as a digest, so this message cannot quote it back to you.",
                )

    def test_only_synthetic_question_sets_are_tracked(self):
        """Retrieval question sets name real papers; only the synthetic fixtures may be committed."""
        tracked = _git(REPO_ROOT, "ls-files", "-z").stdout.split("\0")
        question_sets = [p for p in tracked if p.endswith(QUESTION_SET_SUFFIX)]
        self.assertTrue(question_sets, "the synthetic fixture question set should be tracked")
        for path in question_sets:
            with self.subTest(path=path):
                self.assertTrue(
                    _is_allowed_question_set_path(path),
                    f"{path}: question sets are private; keep them outside the repository",
                )
                data = json.loads((REPO_ROOT / path).read_text(encoding="utf-8"))
                self.assertIs(data.get("synthetic"), True, f"{path} must declare \"synthetic\": true")

    def test_question_set_guard_rejects_paths_outside_the_fixture_directory(self):
        self.assertFalse(_is_allowed_question_set_path("benchmarks/my.questions.json"))
        self.assertFalse(_is_allowed_question_set_path("my.questions.json"))
        self.assertFalse(_is_allowed_question_set_path("tests/fixtures/retrieval/sub/my.questions.json"))
        self.assertTrue(_is_allowed_question_set_path("tests/fixtures/retrieval/synthetic.questions.json"))

    def test_the_guard_actually_matches_the_things_it_forbids(self):
        """Without this, a broken regex would make every check above pass silently.

        A guard that scans real files and finds nothing looks identical to a guard that scans real
        files and *cannot* find anything. These assertions distinguish the two.
        """
        cases = [
            (CREDENTIAL_PATTERNS["GitHub personal access token"], "ghp_" + "A" * 36),
            (CREDENTIAL_PATTERNS["AWS access key id"], "AKIA" + "B" * 16),
            (INSTITUTION_PATTERNS["institutional asset-tag hostname"], "host LIF-" + "9" * 6),
            (HOME_DIRECTORY_PATTERNS[0], "C:" + chr(92) + "Users" + chr(92) + "someone"),
            (HOME_DIRECTORY_PATTERNS[1], "/home/someone/.config"),
            (EMAIL_PATTERN, "write to person@" + "university.example"),
        ]
        for pattern, sample in cases:
            with self.subTest(sample=sample):
                self.assertIsNotNone(pattern.search(sample), f"pattern failed to match {sample!r}")

        # The digest matcher gets a sentinel of its own: the real words cannot appear here, so
        # without this the whole word check could silently match nothing.
        sentinel = "guardsentinel" + "word"
        sentinel_digests = {
            "sentinel": "e7860b7e5ec3fcfd4754182a761f4cb117e9bf5b4c3bef0492400bfb4832a0a2"
        }
        self.assertEqual(
            _forbidden_words_in(f"a {sentinel.upper()} in prose", sentinel_digests), {"sentinel"}
        )
        self.assertEqual(_forbidden_words_in("nothing to see", sentinel_digests), set())

        # And the allowlist must actually allow: a documented placeholder path must not trip it.
        match = HOME_DIRECTORY_PATTERNS[0].search("C:" + chr(92) + "Users" + chr(92) + "you")
        self.assertIsNotNone(match)
        self.assertIn(match.group(1).lower(), PLACEHOLDER_NAMES)


class StagedContentIsScannedTests(unittest.TestCase):
    """What a commit publishes is the index, so that is what the guard has to be able to see."""

    def test_a_forbidden_string_hidden_by_a_later_edit_is_still_found(self):
        """Stage a forbidden path, then edit it away without re-staging.

        Reading only the working tree makes this look clean while the commit about to be made
        still carries the account name. The assertions below check the premise -- that the file on
        disk really is clean -- before checking the conclusion, so the test cannot pass for the
        wrong reason.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for args in (
                ("init", "-q"),
                ("config", "user.email", "test@example.com"),
                ("config", "user.name", "Test"),
            ):
                _git(root, *args)

            document = root / "example.md"
            document.write_text("see /home/" + "private_account_demo" + "/paper.pdf\n", encoding="utf-8")
            _git(root, "add", "example.md")
            document.write_text("see /home/you/paper.pdf\n", encoding="utf-8")

            contents = collect_scannable_contents(root)

            self.assertIn("example.md", contents)
            self.assertNotIn(
                "private_account_demo",
                contents["example.md"],
                "premise: the working tree must look clean, or the test proves nothing",
            )
            self.assertIn(
                "example.md (staged)",
                contents,
                "the staged blob differs from disk and is what a commit would publish",
            )
            self.assertIn("private_account_demo", contents["example.md (staged)"])

            # And the account name must be one the home-directory check actually rejects.
            match = HOME_DIRECTORY_PATTERNS[1].search(contents["example.md (staged)"])
            self.assertIsNotNone(match)
            self.assertNotIn(match.group(1).lower(), PLACEHOLDER_NAMES)

    def test_an_unstaged_edit_is_still_reported(self):
        """The index must not become the only thing scanned.

        A forbidden string is cheapest to fix at the moment it is typed, which is before it is
        staged. Adding index coverage must not cost that.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for args in (
                ("init", "-q"),
                ("config", "user.email", "test@example.com"),
                ("config", "user.name", "Test"),
            ):
                _git(root, *args)

            document = root / "example.md"
            document.write_text("clean\n", encoding="utf-8")
            _git(root, "add", "example.md")
            _git(root, "commit", "-qm", "seed")
            document.write_text("see /home/" + "private_account_demo" + "/paper.pdf\n", encoding="utf-8")

            contents = collect_scannable_contents(root)

            self.assertIn("private_account_demo", contents["example.md"])


def _temp_repo(tmp: str) -> Path:
    root = Path(tmp)
    for args in (("init", "-q"), ("config", "user.email", "test@example.com"), ("config", "user.name", "Test")):
        _git(root, *args)
    return root


class GuardCoverageTests(unittest.TestCase):
    """Gaps found in the v0.18.0 security review, each reproduced with a fabricated sample.

    Every sample is assembled at runtime so this file never holds the shape it tests for.
    """

    def test_hyphenated_and_platform_credential_shapes_are_caught(self):
        body = "Q7" * 15
        samples = {
            "sk with hyphenated vendor prefix": "sk-" + "ant-api03-" + body,
            "sk with project prefix": "sk-" + "proj-" + body,
            "PyPI token": "pypi-" + "AgEIcHlwaS5vcmc" + "x9" * 30,
            "GitHub classic token": "gh" + "p_" + "A" * 36,
            "GitHub OAuth token": "gh" + "o_" + "B" * 36,
            "GitHub server token": "gh" + "s_" + "C" * 36,
            "GitHub fine-grained token": "github" + "_pat_" + "D" * 40,
            "Zotero API key": "Ab3" * 8,
        }
        for name, sample in samples.items():
            with self.subTest(name):
                text = f"api_key = {sample}\n"
                self.assertTrue(
                    any(pattern.search(text) for pattern in CREDENTIAL_PATTERNS.values()),
                    f"no credential pattern matched the {name} sample",
                )

    def test_zotero_key_shape_leaves_ordinary_strings_alone(self):
        ordinary = [
            "ReferenceListDetectorAbc",        # 24 letters, no digit: a CamelCase identifier
            "0123456789abcdef" * 4,            # a SHA-256 hex digest
            "attachment ABCD2345 in item",     # an 8-character Zotero item key
            "path/to/" + "Ab3" * 8 + "_suffix",  # part of a longer token
            "class sk-" + "toggleable__label-arrow",  # a kebab-case CSS class
            "docs/pypi-" + "trusted-publishing-with-github-actions-and-deployment-environments",
        ]
        for text in ordinary:
            with self.subTest(text=text):
                self.assertFalse(
                    [label for label, p in CREDENTIAL_PATTERNS.items() if p.search(text)],
                )

    def test_email_domain_allowlist_is_anchored_on_the_domain(self):
        lookalike = "x@my" + "example.com"
        self.assertEqual(email_hits(f"write to {lookalike}"), [lookalike])
        self.assertEqual(email_hits("a@" + "example.com, b@sub." + "example.org"), [])
        self.assertEqual(email_hits("c@users." + "noreply.github.com"), [])
        accented = "josé@" + "mail.example.net"
        self.assertEqual(email_hits(f"from {accented}"), [accented])

    def test_home_directory_with_non_ascii_account_is_caught(self):
        samples = (
            "/home/" + "élodie" + "/papers",
            "C:" + chr(92) + "Users" + chr(92) + "Øystein" + chr(92) + "Zotero",
            "/Users/" + "Åsa" + "/Zotero",
        )
        for sample in samples:
            with self.subTest(sample=sample):
                names = [m.group(1) for p in HOME_DIRECTORY_PATTERNS for m in p.finditer(sample)]
                self.assertTrue(names, "no home-directory pattern matched")
                self.assertTrue(all(n.lower() not in PLACEHOLDER_NAMES for n in names))

    def test_tracked_files_outside_the_old_suffix_list_are_scanned(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _temp_repo(tmp)
            for name in ("CITATION.cff", "figure.svg", "paper.tex", "data.xml"):
                (root / name).write_text("see /home/you/x\n", encoding="utf-8")
            _git(root, "add", ".")
            contents, undecodable = scan_repository(root)
            self.assertEqual(
                sorted(contents), ["CITATION.cff", "data.xml", "figure.svg", "paper.tex"]
            )
            self.assertEqual(undecodable, [])

    def test_utf16_text_with_a_bom_is_decoded_and_scanned(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _temp_repo(tmp)
            text = "see /home/" + "private_account_demo" + "/paper.pdf\n"
            (root / "notes.txt").write_bytes(text.encode("utf-16"))  # writes a BOM
            _git(root, "add", "notes.txt")
            contents, undecodable = scan_repository(root)
            self.assertEqual(undecodable, [])
            self.assertIn("private_account_demo", contents["notes.txt"])

    def test_undecodable_text_file_is_reported_not_skipped(self):
        latin1 = "café in Latin-1\n".encode("latin-1")
        with tempfile.TemporaryDirectory() as tmp:
            root = _temp_repo(tmp)
            (root / "notes.txt").write_bytes(latin1)
            _git(root, "add", "notes.txt")
            (root / "notes.txt").write_text("clean now\n", encoding="utf-8")
            contents, undecodable = scan_repository(root)
            self.assertEqual(undecodable, ["notes.txt (staged)"])
            (root / "notes.txt").write_bytes(latin1)
            contents, undecodable = scan_repository(root)
            self.assertIn("notes.txt", undecodable)

    def test_known_binary_files_are_not_decoded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _temp_repo(tmp)
            (root / "plot.png").write_bytes(bytes([0x89, 0x50, 0x4E, 0x47, 0xFF, 0xFE, 0x00]))
            _git(root, "add", "plot.png")
            self.assertEqual(scan_repository(root), ({}, []))

    def test_a_deleted_tracked_file_is_not_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _temp_repo(tmp)
            (root / "gone.md").write_text("x\n", encoding="utf-8")
            _git(root, "add", "gone.md")
            _git(root, "commit", "-qm", "seed")
            (root / "gone.md").unlink()
            # The index still holds the file, so a commit would keep it: that copy is scanned.
            self.assertEqual(scan_repository(root), ({"gone.md (staged)": "x\n"}, []))


if __name__ == "__main__":
    unittest.main()
