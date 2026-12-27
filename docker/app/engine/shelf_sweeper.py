#!/usr/bin/env python3
"""
Shelf Sweeper - tidy ebooks (for Calibre) and audiobooks (for Audiobookshelf).

Workflow: pick source folders and a destination -> Scan (nothing is written) ->
review / fix flagged rows in the preview -> Copy. Originals are never modified,
moved or deleted; everything is copied into a clean structure:

  Ebooks:      <Dest>/<Author>/<Series>/<NN> - <Title>.epub    (or <Author>/<Title>.epub)
               EPUB copies get corrected title / author / series written inside.
  Audiobooks:  <Dest>/<Author>/<Series>/Book <N> - <Title>/     (or <Author>/<Title>/)
               tracks renumbered in order, cover copied, metadata.opf written
               (Audiobookshelf reads it ahead of embedded tags).

Optional: `pip install mutagen` enables audio tag reading and the runtime check
(total length vs. the runtime in the folder name - catches missing tracks).
"""

import csv
import difflib
import os
import re
import shutil
import sys
import threading
import queue
import time
import zipfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from xml.sax.saxutils import escape as xml_escape

try:
    from mutagen import File as MutagenFile  # optional
except Exception:  # pragma: no cover
    MutagenFile = None

APP_NAME = "Shelf Sweeper"
APP_VERSION = "3.8"

EBOOK_EXT = {".epub", ".mobi", ".azw", ".azw3", ".kfx", ".pdf", ".fb2", ".djvu", ".lit", ".cbz", ".cbr"}
AUDIO_EXT = {".mp3", ".m4b", ".m4a", ".flac", ".ogg", ".opus", ".aac", ".wma", ".wav", ".mp4", ".oga", ".mka", ".aiff", ".aif"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp"}
NON_BOOK_DIR = re.compile(
    r"\b(canva|templates?|fonts?|plr|mockups?|prompts?|midjourney|chatgpt|courses?|tutorials?|stock\s*photos?|"
    r"royalty[- ]free|videos?|bonus(?:es)?|extras|funnels?|planners?|graphic\s*design|magazines?|comics?|graphic\s*novels?|"
    r"manga|backups?|wallpapers?|clipart|presets?|printables?|reseller|marketing)\b", re.I)
BOOK_WORDS = re.compile(r"\b(e-?books?|audio\s*books?|novels?|books?|library|fiction|audiobooks?)\b", re.I)


def is_non_book_dir(name):
    """Canva templates, fonts, PLR, courses, comics, magazines... (unless it also says ebooks/audiobooks)."""
    return bool(NON_BOOK_DIR.search(name)) and not BOOK_WORDS.search(name)


SKIP_DIR_NAMES = {"$recycle.bin", "system volume information", "@eadir", "#recycle", ".git", ".abs-dupes-trash"}


def skip_dir_name(d):
    return d.lower() in SKIP_DIR_NAMES or d.startswith(".")

# ----------------------------------------------------------------------------
# Text helpers
# ----------------------------------------------------------------------------

WIN_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def ws(s):
    return re.sub(r"\s+", " ", s or "").strip()


_SMALL_JOIN = ("from", "with", "and", "the", "of")
_SMALL_WORDS = {"was", "to", "is", "as", "of", "in", "on", "at", "for", "by", "from", "with", "and", "the", "once", "there"}


def decamel(s, loose=False):
    """'TheGrapesofWrathPart1' -> 'The Grapes of Wrath Part1'; 'OnceThereWasaWar' -> 'Once There Was a War'."""
    def split_tok(tok):
        humps = len(re.findall(r"[a-z][A-Z]", tok))
        alone = " " not in re.sub(r"\s+(?:mp3\d*|m4b|\d{1,4})$", "", s.strip(), flags=re.I)
        if len(tok) < 9 or humps < 1 or (humps < 2 and (len(tok) < 10 or not alone or not loose)):
            return tok                                    # "CanneryRow" alone splits; "DragonLance - ..." stays
        out = []
        for hump in re.findall(r"[A-Z]+(?![a-z])|[A-Z][a-z']*|[a-z']+|\d+|[^A-Za-z\d']+", tok):
            tail = []
            changed = True
            while changed:
                changed = False
                for w in _SMALL_JOIN:
                    if hump.lower().endswith(w) and len(hump) - len(w) >= 3:
                        tail.insert(0, w)
                        hump = hump[:-len(w)]
                        changed = True
                        break
                if not changed and len(hump) >= 3 and hump.endswith("a") and (hump[:-1].lower() in _SMALL_WORDS or any(
                        hump[:-1].lower().endswith(w) and len(hump) - 1 - len(w) >= 3 for w in _SMALL_JOIN)):
                    tail.insert(0, "a")                   # "Wasa" -> "Was a", "Toa" -> "To a"
                    hump = hump[:-1]
                    changed = True
            out.append(hump)
            out += tail
        return " ".join(out)
    return " ".join(split_tok(t) for t in s.split(" "))


def fix_underscores(s):
    """Scene-style names use '_' for apostrophes and colons: Rowan_s, I_ll, Title_ Subtitle."""
    loose = "_" in s or bool(re.search(r"[a-z][A-Z].*\s(?:mp3\d*|m4b)$", s))
    s = re.sub(r"(?<=[A-Za-z])_(?=(s|t|ll|re|ve|d|m)\b)", "'", s)
    s = re.sub(r"_\s+", ": ", s)
    s = s.replace("_", " ")
    return ws(decamel(s, loose))


def safe_name(s, maxlen=120):
    s = ws(re.sub(r"\s*[/\\]\s*", " - ", s.replace(":", " -")))
    s = WIN_BAD.sub("", s)
    s = s.rstrip(" .")
    if len(s) > maxlen:
        s = s[:maxlen].rstrip(" .")
    if re.fullmatch(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", s, re.I):
        s += "_"                                           # names Windows refuses to create
    return s or "Unknown"


def fmt_index(idx):
    if idx is None:
        return ""
    if float(idx).is_integer():
        return str(int(idx))
    return ("%g" % idx)


def pad_index(idx, width=2):
    if idx is None:
        return ""
    whole = int(idx)
    frac = idx - whole
    s = str(whole).zfill(width)
    if frac:
        s += ("%g" % frac)[1:]  # ".5"
    return s


def to_float(s):
    try:
        return float(str(s).strip())
    except Exception:
        return None


def natural_key(name):
    """Sort '02 x', '02.5 y', '03 z' properly; numbers compared as numbers."""
    parts = re.split(r"(\d+(?:\.\d+)?)", name.lower())
    key = []
    for p in parts:
        if not p:
            continue
        f = to_float(p)
        key.append((0, f, "") if f is not None else (1, 0, p))
    return key


def the_fix(s):
    """'Space Opera, The' -> 'The Space Opera'."""
    m = re.match(r"^(.*),\s*(The|A|An)$", s.strip(), re.I)
    return f"{m.group(2)} {m.group(1)}" if m else s


# ----------------------------------------------------------------------------
# Authors
# ----------------------------------------------------------------------------

JUNK_AUTHORS = {"", "unknown", "unknown author", "various", "calibre", "admin", "user", "author", "various authors",
                "various artists", "va", "anonymous", "anon", "multiple authors", "full cast", "n/a", "na", "none"}
GENRE_SERIES = re.compile(r"(?:non-?\s*fiction|fiction|short\s+stor(?:y|ies)(?:\s+collection)?|stories|novellas?|"
                          r"stand\s*-?alones?|misc\w*|other|collections?|anthology|omnibus|box\s*set|bbc|radio|drama)", re.I)


def norm_initials(s):
    """Initials always get a period and a space: "J.K. Rowling", "JK Rowling", "J K Rowling" -> "J. K. Rowling";
    "James S.A. Corey" -> "James S. A. Corey"; "Robert A Heinlein" -> "Robert A. Heinlein"; "L Ron Hubbard" -> "L. Ron Hubbard"."""
    s = re.sub(r"(?<=\b[A-Z]\.)(?=[A-Z][a-z])", " ", s or "")               # "G.K.Chesterton" -> "G.K. Chesterton"
    toks = s.split()
    if len(toks) < 2:
        return s
    out = []
    for i, t in enumerate(toks):
        last = i == len(toks) - 1
        letters = re.findall(r"[A-Z]", t)
        if not last and re.fullmatch(r"(?:[A-Z]\.?){1,3}", t) and not re.fullmatch(r"I{2,3}|IV", t) and \
                not (i == 0 and t in ("A", "I")) and \
                ("." in t or len(letters) == 1 or all(re.fullmatch(r"[A-Z]\.", o) for o in out)):
            out.extend(f"{c}." for c in letters)          # "JD" at the front, "S.A.", "A"
        else:
            out.append(t)
    return " ".join(out)


def is_last_first(name):
    """'Hurwitz, Gregg' / 'Jemisin, N. K.' -> True ; 'J. N. Chaney, Terry Maggert' -> False."""
    parts = [p.strip() for p in name.split(",")]
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return False
    if parts[1].lower().rstrip(".") in ("jr", "sr", "ii", "iii"):
        return False
    first = re.sub(r"\b[A-Z]\.\s*", "", parts[1]).strip()     # drop initials
    return " " not in parts[0] and len(first.split()) <= 2 and not re.search(r"\d", name)


NAME_PARTICLES = {"van", "von", "der", "den", "del", "della", "les", "bin", "ibn", "ter", "dos", "das", "zu"}


def normalize_author(name):
    name = ws(fix_underscores(name))
    name = re.sub(r"^zz(?=[A-Z])", "", name)                                  # "zzTroy Denning" (sorting prefix)
    name = re.sub(r"\s*\((?!with\b)[^()]*\)\s*$", "", name) or name         # "Kevin Hearne (Luke Daniels)"
    name = re.sub(r"\[[^\]]*\]", " ", name)                                   # "Gregg Hurwitz [Hurwitz, Gregg]"
    name = re.sub(r"\s*\((?:auth|author|editor|ed\.?)\)\s*$", "", name, flags=re.I)
    name = re.sub(r"\s*-\s*(?:editor|introduction|foreword|translator)\s*$", "", name, flags=re.I)
    name = re.sub(r"\s+(?:read|narrated)\s+by\s+.*$", "", name, flags=re.I)  # "Dean Sluyter Read by Dean Sluyter"
    name = re.sub(r",?\s*(?:PhD|Ph\.D\.|MD|M\.D\.)\s*$", "", name)
    name = re.sub(r"\s*\((?:audio|audiobook|ebook|epub)\)\s*$|\s+et\.?\s+al\.?\s*$", "", name, flags=re.I)
    name = ws(name).strip(" ,;-")
    parts = [p.strip() for p in name.split(",")]
    if is_last_first(name):
        name = f"{parts[1]} {parts[0]}"           # "Hurwitz, Gregg" -> "Gregg Hurwitz"
    elif len(parts) == 2 and parts[1].lower().rstrip(".") in ("jr", "sr", "ii", "iii"):
        name = f"{parts[0]} {parts[1]}"
    toks = ws(name).split()
    if len(toks) >= 3 and toks[-1].islower() and len(toks[-1]) >= 3 and all(t[:1].isupper() for t in toks[:-1]):
        name = " ".join(t[:1].upper() + t[1:] if t.islower() and len(t) >= 3 and t not in NAME_PARTICLES
                        and t not in FUNCTION_WORDS and t not in ("the", "and", "of") else t for t in toks)
    return norm_initials(ws(name))                       # "Barry J hutchison" -> "Barry J. Hutchison"


def split_authors(s):
    """'J.N. Chaney, Rick Partlow' / 'A & B' / 'A and B' -> list. 'Hurwitz, Gregg' stays one."""
    s = re.sub(r"(?<=[a-z.])_(?=[A-Z])", ", ", s or "")            # "David Bach_John David Mann"
    s = re.sub(r"\(\s*with\s+([^)]+)\)", r", \1", s, flags=re.I)  # "Spencer Johnson (with Larry Wilson)"
    s = re.sub(r"\[[^\]]*\]", " ", s)
    s = ws(fix_underscores(s)).strip(" ,;")
    if not s:
        return []
    if is_last_first(s):
        return [normalize_author(s)]
    pieces = re.split(r"\s*(?:,|;|&|\+|\band\b|\bwith\b)\s*", s)
    pieces = [normalize_author(p) for p in pieces if p.strip()]
    return [p for p in pieces if p] or [normalize_author(s)]


FUNCTION_WORDS = {"the", "a", "an", "of", "to", "and", "in", "on", "for", "with", "when", "how", "you", "your", "is", "are",
                  "not", "my", "be", "at", "from", "why", "what", "who", "it", "this", "that", "secrets", "ways", "guide"}


NOT_NAME_WORDS = {"version", "new", "order", "side", "am", "we", "don't", "dark", "press", "kid", "jedi", "sith", "forces", "squadron",
                  "rendezvous", "empire", "encounters", "lost", "reborn", "rising", "trilogy", "duology", "sci", "fi", "universe", "world", "worlds", "crime", "thriller", "thrillers", "horror", "mystery", "mysteries",
                  "fantasy", "classics", "classic", "stories", "tales", "radio", "theatre", "theater", "drama",
                  "collection", "saga", "chronicles", "star", "force", "wars", "trek", "zone", "audio", "true",
                  "history", "philosophy", "science", "fiction", "novels", "books", "series", "update", "edition",
                  "pack", "packs", "paxk", "set", "box", "top", "best", "nyt", "audible", "naxos", "graphic", "dc", "marvel",
                  "complete", "ultimate", "dramas", "dramatisations", "adventures", "adventure", "indexes", "index",
                  "resources", "non-fiction", "nonfiction", "sci-fi", "scifi", "romance", "novella", "novellas",
                  "bbc", "audiobook", "audiobooks", "audiooks", "updated", "volume", "vol", "library", "files", "folder",
                  "january", "february", "july", "september", "october", "november", "december",
                  "bestsellers", "favourites", "favorites", "inspector", "detective", "dci", "sergeant", "constable",
                  "commander", "agent", "captain", "chief"}


def looks_like_person(s):
    """'Clay Scroggins', 'J.N. Chaney', 'Rodd Wagner' -> True ; 'How to Lead When...' -> False."""
    s = ws(re.sub(r"\(\s*with[^)]*\)", "", s or "", flags=re.I))
    s = ws(re.sub(r"\s['\"\u2018\u201c][A-Z][a-z]+['\"\u2019\u201d](?=\s)", " ", s))   # E E 'Doc' Smith
    s = re.sub(r"(?<=[A-Z]\.)(?=[A-Z][a-z])", " ", s)                       # "G.K.Chesterton"
    if not s or re.search(r"\d", s) or re.search(r"\s[-\u2013\u2014]\s|[:;/|\[\](){}~#@+]", s):
        return False
    for name in split_authors(s)[:4]:
        toks = name.replace(".", ". ").split()
        if not 2 <= len(toks) <= 4:
            return False
        if len(toks) == 2 and re.fullmatch(r"I{1,3}|IV|VI{0,3}", toks[-1]):
            return False
        if any(len(t) > 2 and t.isupper() and "." not in t for t in toks):
            return False
        if any((t.lower().strip(".,") in FUNCTION_WORDS or t.lower().strip(".,") in NOT_NAME_WORDS)
               and not re.fullmatch(r"[A-Z]\.", t) and not (t == "A" and 0 < i < len(toks) - 1)
               for i, t in enumerate(toks)):
            return False                                                    # ("Robert A Heinlein": a middle initial)
        if any(re.search(r"[a-z]['\u2019]s$", t) for t in toks):
            return False                                                    # "Cat's Cradle", "Lucifer's Hammer"
        particles = {"le", "la", "de", "du", "da", "di", "del", "della", "der", "den", "van", "von", "bin", "al", "el", "st", "ten"}
        if not all(t[0].isalpha() and (t[0].isupper() or t.lower().strip(".") in particles) for t in toks):
            return False
        if toks[0].lower() in particles and not toks[0][0].isupper():
            return False
    return True


def author_key(name):
    import unicodedata
    name = "".join(c for c in unicodedata.normalize("NFKD", name or "") if not unicodedata.combining(c))   # Carré = Carre
    toks = [t for t in re.split(r"[\s.]+", name.lower()) if t]
    if not toks:
        return ""
    return (toks[0][:1] + "|" + toks[-1]) if len(toks) > 1 else toks[0]


LABEL_WORDS = re.compile(r"\b(audio|graphic\s*audio|productions?|media|studios?|publishing|publishers?|records|recordings|dimension|"
                         r"audible|tantor|blackstone|brilliance|podium|recorded\s+books|full\s+cast|bbc|radio)\b", re.I)


def author_is_junk(a):
    a = (a or "").strip()
    return (a.lower() in JUNK_AUTHORS or "@" in a or "www." in a.lower() or bool(LABEL_WORDS.search(a))
            or bool(re.match(r"^(?:narrated|read|performed)\s+by\b", a, re.I)) or not re.search(r"[^\W\d_]", a))


# ----------------------------------------------------------------------------
# Series / title parsing
# ----------------------------------------------------------------------------

NUM = r"(\d+(?:\.\d+)?)"
SERIES_PATTERNS = [
    # (The Broken Earth Book 1) (Imperial Radch #1 of 3) (Dresden Files #15 od 17) (Locked Tomb Series Book 2)
    re.compile(r"\(\s*\(?\s*([^()#]+?)\s*(?:series\s*)?,?\s*(?:#|book|bk\.?|vol\.?|volume|part|no\.?)\s*" + NUM +
               r"(?:\s*(?:of|od)\s*\d+)?\s*\)", re.I),
    # (Book 1 of The Wheel of Time)
    re.compile(r"\(\s*(?:book|#|vol\.?|volume)\s*" + NUM + r"\s+of\s+(?:the\s+series\s+)?([^()]+?)\s*\)", re.I),
    # (Scot Harvath 1)  - bare number, lowest priority
    re.compile(r"\(\s*(?!(?:volume|vol|book|part|disc|cd|episode|chapter)\b)([A-Za-z][^()#]*?[A-Za-z])\s*,?\s+" + NUM + r"\s*\)", re.I),
    # "Death's Grip - DS Tomek Bowen Crime Thriller, Book 2"  (no brackets, at the end)
    re.compile(r"\s+-\s+([A-Za-z][^()\-#]*?)\s*,?\s+(?:book|bk\.?|#|vol\.?|volume)\s*" + NUM + r"\s*$", re.I),
]
SUBTITLE_JUNK = re.compile(
    r"\s*(?:--|[:\-–—])\s*(?:an?|the|book\s+\d+\s+of\s+the)?\s*([^:]*?)\s*"
    r"(?:novel|novella|short story|story|thriller|mystery|novelette|series)\s*$", re.I)


def strip_series_suffix(t):
    """'A Dance at the Slaughterhouse Matthew Scudder, Book 9' -> ('A Dance at the Slaughterhouse', 'Matthew Scudder', 9)
    'A Ticket to the Boneyard A Matthew Scudder Crime Novel, Book 8' -> (..., 'Matthew Scudder', 8)."""
    m = re.search(r",\s*book\s*(\d+(?:\.\d+)?)\s*$", t or "", re.I)
    if not m:
        return t, None, None
    head = ""
    if " - " in t[:m.start()]:                                 # "Book 9 - A Dance ... Matthew Scudder, Book 9"
        head, rest = t.rsplit(" - ", 1)
        nt, ser, idx = strip_series_suffix(rest)
        return (head + " - " + nt if ser else t), ser, idx
    words = t[:m.start()].split()
    idx = to_float(m.group(1))
    if len(words) >= 3 and words[-1].lower() in ("novel", "mystery", "thriller", "book", "series"):
        end = len(words) - 1 - (1 if words[-2].lower() == "crime" else 0)
        start = end
        while start > 0 and start > end - 4 and words[start - 1][:1].isupper() and words[start - 1].lower() not in ("a", "an", "the"):
            start -= 1
        if start < end and start > 0:
            cut = start - 1 if words[start - 1].lower() in ("a", "an", "the") else start
            if cut > 0:
                return " ".join(words[:cut]).rstrip(" -,:"), " ".join(words[start:end]), idx
        return t, None, None
    if len(words) >= 4 and words[-1][:1].isupper() and words[-2][:1].isupper() and words[-3][:1].isupper():
        return " ".join(words[:-2]).rstrip(" -,:"), " ".join(words[-2:]), idx
    return t, None, None


def parse_series(text):
    """Return (series, index, text_without_series_parenthetical)."""
    for i, pat in enumerate(SERIES_PATTERNS):
        m = pat.search(text)
        if m:
            if i != 1:
                series, idx = m.group(1), to_float(m.group(2))
            else:
                idx, series = to_float(m.group(1)), m.group(2)
            series = the_fix(ws(re.sub(r"\bseries$", "", ws(series), flags=re.I)))
            rest = ws(text[:m.start()] + " " + text[m.end():])
            if GENRE_SERIES.fullmatch(series):
                return None, None, rest
            return series, idx, rest
    return None, None, text


def series_hint(title):
    """'Hellbent--An Orphan X Novel' / 'The Intern: An Orphan X Short Story' -> 'Orphan X'."""
    m = SUBTITLE_JUNK.search(title)
    if m and m.group(1).strip():
        h = ws(m.group(1))
        if 1 <= len(h.split()) <= 5 and h.lower() not in ("a", "an", "the"):
            return h
    return None


TECH_JUNK = re.compile(r"[\[{]?\s*\d{2,3}(?:-\d{2,3})?k\b[^\]}]*?(?:MB|GB)\s*[\]}]?|\{\s*\d+(?:\.\d+)?\s*[mg]b\s*\}", re.I)   # 128k 06;21;45 350MB]
HASHTAG = re.compile(r"(?:^|\s)#[A-Za-z]\w*")                                       # #Nebula (not #2)
AUDIOBOOK_JUNK = re.compile(r"\s*[\u2502|]\s*(?:full\s+)?audio\s*book\b.*$|\s*-\s*(?:full\s+)?audiobook\s*$", re.I)


ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6, "vii": 7, "viii": 8, "ix": 9, "x": 10,
         "xi": 11, "xii": 12, "xiii": 13, "xiv": 14, "xv": 15, "xvi": 16, "xvii": 17, "xviii": 18, "xix": 19, "xx": 20}
PAREN_JUNK = re.compile(
    r"\s*[(\[]\s*(?:naxos|graphic\s*audio|audible(?:\s+(?:original|studios))?|(?:updated|new|revised)\s+version|"
    r"(?:\d{4}\s+|new\s+|revised\s+|anniversary\s+)?edition|[lh]q(?:\s+audio)?|audio\s*-?\s*book,?\s*|"
    r"m4b|mp3|aac|flac|na|v|dramati[sz]ed|full[\s-]cast|\d+\s*hrs?\.?(?:\s*\d+\s*m(?:in)?s?\.?)?|"
    r"(?:writing|written)\s+as\s+[^)\]]+|\d+\s+(?:short\s+stor(?:y|ies)|stories|novellas?|books|parts|cds|discs)|"
    r"(?:complete\s+and\s+)?uncut(?:\s+edition)?|by\s+[a-z][^)\]]*|\d+\s*(?:mp3s?|files?|tracks?|parts?|discs?|cds?)?\s*-\s*[UA]|"
    r"non-?fiction|short\s+story|novella|complete(?:\s+(?:series|collection|set|saga))?|graphic\s+novels?)\s*[)\]]", re.I)
SIZE_JUNK = re.compile(r"(?<=\S)\s+\d+(?:\.\d+)?\s?(?:GB|MB)\b", re.I)                      # 'Dresden Files 22GB'
BITRATE_RUNTIME = re.compile(r"(?:\s+\d{1,3}k|(?<=\)))\s+(\d{1,3})[.;:](\d{2})[.;:](\d{2})\b(?:\s+\d+(?:\.\d+)?\s?[MG]B)?\s*[\]}]?", re.I)


def scrub_name(s):
    s = re.sub(r"\bThe(?=[A-Z][a-z])", "The ", s)                          # "TheBroker", "TheLast Juror"
    if " " not in s.strip() and s.count(".") >= 2:
        s = re.sub(r"(?<=[A-Za-z]{2})\.(?=[A-Za-z]{2})", " ", s)              # "Ultimate.Relationship.Program"
    else:
        s = re.sub(r"(?<=[a-z]{2})\.(?=[A-Z][a-z]+\.[A-Z])", " ", s)          # "Robbins - Ultimate.Relationship.Program.CD1"
    """Remove tags that are never part of a title: (Naxos), (Updated Version), (2024 edition), (LQ Audio),
    (writing as ...), 22GB, 'V1', 'Book II' -> 'Book 2', 'Name- Title' -> 'Name - Title'."""
    s = re.sub(r"\b(book|bk\.?|vol\.?|volume|part)\s+([IVXivx]{1,5})\b(?![\w'])",
               lambda m: f"{m.group(1)} {ROMAN[m.group(2).lower()]}" if m.group(2).lower() in ROMAN else m.group(0), s, flags=re.I)
    s = PAREN_JUNK.sub(" ", s)
    s = re.sub(r"\.(?:mp3|m4a|m4b|aac|flac|ogg|opus|wma)$", "", s, flags=re.I)
    s = re.sub(r"\s*\((?:short(?:\s+story)?|novella|novelette)\)", " ", s, flags=re.I)
    s = SIZE_JUNK.sub(" ", s)
    s = re.sub(r"\s*\b\d{2,3}\s?k(?:bps)?\b(?:\s+(?:mp3|m4b)s?\b)?", " ", s, flags=re.I)   # '64kbps', '64k mp3s'
    s = re.sub(r"\s+(?:mp3|m4b)s\b", " ", s, flags=re.I)
    s = re.sub(r"\s+[Vv]\d(?=\s*(?:[\[({]|$))", "", s)                       # 'Witchmark V1 [128k ...]'
    s = re.sub(r"\s*(?:[\u2502|]\s*|\s-\s*)?(?:full\s+|unabridged\s+)?audio\s*book\s*$", "", s, flags=re.I)   # 'One Golden Summer Audiobook', '... │ Audiobook'
    s = re.sub(r"\(\s+", "(", re.sub(r"\s+\)", ")", s))
    s = re.sub(r"(?<=[\w)\]])-\s+(?=\S)", " - ", s)                          # 'Ripley, Book 4- The Boy...'
    s = re.sub(r"(?<=\S)\s+-(?=[A-Za-z])", " - ", s)                          # 'Old Kingdom 1 to 6 -Terciel'
    return ws(s)


def strip_author_from_title(title, authors):
    """'See Me Nicholas Sparks' -> 'See Me' ; 'Nicholas Sparks - See Me' -> 'See Me'."""
    for a in authors or []:
        if len(a) < 5 or " " not in a.strip():           # a one-word "author" is usually a series/character: "Dexter"
            continue
        pat = re.escape(a).replace(r"\ ", r"[\s._]*")
        lm = re.match(r"^(.+?)\s+-\s+(.+)$", title)
        if lm and len(split_authors(lm.group(1))) > 1 and author_key(a) in {author_key(x) for x in split_authors(lm.group(1))} \
                and all(looks_like_person(x) for x in split_authors(lm.group(1))):
            title = lm.group(2)                                       # "Brian Andrews, Jeffrey Wilson - Collateral"
            continue
        if re.search(r",\s*" + pat + r"\s*$|^\s*" + pat + r"\s*,|^\s*" + pat + r"['\u2019]s?\s", title, re.I):
            continue                                                  # "I, Alex Cross", "Alex Cross, Run", "Alex Cross's Trial"
        t2 = re.sub(r"^\s*" + pat + r"\s*[-:]\s*(?=\S)", "", title, flags=re.I)
        if t2 == title and len(title.split()) >= len(a.split()) + 1:
            t2 = re.sub(r"^\s*" + pat + r"\s+(?=[A-Z0-9])", "", title)          # 'Albert Camus The Plague...'

        t3 = re.sub(r"(?<=\S)\s*(?:[-:_]\s*|\s(?:by|By|BY)\s+)" + pat + r"\s*$", "", t2, flags=re.I)
        if t3 == t2 and len(t2.split()) - len(a.split()) >= 2:       # "See Me Nicholas Sparks" (but not "Kill Alex Cross")
            t3 = re.sub(r"(?<=\S)\s+" + pat + r"\s*$", "", t2, flags=re.I)
        t2 = t3
        t2 = re.sub(r"\s*\(\s*(?:by\s+)?" + pat + r"\s*\)", "", t2, flags=re.I)
        if t2.strip() and not COLLECTION_WORDS.fullmatch(ws(t2)) and not re.fullmatch(r"[\W\d_]*", t2) and not re.fullmatch(
                r"(?:interviews?|lectures?|stories|short stories|collection|biography|reads|readings|speaks|talks)", ws(t2), re.I):
            title = t2
    return ws(title)


def clean_title(title, series=None):
    t = scrub_name(fix_underscores(title))
    t = re.sub(r"\[[^\]]*\]", " ", t)                      # [64k 12;00;34 660MB]
    t = TECH_JUNK.sub(" ", t)
    t = re.sub(r"\{[^}]*\}", " ", t)
    t = HASHTAG.sub(" ", t)
    t = re.sub(r"\s*\(merged(?:\s+mp3s?)?\)|\s+komplett\b", " ", t, flags=re.I)
    t = re.sub(r"\b(unabridged|abridged|retail|FIXED|mp3\d+)\b|[\s-]+\b(?:unabr|unab|unb|abr)\.?$", " ", t, flags=re.I)
    t = AUDIOBOOK_JUNK.sub(" ", t)
    if not (series and re.match(re.escape(series) + r",\s*book\s*\d", t, re.I)):
        t = re.sub(r"\s+(?:(?:an?|the)\s+)?[A-Z][\w'\u2019]+(?:\s+[A-Z][\w'\u2019]+){0,3}"
                   r"(?:\s+(?:crime\s+)?(?:novel|mystery|thriller|book))?,\s*book\s*\d+(?:\.\d+)?\s*$", "", t, flags=re.I)
    t = re.sub(r"\(\s*\)", " ", t)
    t = re.sub(r"\s*\((?:19|20)\d{2}\)\s*", " ", t)                 # "(2019)"
    _, _, t = parse_series(t)
    t = SUBTITLE_JUNK.sub("", t) if SUBTITLE_JUNK.search(t) else t
    t = re.sub(r"\s*\((?:a\s+)?novel\)\s*$", "", t, flags=re.I)
    if series:
        t = re.sub(r"\s*\(\s*" + re.escape(series) + r"\s*\)\s*$", "", t, flags=re.I)
        t = re.sub(r"^\s*" + re.escape(series) + r"\s*[;:]\s*(?=\S)", "", t, flags=re.I)  # "Cinder Spires; Aeronaut's..."
        t = re.sub(r"(\b" + re.escape(series) + r")\s+" + re.escape(series) + r"\s*$", r"\1", t, flags=re.I)  # "Taken in Death In Death"
        sk = series_key(series)
        bits = [b for b in re.split(r"\s+-\s+", t) if b.strip()]
        if len(bits) > 1 and len(sk) >= 5:                    # "Collander Square - Thomas Pitt" in series "Inspector Thomas Pitt"
            keep = [b for b in bits if not (series_key(b) == sk or (len(series_key(b)) >= 5 and sk.endswith(series_key(b))))]
            if keep:
                t = " - ".join(keep)
    t = the_fix(ws(t).strip(" -.,;"))
    if t and t[0].islower() and not t.islower() and re.match(r"(?:the|a|an|of)\b", t):
        t = t[0].upper() + t[1:]
    if len(re.sub(r"[^A-Z]", "", t)) >= 5 and t.isupper():
        t = t.lower()                                    # "PRIVATE SCANDALS", "SANCTUARY"
    t = re.sub(r"^(?:a\s+)?novel\s+-\s+", "", t, flags=re.I)  # "Novel - Birthright"
    w = t.split()
    if t and (t.islower() or (len(w) >= 2 and w[0][:1].isupper() and all(x.islower() for x in w[1:])
                               and any(len(x) > 3 for x in w[1:]))):        # "Darkly dreaming dexter"
        small = {"a", "an", "the", "of", "and", "or", "in", "on", "at", "to", "for", "by", "with"}
        w = t.split()
        t = " ".join(x if (i and x in small) else x[:1].upper() + x[1:] for i, x in enumerate(w))
    return t


# ----------------------------------------------------------------------------
# Data model
# ----------------------------------------------------------------------------

@dataclass
class Item:
    kind: str                       # "ebook" | "audio"
    sources: list                   # source file paths (audio: ordered tracks)
    title: str = ""
    authors: list = field(default_factory=list)
    series: str = ""
    index: float = None
    narrator: str = ""
    flags: list = field(default_factory=list)
    include: bool = True
    status: str = ""
    src_dir: str = ""
    prefix_index: bool = False      # number came from a curated filename prefix
    series_votes: list = field(default_factory=list)
    epub_opf: str = ""              # internal path of the OPF (ebooks)
    covers: list = field(default_factory=list)
    stated_runtime: float = None    # seconds, from folder name
    actual_runtime: float = None
    size: int = 0
    year: str = ""
    abs_meta: dict = None           # existing Audiobookshelf metadata.json contents (carried over)
    from_metadata: bool = False     # details came from metadata.json / .opf
    part_nums: list = None          # part numbers per source file (loose multi-part books)
    name_parts: list = None         # "A - B - C" pieces of the name, for author/title order checks
    dup_of: object = None           # the copy that was kept instead of this one
    subtitle: str = ""
    author_src: str = ""            # where the author came from: meta / name / folder / parent / tag
    tags: dict = None               # embedded audio tags of the first track (see book_tags)
    extra: dict = field(default_factory=dict)   # asin, publisher, description... for metadata.json / .opf
    dest: str = ""                  # relative destination (dir for audio, file for ebook)

    @property
    def author(self):
        return self.authors[0] if self.authors else "Unknown Author"

    @property
    def ext(self):
        return os.path.splitext(self.sources[0])[1].lower() if self.sources else ""


# ----------------------------------------------------------------------------
# EPUB metadata
# ----------------------------------------------------------------------------

def read_epub(path):
    """Return dict(title, creators, series, index, opf) or raise."""
    with zipfile.ZipFile(long_path(path)) as z:
        cont = z.read("META-INF/container.xml").decode("utf-8", "replace")
        opf = re.search(r'full-path="([^"]+)"', cont).group(1)
        o = z.read(opf).decode("utf-8", "replace")
    md = re.search(r"<(?:\w+:)?metadata.*?</(?:\w+:)?metadata>", o, re.S)
    md = md.group(0) if md else o

    def unent(s):
        return ws(re.sub(r"<[^>]+>", "", s).replace("&amp;", "&").replace("&lt;", "<")
                  .replace("&gt;", ">").replace("&#39;", "'").replace("&quot;", '"'))
    titles = [unent(x) for x in re.findall(r"<dc:title[^>]*>(.*?)</dc:title>", md, re.S)]
    creators = [unent(x) for x in re.findall(r"<dc:creator[^>]*>(.*?)</dc:creator>", md, re.S)]
    series = re.search(r'name="calibre:series"\s+content="([^"]*)"', md) or \
        re.search(r'content="([^"]*)"\s+name="calibre:series"', md)
    sidx = re.search(r'name="calibre:series_index"\s+content="([^"]*)"', md) or \
        re.search(r'content="([^"]*)"\s+name="calibre:series_index"', md)
    s, i = (unent(series.group(1)) if series else ""), (to_float(sidx.group(1)) if sidx else None)
    if not s:
        m = re.search(r'<meta[^>]*property="belongs-to-collection"[^>]*id="([^"]+)"[^>]*>(.*?)</meta>', md, re.S)
        if m:
            s = unent(m.group(2))
            gp = re.search(r'refines="#%s"[^>]*property="group-position"[^>]*>(.*?)</meta>' % re.escape(m.group(1)), md, re.S)
            i = to_float(unent(gp.group(1))) if gp else None
    return {"title": titles[0] if titles else "", "creators": [c for c in creators if c],
            "series": s, "index": i, "opf": opf}


def read_mobi(path):
    """Title / authors from a MOBI, AZW or AZW3 file's EXTH header (no external tools needed)."""
    import struct
    with open(long_path(path), "rb") as fh:
        head = fh.read(78 + 8)
        if len(head) < 86 or head[60:68] not in (b"BOOKMOBI", b"TEXtREAd"):
            raise ValueError("not a MOBI file")
        rec0 = struct.unpack(">I", head[78:82])[0]
        fh.seek(rec0)
        r0 = fh.read(64 * 1024)
    out = {"title": "", "creators": [], "series": "", "index": None, "opf": ""}
    if r0[16:20] != b"MOBI":
        return out
    mlen, = struct.unpack(">I", r0[20:24])
    enc = "cp1252" if struct.unpack(">I", r0[28:32])[0] == 1252 else "utf-8"
    nmoff, nmlen = struct.unpack(">II", r0[84:92])
    out["title"] = r0[nmoff:nmoff + nmlen].decode(enc, "replace").strip()
    flags, = struct.unpack(">I", r0[128:132])
    if flags & 0x40:
        e = 16 + mlen
        if r0[e:e + 4] == b"EXTH":
            count, = struct.unpack(">I", r0[e + 8:e + 12])
            pos = e + 12
            for _ in range(count):
                if pos + 8 > len(r0):
                    break
                typ, ln = struct.unpack(">II", r0[pos:pos + 8])
                val = r0[pos + 8:pos + ln].decode(enc, "replace").strip()
                if typ == 100 and val:
                    out["creators"].append(val)
                elif typ == 503 and val:
                    out["title"] = val
                pos += ln
    return out


def write_epub(src, dst, item):
    """Copy EPUB to dst with corrected title/author/series in its OPF. Content untouched."""
    with zipfile.ZipFile(long_path(src)) as z:
        opfp = item.epub_opf or re.search(r'full-path="([^"]+)"', z.read("META-INF/container.xml").decode()).group(1)
        o = z.read(opfp).decode("utf-8")
        v3 = 'version="3' in o[:800]
        t = xml_escape(item.title)
        o = re.sub(r"(<dc:title[^>]*>).*?(</dc:title>)", lambda m: m.group(1) + t + m.group(2), o, count=1, flags=re.S)
        # authors: rewrite existing creator elements, drop extras, add missing
        creators = list(re.finditer(r"<dc:creator[^>]*>.*?</dc:creator>", o, re.S))
        if creators:
            first = creators[0]
            tag_open = re.match(r"<dc:creator[^>]*>", first.group(0)).group(0)
            tag_open = re.sub(r'\s+opf:file-as="[^"]*"', "", tag_open)
            new = []
            for a in item.authors:
                fa = ""
                if 'xmlns:opf' in o or 'opf:role' in tag_open:
                    toks = a.split()
                    fa = ' opf:file-as="%s"' % xml_escape(f"{toks[-1]}, {' '.join(toks[:-1])}" if len(toks) > 1 else a)
                to = re.sub(r'\s+id="[^"]*"', "", tag_open) if new else tag_open
                new.append(to[:-1] + fa + ">" + xml_escape(a) + "</dc:creator>")
            o = o[:first.start()] + "\n    ".join(new) + o[first.end():]
            for m in reversed(list(re.finditer(r"<dc:creator[^>]*>.*?</dc:creator>", o, re.S))[len(new):]):
                o = o[:m.start()] + o[m.end():]
        else:
            add = "".join(f"\n    <dc:creator>{xml_escape(a)}</dc:creator>" for a in item.authors)
            o = re.sub(r"(</dc:title>)", lambda m: m.group(1) + add, o, count=1)
        # series: remove old, add new
        o = re.sub(r'\s*<meta[^>]*name="calibre:series(?:_index)?"[^>]*/>', "", o)
        ids = re.findall(r'<meta[^>]*property="belongs-to-collection"[^>]*id="([^"]+)"', o)
        o = re.sub(r'\s*<meta[^>]*property="belongs-to-collection"[^>]*>.*?</meta>', "", o, flags=re.S)
        for i in ids:
            o = re.sub(r'\s*<meta[^>]*refines="#%s"[^>]*>.*?</meta>' % re.escape(i), "", o, flags=re.S)
        if item.series:
            s = xml_escape(item.series)
            add = f'\n    <meta name="calibre:series" content="{s}"/>'
            if item.index is not None:
                add += f'\n    <meta name="calibre:series_index" content="{fmt_index(item.index)}"/>'
            if v3:
                add += f'\n    <meta property="belongs-to-collection" id="ss-series">{s}</meta>' \
                       f'\n    <meta refines="#ss-series" property="collection-type">series</meta>'
                if item.index is not None:
                    add += f'\n    <meta refines="#ss-series" property="group-position">{fmt_index(item.index)}</meta>'
            o = re.sub(r"(\s*</(?:\w+:)?metadata>)", lambda m: add + m.group(1), o, count=1)
        with zipfile.ZipFile(dst, "w") as w:
            if "mimetype" in z.namelist():
                w.writestr(zipfile.ZipInfo("mimetype"), z.read("mimetype"), compress_type=zipfile.ZIP_STORED)
            for info in z.infolist():
                if info.filename == "mimetype":
                    continue
                data = o.encode("utf-8") if info.filename == opfp else z.read(info)
                w.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED)
    # verify
    with zipfile.ZipFile(dst) as z:
        if z.testzip() is not None:
            raise IOError("written EPUB failed verification")


