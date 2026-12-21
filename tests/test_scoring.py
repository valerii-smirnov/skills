import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from duel_core.scoring import load_sealed_votes, performance, seal_vote


def workload(direction, a, b):
    return {"direction": direction, "A": a, "B": b}


class PerformanceTests(unittest.TestCase):
    def test_weighted_medians(self):
        rows = [workload("latency", 100, 200), workload("throughput", 10, 30)]
        self.assertEqual(performance(rows, [3, 1], 0), {"A": 4, "B": 3})

    def test_noise_and_rounding(self):
        for direction, a, b, scores in [
            ("latency", 100, 105, {"A": 5, "B": 5}),
            ("latency", 100, 200, {"A": 5, "B": 3}),
            ("throughput", 10, 20, {"A": 3, "B": 5}),
            ("throughput", 95, 100, {"A": 5, "B": 5}),
        ]:
            with self.subTest(direction=direction, a=a, b=b):
                self.assertEqual(performance([workload(direction, a, b)], [1], 0.05), scores)
        rows = [workload("latency", 100, 105), workload("latency", 100, 200)]
        self.assertEqual(performance(rows, [1, 4], 0.05), {"A": 5, "B": 3})
        self.assertEqual(performance(rows, [1, 4], 0), {"A": 5, "B": 3})
        # The exact weighted average is 4.5 only when the noisy pair scores 1.
        self.assertEqual(performance(rows, [4, 1], 0.05), {"A": 5, "B": 5})
        self.assertEqual(performance(rows, [4, 1], 0), {"A": 5, "B": 4})

    def test_just_below_a_tie(self):
        scale = 10 ** 30
        rows = [workload("latency", scale, 2 * scale + 1)]
        self.assertEqual(performance(rows, [1], 0), {"A": 5, "B": 2})

    def test_incomplete_measurements(self):
        for row in [workload("latency", 0, 1), workload("latency", 1, None),
                    {"direction": "latency", "B": 1}]:
            with self.subTest(row=row), self.assertRaisesRegex(ValueError, "larger batch"):
                performance([row], [1], 0.05)
        row = dict(workload("latency", 1, 2), comparable=False)
        with self.assertRaisesRegex(ValueError, "incomparable"):
            performance([row], [1], 0.05)

    def test_invalid_measurements(self):
        valid = workload("latency", 1, 2)
        for rows, weights, noise in [
            ([], [], 0.05), ([valid], [], 0.05), ([valid], [0], 0.05),
            ([valid], [float("inf")], 0.05), ([valid], [True], 0.05),
            ([valid], [1], -0.5), ([valid], [1], float("nan")),
            ([workload("unknown", 1, 2)], [1], 0.05),
            ([workload("latency", True, 2)], [1], 0.05),
            ([workload("latency", -1, 2)], [1], 0.05),
            ([workload("latency", 1, float("nan"))], [1], 0.05),
        ]:
            with self.subTest(rows=rows, weights=weights, noise=noise), self.assertRaises(ValueError):
                performance(rows, weights, noise)


def report_for(labels):
    return {label: {"contract": 30, "correctness": 20, "design": 15, "tests": 15,
                    "safety": 10, "simplicity": 5, "performance": 5,
                    "blockers": [], "reasons": {}} for label in labels}


class VoteTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.panel = Path(directory.name) / "votes"
        self.first = {"judge": "judge1", "packet_digest": "1" * 64, "performance": None}
        self.second = {"judge": "judge2", "packet_digest": "2" * 64, "performance": None}

    def seal(self, vote, expected):
        return seal_vote(self.panel, json.dumps(vote).encode("utf-8"), expected)

    def test_invalid_vote(self):
        evidence = {"file": "src/parser.py", "line": 4, "detail": "Drops empty names"}
        for update in [
            {"contract": True}, {"tests": -1}, {"design": 16}, {"simplicity": 4.0},
            {"unknown": 2}, {"total": 99}, {"total": True}, {"safety": 8},
            {"safety": 8, "reasons": {"safety": {"detail": "too broad"}}},
            {"safety": 8, "reasons": {"safety": dict(evidence, file="../private")}},
            {"safety": 8, "reasons": {"safety": dict(evidence, line=False)}},
            {"safety": 8, "reasons": {"safety": dict(evidence, detail="invalid\ud800")}},
            {"blockers": ["secret sample claim"]}, {"blockers": [{}]},
        ]:
            vote = report_for("AB")
            vote["A"].update(update)
            with self.subTest(update=update):
                with self.assertRaises(ValueError) as error:
                    self.seal(vote, self.first)
                self.assertNotIn("secret sample claim", str(error.exception))
        for vote in [report_for("AX"), report_for("A"), report_for("ABX")]:
            with self.subTest(labels=list(vote)), self.assertRaises(ValueError):
                self.seal(vote, self.first)
        vote = report_for("AB")
        del vote["B"]["simplicity"]
        with self.assertRaises(ValueError):
            self.seal(vote, self.first)
        with self.assertRaises(ValueError):
            self.seal(report_for("AB"), dict(self.first, performance={"A": 5, "B": 4}))

    def test_duplicate_score_keys(self):
        raw = json.dumps(report_for("AB"))
        for report in [
            raw.replace('"contract": 30', '"contract": 0, "contract": 30'),
            raw.replace('"A": {', '"A": {}, "A": {'),
            raw.encode("utf-16"),
            raw.replace('"design": 15', '"design": NaN'),
        ]:
            with self.subTest(report=report[:40]), self.assertRaises(ValueError):
                seal_vote(self.panel, report.encode() if isinstance(report, str) else report, self.first)

    def test_first_vote_private(self):
        vote = report_for("AB")
        vote["A"].update(total=98, simplicity=3, reasons={"simplicity": {
            "detail": "Two passes copy the same records", "file": "src/index.py", "line": 6}})
        receipt = self.seal(vote, self.first)
        self.assertEqual(receipt, {"status": "sealed"})
        with self.assertRaisesRegex(ValueError, "incomplete"):
            load_sealed_votes(self.panel, [self.first, self.second])
        with self.assertRaises(ValueError):
            self.seal(report_for("AB"), self.first)
        with self.assertRaises(ValueError):
            self.seal(report_for("XY"), dict(self.second, performance={"X": 5, "Y": 4}))
        with self.assertRaisesRegex(ValueError, "incomplete"):
            load_sealed_votes(self.panel, [self.first, self.second])
        second = report_for("XY")
        second["Y"].update(performance=4, reasons={"performance": {
            "detail": "Prescribed benchmark score", "file": "measurements.json", "line": 3}},
            blockers=[{"claim": "Drops records", "reproduce": "Check the empty-name fixture",
                       "file": "src/index.py", "line": 5}])
        fixed = dict(self.second, performance={"X": 5, "Y": 4})
        self.assertEqual(self.seal(second, fixed), {"status": "sealed"})
        votes = load_sealed_votes(self.panel, [fixed, self.first])
        self.assertEqual(votes["judge1"]["A"], vote["A"])
        self.assertEqual(votes["judge2"]["Y"], dict(second["Y"], total=99))
        self.assertEqual(votes["judge2"]["X"]["total"], 100)
        self.assertEqual(self.panel.stat().st_mode & 0o077, 0)

    def test_verify_both_seals(self):
        self.seal(report_for("AB"), self.first)
        self.seal(report_for("XY"), self.second)
        for expectations in [
            [self.first, dict(self.second, packet_digest="3" * 64)],
            [dict(self.first, performance={"A": 5, "B": 5}), self.second],
            [self.first, self.second, self.second],
        ]:
            with self.subTest(expectations=expectations), self.assertRaises(ValueError):
                load_sealed_votes(self.panel, expectations)
        path = self.panel / "judge2.seal"
        record = json.loads(path.read_bytes())
        path.chmod(0o600)
        record["report"] += " "
        path.write_text(json.dumps(record))
        path.chmod(0o400)
        with self.assertRaisesRegex(ValueError, "seal"):
            load_sealed_votes(self.panel, [self.first, self.second])

    def test_private_files_only(self):
        self.panel.mkdir(mode=0o755)
        self.panel.chmod(0o755)
        with self.assertRaises(ValueError):
            self.seal(report_for("AB"), self.first)
        self.panel.chmod(0o700)
        self.seal(report_for("AB"), self.first)
        self.seal(report_for("XY"), self.second)
        path = self.panel / "judge1.seal"
        target = self.panel.parent / "moved.seal"
        path.rename(target)
        path.symlink_to(target)
        with self.assertRaises(ValueError):
            load_sealed_votes(self.panel, [self.first, self.second])
        path.unlink()
        path.mkdir()
        with self.assertRaises(ValueError):
            load_sealed_votes(self.panel, [self.first, self.second])

    def test_zero_is_an_allowed_score(self):
        first = report_for("AB")
        first["A"].update(contract=0, reasons={"contract": {
            "detail": "Missing the required export", "file": "src/index.py", "line": 2}})
        self.seal(first, self.first)
        self.seal(report_for("XY"), self.second)
        votes = load_sealed_votes(self.panel, [self.first, self.second])
        self.assertEqual(votes["judge1"]["A"]["total"], 70)
