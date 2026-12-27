# Releasing Flackey

## Label and title every PR

Release notes come from `gh release create --generate-notes`, grouped by
`.github/release.yml` using each merged PR's **label** and its **title,
verbatim**. Give every PR one of:

- `enhancement` (Features), `bug` (Bug Fixes), `documentation`, `chore`
- `dependencies` (Dependabot sets it; gets its own bucket)
- `ignore-for-release`: left out of the notes entirely

An unlabeled PR still appears, under "Other Changes". The `pr-labels`
workflow flags a PR with no label but does not block it. Titles of
`enhancement`, `bug` and `documentation` PRs are read by users, so write them
as what changed for them ("Added X for Y"), not the mechanism.

## Cut a release

1. Actions tab, workflow **`release`** (`.github/workflows/release-tag.yml`),
   **Run workflow**, `version` = `0.2.3` or `v0.2.3`. There is no `ref`
   input: it always releases `main`.
2. The workflow, authenticated entirely with the **`RELEASE_PAT`** secret
   (a `GITHUB_TOKEN` push would not trigger the checks the release needs):
   - refuses an invalid version or one whose tag already exists;
   - sets the version in `pyproject.toml`, `src/flackey/__init__.py` and
     the project's entry in `uv.lock` (`packaging/check_version.sh` confirms
     all three match);
   - opens `release/vX.Y.Z` as a PR labeled `ignore-for-release` and turns
     on auto-merge (squash), then waits up to 20 minutes for it to merge
     once its checks pass;
   - fetches `main`, checks the version again, and tags whatever `origin/main`
     is at that moment (normally the bump it just merged, but a PR merged in
     between would be included), then pushes `vX.Y.Z`.
   If the tree already has the version, it skips the PR and tags `main`.
   If it stops before the tag, a comment on the bump PR says so, or on the last
   PR merged into `main` if there is no bump PR yet. When the PR was only slow to
   merge, run `release` again with the same version once it has. A version that
   is invalid or already tagged gets no comment, only the red run.

   The bump PR and the bump commit on `main` skip the Mac jobs (`pytest (macOS)`
   and both Mac installers) when two things are certain: nothing but the version
   line of those three files changed (`.github/scripts/bump_only.py` compares the
   bytes in git), and all three passed on the commit of `main` below the bump.
   Otherwise they run. A tag never skips anything.

   So start a release when the last `checks` run on `main` is green. That saves
   the Mac builds, and a bug that only shows on a Mac turns up before it costs a
   version number: neither the bump PR nor the tag waits for the Mac jobs on `main`.
3. The tag push runs **`checks`** (`.github/workflows/checks.yml`). After the
   test jobs (ubuntu, macOS, Windows) and the web build pass:
   - `mac` builds `Flackey.app`, smoke-launches it, and packs `Flackey.pkg`
     plus the seamless-update archive `Flackey-X.Y.Z.zip` (Apple Silicon);
   - `mac-intel` does the same on an x86_64 runner (`macos-15-intel`, GitHub's last x86_64 image,
     expected to retire around fall 2027) and names its output `Flackey-Intel.pkg`
     and `Flackey-X.Y.Z-intel.zip`;
   - `windows` builds and smoke-launches `Flackey-Setup.exe`;
   - `release` signs and publishes them, only if every job above passed. It
     refuses a tag that is already published, that has moved since the build, or
     that has a draft release made by a person.
4. That's all. The release publishes itself when its last job finishes, even
   hours later, and a comment on the bump PR that mentions the owner says
   **published**, or **was not published** and why.

## When GitHub has no Mac to give

GitHub cancels a job that waits 15 minutes for a hosted runner, and Apple
Silicon runners are sometimes that scarce. The **`rerun-unacquired`** workflow
re-runs such jobs; the ones that already passed keep their results and files.
It looks when a `checks` run ends and on a 10-minute schedule, which GitHub can
run hours late, and `.github/scripts/release_ci.py` decides:

- Only a job that never got a runner is retried: cancelled, no steps, and
  GitHub's "was not acquired by Runner" message. If any job in the run failed,
  timed out or was cancelled some other way, nothing is retried.
- A tag gets up to 10 attempts within 24 hours of the tag, `main` and pull
  requests 4 within 6 hours. The first four follow each other directly, which
  takes about an hour. After that the schedule leaves half an hour, an hour,
  then two hours each time, or longer when GitHub runs it late.
