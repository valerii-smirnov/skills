import json
from pathlib import Path

from duel_core.trees import git
from tests.test_flow import Conversation
from tests.test_judging import judge_workers
from tests.test_verdict import row


class ConversationTests(Conversation):
    def test_decline_current_draft(self):
        draft = self.preview()
        self.command("decline", {"digest": "other"}, code=2)
        self.command("finish", code=2)
        self.assertEqual(self.state()["revision"], draft["revision"])
        receipt = self.command("decline", {"digest": draft["digest"]})
        self.assertEqual(receipt["status"], "cancelled")
        self.assertEqual(self.command("resume")["status"], "closed")
        self.assertNotEqual(self.approve()["id"], draft["id"])
        self.command("decline", {"digest": self.state()["digest"]}, code=2)
        self.assertFalse(self.fake.count("worker-start"))

    def launch_judges(self, partial=False):
        self.verified()
        self.assertEqual(len(self.state()["trees"]), 4)
        self.assertEqual(self.fake.count("task-create"), 2)
        self.command("finish", code=2)
        review = self.command("judge")
        self.assertEqual(review["status"], "review")
        self.assertEqual(len(review["packets"]), 2)
        self.assertEqual(self.fake.count("task-create"), 2)
        judge_workers(self.fake)
        if partial:
            self.fake.responses["worker-start:codex"] = "broken"
        result = self.command("judge", dict(reviewed=review["digest"]))
        self.assertEqual(result["status"], "unknown" if partial else "judging")
        self.assertEqual(result["next_action"], "resume" if partial else "event")
        self.assertEqual(result["revision"], self.state()["revision"])

    def submit(self, role):
        output = Path(self.state()["judge_dirs"][role]) / "scores.json"
        labels = "AB" if role == "judge1" else "XY"
        output.write_text(json.dumps({label: row(98) for label in labels}))
        mail = self.deliver(role, "done-" + role, "worker_done",
                            dict(outcome="succeeded", reportPath=str(output)))
        result = self.command("event", mail)
        self.assertEqual(result["next_action"], "seal")
        self.assertEqual(self.command("event", mail)["status"], "ignored")
        receipt = self.command("seal", {"role": role})
        self.assertEqual(receipt["status"], "sealed")
        self.assertEqual(set(receipt), {"id", "status", "revision", "next_action"})
        return receipt

    def sealed(self):
        self.launch_judges()
        self.assertEqual(self.submit("judge2")["next_action"], "event")
        early = self.command("verdict")
        self.assertEqual(early["status"], "incomplete")
        for result in (early, self.command("status")):
            self.assertNotIn("Check order on empty input", json.dumps(result))
            self.assertNotIn("votes", result)
        self.assertEqual(self.submit("judge1")["next_action"], "verdict")
        for name in ("summary.md", "verdict.json"):
            self.assertFalse((self.store.path(self.id) / name).exists())

    def draw(self):
        self.sealed()
        result = self.command("verdict")
        self.assertEqual(result["status"], "draw")
        self.assertCountEqual(result["options"], ["finish", "propose"])
        self.assertEqual(result["revision"], self.state()["revision"])
        self.assertIn("Check order on empty input", result["report"])
        self.assertNotIn("mapping", result)
        self.assertNotIn("seals", result)
        summary = self.store.path(self.id) / "summary.md"
        verdict = self.store.path(self.id) / "verdict.json"
        self.assertEqual(result["artifacts"], dict(summary=str(summary), verdict=str(verdict)))
        self.assertEqual(summary.read_text(), result["report"])
        self.assertEqual(json.loads(verdict.read_text()), self.state()["verdict"])
        return result

    def test_full_conversation(self):
        result = self.draw()
        calls = self.fake.calls
        starts = [c[c.index("--agent") + 1] for c in calls if "worker-start" in c]
        self.assertEqual(len(starts), 4)
        for pair in (starts[:2], starts[2:]):
            self.assertCountEqual(pair, ["claude", "codex"])
        self.assertEqual(self.fake.count("task-create"), 4)
        self.assertEqual(self.fake.count("workspace-create"), 0)
        self.assertEqual(self.fake.count("run-create"), 1)
        self.assertEqual(self.fake.count("reply"), 3)
        self.assertEqual(self.command("verdict"), result)
        done = self.command("finish")
        self.assertEqual(done["status"], "completed")
        self.assertEqual(self.command("status")["verdict"], "draw")
        closed = self.command("resume")
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(closed.get("verdict"), "draw")
        self.assertEqual(closed.get("artifacts"), result["artifacts"])
        self.assertNotIn("synthesis_trees", self.state())
        for repo in self.request["repos"]:
            self.assertEqual(git(repo["root"], "rev-parse", "HEAD"), repo["base"])
            self.assertEqual(git(repo["root"], "status", "--porcelain"), "")

    def test_interrupted_publication_preserves_other_files(self):
        self.sealed()
        folder = self.store.path(self.id)
        target = self.root / "other"
        target.write_text("untouched")
        summary = folder / "summary.md"
        summary.symlink_to(target)
        self.command("verdict", code=2)
        self.assertEqual(target.read_text(), "untouched")
        self.assertTrue(summary.is_symlink())
        self.assertEqual(self.state()["phase"], "verdict")
        self.assertEqual(self.command("status")["next_action"], "verdict")
        self.command("finish", code=2)
        summary.unlink()
        result = self.command("verdict")
        self.assertEqual(summary.read_text(), result["report"])
        self.assertFalse(self.command("status")["pending"])
        verdict = folder / "verdict.json"
        verdict.unlink()
        self.command("verdict")
        self.assertEqual(json.loads(verdict.read_text()), self.state()["verdict"])
        self.command("verdict", dict(decisions=[{"changed": True}]), code=2)
        self.assertEqual(self.fake.count("worker-start"), 4)

    def registered_judges(self):
        responses = self.fake.responses
        for suffix, role in (("", "judge2"), (":page-2", "judge1")):
            workers = responses["worker-list:run-1" + suffix]["workers"]
            workers[0].update(workerState="succeeded", dispatchStatus="completed")
            responses["task-list:run-1"]["tasks"].append(dict(id="task-" + role, run_id="run-1"))

    def test_resume_lost_packet_receipt(self):
        self.verified()
        self.command("judge")
        for suffix in ("", ":page-2"):
            workers = self.fake.responses["worker-list:run-1" + suffix]["workers"]
            workers[0].update(workerState="succeeded", dispatchStatus="completed")
        review = self.command("resume")
        self.assertEqual(review["status"], "confirmed")
        self.assertEqual(review["next_action"], "judge")
        self.assertEqual(len(review["packets"]), 2)
        for path in review["packets"]:
            self.assertTrue((Path(path) / "contract.txt").is_file())
        self.assertNotIn("mapping", json.dumps(review))
        judge_workers(self.fake)
        self.assertEqual(self.command("judge", dict(reviewed=review["digest"]))["status"], "judging")
        self.assertEqual(self.fake.count("worker-start"), 4)

    def test_resume_after_judge_registration_before_dispatch(self):
        self.verified()
        reviewed = self.command("judge")["digest"]
        judge_workers(self.fake)
        self.fake.responses["status"]["app"]["running"] = False
        self.command("judge", dict(reviewed=reviewed), code=1)
        self.fake.responses["status"]["app"]["running"] = True
        self.registered_judges()
        result = self.command("resume")
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(result["next_action"], "judge")
        self.assertEqual(result["reviewed"], reviewed)
        self.assertEqual(self.fake.count("task-create"), 4)
        self.assertEqual(self.fake.count("worker-start"), 2)
        started = self.command("judge", dict(revision=result["revision"], reviewed=result["reviewed"]))
        self.assertEqual(started["status"], "judging")
        self.assertEqual(self.fake.count("task-create"), 4)
        self.assertEqual(self.fake.count("worker-start"), 4)

    def test_recovered_judge_can_submit_in_original_directory(self):
        self.launch_judges(partial=True)
        self.registered_judges()
        unresolved = self.command("resume")
        self.assertEqual(unresolved["status"], "unknown")
        self.assertEqual(unresolved["next_action"], "inspect")
        self.assertNotIn("reviewed", unresolved)
        self.command("judge", dict(reviewed=self.state()["reviewed"]), code=2)
        for suffix, role in (("", "judge2"), (":page-2", "judge1")):
            workers = self.fake.responses["worker-list:run-1" + suffix]["workers"]
            workers.append(dict(workers[0], dispatchId="dispatch-" + role, taskId="task-" + role,
                                workerState="ready", dispatchStatus="dispatched"))
        result = self.command("resume")
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(result["next_action"], "event")
        self.assertNotIn("reviewed", result)
        self.assertEqual(result["revision"], self.state()["revision"])
        self.assertEqual(self.submit("judge2")["next_action"], "event")
        self.assertEqual(self.fake.count("worker-start"), 4)

    def propose(self):
        check = dict(self.request["ticket"]["checks"][0], id="order", argv=["grep", "-q", "^stable$", "example"])
        transfer = dict(repo="provider", change="Preserve order", fragment="Keep original index",
                        reason="Stabilize ties", risk="Extra memory", check="order")
        result = self.command("propose", dict(base="codex", transfers=[transfer], checks=[check]))
        self.assertEqual(result["next_action"], "synthesize")
        self.assertEqual(result["transfers"], [transfer])
        self.assertEqual(result["checks"], [check])
        return result["proposal_hash"]

    def test_requires_separate_synthesis_consent(self):
        self.draw()
        refs = [git(r["root"], "show-ref") for r in self.request["repos"]]
        self.command("synthesize", dict(choice="approve"), code=2)
        digest = self.propose()
        self.command("finish", code=2)
        self.command("synthesize", dict(choice="approve", proposal_hash="other"), code=2)
        self.command("finish-synthesis", code=2)
        before = self.state()
        result = self.command("synthesize", dict(proposal_hash=digest))
        self.assertEqual(result["status"], "awaiting_approval")
        self.assertEqual(self.command("status").get("proposal_hash"), digest)
        self.assertEqual(self.state(), before)
        for choice in ("edit", "decline"):
            with self.subTest(choice=choice):
                result = self.command("synthesize", dict(proposal_hash=digest, choice=choice))
                self.assertEqual(result["next_action"], "propose" if choice == "edit" else "finish")
                self.command("synthesize", dict(proposal_hash=digest, choice="approve"), code=2)
                if choice == "edit":
                    digest = self.propose()
        self.assertEqual(self.command("finish")["status"], "completed")
        self.assertEqual(self.fake.count("worker-start"), 4)
        self.assertEqual([git(r["root"], "show-ref") for r in self.request["repos"]], refs)

    def test_approved_synthesis_checks_result_and_keeps_joint_verdict(self):
        self.draw()
        original = self.state()["verdict"]
        digest = self.propose()
        self.fake.barrier = None
        responses = self.fake.responses
        responses["task-create:Synthesis"] = dict(runId="run-1", taskId="task-s")
        responses["worker-start:codex"].update(taskId="task-s", dispatchId="dispatch-s")
        responses["worker-show:dispatch-s"] = dict(
            responses["worker-show:dispatch-codex"],
            dispatch=dict(id="dispatch-s", runId="run-1", taskId="task-s", status="dispatched"))
        result = self.command("synthesize", dict(proposal_hash=digest, choice="approve"))
        self.assertEqual(result["next_action"], "event")
        self.assertEqual(self.fake.count("worker-start"), 5)
        self.command("finish-synthesis", code=2)
        entry, = self.state()["synthesis_trees"]
        root = Path(entry["path"])
        plan = root / "docs/superpowers/plans/order.md"
        plan.write_text("Test stable ties first.")
        question = dict(plans={"provider": str(plan)}, files_digest=self.request["files_digest"])
        mail = self.deliver("synthesis", "plan-s", "question", dict(question=json.dumps(question)))
        self.assertEqual(self.decide(self.command("event", mail))["status"], "implementing")
        plan.unlink()
        (root / "example").write_text("stable\n")
        git(root, "-c", "user.name=Tester", "-c", "user.email=test@example.invalid",
            "commit", "-qam", "DEMO-123: stabilize ties")
        head = git(root, "rev-parse", "HEAD")
        report = self.store.path(self.id) / "teams/synthesis/result.json"
        report.write_text(json.dumps(dict(spec_digest=digest, tests="passed", review="clear",
                                          repos={"provider": dict(head=head, files=["example"])})))
        mail = self.deliver("synthesis", "done-s", "worker_done",
                            dict(outcome="succeeded", reportPath=str(report)))
        self.assertEqual(self.command("event", mail)["next_action"], "finish-synthesis")
        self.assertEqual(self.command("status")["next_action"], "finish-synthesis")
        result = self.command("finish-synthesis")
        self.assertEqual(result["status"], "improved")
        self.assertEqual(result["heads"]["provider"], head)
        self.assertEqual(self.command("status")["synthesis"], "improved")
        self.assertEqual(self.state()["phase"], "completed")
        self.assertEqual(self.state()["verdict"], original)
