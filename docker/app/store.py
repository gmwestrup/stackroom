"""Stackroom - the library database (SQLite, built for 100,000+ books)."""
import contextlib
import json
import os
import re
import sqlite3
import threading
import time

from library_db import DecisionsDB, author_key, strip_diacritics
from names import normalize_author, author_sort, title_sort

SCHEMA = """
CREATE TABLE IF NOT EXISTS libraries(
  id INTEGER PRIMARY KEY, name TEXT, path TEXT UNIQUE, kind TEXT,
  allow_changes INT DEFAULT 0, last_scan REAL, managed INT DEFAULT 0, was TEXT DEFAULT '', save TEXT DEFAULT 'ask');
CREATE TABLE IF NOT EXISTS books(
  id INTEGER PRIMARY KEY, lib_id INT, src_key TEXT, kind TEXT, status TEXT DEFAULT 'ok',
  merged_into INT, title TEXT, title_sort TEXT, author TEXT, author_sort TEXT,
  series TEXT, series_index TEXT, series_num REAL, year TEXT, publisher TEXT, language TEXT,
  isbn TEXT, asin TEXT, narrator TEXT, description TEXT, tags TEXT, subtitle TEXT DEFAULT '', listen INT DEFAULT 0, duration REAL DEFAULT 0,
  size INT DEFAULT 0, formats TEXT, cover_src TEXT, cover_v INT DEFAULT 0, health TEXT,
  added REAL, edits TEXT, rating INT DEFAULT 0, fav INT DEFAULT 0, seen INT DEFAULT 0,
  match TEXT DEFAULT '', match_ts REAL DEFAULT 0, prov TEXT, conf INT DEFAULT 0, note TEXT, dirty REAL DEFAULT 0,
  UNIQUE(lib_id, src_key));
CREATE INDEX IF NOT EXISTS b_title ON books(status, title_sort);
CREATE INDEX IF NOT EXISTS b_author ON books(status, author_sort, series, series_num);
CREATE INDEX IF NOT EXISTS b_added ON books(status, added);
CREATE INDEX IF NOT EXISTS b_kind_t ON books(status, kind, title_sort);
CREATE INDEX IF NOT EXISTS b_kind_a ON books(status, kind, author_sort, series, series_num);
CREATE INDEX IF NOT EXISTS b_kind_n ON books(status, kind, added);
CREATE INDEX IF NOT EXISTS b_listen_t ON books(status, title_sort) WHERE listen=1;
CREATE INDEX IF NOT EXISTS b_listen_a ON books(status, author_sort, series, series_num) WHERE listen=1;
CREATE INDEX IF NOT EXISTS b_series ON books(series, series_num);
CREATE INDEX IF NOT EXISTS b_match ON books(status, match, id);
CREATE INDEX IF NOT EXISTS b_dirty ON books(dirty) WHERE dirty>0;
CREATE INDEX IF NOT EXISTS b_merged ON books(merged_into) WHERE merged_into IS NOT NULL;
CREATE TABLE IF NOT EXISTS files(
  id INTEGER PRIMARY KEY, book_id INT, path TEXT, ext TEXT, size INT, pos INT);
CREATE INDEX IF NOT EXISTS f_book ON files(book_id);
CREATE INDEX IF NOT EXISTS f_size ON files(size);
CREATE INDEX IF NOT EXISTS f_path ON files(path);
CREATE TABLE IF NOT EXISTS authors(id INTEGER PRIMARY KEY, name TEXT UNIQUE, sort TEXT);
CREATE TABLE IF NOT EXISTS book_authors(book_id INT, author_id INT, pos INT, PRIMARY KEY(book_id, author_id));
CREATE INDEX IF NOT EXISTS ba_author ON book_authors(author_id);
CREATE TABLE IF NOT EXISTS chunks(lib_id INT, name TEXT, sig TEXT, PRIMARY KEY(lib_id, name));
CREATE TABLE IF NOT EXISTS batches(
  id INTEGER PRIMARY KEY, ts REAL, label TEXT, meta TEXT, undone INT DEFAULT 0, user INT DEFAULT 0);
CREATE TABLE IF NOT EXISTS changes(
  id INTEGER PRIMARY KEY, batch_id INT, book_id INT, before TEXT, after TEXT);
CREATE INDEX IF NOT EXISTS c_batch ON changes(batch_id);
CREATE INDEX IF NOT EXISTS c_book ON changes(book_id);
CREATE TABLE IF NOT EXISTS suggestions(
  id INTEGER PRIMARY KEY, book_id INT, kind TEXT, proposal TEXT, reason TEXT, score REAL,
  source TEXT, cover_url TEXT, status TEXT DEFAULT 'pending', UNIQUE(book_id, kind, proposal));
CREATE INDEX IF NOT EXISTS s_status ON suggestions(status, kind, score);
CREATE TABLE IF NOT EXISTS dupe_groups(
  id INTEGER PRIMARY KEY, key TEXT, kind TEXT, reason TEXT, detail TEXT, ids TEXT, keep INT,
  merge INT DEFAULT 0, sure INT DEFAULT 0, status TEXT DEFAULT 'open');
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE COLLATE NOCASE, pw TEXT, ko TEXT,
  rights TEXT DEFAULT '[]', libs TEXT DEFAULT '', off INT DEFAULT 0, ts REAL);
CREATE TABLE IF NOT EXISTS progress(user INT DEFAULT 0, book_id INT, pos TEXT, pct REAL, ts REAL, PRIMARY KEY(user, book_id));
CREATE TABLE IF NOT EXISTS favs(user INT, book_id INT, PRIMARY KEY(user, book_id));
CREATE TABLE IF NOT EXISTS sync_items(
  service TEXT, book_id INT, item_id TEXT, base TEXT DEFAULT '{}', diff TEXT DEFAULT '{}', state TEXT DEFAULT '',
  ts REAL, PRIMARY KEY(service, book_id));
CREATE INDEX IF NOT EXISTS sy_state ON sync_items(service, state);
DROP TABLE IF EXISTS abs_links;
CREATE TABLE IF NOT EXISTS shelves(id INTEGER PRIMARY KEY, name TEXT, rule TEXT DEFAULT '', ts REAL, user INT DEFAULT 0, shared INT DEFAULT 0);
CREATE TABLE IF NOT EXISTS shelf_books(shelf_id INT, book_id INT, ts REAL, PRIMARY KEY(shelf_id, book_id));
CREATE TABLE IF NOT EXISTS chapters(book_id INTEGER PRIMARY KEY, src TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS wants(id INTEGER PRIMARY KEY, svc TEXT, ref TEXT, kind TEXT, title TEXT, author TEXT, asin TEXT, cover TEXT,
  state TEXT DEFAULT 'asked', msg TEXT DEFAULT '', ts REAL, book_id INT, user INT DEFAULT 0, UNIQUE(svc, ref));
CREATE TABLE IF NOT EXISTS docs(hash TEXT PRIMARY KEY, book_id INT);
CREATE TABLE IF NOT EXISTS kosync(user INT, doc TEXT, progress TEXT, pct REAL, device TEXT, device_id TEXT, ts INT, PRIMARY KEY(user, doc));
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(
  title, author, series, extra, tokenize="unicode61 remove_diacritics 2", prefix='2 3');
"""

