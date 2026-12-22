"""The Mac jobs are skipped on a commit only when it is provably nothing but a version bump. A wrong `true`
leaves code untested on macOS until the tag; a wrong `false` costs a build."""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / ".github" / "scripts" / "bump_only.py"
spec = importlib.util.spec_from_file_location("bump_only", SCRIPT)
bump = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bump)

INIT = "src/flackey/__init__.py"


def tree(version: str) -> dict[str, bytes]:
    v = version.encode()
    return {
        "pyproject.toml": b'[project]\nname = "flackey"\nversion = "' + v + b'"\nrequires-python = ">=3.12"\n',
        INIT: b'__version__ = "' + v + b'"\n',
        "uv.lock": (b'[[package]]\nname = "fastapi"\nversion = "1.2.3"\n\n'
                    b'[[package]]\nname = "flackey"\nversion = "' + v + b'"\n'),
    }


def test_a_bump_is_recognised():
    assert bump.is_bump(tree("0.8.5"), tree("0.8.6"))
    assert bump.is_bump(tree("0.9.9"), tree("0.10.0"))


@pytest.mark.parametrize("path, old, new", [
    ("pyproject.toml", b">=3.12", b">=3.13"),
    ("uv.lock", b"1.2.3", b"1.2.4"),
    (INIT, b"\n", b"\nimport os\n"),
    (INIT, b"\n", b"\r\n"),
    (INIT, b"\n", b""),
    (INIT, b"0.8.6", b"0.8.7"),
    (INIT, b"0.8.6", b"0.8.06"),
    ("pyproject.toml", b"[project]\n", b'[project]\nversion = "0.8.6"\n'),
])
def test_anything_beside_the_version_is_not_a_bump(path, old, new):
    after = tree("0.8.6")
    after[path] = after[path].replace(old, new)
    assert after != tree("0.8.6")
    assert not bump.is_bump(tree("0.8.5"), after)


def test_the_version_must_go_up_and_start_in_agreement():
    assert not bump.is_bump(tree("0.8.6"), tree("0.8.5"))
    assert not bump.is_bump(tree("0.8.6"), tree("0.8.6"))
    assert not bump.is_bump(tree("0.8.5") | {INIT: tree("0.8.4")[INIT]}, tree("0.8.6"))


def test_the_three_files_are_all_needed():
    before, after = tree("0.8.5"), tree("0.8.6")
    del before[INIT], after[INIT]
    assert not bump.is_bump(before, after)


def test_the_real_files_have_the_version_where_the_script_looks():
    """If one of them changes shape, bumps would quietly stop being recognised."""
    found = {bump.version_in(path, (ROOT / path).read_bytes().replace(b"\r\n", b"\n"))
             for path in bump.VERSION_LINES}
    assert len(found) == 1 and None not in found


class Repo:
    def __init__(self, path: Path):
        self.path = path
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str) -> str:
        config = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.autocrlf=false",
                  "-c", "commit.gpgsign=false"]
        return subprocess.run(["git", *config, *args], cwd=self.path, check=True, capture_output=True,
                              text=True).stdout.strip()

    def commit(self, files: dict[str, bytes]) -> str:
        for name, content in files.items():
            (self.path / name).parent.mkdir(parents=True, exist_ok=True)
            (self.path / name).write_bytes(content)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "release: v0.8.6")
        return self.git("rev-parse", "HEAD")

    def answer(self, base: str, head: str = "HEAD") -> str:
        return subprocess.run([sys.executable, "-I", str(SCRIPT), base, head], cwd=self.path, check=True,
                              capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path) -> Repo:
    return Repo(tmp_path)


def test_a_bump_pushed_to_main(repo):
    before = repo.commit(tree("0.8.5") | {"app.py": b"1\n"})
    repo.commit(tree("0.8.6"))
    assert repo.answer(before) == "true"


def test_a_bump_pull_requests_merge_commit(repo):
    """What GitHub checks out for a pull request: main may have moved on since the branch was cut."""
    repo.commit(tree("0.8.5") | {"app.py": b"1\n"})
    repo.git("checkout", "-q", "-b", "release/v0.8.6")
    repo.commit(tree("0.8.6"))
    repo.git("checkout", "-q", "main")
    repo.commit({"app.py": b"2\n"})
    repo.git("merge", "-q", "--no-ff", "-m", "merge", "release/v0.8.6")
    assert repo.answer("HEAD^1") == "true"


def test_a_bump_that_carries_another_file(repo):
    before = repo.commit(tree("0.8.5") | {"app.py": b"1\n"})
    repo.commit(tree("0.8.6") | {"app.py": b"2\n"})
    assert repo.answer(before) == "false"


def test_a_bump_that_adds_a_file(repo):
    before = repo.commit(tree("0.8.5"))
    repo.commit(tree("0.8.6") | {"new.py": b""})
    assert repo.answer(before) == "false"


def test_a_push_of_a_change_and_a_bump(repo):
    """Only the last commit is a bump; the push is not."""
    before = repo.commit(tree("0.8.5") | {"app.py": b"1\n"})
    repo.commit({"app.py": b"2\n"})
    repo.commit(tree("0.8.6"))
    assert repo.answer(before) == "false"


def test_a_bump_that_changes_a_mode(repo):
    before = repo.commit(tree("0.8.5"))
    for path, content in tree("0.8.6").items():
        (repo.path / path).write_bytes(content)
    repo.git("add", "-A")
    repo.git("update-index", "--chmod=+x", INIT)
    repo.git("commit", "-q", "-m", "release: v0.8.6")
    assert repo.answer(before) == "false"


@pytest.mark.parametrize("base", ["0" * 40, "1" * 40, "nonsense", ""])
def test_an_unknown_base_is_not_a_bump(repo, base):
    repo.commit(tree("0.8.5"))
    repo.commit(tree("0.8.6"))
    assert repo.answer(base) == "false"
