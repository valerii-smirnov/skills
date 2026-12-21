import hashlib
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from duel_core.orca import Orca, OrcaError
from duel_core.recovery import cancel, reconcile, status
from duel_core.store import Conflict, Store, _digest
from duel_core.trees import git, prepare
from tests.fake_orca import FakeOrca
from tests.support import repo_pair, sample_preview


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = Store(self.root / "state")
        self.fake = FakeOrca()
        self.orca = Orca("fake-cli", self.fake)
        self.preview = sample_preview()
        self.preview["models"] = {"claude": "claude-fable", "codex": "gpt-astra"}
        pin = self.root / "skills"
        pin.mkdir()
        self.preview["superpowers"].update(
            root=str(pin), checked_at="2026-01-01T00:00:00Z",
            files_digest="44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a",
        )

    def register(self):
        draft = self.store.draft(self.preview, new_run=True)
        self.id = draft["id"]
        self.store.approve(self.id, draft["revision"], draft["digest"], "high")
        self.orca.create_run(self.store, self.id)
        self.pair = []
        for agent, model in self.preview["models"].items():
            task = self.orca.create_task(self.store, self.id, agent, self.root / "spec", f"Plan {agent}")
            self.pair.append(dict(role=agent, agent=agent, model=model, effort="high", task_id=task))

    def resume(self):
        return reconcile(Store(self.store.root), self.id, self.orca, git)

    def test_lost_start_receipt(self):
        self.register()
        with patch.object(self.store, "finish", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.orca.start_group(self.store, self.id, self.pair)
        self.assertEqual(self.fake.count("worker-start"), 2)
        self.fake.calls.clear()
        result = self.resume()
        self.assertEqual(result["roles"]["claude"]["dispatch_id"], "dispatch-claude")
        self.assertEqual(result["roles"]["codex"]["dispatch_id"], "dispatch-codex")
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(self.fake.count("worker-list"), 2)
        for agent in ("claude", "codex"):
            state = self.store.load(self.id)
            self.assertEqual(state["roles"][agent]["phase"], "ready")
            op = state["operations"][f"worker-start:{agent}:1"]
            self.assertEqual(op["receipt"]["dispatch_id"], f"dispatch-{agent}")
        self.assertEqual(self.resume()["revision"], result["revision"])
        for action in ("worker-start", "run-use", "reply"):
            self.assertEqual(self.fake.count(action), 0)

    def pending(self, **fields):
        self.register()
        self.fake.responses["worker-list:run-1"]["workers"].clear()
        return self.store.begin(self.id, self.store.load(self.id)["revision"],
                                "worker-start:claude:1", dict(self.pair[0], run_id="run-1", **fields))

    def test_missing_receipt_not_failure(self):
        for verdict in ("unverifiable", "exited", None):
            with self.subTest(verdict=verdict):
                self.pending(request_id="req-1")
                page = self.fake.responses["worker-list:run-1:page-2"]
                if verdict:
                    page["workers"][0]["projection"]["liveness"]["verdict"] = verdict
                else:
                    page["workers"].clear()
                result = self.resume()
                self.assertEqual(result["status"], "unknown")
                self.assertEqual(result["next_action"], "inspect")
                self.assertEqual(result["evidence"]["requests"]["req-1"], "absent")
                self.assertNotEqual(result["roles"]["claude"]["phase"], "failed")
                self.assertEqual(self.fake.count("worker-start"), 0)
                self.assertEqual(self.fake.count("worker-stop"), 0)
        self.assertEqual(self.fake.count("request-show"), 3)

    def test_exact_run_and_current_binding(self):
        self.pending()
        self.fake.responses["run-current"] = {"runId": "run-2"}
        result = self.resume()
        self.assertEqual(result["status"], "paused")
        self.assertEqual(result["next_action"], "review_binding")
        self.assertEqual(result["run_id"], "run-1")
        self.assertEqual(result["dispatch_id"], "dispatch-claude")
        self.assertEqual(self.fake.count("run-use"), 0)
        for verb in ("run-current", "run-show", "task-list", "inbox", "worker-show"):
            self.assertEqual(self.fake.count(verb), 1, verb)
        for args in self.fake.calls:
            if args[2] in ("worker-list", "task-list", "inbox", "run-show"):
                self.assertIn("run-1", args)
                self.assertIn("--full", args)

    def test_refuse_conflicts_and_incomplete_pages(self):
        workers = self.fake.responses["worker-list:run-1:page-2"]["workers"]
        for key, fields in [
            ("run-show:run-1", {"run": {"id": "run-2"}}),
            ("task-list:run-1", {"runId": "run-2"}),
            ("task-list:run-1", {"tasks": [{"id": "task-claude", "run_id": "run-2"}]}),
            ("worker-list:run-1:page-2", {"workers": workers * 2}),
            ("worker-list:run-1:page-2", {"workers": [dict(workers[0], runId="run-2")]}),
            ("worker-list:run-1:page-2", {"page": {"hasMore": True, "nextCursor": None}}),
            ("worker-show:dispatch-claude", {"dispatch": {"id": "dispatch-foreign"}}),
            ("worker-show:dispatch-claude", {"worker": None}),
        ]:
            with self.subTest(key=key, fields=fields):
                self.pending()
                with patch.dict(self.fake.responses[key], fields):
                    result = self.resume()
                self.assertEqual(result["status"], "unknown")
                self.assertIsNone(result["dispatch_id"])
                self.assertEqual(self.store.load(self.id)["operations"]["worker-start:claude:1"]
                                 ["status"], "pending")
                self.assertEqual(self.fake.count("worker-start"), 0)

    def test_unknown_receipt_and_effective_options(self):
        self.pending()
        self.store.finish(self.id, "worker-start:claude:1",
                          {"phase": "unknown", "request_id": "req-1"})
        effective = self.fake.responses["worker-show:dispatch-claude"]["worker"]["startOptions"]["launch"]["effective"]
        with patch.dict(effective, model="other"):
            result = self.resume()
        self.assertEqual(result["status"], "paused")
        self.assertEqual(result["roles"]["claude"]["phase"], "paused")
        self.assertEqual(result["dispatch_id"], "dispatch-claude")
        self.assertEqual(self.fake.count("request-show"), 1)

    def test_repair_after_receipt_before_projection(self):
        self.pending()
        self.store.finish(self.id, "worker-start:claude:1",
                          dict(self.pair[0], phase="ready", dispatch_id="dispatch-claude"))
        self.assertEqual(self.resume()["roles"]["claude"]["phase"], "ready")
        self.assertEqual(self.fake.count("worker-start"), 0)

    def interrupted_reply(self, decision="approve"):
        self.register()
        self.orca.start_group(self.store, self.id, self.pair)
        state = self.store.load(self.id)
        event = dict(role="claude", task_id="task-claude", dispatch_id="dispatch-claude",
                     run_id="run-1", message_id="question", type="question")
        roles = state["roles"]
        digest = None if decision == "clarify" else "a" * 64
        if digest:
            roles["claude"].update(phase="planning", plan_digest=digest, message_id="question")
        event["question_digest"] = _digest("Which file?")
        state = self.store.update(self.id, state["revision"], {"roles": roles, "events": {"question": event}})
        payload = dict(event, plan_digest=digest, decision=decision,
                       body_digest=hashlib.sha256(b"answer").hexdigest())
        self.store.begin(self.id, state["revision"], "reply:question", payload)
        self.fake.calls.clear()
        question = dict(id="question", type="question", run_id="run-1", thread_id="question",
                        from_handle="dispatch:dispatch-claude", to_handle="run:run-1",
                        payload=json.dumps({"taskId": "task-claude", "dispatchId": "dispatch-claude",
                                            "question": "Which file?"}))
        answer = dict(id="message-2", type="status", run_id="run-1", thread_id="question",
                      from_handle="run:run-1", to_handle="dispatch:dispatch-claude", body="answer")
        self.fake.responses["inbox:run-1"] = {"messages": [question, answer]}
        return question, answer

    def test_restart_before_reply_receipt(self):
        for decision, phase in [("approve", "implementing"), ("revise", "changes_requested"),
                                ("clarify", "ready")]:
            with self.subTest(decision=decision):
                self.interrupted_reply(decision)
                result = self.resume()
                self.assertEqual(result["roles"]["claude"]["phase"], phase)
                state = self.store.load(self.id)
                self.assertEqual(state["operations"]["reply:question"]["receipt"],
                                 {"message_id": "message-2"})
                self.assertEqual(self.resume()["revision"], result["revision"])
                self.assertEqual(self.fake.count("reply"), 0)
                self.assertNotIn("answer", json.dumps(state))

    def test_missing_or_unproven_reply(self):
        question, answer = self.interrupted_reply()
        for history in [
            [question], [answer], [question, answer, answer], [question, dict(answer, run_id="run-2")],
            [question, dict(answer, to_handle="dispatch:dispatch-codex")],
            [question, dict(answer, body="different")], [question, dict(answer, thread_id="other")],
            [dict(question, payload="{}"), answer],
        ]:
            with self.subTest(history=history):
                self.fake.responses["inbox:run-1"] = {"messages": history}
                result = self.resume()
                self.assertEqual(result["status"], "unknown")
                self.assertEqual(result["roles"]["claude"]["phase"], "planning")
                self.assertEqual(self.store.load(self.id)["operations"]["reply:question"]["status"],
                                 "pending")
                self.assertEqual(self.fake.count("reply"), 0)

    def test_journaled_answer_survives_history_expiration(self):
        self.interrupted_reply()
        self.store.finish(self.id, "reply:question", {"message_id": "message-2"})
        self.fake.responses["inbox:run-1"] = {"messages": []}
        self.assertEqual(self.resume()["roles"]["claude"]["phase"], "implementing")
        self.assertEqual(self.fake.count("reply"), 0)

    def stop(self, role="claude", dispatch="dispatch-claude"):
        revision = self.store.load(self.id)["revision"]
        return cancel(self.store, self.id, revision, role, dispatch, self.orca)

    def test_unconfirmed_stop(self):
        for result in [
            '{"ok":false,"error":{"message":"refused"}}',
            {"state": "stop_unknown", "dispatchId": "dispatch-claude"},
            {"state": "stopped", "dispatchId": "dispatch-codex"},
        ]:
            with self.subTest(result=result):
                self.pending()
                self.resume()
                self.fake.calls.clear()
                self.fake.responses["worker-stop:dispatch-claude"] = result
                self.assertEqual(self.stop()["status"], "unknown")
                self.assertEqual(self.fake.count("worker-show"), 2)
                self.assertEqual(self.resume()["status"], "unknown")
                with self.assertRaises(Conflict):
                    self.stop()
                self.assertEqual(self.fake.count("worker-stop"), 1)
                for verb in ("reset", "worker-start", "worker-abandon", "worker-release"):
                    self.assertEqual(self.fake.count(verb), 0)

    def test_confirmed_stop_only_for_owned_worker(self):
        self.pending()
        self.resume()
        with patch.dict(self.fake.responses["run-current"], runId="run-2"), self.assertRaises(Conflict):
            self.stop()
        with self.assertRaises(Conflict):
            self.stop(dispatch="dispatch-codex")
        self.assertEqual(self.fake.count("worker-stop"), 0)
        self.fake.responses["worker-stop:dispatch-claude"] = {
            "state": "stopped", "dispatchId": "dispatch-claude",
        }
        result = self.stop()
        self.assertEqual(result["status"], "stopped")
        self.assertEqual(result["roles"]["claude"]["phase"], "stopped")
        self.assertEqual(result["roles"]["codex"]["phase"], "registered")
        self.assertEqual(self.fake.count("worker-stop"), 1)
        self.assertEqual(self.fake.count("run-use"), 0)
        self.assertEqual(self.fake.count("reset"), 0)

    def test_status_is_local_and_non_mutating(self):
        state = self.pending()
        self.fake.calls.clear()
        report = status(self.store, self.id)
        self.assertEqual(report["status"], "local")
        self.assertEqual(report["pending"], ["worker-start:claude:1"])
        self.assertEqual(report["roles"]["claude"]["phase"], "registered")
        self.assertEqual(report["next_action"], "resume")
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.store.load(self.id), state)

    def test_foreign_branch(self):
        self.preview["repos"] = repo_pair(self.root)
        self.register()
        trees = prepare(self.store, self.id, self.store.load(self.id)["revision"])
        path = trees[0]["path"]
        git(path, "switch", "-c", "another")
        self.fake.calls.clear()
        before = self.store.load(self.id)
        result = self.resume()
        self.assertEqual(result["status"], "paused")
        self.assertEqual(result["next_action"], "review_trees")
        self.assertEqual(self.store.load(self.id), before)
        self.assertEqual(git(path, "branch", "--show-current"), "another")
        self.assertEqual(self.fake.count("worker-start"), 0)

    def test_resume_before_run_creation_and_after_lost_projection(self):
        draft = self.store.draft(self.preview)
        self.id = draft["id"]
        self.assertEqual(self.resume()["next_action"], "approve")
        state = self.store.approve(self.id, draft["revision"], draft["digest"], "high")
        self.store.begin(self.id, state["revision"], "run-create", {"id": self.id})
        self.assertEqual(self.resume()["status"], "unknown")
        self.store.finish(self.id, "run-create", {"run_id": "run-1"})
        self.assertEqual(self.resume()["run_id"], "run-1")
        state = self.store.load(self.id)
        self.store.begin(self.id, state["revision"], "task-create:claude",
                         {"run_id": "run-1", "role": "claude"})
        self.assertEqual(self.resume()["status"], "unknown")
        self.store.finish(self.id, "task-create:claude", {"task_id": "task-claude", "phase": "registered"})
        self.assertEqual(self.resume()["roles"]["claude"]["task_id"], "task-claude")
        self.assertEqual(self.fake.count("run-use"), 0)
        self.assertEqual(self.fake.count("task-create"), 0)

    def test_stale_revision(self):
        state = self.pending()
        with self.assertRaises(Conflict):
            reconcile(self.store, self.id, self.orca, revision=state["revision"] - 1)

    def test_concurrent_event_preserved(self):
        self.pending()

        def during_observation(args):
            if "worker-show" in args:
                before = self.store.load(self.id)
                before["roles"]["codex"]["phase"] = "blocked"
                self.store.update(self.id, before["revision"], {"roles": before["roles"]})
            return self.fake(args)

        with self.assertRaises(Conflict):
            reconcile(self.store, self.id, Orca(invoke=during_observation))
        self.assertEqual(self.store.load(self.id)["roles"]["codex"]["phase"], "blocked")

    def test_already_reported_teams(self):
        self.register()
        roles = self.orca.start_group(self.store, self.id, self.pair)
        for row, role in zip(("worker-list:run-1", "worker-list:run-1:page-2"), ("codex", "claude")):
            roles[role]["phase"] = "reported"
            worker = self.fake.responses[row]["workers"][0]
            worker.update(workerState="succeeded", dispatchStatus="completed")
            worker["projection"]["liveness"]["verdict"] = "exited"
            self.fake.responses[f"worker-show:dispatch-{role}"]["dispatch"]["status"] = "completed"
        self.store.update(self.id, self.store.load(self.id)["revision"], {"roles": roles})
        result = self.resume()
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(result["roles"]["claude"]["phase"], "reported")

    def test_interrupted_clarification_refuses_incomplete_or_changed_question(self):
        question, answer = self.interrupted_reply("clarify")
        data = json.loads(question["payload"])
        data["question"] = "Another file?"
        for mail in ([question], [dict(question, payload=json.dumps(data)), answer]):
            with self.subTest(messages=len(mail)):
                self.fake.responses["inbox:run-1"] = {"messages": mail}
                self.assertEqual(self.resume()["status"], "unknown")
                self.assertEqual(self.fake.count("reply"), 0)
                self.assertEqual(self.store.load(self.id)["operations"]["reply:question"]["status"],
                                 "pending")

    def test_unverifiable_liveness_preserves_dispatch_for_guarded_cancellation(self):
        self.pending()
        row = self.fake.responses["worker-list:run-1:page-2"]["workers"][0]
        row["projection"]["liveness"]["verdict"] = "unverifiable"
        result = self.resume()
        self.assertEqual(result["dispatch_id"], "dispatch-claude")
        self.assertEqual(result["roles"]["claude"]["phase"], "unknown")
        self.assertEqual(self.fake.count("worker-stop"), 0)

    def test_unknown_task_receipt_queries_request(self):
        self.register()
        self.store.begin(self.id, self.store.load(self.id)["revision"], "task-create:judge1",
                         {"run_id": "run-1", "role": "judge1"})
        self.store.finish(self.id, "task-create:judge1", {"request_id": "req-1", "phase": "unknown"})
        result = self.resume()
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["evidence"]["requests"], {"req-1": "absent"})

    def test_repeated_cursor_does_not_confirm_partial_history(self):
        self.pending()
        self.fake.responses["worker-list:run-1:page-2"]["page"] = {
            "hasMore": True, "nextCursor": "page-2",
        }
        self.assertEqual(self.resume()["status"], "unknown")
        self.assertEqual(self.fake.count("worker-list"), 2)
        self.assertEqual(self.fake.count("worker-start"), 0)

    def test_approval_received_before_worktree_advanced(self):
        self.preview["repos"] = repo_pair(self.root)
        self.interrupted_reply()
        trees = prepare(self.store, self.id, self.store.load(self.id)["revision"])
        tree = next(entry for entry in trees if entry["role"] == "claude")
        git(tree["path"], "-c", "user.name=Tester", "-c", "user.email=test@example.invalid",
            "commit", "--allow-empty", "-m", "Approved")
        result = self.resume()
        self.assertEqual(result["roles"]["claude"]["phase"], "implementing")
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(self.fake.count("reply"), 0)
        snapshot = {"candidates": {"claude": [entry for entry in trees if entry["role"] == "claude"]}}
        self.store.update(self.id, result["revision"], {"snapshot": snapshot})
        self.assertEqual(self.resume()["next_action"], "review_trees")

    def test_cancellation_rejects_already_completed_dispatch(self):
        self.pending()
        self.resume()
        row = self.fake.responses["worker-list:run-1:page-2"]["workers"][0]
        row.update(workerState="succeeded", dispatchStatus="completed")
        self.fake.responses["worker-show:dispatch-claude"]["dispatch"]["status"] = "completed"
        self.fake.responses["worker-stop:dispatch-claude"] = {
            "state": "stopped", "dispatchId": "dispatch-claude",
        }
        with self.assertRaises(Conflict):
            self.stop()
        self.assertEqual(self.fake.count("worker-stop"), 0)

    def test_unknown_clarification_receipt_keeps_proof_across_restarts(self):
        self.interrupted_reply("clarify")
        self.store.finish(self.id, "reply:question", {"phase": "unknown", "request_id": "req-1"})
        result = self.resume()
        self.assertEqual(result["status"], "confirmed")
        self.fake.responses["inbox:run-1"] = {"messages": []}
        self.assertEqual(self.resume()["status"], "confirmed")
        self.assertEqual(self.fake.count("reply"), 0)

    def test_conflicting_dispatch_prevents_reply_projection(self):
        self.interrupted_reply()
        self.fake.responses["worker-show:dispatch-claude"]["dispatch"]["runId"] = "run-2"
        result = self.resume()
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["roles"]["claude"]["phase"], "planning")
        self.assertEqual(self.fake.count("reply"), 0)

    def test_no_dispatch_on_receipt_from_another_run(self):
        self.pending()
        self.store.finish(self.id, "worker-start:claude:1", {
            "run_id": "run-2", "task_id": "task-claude", "dispatch_id": "dispatch-claude",
        })
        result = self.resume()
        self.assertEqual(result["status"], "unknown")
        self.assertIsNone(result["dispatch_id"])

    def test_external_worker_quarantines_only_its_registered_task(self):
        self.register()
        self.fake.responses["worker-list:run-1"]["workers"].clear()
        result = self.resume()
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["roles"]["codex"]["phase"], "registered")
        self.assertEqual(result["roles"]["claude"]["phase"], "unknown")
        self.assertEqual(self.resume()["status"], "unknown")
        with self.assertRaises(OrcaError):
            self.orca.start_group(self.store, self.id, self.pair)
        self.assertEqual(self.fake.count("worker-start"), 0)

    def test_lost_stop_receipt(self):
        self.pending()
        self.resume()
        self.fake.responses["worker-stop:dispatch-claude"] = {
            "state": "stopped", "dispatchId": "dispatch-claude",
        }
        with patch.object(self.store, "finish", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.stop()
        dispatch = self.fake.responses["worker-show:dispatch-claude"]["dispatch"]
        dispatch["status"] = "stopped"
        with patch.dict(dispatch, runId="run-2"):
            self.assertEqual(self.resume()["status"], "unknown")
        result = self.resume()
        self.assertEqual(result["roles"]["claude"]["phase"], "stopped")
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(self.resume()["revision"], result["revision"])
        op = self.store.load(self.id)["operations"]["worker-stop:dispatch-claude"]
        self.assertEqual(op["receipt"]["status"], "stopped")
        with self.assertRaises(Conflict):
            self.stop()
        self.assertEqual(self.fake.count("worker-stop"), 1)

    def test_post_stop_observation_confirms_lost_response(self):
        self.pending()
        self.resume()
        self.fake.responses["worker-stop:dispatch-claude"] = "{"

        def lose_response(args):
            if "worker-stop" in args:
                self.fake.responses["worker-show:dispatch-claude"]["dispatch"]["status"] = "stopped"
            return self.fake(args)

        self.orca = Orca(invoke=lose_response)
        self.assertEqual(self.stop()["status"], "stopped")
        self.assertEqual(self.resume()["roles"]["claude"]["phase"], "stopped")
        self.assertEqual(self.fake.count("worker-stop"), 1)

    def test_changed_requirements_stay_blocked(self):
        self.register()
        roles = self.orca.start_group(self.store, self.id, self.pair)
        for role in roles.values():
            role["phase"] = "blocked"
        before = self.store.update(self.id, self.store.load(self.id)["revision"],
                                   {"roles": roles, "requirements_changed": True})
        result = self.resume()
        self.assertEqual(result["status"], "paused")
        self.assertEqual(result["next_action"], "renew_approval")
        self.assertEqual(self.store.load(self.id), before)

    def test_completed_registration_only_guides_exact_request_replay(self):
        for op, method in [("run-create", "runCreate"), ("task-create:claude", "taskCreate")]:
            with self.subTest(op=op):
                draft = self.store.draft(self.preview, new_run=True)
                self.id = draft["id"]
                self.store.approve(self.id, draft["revision"], draft["digest"], "high")
                payload = {"id": self.id}
                if method == "taskCreate":
                    self.orca.create_run(self.store, self.id)
                    payload = {"run_id": "run-1", "role": "claude"}
                self.store.begin(self.id, self.store.load(self.id)["revision"], op, payload)
                before = self.store.finish(self.id, op, {"request_id": "req-1", "phase": "unknown"})
                self.fake.calls.clear()
                record = self.fake.responses["request-show:req-1"]
                record.update(state="completed", method="orchestration." + method)
                with patch.dict(record, method="orchestration.workerStart"):
                    self.assertEqual(self.resume()["next_action"], "inspect")
                result = self.resume()
                self.assertEqual(result["status"], "paused")
                self.assertEqual(result["next_action"], "replay_request")
                self.assertEqual(result["evidence"]["replay"], {
                    "operation": op, "request_id": "req-1", "flag": "--retry-request",
                    "unchanged_arguments": True,
                })
                self.assertEqual(self.store.load(self.id), before)
                self.assertEqual(self.fake.count("run-create"), 0)
                self.assertEqual(self.fake.count("task-create"), 0)
                self.assertEqual(self.fake.count("--retry-request"), 0)

    def test_stopped_dispatch_does_not_hide_another_worker_on_same_task(self):
        self.pending()
        self.resume()
        self.fake.responses["worker-stop:dispatch-claude"] = {
            "state": "stopped", "dispatchId": "dispatch-claude",
        }
        with patch.object(self.store, "finish", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.stop()
        self.fake.responses["worker-show:dispatch-claude"]["dispatch"]["status"] = "stopped"
        workers = self.fake.responses["worker-list:run-1:page-2"]["workers"]
        workers.append(dict(workers[0], dispatchId="other-dispatch"))
        workers[0].update(workerState="stopped", dispatchStatus="stopped",
                          projection={"liveness": {"verdict": "exited"}})
        for _ in range(2):
            result = self.resume()
            self.assertEqual(result["status"], "unknown")
            self.assertEqual(result["next_action"], "inspect")
            self.assertEqual(result["roles"]["claude"]["phase"], "stopped")
            self.assertEqual(result["dispatch_id"], "dispatch-claude")
            op = self.store.load(self.id)["operations"]["worker-stop:dispatch-claude"]
            self.assertEqual(op["receipt"]["status"], "stopped")
        self.assertEqual(self.fake.count("worker-stop"), 1)

    def test_completed_clarification_survives_stop_and_history_expiry(self):
        self.interrupted_reply("clarify")
        self.store.finish(self.id, "reply:question", {"message_id": "message-2"})
        self.fake.responses["worker-stop:dispatch-claude"] = {
            "state": "stopped", "dispatchId": "dispatch-claude",
        }
        self.stop()
        self.fake.responses["inbox:run-1"] = {"messages": []}
        before = self.store.load(self.id)
        for _ in range(2):
            result = self.resume()
            self.assertEqual(result["status"], "confirmed")
            self.assertEqual(result["roles"]["claude"]["phase"], "stopped")
            self.assertEqual(self.store.load(self.id), before)
        before["events"]["question"]["dispatch_id"] = "another-dispatch"
        self.store.update(self.id, before["revision"], {"events": before["events"]})
        self.assertEqual(self.resume()["status"], "unknown")
        self.assertEqual(self.fake.count("worker-stop"), 1)
        self.assertEqual(self.fake.count("reply"), 0)
