"""Route one coordinator action to an approved operation."""

import hashlib
import json
import os
import time
from pathlib import Path
from tempfile import NamedTemporaryFile

from . import acceptance, events, judging, recovery, request, synthesis, trees
from .orca import OrcaError
from .scoring import _number
from .store import Conflict, _digest
from .superpowers import resolve_release, verify_release
from .verdict import render


_LEADS = ("claude", "codex")


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("Duplicate JSON field")
    return result


def read_object(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)
        json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
    except (ValueError, RecursionError):
        raise ValueError("Expected valid UTF-8 JSON with unique keys") from None
    if not isinstance(data, dict):
        raise ValueError("Expected one JSON object")
    return data


def _benchmark(config):
    if config is None:
        return None
    if (not isinstance(config, dict) or config.keys() - {"weights", "directions", "noise", "protocol"}
            or not request._has_text(config.get("protocol"))
            or not isinstance(config.get("weights"), list) or not config["weights"]
            or not isinstance(config.get("directions"), list)
            or len(config["weights"]) != len(config["directions"])
            or not all(_number(w) > 0 for w in config["weights"])
            or not all(d in ("latency", "throughput") for d in config["directions"])):
        raise ValueError("Specify a benchmark protocol with positive weights and matching directions")
    noise = config.get("noise", 0.05)
    _number(noise)
    return dict(config, noise=noise)


def _draft(store, event, orca):
    installations = event["installations"]
    if (not isinstance(installations, list) or not installations
            or not all(isinstance(p, str) and Path(p).is_absolute() for p in installations)):
        raise ValueError("Provide absolute Superpowers skills directories")
    pin = resolve_release(None, installations)
    if event["action"] == "release":
        return dict(status="verified", superpowers=pin, next_action="brainstorm")
    if event.get("files_digest") != pin["files_digest"]:
        raise ValueError("Require the matching files_digest from release before brainstorming")
    models = event.get("models", {})
    new_run = event.get("new_run", False)
    if (not isinstance(models, dict) or models.keys() - set(_LEADS)
            or type(new_run) is not bool or not isinstance(event["argv"], list)):
        raise ValueError("Check model choices, new_run flag and argument list")
    try:
        parsed = request.parse_request(event["argv"])
    except ValueError:
        raise ValueError("Check Jira key and effort flags") from None
    if parsed["action"] != "start":
        raise ValueError("Only a new request can be previewed")
    try:
        catalog = orca.inspect(models)
    except OrcaError as error:
        if str(error).startswith("Unavailable "):
            raise ValueError(str(error)) from None
        raise
    ticket = event["ticket"]
    preview = request.preview(dict(parsed, models=models), ticket, event["repos"], catalog)
    if preview["blockers"]:
        return dict(status="needs_input", blockers=preview["blockers"], next_action="preview")
    for repo in preview["repos"]:
        files = repo.get("plan_files", [])
        if not isinstance(files, list) or any(
                not request._has_text(name) or Path(name).is_absolute() or str(Path(name)) != name
                or not Path(name).parts or {".git", ".."}.intersection(Path(name).parts)
                for name in files):
            raise ValueError("Provide repository-relative plan metadata filenames")
    preview.update(superpowers=pin, benchmark=_benchmark(ticket.get("benchmark")))
    state = store.draft(preview, new_run)
    if state["phase"] == "active":
        return dict(status="active", active_ids=state["active_ids"], next_action="status")
    return _approval(state, "approve")


def _approval(state, next_action):
    result = {k: state[k] for k in ("id", "revision", "digest", "preview")}
    return dict(result, status=state["phase"], effort=state.get("effort", state["preview"]["effort"]),
                next_action=next_action)


def _check_release(state):
    pin = state["preview"]["superpowers"]
    verify_release(pin, pin["root"])


