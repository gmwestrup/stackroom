"""Stackroom - web server and API."""
import functools
import hmac
import json
import mimetypes
import os
import posixpath
import re
import secrets
import string
import sys
import threading
import time
import urllib.parse
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from xml.sax.saxutils import escape

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [HERE, os.path.join(HERE, "engine")]

from flask import Flask, Response, abort, jsonify, request, send_file, send_from_directory, session  # noqa: E402

import core  # noqa: E402
import features as F  # noqa: E402
import lookup as L  # noqa: E402
import scan as S  # noqa: E402
import sync as Y  # noqa: E402
from jobs import Runner  # noqa: E402
from store import EDITABLE, Store, split_authors  # noqa: E402

VERSION = "1.2.0"
IN_DOCKER = os.path.exists("/.dockerenv") or os.environ.get("STACKROOM_DOCKER") == "1"


def default_data():
    if os.environ.get("DATA_DIR"):
        return os.environ["DATA_DIR"]
    if os.name == "nt":
        return os.path.join(os.path.expanduser("~"), "Stackroom")
    return os.path.join(os.path.expanduser("~"), ".stackroom")


app = Flask(__name__, static_folder=None)
app.json.sort_keys = False
app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 ** 3
db = Store(default_data())
jobs = Runner()
if not db.setting("secret"):
    db.set_setting("secret", secrets.token_hex(32))
app.secret_key = db.setting("secret")
app.config.update(SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_HTTPONLY=True, PERMANENT_SESSION_LIFETIME=86400 * 90)
mimetypes.add_type("application/epub+zip", ".epub")
mimetypes.add_type("audio/mp4", ".m4b")
mimetypes.add_type("audio/mp4", ".m4a")
for _e, _t in {".oga": "audio/ogg", ".opus": "audio/ogg", ".flac": "audio/flac", ".mp4": "audio/mp4", ".wav": "audio/wav", ".mka": "audio/x-matroska"}.items():
    mimetypes.add_type(_t, _e)
mimetypes.add_type("application/x-mobipocket-ebook", ".mobi")
mimetypes.add_type("application/vnd.amazon.ebook", ".azw3")
mimetypes.add_type("application/vnd.comicbook+zip", ".cbz")
mimetypes.add_type("application/vnd.comicbook-rar", ".cbr")


# ---------------------------------------------------------------------------
# Access
# ---------------------------------------------------------------------------
def password():
    return os.environ.get("STACKROOM_PASSWORD") or ""


def same(a, b):
    return hmac.compare_digest(a.encode(), b.encode())


_fails = {}


@app.before_request
def gate():
    if request.method not in ("GET", "HEAD") and request.headers.get("X-Stackroom") != "1":
        abort(403)                            # other websites can't send this header
    pw = password()
    if not pw or request.path in ("/", "/api/login") or request.path.startswith("/static/") or session.get("ok") == _pwtag(pw):
        return None
    a = request.authorization
    if request.path.startswith(("/opds", "/cover/", "/file/")) and a and a.password and same(a.password, pw):
        return None
    if request.path.startswith("/opds"):
        return Response("Password needed", 401, {"WWW-Authenticate": 'Basic realm="Stackroom"'})
    return jsonify(error="login"), 401


def _pwtag(pw):
    return hmac.new(app.secret_key.encode(), pw.encode(), "sha256").hexdigest()


@app.post("/api/login")
def login():
    ip = request.remote_addr
    n, t = _fails.get(ip, (0, 0))
    if n >= 5 and time.time() - t < 60:
        return jsonify(error="Too many tries. Wait a minute."), 429
    if same(str((request.json or {}).get("password", "")), password()):
        session["ok"], session.permanent = _pwtag(password()), True
        _fails.pop(ip, None)
        return jsonify(ok=True)
    _fails[ip] = (n + 1 if time.time() - t < 60 else 1, time.time())
    return jsonify(error="That password isn't right."), 403


@app.errorhandler(ValueError)
def bad(e):
    return jsonify(error=str(e)), 400


@app.errorhandler(ConnectionError)
def offline(e):
    return jsonify(error=str(e)), 502


@app.errorhandler(500)
def oops(e):
    return jsonify(error="Something went wrong inside Stackroom. The details are in its log."), 500


@app.after_request
def headers(r):
    r.headers.setdefault("X-Content-Type-Options", "nosniff")
    r.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    return r


def look():
    k = {"mode": "auto", "main": "#16382d", "acc": "#c9a04a"}
    try:
        k.update(json.loads(db.setting("look") or "{}"))
    except ValueError:
        pass
    return k


@app.get("/")
def home():
    with open(os.path.join(HERE, "static", "index.html"), encoding="utf-8") as fh:
        page = fh.read()
    k = look()
    page = page.replace('<html lang="en">', f'<html lang="en" data-mode="{k["mode"]}" style="--main:{k["main"]};--acc:{k["acc"]}">')
    r = Response(page, mimetype="text/html")
    r.headers["Cache-Control"] = "no-cache"
    return r


@app.get("/static/<path:p>")
def static_files(p):
    r = send_from_directory(os.path.join(HERE, "static"), p)
    r.headers["Cache-Control"] = "no-cache"
    return r


# ---------------------------------------------------------------------------
# Browsing
# ---------------------------------------------------------------------------
SORTS = {"title": "b.title_sort", "author": "b.author_sort, b.series, b.series_num, b.title_sort",
         "added": "b.added DESC, b.id DESC", "series": "b.series, b.series_num, b.title_sort",
         "year": "b.year DESC, b.title_sort", "rating": "b.rating DESC, b.title_sort", "size": "b.size DESC"}


def where(q):
    w, a = ["b.status=?"], [q.get("status") if q.get("status") in ("ok", "missing", "removed") else "ok"]
    if q.get("kind") == "audio":                      # also a Calibre book that has an audio format next to its EPUB
        w.append("b.listen=1")
    elif q.get("kind") in ("ebook", "comic", "magazine"):
        w.append("b.kind=?"); a.append(q["kind"])
    elif q.get("kind") == "comics":
        w.append("b.kind IN ('comic','magazine')")
    if q.get("lib"):
        w.append("b.lib_id=?"); a.append(int(q["lib"]))
    if q.get("author"):
        w.append("b.id IN (SELECT x.book_id FROM book_authors x JOIN authors t ON t.id=x.author_id WHERE t.name=?)")
        a.append(q["author"])
    if q.get("series"):
        w.append("b.series=?"); a.append(q["series"])
    if q.get("format"):
        w.append("(',' || b.formats || ',') LIKE ?"); a.append(f"%,{re.sub(r'[^a-z0-9]', '', q['format'].lower())},%")
    need = q.get("need")
    if need:
        cond = {"author": "b.author=''", "description": "(b.description IS NULL OR b.description='')",
                "series": "(b.series IS NULL OR b.series='')", "isbn": "(b.isbn IS NULL OR b.isbn='')",
                "problem": "b.health<>''", "check": "b.conf<50 AND b.kind IN ('ebook','audio')",
                "unverified": "b.match NOT IN ('verified','yours') AND b.kind IN ('ebook','audio')",
                "nolookup": "b.match_ts=0 AND b.kind IN ('ebook','audio')", "notfound": "b.match='none'",
                "verified": "b.match IN ('verified','yours')"}.get(need)
        if cond:
            w.append(cond)
    if q.get("fav"):
        w.append("b.fav=1")
    if q.get("reading"):
        w.append("b.id IN (SELECT book_id FROM progress WHERE pct>0 AND pct<0.98)")
    toks = re.findall(r"[^\W_]+", q.get("q") or "")
    if toks:
        w.append("b.id IN (SELECT rowid FROM fts WHERE fts MATCH ?)")
        a.append(" ".join(f'"{t}"*' for t in toks[:12]))
    return " AND ".join(w), a


