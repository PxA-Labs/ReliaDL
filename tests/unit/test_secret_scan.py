"""
Secret scanning (issue #139): the stdlib check and the gitleaks configuration.

Every key-shaped value here is synthetic and assembled at runtime, so that
neither scanner flags this file itself. The gitleaks tests run only where the
binary is installed, which the Secret Scan workflow guarantees.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "check_secrets.py"
CONFIG = REPO_ROOT / ".gitleaks.toml"
IGNORE_FILE = REPO_ROOT / ".gitleaksignore"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "secret-scan.yml"
GITLEAKS = os.environ.get("GITLEAKS") or shutil.which("gitleaks")


def synthetic_mem0_key() -> str:
    # join, not "*": the compiler would fold that into the .pyc as one key.
    return "m0-" + "".join(["Zq7Rk2Lm9X"] * 4)


def git(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    return subprocess.run(
        ["git", *identity, *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


class TemporaryDirectoryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)


class TestCheckSecretsScript(TemporaryDirectoryTest):
    def setUp(self):
        super().setUp()
        git(self.tmp, "init", "-q")

    def track(self, name: str, content: bytes) -> None:
        (self.tmp / name).write_bytes(content)
        git(self.tmp, "add", name)

    def check(self, root: Path) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPT), str(root)], capture_output=True, text=True, timeout=60
        )

    def test_key_in_a_tracked_file_fails_and_is_not_echoed(self):
        key = synthetic_mem0_key()
        self.track("notes.md", f'# setup\nexport MEM0_API_KEY="{key}"\n'.encode())

        result = self.check(self.tmp)

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("notes.md:2", result.stdout)
        self.assertNotIn(key, result.stdout + result.stderr)
        self.assertNotIn(key[3:13], result.stdout + result.stderr)

    def test_placeholders_pass(self):
        self.track("docs.md", b'MEM0_API_KEY="m0-your-key-here"\nMEM0_API_KEY="<YOUR_MEM0_API_KEY>"\n')

        result = self.check(self.tmp)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_untracked_files_are_not_scanned(self):
        (self.tmp / ".env").write_text(synthetic_mem0_key(), encoding="utf-8")

        self.assertEqual(self.check(self.tmp).returncode, 0)

    def test_key_in_a_file_that_is_not_utf8_is_found(self):
        self.track("blob.bin", b"\xff\xfe\x00 " + synthetic_mem0_key().encode() + b"\x00")

        self.assertEqual(self.check(self.tmp).returncode, 1)

    def test_tracked_file_deleted_from_the_working_tree_is_skipped(self):
        self.track("gone.md", b"nothing here\n")
        (self.tmp / "gone.md").unlink()

        result = self.check(self.tmp)

        self.assertEqual(result.returncode, 0, result.stderr)

    def test_directory_that_is_not_a_repository_is_not_reported_clean(self):
        with tempfile.TemporaryDirectory() as plain:
            result = self.check(Path(plain))

        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("could not list tracked files", result.stderr)

    def test_this_repository_is_clean(self):
        if not (REPO_ROOT / ".git").exists():
            self.skipTest("not a git checkout")

        result = self.check(REPO_ROOT)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class TestScannerConfiguration(unittest.TestCase):
    def test_gitleaks_rule_and_local_check_use_the_same_pattern(self):
        from scripts.check_secrets import MEM0_KEY

        config = CONFIG.read_text(encoding="utf-8")

        self.assertIn(f"regex = '''{MEM0_KEY.pattern.decode()}'''", config)

    def test_ignored_findings_are_fingerprints_and_carry_no_value(self):
        fingerprint = re.compile(r"[0-9a-f]{40}:[^:]+:(mem0-api-key|generic-api-key):\d+")
        text = IGNORE_FILE.read_text(encoding="utf-8")
        entries = [line for line in text.splitlines() if line and not line.startswith("#")]

        self.assertTrue(entries)
        for entry in entries:
            self.assertRegex(entry, fingerprint)
            self.assertEqual(entry, fingerprint.fullmatch(entry).group(0))
        self.assertIsNone(re.search(r"m0-[A-Za-z0-9]{8,}", text))


@unittest.skipUnless(GITLEAKS, "gitleaks is not installed (set GITLEAKS or add it to PATH)")
class TestGitleaksConfiguration(TemporaryDirectoryTest):
    def setUp(self):
        super().setUp()
        self.target = self.tmp / "target"
        self.target.mkdir()

    def scan(self, mode: str, *args: str) -> list:
        report = self.tmp / "report.json"
        result = subprocess.run(
            [GITLEAKS, mode, "--redact", "--no-banner", "--config", str(CONFIG), "--report-format", "json",
             "--report-path", str(report), *args, "."],
            cwd=self.target,
            capture_output=True,
            text=True,
            timeout=60,
        )  # fmt: skip
        self.assertIn(result.returncode, (0, 1), result.stderr)
        return json.loads(report.read_text(encoding="utf-8"))

    def rules(self, mode: str, *args: str) -> set:
        return {finding["RuleID"] for finding in self.scan(mode, *args)}

    def test_mem0_key_is_found(self):
        (self.target / "page.html").write_text(f"<code>{synthetic_mem0_key()}</code>", encoding="utf-8")

        self.assertIn("mem0-api-key", self.rules("dir"))

    def test_documented_aws_examples_are_allowed_but_other_keys_are_not(self):
        key_id = "AKIAIOSFODNN7EXAMPLE"
        published_example = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
        config = self.target / "aws.py"
        config.write_text(f'aws_access_key_id = "{key_id}"\naws_secret_access_key = "{published_example}"\n', encoding="utf-8")
        self.assertEqual(self.scan("dir"), [])

        config.write_text(f'aws_access_key_id = "{"AKIA" + "Z7QK3MXW5RTB2NHD"}"\n', encoding="utf-8")

        self.assertIn("aws-access-token", self.rules("dir"))

    @unittest.skipUnless(shutil.which("bash"), "the workflow step is a bash script")
    def test_workflow_package_step_finds_a_key_in_either_package(self):
        workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        steps = workflow["jobs"]["secret-scan"]["steps"]
        script = next(step["run"] for step in steps if step.get("name") == "Scan built packages")
        # Tests use no network, and the packages are planted below instead of built.
        script = "\n".join(
            line for line in script.splitlines() if not re.search(r"python -m (pip install|build$)", line.strip())
        )
        path = os.pathsep.join([str(Path(GITLEAKS).parent), str(Path(sys.executable).parent), os.environ["PATH"]])
        content = f'KEY = "{synthetic_mem0_key()}"\n' + "# padding\n" * 50

        for planted in ("wheel", "sdist", None):
            with self.subTest(planted=planted):
                work = self.tmp / str(planted)
                (work / "dist").mkdir(parents=True)
                shutil.copy(CONFIG, work)
                with zipfile.ZipFile(work / "dist" / "p-1-py3-none-any.whl", "w", zipfile.ZIP_DEFLATED) as wheel:
                    wheel.writestr("p/settings.py", content if planted == "wheel" else "")
                (work / "settings.py").write_text(content if planted == "sdist" else "", encoding="utf-8")
                with tarfile.open(work / "dist" / "p-1.tar.gz", "w:gz") as sdist:
                    sdist.add(work / "settings.py", arcname="p-1/settings.py")
                (work / "settings.py").unlink()

                result = subprocess.run(
                    ["bash", "-eo", "pipefail", "-c", script],
                    cwd=work,
                    env={**os.environ, "PATH": path, "RUNNER_TEMP": str(work / "tmp")},
                    capture_output=True,
                    text=True,
                    timeout=60,
                )

                self.assertEqual(result.returncode, 1 if planted else 0, result.stdout + result.stderr)
                self.assertNotIn(synthetic_mem0_key(), result.stdout + result.stderr)

    def test_key_removed_by_a_later_commit_is_found_until_its_fingerprint_is_ignored(self):
        git(self.target, "init", "-q")
        notes = self.target / "notes.md"
        for content in (synthetic_mem0_key(), "removed"):
            notes.write_text(f"{content}\n", encoding="utf-8")
            git(self.target, "add", "notes.md")
            git(self.target, "commit", "-qm", "edit")

        findings = self.scan("git")
        self.assertIn("mem0-api-key", {finding["RuleID"] for finding in findings})

        ignored = "".join(f"{finding['Fingerprint']}\n" for finding in findings)
        (self.target / ".gitleaksignore").write_text(ignored, encoding="utf-8")

        self.assertEqual(self.scan("git"), [])


if __name__ == "__main__":
    unittest.main()
