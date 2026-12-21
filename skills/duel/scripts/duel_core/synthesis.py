import json
import subprocess
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from . import acceptance, trees
from .request import _check_blockers, _has_text
from .store import Conflict, _digest
from .superpowers import verify_release


_ROLES = {"claude", "codex"}


def _validate_transfers(transfers, checks, repos, rejected):
    if (not isinstance(transfers, list) or not transfers or any(_check_blockers(checks, repos))
            or not all(c["required"] for c in checks)):
        raise ValueError("Provide specific transfers and required checks")
    ids = {c["id"] for c in checks}
    fields = {"repo", "change", "fragment", "reason", "risk", "check"}
    if rejected:
        fields.update(("defect", "defect_check"))
    for item in transfers:
        if (not isinstance(item, dict) or item.keys() != fields
                or not all(map(_has_text, item.values())) or item["repo"] not in repos
                or item["check"] not in ids):
            raise ValueError("Identify the approved fragment, change, reason, risk and check")
    improvements = {t["check"] for t in transfers}
    guards = {t["defect_check"] for t in transfers} if rejected else set()
    if improvements & guards or improvements | guards != ids or len(ids) != len(checks):
        raise ValueError("Use separate, unique checks for improvements and known defects")


def propose(verdict, base, transfers, checks):
    status = verdict.get("status")
    excluded = verdict.get("excluded")
    votes = verdict.get("votes", {})
    if (status not in ("draw", "winner") or base not in ("claude", "codex")
            or excluded not in ([], ["claude"], ["codex"]) or base in excluded
            or status == "draw" and (excluded or verdict.get("winner") is not None)
            or status == "winner" and verdict.get("winner") != base
            or verdict.get("assessment", {}).get("status") not in ("passed", "rejected")
            or any(set(votes.get(role, {})) != {"judge1", "judge2"} for role in _ROLES)):
        raise ValueError("Select an eligible base after both judgments")
    candidates = verdict["snapshot"]["candidates"]
    heads = {role: {t["repo"]: t["head"] for t in trees} for role, trees in candidates.items()}
    if heads.keys() != _ROLES or heads["claude"].keys() != heads["codex"].keys():
        raise ValueError("Incomplete source revisions")
    _validate_transfers(transfers, checks, heads[base].keys(), excluded)
    proposal = dict(verdict_hash=_digest(verdict), heads=heads, base=base,
                    transfers=deepcopy(transfers), checks=deepcopy(checks))
    return dict(proposal, proposal_hash=_digest(proposal))


def _verify_sources(state):
    if (state["verdict"]["snapshot"] != state["snapshot"]
            or state["verdict"]["assessment"]["snapshot_digest"] != state["snapshot"]["digest"]
            or state.get("requirements_changed")):
        raise Conflict("Verdict no longer matches the run")
    acceptance.verify_snapshot(state["snapshot"])


def offer(store, id, revision, base, transfers, checks):
    state = store.load(id)
    if state["phase"] != "verdict":
        raise Conflict("A completed verdict is required")
    proposal = propose(state["verdict"], base, transfers, checks)
    _verify_sources(state)
    if {c["id"] for c in state["preview"]["checks"]} & {c["id"] for c in checks}:
        raise ValueError("Choose distinct IDs for the extra checks")
    store.update(id, revision, {"proposal": proposal})
    return proposal


def _current(state, revision, proposal_hash):
    proposal = state.get("proposal")
    if (type(revision) is not int or state["revision"] != revision or not proposal
            or proposal["proposal_hash"] != proposal_hash
            or proposal["verdict_hash"] != _digest(state["verdict"])):
        raise Conflict("Expected the current proposal and verdict")
    try:
        expected = propose(state["verdict"], proposal["base"], proposal["transfers"], proposal["checks"])
    except (ValueError, KeyError) as error:
        raise Conflict("Invalid proposal") from error
    if expected != proposal:
        raise Conflict("Proposal changed since review")
    return proposal


