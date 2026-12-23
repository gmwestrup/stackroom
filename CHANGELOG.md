# Changelog

## 1.2.0
- Two-way sync with Calibre and Audiobookshelf, by hand or automatic, with conflicts left for you to decide
- Separate tabs for Books, Audiobooks, Comics and Magazines; comics and magazines open by title and can be
  moved from one to the other
- Fixed: audiobooks in a folder added as "Ebooks" were skipped without a word. One folder can now hold both,
  and existing libraries are corrected and reread on the first start
- Fixed: Calibre books that have an audio format next to an EPUB can be played and appear under Audiobooks
- Fixed: magazines in a library that starts at the Magazines folder were read as comics
- WMA, WAV, AIFF, MP4 and more audio formats; what a browser can't play is converted while you listen
- Type a page number, or go to the first or last page
- Colour themes, your own colours, light or dark
- Rescanning a large Calibre library reads only what changed: seconds instead of minutes

## 1.1.1
- Audiobook folders are read with the Shelf Sweeper 3.8 rules: series and title no longer swap when the
  album tag is only the series name, and lowercase series names are capitalised
- Radio dramas are kept apart from full readings, in titles and in the duplicate finder
- Web lookup ignores more genre shelves, and one-book "series" named after the book

## 1.1.0
- Audiobookshelf: compare your server with Stackroom, send corrected details, undo from History
- Audiobook folders are read by the Shelf Sweeper engine, using the whole library as evidence
- Comic and magazine naming rules from Comic & Magazine Organizer, damage checks, `.cbr` to `.cbz`
- Up next shelf, mark as read or unread, wide comic pages shown on their own
- Subtitles have their own field
- Fixed: compressed `.cbr` comics didn't open

## 1.0.0
- First version: Calibre import, ebook, audiobook, comic and magazine folders, web lookup with verified
  matches, Fix-ups, author merging, duplicates, Clean copy, readers, reading-app catalogue (OPDS)