def _prepare(store, id, state):
    _check_release(state)
    if state["phase"] == "approved":
        trees.prepare(store, id, state["revision"])
        state = store.load(id)
    if state["phase"] != "prepared" or state.get("baseline", {}).get("status") == "recorded":
        raise Conflict("Expected approval before preparation")
    op = f"baseline:{state['revision']}"
    if any(key.startswith("baseline:") and item["status"] == "pending"
           for key, item in state["operations"].items()):
        raise Conflict("Inspect the pending baseline before continuing")
    store.begin(id, state["revision"], op, {"digest": state["digest"]})
    result = acceptance.baseline(state["trees"], state["preview"]["checks"])
    state = store.finish(id, op, result)
    state = store.update(id, state["revision"], {"baseline": result})
    ready = result["status"] == "recorded"
    return dict(status="prepared" if ready else "incomplete", id=id, revision=state["revision"],
                results=result["results"], next_action="start" if ready else "inspect")


def _spec_digest(preview):
    return hashlib.sha256(preview["spec"].encode()).hexdigest()


def _brief(store, state, role):
    preview = state["preview"]
    scripts = Path(__file__).resolve().parents[1]
    template = scripts.parent / "templates/lead.md"
    directory = store.path(state["id"]) / "teams" / role
    keys = ("repo", "path", "branch", "base", "issue")
    metadata = {repo["name"]: repo.get("plan_files", []) for repo in preview["repos"]}
    assignment = {k: preview[k] for k in ("key", "spec", "criteria", "superpowers", "benchmark")}
    assignment.update(
        role=role, model=preview["models"][role], effort=state["effort"][role],
        spec_digest=_spec_digest(preview), duel_script=str(scripts / "duel.py"),
        report=str(directory / "result.json"),
        trees=[dict({k: row[k] for k in keys}, plan_files=metadata[row["repo"]])
               for row in state["trees"] if row["role"] == role],
        isolation=[check["isolation"] for check in preview["checks"]],
    )
    text = template.read_text(encoding="utf-8")
    content = text + "\n```json\n" + json.dumps(assignment, indent=2, ensure_ascii=False) + "\n```\n"
    path = directory / "lead.md"
    op = "brief:" + role
    if op in state["operations"]:
        if (state["operations"][op]["status"] != "done" or path.resolve() != path
                or path.read_text(encoding="utf-8") != content):
            raise Conflict("Check the registered lead brief")
    else:
        store.begin(state["id"], state["revision"], op, {"path": str(path), "digest": state["digest"]})
        directory.mkdir(mode=0o700)
        with path.open("x", encoding="utf-8") as file:
            file.write(content)
        store.finish(state["id"], op, {"sha256": hashlib.sha256(content.encode()).hexdigest()})
    return path


def _start(store, id, state, orca):
    if (state["phase"] not in ("prepared", "running")
            or state.get("baseline", {}).get("status") != "recorded"
            or any(name.startswith("worker-start:") for name in state["operations"])):
        raise Conflict("Require recorded baselines and no previous launches")
    if state["phase"] == "running" and (
            not state.get("run_id") or set(state.get("roles", {})) != set(_LEADS)):
        raise Conflict("Expected both registered leads")
    if state.get("run_id"):
        result = recovery.reconcile(store, id, orca, revision=state["revision"])
        if result["status"] != "confirmed":
            raise Conflict("Cannot confirm registration without a prior launch")
        state = store.load(id)
    _check_release(state)
    models = state["preview"]["models"]
    catalog = orca.inspect(models)
    if any(level not in catalog[role]["efforts"]
           for role in _LEADS for level in (state["effort"][role], "high")):
        raise ValueError("Lead or judge effort is unavailable")
    acceptance._verify(state["trees"], state["baseline"]["originals"])
    if not state.get("run_id"):
        orca.create_run(store, id)
    assignments = []
    for role in _LEADS:
        state = store.load(id)
        path = _brief(store, state, role)
        registered = state.get("roles", {}).get(role)
        if registered and registered["phase"] != "registered":
            raise Conflict("Inspect previous task before dispatch")
        title = f"Duel · {state['preview']['key']} · {role.title()} · Lead · {id[:8]}"
        task = registered["task_id"] if registered else orca.create_task(store, id, role, path, title)
        assignments.append(dict(role=role, agent=role, task_id=task, model=models[role],
                                effort=state["effort"][role]))
    store.update(id, store.load(id)["revision"], {"phase": "running", "timing": {"started": time.time()}})
    receipts = orca.start_group(store, id, assignments)
    result = recovery.status(store, id)
    ready = all(row["phase"] == "ready" for row in receipts.values())
    result.update(status="running" if ready else "unknown", next_action="event" if ready else "resume")
    return result