def _task_paths(folder):
    report_dir = folder / "teams" / "synthesis"
    path = folder / "private" / "synthesis.md"
    if report_dir.is_symlink() or report_dir.exists() and not report_dir.is_dir():
        raise ValueError("Unsafe synthesis directory")
    if path.is_symlink() or path.exists() and not path.is_file():
        raise ValueError("Unsafe synthesis task file")
    return report_dir, path


def _task_file(folder, state):
    proposal = state["proposal"]
    preview = state["preview"]
    report_dir, path = _task_paths(folder)
    report_dir.mkdir(mode=0o700, exist_ok=True)
    data = dict(
        spec_digest=proposal["proposal_hash"], superpowers=preview["superpowers"],
        worktrees={e["repo"]: {k: e[k] for k in ("path", "branch", "base", "issue")}
                   for e in state["synthesis_trees"]},
        transfers=proposal["transfers"], checks=proposal["checks"],
        spec=preview["spec"], criteria=preview["criteria"], report_dir=str(report_dir),
    )
    template = Path(__file__).parents[2] / "templates" / "synthesis.md"
    content = template.read_text(encoding="utf-8").rstrip() + "\n\n" + json.dumps(data, sort_keys=True) + "\n"
    if not path.exists():
        with TemporaryDirectory(dir=path.parent, prefix=".synthesis-") as directory:
            staged = Path(directory) / path.name
            with staged.open("x", encoding="utf-8") as file:
                file.write(content)
            try:
                path.hardlink_to(staged)
            except FileExistsError:
                pass
    if path.is_symlink() or not path.is_file() or path.read_text(encoding="utf-8") != content:
        raise Conflict("Synthesis task file changed")
    # An interruption after publication may leave one private staging link.
    links = path.stat().st_nlink
    if links != 1 and not (links == 2 and any(
            staged.resolve() == staged and staged.samefile(path)
            for staged in path.parent.glob(".synthesis-*/synthesis.md"))):
        raise Conflict("Unexpected link to synthesis task file")
    return path


def _dispatch(store, state, orca):
    id = state["id"]
    path = _task_file(store.path(id), state)
    if "task-create:synthesis" in state["operations"]:
        worker = state["roles"].get("synthesis", {})
        if worker.get("phase") != "registered":
            return {"status": "unknown"}
        task = worker["task_id"]
    else:
        task = orca.create_task(store, id, "synthesis", path, "Synthesis")
    current = store.load(id)
    if (current["phase"] != "synthesis_approved" or current["proposal"] != state["proposal"]
            or current["synthesis_trees"] != state["synthesis_trees"]):
        raise Conflict("Synthesis changed before dispatch")
    _verify_sources(current)
    for entry in current["synthesis_trees"]:
        trees.verify_tree(entry, entry["base"])
    agent = current["proposal"]["base"]
    assignment = dict(role="synthesis", task_id=task, agent=agent,
                      model=current["preview"]["models"][agent], effort=current["effort"][agent])
    receipts = orca.start_group(store, id, [assignment])
    return {"status": receipts["synthesis"]["phase"]}


def start_synthesis(store, id, revision, proposal_hash, choice, orca, git=trees.git):
    state = store.load(id)
    proposal = _current(state, revision, proposal_hash)
    if state["phase"] != "verdict" and not (
            choice == "approve" and state["phase"] == "synthesis_approved"
            and state.get("synthesis_approval") == proposal_hash):
        raise Conflict("A completed verdict or matching approval is required")
    if choice is None:
        return {"status": "awaiting_approval"}
    if choice in ("decline", "edit"):
        store.update(id, revision, {"proposal": None, "synthesis_choice": choice})
        return {"status": choice}
    if choice != "approve":
        raise ValueError("Explicit approval required")
    if "worker-start:synthesis:1" in state["operations"]:
        worker = state["roles"].get("synthesis", {})
        return {"status": worker["phase"] if worker.get("dispatch_id") else "unknown"}
    _verify_sources(state)
    pin = state["preview"]["superpowers"]
    verify_release(pin, pin["root"])
    _task_paths(store.path(id))
    if state["phase"] == "verdict":
        state = store.update(id, revision, {"phase": "synthesis_approved", "synthesis_choice": choice,
                                            "synthesis_approval": proposal_hash})
    selected = proposal["heads"][proposal["base"]]
    bases = {t["repo"]: selected[t["repo"]] for t in proposal["transfers"]}
    trees.prepare_synthesis(store, id, state["revision"], bases, git)
    return _dispatch(store, store.load(id), orca)


