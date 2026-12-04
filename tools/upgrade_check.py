"""Release checklist P1: build the fixture library with a previous release, read it with this checkout.

Usage: python tools/dev_tests.py upgrade-check vPREV [--keep]

The tag is exported with `git archive` and installed from its own `uv.lock` into a separate
environment under `test-results/`, so the development `.venv` is never touched. That environment
builds the agent-suite fixture library (`benchmarks/agent_suite/fixture.py` from this checkout,
driving the old CLI). This checkout's MCP server then opens the library over stdio and answers a
search, a chunk read and `library_status`. Startup and tool errors are printed as the server
returned them, so the reviewer can check that they name the command that fixes the index.
Exit status is non-zero when any step fails.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import uuid
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SEARCH_QUERY = "rooftop beekeeping"
EXPECTED_KEY = "SUITEA04"

# Runs in the previous release's environment. It refuses to build unless `zotero_pdf_text`
# comes from that environment at the tag's version: otherwise this checkout would build the
# index it then reads, and the check would pass without testing an upgrade.
BUILD_SCRIPT = """
import sys
from importlib.metadata import version
from pathlib import Path
repo, library, venv, expected = sys.argv[1:5]
sys.path.insert(0, repo)
import zotero_pdf_text
module_file = Path(zotero_pdf_text.__file__).resolve()
installed = version("zotero-fulltext-mcp")
print(f"Building with zotero-fulltext-mcp {installed} from {module_file}", flush=True)
if not module_file.is_relative_to(Path(venv).resolve()) or installed != expected:
    sys.exit(f"Expected version {expected} installed under {venv}; refusing to build")
from benchmarks.agent_suite.fixture import build
build(Path(library))
"""


def _env() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("ZOTERO_", "VIRTUAL_ENV", "PYTHON"))}
    env.pop("UV_ENV_FILE", None)
    env.pop("UV_PROJECT_ENVIRONMENT", None)
    env["UV_CACHE_DIR"] = str(ROOT / "test-results" / "tool-runtime" / "cache")
    return env


def _venv_python(venv: Path) -> Path:
    return venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def install_previous(tag: str, work: Path) -> Path:
    """Export `tag` and sync it from its own lockfile into `work/venv-prev`; return its Python."""
    archive, source, venv = work / "prev.zip", work / "prev-src", work / "venv-prev"
    subprocess.run(["git", "archive", "--format=zip", "-o", str(archive), tag], cwd=ROOT, check=True)
    with zipfile.ZipFile(archive) as bundle:
        bundle.extractall(source)
    uv = shutil.which("uv")
    if not uv:
        raise RuntimeError("Install uv and add it to PATH; see docs/dev-test-setup.md")
    env = {**_env(), "UV_PROJECT_ENVIRONMENT": str(venv)}
    subprocess.run([uv, "sync", "--locked", "--no-dev", "--no-editable", "--python", sys.executable],
                   cwd=source, env=env, check=True)
    return _venv_python(venv)


def build_with_previous(python: Path, tag: str, work: Path) -> Path:
    library = work / "library"
    subprocess.run([str(python), "-c", BUILD_SCRIPT, str(ROOT), str(library), str(work / "venv-prev"),
                    tag.removeprefix("v")], cwd=work, env=_env(), check=True)
    return library


def _show(result) -> str:
    if result.structured_content is not None:
        return json.dumps(result.structured_content, indent=2)
    return "\n".join(getattr(item, "text", str(item)) for item in result.content)


async def _read(library: Path, errlog_path: Path) -> list[str]:
    """Make the three P1 calls with this checkout's server; return failure messages."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    env = {**_env(), "PYTHONPATH": str(ROOT / "src")}
    db = library / "converted_text" / "index" / "zotero_text_index.sqlite"
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "zotero_pdf_text.mcp_server", "--db", str(db), "--config", str(library / "config.json")],
        env=env, cwd=str(library),
    )
    failures: list[str] = []
    with errlog_path.open("w", encoding="utf-8") as errlog:
        async with stdio_client(params, errlog=errlog) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()

                search = await session.call_tool("search_fulltext", {"query": SEARCH_QUERY})
                hits = [] if search.is_error else (search.structured_content or {}).get("results", [])
                hit = next((h for h in hits if h.get("attachment_key") == EXPECTED_KEY), None)
                print(f"\n== search_fulltext {SEARCH_QUERY!r}: {len(hits)} hit(s)")
                if search.is_error or hit is None:
                    print(_show(search))
                    failures.append(f"search_fulltext did not return {EXPECTED_KEY}")
                    return failures

                locator = hit["source_locator"]
                chunk = await session.call_tool("get_fulltext_chunk", {
                    "attachment_key": EXPECTED_KEY,
                    "chunk_index": locator["chunk_index"],
                    "chunk_sha256": locator["chunk_sha256"],
                })
                text = "" if chunk.is_error else (chunk.structured_content or {}).get("text", "")
                print(f"\n== get_fulltext_chunk {EXPECTED_KEY} chunk {locator['chunk_index']}: {len(text)} chars")
                if chunk.is_error or "rooftop" not in text.lower():
                    print(_show(chunk))
                    failures.append("get_fulltext_chunk did not return the hit's passage")

                status = await session.call_tool("library_status", {})
                print("\n== library_status")
                if status.is_error:
                    print(_show(status))
                    failures.append("library_status returned an error")
                else:
                    content = status.structured_content or {}
                    print(json.dumps({key: content.get(key) for key in ("index", "library_unavailable_reason")}, indent=2))
                    if (content.get("index") or {}).get("schema_current") is False:
                        print("NOTE: the index reads, but its schema is older than HEAD's. Check whether "
                              "the changelog tells users to rebuild (B3).")
    return failures


