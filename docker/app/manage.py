"""Stackroom - running a library by itself.

A library works in one of two ways:
  alongside   another program (Calibre, Audiobookshelf ...) looks after it; Stackroom follows
  managed     Stackroom looks after it: its database is the truth, a rescan only looks for
              files that came, went or moved, and adding, replacing and renaming happen here
"""
import json
import os
import re
import shutil
import threading
import time

import core
import dedupe
import enrich
import features as F
import files
import scan as S
import sweep
from library_db import author_key
from store import AUDIO, split_authors, tidy_up

TRASH = F.TRASH
MEDIA = S.ALL_EXTS
UNREADY = re.compile(r"\.(?:part|partial|crdownload|download|tmp|temp|!qb|!ut|aria2|filepart|opdownload)$", re.I)


def ext_of(p):
    return os.path.splitext(p)[1].lower()


# ---------------------------------------------------------------------------
# Rescan of a library Stackroom runs
# ---------------------------------------------------------------------------
def found_files(root, job):
    out, n = {}, 0
    stack = [root]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    if e.is_dir(follow_symlinks=False) or (e.is_symlink() and e.is_dir()):
                        if not S.skip_dir(e.name):
                            stack.append(e.path)
                    elif ext_of(e.name) in MEDIA and not e.name.startswith("."):
                        try:
                            out[e.path] = e.stat().st_size
                        except OSError:
                            pass
        except OSError as x:
            raise RuntimeError(f"Couldn't read {d} ({x.strerror}). Nothing was changed.")
        n += 1
        if n % 500 == 0:
            job.say(f"Looking for new files ({len(out):,} seen)")
            job.check()
    return out


def rescan(store, lib, job, stamp):
    root, lid = lib["path"], lib["id"]
    job.start(0, "Looking for new files")
    found = found_files(root, job)
    rows = store.all("""SELECT f.id, f.path, f.size, f.book_id, b.status FROM files f JOIN books b ON b.id=f.book_id WHERE b.lib_id=?""", (lid,))
    if rows and not found:
        raise RuntimeError("Found no books where there were some before, so nothing was changed. Check that the drive is mounted.")
    known = {r["path"] for r in rows}
    new = {p: s for p, s in found.items() if p not in known}
    gone = [r for r in rows if r["path"] not in found]
    # moved or renamed outside Stackroom: same size and name, or same size and type and nothing else like it
    for key in (lambda p, s: (os.path.basename(p).lower(), s), lambda p, s: (ext_of(p), s) if s > 100_000 else None):
        a, b = {}, {}
        for p, s in new.items():
            a.setdefault(key(p, s), []).append(p)
        for r in gone:
            b.setdefault(key(r["path"], r["size"]), []).append(r)
        for k, rs in b.items():
            if k is not None and len(rs) == 1 and len(a.get(k, ())) == 1:
                p = a[k][0]
                with store.tx() as c:
                    c.execute("UPDATE files SET path=? WHERE id=?", (p, rs[0]["id"]))
                    c.execute("UPDATE books SET cover_src='' WHERE id=? AND cover_src LIKE ?", (rs[0]["book_id"], os.path.dirname(rs[0]["path"]) + "%"))
                new.pop(p)
                gone.remove(rs[0])
    with store.tx() as c:
        for r in rows:
            if r["path"] in found and found[r["path"]] != r["size"]:
                c.execute("UPDATE files SET size=? WHERE id=?", (found[r["path"]], r["id"]))
        lost = {}
        for r in gone:
            if r["status"] in ("ok", "merged"):
                lost.setdefault(r["book_id"], []).append(r["id"])
        n_gone = 0
        for bid, ids in lost.items():
            left = c.execute("SELECT COUNT(*) FROM files WHERE book_id=?", (bid,)).fetchone()[0] - len(ids)
            if left:
                c.execute(f"DELETE FROM files WHERE id IN ({','.join('?' * len(ids))})", ids)
                refresh_formats(c, bid)
            elif c.execute("UPDATE books SET status='missing' WHERE id=? AND status='ok'", (bid,)).rowcount:
                n_gone += 1
        away = {r["id"] for r in gone}
        for bid in {r["book_id"] for r in rows if r["status"] == "missing" and r["id"] not in away}:
            c.execute("UPDATE books SET status='ok' WHERE id=?", (bid,))
        c.execute("UPDATE books SET seen=? WHERE lib_id=? AND status<>'missing'", (stamp, lid))
    added = take_in(store, lib, sorted(new, key=core.natural_key), job, stamp) if new else []
    return store.val("SELECT COUNT(*) FROM books WHERE lib_id=? AND status='ok'", (lid,)), added, n_gone


