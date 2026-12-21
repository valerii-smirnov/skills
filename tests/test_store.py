import json
import multiprocessing
import os
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from duel_core.store import Conflict, Store

try:
    from tests.support import sample_preview
except ImportError:
    from support import sample_preview


def _draft(root, gate, results):
    gate.wait(timeout=10)
    results.put(Store(root).draft(sample_preview()))


def _claim(root, gate, results, id, revision):
    gate.wait(timeout=10)
    try:
        Store(root).begin(id, revision, "claude:start:1", {"request": "one"})
    except Conflict:
        results.put("conflict")
    else:
        results.put("claimed")


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "state"
        self.store = Store(self.root)

    def race(self, target, *args):
        gate, results = multiprocessing.Barrier(2), multiprocessing.Queue()
        workers = [multiprocessing.Process(target=target, args=(self.root, gate, results, *args))
                   for _ in range(2)]
        for worker in workers:
            worker.start()
        outputs = [results.get(timeout=15) for _ in workers]
        for worker in workers:
            worker.join(timeout=10)
            self.assertEqual(worker.exitcode, 0)
        return outputs

    def test_concurrent_drafts_find_one_run(self):
        results = self.race(_draft)
        ids = [r["id"] for r in results if "id" in r]
        self.assertEqual(len(ids), 1)
        self.assertIn({"phase": "active", "active_ids": ids}, results)

    def approved(self):
        run = self.store.draft(sample_preview())
        return self.store.approve(run["id"], run["revision"], run["digest"], "high")

    def test_approval_is_bound_to_revision(self):
        run = self.store.draft(sample_preview())
        rev, digest = run["revision"], run["digest"]
        for revision, sent, choice in [
            (rev, "stale", "high"),
            (rev - 1, digest, "high"),
            (rev, digest, {"claude": "high"}),
            (rev, digest, ""),
        ]:
            with self.subTest(revision=revision, digest=sent, choice=choice):
                with self.assertRaises(Conflict):
                    self.store.approve(run["id"], revision, sent, choice)
                self.assertEqual(self.store.load(run["id"]), run)
        choice = {"claude": "medium", "codex": "high"}
        approved = self.store.approve(run["id"], rev, digest, choice)
        self.assertEqual(approved["phase"], "approved")
        self.assertEqual(approved["revision"], rev + 1)
        self.assertEqual(approved["effort"], choice)
        self.assertEqual(self.store.load(run["id"]), approved)
        with self.assertRaises(Conflict):
            self.store.approve(run["id"], approved["revision"], digest, "high")

    def test_changed_terms_need_new_consent(self):
        original = self.store.draft(sample_preview())
        for field in ("spec", "repos", "checks", "superpowers", "models", "effort"):
            with self.subTest(field=field):
                preview = sample_preview()
                preview[field] = "changed"
                fresh = self.store.draft(preview, new_run=True)
                with self.assertRaises(Conflict):
                    self.store.approve(fresh["id"], fresh["revision"], original["digest"], "high")

    def test_intent_survives_restart(self):
        run = self.approved()
        self.assertEqual(run["effort"], {"claude": "high", "codex": "high"})
        outcomes = self.race(_claim, run["id"], run["revision"])
        self.assertCountEqual(outcomes, ["claimed", "conflict"])
        restarted = Store(self.root)
        current = restarted.load(run["id"])
        op = "claude:start:1"
        intent = current["operations"][op]
        self.assertEqual(intent["status"], "pending")
        self.assertEqual(intent["payload"], {"request": "one"})
        self.assertRegex(intent["input_hash"], "^[0-9a-f]{64}$")
        self.assertIsNone(intent["receipt"])
        for request in ("one", "two"):
            with self.subTest(request=request), self.assertRaises(Conflict):
                restarted.begin(run["id"], current["revision"], op, {"request": request})
        self.assertEqual(restarted.load(run["id"]), current)

    def test_cannot_claim_before_approval(self):
        run = self.store.draft(sample_preview())
        with self.assertRaises(Conflict):
            self.store.begin(run["id"], run["revision"], "codex:start:1", {})
        self.assertEqual(self.store.load(run["id"]), run)

    def test_receipts_survive_interleaved_revisions(self):
        run = self.approved()
        id = run["id"]
        a, b = "claude:start:1", "codex:start:1"
        with self.assertRaises(Conflict):
            self.store.finish(id, a, {})
        self.store.begin(id, run["revision"], a, {"request": "one"})
        peer = Store(self.root)
        second = peer.begin(id, peer.load(id)["revision"], b, {"request": "two"})
        peer.finish(id, b, {"worker": "two"})
        self.store.finish(id, a, {"worker": "one"})
        current = peer.load(id)
        self.assertEqual(current["revision"], second["revision"] + 2)
        for op, worker in [(a, "one"), (b, "two")]:
            with self.subTest(op=op):
                self.assertEqual(current["operations"][op]["receipt"], {"worker": worker})
                self.assertEqual(current["operations"][op]["status"], "done")
                self.assertEqual(self.store.finish(id, op, {"worker": worker}), current)
                with self.assertRaises(Conflict):
                    peer.finish(id, op, {"worker": "other"})
                with self.assertRaises(Conflict):
                    peer.begin(id, current["revision"], op, {})
        self.assertEqual(self.store.load(id), current)

    def test_update_requires_approval_and_revision(self):
        run = self.store.draft(sample_preview())
        id, rev = run["id"], run["revision"]
        with self.assertRaises(Conflict):
            self.store.update(id, rev, {"phase": "approved"})
        approved = self.store.approve(id, rev, run["digest"], "high")
        for field in ("id", "revision", "digest", "preview", "operations", "effort", "phase"):
            with self.subTest(field=field), self.assertRaises(Conflict):
                self.store.update(id, approved["revision"], {field: None})
        self.assertEqual(Store(self.root).load(id), approved)
        updated = self.store.update(id, approved["revision"], {"phase": "running"})
        self.assertEqual(updated["revision"], approved["revision"] + 1)
        self.assertEqual(updated["phase"], "running")
        with self.assertRaises(Conflict):
            self.store.update(id, approved["revision"], {"phase": "cancelled"})
        self.assertEqual(Store(self.root).load(id), updated)

    def test_closed_runs_leave_active_list(self):
        for phase in ("completed", "cancelled"):
            with self.subTest(phase=phase):
                run = self.approved()
                self.store.update(run["id"], run["revision"], {"phase": phase})
                with self.assertRaises(Conflict):
                    self.store.begin(run["id"], run["revision"] + 1, "claude:start:1", {})
        self.assertIn("id", self.store.draft(sample_preview()))

    def test_root_selection(self):
        for config, expected in [
            ({"DUEL_STATE_DIR": str(self.root)}, self.root),
            ({"ORCA_WORKSPACE_ROOT": str(self.root)}, self.root / "var" / "duel"),
            ({"XDG_STATE_HOME": str(self.root)}, self.root / "duel"),
        ]:
            with self.subTest(config=config), patch.dict(os.environ, config, clear=True):
                self.assertEqual(Store().root, expected)
                self.assertEqual(Store(self.root.parent).root, self.root.parent)
                self.assertFalse(self.root.exists())

    def test_read_missing_run_is_inert(self):
        with self.assertRaises(Conflict):
            self.store.load("f" * 32)
        self.assertFalse(self.root.exists())

    def test_bad_root_parent_and_linked_lock_raise_conflict(self):
        regular = self.root.parent / "file"
        regular.write_text("unchanged")
        self.store.draft(sample_preview())
        lock, = self.root.glob("*.lock")
        lock.unlink()
        lock.symlink_to(regular)
        for root in (regular / "state", self.root):
            with self.subTest(root=root), self.assertRaises(Conflict):
                Store(root).draft(sample_preview())
        self.assertEqual(regular.read_text(), "unchanged")

    def test_refuses_unsafe_roots(self):
        base = self.root.parent
        linked, shared, repo = base / "link", base / "public", base / "repo"
        linked.symlink_to(base)
        shared.mkdir()
        shared.chmod(0o755)
        (repo / ".git").mkdir(parents=True)
        for root in (linked / "state", shared, repo / "state", self.root / ".." / "other"):
            with self.subTest(root=root), self.assertRaises(Conflict):
                Store(root).draft(sample_preview())
        self.assertFalse(self.root.exists())
        self.assertFalse((repo / "state").exists())

    def test_rejects_replaced_run_and_database(self):
        run = self.approved()
        id = run["id"]
        path = self.store.path(id)
        for item in (path, path / "state.db", path / "private"):
            with self.subTest(item=item):
                target = item.rename(item.with_suffix(".old"))
                item.symlink_to(target)
                try:
                    with self.assertRaises(Conflict):
                        self.store.load(id)
                    with self.assertRaises(Conflict):
                        self.store.update(id, run["revision"], {"phase": "running"})
                finally:
                    item.unlink()
                    target.rename(item)
        self.assertEqual(self.store.load(id), run)

    def test_damaged_snapshot_identifies_run_on_load_and_discovery(self):
        run = self.store.draft(sample_preview())
        id = run["id"]
        missing_phase = {k: v for k, v in run.items() if k != "phase"}
        for snapshot in ("{", "{}", json.dumps(missing_phase)):
            with closing(sqlite3.connect(self.store.path(id) / "state.db")) as db, db:
                db.execute("UPDATE journal SET snapshot = ?", (snapshot,))
            for operation, arg in ((self.store.load, id), (self.store.draft, sample_preview())):
                with self.subTest(operation=operation.__name__, length=len(snapshot)):
                    with self.assertRaisesRegex(Conflict, id):
                        operation(arg)

    def test_rejects_journal_for_different_run(self):
        run = self.approved()
        other = self.store.draft(sample_preview(), new_run=True)
        source = self.store.path(run["id"]) / "state.db"
        source.replace(self.store.path(other["id"]) / "state.db")
        with self.assertRaises(Conflict):
            self.store.load(other["id"])

    def test_credentials_cannot_enter_journal(self):
        run = self.approved()
        for field in ("token", "API_TOKEN", "authorization", "env", "environ"):
            with self.subTest(field=field):
                payload = {"request": [{field: {"value": "synthetic-only"}}]}
                with self.assertRaises(Conflict):
                    self.store.begin(run["id"], run["revision"], "claude:start:1", payload)
                self.assertEqual(self.store.load(run["id"]), run)

    def test_decline_before_approval_allows_fresh_preview(self):
        run = self.store.draft(sample_preview())
        cancelled = self.store.update(run["id"], run["revision"], {"phase": "cancelled"})
        self.assertEqual(cancelled["phase"], "cancelled")
        with self.assertRaises(Conflict):
            self.store.approve(run["id"], cancelled["revision"], run["digest"], "high")
        self.assertNotEqual(run["id"], self.store.draft(sample_preview())["id"])

    def test_update_cannot_reopen_approval(self):
        run = self.approved()
        with self.assertRaises(Conflict):
            self.store.update(run["id"], run["revision"], {"phase": "awaiting_approval"})

    def test_same_key_independent_runs(self):
        first = self.store.draft(sample_preview())
        second = self.store.draft(sample_preview(), new_run=True)
        self.assertNotEqual(first["id"], second["id"])
        for run in (first, second):
            with self.subTest(run=run["id"]):
                self.assertRegex(run["id"], r"^[a-f0-9]{32}$")
                self.assertEqual(Store(self.root).load(run["id"]), run)
                path = self.store.path(run["id"])
                for directory in ("", "teams", "checks", "judges", "private"):
                    self.assertEqual((path / directory).stat().st_mode & 0o777, 0o700)
        repeated = self.store.draft(sample_preview())
        self.assertCountEqual(repeated["active_ids"], [first["id"], second["id"]])
