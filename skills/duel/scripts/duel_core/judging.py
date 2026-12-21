"""Coordinate packet inspection, independent judges and joint release."""

import hashlib
import json
from pathlib import Path
from secrets import token_hex

from .acceptance import verify_snapshot
from .packets import build_packets, verify_packets
from .scoring import load_sealed_votes, performance, seal_vote
from .store import _digest
from .verdict import _acceptance, render, verdict


_TEMPLATES = Path(__file__).resolve().parents[2] / "templates"
_JUDGES = (("judge1", "one", "claude"), ("judge2", "two", "codex"))


def _evidence(state, measurements):
    benchmark = state["preview"].get("benchmark")
    if benchmark:
        if (not isinstance(measurements, list) or not all(isinstance(m, dict) for m in measurements)
                or [m.get("direction") for m in measurements] != benchmark["directions"]):
            raise ValueError("Provide paired medians for the approved workloads")
        points = performance(measurements, benchmark["weights"], benchmark.get("noise", 0.05))
    elif measurements is not None:
        raise ValueError("No approved benchmark")
    evidence = {}
    for side, role in (("A", "claude"), ("B", "codex")):
        checks = []
        for row in state["assessment"]["results"]:
            if side in row["combination"].values():
                parts = {repo: "this" if value == side else "other"
                         for repo, value in row["combination"].items()}
                checks.append(dict(check=row["id"], status=row["status"], sources=parts))
        evidence[role] = dict(checks=checks)
        if benchmark:
            evidence[role].update(benchmark=benchmark, medians=[m[side] for m in measurements],
                                  performance=points[side])
    return evidence


def _invalidate(store, state, *, rebuild=False):
    status = "anonymity_failed" if rebuild else "incomplete"
    store.update(state["id"], state["revision"], {"phase": status})
    if rebuild:
        return dict(status=status, snapshot_digest=state["snapshot"]["digest"])
    return {"status": status}


def _prepare(store, state, event):
    id, preview, snapshot = state["id"], state["preview"], state["snapshot"]
    consent = event.get("open_consent")
    if "open_consent" in event and (state["phase"] != "anonymity_failed" or consent != snapshot["digest"]):
        raise ValueError("Open review requires separate consent after failed anonymity")
    contract = event.get("contract", "\n".join([preview["spec"], *preview["criteria"]]))
    evidence = _evidence(state, event.get("measurements"))
    folder = store.path(id) / "judges" / token_hex(16)
    op = "packets:" + folder.name
    store.begin(id, state["revision"], op, dict(path=str(folder), snapshot_digest=snapshot["digest"]))
    rubric = (_TEMPLATES / "rubric.md").read_text(encoding="utf-8")
    try:
        manifest = build_packets(snapshot, contract, evidence, folder, rubric=rubric,
                                 open_consent=consent)
    except ValueError:
        state = store.finish(id, op, {"status": "blocked"})
        return _invalidate(store, state, rebuild=True)
    digest = _digest(manifest)
    state = store.finish(id, op, dict(digest=digest))
    store.update(id, state["revision"], dict(phase="review", manifest=manifest,
                                             measurements=event.get("measurements")))
    return dict(status="review", **review_details(manifest))


def review_details(manifest):
    return dict(digest=_digest(manifest), snapshot_digest=manifest["snapshot_digest"],
                packets=[p["path"] for p in manifest["panels"].values()])


def verify_review(state):
    verify_snapshot(state["snapshot"])
    _acceptance(state["snapshot"], state["assessment"])
    if state["phase"] in ("review", "judging"):
        manifest = state["manifest"]
        if manifest["snapshot_digest"] != state["snapshot"]["digest"]:
            raise ValueError("Review does not match the candidate snapshot")
        verify_packets(manifest)


def _expectations(state):
    panels = state["manifest"]["panels"]
    for role, name, _ in _JUDGES:
        panel = panels[name]
        fixed = None
        if state["measurements"]:
            data = json.loads((Path(panel["path"]) / "evidence.txt").read_text(encoding="utf-8"))
            fixed = {label: row["performance"] for label, row in data.items()}
        yield dict(judge=role, packet_digest=panel["digest"], performance=fixed)


def _inspected(store, state):
    id, manifest = state["id"], state["manifest"]
    outputs = {role: str(store.path(id) / "judges" / token_hex(16) / "out")
               for role, _, _ in _JUDGES}
    seals = dict(panel=str(store.path(id) / "private" / token_hex(16)), anonymous=True,
                 expectations=list(_expectations(state)))
    if "open_consent" in manifest:
        seals.update(anonymous=False, open_consent=manifest["open_consent"])
    return store.update(id, state["revision"], dict(phase="judging", judge_dirs=outputs,
                                                     seals=seals, reviewed=_digest(manifest)))


