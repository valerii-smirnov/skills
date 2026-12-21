"""Reconcile local intentions against Run-scoped Orca observations."""

import hashlib
import json

from .orca import OrcaError, _records, _valid
from .store import Conflict, _digest
from .trees import git, verify_tree


def _require(condition):
    if not condition:
        raise ValueError("Unconfirmed Orca observation")


def _workers(orca, run):
    args = ["worker-list", "--run", run]
    workers = []
    cursors = set()
    cursor = []
    while True:
        result = orca.call(args + cursor, full=True)
        for row in _records(result, "workers"):
            _require(row["runId"] == run and _valid(row["dispatchId"]) and _valid(row.get("taskId")))
            workers.append(row)
        page = result["page"]
        if page["hasMore"] is False:
            _require(page.get("nextCursor") is None)
            return workers
        token = page["nextCursor"]
        _require(page["hasMore"] is True and isinstance(token, str) and token and token not in cursors)
        cursors.add(token)
        cursor = ["--cursor", token]


def _observe(orca, run, evidence):
    current = orca.call(["run-current"])["runId"]
    owner = orca.call(["run-show", "--id", run], full=True)["run"]
    _require(owner["id"] == run)
    evidence["bound"] = current == run and not owner.get("legacy")
    tasks = orca.call(["task-list", "--run", run], full=True)
    _require(tasks["runId"] == run)
    task_ids = set()
    for task in _records(tasks, "tasks"):
        _require(task["run_id"] == run and task["id"] not in task_ids)
        task_ids.add(task["id"])
    workers = _workers(orca, run)
    messages = orca.call(["inbox", "--run", run, "--limit", "100"], full=True)
    return task_ids, workers, _records(messages, "messages")


def _request(orca, op, evidence):
    request = (op["receipt"] or {}).get("request_id") or op["payload"].get("request_id")
    if request:
        _require(_valid(request))
        info = orca.call(["request-show", "--request", request], full=True)
        _require(info["requestId"] == request and info["state"] in ("pending", "absent", "completed"))
        evidence["requests"][request] = info["state"]
        return info


def _replay(name, op, info):
    if not info or info["state"] != "completed":
        return False
    receipt = op["receipt"] or {}
    if name == "run-create":
        method, identifier = "orchestration.runCreate", "run_id"
    elif name.startswith("task-create:"):
        method, identifier = "orchestration.taskCreate", "task_id"
    else:
        return False
    return not receipt.get(identifier) and info.get("method", method) == method


def _stopped(orca, target):
    try:
        dispatch = target["dispatch_id"]
        details = orca.call(["worker-show", "--dispatch", dispatch], full=True)
        record = details["dispatch"]
        return (record["id"] == dispatch and record["taskId"] == target["task_id"]
                and record["runId"] == target["run_id"] and record["status"] == "stopped")
    except (ValueError, KeyError, TypeError):
        return False


def _worker(orca, run, workers, assignment, expected):
    task = assignment["task_id"]
    row, = [w for w in workers if w["taskId"] == task]
    dispatch = row["dispatchId"]
    _require(assignment["run_id"] == run and dispatch == (expected or dispatch))
    details = orca.call(["worker-show", "--dispatch", dispatch], full=True)
    record = details["dispatch"]
    _require((record["id"], record["taskId"], record["runId"]) == (dispatch, task, run))
    _require(record["status"] == row["dispatchStatus"])
    fields = ("agent", "model", "effort")
    options = details["worker"]["startOptions"]["launch"]["effective"]
    _require(all(_valid(options[k]) for k in fields))
    effective = {k: options[k] for k in fields}
    live = row["projection"]["liveness"]["verdict"]
    _require(live in ("live", "exited", "unverifiable"))
    phase = "unknown"
    if any(assignment[k] != effective[k] for k in fields):
        phase = "paused"
    elif live == "live" and row["workerState"] == "ready" and row["dispatchStatus"] == "dispatched":
        phase = "ready"
    elif row["workerState"] == "succeeded" and row["dispatchStatus"] == "completed":
        phase = "ready"
    receipt = {**assignment, "dispatch_id": dispatch, "effective": effective, "phase": phase}
    return receipt, live, row["dispatchStatus"]


