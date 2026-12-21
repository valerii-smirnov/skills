import io
import json
import tarfile
import tempfile
import unittest
from datetime import datetime
from http.client import IncompleteRead
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from duel_core.superpowers import ReleaseUnavailable, resolve_release, verify_release


FIXTURE = json.loads((Path(__file__).parent / "fixtures/releases.json").read_text())
COMMIT = "522986dabe61efd8bee711a6ffe30df679cf6195"
API = "https://api.github.com/repos/obra/superpowers/releases/latest"
REPO = "https://github.com/obra/superpowers"
REFS = REPO + ".git/info/refs?service=git-upload-pack"
ARCHIVE = "https://codeload.github.com/obra/superpowers/tar.gz/"
FILES = {
    "brainstorming/SKILL.md": b"Ask first",
    "brainstorming/guide.md": b"Guide",
    "writing-plans/SKILL.md": b"Write a plan",
    "writing-plans/scripts/check.py": b"raise RuntimeError",
}


def archive(commit, files):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as package:
        for path, data in files.items():
            entry = tarfile.TarInfo(f"superpowers-{commit}/skills/{path}")
            entry.size = len(data)
            package.addfile(entry, io.BytesIO(data))
    return output.getvalue()


class Releases(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.older = root / "old" / "skills"
        self.current = root / "current" / "skills"
        for candidate in (self.older, self.current):
            for path, data in FILES.items():
                target = candidate / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
        (self.older / "brainstorming/guide.md").write_bytes(b"Stale")
        self.responses = {
            API: json.dumps(FIXTURE["latest"]).encode(),
            REFS: FIXTURE["refs"].encode(),
            ARCHIVE + COMMIT: archive(COMMIT, FILES),
        }

    def fetch(self, url, *, timeout):
        data = self.responses[url]
        if isinstance(data, Exception):
            raise data
        return io.BytesIO(data)

    def test_latest_shared_install(self):
        metadata = self.current / "brainstorming/agents/openai.yaml"
        metadata.parent.mkdir()
        metadata.write_bytes(b"client: example")
        pin = resolve_release(self.fetch, [self.older, self.current])
        self.assertEqual(pin.get("root"), str(self.current))
        self.assertEqual(pin["tag"], "v7.1.0")
        self.assertEqual(pin["commit"], COMMIT)
        self.assertRegex(pin["files_digest"], "^[0-9a-f]{64}$")
        self.assertIsNotNone(datetime.fromisoformat(pin["checked_at"]).tzinfo)
        self.assertTrue(verify_release(pin, self.current))

    def test_upstream_metadata_is_pinned_alongside_client_additions(self):
        name = "brainstorming/agents/openai.yaml"
        official = self.current / name
        local = self.current / "writing-plans/agents/openai.yaml"
        official.parent.mkdir()
        local.parent.mkdir()
        official.write_bytes(b"source: upstream")
        local.write_bytes(b"source: client")
        self.responses[ARCHIVE + COMMIT] = archive(COMMIT, {**FILES, name: b"source: upstream"})

        pin = json.loads(json.dumps(resolve_release(self.fetch, self.current)))
        local.write_bytes(b"source: other")
        self.assertEqual(resolve_release(self.fetch, self.current, pin), pin)
        official.write_bytes(b"source: changed")
        for saved in (None, pin):
            with self.subTest(resume=bool(saved)), self.assertRaises(ReleaseUnavailable):
                resolve_release(self.fetch, self.current, saved)

    def publish_newer(self):
        tag = "v7.2.0"
        commit = "b" * 40
        self.responses[API] = json.dumps(dict(
            FIXTURE["latest"], tag_name=tag, html_url=f"{REPO}/releases/tag/{tag}"
        )).encode()
        self.responses[REFS] = (
            f"001e# service=git-upload-pack\n0000003e{commit} refs/tags/{tag}\n0000"
        ).encode()
        self.responses[ARCHIVE + commit] = archive(
            commit, {**FILES, "brainstorming/guide.md": b"New"}
        )

    def test_new_release_on_next_run(self):
        resolve_release(self.fetch, [self.current])
        self.publish_newer()
        with self.assertRaisesRegex(ReleaseUnavailable, "v7.2.0"):
            resolve_release(self.fetch, [self.older, self.current])
        (self.current / "brainstorming/guide.md").write_bytes(b"New")
        pin = resolve_release(self.fetch, [self.current])
        self.assertEqual(pin["commit"], "b" * 40)

    def test_resume_original_pin(self):
        pin = resolve_release(self.fetch, [self.current])
        self.publish_newer()
        self.assertEqual(resolve_release(self.fetch, [self.current], pin), pin)
        self.responses.clear()
        self.assertEqual(resolve_release(self.fetch, [self.current], pin), pin)
        self.current.rename(self.current.with_name("moved"))
        with self.assertRaises(ReleaseUnavailable):
            resolve_release(self.fetch, [self.current], pin)

    def test_slow_stream_stops_even_when_reads_succeed(self):
        with patch("time.monotonic", side_effect=[0, 1000, 2000, 3000, 4000, 5000]):
            with self.assertRaises(ReleaseUnavailable):
                resolve_release(self.fetch, self.current)

    def test_interrupted_or_corrupt_download(self):
        for failure in (IncompleteRead(b"secret"), b"\x1f\x8b\x08\x00" + b"\x00" * 6 + b"\xff" * 20):
            self.responses[ARCHIVE + COMMIT] = failure
            with self.subTest(failure=failure), self.assertRaises(ReleaseUnavailable):
                resolve_release(self.fetch, [self.current])

    def test_can_pass_a_single_explicit_directory(self):
        for root in (self.current, str(self.current)):
            with self.subTest(root=root):
                self.assertEqual(resolve_release(self.fetch, root)["root"], str(root))

    def test_links_cannot_substitute_for_original_files(self):
        pin = resolve_release(self.fetch, [self.current])
        for path in (self.current, self.current.parent, self.current / "brainstorming",
                     self.current / "brainstorming/SKILL.md"):
            with self.subTest(path=path):
                moved = path.rename(self.older.parent / "moved")
                path.symlink_to(moved)
                try:
                    with self.assertRaises(ReleaseUnavailable):
                        resolve_release(self.fetch, [self.current])
                    with self.assertRaises(ReleaseUnavailable):
                        verify_release(pin, self.current)
                finally:
                    path.unlink()
                    moved.rename(path)

    def test_extra_instructions_and_incomplete_installations(self):
        (self.current / "writing-plans/other.md").write_bytes(b"Unreviewed")
        with self.assertRaises(ReleaseUnavailable):
            resolve_release(self.fetch, [self.current])
        (self.current / "writing-plans/other.md").unlink()
        (self.current / "writing-plans/SKILL.md").unlink()
        with self.assertRaises(ReleaseUnavailable):
            resolve_release(self.fetch, [self.current])
        (self.older / "brainstorming/guide.md").write_bytes(b"Guide")
        pin = resolve_release(self.fetch, [self.current, self.older.parent, self.older])
        self.assertEqual(pin["root"], str(self.older))

    def test_invalid_pin(self):
        pin = resolve_release(self.fetch, [self.current])
        for bad in (dict(pin, tag="main"), dict(pin, commit="bad"),
                    dict(pin, files_digest="bad"), dict(pin, checked_at=None), {}):
            with self.subTest(bad=bad), self.assertRaises(ReleaseUnavailable):
                resolve_release(self.fetch, [self.current], bad)

    def test_archive_must_contain_official_instructions(self):
        for files in ({"guide.md": b"Guide"}, {"brainstorming/SKILL.md": b"A" * (17 * 1024**2)}):
            with self.subTest(paths=list(files)):
                self.responses[ARCHIVE + COMMIT] = archive(COMMIT, files)
                root = Path(self.enterContext(tempfile.TemporaryDirectory()))
                for name, data in files.items():
                    path = root / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)
                with self.assertRaises(ReleaseUnavailable):
                    resolve_release(self.fetch, [root])

    def test_only_published_stable_release_from_obra(self):
        latest = FIXTURE["latest"]
        for release in (
            FIXTURE["preview"],
            dict(latest, draft=True),
            dict(latest, prerelease=True),
            dict(latest, published_at=None),
            dict(latest, html_url="https://github.com/fork/superpowers/releases/tag/v7.1.0"),
            dict(latest, html_url=REPO + "/releases/tag/v7.0.0"),
        ):
            self.responses[API] = json.dumps(release).encode()
            with self.subTest(release=release), self.assertRaises(ReleaseUnavailable):
                resolve_release(self.fetch, [self.current])

    def test_latest_redirect(self):
        self.responses[API] = HTTPError(API, 403, "rate limit", {}, None)
        latest = REPO + "/releases/latest"
        valid = FIXTURE["latest"]["html_url"]
        self.responses[latest] = HTTPError(latest, 302, "", {"Location": valid}, None)
        self.assertEqual(resolve_release(self.fetch, [self.current])["commit"], COMMIT)
        for location in (
            valid.replace("github.com", "github.com.example.org"),
            valid.replace("/obra/", "/fork/"),
            valid + "/../v7.1.0", valid + "?extra", valid + "-rc.1",
        ):
            self.responses[latest] = HTTPError(latest, 302, "", {"Location": location}, None)
            with self.subTest(location=location), self.assertRaises(ReleaseUnavailable):
                resolve_release(self.fetch, [self.current])

    def test_unavailable_source(self):
        self.responses[API] = self.responses[REPO + "/releases/latest"] = OSError("secret")
        with self.assertRaises(ReleaseUnavailable) as failure:
            resolve_release(self.fetch, [self.current])
        self.assertNotIn("secret", str(failure.exception))

    def test_invalid_or_incomplete_refs(self):
        refs = FIXTURE["refs"]
        for value in (refs.replace(COMMIT, "z" * 40), refs[:-6],
                      refs.replace("v7.1.0", "v7.0.0"), refs.split("0041")[0]):
            self.responses[REFS] = value.encode()
            with self.subTest(value=value), self.assertRaises(ReleaseUnavailable):
                resolve_release(self.fetch, [self.current])

    def test_mixed_or_modified_assets(self):
        pin = resolve_release(self.fetch, [self.current])
        target = self.current / "writing-plans/scripts/check.py"
        target.write_bytes(b"Modified")
        for root in (self.older, self.current):
            with self.subTest(root=root), self.assertRaises(ReleaseUnavailable):
                verify_release(pin, root)
        with self.assertRaises(ReleaseUnavailable):
            resolve_release(self.fetch, [self.older, self.current])
        with self.assertRaises(ReleaseUnavailable):
            resolve_release(self.fetch, [self.current], pin)
