"""The git hooks in .githooks refuse a commit when the personal-data guard cannot run.

Kept out of tests/test_no_personal_data.py on purpose: the pre-commit hook runs that file, and these
tests run the hooks.

Each hook is run with ``sh`` from an empty directory and with PATH holding only a directory of
stubs, so "no Python" and "Python without pytest" are real conditions rather than mocks.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

HOOKS = Path(__file__).resolve().parent.parent / ".githooks"


def _find_sh() -> str | None:
    found = shutil.which("sh")
    if found:
        return found
    git = shutil.which("git")
    if git is None:
        return None
    # Git for Windows ships sh next to git but often keeps it off PATH.
    exec_path = Path(subprocess.check_output(["git", "--exec-path"], text=True).strip())
    for parent in exec_path.parents:
        for candidate in (parent / "usr" / "bin" / "sh.exe", parent / "bin" / "sh.exe"):
            if candidate.is_file():
                return str(candidate)
    return None


SH = _find_sh()
pytestmark = pytest.mark.skipif(SH is None, reason="no POSIX sh available to run the hooks")


def _run_hook(name: str, workdir: Path, stub_dir: Path, *args: str) -> subprocess.CompletedProcess:
    assert SH is not None
    env = {"PATH": str(stub_dir)}
    if sys.platform == "win32":
        env["SYSTEMROOT"] = os.environ.get("SYSTEMROOT", r"C:\Windows")
    return subprocess.run(
        [SH, (HOOKS / name).as_posix(), *args],
        cwd=workdir, env=env, capture_output=True, text=True, timeout=60,
    )


def _hook_args(name: str, workdir: Path) -> tuple[str, ...]:
    if name == "commit-msg":
        message = workdir / "COMMIT_EDITMSG"
        message.write_text("A harmless message\n", encoding="utf-8")
        return (str(message),)
    return ()


@pytest.mark.parametrize("hook", ["pre-commit", "commit-msg"])
def test_hook_refuses_when_no_python_is_found(tmp_path, hook):
    workdir, stubs = tmp_path / "repo", tmp_path / "stubs"
    workdir.mkdir()
    stubs.mkdir()
    result = _run_hook(hook, workdir, stubs, *_hook_args(hook, workdir))
    assert result.returncode != 0, result.stderr
    assert "no Python found" in result.stderr
    assert "--no-verify" in result.stderr
    assert "uv sync" in result.stderr


@pytest.mark.parametrize("hook", ["pre-commit", "commit-msg"])
def test_hook_refuses_when_pytest_is_missing(tmp_path, hook):
    workdir, stubs = tmp_path / "repo", tmp_path / "stubs"
    workdir.mkdir()
    stubs.mkdir()
    # An interpreter that fails every command, including "import pytest".
    stub = stubs / "python3"
    stub.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8", newline="\n")
    stub.chmod(0o755)
    result = _run_hook(hook, workdir, stubs, *_hook_args(hook, workdir))
    assert result.returncode != 0, result.stderr
    assert "pytest is not installed" in result.stderr
    assert "--no-verify" in result.stderr
