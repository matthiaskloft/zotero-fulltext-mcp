"""Run the README's plain-Zotero quick start against a real Zotero without plugins.

Zotero creates its own profile and data folder, the papers arrive through its browser-connector
endpoints, and `zotero-pdf-text setup` runs without options from its `uv tool install` location.
The server is then started from nothing but the entry the real `claude` command registered.
Runs only in the `quickstart` image (docs/live-zotero-test.md), with that tool's own Python.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pymupdf
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ZOTERO = "http://127.0.0.1:23119"
SERVER_NAME = "zotero-fulltext"
HOME = Path.home()
WORKSPACE = HOME / "ZoteroFullText"
LOG = Path("/work/zotero.log")
README = Path("/app/README.md")
# The image runs the first command on a wheel of the tested source, `run_setup` runs the second.
README_COMMANDS = ['uv tool install "zotero-fulltext-mcp[mcp]"', "zotero-pdf-text setup"]
# What a new user's shell has: no variable of this project, and no virtual environment.
ENV = {"HOME": str(HOME), "LANG": "C.UTF-8", "PATH": f"{HOME / '.local/bin'}:/usr/local/bin:/usr/bin:/bin"}

PAPERS = (
    {"title": "Synthetic Zebrafinch Estimator", "author": "Doe", "year": "2020", "doi": "10.1000/quickstart.1",
     "term": "heteroscedasticity", "body": "Heteroscedasticity drives the zebrafinch estimator."},
    {"title": "Synthetic Quokka Comparison", "author": "Roe", "year": "2024", "doi": "10.1000/quickstart.2",
     "term": "marsupial", "body": "One marsupial appears only in this quokka comparison."},
)
ADDED_LATER = {
    "title": "Synthetic Axolotl Survey", "author": "Poe", "year": "2025", "doi": "10.1000/quickstart.3",
    "term": "regeneration", "body": "Limb regeneration is the subject of this axolotl survey.",
}


def check(condition: object, message: str) -> None:
    if not condition:
        raise SystemExit(f"FAILED: {message}")
    print(f"ok: {message}", flush=True)


def post(path: str, body: bytes, content_type: str, **headers: str) -> int:
    """POST to the running Zotero and return the status, or 0 if it does not answer."""
    request = urllib.request.Request(ZOTERO + path, data=body, headers={
        "Content-Type": content_type, "X-Zotero-Connector-API-Version": "3", **headers})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code
    except OSError:
        return 0


def wait_for_zotero(process: subprocess.Popen) -> None:
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise SystemExit(f"FAILED: Zotero exited during startup; inspect {LOG}")
        # Answers once the library is open and can be saved to.
        if post("/connector/getSelectedCollection", b"{}", "application/json") == 200:
            return
        time.sleep(1)
    raise SystemExit(f"FAILED: Zotero was not ready within 120 seconds; inspect {LOG}")


def wait_until_idle() -> None:
    """Wait until Zotero leaves its database alone for five seconds.

    A new Zotero first fills it with its bundled translators and styles for about ten seconds.
    `setup` refuses to copy a database that keeps changing and says to re-run when Zotero is idle.
    """
    def state() -> list[tuple[str, int, int]]:
        found = []
        for path in sorted((HOME / "Zotero").glob("zotero.sqlite*")):
            try:
                found.append((path.name, path.stat().st_mtime_ns, path.stat().st_size))
            except FileNotFoundError:  # the journal comes and goes
                pass
        return found

    last, since, deadline = state(), time.monotonic(), time.monotonic() + 120
    while time.monotonic() - since < 5:
        if time.monotonic() > deadline:
            raise SystemExit("FAILED: Zotero kept writing its database for 120 seconds")
        time.sleep(0.1)
        now = state()
        if now != last:
            last, since = now, time.monotonic()


def add_paper(paper: dict[str, str]) -> None:
    """Save an item with a stored PDF the way the browser connector does."""
    session = paper["doi"]
    item = {
        "id": "paper", "itemType": "journalArticle", "title": paper["title"], "date": paper["year"],
        "DOI": paper["doi"], "creators": [{"firstName": "Jane", "lastName": paper["author"], "creatorType": "author"}],
        "tags": [], "attachments": [],
    }
    payload = {"sessionID": session, "uri": "http://example.com/", "items": [item]}
    status = post("/connector/saveItems", json.dumps(payload).encode(), "application/json")
    check(status == 201, f"Zotero saved the item '{paper['title']}' (status {status})")
    with pymupdf.open() as document:
        document.new_page().insert_text((72, 72), f"{paper['title']}\ndoi:{paper['doi']}\n{paper['body']}")
        pdf = document.tobytes()
    metadata = {"sessionID": session, "parentItemID": "paper", "title": "PDF", "url": "http://example.com/paper.pdf"}
    status = post("/connector/saveAttachment", pdf, "application/pdf", **{"X-Metadata": json.dumps(metadata)})
    check(status == 201, f"Zotero stored its PDF (status {status})")


def run_setup() -> str:
    """The README's command: no options, from wherever `uv tool install` put it."""
    wait_until_idle()
    try:
        result = subprocess.run(
            README_COMMANDS[1].split(), env=ENV, cwd=HOME, text=True, encoding="utf-8",
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=300,
        )
    except subprocess.TimeoutExpired as error:
        print((error.stdout or b"").decode("utf-8", "replace"), flush=True)
        raise SystemExit("FAILED: setup did not finish within 300 seconds; its output is above") from None
    print(result.stdout, flush=True)
    check(result.returncode == 0, f"setup succeeded (exit code {result.returncode})")
    return result.stdout


