"""The release workflow publishes only checked files; Dependabot watches the Python dependencies."""

from __future__ import annotations

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def _load(relative: str) -> dict:
    return yaml.safe_load((ROOT / relative).read_text(encoding="utf-8"))


class GithubReleaseJobTests(unittest.TestCase):
    def setUp(self) -> None:
        self.steps = _load(".github/workflows/release.yml")["jobs"]["github-release"]["steps"]

    def test_every_download_comes_before_any_check(self):
        downloads = [i for i, step in enumerate(self.steps) if "download-artifact" in str(step.get("uses", ""))]
        checks = [i for i, step in enumerate(self.steps) if "run" in step]
        self.assertEqual(len(downloads), 2)
        self.assertLess(max(downloads), min(checks))

    def test_each_artifact_has_its_own_folder(self):
        paths = {
            step["with"]["name"]: step["with"].get("path")
            for step in self.steps
            if "download-artifact" in str(step.get("uses", ""))
        }
        self.assertEqual(paths, {"release-distributions": "dist/", "release-notes": "release-notes/"})
        runs = "\n".join(step.get("run", "") for step in self.steps)
        self.assertIn("release-notes/release-notes.md", runs)
        self.assertNotIn(" release-notes.md", runs)


class DependabotTests(unittest.TestCase):
    def test_python_dependencies_are_watched(self):
        ecosystems = {(entry["package-ecosystem"], entry["directory"]) for entry in _load(".github/dependabot.yml")["updates"]}
        self.assertIn(("github-actions", "/"), ecosystems)
        self.assertIn(("uv", "/"), ecosystems)


if __name__ == "__main__":
    unittest.main()
