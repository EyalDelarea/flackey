"""Keeps `checks` runs going when GitHub has no Mac runner to give, and says how a release ended.

    release_ci.py retry             re-run what never got a runner (rerun-unacquired.yml)
    release_ci.py notify            tell the owner a release was published, or that it stopped
    release_ci.py bump-failed VER   tell the owner the `release` workflow stopped before the tag
    release_ci.py guard             may this tag be published? (checks.yml, before signing and publishing)
    release_ci.py mac-passed SHA    did this commit of main pass on every Mac? (checks.yml)

GitHub cancels a job that waits 15 minutes for a hosted runner. Such a job has no steps, no runner and an
annotation saying it "was not acquired by Runner". Only that is retried. If anything else in the run
failed, timed out or was cancelled, the run is left as it is: `rerun-failed-jobs` would re-run the real
failure too, and a release must not get a second chance at a test it failed.

`retry` keeps no state: each call looks at the recent runs and re-runs those that are due, so a call that
is dropped or delayed costs time and nothing else. Standard library and `gh` only.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import urllib.parse
from datetime import UTC, datetime, timedelta

CHECKS = ".github/workflows/checks.yml"
UNACQUIRED = "was not acquired by Runner"
BOT = "github-actions[bot]"
TAG = re.compile(r"v(\d{1,9})\.(\d{1,9})\.(\d{1,9})", re.ASCII)

# How long and how many attempts a run gets: (hours since it started, attempts). GitHub emails the owner
# about every attempt that ends without a runner, re-runs by this script included, and a repo can't turn
# that off. So the number is small. Four covers an hour, and most starved jobs find a runner by then; `main`
# and pull requests stop there, since no required check runs on a Mac.
RELEASE_BUDGET = (24, 10)
OTHER_BUDGET = (6, 4)
# Minutes to leave after the first attempt, the second and so on; the last one repeats. Each attempt has
# already waited 15 minutes in GitHub's own queue. The first three re-runs come straight from the event at
# the end of the attempt before, because GitHub can run a schedule hours late. That event does fire after
# a re-run made with GITHUB_TOKEN, seen after two in a row; past three chained workflow_run levels GitHub
# promises nothing, so from there on the schedule takes over.
PAUSES = (0, 0, 0, 30, 60, 120)
# Most runs re-run by one call.
MAX_RERUNS = 3
# An annotation can appear a little after its job ends. Until then a job cancelled with no steps may still
# turn out to be one that never got a runner.
SETTLE = timedelta(minutes=10)
# How far back to look: the release budget, and a day to report how it ended.
LOOKBACK = timedelta(hours=48)

# The jobs a version bump may skip, by the names checks.yml gives them.
MAC_JOBS = {"pytest (macOS)", "Flackey installer (Apple Silicon)", "Flackey installer (Intel Mac)"}

OPEN = {"active", "wait", "retry"}


def release_assets(tag: str) -> set[str]:
    """Every file a finished release has (checks.yml, Publish)."""
    v = tag.removeprefix("v")
    signed = {"Flackey.pkg", "Flackey-Intel.pkg", "Flackey-Setup.exe",
              f"Flackey-{v}.zip", f"Flackey-{v}-intel.zip"}
    return (signed | {f"{name}.sig" for name in signed} | {"SHA256SUMS"}
            | {f"{name}.sha256" for name in ("Flackey.pkg", "Flackey-Intel.pkg", "Flackey-Setup.exe")})


# --- decisions: plain data in, no network -------------------------------------------------------------


def when(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp)


def kind(run: dict, repo: str) -> str | None:
    """`tag`, `main` or `pr`; None for a run this script leaves alone. A fork's run always is one: a fork
    can call its branch `main` or `v1.2.3`, so the name counts only with this repo as the source."""
    if (run.get("head_repository") or {}).get("full_name") != repo:
        return None
    if run["path"].split("@")[0] != CHECKS:
        return None
    if run["event"] == "push":
        if run["head_branch"] == "main":
            return "main"
        return "tag" if TAG.fullmatch(run["head_branch"] or "") else None
    return "pr" if run["event"] == "pull_request" else None


def never_started(job: dict) -> bool:
    return job["conclusion"] == "cancelled" and not job["steps"] and not job["runner_id"]


def job_state(job: dict, annotations: list[str]) -> str:
    if job["conclusion"] in ("success", "skipped", "neutral"):
        return "ok"
    if job["conclusion"] != "cancelled":
        return "failed"
    if never_started(job):
        return "unacquired" if any(UNACQUIRED in text for text in annotations) else "unexplained"
    return "cancelled"


def decide(run: dict, jobs: list[dict], annotations: dict[int, list[str]], *, release: bool,
           now: datetime) -> tuple[str, str]:
    """What to do with a run, and why. `active`, `wait` and `retry` are still open; `passed`, `failed`,
    `cancelled` and `exhausted` are how it ended."""
    if run["status"] != "completed":
        return "active", "still running"
    names: dict[str, list[str]] = {}
    for job in jobs:
        names.setdefault(job_state(job, annotations.get(job["id"], [])), []).append(job["name"])
    ended = max((when(j["completed_at"]) for j in jobs if j.get("completed_at")),
                default=when(run["updated_at"]))
    if "failed" in names:
        return "failed", "failed: " + ", ".join(names["failed"])
    if "cancelled" in names:
        return "cancelled", "cancelled: " + ", ".join(names["cancelled"])
    if "unexplained" in names:
        text = "cancelled before it started: " + ", ".join(names["unexplained"])
        return ("wait" if now - ended < SETTLE else "cancelled"), text
    if "unacquired" not in names:
        if run["conclusion"] == "success":
            return "passed", "every job passed"
        return ("cancelled" if run["conclusion"] == "cancelled" else "failed",
                f"the run ended as {run['conclusion']}")
    hours, attempts = RELEASE_BUDGET if release else OTHER_BUDGET
    waiting = "no runner for: " + ", ".join(names["unacquired"])
    if run["run_attempt"] >= attempts or now - when(run["created_at"]) >= timedelta(hours=hours):
        return "exhausted", f"{waiting} (gave up after {run['run_attempt']} attempts)"
    pause = PAUSES[min(run["run_attempt"], len(PAUSES)) - 1]
    if now - ended < timedelta(minutes=pause):
        return "wait", f"{waiting} (next attempt {pause} minutes after this one)"
    return "retry", waiting


def newest_per_ref(runs: list[dict]) -> list[dict]:
    """An older run of the same branch or tag is never re-run: it would test code that has been replaced,
    and by joining the concurrency group of checks.yml it could cancel the run that replaced it."""
    newest: dict[tuple[str, str], dict] = {}
    for run in runs:
        key = (run["event"], run["head_branch"])
        if key not in newest or run["run_number"] > newest[key]["run_number"]:
            newest[key] = run
    return list(newest.values())


def missing_assets(tag: str, release: dict | None) -> set[str]:
    release = release or {}
    have = {a["name"] for a in release.get("assets", []) if a["state"] == "uploaded" and a["size"]}
    want = release_assets(tag)
    if release.get("prerelease"):  # a tag that is not on main is published unsigned
        want = {name for name in want if not name.endswith(".sig")}
    return want - have


def guard(tag: str, sha: str, tag_sha: str | None, releases: list[dict], *,
          prerelease: bool) -> tuple[bool, list[int]]:
    """(mark it latest?, leftover drafts to delete), or SystemExit when the tag must not be published."""
    if not TAG.fullmatch(tag):
        raise SystemExit(f"{tag} is not a release tag")
    if tag_sha != sha:
        raise SystemExit(f"{tag} now points at {tag_sha}, not at {sha}, which this run built")
    drafts = []
    for release in releases:
        if release["tag_name"] != tag:
            continue
        if not release["draft"]:
            raise SystemExit(f"{tag} is already published; a published release is never replaced")
        if release["author"]["login"] != BOT:
            raise SystemExit(f"there is a draft of {tag} that a person made; publish or delete it first")
        drafts.append(release["id"])  # an earlier attempt that died between upload and publish
    # A release can now finish hours late, after a newer one: it must not become the site's download.
    newer = any(not r["draft"] and not r["prerelease"] and (m := TAG.fullmatch(r["tag_name"]))
                and version(m) > version(TAG.fullmatch(tag)) for r in releases)
    return not prerelease and not newer, drafts


def version(match: re.Match) -> tuple[int, ...]:
    return tuple(int(part) for part in match.groups())


# --- GitHub ---------------------------------------------------------------------------------------------


class GitHub:
    def __init__(self, repo: str):
        self.repo = repo

    def call(self, path: str, *args: str):
        done = subprocess.run(["gh", "api", f"repos/{self.repo}/{path}", *args], check=True,
                              stdout=subprocess.PIPE, encoding="utf-8")
        return json.loads(done.stdout) if done.stdout.strip() else None

    def pages(self, path: str, key: str | None = None) -> list[dict]:
        pages = self.call(path, "--paginate", "--slurp")
        return [item for page in pages for item in (page[key] if key else page)]

    def runs(self, event: str, since: datetime) -> list[dict]:
        # One event per query, so no number of pull requests can push a release off the list.
        query = urllib.parse.urlencode({"event": event, "per_page": 100,
                                        "created": f">={since:%Y-%m-%dT%H:%M:%SZ}"})
        return self.pages(f"actions/workflows/checks.yml/runs?{query}", "workflow_runs")

    def verdict(self, run: dict, *, release: bool, now: datetime) -> tuple[str, str]:
        if run["status"] != "completed":
            return decide(run, [], {}, release=release, now=now)
        jobs = self.pages(f"actions/runs/{run['id']}/jobs?per_page=100", "jobs")
        notes = {j["id"]: [a["message"] or "" for a in self.call(f"check-runs/{j['id']}/annotations")]
                 for j in jobs if never_started(j)}
        return decide(run, jobs, notes, release=release, now=now)

    def published(self, tag: str) -> dict | None:
        return next((r for r in self.pages("releases?per_page=100")
                     if r["tag_name"] == tag and not r["draft"]), None)

    def mac_passed(self, sha: str) -> bool:
        """Did every Mac job pass in main's own `checks` run of this commit? Skipped is not passed."""
        query = urllib.parse.urlencode({"event": "push", "branch": "main", "head_sha": sha, "per_page": 100})
        runs = [r for r in self.pages(f"actions/workflows/checks.yml/runs?{query}", "workflow_runs")
                if kind(r, self.repo) == "main" and r["head_sha"] == sha]
        if not runs:
            return False
        newest = max(runs, key=lambda r: r["run_number"])
        jobs = self.pages(f"actions/runs/{newest['id']}/jobs?per_page=100", "jobs")
        return MAC_JOBS <= {j["name"] for j in jobs if j["conclusion"] == "success"}

    def tag_sha(self, tag: str) -> str | None:
        """The commit a tag points at now; None if the tag is gone."""
        refs = self.call(f"git/matching-refs/tags/{tag}")
        target = next((r["object"] for r in refs if r["ref"] == f"refs/tags/{tag}"), None)
        while target and target["type"] == "tag":
            target = self.call(f"git/tags/{target['sha']}")["object"]
        return target and target["sha"]

    def is_head(self, run: dict, what: str) -> bool:
        """Is the run's commit still the tip of its tag, of main, or of an open pull request?"""
        if what == "tag":
            return self.tag_sha(run["head_branch"]) == run["head_sha"]
        if what == "main":
            return self.call("git/ref/heads/main")["object"]["sha"] == run["head_sha"]
        return any(pr["head"]["sha"] == run["head_sha"] for pr in self.pulls_from(run["head_branch"], "open"))

    def pulls_from(self, branch: str, state: str) -> list[dict]:
        head = urllib.parse.quote(f"{self.repo.split('/')[0]}:{branch}", safe="")
        return self.call(f"pulls?head={head}&state={state}&per_page=100")

    def rerun(self, run: dict) -> None:
        """Re-run, unless someone or something got there first."""
        path = f"actions/runs/{run['id']}"

        def untouched() -> bool:
            now = self.call(path)
            return now["status"] == "completed" and now["run_attempt"] == run["run_attempt"]

        if not untouched():
            return
        try:
            self.call(f"{path}/rerun-failed-jobs", "--method", "POST")
        except subprocess.CalledProcessError:
            if untouched():
                raise

    def release_pr(self, tag: str, sha: str | None) -> int | None:
        """The pull request to report on: the version bump, else one that contains the tagged commit."""
        pulls = self.pulls_from(f"release/{tag}", "all")
        if not pulls and sha:
            pulls = [p for p in self.call(f"commits/{sha}/pulls")
                     if p["merged_at"] or (p["head"]["repo"] or {}).get("full_name") == self.repo]
        return pulls[0]["number"] if pulls else None

    def comment_once(self, tag: str, sha: str | None, marker: str, text: str) -> None:
        number = self.release_pr(tag, sha)
        if number is None:
            print(f"::warning::no pull request to report {tag} on: {text}")
            return
        marker = f"<!-- flackey-release {marker} -->"
        # Only the bot's own comments count, so nobody else can write the marker and silence a report.
        if any(c["user"]["login"] == BOT and marker in c["body"]
               for c in self.pages(f"issues/{number}/comments?per_page=100")):
            return
        owner = self.repo.split("/")[0]
        self.call(f"issues/{number}/comments", "--method", "POST", "-f", f"body=@{owner} {text}\n\n{marker}")
        print(f"reported {tag} on #{number}")