def registration() -> dict:
    path = HOME / ".claude.json"
    config = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    entry = config.get("mcpServers", {}).get(SERVER_NAME)
    check(entry, f"Claude Code has a user registration '{SERVER_NAME}'")
    return entry


async def ask(entry: dict, term: str) -> tuple[list[str] | str, str]:
    """Start the registered server as a client would; return the titles found and the first passage.

    An error answer is returned as text, so that the checks run outside the client's task groups.
    """
    parameters = StdioServerParameters(command=entry["command"], args=entry["args"], env={**ENV, **entry["env"]}, cwd="/")
    async with stdio_client(parameters) as streams, ClientSession(*streams) as session:
        await session.initialize()
        found = await session.call_tool("search_fulltext", {"query": term})
        if found.is_error:
            return str(found.content), ""
        hits = found.structured_content["results"]
        if not hits:
            return [], ""
        locator = hits[0]["source_locator"]
        passage = await session.call_tool("get_fulltext_chunk", {
            "attachment_key": hits[0]["attachment_key"], "chunk_index": locator["chunk_index"],
            "chunk_sha256": locator["chunk_sha256"]})
        text = str(passage.content) if passage.is_error else passage.structured_content["text"]
        return [hit["title"] for hit in hits], " ".join(text.split())


def search(entry: dict, papers: tuple[dict[str, str], ...]) -> None:
    for paper in papers:
        try:
            titles, passage = asyncio.run(asyncio.wait_for(ask(entry, paper["term"]), timeout=60))
        except TimeoutError:
            raise SystemExit("FAILED: the registered server did not answer within 60 seconds") from None
        check(titles == [paper["title"]], f"a search for '{paper['term']}' finds only '{paper['title']}' (got {titles})")
        check(paper["body"] in passage, "the passage holds the paper's sentence")


def files(folder: Path, pattern: str) -> dict[str, tuple[int, str]]:
    return {str(path): (path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest())
            for path in folder.rglob(pattern)}


def quick_start() -> None:
    block = README.read_text(encoding="utf-8").partition("## Quick start (plain Zotero)")[2].partition("```console\n")[2]
    commands = block.partition("```")[0].splitlines()
    check(commands == README_COMMANDS, f"the README's quick start has the tested commands (found {commands})")
    check(not list((HOME / ".zotero").rglob("*.xpi")), "the Zotero profile holds no plugin")
    status = post("/debug-bridge/execute", b"return 1", "text/plain")
    check(status == 404, f"Zotero has no debug-bridge (status {status})")
    wait_until_idle()  # a save before Zotero has finished starting can fail
    for paper in PAPERS:
        add_paper(paper)
    stored = files(HOME / "Zotero" / "storage", "*.pdf")
    check(len(stored) == len(PAPERS), "the PDFs are in Zotero's default storage folder")

    output = run_setup()
    check(f"PDFs indexed: {len(PAPERS)}\n" in output and "Left out:" not in output, "every PDF was indexed")
    config = (WORKSPACE / "config.json").read_bytes()
    check("linked_attachments" not in json.loads(config), "the config needs no linked folder")
    entry = registration()
    tools = subprocess.run(["uv", "tool", "dir"], env=ENV, check=True, capture_output=True, text=True).stdout.strip()
    check(Path(entry["command"]).is_relative_to(tools), "the registered command is the installed tool")
    search(entry, PAPERS)

    converted = files(WORKSPACE, "*.md")
    converted = {path: state for path, state in converted.items() if any(
        paper["body"] in " ".join(Path(path).read_text(encoding="utf-8").split()) for paper in PAPERS)}
    check(len(converted) >= len(PAPERS), "the converted papers are in the workspace")
    add_paper(ADDED_LATER)
    output = run_setup()
    check(f"PDFs indexed: {len(PAPERS) + 1}\n" in output, "the second run adds the new PDF")
    after = files(WORKSPACE, "*.md")
    check(all(after.get(path) == state for path, state in converted.items()), "it does not convert the others again")
    check((WORKSPACE / "config.json").read_bytes() == config, "it keeps the config")
    check(registration() == entry, "it keeps the registration")
    search(entry, (*PAPERS, ADDED_LATER))
    now = files(HOME / "Zotero" / "storage", "*.pdf")
    check(all(now.get(path) == state for path, state in stored.items()), "the PDFs in Zotero are unchanged")


def main() -> int:
    processes: list[subprocess.Popen] = []
    try:
        processes.append(subprocess.Popen(["Xvfb", ":99", "-screen", "0", "1280x800x24", "-nolisten", "tcp"]))
        for _ in range(50):
            if Path("/tmp/.X11-unix/X99").exists():
                break
            time.sleep(0.1)
        with LOG.open("w", encoding="utf-8") as log:
            # No profile argument: Zotero creates the profile and ~/Zotero itself, as on a first start.
            processes.append(subprocess.Popen(
                ["/opt/zotero/zotero"], env={**ENV, "DISPLAY": ":99"}, stdout=log, stderr=log))
        wait_for_zotero(processes[-1])
        quick_start()
        print("Quick start passed.", flush=True)
        return 0
    finally:
        for process in reversed(processes):
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


if __name__ == "__main__":
    if not Path("/.dockerenv").is_file() or os.environ.get("ZOTERO_QUICKSTART_CONTAINER") != "1":
        sys.exit("Run this in the quickstart container; see docs/live-zotero-test.md.")
    raise SystemExit(main())
