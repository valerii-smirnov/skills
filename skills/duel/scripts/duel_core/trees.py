import os
import re
import secrets
import subprocess
from pathlib import Path

from .store import Conflict


_SHA = re.compile(r"[a-f0-9]{40}(?:[a-f0-9]{24})?")


def git(cwd, *args):
    env = os.environ.copy()
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE"):
        env.pop(name, None)
    env.update(GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1", GIT_OPTIONAL_LOCKS="0")
    result = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args], cwd=cwd,
        env=env, stdin=subprocess.DEVNULL, capture_output=True,
    )
    if result.returncode:
        raise ValueError(f"Git {args[0]} failed")
    return os.fsdecode(result.stdout).rstrip("\n")


def verify_tree(entry, expected_head, git=git, *, clean=True):
    root, path = Path(entry["root"]), Path(entry["path"])
    _root(root, git)
    _canonical(path)
    dot = path / ".git"
    if not dot.is_file() or dot.is_symlink():
        raise ValueError("Missing linked worktree")
    admin = Path(git(path, "rev-parse", "--absolute-git-dir"))
    _canonical(admin)
    if (admin.parent != root / ".git/worktrees"
            or git(path, "rev-parse", "--path-format=absolute", "--git-common-dir") != str(root / ".git")
            or git(path, "rev-parse", "--show-toplevel") != str(path)
            or (admin / "gitdir").read_text().rstrip("\n") != str(dot)
            or git(path, "rev-parse", "--show-superproject-working-tree")):
        raise ValueError("Worktree does not belong to this repository")
    if (git(path, "symbolic-ref", "HEAD") != "refs/heads/" + entry["branch"]
            or git(path, "rev-parse", "HEAD") != expected_head):
        raise ValueError("Unexpected branch or HEAD")
    if not _SHA.fullmatch(entry["base"]):
        raise ValueError("Expected a full base SHA")
    git(path, "merge-base", "--is-ancestor", entry["base"], expected_head)
    if clean and git(path, "status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none"):
        raise ValueError("Worktree has uncommitted changes")
    return admin


def _canonical(path):
    if (not path.is_absolute() or ".." in path.parts or path.is_symlink()
            or any(p.is_symlink() or (p.exists() and not p.is_dir()) for p in path.parents)):
        raise ValueError("Expected a canonical path without symlinks")


def _root(root, git):
    _canonical(root)
    if (not root.is_dir() or (root / ".git").is_symlink()
            or git(root, "rev-parse", "--show-toplevel") != str(root)
            or git(root, "rev-parse", "--path-format=absolute", "--git-common-dir") != str(root / ".git")
            or git(root, "rev-parse", "--show-superproject-working-tree")):
        raise ValueError("Expected a main Git checkout")


def _check_base(repo, git):
    root, ref = repo["root"], repo["ref"]
    remotes = git(root, "remote").splitlines()
    if remotes:
        ref = ref.removeprefix("refs/remotes/")
        prefix, _, suffix = ref.partition("/")
        remote, branch = (prefix, suffix) if prefix in remotes else ("origin", ref)
        if remote not in remotes or remote.startswith("-"):
            raise ValueError("Choose a remote branch")
        source = "refs/heads/" + branch
        target = f"refs/remotes/{remote}/{branch}"
        git(root, "check-ref-format", source)
        git(root, "check-ref-format", target)
        git(root, "fetch", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head",
            "--refmap=", "--", remote, source + ":" + target)
    else:
        target = "refs/heads/" + ref.removeprefix("refs/heads/")
        git(root, "check-ref-format", target)
    if git(root, "rev-parse", "--verify", target + "^{commit}") != repo["base"]:
        raise ValueError("Base changed, obtain a new decision before preparing worktrees")


def _entry(store, state, repo, role, base, git):
    root = Path(repo["root"])
    run_path = store.path(state["id"])
    if "worktree_dir" in repo:
        if not isinstance(repo["worktree_dir"], str):
            raise ValueError("Expected a relative worktree directory")
        relative = Path(repo["worktree_dir"])
        if (relative.is_absolute() or not relative.parts or ".." in relative.parts
                or ".git" in relative.parts):
            raise ValueError("Expected a repository-relative worktree directory")
        parent = root / relative
        _canonical(parent)
        git(root, "check-ignore", "--", str(relative) + "/")
    else:
        parent = run_path / "worktrees" / repo["name"]
    branch = f"{state['preview']['key']}-{state['id']}-{role}"
    git(root, "check-ref-format", "--branch", branch)
    path = parent / branch
    _canonical(path)
    for ancestor in path.parents:
        if ancestor == root or ancestor == run_path:
            break
        if os.path.lexists(ancestor / ".git"):
            raise ValueError("Worktree directory belongs to another checkout")
    return dict(repo=repo["name"], role=role, root=str(root), path=str(path),
                branch=branch, base=base, head=base, issue=repo["issue"])