def refresh_formats(c, bid):
    fs = c.execute("SELECT ext, size FROM files WHERE book_id=?", (bid,)).fetchall()
    c.execute("UPDATE books SET formats=?, size=?, listen=? WHERE id=?",
              (",".join(sorted({f[0].lstrip(".") for f in fs})), sum(f[1] for f in fs), int(any(f[0] in AUDIO for f in fs)), bid))


def add_file(c, bid, path):
    n = c.execute("SELECT COALESCE(MAX(pos),-1)+1 FROM files WHERE book_id=?", (bid,)).fetchone()[0]
    c.execute("INSERT INTO files(book_id,path,ext,size,pos) VALUES(?,?,?,?,?)", (bid, path, ext_of(path), os.path.getsize(path), n))
    refresh_formats(c, bid)


def take_in(store, lib, paths, job, stamp):
    """New files in a managed library: another format of a book we have, or a new book."""
    root, left, ids = lib["path"], [], []
    for p in paths:
        d, stem = os.path.dirname(p), os.path.splitext(os.path.basename(p))[0].lower()
        near = store.all("""SELECT f.book_id, f.path, f.ext FROM files f JOIN books b ON b.id=f.book_id
                            WHERE b.lib_id=? AND b.status='ok' AND f.path>=? AND f.path<?""", (lib["id"], d + os.sep, d + chr(ord(os.sep) + 1)))
        near = [r for r in near if os.path.dirname(r["path"]) == d]
        same = {r["book_id"] for r in near if os.path.splitext(os.path.basename(r["path"]))[0].lower() == stem and r["ext"] != ext_of(p)}
        if len(same) != 1 and ext_of(p) in AUDIO:                  # one more part of the audiobook in this folder
            same = {r["book_id"] for r in near if r["ext"] in AUDIO}
        if len(same) == 1 and not (ext_of(p) in S.COMIC_EXTS):
            with store.tx() as c:
                bid = same.pop()
                add_file(c, bid, p)
                if ext_of(p) in AUDIO:
                    fs = sorted((r["path"], r["id"]) for r in c.execute("SELECT id, path FROM files WHERE book_id=?", (bid,)))
                    for i, (_, fid) in enumerate(sorted(fs, key=lambda x: core.natural_key(x[0]))):
                        c.execute("UPDATE files SET pos=? WHERE id=?", (i, fid))
        else:
            left.append(p)
    job.start(len(left), "Reading new books")
    want = set(left)
    out = []
    books = [p for p in left if ext_of(p) in core.EBOOK_EXTS and not (lib["kind"] == "comics")]
    for d in dict.fromkeys(os.path.dirname(p) for p in books):
        for b in core.scan_library(root, False, True, job.log, start=d, shallow=True):
            b.files = [f for f in b.files if f in want]
            if b.files:
                out.append(S.from_engine(root, b))
        job.check()
    for p in left:
        if ext_of(p) in S.COMIC_EXTS or (lib["kind"] == "comics" and ext_of(p) in (".pdf", ".epub")):
            kind, f, health = S.read_comic(p, os.path.relpath(p, root), os.path.basename(root))
            out.append((S._key(root, p), kind, f, S._sizes([p]), {"health": health}))
    if any(ext_of(p) in AUDIO for p in left) and lib["kind"] != "comics":
        for it in sweep.scan(store, root, job):
            if set(it.sources) & want:
                out.append(S.audio_row(store, root, it))
    for key, kind, f, files, extra in out:
        files = [x for x in files if x[0] in want]
        if not files:
            continue
        with store.tx() as c:
            ids.append(store.upsert(c, lib["id"], free_key(c, lib["id"], key), kind, f, files, stamp, **extra))
        job.step()
    return ids


def free_key(c, lid, key):
    k, n = key, 2
    while c.execute("SELECT 1 FROM books WHERE lib_id=? AND src_key=? AND status<>'missing'", (lid, k)).fetchone():
        k, n = f"{key}#{n}", n + 1
    return k


# ---------------------------------------------------------------------------
# Switching between the two ways
# ---------------------------------------------------------------------------
def writable(path):
    t = os.path.join(path, ".stackroom-test")
    try:
        with open(t, "w"):
            pass
        os.remove(t)
        return True
    except OSError:
        return False


