import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from duel_core.acceptance import adjudicate, assess, assess_single, baseline, pin, verify_snapshot
from duel_core.store import Store
from duel_core.trees import git, prepare
from tests.support import repo_pair, sample_preview


SPEC = "f" * 64
ISOLATION = [sys.executable, "-B", "-c",
             "import subprocess,sys; sys.exit(subprocess.call(sys.argv[1:]))"]


def check(**changes):
    return {**sample_preview()["checks"][0], "isolation": ISOLATION, **changes}


def matrix():
    return check(
        argv=[sys.executable, "-B", "{consumer}/example", "{provider}/example"],
        combinations=[{"provider": a, "consumer": b} for a in "AB" for b in "AB"],
    )


class AcceptanceTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name).resolve()

    def prepare(self, names=("provider", "consumer")):
        store = Store(self.folder / "state")
        repos = repo_pair(self.folder, names)
        state = store.draft(dict(sample_preview(), repos=repos))
        state = store.approve(state["id"], state["revision"], state["digest"], "high")
        self.entries = prepare(store, state["id"], state["revision"])
        self.report = {}
        for entry in self.entries:
            report = self.report.setdefault(entry["role"], dict(
                spec_digest=SPEC, tests="suite passed", review="reviewed", repos={}))
            report["repos"][entry["repo"]] = dict(
                head=entry["base"], files=[], unchanged="Already compatible")
        self.originals = baseline(self.entries, [check()])["originals"]

    def pin(self):
        return pin(self.entries, self.report, spec_digest=SPEC, originals=self.originals)

    def commit(self, entry, content):
        path = Path(entry["path"])
        (path / "example").write_text(content)
        git(path, "-c", "user.name=Tester", "-c", "user.email=test@example.invalid",
            "commit", "-qam", "Update")
        self.report[entry["role"]]["repos"][entry["repo"]] = dict(
            head=git(path, "rev-parse", "HEAD"), files=["example"])

    def test_changed_head(self):
        self.prepare()
        before = self.pin()
        self.commit(self.entries[0], "update")
        after = self.pin()
        self.assertNotEqual(before["digest"], after["digest"])
        self.assertEqual(after["candidates"]["claude"][0]["head"],
                         git(self.entries[0]["path"], "rev-parse", "HEAD"))

    def test_require_complete_matching_evidence(self):
        self.prepare()
        team = self.report["claude"]
        component = team["repos"]["provider"]
        for target, key, wrong in (
            (team, "spec_digest", "e" * 64), (team, "tests", None),
            (team, "review", " "), (team, "repos", {}),
            (team, "repos", {**team["repos"], "extra": component}),
            (component, "head", "HEAD"), (component, "head", "0" * 40),
            (component, "unchanged", ""), (component, "files", ["unrelated"]),
        ):
            with self.subTest(key=key, wrong=wrong):
                old = target[key]
                target[key] = wrong
                with self.assertRaises(ValueError):
                    self.pin()
                target[key] = old

    def test_dirty_and_switched_copies(self):
        self.prepare()
        entry = self.entries[0]
        work = Path(entry["path"])
        for path in (work, Path(entry["root"])):
            (path / "extra").write_text("extra")
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.pin()
            (path / "extra").unlink()
            (path / "example").write_text("dirty")
            git(path, "add", "example")
            with self.subTest(index=path), self.assertRaises(ValueError):
                self.pin()
            git(path, "restore", "--staged", "--worktree", "example")
            git(path, "switch", "-q", "-c", "different-" + path.name.replace(" ", "-"))
            with self.subTest(branch=path), self.assertRaises(ValueError):
                self.pin()
            git(path, "switch", "-q", "-")

    def pair(self, strict=False):
        self.prepare()
        for entry in self.entries:
            if entry["repo"] == "provider":
                data = {"version": 1, "other": 2}
                if entry["role"] == "claude":
                    data = {"other": 2, "version": 1}
                program = "print(" + repr(json.dumps(data)) + ")"
            else:
                program = (
                    "import subprocess,sys,json\n"
                    "data=json.loads(subprocess.check_output([sys.executable,sys.argv[1]]))\n"
                    "assert data['version']==1\n")
                if strict and entry["role"] == "codex":
                    program += "assert next(iter(data))=='version'\n"
            self.commit(entry, program)
        return self.pin()

    def test_checks_read_only_committed_files_from_selected_heads(self):
        snapshot = self.pair()
        entry = snapshot["candidates"]["claude"][0]
        ignored = Path(entry["path"], "generated.py")
        ignored.write_text("raise RuntimeError")
        expected = iter([("claude", "claude"), ("codex", "claude"),
                         ("claude", "codex"), ("codex", "codex")])

        def verify_copies(argv, cwd, **kwargs):
            self.assertEqual(Path(argv[-1]).parent, cwd)
            for role, repo, path in zip(next(expected), ("consumer", "provider"), argv[-2:]):
                root = Path(path).parent
                head = git(root, "rev-parse", "HEAD")
                self.assertEqual(head, self.report[role]["repos"][repo]["head"])
                self.assertFalse((root / "generated.py").exists())
                (root / "generated.py").touch()
            return subprocess.run(argv, cwd=cwd, **kwargs)

        result = assess(snapshot, [matrix()], verify_copies)
        self.assertEqual(result["status"], "passed")
        self.assertEqual(ignored.read_text(), "raise RuntimeError")

    def test_real_pair_matrix(self):
        snapshot = self.pair()
        result = assess(snapshot, [matrix()], originals=self.originals)
        self.assertCountEqual(result["pairs"], ["AA", "AB", "BA", "BB"])
        self.assertEqual(result["status"], "passed")
        self.assertEqual([r["exit_code"] for r in result["results"]], [0, 0, 0, 0])
        self.assertEqual(result["snapshot_digest"], snapshot["digest"])
        self.assertEqual(snapshot, self.pin())

    def test_single_mixed_failure(self):
        result = assess(self.pair(strict=True), [matrix()])
        self.assertEqual([r["exit_code"] for r in result["results"]], [0, 1, 0, 0])
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["excluded"], [])
        self.assertNotIn("Traceback", json.dumps(result))

    def test_only_approved_triples(self):
        self.prepare(("provider", "consumer", "viewer"))
        combinations = [dict(provider="B", consumer="A", viewer="B"),
                        dict(provider="A", consumer="B", viewer="A")]
        result = assess(self.pin(), [check(combinations=combinations, argv=[
            sys.executable, "-B", "-c",
            "import sys; from pathlib import Path; "
            "assert all(Path(p,'example').is_file() for p in sys.argv[1:])",
            "{provider}", "{consumer}", "{viewer}"])])
        self.assertEqual(result["pairs"], ["BAB", "ABA"])
        self.assertEqual(result["status"], "passed")

    def test_approved_commands_only(self):
        self.prepare()
        target = self.folder / "forged"
        forged = [sys.executable, "-c", f"open({str(target)!r},'w').close()"]
        self.report["claude"].update(argv=forged, checks=[check(argv=forged)])
        temporary = []

        def run(argv, **kwargs):
            self.assertEqual(argv[:len(ISOLATION)], ISOLATION)
            self.assertEqual(argv[-1], "$(exit 1)")
            self.assertTrue(Path(kwargs["cwd"], "example").exists())
            tmp = Path(kwargs["env"]["TMPDIR"])
            self.assertTrue(tmp.is_dir())
            temporary.append(tmp)
            return subprocess.run(argv, **kwargs)

        result = assess(self.pin(), [check(argv=[sys.executable, "-c", "exit(7)", "$(exit 1)"],
                                             expected=7)], run)
        self.assertEqual(result["status"], "passed")
        self.assertFalse(target.exists())
        self.assertEqual(len(set(temporary)), 2)
        self.assertFalse(any(path.exists() for path in temporary))

    def test_baseline_empty_preexisting_and_unavailable(self):
        self.prepare(("provider",))
        result = baseline(self.entries, [
            check(),
            check(id="prior", argv=[sys.executable, "-c", "import missing_fixture_module"]),
            check(id="missing", isolation=["unavailable-isolation-wrapper"]),
        ])
        self.assertCountEqual([row["status"] for row in result["results"]],
                              ["empty", "preexisting", "blocked"] * 2)
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["excluded"], [])
        self.assertNotIn("missing_fixture_module", json.dumps(result))

    def test_infra_failure(self):
        self.prepare(("provider",))
        snapshot = self.pin()
        for command in (check(), check(isolation=["unavailable-isolation-wrapper"]),
                        check(argv=[sys.executable, "-c", "exit(69)"])):
            with self.subTest(command=command):
                result = assess(snapshot, [command])
                self.assertEqual(result["status"], "incomplete")
                self.assertEqual(result["excluded"], [])
                self.assertEqual(len(result["infra"]), 2)

    def test_isolation_exit_overrides_expected_and_failure_status(self):
        self.prepare(("provider",))
        snapshot = self.pin()
        for code in (64, 137, 143):
            def unavailable(argv, **kwargs):
                return subprocess.CompletedProcess(argv, code)

            commands = [check(id="normal"), check(id="expected", expected=code)]
            for operation, target in ((baseline, self.entries), (assess, snapshot)):
                with self.subTest(operation=operation.__name__, code=code):
                    result = operation(target, commands, unavailable)
                    self.assertEqual([r["status"] for r in result["results"]], ["blocked"] * 4)
                    self.assertEqual(result["status"], "incomplete")
                    self.assertEqual(result["excluded"], [])

    def test_stale_snapshot_before_and_after_checks(self):
        self.prepare(("provider",))
        snapshot = self.pin()
        with self.assertRaises(ValueError):
            verify_snapshot(dict(snapshot, digest="f" * 64))

        def advance_head(argv, **kwargs):
            self.commit(self.entries[0], "late")
            return subprocess.CompletedProcess(argv, 0)

        with self.assertRaises(ValueError):
            assess(snapshot, [check(argv=["changed"])], advance_head)
        with self.assertRaises(ValueError):
            assess(snapshot, [check()], self.fail)

    def test_originals_bound_to_snapshot_between_pin_and_assessment(self):
        self.prepare(("provider",))
        snapshot = self.pin()
        single = pin(self.entries[:1], {"claude": self.report["claude"]},
                     spec_digest=SPEC, originals=self.originals)
        Path(self.entries[0]["root"], "example").write_text("intervening edit")
        current = baseline(self.entries, [check()])["originals"]

        def unexpected_run(*args, **kwargs):
            self.fail("Check executed after original checkout changed")

        for operation, target in ((assess, snapshot), (assess_single, single)):
            for options in ({}, {"originals": current}):
                with self.subTest(name=operation.__name__, options=options), self.assertRaises(ValueError):
                    operation(target, [check()], unexpected_run, **options)
        for target in (snapshot, dict(snapshot, originals=current)):
            with self.subTest(target=target), self.assertRaises(ValueError):
                verify_snapshot(target)

    def test_originals_checked_during_baseline_and_assessment(self):
        self.prepare(("provider",))
        main = Path(self.entries[0]["root"], "example")
        snapshot = self.pin()
        for case in ("baseline", "assess"):
            def run(argv, **kwargs):
                main.write_text(case)
                return subprocess.CompletedProcess(argv, 0)

            with self.subTest(case=case), self.assertRaises(ValueError):
                if case == "baseline":
                    baseline(self.entries, [check(argv=["change"])], run)
                else:
                    assess(snapshot, [check(argv=["change"])], run, originals=self.originals)
            git(main.parent, "restore", "example")

    def test_block_unsafe_checks(self):
        self.prepare(("provider",))
        for entry in self.entries:
            Path(entry["path"], "outside").symlink_to(self.folder)
            git(entry["path"], "add", "outside")
            self.commit(entry, "updated")
            self.report[entry["role"]]["repos"]["provider"]["files"].append("outside")
        snapshot = self.pin()
        for cwd in ("outside", "..", "nonexistent", "outside/child"):
            with self.subTest(cwd=cwd):
                result = assess(snapshot, [check(cwd=cwd)], self.fail)
                self.assertEqual(result["status"], "incomplete")
        with self.assertRaises(ValueError):
            assess(snapshot, [check(isolation=[])], self.fail)

    def test_one_candidate_is_not_a_competition(self):
        self.prepare(("provider",))
        self.entries = self.entries[:1]
        del self.report["codex"]
        snapshot = self.pin()
        result = assess(snapshot, [check(argv=[sys.executable, "-c", "pass"])])
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["excluded"], [])

    def test_synthesis_collapses_combinations(self):
        self.pair()
        self.entries = [dict(e, role="synthesis") for e in self.entries if e["role"] == "claude"]
        self.report = {"synthesis": self.report["claude"]}
        result = assess_single(self.pin(), [matrix(), check(id="optional", required=False)])
        self.assertEqual(result["status"], "passed")
        self.assertEqual(len(result["results"]), 2)
        self.assertEqual(result["results"][0]["exit_code"], 0)

    def test_require_independent_proof(self):
        result = assess(self.pair(strict=True), [matrix()])
        proof = dict(snapshot_digest=result["snapshot_digest"], id="unit",
                     combination={"provider": "A", "consumer": "B"},
                     example="checks/message.json", reproduction="checks/replay.json",
                     provider="provider", consumer="consumer",
                     reference_accepted=True, message_accepted=False)
        for provider_valid, role in ((True, "codex"), (False, "claude")):
            with self.subTest(role=role):
                supplied = dict(proof, provider_valid=provider_valid)
                decision = adjudicate(result, [supplied])
                self.assertEqual(decision["status"], "rejected")
                self.assertEqual(decision["excluded"], [role])
                self.assertEqual(decision["blockers"][0]["proof"], supplied)
        self.assertEqual(result["excluded"], [])
        for changes in (dict(provider_valid=None), dict(provider_valid=False, reference_accepted=False),
                        dict(provider_valid=True, message_accepted=True)):
            with self.subTest(changes=changes):
                decision = adjudicate(result, [dict(proof, **changes)])
                self.assertEqual(decision["status"], "incomplete")
                self.assertEqual(decision["excluded"], [])

    def test_only_required_and_reproduced_failures_can_exclude(self):
        self.prepare(("provider",))
        snapshot = self.pin()
        failure = check(argv=[sys.executable, "-c", "exit(1)"])
        proof = dict(snapshot_digest=snapshot["digest"], id="unit", combination={"provider": "A"},
                     example="checks/minimum", reproduction="checks/rerun")
        result = assess(snapshot, [failure])
        self.assertEqual(result["excluded"], [])
        self.assertEqual(adjudicate(result, [proof])["excluded"], ["claude"])
        self.assertEqual(adjudicate(result, [proof])["status"], "incomplete")
        for change in (dict(snapshot_digest="f" * 64), dict(example=""), dict(reproduction=None),
                       dict(id="other"), dict(combination={"provider": "S"})):
            with self.subTest(change=change), self.assertRaises(ValueError):
                adjudicate(result, [dict(proof, **change)])
        for command in (check(), dict(failure, required=False)):
            with self.subTest(command=command), self.assertRaises(ValueError):
                adjudicate(assess(snapshot, [command]), [proof])

    def test_explicit_matrix_covering_only_one_candidate(self):
        self.prepare(("provider",))
        result = assess(self.pin(), [check(argv=[sys.executable, "-c", "pass"],
                                           combinations=[{"provider": "B"}])])
        self.assertEqual(result["pairs"], ["B"])
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["excluded"], [])

    def test_implicit_pair_and_literal_braces(self):
        self.prepare()
        result = assess(self.pin(), [check(argv=[
            sys.executable, "-c", "import sys; from pathlib import Path; "
            "assert sys.argv[1] == '{2}'; "
            "assert Path.cwd().name == Path(sys.argv[2]).name",
            "{2}", "{consumer}"])])
        self.assertEqual(result["status"], "passed")
        self.assertEqual(len(result["results"]), 2)

    def test_fresh_baseline_does_not_block_pre_feature_checks(self):
        self.prepare(("provider",))
        result = baseline(self.entries, [check(), check(
            id="api", argv=[sys.executable, "-c", "import missing_fixture_module"])])
        self.assertEqual(result["status"], "recorded")
        self.assertCountEqual([row["status"] for row in result["results"]],
                              ["empty", "preexisting"] * 2)
