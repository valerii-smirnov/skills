import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from duel_core.store import Conflict, Store
from duel_core.trees import git, prepare, prepare_synthesis, verify_tree
from tests.support import repo_pair, sample_preview


def commit(root):
    subprocess.run([
        "git", "-c", "user.name=Tester", "-c", "user.email=test@example.invalid",
        "commit", "-qam", "Update", "--allow-empty",
    ], cwd=root, check=True)
    return git(root, "rev-parse", "HEAD")


class TreeTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name).resolve()
        self.repos = repo_pair(self.folder)
        self.store = Store(self.folder / "state")
        self.roots = [Path(repo["root"]) for repo in self.repos]
        self.repos[1]["worktree_dir"] = ".claude/worktrees"

    def draft(self, approve=True):
        state = self.store.draft(dict(sample_preview(), repos=self.repos), new_run=True)
        self.id = state["id"]
        if approve:
            state = self.store.approve(self.id, state["revision"], state["digest"], "high")
        self.revision = state["revision"]

    def main_snapshot(self):
        return [(git(root, "status", "--porcelain"), git(root, "rev-parse", "HEAD"),
                 git(root, "symbolic-ref", "HEAD"), (root / "example").read_bytes())
                for root in self.roots]

    def test_two_by_two(self):
        for root in self.roots:
            (root / "example").write_text("private change")
        before = self.main_snapshot()
        self.draft()
        trees = prepare(self.store, self.id, self.revision)
        self.assertEqual(len({t["path"] for t in trees}), 4)
        self.assertEqual(self.main_snapshot(), before)
        for repo in self.repos:
            pair = [entry for entry in trees if entry["repo"] == repo["name"]]
            self.assertEqual({entry["role"] for entry in pair}, {"claude", "codex"})
            for entry in pair:
                path = Path(entry["path"])
                self.assertEqual(path.name, f"DEMO-123-{self.id}-{entry['role']}")
                self.assertEqual(path.name, entry["branch"])
                self.assertEqual(entry["issue"], "DEMO-123")
                self.assertEqual(entry["root"], repo["root"])
                self.assertEqual(entry["base"], repo["base"])
                self.assertEqual(entry["head"], repo["base"])
                self.assertEqual(git(path, "rev-parse", "HEAD"), repo["base"])
                self.assertEqual(git(path, "branch", "--show-current"), path.name)
                self.assertEqual((path / "example").read_text(), repo["name"])
                if repo["name"] == "consumer":
                    self.assertEqual(path.parent, self.roots[1] / ".claude/worktrees")
                else:
                    self.assertTrue(path.is_relative_to(self.store.path(self.id)))
        state = self.store.load(self.id)
        self.assertEqual(state["phase"], "prepared")
        self.assertEqual(state["trees"], trees)

    def refs(self):
        return [(git(root, "for-each-ref", "refs/heads"), git(root, "worktree", "list", "--porcelain"))
                for root in self.roots]

    def assert_preflight_failure(self, error=ValueError):
        before = self.refs()
        with self.assertRaises(error):
            prepare(self.store, self.id, self.revision)
        self.assertEqual(self.refs(), before)
        self.assertEqual(self.store.load(self.id)["operations"], {})

    def test_require_current_approval(self):
        self.draft(approve=False)
        self.assert_preflight_failure(Conflict)
        self.draft()
        self.revision -= 1
        self.assert_preflight_failure(Conflict)

    def test_changed_ref_before_write(self):
        self.draft()
        head = commit(self.folder / "consumer origin")
        self.assert_preflight_failure()
        self.assertEqual(git(self.roots[1], "rev-parse", "origin/main"), head)

    def test_local_ref_without_remote(self):
        for repo in self.repos:
            git(repo["root"], "remote", "remove", "origin")
            repo["ref"] = "main"
        self.draft()
        new = commit(self.roots[1])
        self.assert_preflight_failure()
        self.repos[1]["base"] = new
        self.draft()
        self.assertEqual(len(prepare(self.store, self.id, self.revision)), 4)

    def test_refuse_symlink_collision(self):
        self.draft()
        parent = self.roots[1] / ".claude"
        parent.symlink_to(self.folder, target_is_directory=True)
        self.assert_preflight_failure()
        self.assertFalse((self.folder / "worktrees").exists())
        parent.unlink()
        parent = parent / "worktrees"
        parent.mkdir(parents=True)
        path = parent / f"DEMO-123-{self.id}-codex"
        path.symlink_to(self.folder / "missing")
        self.assert_preflight_failure()
        path.unlink()
        path.mkdir()
        self.assert_preflight_failure()
        self.assertEqual(list(path.iterdir()), [])

    def test_no_partial_prepare_on_taken_branch(self):
        self.draft()
        git(self.roots[1], "branch", f"DEMO-123-{self.id}-codex")
        self.assert_preflight_failure()

    def test_unsafe_inputs(self):
        root = self.roots[1]
        alias = self.folder / "alias"
        alias.symlink_to(root)
        original = self.repos[1]
        for override in [
            {"root": str(alias)}, {"root": str(root / ".git")}, {"root": str(self.roots[0])},
            {"root": str(self.roots[0]) + "/", "base": self.repos[0]["base"]},
            {"name": "../bad"}, {"name": "provider"}, {"worktree_dir": "../wrong"},
            {"worktree_dir": str(self.folder)}, {"worktree_dir": ".other"},
            {"worktree_dir": ".git"}, {"ref": "--help"}, {"base": "HEAD"},
        ]:
            with self.subTest(override=override):
                self.repos[1] = dict(original, **override)
                self.draft()
                self.assert_preflight_failure()

    def test_verify_tree(self):
        self.draft()
        entry = prepare(self.store, self.id, self.revision)[0]
        path = Path(entry["path"])
        head = entry["head"]
        verify_tree(entry, head)
        with self.assertRaises(ValueError):
            verify_tree(entry, self.repos[1]["base"])
        with self.assertRaises(ValueError):
            verify_tree(dict(entry, root=str(self.roots[1])), head)
        alias = self.folder / "link"
        alias.symlink_to(path)
        with self.assertRaises(ValueError):
            verify_tree(dict(entry, path=str(alias)), head)
        git(path, "switch", "-c", "other")
        with self.assertRaises(ValueError):
            verify_tree(entry, head)
        git(path, "switch", entry["branch"])
        (path / "extra").write_text("untracked")
        with self.assertRaises(ValueError):
            verify_tree(entry, head)
        verify_tree(entry, head, clean=False)
        (path / "extra").unlink()
        new_head = commit(path)
        verify_tree(entry, new_head)
        with self.assertRaises(ValueError):
            verify_tree(entry, head)
        with self.assertRaises(ValueError):
            verify_tree(dict(entry, base=self.repos[1]["base"]), new_head)

    def test_reject_submodule_as_repo(self):
        root = self.roots[1]
        git(root, "-c", "protocol.file.allow=always", "submodule", "add",
            str(self.folder / "consumer origin"), "nested")
        self.repos[1]["root"] = str(root / "nested")
        self.draft()
        self.assert_preflight_failure()

    def interrupt(self):
        self.draft()
        paths = []

        def interrupt_after_two(cwd, *args):
            result = git(cwd, *args)
            if args[:2] == ("worktree", "add"):
                paths.append(Path(args[-2]))
                if len(paths) == 2:
                    raise InterruptedError
            return result

        with self.assertRaises(InterruptedError):
            prepare(self.store, self.id, self.revision, interrupt_after_two)
        self.assertEqual(len(paths), 2)
        return paths

    def test_resume_after_partial_prepare(self):
        paths = self.interrupt()
        before = [path.stat().st_ino for path in paths]
        state = self.store.load(self.id)
        self.assertEqual(sorted(op["status"] for op in state["operations"].values()), ["done", "pending"])
        trees = prepare(self.store, self.id, state["revision"])
        self.assertEqual([path.stat().st_ino for path in paths], before)
        self.assertEqual(len({tree["path"] for tree in trees}), 4)
        for root in self.roots:
            listing = git(root, "worktree", "list", "--porcelain")
            self.assertEqual(listing.count("worktree "), 3)
            self.assertNotIn("locked", listing)

    def test_preserve_edits_on_resume(self):
        paths = self.interrupt()
        version = self.store.load(self.id)["revision"]
        for path in paths:
            with self.subTest(path=path):
                extra = path / "extra"
                extra.write_text("keep")
                before = self.refs()
                with self.assertRaises(ValueError):
                    prepare(self.store, self.id, version)
                self.assertEqual(extra.read_text(), "keep")
                self.assertEqual(self.refs(), before)
                extra.unlink()

    def test_resume_refuses_foreign_replacement(self):
        path = self.interrupt()[-1]
        root = self.roots[0]
        branch = git(path, "branch", "--show-current")
        if "locked" in git(root, "worktree", "list", "--porcelain"):
            git(root, "worktree", "unlock", str(path))
        git(root, "worktree", "remove", str(path))
        git(root, "worktree", "add", str(path), branch)
        before = self.refs()
        with self.assertRaises(ValueError):
            prepare(self.store, self.id, self.store.load(self.id)["revision"])
        self.assertEqual(self.refs(), before)

    def test_synthesis_needs_its_own_approval(self):
        self.draft()
        before = self.refs()
        with self.assertRaises(Conflict):
            prepare_synthesis(self.store, self.id, self.revision, {"provider": self.repos[0]["base"]})
        self.assertEqual(self.refs(), before)

    def test_synthesis_pins_only_selected_components(self):
        self.draft()
        entries = prepare(self.store, self.id, self.revision)
        provider = entries[0]
        selected = commit(provider["path"])
        state = self.store.update(self.id, self.store.load(self.id)["revision"],
                                  {"phase": "synthesis_approved"})
        before = self.refs()
        for bases in ({}, {"bad": selected}, {"provider": "HEAD"},
                      {"provider": selected, "consumer": "a" * 40}):
            with self.subTest(bases=bases):
                with self.assertRaises(ValueError):
                    prepare_synthesis(self.store, self.id, state["revision"], bases)
                self.assertEqual(self.refs(), before)
        trees = prepare_synthesis(self.store, self.id, state["revision"], {"provider": selected})
        self.assertEqual(len(trees), 1)
        self.assertEqual(trees[0]["role"], "synthesis")
        self.assertEqual(trees[0]["branch"], f"DEMO-123-{self.id}-synthesis")
        self.assertEqual(trees[0]["base"], selected)
        verify_tree(trees[0], selected)
        state = self.store.load(self.id)
        self.assertEqual(state["synthesis_trees"], trees)
        self.assertEqual(state["trees"], entries)
        self.assertEqual(git(provider["path"], "rev-parse", "HEAD"), selected)
        self.assertEqual(self.refs()[1], before[1])

    def test_blocked_parent_before_writes(self):
        self.draft()
        (self.roots[1] / ".claude").write_text("keep")
        self.assert_preflight_failure()

    def test_cancel_during_add(self):
        self.draft()

        def cancel(cwd, *args):
            result = git(cwd, *args)
            if args[:2] == ("worktree", "add") and cwd == str(self.roots[1]) and args[-2].endswith("-codex"):
                state = self.store.load(self.id)
                self.store.update(self.id, state["revision"], {"phase": "cancelled"})
            return result

        with self.assertRaises(Conflict):
            prepare(self.store, self.id, self.revision, cancel)
        self.assertEqual(self.store.load(self.id)["phase"], "cancelled")

    def test_refuse_foreign_repository_inside_ignored_directory(self):
        self.draft()
        git(self.roots[1], "init", "-q", "-b", "main", ".claude/worktrees")
        self.assert_preflight_failure()

    def test_reject_stale_registration_before_writes(self):
        self.draft()
        target = self.roots[1] / ".claude/worktrees" / f"DEMO-123-{self.id}-codex"
        git(self.roots[1], "worktree", "add", "--detach", str(target), "HEAD")
        target.rename(self.folder / "moved")
        self.assert_preflight_failure()
