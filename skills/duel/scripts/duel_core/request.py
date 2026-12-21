import re
from copy import deepcopy


_CLIENTS = ("claude", "codex")
_EFFORTS = ("medium", "high", "xhigh", "max")
_EFFORT_FLAGS = ("--effort", "--claude-effort", "--codex-effort")
_KEY = re.compile(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*")
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_BASE = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")


def parse_request(argv):
    arguments = iter(argv)
    first = next(arguments, "")
    if first in ("status", "resume", "synthesize"):
        run_id = next(arguments, "")
        if not _IDENTIFIER.fullmatch(run_id) or next(arguments, None) is not None:
            raise ValueError(f"{first} requires exactly one run ID")
        return {"action": first, "id": run_id}

    if not _KEY.fullmatch(first):
        raise ValueError("Expected a Jira issue key or a run command")

    flags = {}
    for flag in arguments:
        if flag not in _EFFORT_FLAGS:
            raise ValueError(f"Unknown flag {flag!r}")
        if flag in flags:
            raise ValueError(f"Repeated flag {flag!r}")
        level = next(arguments, None)
        if level not in _EFFORTS:
            raise ValueError(f"{flag} requires one of {', '.join(_EFFORTS)}")
        flags[flag] = level

    common = flags.get("--effort", "high")
    return {
        "action": "start",
        "key": first,
        "effort": {client: flags.get(f"--{client}-effort", common) for client in _CLIENTS},
        "explicit_effort": {
            client: "--effort" in flags or f"--{client}-effort" in flags for client in _CLIENTS
        },
    }


def _has_text(value):
    return isinstance(value, str) and bool(value.strip())


def _argument_list(value):
    return (
        isinstance(value, list)
        and bool(value)
        and _has_text(value[0])
        and all(isinstance(arg, str) and "\x00" not in arg for arg in value)
    )


def _check_blockers(checks, repo_names):
    if not isinstance(checks, list) or not checks:
        yield {"field": "checks", "reason": "Provide a nonempty list of checks"}
        return

    for index, check in enumerate(checks):
        prefix = f"checks[{index}]"
        if not isinstance(check, dict):
            yield {"field": prefix, "reason": "Provide a check object"}
            continue

        check_id = check.get("id")
        repo = check.get("repo")
        cwd = check.get("cwd")
        combinations = check.get("combinations")
        valid_combinations = isinstance(combinations, list) and all(
            isinstance(combination, dict) and combination
            and combination.keys() <= repo_names
            and all(side in ("A", "B") for side in combination.values())
            for combination in combinations
        )
        for field, valid, reason in (
            ("id", isinstance(check_id, str) and _IDENTIFIER.fullmatch(check_id), "Provide a check identifier"),
            ("required", isinstance(check.get("required"), bool), "Specify true or false"),
            ("repo", isinstance(repo, str) and repo in repo_names, "Choose a repository from this request"),
            ("combinations", valid_combinations, "List combinations that map repository names to A or B"),
            ("argv", _argument_list(check.get("argv")),
             "Provide a command with a nonblank executable and NUL-free string arguments"),
            ("cwd", _has_text(cwd) and not cwd.startswith("/"), "Provide a relative working directory"),
            ("isolation", _argument_list(check.get("isolation")),
             "Provide an isolation command with a nonblank executable and NUL-free string arguments"),
            ("expected", type(check.get("expected")) is int, "Provide an integer exit code"),
        ):
            if not valid:
                yield {"field": f"{prefix}.{field}", "reason": reason}


def preview(request, ticket, repos, catalog):
    blockers = []
    if ticket.get("key") != request["key"]:
        blockers.append({"field": "key", "reason": "Ticket key must match the request"})
    for field in ("source", "spec"):
        if not _has_text(ticket.get(field)):
            blockers.append({"field": field, "reason": f"Provide the ticket {field}"})
    criteria = ticket.get("criteria")
    if not isinstance(criteria, list) or not criteria:
        blockers.append({"field": "criteria", "reason": "Provide a nonempty list of criteria"})
    else:
        for index, criterion in enumerate(criteria):
            if not _has_text(criterion):
                blockers.append({"field": f"criteria[{index}]", "reason": "Provide a nonblank criterion"})

    repo_names = set()
    if not isinstance(repos, list) or not repos:
        blockers.append({"field": "repos", "reason": "Provide at least one repository"})
    else:
        for index, repo in enumerate(repos):
            if not isinstance(repo, dict):
                blockers.append({"field": f"repos[{index}]", "reason": "Provide a repository mapping"})
                continue
            if _has_text(repo.get("name")):
                repo_names.add(repo["name"])
            for field in ("name", "root", "ref", "base", "issue"):
                value = repo.get(field)
                if not _has_text(value):
                    reason = f"Provide the repository {field}"
                elif field == "base" and not _BASE.fullmatch(value):
                    reason = "Provide a full Git commit SHA"
                elif field == "issue" and not _KEY.fullmatch(value):
                    reason = "Provide a Jira issue key for the repository"
                else:
                    continue
                blockers.append({"field": f"repos[{index}].{field}", "reason": reason})

    blockers.extend(_check_blockers(ticket.get("checks"), repo_names))

    models = {}
    effort = request["effort"]
    for client in _CLIENTS:
        entry = catalog.get(client) or {}
        available_model = entry.get("model")
        selected_model = request.get("models", {}).get(client, available_model)
        models[client] = selected_model if _has_text(selected_model) else ""
        if not _has_text(available_model) or selected_model != available_model:
            blockers.append({
                "field": f"models.{client}",
                "reason": f"Model {selected_model!r} is unavailable for {client}",
                "choices": [available_model] if _has_text(available_model) else [],
            })
            continue

        available_efforts = entry.get("efforts") or []
        choices = [level for level in _EFFORTS if level in available_efforts]
        if "high" not in choices:
            blockers.append({
                "field": f"judge_effort.{client}",
                "reason": f"Judging requires high effort for {selected_model}",
                "choices": choices,
            })
        if effort[client] not in choices:
            blockers.append({
                "field": f"effort.{client}",
                "reason": f"Effort {effort[client]!r} is unavailable for {selected_model}",
                "choices": choices,
            })

    return deepcopy({
        "key": request["key"],
        "source": ticket.get("source"),
        "spec": ticket.get("spec"),
        "checks": ticket.get("checks"),
        "criteria": ticket.get("criteria"),
        "recommendation": ticket.get("recommendation"),
        "repos": repos,
        "models": models,
        "effort": effort,
        "explicit_effort": request["explicit_effort"],
        "phase": "needs_input" if blockers else "awaiting_approval",
        "blockers": blockers,
    })