# ----------------------------------------------------------------------------
# Ebook scanning
# ----------------------------------------------------------------------------

PREFIX_RE = re.compile(r"^\s*(\d{1,3}(?:\.\d+)?)\s*[\)\.\-]\s+(.*)$")


def parse_ebook_name(stem):
    s = re.sub(r"\s+[\u2013\u2014]\s+", " - ", stem)
    s = re.sub(r"(?<=[a-z.])_(?=[A-Z])", ", ", s)
    s = fix_underscores(s).lstrip("_ ").strip()
    out = {"title": "", "authors": [], "series": None, "index": None, "prefix": False, "year": ""}
    m = PREFIX_RE.match(s)
    if m:
        out["index"], out["prefix"], s = to_float(m.group(1)), True, m.group(2)
    y = re.search(r"\(((?:19|20)\d{2})\)", s)
    if y:
        out["year"], s = y.group(1), ws(s[:y.start()] + " " + s[y.end():])
    ser, idx, s2 = parse_series(s)
    if ser:
        out["series"] = ser
        if out["index"] is None:
            out["index"] = idx
        s = s2
    m = re.match(r"^(.*?)\s*\(([^()]+)\)\s*$", s)          # Title (Author)
    if m and not re.search(r"\d", re.sub(r"\[[^\]]*\]", "", m.group(2))):
        out["title"], out["authors"] = m.group(1), split_authors(m.group(2))
        return out
    if " - " not in s:
        m = re.match(r"^([A-Z][\w.'\u2019]*(?:\s+[\w.'\u2019]+){1,3})-(?=[A-Z])(.+)$", s)
        if m and looks_like_person(m.group(1)) and len(m.group(2).split()) >= 1:
            s = m.group(1) + " - " + m.group(2)
    parts = [p.strip() for p in re.split(r"\s+-\s+", s) if p.strip()]
    for i, part in enumerate(parts):
        if i and re.fullmatch(r"(?:translator|translated|trans\.?|editor|ed\.?|eds\.?|introduction|foreword|narrator|reader)", part, re.I):
            prev = split_authors(parts[i - 1])
            parts[i - 1] = ", ".join(prev[:-1]) if len(prev) > 1 else parts[i - 1]
            parts = parts[:i] + parts[i + 1:]
            break
    if len(parts) >= 2 and out["series"] is None:
        for i, part in enumerate(parts):
            sm = SERIES_PART.match(part)
            if sm and i < len(parts) - 1:
                out["series"], out["index"] = ws(sm.group(1)), out["index"] if out["index"] is not None else to_float(sm.group(2))
                parts = parts[:i] + parts[i + 1:]
                break
    out["parts"] = parts
    if len(parts) == 1:
        out["title"] = parts[0]
        return out
    if len(parts) >= 3:                                   # "Last Shot - Hurwitz, Gregg - Rackley 04"
        rest = []
        lf = [p for p in parts if is_last_first(p)]
        pick = lf[0] if lf else next((p for p in parts if looks_like_person(p)), None)
        for p in parts:
            sm = re.match(r"^(.+?)\s+(?:book\s*|#\s*)?(\d{1,3}(?:\.\d+)?)$", p, re.I)
            if not out["authors"] and p == pick:
                out["authors"] = split_authors(p)
            elif sm and out["series"] is None and rest:
                out["series"], out["index"] = ws(sm.group(1)), to_float(sm.group(2))
            else:
                rest.append(p)
        if out["authors"]:
            out["title"] = " - ".join(rest)
            return out
    if len(parts) >= 2:
        a, b = parts[0], " - ".join(parts[1:])
        out["_pair"] = (a, b)                                 # decided later vs embedded metadata
        if (looks_like_person(parts[-1]) or is_last_first(parts[-1])) and not looks_like_person(a):
            out["title"], out["authors"] = " - ".join(parts[:-1]), split_authors(parts[-1])   # "Title - Author"
        else:
            out["title"], out["authors"] = b, split_authors(a)                              # "Author - Title"
        return out
    out["title"] = s
    return out


def overlap(a, b):
    ta = set(re.findall(r"[a-z]+", a.lower()))
    tb = set(re.findall(r"[a-z]+", b.lower()))
    return len(ta & tb) / max(1, min(len(ta), len(tb)))


def scan_ebook(path):
    stem, ext = os.path.splitext(os.path.basename(path))
    it = Item(kind="ebook", sources=[path], src_dir=os.path.dirname(path))
    try:
        it.size = os.path.getsize(long_path(path))
    except OSError:
        pass
    fn = parse_ebook_name(stem)
    meta = None
    if ext.lower() == ".epub":
        try:
            meta = read_epub(path)
            it.epub_opf = meta["opf"]
        except Exception as e:
            it.flags.append(f"EPUB unreadable ({type(e).__name__}) - copied as-is")
    elif ext.lower() in (".mobi", ".azw", ".azw3"):
        try:
            meta = read_mobi(path)
        except Exception:
            meta = None

    # Decide "A - B" orientation with help of the embedded author
    if "_pair" in fn and meta and meta["creators"]:
        a, b = fn["_pair"]
        c = " ".join(meta["creators"])
        if overlap(b, c) > overlap(a, c):
            fn["title"], fn["authors"] = a, split_authors(b)

    # Authors: embedded unless junk; else filename
    authors = []
    if meta and meta["creators"]:
        for c in meta["creators"]:
            authors.extend(split_authors(c))
        authors = [a for a in authors if not author_is_junk(a)]
    if not authors:
        authors = [a for a in fn["authors"] if not author_is_junk(a)]
    if not authors:
        it.flags.append("Author unknown")
    it.authors = list(dict.fromkeys(authors))

    # Series votes & index
    raw_title = (meta["title"] if meta and meta["title"] and not author_is_junk(meta["title"]) else "") or fn["title"]
    ts, ti, _ = parse_series(fix_underscores(raw_title))
    votes = []
    if ts:
        votes.append(ts)
    h = series_hint(fix_underscores(raw_title)) or series_hint(fn["title"])
    if h:
        votes.append(h)
    m = re.search(r"\(([^()]+)\)\s*$", fix_underscores(raw_title))
    if m and not re.search(r"\d", m.group(1)) and len(m.group(1).split()) <= 5:
        votes.append(ws(m.group(1)))                       # "Into the Fire (Orphan X)"
    if fn["series"]:
        votes.append(fn["series"])
    if meta and meta["series"]:
        votes.append(meta["series"])
    it.series_votes = votes
    it.series = (ts or fn["series"] or (meta["series"] if meta else "") or h or "")
    it.prefix_index = fn["prefix"]
    if fn["prefix"]:
        it.index = fn["index"]
        if meta and meta["index"] is not None and meta["series"] and abs(meta["index"] - fn["index"]) > 0.01:
            it.flags.append(f"Number fixed: file said {fmt_index(meta['index'])}, folder order says {fmt_index(fn['index'])}")
    else:
        it.index = ti if ti is not None else (fn["index"] if fn["index"] is not None else (meta["index"] if meta else None))

    it.year = fn.get("year") or ""
    if not (meta and meta.get("creators")) and len(fn.get("parts") or []) >= 2:
        it.name_parts = fn["parts"]
    if it.authors:
        raw_title = strip_author_from_title(fix_underscores(raw_title), it.authors)
    it.title = clean_title(raw_title, it.series) or clean_title(fn["title"], it.series) or stem
    if not it.title:
        it.flags.append("Title unknown")
    return it


# ----------------------------------------------------------------------------
# Audiobook scanning
# ----------------------------------------------------------------------------

DISC_DIR = re.compile(r"^d?\d{1,2}$|(?<=[a-z])(?:part|disc|cd)\d{1,2}$|(?:^|[\s._(\[])(?:cd|disc|disk|part|pt|side|tape)\s*[-_ ]?\s*\d+[ab]?\s*[\])]?\s*$|^(?:cd|disc|disk|side|tape)\s*[-_ ]?\s*\d+\b|"
                      r"\(\s*\d{1,3}\s*of\s*\d{1,3}\s*\)\s*$", re.I)
RUNTIME_RE = re.compile(r"(\d{1,3})[;:](\d{2})[;:](\d{2})")
CONTAINER_WORDS = re.compile(r"\b(audiobooks?|audio\s*books?|collections?|packs?|complete|bundle|mega|library|downloads?|audio|radio)\b", re.I)
COLLECTION_WORDS = re.compile(r"\b(audi?o+\s*-?\s*b?o+ks?|e-?books?|collections?|pa[cx]ks?|complete|series|audio|radio|"
                              r"updated?|\d{4}|box\s*set|set|ultimate|graphic|dramas?|top\s*\d*|nyt|best\s+of|"
                              r"january|february|july|september|october|november|december|jan|feb|sept|oct|nov|dec)\b", re.I)


def looks_multipart(names):
    stems = [os.path.splitext(n)[0] for n in names]
    if len(stems) < 2:
        return False
    if sum(bool(re.search(r"(?:part|pt|disc|cd|chapter|track)\s*\d+", s, re.I)) for s in stems) >= len(stems) * 0.6:
        return True
    pref = os.path.commonprefix([s.lower() for s in stems])
    return len(pref) >= 6 and all(re.search(r"\d+\s*$", s) for s in stems)


SERIES_PART = re.compile(r"^(.+?),?\s+(?:book|bk\.?|vol\.?|volume|#)\s*(\d{1,3}(?:\.\d+)?)$", re.I)


def untight(s):
    """'Larry Niven-Moties-#1-The Mote in God's Eye' -> 'Larry Niven - Moties #1 - The Mote in God's Eye';
    'Larry Niven-KSU#4-Collection-Neutron Star' -> 'Larry Niven - KSU #4 - Neutron Star'."""
    if not s or " - " in s:
        return s
    m = re.match(r"^([A-Z][\w.'\u2019]*(?:\s+[\w.'\u2019]+){1,3})-(?=[A-Z#\d])(.+)$", s)
    if not m or not looks_like_person(m.group(1)):
        return s
    rest = re.sub(r"\s*-?\s*#\s*(\d{1,3}(?:\.\d+)?)\s*-\s*", r" #\1 - ", m.group(2))
    rest = re.sub(r"(^|\s-\s)(?:collection|anthology|omnibus)-(?=\S)", r"\1", rest, flags=re.I)
    return m.group(1) + " - " + ws(rest)


BITRATE_JUNK = re.compile(r"\s*@?\s*\b\d{2,3}\s*kbps(?:\s*-\s*\d{2,3}\s*kbps)?\b|\s*\(\s*\d{2,3}\s*kbps\s*\)|\s*\(mp3-\d{2,3}\)", re.I)


def clean_dir_name(n):
    """'Deathlands 129-150 @ 256kbps-320kbps' -> 'Deathlands'; 'Tana.French.-.Dublin.Murder.Squad.5' -> spaces."""
    n = BITRATE_JUNK.sub("", n or "")
    n = re.sub(r"^\s*(?:GA|Graphic\s*Audio)\s*-\s*|\s*[\[(]\s*(?:GA|Graphic\s*Audio(?:\s*LLC\.?)?|GraphicAudio)\s*[\])]|"
               r"\s*-\s*Books?\s+\d+\s*-\s*\d+\b|\s+[vV]\d$|\s+-\s+Complete$", "", n)
    if n.count(".") >= 3 and " " not in n.strip():
        n = re.sub(r"(?<![A-Z])\.(?![A-Z]\.)", " ", n).replace(" - ", " - ")
        n = re.sub(r"\s*\.\s*-\s*\.\s*", " - ", n)
    return ws(n)


def strip_range(n):
    return ws(re.sub(r"\s+\d{1,4}\s*-\s*\d{1,4}\s*$", "", n or ""))