- While a release is under way, `main` and pull requests are not retried, so
  they don't compete with it. Runs that a newer commit replaced, and runs from
  forks, never are.

GitHub emails you about every attempt that finds no runner ("Run failed"), and
nothing in the repo can stop that; the limits above keep the number down. The
comment on the bump PR is the message that counts. To get no such emails at all,
choose **On GitHub** instead of **Email** for Actions in your personal
notification settings. That also ends the emails about real failures, in every
repo: a release's still reaches you as the comment, but a failed `main`, PR,
CodeQL or Pages run then shows only on GitHub.

To retry at once, open the run and choose **Re-run failed jobs**. To stop a
release that is being retried, delete the tag, or cancel its `checks` run while
a job is queued.

If the comment says the release **was not published**:

- *No runner* (it gave up): open the run and choose **Re-run failed jobs**.
- *A job failed*: a flaky failure can be re-run the same way. A real one needs a
  fix on `main` and a new version.

GitHub switches schedules off after 60 days without activity in the repo. If
that happens, enable `rerun-unacquired` again in the Actions tab before a
release; while it is off, nothing is retried and no comment is posted.

Whatever is re-run, a published release is never replaced. If a newer version
came out in the meantime, the late one is published but not marked latest.
Comments cover runs whose tag was pushed in the last 48 hours.

## Secrets

| Secret | Used by | For |
| --- | --- | --- |
| `RELEASE_PAT` | `release` | pushing the bump branch and tag, opening and auto-merging the PR |
| `TELEGRAM_API_ID`, `TELEGRAM_API_HASH` | `checks`, build steps of `mac`, `mac-intel` and `windows` | baked into the app's `build.json` **on tag builds only**; main and PR builds are keyless and ask for keys at setup |
| `FLACKEY_UPDATE_SIGNING_KEY` | `checks`, `release` job | Ed25519 private key (64 hex chars) that signs the release |

## Signing and what the app downloads

`packaging/sign_archive.py` writes a detached Ed25519 signature (`.sig`, hex)
for `Flackey-X.Y.Z.zip`, `Flackey.pkg`, their Intel twins `Flackey-X.Y.Z-intel.zip`
and `Flackey-Intel.pkg`, and `Flackey-Setup.exe`, all with the same key. It signs a
message naming the version and file, so a signature can't be replayed onto
another release or file. `cryptography` is pinned to the version in `uv.lock`.
A missing key or `.sig` fails the release: installed copies refuse unsigned
updates. Only a tag on `main` is signed (see Pre-releases).

Release assets: `Flackey.pkg`, `Flackey.pkg.sha256`, `Flackey.pkg.sig`,
`Flackey-X.Y.Z.zip`, `Flackey-X.Y.Z.zip.sig`, `Flackey-Intel.pkg`,
`Flackey-Intel.pkg.sha256`, `Flackey-Intel.pkg.sig`, `Flackey-X.Y.Z-intel.zip`,
`Flackey-X.Y.Z-intel.zip.sig`, `Flackey-Setup.exe`,
`Flackey-Setup.exe.sha256`, `Flackey-Setup.exe.sig`.

The in-app updater (`src/flackey/web/update.py`) reads the GitHub releases
API, takes the newest release that is neither a draft nor a pre-release, and
downloads only assets under this repo's releases URL:

- **macOS**: `Flackey-X.Y.Z.zip` and its `.sig` for a seamless in-place
  swap; otherwise `Flackey.pkg`, which it opens only if `Flackey.pkg.sig`
  verifies. An Intel build (a packaged x86_64 copy) takes
  `Flackey-X.Y.Z-intel.zip` and `Flackey-Intel.pkg` instead, and never the
  Apple Silicon pair; a release without the Intel pair offers it nothing.
- **Windows**: `Flackey-Setup.exe` and its `.sig`.

## Pre-releases

A tag on a commit that is **not on `main`** (say, a branch build for a tester)
is published as a pre-release, not marked latest and without any `.sig` file:
only commits on `main` are signed. The app and the download site skip
pre-releases, so no installed copy is offered code that hasn't reached `main`.

## Download site

`site/` is deployed to GitHub Pages by the **`pages`** workflow whenever
`site/**` changes on `main`, or on manual dispatch. Releases do not redeploy
it: the site reads the latest release from the GitHub API.

## A bad tag

The `release` workflow never moves an existing tag. Delete it deliberately,
then run `release` again:

```bash
git push origin :refs/tags/vX.Y.Z
git tag -d vX.Y.Z
```
