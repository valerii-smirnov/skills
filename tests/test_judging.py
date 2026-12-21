from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from duel_core.acceptance import assess, baseline, pin
from duel_core.events import receive
from duel_core.judging import advance_judging
from duel_core.orca import Orca
from duel_core.scoring import seal_vote
from duel_core.store import Conflict, Store
from duel_core.trees import prepare
from tests.fake_orca import FakeOrca
from tests.support import repo_pair, sample_preview
from tests.test_verdict import row


def judge_workers(fake):
    for role, agent in (("judge1", "claude"), ("judge2", "codex")):
        task, dispatch = "task-" + role, "dispatch-" + role
        fake.responses["task-create:Review " + role] = dict(taskId=task, runId="run-1")
        fake.responses["worker-start:" + agent].update(taskId=task, dispatchId=dispatch)
        show = deepcopy(fake.responses["worker-show:dispatch-" + agent])
        show["dispatch"] = dict(id=dispatch, taskId=task, runId="run-1", status="dispatched")
        fake.responses["worker-show:" + dispatch] = show


class JudgingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.store = Store(self.root / "duel state (local)")
        self.fake = FakeOrca()
        judge_workers(self.fake)
        self.orca = Orca("fake-cli", self.fake)
        self.preview = sample_preview()
        self.preview["repos"] = repo_pair(self.root, ("provider",))
        self.preview["models"] = dict(claude="claude-fable", codex="gpt-astra")
        self.preview["checks"][0].update(isolation=[sys.executable], argv=["-B", "-c", "pass"])
        skills = self.root / "skills"
        skills.mkdir()
        self.preview["superpowers"].update(
            root=str(skills), checked_at="2026-01-01T00:00:00Z",
            files_digest="44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a")

    def verified(self):
        draft = self.store.draft(self.preview, new_run=True)
        self.id = draft["id"]
        state = self.store.approve(self.id, draft["revision"], draft["digest"], "low")
        trees = prepare(self.store, self.id, state["revision"])
        originals = baseline(trees, self.preview["checks"])["originals"]
        reports = {
            tree["role"]: dict(spec_digest=state["digest"], tests="ok", review="ok", repos={
                "provider": dict(head=tree["base"], files=[], unchanged="Already stable")})
            for tree in trees
        }
        snapshot = pin(trees, reports, spec_digest=state["digest"], originals=originals)
        self.store.update(self.id, self.state()["revision"], dict(
            phase="verified", run_id="run-1", roles={}, snapshot=snapshot,
            assessment=assess(snapshot, self.preview["checks"])))
        return snapshot

    def state(self):
        return self.store.load(self.id)

    def advance(self, action, **data):
        event = dict(action=action, revision=self.state()["revision"]) | data
        return advance_judging(self.store, self.id, event, {"orca": self.orca})

    def test_packets_precede_registration(self):
        self.verified()
        review = self.advance("judge")
        self.assertEqual(review["status"], "review")
        self.assertFalse(self.fake.calls)
        self.assertNotIn("mapping", json.dumps(review))
        self.assertEqual(len(set(review["packets"])), 2)
        for folder in review["packets"]:
            contract = (Path(folder) / "contract.txt").read_text()
            self.assertIn(self.preview["spec"], contract)
            self.assertIn("Stable order", contract)
            self.assertNotIn("DEMO-123", contract)
            self.assertNotIn("claude", (Path(folder) / "evidence.txt").read_text())

    def launch(self, **kwargs):
        self.verified()
        review = self.advance("judge", **kwargs)
        self.assertEqual(self.advance("judge", reviewed=review["digest"])["status"], "judging")
        return review

    def test_only_inspected_pair_starts(self):
        self.verified()
        review = self.advance("judge")
        for data in ({}, {"reviewed": "0" * 64}, {"reviewed": review["digest"], "revision": 0}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.advance("judge", **data)
        self.assertFalse(self.fake.calls)
        self.assertEqual(self.advance("judge", reviewed=review["digest"])["status"], "judging")
        self.assertTrue(self.fake.started_together)
        roles = self.state()["roles"]
        specs = [Path(c[c.index("--spec-file") + 1]) for c in self.fake.calls if "task-create" in c]
        self.assertEqual(len(specs), 2)
        for i, agent in enumerate(("claude", "codex")):
            worker = roles[f"judge{i + 1}"]
            self.assertEqual((worker["phase"], worker["agent"], worker["effort"]),
                             ("ready", agent, "high"))
            out = Path(worker["report_dir"])
            self.assertTrue(out.is_dir())
            self.assertEqual(out.parent.parent, self.store.path(self.id) / "judges")
            brief = specs[i].read_text()
            self.assertNotIn(review["packets"][1-i], brief)
            data = json.loads(brief.split("```json\n")[1].split("\n```")[0])
            self.assertEqual(data["packet"], review["packets"][i])
            self.assertEqual(data["report"], str(out / "scores.json"))
        self.assertNotEqual(roles["judge1"]["report_dir"], roles["judge2"]["report_dir"])
        with self.assertRaises(ValueError):
            self.advance("judge", reviewed=review["digest"])
        self.assertEqual(self.fake.count("worker-start"), 2)

    def delivery(self, role, blocker=None):
        worker = self.state()["roles"][role]
        report = Path(worker["report_dir"]) / "scores.json"
        scores = {label: row(98) for label in ("AB" if role == "judge1" else "XY")}
        if blocker:
            scores["A"]["blockers"].append(blocker)
        report.write_text(json.dumps(scores))
        dispatch = worker["dispatch_id"]
        sender = "dispatch:" + dispatch
        self.fake.responses["worker-show:" + dispatch]["dispatch"].update(
            status="completed", assigneeHandle=sender)
        payload = dict(taskId=worker["task_id"], dispatchId=dispatch, reportPath=str(report),
                       outcome="succeeded")
        message = dict(id="done-" + role, run_id="run-1", type="worker_done",
                       from_handle=sender, to_handle="run:run-1", payload=payload)
        self.fake.responses["inbox:run-1"]["messages"].append(message)
        event = dict(message_id=message["id"], type="worker_done")
        result = receive(self.store, self.id, event, self.orca)
        self.assertEqual(result["status"], "reported")
        return report

    def test_release_requires_both_verified_seals(self):
        self.launch()
        with self.assertRaises(ValueError):
            self.advance("seal", role="judge1")
        self.delivery("judge2")
        self.assertEqual(self.advance("seal", role="judge2"), {"status": "sealed"})
        self.delivery("judge1")
        self.assertEqual(self.advance("verdict"), {"status": "incomplete"})
        self.assertNotIn("verdict", self.state())
        self.assertEqual(self.advance("seal", role="judge1"), {"status": "sealed"})
        result = self.advance("verdict")
        self.assertEqual(result["status"], "draw")
        self.assertIn("Draw.", result["report"])
        self.assertEqual(self.state()["phase"], "verdict")
        self.assertEqual(self.state()["verdict"]["means"], {"claude": 98, "codex": 98})

    def test_report_replaced_by_symlink(self):
        self.launch()
        report = self.delivery("judge1")
        report.symlink_to(report.rename(self.root / "other.json"))
        with self.assertRaises(ValueError):
            self.advance("seal", role="judge1")

    def sealed(self, blocker=None):
        self.delivery("judge1", blocker)
        self.advance("seal", role="judge1")
        self.delivery("judge2")
        self.advance("seal", role="judge2")

    def test_require_coordinator_reproductions(self):
        review = self.launch()
        claim = dict(file="example", line=1, claim="Order changed", reproduce="Use two rows")
        self.sealed(claim)
        pending = self.advance("verdict")
        evidence = dict(judge="judge1", label="A", blocker=claim,
                        snapshot_digest=review["snapshot_digest"])
        self.assertEqual(pending, dict(status="incomplete", blockers=[evidence]))
        evidence.update(results=dict(claude="passed", codex="failed"), evidence="repro.log")
        self.assertEqual(self.advance("verdict", decisions=[evidence])["status"], "winner")
        self.assertEqual(self.state()["verdict"]["winner"], "claude")

    def test_changed_source_invalidates_both(self):
        self.launch()
        self.sealed()
        tree = self.state()["snapshot"]["candidates"]["codex"][0]
        path = Path(tree["path"]) / "extra"
        path.touch()
        self.assertEqual(self.advance("verdict"), {"status": "incomplete"})
        path.unlink()
        self.assertEqual(self.state()["phase"], "incomplete")
        with self.assertRaises(ValueError):
            self.advance("verdict")
        self.assertNotIn("verdict", self.state())

    def test_changed_packet_prevents_dispatch(self):
        self.verified()
        review = self.advance("judge")
        (Path(review["packets"][0]) / "contract.txt").write_text("New scope")
        self.assertEqual(self.advance("judge", reviewed=review["digest"]), {"status": "incomplete"})
        self.assertFalse(self.fake.calls)

    def test_explicit_open_only_after_exposure_and_fresh_review(self):
        digest = self.verified()["digest"]
        with self.assertRaises(ValueError):
            self.advance("judge", open_consent=digest)
        first = self.advance("judge")
        exposed = self.advance("judge", exposed=True)
        self.assertEqual(exposed, dict(status="anonymity_failed", snapshot_digest=digest))
        with self.assertRaises(ValueError):
            self.advance("judge", open_consent="0" * 64)
        second = self.advance("judge", open_consent=digest)
        self.assertNotEqual(first["packets"], second["packets"])
        self.assertIn("Open review", (Path(second["packets"][0]) / "contract.txt").read_text())
        with self.assertRaises(ValueError):
            self.advance("judge", reviewed=first["digest"])
        self.assertFalse(self.fake.calls)
        self.advance("judge", reviewed=second["digest"])
        self.sealed()
        self.assertIn("open review", self.advance("verdict")["report"])

    def test_neutral_contract_rebuild(self):
        self.preview["spec"] = "Review for claude"
        self.verified()
        self.assertEqual(self.advance("judge")["status"], "anonymity_failed")
        self.assertFalse(self.fake.calls)
        review = self.advance("judge", contract="Review the ordering.")
        self.assertEqual((Path(review["packets"][0]) / "contract.txt").read_text(),
                         "Review the ordering.")

    def test_exposure_invalidates_launched_panel(self):
        self.launch()
        self.sealed()
        self.assertEqual(self.advance("judge", exposed=True), {"status": "incomplete"})
        with self.assertRaises(ValueError):
            self.advance("verdict")

    def test_require_comparable_approved_measurements(self):
        self.preview["benchmark"] = dict(weights=[1], directions=["latency"], protocol="Trial batches")
        self.verified()
        for values in (None, [], [dict(A=1, B=2, direction="throughput")],
                       [dict(A=1, B=2, direction="latency", comparable=False)]):
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.advance("judge", measurements=values)
        self.assertFalse(self.fake.calls)

    def test_both_panels_get_and_must_follow_reversed_scores(self):
        self.preview["benchmark"] = dict(weights=[1], directions=["latency"], protocol="Trial batches")
        review = self.launch(measurements=[dict(A=1, B=2, direction="latency", comparable=True)])
        scores = []
        for path, labels in zip(review["packets"], ("AB", "XY")):
            evidence = json.loads((Path(path) / "evidence.txt").read_text())
            self.assertTrue(all("performance" in evidence[k] for k in labels))
            scores.append([evidence[k]["performance"] for k in labels])
        self.assertCountEqual(scores[0], [5, 3])
        self.assertEqual(scores[0], scores[1][::-1])
        for role in ("judge1", "judge2"):
            with self.subTest(role=role):
                self.delivery(role)
                with self.assertRaises(ValueError):
                    self.advance("seal", role=role)

    def test_resume_registration_after_catalog_failure(self):
        self.verified()
        review = self.advance("judge")
        self.fake.responses["status"]["app"]["running"] = False
        with self.assertRaises(ValueError):
            self.advance("judge", reviewed=review["digest"])
        self.assertEqual(self.fake.count("worker-start"), 0)
        self.fake.responses["status"]["app"]["running"] = True
        result = self.advance("judge", reviewed=review["digest"])
        self.assertEqual(result["status"], "judging")
        self.assertEqual(self.fake.count("task-create"), 2)
        self.assertEqual(self.fake.count("worker-start"), 2)

    def test_no_unjournaled_votes(self):
        self.launch()
        seals = self.state()["seals"]
        for expected, labels in zip(seals["expectations"], ("AB", "XY")):
            data = {label: row(98) for label in labels}
            seal_vote(seals["panel"], json.dumps(data).encode(), expected)
        self.assertEqual(self.advance("verdict"), {"status": "incomplete"})
        self.delivery("judge1")
        with self.assertRaises(ValueError):
            self.advance("seal", role="judge1")

    def interrupted_vote(self):
        self.launch()
        report = self.delivery("judge1")
        db = sqlite3.connect(self.store.path(self.id) / "state.db")
        try:
            db.execute("""CREATE TRIGGER interrupt BEFORE INSERT ON journal
                          WHEN NEW.action = 'finish'
                          BEGIN SELECT RAISE(ABORT, 'receipt unavailable'); END""")
            with self.assertRaises(Conflict):
                self.advance("seal", role="judge1")
            db.execute("DROP TRIGGER interrupt")
        finally:
            db.close()
        self.store = Store(self.store.root)
        seal = Path(self.state()["seals"]["panel"]) / "judge1.seal"
        self.assertTrue(seal.is_file())
        return report, seal

    def test_recover_published_vote(self):
        _, seal = self.interrupted_vote()
        before = seal.stat()
        os.utime(seal.parent, ns=(0, 0))
        self.assertEqual(self.advance("seal", role="judge1"), {"status": "sealed"})
        self.assertEqual(seal.parent.stat().st_mtime_ns, 0)
        self.assertEqual(seal.stat().st_ino, before.st_ino)
        self.assertEqual(seal.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(self.advance("verdict"), {"status": "incomplete"})
        self.delivery("judge2")
        self.advance("seal", role="judge2")
        self.assertEqual(self.advance("verdict")["status"], "draw")

    def test_retry_unavailable_panel(self):
        _, seal = self.interrupted_vote()
        revision = self.state()["revision"]
        panel = seal.parent
        offline = panel.rename(self.root / "offline")
        panel.touch()
        with self.assertRaises((ValueError, OSError)):
            self.advance("seal", role="judge1")
        panel.unlink()
        offline.rename(panel)
        self.assertEqual(self.state()["revision"], revision)
        self.assertEqual(self.advance("seal", role="judge1"), {"status": "sealed"})
        self.assertEqual(self.advance("verdict"), {"status": "incomplete"})
        self.delivery("judge2")
        self.advance("seal", role="judge2")
        self.assertEqual(self.advance("verdict")["status"], "draw")

    def test_recovery_rejects_replaced_vote(self):
        report, seal = self.interrupted_vote()
        seals = self.state()["seals"]
        original = report.read_bytes()
        replacement = json.dumps({label: row(92) for label in "AB"}).encode()
        seal.unlink()
        seal_vote(seals["panel"], replacement, seals["expectations"][0])
        for data in (replacement, original):
            with self.subTest(report_replaced=data != original), self.assertRaises(ValueError):
                report.write_bytes(data)
                self.advance("seal", role="judge1")
        self.delivery("judge2")
        self.advance("seal", role="judge2")
        self.assertEqual(self.advance("verdict"), {"status": "incomplete"})

    def test_completed_vote_cannot_be_resubmitted_or_replaced(self):
        self.launch()
        report = self.delivery("judge1")
        self.advance("seal", role="judge1")
        self.delivery("judge2")
        self.advance("seal", role="judge2")
        seals = self.state()["seals"]
        seal = Path(seals["panel"]) / "judge1.seal"
        seal.unlink()
        scores = {"A": row(92), "B": row(98)}
        report.write_text(json.dumps(scores))
        with self.subTest(case="resubmit"), self.assertRaises(ValueError):
            self.advance("seal", role="judge1")
        for blocker in (True, False):
            with self.subTest(blocker=blocker):
                seal.unlink(missing_ok=True)
                scores = {"A": row(92), "B": row(98)}
                if blocker:
                    scores["A"]["blockers"].append(dict(
                        file="example", line=1, claim="Order changed", reproduce="Use two rows"))
                seal_vote(seals["panel"], json.dumps(scores).encode(), seals["expectations"][0])
                self.assertEqual(self.advance("verdict"), {"status": "incomplete"})
                self.assertNotIn("verdict", self.state())

    def test_concurrent_seal_publication(self):
        _, seal = self.interrupted_vote()
        seal.unlink()
        self.delivery("judge2")
        link = os.link
        for role in ("judge1", "judge2"):
            with self.subTest(role=role), ThreadPoolExecutor(1) as pool:
                staged, published = Event(), Event()

                def interleave(source, target):
                    if not staged.is_set():
                        staged.set()
                        self.assertTrue(published.wait(5))
                        return link(source, target)
                    link(source, target)
                    published.set()
                    self.assertEqual(first.result(timeout=5), {"status": "sealed"})

                with patch("os.link", new=interleave):
                    first = pool.submit(self.advance, "seal", role=role)
                    self.assertTrue(staged.wait(5))
                    self.assertEqual(self.advance("seal", role=role), {"status": "sealed"})
        self.assertEqual(self.advance("verdict")["status"], "draw")
