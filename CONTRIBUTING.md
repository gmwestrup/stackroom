# Contributing

Thanks for looking at this. Stackroom's reading and matching rules have been
shaped by real, messy libraries, and that is the most valuable kind of
contribution it can get.

## The single most useful thing you can do

Open an issue with **a real (anonymized) file or folder name that Stackroom reads
wrongly**, or a lookup that picked the wrong book. Concretely:

1. The folder and file names exactly as they are (change private details if you
   must, but keep the *shape*: number placement, separators, capitals, extra words)
2. What Stackroom showed: author, series, number, title
3. What it should have shown

A plain-text listing is ideal, because it can go straight into a test.

## Code contributions

| Where | What |
|---|---|
| `app/web.py`, `more.py` | The web server and its addresses |
| `app/names.py`, `scan.py`, `sweep.py`, `engine/` | Reading names, tags and folders |
| `app/lookup.py` | The web lookup, and `judge`, which decides if a result is the same book |
| `app/engine/dedupe.py`, `authors.py` | Duplicates and author merging |
| `app/files.py`, `manage.py` | Writing into files, renaming, trash, drop folder |
| `app/sync.py`, `arr.py` | Calibre, Audiobookshelf, Komga and the download programs |
| `app/people.py` | Sign-ins and rights |
| `app/static/` | The page itself, plain JavaScript without a build step |

- **`docker/app` and `windows/app` must stay byte-identical.** Make a change in
  `docker/app`, then copy the whole folder over `windows/app`. The smoke test checks it.
- Add a test for any reading or matching change to `tests/test_smoke.py`: the name that was
  wrong, plus one that must *not* match. Fixes that "obviously work" tend to break an earlier case.
- Run at least the smoke test before a pull request:

  ```
  pip install -r requirements.txt
  python tests/test_smoke.py
  ```

- Add a line under `## [Unreleased]` in `CHANGELOG.md`. Don't raise the version in a pull
  request; see [RELEASING.md](RELEASING.md).

The larger tests all use throwaway libraries and stand-ins for the web services:

| Test | Checks | Also needs |
|---|---|---|
| `test_stackroom.py` | Import, lookups, corrections, duplicates, sync | FFmpeg, `bsdtar` |
| `test_people.py`, `test_requests.py` | Every right; the download programs | FFmpeg |
| `test_files.py`, `test_manage.py` | Writing into real files; taking over a real Calibre library | Calibre, FFmpeg |
| `start_check.py` | Starts the app and imports a small library | |
| `speed_test.py 100000` | Times a very large library (Linux) | |

## Rules a contribution must never break

- **Library files are read-only** until the owner turns on file changes for that library.
- **Calibre's `metadata.db` is never written.** Changes go through Calibre's own Content server.
- **A file is replaced only by a checked copy**, never edited in place, and the old details can be put back.
- **Removing means moving to the trash folder.** Only an admin emptying the trash deletes.
- **What someone typed wins.** A lookup never changes a detail that was entered by hand.
- **Titles, authors and series are not changed by an unverified match.** Doubt goes to Fix-ups or
  Needs checking, and `Robert Jordan` and `Robert Jordan Jr.` are never merged by themselves.
- **When both sides changed in a sync, a person decides.** Nothing is overwritten.
- **An address nobody listed in `people.py` is for admins only.**
- **Saved keys and passwords are never sent back to the browser.**

## What NOT to send

- Anything that weakens a rule above, or turns file changes on by default
- Lookups without the pauses between requests, or anything that copies a service's whole catalogue
- Ways around copy protection, or built-in download sources. Stackroom only passes requests on
- A new package for something the standard library does well enough
- Real library data, personal paths, addresses, keys or names in the diff

## Questions and ideas

Open an issue. For an idea, a short description of the real library problem it
would solve is more useful than a specification.