def take_over(store, lid, job):
    lib = store.one("SELECT * FROM libraries WHERE id=?", (lid,))
    if not writable(lib["path"]):
        raise RuntimeError("Stackroom can't write to that folder yet, so nothing was switched. In Docker, remove \u201c:ro\u201d from that folder's line and restart.")
    job.say("Reading it one last time")
    S.scan(store, lib, job)
    with store.tx() as c:
        n = c.execute("SELECT COUNT(*) FROM books WHERE lib_id=? AND status='ok'", (lid,)).fetchone()[0]
        c.execute("UPDATE libraries SET managed=1, allow_changes=1, was=kind, kind=CASE kind WHEN 'calibre' THEN 'mixed' ELSE kind END WHERE id=?", (lid,))
        c.execute("DELETE FROM chunks WHERE lib_id=?", (lid,))
        if lib["kind"] == "calibre":
            c.execute("UPDATE sync_items SET state='' WHERE service='calibre' AND book_id IN (SELECT id FROM books WHERE lib_id=?)", (lid,))
            # Calibre keeps corrections in its database, not in the files
            c.execute("UPDATE books SET dirty=? WHERE lib_id=? AND status='ok' AND dirty=0", (time.time(), lid))
    return f"Stackroom now runs {lib['name']}. All {n:,} books, covers and corrections are kept, and no file was moved."


def renamed(store, lid):
    return [r["label"] for r in store.all("SELECT label, meta FROM batches WHERE undone=0 AND meta LIKE '%\"organised\"%'")
            if json.loads(r["meta"]).get("organised") == lid]


def give_back(store, lid, job):
    lib = store.one("SELECT * FROM libraries WHERE id=?", (lid,))
    if lib["was"] == "calibre":
        if renamed(store, lid):
            raise RuntimeError("Calibre still expects its own folder names. Undo the renames in History first, then switch back.")
        if not os.path.isfile(os.path.join(lib["path"], "metadata.db")):
            raise RuntimeError("Calibre's metadata.db is no longer in that folder, so it can't follow Calibre again.")
    with store.tx() as c:
        c.execute("UPDATE libraries SET managed=0, kind=CASE WHEN was<>'' THEN was ELSE kind END, was='' WHERE id=?", (lid,))
        if lib["was"] == "calibre":
            c.execute("UPDATE libraries SET allow_changes=0 WHERE id=?", (lid,))
        else:                                                     # the folder reader knows books by where they are
            rows = c.execute("SELECT id, kind FROM books WHERE lib_id=?", (lid,)).fetchall()
            c.execute("UPDATE books SET src_key='~' || id WHERE lib_id=?", (lid,))
            for r in rows:
                f = c.execute("SELECT path FROM files WHERE book_id=? ORDER BY pos LIMIT 1", (r["id"],)).fetchone()
                if f:
                    k = S._key(lib["path"], os.path.splitext(f[0])[0] if r["kind"] == "ebook" else f[0])
                    c.execute("UPDATE OR IGNORE books SET src_key=? WHERE id=?", (k, r["id"]))
    S.scan(store, store.one("SELECT * FROM libraries WHERE id=?", (lid,)), job, full=True)
    return f"{lib['name']} follows {'Calibre' if lib['was'] == 'calibre' else 'its folders'} again. Your corrections are kept."


# ---------------------------------------------------------------------------
# Folder names: Author / Series / Title
# ---------------------------------------------------------------------------
def comic_place(root, b, ext):
    s = core.sanitize(b["series"] or b["title"])
    i = b["series_index"] or ""
    yr = f" ({b['year']})" if b["year"] else ""
    if b["kind"] == "magazine":
        m = re.fullmatch(r"(\d{4})(\d\d)(\d\d)?", i)
        name = f"{s} " + "-".join(filter(None, m.groups())) if m and m.group(2) != "00" else core.sanitize(b["title"])
    else:
        no = f"{int(float(i)):03d}" + (f"{float(i) % 1:.2g}"[1:] if float(i) % 1 else "") if re.fullmatch(r"\d+(\.\d+)?", i) else i
        name = f"{s} #{no}{yr}" if no else core.sanitize(b["title"])
    top = os.path.basename(root.rstrip("/\\")).lower()
    shelf = "Magazines" if b["kind"] == "magazine" else "Comics"
    return os.path.join(root, *([] if top in (shelf.lower(), "comic", "magazine") else [shelf]), s), core.sanitize(name) + ext