CARD = "b.id,b.kind,b.listen,b.title,b.author,b.series,b.series_index,b.year,b.formats,b.cover_v,b.health,b.fav,b.rating,b.match,b.conf,p.pct"


@app.get("/api/books")
def books():
    q = request.args
    w, a = where(q)
    page, per = max(0, int(q.get("page", 0))), min(200, int(q.get("per", 60)))
    sort = SORTS.get(q.get("sort"), SORTS["title"])
    rows = db.all(f"SELECT {CARD} FROM books b LEFT JOIN progress p ON p.book_id=b.id WHERE {w} ORDER BY {sort} "
                  f"LIMIT ? OFFSET ?", (*a, per, page * per))
    return jsonify(total=db.val(f"SELECT COUNT(*) FROM books b WHERE {w}", a), books=[dict(r) for r in rows])


@app.get("/api/summary")
def summary():
    g = dict(db.all("SELECT kind, COUNT(*) FROM books WHERE status='ok' GROUP BY kind"))
    one = db.val
    return jsonify(
        version=VERSION, docker=IN_DOCKER, kinds=g, total=sum(g.values()),
        listen=one("SELECT COUNT(*) FROM books b WHERE b.status='ok' AND b.listen=1"),
        sync=one("SELECT COUNT(*) FROM sync_items s JOIN books b ON b.id=s.book_id WHERE s.state IN ('push','pull','conflict') AND b.status='ok'"),
        authors=one("SELECT COUNT(*) FROM authors"),
        series=one("SELECT COUNT(DISTINCT series) FROM books WHERE status='ok' AND series<>''"),
        fixups=one("SELECT COUNT(*) FROM suggestions s JOIN books b ON b.id=s.book_id WHERE s.status='pending' AND b.status='ok'"),
        dupes=one("SELECT COUNT(*) FROM dupe_groups WHERE status='open'"),
        check=one("SELECT COUNT(*) FROM books WHERE status='ok' AND conf<50 AND kind IN ('ebook','audio')"),
        verified=one("SELECT COUNT(*) FROM books WHERE status='ok' AND match IN ('verified','yours') AND kind IN ('ebook','audio')"),
        nolookup=one("SELECT COUNT(*) FROM books WHERE status='ok' AND match_ts=0 AND kind IN ('ebook','audio')"),
        problems=one("SELECT COUNT(*) FROM books WHERE status='ok' AND health<>''"),
        missing=one("SELECT COUNT(*) FROM books WHERE status='missing'"),
        libraries=[dict(r) for r in db.all("""SELECT l.*, (SELECT COUNT(*) FROM books b WHERE b.lib_id=l.id
            AND b.status='ok') AS books FROM libraries l ORDER BY l.id""")],
        password=bool(password()))


@app.get("/api/book/<int:bid>")
def book(bid):
    b = db.one("""SELECT b.*, l.name AS lib, l.allow_changes, l.kind AS lib_kind, p.pct, p.pos FROM books b
                  LEFT JOIN libraries l ON l.id=b.lib_id LEFT JOIN progress p ON p.book_id=b.id WHERE b.id=?""", (bid,))
    if not b:
        abort(404)
    d = dict(b)
    d["edits"] = list(json.loads(b["edits"] or "{}"))
    d["authors"] = split_authors(b["author"])
    d["prov"] = json.loads(b["prov"] or "{}")
    d["filed"] = F.filed_as(b)
    d["files"] = [{"id": f["id"], "name": os.path.basename(f["path"]), "path": f["path"], "ext": f["ext"].lstrip("."),
                   "size": f["size"]} for f in db.files(bid)]
    d["more"] = [dict(r) for r in db.all(f"""SELECT {CARD} FROM books b LEFT JOIN progress p ON p.book_id=b.id
        WHERE b.series=? AND b.status='ok' AND b.kind=? AND b.id<>? ORDER BY b.series_num LIMIT 40""",
                                         (b["series"], b["kind"], bid))] if b["series"] else []
    return jsonify(d)


def kind_sql(k, t=""):
    return {"audio": f"AND {t}listen=1", "ebook": f"AND {t}kind='ebook'", "comic": f"AND {t}kind='comic'",
            "magazine": f"AND {t}kind='magazine'", "comics": f"AND {t}kind IN ('comic','magazine')"}.get(k or "", "")


@app.get("/api/authors")
def authors():
    q, page = request.args.get("q", ""), max(0, int(request.args.get("page", 0)))
    like = "%" + re.sub(r"([%_\\])", r"\\\1", q.lower()) + "%"
    kw = kind_sql(request.args.get("kind"), "b.")
    core_sql = f"""FROM authors a JOIN book_authors x ON x.author_id=a.id
        JOIN books b ON b.id=x.book_id AND b.status='ok' {kw} WHERE (a.sort LIKE ? ESCAPE '\\' OR lower(a.name) LIKE ? ESCAPE '\\')"""
    rows = db.all(f"SELECT a.name, COUNT(*) n {core_sql} GROUP BY a.id ORDER BY a.sort LIMIT 200 OFFSET ?", (like, like, page * 200))
    return jsonify(items=[dict(r) for r in rows], total=db.val(f"SELECT COUNT(DISTINCT a.id) {core_sql}", (like, like)))


@app.get("/api/series")
def series():
    q, page = request.args.get("q", ""), max(0, int(request.args.get("page", 0)))
    like = "%" + re.sub(r"([%_\\])", r"\\\1", q) + "%"
    per = min(200, int(request.args.get("per", 200)))
    w = f"FROM books WHERE status='ok' AND series<>'' {kind_sql(request.args.get('kind'))} AND series LIKE ? ESCAPE '\\'"
    # with a single MIN(), SQLite takes the other columns from that same book: number one gives the cover
    rows = db.all(f"SELECT series name, COUNT(*) n, id, cover_v, kind, MIN(COALESCE(series_num, 9e9)) {w} GROUP BY series "
                  f"ORDER BY series COLLATE NOCASE LIMIT ? OFFSET ?", (like, per, page * per))
    return jsonify(items=[dict(r) for r in rows], total=db.val(f"SELECT COUNT(DISTINCT series) {w}", (like,)))