def _answer(messages, payload):
    run, dispatch, mid = payload["run_id"], payload["dispatch_id"], payload["message_id"]
    thread = [m for m in messages if m["run_id"] == run and m["thread_id"] == mid]
    question, = [m for m in thread if m["id"] == mid]
    answer, = [m for m in thread if m["id"] != mid]
    _require(question["type"] == "question" and question["from_handle"] == "dispatch:" + dispatch
             and question["to_handle"] == "run:" + run)
    data = question["payload"]
    if isinstance(data, str):
        data = json.loads(data)
    _require(data["taskId"] == payload["task_id"] and data["dispatchId"] == dispatch)
    if "question_digest" in payload:
        _require(payload["question_digest"] == _digest(data["question"]))
    _require(answer["type"] == "status" and _valid(answer["id"])
             and answer["from_handle"] == "run:" + run
             and answer["to_handle"] == "dispatch:" + dispatch
             and isinstance(answer["body"], str)
             and hashlib.sha256(answer["body"].encode()).hexdigest() == payload["body_digest"])
    return answer["id"]


def _reply(state, roles, op, messages):
    payload = op["payload"]
    worker = roles[payload["role"]]
    mid = payload["message_id"]
    event = state["events"][mid]
    _require(all(payload[k] == event[k] for k in ("run_id", "task_id", "dispatch_id", "role", "message_id")))
    _require(payload["run_id"] == state["run_id"] and worker["task_id"] == payload["task_id"]
             and worker["dispatch_id"] == payload["dispatch_id"]
             and event.get("question_digest") == payload.get("question_digest"))
    answer = ((op["receipt"] or {}).get("message_id")
              or state.get("recovered_replies", {}).get(mid)
              or _answer(messages, payload))
    _require(_valid(answer))
    if payload["decision"] == "clarify":
        _require(payload["plan_digest"] is None and _valid(payload["question_digest"]))
        return answer, worker
    _require(worker["plan_digest"] == payload["plan_digest"])
    phase = {"approve": "implementing", "revise": "changes_requested"}[payload["decision"]]
    return answer, dict(worker, phase=phase, reply_id=answer)


def _summary(state):
    roles = {role: {k: item.get(k) for k in ("task_id", "dispatch_id", "phase")}
             for role, item in state.get("roles", {}).items()}
    dispatches = [item["dispatch_id"] for item in roles.values() if item["dispatch_id"]]
    return {"id": state["id"], "revision": state["revision"], "phase": state["phase"],
            "run_id": state.get("run_id"), "roles": roles,
            "dispatch_id": dispatches[0] if len(dispatches) == 1 else None}


def status(store, id):
    state = store.load(id)
    pending = [name for name, op in state["operations"].items() if op["status"] == "pending"]
    return {**_summary(state), "status": "local", "pending": pending, "next_action": "resume"}


def _verify_trees(state, roles, git):
    pinned = state.get("snapshot", {}).get("candidates", {})
    heads = {}
    for entry in [*state.get("trees", []), *state.get("synthesis_trees", [])]:
        role, repo = entry["role"], entry["repo"]
        worker = roles.get(role, {})
        if role in pinned:
            head, = [e["head"] for e in pinned[role] if e["repo"] == repo]
        elif worker.get("phase") in ("implementing", "reported", "blocked", "stopped"):
            head = git(entry["root"], "rev-parse", "--verify", "refs/heads/" + entry["branch"])
        else:
            head = entry["head"]
        verify_tree(entry, head, git, clean=False)
        heads.setdefault(role, {})[repo] = head
    return heads


def _registered(state, run, tasks):
    roles = state.get("roles", {}).copy()
    for name, op in state["operations"].items():
        if not name.startswith("task-create:"):
            continue
        role = op["payload"]["role"]
        _require(op["payload"]["run_id"] == run)
        receipt = op["receipt"]
        _require(receipt and receipt.get("phase") == "registered")
        _require(roles.setdefault(role, receipt)["task_id"] == receipt["task_id"])
    assigned = {role["task_id"] for role in roles.values()}
    _require(len(assigned) == len(roles) and assigned <= tasks)
    return roles