def place_of(store, root, b, paths):
    """Where this book belongs: [(from, to)]"""
    if b["kind"] in ("comic", "magazine"):
        out = []
        for p in paths:
            d, n = comic_place(root, b, ext_of(p))
            out.append((p, os.path.join(d, n)))
        return out
    x = F.engine_book(store, b)
    x.files, x.extras = list(paths), []
    if b["kind"] == "audio" or all(ext_of(p) in AUDIO for p in paths):
        x.kind = "audio"
    folder = x.dest_folder(root)
    names, used, out = core._plan_names(x, False, None, True), set(), []
    many = sum(ext_of(p) in AUDIO for p in paths) > 1
    for src, name, _ in names:
        if x.kind == "ebook" and many and ext_of(src) in AUDIO or name.lower() in used:
            name = os.path.basename(src)
        if name.lower() in used:
            st, e = os.path.splitext(name)
            name = f"{st} ({len(used) + 1}){e}"
        used.add(name.lower())
        out.append((src, os.path.join(folder, name)))
    return out


def plan(store, b, root, taken):
    """Moves for one book, with room made when something else already has the name."""
    from files import alone
    paths = [f["path"] for f in store.files(b["id"]) if os.path.isfile(f["path"])]
    if not paths or (b["kind"] in ("ebook", "audio") and not b["author"]) or not b["title"]:
        return None
    mv = place_of(store, root, b, paths)
    mine = {os.path.normcase(p) for p in paths}
    folder = os.path.dirname(mv[0][1])
    d = alone(paths) if b["kind"] in ("ebook", "audio") else ""
    if d and os.path.normcase(d) != os.path.normcase(root):          # covers, cue sheets and the like come along
        for f in sorted(os.listdir(d)):
            p = os.path.join(d, f)
            if os.path.isfile(p) and os.path.normcase(p) not in mine and not f.startswith("."):
                mv.append((p, os.path.join(folder, f)))
                mine.add(os.path.normcase(p))

    def free(dst):
        k = os.path.normcase(dst)
        return k not in taken and (not os.path.exists(dst) or k in mine)
    n = 1
    while True:
        out = mv if n == 1 else [(s, os.path.join(f"{folder} ({n})", os.path.basename(t))) for s, t in mv] if b["kind"] in ("ebook", "audio") \
            else [(s, f"{os.path.splitext(t)[0]} ({n}){ext_of(t)}") for s, t in mv]
        if all(free(t) for _, t in out):
            break
        n += 1
        if n > 60:
            return None
    taken.update(os.path.normcase(t) for _, t in out)
    return [(s, t) for s, t in out if s != t]


def organise_lib(store, bid):
    return store.one("SELECT l.* FROM libraries l JOIN books b ON b.lib_id=l.id WHERE b.id=?", (bid,))


def preview(store, ids, most=300):
    libs = {l["id"]: l for l in store.all("SELECT * FROM libraries WHERE managed=1")}
    taken, out, n, off = set(), [], 0, 0
    for bid in ids[:4000]:
        b = store.one("SELECT * FROM books WHERE id=? AND status='ok'", (bid,))
        if not b or b["lib_id"] not in libs:
            off += bool(b)
            continue
        root = libs[b["lib_id"]]["path"]
        mv = plan(store, b, root, taken)
        if mv:
            n += 1
            if len(out) < most:
                f = next(((s, t) for s, t in mv if ext_of(s) in MEDIA), mv[0])
                out.append({"id": bid, "title": b["title"], "from": os.path.relpath(f[0], root), "to": os.path.relpath(f[1], root), "files": len(mv)})
    return {"items": out, "change": n, "looked": min(len(ids), 4000), "total": len(ids), "off": off}


def move(src, dst):
    files.make_dirs(os.path.dirname(dst))
    if os.path.exists(dst) and not os.path.samefile(src, dst):
        raise OSError(f"{dst} is already there")
    try:
        os.rename(src, dst)
    except OSError:                                                # another drive: copy, compare, then remove
        t = dst + ".part"
        shutil.copy2(src, t)
        if os.path.getsize(t) != os.path.getsize(src):
            os.remove(t)
            raise OSError("the copy came out a different size")
        os.replace(t, dst)
        os.remove(src)
    files.like_parent(dst)


