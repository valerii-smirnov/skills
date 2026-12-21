import math
from pathlib import Path
from urllib.parse import quote

from .acceptance import adjudicate, verify_snapshot
from .packets import verify_packets
from .request import _has_text
from .scoring import load_sealed_votes


_PANELS = {"judge1": "one", "judge2": "two"}


def _validate(snapshot, seals, mapping, decisions):
    if "open_consent" in mapping:
        if seals["anonymous"] is not False or seals["open_consent"] != snapshot["digest"]:
            raise ValueError("Check consent to open judging")
    elif seals["anonymous"] is not True or "open_consent" in seals:
        raise ValueError("Check anonymity")
    if mapping["snapshot_digest"] != snapshot["digest"]:
        raise ValueError("Check anonymity and snapshot")
    for expected in seals["expectations"]:
        panel = mapping["panels"][_PANELS[expected["judge"]]]
        if expected["packet_digest"] != panel["digest"]:
            raise ValueError("Wrong packet")
    verify_snapshot(snapshot)
    labels = verify_packets(mapping)
    rows = load_sealed_votes(seals["panel"], seals["expectations"], digests=seals.get("digests"))
    excluded = _blockers(snapshot, rows, decisions)
    votes = {role: {} for role in snapshot["candidates"]}
    prescribed = {}
    for expected in seals["expectations"]:
        judge = expected["judge"]
        panel = _PANELS[judge]
        fixed = expected["performance"]
        for label, role in labels[panel].items():
            score = fixed[label] if fixed is not None else None
            if prescribed.setdefault(role, score) != score:
                raise ValueError("Inconsistent performance evidence")
            votes[role][judge] = rows[judge][label]
    return votes, excluded


def _blockers(snapshot, rows, decisions):
    pending = [(judge, label, claim) for judge, report in rows.items()
               for label, row in report.items() for claim in row["blockers"]]
    if not isinstance(decisions, list) or len(decisions) != len(pending):
        raise ValueError("Unresolved blockers")
    outcomes = {}
    excluded = set()
    for decision in decisions:
        claim = decision["blocker"]
        pending.remove((decision["judge"], decision["label"], claim))
        results = decision["results"]
        if (decision["snapshot_digest"] != snapshot["digest"] or not _has_text(decision["evidence"])
                or not isinstance(results, dict) or results.keys() != snapshot["candidates"].keys()
                or any(status not in ("passed", "failed") for status in results.values())):
            raise ValueError("Check both reproductions")
        check = (claim["file"], claim["claim"], claim["reproduce"])
        if outcomes.setdefault(check, results) != results:
            raise ValueError("Conflicting reproductions")
        excluded.update(role for role, status in results.items() if status == "failed")
    return excluded


def _acceptance(snapshot, assessment):
    tested = set()
    for row in assessment["results"]:
        pair = row["combination"]
        if not isinstance(pair, dict) or not pair or not pair.keys() <= snapshot["originals"].keys():
            raise ValueError("Check repository coverage")
        if row["status"] in ("passed", "failed"):
            tested.update(pair.values())
    if (assessment["snapshot_digest"] != snapshot["digest"] or tested != {"A", "B"}
            or assessment["competitive"] is not True
            or assessment["status"] not in ("passed", "rejected")):
        raise ValueError("Incomplete acceptance")
    proofs = [item["proof"] for item in assessment["blockers"]]
    if adjudicate(assessment, proofs) != assessment:
        raise ValueError("Check acceptance evidence")
    return set(assessment["excluded"])


def _seconds(value):
    return type(value) in (int, float) and 0 <= value < math.inf


def _wall_time(timing):
    start = timing.get("started")
    reports = [(timing.get(role) or {}).get("reported") for role in ("claude", "codex")]
    if _seconds(start) and all(_seconds(t) and t >= start for t in reports):
        return max(reports) - start


