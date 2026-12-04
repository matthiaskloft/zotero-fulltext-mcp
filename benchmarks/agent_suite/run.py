"""Run the pre-release agent workflow suite with Claude Code (`claude -p`).

    python tools/dev_tests.py agent-suite [--model ID] [--effort LEVEL] [--repeat N] [--scenario ID ...]
                                          [--baseline PATH] [--write-baseline NAME]

Builds the fixture library in a temporary directory, runs each scenario N times in a fresh,
isolated `claude -p` session against the real MCP server, grades every run from its tool trace
and the index, and compares pass counts with the previous baseline. Transcripts and reports go
to test-results/agent-suite/<timestamp>/ (gitignored). See docs/agent-workflow-suite.md.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

SUITE_DIR = Path(__file__).resolve().parent
REPO = SUITE_DIR.parents[1]
if str(SUITE_DIR.parent) not in sys.path:
    sys.path.insert(0, str(SUITE_DIR.parent))
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from agent_suite import checks, fixture  # noqa: E402
from agent_suite.trace import SERVER_NAME, TraceError, parse  # noqa: E402

# The release gate: Haiku at xhigh passed 75 of 75 runs on 0.18.1 at about a tenth of Sonnet medium's cost (#285).
DEFAULT_MODEL = "claude-haiku-5-5"
DEFAULT_EFFORT = "xhigh"
EFFORT_LEVELS = ("default", "low", "medium", "high", "xhigh", "max")
SCENARIO_DIR = SUITE_DIR / "scenarios"
BASELINE_DIR = SUITE_DIR / "baselines"
FATAL = {"isolation_error", "client_error"}


def load_scenarios(ids: list[str] | None) -> list[dict]:
    scenarios = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(SCENARIO_DIR.glob("*.json"))]
    if ids:
        unknown = set(ids) - {s["id"] for s in scenarios}
        if unknown:
            raise SystemExit(f"unknown scenario(s): {sorted(unknown)}")
        scenarios = [s for s in scenarios if s["id"] in ids]
    return scenarios


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def surface_hashes(library: fixture.FixtureLibrary) -> dict[str, str]:
    """Hashes of what the agent reads about the server, so a failure can be traced to a description change."""
    from zotero_pdf_text.config import load_config
    from zotero_pdf_text.mcp_contract import build_mcp_instructions, create_server

    server = create_server(library.db_path, config=load_config(library.config_path))
    tools = asyncio.run(server.list_tools())
    descriptions = json.dumps(sorted((t.name, t.description or "", json.dumps(t.input_schema, sort_keys=True)) for t in tools))
    return {"instructions_sha256": sha256_text(build_mcp_instructions()), "tools_sha256": sha256_text(descriptions)}


def index_reader(library: fixture.FixtureLibrary):
    """Read stored chunks with plain SQL, so a bug in the server's own read path cannot hide itself."""
    import sqlite3

    from zotero_pdf_text.artifacts import resolve_reader_db_path
    from zotero_pdf_text.fts import chunk_sha256

    db = resolve_reader_db_path(library.db_path)

    def read(attachment_key: str, chunk_index: int) -> tuple[str, str] | None:
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
        try:
            row = con.execute(
                "SELECT c.text FROM chunks c JOIN metadata m ON m.record_id = c.record_id "
                "WHERE m.zotero_attachment_key = ? AND c.chunk_index = ?", (attachment_key, chunk_index)).fetchone()
        finally:
            con.close()
        return None if row is None else (row[0], chunk_sha256(row[0]))

    return read


API_KEY_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


def clean_env(keep_api_key: bool = False) -> dict[str, str]:
    """The operator's environment minus Zotero settings and model/config overrides that would change the run.

    API keys are dropped too unless asked for, so runs use the signed-in subscription and are never
    billed to an API account by accident.
    """
    drop = ("ZOTERO_", "ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_", "ANTHROPIC_SMALL_FAST_MODEL", "CLAUDE_CODE_SIMPLE",
            "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_SUBAGENT_MODEL", "CLAUDE_EFFORT") + (() if keep_api_key else API_KEY_VARS)
    return {k: v for k, v in os.environ.items() if not k.startswith(drop)}