# --- commands -------------------------------------------------------------------------------------------


def current_releases(gh: GitHub, now: datetime) -> list[dict]:
    pushes = [r for r in gh.runs("push", now - LOOKBACK) if kind(r, gh.repo) == "tag"]
    return [r for r in newest_per_ref(pushes) if gh.is_head(r, "tag")]


def retry(gh: GitHub, now: datetime) -> None:
    due, release_open = [], False
    for run in current_releases(gh, now):
        # Published already: this is a "Re-run all jobs" afterwards. The guard would refuse its result, so it
        # gets no more Macs and holds nobody up.
        if gh.published(run["head_branch"]):
            print(f"{run['head_branch']} is published: nothing to re-run")
            continue
        action, why = gh.verdict(run, release=True, now=now)
        print(f"{run['head_branch']} run {run['id']} attempt {run['run_attempt']}: {action}, {why}")
        release_open |= action in OPEN
        if action == "retry":
            due.append(run)
    if release_open:
        print("a release is under way: main and pull requests leave the Mac runners to it")
    else:
        others = [r for event in ("push", "pull_request")
                  for r in gh.runs(event, now - timedelta(hours=OTHER_BUDGET[0]))
                  if kind(r, gh.repo) in ("main", "pr")]
        for run in newest_per_ref(others):
            if run["status"] != "completed" or run["conclusion"] == "success":
                continue
            action, why = gh.verdict(run, release=False, now=now)
            print(f"{run['head_branch']} run {run['id']} attempt {run['run_attempt']}: {action}, {why}")
            if action == "retry" and gh.is_head(run, kind(run, gh.repo)):
                due.append(run)
    for run in due[:MAX_RERUNS]:
        print(f"re-running {run['id']}")
        gh.rerun(run)