def _message(store, id, event, orca):
    if event["action"] == "event":
        result = events.receive(store, id, event, orca)
    else:
        decision = event["decision"]
        digest = event.get("plan_digest")
        body = event.get("body_file")
        if decision != "requirements_changed":
            path = Path(body)
            if not path.is_absolute() or path.resolve() != path or not path.is_file():
                raise ValueError("Provide the absolute path of a reply file")
            first = path.read_text(encoding="utf-8").splitlines()[:1]
            if decision == "approve":
                _check_release(store.load(id))
                if first != [f"approve {digest}"]:
                    raise ValueError("First line must be approve followed by the plan digest")
            elif first and first[0].strip().lower().startswith("approve "):
                raise ValueError("Only a reviewed plan may receive an approval")
        result = events.decide(store, id, event["message_id"], digest, decision, body, orca)
    state = store.load(id)
    status = result["status"]
    if status == "planning":
        result["plans"] = state["roles"][result["role"]]["plans"]
    next_action = {"planning": "decide", "clarification": "decide", "blocked": "inspect",
                   "deferred": "resume"}.get(status, "event")
    if status == "reported" and result["role"] in _LEADS:
        timing = state["timing"]
        timing[result["role"]] = {"reported": time.time()}
        state = store.update(id, state["revision"], {"timing": timing})
        if all(state["roles"][role]["phase"] == "reported" for role in _LEADS):
            next_action = "verify"
    elif status == "reported" and result["role"] in ("judge1", "judge2"):
        next_action = "seal"
    elif status == "reported" and result["role"] == "synthesis":
        next_action = "finish-synthesis"
    return dict(result, id=id, revision=state["revision"], next_action=next_action)


def _verify(store, id, state, event):
    if state["phase"] not in ("running", "incomplete") or state.get("requirements_changed"):
        raise Conflict("Expected an active implementation")
    reports = {}
    timing = state["timing"]
    for role in _LEADS:
        worker = state["roles"][role]
        path = store.path(id) / "teams" / role / "result.json"
        if (worker["phase"] != "reported" or worker.get("report") != str(path)
                or not path.is_file() or path.resolve() != path or path.stat().st_nlink != 1):
            raise ValueError(f"Check the {role} completion and assigned result.json")
        reports[role] = read_object(path)
        durations = reports[role].get("timing")
        if isinstance(durations, dict):
            for name in ("planning", "implementation", "review", "waiting"):
                seconds = durations.get(name)
                if type(seconds) in (float, int) and seconds >= 0:
                    timing.setdefault(role, {})[name] = seconds
    originals = state["baseline"]["originals"]
    snapshot = acceptance.pin(state["trees"], reports,
                              spec_digest=_spec_digest(state["preview"]), originals=originals)
    digest = snapshot["digest"]
    if "proofs" in event:
        if state.get("snapshot", {}).get("digest") != digest:
            raise Conflict("First verify the current snapshot before submitting proofs")
        result = acceptance.adjudicate(state["assessment"], event["proofs"])
    else:
        op = f"assess:{state['revision']}"
        if any(key.startswith("assess:") and item["status"] == "pending"
               for key, item in state["operations"].items()):
            raise Conflict("Inspect the pending assessment before continuing")
        store.begin(id, state["revision"], op, {"snapshot_digest": digest})
        result = acceptance.assess(snapshot, state["preview"]["checks"], originals=originals)
        state = store.finish(id, op, result)
    ready = result["competitive"] and result["status"] in ("passed", "rejected")
    phase = "verified" if ready else "incomplete"
    state = store.update(id, state["revision"], dict(phase=phase, snapshot=snapshot,
                                                     assessment=result, timing=timing))
    return dict(status=phase, id=id, revision=state["revision"], snapshot_digest=digest,
                results=result["results"], next_action="judge" if ready else "inspect")


def _receipt(state, result, next_action):
    return dict(result, id=state["id"], revision=state["revision"], next_action=next_action)


