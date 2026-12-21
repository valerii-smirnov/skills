"""Pin one complete local Superpowers skills directory per run."""

import gzip
import io
import json
import os
import re
import stat
import tarfile
import time
import zlib
from datetime import datetime, timezone
from hashlib import sha256
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, build_opener


_API = "https://api.github.com/repos/obra/superpowers/releases/latest"
_REPO = "https://github.com/obra/superpowers"
_ARCHIVE = "https://codeload.github.com/obra/superpowers/tar.gz/"
_LIMIT = 16 * 1024 * 1024
_TAG = re.compile(r"v?[0-9]+\.[0-9]+\.[0-9]+")
_METADATA = re.compile(r"[^/]+/agents/openai\.yaml")


class ReleaseUnavailable(ValueError):
    """The release cannot be confirmed or its local contents have changed."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _latest(get):
    prefix = _REPO + "/releases/tag/"
    try:
        release = json.loads(get(_API))
    except (OSError, HTTPException):
        try:
            get(_REPO + "/releases/latest")
        except HTTPError as redirect:
            if redirect.code not in (301, 302, 307, 308):
                raise
            location = redirect.headers.get("Location", "")
            if not location.startswith(prefix):
                raise ValueError
            tag = location[len(prefix):]
        else:
            raise ValueError
    else:
        tag = release["tag_name"]
        if (release["draft"] is not False or release["prerelease"] is not False
                or not release["published_at"] or release["html_url"] != prefix + tag):
            raise ValueError
    if not _TAG.fullmatch(tag):
        raise ValueError
    return tag


def _read(stream, limit):
    data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError
    return data


def _commit(data, tag):
    # Git's upload-pack advertisement uses four hex digits per packet length.
    if not data.startswith(b"001e# service=git-upload-pack\n0000") or not data.endswith(b"0000"):
        raise ValueError
    ref = f"refs/tags/{tag}".encode()
    refs = {}
    offset = 0
    while offset < len(data):
        size = int(data[offset:offset + 4], 16)
        if size == 0:
            offset += 4
            continue
        if size < 4 or offset + size > len(data):
            raise ValueError
        packet = data[offset + 4:offset + size].rstrip(b"\n")
        offset += size
        sha, _, name = packet.partition(b" ")
        if name in (ref, ref + b"^{}"):
            if name in refs or not re.fullmatch(rb"[0-9a-f]{40}", sha):
                raise ValueError
            refs[name] = sha
    return refs.get(ref + b"^{}", refs[ref]).decode()


def _digest(files):
    canonical = json.dumps(files, sort_keys=True, separators=(",", ":"))
    return sha256(canonical.encode()).hexdigest()


def _official(data, commit):
    prefix = f"superpowers-{commit}/skills/"
    files = {}
    with gzip.GzipFile(fileobj=io.BytesIO(data)) as compressed:
        raw = _read(compressed, _LIMIT)
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
        for entry in archive:
            if not entry.name.startswith(prefix) or entry.isdir():
                continue
            name = entry.name[len(prefix):]
            if (not entry.isfile() or entry.issparse() or name in files
                    or not 0 <= entry.size <= _LIMIT):
                raise ValueError
            files[name] = sha256(archive.extractfile(entry).read()).hexdigest()
    if "brainstorming/SKILL.md" not in files:
        raise ValueError
    return _digest(files), sorted(name for name in files if _METADATA.fullmatch(name))


def _local(root, upstream_metadata):
    def fail(error):
        raise error

    if root.resolve(strict=True) != root or not root.is_dir():
        raise ValueError
    remaining = _LIMIT
    files = {}
    for folder, dirs, names, fd in os.fwalk(root, onerror=fail):
        if any(os.path.islink(Path(folder) / d) for d in dirs):
            raise ValueError
        for name in names:
            if not stat.S_ISREG(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                raise ValueError
            key = (Path(folder) / name).relative_to(root).as_posix()
            if _METADATA.fullmatch(key) and key not in upstream_metadata:
                continue
            with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd), "rb") as stream:
                data = _read(stream, remaining)
            remaining -= len(data)
            files[key] = sha256(data).hexdigest()
    return _digest(files)


def verify_release(pin, root):
    """Check the pinned directory offline before handing it to a worker."""
    try:
        path = Path(root).absolute()
        if (str(path) == pin["root"]
                and _TAG.fullmatch(pin["tag"])
                and re.fullmatch(r"[a-f0-9]{40}", pin["commit"])
                and datetime.fromisoformat(pin["checked_at"]).tzinfo
                and _local(path, pin.get("upstream_metadata", ())) == pin["files_digest"]):
            return True
    except (OSError, KeyError, TypeError, ValueError, RuntimeError):
        pass
    raise ReleaseUnavailable("Restore the original pinned Superpowers skills directory and retry.")


def resolve_release(fetch, installations, pin=None):
    """Choose one complete skills directory and freeze it for this run."""
    if pin is not None:
        verify_release(pin, pin.get("root") if isinstance(pin, dict) else None)
        return dict(pin)
    if fetch is None:
        fetch = build_opener(_NoRedirect).open

    deadline = time.monotonic() + 40

    def get(url):
        with fetch(url, timeout=10) as stream:
            data = bytearray()
            while chunk := stream.read1(65536):
                if time.monotonic() > deadline or len(data) + len(chunk) > _LIMIT:
                    raise ValueError
                data.extend(chunk)
            return bytes(data)

    try:
        tag = _latest(get)
        commit = _commit(get(_REPO + ".git/info/refs?service=git-upload-pack"), tag)
        expected, upstream_metadata = _official(get(_ARCHIVE + commit), commit)
    except (OSError, HTTPException, EOFError, KeyError, TypeError, ValueError,
            tarfile.TarError, zlib.error, RecursionError):
        raise ReleaseUnavailable(
            "Cannot verify the latest Superpowers release. Check GitHub access and retry."
        ) from None
    if isinstance(installations, (str, os.PathLike)):
        installations = [installations]
    for candidate in installations:
        try:
            root = Path(candidate).absolute()
            observed = _local(root, upstream_metadata)
        except (OSError, TypeError, ValueError, RuntimeError):
            continue
        if observed == expected:
            pin = dict(tag=tag, commit=commit, files_digest=expected, root=str(root),
                       checked_at=datetime.now(timezone.utc).isoformat())
            if upstream_metadata:
                pin["upstream_metadata"] = upstream_metadata
            return pin
    raise ReleaseUnavailable(f"Provide an intact Superpowers {tag} skills directory.")
