"""Stackroom - keeping Calibre and Audiobookshelf in step, in both directions.

Every change goes through the other program's own server, never into its files, so
Calibre renames its folders and Audiobookshelf writes its metadata as they always do.

For each book Stackroom remembers the last pair of values both sides were happy with
(`base`: field -> [theirs, ours]). That shows who changed what since then:
only we did -> send it, only they did -> bring it in, both did -> you choose.
"""
import base64
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

import dedupe
import scan as S
from library_db import author_key
from store import LANG, fmt_index, language, split_authors

NAME = {"calibre": "Calibre", "abs": "Audiobookshelf"}
CORE = ("title", "author", "series", "series_index")
FIELDS = {"calibre": ("title", "author", "series", "series_index", "year", "publisher", "language", "isbn", "asin",
                      "tags", "description"),
          "abs": ("title", "subtitle", "author", "series", "series_index", "year", "publisher", "language", "isbn",
                  "asin", "narrator", "tags", "description")}


class Trouble(ValueError):
    pass


def ready(store, svc):
    return bool(store.setting("calibre_url") if svc == "calibre" else store.setting("abs_url") and store.setting("abs_token"))


def mode(store, svc):
    return store.setting(f"{svc}_mode", "ask")


# ---------------------------------------------------------------------------
# Deciding
# ---------------------------------------------------------------------------
def squash(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def norm(k, v):
    s = " ".join(str(v if v is not None else "").split())
    if k == "series_index":
        return fmt_index(s)
    if k == "language":
        return language(s)
    if k == "year":
        return s[:4]
    if k == "tags":
        return sorted({t.strip().lower() for t in s.split(",") if t.strip()})
    if k == "description":
        return squash(S.strip_html(s))
    if k in ("isbn", "asin"):
        return re.sub(r"[^0-9A-Za-z]", "", s).upper()
    return s


def eq(k, a, b):
    return norm(k, a) == norm(k, b)


def work(svc, b, edits, base, theirs, raw_author=""):
    """Compare one book. Returns (diff, base, settled): diff is field -> [theirs, ours, push|pull|conflict|unsure]."""
    diff, base, settled = {}, dict(base), []
    for k in FIELDS[svc]:
        if svc == "calibre" and k not in edits:      # not edited here: the import simply follows Calibre
            continue
        t, m, was = theirs.get(k, ""), b[k] or "", base.get(k)
        if eq(k, t, m):
            base[k] = [t, m]
            settled.append(k)
        elif was is None:
            if svc == "calibre" or k in edits:
                how, base[k] = "push", [t, None]     # their value now, not yet answered
            elif not norm(k, t):
                how = "push"
            elif not norm(k, m):
                how = "pull"
            elif k not in CORE or (k != "author" and squash(t) == squash(m)):
                base[k] = [t, m]                     # both have something reasonable: leave them alone
                continue
            else:
                how = "push" if b["match"] in ("verified", "yours") else "unsure"
            diff[k] = [t, m, how]
        else:
            tc, mc = not eq(k, t, was[0]), was[1] is None or not eq(k, m, was[1])
            if tc or mc:
                diff[k] = [t, m, "conflict" if tc and mc else "push" if mc else "pull"]
    if svc == "calibre" and "author" not in edits and raw_author and raw_author != b["author"]:
        was = base.get("author")                     # "J.K. Rowling" there, tidied to "J. K. Rowling" here
        if not was or was[0] != raw_author or was[1] != b["author"]:
            diff["author"] = [raw_author, b["author"], "unsure"]
    v = b["cover_v"] or 0
    if v > 0 and (base.get("cover") or [0, 0])[1] != v:
        diff["cover"] = ["", "New cover", "push"]
    return diff, base, settled


def state(diff):
    hows = {d[2] for d in diff.values()}
    return next((h for h in ("conflict", "push", "pull", "unsure") if h in hows), "")


def put_row(c, svc, bid, item, base, diff):
    c.execute("INSERT OR REPLACE INTO sync_items VALUES(?,?,?,?,?,?,?)",
              (svc, bid, str(item), json.dumps(base), json.dumps(diff), state(diff), time.time()))


def get_row(store, svc, bid):
    r = store.one("SELECT * FROM sync_items WHERE service=? AND book_id=?", (svc, bid))
    return (json.loads(r["base"]), json.loads(r["diff"]), r["item_id"]) if r else ({}, {}, "")


def calibre_merge(store, lib):
    """Called for every book the import reads. None when two-way sync isn't set up."""
    if not ready(store, "calibre"):
        return None
    rows = {r[0]: r[1] for r in store.all("""SELECT s.book_id, s.base FROM sync_items s JOIN books b ON b.id=s.book_id
        WHERE s.service='calibre' AND b.lib_id=?""", (lib["id"],))}

    def merge(c, row, edits, fields):
        raw = fields.pop("_raw", "")
        old = rows.get(row["id"])
        ours = {**dict(row), **{k: v for k, v in fields.items() if k not in edits}}
        diff, base, settled = work("calibre", ours, edits, json.loads(old) if old else {}, fields, raw)
        pulls = [k for k, d in diff.items() if d[2] == "pull"]
        for k in pulls:
            base[k] = [fields[k], fields[k]]
            del diff[k]
        for k in FIELDS["calibre"]:
            if k in base and k not in edits and k != "author":
                base[k] = [fields[k], fields[k]]
        if diff or base or old:
            put_row(c, "calibre", row["id"], row["src_key"][8:], base, diff)
        return {k: v for k, v in edits.items() if k not in settled and k not in pulls}
    return merge


# ---------------------------------------------------------------------------
# Talking to the servers
# ---------------------------------------------------------------------------
class Web:
    def __init__(self, svc, url):
        self.svc, self.url, self.open = svc, url.rstrip("/"), urllib.request.build_opener()
        self.head = {}

    def call(self, path, method="GET", body=None, timeout=60, raw=None, ctype="application/json", **q):
        u = self.url + path + ("?" + urllib.parse.urlencode(q) if q else "")
        data = raw if raw is not None else None if body is None else json.dumps(body).encode()
        r = urllib.request.Request(u, method=method, data=data, headers={**self.head, "Content-Type": ctype})
        try:
            with self.open.open(r, timeout=timeout) as x:
                t = x.read()
        except urllib.error.HTTPError as e:
            raise Trouble(self.explain(e))
        except (OSError, ValueError) as e:
            raise Trouble(f"Can't reach {NAME[self.svc]} at {self.url} ({getattr(e, 'reason', e)}).")
        try:
            return json.loads(t) if t.strip()[:1] in (b"{", b"[") else {}
        except ValueError:
            return {}


class Abs(Web):
    """Audiobookshelf."""
    def __init__(self, store):
        super().__init__("abs", store.setting("abs_url"))
        if not ready(store, "abs"):
            raise Trouble("Add your Audiobookshelf address and API key in Settings first.")
        self.head = {"Authorization": f"Bearer {store.setting('abs_token')}"}

    def explain(self, e):
        return {401: "Audiobookshelf refused the API key. Paste a fresh one in Settings.",
                403: "Audiobookshelf refused that. The API key must belong to an admin user.",
                404: "Audiobookshelf couldn't find that. If it runs under a sub-path, include it in the address."
                }.get(e.code, f"Audiobookshelf answered with error {e.code}.")

    def libraries(self):
        d = self.call("/api/libraries", timeout=15)
        if "libraries" not in d:
            raise Trouble("That address answered, but it isn't Audiobookshelf.")
        return [x for x in d["libraries"] if x.get("mediaType", "book") == "book"]

    def test(self, store):
        libs = self.libraries()
        return f"Connected. {len(libs)} book {'library' if len(libs) == 1 else 'libraries'}: " + ", ".join(x.get("name", "") for x in libs)

    def items(self, lib):
        out, page = [], 0
        while True:
            d = self.call(f"/api/libraries/{lib}/items", limit=500, page=page, minified=1)
            got = d.get("results") or []
            out += got
            if not got or len(out) >= (d.get("total") or 0):
                return out
            page += 1

    @staticmethod
    def read(md, b):
        """Their details in our words. Works on the short and the long form of an item."""
        se = [(x.get("name") or "", x.get("sequence") or "") for x in md["series"]] if isinstance(md.get("series"), list) else \
            [(m.group(1).strip(), m.group(2) or "") for m in (re.match(r"(.*?)(?:\s+#(\S+))?$", x.strip()) for x in
             re.split(r",\s+(?=[^,]*(?:#|$))", md.get("seriesName") or "") if x.strip())]
        one = next((s for s in se if squash(s[0]) == squash(b["series"])), se[0] if se else ("", ""))
        au = [x.get("name") or "" for x in md["authors"]] if isinstance(md.get("authors"), list) else \
            [a.strip() for a in (md.get("authorName") or "").split(",")]
        na = md["narrators"] if isinstance(md.get("narrators"), list) else [md.get("narratorName") or ""]
        g = lambda k: str(md.get(k) or "")
        return {"title": g("title"), "subtitle": g("subtitle"), "author": " & ".join(a for a in au if a), "series": one[0],
                "series_index": fmt_index(one[1]) if one[0] else "", "year": g("publishedYear")[:4], "publisher": g("publisher"),
                "language": language(g("language")), "isbn": g("isbn"), "asin": g("asin"), "narrator": ", ".join(n for n in na if n),
                "tags": ", ".join(md.get("genres") or []), "description": S.strip_html(g("description"))}

    def fetch(self, store, b, item):
        it = self.call(f"/api/items/{item}", expanded=1)
        self.old = (it.get("media") or {}).get("metadata") or {}
        return self.read(self.old, b), ""

    def push(self, store, b, item, f):
        md, key = {}, {"year": "publishedYear"}
        for k in ("title", "subtitle", "year", "publisher", "language", "isbn", "asin", "description"):
            if k in f:
                md[key.get(k, k)] = f[k] or None
        if "author" in f:
            md["authors"] = [{"name": n} for n in split_authors(f["author"])]
        if "narrator" in f:
            md["narrators"] = [n.strip() for n in f["narrator"].split(",") if n.strip()]
        if "tags" in f:
            md["genres"] = [t.strip() for t in f["tags"].split(",") if t.strip()]
        if "series" in f or "series_index" in f:
            have = self.old.get("series") or []
            name, idx = f.get("series", b["series"]), f.get("series_index", b["series_index"])
            gone = {squash(name), squash(self.read(self.old, b)["series"])}   # the one we replace; any others stay
            md["series"] = ([{"name": name, "sequence": fmt_index(idx) or None}] if name else []) + \
                [{"name": x.get("name"), "sequence": x.get("sequence")} for x in have if squash(x.get("name")) not in gone]
        it = self.call(f"/api/items/{item}/media", "PATCH", {"metadata": md}) if md else {}
        if f.get("cover"):
            edge = "stackroom" + os.urandom(8).hex()
            self.call(f"/api/items/{item}/cover", "POST", ctype=f"multipart/form-data; boundary={edge}", raw=(
                f'--{edge}\r\nContent-Disposition: form-data; name="cover"; filename="cover.jpg"\r\nContent-Type: image/jpeg\r\n\r\n'
            ).encode() + f["cover"] + f"\r\n--{edge}--\r\n".encode())
        md = ((it.get("libraryItem") or {}).get("media") or {}).get("metadata")
        return self.read(md, b) if md else self.fetch(store, b, item)[0]


CODE = {}
for _k, _v in LANG.items():
    if len(_k) == 3 and _k not in ("fre", "ger", "dut", "chi", "und"):
        CODE[_v] = _k


class Calibre(Web):
    """Calibre's Content server (Preferences > Sharing over the net)."""
    def __init__(self, store):
        if not ready(store, "calibre"):
            raise Trouble("Add your Calibre Content server's address in Settings first.")
        super().__init__("calibre", store.setting("calibre_url"))
        u, p = store.setting("calibre_user"), store.setting("calibre_pass")
        if u:
            m = urllib.request.HTTPPasswordMgrWithDefaultRealm()
            m.add_password(None, self.url, u, p)
            self.open = urllib.request.build_opener(urllib.request.HTTPDigestAuthHandler(m), urllib.request.HTTPBasicAuthHandler(m))
        self.libs = {}

    def explain(self, e):
        return {401: "Calibre refused the user name or password. Check them in Settings.",
                403: "Calibre won't let Stackroom make changes. In Calibre's sharing settings, turn on \u201cRequire username and "
                     "password\u201d and add a user who may make changes, then enter that user in Settings here.",
                404: "Calibre couldn't find that book or library. Rescan the Calibre library, then try again."
                }.get(e.code, f"Calibre answered with error {e.code}.")

    def library(self, store, lib_id):
        """The server's name for this library, proven by comparing a few books: never write to the wrong one."""
        if lib_id not in self.libs:
            info = self.call("/ajax/library-info", timeout=15)
            if "library_map" not in info:
                raise Trouble("That address answered, but it isn't a Calibre Content server.")
            ours = [(r["src_key"][8:], r["title"], r["edits"]) for r in store.all(
                "SELECT src_key,title,edits FROM books WHERE lib_id=? AND status='ok' ORDER BY instr(edits,'\"title\"'), id DESC LIMIT 12", (lib_id,))]
            best = None
            for name in info["library_map"]:
                got = self.call(f"/ajax/books/{urllib.parse.quote(name, safe='')}", ids=",".join(o[0] for o in ours))
                hit = sum(bool(got.get(i)) and squash(got[i].get("title")) == squash(t) for i, t, _ in ours)
                if ours and hit >= max(1, len(ours) * 0.7):
                    best = name
                    break
            if best is None:
                raise Trouble("That Calibre server is showing a different library from the one in Stackroom, so nothing was sent.")
            self.libs[lib_id] = best
        return self.libs[lib_id]

    def test(self, store):
        libs = store.all("SELECT id,name FROM libraries WHERE kind='calibre'")
        if not libs:
            raise Trouble("Connected settings need a Calibre library in Stackroom first. Add one under Libraries.")
        found, last = [], None
        for l in libs:
            try:
                name = self.library(store, l["id"])
            except Trouble as e:
                last = e
                continue
            b = store.one("SELECT src_key FROM books WHERE lib_id=? AND status='ok' LIMIT 1", (l["id"],))
            # an empty change writes nothing, but Calibre still checks whether we may
            self.call(f"/cdb/set-fields/{b['src_key'][8:]}/{urllib.parse.quote(name, safe='')}", "POST", {"changes": {}})
            found.append(l["name"])
        if not found:
            raise last
        return "Connected, and Stackroom may make changes to: " + ", ".join(found)

    @staticmethod
    def read(j):
        se = j.get("series") or ""
        ids = {k.lower(): v for k, v in (j.get("identifiers") or {}).items()}
        year = str(j.get("pubdate") or "")[:4]           # the text "None" when there is no date
        year = year if re.fullmatch(r"[1-9]\d{3}", year) else ""
        return {"title": j.get("title") or "", "author": " & ".join(j.get("authors") or []), "series": se,
                "series_index": fmt_index(j.get("series_index")) if se else "", "year": year,
                "publisher": j.get("publisher") or "", "language": language(", ".join(j.get("languages") or [])),
                "isbn": ids.get("isbn", ""), "asin": ids.get("mobi-asin") or ids.get("amazon") or ids.get("asin") or "",
                "tags": ", ".join(j.get("tags") or []), "description": S.strip_html(j.get("comments") or "")}

    def fetch(self, store, b, item):
        lib = urllib.parse.quote(self.library(store, b["lib_id"]), safe="")
        self.old = self.call(f"/ajax/book/{item}/{lib}")
        if not self.old.get("title"):
            raise Trouble("Calibre no longer has this book.")
        t = self.read(self.old)
        return t, t["author"]

    def push(self, store, b, item, f):
        from xml.sax.saxutils import escape
        ch = {}
        for k in ("title", "publisher"):
            if k in f:
                ch[k] = f[k] or None
        if "author" in f:
            ch["authors"] = split_authors(f["author"]) or ["Unknown"]
        if "series" in f:
            ch["series"] = f["series"] or None
        if ("series" in f or "series_index" in f) and f.get("series", b["series"]):
            try:
                ch["series_index"] = float(f.get("series_index", b["series_index"]) or 1)
            except ValueError:
                pass                                     # "5-8" has no place in Calibre's number box
        if f.get("year"):
            ch["pubdate"] = f"{f['year']}-01-02T12:00:00+00:00"
        if "language" in f:
            ch["languages"] = [CODE.get(x, x) for x in re.split(r",\s*", f["language"]) if x]
        if "tags" in f:
            ch["tags"] = [t.strip() for t in f["tags"].split(",") if t.strip()]
        if "description" in f:
            ch["comments"] = "".join(f"<p>{escape(p.strip())}</p>" for p in re.split(r"\n\s*\n", f["description"]) if p.strip())
        if "isbn" in f or "asin" in f:
            ids = dict(self.old.get("identifiers") or {})
            if "isbn" in f:
                ids["isbn"] = f["isbn"]
            if "asin" in f:
                ids[next((k for k in ("mobi-asin", "amazon", "asin") if k in ids), "mobi-asin")] = f["asin"]
            ch["identifiers"] = {k: v for k, v in ids.items() if v}
        if f.get("cover"):
            ch["cover"] = "data:image/jpeg;base64," + base64.b64encode(f["cover"]).decode()
        lib = urllib.parse.quote(self.library(store, b["lib_id"]), safe="")
        if ch:
            self.call(f"/cdb/set-fields/{item}/{lib}", "POST", {"changes": ch, "loaded_book_ids": [int(item)]}, timeout=180)
        return self.fetch(store, b, item)[0]


def server(store, svc):
    return Calibre(store) if svc == "calibre" else Abs(store)


# ---------------------------------------------------------------------------
# Finding our audiobooks in Audiobookshelf
# ---------------------------------------------------------------------------
def tails(path):
    p = [x for x in re.split(r"[\\/]", path or "") if x]
    return ["/".join(p[-n:]).lower() for n in (3, 2) if len(p) >= n]


def compare_abs(store, job):
    sv = Abs(store)
    job.say("Asking Audiobookshelf for its books")
    items = [it for lib in sv.libraries() for it in sv.items(lib["id"]) if not it.get("isMissing")]
    by_id, by_tail, by_asin, by_name = {it["id"]: it for it in items}, {}, {}, {}
    for it in items:
        for t in tails(it.get("path") or it.get("relPath")):
            by_tail.setdefault(t, []).append(it)
        md = (it.get("media") or {}).get("metadata") or {}
        if md.get("asin"):
            by_asin.setdefault(md["asin"].upper(), []).append(it)
        by_name.setdefault((dedupe.norm_title(md.get("title")), author_key((md.get("authorName") or "").split(",")[0])), []).append(it)
    books = store.all("""SELECT b.*, l.kind lk FROM books b JOIN libraries l ON l.id=b.lib_id WHERE b.status='ok' AND b.listen=1
                         ORDER BY l.kind='calibre', b.id""")
    first = dict(store.all("SELECT book_id, path FROM files WHERE pos=0"))
    was = {r["book_id"]: r for r in store.all("SELECT * FROM sync_items WHERE service='abs'")}
    job.start(len(books), "Comparing")
    rows, used = [], set()
    for b in books:
        old, p, cands = was.get(b["id"]), first.get(b["id"], ""), []
        if old and old["item_id"] in by_id:
            cands = [by_id[old["item_id"]]]
        for t in [] if cands else tails(p) + tails(os.path.dirname(p)):       # one file in an author folder, or a book folder
            c = by_tail.get(t, [])
            if len(c) == 1:
                cands = c
                break
        if not cands and b["lk"] != "calibre":
            cands = by_asin.get((b["asin"] or "-").upper(), []) or \
                by_name.get((dedupe.norm_title(b["title"]), author_key((split_authors(b["author"]) or [""])[0])), [])
        if len(cands) > 1 and b["duration"]:
            near = [c for c in cands if abs(((c.get("media") or {}).get("duration") or 0) - b["duration"]) < max(30, b["duration"] * 0.01)]
            cands = near or cands
        if len(cands) == 1 and cands[0]["id"] not in used:
            it = cands[0]
            used.add(it["id"])
            theirs = Abs.read((it.get("media") or {}).get("metadata") or {}, b)
            base = json.loads(old["base"]) if old and old["item_id"] == it["id"] else {}
            diff, base, _ = work("abs", b, json.loads(b["edits"] or "{}"), base, theirs)
            rows.append((b["id"], it["id"], base, diff))
        job.step()
    with store.tx() as c:
        c.execute("DELETE FROM sync_items WHERE service='abs'")
        for r in rows:
            put_row(c, "abs", *r)
    store.set_setting("abs_run", time.time())
    return f"{len(rows):,} of {len(books):,} audiobooks found in Audiobookshelf"


# ---------------------------------------------------------------------------
# Sending, bringing in, leaving
# ---------------------------------------------------------------------------
def ids_in(store, svc, how):
    return [r[0] for r in store.all("""SELECT s.book_id FROM sync_items s JOIN books b ON b.id=s.book_id
        WHERE s.service=? AND s.state=? AND b.status='ok' ORDER BY s.book_id""", (svc, how))]


def cover_bytes(store, b):
    import features as F
    p = F.custom_cover(store, b["id"], b["cover_v"])
    if os.path.isfile(p):
        with open(p, "rb") as fh:
            return fh.read()


def unlock(c, bid, fields):
    ed = json.loads(c.execute("SELECT edits FROM books WHERE id=?", (bid,)).fetchone()[0] or "{}")
    c.execute("UPDATE books SET edits=? WHERE id=?", (json.dumps({k: v for k, v in ed.items() if k not in fields}), bid))


def send(store, svc, book_ids, job, hows=("push",)):
    """Send our values. Each book is read again first, so a change made there a minute ago is never written over."""
    sv, label = server(store, svc), NAME[svc]
    job.start(len(book_ids), f"Sending to {label}")
    rows, ok, bad, held, libs = [], 0, 0, 0, {}
    with store.tx() as c:
        batch = store.new_batch(c, f"Sent changes to {label}")

    def keep():
        with store.tx() as c:
            c.execute("UPDATE batches SET meta=?, label=? WHERE id=?", (json.dumps({"sync": svc, "rows": rows}),
                      f"Sent {len(rows):,} book{'s' if len(rows) != 1 else ''} to {label}", batch))
    try:
        for n, bid in enumerate(book_ids):
            job.check()
            b = store.one("SELECT * FROM books WHERE id=? AND status='ok'", (bid,))
            base, _, item = get_row(store, svc, bid)
            if svc == "calibre" and b and b["src_key"].startswith("calibre:"):
                item = b["src_key"][8:]
            if not b or not item:
                job.step()
                continue
            job.say(f"Sending {b['title']}")
            try:
                edits = json.loads(b["edits"] or "{}")
                theirs, raw = sv.fetch(store, b, item)
                diff, base, settled = work(svc, b, edits, base, theirs, raw)
                f = {k: (b[k] or "") for k, d in diff.items() if d[2] in hows and k != "cover"}
                if diff.get("cover") and "push" in hows:
                    f["cover"] = cover_bytes(store, b)
                    if not f["cover"]:
                        del f["cover"], diff["cover"]
                if f:
                    now = sv.push(store, b, item, f)
                    rows.append([item, bid, {k: theirs[k] for k in f if k != "cover"}])
                    for k in f:
                        base[k] = [0, b["cover_v"]] if k == "cover" else [now[k], b[k] or ""]
                        diff.pop(k, None)
                    ok += 1
                    libs.setdefault(b["lib_id"], []).append(int(item) if svc == "calibre" else 0)
                held += any(d[2] == "conflict" for d in diff.values())
                with store.tx() as c:
                    if svc == "calibre":                 # both agree again, so later changes in Calibre may flow in
                        unlock(c, bid, [*settled, *f])
                    put_row(c, svc, bid, item, base, diff)
            except Trouble as e:
                bad += 1
                job.log(f"{b['title']}: {e}")
                if bad >= 3 and ok == 0:
                    raise
            job.step()
            if n % 20 == 19:
                keep()
    finally:
        keep()
        if not rows:
            with store.tx() as c:
                c.execute("DELETE FROM batches WHERE id=?", (batch,))
    if svc == "calibre":                                 # Calibre may have renamed folders: pick up the new places
        for lib_id, items in libs.items():
            lib = store.one("SELECT * FROM libraries WHERE id=?", (lib_id,))
            S.scan_calibre(store, dict(lib), job, store.val("SELECT MAX(seen) FROM books WHERE lib_id=?", (lib_id,)), only=set(items))
    return f"{ok:,} updated in {label}" + (f", {held:,} changed in both places and waiting for you" if held else "") + \
        (f", {bad:,} failed (see details)" if bad else "")


def take(store, svc, book_ids, job, hows=("pull", "conflict", "unsure")):
    """Use their values here."""
    job.start(len(book_ids), f"Bringing in from {NAME[svc]}")
    n = 0
    with store.tx() as c:
        batch = store.new_batch(c, f"Details brought in from {NAME[svc]}")
        for bid in book_ids:
            base, diff, item = get_row(store, svc, bid)
            f = {k: d[0] for k, d in diff.items() if d[2] in hows and k != "cover"}
            if f:
                n += bool(store.edit(c, batch, bid, f, NAME[svc]))
                b = c.execute("SELECT * FROM books WHERE id=?", (bid,)).fetchone()
                for k in f:
                    base[k] = [f[k], b[k] or ""]
                    diff.pop(k)
                if svc == "calibre":
                    unlock(c, bid, list(f))
                put_row(c, svc, bid, item, base, diff)
            job.step()
        if not n:
            c.execute("DELETE FROM batches WHERE id=?", (batch,))
    return f"{n:,} book{'s' if n != 1 else ''} updated here"


def leave(store, svc, book_ids):
    """Both keep what they have; asked again only when one of them changes."""
    with store.tx() as c:
        for bid in book_ids:
            base, diff, item = get_row(store, svc, bid)
            v = c.execute("SELECT cover_v FROM books WHERE id=?", (bid,)).fetchone()[0]
            for k, d in diff.items():
                base[k] = [0, v] if k == "cover" else [d[0], d[1]]
            put_row(c, svc, bid, item, base, {})


def put_back(store, c, meta):
    """Undo of a send: their old values go back, and automatic sending pauses so it isn't sent straight out again."""
    svc = meta.get("sync") or "abs"
    sv = server(store, svc)
    for item, bid, old in reversed(meta.get("rows") or []):
        b = c.execute("SELECT * FROM books WHERE id=?", (bid,)).fetchone()
        if not b or not old:
            continue
        sv.fetch(store, b, item)
        if svc == "abs" and "series" in old and not old["series"]:
            old = {**old, "series_index": ""}
        sv.push(store, b, item, old)
        r = c.execute("SELECT base FROM sync_items WHERE service=? AND book_id=?", (svc, bid)).fetchone()
        base = json.loads(r[0]) if r else {}
        base.update({k: [v, None] for k, v in old.items()})
        put_row(c, svc, bid, item, base, {k: [v, b[k] or "", "push"] for k, v in old.items()})
        if svc == "calibre":
            ed = json.loads(b["edits"] or "{}")
            c.execute("UPDATE books SET edits=? WHERE id=?", (json.dumps({**ed, **{k: 1 for k in old}}), bid))
    c.execute("INSERT OR REPLACE INTO settings VALUES(?, 'ask')", (f"{svc}_mode",))


def run(store, svc, job, rescan):
    """One full round: see what changed on each side, then act on it if you chose automatic."""
    if svc == "abs":
        msg = compare_abs(store, job)
    else:
        server(store, svc).test(store)
        for lib in store.all("SELECT * FROM libraries WHERE kind='calibre'"):
            rescan(dict(lib), not float(store.setting("calibre_run") or 0))     # the first round looks at every book
        store.set_setting("calibre_run", time.time())
        msg = "Read Calibre's changes"
    if mode(store, svc) == "auto":
        if ids := ids_in(store, svc, "pull"):
            msg += "; " + take(store, svc, ids, job, ("pull",))
        if ids := ids_in(store, svc, "push"):
            msg += "; " + send(store, svc, ids, job)
    else:
        n = len(ids_in(store, svc, "push")) + len(ids_in(store, svc, "pull"))
        msg += f"; {n:,} change{'s' if n != 1 else ''} waiting for you"
    if n := len(ids_in(store, svc, "conflict")) + len(ids_in(store, svc, "unsure")):
        msg += f"; {n:,} to decide"
    return msg