def organise(store, ids, job):
    libs = {l["id"]: l for l in store.all("SELECT * FROM libraries WHERE managed=1")}
    job.start(len(ids), "Renaming folders")
    taken, total, failed = set(), 0, 0
    by = {}
    for i in ids:
        b = store.one("SELECT lib_id FROM books WHERE id=? AND status='ok'", (i,))
        if b and b[0] in libs:
            by.setdefault(b[0], []).append(i)
    for lid, mine in by.items():
        root = libs[lid]["path"]
        for k in range(0, len(mine), 500):                         # one entry in History per 500 books
            moves, n = [], 0
            with store.tx() as c:
                batch = store.new_batch(c, "Renamed folders")
            try:
                for bid in mine[k:k + 500]:
                    b = store.one("SELECT * FROM books WHERE id=?", (bid,))
                    job.say(f"Moving {b['title']}")
                    mv, did = plan(store, b, root, taken) or [], []
                    try:
                        for s, t in mv:
                            move(s, t)
                            did.append([s, t])
                    except OSError as e:
                        for s, t in reversed(did):
                            move(t, s)
                        failed += 1
                        job.log(f"{b['title']}: {e}")
                        did = []
                    if did:
                        with store.tx() as c:
                            for s, t in did:
                                c.execute("UPDATE files SET path=? WHERE path=?", (t, s))
                                c.execute("UPDATE books SET cover_src=? WHERE cover_src=?", (t, s))
                        moves += did
                        n += 1
                        tidy_up({os.path.dirname(s) for s, _ in did}, [root])
                    job.step()
            finally:
                with store.tx() as c:
                    if moves:
                        c.execute("UPDATE batches SET label=?, meta=? WHERE id=?", (f"Renamed the folders of {n:,} book{'' if n == 1 else 's'}",
                                                                                    json.dumps({"moves": moves, "organised": lid}), batch))
                    else:
                        c.execute("DELETE FROM batches WHERE id=?", (batch,))
                total += n
    return f"{total:,} book{'' if total == 1 else 's'} renamed" + (f"; {failed:,} couldn't be moved (see details)" if failed else "")


# ---------------------------------------------------------------------------
# Adding books
# ---------------------------------------------------------------------------
def home_for(store, kind, wish=None):
    """The library new books of this kind go to."""
    fit = {"audio": ("audio", "mixed"), "ebook": ("mixed",), "comic": ("comics", "mixed"), "magazine": ("comics", "mixed")}[kind]
    ls = [l for l in store.all("SELECT * FROM libraries WHERE allow_changes=1 AND kind<>'calibre' ORDER BY managed DESC, id") if l["kind"] in fit]
    if wish:
        return next((l for l in ls if l["id"] == wish), None)
    if not ls:
        return None
    n = dict(store.all("SELECT lib_id, COUNT(*) FROM books WHERE status='ok' AND kind=? GROUP BY lib_id", (kind,)))
    return max(ls, key=lambda l: (l["kind"] == fit[0], n.get(l["id"], 0)))


def same_file(store, path):
    n = os.path.getsize(path)
    for r in store.all("""SELECT f.path, b.title, b.id FROM files f JOIN books b ON b.id=f.book_id
                          WHERE f.size=? AND b.status IN ('ok','merged') LIMIT 50""", (n,)):
        try:
            if enrich.file_fingerprint(r["path"]) == enrich.file_fingerprint(path):
                return r
        except OSError:
            continue
    return None


def inside(path):
    """What a book holds, apart from the details and cover Stackroom may have written into it."""
    ext = ext_of(path)
    try:
        if ext in (".epub", ".cbz"):
            import zipfile
            with zipfile.ZipFile(path) as z:
                return ext, tuple(sorted((i.filename, i.CRC) for i in z.infolist() if i.file_size and not re.search(
                    r"(?i)(?:\.opf|comicinfo\.xml|mimetype|cover[^/]*\.(?:jpe?g|png|gif|webp))$", i.filename)))
        if ext in AUDIO:
            t = core.mutagen.File(path).info
            return ext, round(t.length, 1), getattr(t, "bitrate", 0) // 1000
    except Exception:
        pass
    return None


def have_already(store, f, kind, paths):
    """The same recording or the same text, even when its details were saved into the file since."""
    who = split_authors(f["author"]) or ["\0"]
    t = dedupe.norm_title(f["title"])
    for r in store.all(f"""SELECT b.id, b.title FROM books b WHERE b.status IN ('ok','merged') AND b.kind=? AND (b.id IN (SELECT x.book_id FROM book_authors x
                           JOIN authors a ON a.id=x.author_id WHERE a.name IN ({','.join('?' * len(who))})) OR (b.series=? AND b.series<>'' AND b.series_index=?))""",
                       (kind, *who, f.get("series", ""), f.get("series_index", ""))):
        if dedupe.norm_title(r["title"]) != t:
            continue
        old = [x["path"] for x in store.files(r["id"]) if os.path.isfile(x["path"]) and ext_of(x["path"]) in {ext_of(p) for p in paths}]
        if len(old) == len(paths) and old:
            a, b = [inside(p) for p in paths], [inside(p) for p in old]
            if None not in a and None not in b and sorted(map(repr, a)) == sorted(map(repr, b)):
                return r["title"]
    return ""