def read_with_head(library: Path, work: Path) -> list[str]:
    errlog_path = work / "server-stderr.log"
    try:
        failures = asyncio.run(asyncio.wait_for(_read(library, errlog_path), timeout=120))
    except Exception as exc:  # The server exiting at startup surfaces as a closed connection.
        while isinstance(exc, BaseExceptionGroup) and len(exc.exceptions) == 1:
            exc = exc.exceptions[0]
        failures = [f"the server exited or stopped answering ({type(exc).__name__}: {exc})"]
    stderr = errlog_path.read_text(encoding="utf-8").strip() if errlog_path.is_file() else ""
    if failures and stderr:
        print("\n== server stderr (what an MCP client shows the user)")
        print(stderr)
    return failures


def _remove(path: Path) -> None:
    def make_writable(function, target, _):
        os.chmod(target, stat.S_IWRITE)
        function(target)
    shutil.rmtree(path, onerror=make_writable)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("tag", help="Previous release tag, e.g. v0.17.0")
    parser.add_argument("--keep", action="store_true", help="Keep the work directory after a passing run")
    args = parser.parse_args(argv)
    try:
        import mcp  # noqa: F401
    except ImportError:
        print("Run this with the development environment's Python (uv sync --extra mcp); "
              "the mcp package is missing", file=sys.stderr)
        return 1

    resolved = subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"{args.tag}^{{commit}}"],
                              cwd=ROOT, capture_output=True, text=True)
    if resolved.returncode:
        print(f"Unknown tag {args.tag}; run git fetch --tags", file=sys.stderr)
        return 1
    work = ROOT / "test-results" / f"upgrade-check-{args.tag}-{uuid.uuid4().hex[:8]}"
    work.mkdir(parents=True)
    try:
        python = install_previous(args.tag, work)
        library = build_with_previous(python, args.tag, work)
    except (RuntimeError, subprocess.CalledProcessError) as exc:
        print(f"\nUPGRADE CHECK FAILED before reading: {exc}\nWork directory kept: {work}", file=sys.stderr)
        return 1
    failures = read_with_head(library, work)
    if failures:
        print(f"\nUPGRADE CHECK FAILED ({args.tag} -> HEAD):", file=sys.stderr)
        for failure in failures:
            print(f"- {failure}", file=sys.stderr)
        print(f"Work directory kept: {work}", file=sys.stderr)
        return 1
    print(f"\nUPGRADE CHECK PASSED ({args.tag} -> HEAD)")
    if args.keep:
        print(f"Work directory: {work}")
    else:
        _remove(work)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