def parse_audio_name(name, series_ctx="", numbered_ctx=False, year_ctx=False):
    """Parse a book folder/file name. series_ctx = parent folder name (e.g. 'Matt Standing Series');
    numbered_ctx = sibling folders are numbered ('02 Soft Target', '10 true colours');
    year_ctx = siblings start with a year or 4-digit code ('1974 After the Last Race', '0801 Spy Killer')."""
    out = {"title": "", "authors": [], "series": None, "index": None, "narrator": "", "runtime": None, "year": ""}
    name = clean_dir_name(name)
    series_ctx = strip_range(clean_dir_name(series_ctx)) if series_ctx else series_ctx
    ctx_series = ""
    if series_ctx and " - " in name:                     # "The High Republic - Tempest Runner" in folder "The High Republic"
        ck = group_key(the_fix(ws(re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", COLLECTION_WORDS.sub(" ", series_ctx)))))
        bits = name.split(" - ")
        hit = [i for i, b in enumerate(bits) if group_key(the_fix(ws(b))) == ck and not looks_like_person(ws(b))]
        rest_bits = [ws(b) for i, b in enumerate(bits) if not hit or i != hit[0]]
        if hit and len(ck) >= 6 and len(bits) >= 2 and any(re.search(r"[A-Za-z]{3}", b) for b in rest_bits) \
                and not any(re.search(r"\d", b) for b in rest_bits) and not (len(rest_bits) == 1 and looks_like_person(rest_bits[0])):
            ctx_series = ws(bits[hit[0]])
            name = " - ".join(b for i, b in enumerate(bits) if i != hit[0])
    m = RUNTIME_RE.search(name) or BITRATE_RUNTIME.search(name)
    if m:
        out["runtime"] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
    nm = re.search(r"\(([^()]+)\)\s+(?:\d{1,3}k\s+)?\d{1,3}[.;:]\d{2}[.;:]\d{2}", name)    # '(Avers) 64k 17.55.32'
    if nm and not re.search(r"[\d#]|\bbook\b", nm.group(1), re.I):
        if not re.fullmatch(r"na|v|various", nm.group(1).strip(), re.I):
            out["narrator"] = ws(nm.group(1))
        name = name[:nm.start()] + " " + name[nm.end():]
    name = BITRATE_RUNTIME.sub(" ", name)
    nar = re.search(r"\{([^}]+)\}", name)
    if nar and re.search(r"\d", nar.group(1)):
        nar = None
    if nar:
        out["narrator"] = ws(nar.group(1))
    s = re.sub(r"\s+[\u2013\u2014]\s+", " - ", name)                     # en/em dash separators
    if s.count("_") == 1:
        s = re.sub(r"(?<=[a-z.])_(?=[A-Z])", ", ", s)                        # "David Bach_John David Mann"
    s = re.sub(r"\s+(?:full\s+)?audio\s*book\s+(?=by\s+[A-Z])", " ", s, flags=re.I)  # "Quidditch ... audiobook by J.K. Rowling"
    s = re.sub(r"^(\d{1,2})(?=[A-Z][a-z])", r"\1 ", s)                          # "10Quidditch Through the Ages"
    s = re.sub(r"^(\d{1,3})\.(?=[A-Za-z])", r"\1. ", s)                         # "4.Dexter by design"
    s = fix_underscores(s)
    w = re.search(r"\s*\(\s*(?:unabridged\s*)?(?:&|and|,)?\s*(?:read|narrated|performed)\s+by\s+([^)]+)\)", s, re.I)
    if w:                                                                    # '(Unabridged & read by J. Charles)'
        out["narrator"] = out["narrator"] or ws(w.group(1))
        s = s[:w.start()] + " " + s[w.end():]
    w = re.search(r"\s*\(\s*(?:un)?abridged\s*[-,&]\s*([A-Z][^()]+?)\s*\)", s, re.I) or \
        re.search(r"\s*\(\s*(?:un)?abridged\s*\)\s+([A-Z][\w.'\-]+(?:\s+[A-Z][\w.'\-]+){1,3})\s*$", s, re.I)
    if w and looks_like_person(w.group(1)):
        out["narrator"] = out["narrator"] or ws(w.group(1))
        s = s[:w.start()] + " " + s[w.end():]
    w = re.search(r"\s*\(([^()]*?)\s*-\s*(?:read|narrated|performed)\s+by\s+([^)]+)\)", s, re.I)
    if w:                                                                    # '(DT6 - read by ...)', '(with Peter Straub - read by ...)'
        out["narrator"] = out["narrator"] or ws(w.group(2))
        inner = ws(w.group(1))
        cw = re.match(r"(?:.*\s)?with\s+([A-Z][\w.' ]+)$", inner)
        if cw and looks_like_person(cw.group(1)):
            out["coauthors"] = split_authors(cw.group(1))
        cm = re.fullmatch(r"([A-Z]{1,3})(\d{1,2})", inner)
        if cm:
            out["index"], out["code"] = to_float(cm.group(2)), cm.group(1)
        s = s[:w.start()] + " " + s[w.end():]
    s = re.sub(r"\s*\(\s*parts?\s*\d+\s*\)", " ", s, flags=re.I)              # "(Parts 02)": how many parts, not a book number
    m = re.match(r"^\s*(?:book|bk)\s*(\d*\.\d+|\d+)\s*-\s+(?=\S)", s, re.I)
    if m:                                                # "Book .5 - Goblin Tales"
        out["index"], s = to_float(("0" + m.group(1)) if m.group(1).startswith(".") else m.group(1)), s[m.end():]
    s = re.sub(r"(^|\s-\s)#(\d{1,3}(?:\.\d+)?)\s+(?=[A-Z])", lambda mm: (out.__setitem__("index", to_float(mm.group(2))) or mm.group(1)), s, count=1)
    m = re.match(r"^(.+?)\s+Novell?a\s*\[([^\]]+)\]\s*$", s)
    if m:                                                # "Galactic Football League Novella [The Detective]"
        out["series"], s = ws(m.group(1)), m.group(2)
    s = re.sub(r"\s+(?:Book\s*)?(?:\(\s*(?:Part\s*)?)?\d\s*of\s*\d\)?\s*$", "", s, flags=re.I)               # "The Gangster 2 of 2", "Choice Of The Cat Book (1 of 2)": a part
    w = re.search(r"\s*-?\s*\bAn?\s+(?:Special\s+)?([A-Z][\w']+(?:\s+[A-Z][\w']+){0,3})\s+(?:Novel|Thriller|Mystery|Case\s+File|"
                  r"Adventure|Novella)(?:\s*,?\s*\(?\s*(?:Book|#)\s*(\d+(?:\.\d+)?)\s*\)?)?(?=\s*(?:\(|$))", s)
    if w and not re.fullmatch(r"(?:Junior|Young\s+Adult|Middle\s+Grade|Graphic|Short|Full\s+Cast|New|Complete|True|"
                               r"Star\s+Wars|Novel|Original|Audible\s+Original)", w.group(1), re.I):
                                                         # "The Silent Corner - A Jane Hawk Novel", "A Jane Hawk Case File"
        out["series"] = ws(w.group(1))
        if w.group(2):
            out["index"] = to_float(w.group(2))
        s = s[:w.start()] + " " + s[w.end():]
    m = re.match(r"^\s*((?:18|19|20)\d{2})\s+\((\d{1,2}(?:\.\d)?)\)\s+(?=\S)", s) or re.match(r"^\s*()\((\d{1,2}(?:\.\d)?)\)\s+(?=[A-Z])", s)
    if m:                                                # "2017 (1) The Silent Corner"
        out["year"] = m.group(1) or out["year"]
        out["index"] = to_float(m.group(2))
        s = s[m.end():]
    s = re.sub(r"\s*\[\d{1,2}(?:-\d{1,2})?\]\s*$", "", s) if re.search(r"\S\s*\[\d{1,3}(?:-\d{1,2})?\]\s*\S.*\[\d{1,2}(?:-\d{1,2})?\]\s*$", s) else s
    m = re.match(r"^(.*?[A-Za-z].*?)\s*\[(\d{1,3}(?:\.\d+)?)(?:-\d{1,2})?\]\s*(?:-\s*)?(?=[A-Za-z])(.+)$", s)
    if m and not re.search(r"\d", m.group(1)):          # "Shadow Saga [01] Shadow's Son", "Galactic Football League [01-02] The Rookie"
        out["series"], out["index"] = the_fix(ws(m.group(1)).strip(" -")), to_float(m.group(2))
        s = m.group(3)
    m = re.match(r"^([A-Za-z][^\d]*?)\s+(\d{1,2}(?:\.\d+)?)\s*-\s*\d{1,2}(?:\.\d+)?\s+-\s+(?=[A-Za-z])(.+)$", s)
    if m:                                                # "Throne of Glass 0.1 - 0.5 - The Assassin's Blade"
        out["series"], out["index"], s = ws(m.group(1)), to_float(m.group(2)), m.group(3)
    s = untight(scrub_name(s))
    if " - " not in s and len(re.findall(r"(?<!\b[A-Z])(?<=\w)\.\s+(?=[A-Z#\d])", s)) >= 2:
        s = re.sub(r"(?<!\b[A-Z])(?<=\w)\.\s+(?=[A-Z#\d])", " - ", s)    # dots used as separators
    s = re.sub(r"(?:\s+-)?\s+(?:audio\s*book\s+)?(?:full|complete)(?:\s+audio\s*book)?\.?$", "", s, flags=re.I) if re.search(r"audio\s*book", s, re.I) else s
    ha = re.search(r"\s+#\s+([A-Z][^#]+?)\s*$", s)
    if ha and looks_like_person(ha.group(1).replace(" and ", " & ")):   # "Star Wars - Into the Dark # Claudia Gray"
        out["bracket_author"] = ha.group(1).replace(" and ", " & ")
        s = s[:ha.start()]
    bk = re.match(r"^[(\[]\s*(?:bk|book|vol)\.?\s*(\d{1,3})\s*[)\]]\s*", s, re.I)
    if bk:                                                                  # "(bk1) Abarat"
        out["index"], s = to_float(bk.group(1)), s[bk.end():]
    tm = re.match(r"^([A-Z][\w.'\u2019]+(?:\s+[A-Z][\w.'\u2019]+){1,2})\s+(?:trilogy|series|saga|quartet|quintet)\s+(.+)$", s, re.I)
    if tm and " - " not in s[:tm.start(2)] and looks_like_person(tm.group(1)):
        rest = re.sub(r"^the\s+", "", tm.group(2), flags=re.I)  # "Nora Roberts Trilogy Chesapeake 1-Sea Swept"
        if len(re.findall(r"\s\d\s+[A-Z]", " " + rest)) >= 2:
            rest = re.split(r"\s+1\s+(?=[A-Z])", rest, 1)[0]   # "Going Home 1 Unfinished business 2 Island..." (omnibus)
        else:
            om = re.match(r"^(.+?)\s*-?\s*(\d{1,2})\s*-?\s*(?=[A-Z'\"])(.+)$", rest)
            if om:
                ser = ws(re.sub(r"^.*\bseries\s*-\s*", "", om.group(1), flags=re.I))
                ser = ws(re.sub(r"\s+(?:saga|series|trilogy)$", "", ser, flags=re.I)).strip(" -")
                ser = re.sub(r"\bO'([a-z])", lambda x: "O'" + x.group(1).upper(), ser)
                rest = f"{ser} #{om.group(2)} - {om.group(3)}"
        s = tm.group(1) + " - " + rest
    for bm in list(re.finditer(r"\[([^\]]*)\]", s)):
        inner = ws(bm.group(1))
        y = re.fullmatch(r"((?:18|19|20)\d{2})", inner) or re.search(r"(?:^|\s-\s)((?:18|19|20)\d{2})$", inner)
        ba = re.fullmatch(r"([A-Z][\w.' ]+?)[.\s,]+((?:18|19|20)\d{2})", inner)
        if ba and looks_like_person(ba.group(1)):          # "[Mark Greaney.2010]"
            out["bracket_author"], out["year"] = ws(ba.group(1)), out["year"] or ba.group(2)
            continue
        sm = re.fullmatch(r"([A-Za-z][\w'\u2019 .&]*?)\s*#?\s*(\d{1,3}(?:\.\d+)?)", inner)
        if sm and re.search(r"[a-z]", sm.group(1)) and not re.search(r"\d", sm.group(1)) and \
                not re.search(r"\b(?:k|kbps|mb|gb|cd|disc|part|pt|chapters?)$", sm.group(1), re.I) and out["series"] is None:
            out["series"], out["index"] = the_fix(ws(sm.group(1))), to_float(sm.group(2))   # "[Prey 16]", "[Bourne 01]"
        elif y:
            out["year"] = out["year"] or y.group(1)                                          # "[1971]", "[written as ... - 1972]"
    s = re.sub(r"\[[^\]]*\]?", " ", s)
    s = TECH_JUNK.sub(" ", s).replace("]", " ").replace("}", " ")
    s = re.sub(r"\{[^}]*\}", " ", s)
    s = HASHTAG.sub(" ", s)
    s = AUDIOBOOK_JUNK.sub(" ", s)
    s = re.sub(r"\b(FIXED|unabridged|abridged|MP3\d*|M4B|retail)\b", " ", s, flags=re.I)
    s = re.sub(r"\(\s*\)", " ", s)
    w = re.search(r"\s+-\s+(?:with|starring|featuring|feat\.?|read by|narrated by)\s+(.+)$", s, re.I) or \
        re.search(r"\s+(?:[Rr]ead|[Nn]arrated|[Pp]erformed)\s+by\s+([A-Z][\w.' -]+)$", s) or \
        re.search(r"\s*\((?:read by|narrated by|starring)\s+([^)]+)\)", s, re.I)
    if w:
        out["narrator"] = out["narrator"] or ws(w.group(1))
        s = s[:w.start()] + " " + s[w.end():]
        out["performer_only"] = True
    y = re.search(r"\(((?:19|20)\d{2})\)", s)
    if y:
        out["year"] = y.group(1)
        s = s[:y.start()] + " " + s[y.end():]
    s = ws(s).strip(" ,;")
    y = re.match(r"^\s*((?:18|19|20)\d{2})[a-z]?\^?\s*-\s*(?=\S)", s)    # "2016^ - ", "1994 - Diamond Mask", "1999a - "
    if y and " - " not in s[y.end():] and looks_like_person(s[y.end():]) and out["year"] and out["year"] != y.group(1):
        y = None                                                             # "1984 - George Orwell": 1984 is the title
    if y:
        out["year"], s = out["year"] or y.group(1), s[y.end():]
    elif year_ctx:
        y = re.match(r"^\s*(\d{3,4})\s*[-.]?\s+(?=\S)", s)                  # "1974 After the Last Race", "0801 Spy Killer"
        if y and re.search(r"[A-Za-z]", s[y.end():]):
            if re.fullmatch(r"(?:18|19|20)\d{2}", y.group(1)):
                out["year"] = out["year"] or y.group(1)
            s = s[y.end():]
    y = re.search(r"(?:,|(?<=[a-z]))\s+((?:18|19|20)\d{2})\s*$", s) if not re.fullmatch(r"\D*\b\d{4}", s) else None
    y = y or re.search(r",\s*((?:18|19|20)\d{2})\s*$", s)                   # "The Innocence of Father Brown, 1911"
    if not y and s.count(" - ") >= 2:
        y = re.search(r"\s+-\s+((?:18|19|20)\d{2})\s*$", s)                 # "2 - Dune - Frank Herbert - 1965"
    if y:
        out["year"], s = out["year"] or y.group(1), s[:y.start()]
    m = re.match(r"^#\s*(\d{1,3}(?:\.\d+)?)\s+(?:((?:19|20)\d{2})\s*(?:-\s+)?)?(?=\S)", s)   # "#3 2015 Dark Forest"
    if m:
        out["index"] = to_float(m.group(1))
        out["year"] = out["year"] or (m.group(2) or "")
        out["seq_prefix"] = True
        s = s[m.end():]
    m = re.match(r"^([A-Z]{1,3})(\d{1,3}(?:\.\d+)?)(?:-\d{1,3})?\s*(?:[-.:]\s*|\s+)(?=[A-Z0-9'\"])", s) or \
        re.match(r"^((?=[A-Za-z]*[A-Z][a-z]*[A-Z])[A-Z][A-Za-z]{1,3})\s+(\d{1,3}(?:\.\d+)?)\s*-\s+(?=\S)", s)   # "SoT 01 - "
    if m:                                                                    # "LR06 - ", "B00 Before the Dark", "MO02 - "
        out["index"], out["code"], out["seq_prefix"] = to_float(m.group(2)), m.group(1), True
        s = s[m.end():]
    s = ws(s)
    ser = idx = None
    m = re.match(r"^([^-]+?),?\s+(?:book|bk\.?|#|vol\.?|volume|no\.?)\s*(\d{1,3}(?:\.\d+)?)\s*-\s+(.+)$", s, re.I)
    if m and not looks_like_person(m.group(1)) and not re.search(r"\d", m.group(1)):
        ser, idx, s = the_fix(ws(m.group(1))), to_float(m.group(2)), m.group(3)   # "Necroscope Book 9 - The Lost Years, Volume 1"
        sub = re.match(r"^(?:the\s+)?[^-]+?\s(?:trilogy|saga|series|cycle|quartet|duology|codex|sequence|chronicles)\s+-\s+(.+)$", s, re.I)
        if sub:
            s = sub.group(1)                                 # "... Book 01 - The Dark Elf Trilogy - Homeland"
    if ser is None:
        s, ser, idx = strip_series_suffix(s)
    if ser is None:
        ser, idx, s = parse_series(s)
    if ser is None and " - " in s:
        bits = [b.strip() for b in s.split(" - ")]
        lab = [b for b in bits[1:] if re.search(r"\s(?:series|saga|trilogy|mysteries)\s*$", b, re.I) and len(b.split()) <= 5]
        rest_bits = [b for b in bits if not lab or b != lab[0]]
        if lab and series_ctx and re.match(r"(?:book|bk|vol)\.?\s*\d", bits[0], re.I):
            s = " - ".join(b for b in bits if b != lab[0])   # sub-series inside a series folder: the folder's series wins
        elif lab and (len(rest_bits) >= 2 or not looks_like_person(rest_bits[0] if rest_bits else "")):
            ser = ws(re.sub(r"\s(?:series|saga|trilogy|mysteries)\s*$", "", lab[0], flags=re.I))
            s = " - ".join(b for b in bits if b != lab[0])
    if ser is None and " - " not in s:
        m = re.match(r"^(.+?),\s*(?:book|vol\.?|volume)\s*(\d{1,3})$", s, re.I)
        if m and len(m.group(1).split()) >= 2:
            ser, idx = ws(m.group(1)), to_float(m.group(2))
    if ser or out["series"] is None:
        out["series"], out["index"] = ser, (idx if idx is not None else out["index"])
    # "Matt Standing 03 Still Standing" inside a "Matt Standing Series" folder
    if series_ctx and out["series"] is None:
        ctx = ws(re.sub(r"\b(series|saga|novels?|books?|collection|audiobooks?)\b", "", series_ctx, flags=re.I)).strip(" -")
        if len(ctx) >= 3:
            m = re.match(r"^(?:.*?\s-\s)?" + re.escape(ctx) + r"\s*(?:book|#|vol\.?)?\s*(\d{1,3}(?:\.\d+)?)\s*[-.:]?\s+(.+)$", s, re.I)
            if m:
                out["series"], out["index"], s = ctx, to_float(m.group(1)), m.group(2)
    # Audiobookshelf-style sequence prefix: "Book 1 - Title", "Vol. 2 - Title", "3 - Title", "04. Title"
    m = re.match(r"^(?:book|bk\.?|vol\.?|volume)\s*(\d{1,3}(?:\.\d+)?)\s*[-.:]?\s+(.+)$", s, re.I) or \
        re.match(r"^(\d{1,3}(?:\.\d+)?)\s*(?:-|\.)\s+(.+)$", s) or \
        (re.match(r"^(\d{1,2})\s+([A-Za-z].+)$", s) if numbered_ctx else None)      # "02 Soft Target"
    if m:
        out["index"] = out["index"] if out["index"] is not None else to_float(m.group(1))
        out["seq_prefix"] = True
        s = m.group(2)
    y = re.match(r"^((?:18|19|20)\d{2})\s+-\s+(.+)$", s)              # Audiobookshelf "Vol 1 - 1994 - Title"
    if y and " - " not in y.group(2) and looks_like_person(y.group(2)) and out["year"] and out["year"] != y.group(1):
        y = None                                                         # "5 - 1984 - George Orwell - 1949"
    if y:
        out["year"], s = out["year"] or y.group(1), y.group(2)
    if " - " not in s:
        m = re.match(r"^([A-Z][\w.'\u2019]*(?:\s+[\w.'\u2019]+){1,3})-(?=[A-Z])(.+)$", s)
        if m and looks_like_person(m.group(1)) and len(m.group(2).split()) >= 1:
            s = m.group(1) + " - " + m.group(2)
    parts = [p.strip() for p in re.split(r"\s+-\s+", s) if p.strip()]
    for i, part in enumerate(parts):
        if i and re.fullmatch(r"(?:translator|translated|trans\.?|editor|ed\.?|eds\.?|introduction|foreword|narrator|reader)", part, re.I):
            prev = split_authors(parts[i - 1])
            parts[i - 1] = ", ".join(prev[:-1]) if len(prev) > 1 else parts[i - 1]
            parts = parts[:i] + parts[i + 1:]
            break
    if len(parts) >= 2 and out["series"] is None:
        for i, part in enumerate(parts):
            sm = SERIES_PART.match(part)
            if sm and i < len(parts) - 1:
                out["series"], out["index"] = ws(sm.group(1)), out["index"] if out["index"] is not None else to_float(sm.group(2))
                parts = parts[:i] + parts[i + 1:]
                break
    if len(parts) >= 4 and out["series"] is None and looks_like_person(parts[0]) and \
            re.fullmatch(r"(?:book|bk\.?|vol\.?|volume|#)\s*\d{1,3}(?:\.\d+)?", parts[2], re.I) and not re.search(r"\d", parts[1]):
        out["series"] = the_fix(ws(re.sub(r"\s*(?:series|saga)$", "", parts[1], flags=re.I)))   # "OSC - Alvin Maker - Book 6 - The Crystal City"
        out["index"] = out["index"] if out["index"] is not None else to_float(re.sub(r"[^\d.]", "", parts[2]))
        parts = [parts[0]] + parts[3:]
    if len(parts) == 2 and out["series"] is None:
        sm = re.match(r"^(.+?)\s+#?(\d{1,3}(?:\.\d+)?)$", parts[0])
        if sm and not looks_like_person(sm.group(1)) and not re.search(r"\d", sm.group(1)) and \
                re.search(r"\b(?:saga|series|files|chronicles|trilogy|cycle|sequence|quartet|novels?|books?|adventures?|mysteries)$",
                          sm.group(1), re.I):            # "Twilight Saga 02 - New Moon", "Dresden Files 02 - Fool Moon"
            out["series"], out["index"] = the_fix(ws(sm.group(1))), out["index"] if out["index"] is not None else to_float(sm.group(2))
            parts = [parts[1]]
        elif sm and re.fullmatch(r"(?:episode|ep\.?|part|book|volume|vol\.?)", sm.group(1), re.I):
            out["index"], parts = to_float(sm.group(2)), [parts[1]]      # "Episode 4 - A New Hope"
        elif sm and not looks_like_person(sm.group(1)) and (not looks_like_person(parts[1]) or out.get("bracket_author")) and \
                not re.search(r"\d", sm.group(1)) and to_float(sm.group(2)) < 100 and (len(sm.group(1).split()) >= 2 or (
                    series_ctx and re.search(r"\b" + re.escape(sm.group(1)) + r"\b", series_ctx, re.I))):
            out["series"], out["index"] = the_fix(ws(sm.group(1))), out["index"] if out["index"] is not None else to_float(sm.group(2))
            parts = [parts[1]]                               # "The Dark Tower 4.5 - The Wind Through the Keyhole"
    if len(parts) == 3 and out["series"] is None:            # "Ryanverse 04 - Tom Clancy - The Hunt for Red October"
        sm = re.match(r"^(.+?)\s+#?(\d{1,3}(?:\.\d+)?)$", parts[0])
        if sm and looks_like_person(parts[1]) and not looks_like_person(sm.group(1)) and not re.search(r"\d", sm.group(1)):
            out["series"], out["index"] = the_fix(ws(sm.group(1))), out["index"] if out["index"] is not None else to_float(sm.group(2))
            parts = [parts[1], parts[2]]
    out["full"] = " - ".join(parts)
    out["parts"] = parts
    cm = re.match(r"^(.+?)\s+([A-Z]{1,3})(\d{1,3}(?:\.\d+)?)$", parts[0]) if len(parts) >= 2 else None
    if cm and looks_like_person(cm.group(1)):                               # "Jeffery Deaver LR01 - The Bone Collector"
        out["authors"], out["code"], out["title"] = split_authors(cm.group(1)), cm.group(2), " - ".join(parts[1:])
        out["index"] = out["index"] if out["index"] is not None else to_float(cm.group(3))
        out["seq_prefix"] = True
    elif len(parts) >= 3 and re.match(r"^(?:book\s*|[A-Z]{1,3})?\d+(?:\.\d+)?$", parts[1], re.I):
        out["authors"], out["index"], out["title"] = split_authors(parts[0]), out["index"] or to_float(re.sub(r"[^\d.]", "", parts[1])), " - ".join(parts[2:])
    elif len(parts) >= 3 and re.match(r"^(.+?)\s+(?:book\s*|#\s*)?(\d{1,3}(?:\.\d+)?)$", parts[1], re.I) and \
            (looks_like_person(parts[0]) or re.fullmatch(r"[A-Z][\w'\u2019]{3,}", parts[0])):     # also "DragonLance - Preludes 1 - ..."
        m = re.match(r"^(.+?)\s+(?:book\s*|#\s*)?(\d{1,3}(?:\.\d+)?)$", parts[1], re.I)   # "Stephen Leather - Jack Nightingale 01 - Nightfall"
        out["authors"], out["series"], out["index"], out["title"] = split_authors(parts[0]), ws(m.group(1)), to_float(m.group(2)), " - ".join(parts[2:])
    elif len(parts) >= 2 and re.match(r"^(.+?)\s+(\d{1,3}(?:\.\d+)?)$", parts[0]) and \
            looks_like_person(re.match(r"^(.+?)\s+(\d{1,3}(?:\.\d+)?)$", parts[0]).group(1)):
        m = re.match(r"^(.+?)\s+(\d{1,3}(?:\.\d+)?)$", parts[0])         # "J. D. Robb 61 - Framed in Death"
        out["authors"], out["index"], out["title"] = split_authors(m.group(1)), out["index"] or to_float(m.group(2)), " - ".join(parts[1:])
    elif len(parts) >= 2 and any(re.search(r"\s+[Bb][Yy]\s+([A-Z][^()]+)$", p_) and looks_like_person(re.search(r"\s+[Bb][Yy]\s+([A-Z][^()]+)$", p_).group(1)) for p_ in parts):
        for i, p_ in enumerate(parts):
            m = re.search(r"\s+[Bb][Yy]\s+([A-Z][^()]+)$", p_)
            if m and looks_like_person(m.group(1)):
                out["authors"] = split_authors(m.group(1))
                parts = parts[:i] + [p_[:m.start()]] + parts[i + 1:]
                break
        out["title"] = " - ".join(x for x in parts if x.strip())
    elif len(parts) >= 2:
        left, right = parts[0], parts[-1]
        out["ambiguous"] = not looks_like_person(left) and not looks_like_person(right)
        if looks_like_person(right) and not looks_like_person(left):
            out["authors"], out["title"] = split_authors(right), " - ".join(parts[:-1])     # "Title - Author"
        else:
            out["authors"], out["title"] = split_authors(left), " - ".join(parts[1:])
    elif parts:
        m = re.match(r"^(.+?)\s+[Bb][Yy]\s+([A-Z][^()]+)$", parts[0])                # "Killing Reagan By Bill O'Reilly"
        if m and not looks_like_person(m.group(2)) and looks_like_person(m.group(2).title()) and len(m.group(2).split()) <= 3:
            m = re.match(r"^(.+?)\s+[Bb][Yy]\s+(.+)$", parts[0][:m.start(2)] + m.group(2).title())   # "by Nicholas sparks"
        if m and looks_like_person(m.group(2)):
            out["title"], out["authors"] = m.group(1), split_authors(m.group(2))
            out["by_author"] = True
        else:
            out["title"] = parts[0]
    if not out["authors"] and out["title"]:
        m = re.search(r"\s*\(([^()]+)\)\s*$", out["title"])
        if m and looks_like_person(m.group(1)) and len(out["title"][:m.start()].strip()) >= 2:
            out["authors"], out["title"] = split_authors(m.group(1)), out["title"][:m.start()].strip()
            out["paren_author"] = True
    if not out["authors"] and out["title"] and series_ctx and " - " not in out["title"]:
        w = out["title"].split()
        for n in (3, 2):                                 # "Sue Grafton B is for Burglar" in "Sue Grafton Audiobooks..."
            if len(w) > n and looks_like_person(" ".join(w[:n])) and w[n][:1].isupper() and \
                    re.match(re.escape(" ".join(w[:n])) + r"(?:['\u2019]s)?\s*(?:$|[-(\[\d]|(?:audio\s*books?|e-?books?|books|"
                             r"collection|complete|novels|series|works|library)\b)", ws(fix_underscores(series_ctx)), re.I):
                out["authors"], out["title"] = split_authors(" ".join(w[:n])), " ".join(w[n:])
                break
    if out["series"] is None and out["title"]:
        im = re.match(r"^([A-Z][\w'\u2019]*(?:\s+[\w'\u2019]+){0,3}?)\s+(\d{1,3})\s+(?=[A-Z])(.+)$", out["title"])
        if im and (not looks_like_person(im.group(1)) or im.group(2).startswith("0")) and \
                author_key(normalize_author(im.group(1))) not in {author_key(a) for a in out["authors"]} and (im.group(2).startswith("0") or (series_ctx and len(im.group(1)) >= 4 and
                                                          im.group(1).lower() in ws(fix_underscores(series_ctx)).lower())):
                                                         # "In Death 01 Naked in Death", "In Death 10 Loyalty in Death"
            out["series"], out["index"], out["title"] = im.group(1), to_float(im.group(2)), im.group(3)
    if out["title"] and not out["year"]:
        ym = re.search(r"\s+((?:19|20)\d{2})$", out["title"])
        if ym and out["series"] and len(out["title"][:ym.start()].split()) >= 2:
            out["year"], out["title"] = ym.group(1), out["title"][:ym.start()]   # "Naked in Death 1995"
    sn = re.match(r"^(.*\D)\s+#?(\d{1,3}(?:\.\d+)?)$", out["series"] or "")
    if sn and out["index"] is None and not re.search(r"\d", sn.group(1)):
        out["series"], out["index"] = ws(sn.group(1)), to_float(sn.group(2))   # "The Dark Tower 4.5"
    if out["series"] and re.fullmatch(r"(?:audio\s*books?|books?|parts?|vol(?:ume)?s?|cds?|discs?|episodes?)", out["series"], re.I):
        out["series"] = None                             # "Orson Scott Card - Audiobook 1 - The Memory of Earth"
    if out["series"] and out["title"]:
        vm = re.match(r"^(?:vol(?:ume)?\.?|book|bk\.?)\s*(\d{1,2})\s*-\s*(.+)$", out["title"], re.I)
        if vm:                                           # "DragonLance - Preludes 2 - Vol. 3 - Tanis" -> Preludes #2.3
            v = int(vm.group(1))
            out["index"] = float(v) if out["index"] is None else (out["index"] + v / 10 if v < 10 and float(out["index"]).is_integer() else out["index"])
            out["title"] = vm.group(2)
    if out.get("bracket_author") and (not out["authors"] or not looks_like_person(out["authors"][0])):
        if len(out.get("parts") or []) == 2 and out["series"] is None:
            out["series"], out["title"] = the_fix(out["parts"][0]), out["parts"][1]   # "The High Republic - Into the Dark"
        out["authors"] = split_authors(out["bracket_author"])
    if out["authors"] and out["title"]:
        out["title"] = strip_author_from_title(out["title"], out["authors"])
        m = re.match(r"^(0\d{1,2}(?:\.\d+)?|\d{1,3}\.\d+(?=\s)|\d{1,3}(?=\s*[-.]\s))\s*[-.]?\s+([A-Za-z].*)$", out["title"]) or \
            (re.match(r"^(\d{1,3}(?:\.\d+)?)\s+([A-Za-z].*)$", out["title"]) if numbered_ctx else None)   # "J.D. Robb - 01 Naked in Death"
        if m and out["index"] is None and not re.match(r"^\d+\s+(?:ways|rules|days|things|steps|habits|secrets|tips|years|hours|minutes)\b", out["title"], re.I):
            out["index"], out["title"] = to_float(m.group(1)), m.group(2)
            out["seq_prefix"] = True
    pp = out.get("parts") or []
    if out["authors"] and not out.get("series") and len(pp) == 3 and \
            re.fullmatch(r"(?:book|bk\.?|vol\.?|volume|part|no\.?|#)\s*\d{1,3}(?:\.\d+)?", pp[1], re.I) and \
            not looks_like_person(out["authors"][0]) and group_key(pp[0]) == group_key(out["authors"][0]):
        out["series"], out["authors"] = out["authors"][0], []     # "Alphabet Squadron - Book 3 - Victory's Price"
    if ctx_series and not out.get("series"):
        out["series"] = ctx_series
    m = re.match(r"^((?:18|19|20)\d{2})\s+(?=[A-Z(])(.{3,})$", out.get("title") or "")
    if m and year_ctx:                                    # "2017 The Bone Farm" among "2017 The Silent Corner"...
        out["year"], out["title"] = out.get("year") or m.group(1), m.group(2)
    sm = re.match(r"^(.+?)\s+(Series|Saga)$", series_ctx or "", re.I)
    if sm and not out.get("series") and out.get("title") and not GENERIC_DIR.fullmatch(sm.group(1)) and \
            not CATEGORY_NAME.search(sm.group(1)) and len(sm.group(1)) >= 3:
        out["series"] = ws(sm.group(1) if sm.group(2).lower() == "series" else series_ctx)   # "Odd Thomas Series/2005 Forever Odd"
        out["series_from_ctx"] = True
    if series_ctx and out.get("index") is None and not out.get("series"):
        fw = re.match(r"[A-Za-z]{3,}", series_ctx)
        m = fw and re.match(r"^(" + re.escape(fw.group(0)) + r")\s+(\d{1,3}(?:\.\d+)?)\s+(?=[A-Z])(.+)$", out.get("title") or "", re.I)
        if m:                                             # "Lux 01.5 Oblivion" in "LUX Seires (MP3)"
            out["series"], out["index"], out["title"] = m.group(1).title() if m.group(1).isupper() else m.group(1), to_float(m.group(2)), m.group(3)
    if out["authors"] and not out.get("series") and out.get("index") is not None and \
            re.match(r"^\s*" + re.escape(out["authors"][0]) + r"\s+#?0*" + re.escape(fmt_index(out["index"])) + r"\b", name):
        out["series"], out["authors"] = out["authors"][0], []        # "Vampire Earth 5 - Valentine's Exile"
    m = re.match(r"^(.+?)\s+#?(\d{1,3}(?:\.\d+)?)$", out.get("title") or "")
    if m and out["authors"] and len(out["authors"]) == 1 and not out.get("series") and out.get("index") is None and \
            not looks_like_person(m.group(1)) and not re.search(r"\d", m.group(1)) and \
            re.match(r"^\s*" + re.escape(out["title"]) + r"\s+-\s+", name) and \
            (re.match(r"^the\s", m.group(1), re.I) or series_ctx):
        out["series"], out["index"], out["title"], out["authors"] = m.group(1), to_float(m.group(2)), out["authors"][0], []
    m = re.match(r"^(\d{1,2})\s+(?=[A-Z])(.{3,})$", out.get("title") or "")
    if m and out.get("year") and out.get("index") is None and \
            re.match(r"^\s*(?:18|19|20)\d{2}\s+(?:0\d|\d)\s+[A-Z]", name):   # "1998 01 Fear Nothing" (not "2011 77 Shadowstreet")
        out["index"], out["title"] = to_float(m.group(1)), m.group(2)
    return out


# ---- loose files: work out which files belong to which book --------------------------------------

DUP_SUFFIX = re.compile(r"\s*\((\d)\)\s*$")
RANGE_PART = re.compile(r"\s+(\d{1,3})\s*-\s*(?:\d{1,3}|end)\s*$", re.I)
PART_PATTERNS = [
    re.compile(r"\s*[\[(]\s*(\d{1,3})\s*-\s*(\d{1,3})\s*[\])]\s*$"),                       # [06-13]
    re.compile(r"\s+(\d{1,3})\s*of\s*(\d{1,3})\s*$", re.I),                                   # 1 of 8
    re.compile(r"\s*[-_ ]*\b(?:part|pt|cd|disc|disk|track|chapter|ch|side|tape)\s*[-_ .]*(\d{1,3})[ab]?\s*$", re.I),  # Part01, CD 05
    RANGE_PART,                                                                                   # 001-004, 005-End
    re.compile(r"(?<=[a-z])(?:Part|Disc|CD)\s*(\d{1,3})\s*$"),                                    # UnabridgedPart1
    re.compile(r"\s*\((\d{1,3})\)\s*$"),                                                         # (5)
    re.compile(r"\s*[-_ ]\s*(\d{1,3})\s*$"),                                                      # - 01 / _ 2
]
MID_TRACK = re.compile(r"\s*-\s*(\d{1,3})\s*-\s*(?!.*-\s*\d{1,3}\s*-)(?=\S)(?!\d)[^\d].*$")
LEAD_DISC_TRACK = re.compile(r"^\s*[Dd]?(\d{1,2})(?:-|\s+-\s+(?=\d{2,3}\s+-\s))(\d{1,3})\b\s*(?:-\s+)?")        # 1-08, "1 - 001 - Intro"
LEAD_TRACK = re.compile(r"^\s*(\d{1,3}(?:\.\d)?)([A-Za-z]?)(?:\s*[-_.):]\s*|\s+)(?=\S)")       # 01 / 01. / 02.5 / 03A -                   # 01 / 01. / 02.5


FILE_JUNK = re.compile(r"\b(?:FIXED|unabridged|abridged|retail|mp3\d*|m4b|\d{2,3}kbps)\b", re.I)
CODE_JUNK = re.compile(r"\b(?=[A-Z0-9]*\d)(?=[A-Z0-9]*[A-Z])[A-Z0-9]{10,}\b")      # ASIN / hash codes: B076237D7Z


def split_part(stem):
    """'Colleen Hoover - Ugly Love 3 of 8' -> ('Colleen Hoover - Ugly Love', 3, 8, False)."""
    s = re.sub(r"(?<=[a-z.])_(?=[A-Z][a-z])", ", ", stem) if stem.count("_") == 1 else stem   # "David Bach_John David Mann"
    s = re.sub(r"_(?=mp3|\d)", " ", s)                                  # "Part1_mp332_..."
    s = fix_underscores(s)                                               # "It_s" -> "It's", "Gold_ The" -> "Gold: The"
    s = re.sub(r"(?<=[a-z])Unabridged(?=Part)", "", s)
    s = CODE_JUNK.sub(" ", FILE_JUNK.sub(" ", s))
    s = re.sub(r"\[\s*\]|\(\s*\)|\{\s*\}", " ", s)
    s = ws(re.sub(r"\s+[\u2013\u2014]\s+", " - ", s))
    dup = False
    m = DUP_SUFFIX.search(s)
    if m:
        rest = s[:m.start()]
        if any(p.search(rest) for p in PART_PATTERNS[:3]):        # "...1 of 5(1)" -> a duplicate download
            s, dup = rest, True
    s = re.sub(r"^\d{4,6}[\s_]+(?=\d{1,3}\b)", "", s)                  # "65511_001_IN": catalogue number first
    s = re.sub(r"^audio\s*books?\s*-\s*", "", s, flags=re.I)              # "Audio Books - Dan Brown - Digital Fortress 01"
    s = re.sub(r"\s*\[[^\]]*[A-Za-z][^\]]*\]\s*\d{1,3}\s*-\s*\d{1,3}\s*$|\s*\[[^\]\d]*[A-Za-z][^\]\d]*\]\s*$", "", s)   # "Part I [Tensor] 1-13"
    lead = None
    lead_weak = False
    m = re.fullmatch(r"(?:(?:part|pt|book|disc|cd)\.?\s*)?([IVX]{1,5})", s, re.I)   # "I.mp3", "Part  II.mp3"
    if m and m.group(1).lower() in ROMAN:
        return "", float(ROMAN[m.group(1).lower()]), None, dup, True, True
    m = re.match(r"^(.*?)\s*\b(?:part|pt)\.?\s+([IVX]{1,5})$", s, re.I)
    if m and m.group(2).lower() in ROMAN and m.group(1):
        return ws(m.group(1)).strip(" -_.,"), float(ROMAN[m.group(2).lower()]), None, dup, False, True
    if re.fullmatch(r"\d{1,4}", s):                                     # "001"
        return "", to_float(s), None, dup, True, True
    m = re.fullmatch(r"(?:track|chapter|part|disc|cd|tr|ch)\s*[-_ .]*(\d{1,4})", s, re.I)   # "Track 001"
    if m:
        return "", to_float(m.group(1)), None, dup, True, True
    m = re.match(r"^(?:chapter|ch\.?|track)\s*(\d{1,3})([a-z])?\b\s*[-:.]?\s*(?=\S)", s, re.I)   # "Chapter 00a Foreward"
    if m:
        n = to_float(m.group(1)) + (("abcdefghij".index(m.group(2).lower()) + 1) / 10 if m.group(2) and m.group(2).lower() in "abcdefghij" else 0)
        return ws(s[m.end():]), n, None, dup, True, True
    m = re.match(r"^[Dd](\d{1,2})-(\d{1,3})\b\s*(?:-\s+)?", s)             # "D1-01 - Harper Audio Presents": disc 1 track 1
    if m and (len(s) == m.end() or not re.match(r"[A-Z]{2}", s[m.end():])):
        return ws(s[m.end():]).strip(" -_.,"), to_float(m.group(1)) * 100 + to_float(m.group(2)), None, dup, True, True
    m = re.match(r"^[A-Z]{1,3}(\d{1,3})-(\d{1,3})\s+(?=\S)", s)          # "BS01-22 Anne Perry - Belgrave Square"
    if m:
        return ws(s[m.end():]).strip(" -_.,"), to_float(m.group(1)), to_float(m.group(2)), dup, True, True
    s = re.sub(r"^(\d{1,2})(?=[A-Z][a-z])", r"\1 ", s)                         # "10Quidditch Through the Ages"
    s = re.sub(r"^(\d{1,2})(?:st|nd|rd|th)\s+(?=[A-Z])", r"\1 - ", s)         # "1st Stanza - Beamquake"
    s = re.sub(r"^(\d{1,2}),(\d{1,2})\s+(?=\S)", r"\1-\2 ", s)                # "4,6 Step 3- Create..." (day 4, track 6)
    m = LEAD_DISC_TRACK.match(s)
    if m:
        lead, s = int(m.group(1)) * 1000 + int(m.group(2)), s[m.end():]
    else:
        m = LEAD_TRACK.match(s)
        if m and not re.match(r"^\d{4}\b", s):
            strong = bool(re.search(r"[-_.)]", m.group(0))) or m.group(1).startswith("0")
            lead, s = to_float(m.group(1)) + ((ord(m.group(2).lower()) - 96) / 100 if m.group(2) else 0), s[m.end():]
            if not strong:
                lead_weak = True
    num = total = None
    range_hit = False
    if re.search(r"\b(?:book|bk|vol|volume|no|#)\s*[-_.]?\s*\d{1,3}\s*$", s, re.I):
        return ws(s).strip(" -_.,"), lead, None, dup, lead is not None, lead is not None and not lead_weak
    m = MID_TRACK.search(s)                                  # "Book 03 - Shining Blade - 02 - Chapter One"
    if m and lead is None:
        num, s = to_float(m.group(1)), s[:m.start()]
    for _ in range(3):                                      # strip up to 3 trailing markers
        hit = False
        for i, pat in enumerate(PART_PATTERNS):
            m = pat.search(s)
            if m and (m.start() > 0 or (lead is not None and i < 3)):
                if pat is RANGE_PART:
                    range_hit = True
                    s = s[:m.start()]
                    hit = True
                    break
                if lead is None and (num is None or (i < 2 and total is None)):
                    num = to_float(m.group(1))
                    total = (to_float(m.group(2)) if m.group(2) else None) if i < 2 else total
                s = s[:m.start()]
                hit = True
                break
        if not hit:
            break
    base = ws(re.sub(r"[,\s]+(?:pt|part|vol|disc|cd)\.?\s*$", "", ws(s), flags=re.I)).strip(" -_.,")   # "Deception Point, pt. 1 of 2"
    if num is None:
        num = lead
    return base, num, total, dup, lead is not None, (lead is not None and not lead_weak) or range_hit


def group_key(base):
    return re.sub(r"[^a-z0-9]", "", fix_underscores(base).lower())


FRONT_MATTER = re.compile(r"(?:opening|end|closing)?\s*credits|intro(?:duction)?|prologue|epilogue|preface|foreword|"
                          r"afterword|acknowledge?ments?|dedication|epigraph|author'?s note|about the authors?|outro|end|"
                          r"dramatis personae|loc annotation|from the book jacket|novels? timeline|reader'?s note|"
                          r"the story so far|other books(?: by .*)?|sample|copyright|title|cover|bonus(?: track)?", re.I)


def group_audio_files(files, book_dir=None, single_book=False):
    """Split one folder's audio files into books. Returns list of (base_name, files, notes, nums)."""
    info = []
    for f in files:
        stem = os.path.splitext(os.path.basename(f))[0]
        base, num, total, dup, has_lead, strong = split_part(stem)
        rel = os.path.relpath(f, book_dir) if book_dir else os.path.basename(f)
        info.append({"f": f, "base": base, "num": num, "total": total, "dup": dup, "lead": has_lead,
                     "strong": strong, "size": safe_size(f), "rel": rel})
    groups = defaultdict(list)
    for x in info:
        groups["" if single_book else group_key(x["base"])].append(x)
    extra_note = ""
    # A normal book whose tracks carry chapter names ("01 Nassun, on the rocks", "02 you, continued"):
    leads = [x["num"] for x in info if x["lead"]]
    whole_books = all(x["f"].lower().endswith((".m4b", ".m4a")) for x in info) and \
        not (len(info) >= 3 and all(x["size"] < 200e6 for x in info))      # small numbered M4Bs are parts
    stem_keys = [re.sub(r"\d+", "", group_key(re.sub(r"\[[^\]]*\]|\([^)]*\)|\b(?:part|pt|disc|cd|[IVXL]+)\b", " ",
                                                    os.path.splitext(os.path.basename(x["f"]))[0]))) for x in info]
    big = len(info) >= 2 and all(x["size"] >= 25e6 for x in info) and \
        sum(x["size"] >= 150e6 for x in info) >= 0.5 * len(info)
    def _words(x):
        st = re.sub(r"\[[^\]]*\]|\([^)]*\)|\b(?:part|pt|day|days|chapter|book|vol|volume|disc|cd|[ivxl]+)\b|\d+", " ",
                    os.path.splitext(os.path.basename(x["f"]))[0], flags=re.I)
        return len(re.findall(r"[A-Za-z]{2,}", st))
    m4b_all = all(x["f"].lower().endswith((".m4b", ".m4a")) for x in info)
    container = book_dir is None or bool(CONTAINER_WORDS.search(re.sub(r"\[[^\]]*\]|\([^)]*\)", " ",
                                                                        os.path.basename(os.path.normpath(book_dir)))))
    huge = len(info) >= 3 and all(x["size"] >= 250e6 for x in info)
    if big and len(set(stem_keys)) >= 0.8 * len(info) and len(set(stem_keys)) >= 2 and \
            (m4b_all or container or huge or sum(_words(x) for x in info) >= 2.5 * len(info)):
        whole_books = True                               # "Sigma Force - 01 - Sandstorm.m4b", "1 Darkly dreaming dexter.mp3"
        groups = defaultdict(list)
        for x in info:
            x["base"] = os.path.splitext(os.path.basename(x["f"]))[0]
            x["num"], x["total"], x["strong"] = None, None, False
            groups[group_key(x["base"])].append(x)
    codes = {(m.group(1).lower(), m.group(2)) for x in info
             for m in [re.match(r"^([A-Za-z]{2,})(\d{2})(?:P?\d{2})", os.path.splitext(os.path.basename(x["f"]))[0])] if m}
    if len(groups) > 1 and len(codes) == 1 and all(re.match(r"^[A-Za-z]{2,}\d{3,}", os.path.basename(x["f"])) for x in info):
        groups = {"": info}
    matter = [x for x in info if not x["lead"] and FRONT_MATTER.fullmatch(x["base"] or "")]
    chapterish = [x for x in info if re.search(r"\b(?:chapter|ch\.|appendix|appendices|prologue|epilogue|foreword|preface|"
                                              r"introduction|afterword|interlude|part\s+[ivx\d]+|book\s+[ivx\d]+\s*-\s*chapter)\b",
                                              os.path.basename(x["f"]), re.I)]
    if len(groups) > 1 and len(info) >= 4 and len(chapterish) >= 0.8 * len(info) and not whole_books:
        groups = {"": info}
    if len(groups) > 1 and len(info) >= 3 and len(leads) >= 3 and len(leads) + len(matter) == len(info) \
            and len(set(leads)) == 1 and not whole_books and not big:
        groups = {"": info}                              # "01 Ch 01-Fraying Fabric", "01 Dedication": every file carries the book number
    if len(groups) > 1 and len(info) >= 3 and len(leads) + len(matter) >= 0.8 * len(info) \
            and (len(set(leads)) == len(leads) or (len(set(leads)) >= 0.9 * len(leads) and not container and not big)) \
            and not whole_books:
        groups = {"": info}
    if len(groups) > 1 and book_dir and not whole_books and not big and not container and len(info) <= 40:
        own = os.path.basename(os.path.normpath(book_dir))
        own = re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", own).split(" - ")[-1]
        ok = group_key(the_fix(ws(own)))
        if len(ok) >= 6 and any(group_key(the_fix(ws(x["base"] or os.path.splitext(os.path.basename(x["f"]))[0]))) == ok for x in info):
            groups = {"": info}
            extra_note = "Stories in one folder kept together as one book"
    if len(groups) == 2:
        big, small = sorted(groups.values(), key=len, reverse=True)
        if len(small) == 1 and len(big) >= 5 and not whole_books and group_key(small[0]["base"]).startswith(group_key(big[0]["base"]) or "\0"):
            groups = {group_key(big[0]["base"]): big + small}    # "Cabal 1".."Cabal 8", "Cabal 9 the end"
        elif len(small) == 1 and len(big) >= 10 and not whole_books:
            groups = {group_key(big[0]["base"]): big + small}    # "In Death 20.mp3" beside "Track 001-096"
            extra_note = f"Included extra file '{os.path.basename(small[0]['f'])}' - check it belongs"
    stripped = {re.sub(r"\d+", "", k) for k in groups}
    if len(groups) > 1 and not whole_books and (len(stripped) == 1 or (
            len(stripped) <= 3 and min(len(k) for k in stripped) >= 8 and
            all(difflib.SequenceMatcher(None, k, max(stripped, key=len)).ratio() >= 0.9 for k in stripped))):
        groups = {list(groups)[0]: info}                 # "Hit List-01-Hit List", "Hit List-02-Hit List"...
    if len(groups) >= 4 and not whole_books:
        pref = os.path.commonprefix([group_key(x["base"]) for x in info])
        rests = [group_key(x["base"])[len(pref):] for x in info]
        relaxed = bool(pref) and not container and not big and (pref[-1].isdigit() or all(r[:1].isdigit() for r in rests if r))
        if len(pref) >= 8 and (all(len(pref) >= 0.6 * len(group_key(x["base"])) for x in info) or relaxed):
            groups = {pref: info}                        # same long name + varying chapter names = one book
    if len(groups) > 1 and len(info) >= 2 and not whole_books:
        tt = [re.match(r"^(.*\S)\s+-\s+(\d{1,3})([A-Za-z]?)\s+[A-Za-z].*$",
                       os.path.splitext(os.path.basename(x["f"]))[0]) for x in info]
        if all(tt) and len({group_key(m.group(1)) for m in tt}) == 1 and \
                len({(m.group(2), m.group(3)) for m in tt}) == len(tt):
            for x, m in zip(info, tt):                   # "Tiamat's Wrath - 00 Prologue Holden", "Auberon - 02 Main Part"
                x["base"], x["num"] = m.group(1), to_float(m.group(2))
            groups = {group_key(tt[0].group(1)): info}
    out = []
    for key, members in groups.items():
        notes = [extra_note] if extra_note and len(groups) == 1 else []
        if len(members) == 1 and not members[0]["total"] and not members[0]["strong"]:
            members[0]["base"] = os.path.splitext(os.path.basename(members[0]["f"]))[0]   # "Catch 22" stays whole
        # drop duplicate downloads "...(1).mp3" when the same-size original is present
        keep = []
        for x in members:
            if x["dup"] and any(y is not x and not y["dup"] and y["num"] == x["num"] and y["size"] == x["size"] for y in members):
                continue
            keep.append(x)
        if len(keep) < len(members):
            notes.append(f"Skipped {len(members) - len(keep)} duplicate track(s)")
        keep.sort(key=lambda x: natural_key(x["rel"]))
        nums = [int(x["num"]) for x in keep if x["num"] is not None and float(x["num"]).is_integer() and x["num"] < 1000]
        if len(set(nums)) < len(nums):
            nums = []                                         # "Part1-1, Part2-1": numbers repeat, can't judge gaps
        totals = [int(x["total"]) for x in keep if x["total"]]
        if len(keep) > 1 or totals:
            hi = max(totals) if totals else (max(nums) if nums else 0)
            if nums and len(nums) >= 0.6 * len(keep):
                missing = [n for n in range(1, hi + 1) if n not in set(nums)]
                if missing and len(missing) <= 40:
                    notes.append("Missing parts: " + ", ".join(map(str, missing)) + (f" (of {hi})" if totals else ""))
        bc = Counter(x["base"] for x in keep)
        base = max(bc, key=lambda b: (bc[b], len(b))) if key else ""      # most common name; "Footfall xx - ..." is an extra
        out.append((base, [x["f"] for x in keep], notes, [x["num"] for x in keep]))
    out.sort(key=lambda g: natural_key(g[0]))
    return out


def audio_tags(path):
    """Return (artist, album, length_seconds) using mutagen if available."""
    if MutagenFile is None:
        return "", "", None
    try:
        f = MutagenFile(long_path(path), easy=True)
        if f is None:
            return "", "", None
        g = lambda k: (f.tags.get(k, [""])[0] if f.tags and k in f.tags else "")
        artist = g("albumartist") or g("artist")
        album = g("album")
        length = getattr(f.info, "length", None)
        return str(artist), str(album), length
    except Exception:
        return "", "", None


READ_TAGS = True            # set from the "Read embedded tags" option at scan time
_TAG_CACHE = {}


def _tag_text(v):
    if v is None:
        return ""
    if hasattr(v, "people"):                       # ID3 TIPL / TMCL: [[role, name], ...]
        return ", ".join(p[1] or p[0] for p in v.people if p and (p[1] or p[0]))
    if hasattr(v, "text"):
        v = v.text
    if isinstance(v, (list, tuple)):
        v = v[0] if v else ""
        if isinstance(v, (list, tuple)):           # MP4 track / movement numbers: [(n, total)]
            v = v[0] if v else ""
    if isinstance(v, (bytes, bytearray)):
        v = bytes(v).decode("utf-8", "replace")
    return ws(str(v).replace("\x00", " "))


def book_tags(path):
    """Everything useful from one audio file's embedded tags, as plain strings:
    album, artist, albumartist, composer, title, subtitle, grouping, year, origyear, publisher,
    series, part, narrator, asin, description, comments (list), genre, track_total."""
    if MutagenFile is None or not READ_TAGS or not path:
        return {}
    if path in _TAG_CACHE:
        return _TAG_CACHE[path]
    out = {}
    try:
        f = MutagenFile(long_path(path))
        tags = f.tags if f is not None else None
    except Exception:
        tags = None
    if not tags and path.lower().endswith(".mp3"):
        try:                                       # audio header damaged / unreadable: the ID3 block may still be fine
            from mutagen.id3 import ID3
            tags = ID3(long_path(path))
        except Exception:
            tags = None
    if not tags:
        _TAG_CACHE[path] = out
        return out
    flat = {}                                      # lower-case key -> text ; COMM / comments kept as a list
    comments = []
    try:
        keys = list(tags.keys())
    except Exception:
        keys = []
    for k in keys:
        try:
            v = tags[k]
        except Exception:
            continue
        kl = str(k)
        if kl.startswith(("APIC", "covr", "PRIV", "GEOB", "MCDI", "UFID", "CHAP", "CTOC", "chpl")):
            continue
        if kl.startswith("COMM"):
            if "itun" in kl.lower():
                continue
            t = _tag_text(v)
            if t:
                comments.append(t)
            continue
        if kl.startswith("TXXX:"):
            kl = kl[5:]
        elif kl.startswith("----:"):
            kl = kl.rsplit(":", 1)[-1]
        t = _tag_text(v)
        if t:
            flat.setdefault(kl.lower(), t)
    g = lambda *ks: next((flat[k] for k in ks if flat.get(k)), "")
    out["album"] = g("talb", "\xa9alb", "album")
    out["artist"] = g("tpe1", "\xa9art", "artist", "author")
    out["albumartist"] = g("tpe2", "aart", "albumartist", "album artist", "album_artist")
    out["composer"] = g("tcom", "\xa9wrt", "composer")
    out["title"] = g("tit2", "\xa9nam", "title")
    out["subtitle"] = g("tit3", "subtitle")
    out["grouping"] = g("tit1", "\xa9grp", "grouping")
    out["year"] = g("tdrc", "tyer", "\xa9day", "date", "year")
    out["origyear"] = g("tdor", "tory", "originaldate", "originalyear")
    out["publisher"] = g("tpub", "publisher", "\xa9pub", "label", "organization")
    out["series"] = g("series", "mvnm", "\xa9mvn", "series_name", "seriesname")
    out["part"] = g("part", "series-part", "series_part", "seriespart", "mvin", "\xa9mvi", "series_index", "volume")
    out["narrator"] = g("narratedby", "narrator", "narrators", "reader", "performer", "tipl", "tmcl")
    out["asin"] = g("audible_asin", "asin", "cdek")
    out["description"] = g("long_comment", "ldes", "desc", "description", "summary", "comment", "\xa9cmt")
    out["genre"] = g("tcon", "\xa9gen", "genre")
    tr = g("trck", "tracknumber", "trkn")
    m = re.search(r"/\s*(\d+)", tr)
    out["track_total"] = m.group(1) if m else ""
    out["comments"] = comments
    if not out["description"]:
        longest = max(comments, key=len) if comments else ""
        if len(longest) > 80:
            out["description"] = longest
    _TAG_CACHE[path] = {k: v for k, v in out.items() if v}
    return _TAG_CACHE[path]


READ_BY = re.compile(r"(?:read|narrated|performed)\s+by[:\s]+([A-Z][^.;\n\r]{2,80})", re.I)


def tag_narrator(t, authors=()):
    """Narrator from tags: NARRATEDBY > 'Read by X' comment > composer (when it is not the author)."""
    if not t:
        return ""
    if t.get("narrator"):
        return t["narrator"]
    for c in t.get("comments", []) + [t.get("description", "")]:
        m = READ_BY.search(c or "")
        if m:
            n = ws(re.sub(r"\s+(?:and|with)\s+(?:a\s+)?full\s+cast.*$", "", m.group(1), flags=re.I))
            if 2 <= len(n.split()) <= 8:
                return n.strip(" ,.")
    comp = t.get("composer", "")
    keys = {author_key(a) for a in authors}
    if comp and author_key(comp) not in keys and not author_is_junk(comp):
        return comp
    return ""


def tag_year(t):
    for k in ("origyear", "year"):
        m = re.match(r"\s*((?:18|19|20)\d{2})", (t or {}).get(k, ""))
        if m and not re.match(r"2000-01-01", t.get(k, "")) and int(m.group(1)) <= time.localtime().tm_year:
            return m.group(1)
    return ""


def parse_album(album, authors=()):
    """Clean an album tag: '[2004]-Dress Your Family...', 'Seven Dials CD-04', 'Space Opera (Unabridged)',
    'Raymond Chandler: Collected Stories', 'The Freedom Trap - Slade Series, Book 2',
    'The Dresden Files 02.0 - Fool Moon', 'AD 34 - The Wedding Guest' -> dict(title, series, index, year)."""
    out = {"title": "", "series": "", "index": None, "year": ""}
    a = ws(album or "")
    if not a:
        return out
    m = re.match(r"^[\[(]?((?:18|19|20)\d{2})[\])]?\s*[-\u2013:]\s*(.+)$", a)
    if m:
        out["year"], a = m.group(1), m.group(2)
        a = re.sub(r"^\d{1,3}\s*[-.]\s+(?=\S)", "", a)          # "2011 - 09 - Shadows from Boot Hill"
    a = re.sub(r"\s*[\[(](?:un)?abr(?:idged|idg|id|i)?\.?[^\])]*[\])]", "", a, flags=re.I)
    m = re.match(r"^([A-Z]{1,3})-?(\d{1,2})\s+(?=[A-Z])(.+)$", a)
    if m:                                                # "HP-2 Harry Potter And The Chamber Of Secrets"
        out["index"], a = to_float(m.group(2)), m.group(3)
    m = re.fullmatch(r"([A-Za-z][A-Za-z' ]{2,40}?)\s+#?(\d{1,3}(?:\.\d+)?)", a)
    if m and not re.search(r"\b(?:part|disc|cd|book|vol(?:ume)?|chapter|tape|side)$", m.group(1), re.I):
        out["series"], out["index"] = the_fix(ws(m.group(1))), to_float(m.group(2))
        return out                                       # "Dexter 07": series and number only, no title
    m = re.match(r"^\[\s*([A-Za-z][^\]\d]*?)\s*#?\s*(\d{1,3}(?:\.\d+)?)\s*\]\s*(.+)$", a)
    if m:                                                # "[The Expanse 1.0] Leviathan Wakes"
        out["series"], out["index"] = the_fix(ws(m.group(1))), to_float(m.group(2))
        out["title"] = clean_title(re.sub(r"\s*\((?:novella|novelette|short story)\)\s*$", "", m.group(3), flags=re.I), out["series"])
        return out
    a = re.sub(r"\s*[-,:]?\s*\b(?:cd|disc|disk|part|pt|tape|side)\s*[-_.]?\s*\d+(?:\s*(?:of|/)\s*\d+)?\s*$", "", a, flags=re.I)
    a = re.sub(r"\s+(?:Book\s*)?[\[(]\s*(?:part\s*)?\d+\s*of\s*\d+\s*[\])]\s*$", "", a, flags=re.I)   # "Choice Of The Cat Book (1 of 2)"
    if a.count(" - ") >= 2:                              # "10 - I, Robot - Isaac Asimov - 1950" (a numbered list)
        m = re.search(r"\s+-\s+((?:18|19|20)\d{2})\s*$", a)
        if m:
            out["year"], a = out["year"] or m.group(1), a[:m.start()]
        a = re.sub(r"^\d{1,3}\s*-\s+(?=\S)", "", a)
    for au in authors or []:
        if len(au) >= 5:
            pat = re.escape(au).replace(r"\ ", r"[\s._]*")
            a2 = re.sub(r"^\s*" + pat + r"(?:'s)?\s*[:\-\u2013,]\s*", "", a, flags=re.I)
            a2 = re.sub(r"\s*(?:[-\u2013,]\s*|\s+by\s+)" + pat + r"\s*$", "", a2, flags=re.I)
            a = a2 or a
    m = re.match(r"^(.+?)\s+#?(\d{1,3}(?:\.\d+)?)\s*[-\u2013:]\s+(.+)$", a)     # 'The Dresden Files 02.0 - Fool Moon'
    if m and not re.search(r"\d", m.group(1)):
        ser = ws(m.group(1))
        out["index"], a = to_float(m.group(2)), m.group(3)
        if not re.fullmatch(r"[A-Z]{1,3}", ser):                       # 'AD 34 - ...': a code, not a series name
            out["series"] = the_fix(ws(re.sub(r"\bseries$", "", ser, flags=re.I)))
    else:
        t, ser, idx = strip_series_suffix(a)
        if ser is None:
            ser, idx, t = parse_series(a)
        if ser:
            out["series"], out["index"], a = ser, idx, t
    out["title"] = clean_title(a, out["series"] or None)
    return out


def track_number(name, trailing=False):
    stem = os.path.splitext(name)[0]
    m = re.match(r"^\s*(\d+(?:\.\d+)?)", stem)
    if not m and trailing:
        m = re.search(r"[-_ ](\d{1,4})\s*$", stem)          # "Dark Horse - 01"
    return to_float(m.group(1)) if m else None


SERIES_SUFFIX = re.compile(r"^(?:the|an?)\s+|\s+(?:novels?|series|saga|trilogy|cycle|sequence|books?)$", re.I)


def series_key(name):
    """'An Orphan X Novel' -> 'orphan x' ; 'The Mistborn Saga' -> 'mistborn'."""
    k = ws(name.lower())
    for _ in range(3):
        k2 = ws(SERIES_SUFFIX.sub("", k))
        if k2 == k:
            break
        k = k2
    return re.sub(r"[^a-z0-9]", "", k)


def split_series_str(s):
    """'Orphan X #7' -> ('Orphan X', 7.0) ; 'Blue Heaven' -> ('Blue Heaven', None)."""
    m = re.match(r"^(.*?)\s*#\s*(\d+(?:\.\d+)?)\s*$", s or "")
    return (ws(m.group(1)), to_float(m.group(2))) if m else (ws(s or ""), None)


def read_book_metadata(book_dir):
    """Read Audiobookshelf metadata.json (preferred) or metadata.opf from a book folder."""
    import json
    jp = os.path.join(book_dir, "metadata.json")
    if os.path.isfile(long_path(jp)):
        try:
            with open(long_path(jp), encoding="utf-8") as fh:
                d = json.load(fh)
            if isinstance(d, dict) and (d.get("title") or d.get("authors")):
                ser, idx = split_series_str(d["series"][0]) if d.get("series") else ("", None)
                rich = any(d.get(k) for k in ("description", "asin", "isbn", "publisher", "genres", "chapters", "tags"))
                return {"title": d.get("title") or "", "authors": [a for a in d.get("authors") or [] if a],
                        "narrators": [n for n in d.get("narrators") or [] if n], "series": ser, "index": idx,
                        "year": str(d.get("publishedYear") or ""), "raw": d, "rich": rich}
        except Exception:
            pass
    for f in ("metadata.opf",) + tuple(x for x in safe_listdir(book_dir) if x.lower().endswith(".opf")):
        op = os.path.join(book_dir, f)
        if not os.path.isfile(long_path(op)):
            continue
        try:
            with open(long_path(op), encoding="utf-8", errors="replace") as fh:
                o = fh.read()
            un = lambda x: ws(re.sub(r"<[^>]+>", "", x).replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">"))
            title = re.search(r"<dc:title[^>]*>(.*?)</dc:title>", o, re.S)
            auth = [un(a) for r, a in re.findall(r"<dc:creator([^>]*)>(.*?)</dc:creator>", o, re.S) if "nrt" not in r]
            nar = [un(a) for r, a in re.findall(r"<dc:(?:contributor|creator)([^>]*)>(.*?)</dc:(?:contributor|creator)>", o, re.S) if "nrt" in r]
            ser = re.search(r'name="calibre:series"\s+content="([^"]*)"', o)
            idx = re.search(r'name="calibre:series_index"\s+content="([^"]*)"', o)
            date = re.search(r"<dc:date[^>]*>(\d{4})", o)
            if title or auth:
                return {"title": un(title.group(1)) if title else "", "authors": [a for a in auth if a],
                        "narrators": nar, "series": un(ser.group(1)) if ser else "",
                        "index": to_float(idx.group(1)) if idx else None,
                        "year": date.group(1) if date else "", "raw": None,
                        "rich": bool(re.search(r"<dc:(?:description|identifier|publisher|subject)", o))}
        except Exception:
            pass
    return None


def safe_listdir(d):
    try:
        return os.listdir(long_path(d))
    except OSError:
        return []


STRUCT_SERIES_WORDS = re.compile(r"\b(series|saga|trilogy|chronicles?|cycle|novels|books|sequence|archive|collection)\b", re.I)


LIBRARY_ROOTS = set()        # folders known to be organised Author\Series\Book libraries (e.g. the destination)
INDEX_DIR = re.compile(r"[A-Za-z]|[A-Za-z]\s*-\s*[A-Za-z]|#|0\s*-\s*9|misc|other|various|new folder|temp|unsorted", re.I)
GENERIC_DIR = re.compile(r"alt(?:\.|ernat(?:e|ive))?\s*versions?|"
                         r"(?:audio|mp3|m4b|books?|audiobooks?|misc|temp|downloads?|new folder|unsorted|files|"
                         r"canon|legends|fan[\s-]*made|others?|extras|un-?abridged(?:\s*\([^)]*\))?|abridged|dramati[sz]ations?|"
                         r"audio\s*dramas?|radio\s*dramas?|read-?along\s*books?|(?:movie\s+)?novelizations?|short\s*stories|"
                         r"stand-?alones?|anthologies|novellas?|"
                         r"(?:narrated|read|performed)\s+by\s+.+|"
                         r"[A-Z0-9]{1,6}~[A-Z0-9]{1,3}|\d+\s*(?:resources|series books|series on amazon))", re.I)
FORMAT_DIR = re.compile(r"(?:\d+\s*)?[\[(]?\s*(?:m4b|mp3|m4a|aac|flac|ogg|opus|\d{2,3}\s*k(?:bps)?|hq|lq|"
                        r"(?:m4b|mp3)\s*(?:version|files?))\s*[\])]?", re.I)


SERIES_LABEL = re.compile(r"\s*\b(series|saga|novels|trilogy|books)\s*$", re.I)


def split_person_series(raw):
    """Pack / container folder names -> (author, series):
    "Christine Feehan's Dark Series Audiobooks" -> ("Christine Feehan", "Dark");
    "Anne Perry  Monk Series Audiobooks" -> ("Anne Perry", "Monk");
    "Anne Perry - Inspector Thomas Pitt - 1- 32" -> ("Anne Perry", "Inspector Thomas Pitt");
    "Oz Audiobooks Complete Collection by L. Frank Baum" -> ("L. Frank Baum", "");
    "Stephen Leather Audiobooks" -> ("Stephen Leather", "")."""
    raw = ws(fix_underscores(raw or ""))
    m = re.match(r"^([A-Z]\.\s*[A-Z][a-z]+\s+[A-Z][\w'\-]+)\s+(.+)$", raw)
    if m and looks_like_person(m.group(1)):
        rest = ws(COLLECTION_WORDS.sub(" ", re.sub(r"\b(?:radio|stories|dramas?|plays?|shows?|series)\b", " ", m.group(2), flags=re.I)))
        return normalize_author(m.group(1)), (ws(m.group(2)) if rest and not COLLECTION_WORDS.search(m.group(2)) and
                                               not re.search(r"\b(?:radio|stories|dramas?|plays?|shows?)\b", m.group(2), re.I) else "")
    m = re.search(r"\s+by\s+([A-Z][^()\-]+)$", raw)
    if m and looks_like_person(ws(m.group(1))):
        return normalize_author(ws(m.group(1))), ""
    m = re.match(r"^(.+?)['\u2019]s?\s+(.+?)\s+(?:audio\s*books?\s+)?(?:series|saga|novels|books|mysteries)\b", raw, re.I)
    if m and looks_like_person(ws(m.group(1))):
        return normalize_author(ws(m.group(1))), ws(m.group(2))
    had_series = bool(re.search(r"\bseries\b", raw, re.I))
    core = ws(re.sub(r"\b(?:novels|books)\s*$", "", ws(COLLECTION_WORDS.sub(" ", raw)), flags=re.I)).strip(" -+&,")
    core = ws(re.sub(r"\s+-\s+[\d\s\-to]+$", "", core))                  # "... - 1- 32"
    core = ws(re.sub(r"\s+\d{1,3}\s*-\s*\d{1,3}$|\s+[A-Z]\s*-\s*[A-Z]$", "", core))      # "JD Robb In Death 1-17", "... A-Z"
    if " - " in core:
        raw_bits = [b.strip() for b in re.sub(r"\s+-\s+[\d\s\-to]+$", "", raw).split(" - ") if b.strip()]
        labelled = [ws(COLLECTION_WORDS.sub(" ", b)).strip(" -") for b in raw_bits if re.search(r"\bseries\b", b, re.I)]
        bits = [b.strip() for b in core.split(" - ") if b.strip() and re.search(r"[A-Za-z]", b)]
        people = [b for b in bits if looks_like_person(b) and not b.isupper() and b not in labelled]
        if len(bits) == 2 and people:
            who = people[0]                              # "Mickey Spillane - Mike Hammer Series": the labelled one is the series
            other = [b for b in bits if b != who][0]
            other = ws(re.sub(r"\bseries\b", "", other, flags=re.I))
            if author_is_junk(other) or not ws(COLLECTION_WORDS.sub(" ", other)):
                other = ""                                   # "Thomas Hardy - BBC Radio Drama Collection"
            return normalize_author(who), (other.title() if other.isupper() else other)
        return "", ""
    toks = core.split()
    if had_series and len(toks) >= 3:
        n = 3 if re.fullmatch(r"[A-Z]\.?|[A-Z]\.[A-Z]\.?", toks[1]) else 2
        if len(toks) > n and looks_like_person(" ".join(toks[:n])):
            return normalize_author(" ".join(toks[:n])), " ".join(toks[n:])
    if looks_like_person(core):
        return normalize_author(core), ""
    if len(toks) >= 3:                                   # "L.B. Hathaway Posie Parker": too long to be one name
        for n in (2, 3):
            if len(toks) > n and looks_like_person(" ".join(toks[:n])) and \
                    (n == 2 or re.fullmatch(r"[A-Z]\.?|[A-Z]\.[A-Z]\.?", toks[1])) and \
                    all(t[:1].isupper() for t in toks[n:]) and len(toks) - n <= 3 and \
                    not re.fullmatch(r"(?:trilogy|duology|series|saga|chronicles|collection|quartet|cycle)", " ".join(toks[n:]), re.I):
                return normalize_author(" ".join(toks[:n])), " ".join(toks[n:])
    return "", ""


def infer_from_structure(book_dir, root, artist=""):
    """For Author\\Series\\Book or Author\\Book layouts with no metadata: return (author, series, trusted).
    `root` is the scanned source folder: a library root (e.g. ...\\audiobooks), an author folder picked with
    'Pick subfolders', or an author pack like 'Stephen Leather Audiobooks'."""
    root = os.path.normpath(root)
    rel = os.path.relpath(os.path.normpath(book_dir), root)
    above = [] if rel == "." else rel.split(os.sep)[:-1]          # folders between root and the book
    root_name = os.path.basename(root)
    lib_like = lambda n: bool(COLLECTION_WORDS.search(n)) or bool(re.search(r"librar|audiobook|ebook|clean|sorted|organi[sz]ed", n, re.I))
    root_is_library = lib_like(root_name) or os.path.normcase(root) in LIBRARY_ROOTS
    trusted = root_is_library or lib_like(os.path.basename(os.path.dirname(root)))   # library, or author folder inside one
    chain = list(above)
    if root_is_library:
        who, wser = split_person_series(root_name)
        if who:                                                      # "Stephen Leather Audiobooks"
            chain = [who] + ([wser + " Series"] if wser else []) + chain
    else:
        rn = ws(fix_underscores(root_name))
        plain_container = (not looks_like_person(rn) and " - " not in rn and not SERIES_LABEL.search(rn)
                           and above and looks_like_person(ws(fix_underscores(above[0]))))
        if not plain_container:                                      # "upload\Terry Goodkind\..." - skip "upload"
            chain = [root_name] + chain
    if rel == "." and not root_is_library:
        chain = [os.path.basename(os.path.dirname(root))]           # the book folder itself was picked
    cleaned = []
    for c in chain:
        series_dir = bool(re.search(r"[\[{(]\s*\d+\s*-\s*\d+\s*[\]})]|#\s*\d", c or ""))   # "Larry Niven-Moties[1-2]"
        c = re.sub(r"\[\s*([^\]\d]*?\b(?:series|novels|books|saga|trilogy))\s*\]", r" \1", fix_underscores(c or ""), flags=re.I)
        c = ws(SIZE_JUNK.sub(" ", PAREN_JUNK.sub(" ", re.sub(r"\[[^\]]*[\]}]?|\{[^}]*\}", " ", c))))
        if series_dir:
            c = untight(c)
        if c.startswith(("-", "_", "~")):                     # "-Tolkien reads": extras sorted to the top
            continue
        c = ws(re.sub(r"^\d{4}\^?\s*-\s*", "", c))
        if not c or re.match(r"^\d{1,3}\s*[.)\-]\s", c):              # "11. Arthas - ..." is a book folder, not an author
            continue
        if re.search(r"\s\+\s", c) and not all(looks_like_person(b) for b in re.split(r"\s\+\s", c)):
            continue                                                    # "Dexter + Twilight": a mixed pack
        if INDEX_DIR.fullmatch(c) or GENERIC_DIR.fullmatch(c) or FORMAT_DIR.fullmatch(c):   # "A", "A-C", "M4B", "O5PAR3~T"
            continue
        if re.fullmatch(r"[\d\s\-\u2013&,+]+(?:\s*(?:and|&|\+)\s*(?:ss|short stories|novellas?|extras?))?", c, re.I) \
                or re.fullmatch(r"(?:ss|short stories|novellas?|extras?|bonus)", c, re.I):
            continue                                                    # "1-20 and SS", "21-40", "SS"
        if " - " in c and not COLLECTION_WORDS.search(c) and split_person_series(c)[0]:
            who, wser = split_person_series(c)                         # "Anne Perry - Inspector Thomas Pitt - 1- 32"
            cleaned.append(("name", who))
            if wser and not re.search(r"\d", wser):
                cleaned.append(("series", wser.title() if wser.isupper() else wser))
            continue
        if " - " in c and not COLLECTION_WORDS.search(c):          # "World of Warcraft Traveler - Greg Weisman"
            bits = [b.strip() for b in c.split(" - ") if b.strip()]
            people = [b for b in bits if looks_like_person(b)]
            if len(people) == 1 and len(bits) == 2:
                other = [b for b in bits if b != people[0]][0]
                other = ws(re.sub(r"\b(?:series|audiobooks?|collection)\b", "", other, flags=re.I)).strip(" -")
                if other.isupper():
                    other = other.title()
                cleaned.append(("name", normalize_author(people[0])))
                if other and not re.search(r"\d", other):
                    cleaned.append(("series", other))
                continue
        if SERIES_LABEL.search(c) and not re.search(r"\d", c) and split_person_series(c)[0]:
            who, wser = split_person_series(c)                          # "Janet Evanovich' Stephanie Plum Audiobook Series"
            cleaned.append(("name", who))
            if wser:
                cleaned.append(("series", wser))
        elif SERIES_LABEL.search(c) and not re.search(r"\d", c):    # "Dan Shepherd Series" -> series "Dan Shepherd"
            cleaned.append(("series", ws(re.sub(r"\s*\bseries\s*$", "", c, flags=re.I)) or c))
        elif COLLECTION_WORDS.search(c) or NON_BOOK_DIR.search(c):
            who, wser = split_person_series(c)                          # "Michael Connelly Audiobooks 2026"
            if who:
                cleaned.append(("name", who))
                if wser:
                    cleaned.append(("series", wser))

        else:
            cleaned.append(("name", c))
    if artist:
        ak = author_key(normalize_author(artist))
        for i, (_, c) in enumerate(cleaned):
            if author_key(normalize_author(c)) == ak:
                return c, (cleaned[i + 1][1] if i + 1 < len(cleaned) else ""), True
    names = [c for k, c in cleaned if k == "name"]
    labels = [c for k, c in cleaned if k == "series"]
    if not names:
        return "", (labels[0] if labels else ""), False
    author = names[0]
    series = labels[0] if labels else (names[1] if len(names) >= 2 else "")
    return author, series, trusted


def series_from_ancestors(book_dir, root, author):
    """'J.D. Robb In Death 2026 Update' above a numbered book -> series 'In Death'."""
    if not author or not book_dir:
        return ""
    ak = author_key(author)
    d = os.path.dirname(book_dir)
    stop = os.path.dirname(os.path.normpath(root)) if root else ""
    for _ in range(4):
        if not d or d == stop or os.path.dirname(d) == d:
            break
        name = ws(fix_underscores(os.path.basename(d)))
        toks = name.split()
        for n in range(4, 1, -1):                            # author written with 2-4 words at the start
            if len(toks) > n and author_key(normalize_author(" ".join(toks[:n]))) == ak:
                rest = ws(re.sub(r"\b(audiobooks?|audio|collection|complete|update|pack|series|\d{4})\b", " ",
                                 " ".join(toks[n:]), flags=re.I)).strip(" -+&,")
                if rest and not looks_like_person(rest) and len(rest.split()) <= 5:
                    return rest
        d = os.path.dirname(d)
    return ""


def safe_size(f):
    try:
        return os.path.getsize(long_path(f))
    except OSError:
        return 0


def franchise_of(book_dir, root):
    """'Star Wars AudioBooks\\Legends\\...' -> 'Star Wars': a top folder named after a franchise, not a person."""
    if not book_dir or not root:
        return ""
    rel = os.path.relpath(os.path.normpath(book_dir), os.path.normpath(root)).split(os.sep)
    for c in ([os.path.basename(os.path.normpath(root))] + rel[:1]) if len(rel) >= 3 else []:
        core = ws(COLLECTION_WORDS.sub(" ", re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", fix_underscores(c)))).strip(" -")
        if 1 <= len(core.split()) <= 3 and COLLECTION_WORDS.search(c) and not looks_like_person(core) \
                and not re.search(r"\d", core) and core[:1].isupper():
            return core
    return ""


def strip_franchise(name, fr):
    """'Star Wars - The High Republic - Into the Dark' -> 'The High Republic - Into the Dark';
    'Kenobi Star Wars (Unabridged)' -> 'Kenobi'."""
    if not fr:
        return name
    f = re.escape(fr).replace(r"\ ", r"[\s._]+")
    n2 = re.sub(r"^\s*" + f + r"\s*(?:[-:,.]\s*|\s+(?=[A-Z0-9]))", "", name, flags=re.I)
    n2 = re.sub(r"(?<!\bof)(?<!\bthe)(?<!\bto)(?<!\bin)(?<!\bfrom)(?<!\band)\s*[(\[]?\s*\b" + f + r"\s*[)\]]?(?=\s*(?:[(\[]|$))", "", n2, flags=re.I)
    return ws(n2) if len(ws(n2)) >= 3 else name


def build_audio_item(unit_name, files, parent_name, covers, check_runtime=True, book_dir=None, root=None, meta=None,
                     series_ctx="", numbered_ctx=False, notes=None, file_base="", year_ctx=False):
    _fr = franchise_of(book_dir, root)
    unit_name = strip_franchise(unit_name, _fr)
    p = parse_audio_name(unit_name, series_ctx, numbered_ctx, year_ctx)
    if not p["authors"] and file_base and group_key(file_base) != group_key(unit_name):
        pf = parse_audio_name(file_base)
        if pf["authors"] and looks_like_person(pf["authors"][0]) and \
                (overlap(pf["title"], p["title"] or unit_name) >= 0.6 or overlap(file_base, unit_name) >= 0.6):
            p["authors"] = pf["authors"]                     # "Aer-ki Jyr - Earth Evacuation.m4b" in "Earth Evacuation"
            p["title"] = p["title"] or pf["title"]
    it = Item(kind="audio", sources=files, src_dir=os.path.dirname(files[0]), covers=covers)
    if _fr:
        it.extra["_franchise"] = _fr
    it.size = sum(safe_size(f) for f in files)
    it.stated_runtime = p["runtime"]
    it.narrator = p["narrator"]

    if meta:                                          # existing Audiobookshelf / OPF metadata wins
        it.from_metadata = True
        it.author_src = "meta"
        it.abs_meta = meta.get("raw")
        authors = []
        for a in meta["authors"]:
            authors.extend(split_authors(a))
        it.authors = list(dict.fromkeys(a for a in authors if not author_is_junk(a)))
        it.narrator = ", ".join(meta["narrators"]) or it.narrator
        it.series, it.index = meta["series"] or "", meta["index"]
        it.year = meta.get("year") or ""
        it.title = clean_title(meta["title"], it.series) or meta["title"] or p["title"] or unit_name
        if not it.authors:
            it.flags.append("Author unknown")
    else:
        authors = [a for a in p["authors"] if not author_is_junk(a)]
        it.author_src = ("paren" if p.get("paren_author") else "name") if authors else ""
        artist = album = ""
        if not authors or not p["title"]:
            artist, album, _ = audio_tags(files[0])      # only open the file when the name isn't enough
        series = p["series"] or ""
        title_override = None
        struct_series = ""
        if book_dir and root:
            sa, ss, trusted = infer_from_structure(book_dir, root, artist)
            struct_series = ss
            if sa and not authors and not looks_like_person(sa):
                artist = artist or audio_tags(files[0])[0]
                if artist and not author_is_junk(artist):
                    sa = ""                                  # "Warcraft Audio" folder vs. a real author in the tags
            if sa and not author_is_junk(sa):
                if not authors:
                    authors = split_authors(sa)
                    it.author_src = "layout" if trusted else "folder"
                    if not trusted:
                        it.flags.append(f"Author guessed from folder '{sa}' - please check")
                elif p.get("by_author") and trusted and author_key(authors[0]) != author_key(normalize_author(sa)):
                    series = series or ss or sa                  # "... audiobook by J.K. Rowling" in "Harry Potter Collection"
                elif trusted and author_key(authors[0]) != author_key(normalize_author(sa)) \
                        and (looks_like_person(sa) or not looks_like_person(authors[0])):
                    # Library layout says Author\...\Book, so "X - Y" in the folder name is Title - Subtitle
                    named = authors[0]
                    sa_n = normalize_author(sa)
                    if author_key(sa_n.split()[0] + " " + named.split()[-1]) == author_key(named) and \
                            sa_n.lower().startswith(named.lower() + " ") and len(sa_n.split()) > len(named.split()):
                        series = series or ws(sa_n[len(named):])      # "Piers Anthony Xanth Audiobooks" + "Piers Anthony - ..."
                        sa = named
                    authors = split_authors(sa)
                    it.author_src = "layout"
                    numbered_name = p["index"] is not None and bool(p.get("parts")) and \
                        re.fullmatch(re.escape(named) + r"\s+#?\d{1,3}(?:\.\d+)?", (p.get("parts") or [""])[0] or "", re.I)
                    if sa == named:
                        pass
                    elif (ss and series_key(named) == series_key(ss) or numbered_name) and p["title"]:
                        series = series or (ss if ss and series_key(named) == series_key(ss) else named)                # "Sigma Force - 01 - Sandstorm" in "James Rollins - Sigma Force"
                    elif not author_is_junk(named) and series_key(named) in {series_key(x) for x in
                            re.split(r"\s+-\s+", ws(PAREN_JUNK.sub(" ", os.path.basename(os.path.dirname(book_dir)))))} and p["title"]:
                        series = series or named             # "Twilight Saga 01 - Twilight" in "The Twilight Saga"
                    else:
                        it.flags.append(f"Author from folder layout (name suggested '{named}')")
                        title_override = p.get("full")
                if ss and not series and (trusted or not p["authors"]) and \
                        dup_key(ss) not in (dup_key(p["title"] or ""), dup_key(unit_name)) and \
                        not (len(dup_key(p["title"] or "")) >= 4 and dup_key(p["title"] or "") in dup_key(ss)):
                    series = ws(fix_underscores(ss))
            elif ss and not series and dup_key(ss) not in (dup_key(p["title"] or ""), dup_key(unit_name)):
                series = ws(fix_underscores(ss))
        if not series and not authors and p["index"] is not None and book_dir and root:
            core = ws(COLLECTION_WORDS.sub(" ", fix_underscores(parent_name or ""))).strip(" -+&,")
            if 1 <= len(core.split()) <= 3 and core[:1].isupper() and not author_is_junk(core) and not re.search(r"\d", core):
                series = core                                    # "Narnia AudioBooks\01 The Magician's Nephew"
        if not authors and artist and not author_is_junk(artist):
            authors = split_authors(artist)
            it.author_src = "tag"
        elif authors and p.get("ambiguous") and not title_override and not artist:
            it.flags.append("Check author/title order")
        tcheck = title_override or p["title"]
        if authors and tcheck and re.match(re.escape(authors[0]) + r"\b", tcheck, re.I) and not it.from_metadata \
                and strip_author_from_title(tcheck, authors[:1]) == ws(tcheck):
            it.flags.append(f"'{authors[0]}' may be a series, not the author - please check")
        if not authors:
            guess, gser = split_person_series(parent_name)
            if guess:
                authors = split_authors(guess)
                it.author_src = "parent"
                series = series or gser
                it.flags.append("Author taken from parent folder")
        if not authors:
            it.flags.append("Author unknown")
        it.authors = list(dict.fromkeys(authors))
        if not series and p["index"] is not None and authors:
            series = series_from_ancestors(book_dir, root, authors[0])
        code = p.get("code") or ""
        if not series and 2 <= len(code) <= 5 and book_dir:   # "SoT 01 - ..." under "Sword of Truth Complete ... Collection"
            d = os.path.dirname(book_dir)
            for _ in range(4):
                w = re.findall(r"[A-Za-z']+", os.path.basename(d))
                for i in range(len(w)):
                    for j in range(i + 2, min(len(w), i + 6) + 1):
                        if "".join(x[0] for x in w[i:j]).lower() == code.lower():
                            series = " ".join(w[i:j])
                            break
                    if series:
                        break
                if series or os.path.dirname(d) == d:
                    break
                d = os.path.dirname(d)
        if series and re.fullmatch(r"[A-Z]{2,5}", series) and book_dir:
            d = os.path.dirname(book_dir)                    # "KSU" + "Larry Niven-Known Space Universe (KSU)" above
            for _ in range(4):
                m = re.search(r"([A-Za-z][\w' -]*?)\s*\(\s*" + re.escape(series) + r"\s*\)", os.path.basename(d))
                if m:
                    series = untight(ws(m.group(1))).split(" - ")[-1].strip() or series
                    break
                if os.path.dirname(d) == d:
                    break
                d = os.path.dirname(d)
        it.series = series
        it.index = p["index"]
        it.year = p.get("year") or ""
        if p.get("code"):
            it.extra["_code"] = p["code"]
        if p["authors"] and not title_override and not artist and len(p.get("parts") or []) >= 2:
            it.name_parts = p["parts"]
        title = title_override or p["title"] or album or unit_name
        if struct_series and it.series and series_key(it.series) != series_key(struct_series) and \
                it.series.lower().endswith(" " + struct_series.lower()) and re.search(r",\s*book\s*\d", unit_name, re.I):   # "Dragonfly In" + "Amber Outlander" in an Outlander folder
            title = f"{title} {it.series[:-len(struct_series)].strip()}"
            it.series = struct_series
        title = strip_author_from_title(title, it.authors)
        it.title = strip_author_from_title(clean_title(title, it.series) or title, it.authors)

    if notes is not None:                              # from group_audio_files (handles "1 of 8", Part01, [06-13]...)
        it.flags.extend(notes)
    elif len(files) > 2:                               # Missing-track check (integer track numbers only)
        nums = [track_number(os.path.basename(f), trailing=True) for f in files]
        ints = sorted({int(n) for n in nums if n is not None and float(n).is_integer()})
        if len(ints) >= len(files) * 0.6 and ints:
            missing = [n for n in range(max(1, ints[0]), ints[-1] + 1) if n not in ints]
            if missing:
                it.flags.append("Missing track numbers: " + ", ".join(map(str, missing)))
    # Runtime check - only when the folder name states a runtime to compare against
    if MutagenFile is not None and check_runtime and it.stated_runtime:
        total = 0.0
        ok = True
        for f in files:
            _, _, ln = audio_tags(f)
            if ln is None:
                ok = False
                break
            total += ln
        if ok:
            it.actual_runtime = total
            if it.stated_runtime:
                diff = (total - it.stated_runtime) / it.stated_runtime
                if diff < -0.02:
                    it.flags.append(f"Runtime short: {hms(total)} vs {hms(it.stated_runtime)} stated ({diff*100:.0f}%)")
    return it


def hms(sec):
    sec = int(sec or 0)
    return f"{sec//3600}:{sec % 3600//60:02d}:{sec % 60:02d}"


def scan_audio_tree(root, skip_dirs, log, cancel, check_runtime=True, skip_non_book=True):
    items = []
    numbered_children = {}
    lead4_children = {}
    merged_dirs = set()
    for dirpath, dirnames, filenames in os.walk(root, onerror=lambda e: log(f"Can't read folder: {disp(str(e.filename))}")):
        if cancel.is_set():
            break
        keep = []
        for d in dirnames:
            if skip_dir_name(d) or os.path.normcase(os.path.abspath(os.path.join(dirpath, d))) in skip_dirs:
                continue
            if skip_non_book and is_non_book_dir(d):
                log(f"  Skipped non-book folder: {d}")
                continue
            keep.append(d)
        dirnames[:] = sorted(keep, key=natural_key)
        numbered_children[os.path.normcase(dirpath)] = sum(bool(re.match(r"^\d{1,3}\b", d)) for d in dirnames)
        kids = list(dirnames) + [os.path.splitext(f)[0] for f in filenames if os.path.splitext(f)[1].lower() in AUDIO_EXT]
        n4 = sum(bool(re.match(r"^\d{3,4}\s*[-.]?\s+[A-Za-z]", k)) for k in kids)
        lead4_children[os.path.normcase(dirpath)] = n4 >= 3 and n4 >= 0.4 * len(kids)   # "1974 After the Last Race"
        if (DISC_DIR.search(os.path.basename(dirpath)) or os.path.normcase(dirpath) in merged_dirs) and \
                os.path.dirname(dirpath) != dirpath and os.path.normcase(dirpath) != os.path.normcase(os.path.normpath(root)):
            continue                                        # handled by parent
        audio = sorted([f for f in filenames if os.path.splitext(f)[1].lower() in AUDIO_EXT], key=natural_key)
        covers = [os.path.join(dirpath, f) for f in filenames if os.path.splitext(f)[1].lower() in IMAGE_EXT]
        files = [os.path.join(dirpath, f) for f in audio]
        # merge CD1/CD2/Disc 1 sub-folders into this book
        disc_title = ""
        disc_dirs = [d for d in dirnames if DISC_DIR.search(d)]
        if not disc_dirs and len(dirnames) >= 3 and not any(FORMAT_DIR.fullmatch(d) for d in dirnames):
            # "The Last Juror 01" ... "The Last Juror 10": the same name numbered, each folder too small to be a book
            stripped = {re.sub(r"\d+", "", group_key(d)) for d in dirnames}
            if len(stripped) == 1 and len(next(iter(stripped))) >= 4 and all(re.search(r"\d", d) for d in dirnames):
                sizes = [sum(safe_size(os.path.join(dirpath, d, f)) for f in safe_listdir(os.path.join(dirpath, d))
                             if os.path.splitext(f)[1].lower() in AUDIO_EXT) for d in dirnames]
                if all(0 < z < 160e6 for z in sizes):
                    disc_dirs = list(dirnames)
                    base = split_part(sorted(dirnames, key=natural_key)[0])[0]
                    if base and dup_key(base) != dup_key(parse_audio_name(os.path.basename(dirpath))["title"] or ""):
                        disc_title = base                    # "Keller Hitman\Hit List-01-Hit List ...": the book is "Hit List"
        if not disc_dirs and len(dirnames) >= 2 and all(re.match(r"^\d{1,2}_\s", d) for d in dirnames) and \
                not any(os.path.isdir(os.path.join(dirpath, d, f)) for d in dirnames for f in safe_listdir(os.path.join(dirpath, d))):
            disc_dirs = list(dirnames)                       # "Night Probe!\1_ Part I - Roubaix's Garrote\..."
        if not disc_dirs and not audio and len(dirnames) >= 2 and not any(FORMAT_DIR.fullmatch(d) for d in dirnames):
            courseish = all(re.fullmatch(r"\d{1,2}", d.strip()) for d in dirnames) or (len(dirnames) >= 3 and all(
                re.search(r"\b(?:day|session|week|lesson|module|seminar)\s*\d{1,2}\b", d, re.I) for d in dirnames))
            if courseish:                                    # "Live With Passion\1..6", "Personal Power\Day 1 - ...\"
                subs = [os.path.join(dirpath, d) for d in dirnames]
                if all(not any(os.path.isdir(os.path.join(sd, f)) for f in safe_listdir(sd)) for sd in subs):
                    sizes = [sum(safe_size(os.path.join(sd, f)) for f in safe_listdir(sd)
                                 if os.path.splitext(f)[1].lower() in AUDIO_EXT) for sd in subs]
                    if all(0 < z < 700e6 for z in sizes):
                        disc_dirs = list(dirnames)
        # "The Silmarillion\1_ ... .mp3, 2_ ... .mp3, 3_ Quenta Silmarillion\, 4_ ... .mp3": a numbered part folder
        if audio and not disc_dirs:
            own = {int(m.group(1)) for f in audio for m in [re.match(r"^(\d{1,2})[_.)]\s", f)] if m}
            if len(own) >= 2:
                disc_dirs = [d for d in dirnames if (lambda m: m and int(m.group(1)) not in own and
                                                     int(m.group(1)) <= max(own) + 1)(re.match(r"^(\d{1,2})[_.)]\s", d))]
        for d in disc_dirs:
            sub = os.path.join(dirpath, d)
            merged_dirs.add(os.path.normcase(sub))
            subfiles = sorted(safe_listdir(sub), key=natural_key)
            files += [os.path.join(sub, f) for f in subfiles if os.path.splitext(f)[1].lower() in AUDIO_EXT]
            covers += [os.path.join(sub, f) for f in subfiles if os.path.splitext(f)[1].lower() in IMAGE_EXT]
        if not files:
            continue
        name = os.path.basename(dirpath)
        parent_path = os.path.dirname(dirpath)
        is_root = os.path.normcase(dirpath) == os.path.normcase(os.path.normpath(root))
        struct_dir = dirpath
        dir_narrator = ""
        for _ in range(3):                                   # "Book\MP3", "Book\Audiobook\Read by Sam Tsoutsouvas"
            nm_ = re.match(r"^(?:narrated|read|performed)\s+by\s+(.+?)\s*(?:\(.*)?$", name.strip(), re.I)
            if is_root or os.path.normcase(parent_path) == os.path.normcase(os.path.dirname(os.path.normpath(root))):
                break
            parent_has_audio = any(os.path.splitext(f)[1].lower() in AUDIO_EXT for f in safe_listdir(parent_path))
            if FORMAT_DIR.fullmatch(name.strip()) or (not parent_has_audio and (
                    nm_ or re.fullmatch(r"audio\s*books?|unabridged|abridged", name.strip(), re.I))):
                if nm_:
                    dir_narrator = dir_narrator or ws(nm_.group(1))
                struct_dir = parent_path
                name, parent_path = os.path.basename(parent_path), os.path.dirname(parent_path)
                is_root = os.path.normcase(struct_dir) == os.path.normcase(os.path.normpath(root))
            else:
                break
        n_before = len(items)
        parent = os.path.basename(parent_path)
        numbered = numbered_children.get(os.path.normcase(parent_path), 0) >= 3
        year_ctx = lead4_children.get(os.path.normcase(parent_path), False)
        try:
            meta = read_book_metadata(dirpath)
            meta_note = []
            own = None
            if meta and not meta.get("rich"):
                own = meta                                   # thin file from an earlier Shelf Sweeper run - re-derive,
                meta = None                                  # but remember its series number (folder may be title-only)
            if meta:
                good = [a for a in meta["authors"] if not author_is_junk(a)]
                sa = infer_from_structure(dirpath, root)[0]
                if sa and looks_like_person(sa) and good and author_key(normalize_author(sa)) not in \
                        {author_key(x) for a in good for x in split_authors(a)}:
                    meta_note = [f"Ignored metadata.json - it says '{good[0]}' but your folder says '{sa}'"]
                    meta = None                              # Audiobookshelf matched the wrong book
            if meta:
                items.append(build_audio_item(name, files, parent, covers, check_runtime, book_dir=dirpath, root=root,
                                              meta=meta, series_ctx=parent, numbered_ctx=numbered))
                if not items[-1].authors:                    # metadata had no author: use the folder layout
                    sa = infer_from_structure(dirpath, root)[0]
                    if sa and not author_is_junk(sa):
                        items[-1].authors = split_authors(sa)
                        items[-1].flags = [f for f in items[-1].flags if f != "Author unknown"]
                        items[-1].flags.append("Author from folder (metadata had none)")
                log(f"  {name}")
                continue
            groups = group_audio_files(files, dirpath, single_book=bool(disc_dirs))
            copies = False
            if len(groups) > 1 and not is_root and not CONTAINER_WORDS.search(name) and not GENERIC_DIR.fullmatch(name) \
                    and not INDEX_DIR.fullmatch(name) and not looks_like_person(name.title()):
                # "Witchmark\Witchmark V1.mp3 + Witchmark - C.L. Polk.mp3" (two versions), "Vignette\Intro + Vignette":
                # every file group is this folder's book
                fk = dup_key(parse_audio_name(name, year_ctx=year_ctx)["title"] or name)
                same = lambda b: (dup_key(parse_audio_name(b)["title"] or b) == fk or re.fullmatch(
                    re.escape(fk) + r"(?:intro(?:duction)?|outro|prologue|epilogue|credits|end|part\d*|side[a-z0-9]*|\d+)",
                    re.sub(r"^\d+", "", dup_key(b))) is not None)
                if len(fk) >= 4 and any(b for b, _, _, _ in groups) and all(not b or same(b) for b, _, _, _ in groups):
                    if all(len(g[1]) == 1 for g in groups) and len(groups) <= 4 and \
                            all(g[1][0].lower().endswith((".m4b", ".m4a")) or safe_size(g[1][0]) > 50e6 for g in groups):
                        copies = True                    # each file is a whole copy: keep the best one later
                    else:
                        allf = [f for g in groups for f in g[1]]
                        groups = [(name, sorted(allf, key=lambda f: natural_key(os.path.basename(f))), [], [None] * len(allf))]
            if copies:
                for base, gfiles, notes, nums in groups:
                    it = build_audio_item(name, gfiles, parent, covers, check_runtime, book_dir=struct_dir, root=root,
                                          series_ctx=parent, numbered_ctx=numbered, notes=notes + ["Another version is in the same folder"],
                                          year_ctx=year_ctx)
                    it.part_nums = nums
                    items.append(it)
                log(f"  {name}: {len(groups)} versions")
                continue
            same_as_folder = len(groups) == 1 and (group_key(groups[0][0]) in ("", group_key(name)) or (
                len(group_key(groups[0][0])) >= 4 and group_key(name).startswith(group_key(groups[0][0]))))   # "Shadow Puppets\Shadow 1.mp3"
            weak_base = len(groups) == 1 and bool(WEAK_TITLE.fullmatch(groups[0][0] or ""))   # "01 End.mp3" in "...-Collection-Neutron Star"
            folder_is_container = (is_root or (CONTAINER_WORDS.search(name) and not weak_base) or is_non_book_dir(name) or len(groups) > 1
                                   or INDEX_DIR.fullmatch(name) or GENERIC_DIR.fullmatch(name)
                                   or (looks_like_person(name.title()) and not same_as_folder))
            if len(groups) == 1 and not folder_is_container:
                base, gfiles, notes, nums = groups[0]
                fbase = base or os.path.splitext(os.path.basename(gfiles[0]))[0]
                unit, track_folder = (disc_title or name), False
                if disc_title:
                    struct_dir = os.path.join(dirpath, "_")      # the folder above names author / series
                fs_base, fs_num = split_part(name)[:2]
                if len(gfiles) == 1 and fs_num is not None and fs_base and \
                        group_key(fs_base) == group_key(split_part(os.path.splitext(os.path.basename(gfiles[0]))[0])[0]):
                    unit, track_folder = fs_base, True       # "Hit List-01-Hit List\Hit List-01-Hit List.mp3": one track
                it = build_audio_item(unit, gfiles, parent, covers, check_runtime, book_dir=struct_dir, root=root,
                                      series_ctx=parent, numbered_ctx=numbered and not track_folder,
                                      notes=notes + meta_note, file_base=fbase, year_ctx=year_ctx)
                if track_folder:
                    it.index = None
                    nums = [fs_num]
                elif own and own.get("index") is not None and it.index is None and own.get("series"):
                    if not it.series or series_key(it.series) == series_key(own["series"]):
                        it.series, it.index = it.series or own["series"], own["index"]
                if own and not it.year and re.fullmatch(r"(?:18|19|20)\d{2}", own.get("year") or ""):
                    it.year = own["year"]
                it.part_nums = nums
                items.append(it)
                log(f"  {name}")
            else:
                # loose books in one folder: "Ugly Love 1 of 8.mp3", "Badass Habits-Part01.mp3", "Dune.m4b"...
                virtual_dir = os.path.join(dirpath, "_")
                num_files = sum(bool(re.match(r"^\d{1,3}(?:[.\s_-]|(?=[A-Z][a-z]))", b or "")) for b, _, _, _ in groups) >= 3
                for base, gfiles, notes, nums in groups:
                    if cancel.is_set():
                        break
                    unit = base or name
                    it = build_audio_item(unit, gfiles, name, covers if len(groups) == 1 else [], check_runtime,
                                          book_dir=virtual_dir if base else struct_dir, root=root, series_ctx=name if base else parent,
                                          notes=notes, numbered_ctx=num_files and bool(base), year_ctx=lead4_children.get(os.path.normcase(dirpath if base else parent_path), False))
                    it.part_nums = nums
                    items.append(it)
                log(f"  {name}: {len(groups)} book(s)")
        except Exception as e:                              # one bad folder never stops the scan
            log(f"  Skipped (couldn't read): {name} - {e}")
        finally:
            if dir_narrator:
                for it_ in items[n_before:]:
                    it_.narrator = it_.narrator or dir_narrator
    return items


# ----------------------------------------------------------------------------
# Batch-level fixes: author canonicalization, series consensus, duplicates
# ----------------------------------------------------------------------------

def canonicalize_authors(items):
    names = {ws(a).lower(): a for it in items for a in it.authors}
    for it in items:                                     # "Isaac Asimov Foundation" beside "Isaac Asimov": author + series
        if it.from_metadata or not it.authors:
            continue
        toks = it.authors[0].split()
        if len(toks) >= 3 and " ".join(toks[:-1]).lower() in names and toks[-1][:1].isupper():
            if not it.series:
                it.series = toks[-1]
            it.authors[0] = names[" ".join(toks[:-1]).lower()]
    forms = defaultdict(Counter)
    for it in items:
        for a in it.authors:
            forms[author_key(a)][a] += 1
    # "Hurwitz Gregg" (surname first, no comma) belongs with "Gregg Hurwitz" when that form is more common
    alias = {}
    for k, c in forms.items():
        for name in c:
            toks = name.split()
            if len(toks) == 2:
                sk = author_key(f"{toks[1]} {toks[0]}")
                if sk != k and sk in forms and sum(forms[sk].values()) > sum(c.values()):
                    alias[name] = sk
            if len(toks) >= 2 and len(toks[-1]) >= 5:            # "J.K. Rownling" (typo) -> "J.K. Rowling"
                for fk in forms:
                    if fk != k and "|" in fk and fk[0] == k[0] and sum(forms[fk].values()) >= 2 * sum(c.values()) and \
                            difflib.SequenceMatcher(None, fk.split("|")[1], k.split("|")[1]).ratio() >= 0.9:
                        other = max(forms[fk], key=forms[fk].get)
                        flat = lambda x: re.sub(r"[^a-z]", "", x.lower())
                        if len(other.split()) == len(toks) and \
                                difflib.SequenceMatcher(None, flat(other), flat(name)).ratio() >= 0.92 and \
                                flat(" ".join(other.split()[:-1])) == flat(" ".join(toks[:-1])):
                            alias[name] = fk                     # same first names, surname off by a letter
                            break
            elif len(toks) == 1 and len(name) >= 4 and name[:1].isupper():   # "Niven & Pournelle" -> Larry Niven, Jerry Pournelle
                sur = name.lower()
                full = {fk for fk in forms if "|" in fk and (fk.split("|")[1] == sur or
                        (len(sur) >= 6 and fk.split("|")[1][:len(sur)] == sur and len(fk.split("|")[1]) - len(sur) <= 1))}
                if len(full) == 1:
                    alias[name] = full.pop()
    best = {}
    for k, c in forms.items():
        cands = [(nm, n) for nm, n in c.items() if nm not in alias]
        if cands:                                       # most common; tie -> shorter (drops middle names)
            best[k] = sorted(cands, key=lambda kv: (-kv[1], 0 if re.search(r"\b[A-Z]\.", kv[0]) else 1, len(kv[0])))[0][0]
    keyof = lambda a: alias.get(a, author_key(a))
    for it in items:
        new = [best.get(keyof(a), a) for a in it.authors]
        changed = [a for a, b in zip(it.authors, new) if a != b]
        if changed:
            it.flags.append("Author unified: " + ", ".join(f"{a} -> {best[keyof(a)]}" for a in changed))
        it.authors = list(dict.fromkeys(new))


def series_consensus(items):
    """Within a folder of numbered books by one author, make the series name agree."""
    groups = defaultdict(list)
    for it in items:
        if it.kind == "ebook":
            groups[(os.path.normcase(it.src_dir), author_key(it.author))].append(it)
    for grp in groups.values():
        numbered = [it for it in grp if it.prefix_index]
        if len(numbered) < 3:
            continue
        votes = Counter()
        for it in numbered:
            for v in set(x.lower() for x in it.series_votes):
                votes[v] += 1
        if not votes:
            continue
        top, n = votes.most_common(1)[0]
        if n < 2:
            continue
        pretty = Counter(v for it in numbered for v in it.series_votes if v.lower() == top).most_common(1)[0][0]
        for it in numbered:
            if not it.series:
                it.series = pretty
                it.flags.append(f"Series filled in: {pretty}")
            elif it.series.lower() != top:
                it.flags.append(f"Series fixed: was '{it.series}'")
                it.series = pretty
            it.title = clean_title(it.title, it.series) or it.title


def verify_with_tags(items):
    """'Jaina Proudmoore - Tides of War': when a book's author came from its name and appears nowhere else,
    check the audio file's artist tag (one file per such book) and trust it if it names someone else."""
    if MutagenFile is None:
        return
    counts = Counter(author_key(a) for it in items for a in it.authors)
    for it in items:
        if it.kind != "audio" or it.from_metadata or not it.name_parts or counts[author_key(it.author)] > 1:
            continue
        artist = audio_tags(it.sources[0])[0]
        cand = split_authors(artist) if artist and not author_is_junk(artist) else []
        if cand and looks_like_person(cand[0]) and author_key(cand[0]) != author_key(it.author):
            old = it.author
            rest = [p for p in it.name_parts if author_key(normalize_author(p)) != author_key(cand[0])]
            it.authors = cand
            it.title = clean_title(" - ".join(rest), it.series) or it.title
            it.flags.append(f"Author from audio tag (name suggested '{old}')")


WEAK_TITLE = re.compile(r"[\d\s._#-]*(?:(?:chapter|track|part|disc|cd|intro(?:duction)?|end|side|tape|file|audio|"
                        r"opening|credits|prologue|dedication|epigraph)\b.*)?|"
                        r".*\b(?:audio\s*books?|audiooks|collection|pack)\s*\d*", re.I)
WEAK_AUTHOR_FLAGS = ("Author guessed", "Author taken from parent", "Check author/title order", "Author unknown")


def _person_list(s):
    return [a for a in split_authors(s or "") if not author_is_junk(a) and looks_like_person(a)]


def tag_author_cands(t, path=""):
    """(authors, narrator_hint) from tags. Album artist usually beats artist, except when the album artist is
    the narrator: 'narrated by Jefferson Mays' in the path, or the artist is named in the path and it isn't."""
    aa, ar = _person_list((t or {}).get("albumartist")), _person_list((t or {}).get("artist"))
    if aa and ar and author_key(aa[0]) != author_key(ar[0]):
        pl = (path or "").lower()
        named = lambda a: bool(a) and a.split()[-1].lower() in pl
        if re.search(r"(?:narrated|read|performed)\s+by\s+" + re.escape(aa[0].split()[0].lower()), pl) or \
                (named(ar[0]) and not named(aa[0])):
            return ar, ", ".join(aa)
    return aa or ar, ""


def apply_tags(items):
    """Use the embedded tags of each audiobook's first track (album, artist, composer, series/part,
    narrator, year, ASIN, publisher, description) to confirm or complete what the names said.
    Folder and file names still win when they are clear; tags fill gaps and settle doubtful cases."""
    if MutagenFile is None or not READ_TAGS:
        return
    for it in items:
        if it.kind != "audio" or it.from_metadata or not it.sources:
            continue
        t = book_tags(it.sources[0])
        if not t:
            continue
        it.tags = t
        cand, narrator_hint = tag_author_cands(t, it.sources[0])
        comp = _person_list(t.get("composer"))
        keys = {author_key(a) for a in it.authors}
        path_l = it.sources[0].lower()
        in_path = lambda a: a.split()[-1].lower() in path_l if a else False
        if comp and cand and author_key(comp[0]) != author_key(cand[0]) and (
                author_key(comp[0]) in keys and author_key(cand[0]) not in keys
                or in_path(comp[0]) and not in_path(cand[0])):
            narrator_hint, cand = ", ".join(cand), comp          # artist = narrator, composer = author (some rips)
        anthology = len(cand) > 4                                 # every contributor of an anthology listed
        weak = (not it.authors or it.author_src in ("folder", "parent", "paren", "") or (narrator_hint and it.author_src == "tag")
                or not looks_like_person(it.author) or any(f.startswith(WEAK_AUTHOR_FLAGS) for f in it.flags))
        if cand:
            ck = author_key(cand[0])
            pre = " ".join(it.author.split()[:len(cand[0].split())]) if it.authors else ""
            if ck in keys:
                it.flags = [f for f in it.flags if not f.startswith(WEAK_AUTHOR_FLAGS)]
                if it.author_src in ("folder", "parent", ""):
                    it.author_src = "tag"
            elif it.authors and len(it.author.split()) > len(cand[0].split()) and author_key(normalize_author(pre)) == ck:
                rest = ws(it.author[len(pre):]).strip(" -")      # "Brian Lumley Necroscope" -> author + series
                it.authors = cand + it.authors[1:]
                it.author_src = "tag"
                it.flags = [f for f in it.flags if not f.startswith(WEAK_AUTHOR_FLAGS)]
                if rest and not it.series and not looks_like_person(rest):
                    it.series = rest
            elif it.name_parts and any(author_key(normalize_author(x)) == ck for x in it.name_parts):
                old = it.author                                  # "Title - Author" read the wrong way round
                rest = [x for x in it.name_parts if author_key(normalize_author(x)) != ck]
                it.authors = cand
                it.author_src = "tag"
                it.title = clean_title(" - ".join(rest), it.series) or it.title
                it.flags = [f for f in it.flags if not f.startswith(WEAK_AUTHOR_FLAGS)]
                it.flags.append(f"Author/title order fixed from audio tags (was '{old}')")
            elif weak:
                old = it.author if it.authors else ""
                it.authors = cand
                if anthology:
                    it.flags.append(f"Anthology: {len(cand)} authors in the tags - filed under the first")
                it.author_src = "tag"
                it.flags = [f for f in it.flags if not f.startswith(WEAK_AUTHOR_FLAGS)]
                it.flags.append(f"Author from audio tags" + (f" (folder suggested '{old}')" if old else ""))
        if not it.narrator:
            it.narrator = narrator_hint or tag_narrator(t, it.authors)
        pa = parse_album(t.get("album", ""), it.authors)
        if pa["title"] and it.series and dup_key(pa["title"]) == dup_key(it.series) and dup_key(it.title) != dup_key(pa["title"]) \
                and it.index is None and not re.search(r"[\[(]|novell?a|\d", " ".join(os.path.basename(f) for f in it.sources[:1]), re.I):
            it.series, it.title = it.title, pa["title"]          # name had title and series the wrong way round
        if not it.year:
            it.year = tag_year(t) or pa["year"]
        tser, tpart = t.get("series", ""), to_float(re.sub(r"[^\d.]", "", t.get("part", "")) or None)
        if tser:
            tser = the_fix(ws(re.sub(r"\s*,?\s*(?:book|#|vol\.?|volume)\s*\d+(?:\.\d+)?\s*$|\bseries$", "", tser, flags=re.I)))
        if not it.series and tser:
            it.series = tser
            if it.index is None and tpart is not None:
                it.index = tpart
        elif not it.series and pa["series"]:
            it.series = pa["series"]
            if it.index is None:
                it.index = pa["index"]
        elif it.series and it.index is None:
            if tser and series_key(tser) == series_key(it.series) and tpart is not None:
                it.index = tpart
            elif pa["index"] is not None and (not pa["series"] or series_key(pa["series"]) == series_key(it.series)):
                it.index = pa["index"]                           # "AD 34 - The Wedding Guest" inside an Alex Delaware folder
        if pa["title"] and it.title and dup_key(it.title) != dup_key(pa["title"]) and len(dup_key(pa["title"])) >= 4:
            m = re.match(r"^(.*?)\s*#?(\d{1,3}(?:\.\d+)?)\s*[-.:]?\s*" + re.escape(pa["title"]) + r"\s*$", it.title, re.I)
            if m and m.group(1) and not re.search(r"\d", m.group(1)):    # "Alex Delaware 34 The Wedding Guest"
                if not it.series:
                    it.series = the_fix(ws(m.group(1)).strip(" -"))
                if it.index is None:
                    it.index = to_float(m.group(2))
                it.title = pa["title"]
            elif dup_key(it.title).startswith(dup_key(pa["title"])) and " - " in it.title:
                head, tail = it.title.split(" - ", 1)
                if dup_key(head) == dup_key(pa["title"]) and (looks_like_person(tail) or
                                                              (it.series and series_key(tail) in series_key(it.series))):
                    it.title = head                              # "Seven Dials - Thomas Pitt"
        if pa["title"] and (not it.title or WEAK_TITLE.fullmatch(it.title) or GENERIC_DIR.fullmatch(it.title)
                            or dup_key(it.title) in {dup_key(a) for a in it.authors}
                            or (it.series and dup_key(it.title) == dup_key(it.series) and dup_key(pa["title"]) != dup_key(it.series)
                                and it.index is None and series_key(_SERIES_TAIL.sub("", pa["title"])) != series_key(it.series))
                            or COLLECTION_WORDS.search(it.title)
                            and not COLLECTION_WORDS.search(pa["title"])
                            or any(f.startswith("'") and "may be a series" in f for f in it.flags)):
            old = it.title
            it.title = pa["title"]
            it.flags = [f for f in it.flags if "may be a series" not in f]
            ym = re.match(r"^((?:18|19|20)\d{2})\s", old or "")
            if ym and (not it.year or it.year == tag_year(t)):
                it.year = ym.group(1)                            # "1971 The Freedom Trap": the name's year beats the recording date
            if old and dup_key(old) != dup_key(it.title):
                it.flags.append(f"Title from audio tags (name said '{old}')")
        m = re.search(r"\s*\(([^()]+)\)\s*$", it.title)
        if m and it.narrator and any(w.lower() in it.narrator.lower() for w in m.group(1).split()):
            it.title = ws(it.title[:m.start()])
        if it.narrator and re.search(r"\s*-\s*" + re.escape(it.narrator.split(",")[0]) + r"\s*$", it.title, re.I):
            it.title = ws(re.sub(r"\s*-\s*" + re.escape(it.narrator.split(",")[0]) + r"\s*$", "", it.title, flags=re.I))
        for k in ("asin", "publisher", "description", "genre"):
            v = t.get(k, "")
            if k == "publisher" and author_key(v) in keys:
                continue
            if v:
                it.extra.setdefault("genres" if k == "genre" else k, [v] if k == "genre" else v[:4000])


SERIES_PREFIX = re.compile(r"^(?P<s>[A-Za-z][\w'’.&]*(?:\s+[\w'’.&]+){0,4}?)\s*,?\s*(?:#|book|bk\.?|vol\.?|volume|no\.?)?"
                           r"\s*(?P<n>\d{1,3}(?:\.\d+)?)(?![-/.]\d)\s*(?P<sep>[-.:–]\s+|\s+-\s*|\s+)(?P<t>[A-Za-z'’\"(].*)$", re.I)


def series_from_titles(items):
    """'Harvath 1 - The Lions of Lucerne', 'Daniel X 01 Dangerous Days', 'Alex Delaware 34 The Wedding Guest',
    'When the Bough Breaks (Alex Delaware)': the series sits inside the title. Used when several books by the
    same author share the prefix, or it names a series this author already has."""
    by_author = defaultdict(list)
    for it in items:
        if not it.from_metadata and it.title:
            by_author[author_key(it.author)].append(it)
    for ak, its in by_author.items():
        # narrator names hung on the end of an author's titles: "Burning Angel - Mark Hammer", "Pegasus Descending-Patton"
        tail_re = re.compile(r"\s*(?:\s-\s*|-)\s*([A-Z][a-z'\u2019]+(?:\s+[A-Z][a-z'\u2019]+){0,2})$")
        tails = Counter()
        for i in its:
            m = tail_re.search(i.title or "")
            if m and len(i.title[:m.start()].strip()) >= 3:
                tails[m.group(1)] += 1
        own_series = [series_key(i.series) for i in its if i.series]
        is_series_tail = lambda t: any(k == series_key(t) or (len(series_key(t)) >= 5 and k.endswith(series_key(t))) for k in own_series)
        for i in its:                                        # "Pentecost Alley - Thomas Pitt" in an Inspector Thomas Pitt shelf
            m = tail_re.search(i.title or "")
            if m and len(i.title[:m.start()].strip()) >= 3 and is_series_tail(m.group(1)):
                i.series = i.series or next(x.series for x in its if x.series and
                                            (series_key(x.series) == series_key(m.group(1)) or series_key(x.series).endswith(series_key(m.group(1)))))
                i.title = strip_author_from_title(i.title[:m.start()].strip(), i.authors)
                tails[m.group(1)] -= 1
        multi = {t for t in tails if len(t.split()) >= 2 and looks_like_person(t) and tails[t] > 0 and not is_series_tail(t)}
        surnames = Counter(t.split()[-1] for t in multi for _ in range(tails[t]))
        if multi and sum(tails[t] for t in multi) >= 2:
            for i in its:
                m = tail_re.search(i.title or "")
                if not m or len(i.title[:m.start()].strip()) < 3 or (i.series and series_key(m.group(1)) == series_key(i.series)):
                    continue
                t = m.group(1)
                if (t in multi and (tails[t] >= 2 or surnames[t.split()[-1]] >= 2)) or (" " not in t and surnames[t] >= 2):
                    if not i.narrator and t in multi:
                        i.narrator = t
                    i.title = strip_author_from_title(i.title[:m.start()].strip(), i.authors)
        lead = [(i, re.match(r"^(\d{1,3})\s+([A-Za-z].*)$", i.title or "")) for i in its if i.index is None]
        lead = [(i, m) for i, m in lead if m]
        if len(lead) >= 3 and len({m.group(1) for _, m in lead}) == len(lead):   # "10 Reckless Endangerment", "11 Act of Revenge"
            for i, m in lead:
                i.index, i.title = to_float(m.group(1)), m.group(2)
        ty = [i for i in its if re.search(r"\s((?:18|19|20)\d{2})$", i.title or "")]
        if len(ty) >= 3 and len(ty) >= 0.5 * len(its):          # "Apprentice in Death 2016", "Betrayal in Death 2001"
            for i in ty:
                m = re.search(r"\s+((?:18|19|20)\d{2})$", i.title)
                i.year = i.year or m.group(1)
                i.title = i.title[:m.start()]
        ends = Counter()
        for i in its:
            m = re.match(r"^(.*\S)\s+(?:book|#|vol\.?|volume|no\.?)\s*\d{1,3}(?:\.\d+)?$", i.title or "", re.I)
            if m and not i.series:
                w = m.group(1).split()
                for k in range(1, min(4, len(w) - 1) + 1):
                    ends[" ".join(w[-k:])] += 1
        best = [e for e, c in ends.items() if c >= 3 and e[:1].isupper()]
        if best:
            top = max(ends[e] for e in best)
            ser = max((e for e in best if ends[e] >= 0.8 * top), key=lambda e: len(e.split()))
            for i in its:
                m = re.match(r"^(?:(\d{1,3})\s+)?(.*\S)\s+" + re.escape(ser) + r"\s+(?:book|#|vol\.?|volume|no\.?)\s*(\d{1,3}(?:\.\d+)?)$",
                             i.title or "", re.I)
                if m and not i.series:
                    i.series, i.index, i.title = ser, to_float(m.group(3)), clean_title(m.group(2), ser) or m.group(2)
        for i in its:
            m = re.match(r"^(.+?)\s+(II|III|IV|VI{0,3}|IX|X)\s+-\s+(.+)$", i.title or "")
            if m:
                i.title = f"{m.group(1)} {ROMAN[m.group(2).lower()]} - {m.group(3)}"
        known = {}
        for i in its:
            if i.series:
                known.setdefault(series_key(i.series), i.series)
        heads2 = Counter()
        for i in its:                                        # "Temperance Brennan Bare Bones" x 14, no numbers
            w = (i.title or "").split()
            if not i.series and len(w) >= 3:
                for n in (2, 3):
                    if len(w) > n and all(x[:1].isupper() for x in w[:n]) and not re.match(r"[#\d]", w[n]):
                        heads2[" ".join(w[:n])] += 1
        for h, c in heads2.items():
            if c >= 3 and (series_key(h) in known or c >= 5) and author_key(normalize_author(h)) != ak and \
                    not any(h != h2 and h2.startswith(h + " ") and heads2[h2] >= c for h2 in heads2):
                for i in its:
                    if not i.series and (i.title or "").startswith(h + " "):
                        i.series = known.get(series_key(h), h)
                        i.title = clean_title(i.title[len(h):], i.series) or i.title
                known.setdefault(series_key(h), known.get(series_key(h), h))
        cands = []
        for it in its:
            m = SERIES_PREFIX.match(it.title)
            if not m:
                continue
            ser = ws(m.group("s"))
            sk = series_key(ser)
            if GENRE_SERIES.fullmatch(ser):
                it.title = clean_title(m.group("t")) or it.title      # "Non-Fiction 02 The Murder Of King Tut"
                continue
            if ser.split()[-1].lower() in FUNCTION_WORDS or re.search(r"\d", ser):
                continue
            if not sk or author_key(normalize_author(ser)) == ak or re.fullmatch(
                    r"(?:book|vol|volume|part|chapter|episode|no|number|the|a|an|top|best|day|days|year|years)", ser, re.I):
                continue
            cands.append((it, ser, sk, to_float(m.group("n")), m.group("t"), bool(m.group("sep").strip()), m.group("n")))
        cnt = Counter(c[2] for c in cands)
        for it, ser, sk, n, t, has_sep, raw_n in cands:
            if it.series and series_key(it.series) != sk:
                continue
            if sk in known or (cnt[sk] >= 2 and (has_sep or raw_n.startswith("0") or cnt[sk] >= 3)) or \
                    (raw_n.startswith("0") and len(raw_n) >= 2 and len(ser.split()) >= 2 and ser[:1].isupper()):
                it.series = known.get(sk) or the_fix(ws(re.sub(r"\bseries$", "", ser, flags=re.I)))
                known.setdefault(sk, it.series)
                if it.index is None:
                    it.index = n
                it.title = clean_title(t, it.series) or t
        subs = Counter(it.title.split(" - ", 1)[0] for it in its if " - " in (it.title or "") and it.series and it.index is not None)
        for it in its:                                       # "Legend of Drizzt #7: Legacy Of The Drow - The Legacy"
            if " - " in (it.title or "") and it.series and it.index is not None:
                h, rest = it.title.split(" - ", 1)
                if subs[h] >= 2 and len(rest) >= 3 and not looks_like_person(h):
                    it.title = rest
        heads = Counter(it.title.split(" - ", 1)[0] for it in its if " - " in (it.title or "") and not it.series)
        for it in its:                                       # "The Lord of the Rings - The Two Towers"
            if " - " in (it.title or "") and not it.series:
                h, rest = it.title.split(" - ", 1)
                if heads[h] >= 2 and len(h.split()) <= 6 and not looks_like_person(h) and len(rest) >= 3 and \
                        not re.fullmatch(r"(?:book|part|vol(?:ume)?|episode|disc|cd)\s*\d+", rest, re.I):
                    it.series, it.title = h, clean_title(rest, h) or rest
                    known.setdefault(series_key(h), h)
        for it in its:                                       # "When the Bough Breaks (Alex Delaware)"
            m = re.search(r"\s*\(([^()]+)\)\s*$", it.title)
            if m and series_key(m.group(1)) in known and (not it.series or series_key(it.series) == series_key(m.group(1))):
                it.series = known[series_key(m.group(1))]
                it.title = ws(it.title[:m.start()])
            m = re.match(r"^(.+?)\s+-\s+(.+)$", it.title)       # "Jack Reacher - In Too Deep"
            if m and series_key(m.group(1)) in known and (not it.series or series_key(it.series) == series_key(m.group(1))):
                it.series = known[series_key(m.group(1))]
                it.title = clean_title(m.group(2), it.series) or m.group(2)


def drop_author_series(items):
    """'Robert Ludlum [Novels]' -> series 'Robert Ludlum': a series named after the author is no series."""
    for it in items:
        core = ws(re.sub(r"\b(?:novels|books)\s*$", "", COLLECTION_WORDS.sub(" ", it.series or ""), flags=re.I)).strip(" -")
        if it.series and it.authors and (author_key(normalize_author(core or it.series)) in {author_key(a) for a in it.authors}
                                         or (dup_key(it.series) == dup_key(it.title) and it.index is None)):
            it.series = ""
            if not it.from_metadata:
                it.index = None if not it.prefix_index else it.index


def tags_outvote_folder(items):
    """'Alex Cross Audiobooks': when the audio tags of most books under one folder-derived author name
    another person, the folder named a character or series, not the author."""
    groups = defaultdict(list)
    for it in items:
        if it.kind == "audio" and not it.from_metadata and it.author_src in ("layout", "folder", "parent"):
            groups[author_key(it.author)].append(it)
    for ak, its in groups.items():
        votes = Counter()
        for it in its:
            cand = tag_author_cands(it.tags or {}, it.sources[0] if it.sources else "")[0]
            if cand:
                votes[cand[0]] += 1
        if not votes:
            continue
        name, n = votes.most_common(1)[0]
        tagged = sum(votes.values())
        if author_key(name) != ak and n >= 2 and n >= 0.6 * tagged:
            for it in its:
                old = it.author
                it.authors = [name]
                it.author_src = "tag"
                if not it.series and not looks_like_person(old) is False:
                    pass
                if not it.series and difflib.SequenceMatcher(None, old.lower(), name.lower()).ratio() < 0.85:
                    it.series = ws(re.sub(r"\[[^\]]*\]|\{[^}]*\}", " ", old))   # the folder named the series: "Alex Cross"
                it.flags = [f for f in it.flags if not f.startswith(WEAK_AUTHOR_FLAGS) and "may be a series" not in f]
                it.flags.append(f"Author from audio tags (folder said '{old}')")


def split_subtitles(items):
    """'Killing England - The Brutal Struggle for America' -> title 'Killing England',
    subtitle 'The Brutal Struggle for America' (kept in metadata.json / .opf)."""
    for it in items:
        if it.from_metadata or it.subtitle or " - " not in (it.title or "") or not it.authors:
            continue
        left, right = [x.strip() for x in it.title.split(" - ", 1)]
        if not left or not right or looks_like_person(right) or looks_like_person(left):
            continue
        album = dup_key(parse_album((it.tags or {}).get("album", ""), it.authors)["title"]) if it.tags else ""
        if album and album == dup_key(right):
            it.title = right                                 # tags say the right half is the title
            continue
        if album and album == dup_key(left) or len(right.split()) >= 4 or (
                len(right.split()) >= 3 and re.match(r"(?:a|an|the|how|why|what|my|our|his|her|inside|from|on)\b", right, re.I)):
            if not re.search(r"\b(?:part|book|vol(?:ume)?|chapter)\s*\d", right, re.I):
                it.title, it.subtitle = left, right


def _drop_parens(t):
    t2 = ws(re.sub(r"\s*\([^()]*\)|\s*\[[^\]]*\]|\s*\{[^}]*\}", " ", t or "")).strip(" -,;:")
    t2 = ws(re.sub(r"\s*[-,:]?\s*\b(?:read|narrated|performed|narration)\s+by\b.*$|\s*[-,:]?\s*\bnarrated\s*$", "", t2, flags=re.I))
    return t2 or (t or "")


def _drop_author(t, authors, is_series=False):
    """'Piers Anthony. Xanth' -> 'Xanth' ; 'Dear John by Nicholas Sparks' -> 'Dear John'."""
    for a in authors:
        if " " not in a.strip():
            continue
        last = re.escape(a.split()[-1])
        pat = r"[\w.'\s]{0,30}?" + last
        t2 = re.sub(r"^\s*" + pat + r"(?:['\u2019]s)?\s*(?:[.:\-\u2013]\s*" + (r"|\s+(?=[A-Z]))" if is_series else ")"), "", t, flags=re.I) \
            if re.match(r"^\s*" + re.escape(a.split()[0][:1]) + r"[\w.'\s]{0,30}?" + last + r"\b", t, re.I) else t
        t2 = re.sub(r"\s*(?:\s-\s*|\s+by\s+)" + pat + r"\s*$", "", t2, flags=re.I) \
            if re.search(r"(?:\s-|\bby)\s*" + re.escape(a.split()[0][:1]), t2, re.I) else t2
        if t2.strip() and len(t2.strip()) >= 2 and not t2.strip()[:1].islower():
            t = t2.strip()
    return t


_CONNECT = {"and", "of", "the", "a", "an", "in", "to", "on", "for", "with", "from", "at", "by", "or", "&"}
_SERIES_TAIL = re.compile(r"\s+(?:trilogy|duology|series|saga|quartet|cycle|sequence)$", re.I)


def _tidy_title(it):
    """'Star Wars Fate of the Jedi Abyss' (series Fate of the Jedi) -> 'Abyss' ; 'Coruscant Nights II, Street of
    Shadows' -> #2 'Street of Shadows' ; 'Stork Naked full' -> 'Stork Naked'."""
    t = it.title
    fr = it.extra.get("_franchise") or ""
    if fr:
        t = strip_franchise(t, fr)
    t = re.sub(r"\s+(?:full|unabridged|abridged|complete)$", "", t)
    core = _SERIES_TAIL.sub("", it.series or "")
    if fr:
        core = strip_franchise(core, fr)
    if core:
        cw = re.sub(r"^the\s+", "", core, flags=re.I)
        cpat = r"(?:the\s+)?" + r"[\s:,.\-]+".join(re.escape(w) for w in re.split(r"[\s:,.\-]+", cw) if w)
        m = re.match(r"^\s*" + cpat + r"\s+([IVX]{1,4}|\d{1,2})(?:\s*[-:,.]\s*|\s+)(?=[A-Z])(.+)$", t, re.I)
        if m and (m.group(1).isdigit() or m.group(1).upper() == m.group(1)):
            n = to_float(m.group(1)) if m.group(1).isdigit() else float(ROMAN.get(m.group(1).lower(), 0)) or None
            if it.index is None and n:
                it.index = n
            t = m.group(2)
        elif len(cw.split()) >= 2 and cw.split()[0].lower() not in _CONNECT:      # "In Death": "Immortal in Death" stays
            t2 = re.sub(r"^\s*" + cpat + r"\s*(?:[-:,.]\s*|\s+(?=[A-Z0-9]))", "", t, flags=re.I)
            t2 = re.sub(r"[\s,:\-]+" + cpat.replace("(?:the", "(?:[Tt]he") + r"(?:\s*,?\s*(?:[Bb]ook|[Vv]ol\.?|[Vv]olume|#)\s*\d+)?\s*$", "", t2)   # case counts: "Loyalty in Death"
            if len(t2) >= 3 and t2[:1].isupper() and t2 != t and t2.lower() not in ("the", "a", "an") \
                    and t2.split()[0].lower() not in _CONNECT and t2.split()[-1].lower() not in _CONNECT \
                    and not re.fullmatch(r"(?:book|vol\.?|volume|part|no\.?|#)?\s*\d+(?:\.\d+)?", t2, re.I):
                t = t2                                  # never "And The Philosopher's Stone", "The Innocence of", "Book 1"
    if it.series and series_key(t) != series_key(it.series):
        sw, tw = it.series.split(), t.split()
        for k in range(min(len(sw) - 1, len(tw) - 1, 3), 0, -1):
            if [w.lower() for w in tw[-k:]] == [w.lower() for w in sw[:k]] and all(w[:1].isupper() for w in tw[-k:]) and \
                    (k >= 2 or tw[-1] == "The"):
                t = " ".join(tw[:-k])                           # "Dark Force Rising The" (The Thrawn Trilogy)
                break
    return ws(t).strip(" -,:;") or it.title


CATEGORY_NAME = re.compile(r"(?:^|\s)(?:trilogy|duology|series|saga|collection|novelizations?|chronicles|dramas?|"
                           r"dramati[sz]ations?|adventures|stories|read-?alongs?|audiobooks?|books|canon|legends|"
                           r"fan[\s-]*made|excerpts?|extras|bonus|edition|episodes?)$|^(?:ep|episode)\s*\d", re.I)


def split_author_series_words(items):
    """'Isaac Asimov Foundation' (folder 'Isaac Asimov Foundation Audiobooks') -> Isaac Asimov / Foundation, when the
    extra word runs through that shelf's titles ('Foundation', 'Second Foundation', 'Foundation's Edge'...)."""
    shelves = defaultdict(list)
    for it in items:
        if it.authors and not it.from_metadata and it.author_src not in ("tag", "meta"):
            shelves[it.authors[0]].append(it)
    for a, its in shelves.items():
        toks = a.split()
        if len(toks) < 3 or not looks_like_person(" ".join(toks[:2])) or len(its) < 2:
            continue
        rest = " ".join(toks[2:])
        rk = rest.lower()
        if re.fullmatch(r"[A-Z]\.?", toks[0]) or re.fullmatch(r"[A-Z]\.?", toks[1]):
            continue                                     # "N. K. Jemisin" is a whole name
        hits = sum(rk in (it.title or "").lower() or
                   rk in ws(re.sub(r"[._]", " ", os.path.basename(it.sources[0]).lower())).replace(ws(a.lower().replace(".", " ")), " ")
                   for it in its)
        if hits >= max(2, 0.5 * len(its)):
            who = " ".join(toks[:2])
            for it in its:
                it.authors = [who] + it.authors[1:]
                if not it.series:
                    it.series = rest


def demote_folder_authors(items):
    """A folder called 'Fan Made', 'Movie Novelizations' or 'Aftermath Trilogy' is not a writer. A series-like name
    becomes the series; either way the author is unknown (and the book is set aside unless tags name one)."""
    for it in items:
        if not it.authors or it.from_metadata:
            continue
        a = it.authors[0]
        fr = it.extra.get("_franchise") or ""
        junk = bool(CATEGORY_NAME.search(a) or GENERIC_DIR.fullmatch(a) or (fr and series_key(a) == series_key(fr)))
        if not junk:
            continue
        if it.author_src in ("tag", "meta") and not (GENERIC_DIR.fullmatch(a) or (fr and series_key(a) == series_key(fr))):
            continue
        if not it.series and re.search(r"(?:trilogy|duology|series|saga|chronicles)$", a, re.I):
            it.series = a
        it.authors = it.authors[1:]
        it.author_src = ""
        if not it.authors:
            it.flags.append("Author unknown")


def strip_code_prefix(items):
    """Siblings whose titles all start with a 3-4 digit code: 'L Ron Hubbard - 0803 Branded Outlaw' ->
    'Branded Outlaw'; '000 Encounter', '001 Pilgrimage To Hell' in a Deathlands folder -> Deathlands #0, #1."""
    by_dir = defaultdict(list)
    for it in items:
        m = re.match(r"^(\d{3,4})\s+(?=[A-Z])(.{3,})$", it.title or "")
        if m and not re.fullmatch(r"(?:18|19|20)\d{2}", m.group(1)):
            by_dir[(os.path.dirname(it.sources[0]) if len(it.sources) == 1 else it.src_dir, len(m.group(1)))].append((it, m))
    for (_, w), lst in by_dir.items():
        if len(lst) < 2:
            continue
        for it, m in lst:
            it.title = m.group(2)
            if it.series and it.index is None:
                it.index = to_float(m.group(1))
    # "1998 01 Fear Nothing", and year-prefixed titles among year-prefixed siblings ("2017 The Bone Farm")
    def year_dir(x):
        d = os.path.dirname(x.sources[0]) if x.sources else ""
        while d and os.path.dirname(d) != d:
            if re.match(r"^(?:18|19|20)\d{2}\b", os.path.basename(d)):
                return d
            d = os.path.dirname(d)
        return ""
    ydirs = defaultdict(set)
    for x in items:
        yd = year_dir(x)
        if yd:
            ydirs[os.path.dirname(yd)].add(yd)
    sib = defaultdict(list)
    for it in items:
        m = re.match(r"^((?:18|19|20)\d{2})\s+(?:(0\d|\d)\s+)?(?=[A-Z(])(.{3,})$", it.title or "")
        if m:
            sib[os.path.dirname(year_dir(it) or it.src_dir or os.path.dirname(it.sources[0]))].append((it, m))
    for d, lst in sib.items():
        yeared = len(ydirs.get(d, ()))
        for it, m in lst:
            if m.group(2) or yeared >= 2:
                it.year = it.year or m.group(1)
                it.title = m.group(3)
                if m.group(2) and it.series and it.index is None:
                    it.index = to_float(m.group(2))
    # "Carnage Four Horsemen, Book 1", "Chaos Four Horsemen, Book 2": the shared tail is the series
    by_dir = defaultdict(list)
    for it in items:
        if it.series and it.index is not None and len(it.series.split()) >= 2:
            by_dir[os.path.dirname(it.sources[0]) if len(it.sources) == 1 else os.path.dirname(it.src_dir)].append(it)
    for d, lst in by_dir.items():
        if len(lst) < 2:
            continue
        rev = [list(reversed(x.series.split())) for x in lst]
        tail = []
        for words in zip(*rev):
            if len({w.lower() for w in words}) != 1:
                break
            tail.append(words[0])
        if len(tail) >= 2 and all(len(x.series.split()) > len(tail) for x in lst) and \
                len({x.series.lower() for x in lst}) == len(lst):
            ser = " ".join(reversed(tail))
            for x in lst:
                head = ws(x.series[:len(x.series) - len(ser)])
                if dup_key(x.title).startswith(dup_key(x.series)) or dup_key(x.title) == dup_key(head):
                    x.title = head
                x.series = ser
    # numbered files in a numbered-range folder: "Deathlands 062-082 @ 320kbps/063 Devil Riders (Scorpion God #1).mp3"
    by_dir = defaultdict(list)
    for it in items:
        if len(it.sources) == 1:
            m = re.match(r"^(\d{2,4})\s+(?=[A-Za-z])", os.path.splitext(os.path.basename(it.sources[0]))[0])
            if m and not re.fullmatch(r"(?:18|19|20)\d{2}", m.group(1)):
                by_dir[os.path.dirname(it.sources[0])].append((it, to_float(m.group(1))))
    for d, lst in by_dir.items():
        raw = clean_dir_name(os.path.basename(d))
        ser = strip_range(raw)
        if len(lst) < 3 or ser == raw or not ser or looks_like_person(ser):
            continue
        for it, n in lst:
            if it.series and series_key(it.series) != series_key(ser):
                it.flags.append(f"Sub-series '{it.series}' dropped for the folder's series '{ser}'")
            it.series, it.index = ser, n


def drop_book_as_series(items):
    """'Cat's Cradle' is a book of this author, so it can't also be the series of a 'Sample.mp3' beside it, nor
    'Galapagos' the series of the 'Bluebeard' folder inside it."""
    def home(x):
        return os.path.normcase(x.src_dir or os.path.dirname(x.sources[0]))
    titles = defaultdict(set)
    for it in items:
        if it.authors and it.index is None and not it.series:
            titles[(author_key(it.authors[0]), series_key(it.title))].add(home(it))
    for it in items:
        if it.series and it.index is None and it.authors:
            dirs = titles.get((author_key(it.authors[0]), series_key(it.series)), set())
            h = home(it)
            if any(h == d or os.path.dirname(h) == d or h.startswith(d + os.sep) for d in dirs):
                it.series = ""                           # the book is right here, or in the folder above


def format_initials(items):
    """Every author (and narrator) written the same way: "J. K. Rowling", "James S. A. Corey".
    Nothing in brackets is kept in titles, series or names; the author's name is never part of a title or series."""
    for it in items:
        it.authors = list(dict.fromkeys(norm_initials(_drop_parens(ws(a))) for a in it.authors if a))
        if it.series:
            it.series = strip_range(clean_dir_name(it.series)) or it.series
            if it.series.islower() and len(it.series) > 3:
                it.series = " ".join(w if w in _CONNECT and i else w[:1].upper() + w[1:] for i, w in enumerate(it.series.split()))
            it.series = _drop_author(_drop_parens(it.series), it.authors, True)
            if it.authors and (author_key(normalize_author(it.series)) in {author_key(a) for a in it.authors} or
                               any(difflib.SequenceMatcher(None, it.series.lower(), a.lower()).ratio() >= 0.88 for a in it.authors)):
                it.series = ""                                  # "Nicholas Spark AUDIObooks" is the author, misspelt
        if it.title:
            it.title = _drop_author(_drop_parens(it.title), it.authors) or it.title
            it.title = _tidy_title(it)
            if it.title.islower() and len(it.title) > 3:
                it.title = " ".join(w if w in _CONNECT and i else w[:1].upper() + w[1:] for i, w in enumerate(it.title.split()))
            if it.series and it.index is None and CODE_TITLE.fullmatch(it.title) and len(it.title) <= 12 and len(it.sources) > 1:
                it.title, it.series = it.series, ""
        if it.narrator:
            it.narrator = ", ".join(norm_initials(ws(n)) for n in it.narrator.split(","))


def orient_by_siblings(items):
    """'Red Mars - Kim Stanley Robinson' among 'Dune - Frank Herbert', 'Eon - Greg Bear'...: both halves could be
    names, so follow the order the sibling folders clearly use."""
    personish = lambda x: looks_like_person(x) or bool(re.fullmatch(r"[A-Z][a-z'\u2019]+\s*(?:&|and)\s*[A-Z][a-z'\u2019]+", x or ""))
    groups = defaultdict(list)
    for it in items:
        if it.kind == "audio" and not it.from_metadata and it.name_parts and len(it.name_parts) == 2 and it.sources:
            groups[os.path.dirname(os.path.dirname(it.sources[0]))].append(it)
    for _, its in groups.items():
        votes = Counter()
        for it in its:
            l, r = it.name_parts
            if personish(l) != personish(r):
                votes["R" if personish(r) else "L"] += 1
        if not votes:
            continue
        side, n = votes.most_common(1)[0]
        if n < 3 or n < 0.8 * sum(votes.values()):
            continue
        for it in its:
            l, r = it.name_parts
            who, what = (r, l) if side == "R" else (l, r)
            above = os.path.dirname(os.path.dirname(it.sources[0])).lower()
            own = os.path.basename(os.path.dirname(it.sources[0]))
            if group_key(l) not in group_key(own):           # loose files: their folder is "above" too
                above += os.sep + own.lower()
            if it.author and re.search(r"(?<![a-z])" + re.escape(it.author.lower()) + r"(?![a-z])", above):
                continue                                 # "Bill O'Reilly Audiobooks\Killing England - ... By Bill O'Reilly"
            if personish(who) and author_key(normalize_author(split_authors(who)[0])) != author_key(it.author):
                old = it.author
                it.authors = split_authors(who)
                it.title = clean_title(what, it.series) or what
                it.flags = [f for f in it.flags if not f.startswith(WEAK_AUTHOR_FLAGS)]
                it.flags.append(f"Author/title order taken from the sibling folders (was '{old}')")


def fix_orientation(items):
    """'Dark Horse - Gregg Hurwitz': if the other half of the name is an author we see on other books
    (and the current pick isn't), swap author and title."""
    counts = Counter(author_key(a) for it in items for a in it.authors)
    for it in items:
        if not it.name_parts or it.from_metadata or not it.authors or counts[author_key(it.author)] > 1:
            continue
        for i, part in enumerate(it.name_parts):
            cand = split_authors(part)
            if cand and author_key(cand[0]) != author_key(it.author) and counts[author_key(cand[0])] >= 2 and \
                    (looks_like_person(cand[0]) or not looks_like_person(it.author)) and not CATEGORY_NAME.search(cand[0]) \
                    and not GENERIC_DIR.fullmatch(cand[0]):
                old = it.author
                rest = [p for j, p in enumerate(it.name_parts) if j != i and not re.search(r"\s\d{1,3}(?:\.\d+)?$", p)]
                counts[author_key(old)] -= 1
                counts[author_key(cand[0])] += 1
                it.authors = cand
                it.title = clean_title(" - ".join(rest), it.series) or it.title
                it.flags.append(f"Author/title swapped (was '{old}') to match your other books")
                break


def merge_series_by_author(items):
    """'An Orphan X Novel' + 'Orphan X', 'Mistborn' + 'The Mistborn Saga' -> one name per author."""
    groups = defaultdict(lambda: defaultdict(Counter))
    for it in items:
        if it.series and it.authors and it.author != "Unknown Author":      # no author: nothing ties the series together
            groups[author_key(it.author)][series_key(it.series)][it.series] += 1
    # "Matt Scudder" and "Matthew Scudder" -> one series (same first letter + same last word)
    for ak, keys in groups.items():
        by_ak = defaultdict(list)
        for k, names in keys.items():
            nm = _SERIES_TAIL.sub("", re.sub(r"^the\s+", "", next(iter(names)), flags=re.I))
            if len(nm.split()) >= 2:
                by_ak[(nm.split()[0][:3].lower(), author_key(nm))].append(k)   # "Matt"/"Matthew", not "Tory"/"Temperance"
        for same in by_ak.values():
            for k in same[1:]:
                if k in keys and same[0] in keys:
                    keys[same[0]].update(keys.pop(k))
    # "Rackley" and "Tim Rackley" for the same author -> one series key
    for ak, keys in groups.items():
        for k in sorted(list(keys), key=len):
            for k2 in list(keys):
                if k2 != k and len(k) >= 5 and k in keys and k2 in keys and (k2.endswith(k) or k2.startswith(k)) and \
                        not re.fullmatch(r"(?:the)?(?:chronicles?|legends?|tales|saga|trilogy|series|books|novels|stories|"
                                         r"adventures?|mysteries|cycle|quartet|preludes?|collection)", k):
                    keys[k2].update(keys.pop(k))
                    break
    remap = {}
    for ak, keys in groups.items():
        for k2, names in keys.items():
            for nm in names:
                remap[(ak, series_key(nm))] = k2
    for it in items:
        if not it.series or not it.authors or it.author == "Unknown Author":
            continue
        ak = author_key(it.author)
        names = groups[ak][remap.get((ak, series_key(it.series)), series_key(it.series))]
        if len(names) > 1:
            padded = lambda nm: re.sub(r"[^a-z0-9]", "", nm.lower()) != series_key(nm)   # "An Orphan X Novel"
            best = sorted(names.items(), key=lambda kv: (-kv[1], padded(kv[0]), -len(kv[0])))[0][0]
            if best != it.series:
                it.flags.append(f"Series merged: '{it.series}' -> '{best}'")
                it.series = best


def merge_split_books(items):
    """Parts of one book spread over two folders (6-8 of 13 here, 9 and 11 of 13 there) -> one book."""
    groups = defaultdict(list)
    for it in items:
        if it.kind == "audio" and it.part_nums and not it.from_metadata:
            groups[(author_key(it.author), re.sub(r"[^a-z0-9]", "", it.title.lower()))].append(it)
    for grp in groups.values():
        if len(grp) < 2:
            continue
        seen = set()
        if any(n is None for it in grp for n in it.part_nums):
            continue                                        # un-numbered parts can't be joined safely
        if any(n in seen or seen.add(n) for it in grp for n in it.part_nums):
            singles = [it for it in grp if len(it.sources) == 1]      # one-track folders from an earlier run
            seen = set()
            if len(singles) < 2 or any(n in seen or seen.add(n) for it in singles for n in it.part_nums):
                continue                                    # overlapping parts -> real duplicates, leave to mark_duplicates
            grp = singles
        main = grp[0]
        pairs = sorted([(n, f) for it in grp for n, f in zip(it.part_nums, it.sources)],
                       key=lambda x: (x[0] if x[0] is not None else 1e9, natural_key(os.path.basename(x[1]))))
        main.sources, main.part_nums = [f for _, f in pairs], [n for n, _ in pairs]
        main.size = sum(it.size for it in grp)
        totals = [int(m.group(1)) for it in grp for fl in it.flags for m in [re.search(r"\(of (\d+)\)", fl)] if m]
        hi = max(totals) if totals else int(max(n for n in main.part_nums if n is not None))
        have = {int(n) for n in main.part_nums if n is not None}
        main.flags = [f for f in main.flags if not f.startswith(("Missing parts", "Split from"))]
        missing = [n for n in range(1, hi + 1) if n not in have]
        if missing:
            main.flags.append("Missing parts: " + ", ".join(map(str, missing)) + (f" (of {hi})" if totals else ""))
        main.flags.append(f"Joined parts from {len(grp)} folders")
        for other in grp[1:]:
            items.remove(other)


_PART_TAIL = re.compile(r"\s*(?:[\[(]\s*(?:part\s*)?\d{1,2}(?:\s*(?:of|-)\s*\d{1,2})?\s*[\])]|\b(?:part|pt)\s*\d{1,2}(?:\s*of\s*\d{1,2})?|"
                        r"\b\d{1,2}\s*of\s*\d{1,2}|\s\d{1,2})\s*$", re.I)


_PART_ANY = re.compile(r"\s*(?:\bBook\s*)?[\[(]\s*(?:part\s*)?\d{1,2}\s*of\s*\d{1,2}\s*[\])]|\s*\b(?:part|pt)\s*\d{1,2}(?:\s*of\s*\d{1,2})?\b|"
                       r"\s*\b\d{1,2}\s*of\s*\d{1,2}\b|(?<=\[\d\d)-\d{1,2}(?=\])|\s*[\[(]\d{1,2}[\])]\s*$|\s+\d{1,2}\s*$", re.I)


def merge_part_folders(items):
    """One book released in parts, each part in its own folder or file: 'The Way Of Kings [01]' ... '[05]',
    'The Stone Wolves 1 of 2' / '2 of 2', 'Red Rising (Part 1 of 2).m4b' / '(Part 2 of 2).m4b',
    'The Way Of The Wolf 01' / '02' -> one book, parts in order."""
    def unit(it):
        if len(it.sources) == 1:
            d = os.path.dirname(it.sources[0])
            if _PART_ANY.search(os.path.basename(d)) and sum(os.path.dirname(x.sources[0]) == d for x in items if x.sources) == 1:
                return os.path.basename(d), os.path.dirname(d)   # "...The Stone Wolves 1 of 2/GFLSTONEWOLVES01.m4b"
            return os.path.splitext(os.path.basename(it.sources[0]))[0], d
        return os.path.basename(it.src_dir), os.path.dirname(it.src_dir)
    groups = defaultdict(list)
    for it in items:
        if it.kind != "audio" or it.from_metadata or not it.authors:
            continue
        name, parent = unit(it)
        base = ws(_PART_ANY.sub(" ", name))
        if base == ws(name) or len(base) < 3:
            continue
        groups[(parent, author_key(it.author), dup_key(ws(_PART_ANY.sub(" ", it.title)) or it.title), it.index, base.lower())].append((it, name))
    for key, grp in groups.items():
        if len(grp) < 2 or len({n for _, n in grp}) < len(grp):
            continue
        grp.sort(key=lambda x: natural_key(x[1]))
        main = grp[0][0]
        main.sources = [f for it, _ in grp for f in it.sources]
        main.size = sum(it.size for it, _ in grp)
        main.part_nums = [None] * len(main.sources)
        main.flags = [f for f in main.flags if not f.startswith(("Missing parts", "Duplicate"))]
        main.flags.append(f"Joined {len(grp)} parts of one book")
        main.title = ws(_PART_ANY.sub(" ", main.title)) or main.title
        fm = re.match(r"^(\d{1,3})\s*[-.]\s+(.+)$", os.path.basename(os.path.dirname(main.sources[0])))
        if main.index is None and main.series and fm and dup_key(fm.group(2)) == dup_key(main.title):
            main.index = to_float(fm.group(1))           # "01 - Red Rising/Red Rising (Part 1 of 2).m4b"
        for it, _ in grp[1:]:
            items.remove(it)


FORMAT_RANK = [".epub", ".azw3", ".kfx", ".azw", ".mobi", ".fb2", ".pdf", ".djvu", ".lit", ".cbz", ".cbr"]


def title_key(t):
    return re.sub(r"[^a-z0-9]", "", (t or "").lower())


def sync_formats(items):
    """EPUB / Kindle / PDF copies of one book: share series + number, and fix cut-off titles
    ('The Intern: An Orphan X Short S' -> 'The Intern')."""
    by_author = defaultdict(list)
    for it in items:
        if it.kind == "ebook":
            by_author[author_key(it.author)].append(it)
    for grp in by_author.values():
        titles = sorted({it.title for it in grp}, key=len)
        for it in grp:
            for t in titles:
                if len(t) >= 4 and t != it.title and it.title.lower().startswith(t.lower()) \
                        and re.match(r"^\s*[:\-(]", it.title[len(t):]):
                    it.title = t
                    break
        books = defaultdict(list)
        for it in grp:
            books[dup_key(it.title)].append(it)
        for copies in books.values():
            if len({c.title for c in copies}) > 1:          # "Dont Look Back" / "Don't Look Back" -> one spelling
                best_t = sorted(copies, key=lambda c: (c.ext != ".epub" or not c.epub_opf, -sum(ch in "'\u2019:,-" for ch in c.title), -len(c.title)))[0].title
                for c in copies:
                    c.title = best_t
            src = next((c for c in copies if c.series and c.index is not None), None) or next((c for c in copies if c.series), None)
            if not src:
                continue
            for c in copies:
                if not c.series or (c.series == src.series and c.index is None):
                    c.series, c.index = src.series, src.index if c.index is None else c.index
                if not c.year and src.year:
                    c.year = src.year


def dup_key(title):
    """Same book despite small differences: 'The Dark Tower' = 'Dark Tower', '&' = 'and', punctuation, case."""
    t = the_fix(ws(title or "")).lower().replace("&", " and ")
    t = re.sub(r"^(?:the|a|an)\s+", "", ws(t))
    t = re.sub(r"\b(?:unabridged|abridged|a novel|novel)\b", " ", t)
    return re.sub(r"[^a-z0-9]", "", t)


def copy_quality(it):
    """Higher is better: complete > incomplete, rich metadata, fewer problems, single m4b, then size."""
    incomplete = any(f.startswith(("Missing", "Runtime short")) for f in it.flags)
    fmt = 0
    if it.kind == "audio":
        exts = {os.path.splitext(f)[1].lower() for f in it.sources}
        fmt = 2 if exts <= {".m4b"} else 1 if exts <= {".m4b", ".m4a"} else 0
    else:
        fmt = -(FORMAT_RANK.index(it.ext) if it.ext in FORMAT_RANK else 99)
    return (0 if incomplete else 1, 1 if it.from_metadata else 0, 1 if it.series else 0, fmt, it.size)


def why_kept(best, other):
    qb, qo = copy_quality(best), copy_quality(other)
    if qb[0] != qo[0]:
        return "kept the complete copy"
    if qb[1] != qo[1]:
        return "kept the copy with full metadata"
    if best.kind == "audio" and qb[3] != qo[3]:
        return "kept the single-file M4B copy"
    return "kept the larger copy"


def mark_duplicates(items, best_format_only=False):
    if best_format_only:
        books = defaultdict(list)
        for it in items:
            if it.kind == "ebook":
                books[(author_key(it.author), dup_key(it.title))].append(it)
        for copies in books.values():
            exts = {c.ext for c in copies}
            if len(exts) < 2:
                continue
            best = min(exts, key=lambda e: FORMAT_RANK.index(e) if e in FORMAT_RANK else 99)
            for c in copies:
                if c.ext != best:
                    c.include = False
                    c.status = "other format"
                    c.flags.append(f"Also have {best.upper()[1:]} - skipped this {c.ext.upper()[1:]} copy")
    def drama(it):
        return bool(re.search(r"\bBBC\b|radio\s*drama|dramati[sz]|full\s*cast|saturday\s+play|audio\s*play",
                              " ".join(it.sources[:1]) + " " + (it.src_dir or ""), re.I))
    groups = defaultdict(list)
    for it in items:
        if not it.include:
            continue
        key = (it.kind, author_key(it.author), dup_key(it.title), it.ext if it.kind == "ebook" else "",
               drama(it) if it.kind == "audio" else False)
        groups[key].append(it)
    plain = {k[:4]: grp for k, grp in groups.items() if not k[4]}
    for k, grp in groups.items():
        if k[4] and k[:4] in plain:                       # both a reading and a radio drama of the same book
            ref = next((x for x in plain[k[:4]] if x.index is not None), plain[k[:4]][0])
            for g in grp:
                if g.index is None and ref.index is not None and (not g.series or series_key(g.series) == series_key(ref.series)):
                    g.series, g.index = ref.series, ref.index
                if not re.search(r"\b(?:BBC|drama|dramati[sz]ed)\b", g.title, re.I):
                    g.title = f"{g.title} - {'BBC' if re.search(r'BBC', ' '.join(g.sources[:1]) + (g.src_dir or '')) else 'Dramatized'}"
                    g.flags.append("Radio drama kept apart from the full reading")
    def split_true_copies(grp):
        """Same name is not enough: different book numbers, or different numbered files side by side in one
        folder ("Xanth" #23 / #24, "Part 3" / "Part 4") are different books, not copies."""
        by_idx = defaultdict(list)
        for g in grp:
            by_idx[g.index].append(g)
        nums = [k for k in by_idx if k is not None]
        if len(nums) == 1 and None in by_idx:
            by_idx[nums[0]] += by_idx.pop(None)
        out = []
        for sub in by_idx.values():
            by_dir = defaultdict(list)
            for g in sub:
                by_dir[os.path.normcase(os.path.dirname(g.sources[0])) if g.sources else ""].append(g)
            loose = []
            for d, gs in by_dir.items():
                sigs = {tuple(re.findall(r"\d+", re.sub(r"\([^)]*\)|\{[^}]*\}|\[[^\]]*\]|\b\d+\s*k(?:bps)?\b|\b\d{1,2}[.:]\d{2}[.:]\d{2}\b|\b\d+(?:\.\d+)?\s*mb\b",
                                                    " ", os.path.splitext(os.path.basename(g.sources[0]))[0], flags=re.I)))
                        if g.sources else () for g in gs}
                if len(gs) > 1 and len(sigs) == len(gs):
                    out += [[g] for g in gs]                 # numbered files in one folder: separate parts/books
                else:
                    loose += gs
            if loose:
                out.append(loose)
        return out
    groups = {i: g2 for i, g2 in enumerate(g for grp in groups.values() for g in split_true_copies(grp))}
    for grp in groups.values():
        if len(grp) > 1:
            src = next((g for g in grp if g.series and g.index is not None), None)
            if src:
                for g in grp:
                    if g.index is None:
                        g.series, g.index = src.series, src.index
            grp.sort(key=copy_quality, reverse=True)
            best = grp[0]
            for d in grp[1:]:
                d.include = False
                d.status = "duplicate"
                d.dup_of = best
                d.flags.append(f"Duplicate ({why_kept(best, d)}): {disp(best.sources[0])}")
            best.flags.append(f"Best of {len(grp)} copies")
    # possible duplicates: same author, one title is the other plus a subtitle ("Hackers" / "Hackers - Heroes of...")
    by_author = defaultdict(list)
    for it in items:
        if it.include:
            by_author[(it.kind, author_key(it.author))].append(it)
    for grp in by_author.values():
        if len(grp) < 2 or len(grp) > 400:
            continue
        for a_ in grp:
            for b_ in grp:
                if a_ is b_ or not a_.include or not b_.include or len(a_.title) >= len(b_.title):
                    continue
                if a_.kind == "ebook" and a_.ext != b_.ext:
                    continue
                short, long_ = a_.title.lower(), b_.title.lower()
                if len(short) >= 4 and long_.startswith(short) and re.match(r"^\s*[:\-\u2013(]", long_[len(short):]):
                    if not any(f.startswith("Possible duplicate") for f in b_.flags):
                        b_.flags.append(f"Possible duplicate of '{a_.title}' - check")


AUDIBLE_HOSTS = {"US": "api.audible.com", "UK": "api.audible.co.uk", "CA": "api.audible.ca", "AU": "api.audible.com.au",
                 "DE": "api.audible.de", "FR": "api.audible.fr", "IT": "api.audible.it", "ES": "api.audible.es", "IN": "api.audible.in"}
AUDIBLE_GROUPS = "contributors,product_desc,product_attrs,product_extended_attrs,series,media,category_ladders"
_AUDIBLE_CACHE = {}


def audible_search(title, author, region="US", fetch=None):
    """Audible's public catalog search (the one Audiobookshelf uses). Returns a list of product dicts."""
    import json
    import urllib.parse
    import urllib.request
    key = (dup_key(title), author_key(author or ""), region)
    if key in _AUDIBLE_CACHE:
        return _AUDIBLE_CACHE[key]
    q = {"title": title, "num_results": "10", "products_sort_by": "Relevance", "response_groups": AUDIBLE_GROUPS}
    if author:
        q["author"] = author
    url = f"https://{AUDIBLE_HOSTS.get(region, 'api.audible.com')}/1.0/catalog/products?" + urllib.parse.urlencode(q)
    if fetch is None:
        def fetch(u):
            req = urllib.request.Request(u, headers={"User-Agent": f"ShelfSweeper/{APP_VERSION}"})
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.read().decode("utf-8", "replace")
    try:
        prods = json.loads(fetch(url)).get("products") or []
    except Exception:
        prods = None                                     # network trouble: try again next time
    if prods is not None:
        _AUDIBLE_CACHE[key] = prods
    return prods or []


def audible_best(it, prods):
    """The product that is clearly this book: same author, near-identical title. None when unsure."""
    want = dup_key(it.title)
    keys = {author_key(a) for a in it.authors}
    best, best_r = None, 0.0
    for p_ in prods:
        names = [a.get("name", "") for a in p_.get("authors") or []]
        if keys and not any(author_key(normalize_author(n)) in keys for n in names):
            continue
        t = dup_key(re.sub(r"\s*\([^)]*\)\s*$", "", p_.get("title") or ""))
        r = difflib.SequenceMatcher(None, want, t).ratio() if t else 0
        if t and (t.startswith(want) or want.startswith(t)) and min(len(t), len(want)) >= 4:
            r = max(r, 0.92)
        if r > best_r:
            best, best_r = p_, r
    return best if best_r >= 0.88 else None


def audible_lookup(items, region="US", log=print, cancel=None, fetch=None):
    """Option 'Audible lookup': fill in series + number, narrator, year, publisher, ASIN, description and
    genres from Audible for every audiobook it matches with confidence. Names already found are kept;
    only gaps are filled (a missing book number, an empty series...)."""
    todo = [it for it in items if it.kind == "audio" and it.include and it.authors and it.title
            and not it.from_metadata and not (it.extra.get("asin") and it.series and it.index is not None)]
    done = 0
    for n, it in enumerate(todo, 1):
        if cancel is not None and cancel.is_set():
            break
        prods = audible_search(it.title, it.author, region, fetch)
        p_ = audible_best(it, prods)
        if not p_:
            continue
        done += 1
        sers = p_.get("series") or []
        ser = None
        if sers:
            ser = next((x for x in sers if it.series and series_key(x.get("title", "")) == series_key(it.series)), sers[0])
        if ser and ser.get("title"):
            st = _drop_author(_drop_parens(ser["title"]), it.authors, True)
            if GENRE_SERIES.search(st) and re.search(r"short\s+stor|collection|fiction|genre", st, re.I) or \
                    series_key(st) == series_key(it.title):
                ser = None                                   # "Western Short Stories Collection", "Innocence" (1 book)
            else:
                ser = dict(ser, title=st)
        if ser and ser.get("title"):
            seq = to_float(re.sub(r"[^\d.]", "", str(ser.get("sequence") or "")) or None)
            if not it.series:
                it.series = _drop_parens(ser["title"])
                it.flags.append("Series from Audible")
            if it.index is None and seq is not None and series_key(ser["title"]) == series_key(it.series):
                it.index = seq
        nar = ", ".join(x.get("name", "") for x in p_.get("narrators") or [] if x.get("name"))
        if nar and not it.narrator:
            it.narrator = nar
        y = re.match(r"((?:18|19|20)\d{2})", p_.get("release_date") or "")
        if y and not it.year:
            it.year = y.group(1)
        it.extra["asin"] = it.extra.get("asin") or p_.get("asin", "")
        if p_.get("publisher_name"):
            it.extra.setdefault("publisher", p_["publisher_name"])
        desc = p_.get("publisher_summary") or p_.get("merchandising_summary") or ""
        if desc:
            it.extra.setdefault("description", ws(re.sub(r"<[^>]+>", " ", desc))[:4000])
        if p_.get("subtitle") and not it.subtitle:
            it.subtitle = _drop_parens(p_["subtitle"])
        genres = [c.get("name") for lad in p_.get("category_ladders") or [] for c in (lad.get("ladder") or [])[:1] if c.get("name")]
        if genres and not it.extra.get("genres"):
            it.extra["genres"] = list(dict.fromkeys(genres))
        it.flags.append(f"Audible match {it.extra['asin']}")
        if n % 25 == 0:
            log(f"  Audible: {n} of {len(todo)} looked up")
    log(f"Audible lookup: matched {done} of {len(todo)} books")


def mark_already_in_library(items, dest, mode, log=print, cancel=None):
    """Books already present in the destination library (from earlier runs, under any folder naming)."""
    if not dest or not os.path.isdir(long_path(dest)):
        return
    cancel = cancel or threading.Event()
    root = long_path(os.path.abspath(dest), force=True)
    LIBRARY_ROOTS.add(os.path.normcase(os.path.normpath(root)))
    have = {}
    try:
        if mode == "audio":
            existing = scan_audio_tree(root, set(), lambda m: None, cancel, check_runtime=False, skip_non_book=False)
        else:
            existing = []
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if not skip_dir_name(d)]
                for f in filenames:
                    if os.path.splitext(f)[1].lower() in EBOOK_EXT:
                        try:
                            existing.append(scan_ebook(os.path.join(dirpath, f)))
                        except Exception:
                            pass
        canonicalize_authors(existing)
    except Exception as e:
        log(f"Note: couldn't check the destination for existing books ({e})")
        return
    for ex in existing:
        have.setdefault((author_key(ex.author), dup_key(ex.title), ex.ext if ex.kind == "ebook" else ""), ex)
    n = 0
    for it in items:
        ex = have.get((author_key(it.author), dup_key(it.title), it.ext if it.kind == "ebook" else ""))
        if ex and it.include:
            it.include = False
            it.status = "already in library"
            it.flags.append(f"Already in your library: {disp(os.path.dirname(ex.sources[0]))}")
            n += 1
    if n:
        log(f"{n} book(s) are already in the destination library - left unticked.")


CRITICAL_FLAGS = ("Author unknown", "Author guessed", "Title unknown", "Check author/title order", "may be a series")


def needs_review(it):
    return any(any(c in f for c in CRITICAL_FLAGS) for f in it.flags)


def hold_back_uncertain(items):
    """Keep the library clean: books whose author/title is uncertain are left unticked until you fix or tick them."""
    shelf = Counter(author_key(it.author) for it in items if it.authors)
    for it in items:
        if not (it.include and needs_review(it)):
            continue
        crit = [f for f in it.flags if any(c in f for c in CRITICAL_FLAGS)]
        # an author folder holding several books is an author, not a guess worth stopping for
        if all(f.startswith("Author guessed") and "may be a series" not in f for f in crit) \
                and looks_like_person(it.author) \
                and (shelf[author_key(it.author)] >= 2 or (it.series and it.index is not None)):   # Author\Series\N Title
            continue
        it.include = False
        it.status = "held for review"


CANT_TITLE = re.compile(r"(?:the\s+)?(?:side\s*[ab12]?|sides?\s*\d|chapters?|samples?|bonus(?:\s+track)?|dramati[sz](?:ation|ed)|"
                        r"intro|outro|prologue|epilogue|part\s+(?:one|two|three|four|five|six|seven|eight|nine|ten|\d+)|"
                        r"dis[ck]\s*\d*|cd\s*\d*|track\s*\d*|tape\s*\d*|untitled|unknown|audio(?:\s*book)?|"
                        r"the making of|behind the scenes|free excerpt.*|excerpt|trailer|preview|interview|credits|"
                        r".*\buncompleted\b.*|.*\bread-?along\b.*|.*\bsides?\s*[ab12]|(?-i:.*\b[A-Z]{2,5}-[AB])|.*\bh[öo]rspiel\b.*|"
                        r".*\b(?:19|20)\d{2}-\d{2}-\d{2}\b.*)", re.I)
CODE_TITLE = re.compile(r"[A-Z]{2,5}(?:\s*-\s*[A-Z]{1,5})*(?:\s+[A-Za-z]{1,3})?(?:[\s-]+[a-zA-Z]?\d*)?")   # "ANH", "KV - CC Ch", "RTOJ"


def cant_sort_reason(it):
    """Why this book can't be given a proper Author / Series / Title, or '' when it can. A missing author alone
    is fixable (the book is only held); a folder name for an author, a title that is really a track, side or
    fragment, or a doubtful author together with a doubtful title is not."""
    if it.from_metadata:
        return ""
    a = it.authors[0] if it.authors and it.author != "Unknown Author" else ""
    tagged = it.author_src in ("tag", "meta")
    if a and (CATEGORY_NAME.search(a) or GENERIC_DIR.fullmatch(a) or re.search(r"\d|\s-\s", a)):
        return f"'{a}' is a folder name, not an author"
    t = (it.title or "").strip()
    if not re.search(r"[^\W_]", t):
        return "no title found"
    if CANT_TITLE.fullmatch(t) or FRONT_MATTER.fullmatch(t) or (CODE_TITLE.fullmatch(t) and " - " in t):
        return f"'{t}' is part of a book, not a title"
    if t[:1].islower() or t[:1] in ")]-,.;" or t.count("(") != t.count(")"):
        return f"title '{t}' looks cut off"
    segs = [x.strip() for x in t.split(",")]
    if len(segs) >= 2 and any(x.split() and x.split()[-1].lower() in _CONNECT - {"or", "&"} for x in segs[:-1]):
        return f"title '{t}' is jumbled"                  # "Planet of the, Hoojibs": underscores read as commas
    if a and (series_key(t) == series_key(a) or (it.series and series_key(it.series) == series_key(a))):
        return "author and title/series are the same"
    weak_a = not a or (not tagged and not looks_like_person(a))
    weak_t = bool(len(t) <= 2 or re.search(r"\s[A-D]$", t) or series_key(t) == series_key(it.extra.get("_franchise") or "-") or WEAK_TITLE.fullmatch(t) or (CODE_TITLE.fullmatch(t) and len(t) <= 5)
                  or (it.series and series_key(t) == series_key(it.series) and it.index is None))
    if weak_a and weak_t:
        return (f"'{a}' doesn't look like an author" if a else "no author") + f" and '{t}' doesn't look like a title"
    if it.series and series_key(it.title) == series_key(it.series) and it.index is None and \
            re.search(r"\b(?:vol|volume|book|part)\.?\s*\d", " ".join(os.path.basename(os.path.dirname(f)) for f in it.sources[:1]), re.I):
        return "only the series name was found, not the book's title"
    return ""


def set_aside_unsortable(items):
    """Books that can't be named Author / Series / Title with any confidence are left out and marked "can't sort",
    so they stand apart from books merely held for a check. Tick one to copy it anyway."""
    n = 0
    for it in items:
        if it.status.startswith(("duplicate", "other format", "already")) or (not it.include and not it.status.startswith("held")):
            continue
        why = cant_sort_reason(it)
        if not why and it.include and it.authors and it.author_src not in ("tag", "meta") and not it.from_metadata \
                and not looks_like_person(it.authors[0]):
            it.include = False
            it.status = "held for review"
            it.flags.append(f"'{it.authors[0]}' doesn't look like a person's name - please check the author")
            continue
        if why:
            it.include = False
            it.status = "can't sort"
            it.flags.insert(0, f"Can't sort: {why}")
            n += 1
    return n


def uniquify_dests(items):
    """Two different books must never share a destination."""
    seen = {}
    for it in items:
        if not it.include or not it.dest:
            continue
        key = os.path.normcase(it.dest)
        if key in seen and seen[key] is not it:
            n = 2
            base, ext = (os.path.splitext(it.dest) if it.kind == "ebook" and not it.dest.endswith(os.sep) else (it.dest, ""))
            while os.path.normcase(f"{base} ({n}){ext}") in seen:
                n += 1
            it.dest = f"{base} ({n}){ext}"
            if not any(f.startswith("Same destination") for f in it.flags):
                it.flags.append("Same destination as another book - saved with (2)")
            key = os.path.normcase(it.dest)
        seen[key] = it


def pick_main_authors(items):
    """Put the main author first. Normally the first-listed author; but when a co-author is clearly the one
    you collect (on 3+ of your books and at least twice as many as the first-listed), that one leads -
    so co-written books sit with the rest of that author's books."""
    counts = Counter(author_key(a) for it in items for a in it.authors)
    for it in items:
        if len(it.authors) < 2:
            continue
        first = it.authors[0]
        best = max(it.authors, key=lambda a: (counts[author_key(a)], -it.authors.index(a)))
        if best != first and counts[author_key(best)] >= 3 and counts[author_key(best)] >= 2 * counts[author_key(first)]:
            it.authors = [best] + [a for a in it.authors if a != best]
            it.flags.append(f"Main author: {best} (you have more of their books)")


def author_folder(it, opts):
    if opts.get("author_folder", "main") == "all" and len(it.authors) > 1:
        names = it.authors[:3]
        label = ", ".join(names[:-1]) + " & " + names[-1] if len(names) > 1 else names[0]
        if len(it.authors) > 3:
            label = ", ".join(it.authors[:2]) + " et al."
        return safe_name(label, 100)
    return safe_name(it.author, 80)


def compute_dest(it, opts):
    a = author_folder(it, opts)
    if it.kind == "ebook" and opts.get("ebook_layout", "folder") == "folder":
        # Calibre-style: Author / [Series /] NN - Title / Title - Author.epub (+ .mobi, .pdf, metadata.opf, cover.jpg)
        base = safe_name(it.title, 90)
        fname = safe_name(f"{it.title} - {it.author}", 110) + it.ext
        if it.series:
            numbered = it.index is not None and opts.get("folder_style", "title") != "title"
            folder = f"{pad_index(it.index)} - {base}" if numbered else base
            it.dest = os.path.join(a, safe_name(it.series, 80), folder, fname)
        else:
            it.dest = os.path.join(a, base, fname)
    elif it.kind == "ebook":
        base = safe_name(it.title, 100)
        if it.series:
            fname = (f"{pad_index(it.index)} - {base}" if it.index is not None else base) + it.ext
            it.dest = os.path.join(a, safe_name(it.series, 80), fname)
        else:
            it.dest = os.path.join(a, base + it.ext)
    else:
        # Default: Author / Series / Title - the book number lives in the series-number field of
        # metadata.json / metadata.opf.  Optional: Audiobookshelf's "Vol 1 - 1994 - Title" folder style.
        base = safe_name(it.title, 100)
        year = it.year if re.fullmatch(r"(?:18|19|20)\d{2}", str(it.year or "")) and opts.get("folder_year", True) else ""
        if it.series and opts.get("folder_style", "title") == "title":
            it.dest = os.path.join(a, safe_name(it.series, 80), base)
        elif it.series:
            word = opts.get("seq_word", "Vol")
            parts = []
            if it.index is not None:
                parts.append(f"{word} {fmt_index(it.index)}".strip())
            if year:
                parts.append(year)
            parts.append(base)
            it.dest = os.path.join(a, safe_name(it.series, 80), " - ".join(parts))
        else:
            it.dest = os.path.join(a, base)
    return it.dest


def scan(sources, mode, dest, opts, log=print, progress=lambda a, b: None, cancel=None):
    global READ_TAGS
    cancel = cancel or threading.Event()
    READ_TAGS = bool(opts.get("read_tags", True))
    _TAG_CACHE.clear()
    skip = {os.path.normcase(long_path(os.path.abspath(dest), force=True))} if dest else set()
    items = []
    n_src = len(sources)
    for si, root in enumerate(sources, 1):
        if cancel.is_set():
            break
        root = long_path(os.path.abspath(root), force=True)       # long-path safe from here on
        before = len(items)
        log(f"[{si}/{n_src}] {disp(root)}")
        if mode == "ebook":
            paths = []
            for dirpath, dirnames, filenames in os.walk(root, onerror=lambda e: log(f"Can't read folder: {disp(str(e.filename))}")):
                if cancel.is_set():
                    break
                kept = []
                for d in dirnames:
                    if skip_dir_name(d) or os.path.normcase(os.path.abspath(os.path.join(dirpath, d))) in skip:
                        continue
                    if opts.get("skip_non_book", True) and is_non_book_dir(d):
                        log(f"  Skipped non-book folder: {d}")
                        continue
                    kept.append(d)
                dirnames[:] = kept
                exts = EBOOK_EXT if opts.get("include_comics", False) else EBOOK_EXT - {".cbz", ".cbr"}
                paths += [os.path.join(dirpath, f) for f in filenames if os.path.splitext(f)[1].lower() in exts]
            paths.sort(key=natural_key)
            for i, p in enumerate(paths):
                if cancel.is_set():
                    break
                try:
                    items.append(scan_ebook(p))
                except Exception as e:
                    log(f"  Skipped (couldn't read): {disp(p)} - {e}")
                if n_src == 1:
                    progress(i + 1, len(paths))
                if (i + 1) % 200 == 0:
                    log(f"  {i+1} of {len(paths)} files")
        else:
            items += scan_audio_tree(root, skip, log, cancel, opts.get("check_runtime", True),
                                     opts.get("skip_non_book", True))
        progress(si, n_src) if n_src > 1 else None
        log(f"  -> {len(items) - before} found ({len(items)} total so far)")
    if cancel.is_set():
        log("Stopped - showing what was found so far.")
    steps = [apply_tags, tags_outvote_folder, verify_with_tags, orient_by_siblings, fix_orientation, canonicalize_authors, strip_code_prefix,
             split_author_series_words, demote_folder_authors, pick_main_authors,
             series_from_titles, series_consensus, merge_series_by_author, drop_author_series, split_subtitles,
             merge_split_books, sync_formats, format_initials, drop_book_as_series, merge_part_folders]
    if opts.get("audible_lookup", False) and mode == "audio":
        log("Looking books up on Audible (internet)...")
        steps.append(lambda its: audible_lookup(its, opts.get("audible_region", "US"), log, cancel))
    if opts.get("skip_duplicates", True):
        steps.append(lambda its: mark_duplicates(its, opts.get("best_format_only", False)))
    for step in steps:
        try:
            step(items)
        except Exception as e:                       # a tidy-up step failing must never lose the scan
            log(f"Note: tidy-up step '{getattr(step, '__name__', 'duplicates')}' skipped ({type(e).__name__}: {e})")
    if opts.get("check_library", True) and dest:
        try:
            mark_already_in_library(items, dest, mode, log, cancel)
        except Exception as e:
            log(f"Note: library check skipped ({type(e).__name__}: {e})")
    if opts.get("hold_back", True):
        hold_back_uncertain(items)
        n_bad = set_aside_unsortable(items)
        if n_bad:
            log(f"{n_bad} book(s) can't be sorted into Author / Series / Title - marked \"can't sort\" and left out")
    for it in items:
        try:
            compute_dest(it, opts)
        except Exception as e:
            it.flags.append(f"Couldn't work out destination: {e}")
    uniquify_dests(items)
    return items


# ----------------------------------------------------------------------------
# Copy / write
# ----------------------------------------------------------------------------

def long_path(p, force=False):
    """Windows only: add the long-path prefix so paths over 260 characters work."""
    if os.name != "nt" or p.startswith("\\\\?\\"):
        return p
    p = os.path.abspath(p)
    if force or len(p) > 240:
        return "\\\\?\\" + (("UNC\\" + p[2:]) if p.startswith("\\\\") else p)
    return p


def disp(p):
    """Path for showing to the user (long-path prefix removed)."""
    if p.startswith("\\\\?\\UNC\\"):
        return "\\\\" + p[8:]
    if p.startswith("\\\\?\\"):
        return p[4:]
    return p


def native_copy(src, dst):
    """Windows: use the system's own CopyFile (what Explorer uses). Between two folders on the same NAS
    this lets the NAS copy the data itself instead of sending it down to the PC and back up."""
    if os.name == "nt":
        try:
            import ctypes
            if ctypes.windll.kernel32.CopyFileW(long_path(src, force=True), long_path(dst, force=True), False):
                return
        except Exception:
            pass
    shutil.copy2(long_path(src), long_path(dst))


def same_volume(a, b):
    try:
        if os.name == "nt":
            da = os.path.splitdrive(disp(os.path.abspath(a)))[0].lower()
            db = os.path.splitdrive(disp(os.path.abspath(b)))[0].lower()
            return bool(da) and da == db
        return os.stat(long_path(a)).st_dev == os.stat(long_path(os.path.dirname(b))).st_dev
    except OSError:
        return False


class DriveLost(Exception):
    pass


TRANSIENT = {1450, 995, 121, 59, 64, 53, 55, 1231, 2, 3, 21, 1167}   # resources, aborted, timeouts, network gone, not ready


def drive_root(p):
    p = disp(os.path.abspath(p))
    d = os.path.splitdrive(p)[0]
    return (d + os.sep) if d else os.sep


def drive_ok(p):
    try:
        return os.path.exists(long_path(drive_root(p), force=True)) and os.path.exists(long_path(os.path.dirname(p)))
    except OSError:
        return False


def with_retries(fn, src, dst, log=None, waits=(3, 10, 30, 60)):
    """Cloud drives (Google Drive, OneDrive) and network shares drop out under heavy copying.
    Retry the transient errors with growing waits; if a drive has gone away, raise DriveLost."""
    for attempt in range(len(waits) + 1):
        try:
            return fn()
        except OSError as e:
            code = getattr(e, "winerror", None) or getattr(e, "errno", None)
            transient = code in TRANSIENT or isinstance(e, (TimeoutError, ConnectionError))
            if not transient or attempt == len(waits):
                if not drive_ok(src):
                    raise DriveLost(f"Lost access to {drive_root(src)} (source)") from e
                if not drive_ok(dst):
                    raise DriveLost(f"Lost access to {drive_root(dst)} (destination)") from e
                raise
            if log:
                log(f"    ...{type(e).__name__} [{code}] - waiting {waits[attempt]}s and trying again")
            time.sleep(waits[attempt])


def copy_file(src, dst, move=False, log=None):
    return with_retries(lambda: _copy_file(src, dst, move), src, dst, log)


def same_file_done(src, dst):
    """Already copied in an earlier run (same size), or already moved (source gone, copy present)."""
    try:
        if not os.path.exists(long_path(dst)):
            return False
        return not os.path.exists(long_path(src)) or os.path.getsize(long_path(src)) == os.path.getsize(long_path(dst))
    except OSError:
        return False


def _copy_file(src, dst, move=False):
    """Copy (or move) one file safely: write to .part, check the size, then rename into place.
    A move on the same drive is an instant rename; across drives the original is deleted only
    after the new copy is complete and the same size."""
    if move and same_volume(src, dst):
        try:
            os.rename(long_path(src), long_path(dst))
            return
        except OSError:
            pass
    tmp = dst + ".part"
    native_copy(src, tmp)
    if os.path.getsize(long_path(tmp)) != os.path.getsize(long_path(src)):
        os.remove(long_path(tmp))
        raise IOError("copied file is incomplete - original left untouched")
    os.replace(long_path(tmp), long_path(dst))
    if move:
        os.remove(long_path(src))


def remove_empty_dirs(paths, stop_at):
    """After a move, tidy up source folders that are now empty (never touches a folder with anything left)."""
    stops = {os.path.normcase(os.path.abspath(p)) for p in stop_at}
    for d in sorted({os.path.dirname(p) for p in paths}, key=len, reverse=True):
        while d and os.path.normcase(os.path.abspath(d)) not in stops:
            try:
                os.rmdir(long_path(d))
            except OSError:
                break
            d = os.path.dirname(d)


def chapter_label(stem, it):
    """Keep a real chapter name ("Nassun, on the rocks", "Chapter 31"); drop author/title/part noise."""
    s = ws(re.sub(r"\s+[\u2013\u2014]\s+", " - ", fix_underscores(stem)))
    m = MID_TRACK.search(s)
    if m:
        s = re.sub(r"^\s+-\s+\d{1,3}\s+-\s+", "", m.group(0))
    s = LEAD_DISC_TRACK.sub("", s)
    s = re.sub(r"^\s*\d+(?:\.\d+)?\s*[-_.)]*\s*", "", s)
    for a in it.authors:
        s = re.sub(re.escape(a).replace(r"\ ", r"[\s._]*"), " ", s, flags=re.I)
    if len(it.title) >= 3:
        s = re.sub(re.escape(it.title).replace(r"\ ", r"[\s._]*"), " ", s, flags=re.I)
    s = AUDIOBOOK_JUNK.sub(" ", s)
    s = re.sub(r"\b\d{1,3}\s*of\s*\d{1,3}\b", " ", s, flags=re.I)
    s = re.sub(r"[\[(]\s*\d{1,3}\s*-\s*\d{1,3}\s*[\])]", " ", s)
    s = re.sub(r"\b(?:part|pt|cd|disc|disk|track)\s*[-_ .]*\d{1,3}\b", " ", s, flags=re.I)
    s = re.sub(r"\((?:\d|unabridged)\)", " ", s, flags=re.I)
    s = ws(re.sub(r"\s*-\s*(?:-\s*)+", " - ", s)).strip(" -_,;:")
    s = re.sub(r"^\s*[-_,:;]+\s*|\s*[-_,:;]+\s*$", "", s)
    if not s or re.fullmatch(r"[\d\s.\-]+", s):
        return ""
    return s[:1].upper() + s[1:]


def audio_track_names(it):
    n = len(it.sources)
    if n == 1:
        return [safe_name(it.title, 100) + os.path.splitext(it.sources[0])[1].lower()]
    width = max(2, len(str(n)))
    names = []
    for i, src in enumerate(it.sources, 1):
        stem, ext = os.path.splitext(os.path.basename(src))
        chap = chapter_label(stem, it)
        num = str(i).zfill(width)
        if chap:
            names.append(f"{num} - {safe_name(chap, 90)}{ext.lower()}")        # "03 - Schaffa, forgotten.mp3"
        else:
            names.append(f"{safe_name(it.title, 90)} - {num}{ext.lower()}")    # "Rhythm of War - 01.m4b"
    return names


def ebook_opf(it):
    """metadata.opf Calibre reads when importing 'one book per folder' - so MOBI/PDF copies get series too."""
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="uuid_id">',
             '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">',
             f'    <dc:title>{xml_escape(it.title)}</dc:title>']
    for a in it.authors:
        toks = a.split()
        fa = f"{toks[-1]}, {' '.join(toks[:-1])}" if len(toks) > 1 else a
        lines.append(f'    <dc:creator opf:role="aut" opf:file-as="{xml_escape(fa)}">{xml_escape(a)}</dc:creator>')
    if it.year:
        lines.append(f'    <dc:date>{xml_escape(str(it.year))}-01-01T00:00:00+00:00</dc:date>')
    lines.append('    <dc:language>en</dc:language>')
    if it.series:
        lines.append(f'    <meta name="calibre:series" content="{xml_escape(it.series)}"/>')
        lines.append(f'    <meta name="calibre:series_index" content="{fmt_index(it.index) if it.index is not None else "1"}"/>')
    if os.path.exists(long_path(os.path.join(os.path.dirname(it._out), "cover.jpg"))) if getattr(it, "_out", None) else False:
        lines.append('    <meta name="cover" content="cover"/>')
        lines += ['  </metadata>', '  <manifest>', '    <item id="cover" href="cover.jpg" media-type="image/jpeg"/>', '  </manifest>']
        lines += ['  <guide>', '    <reference type="cover" title="Cover" href="cover.jpg"/>', '  </guide>', '</package>', '']
    else:
        lines += ['  </metadata>', '</package>', '']
    return "\n".join(lines)


def extract_epub_cover(epub_path, out_jpg):
    """Save the EPUB's cover image as cover.jpg (JPEG covers only). Returns True if written."""
    try:
        with zipfile.ZipFile(long_path(epub_path)) as z:
            opfp = re.search(r'full-path="([^"]+)"', z.read("META-INF/container.xml").decode("utf-8", "replace")).group(1)
            o = z.read(opfp).decode("utf-8", "replace")
            href = None
            m = re.search(r'<meta[^>]*name="cover"[^>]*content="([^"]+)"', o) or re.search(r'<meta[^>]*content="([^"]+)"[^>]*name="cover"', o)
            if m:
                it_ = re.search(r'<item[^>]*id="%s"[^>]*href="([^"]+)"' % re.escape(m.group(1)), o) or \
                    re.search(r'<item[^>]*href="([^"]+)"[^>]*id="%s"' % re.escape(m.group(1)), o)
                href = it_.group(1) if it_ else None
            if not href:
                it_ = re.search(r'<item[^>]*properties="[^"]*cover-image[^"]*"[^>]*href="([^"]+)"', o) or \
                    re.search(r'<item[^>]*href="([^"]+)"[^>]*properties="[^"]*cover-image', o)
                href = it_.group(1) if it_ else None
            if not href or not href.lower().split("?")[0].endswith((".jpg", ".jpeg")):
                return False
            from urllib.parse import unquote
            inner = os.path.normpath(os.path.join(os.path.dirname(opfp), unquote(href))).replace("\\", "/")
            data = z.read(inner)
        if data[:2] != b"\xff\xd8":
            return False
        with open(long_path(out_jpg), "wb") as fh:
            fh.write(data)
        return True
    except Exception:
        return False


def audio_opf(it):
    raw = it.abs_meta or {}
    raw = dict(raw)
    for k, v in (it.extra or {}).items():
        if v and not raw.get(k) and not k.startswith("_"):
            raw[k] = v
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="id">',
             '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">',
             f'    <dc:title>{xml_escape(it.title)}</dc:title>']
    if it.subtitle:
        lines.append(f'    <meta name="calibre:subtitle" content="{xml_escape(it.subtitle)}"/>')
    for a in it.authors:
        lines.append(f'    <dc:creator opf:role="aut">{xml_escape(a)}</dc:creator>')
    if it.narrator:
        for n in split_authors(it.narrator):
            lines.append(f'    <dc:contributor opf:role="nrt">{xml_escape(n)}</dc:contributor>')
    if it.year:
        lines.append(f'    <dc:date>{xml_escape(it.year)}</dc:date>')
    for key, tag in (("publisher", "dc:publisher"), ("language", "dc:language"), ("description", "dc:description")):
        if raw.get(key):
            lines.append(f'    <{tag}>{xml_escape(str(raw[key]))}</{tag}>')
    for key, scheme in (("isbn", "ISBN"), ("asin", "ASIN")):
        if raw.get(key):
            lines.append(f'    <dc:identifier opf:scheme="{scheme}">{xml_escape(str(raw[key]))}</dc:identifier>')
    for g in raw.get("genres") or []:
        lines.append(f'    <dc:subject>{xml_escape(str(g))}</dc:subject>')
    if it.series:
        lines.append(f'    <meta name="calibre:series" content="{xml_escape(it.series)}"/>')
        if it.index is not None:
            lines.append(f'    <meta name="calibre:series_index" content="{fmt_index(it.index)}"/>')
    lines += ['  </metadata>', '</package>', '']
    return "\n".join(lines)


def audio_json(it):
    """Audiobookshelf metadata.json: original contents kept, corrected fields updated."""
    import json
    d = dict(it.abs_meta) if it.abs_meta else {
        "tags": [], "chapters": [], "subtitle": None, "genres": [], "publishedDate": None, "publisher": None,
        "description": None, "isbn": None, "asin": None, "language": None, "explicit": False, "abridged": False}
    d["title"] = it.title
    d["authors"] = list(it.authors)
    d["narrators"] = split_authors(it.narrator) if it.narrator else []
    d["series"] = [f"{it.series} #{fmt_index(it.index)}" if it.index is not None else it.series] if it.series else []
    d["publishedYear"] = it.year or d.get("publishedYear")
    if it.subtitle:
        d["subtitle"] = it.subtitle
    for k, v in (it.extra or {}).items():
        if v and not d.get(k) and not k.startswith("_"):
            d[k] = v
    d["_written_by"] = f"{APP_NAME} {APP_VERSION}"
    if not it.abs_meta:
        d.pop("chapters", None)
    return json.dumps(d, indent=2, ensure_ascii=False)


def pick_cover(covers):
    named = [c for c in covers if os.path.splitext(os.path.basename(c))[0].lower() in ("cover", "folder")]
    pool = named or covers
    return max(pool, key=safe_size) if pool else None


def execute(items, dest, opts, log=print, progress=lambda a, b: None, cancel=None, sources=()):
    cancel = cancel or threading.Event()
    move = opts.get("transfer", "copy") == "move"
    done_word = "moved" if move else "copied"
    todo = [it for it in items if it.include and not it.status.startswith(("copied", "moved", "exists"))]
    for it in items:
        if it.include:
            compute_dest(it, opts)
    uniquify_dests(items)
    folder_layout = opts.get("ebook_layout", "folder") == "folder"
    total = sum(len(it.sources) for it in todo) or 1
    done = 0
    moved_from = []
    stopped = None
    for it in todo:
        if cancel.is_set():
            log("Cancelled.")
            break
        try:
            if it.kind == "ebook":
                out = os.path.join(dest, it.dest)
                it._out = out
                if os.path.exists(long_path(out)):
                    it.status = "exists - skipped"
                    log(f"Skip (already exists): {it.dest}")
                    done += 1
                    continue
                with_retries(lambda: os.makedirs(long_path(os.path.dirname(out)), exist_ok=True), it.sources[0], out, log)
                if it.ext == ".epub" and opts.get("write_epub_meta", True) and it.epub_opf:
                    tmp = out + ".part"

                    def epub_job():
                        write_epub(it.sources[0], long_path(tmp), it)       # verified inside
                        os.replace(long_path(tmp), long_path(out))
                    with_retries(epub_job, it.sources[0], out, log)
                    if move:
                        os.remove(long_path(it.sources[0]))
                else:
                    copy_file(it.sources[0], out, move, log)
                if folder_layout:                                    # Calibre sidecars, shared by every format of the book
                    bdir = os.path.dirname(out)
                    cov = os.path.join(bdir, "cover.jpg")
                    if it.ext == ".epub" and not os.path.exists(long_path(cov)):
                        extract_epub_cover(out, cov)
                    with open(long_path(os.path.join(bdir, "metadata.opf")), "w", encoding="utf-8") as fh:
                        fh.write(ebook_opf(it))
                if move:
                    moved_from.append(it.sources[0])
                done += 1
            else:
                outdir = os.path.join(dest, it.dest)
                with_retries(lambda: os.makedirs(long_path(outdir), exist_ok=True), it.sources[0], outdir, log)
                names = audio_track_names(it) if opts.get("rename_tracks", True) else \
                    [os.path.basename(s) for s in it.sources]
                already = 0
                for src, nm in zip(it.sources, names):
                    if cancel.is_set():
                        break
                    target = os.path.join(outdir, nm)
                    if same_file_done(src, target):                   # finished in an earlier run
                        already += 1
                    else:
                        copy_file(src, target, move, log)
                    if move:
                        moved_from.append(src)
                    done += 1
                    progress(done, total)
                if cancel.is_set():
                    it.status = "partial - run again to finish"
                    continue
                cov = pick_cover(it.covers)
                cov_out = os.path.join(outdir, "cover" + os.path.splitext(cov)[1].lower()) if cov else None
                if cov and not os.path.exists(long_path(cov_out)):
                    copy_file(cov, cov_out, False, log)
                if opts.get("write_audio_opf", True) or (it.index is not None and opts.get("folder_style", "title") == "title"):
                    with open(long_path(os.path.join(outdir, "metadata.opf")), "w", encoding="utf-8") as fh:
                        fh.write(audio_opf(it))
                    with open(long_path(os.path.join(outdir, "metadata.json")), "w", encoding="utf-8") as fh:
                        fh.write(audio_json(it))
                if already == len(it.sources):
                    it.status = "exists - skipped"
                    log(f"Skip (already complete): {it.dest}")
                    continue
                if already:
                    log(f"  finished a book that was only partly done last time ({already} file(s) already there)")
            it.status = done_word
            log(f"{done_word.capitalize()}: {it.dest}")
        except DriveLost as e:
            it.status = f"ERROR: {e}"
            stopped = str(e)
            log(f"STOPPED: {e}. Nothing after this was attempted.")
            break
        except Exception as e:
            it.status = f"ERROR: {e}"
            log(f"ERROR on {disp(it.sources[0])}: {e}")
        progress(done, total)
    # Duplicates clean-up (Move mode): sweep the copies that weren't kept into one side folder, nothing is deleted
    if move and opts.get("dup_action", "move") == "move" and not cancel.is_set() and not stopped:
        dup_root = os.path.join(os.path.dirname(os.path.abspath(dest)), os.path.basename(os.path.abspath(dest)) + " - Duplicates")
        n_dup = 0
        for it in items:
            if it.status not in ("duplicate", "other format", "already in library"):
                continue
            try:
                compute_dest(it, opts)
                kind_dir = {"duplicate": "Duplicates", "other format": "Other formats", "already in library": "Already in library"}[it.status]
                if it.kind == "ebook":
                    target = os.path.join(dup_root, kind_dir, it.dest)
                    if os.path.exists(long_path(target)):
                        target = os.path.splitext(target)[0] + f" ({abs(hash(it.sources[0])) % 10000})" + it.ext
                    os.makedirs(long_path(os.path.dirname(target)), exist_ok=True)
                    copy_file(it.sources[0], target, True, log)
                    moved_from.append(it.sources[0])
                else:
                    tdir = os.path.join(dup_root, kind_dir, it.dest)
                    if os.path.exists(long_path(tdir)) and os.listdir(long_path(tdir)):
                        tdir += f" ({abs(hash(it.sources[0])) % 10000})"
                    os.makedirs(long_path(tdir), exist_ok=True)
                    for src in it.sources:
                        if os.path.exists(long_path(src)):
                            copy_file(src, os.path.join(tdir, os.path.basename(src)), True, log)
                            moved_from.append(src)
                it.status += " - moved to Duplicates folder"
                n_dup += 1
            except DriveLost:
                raise
            except Exception as e:
                log(f"Couldn't move duplicate {disp(it.sources[0])}: {e}")
        if n_dup:
            log(f"Moved {n_dup} duplicate/extra copies to: {dup_root}")
    if move and moved_from:
        remove_empty_dirs(moved_from, list(sources) + [dest])
        log("Removed source folders that are now empty (folders with anything left in them were kept).")
    report = write_report(items, dest)
    if stopped:
        left = sum(1 for it in todo if not it.status.startswith(("copied", "moved", "exists")))
        raise DriveLost(f"{stopped}.\n\n{left} book(s) were not done. When the drive is back, click step 2 again "
                        f"- finished books are skipped and half-done ones are completed.\n\nReport: {report}")
    return report


def write_report(items, dest):
    os.makedirs(long_path(dest), exist_ok=True)
    path = os.path.join(dest, f"_shelf_sweeper_report_{time.strftime('%Y%m%d_%H%M%S')}.csv")
    with open(long_path(path), "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(["Status", "Type", "Author", "Series", "#", "Title", "Destination", "Files", "Flags", "Source"])
        for it in items:
            w.writerow([it.status or ("skipped" if not it.include else ""), it.kind, "; ".join(it.authors), it.series,
                        fmt_index(it.index), it.title, it.dest, len(it.sources), " | ".join(it.flags), disp(it.sources[0])])
    return path


# ----------------------------------------------------------------------------
# GUI
# ----------------------------------------------------------------------------

def run_gui():
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox

    root = tk.Tk()
    root.title(f"{APP_NAME} {APP_VERSION}")
    root.geometry("1380x820")
    try:
        root.tk.call("tk", "scaling", 1.25)
    except Exception:
        pass

    st = {"items": [], "cancel": threading.Event(), "busy": False}
    q = queue.Queue()

    mode = tk.StringVar(value="ebook")
    dest_var = tk.StringVar()
    opt_epub = tk.BooleanVar(value=True)
    opt_opf = tk.BooleanVar(value=True)
    opt_rename = tk.BooleanVar(value=True)
    opt_dupes = tk.BooleanVar(value=True)
    opt_word = tk.StringVar(value="Title only")
    opt_year = tk.BooleanVar(value=True)
    opt_authfolder = tk.StringVar(value="Main author only")
    opt_runtime = tk.BooleanVar(value=True)
    opt_transfer = tk.StringVar(value="copy")
    opt_bestfmt = tk.BooleanVar(value=False)
    opt_layout = tk.StringVar(value="One folder per book (Calibre)")
    opt_hold = tk.BooleanVar(value=True)
    opt_libcheck = tk.BooleanVar(value=True)
    opt_dupmove = tk.BooleanVar(value=True)
    opt_tags = tk.BooleanVar(value=True)
    opt_audible = tk.BooleanVar(value=False)
    opt_region = tk.StringVar(value="US")
    search_var = tk.StringVar()
    opt_nonbook = tk.BooleanVar(value=True)
    opt_comics = tk.BooleanVar(value=False)
    only_flagged = tk.BooleanVar(value=False)

    def opts():
        return {"write_epub_meta": opt_epub.get(), "write_audio_opf": opt_opf.get(),
                "rename_tracks": opt_rename.get(), "skip_duplicates": opt_dupes.get(),
                "seq_word": "" if opt_word.get().startswith("Title") else opt_word.get().strip(),
                "folder_style": "title" if opt_word.get().startswith("Title") else "numbered", "check_runtime": opt_runtime.get(),
                "folder_year": opt_year.get(),
                "author_folder": "all" if opt_authfolder.get().startswith("All") else "main",
                "transfer": opt_transfer.get(),
                "ebook_layout": "folder" if opt_layout.get().startswith("One folder") else "flat",
                "hold_back": opt_hold.get(), "check_library": opt_libcheck.get(),
                "dup_action": "move" if opt_dupmove.get() else "leave",
                "best_format_only": opt_bestfmt.get(), "skip_non_book": opt_nonbook.get(),
                "include_comics": opt_comics.get(), "read_tags": opt_tags.get(),
                "audible_lookup": opt_audible.get(), "audible_region": opt_region.get()}

    # --- top: sources / dest / options
    top = ttk.Frame(root, padding=8)
    top.pack(fill="x")
    mf = ttk.LabelFrame(top, text="What are you sorting?", padding=6)
    mf.grid(row=0, column=0, rowspan=2, sticky="nsw", padx=(0, 8))
    ttk.Radiobutton(mf, text="Ebooks  (for Calibre)", variable=mode, value="ebook").pack(anchor="w")
    ttk.Radiobutton(mf, text="Audiobooks  (for Audiobookshelf)", variable=mode, value="audio").pack(anchor="w")

    sf = ttk.LabelFrame(top, text="Source folders (only changed if you choose Move)", padding=6)
    sf.grid(row=0, column=1, sticky="nsew")
    top.columnconfigure(1, weight=1)
    src_list = tk.Listbox(sf, height=3, selectmode="extended")
    src_list.pack(side="left", fill="both", expand=True)
    ssb = ttk.Scrollbar(sf, orient="vertical", command=src_list.yview)
    src_list.configure(yscrollcommand=ssb.set)
    ssb.pack(side="left", fill="y")
    sb = ttk.Frame(sf)
    sb.pack(side="left", padx=4)

    def update_src_count():
        n = src_list.size()
        src_frame_title = f"Source folders (only changed if you choose Move)   [{n} folders]" if n else \
            "Source folders (only changed if you choose Move)"
        sf.config(text=src_frame_title)

    def add_paths(paths):
        have = set(src_list.get(0, "end"))
        for p in paths:
            p = os.path.normpath(p)
            if p not in have:
                src_list.insert("end", p)
                have.add(p)
        update_src_count()

    def add_src():
        d = filedialog.askdirectory(title="Add a source folder")
        if d:
            add_paths([d])

    def rem_src():
        for i in reversed(src_list.curselection()):
            src_list.delete(i)
        update_src_count()

    def clear_src():
        src_list.delete(0, "end")
        update_src_count()

    def pick_range():
        parent = filedialog.askdirectory(title="Choose the folder whose SUBFOLDERS you want to pick from")
        if not parent:
            return
        parent = os.path.normpath(parent)
        try:
            subs = sorted([d for d in os.listdir(parent) if os.path.isdir(os.path.join(parent, d))
                           and not skip_dir_name(d)], key=natural_key)
        except OSError as e:
            messagebox.showerror(APP_NAME, f"Can't read that folder:\n{e}")
            return
        if not subs:
            messagebox.showinfo(APP_NAME, "That folder has no subfolders. Use 'Add folder...' instead.")
            return
        win = tk.Toplevel(root)
        win.title(f"Pick subfolders of: {parent}")
        win.geometry("760x560")
        win.transient(root)
        win.grab_set()
        ttk.Label(win, text="Click, Shift+click for a range, Ctrl+click to add/remove single folders.",
                  padding=(8, 8, 8, 2)).pack(anchor="w")
        ff = ttk.Frame(win, padding=(8, 2))
        ff.pack(fill="x")
        ttk.Label(ff, text="Filter:").pack(side="left")
        filt = tk.StringVar()
        ttk.Entry(ff, textvariable=filt, width=30).pack(side="left", padx=4)
        ttk.Label(ff, text="   Select #").pack(side="left")
        r_from, r_to = tk.StringVar(value="1"), tk.StringVar(value=str(min(25, len(subs))))
        ttk.Entry(ff, textvariable=r_from, width=5).pack(side="left")
        ttk.Label(ff, text=" to ").pack(side="left")
        ttk.Entry(ff, textvariable=r_to, width=5).pack(side="left")
        lf = ttk.Frame(win, padding=8)
        lf.pack(fill="both", expand=True)
        lb = tk.Listbox(lf, selectmode="extended", activestyle="none")
        lb.pack(side="left", fill="both", expand=True)
        ys2 = ttk.Scrollbar(lf, orient="vertical", command=lb.yview)
        lb.configure(yscrollcommand=ys2.set)
        ys2.pack(side="left", fill="y")
        shown = []
        info = ttk.Label(win, text="", padding=(8, 0))
        info.pack(anchor="w")

        def fill(*_):
            lb.delete(0, "end")
            shown.clear()
            f = filt.get().strip().lower()
            for i, d in enumerate(subs, 1):
                if f in d.lower():
                    shown.append(d)
                    lb.insert("end", f"{i:>4}.  {d}")
            sel_changed()

        def sel_changed(*_):
            info.config(text=f"{len(lb.curselection())} of {len(shown)} shown selected  ({len(subs)} subfolders total)")

        def select_numbers():
            a, b = to_float(r_from.get()), to_float(r_to.get())
            if a is None or b is None:
                return
            a, b = int(min(a, b)), int(max(a, b))
            lb.selection_clear(0, "end")
            for row, d in enumerate(shown):
                n = subs.index(d) + 1
                if a <= n <= b:
                    lb.selection_set(row)
            sel_changed()

        def add_selected():
            chosen = [os.path.join(parent, shown[i]) for i in lb.curselection()]
            if not chosen:
                messagebox.showinfo(APP_NAME, "Nothing selected.", parent=win)
                return
            add_paths(chosen)
            log(f"Added {len(chosen)} subfolder(s) of {parent}")
            win.destroy()

        filt.trace_add("write", fill)
        lb.bind("<<ListboxSelect>>", sel_changed)
        bf = ttk.Frame(win, padding=8)
        bf.pack(fill="x")
        ttk.Button(bf, text="Select #range", command=select_numbers).pack(side="left")
        ttk.Button(bf, text="Select all shown", command=lambda: (lb.selection_set(0, "end"), sel_changed())).pack(side="left", padx=4)
        ttk.Button(bf, text="Clear selection", command=lambda: (lb.selection_clear(0, "end"), sel_changed())).pack(side="left")
        ttk.Button(bf, text="Cancel", command=win.destroy).pack(side="right")
        ttk.Button(bf, text="Add selected folders", command=add_selected).pack(side="right", padx=4)
        fill()

    ttk.Button(sb, text="Add folder...", command=add_src).pack(fill="x")
    ttk.Button(sb, text="Pick subfolders...", command=pick_range).pack(fill="x", pady=2)
    ttk.Button(sb, text="Remove", command=rem_src).pack(fill="x")
    ttk.Button(sb, text="Clear all", command=clear_src).pack(fill="x", pady=(2, 0))

    df = ttk.LabelFrame(top, text="Destination (clean copies go here)", padding=6)
    df.grid(row=1, column=1, sticky="ew", pady=(6, 0))
    ttk.Entry(df, textvariable=dest_var).pack(side="left", fill="x", expand=True)
    ttk.Button(df, text="Browse...", command=lambda: dest_var.set(os.path.normpath(
        filedialog.askdirectory(title="Destination folder") or dest_var.get()))).pack(side="left", padx=4)
    tf = ttk.Frame(top)
    tf.grid(row=2, column=1, columnspan=2, sticky="w", pady=(4, 0))
    ttk.Label(tf, text="When I click step 2:").pack(side="left")
    ttk.Radiobutton(tf, text="Copy (keep originals)", variable=opt_transfer, value="copy",
                    command=lambda: on_transfer()).pack(side="left", padx=6)
    ttk.Radiobutton(tf, text="Move (originals removed after a verified copy)", variable=opt_transfer, value="move",
                    command=lambda: on_transfer()).pack(side="left")

    of = ttk.LabelFrame(top, text="Options", padding=6)
    of.grid(row=0, column=2, rowspan=2, sticky="nse", padx=(8, 0))
    of_l = ttk.Frame(of)
    of_l.pack(side="left", anchor="n")
    of_r = ttk.Frame(of)
    of_r.pack(side="left", anchor="n", padx=(10, 0))
    ttk.Checkbutton(of_l, text="Fix title/author/series inside EPUBs", variable=opt_epub).pack(anchor="w")
    ttk.Checkbutton(of_l, text="Write metadata.json + .opf for audiobooks", variable=opt_opf).pack(anchor="w")
    ttk.Checkbutton(of_l, text="Renumber audio tracks in order", variable=opt_rename).pack(anchor="w")
    ttk.Checkbutton(of_l, text="Skip duplicates (keep the best copy)", variable=opt_dupes).pack(anchor="w")
    ttk.Checkbutton(of_l, text="Check audio length vs. stated runtime\n(slower on cloud drives)", variable=opt_runtime).pack(anchor="w")
    ttk.Checkbutton(of_l, text="Ebooks: keep only the best format\n(EPUB > AZW3 > MOBI > PDF)", variable=opt_bestfmt).pack(anchor="w")
    ttk.Checkbutton(of_l, text="Hold back books with uncertain author/title\n(and leave out ones that can't be sorted)", variable=opt_hold).pack(anchor="w")
    ttk.Checkbutton(of_r, text="Audiobooks: read embedded tags (author, series,\nnarrator, year, ASIN) - reads 1 file per book", variable=opt_tags).pack(anchor="w")
    af = ttk.Frame(of_r)
    af.pack(anchor="w")
    ttk.Checkbutton(af, text="Audible lookup (internet): fill series #, narrator,\nyear, ASIN, description", variable=opt_audible).pack(side="left")
    ttk.Combobox(af, textvariable=opt_region, values=list(AUDIBLE_HOSTS), width=4, state="readonly").pack(side="left", padx=4)
    ttk.Checkbutton(of_r, text="Check destination for books already there", variable=opt_libcheck).pack(anchor="w")
    ttk.Checkbutton(of_r, text="Move mode: sweep duplicates into a\n'<destination> - Duplicates' folder", variable=opt_dupmove).pack(anchor="w")
    lf_ = ttk.Frame(of_r)
    lf_.pack(anchor="w")
    ttk.Label(lf_, text="Ebook layout:").pack(side="left")
    laybox = ttk.Combobox(lf_, textvariable=opt_layout, values=["One folder per book (Calibre)", "Loose files"], width=26, state="readonly")
    laybox.pack(side="left")
    ttk.Checkbutton(of_r, text="Skip non-book folders (templates, fonts,\nPLR, courses, comics, magazines...)", variable=opt_nonbook).pack(anchor="w")
    ttk.Checkbutton(of_r, text="Ebooks: include comics (.cbz/.cbr)", variable=opt_comics).pack(anchor="w")
    wf = ttk.Frame(of_r)
    wf.pack(anchor="w")
    ttk.Label(wf, text="Book folder name:").pack(side="left")
    wordbox = ttk.Combobox(wf, textvariable=opt_word, values=["Title only", "Vol", "Volume", "Book"], width=10, state="readonly")
    wordbox.pack(side="left")
    ttk.Checkbutton(of_r, text="Add year (only with Vol/Volume/Book:\nVol 1 - 1994 - Title)", variable=opt_year,
                    command=lambda: on_authfolder()).pack(anchor="w")
    af = ttk.Frame(of_r)
    af.pack(anchor="w", pady=(2, 0))
    ttk.Label(af, text="Author folder name:").pack(side="left")
    afbox = ttk.Combobox(af, textvariable=opt_authfolder, values=["Main author only", "All authors"], width=16, state="readonly")
    afbox.pack(side="left")

    def on_authfolder(*_):
        for it in st["items"]:
            compute_dest(it, opts())
        refresh()
    afbox.bind("<<ComboboxSelected>>", on_authfolder)
    wordbox.bind("<<ComboboxSelected>>", on_authfolder)
    laybox.bind("<<ComboboxSelected>>", on_authfolder)

    # --- buttons
    bar = ttk.Frame(root, padding=(8, 0))
    bar.pack(fill="x")
    btn_scan = ttk.Button(bar, text="1. Scan (preview only)")
    btn_copy = ttk.Button(bar, text="2. Copy checked items", state="disabled")

    def on_transfer():
        btn_copy.config(text="2. Move checked items" if opt_transfer.get() == "move" else "2. Copy checked items")
    btn_cancel = ttk.Button(bar, text="Stop (keep results so far)", state="disabled",
                            command=lambda: (st["cancel"].set(), log("Stopping after the current folder...")))
    btn_scan.pack(side="left")
    btn_copy.pack(side="left", padx=6)
    btn_cancel.pack(side="left")
    ttk.Checkbutton(bar, text="Show only rows needing review", variable=only_flagged,
                    command=lambda: refresh()).pack(side="left", padx=16)
    ttk.Label(bar, text="Search:").pack(side="left")
    ttk.Entry(bar, textvariable=search_var, width=22).pack(side="left", padx=(2, 10))
    search_var.trace_add("write", lambda *_: refresh())

    def export_preview():
        if not st["items"]:
            return
        path = filedialog.asksaveasfilename(title="Save the preview as a spreadsheet", defaultextension=".csv",
                                            filetypes=[("CSV", "*.csv")], initialfile="shelf_sweeper_preview.csv")
        if path:
            made = write_report(st["items"], os.path.dirname(path))
            os.replace(made, path)
            log(f"Preview saved: {path}")
    ttk.Button(bar, text="Save preview...", command=export_preview).pack(side="left")
    sumbar = ttk.Frame(root, padding=(8, 2, 8, 0))
    sumbar.pack(fill="x")
    summary = ttk.Label(sumbar, text="", anchor="w")
    summary.pack(side="left")

    # --- preview table
    mid = ttk.Frame(root, padding=8)
    mid.pack(fill="both", expand=True)
    cols = ("inc", "author", "series", "num", "title", "files", "dest", "flags")
    heads = {"inc": "Copy", "author": "Author", "series": "Series", "num": "#", "title": "Title",
             "files": "Files", "dest": "Will be copied to", "flags": "Needs review / notes"}
    widths = {"inc": 50, "author": 150, "series": 150, "num": 45, "title": 200, "files": 50, "dest": 330, "flags": 300}
    tree = ttk.Treeview(mid, columns=cols, show="headings", selectmode="extended")
    for c in cols:
        tree.heading(c, text=heads[c], command=lambda c_=c: sort_by(c_))
        tree.column(c, width=widths[c], anchor="center" if c in ("inc", "num", "files") else "w", stretch=c in ("dest", "flags", "title"))
    ys = ttk.Scrollbar(mid, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=ys.set)
    tree.pack(side="left", fill="both", expand=True)
    ys.pack(side="left", fill="y")
    tree.tag_configure("flag", background="#fff4cc")
    tree.tag_configure("off", foreground="#888888")
    tree.tag_configure("err", background="#ffd6d6")
    tree.tag_configure("cant", background="#e4dcf2", foreground="#5a4a78")

    # --- progress + log
    bot = ttk.Frame(root, padding=(8, 0, 8, 8))
    bot.pack(fill="x")
    pbar = ttk.Progressbar(bot, mode="determinate")
    pbar.pack(fill="x")
    logbox = tk.Text(bot, height=7, wrap="none", state="disabled")
    logbox.pack(fill="x", pady=(4, 0))

    def log(msg):
        q.put(("log", msg))

    def progress(a, b):
        q.put(("prog", (a, b)))

    def notes_of(it):
        bits = ([it.status.upper()] if it.status and not it.status.startswith(("copied", "moved")) else []) + it.flags
        return " | ".join(bits) or it.status

    def row_values(it):
        return ("✔" if it.include else "", "; ".join(it.authors) or "?", it.series, fmt_index(it.index),
                it.title, len(it.sources), it.dest, notes_of(it))

    sort_state = {"col": None, "rev": False}
    SORT_KEYS = {"inc": lambda it: not it.include, "author": lambda it: it.author.lower(), "series": lambda it: (it.series.lower(), it.index or 0),
                 "num": lambda it: it.index if it.index is not None else 1e9, "title": lambda it: it.title.lower(),
                 "files": lambda it: len(it.sources), "dest": lambda it: it.dest.lower(), "flags": lambda it: notes_of(it).lower()}

    def refresh():
        tree.delete(*tree.get_children())
        n_inc = n_flag = n_dup = n_hold = n_cant = 0
        needle = search_var.get().strip().lower()
        order = list(enumerate(st["items"]))
        if sort_state["col"]:
            order.sort(key=lambda p_: SORT_KEYS[sort_state["col"]](p_[1]), reverse=sort_state["rev"])
        for i, it in order:
            n_inc += it.include
            n_flag += bool(it.flags)
            n_dup += it.status.startswith(("duplicate", "other format", "already"))
            n_hold += it.status.startswith("held")
            n_cant += it.status == "can't sort"
            if only_flagged.get() and not it.flags:
                continue
            if needle and needle not in (" ".join(it.authors) + " " + it.series + " " + it.title + " " + it.dest + " " + notes_of(it)).lower():
                continue
            tags = ("err",) if it.status.startswith("ERROR") else ("cant",) if it.status == "can't sort" else \
                ("off",) if not it.include else ("flag",) if it.flags else ()
            tree.insert("", "end", iid=str(i), values=row_values(it), tags=tags)
        summary.config(text=f"{len(st['items'])} found  |  {n_inc} to copy  |  {n_dup} duplicates  |  {n_hold} held  |  {n_cant} can't sort  |  {n_flag} with notes")

    def sort_by(col):
        sort_state["rev"] = (not sort_state["rev"]) if sort_state["col"] == col else False
        sort_state["col"] = col
        refresh()

    def set_busy(b):
        st["busy"] = b
        btn_scan.config(state="disabled" if b else "normal")
        btn_copy.config(state="disabled" if b or not st["items"] else "normal")
        btn_cancel.config(state="normal" if b else "disabled")

    def poll():
        try:
            while True:
                kind, val = q.get_nowait()
                if kind == "log":
                    logbox.config(state="normal")
                    logbox.insert("end", val + "\n")
                    logbox.see("end")
                    logbox.config(state="disabled")
                elif kind == "prog":
                    a, b = val
                    pbar.config(maximum=max(1, b), value=a)
                elif kind == "scanned":
                    st["items"] = val
                    refresh()
                    set_busy(False)
                    flagged = sum(bool(it.flags) for it in val)
                    log(f"Scan finished: {len(val)} items, {flagged} flagged for review. Nothing has been copied yet.")
                elif kind == "copied":
                    refresh()
                    set_busy(False)
                    messagebox.showinfo(APP_NAME, f"Done.\n\nReport saved to:\n{val}")
                elif kind == "error":
                    set_busy(False)
                    messagebox.showerror(APP_NAME, val)
        except queue.Empty:
            pass
        root.after(100, poll)

    def do_scan():
        srcs = list(src_list.get(0, "end"))
        if not srcs:
            messagebox.showwarning(APP_NAME, "Add at least one source folder.")
            return
        dest = dest_var.get().strip()
        for s in srcs:
            if dest and os.path.normcase(os.path.abspath(s)).startswith(os.path.normcase(os.path.abspath(dest)) + os.sep):
                messagebox.showwarning(APP_NAME, "A source folder is inside the destination. Pick different folders.")
                return
        st["cancel"] = threading.Event()
        set_busy(True)
        if MutagenFile is None and mode.get() == "audio":
            log("Note: 'mutagen' is not installed - tag reading and the runtime check are off. (pip install mutagen)")
        log(f"Scanning {len(srcs)} folder(s) for {'ebooks' if mode.get()=='ebook' else 'audiobooks'}...")

        def work():
            try:
                items = scan(srcs, mode.get(), dest, opts(), log, progress, st["cancel"])
                q.put(("scanned", items))
            except Exception as e:
                q.put(("error", f"Scan failed: {e}"))
        threading.Thread(target=work, daemon=True).start()

    def do_copy():
        dest = dest_var.get().strip()
        if not dest:
            messagebox.showwarning(APP_NAME, "Choose a destination folder.")
            return
        n = sum(it.include for it in st["items"])
        flagged = sum(it.include and bool(it.flags) for it in st["items"])
        if opt_transfer.get() == "move":
            msg = (f"MOVE {n} item(s) to:\n{dest}\n\nEach original is deleted only after its new copy is complete "
                   "and checked. Duplicates, unticked rows and anything skipped stay where they are.\n\n"
                   "This can't be undone - continue?")
        else:
            msg = f"Copy {n} item(s) to:\n{dest}\n\nOriginals will not be changed."
        if flagged:
            msg += f"\n\n{flagged} of them are flagged - did you review them?"
        if not messagebox.askyesno(APP_NAME, msg):
            return
        st["cancel"] = threading.Event()
        set_busy(True)
        run_opts, run_sources = opts(), list(src_list.get(0, "end"))   # read the window before the worker starts

        def work():
            try:
                rep = execute(st["items"], dest, run_opts, log, progress, st["cancel"], run_sources)
                q.put(("copied", rep))
            except DriveLost as e:
                q.put(("error", f"Stopped early - a drive went away.\n\n{e}"))
            except Exception as e:
                q.put(("error", f"Copy failed: {e}"))
        threading.Thread(target=work, daemon=True).start()

    btn_scan.config(command=do_scan)
    btn_copy.config(command=do_copy)

    # --- editing
    def toggle(event=None):
        for iid in tree.selection():
            it = st["items"][int(iid)]
            it.include = not it.include
            if it.include and it.status in ("held for review", "can't sort", "duplicate", "other format", "already in library"):
                it.status = ""
        refresh()

    def edit(event=None):
        sel = tree.selection()
        if not sel:
            return
        idxs = [int(i) for i in sel]
        first = st["items"][idxs[0]]
        win = tk.Toplevel(root)
        win.title("Edit" if len(idxs) == 1 else f"Edit {len(idxs)} items (blank = leave as is)")
        win.transient(root)
        win.grab_set()
        multi = len(idxs) > 1
        fields = [("Author(s)  (separate with ;\nfirst = main author)", "; ".join(first.authors) if not multi else ""),
                  ("Series", first.series if not multi else ""),
                  ("Number in series", fmt_index(first.index) if not multi else ""),
                  ("Title", first.title if not multi else "")]
        if first.kind == "audio":
            fields.append(("Narrator", first.narrator if not multi else ""))
        vars_ = []
        for r, (lab, val) in enumerate(fields):
            ttk.Label(win, text=lab).grid(row=r, column=0, sticky="w", padx=8, pady=4)
            v = tk.StringVar(value=val)
            e = ttk.Entry(win, textvariable=v, width=60)
            e.grid(row=r, column=1, padx=8, pady=4)
            if multi and lab == "Title":
                e.config(state="disabled")
            vars_.append(v)
        clear_series = tk.BooleanVar(value=False)
        ttk.Checkbutton(win, text="No series (standalone)", variable=clear_series).grid(row=len(fields), column=1, sticky="w", padx=8)
        if not multi:
            ttk.Label(win, text="Source: " + disp(first.sources[0]), foreground="#666", wraplength=520).grid(
                row=len(fields) + 1, column=0, columnspan=2, sticky="w", padx=8)

        def save():
            for i in idxs:
                it = st["items"][i]
                a, s, n, t = (v.get().strip() for v in vars_[:4])
                if a or not multi:
                    it.authors = [normalize_author(x) for x in a.split(";") if x.strip()]
                if clear_series.get():
                    it.series, it.index = "", None
                else:
                    if s or not multi:
                        it.series = s
                    if n or not multi:
                        it.index = to_float(n)
                if not multi and t:
                    it.title = t
                if it.kind == "audio" and len(vars_) > 4 and (vars_[4].get().strip() or not multi):
                    it.narrator = vars_[4].get().strip()
                it.flags = [f for f in it.flags if f.startswith(("Missing", "Runtime", "Duplicate"))]
                if it.status in ("held for review", "can't sort"):
                    it.status, it.include = "", True
                it.flags.append("Edited")
                compute_dest(it, opts())
            win.destroy()
            refresh()
        bf = ttk.Frame(win)
        bf.grid(row=len(fields) + 2, column=0, columnspan=2, pady=8)
        ttk.Button(bf, text="Save", command=save).pack(side="left", padx=4)
        ttk.Button(bf, text="Cancel", command=win.destroy).pack(side="left", padx=4)

    tree.bind("<Double-1>", edit)
    tree.bind("<space>", toggle)
    menu = tk.Menu(root, tearoff=0)
    menu.add_command(label="Edit details...", command=edit)
    menu.add_command(label="Include / exclude (Space)", command=toggle)

    def popup(e):
        iid = tree.identify_row(e.y)
        if iid and iid not in tree.selection():
            tree.selection_set(iid)
        menu.tk_popup(e.x_root, e.y_root)
    tree.bind("<Button-3>", popup)

    def on_mode(*_):
        st["items"] = []
        refresh()
        btn_copy.config(state="disabled")
    mode.trace_add("write", on_mode)

    SETTINGS = os.path.join(os.path.expanduser("~"), ".shelf_sweeper_settings.json")
    BOOLS = {"epub": opt_epub, "opf": opt_opf, "rename": opt_rename, "dupes": opt_dupes, "runtime": opt_runtime,
             "bestfmt": opt_bestfmt, "nonbook": opt_nonbook, "comics": opt_comics, "year": opt_year, "hold": opt_hold,
             "libcheck": opt_libcheck, "dupmove": opt_dupmove, "tags": opt_tags, "audible": opt_audible}
    STRS = {"region": opt_region, "mode": mode, "dest": dest_var, "bookfolder": opt_word, "authfolder": opt_authfolder, "layout": opt_layout}

    def load_settings():
        import json
        try:
            with open(SETTINGS, encoding="utf-8") as fh:
                d = json.load(fh)
            for k, v in BOOLS.items():
                if k in d:
                    v.set(bool(d[k]))
            for k, v in STRS.items():
                if k in d and isinstance(d[k], str):
                    v.set(d[k])
            for p_ in d.get("sources", []):
                if isinstance(p_, str) and os.path.isdir(p_):
                    src_list.insert("end", p_)
            update_src_count()
        except Exception:
            pass                                   # first run, or unreadable file: just use the defaults

    def save_settings():
        import json
        try:
            d = {k: v.get() for k, v in BOOLS.items()}
            d.update({k: v.get() for k, v in STRS.items()})
            d["sources"] = list(src_list.get(0, "end"))
            with open(SETTINGS, "w", encoding="utf-8") as fh:
                json.dump(d, fh, indent=1)
        except Exception:
            pass

    def on_close():
        save_settings()
        root.destroy()
    root.protocol("WM_DELETE_WINDOW", on_close)
    load_settings()
    log(f"{APP_NAME} {APP_VERSION}. Add source folders, choose a destination, then Scan.")
    log("Double-click a row to fix it, Space to include/exclude, click a column heading to sort. Yellow rows have notes.")
    if MutagenFile is None:
        log("Tip: run  py -m pip install mutagen  to enable audiobook runtime checks.")
    poll()
    root.mainloop()


if __name__ == "__main__":
    run_gui()
