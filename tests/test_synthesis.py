import json
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
from unittest.mock import patch

from duel_core import acceptance, events
from duel_core.orca import Orca
from duel_core.store import Conflict, Store, _digest
from duel_core.synthesis import finish_synthesis, offer, propose, start_synthesis
from duel_core.trees import git, prepare
from tests.fake_orca import FakeOrca
from tests.support import repo_pair, sample_preview


class SynthesisTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.store = Store(folder / "state")
        self.preview = dict(sample_preview(), repos=repo_pair(folder))
        self.preview["models"] = {"claude": "claude-fable", "codex": "gpt-astra"}
        pin = folder / "skills"
        pin.mkdir()
        self.preview["superpowers"].update(
            root=str(pin), checked_at="2026-01-01T00:00:00Z", files_digest=_digest({}),
        )
        self.preview["checks"][0]["argv"] = ["unit", "{provider}", "{consumer}"]
        self.checks = [dict(self.preview["checks"][0], id="order", argv=["order"])]
        self.transfers = [dict(repo="provider", change="Port the stable sort",
                               fragment="sort: add original index to the key",
                               reason="Keep ties in order", risk="Memory use", check="order")]
        self.fake = FakeOrca()
        self.fake.barrier = None
        self.orca = Orca("fake-cli", self.fake)
        self.fake.responses["task-create:Synthesis"] = dict(runId="run-1", taskId="task-s")
        self.fake.responses["worker-start:codex"].update(taskId="task-s", dispatchId="dispatch-s")
        show = self.fake.responses["worker-show:dispatch-codex"]
        show["dispatch"].update(taskId="task-s", id="dispatch-s")
        self.fake.responses["worker-show:dispatch-s"] = show

    def prepare_verdict(self):
        state = self.store.draft(self.preview, new_run=True)
        self.id = state["id"]
        state = self.store.approve(self.id, state["revision"], state["digest"], "high")
        trees = prepare(self.store, self.id, state["revision"])
        originals = acceptance.baseline(trees, self.preview["checks"], self.run_check)["originals"]
        roles, reports = {}, {}
        for role, model in self.preview["models"].items():
            roles[role] = dict(agent=role, model=model, effort="high", phase="reported",
                               task_id=f"task-{role}", dispatch_id=f"dispatch-{role}")
            reports[role] = dict(spec_digest=state["digest"], tests="unit", review="ok", repos={})
        for entry in trees:
            role = entry["role"]
            head = self.commit(entry, role)
            reports[role]["repos"][entry["repo"]] = dict(head=head, files=["example"])
        self.snapshot = acceptance.pin(trees, reports, spec_digest=state["digest"], originals=originals)
        self.verdict = dict(
            status="draw", winner=None, excluded=[], snapshot=self.snapshot,
            votes={role: {"judge1": {}, "judge2": {}} for role in roles},
            reports={"claude": "private donor report"}, ranking=["codex", "claude"],
            assessment=acceptance.assess(self.snapshot, self.preview["checks"], self.run_check),
        )
        self.update(phase="verdict", roles=roles, run_id="run-1",
                    verdict=self.verdict, snapshot=self.snapshot)

    def commit(self, entry, content):
        path = Path(entry["path"])
        (path / "example").write_text(content)
        git(path, "-c", "user.name=Tester", "-c", "user.email=test@example.invalid",
            "commit", "-qam", "Update")
        return git(path, "rev-parse", "HEAD")

    @staticmethod
    def run_check(args, **kwargs):
        return CompletedProcess(args, 0, b"", b"")

    def state(self):
        return self.store.load(self.id)

    def update(self, **fields):
        return self.store.update(self.id, self.state()["revision"], fields)

    def refs(self):
        return [git(repo["root"], "for-each-ref", "refs/heads") for repo in self.preview["repos"]]

    def test_draw_needs_selected_base(self):
        self.prepare_verdict()
        before = self.refs()
        for base in (None, "", "main"):
            with self.subTest(base=base), self.assertRaises(ValueError):
                propose(self.verdict, base, self.transfers, self.checks)
        proposal = propose(self.verdict, "codex", self.transfers, self.checks)
        self.assertEqual(proposal["base"], "codex")
        self.assertEqual(proposal["verdict_hash"], _digest(self.verdict))
        for role, entries in self.snapshot["candidates"].items():
            self.assertEqual(proposal["heads"][role], {e["repo"]: e["head"] for e in entries})
        self.assertEqual(self.refs(), before)
        self.assertEqual(self.fake.calls, [])

    def deliver(self, message, kind, **payload):
        sender = "dispatch:dispatch-s" if kind == "question" else "worker"
        row = dict(id=message, run_id="run-1", thread_id=message, type=kind, from_handle=sender,
                   to_handle="run:run-1", payload=dict(payload, taskId="task-s", dispatchId="dispatch-s"))
        self.fake.responses["inbox:run-1"] = {"messages": [row]}
        return events.receive(self.store, self.id, dict(type=kind, message_id=message), self.orca)

    def complete(self):
        digest = self.offer()
        self.start(digest)
        entry = self.state()["synthesis_trees"][0]
        plan = Path(entry["path"]) / "docs/superpowers/plans/order.md"
        plan.parent.mkdir(parents=True)
        plan.write_text("Test sorting before porting it.")
        payload = dict(plans={"provider": str(plan)}, files_digest=self.preview["superpowers"]["files_digest"])
        question = self.deliver("ask", "question", question=json.dumps(payload))
        reply = self.store.path(self.id) / "private" / "reply.md"
        reply.write_text("Approved")
        events.decide(self.store, self.id, "ask", question["plan_digest"], "approve", reply, self.orca)
        plan.unlink()
        self.new_head = self.commit(entry, "stable")
        self.report = self.store.path(self.id) / "teams/synthesis/result.json"
        self.report.write_text(json.dumps(dict(
            spec_digest=digest, tests="Order checks passed", review="Reviewed independently",
            repos={"provider": dict(head=self.new_head, files=["example"])})))
        self.fake.responses["worker-show:dispatch-s"]["dispatch"].update(
            status="completed", assigneeHandle="worker")
        event = self.deliver("done", "worker_done", outcome="succeeded", reportPath=str(self.report))
        self.assertEqual(event["status"], "reported")

    def finish(self, runner):
        return finish_synthesis(self.store, self.id, self.state()["revision"], runner)

    def test_require_plan_and_verified_report(self):
        self.prepare_verdict()
        self.start(self.offer())
        with self.assertRaises(Conflict):
            self.finish(self.run_check)
        self.assertNotIn("synthesis_result", self.state())

    def reject_duplicate(self, args, **kwargs):
        self.fail(f"Repeated synthesis check {args[1]}")

    def test_reserve_both_suites_before_first_check(self):
        self.prepare_verdict()
        self.complete()
        revision = self.state()["revision"]
        calls = []

        def check(args, **kwargs):
            calls.append(args[1])
            if len(calls) == 1:
                for current in (revision, self.state()["revision"]):
                    with self.assertRaises(Conflict):
                        finish_synthesis(self.store, self.id, current, self.reject_duplicate)
            return self.run_check(args)

        self.finish(check)
        self.assertEqual(calls, ["order", "unit", "order"])

    def test_interrupted_synthesis_checks_require_inspection(self):
        self.prepare_verdict()
        self.complete()

        def interrupt(args, **kwargs):
            raise SystemExit

        with self.assertRaises(SystemExit):
            self.finish(interrupt)
        with self.assertRaises(Conflict):
            self.finish(self.reject_duplicate)

    def test_recover_synthesis_receipt_after_interruption(self):
        self.prepare_verdict()
        self.complete()
        with patch.object(self.store, "update", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.finish(self.run_check)
        self.store = Store(self.store.root)
        result = self.finish(self.reject_duplicate)
        self.assertEqual(result["heads"]["provider"], self.new_head)
        self.assertEqual(result, self.state()["synthesis_result"])
        self.assertEqual(self.state()["phase"], "completed")

    def test_preserved_results(self):
        self.prepare_verdict()
        before = self.state()
        self.complete()
        refs = self.refs()
        seen = []

        def check(args, cwd, **kwargs):
            self.assertEqual(args[0], "isolate")
            content = (cwd / "example").read_text()
            seen.append((args[1], content))
            if args[1] == "unit":
                self.assertEqual(Path(args[2]), cwd)
                self.assertEqual((Path(args[3]) / "example").read_text(), "codex")
                self.assertNotEqual(args[3], self.snapshot["candidates"]["codex"][1]["path"])
                (Path(args[3]) / ".claude/worktrees").mkdir(parents=True)
            return CompletedProcess(args, int(content != "stable"), b"", b"")

        result = self.finish(check)
        self.assertEqual(seen, [("order", "codex"), ("unit", "stable"), ("order", "stable")])
        self.assertEqual(result["status"], "improved")
        self.assertEqual(result["heads"], {"provider": self.new_head,
                                           "consumer": self.snapshot["candidates"]["codex"][1]["head"]})
        self.assertEqual(self.state()["synthesis_result"], result)
        self.assertEqual(self.state()["phase"], "completed")
        for key in ("snapshot", "verdict", "trees"):
            self.assertEqual(self.state()[key], before[key])
        self.assertEqual(self.refs(), refs)
        acceptance.verify_snapshot(self.snapshot)

    def test_failed_or_unproven_effect(self):
        for unit, base, candidate, expected in (
            (1, 1, 0, "incomplete"), (0, 0, 0, "not_improved"), (0, 1, 1, "not_improved"),
            (0, 69, 0, "incomplete"),
        ):
            with self.subTest(unit=unit, base=base, candidate=candidate):
                self.prepare_verdict()
                self.fake.responses["worker-show:dispatch-s"]["dispatch"]["status"] = "running"
                self.complete()

                def check(args, cwd, **kwargs):
                    code = candidate if (cwd / "example").read_text() == "stable" else base
                    return CompletedProcess(args, unit if args[1] == "unit" else code, b"", b"")

                result = self.finish(check)
                self.assertEqual(result["status"], expected)
                self.assertEqual(self.state()["synthesis_result"], result)
                self.assertEqual(self.state()["verdict"], self.verdict)

    def test_reject_drift_and_missing_review(self):
        self.prepare_verdict()
        self.complete()
        data = json.loads(self.report.read_text())
        for fields in ({"spec_digest": "0" * 64}, {"review": ""}, {"repos": {}}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                self.report.write_text(json.dumps(dict(data, **fields)))
                self.finish(self.run_check)
        self.report.write_text(json.dumps(data))
        self.commit(self.state()["synthesis_trees"][0], "unexpected")
        with self.assertRaises(ValueError):
            self.finish(self.run_check)
        self.assertNotIn("synthesis_result", self.state())

    def test_require_complete_verdict_and_useful_transfers(self):
        self.prepare_verdict()
        for verdict in (
            {"status": "incomplete"}, dict(self.verdict, status="neither", excluded=["claude", "codex"]),
            dict(self.verdict, votes={}), dict(self.verdict, assessment={"status": "incomplete"}),
        ):
            with self.subTest(status=verdict["status"]), self.assertRaises(ValueError):
                propose(verdict, "codex", self.transfers, self.checks)
        transfer = self.transfers[0]
        for transfers in ([], [dict(transfer, repo="other")], [dict(transfer, check="missing")],
                          *( [dict(transfer, **{key: ""})] for key in ("reason", "risk", "fragment", "change"))):
            with self.subTest(transfers=transfers), self.assertRaises(ValueError):
                propose(self.verdict, "codex", transfers, self.checks)
        for checks in ([], [dict(self.checks[0], required=False)], [dict(self.checks[0], argv=[])]):
            with self.subTest(checks=checks), self.assertRaises(ValueError):
                propose(self.verdict, "codex", self.transfers, checks)

    def test_rejected_donor_requires_separate_regression_check(self):
        self.prepare_verdict()
        verdict = dict(self.verdict, status="winner", winner="codex", excluded=["claude"],
                       ranking=["codex"])
        guarded = dict(self.transfers[0], defect="Drops empty records", defect_check="empty")
        checks = self.checks + [dict(self.checks[0], id="empty", argv=["empty"])]
        for base, transfer in (("claude", guarded), ("codex", self.transfers[0]),
                               ("codex", dict(guarded, defect_check="order")),
                               ("codex", dict(guarded, defect=""))):
            with self.subTest(base=base, transfer=transfer), self.assertRaises(ValueError):
                propose(verdict, base, [transfer], checks)
        self.assertEqual(propose(verdict, "codex", [guarded], checks)["transfers"], [guarded])

    def offer(self):
        return offer(self.store, self.id, self.state()["revision"], "codex",
                     self.transfers, self.checks)["proposal_hash"]

    def start(self, digest, choice="approve", run_git=git):
        return start_synthesis(self.store, self.id, self.state()["revision"], digest,
                               choice, self.orca, run_git)

    def test_decline_and_edit(self):
        self.prepare_verdict()
        before = self.refs()
        digest = self.offer()
        revision = self.state()["revision"]
        self.assertEqual(self.start(digest, None)["status"], "awaiting_approval")
        self.assertEqual(self.state()["revision"], revision)
        for choice in ("decline", "edit"):
            with self.subTest(choice=choice):
                self.start(digest, choice)
                with self.assertRaises(Conflict):
                    self.start(digest)
                self.transfers[0]["reason"] += " for stable results"
                replacement = self.offer()
                self.assertNotEqual(digest, replacement)
                with self.assertRaises(Conflict):
                    self.start(digest)
                digest = replacement
        self.assertEqual(self.refs(), before)
        self.assertEqual(self.fake.calls, [])

    def test_stale_base(self):
        self.prepare_verdict()
        digest = self.offer()
        self.commit(self.snapshot["candidates"]["codex"][1], "after voting")
        before = self.refs()
        with self.assertRaises(ValueError):
            self.start(digest)
        self.assertEqual(self.refs(), before)
        self.assertEqual(self.fake.calls, [])

    def test_bind_approval_to_proposal_and_verdict(self):
        self.prepare_verdict()
        before = self.refs()
        digest = self.offer()
        original = self.state()["proposal"]
        for key, value in (("base", "claude"), ("transfers", []), ("checks", []), ("heads", {})):
            with self.subTest(key=key):
                self.update(proposal=dict(original, **{key: value}))
                with self.assertRaises(Conflict):
                    self.start(digest)
        self.update(proposal=original, verdict=dict(self.verdict, status="incomplete"))
        with self.assertRaises(Conflict):
            self.start(digest)
        self.assertEqual(self.refs(), before)
        self.assertEqual(self.fake.count("worker-start"), 0)

    def test_partial_creation_and_repeated_consent(self):
        self.prepare_verdict()
        self.transfers.append(dict(self.transfers[0], repo="consumer"))
        digest = self.offer()
        created = []

        def interrupt(cwd, *args):
            result = git(cwd, *args)
            if args[:2] == ("worktree", "add"):
                created.append(Path(args[-2]).stat().st_ino)
                raise InterruptedError
            return result

        with self.assertRaises(InterruptedError):
            self.start(digest, run_git=interrupt)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.start(digest)["status"], "ready")
        state = self.state()
        touched = state["synthesis_trees"]
        self.assertEqual(Path(touched[0]["path"]).stat().st_ino, created[0])
        self.assertEqual(len(touched), 2)
        self.assertEqual([t["base"] for t in touched],
                         [t["head"] for t in self.snapshot["candidates"]["codex"]])
        self.assertEqual(state["verdict"], self.verdict)
        self.assertEqual(self.start(digest)["status"], "ready")
        self.assertEqual(self.fake.count("worker-start"), 1)
        self.assertEqual(self.fake.count("task-create"), 1)
        self.assertEqual(self.fake.count("run-create"), 0)

    def test_unknown_launch_is_not_replayed(self):
        self.prepare_verdict()
        digest = self.offer()
        self.fake.responses["worker-start:codex"] = "{"
        self.assertEqual(self.start(digest)["status"], "unknown")
        self.assertEqual(self.start(digest)["status"], "unknown")
        self.assertEqual(self.fake.count("worker-start"), 1)
        self.assertEqual(self.fake.count("task-create"), 1)

    def test_selective_dispatch(self):
        self.prepare_verdict()
        before = self.refs()
        digest = self.offer()
        self.assertEqual(self.start(digest)["status"], "ready")
        self.assertEqual(self.refs()[1], before[1])
        task = next(call for call in self.fake.calls if "task-create" in call)
        self.assertEqual(task[task.index("--run") + 1], "run-1")
        prompt = Path(task[task.index("--spec-file") + 1]).read_text()
        data = json.loads(prompt.split("\n")[-2])
        self.assertEqual(data["spec_digest"], digest)
        self.assertEqual(data["superpowers"], self.preview["superpowers"])
        self.assertEqual(data["transfers"], self.transfers)
        self.assertEqual(data["checks"], self.checks)
        self.assertNotIn(self.preview["checks"][0]["argv"], [row["argv"] for row in data["checks"]])
        self.assertEqual(set(data["worktrees"]), {"provider"})
        self.assertEqual(data["worktrees"]["provider"]["path"], self.state()["synthesis_trees"][0]["path"])
        self.assertNotIn("private donor report", prompt)
        for entries in self.snapshot["candidates"].values():
            for tree in entries:
                self.assertNotIn(tree["path"], prompt)
        worker = self.state()["roles"]["synthesis"]
        self.assertEqual((worker["task_id"], worker["agent"], worker["model"]),
                         ("task-s", "codex", "gpt-astra"))

    def test_reject_symlink_before_dispatch(self):
        self.prepare_verdict()
        digest = self.offer()
        path = self.store.path(self.id)
        (path / "teams" / "synthesis").symlink_to(path / "teams")
        before = self.refs()
        with self.assertRaises(ValueError):
            self.start(digest)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.refs(), before)

    def test_refuse_head_outside_the_verdict(self):
        self.prepare_verdict()
        before = self.refs()
        self.offer()
        proposal = self.state()["proposal"]
        del proposal["proposal_hash"]
        proposal["heads"]["codex"]["provider"] = self.preview["repos"][0]["base"]
        digest = _digest(proposal)
        self.update(proposal=dict(proposal, proposal_hash=digest))
        with self.assertRaises(Conflict):
            self.start(digest)
        self.assertEqual(self.refs(), before)

    def test_identical_contents_cannot_improve(self):
        self.prepare_verdict()
        self.complete()
        entry = self.state()["synthesis_trees"][0]
        head = self.commit(entry, "codex")
        report = json.loads(self.report.read_text())
        report["repos"]["provider"] = dict(head=head, files=[], unchanged="Already present")
        self.report.write_text(json.dumps(report))
        codes = iter([1, 0, 0])

        def flaky(args, **kwargs):
            return CompletedProcess(args, next(codes), b"", b"")

        self.assertEqual(self.finish(flaky)["status"], "not_improved")

    def test_interrupted_prompt_can_be_published_on_retry(self):
        self.prepare_verdict()
        digest = self.offer()
        prompt = self.store.path(self.id) / "private/synthesis.md"
        real_open = Path.open

        def interrupt(path, mode="r", **kwargs):
            if mode == "x" and path.is_relative_to(prompt.parent):
                with real_open(path, mode, **kwargs) as stream:
                    stream.write("partial")
                raise InterruptedError
            return real_open(path, mode, **kwargs)

        with patch.object(Path, "open", interrupt), self.assertRaises(InterruptedError):
            self.start(digest)
        self.assertFalse(prompt.exists())
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.start(digest)["status"], "ready")
        self.assertEqual(json.loads(prompt.read_text().splitlines()[-1])["spec_digest"], digest)
        self.assertEqual(self.fake.count("task-create"), 1)

    def test_recover_after_link_before_staging_cleanup(self):
        self.prepare_verdict()
        digest = self.offer()
        prompt = self.store.path(self.id) / "private/synthesis.md"
        real_link = Path.hardlink_to

        def leave_staging_link(path, target):
            real_link(path, target)
            if path == prompt:
                abandoned = path.parent / ".synthesis-interrupted"
                Path(target).parent.rename(abandoned)
                raise InterruptedError

        with patch.object(Path, "hardlink_to", leave_staging_link), self.assertRaises(InterruptedError):
            self.start(digest)
        self.assertEqual(prompt.stat().st_nlink, 2)
        self.assertEqual(self.start(digest)["status"], "ready")
        self.assertEqual(self.fake.count("task-create"), 1)

    def test_publication_preserves_conflicting_prompt(self):
        self.prepare_verdict()
        digest = self.offer()
        prompt = self.store.path(self.id) / "private/synthesis.md"
        real_open = Path.open

        def competing_writer(path, mode="r", **kwargs):
            stream = real_open(path, mode, **kwargs)
            if mode == "x" and path.is_relative_to(prompt.parent):
                with real_open(prompt, "w") as other:
                    other.write("different assignment")
            return stream

        with patch.object(Path, "open", competing_writer), self.assertRaises(Conflict):
            self.start(digest)
        self.assertEqual(prompt.read_text(), "different assignment")
        self.assertEqual(self.fake.calls, [])

    def test_disposable_checkout_change_records_incomplete_result(self):
        for stage in ("baseline", "assessment"):
            with self.subTest(stage=stage):
                self.prepare_verdict()
                self.fake.responses["worker-show:dispatch-s"]["dispatch"]["status"] = "running"
                self.complete()

                def check(args, cwd, **kwargs):
                    baseline = (cwd / "example").read_text() == "codex"
                    if (stage == "baseline") == baseline and args[1] == "order":
                        (cwd / "coverage.xml").write_text("untracked")
                        return CompletedProcess(args, 1, b"", b"")
                    return self.run_check(args)

                result = self.finish(check)
                self.assertEqual(result["status"], "incomplete")
                self.assertEqual(result[stage]["error"], "disposable_checkout_changed")
                self.assertEqual(result[stage]["observed_exit_codes"], [1] if stage == "baseline" else [0, 1])
                self.assertEqual(self.state()["synthesis_result"], result)
                acceptance.verify_snapshot(self.snapshot)
                acceptance.verify_snapshot(result["snapshot"])

    def test_disposable_error_cannot_hide_source_or_result_changes(self):
        for source in (True, False):
            self.prepare_verdict()
            self.fake.responses["worker-show:dispatch-s"]["dispatch"]["status"] = "running"
            self.complete()
            entry = (self.snapshot["candidates"]["claude"][0] if source
                     else self.state()["synthesis_trees"][0])
            with self.subTest(branch=entry["branch"]):
                marker = Path(entry["path"]) / "extra"

                def check(args, cwd, **kwargs):
                    (cwd / "coverage.xml").write_text("untracked")
                    marker.write_text("external change")
                    return self.run_check(args)

                with self.assertRaises(ValueError):
                    self.finish(check)
                self.assertNotIn("synthesis_result", self.state())
                marker.unlink()
