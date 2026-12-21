"""Bind coordinator decisions to verified Orca messages and local plan files."""

import hashlib
import json
from pathlib import Path

from .orca import OrcaError, _valid
from .store import _digest
from .trees import git, verify_tree


_LEADS = ("claude", "codex", "synthesis")
_ACTIVE = ("ready", "planning", "changes_requested", "implementing")
_IDS = ("run_id", "task_id", "dispatch_id", "message_id", "role", "type")
_INBOX_LIMIT = 100


def _object(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return {}
    return value if isinstance(value, dict) else {}


def _match(state, event, mail):
    run = state["run_id"]
    kind = event["type"]
    matches = []
    for row in mail:
        if (not isinstance(row, dict) or row.get("type") != kind or row.get("run_id") != run
                or row.get("to_handle") != "run:" + run):
            continue
        payload = _object(row.get("payload"))
        task, dispatch = payload.get("taskId"), payload.get("dispatchId")
        if not _valid(task) or not _valid(dispatch):
            continue
        mid, sender = row.get("id"), row.get("from_handle")
        if kind == "question":
            if sender != "dispatch:" + dispatch or row.get("thread_id") != mid:
                continue
            text = payload.get("question")
            if not isinstance(text, str) or not text.strip():
                continue
            question = _object(text)
            data = dict(question=text, plans=question.get("plans"), files_digest=question.get("files_digest"),
                        clarification="plans" not in question and "files_digest" not in question,
                        question_digest=_digest(text))
        else:
            data = dict(outcome=payload.get("outcome"), report=payload.get("reportPath"))
            if mid is None:
                mid = "completion-" + _digest([run, task, dispatch, data["outcome"]])
        if not _valid(mid):
            continue
        for role, worker in state["roles"].items():
            if worker.get("task_id") != task or worker.get("dispatch_id") != dispatch:
                continue
            record = dict(role=role, run_id=run, type=kind, task_id=task,
                          dispatch_id=dispatch, message_id=mid, from_handle=sender, **data)
            if all(event.get(k) is None or event[k] == v for k, v in record.items()):
                matches.append(record)
    if len(matches) == 1:
        return matches[0]


def _lookup(state, event, orca):
    if not event.get("message_id") and not event.get("task_id"):
        return None
    run = state["run_id"]
    if event.get("run_id") not in (None, run) or not any(
        event.get("role") in (None, role)
        and event.get("task_id") in (None, worker.get("task_id"))
        and event.get("dispatch_id") in (None, worker.get("dispatch_id"))
        for role, worker in state["roles"].items()
    ):
        return None
    mail = orca.call(["inbox", "--run", run, "--limit", str(_INBOX_LIMIT)], full=True).get("messages")
    if not isinstance(mail, list):
        raise OrcaError("Missing mailbox records")
    if len(mail) >= _INBOX_LIMIT:
        message = event.get("message_id")
        if not message or not any(isinstance(row, dict) and row.get("id") == message for row in mail):
            raise OrcaError("Incomplete mailbox requires a visible message ID")
    record = _match(state, event, mail)
    if not record or any(
        isinstance(row, dict) and row.get("run_id") == run
        and row.get("thread_id") == record["message_id"] and row.get("from_handle") == "run:" + run
        for row in mail
    ):
        return None
    result = orca.call(["worker-show", "--dispatch", record["dispatch_id"]], full=True)
    dispatch = result.get("dispatch")
    if (not isinstance(dispatch, dict) or dispatch.get("id") != record["dispatch_id"]
            or dispatch.get("taskId") != record["task_id"] or dispatch.get("runId") != run):
        return None
    if record["type"] == "question":
        if dispatch.get("status") not in ("running", "dispatched"):
            return None
    else:
        expected = {"succeeded": "completed", "failed": "failed"}
        outcome = record["outcome"]
        if (not isinstance(outcome, str) or outcome not in expected
                or dispatch.get("status") != expected[outcome] or not record["from_handle"]
                or dispatch.get("assigneeHandle") != record["from_handle"]):
            return None
    return record


def _plan_digest(state, role, plans):
    key = "synthesis_trees" if role == "synthesis" else "trees"
    trees = {t["repo"]: t for t in state[key] if t["role"] == role}
    if not trees or not isinstance(plans, dict) or plans.keys() != trees.keys():
        raise ValueError("Provide one plan per assigned repository")
    parts = {}
    metadata = {r["name"]: r.get("plan_files", []) for r in state["preview"]["repos"]}
    for repo, tree in trees.items():
        verify_tree(tree, tree["base"], clean=False)
        root = Path(tree["path"])
        value = plans[repo]
        if not isinstance(value, str):
            raise ValueError("Invalid plan path")
        path = Path(value)
        if (not path.is_relative_to(root / "docs/superpowers/plans") or path.suffix != ".md"
                or str(path) != value or ".." in path.parts):
            raise ValueError("Expected a plan inside the assigned worktree")
        status = git(root, "status", "--porcelain", "-z", "--ignored", "--untracked-files=all",
                     "--ignore-submodules=none", "--no-renames")
        changed = {row[3:] for row in status.split("\0") if row}
        extra = changed - {str(path.relative_to(root))}
        if not extra.issubset(metadata[repo]):
            raise ValueError("Unexpected change before approval")
        parts[repo] = {}
        for file in [path, *(root / name for name in extra)]:
            if not file.is_file() or file.resolve() != file:
                raise ValueError("Invalid plan document")
            parts[repo][str(file)] = hashlib.sha256(file.read_bytes()).hexdigest()
    return _digest([role, parts])


def _completion(folder, role, worker, record):
    outcome = record["outcome"]
    expected = "implementing" if role in _LEADS else "ready"
    if outcome == "succeeded" and worker["phase"] != expected:
        return False
    if record["report"] is not None:
        if not isinstance(record["report"], str):
            raise ValueError("Invalid report path")
        path = Path(record["report"])
        root = folder / "teams" / role
        if role in ("judge1", "judge2"):
            root = Path(worker.get("report_dir", ""))
            if root.parent.parent != folder / "judges" or root.name != "out":
                raise ValueError("Missing judge output directory")
        if not path.is_relative_to(root) or not path.is_file() or path.resolve() != path:
            raise ValueError("Expected a report in the assigned directory")
        worker["report"] = str(path)
    worker.update(outcome=outcome, phase="reported" if outcome == "succeeded" else "blocked")
    return True


def receive(store, id, event, orca):
    state = store.load(id)
    ignored = {"status": "ignored"}
    events = state.get("events", {})
    if (not isinstance(event, dict) or event.get("type") not in ("question", "worker_done")
            or state.get("requirements_changed") or state["phase"] in ("completed", "cancelled")
            or not state.get("run_id") or not state.get("roles")
            or any(event.get(k) is not None and not _valid(event[k]) for k in _IDS)
            or event.get("message_id") in events):
        return ignored
    try:
        record = _lookup(state, event, orca)
    except OrcaError:
        return {"status": "deferred"}
    if not record:
        return ignored if all(event.get(k) for k in _IDS[:4]) else {"status": "deferred"}
    message, role = record["message_id"], record["role"]
    worker = state["roles"][role]
    if (message in events or role not in (*_LEADS, "judge1", "judge2")
            or worker["phase"] not in _ACTIVE):
        return ignored
    response = dict(role=role, message_id=message)
    events[message] = {k: record[k] for k in _IDS}
    if record["type"] == "question":
        events[message]["question_digest"] = record["question_digest"]
    if record["type"] == "worker_done":
        if not _completion(store.path(id), role, worker, record):
            return ignored
    elif record["clarification"]:
        store.update(id, state["revision"], {"events": events})
        return dict(status="clarification", **response)
    else:
        if role not in _LEADS or worker["phase"] not in ("ready", "changes_requested"):
            return ignored
        pin = state["preview"]["superpowers"]
        if not record["files_digest"] or record["files_digest"] != pin["files_digest"]:
            raise ValueError("Worker must confirm the approved Superpowers version")
        digest = _plan_digest(state, role, record["plans"])
        worker.update(phase="planning", plans=record["plans"], message_id=message, plan_digest=digest)
        response["plan_digest"] = digest
    store.update(id, state["revision"], {"roles": state["roles"], "events": events})
    return dict(status=worker["phase"], **response)


def pending_decisions(state, orca):
    decisions = []
    for mid, event in state.get("events", {}).items():
        if event["type"] != "question" or "reply:" + mid in state["operations"]:
            continue
        role = event["role"]
        worker = state["roles"][role]
        if worker["phase"] not in _ACTIVE:
            continue
        current = _lookup(state, event, orca)
        if not current or current["message_id"] != mid:
            raise OrcaError("Cannot confirm unanswered question")
        item = {key: current[key] for key in _IDS}
        if current["clarification"]:
            item["status"] = "clarification"
            if role in _LEADS:
                item["question"] = current["question"]
        else:
            if (worker["phase"] != "planning" or worker.get("message_id") != mid
                    or current["plans"] != worker["plans"]
                    or current["files_digest"] != state["preview"]["superpowers"]["files_digest"]
                    or _plan_digest(state, role, current["plans"]) != worker["plan_digest"]):
                raise ValueError("Check the original plan and pin")
            item.update(status="planning", plans=worker["plans"], plan_digest=worker["plan_digest"])
        decisions.append(item)
    return decisions


def decide(store, id, message_id, plan_digest, decision, body_file, orca):
    state = store.load(id)
    ignored = {"status": "ignored"}
    op = "reply:" + message_id
    event = state.get("events", {}).get(message_id)
    if (not event or op in state["operations"] or state.get("requirements_changed")
            or state["phase"] in ("completed", "cancelled")):
        return ignored
    role = event["role"]
    worker = state["roles"][role]
    if event["type"] != "question" or worker["phase"] not in _ACTIVE:
        return ignored
    try:
        current = _lookup(state, event, orca)
    except OrcaError:
        return {"status": "deferred"}
    if not current:
        return ignored
    if not current["clarification"] and (
        worker["phase"] != "planning" or worker.get("message_id") != message_id
        or current["plans"] != worker["plans"]
        or current["files_digest"] != state["preview"]["superpowers"]["files_digest"]
    ):
        return ignored
    if decision == "requirements_changed":
        for item in state["roles"].values():
            item["phase"] = "blocked"
        store.update(id, state["revision"], {"requirements_changed": True, "roles": state["roles"]})
        return {"status": "blocked"}
    if current["clarification"]:
        if decision != "clarify" or plan_digest is not None:
            raise ValueError("Answer a clarification without plan approval")
    elif decision not in ("approve", "revise"):
        raise ValueError("Invalid plan decision")
    elif (plan_digest != worker["plan_digest"]
          or plan_digest != _plan_digest(state, role, worker["plans"])):
        raise ValueError("Plan changed since review")
    body = Path(body_file).read_bytes()
    if not body.decode().strip():
        raise ValueError("Empty response")
    payload = dict(event, plan_digest=plan_digest, decision=decision,
                   body_digest=hashlib.sha256(body).hexdigest())
    store.begin(id, state["revision"], op, payload)
    try:
        receipt = orca.reply(state["run_id"], message_id, body_file)
    except OrcaError as error:
        store.finish(id, op, error.receipt)
        raise
    state = store.finish(id, op, receipt)
    if worker != state["roles"][role] or state["phase"] in ("completed", "cancelled"):
        return ignored
    if decision == "clarify":
        return {"status": "clarified", "role": role}
    phase = "implementing" if decision == "approve" else "changes_requested"
    state["roles"][role]["phase"] = phase
    store.update(id, state["revision"], {"roles": state["roles"]})
    return {"status": phase, "role": role}
