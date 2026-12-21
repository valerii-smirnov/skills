import os
import re
import signal
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from .request import _check_blockers, _has_text
from .store import _digest
from .trees import git, verify_tree


_SIDES = {"A": "claude", "B": "codex"}
_PLACEHOLDER = re.compile(r"\{([a-zA-Z0-9][a-zA-Z0-9._-]*)\}")


def _originals(entries):
    roots = {entry["repo"]: entry["root"] for entry in entries}
    fingerprints = {}
    for repo, root in roots.items():
        status = git(root, "status", "--porcelain=v2", "--branch", "-z", "-uall")
        names = git(root, "ls-files", "-z", "--others", "--exclude-standard")
        untracked = [Path(root, name).lstat() for name in names.split("\0") if name]
        fingerprints[repo] = _digest([
            status, [(s.st_size, s.st_ctime_ns) for s in untracked],
            git(root, "diff", "--no-ext-diff", "--no-textconv", "--binary"),
        ])
    return fingerprints


def baseline(trees, checks, runner=subprocess.run):
    """Record both starting copies before dispatch, including pre-existing failures."""
    candidates = {}
    for entry in trees:
        if entry["head"] != entry["base"]:
            raise ValueError("Baseline requires the approved bases")
        candidates.setdefault(entry["role"], []).append(entry)
    originals = _originals(trees)
    if candidates.keys() != set(_SIDES.values()):
        raise ValueError("Both original candidates required")
    result = _run(candidates, checks, runner, originals, initial=True)
    return dict(result, originals=originals)


