"""Is this commit nothing but a version bump? Prints `true` or `false`.

    bump_only.py BASE HEAD

checks.yml skips the Mac jobs on the release PR and on its merge to main when this says `true` and the
commit below the bump passed them; the tag right after it runs them all again. It works from the bytes in git, not from titles,
branch names or authors: BASE must be HEAD's first parent, exactly the three version files may differ,
and rewriting the version line in BASE's copy must reproduce HEAD's copy byte for byte. Anything else,
an error included, is `false`, which means a full build.
"""
from __future__ import annotations

import re
import subprocess
import sys

NUMBER = rb"(\d+)\.(\d+)\.(\d+)"
# File -> the one line that carries the version, as (before)(version)(after).
VERSION_LINES = {
    "pyproject.toml": re.compile(rb'^(version = ")' + NUMBER + rb'(")$', re.MULTILINE),
    "src/flackey/__init__.py": re.compile(rb'^(__version__ = ")' + NUMBER + rb'(")$', re.MULTILINE),
    "uv.lock": re.compile(rb'^(name = "flackey"\nversion = ")' + NUMBER + rb'(")$', re.MULTILINE),
}


def git(*args: str) -> bytes:
    return subprocess.run(["git", *args], check=True, stdout=subprocess.PIPE).stdout


def version_in(path: str, content: bytes) -> tuple[int, ...] | None:
    """The version in `content`, or None unless exactly one line carries it."""
    found = VERSION_LINES[path].findall(content)
    return tuple(int(part) for part in found[0][1:4]) if len(found) == 1 else None


def is_bump(before: dict[str, bytes], after: dict[str, bytes]) -> bool:
    """`before` and `after` hold the changed files' contents."""
    if set(before) != set(VERSION_LINES) or set(after) != set(VERSION_LINES):
        return False
    old = {version_in(path, content) for path, content in before.items()}
    new = {version_in(path, content) for path, content in after.items()}
    if len(old) != 1 or len(new) != 1 or None in old | new:
        return False
    (old_version,), (new_version,) = old, new
    if new_version <= old_version:
        return False
    number = b".".join(str(part).encode() for part in new_version)
    return all(
        VERSION_LINES[path].sub(lambda m: m[1] + number + m[5], content) == after[path]
        for path, content in before.items()
    )


def changed_files(base: str, head: str) -> list[str] | None:
    """Paths that differ, or None if any changed other than in content (added, deleted, renamed, a new
    mode, a symlink)."""
    fields = git("diff-tree", "-r", "-z", "--no-renames", base, head).decode().split("\0")[:-1]
    paths = []
    for meta, path in zip(fields[::2], fields[1::2], strict=True):
        old_mode, new_mode, _, _, status = meta.removeprefix(":").split(" ")
        if status != "M" or old_mode != "100644" or new_mode != "100644":
            return None
        paths.append(path)
    return paths


def bump_only(base: str, head: str) -> bool:
    if git("rev-parse", f"{head}^1").strip() != git("rev-parse", f"{base}^{{commit}}").strip():
        return False  # more than one commit since BASE, or a history that was rewritten
    paths = changed_files(base, head)
    if paths is None or set(paths) != set(VERSION_LINES):
        return False
    return is_bump({p: git("show", f"{base}:{p}") for p in paths},
                   {p: git("show", f"{head}:{p}") for p in paths})


if __name__ == "__main__":
    try:
        result = bump_only(sys.argv[1], sys.argv[2])
    except Exception as exc:  # noqa: BLE001 -- doubt means a full build, never a skipped one
        print(f"could not tell, so not a bump: {exc}", file=sys.stderr)
        result = False
    print("true" if result else "false")