def verdict(snapshot, seals, mapping, findings):
    """Release both scores together after coordinator adjudication."""
    try:
        assessment = findings["assessment"]
        excluded = _acceptance(snapshot, assessment)
        decisions = findings["decisions"]
        votes, rejected = _validate(snapshot, seals, mapping, decisions)
        excluded.update(rejected)
    except (ValueError, KeyError, TypeError, OSError):
        return {"status": "incomplete"}
    means = {role: sum(row["total"] for row in pair.values()) / 2 for role, pair in votes.items()}
    ranking = sorted((role for role in means if role not in excluded), key=means.get, reverse=True)
    if not ranking:
        status, winner = "neither", None
    elif len(ranking) == 2 and means[ranking[0]] == means[ranking[1]]:
        status, winner = "draw", None
    else:
        status, winner = "winner", ranking[0]
    timing = findings.get("timing") or {}
    return dict(status=status, winner=winner, excluded=sorted(excluded), assessment=assessment,
                ranking=ranking, means=means, snapshot=snapshot, votes=votes,
                reports=findings.get("reports") or {}, timing=timing, wall_seconds=_wall_time(timing),
                mode="blind" if seals["anonymous"] else "open", decisions=decisions)


def _text(value):
    return "`" + " ".join(str(value).split()).replace("`", "ʼ") + "`"


def _duration(value):
    return f"{value} s" if _seconds(value) else "unknown"


def _outcome(result):
    gap = abs(result["means"]["claude"] - result["means"]["codex"])
    if result["status"] == "neither":
        return "Neither candidate is eligible."
    if result["status"] == "draw":
        return "Draw. Both candidates are eligible and their means are equal."
    if result["excluded"]:
        return f"{result['winner']} wins as the only eligible candidate."
    return f"{result['winner']} wins by {gap:g} points."


def _arguments(result):
    for item in result["assessment"]["blockers"]:
        proof = item["proof"]
        yield (f"- {item['role']} excluded by {_text(proof['id'])} on {_text(proof['example'])} "
               f"in {_text(proof['reproduction'])}")
    for decision in result["decisions"]:
        claim = decision["blocker"]
        outcomes = ", ".join(f"{r} {s}" for r, s in decision["results"].items())
        yield (f"- {decision['judge']} {_text(claim['claim'])} at {_text(claim['file'])} "
               f"line {claim['line']} — {outcomes} in {_text(decision['evidence'])}")
    for role, votes in result["votes"].items():
        for judge, vote in votes.items():
            for key, reason in vote["reasons"].items():
                source = f"{reason['file']}:{reason['line']}"
                yield f"- {role} · {judge} · {key} {_text(reason['detail'])} at {_text(source)}"


def render(result):
    if result["status"] == "incomplete":
        return "Duel incomplete."
    lines = [f"{_outcome(result)} ({result['mode']} review)", "", "### Reasons and risks"]
    lines.extend(list(_arguments(result)) or ["No deductions or blockers reported."])
    lines.extend(["", "| Candidate | Judge 1 | Judge 2 | Difference | Mean | Code performance /5 (1, 2) |",
                  "|---|---:|---:|---:|---:|---:|"])
    for role, votes in result["votes"].items():
        first, second = votes["judge1"], votes["judge2"]
        gap = abs(first["total"] - second["total"])
        lines.append(f"| {role} | {first['total']} | {second['total']} | {gap} | "
                     f"{result['means'][role]:g} | {first['performance']}, {second['performance']} |")
    lines.extend(["", "### Checks and reports"])
    for row in result["assessment"]["results"]:
        roles = {"A": "claude", "B": "codex"}
        pair = ", ".join(f"{repo} ({roles[side]})" for repo, side in row["combination"].items())
        lines.append(f"- {_text(row['id'])} {_text(pair)} {row['status']}")
    for name, path in result["reports"].items():
        link = f"[{_text(path)}]({quote(path)})" if _has_text(path) else "unknown"
        lines.append(f"- {_text(name)} {link}")
    lines.extend(["", "### Local revisions"])
    for role, entries in result["snapshot"]["candidates"].items():
        for entry in entries:
            checkout = Path(entry["path"]).as_uri()
            lines.append(f"- {role} · [{_text(entry['repo'])}]({checkout}) · "
                         f"{_text(entry['branch'])} at {_text(entry['head'])}")
    lines.extend(["", "### Development time",
                  f"Elapsed through the last team report — {_duration(result['wall_seconds'])}"])
    for role in result["votes"]:
        times = result["timing"].get(role) or {}
        phases = ("planning", "implementation", "review", "waiting")
        lines.append(f"- {role} · " + ", ".join(f"{p} {_duration(times.get(p))}" for p in phases))
    return "\n".join(lines)
