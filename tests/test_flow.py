import hashlib
import io
import json
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import duel
from duel_core.store import Store
from duel_core.trees import git
from tests.fake_orca import FakeOrca
from tests.support import repo_pair, sample_preview
from tests.test_superpowers import API, ARCHIVE, COMMIT, FILES, FIXTURE, REFS, archive


class Conversation(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(prefix="duel ü # "))).resolve()
        self.store = Store(self.root / "state")
        self.id = None
        self.fake = FakeOrca()
        self.enterContext(patch("duel_core.orca._process", self.fake))
        install = self.root / "skills"
        for name, data in FILES.items():
            path = install / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        upstream = {
            API: json.dumps(FIXTURE["latest"]).encode(),
            REFS: FIXTURE["refs"].encode(),
            ARCHIVE + COMMIT: archive(COMMIT, FILES),
        }
        opener = self.enterContext(patch("duel_core.superpowers.build_opener"))
        opener.return_value.open.side_effect = lambda url, timeout: io.BytesIO(upstream[url])
        self.installations = [str(install)]
        release = self.command("release", {"installations": self.installations})
        sample = sample_preview()
        ticket = {k: sample[k] for k in ("key", "spec", "source", "checks", "criteria")}
        ticket["checks"][0].update(isolation=["env"], argv=["test", "-f", "example"])
        self.request = dict(argv=["DEMO-123", "--effort", "high"], ticket=ticket,
                            files_digest=release["superpowers"]["files_digest"],
                            installations=self.installations, repos=repo_pair(self.root),
                            models={"claude": "claude-fable", "codex": "gpt-astra"})

    def state(self):
        return self.store.load(self.id)

    def command(self, action, data=None, code=0):
        args = [action, "--state-dir", str(self.store.root)]
        if self.id and action not in ("release", "preview"):
            args.extend(["--id", self.id])
            if action != "status":
                if not data or "revision" not in data:
                    data = {"revision": self.command("status")["revision"], **(data or {})}
        if data is not None:
            file = self.root / "input #.json"
            file.write_text(json.dumps(data), encoding="utf-8")
            args.extend(["--input", str(file)])
        with redirect_stdout(io.StringIO()) as output:
            result = duel.main(args)
        response = json.loads(output.getvalue())
        self.assertEqual(result, code, response)
        self.assertIn("next_action", response)
        if action == "preview" and "id" in response:
            self.id = response["id"]
            for role in ("claude", "codex"):
                title = f"Duel · DEMO-123 · {role.title()} · Lead · {self.id[:8]}"
                self.fake.responses["task-create:" + title] = self.fake.responses["task-create:Plan " + role]
        return response

    def preview(self):
        draft = self.command("preview", self.request)
        self.assertEqual(draft["status"], "awaiting_approval")
        return draft

    def approve(self):
        draft = self.preview()
        result = self.command("approve", dict(digest=draft["digest"], choice="high"))
        self.assertEqual(result["status"], "approved")
        return result

    def prepare(self):
        self.approve()
        result = self.command("prepare")
        self.assertEqual(result["status"], "prepared")
        return result

    def start(self):
        self.prepare()
        result = self.command("start")
        self.assertEqual(result["status"], "running")
        return result

    def deliver(self, role, message, kind, payload):
        worker = self.state()["roles"][role]
        task = worker["task_id"]
        dispatch = worker["dispatch_id"]
        sender = "dispatch:" + dispatch
        if kind == "worker_done":
            sender = "structworker_demo"
            self.fake.responses["worker-show:" + dispatch]["dispatch"].update(
                status="completed", assigneeHandle=sender)
        self.fake.responses["inbox:run-1"]["messages"].append(dict(
            id=message, run_id="run-1", thread_id=message, type=kind, from_handle=sender,
            to_handle="run:run-1", payload=json.dumps(dict(payload, taskId=task, dispatchId=dispatch)),
        ))
        return dict(run_id="run-1", task_id=task, dispatch_id=dispatch, message_id=message, type=kind)

    def plan(self, role, attempt=1):
        state = self.state()
        plans = {}
        for tree in state["trees"]:
            if tree["role"] == role:
                plan = Path(tree["path"]) / "docs/superpowers/plans/demo.md"
                plan.parent.mkdir(parents=True, exist_ok=True)
                plan.write_text(f"Test stable order first. Revision {attempt}.")
                plans[tree["repo"]] = str(plan)
        question = dict(plans=plans, files_digest=state["preview"]["superpowers"]["files_digest"])
        mail = self.deliver(role, f"plan-{role}-{attempt}", "question", {"question": json.dumps(question)})
        response = self.command("event", mail)
        self.assertEqual(response["status"], "planning")
        self.assertEqual(response["plans"], plans)
        self.assertEqual(self.command("event", mail)["status"], "ignored")
        return response

    def decide(self, response, decision="approve"):
        body = self.root / "reply file.md"
        body.write_text(f"{decision} {response['plan_digest']}\n")
        return self.command("decide", dict(message_id=response["message_id"], decision=decision,
                                           plan_digest=response["plan_digest"], body_file=str(body)))

    def finish_lead(self, role):
        state = self.state()
        repos = {}
        for tree in state["trees"]:
            if tree["role"] != role:
                continue
            root = Path(tree["path"])
            example = root / "example"
            example.write_text("stable\n" if role == "claude" else "ordered\n")
            git(root, "add", "example", "docs/superpowers/plans/demo.md")
            git(root, "-c", "user.name=Tester", "-c", "user.email=test@example.invalid",
                "commit", "-qm", "DEMO-123: preserve order")
            repos[tree["repo"]] = dict(head=git(root, "rev-parse", "HEAD"),
                                       files=["example", "docs/superpowers/plans/demo.md"])
        digest = hashlib.sha256(state["preview"]["spec"].encode()).hexdigest()
        report = self.store.path(self.id) / "teams" / role / "result.json"
        report.write_text(json.dumps(dict(spec_digest=digest, tests="passed", review="clear", repos=repos,
                                          timing={"planning": 2, "reported": -1})))
        mail = self.deliver(role, f"done-{role}", "worker_done",
                            dict(outcome="succeeded", reportPath=str(report)))
        self.assertEqual(self.command("event", mail)["status"], "reported")
        return report

    def reported(self):
        self.start()
        self.assertEqual(self.decide(self.plan("claude"), "revise")["status"], "changes_requested")
        self.assertEqual(self.decide(self.plan("codex"))["status"], "implementing")
        self.finish_lead("codex")
        self.command("verify", code=2)
        self.assertNotIn("assessment", self.state())
        self.assertEqual(self.decide(self.plan("claude", 2))["status"], "implementing")
        self.finish_lead("claude")

    def verified(self):
        self.reported()
        result = self.command("verify")
        self.assertEqual(result["status"], "verified")
        return result


