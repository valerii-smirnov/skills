"""Orca transport and registration in the coordinator's current workspace."""

import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from .superpowers import verify_release


_DEFAULTS = {"claude": "claude-fable-5-2", "codex": "gpt-6.3-astra"}


def _cli():
    if os.getenv("ORCA_CLI_COMMAND"):
        return os.environ["ORCA_CLI_COMMAND"]
    if os.getenv("ORCA_DEV_REPO_ROOT"):
        return "orca-dev"
    if sys.platform.startswith("linux") and not os.getenv("ORCA_TERMINAL_HANDLE"):
        return "orca-ide"
    return "orca"


def _valid(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:/-]{0,255}", value))


def _records(data, key):
    rows = data.get(key)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise OrcaError("Invalid Orca catalog")
    return rows


def _process(argv):
    return subprocess.run(argv, capture_output=True, timeout=180, check=False)


def _details(data):
    fields = {"requestId": "request_id", "orchestrationRequestId": "request_id",
              "failedStage": "failed_stage",
              "dispatchId": "dispatch_id", "runId": "run_id", "taskId": "task_id"}
    info = {dest: data[key] for key, dest in fields.items() if _valid(data.get(key))}
    if data.get("state") == "failed":
        info["phase"] = "failed"
    if data.get("next"):
        # Orca guidance can contain commands or user data.
        info["next"] = "review"
        if str(data["next"]).lower().startswith(("wait ", "end your turn")):
            info["next"] = "wait"
    return info


class OrcaError(ValueError):
    def __init__(self, reason, **receipt):
        super().__init__(reason)
        self.receipt = {"phase": "unknown", "error": reason, **receipt}


_GROUPS = ({"claude", "codex"}, {"judge1", "judge2"}, {"synthesis"})


def _assignments(state, assignments, catalog):
    fields = ("role", "task_id", "agent", "model", "effort")
    items = []
    for assignment in assignments:
        if not isinstance(assignment, dict) or not all(_valid(assignment.get(k)) for k in fields):
            raise OrcaError("Invalid worker assignment")
        role, agent = assignment["role"], assignment["agent"]
        registered = state.get("roles", {}).get(role, {})
        if (registered.get("task_id") != assignment["task_id"]
                or registered.get("phase") != "registered"):
            raise OrcaError("Expected a newly registered task")
        if role in _DEFAULTS and (agent != role or assignment["effort"] != state["effort"][role]):
            raise OrcaError("Assignment differs from approval")
        if (agent not in catalog or assignment["model"] != catalog[agent]["model"]
                or assignment["effort"] not in catalog[agent]["efforts"]):
            raise OrcaError("Model or effort unavailable")
        items.append({k: assignment[k] for k in fields})
    roles = {a["role"] for a in items}
    if (roles not in _GROUPS or len(items) != len(roles)
            or len({a["agent"] for a in items}) != len(items)):
        raise OrcaError("Expected a pair of leads, judges or a single synthesis worker")
    return items