def same_book(store, lid, f, kind):
    t = dedupe.norm_title(f["title"])
    who = {author_key(a) for a in split_authors(f["author"])}
    for r in store.all("""SELECT b.* FROM books b WHERE b.status='ok' AND b.lib_id=? AND b.kind=? AND b.id IN
                          (SELECT x.book_id FROM book_authors x JOIN authors a ON a.id=x.author_id WHERE a.name IN (%s))"""
                       % ",".join("?" * len(split_authors(f["author"]))), (lid, kind, *split_authors(f["author"]))):
        if dedupe.norm_title(r["title"]) == t and who & {author_key(a) for a in split_authors(r["author"])}:
            return r
    return None


class Quiet:
    """A stand-in for a job when nobody is watching."""
    stop, logs = False, ()

    def __getattr__(self, k):
        return lambda *a, **kw: None


def read_unit(store, top, unit, sound=None):
    """Books in one dropped file or folder: (key, kind, fields, files, extra)
    sound: a dict that remembers the audio in this folder between calls"""
    if os.path.isfile(unit):
        paths, start, shallow = [unit], top, True
    else:
        paths = [os.path.join(d, f) for d, ds, fs in os.walk(unit) for f in fs if ext_of(f) in MEDIA]
        start, shallow = unit, False
    want, out = set(paths), []
    for p in sorted(paths, key=core.natural_key):
        if ext_of(p) in S.COMIC_EXTS:
            kind, f, health = S.read_comic(p, os.path.relpath(p, top), "")
            out.append((S._key(top, p), kind, f, S._sizes([p]), {"health": health}))
    if any(ext_of(p) in AUDIO for p in paths):                       # audio is read the way a whole audio library is
        sound = {} if sound is None else sound
        if "items" not in sound:
            sound["items"] = sweep.scan(store, top, Quiet())
        for it in sound["items"]:
            if it.sources and set(it.sources) <= want:
                row = S.audio_row(store, top, it)
                f, tags = row[2], core.read_audio_metadata(it.sources[0], multi=len(it.sources) > 1) or {}
                t = core.clean_text(tags.get("title") or "", tags.get("author") or "")[0]
                if len(t) > 2 and not enrich.is_generic_title(t) and f.get("author") and not re.match(r"(?i)(?:chapter|track|part|disc|cd)\b", t) \
                        and author_key(store.canon_authors(tags.get("author"))) == author_key(split_authors(f["author"])[0]):
                    f["title"] = t                                   # a download's folder name is often worse than its tags
                out.append(row)
    if any(ext_of(p) in core.EBOOK_EXTS for p in paths):
        for b in core.scan_library(top, False, True, lambda *a: None, start=start, shallow=shallow):
            if set(b.files) <= want:
                out.append(S.from_engine(top, b))
    return out


class Doubt(Exception):
    """Left where it is, for a reason."""