def pin(entries, team_report, *, spec_digest, originals):
    """Match normalized evidence against coordinator-owned assignments and baselines."""
    if not entries or not isinstance(team_report, dict) or _originals(entries) != originals:
        raise ValueError("Check original checkouts and assignments")
    if not isinstance(spec_digest, str) or not re.fullmatch("[a-f0-9]{64}", spec_digest):
        raise ValueError("Expected specification digest")
    expected = {}
    for entry in entries:
        expected.setdefault(entry["role"], set()).add(entry["repo"])
    if expected.keys() != team_report.keys() or sum(map(len, expected.values())) != len(entries):
        raise ValueError("Expected a complete set of reports")
    for role, repos in expected.items():
        team = team_report[role]
        if (not isinstance(team, dict) or team.get("spec_digest") != spec_digest
                or not _has_text(team.get("tests")) or not _has_text(team.get("review"))
                or not isinstance(team.get("repos"), dict) or team["repos"].keys() != repos):
            raise ValueError("Check report scope, specification, tests and review")
    candidates = {}
    for entry in entries:
        role = entry["role"]
        report = team_report[role]["repos"][entry["repo"]]
        if (not isinstance(report, dict) or not isinstance(report.get("head"), str)
                or not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", report["head"])):
            raise ValueError("Expected full commit ID")
        verify_tree(entry, report["head"])
        files = git(entry["path"], "diff", "--name-only", "--no-renames", "-z",
                    entry["base"], report["head"], "--").split("\0")[:-1]
        names = report.get("files")
        if (not isinstance(names, list) or not all(map(_has_text, names))
                or sorted(names) != sorted(files)
                or not files and not _has_text(report.get("unchanged"))):
            raise ValueError("Check changed files or explain unchanged repository")
        candidates.setdefault(role, []).append(dict(entry, head=report["head"]))
    snapshot = {"candidates": candidates, "originals": originals.copy()}
    return dict(snapshot, digest=_digest(snapshot))


def _check_copies(check, selected, repos, runner, initial):
    with TemporaryDirectory(prefix="duel-check-") as directory:
        paths = {}
        for i, (name, entry) in enumerate(selected.items()):
            parent = Path(directory).resolve() / f"repo-{i}"
            parent.mkdir()
            path = str(parent / Path(entry["path"]).name)
            git(directory, "clone", "--no-checkout", "--no-hardlinks", "--single-branch",
                "--branch", entry["branch"], "--", entry["root"], path)
            git(path, "checkout", "--detach", entry["head"])
            paths[name] = path
        status, code = _execute(check, paths, repos, runner, initial)
        for name, path in paths.items():
            if (git(path, "rev-parse", "HEAD") != selected[name]["head"]
                    or git(path, "status", "--porcelain", "--ignore-submodules=none")):
                return "dirty", code
        return status, code


def _execute(check, paths, repos, runner, initial):
    root = Path(paths[check["repo"]])
    cwd = root / check["cwd"]
    if ".." in cwd.parts or cwd.resolve() != cwd or not cwd.is_dir():
        return "blocked", None

    def expand(match):
        return paths[match[1]] if match[1] in repos else match[0]

    argv = [_PLACEHOLDER.sub(expand, arg) for arg in check["argv"]]
    with TemporaryDirectory(prefix="duel-") as tmp:
        env = dict(os.environ, TMPDIR=tmp, TMP=tmp, TEMP=tmp, DUEL_RESOURCE=Path(tmp).name)
        process = runner(check["isolation"] + argv, cwd=cwd, env=env,
                         stdin=subprocess.DEVNULL, capture_output=True)
    code = process.returncode
    # A wrapper exit of 128 + signal is indistinguishable from a child exit.
    if code < 0 or code in (64, 69, 126, 127) or 128 < code < 128 + signal.NSIG:
        return "blocked", code
    if (("unittest" in argv and (code == 5 or b"Ran 0 tests" in (process.stderr or b"")))
            or (("pytest" in argv or Path(argv[0]).name == "pytest") and code == 5)):
        return "empty", code
    if code == check["expected"]:
        return "passed", code
    return ("preexisting" if initial else "failed"), code


def _verify(entries, originals):
    for entry in entries:
        verify_tree(entry, entry["head"])
    if _originals(entries) != originals:
        raise ValueError("Original checkout changed")


def _combinations(check, sides, single):
    if not check["combinations"]:
        return [{check["repo"]: side} for side in sides]
    if not single:
        return check["combinations"]
    groups = []
    for combination in check["combinations"]:
        selected = dict.fromkeys(combination, next(iter(sides)))
        if selected not in groups:
            groups.append(selected)
    return groups


def _run(candidates, checks, runner, originals, *, initial=False, single=False):
    sides = {"S": next(iter(candidates))} if single else _SIDES
    teams = {side: {e["repo"]: e for e in candidates[role]}
             for side, role in sides.items() if role in candidates}
    repos = next(iter(teams.values())).keys()
    if (any(p.keys() != repos for p in teams.values()) or any(_check_blockers(checks, repos))
            or len({c["id"] for c in checks}) != len(checks)):
        raise ValueError("Check approved commands and repository coverage")
    entries = [e for team in candidates.values() for e in team]
    results, pairs = [], []
    for check in checks:
        for combination in _combinations(check, teams, single):
            _verify(entries, originals)
            if check["combinations"]:
                pairs.append("".join(combination[r] for r in repos if r in combination))
            try:
                if check["combinations"]:
                    selected = {name: teams[side][name] for name, side in combination.items()}
                else:
                    selected = teams[combination[check["repo"]]]
                status, code = _check_copies(check, selected, repos, runner, initial)
            except (ValueError, OSError, KeyError, subprocess.SubprocessError):
                status, code = "blocked", None
            if status == "dirty":
                _verify(entries, originals)
                return dict(status="incomplete", error="disposable_checkout_changed",
                            observed_exit_codes=[row["exit_code"] for row in results] + [code],
                            results=[], infra=[{"status": "blocked"}], competitive=False)
            results.append(dict(id=check["id"], combination=combination,
                                required=check["required"], status=status, exit_code=code))
    _verify(entries, originals)
    infra = [row for row in results if row["status"] in ("blocked", "empty")]
    status = "recorded" if initial else "passed"
    unresolved = ("blocked",) if initial else ("blocked", "empty", "failed")
    tested = {side for row in results if row["status"] not in ("blocked", "empty")
              for side in row["combination"].values()}
    if (not initial and tested != sides.keys()) or any(
            row["required"] and row["status"] in unresolved for row in results):
        status = "incomplete"
    return dict(status=status, pairs=pairs, results=results, infra=infra, excluded=[], blockers=[],
                competitive=not initial and not single and tested == sides.keys())


def assess(snapshot, checks, runner=subprocess.run, *, originals=None):
    """Run only coordinator-approved checks, with A = claude and B = codex."""
    originals = _check_digest(snapshot, originals)
    if not snapshot["candidates"].keys() <= set(_SIDES.values()):
        raise ValueError("Expected competitive candidates")
    result = _run(snapshot["candidates"], checks, runner, originals)
    return dict(result, snapshot_digest=snapshot["digest"])


def _check_digest(snapshot, originals=None):
    pinned = snapshot.get("originals")
    if (not pinned or not snapshot["candidates"] or (originals is not None and originals != pinned)
            or snapshot["digest"] != _digest(dict(candidates=snapshot["candidates"], originals=pinned))):
        raise ValueError("Snapshot changed")
    return pinned


def verify_snapshot(snapshot):
    """Revalidate the pinned revisions before using results or opening votes."""
    originals = _check_digest(snapshot)
    _verify([e for team in snapshot["candidates"].values() for e in team], originals)


def assess_single(snapshot, checks, runner=subprocess.run, *, originals=None):
    """Recheck one candidate, collapsing equivalent combinations by repository set."""
    originals = _check_digest(snapshot, originals)
    if len(snapshot["candidates"]) != 1:
        raise ValueError("Expected one candidate")
    result = _run(snapshot["candidates"], checks, runner, originals, single=True)
    return dict(result, snapshot_digest=snapshot["digest"])


def _responsible(proof):
    combination = proof["combination"]
    sides = set(combination.values())
    if len(sides) == 1:
        return _SIDES[sides.pop()]
    provider, consumer = proof.get("provider"), proof.get("consumer")
    if (provider not in combination or consumer not in combination
            or combination[provider] == combination[consumer]):
        raise ValueError("Identify both sides of the failed interface")
    valid, reference, message = (proof.get(k) for k in (
        "provider_valid", "reference_accepted", "message_accepted"))
    if any(type(value) is not bool for value in (valid, reference, message)):
        return None
    if valid and not (reference and message):
        return _SIDES[combination[consumer]]
    if not valid and reference:
        return _SIDES[combination[provider]]
    return None


def adjudicate(assessment, proofs):
    """Apply coordinator-confirmed reproductions to required failures on this snapshot."""
    if not assessment.get("competitive") or not isinstance(proofs, list):
        raise ValueError("Need a competitive assessment and coordinator proofs")
    unresolved = [r for r in assessment["results"] if r["required"] and r["status"] != "passed"]
    blockers = []
    for proof in proofs:
        if (not isinstance(proof, dict) or proof.get("snapshot_digest") != assessment["snapshot_digest"]
                or not _has_text(proof.get("example")) or not _has_text(proof.get("reproduction"))):
            raise ValueError("Missing or stale reproduction")
        failure = next((r for r in unresolved if r["status"] == "failed"
                        and r["id"] == proof.get("id")
                        and r["combination"] == proof.get("combination")), None)
        if failure is None:
            raise ValueError("Proof must match a failed required check")
        role = _responsible(proof)
        if role:
            blockers.append(dict(role=role, proof=proof))
            unresolved.remove(failure)
    status = "rejected" if blockers else "passed"
    if unresolved:
        status = "incomplete"
    return dict(assessment, status=status, blockers=blockers,
                excluded=sorted({b["role"] for b in blockers}))