def _dispatch(store, state, orca):
    if any(op.startswith("worker-start:judge") for op in state["operations"]):
        raise ValueError("Check existing judge dispatches before continuing")
    if state["phase"] == "review":
        state = _inspected(store, state)
    id, outputs = state["id"], state["judge_dirs"]
    template = (_TEMPLATES / "judge.md").read_text(encoding="utf-8")
    assignments = []
    for role, panel, agent in _JUDGES:
        out = Path(outputs[role])
        brief = out.parent / "review.md"
        data = dict(packet=state["manifest"]["panels"][panel]["path"], report=str(out / "scores.json"))
        text = template + "\n```json\n" + json.dumps(data) + "\n```\n"
        if out.resolve() != out or brief.resolve() != brief:
            raise ValueError("Unsafe judge assignment")
        out.parent.mkdir(mode=0o700, exist_ok=True)
        out.mkdir(mode=0o700, exist_ok=True)
        if f"task-create:{role}" in state["operations"]:
            worker = state["roles"].get(role, {})
            if worker.get("phase") != "registered" or brief.read_text(encoding="utf-8") != text:
                raise ValueError("Reconcile pending judge registration")
            task = worker["task_id"]
        else:
            if not brief.exists():
                with brief.open("x", encoding="utf-8") as stream:
                    stream.write(text)
            elif brief.read_text(encoding="utf-8") != text:
                raise ValueError("Judge assignment changed")
            task = orca.create_task(store, id, role, brief, "Review " + role)
        assignments.append(dict(role=role, task_id=task, agent=agent, effort="high",
                                model=state["preview"]["models"][agent]))
    pair = orca.start_group(store, id, assignments)
    state = store.load(id)
    for role, path in outputs.items():
        state["roles"][role]["report_dir"] = path
    store.update(id, state["revision"], {"roles": state["roles"]})
    ready = all(worker["phase"] == "ready" for worker in pair.values())
    return {"status": "judging" if ready else "unknown"}


def _seal(store, state, role):
    id, seals = state["id"], state["seals"]
    expected = next((e for e in seals["expectations"] if e["judge"] == role), None)
    if not expected:
        raise ValueError("Expected an assigned judge")
    worker = state["roles"][role]
    report = Path(state["judge_dirs"][role]) / "scores.json"
    if (worker["phase"] != "reported" or worker.get("report") != str(report)
            or report.parent.parent.parent != store.path(id) / "judges"
            or report.resolve() != report or not report.is_file() or report.stat().st_nlink != 1):
        raise ValueError("Expected a verified judge completion with scores.json")
    data = report.read_bytes()
    payload = dict(role=role, report=str(report), sha256=hashlib.sha256(data).hexdigest(),
                   panel=seals["panel"], expected=_digest(expected))
    prefix = f"seal:{role}:"
    if any(name.startswith(prefix) and op["receipt"] == {"status": "sealed"}
           for name, op in state["operations"].items()):
        raise ValueError("Judge already submitted a vote")
    pending = next((name for name, item in state["operations"].items()
                    if name.startswith(prefix) and item["status"] == "pending"), None)
    if pending:
        if state["operations"][pending]["payload"] != payload:
            raise ValueError("Submission changed since sealing began")
        op = pending
    else:
        path = Path(seals["panel"]) / (role + ".seal")
        if path.exists() or path.is_symlink():
            raise ValueError("Invalid or duplicate judge submission")
        op = prefix + str(state["revision"])
        store.begin(id, state["revision"], op, payload)
    try:
        # A concurrent retry can publish as soon as the intent is recorded.
        receipt = seal_vote(seals["panel"], data, expected, resume=True)
    except ValueError:
        store.finish(id, op, {"status": "invalid"})
        raise ValueError("Invalid or duplicate judge submission") from None
    store.finish(id, op, receipt)
    return receipt


def _release(store, state, decisions):
    seals = state["seals"]
    expected = {e["judge"]: _digest(e) for e in seals["expectations"]}
    digests = {}
    for name, op in state["operations"].items():
        if not name.startswith("seal:") or op["receipt"] != {"status": "sealed"}:
            continue
        payload = op["payload"]
        role = payload["role"]
        if (role in digests or not name.startswith(f"seal:{role}:") or op["status"] != "done"
                or payload["panel"] != seals["panel"] or payload["expected"] != expected.get(role)
                or payload["report"] != state["roles"][role]["report"]):
            return {"status": "incomplete"}
        digests[role] = payload["sha256"]
    if digests.keys() != {"judge1", "judge2"}:
        return {"status": "incomplete"}
    reports = {role: worker["report"] for role, worker in state["roles"].items() if "report" in worker}
    findings = dict(assessment=state["assessment"], decisions=decisions, reports=reports,
                    timing=state.get("timing"))
    result = verdict(state["snapshot"], dict(seals, digests=digests), state["manifest"], findings)
    if result["status"] == "incomplete":
        try:
            votes = load_sealed_votes(seals["panel"], seals["expectations"], digests=digests)
        except (ValueError, OSError):
            return result
        blockers = [dict(judge=judge, label=label, blocker=claim,
                         snapshot_digest=state["snapshot"]["digest"])
                    for judge, rows in votes.items() for label, row in rows.items()
                    for claim in row["blockers"]]
        if blockers:
            result["blockers"] = blockers
        return result
    store.update(state["id"], state["revision"], dict(phase="verdict", verdict=result))
    return dict(status=result["status"], report=render(result))


def advance_judging(store, id, event, services):
    state = store.load(id)
    if type(event.get("revision")) is not int or event["revision"] != state["revision"]:
        raise ValueError("Check the run revision")
    phase, action = state["phase"], event["action"]
    if phase not in ("verified", "anonymity_failed", "review", "judging") or state.get("requirements_changed"):
        raise ValueError("Expected verified candidates")
    try:
        verify_review(state)
    except (ValueError, OSError):
        return _invalidate(store, state)
    if action == "judge":
        if phase in ("review", "judging") and event.get("exposed") is True:
            return _invalidate(store, state, rebuild=phase == "review")
        if phase in ("verified", "anonymity_failed") and "reviewed" not in event:
            return _prepare(store, state, event)
        if phase in ("review", "judging") and event.get("reviewed") == _digest(state["manifest"]):
            return _dispatch(store, state, services["orca"])
        raise ValueError("Verify both packets before dispatch")
    if phase == "judging" and action == "seal":
        return _seal(store, state, event.get("role"))
    if phase == "judging" and action == "verdict":
        return _release(store, state, event.get("decisions", []))
    raise ValueError("Unexpected action for this stage")