@app.get("/cover/<int:bid>")
def cover(bid):
    b = db.one("SELECT id,cover_v,cover_src,kind FROM books WHERE id=?", (bid,))
    p = F.get_cover(db, b, 1000 if request.args.get("l") else 400) if b else None
    if not p:
        r = Response("", 404)
        r.headers["Cache-Control"] = "max-age=300"
        return r
    return send_file(p, mimetype="image/jpeg", max_age=86400 * 30)


def file_row(fid):
    f = db.one("SELECT * FROM files WHERE id=?", (fid,))
    if not f:
        abort(404)
    if not os.path.isfile(f["path"]):
        abort(Response("This file is no longer on disk. Rescan the library to update the list.", 410))
    return f


@app.get("/file/<int:fid>")
def get_file(fid):
    f = file_row(fid)
    dl = request.args.get("view") is None
    b = db.one("SELECT title,author,kind FROM books WHERE id=?", (f["book_id"],))
    name = os.path.basename(f["path"])
    if dl and f["ext"] not in core.AUDIO_EXTS:
        who = split_authors(b["author"])[:1] if b["kind"] == "ebook" else []
        name = core.sanitize(" - ".join([b["title"], *who])) + f["ext"]
    return send_file(f["path"], as_attachment=dl, download_name=name, conditional=True)


