"""Which `checks` runs are re-run after GitHub had no runner for them, and when a tag may be published."""
from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
spec = importlib.util.spec_from_file_location("release_ci", ROOT / ".github" / "scripts" / "release_ci.py")
ci = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci)

REPO = "EyalDelarea/flackey"
T0 = ci.when("2026-12-22T16:00:00Z")
NO_RUNNER = "The job was not acquired by Runner of type hosted even after multiple attempts"
SHA = "a" * 40


def stamp(moment) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def run(**changes) -> dict:
    return {"id": 1, "event": "push", "head_branch": "v0.8.7", "path": ".github/workflows/checks.yml",
            "head_sha": SHA, "run_attempt": 1, "run_number": 10, "status": "completed",
            "conclusion": "cancelled", "created_at": stamp(T0), "updated_at": stamp(T0),
            "head_repository": {"full_name": REPO}, "html_url": "https://example.com/run"} | changes


def job(conclusion="success", *, id=1, name="job", started=True, notes=(), ended=T0) -> dict:
    return {"id": id, "name": name, "conclusion": conclusion, "completed_at": stamp(ended),
            "steps": [{"name": "s"}] if started else [], "runner_id": 7 if started else 0,
            "annotations": list(notes)}


def unacquired(**kw) -> dict:
    return job("cancelled", started=False, notes=[NO_RUNNER], **kw)


def decide(a_run, jobs, now=T0, release=True) -> str:
    return ci.decide(a_run, jobs, {j["id"]: j["annotations"] for j in jobs}, release=release, now=now)[0]


# --- real runs -----------------------------------------------------------------------------------------

