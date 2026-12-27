# Security

## Important: no sign-in until you make one

A new installation has **no sign-in**. Anyone who can reach the page can use
everything in it, including the folder chooser in Libraries. So:

- **Add yourself under People first**, before others can reach it. You become the
  admin, and from then on everyone signs in. Or set `STACKROOM_PASSWORD`.
- **Never port-forward it** or expose it to the internet. For access from outside,
  use a VPN, or a reverse proxy with HTTPS and its own sign-in. Stackroom itself speaks plain HTTP.
- The Windows edition listens on `127.0.0.1` (this PC only). The Docker edition
  listens on all addresses of the container, so your network can reach it.

Passwords are stored scrambled (scrypt). Eight wrong tries block that address for a minute.
Each person has separate rights, and everything not listed for others in
`app/people.py` is for admins only.

## What Stackroom can change

**By default, only its own data folder** (`~/Stackroom` on Windows, `/config` in Docker):
`stackroom.db`, covers, converted copies, and undo copies of details it saved into files.
Calibre's `metadata.db` is opened read-only and copied; Stackroom works from the copy.

**In a library where you turn on file changes, or that you let Stackroom run**, it can:

| Action | How it is kept safe |
|---|---|
| Write details and covers into book files | A changed copy is checked, then takes the file's place. History can undo it, until the undo copies pass 3 GB |
| Add books and formats | Existing files are not overwritten; a replaced file goes to the trash folder |
| Rename folders to Author / Series / Title | Only when you ask. Preview first, undo in History |
| Remove books | They move to `.stackroom-trash` in that library. Only an admin can empty it, and **emptying it is final** |

It never writes to Calibre's database. In every other case you point it somewhere yourself:

- **Drop folder:** moves files out of the folder you chose, into your libraries.
- **Clean copy:** copies to a folder you chose, outside your libraries.
- **Two-way sync:** changes titles, authors, covers and other details in Calibre or
  Audiobookshelf, through their own servers. Off until you set it up, and "Show me first" by default.
- **Requests:** asks Listenarr, ReadMeABook, Kapowarr or Mylar3 for a book, and tells Komga to rescan.

## How to reduce the risk

1. **Keep `:ro`** on the library folders in the Docker compose file until you want file changes.
2. **Back up first:** the data folder, and Calibre's `metadata.db`. Better still, the whole library.
3. **One program in charge.** Close Calibre, Calibre-Web and the like before you let Stackroom
   run their library, and don't let two programs change the same files.
4. **Start small.** Save or rename a few books, look at the result, then do the rest.
5. **Look at the suggestions** in Fix-ups before you press "Apply all".

## What leaves your network

- **Web lookups** send a book's title, author, ISBN or ASIN to the services that are switched on:
  Audible, Audnexus, Open Library, Hardcover, Google Books, Apple Books, LibriVox, AudiobookCovers
  and ComicVine. This happens when you start a lookup, and by itself for books you upload or put in the
  drop folder, unless you switch that off in Settings.
- **Send to an e-reader** mails the file through the mail server you entered. The mail
  password is only sent over an encrypted connection.
- Nothing else goes out. There is no usage tracking.

## Your keys

The data folder holds your service keys and the Calibre and mail passwords **as plain text**,
because Stackroom has to use them. The page never shows them again after you save them.
Keep that folder private, and never attach `stackroom.db` or your `config` folder to an issue.
They are listed in `.gitignore`, so they aren't committed by accident.

## Reporting a vulnerability

Please use GitHub's private reporting: **Security > Report a vulnerability** on
this repository. Include what you found and how to reproduce it. Please don't
open a public issue for security problems.
