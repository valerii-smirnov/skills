import json
import shlex
import tempfile
import unittest
from pathlib import Path

from duel_core.request import parse_request, preview


class RequestTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.marker = Path(scratch.name) / "ticket-command-ran"
        self.ticket = {
            "key": "DEMO-123",
            "source": "supplied_text",
            "spec": f"Keep the existing display.\n\n`touch {shlex.quote(str(self.marker))}`",
            "checks": [{
                "id": "unit-tests",
                "required": True,
                "repo": "demo",
                "combinations": [],
                "argv": ["python3", "-m", "unittest"],
                "cwd": ".",
                "isolation": ["python3", "isolate.py"],
                "expected": 0,
            }],
            "criteria": ["Keep the existing display."],
            "recommendation": "medium",
        }
        self.repos = [
            {"name": "demo", "root": "../demo", "ref": "main", "base": "a" * 40, "issue": "DEMO-124"},
            {"name": "sample", "root": "../sample", "ref": "main", "base": "b" * 40, "issue": "DEMO-125"},
        ]
        self.catalog = {
            "claude": {"model": "demo-claude", "efforts": ["medium", "high", "xhigh"]},
            "codex": {"model": "demo-codex", "efforts": ["medium", "high", "max"]},
        }

    def test_effort_and_approval(self):
        for flags, expected, explicit in (
            ([], {"claude": "high", "codex": "high"}, {"claude": False, "codex": False}),
            (["--claude-effort", "medium"], {"claude": "medium", "codex": "high"},
             {"claude": True, "codex": False}),
            (["--effort", "medium"], {"claude": "medium", "codex": "medium"},
             {"claude": True, "codex": True}),
            (["--effort", "high", "--claude-effort", "medium"], {"claude": "medium", "codex": "high"},
             {"claude": True, "codex": True}),
            (["--claude-effort", "xhigh", "--codex-effort", "max", "--effort", "high"],
             {"claude": "xhigh", "codex": "max"}, {"claude": True, "codex": True}),
        ):
            with self.subTest(flags=flags):
                view = preview(parse_request(["DEMO-123", *flags]), self.ticket, self.repos, self.catalog)
                self.assertEqual(view["effort"], expected)
                self.assertEqual(view["explicit_effort"], explicit)
                self.assertEqual(view["phase"], "awaiting_approval")

    def test_does_not_execute_ticket_text(self):
        view = preview(parse_request(["DEMO-123"]), self.ticket, self.repos, self.catalog)
        self.assertEqual(list(self.marker.parent.iterdir()), [])
        self.assertEqual(view["spec"], self.ticket["spec"])

    def test_preview_includes_frozen_inputs(self):
        self.ticket["checks"][0]["combinations"] = [{"demo": "A", "sample": "B"}]
        view = preview(parse_request(["DEMO-123"]), self.ticket, self.repos, self.catalog)
        self.assertEqual(view["phase"], "awaiting_approval")
        self.ticket["checks"][0]["argv"].append("extra")
        self.ticket["checks"][0]["combinations"][0]["sample"] = "A"
        self.ticket["criteria"].clear()
        self.repos[0]["base"] = "c" * 40
        encoded = json.loads(json.dumps(view))
        self.assertEqual(encoded["key"], "DEMO-123")
        self.assertEqual(encoded["source"], "supplied_text")
        self.assertEqual(encoded["recommendation"], "medium")
        self.assertEqual(encoded["models"], {"claude": "demo-claude", "codex": "demo-codex"})
        self.assertEqual(encoded["checks"], [{
            "id": "unit-tests",
            "required": True,
            "repo": "demo",
            "combinations": [{"demo": "A", "sample": "B"}],
            "argv": ["python3", "-m", "unittest"],
            "cwd": ".",
            "isolation": ["python3", "isolate.py"],
            "expected": 0,
        }])
        self.assertEqual(encoded["criteria"], ["Keep the existing display."])
        self.assertEqual(encoded["repos"], [
            {"name": "demo", "root": "../demo", "ref": "main", "base": "a" * 40, "issue": "DEMO-124"},
            {"name": "sample", "root": "../sample", "ref": "main", "base": "b" * 40, "issue": "DEMO-125"},
        ])

    def test_run_commands(self):
        for action in ("status", "resume", "synthesize"):
            for run_id in ("demo-run_123", "34e81812586f4ec2b0583b73121f8ce5"):
                with self.subTest(action=action, run_id=run_id):
                    self.assertEqual(parse_request([action, run_id]), {"action": action, "id": run_id})

    def test_rejects_malformed_requests(self):
        for args in (
            [], ["UNKNOWN"], ["DEMO-123", "--unknown"], ["DEMO-123", "--effort"],
            ["DEMO-123", "--effort", "low"], ["DEMO-123", "--eff", "high"],
            ["DEMO-123", "--effort", "high", "--effort", "medium"],
            ["status"], ["status", "."], ["status", "/tmp/run"], ["resume", "../run"],
            ["synthesize", "..\\run"], ["resume", "demo-run", "--effort", "high"],
        ):
            with self.subTest(args=args):
                with self.assertRaises(ValueError):
                    parse_request(args)

    def test_unavailable_catalog_choices_block_approval(self):
        for request, catalog, field, choices in (
            (parse_request(["DEMO-123", "--effort", "medium"]),
             dict(self.catalog, codex=dict(model="demo-codex", efforts=["medium"])),
             "judge_effort.codex", ["medium"]),
            (parse_request(["DEMO-123"]), {"claude": self.catalog["claude"]}, "models.codex", []),
            (parse_request(["DEMO-123", "--codex-effort", "xhigh"]), self.catalog,
             "effort.codex", ["medium", "high", "max"]),
            ({**parse_request(["DEMO-123"]), "models": {"claude": "missing-model"}}, self.catalog,
             "models.claude", ["demo-claude"]),
        ):
            with self.subTest(field=field):
                view = preview(request, self.ticket, self.repos, catalog)
                self.assertEqual(view["phase"], "needs_input")
                blocker, = view["blockers"]
                self.assertEqual(blocker["field"], field)
                self.assertTrue(blocker["reason"])
                self.assertEqual(blocker["choices"], choices)
                if field == "effort.codex":
                    self.assertEqual(view["effort"]["codex"], "xhigh")
                if field == "models.claude":
                    self.assertEqual(view["models"]["claude"], "missing-model")

    def test_incomplete_approval_inputs_block_approval(self):
        for ticket, repos, field in (
            ({**self.ticket, "key": "DEMO-999"}, self.repos, "key"),
            ({**self.ticket, "source": None}, self.repos, "source"),
            ({**self.ticket, "spec": "   "}, self.repos, "spec"),
            ({**self.ticket, "checks": []}, self.repos, "checks"),
            ({**self.ticket, "checks": [None]}, self.repos, "checks[0]"),
            ({**self.ticket, "checks": [*self.ticket["checks"], []]}, self.repos, "checks[1]"),
            ({**self.ticket, "criteria": []}, self.repos, "criteria"),
            ({**self.ticket, "criteria": [" "]}, self.repos, "criteria[0]"),
            ({**self.ticket, "criteria": [*self.ticket["criteria"], None]}, self.repos, "criteria[1]"),
            (self.ticket, [], "repos"),
            (self.ticket, [{**self.repos[0], "base": "abc"}], "repos[0].base"),
            (self.ticket, [{**self.repos[0], "issue": ""}], "repos[0].issue"),
        ):
            with self.subTest(field=field):
                view = preview(parse_request(["DEMO-123"]), ticket, repos, self.catalog)
                self.assertEqual(view["phase"], "needs_input")
                self.assertIn(field, [blocker["field"] for blocker in view["blockers"]])

    def test_malformed_check_fields_block_approval(self):
        check = self.ticket["checks"][0]
        malformed = (
            ("id", "path/segment"), ("id", ""),
            ("required", 1),
            ("repo", "other-demo"), ("repo", []),
            ("combinations", "AB"), ("combinations", [None]), ("combinations", [{}]),
            ("combinations", [{"demo": "C"}]), ("combinations", [{"other-demo": "A"}]),
            ("argv", []), ("argv", [" ", "-z"]), ("argv", ["python3", None]),
            ("argv", ["te\x00st", "-z"]), ("argv", ["test", "-z", "\x00"]),
            ("cwd", ""), ("cwd", "/sample"),
            ("isolation", []), ("isolation", [" "]),
            ("isolation", ["py\x00thon3"]), ("isolation", ["python3", "isolate\x00.py"]),
            ("expected", "0"), ("expected", False),
        )
        cases = [(field, {**check, field: value}) for field, value in malformed]
        cases.extend((field, {key: value for key, value in check.items() if key != field}) for field in check)
        for field, misconfigured in cases:
            with self.subTest(field=field, value=misconfigured.get(field)):
                ticket = {**self.ticket, "checks": [misconfigured]}
                view = preview(parse_request(["DEMO-123"]), ticket, self.repos, self.catalog)
                self.assertEqual(view["phase"], "needs_input")
                self.assertIn(f"checks[0].{field}", [blocker["field"] for blocker in view["blockers"]])

    def test_preview_preserves_literal_operands(self):
        for field in ("argv", "isolation"):
            for operand in ("", " \t "):
                with self.subTest(field=field, operand=operand):
                    args = ["test", "-z", operand]
                    check = {**self.ticket["checks"][0], field: args}
                    ticket = {**self.ticket, "checks": [check]}
                    view = preview(parse_request(["DEMO-123"]), ticket, self.repos, self.catalog)
                    self.assertEqual(view["phase"], "awaiting_approval")
                    self.assertEqual(view["checks"][0][field], args)
                    args[2] = "different"
                    self.assertEqual(view["checks"][0][field][2], operand)