EDITABLE = ("title", "subtitle", "author", "series", "series_index", "year", "publisher", "language",
            "isbn", "asin", "narrator", "description", "tags")


AUDIO = (".m4b", ".m4a", ".mp3", ".flac", ".ogg", ".oga", ".opus", ".wma", ".aac", ".wav", ".mp4", ".mka", ".aiff", ".aif")


def tidy_up(folders, roots):
    """Remove folders that a move left empty, never a library's own folder."""
    top = {os.path.normcase(os.path.abspath(r)) for r in roots}
    for d in folders:
        while d and os.path.normcase(os.path.abspath(d)) not in top and \
                any(os.path.normcase(os.path.abspath(d)).startswith(t.rstrip("/\\") + os.sep) for t in top):
            try:
                os.rmdir(d)
            except OSError:
                break
            d = os.path.dirname(d)


def split_authors(s):
    return [a.strip() for a in re.split(r"\s+&\s+", s or "") if a.strip()]


def series_num(v):
    m = re.match(r"\s*(\d+(?:\.\d+)?)", str(v or ""))
    return float(m.group(1)) if m else None


LANG = {"en": "English", "fr": "French", "de": "German", "es": "Spanish", "it": "Italian", "nl": "Dutch", "pt": "Portuguese",
        "ru": "Russian", "ja": "Japanese", "zh": "Chinese", "sv": "Swedish", "da": "Danish", "no": "Norwegian", "fi": "Finnish",
        "pl": "Polish", "la": "Latin", "el": "Greek", "cs": "Czech", "hu": "Hungarian", "tr": "Turkish", "ko": "Korean",
        "eng": "English", "fra": "French", "fre": "French", "deu": "German", "ger": "German", "spa": "Spanish", "ita": "Italian",
        "nld": "Dutch", "dut": "Dutch", "por": "Portuguese", "rus": "Russian", "jpn": "Japanese", "zho": "Chinese",
        "chi": "Chinese", "swe": "Swedish", "dan": "Danish", "nor": "Norwegian", "fin": "Finnish", "pol": "Polish",
        "lat": "Latin", "ell": "Greek", "ces": "Czech", "hun": "Hungarian", "tur": "Turkish", "kor": "Korean", "und": ""}