def add_book(store, row, wish=None):
    """Move one book from outside into the right library. Returns (book id or None, library)."""
    key, kind, f, files, extra = row
    paths = [p for p, _ in files]
    if extra.get("health"):
        raise Doubt(extra["health"])
    lib = home_for(store, kind, wish)
    if not lib:
        raise Doubt("There is no library for this yet. Under Libraries, let Stackroom run one, or turn on file changes.")
    for p in paths:
        hit = same_file(store, p)
        if hit:
            raise FileExistsError(f"You already have this file: {hit['title']}")
    root = lib["path"]
    f = dict(f)
    f["author"] = store.canon_authors(f.get("author"))
    if kind in ("ebook", "audio"):
        f["title"] = F.clean_title(f["title"], f["author"], f.get("series", ""), f.get("series_index", ""))[0].get("title", f["title"])
    t = have_already(store, f, kind, paths)
    if t:
        raise FileExistsError(f"You already have this: {t}")
    have = same_book(store, lib["id"], f, kind) if kind == "ebook" and f["author"] else None
    if have:                                                        # the same book in a format you don't have yet
        fl = store.files(have["id"])
        if fl and all(ext_of(p) not in {x["ext"] for x in fl} for p in paths):
            stem = os.path.splitext(fl[0]["path"])[0]
            for p in paths:
                move(p, stem + ext_of(p))
            if lib["managed"]:
                with store.tx() as c:
                    for p in paths:
                        add_file(c, have["id"], stem + ext_of(p))
            return have["id"], lib

    class B(dict):
        def __getitem__(self, k):
            return dict.get(self, k, "")
    b = B(f, id=0, kind=kind, duration=extra.get("duration", 0))
    if kind in ("ebook", "audio") and not f["author"]:
        b["author"] = "Unknown Author"
    mv = place_of(store, root, b, paths)
    if extra.get("cover_src") and os.path.isfile(extra["cover_src"]):
        mv.append((extra["cover_src"], os.path.join(os.path.dirname(mv[0][1]), "cover" + ext_of(extra["cover_src"]))))
    n, first = 1, mv
    while any(os.path.exists(t) for _, t in mv):
        n += 1
        mv = [(s, os.path.join(os.path.dirname(t) + f" ({n})", os.path.basename(t))) if kind in ("ebook", "audio")
              else (s, f"{os.path.splitext(t)[0]} ({n}){ext_of(t)}") for s, t in first]
    for s, t in mv:
        move(s, t)
    to = dict(mv)
    if not lib["managed"]:
        return None, lib
    if extra.get("cover_src"):
        extra = {**extra, "cover_src": to.get(extra["cover_src"], "")}
    with store.tx() as c:
        k = S._key(root, os.path.splitext(to[paths[0]])[0] if kind == "ebook" else to[paths[0]])
        bid = store.upsert(c, lib["id"], free_key(c, lib["id"], k), kind, f, S._sizes([to[p] for p in paths]), int(time.time()), **extra)
    return bid, lib


# ---------------------------------------------------------------------------
# The drop folder
# ---------------------------------------------------------------------------
ASIDE = ("_Already have", "_Needs a look", "_Leftovers")
_seen = {}


def drop_set(store):
    d = {"path": "", "on": False, "look": "fill", "ebook": None, "audio": None, "comic": None}
    try:
        d.update(json.loads(store.setting("drop") or "{}"))
    except ValueError:
        pass
    return d


def waiting(top):
    """Things in the drop folder that have stopped growing."""
    out = []
    now = time.time()
    for e in os.scandir(top):
        if e.name in ASIDE or e.name.startswith(".") or S.skip_dir(e.name):
            continue
        fs = [e.path] if e.is_file() else [os.path.join(d, f) for d, _, ff in os.walk(e.path) for f in ff]
        if not any(ext_of(f) in MEDIA for f in fs) or any(UNREADY.search(f) for f in fs):
            continue
        try:
            sig = tuple(sorted((f, os.path.getsize(f)) for f in fs))
        except OSError:
            continue
        was = _seen.get(e.path)
        if was is None or was[0] != sig:
            _seen[e.path] = (sig, now)
        elif now - was[1] >= 20:
            out.append(e.path)
    for k in [k for k in _seen if not os.path.exists(k)]:
        del _seen[k]
    return sorted(out, key=core.natural_key)


def put_aside(top, unit, where, why, job):
    d = os.path.join(top, where)
    os.makedirs(d, exist_ok=True)
    n, t = 1, os.path.join(d, os.path.basename(unit))
    while os.path.exists(t):
        n += 1
        s, e = os.path.splitext(os.path.basename(unit))
        t = os.path.join(d, f"{s} ({n}){e}")
    shutil.move(unit, t)
    job.log(f"{os.path.basename(unit)}: {why}")


