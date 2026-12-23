"""
Version drift tests.

The package version lives in ``reliadl/_version.py``; everything else either
derives it or is checked against it here. Package-manager manifests are the one
exception to "must equal": they pin SHA-256 values of published release assets,
so they can only move once a release exists. For them the rule is that they are
consistent with themselves and each other, and never ahead of the package.
"""

from __future__ import annotations

import ast
import json
import re
import unittest
from pathlib import Path

import yaml

import reliadl
from reliadl import cli

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
WINGET_ROOT = REPO_ROOT / "packaging" / "winget" / "manifests" / "p" / "PxA-Labs" / "ReliaDL"
FORMULAS = ("Formula/reliadl.rb", "packaging/homebrew/reliadl.rb")


def _read(relative: str) -> str:
    return (REPO_ROOT / relative).read_text(encoding="utf-8")


def _toml_table(text: str, name: str) -> str:
    """Return the body of one TOML table (Python 3.10 has no ``tomllib``)."""
    match = re.search(rf"^\[{re.escape(name)}\]\n(.*?)(?=^\[|\Z)", text, re.M | re.S)
    assert match, f"pyproject.toml has no [{name}] table"
    return match.group(1)


def _source_version() -> str:
    """Read the literal the build backend reads, without importing the package."""
    for node in ast.parse(_read("reliadl/_version.py")).body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "__version__" for t in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError("reliadl/_version.py does not assign __version__")


def _key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _release_tags(text: str) -> set[str]:
    """Versions named by concrete release URLs (templates such as v$version are skipped)."""
    return set(re.findall(r"/releases/(?:download|tag)/v(\d+\.\d+\.\d+)", text))


class TestPackageVersion(unittest.TestCase):
    def test_release_version(self) -> None:
        self.assertEqual(_source_version(), "0.4.0")

    def test_runtime_modules_report_the_source_version(self) -> None:
        self.assertEqual(reliadl.__version__, _source_version())
        self.assertEqual(cli.__version__, _source_version())

    def test_pyproject_derives_the_version(self) -> None:
        pyproject = _read("pyproject.toml")
        project = _toml_table(pyproject, "project")
        self.assertNotRegex(project, r"(?m)^version\s*=")
        self.assertRegex(project, r'(?m)^dynamic\s*=\s*\[\s*"version"\s*\]')
        self.assertIn('attr = "reliadl._version.__version__"', _toml_table(pyproject, "tool.setuptools.dynamic"))

    def test_no_other_module_hard_codes_a_version(self) -> None:
        offenders = [
            str(path.relative_to(REPO_ROOT))
            for path in (REPO_ROOT / "reliadl").rglob("*.py")
            if path.name != "_version.py"
            and re.search(r'(?m)^__version__\s*=\s*["\']', path.read_text(encoding="utf-8"))
        ]
        self.assertEqual(offenders, [])

    def test_cli_guide_shows_the_current_version_output(self) -> None:
        self.assertIn(f"# Output: reliadl {_source_version()}\n", _read("docs/CLI_GUIDE.md"))

    def test_package_workflow_has_no_hard_coded_version(self) -> None:
        """A fallback literal would label packages built from newer source with an old version."""
        workflow = _read(".github/workflows/packages.yml")
        self.assertNotRegex(workflow, r'\bVERSION="\d')
        self.assertNotRegex(workflow, r"default:\s*'v?\d+\.\d+\.\d+'")
        self.assertIn("reliadl/_version.py", workflow)


class TestManifestVersions(unittest.TestCase):
    def _manifest_versions(self) -> dict[str, str]:
        versions: dict[str, str] = {}
        for relative in FORMULAS:
            found = re.findall(r'(?m)^\s*version "([^"]+)"', _read(relative))
            self.assertEqual(len(found), 1, relative)
            versions[relative] = found[0]
        versions["packaging/scoop/reliadl.json"] = json.loads(_read("packaging/scoop/reliadl.json"))["version"]
        directories = [path for path in WINGET_ROOT.iterdir() if path.is_dir()]
        self.assertTrue(directories, "no WinGet manifests")
        for directory in directories:
            for path in directory.glob("*.yaml"):
                data = yaml.safe_load(path.read_text(encoding="utf-8"))
                relative = path.relative_to(REPO_ROOT).as_posix()
                self.assertEqual(data["PackageVersion"], directory.name, relative)
                versions[relative] = data["PackageVersion"]
        return versions

    def test_manifests_agree_with_each_other(self) -> None:
        versions = self._manifest_versions()
        self.assertEqual(len(set(versions.values())), 1, versions)

    def test_manifests_are_never_ahead_of_the_package(self) -> None:
        for relative, version in self._manifest_versions().items():
            self.assertLessEqual(_key(version), _key(_source_version()), relative)

    def test_release_urls_match_the_declared_version(self) -> None:
        for relative, version in self._manifest_versions().items():
            text = _read(relative)
            self.assertLessEqual(_release_tags(text), {version}, relative)
        # Formulas template their URLs; a literal tag there would bypass `version`.
        for relative in FORMULAS:
            urls = re.findall(r'(?m)^\s*url "([^"]+)"', _read(relative))
            self.assertTrue(urls, relative)
            for url in urls:
                self.assertIn("/v#{version}/", url, relative)


if __name__ == "__main__":
    unittest.main()
