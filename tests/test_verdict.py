import json
from pathlib import Path
import random
import sys
from tempfile import TemporaryDirectory
import unittest

from duel_core.acceptance import adjudicate, assess, baseline, pin
from duel_core.packets import build_packets
from duel_core.scoring import seal_vote
from duel_core.store import Store
from duel_core.trees import git, prepare
from duel_core.verdict import render, verdict
from tests.support import repo_pair, sample_preview


TIE = ({"A": 97, "B": 98}, {"X": 98, "Y": 99})
LEAD = ({"A": 98, "B": 98}, {"X": 98, "Y": 99})


def row(total):
    reason = dict(file="example", line=1, detail="Check order on empty input")
    return dict(contract=total - 70, correctness=20, design=15, tests=15, safety=10,
                simplicity=5, performance=5, blockers=[], reasons={"contract": reason})


class VerdictTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        store = Store(self.root / "duel state (local)")
        preview = sample_preview()
        preview["repos"] = repo_pair(self.root, ("provider",))
        preview["checks"][0].update(isolation=[sys.executable], argv=["-B", "-c", "pass"])
        state = store.draft(preview)
        state = store.approve(state["id"], state["revision"], state["digest"], "high")
        entries = prepare(store, state["id"], state["revision"])
        reports = {
            entry["role"]: dict(spec_digest="a" * 64, tests="passed", review="reviewed",
                                repos={"provider": dict(head=entry["base"], files=[],
                                                        unchanged="Already stable")})
            for entry in entries
        }
        originals = baseline(entries, preview["checks"])["originals"]
        self.snapshot = pin(entries, reports, spec_digest="a" * 64, originals=originals)
        self.findings = dict(assessment=assess(self.snapshot, preview["checks"]), decisions=[])

    def panel(self, votes=TIE, seed=0, mismatch=False, open_consent=None, blockers=None,
              performance=(None, None)):
        path = Path(self.enterContext(TemporaryDirectory(dir=self.root)))
        self.mapping = build_packets(self.snapshot, "Stable order", "Passed", path / "packets",
                                     random.Random(seed), open_consent=open_consent)
        self.seals = dict(panel=path / "votes", expectations=[], anonymous=True)
        for i, name in enumerate(("one", "two")):
            expected = dict(judge=f"judge{i + 1}", performance=performance[i],
                            packet_digest=self.mapping["panels"][name]["digest"])
            if mismatch and i == 0:
                expected["packet_digest"] = "0" * 64
            self.seals["expectations"].append(expected)
            if i < len(votes):
                report = {label: row(score) for label, score in votes[i].items()}
                for label in report:
                    report[label]["blockers"] = (blockers or {}).get(label, [])
                    if performance[i] and performance[i][label] < 5:
                        report[label]["performance"] = performance[i][label]
                        report[label]["reasons"]["performance"] = dict(
                            file="measurements", line=1, detail="Measured latency")
                seal_vote(self.seals["panel"], json.dumps(report).encode(), expected)

    def decide(self):
        return verdict(self.snapshot, self.seals, self.mapping, self.findings)

    def test_reversed_labels_and_tie(self):
        for votes, seed, winner, means in (
            (TIE, 0, None, {"claude": 98, "codex": 98}),
            (LEAD, 0, "claude", {"claude": 98.5, "codex": 98}),
            (LEAD, 1, "codex", {"claude": 98, "codex": 98.5}),
        ):
            with self.subTest(seed=seed, winner=winner):
                self.panel(votes, seed)
                result = self.decide()
                self.assertEqual(result["status"], "winner" if winner else "draw")
                self.assertEqual(result["winner"], winner)
                self.assertEqual(result["means"], means)
                self.assertEqual(result["snapshot"], self.snapshot)
                self.assertEqual(result, json.loads(json.dumps(self.decide())))

    def assert_incomplete(self):
        self.assertEqual(self.decide(), {"status": "incomplete"})

    def test_noncomparable(self):
        self.panel(TIE[:1])
        self.assert_incomplete()
        self.panel()
        original = self.findings["assessment"]
        for invalid in (dict(status="incomplete"), dict(competitive=False), dict(results=[]),
                        dict(snapshot_digest="f" * 64), dict(excluded=["claude"])):
            with self.subTest(invalid=invalid):
                self.findings["assessment"] = {**original, **invalid}
                self.assert_incomplete()

    def test_gate_beats_score(self):
        self.panel(LEAD)
        assessment = self.findings["assessment"]
        proofs = []
        for i, role in enumerate(("claude", "codex")):
            failure = assessment["results"][i]
            failure.update(status="failed", exit_code=1)
            self.findings["assessment"] = adjudicate(assessment, proofs)
            self.assert_incomplete()
            proofs.append(dict(snapshot_digest=self.snapshot["digest"], id="unit",
                               combination=failure["combination"], example="empty input",
                               reproduction=f"{role}.log"))
            self.findings["assessment"] = adjudicate(assessment, proofs)
            result = self.decide()
            self.assertEqual(result["status"], "winner" if i == 0 else "neither")
            self.assertEqual(result["excluded"], ["claude"] if i == 0 else ["claude", "codex"])
            self.assertEqual(result["winner"], "codex" if i == 0 else None)
            self.assertEqual(result["ranking"], ["codex"] if i == 0 else [])

    def test_wall_time(self):
        self.panel()
        self.findings["timing"] = dict(started=100, claude=dict(reported=120, planning=8),
                                      codex=dict(reported=140, implementation=12, waiting=0))
        result = self.decide()
        self.assertEqual(result.get("wall_seconds"), 40)
        summary = render(result)
        for value in ("40 s", "8 s", "12 s", "0 s", "unknown"):
            self.assertIn(value, summary)
        self.assertNotIn("60 s", summary)
        self.assertEqual(result["means"], {"claude": 98, "codex": 98})
        for invalid in (None, False, 70):
            with self.subTest(reported=invalid):
                self.findings["timing"]["claude"]["reported"] = invalid
                self.assertIsNone(self.decide()["wall_seconds"])

    def test_summary_explains_score_and_evidence(self):
        self.panel(LEAD)
        self.findings["reports"] = {"claude": "teams/claude/report.md", "judge2": "judge2.json"}
        result = self.decide()
        summary = render(json.loads(json.dumps(result)))
        self.assertIn("claude", summary.splitlines()[0].lower())
        for marker in ("98.5", "0.5", "98", "99", "example:1", "Check order on empty input",
                       "unit", "passed", "teams/claude/report.md", "judge2.json", "provider",
                       "performance", "risk", "unknown"):
            self.assertIn(marker, summary.lower() if marker.islower() else summary)
        for entries in self.snapshot["candidates"].values():
            for entry in entries:
                revision = next(line for line in summary.splitlines() if entry["branch"] in line)
                self.assertIn(entry["head"], revision)
                self.assertIn(f"]({Path(entry['path']).as_uri()})", revision)
        self.panel(LEAD[:1])
        self.assertNotIn("98", render(self.decide()))

    def test_open_review_requires_bound_consent(self):
        digest = self.snapshot["digest"]
        self.panel(open_consent=digest)
        self.assert_incomplete()
        self.seals["anonymous"] = False
        self.assert_incomplete()
        self.seals["open_consent"] = "0" * 64
        self.assert_incomplete()
        self.seals["open_consent"] = digest
        result = self.decide()
        self.assertEqual(result["status"], "draw")
        self.assertEqual(result["mode"], "open")
        self.assertIn("open", render(result).splitlines()[0].lower())
        self.panel()
        self.assertEqual(self.decide()["mode"], "blind")
        self.seals.update(anonymous=False, open_consent=digest)
        self.assert_incomplete()

    def test_judge_blockers_need_independent_paired_reproduction(self):
        blocker = dict(file="example", line=1, claim="Order changed", reproduce="Empty input")
        self.panel(LEAD, blockers={"Y": [blocker]})
        proof = dict(judge="judge2", label="Y", blocker=blocker, snapshot_digest=self.snapshot["digest"],
                     results={"claude": "failed", "codex": "passed"}, evidence="independent.log")
        for invalid in ([], [proof, proof], [dict(proof, label="X")],
                        [dict(proof, snapshot_digest="0" * 64)], [dict(proof, evidence="")],
                        [dict(proof, blocker=dict(blocker, line=4))],
                        [dict(proof, results={"claude": "failed"})],
                        [dict(proof, results={"claude": "failed", "codex": "blocked"})]):
            with self.subTest(decisions=invalid):
                self.findings["decisions"] = invalid
                self.assert_incomplete()
        self.findings["decisions"] = [proof]
        result = self.decide()
        self.assertEqual(result["winner"], "codex")
        self.assertEqual(result["decisions"], [proof])
        self.assertIn("independent.log", render(result))
        proof["results"]["claude"] = "passed"
        self.assertEqual(self.decide()["winner"], "claude")
        self.panel(LEAD, blockers={"Y": [blocker], "A": [blocker]})
        self.findings["decisions"].append(dict(proof, label="A", judge="judge1",
                                               results={"claude": "failed", "codex": "passed"}))
        self.assert_incomplete()

    def test_distinct_blockers_with_shared_reproduction(self):
        first = dict(file="parser.py", line=1, claim="Order changed", reproduce="Empty input")
        for second in (dict(first, file="serializer.py"), dict(first, claim="Unexpected error"),
                       dict(first, reproduce="Nested input")):
            with self.subTest(second=second):
                self.panel(LEAD, blockers={"A": [first], "X": [second]})
                self.findings["decisions"] = [
                    dict(judge="judge1", label="A", blocker=first, snapshot_digest=self.snapshot["digest"],
                         results={"claude": "failed", "codex": "passed"}, evidence="first.log"),
                    dict(judge="judge2", label="X", blocker=second, snapshot_digest=self.snapshot["digest"],
                         results={"claude": "passed", "codex": "failed"}, evidence="second.log"),
                ]
                result = self.decide()
                self.assertEqual(result["status"], "neither")
                self.assertEqual(result["excluded"], ["claude", "codex"])

    def test_packet_commitments_and_anonymity(self):
        for invalid in ("packet", "seal", "digest", "anonymous", "unknown", "snapshot"):
            with self.subTest(invalid=invalid):
                self.panel(mismatch=invalid == "digest")
                if invalid == "packet":
                    folder = Path(self.mapping["panels"]["one"]["path"])
                    (folder / "A.json").write_text("different")
                elif invalid == "seal":
                    (self.seals["panel"] / "judge2.seal").unlink()
                    (self.seals["panel"] / "judge2.seal").write_text("{}")
                elif invalid == "anonymous":
                    self.seals["anonymous"] = False
                elif invalid == "unknown":
                    del self.seals["anonymous"]
                elif invalid == "snapshot":
                    self.snapshot["digest"] = "0" * 64
                self.assert_incomplete()

    def test_changed_head(self):
        self.panel()
        git(self.snapshot["candidates"]["codex"][0]["path"], "-c", "user.name=Tester",
            "-c", "user.email=test@example.invalid", "commit", "-qm", "Drift", "--allow-empty")
        self.assert_incomplete()

    def test_inconsistent_prescribed_performance(self):
        fixed = {"A": 5, "B": 4}
        for second in (None, {"X": 5, "Y": 4}):
            with self.subTest(second=second):
                self.panel(performance=(fixed, second))
                self.assert_incomplete()
        self.panel(performance=(fixed, {"X": 4, "Y": 5}))
        self.assertEqual(self.decide()["winner"], "claude")

    def test_partial_timing_and_report_data(self):
        self.panel()
        self.findings.update(timing={"started": 10, "claude": None}, reports={"codex": None})
        result = self.decide()
        self.assertIsNone(result["wall_seconds"])
        self.assertIn("unknown", render(result))

    def test_modified_mixed_pair_evidence(self):
        self.panel()
        assessment = self.findings["assessment"]
        row = assessment["results"][0]
        row.update(combination={"provider": "A", "consumer": "B"}, status="failed", exit_code=1)
        proof = dict(snapshot_digest=self.snapshot["digest"], id=row["id"],
                     combination=row["combination"], example="empty input",
                     reproduction="matrix.log", provider="provider", consumer="consumer",
                     provider_valid=True, reference_accepted=True, message_accepted=False)
        self.findings["assessment"] = adjudicate(assessment, [proof])
        self.assert_incomplete()
