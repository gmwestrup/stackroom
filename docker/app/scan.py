"""Stackroom - getting books in: Calibre libraries, book/audiobook folders, comics.

Everything here only READS your library. A Calibre library is read straight
from its own metadata.db, so 100,000 books arrive in seconds with all the
work you already did in Calibre. Folders go through the Library Organizer
engine, and unchanged folders are skipped on a rescan.
"""
import hashlib
import os
import re
import sqlite3
import time
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime

import core
import enrich
import sweep
from names import normalize_author

COMIC_EXTS = {".cbz", ".cbr", ".cb7", ".cbt"}
ALL_EXTS = core.AUDIO_EXTS | core.EBOOK_EXTS | COMIC_EXTS


def skip_dir(d):
    return d.startswith(".") or d.lower() in core.SKIP_DIRS


class Cancelled(Exception):
    pass


def guess_kind(path):
    """What is in this folder? Looks at names only, and stops after enough of them."""
    if os.path.isfile(os.path.join(path, "metadata.db")):
        return "calibre"
    n, t = {"audio": 0, "comic": 0, "ebook": 0, "pdf": 0}, time.time()
    for d, dirs, names in os.walk(path):
        dirs[:] = [x for x in dirs if not skip_dir(x)]
        for f in names:
            e = os.path.splitext(f)[1].lower()
            k = "audio" if e in core.AUDIO_EXTS else "comic" if e in COMIC_EXTS else "pdf" if e == ".pdf" else "ebook" if e in core.EBOOK_EXTS else ""
            if k:
                n[k] += 1
        if sum(n.values()) > 4000 or time.time() - t > 8:
            break
    if n["comic"] and not n["audio"] and not n["ebook"]:
        return "comics"
    if n["pdf"] and not (n["audio"] or n["ebook"] or n["comic"]) and re.search(r"magazine|comic", os.path.basename(path), re.I):
        return "comics"
    return "mixed"


def scan(store, lib, job, full=False):
    if not os.path.isdir(lib["path"]):
        raise RuntimeError(f"Can't find the folder {lib['path']}. Is the drive connected?")
    stamp = int(time.time())
    if lib["managed"]:                                    # Stackroom runs this one: only look for files that came, went or moved
        import manage
        n, added, gone = manage.rescan(store, lib, job, stamp)
        with store.tx() as c:
            c.execute("UPDATE libraries SET last_scan=? WHERE id=?", (time.time(), lib["id"]))
            c.execute("PRAGMA optimize")
        store.backup()
        return f"{n:,} books" + (f", {len(added):,} new" if added else "") + (f", {gone:,} no longer on disk" if gone else "")
    before = store.val("SELECT COUNT(*) FROM books WHERE lib_id=? AND status<>'missing'", (lib["id"],))
    if lib["kind"] == "calibre":
        n = scan_calibre(store, lib, job, stamp, full)
    else:
        n = scan_folders(store, lib, job, stamp, full)
    if n == 0 and before:
        raise RuntimeError("Found no books where there were some before, so nothing was changed. "
                           "Check that the drive is mounted.")
    with store.tx() as c:
        gone = c.execute("UPDATE books SET status='missing' WHERE lib_id=? AND seen<>? AND status='ok'",
                         (lib["id"], stamp)).rowcount
        c.execute("UPDATE libraries SET last_scan=? WHERE id=?", (time.time(), lib["id"]))
        c.execute("PRAGMA optimize")
    store.backup()
    return f"{n:,} books" + (f", {gone:,} no longer on disk" if gone else "")


# ---------------------------------------------------------------------------
# Calibre
# ---------------------------------------------------------------------------
def _ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return time.time()


def scan_calibre(store, lib, job, stamp, full=False, only=None):
    src = os.path.join(lib["path"], "metadata.db")
    if not os.path.isfile(src):
        raise RuntimeError("There is no metadata.db in that folder, so it isn't a Calibre library. "
                           "Add it as a book folder instead.")
    # work on a private snapshot: Calibre can stay open and is never locked
    snap = os.path.join(store.data, f"calibre-{lib['id']}.tmp.db")
    job.say("Reading the Calibre database")
    from urllib.parse import quote
    p = os.path.abspath(src).replace("\\", "/")
    p = "//" + p if p.startswith("//") else "/" + p if p[1:2] == ":" else p     # \\\\nas\\share and C:\\ both work
    uri = "file:" + quote(p, safe="/:")
    if os.path.exists(snap):
        os.remove(snap)
    dst = sqlite3.connect(snap)
    try:
        try:
            s = sqlite3.connect(uri + "?mode=ro", uri=True, timeout=20)
            s.backup(dst)
        except sqlite3.OperationalError:      # read-only share that refuses locks
            s = sqlite3.connect(uri + "?immutable=1", uri=True)
            s.backup(dst)
        s.close()
        dst.row_factory = sqlite3.Row
        if dst.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
            raise RuntimeError("Calibre's metadata.db looks damaged. In Calibre, run Library maintenance "
                               "> Restore database, then scan again.")
        return _import_calibre(store, lib, job, stamp, dst, full, only)
    finally:
        dst.close()
        for ext in ("", "-wal", "-shm", "-journal"):
            if os.path.exists(snap + ext):
                os.remove(snap + ext)