class Orca:
    def __init__(self, executable=None, invoke=None):
        self.executable = executable or _cli()
        self.invoke = invoke or _process

    def _invoke(self, argv):
        try:
            process = self.invoke([self.executable, *argv, "--environment", "local", "--json"])
            response = json.loads(process.stdout)
        except (OSError, ValueError, subprocess.SubprocessError, RecursionError):
            raise OrcaError("Orca command or response unavailable") from None
        if not isinstance(response, dict):
            raise OrcaError("Invalid Orca response")
        result = response.get("result")
        if process.returncode or response.get("ok") is not True or not isinstance(result, dict):
            info = _details(response)
            error = response.get("error")
            data = error.get("data") if isinstance(error, dict) else None
            for record in (error, data, result):
                if isinstance(record, dict):
                    info.update(_details(record))
            raise OrcaError("Orca did not confirm the command", **info)
        return result

    def call(self, argv, full=False):
        return self._invoke(["orchestration", *argv, *(["--full"] if full else [])])

    def create_run(self, store, id):
        state = store.load(id)
        store.begin(id, state["revision"], "run-create", {"id": id})
        try:
            run_id = self.call(["run-create", "--objective", f"Duel {id}"]).get("runId")
            if not _valid(run_id):
                raise OrcaError("Invalid run receipt")
        except OrcaError as error:
            store.finish(id, "run-create", error.receipt)
            raise
        receipt = {"run_id": run_id}
        state = store.finish(id, "run-create", receipt)
        store.update(id, state["revision"], receipt)
        return run_id

    def create_task(self, store, id, role, spec_file, title):
        state = store.load(id)
        run_id = state.get("run_id")
        if not _valid(run_id) or not any(role in group for group in _GROUPS):
            raise OrcaError("Expected a known role and registered run")
        op = f"task-create:{role}"
        path = str(Path(spec_file).absolute())
        store.begin(id, state["revision"], op, {"role": role, "run_id": run_id, "spec_file": path})
        try:
            result = self.call(["task-create", "--run", run_id, "--spec-file", path,
                                "--task-title", title], full=True)
            task = result.get("task", {})
            if not isinstance(task, dict):
                raise OrcaError("Invalid task receipt")
            task_id = result.get("taskId", task.get("id"))
            if (not _valid(task_id) or result.get("runId", task.get("run_id")) != run_id
                    or any(r["task_id"] == task_id for r in state.get("roles", {}).values())):
                raise OrcaError("Invalid task receipt")
        except OrcaError as error:
            store.finish(id, op, error.receipt)
            raise
        receipt = {"task_id": task_id, "phase": "registered"}
        state = store.finish(id, op, receipt)
        roles = {**state.get("roles", {}), role: receipt}
        store.update(id, state["revision"], {"roles": roles})
        return task_id

    def _start(self, run_id, assignment):
        task_id = assignment["task_id"]
        receipt = {**assignment, "dispatch_id": None}
        try:
            result = self.call([
                "worker-start", "--run", run_id, "--task", task_id,
                "--worktree", "current", "--keep-open", "--agent", assignment["agent"],
                "--model", assignment["model"], "--effort", assignment["effort"],
            ])
            details = _details(result)
            if (details.get("run_id") != run_id or details.get("task_id") != task_id
                    or "dispatch_id" not in details):
                raise OrcaError("Unconfirmed worker identity")
            receipt.update(details)
            if result.get("state") != "ready":
                raise OrcaError("Worker start unconfirmed", **details)

            dispatch_id = receipt["dispatch_id"]
            record = self.call(["worker-show", "--dispatch", dispatch_id], full=True)
            dispatch = record.get("dispatch")
            if (not isinstance(dispatch, dict) or dispatch.get("id") != dispatch_id
                    or dispatch.get("taskId") != task_id or dispatch.get("runId") != run_id):
                raise OrcaError("Unconfirmed dispatch")
            effective = record
            for key in ("worker", "startOptions", "launch", "effective"):
                effective = effective.get(key)
                if not isinstance(effective, dict):
                    raise OrcaError("Missing launch options")
            fields = ("agent", "model", "effort")
            if not all(_valid(effective.get(k)) for k in fields):
                raise OrcaError("Invalid launch options")
            receipt["effective"] = {k: effective[k] for k in fields}
            if any(effective[k] != assignment[k] or result.get(k) != assignment[k] for k in fields):
                raise OrcaError("Launch options differ from approval", phase="paused")
            receipt["phase"] = "ready"
        except OrcaError as error:
            info = error.receipt
            if (info.get("run_id", run_id) != run_id or info.get("task_id", task_id) != task_id
                    or receipt["dispatch_id"] and info.get("dispatch_id", receipt["dispatch_id"])
                    != receipt["dispatch_id"]):
                info = {"phase": "unknown", "error": "Conflicting Orca receipt"}
            receipt.update(info)
        return receipt

    def start_group(self, store, id, assignments):
        state = store.load(id)
        run_id = state["run_id"]
        pin = state["preview"]["superpowers"]
        verify_release(pin, pin.get("root"))
        catalog = self.inspect(state["preview"]["models"])
        assignments = _assignments(state, assignments, catalog)
        intents = {}
        for assignment in assignments:
            op = f"worker-start:{assignment['role']}:1"
            state = store.begin(id, state["revision"], op, {**assignment, "run_id": run_id})
            intents[op] = assignment
        receipts = {}
        with ThreadPoolExecutor(max_workers=len(intents)) as pool:
            jobs = {pool.submit(self._start, run_id, a): op for op, a in intents.items()}
            for job in as_completed(jobs):
                receipt = job.result()
                state = store.finish(id, jobs[job], receipt)
                receipts[receipt["role"]] = receipt
        store.update(id, state["revision"], {"roles": {**state["roles"], **receipts}})
        return receipts

    def inspect(self, models=None):
        status = self._invoke(["status"])
        for section, flag in (("app", "running"), ("runtime", "reachable"), ("caller", "live")):
            data = status.get(section)
            if not isinstance(data, dict) or data.get(flag) is not True:
                raise OrcaError(f"Orca {section} unavailable")
        installed = self._invoke(["agent", "installed", "--worktree", "current"])
        agents = [item.get("id") for item in _records(installed, "agents")]
        catalog = {}
        for agent, default in _DEFAULTS.items():
            if agent not in agents:
                raise OrcaError(f"Agent {agent} unavailable")
            result = self._invoke(["agent", "models", "--agent", agent, "--worktree", "current"])
            if result.get("agent") != agent:
                raise OrcaError("Unexpected catalog agent")
            choices = {m["id"]: m for m in _records(result, "models") if _valid(m.get("id"))}
            model = (models or {}).get(agent, default)
            if not _valid(model) or model not in choices:
                raise OrcaError(f"Unavailable {agent} model. Available IDs include {', '.join(choices)}")
            levels = [item["value"] for item in _records(choices[model], "efforts")
                      if _valid(item.get("value"))]
            catalog[agent] = {"model": model, "efforts": levels}
        return catalog

    def reply(self, run_id, message_id, body_file):
        result = self.call(["reply", "--run", run_id, "--id", message_id,
                            "--body-file", str(Path(body_file).absolute())])
        if not _valid(result.get("messageId")):
            raise OrcaError("Invalid reply receipt")
        return {"message_id": result["messageId"]}
