# Changelog

All notable changes to this project are documented here.

Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- Automatic releases: a new version pushed to `main` is tested, zipped (Windows, Docker and the whole project)
  and published with its notes, and the matching Docker image is built. See [RELEASING.md](RELEASING.md).
- Docker images with a version number: `:1.3.0` and `:1.3`, and the same with `-full`
- `CONTRIBUTING.md`, `SECURITY.md`, a pull request template and a feature request form
- A quick smoke test, and tools that raise the version and roll this changelog
- Python 3.9 is now tested too

### Changed

- The two editions have their own folders, `docker/` and `windows/`, each with a full copy of the app.
  Windows: start `windows\Stackroom.pyw`. Docker from source: work in the `docker` folder, and move your `config`
  folder into it first. Portainer stacks need no change

### Fixed

- Lookups told the book services an old version number after an update

### Removed

- A leftover Audiobookshelf module that nothing used

## [1.3.0] - 2026-12-23

### Added

- **Two ways to work, chosen per library.** Alongside Calibre, Audiobookshelf or Komga, as before; or let Stackroom run
  the library: add, replace, convert, rename and remove books here. Every book, cover and correction is kept, and you
  can switch back
- **Details and covers saved into the files:** EPUB, PDF, MP3, M4B, M4A, FLAC, OGG, Opus, CBZ, and Kindle formats with
  Calibre's tools. By hand or by itself. Each file is checked before it replaces the old one, and History can undo it
- **People:** everyone their own sign-in, place, favourites and shelves, with separate rights to download, upload,
  edit, remove, request and administer, and a choice of libraries
- **Getting new books** through Listenarr, ReadMeABook, Kapowarr or Mylar3, and a drop folder that brings in whatever
  lands in it. Komga is told when comics change
- More audiobook sources: Audible in ten countries, Apple Books, LibriVox, AudiobookCovers, and chapter lists
- Folder names tidied to Author / Series / Title, with a preview and undo
- Shelves, also ones that fill themselves from a search
- Convert between formats, send to a Kindle or other e-reader, and keep your place in step with KOReader
- Player: chapters and a sleep timer
- Bring over what you've read or heard from Audiobookshelf and Komga

### Changed

- EPUBs downloaded from a read-only library carry your corrections

### Fixed

- Translators in newer EPUBs were counted as authors; a file named `ti.m4b` was titled "Ti"

## [1.2.0] - 2026-12-23

### Added

- Two-way sync with Calibre and Audiobookshelf, by hand or automatic, with conflicts left for you to decide
- Separate tabs for Books, Audiobooks, Comics and Magazines; comics and magazines open by title and can be
  moved from one to the other
- WMA, WAV, AIFF, MP4 and more audio formats; what a browser can't play is converted while you listen
- Type a page number, or go to the first or last page
- Colour themes, your own colours, light or dark

### Changed

- Rescanning a large Calibre library reads only what changed: seconds instead of minutes

### Fixed

- Audiobooks in a folder added as "Ebooks" were skipped without a word. One folder can now hold both,
  and existing libraries are corrected and reread on the first start
- Calibre books that have an audio format next to an EPUB can be played and appear under Audiobooks
- Magazines in a library that starts at the Magazines folder were read as comics

## [1.1.1] - 2026-12-23

### Changed

- Audiobook folders are read with the Shelf Sweeper 3.8 rules: series and title no longer swap when the
  album tag is only the series name, and lowercase series names are capitalised
- Radio dramas are kept apart from full readings, in titles and in the duplicate finder
- Web lookup ignores more genre shelves, and one-book "series" named after the book

## [1.1.0] - 2026-12-22

### Added

- Audiobookshelf: compare your server with Stackroom, send corrected details, undo from History
- Comic and magazine naming rules from Comic & Magazine Organizer, damage checks, `.cbr` to `.cbz`
- Up next shelf, mark as read or unread, wide comic pages shown on their own

### Changed

- Audiobook folders are read by the Shelf Sweeper engine, using the whole library as evidence
- Subtitles have their own field

### Fixed

- Compressed `.cbr` comics didn't open

## [1.0.0] - 2026-12-22

### Added

- First version: Calibre import, ebook, audiobook, comic and magazine folders, web lookup with verified
  matches, Fix-ups, author merging, duplicates, Clean copy, readers, reading-app catalogue (OPDS)

[Unreleased]: https://github.com/gmwestrup/stackroom/compare/v1.3.0...HEAD
[1.3.0]: https://github.com/gmwestrup/stackroom/releases/tag/v1.3.0
[1.2.0]: https://github.com/gmwestrup/stackroom/tree/983167f
[1.1.1]: https://github.com/gmwestrup/stackroom/tree/361b0f4