def _import_calibre(store, lib, job, stamp, db, full, only):
    """Only what changed in Calibre since last time is read again, plus books you edited here."""
    import sync
    merge = sync.calibre_merge(store, lib)
    mark, count = f"cal_mod_{lib['id']}", db.execute("SELECT COUNT(*) FROM books").fetchone()[0]
    since, newest = store.setting(mark), db.execute("SELECT MAX(last_modified) FROM books").fetchone()[0] or ""
    part_only = only is not None                     # just these books: the rest is not up to date yet
    if only is None and not full and since and newest:
        ids = {r[0] for r in db.execute("SELECT id FROM books WHERE last_modified>?", (since,))}
        have = {int(r[0][8:]): r[1] for r in store.all("SELECT src_key, edits FROM books WHERE lib_id=? AND status<>'missing'", (lib["id"],))}
        there = {r[0] for r in db.execute("SELECT id FROM books")}
        ids |= there - set(have)
        if merge:
            ids |= {i for i, e in have.items() if e not in ("{}", "", None) and i in there}
        only = ids
        with store.tx() as c:
            for i in range(0, len(gone := [f"calibre:{x}" for x in set(have) - there]), 500):
                part = gone[i:i + 500]
                c.execute(f"UPDATE books SET seen=0 WHERE lib_id=? AND src_key IN ({','.join('?' * len(part))})", (lib["id"], *part))
            c.execute("UPDATE books SET seen=? WHERE lib_id=? AND status='ok' AND seen<>0", (stamp, lib["id"]))
    where = ""
    if only is not None:
        db.execute("CREATE TEMP TABLE pick(id INTEGER PRIMARY KEY)")
        db.executemany("INSERT OR IGNORE INTO pick VALUES(?)", [(i,) for i in only])
        where = "WHERE b.id IN (SELECT id FROM pick)"
        job.touched = list(only)

    def group(sql):
        out = {}
        for bid, v in db.execute(sql):
            out.setdefault(bid, []).append(v)
        return out
    authors = group("SELECT l.book, a.name FROM books_authors_link l JOIN authors a ON a.id=l.author ORDER BY l.id")
    series = dict(db.execute("SELECT l.book, s.name FROM books_series_link l JOIN series s ON s.id=l.series").fetchall())
    tags = group("SELECT l.book, t.name FROM books_tags_link l JOIN tags t ON t.id=l.tag")
    pubs = dict(db.execute("SELECT l.book, p.name FROM books_publishers_link l JOIN publishers p ON p.id=l.publisher").fetchall())
    langs = group("SELECT l.book, g.lang_code FROM books_languages_link l JOIN languages g ON g.id=l.lang_code")
    ids = {}
    for bid, t, v in db.execute("SELECT book, type, val FROM identifiers"):
        ids.setdefault(bid, {})[t.lower()] = v
    rating = dict(db.execute("SELECT l.book, r.rating FROM books_ratings_link l JOIN ratings r ON r.id=l.rating").fetchall())
    files = {}
    for bid, fmt, size, name in db.execute("SELECT book, format, uncompressed_size, name FROM data ORDER BY id"):
        files.setdefault(bid, []).append((fmt.lower(), size or 0, name))
    total = count if only is None else len(only)
    job.start(total, "Importing from Calibre")
    root, n = lib["path"], 0
    rows = db.execute(f"""SELECT b.id, b.title, b.timestamp, b.pubdate, b.series_index, b.path, b.has_cover, c.text
                         FROM books b LEFT JOIN comments c ON c.book=b.id {where} ORDER BY b.id""")
    while True:
        part = rows.fetchmany(1000)
        if not part:
            break
        with store.tx() as c:
            for b in part:
                fl = files.get(b["id"], [])
                folder = os.path.join(root, *b["path"].split("/"))
                paths = [(os.path.join(folder, f"{nm}.{fmt}"), size) for fmt, size, nm in fl
                         if fmt not in ("original_epub", "original_azw3")]
                paths.sort(key=lambda f: (os.path.splitext(f[0])[1] != ".epub", f[0]))
                kind = "comic" if fl and all(f[0] in ("cbz", "cbr", "cb7", "cbt") for f in fl) else \
                    "audio" if fl and all("." + f[0] in core.AUDIO_EXTS for f in fl) else "ebook"
                i = ids.get(b["id"], {})
                year = str(b["pubdate"] or "")[:4]
                se = series.get(b["id"], "")
                fields = {
                    "_raw": " & ".join(a.replace("|", ",") for a in authors.get(b["id"], [])),
                    "title": b["title"], "author": " & ".join(authors.get(b["id"], [])),
                    "series": se, "series_index": b["series_index"] if se else "",
                    "year": year if year > "1000" else "", "publisher": pubs.get(b["id"], ""),
                    "language": ", ".join(langs.get(b["id"], [])), "isbn": i.get("isbn", ""),
                    "asin": i.get("mobi-asin") or i.get("amazon") or i.get("asin") or "",
                    "description": strip_html(b["text"]), "tags": ", ".join(tags.get(b["id"], []))}
                bid = store.upsert(c, lib["id"], f"calibre:{b['id']}", kind, fields, paths, stamp,
                                   cover_src=os.path.join(folder, "cover.jpg") if b["has_cover"] else "",
                                   health="" if paths else "No file in Calibre", added=_ts(b["timestamp"]),
                                   origin="Calibre", merge=merge)
                if rating.get(b["id"]):
                    c.execute("UPDATE books SET rating=? WHERE id=? AND rating=0", (rating[b["id"]] // 2, bid))
                n += 1
        job.step(len(part))
    if newest and not part_only:
        store.set_setting(mark, newest)
    return count


def strip_html(s):
    from html import unescape
    s = re.sub(r"(?i)<\s*(?:br|/p|/div|/li)[^>]*>", "\n", s or "")
    s = unescape(re.sub(r"<[^>]+>", " ", s))
    return re.sub(r"\n\s*\n+", "\n\n", re.sub(r"[ \t\r\f]+", " ", s)).strip()


# ---------------------------------------------------------------------------
# Folders (incremental: one "chunk" per top-level folder)
# ---------------------------------------------------------------------------
def _signature(path, shallow):
    h, n = hashlib.sha1(), 0
    for d, dirs, names in os.walk(path):
        dirs[:] = [] if shallow else sorted(x for x in dirs if not skip_dir(x))
        for f in sorted(names):
            e = os.path.splitext(f)[1].lower()
            if e in ALL_EXTS or e in (".opf", ".json", ".jpg", ".jpeg", ".png"):
                try:
                    st = os.stat(os.path.join(d, f))
                except OSError:
                    continue
                h.update(f"{d}|{f}|{st.st_size}|{int(st.st_mtime)}\n".encode("utf-8", "surrogatepass"))
                n += e in ALL_EXTS
    return h.hexdigest(), n


def scan_audio(store, lib, job, stamp, full):
    """Audiobooks are read as a whole: which names are authors and which are series
    only shows when all the folders are seen together."""
    root = lib["path"]
    job.start(0, "Looking for changes")
    sig, count = _signature(root, False)
    sig = f"sweep2:{sig}"
    if not full and store.val("SELECT sig FROM chunks WHERE lib_id=? AND name='*audio'", (lib["id"],)) == sig:
        with store.tx() as c:
            return c.execute("UPDATE books SET seen=? WHERE lib_id=? AND kind='audio'", (stamp, lib["id"])).rowcount
    job.say("Reading folders")
    items = sweep.scan(store, root, job)
    job.start(len(items), "Measuring audiobooks")
    for i in range(0, len(items), 25):
        rows = []
        for it in items[i:i + 25]:
            key, _, f, files, extra = audio_row(store, root, it)
            rows.append((key, f, files, extra))
        with store.tx() as c:
            for key, f, files, extra in rows:
                store.upsert(c, lib["id"], key, "audio", f, files, stamp, **extra)
        job.step(len(rows))
    with store.tx() as c:
        c.execute("INSERT OR REPLACE INTO chunks VALUES(?,?,?)", (lib["id"], "*audio", sig))
    return len(items)


def audio_row(store, root, it):
    f, conf, note = sweep.fields(it)
    if len(f["title"]) <= 3:                              # "ti.m4b" in the folder "Treasure Island", tagged "Treasure Island"
        t = (core.read_audio_metadata(it.sources[0], multi=len(it.sources) > 1) or {}).get("title") or ""
        if len(t) > 3 and core.similar(t, os.path.basename(os.path.dirname(it.sources[0]))) > 0.8:
            f["title"] = t
    pr = probe(store, it)
    x = enrich.read_sidecar_extras(os.path.dirname(it.sources[0]))
    for k in ("isbn", "language", "description"):
        f[k] = f.get(k) or x.get(k, "")
    f["description"] = strip_html(f["description"])
    img = sorted((c for c in it.covers if os.path.isfile(c)),
                 key=lambda p: (not re.search(r"cover|folder|front", os.path.basename(p), re.I), p))
    return _key(root, it.sources[0]), "audio", f, _sizes(it.sources), dict(
        cover_src=img[0] if img else "", health=pr["health"], duration=pr["duration"], conf=conf, note=note)


def probe(store, it):
    """Length and health of an audiobook, remembered until a file changes."""
    h = hashlib.sha1()
    for p, n in _sizes(it.sources):
        h.update(f"{p}|{n}\n".encode("utf-8", "surrogatepass"))
    key = "probe:" + h.hexdigest()
    v = store.decisions.cache_get(key, 3650)
    if v is None:
        class B:
            files = it.sources
        v = enrich.probe_audio(B)
        store.decisions.cache_put(key, v)
    return v


def scan_folders(store, lib, job, stamp, full):
    n = scan_audio(store, lib, job, stamp, full) if lib["kind"] in ("audio", "mixed") else 0
    if lib["kind"] == "audio":
        return n
    root = lib["path"]
    with os.scandir(root) as it:
        tops = sorted((e.name for e in it if e.is_dir() and not skip_dir(e.name)), key=core.natural_key)
    old = {} if full else dict(store.r.execute("SELECT name, sig FROM chunks WHERE lib_id=?", (lib["id"],)).fetchall())
    job.start(len(tops) + 1, "Scanning folders")
    for name in [""] + tops:
        job.check()
        path = os.path.join(root, name) if name else root
        sig, _ = _signature(path, shallow=not name)
        prefix = name + "/" if name else ""
        if old.get(name) == sig:
            with store.tx() as c:
                if name:
                    # range instead of LIKE: folder names may contain % or _
                    n += c.execute("UPDATE books SET seen=? WHERE lib_id=? AND kind<>'audio' AND src_key>=? AND src_key<?",
                                   (stamp, lib["id"], prefix, prefix[:-1] + "0")).rowcount
                else:
                    n += c.execute("UPDATE books SET seen=? WHERE lib_id=? AND kind<>'audio' AND instr(src_key,'/')=0",
                                   (stamp, lib["id"])).rowcount
            job.step(1)
            continue
        job.say(f"Scanning {name or 'the top folder'}")
        batch = []

        def flush():
            with store.tx() as c:
                for args in batch:
                    store.upsert(c, lib["id"], *args[:4], stamp, **args[4])
            batch.clear()
        for item in read_folder(lib, root, path, not name, job):
            batch.append(item)
            n += 1
            if len(batch) >= 100:
                flush()
                job.check()
                job.say(f"Scanning {name or 'the top folder'} ({n:,} books so far)")
        flush()
        with store.tx() as c:
            c.execute("INSERT OR REPLACE INTO chunks VALUES(?,?,?)", (lib["id"], name, sig))
        job.step(1)
    return n


def _key(root, path):
    return os.path.relpath(path, root).replace(os.sep, "/")


def _sizes(paths):
    out = []
    for p in paths:
        try:
            out.append((p, os.path.getsize(p)))
        except OSError:
            pass
    return out


def read_folder(lib, root, path, shallow, job):
    """Yield (src_key, kind, fields, files, extra) for everything under one folder."""
    if lib["kind"] in ("books", "mixed"):
        for b in core.scan_library(root, False, True, job.log,
                                   start=path, shallow=shallow):
            yield from_engine(root, b)
    if lib["kind"] in ("comics", "mixed"):
        exts = COMIC_EXTS | ({".pdf", ".epub"} if lib["kind"] == "comics" else set())
        for d, dirs, names in os.walk(path):
            dirs[:] = [] if shallow else sorted((x for x in dirs if not skip_dir(x)), key=core.natural_key)
            for f in sorted(names, key=core.natural_key):
                if os.path.splitext(f)[1].lower() in exts:
                    p = os.path.join(d, f)
                    kind, fields, health = read_comic(p, os.path.relpath(p, root), os.path.basename(root))
                    yield _key(root, p), kind, fields, _sizes([p]), {"health": health}


def from_engine(root, b):
    first = b.files[0]
    folder = os.path.dirname(first)
    x, health, cover = {}, "", ""
    if b.kind == "audio":
        pr = enrich.probe_audio(b)
        health = pr["health"]
        x = {**enrich.read_audio_extras(first), **enrich.read_sidecar_extras(folder), "duration": pr["duration"]}
        key = _key(root, first)
        img = [e for e in b.extras if os.path.splitext(e)[1].lower() in enrich.IMAGE_EXTS]
        img.sort(key=lambda p: (not re.search(r"cover|folder|front", os.path.basename(p), re.I), p))
        cover = img[0] if img else ""
    else:
        key = _key(root, os.path.splitext(first)[0])
        if core._side_cache["key"] == folder and not core._side_cache["val"][0]:
            x = enrich.read_sidecar_extras(folder)
            for nm in ("cover.jpg", "cover.jpeg", "cover.png", "folder.jpg"):
                if os.path.isfile(os.path.join(folder, nm)):
                    cover = os.path.join(folder, nm)
                    break
        ep = next((f for f in b.files if f.lower().endswith(".epub")), None)
        if ep:
            x = {**enrich.read_epub_extras(ep), **x}
            if not zipfile.is_zipfile(ep):
                health = "This EPUB is damaged and won't open"
        if any(s == 0 for _, s in _sizes(b.files)):
            health = "Empty file (0 bytes)"
    author = b.author
    if b.kind == "ebook" and ep:                      # keep every co-author the book names
        who = epub_creators(ep)
        if len(who) > 1 and core.similar(normalize_author(who[0]), normalize_author(b.author)) > 0.8:
            author = " & ".join(who[:5])
    was = b.author
    refine(b, root)
    if b.author != was:
        author = b.author
    if b.kind == "ebook" and (not b.author or b.meta_source.startswith(("filename", "folders"))):
        g = sweep.ebook_name(os.path.splitext(os.path.basename(first))[0])      # nothing useful inside the file
        if g["author"] and g["title"] and (not b.author or b.meta_source.startswith("filename")
                                           or core.similar(normalize_author(g["author"]), normalize_author(b.author)) > 0.8):
            b.title, b.author, author = g["title"], g["author"], g["author"]
            b.series, b.series_index = g["series"] or b.series, g["series_index"] or b.series_index
    b.match_bonus = enrich.agreement_bonus(b)
    b.health = health
    if enrich.is_known_narrator(b.author):
        b.flags = ["author looks like a narrator"]
    conf = enrich.confidence(b)
    note = "Author looks like a narrator" if b.flags else "Folder and file disagree" if "differ" in b.meta_source \
        else "Guessed from the file name" if b.meta_source == "filename" and conf < 60 else ""
    fields = {"title": b.title, "author": author, "series": b.series, "series_index": b.series_index,
              "narrator": b.narrator or x.get("narrator", ""), "year": x.get("year", ""),
              "publisher": x.get("publisher", ""), "language": x.get("language", ""), "isbn": x.get("isbn", ""),
              "asin": x.get("asin", ""), "description": strip_html(x.get("description", "")),
              "tags": x.get("genres", "")}
    return key, b.kind, fields, _sizes(b.files), {"cover_src": cover, "health": health,
                                                  "duration": x.get("duration", 0), "conf": conf, "note": note}


_beside = {}


def _audio_beside(path):
    d = os.path.dirname(path)
    if d not in _beside:
        _beside.clear()
        _beside[d] = [os.path.join(d, f) for f in os.listdir(d) if os.path.splitext(f)[1].lower() in core.AUDIO_EXTS]
    return _beside[d]


def refine(b, root):
    """A last look with the folder the book sits in: 'New Jedi Order/Star Wars New
    Jedi Order Balance Point.m4b' is series + title, not one long title."""
    if b.author and core._is_generic(b.author):
        b.author = ""
    d, folder, raw = os.path.dirname(b.files[0]), "", ""
    while len(d) > len(root) and os.path.normpath(d) != os.path.normpath(root):
        n = os.path.basename(d)
        if not core._is_junk_folder(n) and not core._is_generic(n):
            folder, raw = re.sub(r"(?i)\s+series$", "", core._bare(n)), n
            break
        d = os.path.dirname(d)
    stem = os.path.splitext(os.path.basename(b.files[0]))[0]
    person = len(folder.split()) > 1 and core._looks_like_author(folder) and not core.SERIESY_WORDS.search(folder)
    if re.fullmatch(r"(?i)(?:chapter|track|part|disc|cd|side|intro|prologue)?[\s._-]*\d*(?:\s*of\s*\d+)?", b.title.strip()) and folder \
            and not re.fullmatch(r"\d{4}", b.title.strip()) and core.similar(folder, b.title) < 0.9:
        pn = core.parse_name(raw)                    # "Chapter 01.mp3": the folder knows the title
        b.title = pn.get("title") or folder
        b.series, b.series_index = b.series or pn.get("series", ""), b.series_index or pn.get("series_index", "")
    elif re.match(r"(?i)(?:read|narrated) by ", os.path.basename(os.path.dirname(b.files[0]))) and folder and len(b.files) > 1:
        pn = core.parse_name(raw)                    # ".../The Dark Tower 2 - The Drawing of the Three/Read by Frank Muller/"
        b.title = pn.get("title") or folder
        b.series, b.series_index = pn.get("series") or b.series, pn.get("series_index") or b.series_index
        b.narrator = b.narrator or re.sub(r"(?i)^(?:read|narrated) by |\s*[(\[].*$", "", os.path.basename(os.path.dirname(b.files[0])))
    elif not b.author and person and b.kind == "audio":
        if core.similar(folder, b.title) >= 0.9 and len(b.files) == 1 and (folder != raw.strip() or core.BOOKISH.search(stem)):
            pn = core.parse_name(stem)               # one book straight inside "Kurt Vonnegut Audiobooks"
            if pn.get("title") and core.similar(pn["title"], folder) < 0.7:
                b.title, b.author = core.clean_text(pn["title"], folder)[0], folder
        elif core.similar(folder, b.title) < 0.7 and len(b.files) < len(_audio_beside(b.files[0])):
            b.author = folder                        # several books straight inside "Gene Wolfe"
    if len(b.files) == 1 and folder and not b.series and core.similar(folder, b.title) >= 0.9:
        # "The High Republic/Star Wars - The High Republic - Out of the Shadows.m4b"
        m = re.search(r"(?i)(?:^|\s-\s)%s\s+-\s+(?P<t>[^\W\d_].+)$" % re.escape(folder), re.sub(r"\s*[(\[][^)\]]*[)\]]", "", stem))
        if m and not re.match(r"(?i)(?:part|chapter|disc|cd|track)\b", m.group("t")):
            b.series, b.title = folder, m.group("t").strip()
    s = b.series or folder
    if s and len(s) > 3 and b.title:
        name = re.sub(r"(?i)^the\s+|\s+(?:series|trilogy|duology|saga)$", "", s)
        m = re.match(r"(?i)^(?:star\s*(?:wars|trek)\s*[-:,]?\s*)?(?:the\s+)?%s(?:\s+(?:series|trilogy|duology|saga))?\s*[-:,]?\s*"
                     r"(?:(?:book|vol(?:ume)?|#)?\.?\s*(\d{1,3})\s*[-:,.]?\s+)?(?P<t>[^\W\d_].{2,})$" % re.escape(name), b.title)
        if m and name.lower() != (b.author or "").lower() and m.group("t")[0].isupper() \
                and not re.match(r"(?i)(?:of|and|in|to|books?|part)\b", m.group("t")):
            b.title, b.series = m.group("t").strip(), s
            if m.group(1) and not b.series_index:
                b.series_index = m.group(1)


def epub_creators(path):
    try:
        with zipfile.ZipFile(path) as z:
            _, opf = enrich._epub_opf(z)
        out = []
        said = {(m.get("refines") or "")[1:]: (m.text or "").strip() for m in opf.iter(f"{enrich.OPFNS}meta") if m.get("property") == "role"}
        for c in opf.iter(f"{enrich.DC}creator"):
            role = c.get(f"{enrich.OPFNS}role") or said.get(c.get("id") or "-") or "aut"      # EPUB 2 and EPUB 3 say it differently
            if c.text and role == "aut":
                out += [a for a in re.split(r"\s*[;&]\s*", c.text.strip()) if a]
        return list(dict.fromkeys(out))
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Comics and magazines (rules from the Comic & Magazine Organizer)
# ---------------------------------------------------------------------------
MONTHS = {m: i + 1 for i, m in enumerate("january february march april may june july august september "
                                         "october november december".split())}
MONTHS.update({m[:3]: i for m, i in list(MONTHS.items())})
SEASONS = {"spring": 3, "summer": 6, "fall": 9, "autumn": 9, "winter": 12}
_MON = "|".join(sorted(MONTHS, key=len, reverse=True))
JUNK_DIR = re.compile(r"^(unsorted|new folder.*|comics?|magazines?|manga|downloads?|misc|temp|incoming|\d+)$", re.I)


def parse_comic(stem):
    """Series / issue / volume / date, with the rules of the Comic & Magazine Organizer."""
    s = re.sub(r"[_]+", " ", stem)
    if " " not in s.strip():
        s = re.sub(r"(?<!\d)\.|\.(?!\d)", " ", s)
    out = {"series": "", "number": "", "volume": "", "year": "", "month": 0, "day": 0}

    def series(x):
        x = re.sub(r"\s*[(\[][^)\]]*[)\]]?", " ", x)
        m = re.search(r"(?i)\s*(?:#|\b(?:no|nr|issue|ausgabe|num)\.?\s*#?)\s*(\d{1,4}[A-Z]?)\b", x)
        if m:                                        # "Mad #250 [Oct 1984]", "PC Magazin Nr. 5 March 2019"
            out["number"], x = fmt_no(m.group(1)), x[:m.start()]
        return re.sub(r"\s+", " ", x).strip(" -.,([#")
    m = re.search(rf"\b({_MON})\.?(?:\s*[-/&]\s*(?:{_MON})\.?)?[\s\-.,]*(?:\d{{1,2}},?\s+)?((?:19|20)\d\d)\b", s, re.I) or \
        re.search(rf"\b((?:19|20)\d\d)[\s\-.]*({_MON})\b", s, re.I)
    if m:
        a, b = m.group(1), m.group(2)
        mon, yr = (a, b) if b.isdigit() else (b, a)
        out["month"], out["year"] = MONTHS[mon.lower()], yr
        head = s[:m.start()].rstrip(" -.,([")
        d = re.search(r"[\s\-]+([0-3]?\d)(?:st|nd|rd|th)?$", head) or re.match(rf"(?:{_MON})\.?\s+(\d{{1,2}}),?\s", m.group(0), re.I)
        if d and 1 <= int(d.group(1)) <= 31 and "#" not in head[-6:]:   # weeklies: "12 March 2022", "March 12, 2022"
            out["day"] = int(d.group(1))
            if head.endswith(d.group(0)):
                head = head[:d.start()]
        out["series"] = series(head)
        return out
    m = re.search(r"\b(spring|summer|fall|autumn|winter)\s+((?:19|20)\d\d)\b", s, re.I)
    if m:
        out.update(year=m.group(2), month=SEASONS[m.group(1).lower()], series=series(s[:m.start()]))
        return out
    m = re.search(r"\b((?:19|20)\d\d)[-_. ](0[1-9]|1[0-2])(?:[-_. ](0[1-9]|[12]\d|3[01]))?\b(?!\s*\()", s)
    if m and s[:m.start()].strip(" -"):
        out.update(year=m.group(1), month=int(m.group(2)), day=int(m.group(3) or 0), series=series(s[:m.start()]))
        return out
    m = re.search(r"[(\[]\s*(?:\w+\s+)?((?:19|20)\d\d)(?:\s*[-\u2013]\s*\d*)?\s*[)\]]", s)
    if m:
        out["year"] = m.group(1)
    s = re.sub(r"\s*[(\[][^)\]]*[)\]]", " ", s)
    s = re.sub(r"\s+of\s+\d+\b", "", s, flags=re.I)
    m = re.search(r"\bv(?:ol(?:ume)?)?\.?\s*(\d{1,4})\b", s, re.I)
    if m:
        out["volume"] = m.group(1).lstrip("0") or "0"
        s = s[:m.start()] + " \x00 " + s[m.end():]
    m = re.search(r"(?:#|\b(?:issue|no|nr|ausgabe|ch(?:apter)?|c)\.?\s*#?)\s*(\d{1,4}(?:\.\d+)?[A-Z]?)\b", s, re.I) or \
        re.search(r"(?<=\S)\s+(\d{1,4}(?:\.\d+)?[A-Z]?)(?=\s*(?:$|-|\x00))", s) or re.match(r"\s*()(\d{1,4})\s*$", s)
    if m:
        out["number"] = fmt_no(m.group(m.lastindex)).upper()
        y = re.match(r"\s*((?:19|20)\d\d)\s*$", s[m.end():])
        if y and not out["year"]:
            out["year"] = y.group(1)                 # "PC Magazin Nr. 5 2019"
        s = s[:m.start()]
    out["series"] = re.sub(r"\s+", " ", s.split("\x00")[0]).strip(" -.,#")
    return out


def fmt_no(n):
    n = str(n or "").strip()
    return re.sub(r"^0+(?=\d)", "", n)


def _rar():
    """rarfile, told how to call bsdtar properly (4.5 puts '--' where the file name belongs, so every compressed page failed)."""
    import shutil
    import rarfile
    if getattr(rarfile, "_stackroom", False):
        return rarfile
    if os.name == "nt" and not shutil.which("bsdtar"):
        rarfile.BSDTAR_TOOL = "tar"                 # Windows ships bsdtar as tar.exe
    if hasattr(rarfile, "ToolSetup"):
        usual = rarfile.ToolSetup.open_cmdline

        def open_cmdline(self, pwd, rarfn, filefn=None):
            if self.setup.get("open_cmd", ("",))[0] != "BSDTAR_TOOL":
                return usual(self, pwd, rarfn, filefn)
            # names are patterns to bsdtar: "[" would start a character class
            name = re.sub(r"[^\x20-\x7e]+", "*", re.sub(r"[\[\]*\\]", "?", filefn)) if filefn else None
            return [rarfile.BSDTAR_TOOL, "-x", "--to-stdout", "-f", rarfn] + (["--", name] if name else [])
        rarfile.ToolSetup.open_cmdline = open_cmdline
    rarfile._stackroom = True
    return rarfile


class _Rar:
    """A RAR comic. bsdtar can't read some solid RAR 3 files and unar some solid RAR 5 ones, so each covers for the other."""

    def __init__(self, path):
        self.r = _rar()
        self.z = self.r.RarFile(path)

    def read(self, name):
        try:
            self.r.tool_setup(unar=False)                       # fastest first: unrar, bsdtar
        except self.r.RarCannotExec:
            pass
        try:
            return self.z.read(name)
        except (self.r.BadRarFile, self.r.RarCannotExec, self.r.RarExecError) as e:
            now = self.r.CURRENT_SETUP
            try:
                self.r.tool_setup(unrar=False, bsdtar=False, force=True)
                return self.z.read(name)
            except self.r.Error:
                raise e from None
            finally:
                self.r.CURRENT_SETUP = now

    def __getattr__(self, k):
        return getattr(self.z, k)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.z.close()


class SevenZip(ValueError):
    pass


def open_archive(path):
    """ZipFile / RarFile / 7z / tar for a comic. RAR needs bsdtar or unrar."""
    if zipfile.is_zipfile(path):             # many .cbr files are really zips
        return zipfile.ZipFile(path)
    with open(path, "rb") as fh:
        head = fh.read(8)
    if head.startswith(b"Rar!"):
        return _Rar(path)
    if head.startswith(b"7z\xbc\xaf"):
        raise SevenZip("Stackroom can't open 7-Zip comics")
    import tarfile
    if tarfile.is_tarfile(path):
        return _Tar(path)
    raise ValueError("not a comic archive")


class _Tar:
    def __init__(self, path):
        import tarfile
        self.t = tarfile.open(path)

    def namelist(self):
        return self.t.getnames()

    def read(self, name):
        return self.t.extractfile(name).read()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.t.close()


IMG = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".bmp")


def comic_pages(z):
    return sorted((n for n in z.namelist() if n.lower().endswith(IMG)
                   and not n.startswith("__MACOSX") and not os.path.basename(n).startswith(".")),
                  key=core.natural_key)


def whole_pdf(path):
    try:
        with open(path, "rb") as fh:
            if fh.read(1024).find(b"%PDF") < 0:
                return False
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 4096))
            return b"%%EOF" in fh.read()
    except OSError:
        return False


