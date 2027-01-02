"""Console-script registration check, independent of pytest's `pythonpath` sys.path override.

`pyproject.toml` sets `[tool.pytest.ini_options] pythonpath = ["src"]`, so every other test
imports `zotero_pdf_text` straight from the source tree regardless of what was actually built and
installed. Entry points come from installed dist-info instead, so this is the one check that
would catch a broken `[project.scripts]` entry or a `[tool.hatch.build.targets.wheel]` packages
mapping that silently drops the console scripts.
"""

from __future__ import annotations

import importlib.metadata as metadata
import re
import shlex
import tomllib
from pathlib import Path

from zotero_pdf_text.cli import build_parser


ROOT = Path(__file__).resolve().parents[1]


def _readme_section(title: str) -> str:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    match = re.search(rf"(?ms)^## {re.escape(title)}\n(.*?)(?=^## |\Z)", readme)
    assert match, title
    return match[1]


def _code_blocks(markdown: str) -> list[tuple[str, str]]:
    return re.findall(r"(?ms)^```(\w*)\n(.*?)^```", markdown)


# GH-293 AC-21
def test_readme_starts_with_the_quick_start_and_keeps_the_plugin_setup_apart() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    titles = re.findall(r"(?m)^## (.+)$", readme)
    blocks = "".join(block for _, block in _code_blocks(_readme_section("Quick start (plain Zotero)")))
    install, setup = 'uv tool install "zotero-fulltext-mcp[mcp]"', "zotero-pdf-text setup\n"

    assert titles[0] == "Quick start (plain Zotero)"
    assert titles.index("Setup with plugins") > 0
    assert blocks.index(install) < blocks.index(setup)


# GH-294 AC-7
def test_readme_installs_with_uv_tool_first_and_pipx_as_the_alternative() -> None:
    section = _readme_section("Install")
    commands = [
        line for _, block in _code_blocks(section) for line in block.splitlines() if " install " in line
    ]
    uv_command = 'uv tool install "zotero-fulltext-mcp[mcp]"'
    pipx_command = 'pipx install "zotero-fulltext-mcp[mcp]"'

    assert commands[:2] == [uv_command, pipx_command]
    assert "alternative" in section[section.index(uv_command) : section.index(pipx_command)].lower()


# GH-294 AC-8
def test_readme_fallbacks_are_a_pypi_venv_then_the_pinned_git_install() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    fallbacks = _code_blocks(_readme_section("Install"))[2:]

    assert [language for language, _ in fallbacks] == ["powershell", "bash", "powershell", "bash"]
    for _, block in fallbacks[:2]:
        assert "venv" in block
        assert re.search(r"""pip install ["']zotero-fulltext-mcp\[mcp\]["']""", block)
        assert "git+" not in block
    for _, block in fallbacks[2:]:
        assert f"zotero-fulltext-mcp[mcp] @ git+{project['urls']['Homepage']}.git@v{project['version']}" in block


# GH-294 AC-9, AC-10
def test_readme_command_blocks_call_the_installed_cli() -> None:
    for title in ("Configure", "Build the index", "Connect your assistant", "Everyday use"):
        blocks = "".join(block for _, block in _code_blocks(_readme_section(title)))

        assert "$python" not in blocks, title
        assert "zotero_pdf_text" not in blocks, title
        if title != "Configure":
            assert "zotero-pdf-text " in blocks, title


# GH-294 AC-15
def test_readme_cli_commands_are_accepted_by_the_parser() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    lines = [line for _, block in _code_blocks(readme) for line in block.splitlines() if "zotero-pdf-text" in line]
    assert lines
    for line in lines:
        assert line.startswith("zotero-pdf-text "), line
        filled = line.replace("$config", "config.json").replace("<DOI>", "10.1000/xyz123")
        # parse_args exits the test with an error for an unknown command or option.
        build_parser().parse_args(shlex.split(filled)[1:])


def test_console_scripts_registered() -> None:
    entry_points = {ep.name for ep in metadata.entry_points(group="console_scripts")}
    assert {"zotero-pdf-text", "zotero-fulltext-mcp"} <= entry_points


def test_release_metadata_and_install_instructions_stay_in_sync() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    locked_project = next(package for package in lock["package"] if package["name"] == project["name"])
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    citation = (ROOT / "CITATION.cff").read_text(encoding="utf-8")

    assert locked_project["version"] == project["version"]
    assert f"@v{project['version']}" in readme
    assert f"{project['name']}[mcp] @ git+https://" in readme
    assert "#egg=" not in readme
    assert f"version: {project['version']}" in citation
    assert (ROOT / project["readme"]).is_file()
    assert (ROOT / project["license"]["file"]).is_file()


def test_legacy_requirements_mcp_range_matches_authoritative_metadata() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    mcp_requirement = project["optional-dependencies"]["mcp"][0]
    requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()

    assert re.fullmatch(r"mcp>=\d+(?:\.\d+)*,<\d+", mcp_requirement)
    assert mcp_requirement in requirements
    assert "PyJWT>=2.14.0" in project["optional-dependencies"]["mcp"]
    assert "PyJWT>=2.14.0" in requirements