def _operation(entry):
    return f"worktree:{entry['repo']}:{entry['role']}"


def _ownership(entry, intent, git):
    admin = verify_tree(entry, entry["head"], git)
    lock = admin / "locked"
    locked = lock.exists()
    if lock.is_symlink() or (locked and lock.read_text().strip() != intent["payload"]["reason"]):
        raise ValueError("Worktree locked by another owner")
    stat = (Path(entry["path"]) / ".git").stat()
    receipt = {"device": stat.st_dev, "inode": stat.st_ino, "ctime_ns": stat.st_ctime_ns}
    if intent["status"] == "done":
        if intent["receipt"] != receipt:
            raise ValueError("Worktree was replaced")
    elif not locked:
        raise ValueError("Cannot confirm worktree ownership")
    return receipt, locked


def _preflight(state, entry, git):
    path = Path(entry["path"])
    intent = state["operations"].get(_operation(entry))
    if intent:
        if intent["payload"]["entry"] != entry:
            raise ValueError("Worktree request changed")
        if intent["status"] == "done" or path.exists():
            _ownership(entry, intent, git)
            return
    registered = git(entry["root"], "worktree", "list", "--porcelain", "-z").split("\0")
    if (path.exists() or path.is_symlink() or f"worktree {path}" in registered
            or git(entry["root"], "for-each-ref", "refs/heads/" + entry["branch"])):
        raise ValueError("Worktree path or branch already occupied")


def _add(store, state, entry, git):
    op = _operation(entry)
    if op not in state["operations"]:
        payload = {"entry": entry, "reason": "duel-" + secrets.token_hex(16)}
        state = store.begin(state["id"], state["revision"], op, payload)
    intent = state["operations"][op]
    path = Path(entry["path"])
    _canonical(path)
    # The lock identifies a successful add even if the process died before finish.
    if intent["status"] == "pending" and not path.exists():
        git(entry["root"], "worktree", "add", "-b", entry["branch"], "--lock",
            "--reason", intent["payload"]["reason"], entry["path"], entry["base"])
    receipt, locked = _ownership(entry, intent, git)
    revision = state["revision"]
    if intent["status"] == "pending":
        revision += 1
        state = store.finish(state["id"], op, receipt)
    if locked:
        git(entry["root"], "worktree", "unlock", entry["path"])
    if state["revision"] != revision:
        raise Conflict("State changed during preparation")
    return state


def _approved(store, id, revision, phase):
    state = store.load(id)
    if state["phase"] != phase or type(revision) is not int or revision != state["revision"]:
        raise Conflict("Current approval required")
    repos = state["preview"]["repos"]
    if not repos or any(len({repo[key] for repo in repos}) != len(repos) for key in ("name", "root")):
        raise ValueError("Choose distinct repositories")
    if not re.fullmatch(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*", state["preview"]["key"]):
        raise ValueError("Invalid issue key")
    for repo in repos:
        if str(Path(repo["root"])) != repo["root"]:
            raise ValueError("Expected a canonical repository root")
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", repo["name"]):
            raise ValueError("Invalid repository name")
    return state, repos


def _prepare(store, state, repos, roles, bases, git):
    entries = []
    for repo in repos:
        _root(Path(repo["root"]), git)
        base = bases[repo["name"]]
        if not isinstance(base, str) or not _SHA.fullmatch(base):
            raise ValueError("Expected a full base SHA")
        for role in roles:
            entries.append(_entry(store, state, repo, role, base, git))
    for entry in entries:
        _preflight(state, entry, git)
    for repo in repos:
        if roles == ("synthesis",):
            base = bases[repo["name"]]
            if git(repo["root"], "rev-parse", "--verify", base + "^{commit}") != base:
                raise ValueError("Expected an exact synthesis commit")
        else:
            _check_base(repo, git)
    for entry in entries:
        state = _add(store, state, entry, git)
    return state, entries


def prepare(store, id, revision, git=git):
    state, repos = _approved(store, id, revision, "approved")
    bases = {repo["name"]: repo["base"] for repo in repos}
    state, entries = _prepare(store, state, repos, ("claude", "codex"), bases, git)
    store.update(id, state["revision"], {"phase": "prepared", "trees": entries})
    return entries


def prepare_synthesis(store, id, revision, bases, git=git):
    state, repos = _approved(store, id, revision, "synthesis_approved")
    if not isinstance(bases, dict) or not bases or not bases.keys() <= {r["name"] for r in repos}:
        raise ValueError("Choose synthesis commits for approved repositories")
    selected = [repo for repo in repos if repo["name"] in bases]
    state, entries = _prepare(store, state, selected, ("synthesis",), bases, git)
    store.update(id, state["revision"], {"synthesis_trees": entries})
    return entries
