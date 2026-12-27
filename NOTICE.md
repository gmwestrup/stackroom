# Third-party notices

Stackroom's own code is MIT-licensed (see `LICENSE`). It uses the packages below, which `pip` or the
Docker build install; their code is not in this repository.

| Package | Licence | Used for |
|---|---|---|
| [Flask](https://github.com/pallets/flask) | BSD-3-Clause | the web application |
| [Waitress](https://github.com/Pylons/waitress) | ZPL 2.1 | the web server |
| [mutagen](https://github.com/quodlibet/mutagen) | **GPL-2.0-or-later** | audio tags |
| [PyMuPDF](https://github.com/pymupdf/PyMuPDF) | **AGPL-3.0** or commercial | PDF covers and pages |
| [Pillow](https://github.com/python-pillow/Pillow) | MIT-CMU | covers |
| [RapidFuzz](https://github.com/rapidfuzz/RapidFuzz) | MIT | matching titles and authors |
| [pypdf](https://github.com/py-pdf/pypdf) | BSD-3-Clause | ISBNs in PDFs |
| [rarfile](https://github.com/markokr/rarfile) | ISC | `.cbr` comics |

The Docker image also contains FFmpeg (LGPL/GPL), libarchive's `bsdtar` (BSD) and The Unarchiver's
`unar` (LGPL), from Debian's packages. The `:full` image adds [Calibre](https://calibre-ebook.com) (GPL-3.0), whose
command-line tools Stackroom starts as separate programs.

**If you distribute a build.** A Docker image or a packaged `.exe` contains mutagen and PyMuPDF, so their
GPL and AGPL terms apply to that build: in practice, keep the full source available to whoever gets it, as
this repository does. Selling a closed-source build would need PyMuPDF's commercial licence and a
replacement for mutagen. This is information, not legal advice.

## Included or adapted

- Word lists and heuristics in `app/engine/enrich.py` and `app/engine/core.py` (in both editions) were
  adapted from [deucebucket/library-manager](https://github.com/deucebucket/library-manager), MIT-licensed:
  [licence text](docs/licenses/library-manager-LICENSE.txt).
- `tests/compressed.rar` is a sample file from the rarfile project (ISC).

Book details come from Open Library, Audible, Audnexus, Hardcover, Google Books, Apple Books, LibriVox, AudiobookCovers and ComicVine when you ask
for them. None of their data is in this repository.