def read_comic(path, rel, top=""):
    ext = os.path.splitext(path)[1].lower()
    f, health, info = {}, "", {}
    if ext in COMIC_EXTS:
        try:
            with open_archive(path) as z:
                names = z.namelist()
                ci = next((n for n in names if n.lower().endswith("comicinfo.xml")), None)
                if ci:
                    try:
                        root = ET.fromstring(z.read(ci))
                        info = {e.tag.split("}")[-1]: (e.text or "").strip() for e in root if e.text}
                    except ET.ParseError:
                        pass
                if not any(n.lower().endswith(IMG) for n in names):
                    health = "No pages inside"
        except SevenZip:
            health = "This is a 7-Zip comic, which Stackroom can't open"
        except Exception as e:
            if type(e).__name__ == "RarCannotExec":
                health = "Opening .cbr comics needs a RAR tool (see the README)"
            elif type(e).__name__ == "PasswordRequired":
                health = "This comic is locked with a password"
            else:
                health = f"This comic won't open ({type(e).__name__})"
    elif ext == ".pdf" and not whole_pdf(path):
        health = "This PDF is cut short or damaged"
    p = parse_comic(os.path.splitext(os.path.basename(path))[0])
    parts = rel.replace("\\", "/").split("/")[:-1]
    mag = any(re.search(r"\bmagazines?\b", x, re.I) for x in [top, *parts]) or \
        (p["month"] and not p["number"]) or "magazine" in info.get("Format", "").lower()
    series = info.get("Series") or p["series"]
    if not series or len(series) < 2:
        series = next((re.sub(r"\s*[(\[](?:19|20)\d\d.*$", "", x) for x in reversed(parts)
                       if not JUNK_DIR.match(x)), "") or "Unsorted"
    series = core.title_case_if_shouty(series)
    num, year = fmt_no(info.get("Number") or p["number"]), info.get("Year") or p["year"]
    month = int(info.get("Month") or p["month"] or 0) if str(info.get("Month") or p["month"] or 0).isdigit() else 0
    if mag and year:
        day = p["day"] if month == p["month"] else 0
        title = f"{series} {f'{day} ' if day else ''}{list(MONTHS)[month - 1].title()} {year}" if month else f"{series} {year}"
        idx = f"{year}{month:02d}" + (f"{day:02d}" if day else "")
    else:
        title = f"{series} #{num}" if num else f"{series} v{p['volume']}" if p["volume"] else series
        idx = num or p["volume"]
        if info.get("Title"):
            title += f": {info['Title']}"
    creators = " & ".join(dict.fromkeys(x.strip() for k in ("Writer", "Penciller")
                                        for x in info.get(k, "").split(",") if x.strip()))
    f = {"title": title, "author": creators, "series": series, "series_index": idx, "year": year,
         "publisher": info.get("Publisher", ""), "description": info.get("Summary", ""),
         "tags": info.get("Genre", ""), "language": info.get("LanguageISO", "")}
    return ("magazine" if mag else "comic"), f, health