RECORDED = json.loads((ROOT / "tests" / "fixtures" / "ci_runs.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", RECORDED, ids=lambda c: c["what"])
def test_recorded_runs(case):
    ended = ci.when(case["run"]["updated_at"])
    assert decide(case["run"], case["jobs"], now=ended + timedelta(hours=3)) == case["expect"]


# --- one run ------------------------------------------------------------------------------------------

def test_a_real_failure_is_final_even_beside_a_job_that_never_got_a_runner():
    """`rerun-failed-jobs` would re-run both."""
    assert decide(run(), [unacquired(id=1), job("failure", id=2)]) == "failed"
    assert decide(run(), [unacquired(id=1), job("timed_out", id=2)]) == "failed"
    assert decide(run(), [unacquired(id=1), job("cancelled", id=2)]) == "cancelled"


def test_a_conclusion_this_script_does_not_know_is_a_failure():
    assert decide(run(), [unacquired(id=1), job("something_new", id=2)]) == "failed"


def test_a_job_that_started_is_never_retried_whatever_its_annotations_say():
    """A workflow can print any annotation it likes."""
    assert decide(run(), [job("cancelled", notes=[NO_RUNNER])]) == "cancelled"
    assert decide(run(), [job("failure", notes=[NO_RUNNER])]) == "failed"


def test_a_person_cancelling_a_queued_job_stops_the_retries():
    jobs = [job("cancelled", started=False, notes=["The run was canceled by @someone."])]
    assert decide(run(), jobs, T0 + timedelta(minutes=1)) == "wait"  # the annotation may still be on its way
    assert decide(run(), jobs, T0 + timedelta(minutes=11)) == "cancelled"


def test_a_run_with_no_jobs_is_never_passed():
    assert decide(run(conclusion="startup_failure"), []) == "failed"
    assert decide(run(conclusion="cancelled"), []) == "cancelled"


@pytest.mark.parametrize("attempt, minutes", [(4, 30), (5, 60), (6, 120), (9, 120)])
def test_later_attempts_are_further_and_further_apart(attempt, minutes):
    late = T0 + timedelta(hours=10)
    jobs, due = [unacquired(ended=late)], late + timedelta(minutes=minutes)
    assert decide(run(run_attempt=attempt), jobs, due - timedelta(seconds=1)) == "wait"
    assert decide(run(run_attempt=attempt), jobs, due) == "retry"


@pytest.mark.parametrize("attempt", [1, 2, 3])
@pytest.mark.parametrize("release", [True, False])
def test_the_first_reruns_need_no_schedule(attempt, release):
    """The event at the end of a run gets one look at it, seconds later: "wait" would leave it to a schedule
    that GitHub can run hours late."""
    assert decide(run(run_attempt=attempt), [unacquired()], T0 + timedelta(seconds=3), release) == "retry"


def test_retries_stop():
    late = T0 + timedelta(hours=5)
    assert decide(run(run_attempt=10), [unacquired()], late) == "exhausted"
    assert decide(run(run_attempt=2), [unacquired()], T0 + timedelta(hours=24)) == "exhausted"
    assert decide(run(run_attempt=3), [unacquired()], late, release=False) == "retry"
    assert decide(run(run_attempt=4), [unacquired()], late, release=False) == "exhausted"
    assert decide(run(run_attempt=2), [unacquired()], T0 + timedelta(hours=6), release=False) == "exhausted"


def test_a_starved_release_is_tried_for_hours_in_ten_emails_at_most():
    """Every attempt that finds no Mac is an email to the owner."""
    now, attempt = T0, 1
    while True:
        now += timedelta(minutes=15)  # GitHub gives up on the queued job
        a_run, jobs = run(run_attempt=attempt), [unacquired(ended=now)]
        while (action := decide(a_run, jobs, now)) == "wait":
            now += timedelta(minutes=10)
        if action != "retry":
            break
        attempt += 1
    assert action == "exhausted" and attempt <= 10
    assert timedelta(hours=8) < now - T0 < timedelta(hours=24)


@pytest.mark.parametrize("changes, expected", [
    ({}, "tag"),
    ({"head_branch": "main"}, "main"),
    ({"head_branch": "fix/x", "event": "pull_request"}, "pr"),
    ({"head_branch": "v0.8.7", "event": "pull_request"}, "pr"),
    ({"head_repository": {"full_name": "someone/flackey"}}, None),
    ({"head_repository": {"full_name": "someone/flackey"}, "event": "pull_request"}, None),
    ({"head_repository": None}, None),
    ({"path": ".github/workflows/other.yml"}, None),
    ({"event": "schedule", "head_branch": "main"}, None),
    ({"head_branch": "v0.8.7-rc1"}, None),
])
def test_what_a_run_is(changes, expected):
    assert ci.kind(run(**changes), REPO) == expected


# --- a whole call, against a pretend GitHub --------------------------------------------------------------

class Fake(ci.GitHub):
    def __init__(self, runs, jobs, *, tags=None, main=SHA, pulls=(), releases=(), comments=()):
        super().__init__(REPO)
        self.all_runs = {r["id"]: r for r in runs}
        self.jobs, self.tags, self.main = jobs, {"v0.8.7": SHA} if tags is None else tags, main
        self.pull_list, self.releases, self.comments = list(pulls), list(releases), list(comments)
        self.reruns, self.fail_rerun, self.commit_pulls = [], None, []

    def pages(self, path, key=None):
        if path.startswith("actions/workflows/checks.yml/runs"):
            event = re.search(r"event=(\w+)", path)[1]
            return [r for r in self.all_runs.values() if r["event"] == event]
        if m := re.match(r"actions/runs/(\d+)/jobs", path):
            return self.jobs[int(m[1])]
        if path.startswith("releases"):
            return self.releases
        if path.startswith("issues/"):
            return self.comments
        raise AssertionError(path)

    def call(self, path, *args):
        if m := re.fullmatch(r"check-runs/(\d+)/annotations", path):
            return [{"message": t} for js in self.jobs.values() for j in js if j["id"] == int(m[1])
                    for t in j["annotations"]]
        if m := re.fullmatch(r"actions/runs/(\d+)", path):
            return self.all_runs[int(m[1])]
        if m := re.fullmatch(r"actions/runs/(\d+)/rerun-failed-jobs", path):
            if self.fail_rerun:
                self.fail_rerun(self.all_runs[int(m[1])])
                raise subprocess.CalledProcessError(1, "gh")
            return self.reruns.append(int(m[1]))
        if m := re.fullmatch(r"git/matching-refs/tags/(.+)", path):
            return [{"ref": f"refs/tags/{t}", "object": {"type": "commit", "sha": s}}
                    for t, s in self.tags.items() if t.startswith(m[1])]
        if path == "git/ref/heads/main":
            return {"object": {"sha": self.main}}
        if m := re.fullmatch(r"pulls\?head=EyalDelarea%3A(.+)&state=(\w+)&per_page=100", path):
            return [p for p in self.pull_list if p["branch"] == m[1].replace("%2F", "/")
                    and m[2] in ("all", p["state"])]
        if re.fullmatch(r"commits/\w+/pulls", path):
            return self.commit_pulls
        if re.fullmatch(r"issues/322/comments", path):
            return self.comments.append({"user": {"login": ci.BOT}, "body": args[-1].removeprefix("body=")})
        raise AssertionError(path)


MAIN = {"id": 2, "head_branch": "main"}
BUMP_PR = {"number": 322, "branch": "release/v0.8.7", "state": "closed", "head": {"sha": SHA}}


def test_a_release_without_a_mac_is_rerun():
    gh = Fake([run()], {1: [job(id=5), unacquired(id=6)]})
    ci.retry(gh, T0)
    assert gh.reruns == [1]


def test_a_release_goes_first():
    """While a tag is still waiting for a Mac, main and pull requests don't queue for the same ones."""
    runs, jobs = [run(status="in_progress", conclusion=None), run(**MAIN)], {2: [unacquired(id=6)]}
    gh = Fake(runs, jobs)
    ci.retry(gh, T0)
    assert gh.reruns == []
    gh = Fake([run(conclusion="success"), runs[1]], jobs | {1: [job(id=5)]})
    ci.retry(gh, T0)
    assert gh.reruns == [2]


@pytest.mark.parametrize("state", [{}, {"status": "in_progress", "conclusion": None}])
def test_a_published_release_is_not_rerun_and_holds_nobody_up(state):
    """Someone pressed "Re-run all jobs" after it was published, and a job found no runner."""
    gh = Fake([run(**state), run(**MAIN)], {1: [unacquired(id=5)], 2: [unacquired(id=6)]},
              releases=[published()])
    ci.retry(gh, T0)
    assert gh.reruns == [2]
    gh.releases[0]["draft"] = True
    ci.retry(gh, T0)
    assert 2 not in gh.reruns[1:]


MACS = [job(id=i, name=name) for i, name in enumerate(sorted(ci.MAC_JOBS))]


@pytest.mark.parametrize("change, passed", [
    (lambda jobs: jobs, True),
    (lambda jobs: jobs[1:], False),
    (lambda jobs: [*jobs[1:], unacquired(id=9, name=jobs[0]["name"])], False),
    (lambda jobs: [*jobs[1:], job("failure", id=9, name=jobs[0]["name"])], False),
    (lambda jobs: [*jobs[1:], job("skipped", id=9, name=jobs[0]["name"])], False),
    (lambda jobs: [*jobs[1:], job(None, id=9, name=jobs[0]["name"])], False),
])
def test_a_bump_may_skip_the_macs_only_if_the_commit_below_passed_on_all_of_them(change, passed):
    gh = Fake([run(**MAIN)], {2: change(MACS)})
    assert gh.mac_passed(SHA) is passed


def test_only_mains_own_run_of_that_very_commit_counts():
    fork = {"head_repository": {"full_name": "someone/flackey"}}
    for other in ({"head_sha": "b" * 40}, fork, {"head_branch": "v0.8.7"}):
        assert not Fake([run(**MAIN | other)], {2: MACS}).mac_passed(SHA)
    assert not Fake([], {}).mac_passed(SHA)


def test_not_knowing_whether_the_macs_passed_means_no(monkeypatch, capsys):
    def refuse(gh, sha):
        raise subprocess.CalledProcessError(1, "gh")
    monkeypatch.setattr(ci.GitHub, "mac_passed", refuse)
    monkeypatch.setenv("GH_REPO", REPO)
    ci.main(["mac-passed", SHA])
    assert capsys.readouterr().out == "false\n"


def test_the_mac_jobs_go_by_the_names_in_the_workflow():
    jobs = load("checks.yml")["jobs"].values()
    assert {j["name"] for j in jobs if str(j["runs-on"]).startswith("macos")} == ci.MAC_JOBS


def test_only_the_newest_run_of_a_branch_is_rerun_and_only_at_its_tip():
    old, new = run(**MAIN), run(id=3, head_branch="main", run_number=11, status="queued", conclusion=None)
    gh = Fake([old, new], {2: [unacquired(id=6)]})
    ci.retry(gh, T0)
    assert gh.reruns == []
    gh = Fake([old], {2: [unacquired(id=6)]}, main="b" * 40)
    ci.retry(gh, T0)
    assert gh.reruns == []


@pytest.mark.parametrize("state, sha, reruns", [("open", SHA, [4]), ("open", "b" * 40, []), ("closed", SHA, [])])
def test_a_pull_request_is_rerun_while_it_is_open_and_unchanged(state, sha, reruns):
    pr = {"number": 9, "branch": "fix/x", "state": state, "head": {"sha": sha}}
    gh = Fake([run(id=4, event="pull_request", head_branch="fix/x")], {4: [unacquired(id=6)]}, pulls=[pr])
    ci.retry(gh, T0)
    assert gh.reruns == reruns


@pytest.mark.parametrize("tags", [{}, {"v0.8.7": "b" * 40}, {"v0.8.70": SHA}])
def test_a_tag_that_was_moved_or_deleted_is_neither_rerun_nor_reported(tags):
    gh = Fake([run()], {1: [unacquired(id=6)]}, tags=tags, pulls=[BUMP_PR])
    ci.retry(gh, T0)
    ci.notify(gh, T0 + timedelta(hours=30))
    assert gh.reruns == [] and gh.comments == []


def test_one_call_reruns_a_few_runs_at_most():
    runs = [run(id=i, event="pull_request", head_branch=f"b{i}") for i in range(10, 20)]
    pulls = [{"number": i, "branch": f"b{i}", "state": "open", "head": {"sha": SHA}} for i in range(10, 20)]
    gh = Fake(runs, {r["id"]: [unacquired(id=6)] for r in runs}, pulls=pulls)
    ci.retry(gh, T0)
    assert len(gh.reruns) == ci.MAX_RERUNS


def test_a_run_that_someone_else_reran_first_is_left_alone():
    gh = Fake([run()], {1: [unacquired(id=6)]})
    gh.fail_rerun = lambda live: gh.all_runs.update({1: live | {"run_attempt": 2, "status": "queued"}})
    ci.retry(gh, T0)
    gh = Fake([run()], {1: [unacquired(id=6)]})
    gh.fail_rerun = lambda live: None
    with pytest.raises(subprocess.CalledProcessError):
        ci.retry(gh, T0)


def test_an_api_error_turns_only_an_unscheduled_run_red(monkeypatch, capsys):
    def refuse(gh, now):
        raise subprocess.CalledProcessError(1, "gh")
    monkeypatch.setattr(ci, "retry", refuse)
    monkeypatch.setenv("GH_REPO", REPO)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    ci.main(["retry"])
    assert "::warning::" in capsys.readouterr().out
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_run")
    with pytest.raises(subprocess.CalledProcessError):
        ci.main(["retry"])


def published(tag="v0.8.7", **changes) -> dict:
    return {"id": 50, "tag_name": tag, "draft": False, "prerelease": False, "author": {"login": ci.BOT},
            "html_url": "https://example.com/release",
            "assets": [{"name": n, "state": "uploaded", "size": 1} for n in ci.release_assets(tag)]} | changes


def test_the_owner_hears_of_a_published_release_once():
    gh = Fake([run(conclusion="success")], {1: [job(id=5)]}, pulls=[BUMP_PR], releases=[published()])
    ci.notify(gh, T0)
    ci.notify(gh, T0)
    assert len(gh.comments) == 1
    assert gh.comments[0]["body"].startswith("@EyalDelarea **v0.8.7 is published**")


def test_a_pre_release_is_complete_without_signatures_and_a_release_is_not():
    release = published()
    release["assets"] = [a for a in release["assets"] if not a["name"].endswith(".sig")]
    assert ci.missing_assets("v0.8.7", release) == {n for n in ci.release_assets("v0.8.7") if n.endswith(".sig")}
    assert ci.missing_assets("v0.8.7", release | {"prerelease": True}) == set()


def test_nothing_is_said_while_a_release_is_still_being_retried():
    gh = Fake([run()], {1: [unacquired(id=6)]}, pulls=[BUMP_PR])
    ci.notify(gh, T0)
    assert gh.comments == []


def test_the_owner_hears_of_each_attempt_that_really_stopped():
    gh = Fake([run()], {1: [job("failure", id=5, name="pytest (macOS)")]}, pulls=[BUMP_PR])
    ci.notify(gh, T0)
    ci.notify(gh, T0)
    gh.all_runs[1]["run_attempt"] = 2
    ci.notify(gh, T0)
    assert len(gh.comments) == 2
    assert "was not published**: failed: pytest (macOS)" in gh.comments[0]["body"]


@pytest.mark.parametrize("rerun", [unacquired(id=5), job("failure", id=5)])
def test_a_rerun_after_publishing_never_reports_the_live_release_as_failed(rerun):
    gh = Fake([run(run_attempt=10)], {1: [rerun]}, pulls=[BUMP_PR], releases=[published()])
    ci.notify(gh, T0)
    assert len(gh.comments) == 1 and "is published" in str(gh.comments[0])


def test_nobody_else_can_silence_a_report():
    fake = {"user": {"login": "someone"}, "body": "<!-- flackey-release v0.8.7 1 published -->"}
    gh = Fake([run(conclusion="success")], {1: [job(id=5)]}, pulls=[BUMP_PR], releases=[published()],
              comments=[fake])
    ci.notify(gh, T0)
    assert len(gh.comments) == 2


@pytest.mark.parametrize("releases, text", [
    ([], "the run passed but there is no release"),
    ([published(draft=True)], "the run passed but there is no release"),
    ([published(assets=[])], "the release is public but lacks"),
])
def test_a_green_run_without_a_whole_release_is_not_called_published(releases, text):
    gh = Fake([run(conclusion="success")], {1: [job(id=5)]}, pulls=[BUMP_PR], releases=releases)
    ci.notify(gh, T0)
    assert text in gh.comments[0]["body"] and "is published" not in gh.comments[0]["body"]


@pytest.mark.parametrize("raw, tags, comments", [
    ("0.8.7", {}, 1), ("v0.8.7", {}, 1), ("0.8.7", {"v0.8.7": SHA}, 0), ("0.8.7; id", {}, 0)])
def test_a_release_workflow_that_stopped_is_reported_unless_the_tag_exists(monkeypatch, raw, tags, comments):
    monkeypatch.setenv("GITHUB_RUN_ID", "99")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("GITHUB_SHA", SHA)
    gh = Fake([], {}, tags=tags, pulls=[BUMP_PR])
    ci.bump_failed(gh, raw)
    assert len(gh.comments) == comments


@pytest.mark.parametrize("merged, comments", [("2026-12-22T10:00:00Z", 1), (None, 0)])
def test_without_a_bump_pull_request_the_last_merged_one_is_told(monkeypatch, merged, comments):
    for name, value in {"RUN_ID": "99", "RUN_ATTEMPT": "1", "SHA": SHA}.items():
        monkeypatch.setenv(f"GITHUB_{name}", value)
    gh = Fake([], {}, tags={})
    gh.commit_pulls = [{"number": 322, "merged_at": merged, "head": {"repo": {"full_name": "someone/flackey"}}}]
    ci.bump_failed(gh, "0.8.7")
    assert len(gh.comments) == comments


# --- publishing -------------------------------------------------------------------------------------------

def test_a_first_release_is_the_latest():
    assert ci.guard("v0.8.7", SHA, SHA, [published("v0.8.6")], prerelease=False) == (True, [])


def test_a_published_release_is_never_replaced():
    with pytest.raises(SystemExit, match="already published"):
        ci.guard("v0.8.7", SHA, SHA, [published()], prerelease=False)


@pytest.mark.parametrize("tag_sha", [None, "b" * 40])
def test_a_tag_that_moved_is_not_published(tag_sha):
    with pytest.raises(SystemExit, match="now points at"):
        ci.guard("v0.8.7", SHA, tag_sha, [], prerelease=False)


def test_only_a_draft_the_workflow_left_behind_is_cleared():
    assert ci.guard("v0.8.7", SHA, SHA, [published(draft=True)], prerelease=False) == (True, [50])
    with pytest.raises(SystemExit, match="a person made"):
        ci.guard("v0.8.7", SHA, SHA, [published(draft=True, author={"login": "x"})], prerelease=False)


def test_a_release_that_finishes_after_a_newer_one_is_not_the_latest():
    assert ci.guard("v0.8.9", SHA, SHA, [published("v0.8.10")], prerelease=False) == (False, [])
    assert ci.guard("v0.8.9", SHA, SHA, [published("v0.8.10", prerelease=True)], prerelease=False)[0]
    assert not ci.guard("v0.8.9", SHA, SHA, [], prerelease=True)[0]


def test_the_tag_and_latest_are_checked_again_right_before_publishing():
    """Signing takes a while, and in that time the tag can move or a newer version can come out."""
    step = next(s for s in load("checks.yml")["jobs"]["release"]["steps"] if s.get("name") == "Publish")
    before, _ = step["run"].split("gh release create")
    assert "release_ci.py guard" in before
    assert "latest=true" in before.split("release_ci.py guard")[1] and "--latest=false" in before
    assert {"GH_REPO", "GH_TOKEN", "PRERELEASE"} <= set(step["env"])
    assert not any("LATEST" in key for key in step["env"])  # nothing left over from the first check


def test_the_guard_reads_github_again_each_time(monkeypatch, tmp_path):
    out = tmp_path / "out"
    for name, value in {"GITHUB_REF_NAME": "v0.8.7", "GITHUB_SHA": SHA, "PRERELEASE": "false",
                        "GITHUB_OUTPUT": str(out)}.items():
        monkeypatch.setenv(name, value)
    gh = Fake([], {})
    ci.check_guard(gh)
    gh.releases.append(published("v0.8.8"))
    ci.check_guard(gh)
    assert out.read_text().split() == ["latest=true", "latest=false"]
    gh.tags["v0.8.7"] = "b" * 40
    with pytest.raises(SystemExit, match="now points at"):
        ci.check_guard(gh)


# --- the workflows ----------------------------------------------------------------------------------------

def load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def test_the_report_expects_the_files_the_workflow_publishes():
    step = next(s for s in load("checks.yml")["jobs"]["release"]["steps"] if s.get("name") == "Publish")
    text = step["run"].replace("${GITHUB_REF_NAME#v}", "9.9.9").replace("$intel_zip", "dist/Flackey-9.9.9-intel.zip")
    text = text.replace("$zip", "dist/Flackey-9.9.9.zip")
    assert set(re.findall(r"dist/([\w.-]*\w)", text)) == ci.release_assets("v9.9.9")


def test_only_a_commit_on_main_is_signed():
    steps = load("checks.yml")["jobs"]["release"]["steps"]
    holders = [s for s in steps if "FLACKEY_UPDATE_SIGNING_KEY" in str(s)]
    assert [s["name"] for s in holders] == ["Sign the update archive"]
    assert holders[0]["if"] == "steps.channel.outputs.prerelease == 'false'"


@pytest.mark.parametrize("prerelease", ["false", "true"])
def test_publish_asks_for_signatures_on_a_release_only(tmp_path, prerelease):
    """The Publish step itself, with `gh`, the guard and sha256sum stubbed and no `.sig` file present."""
    if sys.platform == "win32":
        pytest.skip("the release job runs on Linux")
    step = next(s for s in load("checks.yml")["jobs"]["release"]["steps"] if s.get("name") == "Publish")
    (tmp_path / "dist").mkdir()
    for name in ci.release_assets("v9.9.9"):
        if not name.endswith(".sig") and name != "SHA256SUMS":
            (tmp_path / "dist" / name).write_text("x")
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in {"gh": 'printf "%s\\n" "$@" > gh-args', "python3": 'echo latest=false > "$GITHUB_OUTPUT"',
                       "sha256sum": "echo sums"}.items():
        (stubs / name).write_text(f"#!/bin/sh\n{body}\n")
        (stubs / name).chmod(0o755)
    env = {"PATH": f"{stubs}:/usr/bin:/bin", "GITHUB_REF_NAME": "v9.9.9", "RUNNER_TEMP": str(tmp_path),
           "PRERELEASE": prerelease}
    done = subprocess.run(["bash", "-c", step["run"]], cwd=tmp_path, env=env,
                          capture_output=True, text=True, check=False)
    if prerelease == "false":
        assert done.returncode and ".sig is missing" in done.stdout
    else:
        assert done.returncode == 0, done.stderr
        args = (tmp_path / "gh-args").read_text().split("\n")
        assert "--prerelease" in args and "dist/SHA256SUMS" in args and not any(a.endswith(".sig") for a in args)


def runs_when(condition: str, *, ref_type="branch", event="push", bump="", installer="", python="success") -> bool:
    """A job's `if`, worked out in Python. Only the few operators and names these conditions use."""
    values = {"github.ref_type": ref_type, "github.event_name": event, "needs.python.result": python,
              "needs.web.result": "success", "needs.changes.outputs.skip_mac": bump,
              "needs.changes.outputs.mac_installer": installer}
    text = condition.removeprefix("${{").removesuffix("}}").replace("!cancelled()", "True")
    for name, value in values.items():
        text = text.replace(name, repr(value))
    text = text.replace("&&", " and ").replace("||", " or ")
    assert re.fullmatch(r"(?:'\w*'|==|!=|and|or|True|[()\s])+", text), text
    return eval(text)


@pytest.mark.parametrize("name", ["python-mac", "mac", "mac-intel"])
def test_the_mac_jobs_are_skipped_for_a_bump_and_never_on_a_tag(name):
    condition = load("checks.yml")["jobs"][name]["if"].strip()
    assert not runs_when(condition, bump="true")
    assert not runs_when(condition, bump="true", event="pull_request", installer="true")
    assert runs_when(condition, bump="false")
    assert runs_when(condition, bump="")  # `changes` failed
    assert runs_when(condition, bump="false", event="pull_request", installer="true")
    for bump in ("", "true", "false"):
        assert runs_when(condition, ref_type="tag", bump=bump)
    if name != "python-mac":
        assert not runs_when(condition, bump="false", event="pull_request", installer="false")
        assert not runs_when(condition, ref_type="tag", python="failure")


def test_a_release_still_needs_every_job():
    job = load("checks.yml")["jobs"]["release"]
    gate = {"mac", "mac-intel", "windows", "python-audio", "python-mac", "python-windows"}
    assert set(job["needs"]) == gate
    for name in gate:
        assert f"needs.{name}.result == 'success'" in job["if"]
    names = [s.get("name") for s in job["steps"]]
    assert names.index("This tag may be published") < names.index("Sign the update archive")


def test_the_retry_and_the_report_hold_separate_tokens():
    jobs = load("rerun-unacquired.yml")["jobs"]
    writes = {name: {k for k, v in job["permissions"].items() if v == "write"} for name, job in jobs.items()}
    assert writes == {"rerun": {"actions"}, "notify": {"pull-requests"}}
    assert "head_repository.full_name == github.repository" in jobs["rerun"]["if"]