def intake(store, job, units=None):
    """Bring in everything that is ready. Returns (message, new book ids, libraries to rescan)."""
    s = drop_set(store)
    top = s["path"]
    units = waiting(top) if units is None else units
    job.start(len(units), "Bringing in new books")
    ids, libs, have, odd, sound = [], {}, 0, 0, {}
    for u in units:
        job.say(f"Adding {os.path.basename(u)}")
        left_alone = False
        try:
            rows = read_unit(store, top, u, sound)
        except Exception as e:
            put_aside(top, u, "_Needs a look", f"couldn't be read ({e})", job)
            odd += 1
            job.step()
            continue
        for row in rows:
            try:
                bid, lib = add_book(store, row, s.get("comic" if row[1] == "magazine" else row[1]))
                if bid:
                    ids.append(bid)
                else:
                    libs[lib["id"]] = lib
            except FileExistsError as e:
                have += 1
                for p, _ in row[3]:
                    if os.path.exists(p):
                        put_aside(top, p, "_Already have", str(e), job)
            except Doubt as e:
                odd += 1
                if "no library" in str(e):
                    left_alone = True
                    job.log(f"{os.path.basename(u)}: {e}")
                else:
                    for p, _ in row[3]:
                        if os.path.exists(p):
                            put_aside(top, p, "_Needs a look", str(e), job)
            except OSError as e:
                odd += 1
                left_alone = True
                job.log(f"{os.path.basename(u)}: {e}")
        if os.path.isdir(u) and not left_alone:
            for d, ds, fs in os.walk(u, topdown=False):
                if not os.listdir(d):
                    os.rmdir(d)
            if os.path.isdir(u):
                rest = [f for d, _, fs in os.walk(u) for f in fs]
                put_aside(top, u, "_Needs a look" if any(ext_of(f) in MEDIA for f in rest) else "_Leftovers", "extra files that aren't books", job)
        if not rows and os.path.exists(u):
            put_aside(top, u, "_Needs a look", "no book was recognised in it", job)
            odd += 1
        _seen.pop(u, None)
        job.step()
    ids = list(dict.fromkeys(ids))
    if ids:
        with store.tx() as c:
            store.new_batch(c, f"Added {len(ids):,} book{'' if len(ids) == 1 else 's'} from the drop folder", added=ids)
    n = len(ids) + len(libs)
    msg = f"{len(ids):,} added" + (f", more follow after a rescan" if libs else "") + (f", {have:,} you already had" if have else "") + (f", {odd:,} need a look" if odd else "")
    return msg if n or have or odd else "Nothing new", ids, list(libs.values())


# ---------------------------------------------------------------------------
# Replacing a file, and the trash
# ---------------------------------------------------------------------------
def put_file(store, bid, tmp, ext, label):
    """Add a format to a book, or replace the one it has. The old file goes to the trash folder."""
    b = store.one("SELECT b.*, l.path AS root, l.managed FROM books b JOIN libraries l ON l.id=b.lib_id WHERE b.id=?", (bid,))
    if not b or not b["managed"]:
        raise ValueError("Files can be added or replaced only in a library that Stackroom runs. You can switch it under Libraries.")
    fl = store.files(bid)
    old = [f for f in fl if f["ext"] == ext]
    if len(old) > 1:
        raise ValueError(f"This book has {len(old)} {ext[1:].upper()} files, so Stackroom can't tell which one to replace.")
    dst = old[0]["path"] if old else os.path.splitext(fl[0]["path"])[0] + ext if fl else place_of(store, b["root"], b, ["x" + ext])[0][1]
    stamp = time.strftime("%Y-%m-%d_%H%M%S")

    def work(c, batch, moves):
        if old and os.path.exists(dst):
            t = os.path.join(b["root"], TRASH, stamp, os.path.relpath(dst, b["root"]))
            os.makedirs(os.path.dirname(t), exist_ok=True)
            os.rename(dst, t)
            moves.append([dst, t])
        files.make_dirs(os.path.dirname(dst))
        shutil.copyfile(tmp, dst + ".part")
        os.replace(dst + ".part", dst)
        files.like_parent(dst)
        if old:
            c.execute("UPDATE files SET size=? WHERE id=?", (os.path.getsize(dst), old[0]["id"]))
            refresh_formats(c, bid)
        else:
            add_file(c, bid, dst)
        c.execute("UPDATE books SET health='', dirty=? WHERE id=?", (time.time(), bid))
        for s in ("t", "l"):                                      # an old "no cover" mark must not stick
            p = F.cover_path(store, bid, b["cover_v"], s)
            for q in (p, p + ".none"):
                if os.path.exists(q) and not b["cover_v"]:
                    os.remove(q)
    return F.with_moves(store, label, work, put=[bid, dst])[0], dst


def trash_info(store):
    out = []
    for l in store.all("SELECT * FROM libraries WHERE allow_changes=1"):
        d, n, size = os.path.join(l["path"], TRASH), 0, 0
        for r, _, fs in os.walk(d):
            for f in fs:
                if f != ".ignore":
                    n += 1
                    try:
                        size += os.path.getsize(os.path.join(r, f))
                    except OSError:
                        pass
        if n:
            out.append({"id": l["id"], "name": l["name"], "files": n, "size": size, "path": d})
    return out


def empty_trash(store, lid):
    l = store.one("SELECT * FROM libraries WHERE id=? AND allow_changes=1", (lid,))
    if not l:
        raise ValueError("That library's files are read-only.")
    d = os.path.join(l["path"], TRASH)
    for e in os.scandir(d) if os.path.isdir(d) else []:
        if e.is_dir(follow_symlinks=False):
            shutil.rmtree(e.path)
        elif e.name != ".ignore":
            os.remove(e.path)