def write_mcp_config(path: Path, library: fixture.FixtureLibrary) -> None:
    path.write_text(json.dumps({"mcpServers": {SERVER_NAME: {
        "command": sys.executable,
        "args": ["-m", "zotero_pdf_text.mcp_server", "--db", str(library.db_path), "--config", str(library.config_path)],
        "env": {"PYTHONPATH": str(REPO / "src")},
    }}}, indent=1), encoding="utf-8")


def regraded_setting(run_dir: Path) -> tuple[str | None, str | None]:
    """The model and effort level a saved run was made with; None where its results.json does not say."""
    try:
        meta = json.loads((run_dir / "results.json").read_text(encoding="utf-8"))["meta"]
    except (OSError, ValueError, KeyError):
        return None, None
    effort = meta.get("effort")
    return meta.get("model"), None if effort in (None, "default") else effort


def claude_command(claude: str, mcp_config: Path, model: str, budget: float, effort: str | None = None) -> list[str]:
    return [claude, "-p", "--setting-sources=", "--strict-mcp-config", "--mcp-config", str(mcp_config),
            "--tools", "", "--allowedTools", f"mcp__{SERVER_NAME}", "--permission-prompts", "none",
            "--model", model, "--output-format", "stream-json", "--verbose", "--no-session-persistence",
            "--max-budget-usd", str(budget)] + (["--effort", effort] if effort else [])


def client_version(claude: str) -> str:
    result = subprocess.run([claude, "--version"], capture_output=True, text=True, timeout=60, env=clean_env())
    return result.stdout.strip()


