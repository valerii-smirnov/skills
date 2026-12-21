import fcntl
import hashlib
import json
import os
import re
import sqlite3
import uuid
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory


_LATEST = object()
_CLOSED = {"completed", "cancelled"}
_FOLDERS = ("teams", "checks", "judges", "private")
_PRIVATE_FIELDS = {"token", "authorization", "env", "environ", "password", "api_key"}


def _encode(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(data):
    return hashlib.sha256(_encode(data).encode()).hexdigest()


def _check_fields(value):
    if isinstance(value, dict):
        for key, child in value.items():
            name = key.lower().replace("-", "_")
            if name in _PRIVATE_FIELDS or name.endswith("_token"):
                raise Conflict("Keep credentials and environment dumps out of the journal")
            _check_fields(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _check_fields(child)


def _record(db, state, action, op=None):
    _check_fields(state)
    state["revision"] += 1
    db.execute(
        "INSERT INTO journal(revision, action, op, snapshot) VALUES (?, ?, ?, ?)",
        (state["revision"], action, op, _encode(state)),
    )
    return state


def _latest(db, id):
    row = db.execute("SELECT revision, snapshot FROM journal ORDER BY revision DESC LIMIT 1").fetchone()
    if not row:
        raise Conflict(f"Empty journal for run {id}")
    try:
        state = json.loads(row[1])
        valid = (
            state["id"] == id
            and state["revision"] == row[0]
            and isinstance(state["phase"], str)
            and isinstance(state["operations"], dict)
            and isinstance(state["preview"]["key"], str)
            and _digest(state["preview"]) == state["digest"]
        )
    except (ValueError, KeyError, TypeError, RecursionError) as error:
        raise Conflict(f"Invalid snapshot for run {id}") from error
    if not valid:
        raise Conflict(f"Inconsistent snapshot for run {id}")
    return state


class Conflict(Exception):
    pass


@contextmanager
def _storage_errors():
    try:
        yield
    except (OSError, sqlite3.Error) as error:
        raise Conflict("Cannot access run storage") from error


def _default_root():
    if os.getenv("DUEL_STATE_DIR"):
        return Path(os.environ["DUEL_STATE_DIR"])
    if os.getenv("ORCA_WORKSPACE_ROOT"):
        return Path(os.environ["ORCA_WORKSPACE_ROOT"]) / "var" / "duel"
    return Path(os.getenv("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "duel"


def _private(path):
    if path.is_symlink() or not path.is_dir():
        raise Conflict("Expected a state directory")
    info = path.stat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise Conflict("State must be private to the current user")


class Store:
    def __init__(self, root=None):
        self.root = _default_root() if root is None else Path(root)

    def _check_root(self):
        if not self.root.is_absolute() or ".." in self.root.parts:
            raise Conflict("Expected an absolute state directory")
        for path in (*self.root.parents, self.root):
            if path.is_symlink() or (path / ".git").exists() or path.name == ".git":
                raise Conflict("State must be outside Git and free of symlinks")
        if self.root.exists():
            _private(self.root)

    @_storage_errors()
    def path(self, id):
        if not isinstance(id, str) or not re.fullmatch("[0-9a-f]{32}", id):
            raise Conflict("Invalid run ID")
        self._check_root()
        path = self.root / id
        if path.exists() or path.is_symlink():
            _private(path)
            for folder in _FOLDERS:
                _private(path / folder)
        return path

    @contextmanager
    def _database(self, id, mode):
        with _storage_errors():
            file = self.path(id) / "state.db"
            if file.is_symlink() or not file.is_file() or file.stat().st_nlink != 1:
                raise Conflict("Missing or unsafe run journal")
            uri = file.as_uri()
            with closing(sqlite3.connect(uri + "?mode=" + mode, uri=True)) as db, db:
                yield db

    def load(self, id):
        with self._database(id, "ro") as db:
            return _latest(db, id)

    @_storage_errors()
    def draft(self, preview, new_run=False):
        self._check_root()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = self.root / (_digest(preview["key"]) + ".lock")
        with os.fdopen(os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+") as file:
            fcntl.flock(file, fcntl.LOCK_EX)
            return self._draft(preview, new_run)

    def _draft(self, preview, new_run):
        if not new_run:
            active = []
            for path in self.root.iterdir():
                if re.fullmatch("[0-9a-f]{32}", path.name):
                    run = self.load(path.name)
                    if run["preview"]["key"] == preview["key"] and run["phase"] not in _CLOSED:
                        active.append(run["id"])
            if active:
                return {"phase": "active", "active_ids": sorted(active)}

        state = {
            "id": uuid.uuid4().hex,
            "phase": "awaiting_approval",
            "preview": preview,
            "digest": _digest(preview),
            "revision": 0,
            "operations": {},
        }
        with TemporaryDirectory(dir=self.root) as tmp:
            path = Path(tmp)
            for folder in _FOLDERS:
                (path / folder).mkdir(mode=0o700)
            with closing(sqlite3.connect(path / "state.db")) as db, db:
                db.execute("""
                    CREATE TABLE journal (
                        revision INTEGER PRIMARY KEY,
                        created TEXT DEFAULT CURRENT_TIMESTAMP,
                        action TEXT NOT NULL,
                        op TEXT,
                        snapshot TEXT NOT NULL,
                        UNIQUE(action, op)
                    )
                """)
                _record(db, state, "draft")
            path.rename(self.path(state["id"]))
        return state

    @contextmanager
    def _write(self, id, revision):
        with self._database(id, "rw") as db:
            db.execute("BEGIN IMMEDIATE")
            state = _latest(db, id)
            if revision is not _LATEST and (type(revision) is not int or revision != state["revision"]):
                raise Conflict("Stale revision")
            yield db, state

    def approve(self, id, revision, digest, choice):
        with self._write(id, revision) as (db, state):
            if state["phase"] != "awaiting_approval" or digest != state["digest"]:
                raise Conflict("Approval does not match the current draft")
            effort = {"claude": choice, "codex": choice} if isinstance(choice, str) else choice
            if (not isinstance(effort, dict) or set(effort) != {"claude", "codex"}
                    or not all(isinstance(v, str) and v.strip() for v in effort.values())):
                raise Conflict("Both roles require effort")
            state.update(phase="approved", effort=effort)
            return _record(db, state, "approve")

    def update(self, id, revision, patch):
        reserved = {"id", "revision", "digest", "preview", "operations", "effort"}
        with self._write(id, revision) as (db, state):
            if "effort" not in state and patch != {"phase": "cancelled"}:
                raise Conflict("Approval required")
            if reserved.intersection(patch) or patch.get("phase") == "awaiting_approval":
                raise Conflict("Cannot modify approval or journal")
            if "phase" in patch and not isinstance(patch["phase"], str):
                raise Conflict("Expected a string phase")
            state.update(patch)
            return _record(db, state, "update")

    def begin(self, id, revision, op, payload):
        with self._write(id, revision) as (db, state):
            if "effort" not in state or state["phase"] in _CLOSED:
                raise Conflict("An active, approved run is required")
            if not isinstance(op, str) or not op.strip() or op in state["operations"]:
                raise Conflict("Expected a new operation key")
            state["operations"][op] = {
                "status": "pending",
                "payload": payload,
                "input_hash": _digest(payload),
                "receipt": None,
            }
            return _record(db, state, "begin", op)

    def finish(self, id, op, receipt):
        # Another worker may have finished while this operation was in flight.
        with self._write(id, _LATEST) as (db, state):
            if op not in state["operations"] or receipt is None:
                raise Conflict("Expected an intent and a receipt")
            intent = state["operations"][op]
            if intent["status"] == "done":
                if _encode(intent["receipt"]) != _encode(receipt):
                    raise Conflict("Conflicting receipt")
                return state
            intent.update(status="done", receipt=receipt)
            return _record(db, state, "finish", op)