def _pin_result(folder, state, selected):
    worker = state["roles"].get("synthesis", {})
    if worker.get("phase") != "reported" or not worker.get("plan_digest") or not worker.get("report"):
        raise Conflict("Await plan approval and a successful worker report")
    path = Path(worker["report"])
    if (not path.is_relative_to(folder / "teams" / "synthesis") or path.resolve() != path
            or not path.is_file() or path.stat().st_nlink != 1):
        raise ValueError("Invalid synthesis report")
    report = json.loads(path.read_text(encoding="utf-8"))
    touched = {t["repo"]: t for t in state["synthesis_trees"]}
    if (not isinstance(report, dict) or not isinstance(report.get("repos"), dict)
            or report["repos"].keys() != touched.keys()):
        raise ValueError("Report only the assigned repositories")
    entries = []
    for source in selected:
        repo = source["repo"]
        if repo in touched:
            entries.append(touched[repo])
        else:
            head = source["head"]
            entries.append(dict(source, role="synthesis", base=head))
            report["repos"][repo] = dict(head=head, files=[], unchanged="Retained approved base")
    final = acceptance.pin(entries, {"synthesis": report}, spec_digest=state["synthesis_approval"],
                           originals=state["snapshot"]["originals"])
    changed = {repo for repo, item in report["repos"].items() if item["files"]}
    return final, changed


def _comparison(baseline, assessment, improvements, changed):
    if (baseline["infra"] or assessment.get("error") or any(
            row["required"] and row["status"] != "passed"
            and (row["id"] not in improvements or row["status"] != "failed")
            for row in assessment["results"])):
        return "incomplete"
    failed = {row["id"] for row in baseline["results"] if row["status"] == "failed"}
    if changed and assessment["status"] == "passed" and failed == improvements:
        return "improved"
    return "not_improved"


def finish_synthesis(store, id, revision, runner=subprocess.run):
    state = store.load(id)
    if state["phase"] != "synthesis_approved":
        raise Conflict("Synthesis approval required")
    proposal = _current(state, revision, state["synthesis_approval"])
    _verify_sources(state)
    selected = state["snapshot"]["candidates"][proposal["base"]]
    final, changed = _pin_result(store.path(id), state, selected)
    op = "finish-synthesis"
    payload = dict(proposal_hash=proposal["proposal_hash"], snapshot_digest=final["digest"])
    intent = state["operations"].get(op)
    if intent:
        if intent["status"] != "done" or intent["payload"] != payload:
            raise Conflict("Inspect the pending or mismatched synthesis checks")
        result = intent["receipt"]
    else:
        store.begin(id, revision, op, payload)
        base = dict(candidates={proposal["base"]: selected}, originals=final["originals"])
        base["digest"] = _digest(base)
        improvements = {t["check"] for t in proposal["transfers"]}
        checks = [c for c in proposal["checks"] if c["id"] in improvements]
        baseline = acceptance.assess_single(base, checks, runner)
        assessment = acceptance.assess_single(final, state["preview"]["checks"] + proposal["checks"], runner)
        _verify_sources(state)
        acceptance.verify_snapshot(final)
        result = dict(status=_comparison(baseline, assessment, improvements, changed),
                      heads={e["repo"]: e["head"] for e in final["candidates"]["synthesis"]},
                      snapshot=final, baseline=baseline, assessment=assessment)
        state = store.finish(id, op, result)
        if state["revision"] != revision + 2:
            raise Conflict("Reconcile changes during synthesis checks")
    store.update(id, state["revision"], {"phase": "completed", "synthesis_result": result})
    return result