def _judge_action(state):
    sealed = {op["payload"]["role"] for name, op in state["operations"].items()
              if name.startswith("seal:") and op["receipt"] == {"status": "sealed"}}
    remaining = {"judge1", "judge2"} - sealed
    if not remaining:
        return "verdict"
    if any(state["roles"].get(role, {}).get("phase") == "reported" for role in remaining):
        return "seal"
    return "event"


def _publish(path, content):
    if not path.exists():
        with NamedTemporaryFile(dir=path.parent) as staged:
            staged.write(content)
            staged.flush()
            os.fsync(staged.fileno())
            try:
                os.link(staged.name, path)
            except FileExistsError:
                pass
    if path.is_symlink() or not path.is_file() or path.read_bytes() != content:
        raise Conflict("Check the existing verdict files")


def _publish_verdict(store, state):
    id = state["id"]
    folder = store.path(id)
    verdict = state["verdict"]
    summary = render(verdict)
    op = "verdict-files"
    payload = dict(verdict=_digest(verdict), summary=_digest(summary))
    if op not in state["operations"]:
        store.begin(id, state["revision"], op, payload)
    elif state["operations"][op]["payload"] != payload:
        raise Conflict("Verdict changed since publication")
    paths = dict(verdict=str(folder / "verdict.json"), summary=str(folder / "summary.md"))
    _publish(Path(paths["verdict"]), json.dumps(verdict, sort_keys=True, indent=2).encode())
    _publish(Path(paths["summary"]), summary.encode())
    fd = os.open(folder, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    state = store.finish(id, op, paths)
    options = _options(state)
    result = dict(status=verdict["status"], report=summary, artifacts=paths, options=options)
    return _receipt(state, result, options[0])


def _options(state):
    if state["phase"] != "verdict":
        return []
    if state["operations"].get("verdict-files", {}).get("status") != "done":
        return ["verdict"]
    if state.get("proposal"):
        return ["synthesize"]
    return ["finish"] if state["verdict"]["status"] == "neither" else ["finish", "propose"]


def _progress(state, result):
    if state["revision"] != result["revision"]:
        raise Conflict("State changed during status check")
    if "verdict" in state:
        result["verdict"] = state["verdict"]["status"]
        artifacts = state["operations"].get("verdict-files", {}).get("receipt")
        if artifacts:
            result["artifacts"] = artifacts
    if state.get("proposal"):
        result["proposal_hash"] = state["proposal"]["proposal_hash"]
    if "synthesis_result" in state:
        result["synthesis"] = state["synthesis_result"]["status"]
    if result["status"] in ("local", "confirmed"):
        options = _options(state)
        if options:
            result.update(options=options, next_action=options[0])
        elif state["phase"] == "synthesis_approved" and state["roles"].get("synthesis", {}).get("phase") == "reported":
            intent = state["operations"].get("finish-synthesis")
            if intent and intent["status"] == "pending":
                result["next_action"] = "inspect"
                if result["status"] == "confirmed":
                    result["status"] = "paused"
            else:
                result["next_action"] = "finish-synthesis"
    return result


def _judging(store, id, state, event, services):
    if state["phase"] == "verdict" and event["action"] == "verdict":
        if "decisions" in event and event["decisions"] != state["verdict"]["decisions"]:
            raise Conflict("The joint verdict is final")
        return _publish_verdict(store, state)
    result = judging.advance_judging(store, id, event, services)
    state = store.load(id)
    if result["status"] in ("winner", "draw", "neither"):
        return _publish_verdict(store, state)
    action = {"review": "judge", "judging": "event", "unknown": "resume",
              "anonymity_failed": "judge"}.get(result["status"], "inspect")
    if state["phase"] == "judging" and result["status"] in ("sealed", "incomplete"):
        action = _judge_action(state)
    return _receipt(state, result, action)


def _resume(store, id, revision, orca):
    result = recovery.reconcile(store, id, orca, revision=revision)
    state = store.load(id)
    draft = result["phase"] == "awaiting_approval"
    if result["status"] != "confirmed" and not draft:
        return _progress(state, result)
    try:
        _check_release(state)
        if draft:
            result.update(preview=state["preview"], digest=state["digest"])
        if result["phase"] in ("review", "judging"):
            judging.verify_review(state)
        decisions = events.pending_decisions(state, orca)
    except OrcaError:
        result.update(status="unknown", next_action="inspect")
        return _progress(state, result)
    except (ValueError, OSError):
        result.update(status="paused", next_action="inspect")
        return _progress(state, result)
    if decisions:
        result.update(next_action="decide", decisions=decisions)
    elif result["phase"] == "review":
        result.update(next_action="judge", **judging.review_details(state["manifest"]))
    elif result["phase"] == "judging":
        roles = state["roles"]
        missing = {role: path for role, path in state["judge_dirs"].items()
                   if role in roles and "report_dir" not in roles[role]}
        if missing:
            for role, path in missing.items():
                roles[role]["report_dir"] = path
            state = store.update(id, result["revision"], {"roles": roles})
            result["revision"] = state["revision"]
        if any(name.startswith("worker-start:judge") for name in state["operations"]):
            result["next_action"] = _judge_action(state)
        else:
            result.update(next_action="judge", reviewed=state["reviewed"])
    return _progress(state, result)


def _synthesis(store, id, state, event, orca):
    revision = state["revision"]
    if event["action"] == "propose":
        if "propose" not in _options(state):
            raise Conflict("Expected an eligible verdict without an outstanding proposal")
        proposal = synthesis.offer(store, id, revision, event["base"], event["transfers"], event["checks"])
        result = dict(status="proposed", **proposal)
        action = "synthesize"
    elif event["action"] == "synthesize":
        result = synthesis.start_synthesis(store, id, revision, event["proposal_hash"],
                                           event.get("choice"), orca)
        action = {"edit": "propose", "decline": "finish", "awaiting_approval": "synthesize",
                  "ready": "event", "reported": "finish-synthesis"}.get(result["status"], "resume")
    else:
        result = synthesis.finish_synthesis(store, id, revision)
        action = "status"
    return _receipt(store.load(id), result, action)


def advance(store, id, event, services):
    action = event["action"]
    orca = services["orca"]
    if action in ("release", "preview"):
        if id is not None:
            raise ValueError("Do not supply an existing run ID")
        return _draft(store, event, orca)
    state = store.load(id)
    if action == "status":
        return _progress(state, recovery.status(store, id))
    revision = event.get("revision")
    if type(revision) is not int or revision != state["revision"]:
        raise Conflict("Expected the current integer revision")
    if action == "decline":
        if state["phase"] != "awaiting_approval" or event["digest"] != state["digest"]:
            raise Conflict("Decline must match the current draft")
        state = store.update(id, revision, {"phase": "cancelled"})
        return _receipt(state, {"status": "cancelled"}, "status")
    if action == "finish":
        if "finish" not in _options(state):
            raise Conflict("Publish the verdict and settle any proposal before closing")
        state = store.update(id, revision, {"phase": "completed"})
        return _receipt(state, {"status": "completed"}, "status")
    if action == "approve":
        if state["phase"] != "awaiting_approval" or event["digest"] != state["digest"]:
            raise Conflict("Approval must match the current draft")
        _check_release(state)
        choice = event["choice"]
        levels = dict.fromkeys(_LEADS, choice) if isinstance(choice, str) else choice
        catalog = orca.inspect(state["preview"]["models"])
        if any(levels[role] not in catalog[role]["efforts"] or levels[role] not in request._EFFORTS
               for role in _LEADS):
            raise ValueError("Select available effort levels for both leads")
        return _approval(store.approve(id, revision, event["digest"], choice), "prepare")
    if action == "resume":
        return _resume(store, id, revision, orca)
    if action == "cancel":
        return recovery.cancel(store, id, revision, event["role"], event["dispatch_id"], orca)
    if action == "prepare":
        return _prepare(store, id, state)
    if action == "start":
        return _start(store, id, state, orca)
    if action in ("event", "decide"):
        return _message(store, id, event, orca)
    if action == "verify":
        return _verify(store, id, state, event)
    if action in ("judge", "seal", "verdict"):
        return _judging(store, id, state, event, services)
    if action in ("propose", "synthesize", "finish-synthesis"):
        return _synthesis(store, id, state, event, orca)
    raise ValueError("Unknown action")