@app.get("/listen/<int:fid>")
def listen(fid):
    """For formats a browser can't play (WMA, AIFF, some M4A): converted to MP3 while you listen."""
    import shutil
    import subprocess
    f = file_row(fid)
    if f["ext"] not in core.AUDIO_EXTS:
        abort(404)
    if not shutil.which("ffmpeg"):
        raise ValueError("Playing this format needs FFmpeg on the computer that runs Stackroom.")
    p = subprocess.Popen(["ffmpeg", "-v", "error", "-nostdin", "-ss", str(max(0.0, float(request.args.get("t") or 0))), "-i", f["path"],
                          "-map", "0:a:0", "-f", "mp3", "-b:a", "96k", "-"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def gen():
        try:
            while chunk := p.stdout.read(1 << 15):
                yield chunk
        finally:
            p.kill()
            p.wait()
    return Response(gen(), mimetype="audio/mpeg", headers={"Cache-Control": "no-store"})


@app.get("/api/book/<int:bid>/zip")
def get_zip(bid):
    """All parts of a multi-file audiobook, streamed as one zip."""
    fl, b = db.files(bid), db.one("SELECT title FROM books WHERE id=?", (bid,))
    if not fl:
        abort(404)

    class Pipe:
        def __init__(self):
            self.buf = []

        def write(self, d):
            self.buf.append(bytes(d))
            return len(d)

        def flush(self):
            pass

    def gen():
        p, seen = Pipe(), set()
        with zipfile.ZipFile(p, "w", zipfile.ZIP_STORED) as z:
            for f in fl:
                n = os.path.basename(f["path"])
                if n in seen:
                    n = f"{f['pos'] + 1:03d} {n}"
                seen.add(n)
                with open(f["path"], "rb") as src, z.open(zipfile.ZipInfo(n), "w", force_zip64=True) as out:
                    while chunk := src.read(1 << 18):
                        out.write(chunk)
                        yield from p.buf
                        p.buf.clear()
        yield from p.buf
    name = urllib.parse.quote(core.sanitize(b["title"]) + ".zip")
    return Response(gen(), mimetype="application/zip",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{name}"})


# ---------------------------------------------------------------------------
# Editing
# ---------------------------------------------------------------------------
def pick(j):
    """Books an action applies to: a list of ids, or everything matching a filter."""
    if j.get("filter") is not None:
        w, a = where(j["filter"])
        return [r[0] for r in db.all(f"SELECT b.id FROM books b WHERE {w} ORDER BY b.id", a)]
    return [int(x) for x in j.get("ids", [])]


def plural(n, w):
    return f"{n:,} {w}{'' if n == 1 else 's'}"


@app.post("/api/edit")
def edit():
    j = request.json
    ids, f = pick(j), {k: v for k, v in j["fields"].items() if k in EDITABLE + ("rating", "fav")}
    if j["fields"].get("kind") in ("comic", "magazine"):         # only between these two
        f["kind"] = j["fields"]["kind"]
        ids = [i for i in ids if db.val("SELECT kind FROM books WHERE id=?", (i,)) in ("comic", "magazine")]
    src = {k: str(v)[:40] for k, v in (j.get("sources") or {}).items()}
    if len(ids) > 1:
        f.pop("title", None)
    n = 0
    with db.tx() as c:
        t = c.execute("SELECT title FROM books WHERE id=?", (ids[0],)).fetchone() if ids else None
        batch = db.new_batch(c, f"Edited {t[0]}" if len(ids) == 1 and t else f"Edited {plural(len(ids), 'book')}")
        for i in ids:
            n += bool(db.edit(c, batch, i, f, {k: src.get(k, "You") for k in f}))
            if j.get("confirm"):                   # you looked at it and it is right
                db.edit(c, batch, i, {"match": "yours", "match_ts": time.time(), "conf": 100, "note": ""})
                c.execute("UPDATE suggestions SET status='rejected' WHERE book_id=? AND kind='online' AND status='pending'", (i,))
                n += 1
        if not n:
            c.execute("DELETE FROM batches WHERE id=?", (batch,))
    return jsonify(changed=n, batch=batch if n else None)


@app.get("/api/book/<int:bid>/lookup")
def lookup(bid):
    b = db.one("SELECT * FROM books WHERE id=?", (bid,))
    if not b:
        abort(404)
    b = dict(b)
    typed = {k: request.args[k].strip() for k in ("title", "author", "isbn") if k in request.args}
    b.update(typed)
    if typed:
        b["series_index"] = ""
    res = F.candidates(db, b, force=bool(request.args.get("again")))
    if not typed and res["level"] != "none":
        res["fill"], res["change"] = F.compare(b, res)
    return jsonify(res)


@app.get("/api/upnext")
def upnext():
    """Finished number 3? Here is number 4."""
    rows = db.all(f"""SELECT {CARD} FROM (SELECT x.series s, x.kind k, MAX(x.series_num) n, MAX(q.ts) ts FROM progress q JOIN books x
        ON x.id=q.book_id WHERE q.pct>=0.98 AND x.series<>'' AND x.status='ok' GROUP BY x.series, x.kind) d
        JOIN books b ON b.id=(SELECT y.id FROM books y LEFT JOIN progress z ON z.book_id=y.id WHERE y.series=d.s AND y.kind=d.k
        AND y.status='ok' AND y.series_num>d.n AND COALESCE(z.pct,0)<0.98 ORDER BY y.series_num LIMIT 1)
        LEFT JOIN progress p ON p.book_id=b.id ORDER BY d.ts DESC LIMIT 24""")
    return jsonify([dict(r) for r in rows])


@app.post("/api/mark")
def mark():
    ids, done = pick(request.json), bool(request.json.get("read"))
    with db.tx() as c:
        for i in ids:
            if done:
                c.execute("INSERT OR REPLACE INTO progress VALUES(?,?,1,?)", (i, "{}", time.time()))
            else:
                c.execute("DELETE FROM progress WHERE book_id=?", (i,))
    return jsonify(ok=True, n=len(ids))


# ---------------------------------------------------------------------------
# Two-way sync with Calibre and Audiobookshelf
# ---------------------------------------------------------------------------
def svc_of(svc):
    if svc not in Y.NAME:
        abort(404)
    return svc


@app.get("/api/sync")
def sync_status():
    out = []
    for svc, name in Y.NAME.items():
        n = dict(db.all("""SELECT s.state, COUNT(*) FROM sync_items s JOIN books b ON b.id=s.book_id
            WHERE s.service=? AND b.status='ok' GROUP BY s.state""", (svc,)))
        out.append(dict(id=svc, name=name, ready=Y.ready(db, svc), mode=Y.mode(db, svc), last=float(db.setting(f"{svc}_run") or 0),
                        push=n.get("push", 0), pull=n.get("pull", 0), conflict=n.get("conflict", 0), unsure=n.get("unsure", 0),
                        linked=sum(n.values()) if svc == "abs" else db.val(
                            "SELECT COUNT(*) FROM books b JOIN libraries l ON l.id=b.lib_id WHERE l.kind='calibre' AND b.status='ok'")))
    return jsonify(out)


@app.get("/api/sync/<svc>")
def sync_list(svc):
    q, pg = request.args, max(0, int(request.args.get("page", 0)))
    rows = db.all("""SELECT s.diff,b.id,b.title,b.author,b.cover_v,b.kind FROM sync_items s JOIN books b ON b.id=s.book_id
        WHERE s.service=? AND s.state=? AND b.status='ok' ORDER BY b.author_sort,b.series,b.series_num,b.id LIMIT 50 OFFSET ?""",
                  (svc_of(svc), q.get("which", "push"), pg * 50))
    return jsonify([{**dict(r), "diff": [[k, *v] for k, v in json.loads(r["diff"]).items()]} for r in rows])


def rescan_now(lib, job, full=False):
    """Read a library inside a job that is already running."""
    job.touched = []
    msg = S.scan(db, lib, job, full)
    for bid in job.touched[:20000]:                    # changed in Calibre: its cover may have, too
        r = db.one("SELECT id,cover_v FROM books WHERE lib_id=? AND src_key=?", (lib["id"], f"calibre:{bid}"))
        for size in ("t", "l") if r and not r["cover_v"] else ():
            p = F.cover_path(db, r["id"], 0, size)
            for x in (p, p + ".none"):
                if os.path.exists(x):
                    os.remove(x)
    return msg


def start_sync(svc):
    return jobs.add(f"Sync with {Y.NAME[svc]}", lambda x: Y.run(db, svc, x, lambda lib, full: rescan_now(lib, x, full)))


@app.post("/api/sync/<svc>/<what>")
def sync_do(svc, what):
    j = request.get_json(silent=True) or {}
    svc_of(svc)
    if what == "mode":
        if j.get("mode") not in ("ask", "auto"):
            abort(400)
        db.set_setting(f"{svc}_mode", j["mode"])
        db.set_setting(f"{svc}_seen", db.val("SELECT MAX(id) FROM changes") or 0)
        return jsonify(job=start_sync(svc).id if j["mode"] == "auto" else None)
    if what == "test":
        return jsonify(msg=Y.server(db, svc).test(db))
    if what == "run":
        Y.server(db, svc)
        return jsonify(job=start_sync(svc).id)
    which = j.get("which", "push")
    ids = [int(i) for i in j["ids"]] if j.get("ids") else Y.ids_in(db, svc, which)
    if not ids:
        raise ValueError("There is nothing waiting here.")
    # one book you looked at: do all of it. A whole list: only what the list is about
    hows = ("push", "conflict", "unsure", "pull") if j.get("ids") else (which,)
    if what == "send":
        Y.server(db, svc)
        return jsonify(job=jobs.add(f"Send {plural(len(ids), 'book')} to {Y.NAME[svc]}", lambda x: Y.send(db, svc, ids, x, hows)).id)
    if what == "take":
        return jsonify(job=jobs.add(f"Bring in {plural(len(ids), 'book')} from {Y.NAME[svc]}", lambda x: Y.take(db, svc, ids, x, hows)).id)
    if what == "leave":
        Y.leave(db, svc, ids)
        return jsonify(ok=True)
    abort(404)


def keep_in_step():
    """Automatic sync: your changes go out after half a minute of quiet, a full check runs every half hour."""
    while True:
        time.sleep(10)
        try:
            for svc in Y.NAME:
                if jobs.busy() or Y.mode(db, svc) != "auto" or not Y.ready(db, svc):
                    continue
                top, seen = db.val("SELECT MAX(id) FROM changes") or 0, int(db.setting(f"{svc}_seen") or 0)
                if time.time() - float(db.setting(f"{svc}_tried") or 0) > 1800:
                    db.set_setting(f"{svc}_tried", time.time())
                    db.set_setting(f"{svc}_seen", top)
                    start_sync(svc)
                elif top > seen and time.time() - (db.val("SELECT MAX(ts) FROM batches") or 0) > 30:
                    ids = [r[0] for r in db.all("SELECT DISTINCT book_id FROM changes WHERE id>?", (seen,))]
                    db.set_setting(f"{svc}_seen", top)
                    if svc == "calibre":
                        ids = [i for i in ids if (db.val("SELECT src_key FROM books WHERE id=?", (i,)) or "").startswith("calibre:")]
                    else:
                        ids = [i for i in ids if Y.get_row(db, svc, i)[2]]
                    if ids:
                        jobs.add(f"Send {plural(len(ids), 'book')} to {Y.NAME[svc]}", lambda x, s=svc, i=ids: Y.send(db, s, i, x))
        except Exception as e:                          # a server that is off for the night is not a reason to stop
            print("sync:", e, flush=True)


@app.get("/api/sources/test")
def sources_test():
    return jsonify(L.test_sources(db))


@app.post("/api/book/<int:bid>/cover")
def put_cover(bid):
    if request.files.get("file"):
        data = request.files["file"].read(30_000_000)
        if not F.enrich.image_size(data)[0]:
            raise ValueError("That file isn't a picture Stackroom can use. Try a JPG or PNG.")
    else:
        try:
            data = F.fetch_image(request.json["url"])
        except OSError as e:
            raise ValueError(f"Couldn't download that picture ({e}).")
    with db.tx() as c:
        batch = db.new_batch(c, "Changed a cover")
        F.set_cover(db, c, batch, bid, data)
    return jsonify(ok=True, batch=batch)


@app.post("/api/remove")
def remove():
    ids = pick(request.json)
    stamp = time.strftime("%Y-%m-%d_%H%M%S")
    batch, n = F.with_moves(db, f"Removed {plural(len(ids), 'book')}",
                            lambda c, b, m: F.remove_books(db, c, b, ids, m, stamp))
    return jsonify(batch=batch, removed=len(ids), files_moved=n)


@app.get("/api/history")
def history():
    return jsonify([dict(r) for r in db.all("""SELECT id,ts,label,undone,(SELECT COUNT(*) FROM changes c
        WHERE c.batch_id=b.id) n FROM batches b ORDER BY id DESC LIMIT 200""")])


@app.post("/api/undo/<int:batch>")
def undo(batch):
    err = db.undo(batch)
    if err:
        raise ValueError(err)
    return jsonify(ok=True)


# ---------------------------------------------------------------------------
# Fix-ups, duplicates, authors
# ---------------------------------------------------------------------------
@app.get("/api/fixups")
def fixups():
    q = request.args
    w, a = "s.status='pending' AND b.status='ok'", []
    if q.get("kind"):
        w += " AND s.kind=?"; a.append(q["kind"])
    if q.get("level") == "sure":
        w += " AND s.score>=88"
    elif q.get("level") == "check":
        w += " AND s.score<88"
    if q.get("reason"):
        w += " AND instr(s.reason, ?)>0"; a.append(q["reason"])
    page = max(0, int(q.get("page", 0)))
    rows = db.all(f"""SELECT s.*, b.title,b.author,b.series,b.series_index,b.year,b.publisher,b.narrator,b.isbn,b.asin,
        b.language,b.tags,b.description,b.cover_v,b.kind bkind FROM suggestions s JOIN books b ON b.id=s.book_id
        WHERE {w} ORDER BY s.score DESC, b.author_sort, b.id LIMIT 50 OFFSET ?""", (*a, page * 50))
    out = []
    for r in rows:
        p = json.loads(r["proposal"])
        out.append({"id": r["id"], "book_id": r["book_id"], "kind": r["kind"], "reason": r["reason"],
                    "score": r["score"], "source": r["source"], "cover_url": r["cover_url"], "cover_v": r["cover_v"],
                    "title": r["title"], "author": r["author"],
                    "changes": [[k, r[k] or "", p[k]] for k in EDITABLE if k in p]})
    ids = [x[0] for x in db.all(f"SELECT s.id FROM suggestions s JOIN books b ON b.id=s.book_id WHERE {w}", a)] \
        if q.get("all") else []
    return jsonify(total=db.val(f"SELECT COUNT(*) FROM suggestions s JOIN books b ON b.id=s.book_id WHERE {w}", a),
                   items=out, ids=ids)


@app.post("/api/fixups/apply")
def fix_apply():
    ids = [int(i) for i in request.json["ids"]]
    only = {int(k): set(v) for k, v in (request.json.get("only") or {}).items()}
    if len(ids) > 60:
        return jsonify(job=jobs.add("Applying fix-ups", lambda j: f"{F.apply_suggestions(db, ids, j):,} applied").id)
    return jsonify(applied=F.apply_suggestions(db, ids, only=only), batch=db.val("SELECT MAX(id) FROM batches"))


@app.post("/api/fixups/reject")
def fix_reject():
    with db.tx() as c:
        c.executemany("UPDATE suggestions SET status='rejected' WHERE id=?", [(int(i),) for i in request.json["ids"]])
    return jsonify(ok=True)


@app.get("/api/dupes")
def dupes():
    q, a, w = request.args, [], "status='open'"
    if q.get("sure"):
        w += " AND sure=1"
    if q.get("reason"):
        w += " AND reason=?"; a.append(q["reason"])
    page = max(0, int(q.get("page", 0)))
    out = []
    for g in db.all(f"SELECT * FROM dupe_groups WHERE {w} ORDER BY id LIMIT 20 OFFSET ?", (*a, page * 20)):
        ids = json.loads(g["ids"])
        bs = [dict(r) for r in db.all(f"""SELECT b.id,b.title,b.author,b.series,b.series_index,b.year,b.formats,b.size,
            b.duration,b.cover_v,b.health,b.kind,l.name lib,l.allow_changes,
            (SELECT path FROM files WHERE book_id=b.id ORDER BY pos LIMIT 1) path,
            (SELECT COUNT(*) FROM files WHERE book_id=b.id) nfiles
            FROM books b JOIN libraries l ON l.id=b.lib_id WHERE b.status='ok' AND b.id IN ({','.join('?' * len(ids))})""", ids)]
        if len(bs) > 1:
            out.append({**dict(g), "ids": ids, "books": bs})
    return jsonify(items=out, total=db.val(f"SELECT COUNT(*) FROM dupe_groups WHERE {w}", a),
                   sure=db.val("SELECT COUNT(*) FROM dupe_groups WHERE status='open' AND sure=1"),
                   reasons=[list(r) for r in db.all("SELECT reason,COUNT(*) FROM dupe_groups WHERE status='open' GROUP BY reason")])


@app.post("/api/dupes/resolve")
def dupes_resolve():
    j = request.json
    if j.get("all_sure"):
        ch = [(r[0], None, "keep") for r in db.all("SELECT id FROM dupe_groups WHERE status='open' AND sure=1")]
        return jsonify(job=jobs.add("Cleaning up duplicates", lambda job: "{removed:,} copies removed".format(
            **F.resolve_dupes(db, ch, job))).id)
    return jsonify(F.resolve_dupes(db, [(int(j["group"]), j.get("keep"), j.get("how", "keep"))]))


@app.post("/api/dupes/dismiss")
def dupes_dismiss():
    with db.tx() as c:
        r = c.execute("SELECT key FROM dupe_groups WHERE id=?", (int(request.json["group"]),)).fetchone()
        c.execute("UPDATE dupe_groups SET status='dismissed' WHERE id=?", (int(request.json["group"]),))
    if r:
        db.decisions.dismiss_dupe(r[0])
    return jsonify(ok=True)


@app.get("/api/author-groups")
def author_groups():
    return jsonify(F.author_groups(db))


@app.post("/api/authors/merge")
def authors_merge():
    m = [(list(x["names"]), x["canonical"]) for x in request.json["merges"]]
    if not m:
        raise ValueError("Nothing to merge.")
    return jsonify(books=F.merge_authors(db, m), batch=db.val("SELECT MAX(id) FROM batches"))


@app.post("/api/authors/reject")
def authors_reject():
    F.reject_authors(db, request.json["names"], request.json.get("level", ""))
    return jsonify(ok=True)


# ---------------------------------------------------------------------------
# Jobs and libraries
# ---------------------------------------------------------------------------
@app.get("/api/jobs")
def job_list():
    return jsonify([j.public() for j in reversed(list(jobs.jobs.values()))])


@app.post("/api/jobs/<int:i>/stop")
def job_stop(i):
    if i in jobs.jobs:
        jobs.jobs[i].stop = True
    return jsonify(ok=True)


@app.post("/api/run/<what>")
def run(what):
    j = request.get_json(silent=True) or {}
    if what == "cleanup":
        job = jobs.add("Title check", lambda x: F.run_cleanup(db, x))
    elif what == "dupes":
        job = jobs.add("Duplicate scan", lambda x: F.run_dupes(db, x))
    elif what == "metadata":
        ids = pick(j)[:max(1, min(5000, int(j.get("limit") or 5000)))]
        if not ids:
            raise ValueError("Every book here has already been looked up.")
        job = jobs.add(f"Web lookup for {plural(len(ids), 'book')}", lambda x: F.run_metadata(db, ids, j.get("auto", "fill"), x, j.get("again", False)))
    elif what == "export":
        ids, dest = pick(j), j.get("dest", "")
        if not os.path.isdir(dest):
            raise ValueError("Choose a folder that exists.")
        job = jobs.add(f"Copy {plural(len(ids), 'book')}", lambda x: F.run_export(db, ids, dest, x, bool(j.get("cbz"))))
    else:
        abort(404)
    return jsonify(job=job.id)


def start_scan(lib, full=False):
    lib = dict(lib)
    def go(x):
        db.touched = []
        msg = rescan_now(lib, x, full)
        if lib["kind"] == "comics":
            F.warm_covers(db, x, lib["id"])
        if lib["kind"] != "comics":
            msg += "; " + F.run_cleanup(db, x, None if full or len(db.touched) > 20000 else db.touched)
        return msg
    return jobs.add(f"Scan {lib['name']}", go)


@app.post("/api/libraries")
def lib_add():
    j = request.json
    path = os.path.abspath(j["path"].strip().strip('"'))
    if not os.path.isdir(path):
        raise ValueError(f"There's no folder at {path}.")
    kind = j.get("kind") or "auto"
    kind = S.guess_kind(path) if kind == "auto" else "mixed" if kind == "books" else kind
    if kind not in ("calibre", "books", "audio", "mixed", "comics"):
        raise ValueError("Unknown library type.")
    if kind == "calibre" and not os.path.isfile(os.path.join(path, "metadata.db")):
        raise ValueError("That folder has no metadata.db, so it isn't a Calibre library. Choose \u201cBooks and audiobooks\u201d instead.")
    if db.val("SELECT 1 FROM libraries WHERE path=?", (path,)):
        raise ValueError("That folder is already in Stackroom.")
    with db.tx() as c:
        i = c.execute("INSERT INTO libraries(name,path,kind) VALUES(?,?,?)",
                      (j.get("name") or os.path.basename(path) or path, path, kind)).lastrowid
    return jsonify(id=i, job=start_scan(db.one("SELECT * FROM libraries WHERE id=?", (i,))).id)


@app.post("/api/libraries/<int:i>")
def lib_update(i):
    j = request.json
    l = db.one("SELECT * FROM libraries WHERE id=?", (i,))
    if not l:
        abort(404)
    if j.get("action") == "scan":
        return jsonify(job=start_scan(l, j.get("full", False)).id)
    if j.get("action") == "forget":
        if jobs.busy():
            raise ValueError("Wait for the running job to finish first.")
        with db.tx() as c:
            c.execute("DELETE FROM sync_items WHERE book_id IN (SELECT id FROM books WHERE lib_id=?)", (i,))
            for t, k in (("files", "book_id"), ("book_authors", "book_id"), ("suggestions", "book_id"),
                         ("progress", "book_id"), ("fts", "rowid")):
                c.execute(f"DELETE FROM {t} WHERE {k} IN (SELECT id FROM books WHERE lib_id=?)", (i,))
            c.execute("DELETE FROM books WHERE lib_id=?", (i,))
            c.execute("DELETE FROM chunks WHERE lib_id=?", (i,))
            c.execute("DELETE FROM libraries WHERE id=?", (i,))
            c.execute("DELETE FROM dupe_groups WHERE status='open'")
            c.execute("DELETE FROM authors WHERE id NOT IN (SELECT author_id FROM book_authors)")
        return jsonify(ok=True)
    if j.get("kind") and j["kind"] != l["kind"]:
        if "calibre" in (l["kind"], j["kind"]) or j["kind"] not in ("audio", "mixed", "comics"):
            raise ValueError("A Calibre library stays a Calibre library. Remove it and add the folder again to read it differently.")
        with db.tx() as c:
            c.execute("UPDATE libraries SET kind=? WHERE id=?", (j["kind"], i))
            c.execute("DELETE FROM chunks WHERE lib_id=?", (i,))
        return jsonify(ok=True, job=start_scan(db.one("SELECT * FROM libraries WHERE id=?", (i,))).id)
    if "allow_changes" in j:
        on = bool(j["allow_changes"])
        if on:
            t = os.path.join(l["path"], ".stackroom-test")
            try:
                open(t, "w").close()
                os.remove(t)
            except OSError:
                raise ValueError("Stackroom can't write to that folder. In Docker, remove \u201c:ro\u201d from that "
                                 "folder's line in docker-compose.yml and restart.")
        with db.tx() as c:
            c.execute("UPDATE libraries SET allow_changes=? WHERE id=?", (int(on), i))
    if j.get("name"):
        with db.tx() as c:
            c.execute("UPDATE libraries SET name=? WHERE id=?", (j["name"].strip(), i))
    return jsonify(ok=True)


@app.post("/api/libraries/<int:i>/upload")
def upload(i):
    l = db.one("SELECT * FROM libraries WHERE id=?", (i,))
    if not l or l["kind"] == "calibre" or not l["allow_changes"]:
        raise ValueError("Turn on \u201cAllow file changes\u201d for a folder library before adding books to it.")
    import shutil
    import tempfile
    n = 0
    for up in request.files.getlist("files"):
        name = core.sanitize(os.path.basename((up.filename or "").replace("\\", "/")))
        ext = os.path.splitext(name)[1].lower()
        ok = S.COMIC_EXTS | {".pdf"} if l["kind"] == "comics" else \
            core.AUDIO_EXTS if l["kind"] == "audio" else S.ALL_EXTS
        if ext not in ok:
            raise ValueError(f"{name} doesn't belong in this kind of library.")
        with tempfile.TemporaryDirectory(dir=db.data) as td:
            t = os.path.join(td, name)
            up.save(t)
            if ext in S.COMIC_EXTS or l["kind"] == "comics":
                kind, f, _ = S.read_comic(t, name)
                folder = os.path.join(l["path"], "Magazines" if kind == "magazine" else "Comics", core.sanitize(f["series"]))
            else:
                b = next(iter(core.scan_library(td, True, True, lambda *a: None)), None)
                if not b:
                    raise ValueError(f"{name} couldn't be read.")
                b.title = F.clean_title(b.title, b.author, b.series)[0].get("title", b.title)
                b.author = (split_authors(db.canon_authors(b.author)) or [""])[0]
                folder = b.dest_folder(l["path"])
            os.makedirs(folder, exist_ok=True)
            out = os.path.join(folder, name)
            if os.path.exists(out):
                raise ValueError(f"{name} is already in the library.")
            shutil.copyfile(t, out)
            n += 1
    return jsonify(added=n, job=start_scan(l).id)


@app.get("/api/browse")
def browse():
    p = request.args.get("path", "")
    if not p:
        if os.name == "nt":
            return jsonify(path="", parent=None, dirs=[f"{d}:\\" for d in string.ascii_uppercase if os.path.exists(f"{d}:\\")])
        p = "/"
    p = os.path.abspath(p)
    try:
        with os.scandir(p) as it:
            dirs = sorted((e.name for e in it if e.is_dir() and not S.skip_dir(e.name)), key=core.natural_key)
    except OSError:
        raise ValueError("Stackroom isn't allowed to open that folder.")
    if p == "/":
        dirs = [d for d in dirs if d not in ("proc", "sys", "dev", "bin", "sbin", "lib", "lib64", "etc", "run", "boot",
                                             "usr", "var", "tmp", "app", "root", "opt", "srv")]
    parent = os.path.dirname(p)
    return jsonify(path=p, parent="" if parent == p else parent, calibre=os.path.isfile(os.path.join(p, "metadata.db")),
                   dirs=dirs[:2000])


@app.route("/api/settings", methods=["GET", "POST"])
def settings():
    if request.method == "POST":
        if "look" in request.json:
            k = request.json["look"]
            if k.get("mode") not in ("auto", "light", "dark") or not all(re.fullmatch(r"#[0-9a-f]{6}", str(k.get(x)).lower()) for x in ("main", "acc")):
                raise ValueError("That isn't a colour Stackroom understands.")
            db.set_setting("look", json.dumps({x: k[x] for x in ("mode", "main", "acc")}))
        for k in ("comicvine_key", "hardcover_token", "google_key", "contact", "abs_url", "abs_token", "calibre_url", "calibre_user", "calibre_pass"):
            if k in request.json:
                if k.endswith("_url") and request.json[k].strip() and not re.match(r"https?://", request.json[k].strip()):
                    raise ValueError("The address needs to start with http:// or https://")
                db.set_setting(k, request.json[k].strip())
        L.net.off.clear()
    k = L.keys_of(db)                               # keys are never sent back to the browser
    return jsonify(comicvine="comicvine" in k, hardcover="hardcover" in k, google="google" in k,
                   contact=db.setting("contact"), data=db.data, abs_url=db.setting("abs_url"), abs=bool(db.setting("abs_token")), look=look(),
                   calibre_url=db.setting("calibre_url"), calibre_user=db.setting("calibre_user"), calibre=bool(db.setting("calibre_pass")))


# ---------------------------------------------------------------------------
# Readers
# ---------------------------------------------------------------------------
@app.post("/api/book/<int:bid>/progress")
def progress(bid):
    j = request.json
    with db.tx() as c:
        if j.get("clear"):
            c.execute("DELETE FROM progress WHERE book_id=?", (bid,))
        else:
            c.execute("INSERT OR REPLACE INTO progress VALUES(?,?,?,?)",
                      (bid, json.dumps(j["pos"]), max(0, min(1, float(j["pct"]))), time.time()))
    return jsonify(ok=True)


OPF = "{http://www.idpf.org/2007/opf}"


def epub_file(bid):
    for f in db.files(bid):
        if f["ext"] == ".epub":
            return file_row(f["id"])["path"]
    abort(404)


@app.get("/api/book/<int:bid>/epub")
def epub(bid):
    try:
        with zipfile.ZipFile(epub_file(bid)) as z:
            names = set(z.namelist())
            opf_path, opf = F.enrich._epub_opf(z)
            base = posixpath.dirname(opf_path)
            res = lambda rel, b=base: posixpath.normpath(posixpath.join(b, urllib.parse.unquote(rel.split("#")[0])))
            items = {i.get("id"): i for i in opf.iter(f"{OPF}item")}
            spine = []
            for r in opf.iter(f"{OPF}itemref"):
                it = items.get(r.get("idref"))
                if it is not None and it.get("href"):
                    p = res(it.get("href"))
                    if p in names:
                        spine.append(p)
            sizes = [z.getinfo(p).file_size for p in spine]
            toc = _toc(z, items, spine, res, names)
    except (zipfile.BadZipFile, KeyError, ET.ParseError, AttributeError, TypeError):
        raise ValueError("This EPUB is damaged and can't be opened.")
    if not spine:
        raise ValueError("This EPUB has no readable chapters.")
    return jsonify(spine=spine, sizes=sizes, toc=toc)


def _toc(z, items, spine, res, names):
    out = []
    try:
        nav = next((i for i in items.values() if "nav" in (i.get("properties") or "").split()), None)
        ncx = next((i for i in items.values() if i.get("media-type") == "application/x-dtbncx+xml"), None)
        if ncx is not None and res(ncx.get("href")) in names:
            p = res(ncx.get("href"))
            n = "{http://www.daisy.org/z3986/2005/ncx/}"
            for pt in ET.fromstring(z.read(p)).iter(f"{n}navPoint"):
                src = pt.find(f"{n}content").get("src")
                t = "".join(pt.find(f"{n}navLabel").itertext()).strip()
                out.append((t, res(src, posixpath.dirname(p))))
        elif nav is not None:
            p = res(nav.get("href"))
            for m in re.finditer(r'<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>', z.read(p).decode("utf-8", "ignore"), re.S | re.I):
                out.append((S.strip_html(m.group(2)), res(m.group(1), posixpath.dirname(p))))
    except Exception:
        pass
    idx = {p: i for i, p in enumerate(spine)}
    return [{"t": t[:120], "i": idx[p]} for t, p in out if t and p in idx][:600]


VOID = "area|base|br|col|embed|hr|img|input|link|meta|param|source|track|wbr"


@app.get("/read/<int:bid>/<path:name>")
def epub_part(bid, name):
    with zipfile.ZipFile(epub_file(bid)) as z:
        try:
            data = z.read(name)
        except KeyError:
            abort(404)
    ext = posixpath.splitext(name)[1].lower()
    mt = {".xhtml": "text/html", ".html": "text/html", ".htm": "text/html", ".xml": "text/html", ".css": "text/css",
          ".svg": "image/svg+xml", ".ttf": "font/ttf", ".otf": "font/otf", ".woff": "font/woff", ".woff2": "font/woff2"
          }.get(ext) or mimetypes.guess_type(name)[0] or "application/octet-stream"
    if mt == "text/html":
        head = data[:200]
        enc = re.search(rb'encoding=["\']([\w-]+)', head)
        try:
            t = data.decode(enc.group(1).decode() if enc else "utf-8")
        except (UnicodeDecodeError, LookupError):
            t = data.decode("cp1252", "replace")
        t = re.sub(r"^\ufeff?\s*<\?xml[^>]*\?>", "", t)
        t = re.sub(r"<script\b.*?(?:</script>|/>)", "", t, flags=re.S | re.I)
        # XHTML allows <a id="x"/> and <title/>; as HTML those would swallow the page
        t = re.sub(rf"<(?!(?:{VOID})\b)([a-zA-Z][\w:-]*)((?:\s[^<>]*?)?)\s*/>", r"<\1\2></\1>", t)
        data, mt = t.encode("utf-8"), "text/html; charset=utf-8"
    r = Response(data, mimetype=None, content_type=mt)
    # a book can never run scripts or call out to the internet
    r.headers["Content-Security-Policy"] = ("default-src 'none'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                                            "font-src 'self' data:; media-src 'self'")
    r.headers["Cache-Control"] = "private, max-age=3600"
    return r


def comic_file(bid):
    for f in db.files(bid):
        if f["ext"] in S.COMIC_EXTS:
            return file_row(f["id"])["path"]
    abort(404)


@functools.lru_cache(maxsize=128)
def _pages(path, mtime):
    with S.open_archive(path) as z:
        return tuple(S.comic_pages(z))


@app.get("/api/book/<int:bid>/pages")
def pages(bid):
    p = comic_file(bid)
    try:
        return jsonify(pages=len(_pages(p, os.path.getmtime(p))))
    except Exception:
        raise ValueError("This comic won't open. It may be damaged, or a .cbr file on a computer without UnRAR.")


@app.get("/page/<int:bid>/<int:n>")
def page(bid, n):
    p = comic_file(bid)
    names = _pages(p, os.path.getmtime(p))
    if n >= len(names):
        abort(404)
    with S.open_archive(p) as z:
        data = z.read(names[n])
    r = Response(data, content_type=mimetypes.guess_type(names[n])[0] or "image/jpeg")
    r.headers["Cache-Control"] = "private, max-age=86400"
    return r


# ---------------------------------------------------------------------------
# OPDS: browse and download from KOReader, Moon+ Reader, Panels, Mihon ...
# ---------------------------------------------------------------------------
def opds_feed(title, self_url, entries, nxt=""):
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    e = escape
    q = {'"': "&quot;"}
    x = ['<?xml version="1.0" encoding="utf-8"?>\n<feed xmlns="http://www.w3.org/2005/Atom" '
         'xmlns:opds="http://opds-spec.org/2010/catalog">',
         f"<id>stackroom:{e(self_url)}</id><title>{e(title)}</title><updated>{now}</updated>",
         f'<link rel="self" href="{e(self_url, q)}" type="application/atom+xml;profile=opds-catalog"/>',
         '<link rel="start" href="/opds" type="application/atom+xml;profile=opds-catalog;kind=navigation"/>',
         '<link rel="search" href="/opds/search.xml" type="application/opensearchdescription+xml"/>']
    if nxt:
        x.append(f'<link rel="next" href="{e(nxt, q)}" type="application/atom+xml;profile=opds-catalog"/>')
    return Response("".join(x) + "".join(entries) + "</feed>",
                    content_type="application/atom+xml;profile=opds-catalog;charset=utf-8")


@app.get("/opds")
def opds():
    nav = [("Recently added", "sort=added"), ("Ebooks by author", "kind=ebook&sort=author"),
           ("Ebooks by title", "kind=ebook&sort=title"), ("Comics", "kind=comic&sort=series"),
           ("Magazines", "kind=magazine&sort=series"), ("Audiobooks", "kind=audio&sort=author"), ("Favourites", "fav=1")]
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return opds_feed("Stackroom", "/opds", [
        f'<entry><title>{t}</title><id>stackroom:{i}</id><updated>{now}</updated><link rel="subsection" '
        f'href="/opds/books?{escape(u)}" type="application/atom+xml;profile=opds-catalog;kind=acquisition"/></entry>'
        for i, (t, u) in enumerate(nav)])


@app.get("/opds/search.xml")
def opds_search():
    return Response('<?xml version="1.0"?><OpenSearchDescription xmlns="http://a9.com/-/spec/opensearch/1.1/">'
                    '<ShortName>Stackroom</ShortName><Url type="application/atom+xml;profile=opds-catalog" '
                    f'template="{escape(request.host_url)}opds/books?q={{searchTerms}}"/></OpenSearchDescription>',
                    content_type="application/opensearchdescription+xml")


@app.get("/opds/books")
def opds_books():
    q = request.args.to_dict()
    pg = max(0, int(q.pop("page", 0)))
    w, a = where(q)
    rows = db.all(f"SELECT b.* FROM books b WHERE {w} ORDER BY {SORTS.get(q.get('sort'), SORTS['title'])} LIMIT 51 OFFSET ?",
                  (*a, pg * 50))
    out, e = [], escape
    for b in rows[:50]:
        t = b["title"] + (f" ({b['series']} #{b['series_index']})" if b["series"] and b["series_index"]
                          and b["kind"] in ("ebook", "audio") else "")
        links = "".join(f'<link rel="http://opds-spec.org/acquisition" href="/file/{f["id"]}" length="{f["size"]}" '
                        f'type="{mimetypes.guess_type("x" + f["ext"])[0] or "application/octet-stream"}"/>'
                        for f in db.files(b["id"])[:200])
        out.append(f'<entry><title>{e(t)}</title><id>stackroom:book:{b["id"]}</id>'
                   f'<updated>{datetime.fromtimestamp(b["added"] or 0, timezone.utc).isoformat(timespec="seconds")}</updated>'
                   + "".join(f"<author><name>{e(x)}</name></author>" for x in split_authors(b["author"]))
                   + f'<summary>{e((b["description"] or "")[:1500])}</summary>'
                   + f'<link rel="http://opds-spec.org/image" href="/cover/{b["id"]}?l=1&amp;v={b["cover_v"]}" type="image/jpeg"/>'
                   + f'<link rel="http://opds-spec.org/image/thumbnail" href="/cover/{b["id"]}?v={b["cover_v"]}" type="image/jpeg"/>'
                   + links + "</entry>")
    nxt = "/opds/books?" + urllib.parse.urlencode({**q, "page": pg + 1}) if len(rows) > 50 else ""
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", "\x01".join(out)).split("\x01")
    return opds_feed("Stackroom", request.full_path, text, nxt)


def serve(host=None, port=None):
    from waitress import serve as w
    host = host or os.environ.get("HOST") or ("0.0.0.0" if IN_DOCKER else "127.0.0.1")
    port = int(port or os.environ.get("PORT") or 8790)
    print(f"Stackroom {VERSION} on http://{host}:{port}   data: {db.data}", flush=True)
    if db.upgraded:                                     # new reading rules: go over everything once
        db.upgraded = False
        for l in db.all("SELECT * FROM libraries"):
            start_scan(l, full=l["kind"] == "calibre")
    threading.Thread(target=keep_in_step, daemon=True).start()
    w(app, host=host, port=port, threads=12, channel_timeout=300, max_request_body_size=4 * 1024 ** 3)


if __name__ == "__main__":
    serve()
