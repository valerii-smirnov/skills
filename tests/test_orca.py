import json
import unittest
from subprocess import CompletedProcess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from duel_core.orca import Orca, OrcaError
from duel_core.store import Conflict, Store
from tests.fake_orca import FakeOrca
from tests.support import sample_preview


class OrcaTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = Store(self.root / "state")
        self.preview = sample_preview()
        self.preview["models"] = {"claude": "claude-fable", "codex": "gpt-astra"}
        self.pin = self.root / "skills"
        self.pin.mkdir()
        self.preview["superpowers"].update(
            root=str(self.pin), checked_at="2026-01-01T00:00:00Z",
            files_digest="44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a",
        )
        self.fake = FakeOrca()
        self.orca = Orca("fake-cli", self.fake)
        self.spec = self.root / "test spec.md"
        self.spec.write_text("Write a plan.", encoding="utf-8")

    def register(self):
        draft = self.store.draft(self.preview, new_run=True)
        self.id = draft["id"]
        self.store.approve(self.id, draft["revision"], draft["digest"], "high")
        self.orca.create_run(self.store, self.id)
        self.pair = []
        for agent, model in self.preview["models"].items():
            task = self.orca.create_task(self.store, self.id, agent, self.spec, f"Plan {agent}")
            self.pair.append(dict(role=agent, agent=agent, model=model, effort="high", task_id=task))

    def test_current_workspace_pair(self):
        self.register()
        result = self.orca.start_group(self.store, self.id, self.pair)
        self.assertEqual(self.fake.count("run-create"), 1)
        self.assertEqual(self.fake.count("task-create"), 2)
        self.assertEqual(self.fake.count("worker-start"), 2)
        self.assertTrue(self.fake.started_together)
        for args in self.fake.calls:
            self.assertEqual(args[0], "fake-cli")
            self.assertIn("--json", args)
            self.assertEqual(args[args.index("--environment") + 1], "local")
            self.assertNotIn("check", args)
            self.assertNotIn("new-child", args)
            self.assertNotIn("--from", args)
            if "task-create" in args:
                self.assertEqual(args[args.index("--spec-file") + 1], str(self.spec))
                self.assertIn("--task-title", args)
            if "worker-start" in args:
                agent = args[args.index("--agent") + 1]
                for key, value in [("--run", "run-1"), ("--task", f"task-{agent}"),
                                   ("--worktree", "current"), ("--effort", "high"),
                                   ("--model", self.preview["models"][agent])]:
                    self.assertEqual(args[args.index(key) + 1], value)
                self.assertIn("--keep-open", args)
                for flag in ("--name", "--spec-file", "--repo", "--task-title", "--setup"):
                    self.assertNotIn(flag, args)
        state = self.store.load(self.id)
        self.assertEqual(state["run_id"], "run-1")
        self.assertEqual(state["roles"], result)
        for agent in ("claude", "codex"):
            self.assertEqual(result[agent]["phase"], "ready")
            self.assertEqual(result[agent]["dispatch_id"], f"dispatch-{agent}")
            self.assertEqual(result[agent]["model"], self.preview["models"][agent])

    def test_partial_receipt(self):
        self.register()
        self.fake.responses["worker-start:codex"] = '{"ok":true,"secret":"sensitive"'
        result = self.orca.start_group(self.store, self.id, self.pair)
        self.assertEqual({k: v["phase"] for k, v in result.items()},
                         {"claude": "ready", "codex": "unknown"})
        state = Store(self.store.root).load(self.id)
        self.assertEqual(result, state["roles"])
        self.assertNotIn("sensitive", json.dumps(state))
        self.assertEqual(result["claude"]["dispatch_id"], "dispatch-claude")
        self.assertIn("error", result["codex"])
        with self.assertRaises((Conflict, OrcaError)):
            Orca("fake-cli", self.fake).start_group(self.store, self.id, self.pair)
        self.assertEqual(self.fake.count("worker-start"), 2)

    def test_select_session_cli_once(self):
        for env, expected in [
            ({"ORCA_CLI_COMMAND": "custom cli", "ORCA_DEV_REPO_ROOT": "repo"}, "custom cli"),
            ({"ORCA_DEV_REPO_ROOT": "repo"}, "orca-dev"),
            ({"ORCA_TERMINAL_HANDLE": "here"}, "orca"),
            ({}, "orca-ide"),
        ]:
            with self.subTest(env=env):
                with patch.dict("os.environ", env, clear=True), patch("sys.platform", "linux"):
                    orca = Orca(invoke=self.fake)
                self.assertEqual(orca.call(["run-create", "--objective", "test"])["runId"], "run-1")
                self.assertEqual(self.fake.calls[-1][0], expected)

    def test_inspect(self):
        self.assertEqual(self.orca.inspect(), {
            "claude": {"model": "claude-fable-5-2", "efforts": ["high"]},
            "codex": {"model": "gpt-6.3-astra", "efforts": ["high"]},
        })
        catalog = self.orca.inspect(self.preview["models"])
        self.assertEqual(catalog["claude"]["model"], "claude-fable")
        self.assertEqual(catalog["codex"]["model"], "gpt-astra")
        for args in self.fake.calls:
            if "models" in args:
                self.assertEqual(args[args.index("--worktree") + 1], "current")

    def test_preflight_stops_before_launch(self):
        for key, field, value in [
            ("status", "app", {"running": False}),
            ("status", "runtime", {"reachable": False}),
            ("status", "caller", {"live": False}),
            ("installed", "agents", [{"id": "claude"}]),
            ("models:codex", "models", None),
            ("models:codex", "models", [{"id": "other"}]),
            ("models:claude", "models", [{"id": "claude-fable", "efforts": [{"value": "low"}]}]),
            ("models:claude", "agent", "codex"),
        ]:
            with self.subTest(key=key, field=field, value=value):
                self.register()
                with patch.dict(self.fake.responses[key], {field: value}), self.assertRaises(OrcaError):
                    self.orca.start_group(self.store, self.id, self.pair)
                self.assertEqual(self.fake.count("worker-start"), 0)

    def test_pin_must_still_match(self):
        self.register()
        (self.pin / "new").write_text("drift")
        with self.assertRaises(ValueError):
            self.orca.start_group(self.store, self.id, self.pair)
        self.assertEqual(self.fake.count("worker-start"), 0)

    def test_verify_effective_launch(self):
        for field in ("agent", "model", "effort"):
            with self.subTest(field=field):
                self.register()
                worker = self.fake.responses["worker-show:dispatch-codex"]["worker"]
                effective = worker["startOptions"]["launch"]["effective"]
                with patch.dict(effective, {field: "different"}):
                    result = self.orca.start_group(self.store, self.id, self.pair)
                self.assertEqual(result["claude"]["phase"], "ready")
                self.assertEqual(result["codex"]["phase"], "paused")
                self.assertEqual(result["codex"]["effective"][field], "different")
                self.assertEqual(result["codex"]["dispatch_id"], "dispatch-codex")
                self.assertIn("--full", next(args for args in self.fake.calls
                                               if "worker-show" in args))

    def test_unconfirmed_dispatch(self):
        for key, patch_data in [
            ("worker-start:codex", {"state": "turn_not_observed"}),
            ("worker-start:codex", {"taskId": "foreign"}),
            ("worker-start:codex", {"runId": "foreign"}),
            ("worker-start:codex", {"dispatchId": None}),
            ("worker-show:dispatch-codex", {"dispatch": {"id": "foreign"}}),
            ("worker-show:dispatch-codex", {"worker": None}),
        ]:
            with self.subTest(key=key, details=patch_data):
                self.register()
                with patch.dict(self.fake.responses[key], patch_data):
                    result = self.orca.start_group(self.store, self.id, self.pair)
                self.assertEqual(result["codex"]["phase"], "unknown")
                self.assertEqual(result["claude"]["phase"], "ready")
                if patch_data.get("state"):
                    self.assertEqual(result["codex"]["dispatch_id"], "dispatch-codex")

    def test_safe_error_receipts(self):
        for response, phase in [
            ({"ok": False, "error": {"message": "sensitive"}}, "unknown"),
            ({"ok": False, "error": {
                "code": "timeout", "message": "sensitive timeout message",
                "data": {"dispatchId": "dispatch-codex", "orchestrationRequestId": "req-3",
                         "command": "sensitive command", "token": "sensitive"},
            }}, "unknown"),
            ({"ok": True, "result": None}, "unknown"),
            ({"ok": True, "result": {"state": "ready"}}, "unknown"),
            ({"ok": False, "result": {"state": "failed", "failedStage": "agent_readiness",
                                      "requestId": "req-2", "dispatchId": "dispatch-codex",
                                      "runId": "run-1", "taskId": "task-codex",
                                      "next": "sensitive"}}, "failed"),
        ]:
            with self.subTest(response=response):
                self.register()
                self.fake.responses["worker-start:codex"] = CompletedProcess(
                    [], 1, json.dumps(response), "sensitive")
                result = self.orca.start_group(self.store, self.id, self.pair)
                self.assertEqual(result["codex"]["phase"], phase)
                if phase == "failed":
                    self.assertEqual(result["codex"]["failed_stage"], "agent_readiness")
                    self.assertEqual(result["codex"]["request_id"], "req-2")
                    self.assertEqual(result["codex"]["dispatch_id"], "dispatch-codex")
                    self.assertIn("next", result["codex"])
                state = self.store.load(self.id)
                if response.get("error", {}).get("code") == "timeout":
                    receipt = state["operations"]["worker-start:codex:1"]["receipt"]
                    self.assertEqual(receipt, state["roles"]["codex"])
                    self.assertEqual(receipt["phase"], "unknown")
                    self.assertEqual(receipt.get("request_id"), "req-3")
                    self.assertEqual(receipt["dispatch_id"], "dispatch-codex")
                self.assertNotIn("sensitive", json.dumps(state))

    def test_reply_via_process(self):
        script = self.root / "fake cli"
        script.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "assert os.environ['DEMO_CALLER'] == 'demo'\n"
            "assert os.getcwd() == os.environ['START_DIR']\n"
            "assert sys.argv[1:7] == ['orchestration','reply','--run','run-1','--id','msg-1']\n"
            "assert sys.argv[7:] == ['--body-file', os.environ['SPEC'], '--environment', 'local', '--json']\n"
            "print(json.dumps({'ok':True,'result':{'messageId':'msg-2', 'body':'sensitive'}}))\n"
        )
        script.chmod(0o700)
        with patch.dict("os.environ", DEMO_CALLER="demo", START_DIR=str(Path.cwd()), SPEC=str(self.spec)):
            receipt = Orca(str(script)).reply("run-1", "msg-1", self.spec)
        self.assertEqual(receipt, {"message_id": "msg-2"})

    def test_missing_executable(self):
        with self.assertRaises(OrcaError):
            Orca(str(self.root / "missing")).inspect()

    def test_registration_receipts(self):
        for result in [{"taskId": "task-1", "runId": "other"}, {"taskId": []}, {}, "{"]:
            with self.subTest(result=result):
                self.fake.responses["task-create:Plan claude"] = result
                with self.assertRaises(OrcaError):
                    self.register()
                state = self.store.load(self.id)
                op = state["operations"]["task-create:claude"]
                self.assertEqual(op["receipt"]["phase"], "unknown")
                self.assertNotIn("claude", state.get("roles", {}))
                with self.assertRaises(Conflict):
                    self.orca.create_task(self.store, self.id, "claude", self.spec, "Plan claude")
                self.assertEqual(self.fake.count("worker-start"), 0)

    def test_unknown_run_creation(self):
        self.fake.responses["run-create"] = {"runId": None}
        with self.assertRaises(OrcaError):
            self.register()
        with self.assertRaises(Conflict):
            self.orca.create_run(self.store, self.id)
        self.assertEqual(self.fake.count("run-create"), 1)
        self.assertEqual(self.fake.count("task-create"), 0)

    def test_nested_task(self):
        self.fake.responses["task-create:Plan claude"] = {
            "task": {"id": "task-claude", "run_id": "run-1"},
        }
        self.register()
        self.assertEqual(self.store.load(self.id)["roles"]["claude"]["task_id"], "task-claude")

    def test_registered_selection_required(self):
        self.register()
        one, two = self.pair
        self.fake.barrier = None
        self.fake.responses["models:codex"]["models"][0]["efforts"].append({"value": "medium"})
        for assignments in [
            [one], [one, one], [one, dict(two, task_id="other")], [one, dict(two, role="other")],
            [one, dict(two, model="gpt-6.3-astra")], [one, dict(two, effort="medium")],
            [one, dict(two, agent="claude", model="claude-fable")],
        ]:
            with self.subTest(assignments=assignments):
                with self.assertRaises(OrcaError):
                    self.orca.start_group(self.store, self.id, assignments)
                self.assertEqual(self.fake.count("worker-start"), 0)

    def test_both_intents_before_first_launch(self):
        self.register()
        def checked(args):
            if "worker-start" in args:
                intent = self.store.load(self.id)["operations"]
                for agent in ("claude", "codex"):
                    op = intent[f"worker-start:{agent}:1"]
                    self.assertEqual(op["status"], "pending")
                    self.assertEqual(op["payload"]["task_id"], f"task-{agent}")
            return self.fake(args)

        self.pair[0]["trace"] = "sensitive"
        result = Orca("fake-cli", checked).start_group(self.store, self.id, self.pair)
        self.assertEqual(result["claude"]["phase"], "ready")
        self.assertNotIn("sensitive", json.dumps(self.store.load(self.id)))

    def test_registration_reads_full_task_binding(self):
        def task_response(args):
            if "task-create" not in args:
                return self.fake(args)
            role = args[args.index("--task-title") + 1].split()[-1]
            task_id = f"task-{role}"
            result = {"taskId": task_id, "status": "pending"}
            if "--full" in args:
                result = {"task": {"id": task_id, "run_id": "run-1", "status": "pending"}}
            return CompletedProcess(args, 0, json.dumps({"ok": True, "result": result}), "")

        self.orca = Orca("fake-cli", task_response)
        self.register()
        self.assertEqual([item["task_id"] for item in self.pair], ["task-claude", "task-codex"])