def language(v):
    """'en', 'en-US' and 'eng' are all English."""
    out = []
    for p in re.split(r"\s*[,;]\s*", str(v or "")):
        k = p.lower().replace("_", "-")
        n = LANG.get(k, LANG.get(k.split("-")[0], p.title() if len(p) > 3 else p))
        if n and n not in out:
            out.append(n)
    return ", ".join(out)


def lang_code(v):
    """English -> en, for the inside of a file."""
    v = (v or "").split(",")[0].strip()
    return next((k for k, n in LANG.items() if n and n.lower() == v.lower()), v if len(v) in (2, 3) else "")


def fmt_index(v):
    """1.0 -> '1', 1.5 -> '1.5', '5-8' stays."""
    s = str(v if v is not None else "").strip()
    if re.fullmatch(r"\d+(\.\d+)?", s):
        f = float(s)
        return str(int(f)) if f == int(f) else f"{f:g}"
    return s


class Store:
    def __init__(self, data_dir):
        self.data = data_dir
        os.makedirs(data_dir, exist_ok=True)
        self.path = os.path.join(data_dir, "stackroom.db")
        self.lock = threading.RLock()            # one writer at a time
        self.local = threading.local()
        self.w = self._open()
        self.w.execute("PRAGMA journal_mode=WAL")
        have = {r[1] for r in self.w.execute("PRAGMA table_info(books)")}
        if have and "subtitle" not in have:                      # database from Stackroom 1.0
            self.w.execute("ALTER TABLE books ADD COLUMN subtitle TEXT DEFAULT ''")
        listen = have and "listen" not in have                   # before 1.2
        if listen:
            self.w.execute("ALTER TABLE books ADD COLUMN listen INT DEFAULT 0")
        old = have and "dirty" not in have                       # before 1.3
        if old:
            self.w.execute("ALTER TABLE books ADD COLUMN dirty REAL DEFAULT 0")
            for k in ("managed INT DEFAULT 0", "was TEXT DEFAULT ''", "save TEXT DEFAULT 'ask'"):
                self.w.execute(f"ALTER TABLE libraries ADD COLUMN {k}")
        solo = have and "user" not in {r[1] for r in self.w.execute("PRAGMA table_info(progress)")}
        if solo:                                                 # before people had their own place in a book
            self.w.execute("ALTER TABLE progress RENAME TO progress_old")
            self.w.execute("ALTER TABLE batches ADD COLUMN user INT DEFAULT 0")
        self.w.executescript(SCHEMA)
        if solo:
            self.w.execute("INSERT INTO progress(user,book_id,pos,pct,ts) SELECT 0,book_id,pos,pct,ts FROM progress_old")
            self.w.execute("DROP TABLE progress_old")
            self.w.execute("INSERT OR IGNORE INTO favs SELECT 0,id FROM books WHERE fav=1")
        if old:                                                  # what you corrected so far isn't in the files yet
            self.w.execute("UPDATE books SET dirty=1 WHERE status='ok' AND (cover_v>0 OR (edits IS NOT NULL AND edits NOT IN ('','{}')))")
        if listen:
            self.w.execute(f"UPDATE books SET listen=1 WHERE id IN (SELECT book_id FROM files WHERE ext IN ({','.join('?' * len(AUDIO))}))", AUDIO)
            # "Ebooks" folders skipped audio without a word: they now read both
            self.w.execute("UPDATE libraries SET kind='mixed' WHERE kind='books'")
            # magazines in a library that starts at the Magazines folder were read as comics: read those again
            for i, p in self.w.execute("SELECT id, path FROM libraries WHERE kind='comics'").fetchall():
                if re.search(r"magazine", os.path.basename(p.rstrip("/\\")), re.I):
                    self.w.execute("DELETE FROM chunks WHERE lib_id=?", (i,))
        self.upgraded = bool(listen)
        self.w.commit()
        self.decisions = DecisionsDB(os.path.join(data_dir, "decisions.db"))
        self._aliases = None
        self.who = lambda: 0                     # whose change this is; the web part fills it in
        self.touched = []                        # books whose details changed during the scan that is running

    def _open(self):
        c = sqlite3.connect(self.path, check_same_thread=False, timeout=60)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("PRAGMA cache_size=-65536")
        c.execute("PRAGMA temp_store=MEMORY")
        return c

    def backup(self, keep=3):
        """One safety copy a day, the newest three kept."""
        d = os.path.join(self.data, "backups")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, time.strftime("stackroom-%Y-%m-%d.db"))
        if not os.path.exists(p):
            out = sqlite3.connect(p + ".part")
            with out:
                self.r.backup(out)
            out.close()
            os.replace(p + ".part", p)
            for old in sorted(f for f in os.listdir(d) if f.endswith(".db"))[:-keep]:
                os.remove(os.path.join(d, old))

    # -- reading ------------------------------------------------------------
    @property
    def r(self):
        if not hasattr(self.local, "c"):
            self.local.c = self._open()
        return self.local.c

    def all(self, sql, args=()):
        return self.r.execute(sql, args).fetchall()

    def one(self, sql, args=()):
        return self.r.execute(sql, args).fetchone()

    def val(self, sql, args=()):
        row = self.one(sql, args)
        return row[0] if row else None

    @contextlib.contextmanager
    def tx(self):
        with self.lock:
            try:
                yield self.w
                self.w.commit()
            except BaseException:
                self.w.rollback()
                raise

    def setting(self, k, default=""):
        v = self.val("SELECT v FROM settings WHERE k=?", (k,))
        return default if v is None else v

    def set_setting(self, k, v):
        with self.tx() as c:
            c.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (k, str(v)))

    # -- authors ------------------------------------------------------------
    def aliases(self):
        if self._aliases is None:
            self._aliases = self.decisions.all_aliases()
        return self._aliases

    def canon_authors(self, s):
        out = []
        for a in split_authors(s):
            a = normalize_author(a)
            a = self.aliases().get(author_key(a), a)
            for x in split_authors(a):           # an alias can also split a glued name
                if x not in out:
                    out.append(x)
        return " & ".join(out)

    # -- the one place a book row is written ----------------------------------
    def _derived(self, d):
        if "title" in d:
            d["title_sort"] = title_sort(d["title"])
        if "author" in d:
            au = split_authors(d["author"])
            d["author_sort"] = " & ".join(author_sort(a) for a in au).lower() or "~"
        if "series_index" in d:
            d["series_index"] = fmt_index(d["series_index"])
            d["series_num"] = series_num(d["series_index"])
        return d

    def _index(self, c, bid, fresh=False):
        b = c.execute("SELECT title,subtitle,author,series,narrator,tags,isbn,asin,publisher FROM books WHERE id=?",
                      (bid,)).fetchone()
        if not fresh:
            c.execute("DELETE FROM fts WHERE rowid=?", (bid,))
            c.execute("DELETE FROM book_authors WHERE book_id=?", (bid,))
        c.execute("INSERT INTO fts(rowid,title,author,series,extra) VALUES(?,?,?,?,?)",
                  (bid, b["title"], b["author"], b["series"],
                   " ".join(filter(None, (b["subtitle"], b["narrator"], b["tags"], b["isbn"], b["asin"], b["publisher"])))))
        for i, a in enumerate(split_authors(b["author"])):
            c.execute("INSERT OR IGNORE INTO authors(name,sort) VALUES(?,?)",
                      (a, strip_diacritics(author_sort(a)).lower()))
            aid = c.execute("SELECT id FROM authors WHERE name=?", (a,)).fetchone()[0]
            c.execute("INSERT OR IGNORE INTO book_authors VALUES(?,?,?)", (bid, aid, i))

    def upsert(self, c, lib_id, src_key, kind, fields, files, stamp, cover_src="", health="", added=None, duration=0,
               conf=70, note="", origin="File", merge=None):
        """Insert or refresh a scanned book. Anything you edited is left alone."""
        raw = fields.get("_raw", "")
        fields = {k: (str(v).strip() if v is not None else "") for k, v in fields.items() if k in EDITABLE}
        fields["title"] = fields.get("title") or "Untitled"
        fields["author"] = self.canon_authors(fields.get("author"))
        fields["language"] = language(fields.get("language"))
        if not fields.get("series"):
            fields["series_index"] = ""
        if not fields["author"] and kind in ("ebook", "audio"):
            conf, note = min(conf, 10), note or "No author found"
        extra = {"kind": kind, "cover_src": cover_src, "health": health, "seen": stamp, "conf": conf, "note": note,
                 "size": sum(f[1] for f in files),
                 "listen": int(any(os.path.splitext(f[0])[1].lower() in AUDIO for f in files)),
                 "formats": ",".join(sorted({os.path.splitext(f[0])[1].lower().lstrip(".") for f in files}))}
        row = c.execute("SELECT * FROM books WHERE lib_id=? AND src_key=?", (lib_id, src_key)).fetchone()
        if row:
            bid = row["id"]
            edits = json.loads(row["edits"] or "{}")
            if "kind" in edits:                      # you moved it between comics and magazines
                extra.pop("kind")
            if merge:                                # two-way sync decides which edited fields may follow the source again
                kept = merge(c, row, edits, {**fields, "_raw": raw})
                if kept != edits:
                    edits, extra["edits"] = kept, json.dumps(kept)
            # what the source says is remembered under an edited field, never applied over it
            new = {k: v for k, v in fields.items() if k not in edits}
            self._derived(new)
            text_same = all((row[k] or "") == (v or "") for k, v in new.items() if k in EDITABLE)
            new.update(extra)
            if row["status"] == "missing":
                new["status"] = "ok"
            if row["match"] in ("verified", "yours"):
                new["conf"], new["note"] = row["conf"], row["note"]
            c.execute(f"UPDATE books SET {','.join(k + '=?' for k in new)} WHERE id=?", (*new.values(), bid))
            c.execute("DELETE FROM files WHERE book_id=?", (bid,))
        else:
            text_same = False
            new = self._derived(dict(fields))
            new.update(extra, lib_id=lib_id, src_key=src_key, added=added or time.time(), edits="{}",
                       prov=json.dumps({"*": origin}))
            cur = c.execute(f"INSERT INTO books({','.join(new)}) VALUES({','.join('?' * len(new))})",
                            tuple(new.values()))
            bid = cur.lastrowid
        if duration:
            c.execute("UPDATE books SET duration=? WHERE id=?", (duration, bid))
        c.executemany("INSERT INTO files(book_id,path,ext,size,pos) VALUES(?,?,?,?,?)",
                      [(bid, p, os.path.splitext(p)[1].lower(), s, i) for i, (p, s) in enumerate(files)])
        if not text_same:
            self.touched.append(bid)
            self._index(c, bid, fresh=row is None)
        return bid

    # -- changes you make (all undoable) --------------------------------------
    def new_batch(self, c, label, **meta):
        return c.execute("INSERT INTO batches(ts,label,meta,user) VALUES(?,?,?,?)",
                         (time.time(), label, json.dumps(meta), self.who())).lastrowid

    def edit(self, c, batch, bid, new, source="You"):
        """Change fields of one book; remembered as yours so a rescan keeps it."""
        row = c.execute("SELECT * FROM books WHERE id=?", (bid,)).fetchone()
        if not row:
            return False
        text = {k: ("" if v is None else str(v).strip()) for k, v in new.items() if k in EDITABLE}
        if "author" in text:
            text["author"] = " & ".join(dict.fromkeys(normalize_author(a) for a in split_authors(text["author"])))
        if "series_index" in text:
            text["series_index"] = fmt_index(text["series_index"])
        if "language" in text:
            text["language"] = language(text["language"])
        if text.get("title") == "":
            text.pop("title")
        other = {k: new[k] for k in ("status", "merged_into", "rating", "cover_v", "match", "match_ts", "conf",
                                       "note", "kind") if k in new}
        diff = {k: v for k, v in {**text, **other}.items() if (row[k] if row[k] is not None else "") != v}
        if not diff:
            return False
        edits = json.loads(row["edits"] or "{}")
        before = {k: row[k] for k in diff}
        before["_edits"], before["prov"] = row["edits"], row["prov"]
        prov = json.loads(row["prov"] or "{}")
        if "kind" in diff:
            edits["kind"] = 1
        for k in diff:
            if k in EDITABLE:
                edits[k] = 1
                prov[k] = source.get(k, "") if isinstance(source, dict) else source
        c.execute("INSERT INTO changes(batch_id,book_id,before,after) VALUES(?,?,?,?)",
                  (batch, bid, json.dumps(before), json.dumps(diff)))
        if any(k in EDITABLE or k == "cover_v" for k in diff):
            diff["dirty"] = time.time()                  # the files don't say this yet
        self._write(c, bid, {**diff, "edits": json.dumps(edits), "prov": json.dumps(prov)})
        return True

    def _write(self, c, bid, vals):
        vals = self._derived(dict(vals))
        c.execute(f"UPDATE books SET {','.join(k + '=?' for k in vals)} WHERE id=?", (*vals.values(), bid))
        if any(k in EDITABLE for k in vals):
            self._index(c, bid)

    def undo(self, batch_id):
        import shutil
        with self.tx() as c:
            b = c.execute("SELECT * FROM batches WHERE id=? AND undone=0", (batch_id,)).fetchone()
            if not b:
                return "Already undone."
            later = c.execute("""SELECT b.label FROM changes x JOIN changes y ON y.book_id=x.book_id AND y.id>x.id
                JOIN batches b ON b.id=y.batch_id WHERE x.batch_id=? AND y.batch_id<>? AND b.undone=0
                LIMIT 1""", (batch_id, batch_id)).fetchone()
            if later:
                return f"A later change touched the same books. Undo \u201c{later[0]}\u201d first."
            meta = json.loads(b["meta"] or "{}")
            if meta.get("sync") or meta.get("abs"):
                import sync
                try:
                    sync.put_back(self, c, meta)
                except ValueError as e:
                    return str(e)
            moves = meta.get("moves", [])
            if meta.get("put"):                                  # a file that was added or replaced: the new one steps aside
                bid, p = meta["put"]
                root = c.execute("SELECT l.path FROM libraries l JOIN books b ON b.lib_id=l.id WHERE b.id=?", (bid,)).fetchone()
                if root and os.path.exists(p):
                    t = os.path.join(root[0], ".stackroom-trash", time.strftime("%Y-%m-%d_%H%M%S") + "-undone", os.path.relpath(p, root[0]))
                    os.makedirs(os.path.dirname(t), exist_ok=True)
                    os.rename(p, t)
                if not moves:
                    c.execute("DELETE FROM files WHERE book_id=? AND path=?", (bid, p))
            clash = next((m for m in moves if os.path.exists(m[0]) or not os.path.exists(m[1])), None)
            if clash:
                return f"Can't put {clash[0]} back: it is already there, or its copy is gone from the trash."
            for src, dst in moves:
                os.makedirs(os.path.dirname(src), exist_ok=True)
                shutil.move(dst, src)
                c.execute("UPDATE files SET path=? WHERE path=?", (src, dst))
                c.execute("UPDATE books SET cover_src=? WHERE cover_src=?", (src, dst))
            if meta.get("put") and moves and os.path.exists(moves[0][0]):
                c.execute("UPDATE files SET size=? WHERE book_id=? AND path=?", (os.path.getsize(moves[0][0]), meta["put"][0], moves[0][0]))
            if meta.get("put"):
                import manage
                manage.refresh_formats(c, meta["put"][0])
            tidy_up({os.path.dirname(d) for _, d in moves}, [r[0] for r in c.execute("SELECT path FROM libraries")])
            if meta.get("saved"):
                import files
                try:
                    files.put_back(self, c, batch_id)
                except ValueError as e:
                    return str(e)
            for k in meta.get("aliases", []):
                self.decisions._exec("DELETE FROM aliases WHERE variant_key=?", (k,), commit=True)
            for k, v in meta.get("old_aliases", {}).items():
                self.decisions.add_alias(k, v)
            self._aliases = None
            for ch in c.execute("SELECT * FROM changes WHERE batch_id=? ORDER BY id DESC", (batch_id,)).fetchall():
                old = json.loads(ch["before"])
                old["edits"] = old.pop("_edits")
                if any(k in EDITABLE or k == "cover_v" for k in old):
                    old["dirty"] = time.time()
                # already sent to Calibre? then the old value is an edit of its own, or the next import would undo the undo
                sy = c.execute("SELECT base FROM sync_items WHERE service='calibre' AND book_id=?", (ch["book_id"],)).fetchone()
                if sy:
                    base, ed = json.loads(sy[0]), json.loads(old["edits"] or "{}")
                    ed.update({k: 1 for k in old if k in EDITABLE and k in base and k not in ed})
                    old["edits"] = json.dumps(ed)
                self._write(c, ch["book_id"], old)
            for sid in meta.get("suggestions", []):
                c.execute("UPDATE suggestions SET status='pending' WHERE id=?", (sid,))
            for gid in meta.get("groups", []):
                c.execute("UPDATE dupe_groups SET status='open' WHERE id=?", (gid,))
            c.execute("UPDATE batches SET undone=1 WHERE id=?", (batch_id,))
        return ""

    def files(self, bid):
        """A book's files, including formats merged into it."""
        return self.all("""SELECT f.* FROM files f JOIN books b ON b.id=f.book_id
            WHERE b.id=? OR (b.merged_into=? AND b.status='merged') ORDER BY b.id<>?, f.pos""", (bid, bid, bid))