def notify(gh: GitHub, now: datetime) -> None:
    for run in current_releases(gh, now):
        action, why = gh.verdict(run, release=True, now=now)
        if action in OPEN:
            continue
        tag, sha = run["head_branch"], run["head_sha"]
        release = gh.published(tag)
        missing = missing_assets(tag, release)
        if release and not missing:
            gh.comment_once(tag, sha, f"{tag} {run['id']} published",
                            f"**{tag} is published**, with all its files: {release['html_url']}")
            continue
        if release:
            why = f"the release is public but lacks {', '.join(sorted(missing))}"
        elif action == "passed":
            why = "the run passed but there is no release"
        state = "needs attention" if release else "was not published"
        gh.comment_once(tag, sha, f"{tag} {run['id']} attempt {run['run_attempt']} stopped",
                        f"**{tag} {state}**: {why}. It will not be retried automatically. "
                        f"What to do is in docs/RELEASING.md. {run['html_url']}")


def bump_failed(gh: GitHub, raw: str) -> None:
    tag = "v" + raw.removeprefix("v")
    # With the tag there, either the version was already released (nothing stopped) or `notify` reports it.
    if not TAG.fullmatch(tag) or gh.tag_sha(tag):
        return
    run = os.environ["GITHUB_RUN_ID"]
    # Without a bump pull request yet, the comment goes to the last one merged into main.
    gh.comment_once(tag, os.environ["GITHUB_SHA"], f"{tag} {run} attempt {os.environ['GITHUB_RUN_ATTEMPT']} stopped",
                    f"**The `release` workflow for {tag} stopped** before it pushed the tag, so nothing "
                    f"was built. The run says why. If the version bump's pull request was only slow to "
                    f"merge, run the workflow again with the same version once it has. https://github.com/{gh.repo}/actions/runs/{run}")