def _save(store, state, patch, receipts):
    id = state["id"]
    revision = state["revision"]
    if store.load(id)["revision"] != revision:
        raise Conflict("State changed during recovery")
    for name, receipt in receipts.items():
        state = store.finish(id, name, receipt)
        revision += 1
        if state["revision"] != revision:
            raise Conflict("State changed during recovery")
    return store.update(id, revision, patch) if patch else state


def _start(orca, run, workers, current, op, evidence):
    assignment = op["payload"]
    known = op["receipt"] or {}
    _request(orca, op, evidence)
    _require(assignment["task_id"] == current["task_id"])
    _require(all(known.get(k, assignment[k]) == assignment[k] for k in ("run_id", "task_id", "role")))
    expected = known.get("dispatch_id") or current.get("dispatch_id")
    receipt, live, dispatch_status = _worker(orca, run, workers, assignment, expected)
    _require(current.get("dispatch_id") in (None, receipt["dispatch_id"]))
    evidence["workers"][assignment["role"]] = {
        "liveness": live, "phase": receipt["phase"], "dispatch_status": dispatch_status,
    }
    return receipt


def _resolve(state, orca, run, roles, workers, messages, evidence):
    receipts = {}
    recovered = state.get("recovered_replies", {}).copy()
    outcome, action = "confirmed", "continue"
    assigned = {op["payload"]["role"] for name, op in state["operations"].items()
                if name.startswith("worker-start:")}
    for role, current in roles.items():
        if role in assigned or current["phase"] not in ("registered", "unknown"):
            continue
        if current["phase"] == "unknown" or any(w.get("taskId") == current["task_id"] for w in workers):
            roles[role] = dict(current, phase="unknown")
            evidence["workers"][role] = {"phase": "unknown", "reason": "unmatched_worker"}
            outcome, action = "unknown", "inspect"

    for name, op in state["operations"].items():
        if not name.startswith("worker-start:"):
            continue
        role = op["payload"]["role"]
        try:
            current = roles[role]
            if f"worker-stop:{current.get('dispatch_id')}" in state["operations"]:
                continue
            receipt = _start(orca, run, workers, current, op, evidence)
        except (ValueError, KeyError, TypeError):
            outcome, action = "unknown", "inspect"
            continue
        if current["phase"] in ("registered", "unknown"):
            roles[role] = receipt
        if receipt["phase"] == "unknown":
            outcome, action = "unknown", "inspect"
            continue
        if receipt["phase"] == "paused" and outcome != "unknown":
            outcome, action = "paused", "review_launch"
        if op["status"] == "pending":
            receipts[name] = receipt

    for name, op in state["operations"].items():
        if not name.startswith("reply:"):
            continue
        payload = op["payload"]
        role, mid = payload["role"], payload["message_id"]
        current = roles.get(role, {})
        if payload["decision"] != "clarify" and (
            current.get("phase") != "planning" or current.get("message_id") != mid
        ):
            continue
        try:
            recorded = (op["receipt"] or {}).get("message_id") or recovered.get(mid)
            if payload["decision"] != "clarify" or not recorded:
                _require(evidence["workers"][role]["phase"] == "ready")
                _request(orca, op, evidence)
            answer, updated = _reply(state, roles, op, messages)
        except (ValueError, KeyError, TypeError, RecursionError):
            outcome, action = "unknown", "inspect"
            continue
        if op["status"] == "pending":
            receipts[name] = {"message_id": answer}
        elif not op["receipt"].get("message_id"):
            recovered[mid] = answer
        roles[role] = updated

    for name, op in state["operations"].items():
        if not name.startswith("worker-stop:"):
            continue
        target = op["payload"]
        role = target["role"]
        current = roles.get(role, {})
        if (target["run_id"] != run or target["task_id"] != current.get("task_id")
                or target["dispatch_id"] != current.get("dispatch_id")):
            outcome, action = "unknown", "inspect"
            continue
        if ((op["receipt"] or {}).get("status") != "stopped" and current["phase"] != "stopped"
                and not _stopped(orca, target)):
            outcome, action = "unknown", "inspect"
            continue
        if op["status"] == "pending":
            receipts[name] = {"status": "stopped"}
        roles[role] = dict(current, phase="stopped")
        if any(w.get("taskId") == target["task_id"] and w["dispatchId"] != target["dispatch_id"]
               for w in workers):
            evidence["workers"][role] = {"phase": "unknown", "reason": "unmatched_worker"}
            outcome, action = "unknown", "inspect"
    patch = {}
    if recovered != state.get("recovered_replies", {}):
        patch["recovered_replies"] = recovered
    if run != state.get("run_id"):
        patch["run_id"] = run
    if roles != state.get("roles", {}):
        patch["roles"] = roles
    if not evidence["bound"] and outcome == "confirmed":
        outcome, action = "paused", "review_binding"
    return patch, receipts, outcome, action


