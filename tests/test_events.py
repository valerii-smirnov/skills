import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from duel_core.events import decide, receive
from duel_core.orca import Orca, OrcaError
from duel_core.store import Store
from duel_core.trees import git, prepare, prepare_synthesis
from tests.fake_orca import FakeOrca
from tests.support import repo_pair, sample_preview


class EventTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.store = Store(self.root / "state")
        preview = dict(sample_preview(), repos=repo_pair(self.root))
        preview["repos"][0]["plan_files"] = [".superpowers/sdd/demo/brief.md"]
        preview["superpowers"]["files_digest"] = "a" * 64
        draft = self.store.draft(preview)
        self.id = draft["id"]
        approved = self.store.approve(self.id, draft["revision"], draft["digest"], "high")
        trees = prepare(self.store, self.id, approved["revision"])
        self.plans = {"claude": {}, "codex": {}}
        self.trees = {}
        for tree in trees:
            role, repo = tree["role"], tree["repo"]
            path = Path(tree["path"])
            self.trees[role, repo] = path
            plan = path / "docs/superpowers/plans/demo.md"
            plan.parent.mkdir(parents=True)
            plan.write_text("Test first")
            self.plans[role][repo] = str(plan)
        roles = {role: dict(task_id="task-" + role, dispatch_id="dispatch-" + role,
                            phase="ready", agent=role)
                 for role in self.plans}
        self.store.update(self.id, self.state()["revision"], dict(roles=roles, run_id="run-1"))
        self.body = self.root / "answer.md"
        self.body.write_text("Proceed")
        self.fake = FakeOrca()
        self.orca = Orca(invoke=self.fake)
        self.mail = []
        self.fake.responses["inbox"] = self.fake.responses["inbox:run-1"] = {"messages": self.mail}

    def state(self):
        return self.store.load(self.id)

    def question(self, role="claude", message=None):
        data = dict(plans=self.plans[role].copy(), files_digest="a" * 64)
        return self.deliver(role, message or "msg-" + role, "question",
                            {"question": json.dumps(data)}, data)

    def deliver(self, role, message, kind, payload, data):
        task, dispatch = "task-" + role, "dispatch-" + role
        self.mail.append(dict(id=message, run_id="run-1",
                              from_handle="dispatch:" + dispatch if kind == "question" else "structworker_demo",
                              thread_id=message if kind == "question" else None,
                              to_handle="run:run-1", type=kind,
                              payload=json.dumps(dict(payload, taskId=task, dispatchId=dispatch))))
        return dict(data, type=kind, role=role, message_id=message, run_id="run-1",
                    task_id=task, dispatch_id=dispatch)

    def receive(self, event):
        return receive(self.store, self.id, event, self.orca)

    def decide(self, response, choice="approve"):
        return decide(self.store, self.id, response["message_id"], response["plan_digest"],
                      choice, self.body, self.orca)

    def test_old_dispatch_same_issue(self):
        event = self.question()
        before = self.state()
        for change in (dict(run_id="run-2"), dict(dispatch_id="old"), dict(task_id="task-codex"),
                       dict(role="codex"), dict(message_id="absent"),
                       dict(plans=self.plans["codex"]), dict(files_digest="b" * 64)):
            with self.subTest(change=change):
                self.assertEqual(self.receive(dict(event, **change))["status"], "ignored")
                self.assertEqual(self.state(), before)
        response = self.receive(dict(event, subject="codex"))
        self.assertEqual(response["status"], "planning")
        self.assertEqual(response["role"], "claude")
        after = self.state()
        self.assertEqual(self.receive(event)["status"], "ignored")
        self.assertEqual(self.state(), after)
        self.assertEqual(self.fake.count("reply"), 0)

    def completion(self, role="claude", outcome="succeeded", report=None, message="done"):
        dispatch = "dispatch-" + role
        self.fake.responses["worker-show:" + dispatch] = {
            "dispatch": dict(id=dispatch, runId="run-1", taskId="task-" + role,
                             status="completed" if outcome == "succeeded" else "failed",
                             assigneeHandle="structworker_demo")}
        return self.deliver(role, message, "worker_done",
                            dict(outcome=outcome, reportPath=report), dict(outcome=outcome))

    def test_worker_done_separate_from_acceptance(self):
        plan = self.receive(self.question())
        event = self.deliver("claude", "premature", "worker_done", {"outcome": "succeeded"}, {})
        self.assertEqual(self.receive(event)["status"], "ignored")
        self.decide(plan)
        report = self.store.path(self.id) / "teams/claude/report.md"
        report.parent.mkdir(exist_ok=True)
        report.write_text("Done")
        invalid = self.completion(report=str(self.body), message="outside")
        with self.assertRaises(ValueError):
            self.receive(invalid)
        event = self.completion(report=str(report), message="complete")
        for changed in (dict(outcome="failed"), dict(dispatch_id="other"), dict(role="codex")):
            with self.subTest(changed=changed):
                self.assertEqual(self.receive(dict(event, **changed))["status"], "ignored")
        self.mail[-1]["from_handle"] = "structworker_foreign"
        self.assertEqual(self.receive(event)["status"], "ignored")
        self.mail[-1]["from_handle"] = "structworker_demo"
        self.assertEqual(self.receive(event)["status"], "reported")
        state = self.state()
        self.assertEqual(state["roles"]["claude"]["report"], str(report))
        self.assertEqual(state["roles"]["claude"]["phase"], "reported")
        self.assertEqual(state["phase"], "prepared")
        self.assertEqual(self.receive(event)["status"], "ignored")
        self.assertEqual(self.state(), state)

    def test_failed_worker_blocked_with_derived_id(self):
        event = self.completion(outcome="failed", message=None)
        event.pop("message_id")
        self.assertEqual(self.receive(event)["status"], "blocked")
        before = self.state()
        self.assertEqual(before["roles"]["claude"]["phase"], "blocked")
        self.assertEqual(before["roles"]["codex"]["phase"], "ready")
        self.assertEqual(self.receive(event)["status"], "ignored")
        self.assertEqual(self.state(), before)

    def test_judge_completion_only_records_metadata(self):
        state = self.state()
        panel = self.store.path(self.id) / "judges/demo/out"
        panel.mkdir(parents=True)
        report = panel / "ballot.json"
        report.write_bytes(b"\xff")
        state["roles"]["judge1"] = dict(phase="ready", task_id="task-judge1",
                                        dispatch_id="dispatch-judge1", report_dir=str(panel))
        self.store.update(self.id, state["revision"], {"roles": state["roles"]})
        event = self.completion(role="judge1", report=str(report))
        self.mail[-1]["body"] = "private result"
        self.assertEqual(self.receive(event)["status"], "reported")
        self.assertNotIn("private result", json.dumps(self.state()))
        self.assertEqual(self.state()["roles"]["judge1"]["report"], str(report))

    def test_exact_record_supplies_missing_ids(self):
        event = self.question()
        partial = dict(type="question", message_id=event["message_id"])
        self.assertEqual(self.receive(partial)["status"], "planning")
        other = self.question("codex")
        self.question("codex", "other")
        before = self.state()
        other.pop("message_id")
        self.assertEqual(self.receive(other)["status"], "deferred")
        self.assertEqual(self.state(), before)

    def test_truncated_inbox_needs_visible_message_id(self):
        delayed = self.question(message="older")
        self.mail.extend(dict(type="status", id=f"status-{n}", run_id="run-1") for n in range(99))
        latest = self.question(message="newer")
        self.mail[:] = self.mail[-100:]
        before = self.state()
        for mismatch in (dict(run_id="run-2"), dict(dispatch_id="old"),
                         dict(task_id="task-codex"), dict(role="codex")):
            with self.subTest(mismatch=mismatch):
                stale = dict(delayed, message_id="foreign", **mismatch)
                self.assertEqual(self.receive(stale)["status"], "ignored")
                self.assertEqual(self.state(), before)
        for event in (delayed, dict(type="question", task_id="task-claude")):
            with self.subTest(event=event):
                self.assertEqual(self.receive(event)["status"], "deferred")
                self.assertEqual(self.state(), before)
        response = self.receive(latest)
        self.assertEqual(response["status"], "planning")
        newest = self.mail.pop()
        self.mail.append(dict(type="status", id="status-99", run_id="run-1"))
        self.assertEqual(self.decide(response)["status"], "deferred")
        self.assertEqual(self.fake.count("reply"), 0)
        self.mail[-1] = newest
        self.assertEqual(self.decide(response)["status"], "implementing")

    def test_plan_paths_and_digest_must_match_approved_scope(self):
        plans = self.plans["claude"]
        original = plans.copy()
        outside = self.trees["claude", "provider"] / "example"
        linked = Path(original["provider"])
        linked.unlink()
        linked.symlink_to(outside)
        before = self.state()
        for change in (original, dict(original, provider=str(outside)),
                       self.plans["codex"], {"consumer": original["consumer"]}):
            with self.subTest(change=change):
                self.plans["claude"] = change
                with self.assertRaises(ValueError):
                    self.receive(self.question(message="msg-" + str(len(self.mail))))
                self.assertEqual(self.state(), before)
        linked.unlink()
        linked.write_text("Test first")
        self.plans["claude"] = original
        event = self.question()
        event["files_digest"] = "b" * 64
        payload = json.loads(self.mail[-1]["payload"])
        payload["question"] = json.dumps(dict(plans=original, files_digest="b" * 64))
        self.mail[-1]["payload"] = json.dumps(payload)
        with self.assertRaises(ValueError):
            self.receive(event)
        self.assertEqual(self.state(), before)

    def test_early_source_edit(self):
        event = self.question()
        root = self.trees["claude", "consumer"]
        before = self.state()
        for path in ("example", "unexpected.py", ".claude/worktrees/ignored.py"):
            with self.subTest(path=path):
                file = root / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text("early change")
                with self.assertRaises(ValueError):
                    self.receive(event)
                self.assertEqual(self.state(), before)
                file.unlink()
                git(root, "restore", "example")

    def test_independent_plan_gates(self):
        first = self.receive(self.question())
        second = self.receive(self.question("codex"))
        self.assertEqual(self.decide(first)["status"], "implementing")
        self.assertEqual(self.decide(second, "revise")["status"], "changes_requested")
        self.assertEqual(self.decide(first)["status"], "ignored")
        state = self.state()
        self.assertEqual({k: v["phase"] for k, v in state["roles"].items()},
                         {"claude": "implementing", "codex": "changes_requested"})
        replies = [argv[3:9] for argv in self.fake.calls if "reply" in argv]
        self.assertEqual(replies, [["--run", "run-1", "--id", msg, "--body-file", str(self.body)]
                                   for msg in ("msg-claude", "msg-codex")])
        self.assertEqual(state["operations"]["reply:msg-claude"]["receipt"],
                         {"message_id": "message-2"})
        revision = self.receive(self.question("codex", "updated"))
        self.assertEqual(self.decide(revision)["status"], "implementing")

    def test_allowed_metadata_bound_to_plan(self):
        brief = self.trees["claude", "provider"] / ".superpowers/sdd/demo/brief.md"
        brief.parent.mkdir(parents=True)
        brief.write_text("Test contract")
        response = self.receive(self.question())
        brief.write_text("Changed contract")
        with self.assertRaises(ValueError):
            self.decide(response)
        self.assertEqual(self.fake.count("reply"), 0)

    def test_clarify_does_not_authorize_implementation(self):
        event = self.deliver("claude", "ask", "question", {"question": "Which format?"}, {})
        self.assertEqual(self.receive(event)["status"], "clarification")
        for choice in ("approve", "revise"):
            with self.subTest(choice=choice), self.assertRaises(ValueError):
                decide(self.store, self.id, "ask", None, choice, self.body, self.orca)
        result = decide(self.store, self.id, "ask", None, "clarify", self.body, self.orca)
        self.assertEqual(result["status"], "clarified")
        self.assertEqual(self.state()["roles"]["claude"]["phase"], "ready")
        self.assertEqual(self.fake.count("reply"), 1)
        response = self.receive(self.question())
        with self.assertRaises(ValueError):
            self.decide(response, "clarify")
        self.assertEqual(self.fake.count("reply"), 1)

    def test_deactivated_attempt_cannot_receive_reply(self):
        response = self.receive(self.question())
        self.fake.responses["worker-show:dispatch-claude"]["dispatch"]["status"] = "abandoned"
        self.assertEqual(self.decide(response)["status"], "ignored")
        self.assertEqual(self.fake.count("reply"), 0)
        self.assertEqual(self.state()["roles"]["claude"]["phase"], "planning")

    def test_dispatched_worker_can_submit_a_plan(self):
        self.fake.responses["worker-show:dispatch-claude"]["dispatch"]["status"] = "dispatched"
        response = self.receive(self.question())
        self.assertEqual(response["status"], "planning")
        self.assertEqual(self.decide(response)["status"], "implementing")

    def test_changed_question_cannot_switch_to_clarification(self):
        response = self.receive(self.question())
        payload = json.loads(self.mail[-1]["payload"])
        payload["question"] = "New question"
        self.mail[-1]["payload"] = json.dumps(payload)
        result = decide(self.store, self.id, response["message_id"], None, "clarify",
                        self.body, self.orca)
        self.assertEqual(result["status"], "ignored")
        self.assertEqual(self.fake.count("reply"), 0)

    def test_duplicate_delivery_needs_no_live_mailbox(self):
        event = self.question()
        self.receive(event)
        self.fake.responses["inbox"] = self.fake.responses["inbox:run-1"] = "offline"
        self.assertEqual(self.receive(event)["status"], "ignored")
        self.assertEqual(self.receive(dict(type="question", task_id="unknown"))["status"], "deferred")

    def test_synthesis_uses_separately_approved_trees(self):
        state = self.store.update(self.id, self.state()["revision"], {"phase": "synthesis_approved"})
        bases = {"provider": state["preview"]["repos"][0]["base"]}
        tree, = prepare_synthesis(self.store, self.id, state["revision"], bases)
        plan = Path(tree["path"]) / "docs/superpowers/plans/synthesis.md"
        plan.parent.mkdir(parents=True)
        plan.write_text("Test integration first")
        state = self.state()
        state["roles"]["synthesis"] = dict(phase="ready", task_id="task-synthesis",
                                           dispatch_id="dispatch-synthesis")
        self.store.update(self.id, state["revision"], {"roles": state["roles"]})
        self.fake.responses["worker-show:dispatch-synthesis"] = {
            "dispatch": dict(id="dispatch-synthesis", runId="run-1",
                             taskId="task-synthesis", status="running")}
        self.plans["synthesis"] = {"provider": str(plan)}
        response = self.receive(self.question("synthesis"))
        self.assertEqual(self.decide(response)["status"], "implementing")
        self.assertEqual(self.state()["roles"]["claude"]["phase"], "ready")

    def test_plan_changed_after_read(self):
        response = self.receive(self.question())
        before = self.state()
        with self.assertRaises(ValueError):
            self.decide(dict(response, plan_digest="b" * 64))
        path = Path(self.plans["claude"]["consumer"])
        source = self.trees["claude", "provider"] / "example"
        for file in (path, source):
            original = file.read_bytes()
            file.write_text("changed")
            for action in ("approve", "revise"):
                with self.subTest(file=file, action=action), self.assertRaises(ValueError):
                    self.decide(response, action)
            file.write_bytes(original)
        self.assertEqual(self.state(), before)
        self.assertEqual(self.fake.count("reply"), 0)

    def test_recheck_author_and_answer_before_reply(self):
        response = self.receive(self.question())
        self.mail.append(dict(type="status", thread_id="msg-claude", run_id="run-1",
                              from_handle="run:run-1", to_handle="dispatch:dispatch-claude"))
        self.assertEqual(self.decide(response)["status"], "ignored")
        self.mail.pop()
        state = self.state()
        state["roles"]["claude"]["dispatch_id"] = "replacement"
        self.store.update(self.id, state["revision"], {"roles": state["roles"]})
        self.assertEqual(self.decide(response)["status"], "ignored")
        self.assertEqual(self.fake.count("reply"), 0)

    def test_lost_receipt_does_not_grant_or_retry(self):
        response = self.receive(self.question())
        self.fake.responses["reply"] = "invalid"
        with self.assertRaises(OrcaError):
            self.decide(response)
        self.assertEqual(self.decide(response)["status"], "ignored")
        state = self.state()
        self.assertEqual(state["roles"]["claude"]["phase"], "planning")
        self.assertEqual(state["operations"]["reply:msg-claude"]["receipt"]["phase"], "unknown")
        self.assertEqual(self.fake.count("reply"), 1)

    def test_requirements_change_stops_both(self):
        first = self.receive(self.question())
        second = self.receive(self.question("codex"))
        self.assertEqual(self.decide(first, "requirements_changed")["status"], "blocked")
        self.assertEqual(self.decide(second)["status"], "ignored")
        state = self.state()
        self.assertTrue(state["requirements_changed"])
        self.assertEqual({r["phase"] for r in state["roles"].values()}, {"blocked"})
        self.assertEqual(self.fake.count("reply"), 0)
