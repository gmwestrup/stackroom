# Stackroom

One place for ebooks, audiobooks, comics and magazines, built to replace Calibre for everyday use. Runs on Windows or in Docker, in your web browser.

![The library view](docs/images/library.png)

- **Reads what you have:** a Calibre library, or folders of ebooks, audiobooks, comics and magazines, however messily named
- **Gets the details right:** looks books up on Open Library, Audible, Hardcover and Google Books, and only trusts a match that is verified
- **Tidies up:** fixes authors, series and titles, merges author spellings, finds duplicates, spots damaged files
- **Works with Audiobookshelf:** sends corrected details to your server, and can undo it
- **Reads and plays:** EPUB, PDF, comics and audiobooks in the browser, and an OPDS catalogue for reading apps

**It never changes your files unless you turn that on for a library.** Corrections live in Stackroom's own database. To get corrected files on disk, use **Clean copy**.

![A verified web lookup, with each change shown before you accept it](docs/images/lookup.png)

## Start it on Windows
1. Install Python 3.10 or newer from [python.org](https://www.python.org/downloads/). Tick "Add Python to PATH".
2. Download this repository (**Code > Download ZIP**) and unzip it.
3. Double-click `Install (run once).bat`.
4. Double-click `Stackroom.pyw`. Your browser opens.

Network drives work, but scanning folders over the network is slow. For a library on a NAS, Docker on the NAS is better.

## Start it in Docker
```bash
git clone https://github.com/gmwestrup/stackroom.git
cd stackroom
# change the book paths in docker-compose.yml first
docker compose up -d --build
```
Then open `http://YOUR-SERVER:8790`.

- **Portainer:** paste `docker-compose.portainer.yml` into a new stack. It uses the ready-made image `ghcr.io/gmwestrup/stackroom`.
- **NAS where the page doesn't open** (some Asustor setups): use `docker compose -f docker-compose.host.yml up -d --build`.

## First hour
1. **Libraries > Add a library.** Choose the folder that holds Calibre's `metadata.db`. All your Calibre details come across. Calibre can stay open.
2. **Settings.** Add a free Hardcover token (best for series and reading order) and, if you like, a free Google Books key.
3. **Web lookup > Test the services.** Each one should find *The Way of Kings*.
4. Look up 100 books. Check **Fix-ups** to see how it did, then do bigger batches.
5. **Merge authors**, then **Duplicates**.
6. **Settings > Audiobookshelf.** Add your address and an admin API token, then use the **Audiobookshelf** page to compare and send corrected details to your server.

![Fix-ups: suggested corrections waiting for approval](docs/images/fix-ups.png)

![Audiobookshelf: what the server has now, and what would be sent](docs/images/audiobookshelf.png)

Bringing decisions from Library Organizer: before the first start, copy its `decisions.db` into Stackroom's data folder. Your author merges then apply to every import.

## House style
| | |
|---|---|
| Folders | Author / Series / Title, or Author / Title |
| Authors | `J. K. Rowling`, `James S. A. Corey`. Filed under the main author; co-authors stay in the details |
| Titles | Title only: no brackets, "read by", author or series name |
| Series number | In its own field, never in the folder name |

## How a lookup decides
- It finds the ISBN in the book's details or on its copyright page, then asks every service.
- Look-alikes are marked down: "Summary of...", another author's book of the same name, a different number in the series, an audiobook of a different length.
- **Verified** means the ISBN or ASIN matched, the audiobook's length matched, or two services agreed on title and author.
- Verified books get their blanks filled. Changes to a title, author or series wait in Fix-ups, unless you choose otherwise.
- Anything you typed yourself is never changed.
- **History** undoes any batch.

Lookups are paced to respect the services' limits. Open Library asks people not to use it to download its whole catalogue, so work in batches and start with the doubtful books.

## Good to know
- Data folder: `C:\Users\YOU\Stackroom` on Windows, `config` in Docker. It also holds your saved tokens, so keep it private. A safety copy of the database is kept for each of the last three days you scanned.
- MOBI and AZW3 can be managed and downloaded, not read in the browser. There is no format conversion or send-to-Kindle.
- Keep it on your home network. Set `STACKROOM_PASSWORD` if others share it.
- Reading apps: add `http://ADDRESS:8790/opds` in KOReader, Moon+ Reader, Panels and similar.

## Tests
`python tests/test_stackroom.py` checks everything on a throwaway library. `python tests/start_check.py` starts the app for real and imports a small library. `python tests/speed_test.py 100000` times a large one.

## Opening .cbr comics
Docker has what it needs. Windows 10 and 11 use their built-in `tar`; if a comic is reported as not opening, install [WinRAR's free unrar](https://www.rarlab.com/rar_add.htm) and put `unrar.exe` on your PATH. 7-Zip comics (`.cb7`), split archives and password-locked files are listed as problems and left alone.

## Updating
- **Windows:** replace the app folder with the new one.
- **Docker, from source:** `git pull`, then `docker compose up -d --build`.
- **Portainer:** Editor > **Re-pull image** > **Update the stack**.

Your library data is stored separately and carries over, along with your own edits. Rescan each library once so newer reading rules are applied. See the [changelog](CHANGELOG.md).

## Built from
| Tool | Its part in Stackroom |
|---|---|
| Shelf Sweeper 3.8 | Reads audiobook folders |
| [Library Organizer](https://github.com/gmwestrup/library-organizer) 2.1 | Reads ebooks, covers, clean copies, author merging, duplicates |
| [ABS Duplicate Finder](https://github.com/gmwestrup/abs-duplicate-finder), Shelf Auditor | Matching rules, and the link to Audiobookshelf |
| Comic & Magazine Organizer | Comic and magazine names, damage checks, CBR to CBZ |
| Longbox | Comic reader, Up next, missing issues, reading-app catalogue |

## Licence
[MIT](LICENSE). The packages it uses have their own licences: see [NOTICE](NOTICE.md).