def reconcile(store, id, orca, git=git, *, revision=None):
    state = store.load(id)
    if revision is not None and (type(revision) is not int or state["revision"] != revision):
        raise Conflict("Stale revision")
    evidence = {"requests": {}, "workers": {}}

    def report(status, action):
        return {**_summary(state), "status": status, "next_action": action, "evidence": evidence}

    if state["phase"] == "awaiting_approval":
        return report("paused", "approve")
    if state["phase"] in ("completed", "cancelled"):
        return report("closed", "status")
    if state.get("requirements_changed"):
        return report("paused", "renew_approval")
    registration = state["operations"].get("run-create")
    run = state.get("run_id")
    if not registration and not run:
        try:
            evidence["heads"] = _verify_trees(state, {}, git)
        except (ValueError, KeyError, TypeError, OSError):
            return report("paused", "review_trees")
        return report("confirmed", "continue")
    try:
        for name, op in state["operations"].items():
            if name.startswith(("run-create", "task-create:", "worker-stop:")):
                info = _request(orca, op, evidence)
                if _replay(name, op, info):
                    evidence["replay"] = {"operation": name, "request_id": info["requestId"],
                                          "flag": "--retry-request", "unchanged_arguments": True}
                    return report("paused", "replay_request")
        if registration:
            known = (registration["receipt"] or {}).get("run_id")
            _require(_valid(known) and run in (known, None) and not registration["receipt"].get("error"))
            run = known
        tasks, workers, messages = _observe(orca, run, evidence)
        roles = _registered(state, run, tasks)
    except (ValueError, KeyError, TypeError):
        return report("unknown", "inspect")

    patch, receipts, outcome, action = _resolve(state, orca, run, roles, workers, messages, evidence)
    try:
        evidence["heads"] = _verify_trees(state, roles, git)
    except (ValueError, KeyError, TypeError, OSError):
        return report("paused", "review_trees")
    state = _save(store, state, patch, receipts)
    return report(outcome, action)


def cancel(store, id, revision, role, dispatch_id, orca):
    state = store.load(id)
    run = state.get("run_id")
    worker = state.get("roles", {}).get(role, {})
    name = "worker-stop:" + dispatch_id
    if (revision != state["revision"] or name in state["operations"]
            or not _valid(dispatch_id) or worker.get("dispatch_id") != dispatch_id):
        raise Conflict("Expected a current dispatch and a new cancellation")
    evidence = {}
    try:
        tasks, workers, _ = _observe(orca, run, evidence)
        _require(evidence["bound"] and worker["task_id"] in tasks)
        _, live, dispatch_status = _worker(orca, run, workers, worker, dispatch_id)
        _require(live in ("live", "unverifiable") and dispatch_status == "dispatched")
    except (ValueError, KeyError, TypeError):
        raise Conflict("Cannot confirm dispatch ownership") from None
    payload = dict(run_id=run, task_id=worker["task_id"], role=role, dispatch_id=dispatch_id)
    store.begin(id, revision, name, payload)
    receipt = {"status": "unknown"}
    try:
        result = orca.call(["worker-stop", "--dispatch", dispatch_id], full=True)
        if result.get("dispatchId") == dispatch_id and result.get("state") == "stopped":
            receipt["status"] = "stopped"
    except OrcaError as error:
        receipt.update(error.receipt)
    if receipt["status"] != "stopped" and _stopped(orca, payload):
        receipt = {"status": "stopped"}
    state = store.finish(id, name, receipt)
    if receipt["status"] == "stopped":
        if state["roles"][role] != worker:
            raise Conflict("Worker changed during cancellation")
        state["roles"][role]["phase"] = "stopped"
        state = store.update(id, state["revision"], {"roles": state["roles"]})
    return {**_summary(state), "status": receipt["status"], "next_action": "inspect",
            "evidence": evidence}