class FlowTests(Conversation):
    def test_baseline_caches_do_not_block_plan_approval(self):
        self.request["ticket"]["checks"][0]["argv"] = [
            sys.executable, "-c", "from pathlib import Path; Path('.pytest_cache').mkdir(); "
            "Path('.pytest_cache/data').touch()"]
        self.start()
        self.assertEqual(self.decide(self.plan("claude"))["status"], "implementing")

    def test_high_judge_effort_must_remain_available_before_dispatch(self):
        self.request["argv"][-1] = "medium"
        for role in ("claude", "codex"):
            self.fake.responses["models:" + role]["models"][0]["efforts"].append({"value": "medium"})
        draft = self.preview()
        self.command("approve", dict(digest=draft["digest"], choice="medium"))
        self.command("prepare")
        self.fake.responses["models:codex"]["models"][0]["efforts"] = [{"value": "medium"}]
        self.command("start", code=2)
        self.assertEqual(self.fake.count("run-create"), 0)

    def test_recover_lost_draft_receipt(self):
        self.preview()
        draft = self.command("resume")
        self.assertEqual(draft["status"], "paused")
        self.assertEqual(draft["next_action"], "approve")
        self.assertEqual(draft.get("preview", {}).get("spec"), self.request["ticket"]["spec"])
        self.assertEqual(self.command("approve", dict(digest=draft["digest"], choice="high"))["status"],
                         "approved")

    def test_recover_unanswered_plan_and_question(self):
        self.start()
        self.plan("codex")
        mail = self.deliver("claude", "clarify-1", "question", dict(question="Stable for ties?"))
        self.command("event", mail)
        resumed = self.command("resume")
        self.assertEqual(resumed["next_action"], "decide")
        pending = {item["role"]: item for item in resumed["decisions"]}
        self.assertEqual(pending["claude"]["question"], "Stable for ties?")
        self.assertEqual(set(pending["codex"]["plans"]), {"provider", "consumer"})
        self.assertEqual(self.decide(pending["codex"])["status"], "implementing")
        question, = self.command("resume")["decisions"]
        body = self.root / "reply.md"
        body.write_text("Use the original index")
        self.command("decide", dict(message_id=question["message_id"], decision="clarify",
                                    body_file=str(body)))
        self.assertNotIn("decisions", self.command("resume"))
        self.assertEqual(self.fake.count("reply"), 2)
        self.assertEqual(self.fake.count("worker-start"), 2)

    def test_recovery_withholds_stale_plan(self):
        self.start()
        plan = self.plan("codex")
        inbox = self.fake.responses["inbox:run-1"]["messages"]
        inbox.append(dict(run_id="run-1", thread_id=plan["message_id"], from_handle="run:run-1"))
        with self.subTest(case="answered"):
            reply = self.command("resume")
            self.assertEqual(reply["status"], "unknown")
            self.assertNotIn("decisions", reply)
        inbox.pop()
        Path(plan["plans"]["provider"]).write_text("Changed")
        reply = self.command("resume")
        self.assertEqual(reply["status"], "paused")
        self.assertNotIn("decisions", reply)
        self.assertEqual(self.fake.count("reply"), 0)

    def test_release_before_drafting(self):
        pin = self.command("release", {"installations": self.installations})
        self.assertEqual(pin["status"], "verified")
        self.assertEqual(pin["superpowers"]["commit"], COMMIT)
        self.assertFalse(self.store.root.exists())
        self.assertFalse(self.fake.calls)
        self.request.pop("files_digest")
        self.command("preview", self.request, code=2)
        self.command("preview", dict(self.request, files_digest="a" * 64), code=2)
        self.assertFalse(self.store.root.exists())
        self.request["files_digest"] = pin["superpowers"]["files_digest"]
        self.assertEqual(self.preview()["preview"]["superpowers"]["root"], self.installations[0])

    def test_ordinary_jira_read(self):
        for args in (["read", "DEMO-123"], ["preview", "--input"], ["status"]):
            with self.subTest(args=args):
                process = subprocess.run(
                    [sys.executable, "-B", duel.__file__, *args, "--state-dir", self.store.root],
                    cwd=self.root, capture_output=True,
                )
                self.assertEqual(process.returncode, 2)
                self.assertEqual(json.loads(process.stdout)["status"], "invalid")
                self.assertFalse(process.stderr)
        self.assertFalse(self.store.root.exists())

    def test_no_provider_fallback(self):
        request = dict(self.request, models={"claude": "unavailable"})
        error = self.command("preview", request, code=2)
        self.assertIn("claude-fable", error["error"])
        self.assertFalse(self.store.root.exists())
        self.assertEqual(self.fake.count("run-create"), 0)

    def test_draft_never_authorizes_side_effects(self):
        draft = self.preview()
        active = self.command("preview", self.request)
        self.assertEqual(active["active_ids"], [draft["id"]])
        before = self.state()
        for action in ("prepare", "start", "verify", "unknown"):
            with self.subTest(action=action):
                self.command(action, code=2)
        for override in [{"revision": True}, {"revision": 0}, {"choice": "invalid"}, {"digest": "stale"}]:
            with self.subTest(override=override):
                self.command("approve", {"digest": draft["digest"], "choice": "high", **override}, code=2)
        self.assertEqual(self.state(), before)
        self.assertFalse((self.store.path(self.id) / "worktrees").exists())
        self.assertEqual(self.fake.count("run-create"), 0)
        self.assertEqual(self.fake.count("worker-start"), 0)
        self.request["new_run"] = True
        self.assertNotEqual(self.preview()["id"], draft["id"])

    def test_benchmark_bound_to_approval(self):
        config = dict(weights=[1, 2], directions=["latency", "throughput"], protocol="Trial batches")
        for override in (dict(weights=[1]), dict(noise=-1), dict(extra=True), dict(protocol="")):
            with self.subTest(override=override):
                self.request["ticket"]["benchmark"] = dict(config, **override)
                self.command("preview", self.request, code=2)
        self.request["ticket"]["benchmark"] = config
        self.approve()
        self.assertEqual(self.state()["preview"]["benchmark"], dict(config, noise=0.05))

    def test_prepare_and_start(self):
        self.prepare()
        state = self.state()
        self.assertEqual(len(state["trees"]), 4)
        self.assertEqual(state["baseline"]["status"], "recorded")
        self.assertEqual(len(state["baseline"]["originals"]), 2)
        self.assertEqual([r["status"] for r in state["baseline"]["results"]], ["passed", "passed"])
        self.assertEqual(self.fake.count("task-create"), 0)
        started = self.command("start")
        self.assertEqual(started["status"], "running")
        self.assertEqual(started["run_id"], "run-1")
        self.assertTrue(self.fake.started_together)
        for args in self.fake.calls:
            if "task-create" not in args:
                continue
            path = Path(args[args.index("--spec-file") + 1])
            raw = path.read_text(encoding="utf-8")
            data = json.loads(raw.split("```json\n")[1].split("\n```")[0])
            role = data["role"]
            title = args[args.index("--task-title") + 1]
            self.assertEqual(title, f"Duel · DEMO-123 · {role.title()} · Lead · {self.id[:8]}")
            self.assertEqual(data["spec_digest"], hashlib.sha256(data["spec"].encode()).hexdigest())
            self.assertEqual(data["superpowers"], state["preview"]["superpowers"])
            self.assertEqual(Path(data["report"]), self.store.path(self.id) / "teams" / role / "result.json")
            self.assertEqual(data["duel_script"], str(Path(duel.__file__).resolve()))
            self.assertEqual(len(data["trees"]), 2)
            for entry in state["trees"]:
                self.assertEqual(entry["path"] in raw, entry["role"] == role)
                self.assertNotIn(entry["root"], raw)
        self.command("start", code=2)
        self.assertEqual(self.fake.count("run-create"), 1)
        self.assertEqual(self.fake.count("task-create"), 2)
        self.assertEqual(self.fake.count("worker-start"), 2)

    def test_blocked_baseline_never_starts_workers(self):
        self.request["ticket"]["checks"][0]["isolation"] = ["missing-program-demo"]
        self.approve()
        self.assertEqual(self.command("prepare")["status"], "incomplete")
        self.command("start", code=2)
        self.assertEqual(self.fake.count("run-create"), 0)

    def test_start_rechecks_release_and_tree(self):
        self.prepare()
        path = Path(self.installations[0]) / "extra"
        path.write_text("changed")
        self.command("start", code=1)
        path.unlink()
        (Path(self.state()["trees"][0]["path"]) / "extra").write_text("changed")
        self.command("start", code=2)
        self.assertEqual(self.fake.count("run-create"), 0)

    def interrupt_before_launch(self, failure):
        self.prepare()

        def transport(args):
            if args[1] == "status" and self.fake.count("task-create") == 2:
                raise failure
            return self.fake(args)

        with patch("duel_core.orca._process", transport):
            self.command("start", code=1)

    def test_registered_pair_resumes_only_before_launch(self):
        self.interrupt_before_launch(OSError("catalog interrupted"))
        for key in ("worker-list:run-1", "worker-list:run-1:page-2"):
            self.fake.responses[key]["workers"].clear()
        self.assertEqual(self.fake.count("worker-start"), 0)
        self.assertEqual(self.command("start")["status"], "running")
        self.command("start", code=2)
        self.assertEqual(self.fake.count("run-create"), 1)
        self.assertEqual(self.fake.count("task-create"), 2)
        self.assertEqual(self.fake.count("worker-start"), 2)

    def test_observed_worker_prevents_relaunch(self):
        with self.assertRaises(SystemExit):
            self.interrupt_before_launch(SystemExit())
        self.command("start", code=2)
        self.assertEqual(self.state()["roles"]["claude"]["phase"], "unknown")
        self.assertEqual(self.fake.count("worker-start"), 0)

    def test_incomplete_worker_identity_prevents_relaunch(self):
        self.interrupt_before_launch(OSError("catalog interrupted"))
        self.fake.responses["worker-list:run-1"]["workers"].clear()
        worker = self.fake.responses["worker-list:run-1:page-2"]["workers"][0]
        del worker["taskId"]
        for fields in ({}, {"taskId": None}, {"taskId": "invalid id"}):
            with self.subTest(fields=fields), patch.dict(worker, fields):
                self.command("start", code=2)
                self.assertEqual(self.fake.count("worker-start"), 0)

    def test_plan_metadata_must_be_relative_to_its_tree(self):
        for value in (["../other/plan"], [str(self.root)], ".metadata"):
            with self.subTest(value=value):
                self.request["repos"][0]["plan_files"] = value
                self.command("preview", self.request, code=2)
        self.assertFalse(self.store.root.exists())

    def test_plan_digest_covers_only_changed_approved_metadata(self):
        files = [".superpowers/sdd/demo/brief.md", "example"]
        self.request["repos"][0]["plan_files"] = files
        self.start()
        brief = self.store.path(self.id) / "teams/claude/lead.md"
        data = json.loads(brief.read_text().split("```json\n")[1].split("\n```")[0])
        trees = {row["repo"]: row for row in data["trees"]}
        self.assertEqual(trees["provider"].get("plan_files"), files)
        self.assertEqual(trees["consumer"].get("plan_files"), [])
        extra = Path(trees["provider"]["path"]) / files[0]
        extra.parent.mkdir(parents=True)
        extra.write_text("Allowed plan metadata")
        response = self.plan("claude")
        parts = {repo: {path: hashlib.sha256(Path(path).read_bytes()).hexdigest()}
                 for repo, path in response["plans"].items()}
        parts["provider"][str(extra)] = hashlib.sha256(extra.read_bytes()).hexdigest()
        raw = json.dumps(["claude", parts], sort_keys=True, separators=(",", ":")).encode()
        self.assertEqual(response["plan_digest"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(self.decide(response)["status"], "implementing")

    def test_resume_after_partial_start(self):
        self.prepare()
        self.fake.responses["worker-start:codex"] = "broken"
        self.assertEqual(self.command("start")["status"], "unknown")
        before = self.state()
        self.assertEqual(self.command("status")["roles"]["codex"]["phase"], "unknown")
        self.assertEqual(self.state(), before)
        self.command("resume", {"revision": 0}, code=2)
        resumed = self.command("resume")
        self.assertEqual(resumed["status"], "confirmed")
        self.assertEqual(resumed["roles"]["codex"]["dispatch_id"], "dispatch-codex")
        self.command("start", code=2)
        self.assertEqual(self.fake.count("worker-start"), 2)
        self.assertEqual(self.fake.count("run-create"), 1)

    def test_cancel_only_current_dispatch(self):
        self.start()
        self.fake.responses["worker-stop:dispatch-codex"] = dict(dispatchId="dispatch-codex", state="stopped")
        self.command("cancel", dict(role="codex", dispatch_id="dispatch-claude"), code=2)
        result = self.command("cancel", dict(role="codex", dispatch_id="dispatch-codex"))
        self.assertEqual(result["roles"]["codex"]["phase"], "stopped")
        self.assertEqual(result["roles"]["claude"]["phase"], "ready")
        self.assertEqual(self.fake.count("worker-stop"), 1)

    def test_help_without_installation(self):
        process = subprocess.run([sys.executable, "-B", duel.__file__, "--help"],
                                 cwd=self.root, capture_output=True)
        self.assertEqual(process.returncode, 0)
        self.assertIn("--state-dir", json.loads(process.stdout)["usage"])
        self.assertFalse(process.stderr)

    def test_both_reports_required_for_assessment(self):
        self.request["ticket"]["checks"][0]["combinations"] = [
            {"provider": side, "consumer": other} for side in "AB" for other in "AB"]
        result = self.verified()
        state = self.state()
        self.assertEqual(result["next_action"], "judge")
        self.assertEqual(state["phase"], "verified")
        self.assertEqual(state["assessment"]["snapshot_digest"], state["snapshot"]["digest"])
        self.assertCountEqual(state["assessment"]["pairs"], ["AA", "BB", "AB", "BA"])
        self.assertEqual(state["assessment"]["status"], "passed")
        self.assertIn("timing", state)
        timing = state["timing"]
        self.assertLessEqual(timing["started"], timing["codex"]["reported"])
        self.assertLessEqual(timing["codex"]["reported"], timing["claude"]["reported"])
        self.assertEqual(timing["claude"]["planning"], 2)
        self.assertEqual(self.fake.count("reply"), 3)
        self.assertEqual(self.fake.count("task-create"), 2)
        self.assertEqual(self.fake.count("worker-start"), 2)

    def test_invalid_approval_body_never_reaches_worker(self):
        self.start()
        response = self.plan("codex")
        body = self.root / "wrong.md"
        body.write_text("approve stale")
        self.command("decide", dict(message_id=response["message_id"], decision="approve",
                                    plan_digest=response["plan_digest"], body_file=str(body)), code=2)
        body.write_text("approve " + response["plan_digest"])
        self.command("decide", dict(message_id=response["message_id"], decision="revise",
                                    plan_digest=response["plan_digest"], body_file=str(body)), code=2)
        self.assertEqual(self.fake.count("reply"), 0)

    def test_verification_rejects_report_drift_without_leaking_details(self):
        self.reported()
        report = Path(self.state()["roles"]["claude"]["report"])
        original = report.read_bytes()
        for content in [b"private details", b'{"wrong":"private details"}',
                        original.replace(b'"review":', b'"review":"private details","review":')]:
            with self.subTest(content=content[:5]):
                report.write_bytes(content)
                response = self.command("verify", code=2)
                self.assertNotIn("private details", json.dumps(response))
                self.assertNotIn("assessment", self.state())
        report.unlink()
        report.symlink_to(self.state()["roles"]["codex"]["report"])
        self.command("verify", code=2)
        self.assertNotIn("assessment", self.state())

    def test_failed_check_requires_matching_coordinator_proof(self):
        self.request["ticket"]["checks"][0]["argv"] = ["grep", "-q", "^ordered$", "example"]
        self.reported()
        result = self.command("verify")
        self.assertEqual(result["status"], "incomplete")
        proof = dict(id="unit", example="Unexpected output", reproduction="checked against contract",
                     combination={"provider": "A"}, snapshot_digest=result["snapshot_digest"])
        self.command("verify", dict(proofs=[dict(proof, snapshot_digest="other")]), code=2)
        self.assertEqual(self.command("verify", dict(proofs=[proof]))["status"], "verified")
        self.assertEqual(self.state()["assessment"]["excluded"], ["claude"])
