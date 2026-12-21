import subprocess
from pathlib import Path


def sample_preview():
    return {
        "key": "DEMO-123",
        "source": "synthetic",
        "spec": "Preserve the order of records.",
        "checks": [{
            "id": "unit",
            "required": True,
            "repo": "provider",
            "argv": ["python3", "-B", "-m", "unittest"],
            "cwd": ".",
            "isolation": ["isolate"],
            "expected": 0,
            "combinations": [],
        }],
        "criteria": ["Stable order"],
        "repos": [
            {"name": name, "root": name, "ref": "main", "base": sha * 40, "issue": "DEMO-123"}
            for name, sha in [("provider", "a"), ("consumer", "b")]
        ],
        "models": {"claude": "model-a", "codex": "model-b"},
        "effort": {"claude": "high", "codex": "high"},
        "phase": "awaiting_approval",
        "superpowers": {"tag": "v7.1.0", "commit": "f" * 40},
    }


def repo_pair(folder, names=("provider", "consumer")):
    repos = []
    for name in names:
        origin = Path(folder) / (name + " origin")
        root = Path(folder) / (name + " checkout")
        subprocess.run(["git", "init", "-q", "-b", "main", origin], check=True)
        (origin / ".gitignore").write_text(".claude/worktrees/\n.pytest_cache/\ngenerated.py\n")
        (origin / "example").write_text(name)
        subprocess.run(["git", "add", "."], cwd=origin, check=True)
        subprocess.run([
            "git", "-c", "user.name=Tester", "-c", "user.email=test@example.invalid",
            "commit", "-qm", "Initial commit",
        ], cwd=origin, check=True)
        subprocess.run(["git", "clone", "-q", origin, root], check=True)
        base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
        repos.append(dict(name=name, root=str(root), ref="origin/main", base=base, issue="DEMO-123"))
    return repos
