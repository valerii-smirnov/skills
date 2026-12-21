import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urlsplit

from duel_core.store import Store
from tests.support import sample_preview


ROOT = Path(__file__).resolve().parents[1]
SKILL = Path("skills/duel")


class DistributionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = Store(self.root / "private state")
        self.run_id = self.store.draft(sample_preview())["id"]
        self.installed = self.root / "installed skill"
        shutil.copytree(ROOT / SKILL, self.installed, symlinks=True,
                        ignore=shutil.ignore_patterns("__pycache__"))

    def test_installed_copy_from_other_cwd(self):
        cwd = self.root / "unrelated"
        cwd.mkdir()
        for script in self.installed.rglob("*.py"):
            self.assertFalse(script.is_symlink())
            script.chmod(0o644)
        for args, expected in [
            (["--help"], {"status": "help"}),
            (["status", "--state-dir", str(self.store.root), "--id", self.run_id],
             {"status": "local", "id": self.run_id, "phase": "awaiting_approval"}),
        ]:
            with self.subTest(action=args[0]):
                result = subprocess.run(
                    [sys.executable, "-B", self.installed / "scripts/duel.py", *args],
                    cwd=cwd, env={"HOME": str(cwd)}, capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                receipt = json.loads(result.stdout)
                self.assertEqual({key: receipt.get(key) for key in expected}, expected)
        self.assertEqual(list(cwd.iterdir()), [])
        self.assertEqual(self.store.load(self.run_id)["revision"], 1)

    def check_assets(self, root, skill):
        referenced = set()
        for document in root.rglob("*.md"):
            self.assertFalse(document.is_symlink())
            text = document.read_text(encoding="utf-8")
            for link in re.findall(r"\]\(([^)]+)\)", text):
                target = urlsplit(link)
                if target.scheme in ("https", "http") or link.startswith("#"):
                    continue
                referenced.add(document.parent / unquote(target.path))
            for asset in re.findall(r'\$DUEL/([^"\s]+)', text):
                referenced.add(skill / asset)
        self.assertIn(skill / "scripts/duel.py", referenced)
        for path in referenced:
            with self.subTest(path=path):
                self.assertTrue(path.resolve().is_relative_to(root))
                self.assertTrue(path.is_file())

    def test_no_external_asset_dependencies(self):
        self.check_assets(self.installed, self.installed)

    def test_published_docs_have_no_cyrillic(self):
        documents = [ROOT / "README.md"]
        for folder in (ROOT / "docs", ROOT / SKILL, ROOT / "tests/scenarios"):
            documents.extend(folder.rglob("*.md"))
        for path in documents:
            with self.subTest(path=path.relative_to(ROOT)):
                for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                    self.assertNotRegex(line, r"[\u0400-\u052f]", f"line {number}")

    def test_release_excludes_run_data(self):
        release = self.root / "release"
        shutil.copytree(self.installed, release / SKILL, symlinks=True)
        shutil.copytree(ROOT / "tests", release / "tests", symlinks=True,
                        ignore=shutil.ignore_patterns("__pycache__"))
        if (ROOT / "README.md").exists():
            shutil.copyfile(ROOT / "README.md", release / "README.md", follow_symlinks=False)

        paths = {path.relative_to(release) for path in release.rglob("*")
                 if path.is_symlink() or path.is_file()}
        required = {Path("README.md"), SKILL / "SKILL.md", Path("tests/scenarios/live.md")}
        self.assertFalse(required - paths, required - paths)
        self.check_assets(release, release / SKILL)
        canaries = [self.run_id.encode(), bytes(self.store.root), b"SQLite format 3\0"]
        allowed = {
            Path("."): {".md"}, SKILL: {".md"}, SKILL / "templates": {".md"},
            SKILL / "references": {".md"}, SKILL / "scripts": {".py"},
            SKILL / "scripts/duel_core": {".py"}, Path("tests"): {".py"},
            Path("tests/fixtures"): {".json"}, Path("tests/scenarios"): {".json", ".md"},
        }
        for relative in paths:
            with self.subTest(path=relative):
                file = release / relative
                self.assertFalse(file.is_symlink())
                self.assertIn(relative.suffix, allowed.get(relative.parent, set()))
                data = file.read_bytes()
                self.assertFalse(any(value in data for value in canaries))