def run_once(command: list[str], prompt: str, workdir: Path, transcript: Path, timeout: int,
             env: dict[str, str] | None = None) -> dict:
    """One isolated session; returns the parsed trace or an error status. Never raises for agent behaviour."""
    started = time.monotonic()
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, encoding="utf-8", cwd=workdir, env=env if env is not None else clean_env(),
                               creationflags=flags, start_new_session=os.name != "nt")
    try:
        stdout, _ = process.communicate(prompt, timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_tree(process)
        stdout, _ = process.communicate()
        transcript.write_text(stdout or "", encoding="utf-8")
        return {"status": "timeout", "seconds": timeout}
    seconds = round(time.monotonic() - started, 1)
    transcript.write_text(stdout, encoding="utf-8")
    return classify(stdout, seconds)


def classify(stdout: str, seconds: float | None) -> dict:
    """Parse a transcript and decide whether it can be graded."""
    try:
        trace = parse(stdout.splitlines())
    except (TraceError, json.JSONDecodeError) as exc:
        return {"status": "trace_error", "detail": str(exc)[:300], "seconds": seconds}
    if (trace.result_subtype or "").startswith("error_max"):
        # The agent ran out of budget or turns: its behaviour, so a failed run, not a broken client.
        return {"status": "budget_exceeded", "detail": trace.result_subtype, "seconds": seconds, "trace": trace}
    if trace.result_subtype != "success" or trace.result_is_error:
        return {"status": "client_error", "detail": trace.final_text[:200], "seconds": seconds, "trace": trace}
    return {"status": "graded", "seconds": seconds, "trace": trace}


def kill_tree(process: subprocess.Popen) -> None:
    """The claude.CMD shim, node and the MCP server: kill them all, or pipes and the index stay held."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True, check=False)
    else:
        import signal
        os.killpg(process.pid, signal.SIGKILL)


def grade_run(outcome: dict, scenario: dict, keys: frozenset[str], index_text) -> dict:
    record = {k: v for k, v in outcome.items() if k != "trace"}
    trace = outcome.get("trace")
    if trace is not None:
        record.update(cost_usd=trace.cost_usd, turns=trace.turns, tool_calls=len(trace.calls),
                      tool_errors=sum(c.is_error for c in trace.calls),
                      tools=[c.name for c in trace.calls],
                      auth=trace.init.get("apiKeySource"),
                      guide_overview_first=bool(trace.calls) and trace.calls[0].name == "guide"
                      and trace.calls[0].arguments.get("topic", "overview") == "overview")
        guard = checks.isolation(trace, keys)
        if not guard.passed:
            record.update(status="isolation_error", detail=guard.detail, passed=False)
            return record
    if outcome["status"] != "graded":
        record["passed"] = False
        if trace is not None:  # hard checks hold in every run, also one that ran out of budget
            hard = dict(scenario, checks=[c for c in scenario["checks"] if c in checks.HARD_CHECKS])
            record["checks"] = [{"name": c.name, "passed": c.passed, "detail": c.detail}
                                for c in checks.grade(trace, hard, index_text)]
        return record
    results = checks.grade(trace, scenario, index_text)
    record["checks"] = [{"name": c.name, "passed": c.passed, "detail": c.detail} for c in results]
    record["passed"] = all(c.passed for c in results)
    record["status"] = "pass" if record["passed"] else "fail"
    return record


def latest_baseline(model: str, effort: str) -> Path | None:
    """The newest committed baseline made with this model and effort level; another setting is not comparable."""
    records = [(p, json.loads(p.read_text(encoding="utf-8"))) for p in BASELINE_DIR.glob("*.json")]
    matching = [(r.get("created", ""), p) for p, r in records
                if r.get("model") == model and r.get("effort", "default") == effort]
    return max(matching)[1] if matching else None


def summarize(scenario: dict, runs: list[dict], baseline: dict | None) -> dict:
    passes = sum(r["passed"] for r in runs)
    hard_failed = any(c["name"] in checks.HARD_CHECKS and not c["passed"] for r in runs for c in r.get("checks", []))
    errors = sorted({r["status"] for r in runs if r["status"] not in {"pass", "fail", "budget_exceeded"}})
    before = (baseline or {}).get("scenarios", {}).get(scenario["id"])
    if hard_failed:
        verdict = "hard_fail"
    elif errors:
        verdict = "error"
    elif before is not None and passes * before["runs"] < before["passes"] * len(runs):
        verdict = "regression"
    elif before is None and passes * 3 < 2 * len(runs):
        verdict = "below_threshold"
    else:
        verdict = "ok"
    def mean(key):
        values = [r[key] for r in runs if r.get(key) is not None]
        return round(sum(values) / len(values), 4) if values else None
    return {"id": scenario["id"], "title": scenario["title"], "passes": passes, "runs": len(runs),
            "baseline": None if before is None else f"{before['passes']}/{before['runs']}",
            "verdict": verdict, "errors": errors, "mean_cost_usd": mean("cost_usd"),
            "mean_tool_calls": mean("tool_calls"), "mean_seconds": mean("seconds"),
            "failed_checks": sorted({c["name"] for r in runs for c in r.get("checks", []) if not c["passed"]})}


def sanitize(text: str, roots: list[Path]) -> str:
    """Replace local roots in every spelling (backslash, slash, JSON-escaped; case-insensitive on Windows)."""
    import re

    flags = re.IGNORECASE if os.name == "nt" else 0
    spellings = {form for r in roots if str(r)
                 for form in (str(r), str(r).replace("\\", "/"), json.dumps(str(r))[1:-1])}
    for form in sorted(spellings, key=len, reverse=True):
        text = re.sub(re.escape(form), "<path>", text, flags=flags)
    return text


def render_summary(meta: dict, rows: list[dict]) -> str:
    lines = [
        "## Agent workflow suite",
        "",
        f"Model `{meta['model']}` (effort: {meta.get('effort', 'default')}), {meta['client_version']}, package {meta['package_version']}, "
        f"{meta['repeat']} runs per scenario. Baseline: {meta['baseline_name'] or 'none'}.",
        "",
        "| Scenario | Passes | Baseline | Verdict | Failed checks | Mean tool calls | Mean cost (USD) |",
        "| --- | ---: | ---: | --- | --- | ---: | ---: |",
    ]
    for row in rows:
        failed = ", ".join(row["failed_checks"] + row["errors"]) or "-"
        lines.append(f"| {row['id']} | {row['passes']}/{row['runs']} | {row['baseline'] or '-'} | {row['verdict']} | "
                     f"{failed} | {row['mean_tool_calls']} | {row['mean_cost_usd']} |")
    total = sum((r["mean_cost_usd"] or 0) * r["runs"] for r in rows)
    lines += ["", f"Total cost about ${total:.2f}; wall time {meta['wall_seconds']:.0f} s. "
              f"Overall: **{'PASS' if meta['passed'] else 'FAIL'}**."]
    if meta["surface_changed"]:
        lines.append("Server instructions or tool descriptions changed since the baseline.")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", help=f"full model id (aliases move); default {DEFAULT_MODEL}")
    parser.add_argument("--effort", choices=EFFORT_LEVELS,
                        help=f"Claude Code's effort level (default {DEFAULT_EFFORT}); 'default' leaves Claude Code's "
                             "own default for the model")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--scenario", action="append", help="run only this scenario id (repeatable)")
    parser.add_argument("--baseline", type=Path, help="baseline to compare with (default: newest committed one with the same model and effort)")
    parser.add_argument("--write-baseline", metavar="NAME", help="also write baselines/NAME.json from this run")
    parser.add_argument("--max-budget-usd", type=float, default=1.0, help="per run")
    parser.add_argument("--timeout", type=int, default=600, help="seconds per run")
    parser.add_argument("--cache", type=Path, default=fixture.PUBLIC_CACHE)
    parser.add_argument("--use-api-key", action="store_true",
                        help="pass ANTHROPIC_API_KEY/ANTHROPIC_AUTH_TOKEN to claude (billed to that API account); "
                             "by default they are removed and runs must use the subscription login")
    parser.add_argument("--regrade", type=Path, metavar="RUN_DIR",
                        help="grade the transcripts of an earlier run again (after a grader change); no model calls")
    args = parser.parse_args(argv)
    if args.write_baseline and (args.regrade or args.scenario):
        # Checked before any model call. The newest baseline is the default comparison, so a partial
        # or regraded one would silently drop or loosen the bar for the other scenarios.
        parser.error("--write-baseline needs a fresh run of the full suite (no --scenario, no --regrade)")
    if args.regrade and (args.effort or args.model):
        parser.error("--model and --effort cannot be set with --regrade: the transcripts keep the setting they "
                     "were made with")

    claude = shutil.which("claude")
    if claude is None and not args.regrade:
        raise SystemExit("claude (Claude Code) is not on PATH")
    scenarios = load_scenarios(args.scenario)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out = REPO / "test-results" / "agent-suite" / f"{stamp}-{os.getpid()}"
    out.mkdir(parents=True)
    if args.regrade:
        transcripts = {s["id"]: sorted(args.regrade.glob(f"{s['id']}-*.jsonl")) for s in scenarios}
        scenarios = [s for s in scenarios if transcripts[s["id"]]]
        args.repeat = max((len(t) for t in transcripts.values()), default=0)
        model, args.effort = regraded_setting(args.regrade)
        args.model = model
    else:
        args.effort = args.effort or DEFAULT_EFFORT
    args.model = args.model or DEFAULT_MODEL
    args.effort = None if args.effort == "default" else args.effort
    baseline_path = args.baseline or latest_baseline(args.model, args.effort or "default")
    baseline = json.loads(baseline_path.read_text(encoding="utf-8")) if baseline_path else None
    started = time.monotonic()

    with tempfile.TemporaryDirectory(prefix="agent-suite-", ignore_cleanup_errors=True) as temp:
        temp_root = Path(temp)
        print("Building fixture library ...", flush=True)
        library = fixture.build(temp_root / "library", cache=args.cache)
        hashes = surface_hashes(library)
        mcp_config = temp_root / "mcp.json"
        write_mcp_config(mcp_config, library)
        command = claude_command(claude or "claude", mcp_config, args.model, args.max_budget_usd, args.effort)
        index_text = index_reader(library)
        from importlib.metadata import version
        meta = {"created": datetime.now(timezone.utc).isoformat(), "model": args.model, "effort": args.effort or "default",
                "client_version": f"regraded {args.regrade.name}" if args.regrade else client_version(claude),
                "package_version": version("zotero-fulltext-mcp"),
                "repeat": args.repeat, "fixture_pdf_sha256": library.pdf_sha256, **hashes,
                "baseline_name": baseline_path.stem if baseline_path else None}
        rows, all_runs, fatal = [], {}, None
        for scenario in scenarios:
            runs = []
            for n in range(len(transcripts[scenario["id"]]) if args.regrade else args.repeat):
                if args.regrade:
                    text = transcripts[scenario["id"]][n].read_text(encoding="utf-8")
                    (out / transcripts[scenario["id"]][n].name).write_text(text, encoding="utf-8")
                    outcome = classify(text, None)
                else:
                    workdir = temp_root / f"cwd-{scenario['id']}-{n}"
                    workdir.mkdir()
                    outcome = run_once(command, scenario["prompt"], workdir, out / f"{scenario['id']}-{n}.jsonl",
                                       args.timeout, env=clean_env(keep_api_key=args.use_api_key))
                record = grade_run(outcome, scenario, library.attachment_keys, index_text)
                if not args.use_api_key and not args.regrade and record.get("auth") not in (None, "none"):
                    # Fail closed: an API key from somewhere other than the environment (settings, helper).
                    record.update(status="client_error", passed=False,
                                  detail=f"authenticated with {record['auth']}, not the subscription login")
                runs.append(record)
                print(f"{scenario['id']} run {n + 1}/{args.repeat}: {record['status']}"
                      + (f" ({record.get('detail')})" if record.get("detail") else ""), flush=True)
                if record["status"] in FATAL:
                    fatal = record
                    break
            all_runs[scenario["id"]] = runs
            rows.append(summarize(scenario, runs, baseline))
            if fatal:
                break
        roots = [temp_root, Path.home(), REPO]

    meta["wall_seconds"] = round(time.monotonic() - started, 1)
    meta["surface_changed"] = bool(baseline) and any(
        baseline.get(k) != meta[k] for k in ("instructions_sha256", "tools_sha256"))
    meta["passed"] = fatal is None and all(r["verdict"] == "ok" for r in rows) and len(rows) == len(scenarios)
    results = {"meta": meta, "scenarios": rows, "runs": all_runs}
    (out / "results.json").write_text(sanitize(json.dumps(results, indent=1), roots), encoding="utf-8")
    summary = render_summary(meta, rows)
    if fatal:
        summary += f"\nStopped early: {fatal['status']} ({fatal.get('detail', '')}).\n"
    summary = sanitize(summary, roots)
    (out / "summary.md").write_text(summary, encoding="utf-8")
    print(summary)
    print(f"Transcripts and results: {out}")

    if args.write_baseline:
        if not meta["passed"]:
            # A regression must be explained, and the suite rerun, before the bar is lowered.
            print("Not writing a baseline: some verdict is not ok.", file=sys.stderr)
            return 1
        record = {k: meta[k] for k in ("created", "model", "effort", "client_version", "package_version", "repeat",
                                         "instructions_sha256", "tools_sha256", "fixture_pdf_sha256")}
        record["scenarios"] = {r["id"]: {k: r[k] for k in ("passes", "runs", "mean_tool_calls", "mean_cost_usd")}
                               for r in rows}
        target = BASELINE_DIR / f"{args.write_baseline}.json"
        target.parent.mkdir(exist_ok=True)
        target.write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8")
        print(f"Baseline written: {target.relative_to(REPO)}")
    return 0 if meta["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
