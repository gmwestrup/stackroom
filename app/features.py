"""Stackroom - covers, clean-up, metadata, duplicates, author merging, export."""
import hashlib
import io
import json
import os
import re
import shutil
import threading
import time
import zipfile
from collections import defaultdict
from types import SimpleNamespace
from xml.sax.saxutils import escape

import authors as author_engine
import core
import dedupe
import enrich
import lookup
from library_db import author_key
from names import clean_title, normalize_author
from scan import comic_pages, open_archive, COMIC_EXTS
from store import split_authors

try:
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = 120_000_000
except ImportError:
    Image = None


# ---------------------------------------------------------------------------
# Covers
# ---------------------------------------------------------------------------
_cover_gate = threading.Semaphore(3)


def cover_path(store, bid, v, size="t"):
    return os.path.join(store.data, "covers", size, str(bid // 1000), f"{bid}-{v}.jpg")


def custom_cover(store, bid, v):
    return os.path.join(store.data, "covers", "chosen", str(bid // 1000), f"{bid}-{v}.jpg")


def to_jpeg(data, side):
    if Image is None:
        return data
    im = Image.open(io.BytesIO(data))
    im.draft("RGB", (side, side))
    im = im.convert("RGB")
    im.thumbnail((side, side))
    out = io.BytesIO()
    im.save(out, "JPEG", quality=84)
    return out.getvalue()


def raw_cover(store, b):
    """Bytes of the best cover we have on disk for a book, or b''."""
    p = custom_cover(store, b["id"], b["cover_v"])
    for path in (p if b["cover_v"] else "", b["cover_src"]):
        if path and os.path.isfile(path):
            with open(path, "rb") as fh:
                return fh.read()
    for f in store.files(b["id"]):
        path, ext = f["path"], f["ext"]
        try:
            if ext in COMIC_EXTS:
                with open_archive(path) as z:
                    pages = comic_pages(z)
                    if pages:
                        return z.read(pages[0])
            elif ext == ".pdf":
                import pymupdf
                with pymupdf.open(path) as d:
                    return d[0].get_pixmap(dpi=90).tobytes("jpeg")
            else:
                data = enrich.embedded_cover(path)
                if data:
                    return data
        except Exception:
            continue
        if ext in core.AUDIO_EXTS:
            break                                    # the first part is enough
    return b""


def get_cover(store, b, side=400):
    """Path of a cached thumbnail, made on first view. None = no cover."""
    size = "t" if side <= 400 else "l"
    p = cover_path(store, b["id"], b["cover_v"], size)
    none = p + ".none"
    if os.path.exists(p):
        return p
    if os.path.exists(none) and time.time() - os.path.getmtime(none) < 86400:
        return None
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with _cover_gate:
        try:
            data = raw_cover(store, b)
            data = to_jpeg(data, side) if data else b""
        except Exception:
            data = b""
    if not data:
        open(none, "w").close()
        return None
    tmp = f"{p}.{threading.get_ident()}"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, p)
    return p


def set_cover(store, c, batch, bid, data):
    """Keep a chosen cover in Stackroom's own folder (your files are not touched)."""
    jpg = to_jpeg(data, 1600)
    v = int(time.time() * 1000) % 2_000_000_000
    p = custom_cover(store, bid, v)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as fh:
        fh.write(jpg)
    store.edit(c, batch, bid, {"cover_v": v})


def fetch_image(url):
    if not re.match(r"https?://", url or ""):
        raise ValueError("That isn't a web address for a picture.")
    data = enrich._get(url, raw=True)
    if len(data) < 1500 or not enrich.image_size(data)[0]:
        raise ValueError("There was no usable picture at that address.")
    return data


# ---------------------------------------------------------------------------
# Title clean-up (rules only, no internet)
# ---------------------------------------------------------------------------
def save_suggestion(c, bid, kind, new, reason, score, source, cover=""):
    c.execute("DELETE FROM suggestions WHERE book_id=? AND kind=? AND status='pending'", (bid, kind))
    c.execute("""INSERT OR IGNORE INTO suggestions(book_id,kind,proposal,reason,score,source,cover_url)
                 VALUES(?,?,?,?,?,?,?)""",
              (bid, kind, json.dumps(new, sort_keys=True), reason, score, source, cover))


def warm_covers(store, job, lib_id):
    """Comics open fastest when their covers are ready before you browse."""
    rows = store.all("SELECT id,cover_v,cover_src,kind FROM books WHERE status='ok' AND lib_id=? AND health=''", (lib_id,))
    job.start(len(rows), "Preparing covers")
    for b in rows:
        get_cover(store, b)
        job.step()


def run_cleanup(store, job, ids=None):
    """Title rules for every book, or only for the ones a scan changed."""
    if ids is not None and not ids:
        return "no titles changed"
    known = {r[0].lower() for r in store.all("""SELECT series FROM books WHERE status='ok' AND series<>''
             GROUP BY series HAVING COUNT(*)>1""")}
    total = store.val("SELECT COUNT(*) FROM books WHERE status='ok' AND kind IN ('ebook','audio')")
    job.start(total, "Checking titles")
    writers = {author_key(r[0]): r[0] for r in store.all("""SELECT a.name FROM authors a JOIN book_authors x ON x.author_id=a.id
               GROUP BY a.id HAVING COUNT(*)>1""") if " " in r[0]}
    spell = {}
    for r in store.all("SELECT series, COUNT(*) FROM books WHERE status='ok' AND series<>'' GROUP BY series ORDER BY 2"):
        spell[dedupe.norm_title(r[0])] = r[0]
    with store.tx() as c:
        if ids is None:
            c.execute("DELETE FROM suggestions WHERE kind='clean' AND status='pending'")
        else:
            total = len(ids)
            job.start(total, "Checking titles")
            c.executemany("DELETE FROM suggestions WHERE kind='clean' AND status='pending' AND book_id=?", [(i,) for i in ids])
    want = sorted(set(ids)) if ids is not None else None
    last = found = 0
    while True:
        part = ""
        if want is not None:
            part, want = f"AND id IN ({','.join(map(str, want[:2000])) or 0})", want[2000:]
        rows = store.all(f"""SELECT id,title,author,series,series_index,narrator,edits FROM books
            WHERE id>? {part} AND status='ok' AND kind IN ('ebook','audio') ORDER BY id LIMIT 2000""", (last,))
        if not rows and not want:
            return f"{found:,} titles could be tidied"
        out = []
        for b in rows:
            new, why, score = clean_title(b["title"], b["author"], b["series"], b["series_index"], b["narrator"], known)
            k = author_key(b["title"])
            if k in writers and author_key(b["author"]) not in writers and author_key(b["author"]) != k:
                new, why, score = {"title": b["author"], "author": writers[k]}, ["title and author look swapped"], 80
            s = new.get("series") or b["series"]
            if s and spell.get(dedupe.norm_title(s), s) != s:
                new["series"] = spell[dedupe.norm_title(s)]
                why = why + ["same series, spelled differently"]
            mine = json.loads(b["edits"] or "{}")
            if new and not any(k in mine for k in new):        # never argue with your own edits
                out.append((b["id"], new, ", ".join(why), score))
        with store.tx() as c:
            for bid, new, why, score in out:
                save_suggestion(c, bid, "clean", new, why, score, "Title rules")
        found += len(out)
        last = rows[-1]["id"] if rows else last
        job.step(len(rows))


# ---------------------------------------------------------------------------
# Metadata and covers from the internet
# ---------------------------------------------------------------------------
def engine_book(store, b):
    files = [f["path"] for f in store.files(b["id"])]
    x = core.Book(kind="audio" if b["kind"] == "audio" else "ebook", files=files)
    x.title, x.author = b["title"] or "", ", ".join(split_authors(b["author"])[:1])
    x.series, x.series_index = b["series"] or "", b["series_index"] or ""
    for k in ("isbn", "asin", "narrator", "year", "publisher", "language", "description"):
        setattr(x, k, b[k] or "")
    x.subtitle = b["subtitle"] or ""
    x.genres, x.duration = b["tags"] or "", b["duration"] or 0
    return x


def candidates(store, b, force=False):
    if b["kind"] in ("comic", "magazine"):
        m = comicvine(store, b)
        top = m[0] if m and m[0]["score"] >= 80 else None
        return {"level": "likely" if top else "none", "fields": top["fields"] if top else {}, "matches": m, "down": {},
                "sources": {k: "ComicVine" for k in (top["fields"] if top else {})}, "swap": False,
                "covers": [{"url": x["cover"], "source": "ComicVine"} for x in m[:8] if x["cover"]]}
    return lookup.find(store, b, lookup.keys_of(store), force)


def comicvine(store, b):
    key = store.setting("comicvine_key")
    if not key:
        raise ValueError("Comics are looked up on ComicVine. Add your free ComicVine key in Settings first.")
    import urllib.parse
    q = urllib.parse.quote(f"{b['series']} {b['series_index'] or ''}".strip())
    d = lookup.net.get(f"https://comicvine.gamespot.com/api/search/?api_key={urllib.parse.quote(key)}&format=json"
                    f"&resources=issue&limit=10&query={q}")
    out = []
    for r in d.get("results", []):
        vol, no = (r.get("volume") or {}).get("name", ""), str(r.get("issue_number") or "")
        s = core.similar(vol, b["series"] or "") * 0.7 + (0.3 if no == (b["series_index"] or "") else 0)
        f = {"title": f"{vol} #{no}" + (f": {r['name']}" if r.get("name") else ""), "series": vol,
             "series_index": no, "year": (r.get("cover_date") or "")[:4],
             "description": re.sub(r"<[^>]+>", " ", r.get("description") or "").strip()}
        out.append({"source": "ComicVine", "score": round(s * 100), "fields": {k: v for k, v in f.items() if v},
                    "cover": (r.get("image") or {}).get("original_url", ""), "hit": False})
    return sorted(out, key=lambda x: -x["score"])


FILL = ("subtitle", "series", "series_index", "year", "publisher", "language", "isbn", "asin", "narrator", "tags", "description")


def compare(b, res):
    """Split what the web says into blanks it can fill and values it would change."""
    f = res["fields"]
    yours = {k for k, v in json.loads(b["prov"] or "{}").items() if v == "You"}
    fill = {k: f[k] for k in FILL if f.get(k) and not b[k] and k not in yours}
    if not b["series"] and "series" not in fill:
        fill.pop("series_index", None)
    change = {}
    if f.get("title") and "title" not in yours and dedupe.norm_title(f["title"]) != dedupe.norm_title(b["title"]):
        # keep a subtitle you have and the web's short title doesn't
        if dedupe.main_title(b["title"]) != dedupe.norm_title(f["title"]):
            change["title"] = f["title"]
    if f.get("author") and "author" not in yours:
        have = [author_key(a) for a in split_authors(b["author"])]
        got = [author_key(a) for a in split_authors(f["author"])]
        if not b["author"]:
            fill["author"] = f["author"]
        elif res.get("swap") or have[:1] != got[:1]:
            change["author"] = f["author"]
            if res.get("swap") and not b["narrator"]:
                fill["narrator"] = b["author"]
    if b["series"] and f.get("series") and "series" not in yours:
        if dedupe.norm_title(f["series"]) != dedupe.norm_title(b["series"]):
            change["series"] = f["series"]
            if f.get("series_index"):
                change["series_index"] = f["series_index"]
        elif f.get("series_index") and b["series_index"] and f["series_index"] != b["series_index"]:
            change["series_index"] = f["series_index"]
    return fill, change


def run_metadata(store, ids, auto, job, again=False):
    """auto: 'fill'  - verified matches fill blanks; every correction waits for you
             'fix'   - verified matches also correct Author / Series / Title
             'none'  - everything waits for you"""
    from concurrent.futures import ThreadPoolExecutor
    keys = lookup.keys_of(store)
    job.start(len(ids), "Looking books up")
    n = dict.fromkeys(("verified", "filled", "waiting", "none"), 0)
    batch = None
    failed_in_a_row = 0
    with ThreadPoolExecutor(5) as pool:
        for bid in ids:
            job.check()
            b = store.one("SELECT * FROM books WHERE id=? AND status='ok'", (bid,))
            if not b or (b["match_ts"] and not again):
                job.step()
                continue
            job.say(f"Looking up {b['title']}")
            try:
                res = candidates(store, b) if b["kind"] in ("comic", "magazine") else \
                    lookup.find(store, b, keys, runner=pool, force=again)
                failed_in_a_row = 0
            except ConnectionError as e:
                failed_in_a_row += 1
                job.log(f"{b['title']}: {e}")
                if failed_in_a_row >= 3:
                    raise RuntimeError(f"Stopped after three failures in a row. {e}")
                job.step()
                continue
            for s, why in res["down"].items():
                line = f"{s} {why}"
                if line not in job.logs:
                    job.log(line)
            level, stamp = res["level"], {"match": res["level"], "match_ts": time.time()}
            if level == "none":
                n["none"] += 1
                with store.tx() as c:
                    c.execute("UPDATE books SET match='none', match_ts=? WHERE id=?", (stamp["match_ts"], bid))
                job.step()
                continue
            fill, change = compare(b, res)
            sure = level == "verified"
            now = dict(fill) if sure and auto in ("fill", "fix") else {}
            if sure and auto == "fix":
                now.update(change)
            wait = {k: v for k, v in {**fill, **change}.items() if k not in now}
            if sure:
                n["verified"] += 1
                stamp.update(conf=95 if not (change and wait) else 60, note="")
            img = b""
            want = res["covers"] and get_cover(store, b) is None
            if want and sure and auto != "none":
                for cv in res["covers"][:3]:
                    try:
                        img = fetch_image(cv["url"])
                        break
                    except Exception as e:
                        job.log(f"{b['title']}: cover not downloaded ({e})")
            with store.tx() as c:
                if now or img:
                    if batch is None:
                        batch = store.new_batch(c, "Web lookup")
                    store.edit(c, batch, bid, {**now, **stamp}, res["sources"])
                    if img:
                        set_cover(store, c, batch, bid, img)
                    n["filled"] += 1
                else:
                    c.execute(f"UPDATE books SET {','.join(k + '=?' for k in stamp)} WHERE id=?", (*stamp.values(), bid))
                cover = res["covers"][0]["url"] if want and not img else ""
                if wait or cover:
                    save_suggestion(c, bid, "online", wait, "Changes " + ", ".join(k.replace("series_index", "number") for k in change if k in wait)
                                    if any(k in wait for k in change) else "Fills in blanks",
                                    {"verified": 96, "likely": 85}.get(level, 70),
                                    json.dumps(res["sources"]), cover)
                    n["waiting"] += 1
                else:
                    c.execute("DELETE FROM suggestions WHERE book_id=? AND kind='online' AND status='pending'", (bid,))
            job.step()
    return f"{n['verified']:,} verified, {n['filled']:,} filled in, {n['waiting']:,} waiting in Fix-ups, {n['none']:,} not found"


def apply_suggestions(store, sids, job=None, only=None):
    done, skipped = 0, []
    rows = [store.one("SELECT * FROM suggestions WHERE id=? AND status='pending'", (s,)) for s in sids]
    rows = [r for r in rows if r]
    if not rows:
        return 0
    if job:
        job.start(len(rows), "Applying fix-ups")
    with store.tx() as c:
        batch = store.new_batch(c, f"Applied {len(rows):,} fix-up{'s' if len(rows) != 1 else ''}",
                                suggestions=[r["id"] for r in rows])
    for i in range(0, len(rows), 200):
        part = rows[i:i + 200]
        imgs = {}
        for r in part:
            if r["cover_url"]:
                try:
                    imgs[r["id"]] = fetch_image(r["cover_url"])
                except Exception as e:
                    skipped.append(str(e))
        with store.tx() as c:
            for r in part:
                try:
                    src = json.loads(r["source"])
                except ValueError:
                    src = r["source"]
                p = json.loads(r["proposal"])
                if only and r["id"] in only:
                    p = {k: v for k, v in p.items() if k in only[r["id"]]}
                store.edit(c, batch, r["book_id"], p, src)
                if r["id"] in imgs:
                    set_cover(store, c, batch, r["book_id"], imgs[r["id"]])
                c.execute("UPDATE suggestions SET status='applied' WHERE id=?", (r["id"],))
                done += 1
        if job:
            job.step(len(part))
    return done


# ---------------------------------------------------------------------------
# Duplicates
# ---------------------------------------------------------------------------
def run_dupes(store, job):
    job.say("Loading books")
    rows = store.all("""SELECT id,kind,title,author,series,series_index,isbn,asin,duration,size,health,cover_src,
                        formats,year,match FROM books WHERE status='ok'""")
    files = defaultdict(list)
    for r in store.r.execute("SELECT book_id, path, size FROM files"):
        files[r["book_id"]].append((r["path"], r["size"]))
    # 1. byte-identical copies: only books whose size matches another are opened
    by_size = defaultdict(list)
    for b in rows:
        if b["size"] and len(files[b["id"]]) <= 400:
            by_size[(len(files[b["id"]]), b["size"])].append(b["id"])
    check = [i for g in by_size.values() if len(g) > 1 for i in g]
    job.start(len(check), "Comparing files of the same size")
    fp = {}
    for bid in check:
        parts = [enrich.file_fingerprint(p, store.decisions) for p, _ in files[bid]]
        if all(parts):
            fp[bid] = hashlib.sha1("|".join(sorted(parts)).encode()).hexdigest()
        job.step()
    # 2. same book, different file
    job.say("Comparing titles and authors")
    books, comics = {}, defaultdict(list)
    for b in rows:
        if b["kind"] in ("comic", "magazine"):
            comics[(b["kind"], dedupe.norm_title(b["series"] or b["title"]), b["series_index"] or b["title"].lower(),
                    b["year"] or "")].append(b)
            if b["id"] in fp:
                comics[("same", fp[b["id"]])].append(b)
            continue
        books[b["id"]] = SimpleNamespace(
            kind=b["kind"], files=[p for p, _ in files[b["id"]]], status="ok", title=b["title"],
            author=", ".join(split_authors(b["author"])[:1]), series=b["series"], series_index=b["series_index"],
            fingerprint=fp.get(b["id"], ""), asin=b["asin"] if b["kind"] == "audio" else "",
            isbn=re.sub(r"[^0-9Xx]", "", b["isbn"] or ""), duration=b["duration"] or 0, cover=b["cover_src"],
            health=b["health"], bitrate=(b["size"] * 8 / b["duration"]) if b["duration"] else 0)
    info = {b["id"]: b for b in rows}

    def tidy(path):
        parts = path.replace("\\", "/").split("/")
        junk = any(core._is_junk_folder(p) for p in parts[-4:-1])
        return -2 * junk - bool(re.search(r"(?i)\bcopy\b|\(\d\)\.\w+$", parts[-1]))
    groups = []
    for g in dedupe.find_groups(books):
        job.check()
        rs = [r["reason"] for r in g["reasons"]]
        sure = rs[0] == "Identical files" and len({fp.get(i, i) for i in g["ids"]}) == 1
        kind = books[g["ids"][0]].kind
        keep = g["keep"]
        if sure:                                  # same bytes: keep the one that is filed properly
            keep = max(g["ids"], key=lambda i: (info[i]["match"] in ("yours", "verified"), tidy(files[i][0][0]), bool(info[i]["cover_src"]), -i))
        groups.append((g["ids"], kind, rs, keep, g["merge_formats"], sure))
    done = set()
    for k, bs in sorted(comics.items(), key=lambda kv: kv[0][0] != "same"):
        ids = tuple(sorted({b["id"] for b in bs}))
        if len(ids) < 2 or ids in done or any(set(ids) <= set(d) for d in done):
            continue
        done.add(ids)
        best = max(bs, key=lambda b: (not b["health"], "cbz" in b["formats"], b["size"]))
        groups.append((list(ids), bs[0]["kind"], ["Identical files" if k[0] == "same" else "Same issue"],
                       best["id"], False, k[0] == "same"))
    dismissed = store.decisions.dismissed_dupes()
    n = 0
    with store.tx() as c:
        c.execute("DELETE FROM dupe_groups WHERE status='open'")
        for ids, kind, rs, keep, merge, sure in groups:
            key = "books:" + "|".join(map(str, sorted(ids)))
            if key in dismissed:
                continue
            c.execute("INSERT INTO dupe_groups(key,kind,reason,detail,ids,keep,merge,sure) VALUES(?,?,?,?,?,?,?,?)",
                      (key, kind, rs[0], ", ".join(rs[1:]), json.dumps(sorted(ids)), keep, int(merge), int(sure)))
            n += 1
    return f"{n:,} groups of possible duplicates"


TRASH = ".stackroom-trash"


def remove_books(store, c, batch, bids, moves, stamp):
    """Take books out of the library. Files move to a trash folder only where
    you allowed changes; elsewhere the book is just hidden in Stackroom."""
    for bid in bids:
        b = c.execute("""SELECT b.*, l.path AS root, l.allow_changes FROM books b
                         JOIN libraries l ON l.id=b.lib_id WHERE b.id=?""", (bid,)).fetchone()
        if not b or b["status"] not in ("ok", "missing"):
            continue
        if b["allow_changes"]:
            shared = {r[0] for r in c.execute("""SELECT f2.path FROM files f JOIN files f2 ON f2.path=f.path
                      AND f2.book_id<>f.book_id JOIN books x ON x.id=f2.book_id AND x.status='ok'
                      WHERE f.book_id=?""", (bid,))}
            for f in c.execute("SELECT path FROM files WHERE book_id=? ORDER BY pos", (bid,)).fetchall():
                src = f["path"]
                rel = os.path.relpath(src, b["root"])
                if src in shared or rel.startswith("..") or not os.path.exists(src):
                    continue
                dst = os.path.join(b["root"], TRASH, stamp, rel)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                ign = os.path.join(b["root"], TRASH, ".ignore")
                if not os.path.exists(ign):
                    open(ign, "w").close()
                os.rename(src, dst)
                moves.append([src, dst])
        store.edit(c, batch, bid, {"status": "removed"})


def with_moves(store, label, fn, **meta):
    """Run fn(c, batch, moves) in one transaction; put files back if it fails."""
    moves = []
    try:
        with store.tx() as c:
            batch = store.new_batch(c, label, **meta)
            fn(c, batch, moves)
            meta["moves"] = moves
            c.execute("UPDATE batches SET meta=? WHERE id=?", (json.dumps(meta), batch))
        return batch, len(moves)
    except BaseException:
        for src, dst in reversed(moves):
            os.makedirs(os.path.dirname(src), exist_ok=True)
            os.rename(dst, src)
        raise


def resolve_dupes(store, choices, job=None):
    """choices: [(group_id, keep_id or None for the recommended one, 'keep'|'merge')]"""
    stamp = time.strftime("%Y-%m-%d_%H%M%S")
    gids, gone, merged = [], 0, 0
    if job:
        job.start(len(choices), "Cleaning up duplicates")
    label = f"Cleaned up {len(choices):,} duplicate group{'s' if len(choices) != 1 else ''}"

    def work(c, batch, moves):
        nonlocal gone, merged
        for gid, keep, how in choices:
            g = c.execute("SELECT * FROM dupe_groups WHERE id=? AND status='open'", (gid,)).fetchone()
            if not g:
                continue
            ids = json.loads(g["ids"])
            keep = keep or g["keep"]
            live = {r[0] for r in c.execute(f"SELECT id FROM books WHERE status='ok' AND id IN ({','.join('?' * len(ids))})", ids)}
            if keep not in live:              # never remove the last copy
                continue
            others = [i for i in ids if i != keep and i in live]
            if how == "merge":
                k = c.execute("SELECT * FROM books WHERE id=?", (keep,)).fetchone()
                for i in others:
                    o = c.execute("SELECT * FROM books WHERE id=?", (i,)).fetchone()
                    blanks = {f: o[f] for f in FILL if o[f] and not k[f]}
                    store.edit(c, batch, keep, blanks)
                    store.edit(c, batch, i, {"status": "merged", "merged_into": keep})
                    merged += 1
            else:
                for i in others:                  # nothing the other copy knew is lost
                    k = c.execute("SELECT * FROM books WHERE id=?", (keep,)).fetchone()
                    o = c.execute("SELECT * FROM books WHERE id=?", (i,)).fetchone()
                    blanks = {f: o[f] for f in FILL if o[f] and not k[f]}
                    if blanks:
                        p = json.loads(o["prov"] or "{}")
                        store.edit(c, batch, keep, blanks, {f: p.get(f) or p.get("*", "") for f in blanks})
                remove_books(store, c, batch, others, moves, stamp)
                gone += len(others)
            c.execute("UPDATE dupe_groups SET status='done' WHERE id=?", (gid,))
            gids.append(gid)
            if job:
                job.step()
    batch, files = with_moves(store, label, work, groups=gids)
    return {"removed": gone, "merged": merged, "files_moved": files, "batch": batch}


# ---------------------------------------------------------------------------
# Authors
# ---------------------------------------------------------------------------
def author_groups(store):
    counts = dict(store.all("""SELECT a.name, COUNT(*) FROM book_authors x JOIN authors a ON a.id=x.author_id
                               JOIN books b ON b.id=x.book_id WHERE b.status='ok' AND b.kind IN ('ebook','audio')
                               GROUP BY a.id"""))
    out = []
    for g in author_engine.cluster(counts, store.decisions.rejected_pairs()):
        names = [v[0] for v in g["variants"]]
        canon = normalize_author(g["canonical"])
        if g["confidence"] == "glued":
            parts = [p.strip(" .,") for p in re.split(r"\s+and\s+|\s*;\s*|\s+with\s+", names[0], flags=re.I)]
            parts = [p for p in parts if p]
            if len(parts) < 2 or not all(2 <= len(p.split()) <= 4 for p in parts):
                continue                       # "Simon and Schuster", "Marks & Spencer"
            if (author_key(names[0]), "glued") in store.decisions.rejected_pairs():
                continue
            canon = " & ".join(normalize_author(p) for p in parts)
        out.append({"level": g["confidence"], "names": g["variants"], "canonical": canon})
    return out


def merge_authors(store, merges):
    """merges: [(variant names, canonical)]. Remembered for every future scan."""
    aliases, old, n = [], {}, 0
    with store.tx() as c:
        label = f"Merged {merges[0][0][0]} into {merges[0][1]}" if len(merges) == 1 and merges[0][0] \
            else f"Merged {len(merges):,} author groups"
        batch = store.new_batch(c, label)
        for variants, canon in merges:
            canon = " & ".join(normalize_author(x) for x in split_authors(canon))
            if not canon:
                continue
            for v in variants:
                if v == canon:
                    continue
                k = author_key(v)
                prev = store.aliases().get(k)
                if prev:
                    old[k] = prev
                aliases.append(k)
                store.decisions.add_alias(v, canon)
                for r in c.execute("""SELECT b.id, b.author FROM book_authors x JOIN authors a ON a.id=x.author_id
                                      JOIN books b ON b.id=x.book_id WHERE a.name=?""", (v,)).fetchall():
                    au = []
                    for a in split_authors(r["author"]):
                        for y in (split_authors(canon) if a == v else [a]):
                            if y not in au:
                                au.append(y)
                    n += store.edit(c, batch, r["id"], {"author": " & ".join(au)})
        c.execute("UPDATE batches SET meta=? WHERE id=?",
                  (json.dumps({"aliases": aliases, "old_aliases": old}), batch))
        c.execute("DELETE FROM authors WHERE id NOT IN (SELECT author_id FROM book_authors)")
    store._aliases = None
    return n


def reject_authors(store, names, level):
    if level == "glued":
        store.decisions._exec("INSERT OR IGNORE INTO rejects VALUES(?,?)", (author_key(names[0]), "glued"), commit=True)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            store.decisions.reject_pair(a, b)


# ---------------------------------------------------------------------------
# Build a clean copy of the library on disk
# ---------------------------------------------------------------------------
def comic_info(b):
    t = lambda k, v: f"  <{k}>{escape(str(v))}</{k}>\n" if v else ""
    y = b["year"] or ""
    mm = re.fullmatch(r"\d{4}(\d\d)(\d\d)?", b["series_index"] or "") if b["kind"] == "magazine" else None
    month, day = (int(mm.group(1)), int(mm.group(2) or 0)) if mm else (0, 0)
    num = "" if b["kind"] == "magazine" else b["series_index"]
    return ('<?xml version="1.0" encoding="utf-8"?>\n<ComicInfo>\n' + t("Title", b["title"]) + t("Series", b["series"]) +
            t("Number", num) + t("Year", y) + t("Month", month or "") + t("Day", day or "") + t("Publisher", b["publisher"]) +
            t("Writer", ", ".join(split_authors(b["author"]))) + t("Genre", b["tags"]) +
            t("Summary", b["description"]) + "</ComicInfo>\n")


def filed_as(b):
    """Author / Series / Title: how the clean copy will file this book."""
    if b["kind"] in ("comic", "magazine"):
        return ("Magazines" if b["kind"] == "magazine" else "Comics") + "/" + core.sanitize(b["series"] or b["title"])
    x = core.Book(kind="ebook", author=(split_authors(b["author"]) or [""])[0], title=b["title"], series=b["series"] or "")
    return x.dest_folder("").replace(os.sep, "/").strip("/")


def export_comic(b, src, dest, cbz=False):
    s = core.sanitize(b["series"] or b["title"])
    ext = os.path.splitext(src)[1].lower()
    convert = cbz and ext == ".cbr"
    if convert:
        ext = ".cbz"
    yr = f" ({b['year']})" if b["year"] else ""
    if b["kind"] == "magazine":
        i = b["series_index"] or ""
        m = re.fullmatch(r"(\d{4})(\d\d)(\d\d)?", i)
        name = f"{s} " + "-".join(filter(None, m.groups())) if m and m.group(2) != "00" else core.sanitize(b["title"])
        folder = os.path.join(dest, "Magazines", s)
    else:
        i = b["series_index"] or ""
        no = f"{int(float(i)):03d}" + (f"{float(i) % 1:.2g}"[1:] if float(i) % 1 else "") if re.fullmatch(r"\d+(\.\d+)?", i) else i
        name = f"{s} #{no}{yr}" if no else core.sanitize(b["title"])
        folder = os.path.join(dest, "Comics", s)
    os.makedirs(folder, exist_ok=True)
    out = os.path.join(folder, name + ext)
    if os.path.exists(out):
        raise core.BookExists("already there")
    tmp = out + ".part"
    try:
        if convert:
            cbr_to_cbz(b, src, tmp)
        elif ext == ".cbz" and zipfile.is_zipfile(src):
            with zipfile.ZipFile(src) as zi, zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as zo:
                for it in zi.infolist():
                    if not it.is_dir() and not it.filename.lower().endswith("comicinfo.xml"):
                        zo.writestr(it, zi.read(it))
                zo.writestr("ComicInfo.xml", comic_info(b))
        else:
            shutil.copy2(src, tmp)
            if os.path.getsize(tmp) != os.path.getsize(src):
                raise OSError("the copy came out a different size")
        os.replace(tmp, out)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def cbr_to_cbz(b, src, tmp):
    with open_archive(src) as zi, zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as zo:
        for n in comic_pages(zi):
            zo.writestr(n, zi.read(n))
        zo.writestr("ComicInfo.xml", comic_info(b))


def run_export(store, ids, dest, job, cbz=False):
    dest = os.path.abspath(dest)
    if not os.path.isdir(dest):
        raise RuntimeError(f"The folder {dest} doesn't exist.")
    for l in store.all("SELECT * FROM libraries"):
        root = os.path.abspath(l["path"])
        if dest == root or dest.startswith(root + os.sep) or root.startswith(dest + os.sep):
            raise RuntimeError(f"Pick a folder outside \u201c{l['name']}\u201d. The clean copy must not mix with the original.")
    need = 0
    for i in range(0, len(ids), 500):
        p = ids[i:i + 500]
        need += store.val(f"SELECT COALESCE(SUM(size),0) FROM books WHERE id IN ({','.join('?' * len(p))})", p)
    free = shutil.disk_usage(dest).free
    if need > free:
        raise RuntimeError(f"Not enough room: this needs {need / 1e9:.1f} GB and only {free / 1e9:.1f} GB is free.")
    job.start(len(ids), "Copying")
    ok = there = held = 0
    failed = []
    for bid in ids:
        b = store.one("SELECT * FROM books WHERE id=? AND status='ok'", (bid,))
        fl = store.files(bid) if b else []
        if not fl or b["health"] or (b["kind"] in ("ebook", "audio") and not b["author"]):
            held += bool(b)
            if b:
                job.log(f"Held back: {b['title']} ({b['health'] or ('no author' if fl else 'no file')})")
            job.step()
            continue
        job.say(f"Copying {b['title']}")
        try:
            if b["kind"] in ("comic", "magazine"):
                for f in fl:
                    export_comic(b, f["path"], dest, cbz)
            else:
                x = engine_book(store, b)
                img = raw_cover(store, b)
                if img:
                    x.cover = os.path.join(store.data, "export-cover.jpg")
                    with open(x.cover, "wb") as fh:
                        fh.write(img)
                folder = x.dest_folder(dest)               # filed under the main author only
                x.author = b["author"] or ""               # but every author goes in the metadata
                core.copy_book(x, dest, job.log, folder_override=folder, write_opf=True, write_json=b["kind"] == "audio", embed=True,
                               write_cover=bool(img), embed_cover=bool(img))
            ok += 1
        except core.BookExists:
            there += 1
        except Exception as e:
            failed.append(b["title"])
            job.log(f"{b['title']}: {e}")
        job.step()
    return f"{ok:,} copied" + (f", {there:,} already there" if there else "") + \
        (f", {held:,} held back (damaged or no author)" if held else "") + \
        (f", {len(failed):,} failed (see details)" if failed else "")