def check_guard(gh: GitHub) -> None:
    tag, sha = os.environ["GITHUB_REF_NAME"], os.environ["GITHUB_SHA"]
    latest, drafts = guard(tag, sha, gh.tag_sha(tag), gh.pages("releases?per_page=100"),
                           prerelease=os.environ["PRERELEASE"] != "false")
    for draft in drafts:
        print(f"deleting draft {draft}, left by an attempt that did not finish")
        gh.call(f"releases/{draft}", "--method", "DELETE")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write(f"latest={'true' if latest else 'false'}\n")


def main(argv: list[str]) -> None:
    gh, now = GitHub(os.environ["GH_REPO"]), datetime.now(UTC)
    match argv:
        case ["retry" | "notify" as command]:
            try:
                (retry if command == "retry" else notify)(gh, now)
            except subprocess.CalledProcessError as exc:
                # The schedule tries again in minutes, and a red run would email the owner every time GitHub's
                # API has a bad spell. The same trouble at the end of a `checks` run does go red.
                if os.environ.get("GITHUB_EVENT_NAME") != "schedule":
                    raise
                print(f"::warning::GitHub's API refused a call, the next run tries again: {exc}")
        case ["bump-failed", version_input]:
            bump_failed(gh, version_input)
        case ["mac-passed", sha]:
            try:
                passed = gh.mac_passed(sha)
            except Exception as exc:  # noqa: BLE001 -- doubt means a full build, never a skipped one
                print(f"could not tell, so not passed: {exc}", file=sys.stderr)
                passed = False
            print("true" if passed else "false")
        case ["guard"]:
            check_guard(gh)
        case _:
            raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
