# Releasing

Releases are automatic. Raise the version, push to `main`, and GitHub Actions
tests it, publishes the release and creates the `vX.Y.Z` tag itself. No manual tagging.

Each release has these files attached:

- `stackroom-windows-vX.Y.Z.zip`: the Windows edition
- `stackroom-docker-vX.Y.Z.zip`: the Docker edition, to build it yourself
- `stackroom-vX.Y.Z.zip`: the whole project

Every zip opens into a folder named `stackroom`. The notes come from the matching
`CHANGELOG.md` section. The Docker image `ghcr.io/gmwestrup/stackroom:X.Y.Z` follows a few minutes later.

## Steps (GitHub Desktop)

1. Write your notes under `## [Unreleased]` in `CHANGELOG.md` (Added / Changed / Fixed).
2. Choose **Repository > Open in Command Prompt** and run:

   ```
   python tools/bump_version.py 1.3.1
   ```

   Last number for fixes (`1.3.1`), middle number for new features (`1.4.0`), first number for
   changes that break something (`2.0.0`). It changes the version in both editions and the README
   badge, moves your notes into a new dated section, and fixes the links at the bottom.
3. Look over the changes, press **Commit to main**, then **Push origin**.
4. On github.com, open the **Actions** tab. When **Release** is green, the release is under
   **Releases**. When **Publish Docker image** is green too, the image is ready.

**Changed something in `docker\app`?** Copy that whole folder over `windows\app` before you commit.
The two must be identical, and the test stops the release if they aren't.

## One-time settings on github.com

- **Settings > Actions > General > Workflow permissions:** choose **Read and write permissions**, then **Save**.
- **After the first image is published:** your profile picture > **Your profile** > **Packages** > **stackroom** >
  **Package settings** > **Change visibility** > **Public**. Otherwise a NAS can't pull it without signing in.

## What runs, and what it checks

| Workflow | When | What |
|---|---|---|
| **CI** | Every push and pull request | Smoke test on Python 3.10 and 3.12, the larger tests, writing into real files with Calibre, a start on Windows, the workflow files, the versions, and the changelog |
| **Release** | A push that changes `docker/app/web.py` or `windows/app/web.py` | Same version everywhere, smoke test, notes for this version; then the zips and the release |
| **Publish Docker image** | A push that changes `docker/`, and every release | Builds the image, starts it, and only then publishes it |

`:latest` and `:full` follow `main`. `:X.Y.Z`, `:X.Y` and the same with `-full` belong to a release.

If release `vX.Y.Z` already exists, Release does nothing, so ordinary pushes are safe.

## If a run fails

Open the red run in the **Actions** tab. The message is under the step with the cross.

| Message | What to do |
|---|---|
| Version mismatch | Run `python tools/bump_version.py X.Y.Z` |
| CHANGELOG.md has no section for version … | Add notes under a `## [X.Y.Z] - date` heading |
| … identical in docker/ and windows/ - these differ | Copy `docker\app` over `windows\app` |
| no leftovers of the old layout - delete these | Delete the files it names |
| 403 or "Resource not accessible" | Set the workflow permissions, as above |

Then commit and push. If the version file didn't change in that push, start it yourself:
**Actions > Release > Run workflow**. A failed Release run publishes nothing, so trying again is safe.

If the release is there but its Docker image isn't: **Actions > Publish Docker image > Run workflow**, and choose
the tag `vX.Y.Z` under **Use workflow from**.
