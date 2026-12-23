"""Stackroom - sending corrected details to Audiobookshelf.

Uses the calls proven in Shelf Auditor and ABS Duplicate Finder. Audiobookshelf's
own files are never touched: details go through its API, only when you press Send,
and what was there before is kept so History can put it back.
"""
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

import dedupe
from library_db import author_key
from store import split_authors, fmt_index


class Trouble(ValueError):
    pass


class Server:
    def __init__(self, store):
        self.url = store.setting("abs_url").rstrip("/")
        self.token = store.setting("abs_token")
        if not self.url or not self.token:
            raise Trouble("Add your Audiobookshelf address and API token in Settings first.")

    def call(self, path, method="GET", body=None, timeout=60, **q):
        u = self.url + path + ("?" + urllib.parse.urlencode(q) if q else "")
        r = urllib.request.Request(u, method=method, data=None if body is None else json.dumps(body).encode(),
                                   headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(r, timeout=timeout) as x:
                t = x.read()
        except urllib.error.HTTPError as e:
            raise Trouble({401: "Audiobookshelf refused the API token. Paste a fresh one in Settings.",
                           403: "Audiobookshelf refused that. The token must belong to an admin user.",
                           404: "Audiobookshelf couldn't find that. If it runs under a sub-path, include it in the address."
                           }.get(e.code, f"Audiobookshelf answered with error {e.code}."))
        except (OSError, ValueError) as e:
            raise Trouble(f"Can't reach Audiobookshelf at {self.url} ({getattr(e, 'reason', e)}).")
        try:
            return json.loads(t) if t.strip().startswith((b"{", b"[")) else {}
        except ValueError:
            return {}

    def libraries(self):
        d = self.call("/api/libraries", timeout=15)
        if "libraries" not in d:
            raise Trouble("That address answered, but it isn't Audiobookshelf.")
        return [x for x in d["libraries"] if x.get("mediaType", "book") == "book"]

    def items(self, lib):
        out, page = [], 0
        while True:
            d = self.call(f"/api/libraries/{lib}/items", limit=500, page=page, minified=1)
            got = d.get("results") or []
            out += got
            if not got or len(out) >= (d.get("total") or 0):
                return out
            page += 1


def squash(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def tails(path):
    p = [x for x in re.split(r"[\\/]", path or "") if x]
    return ["/".join(p[-n:]).lower() for n in (3, 2) if len(p) >= n]


def series_text(b):
    return b["series"] + (f" #{b['series_index']}" if b["series_index"] else "") if b["series"] else ""


def differences(b, md):
    """{field: [theirs, yours]}. Title, author and series are corrected; the rest only fills blanks."""
    out = {}
    if b["title"] and squash(b["title"]) != squash(md.get("title")):
        out["title"] = [md.get("title") or "", b["title"]]
    mine = split_authors(b["author"])
    theirs = [a.strip() for a in (md.get("authorName") or "").split(",") if a.strip()]
    if mine and mine != theirs:
        out["author"] = [", ".join(theirs), ", ".join(mine)]
    s = series_text(b)
    have = [x.strip() for x in re.split(r",\s+(?=[^,]*(?:#|$))", md.get("seriesName") or "") if x.strip()]
    if s and squash(s) not in {squash(re.sub(r"#\s*0+(?=\d)", "#", x)) for x in have}:
        out["series"] = [", ".join(have), s]
    for k, t in (("subtitle", "subtitle"), ("narrator", "narratorName"), ("year", "publishedYear"), ("publisher", "publisher"),
                 ("asin", "asin"), ("isbn", "isbn"), ("language", "language"), ("description", "description")):
        if b[k] and not md.get(t):
            out[k] = ["", b[k]]
    if b["tags"] and not md.get("genres"):
        out["tags"] = ["", b["tags"]]
    return out


def compare(store, job):
    sv = Server(store)
    job.say("Asking Audiobookshelf for its books")
    items = [it for lib in sv.libraries() for it in sv.items(lib["id"]) if not it.get("isMissing")]
    by_tail, by_asin, by_name = {}, {}, {}
    for it in items:
        for t in tails(it.get("path") or it.get("relPath")):
            by_tail.setdefault(t, []).append(it)
        md = (it.get("media") or {}).get("metadata") or {}
        if md.get("asin"):
            by_asin.setdefault(md["asin"].upper(), []).append(it)
        by_name.setdefault((dedupe.norm_title(md.get("title")), author_key((md.get("authorName") or "").split(",")[0])), []).append(it)
    books = store.all("SELECT * FROM books WHERE status='ok' AND kind='audio'")
    first = dict(store.all("SELECT book_id, path FROM files WHERE pos=0"))
    job.start(len(books), "Comparing")
    rows, used = [], set()
    for b in books:
        p = first.get(b["id"], "")
        cands = []
        for t in tails(p) + tails(os.path.dirname(p)):       # one file in an author folder, or a book folder
            c = by_tail.get(t, [])
            if len(c) == 1:
                cands = c
                break
        cands = cands or by_asin.get((b["asin"] or "-").upper(), []) or \
            by_name.get((dedupe.norm_title(b["title"]), author_key((split_authors(b["author"]) or [""])[0])), [])
        if len(cands) > 1 and b["duration"]:
            near = [c for c in cands if abs(((c.get("media") or {}).get("duration") or 0) - b["duration"]) < max(30, b["duration"] * 0.01)]
            cands = near or cands
        if len(cands) == 1 and cands[0]["id"] not in used:
            it = cands[0]
            used.add(it["id"])
            d = differences(b, (it.get("media") or {}).get("metadata") or {})
            rows.append((b["id"], it["id"], json.dumps(d), int(bool(d)), time.time()))
        job.step()
    with store.tx() as c:
        c.execute("DELETE FROM abs_links")
        c.executemany("INSERT OR REPLACE INTO abs_links VALUES(?,?,?,?,?)", rows)
    n = sum(r[3] for r in rows)
    return f"{len(rows):,} of {len(books):,} audiobooks found in Audiobookshelf, {n:,} with better details here"


def ids_for(names, known):
    """Audiobookshelf wants the id of people and series it knows, and 'new-N' for the others."""
    k = {(x.get("name") or "").lower(): x.get("id") for x in known or []}
    return [{"id": k.get(n.lower()) or f"new-{i}", "name": n} for i, n in enumerate(names)]


def send(store, book_ids, job):
    sv = Server(store)
    job.start(len(book_ids), "Sending to Audiobookshelf")
    before, ok, bad = [], 0, 0
    with store.tx() as c:
        batch = store.new_batch(c, f"Sent {len(book_ids):,} book{'s' if len(book_ids) != 1 else ''} to Audiobookshelf")

    def keep():
        with store.tx() as c:
            c.execute("UPDATE batches SET meta=? WHERE id=?", (json.dumps({"abs": before}), batch))
    try:
        for bid in book_ids:
            job.check()
            l = store.one("SELECT * FROM abs_links WHERE book_id=? AND differs=1", (bid,))
            b = store.one("SELECT * FROM books WHERE id=?", (bid,))
            if not l or not b:
                job.step()
                continue
            job.say(f"Sending {b['title']}")
            try:
                it = sv.call(f"/api/items/{l['item_id']}", expanded=1)
                old = (it.get("media") or {}).get("metadata") or {}
                want = json.loads(l["diff"])
                new = {}
                for k, field in (("title", "title"), ("subtitle", "subtitle"), ("year", "publishedYear"), ("publisher", "publisher"),
                                 ("asin", "asin"), ("isbn", "isbn"), ("language", "language"), ("description", "description")):
                    if k in want:
                        new[field] = b[k]
                if "author" in want:
                    new["authors"] = ids_for(split_authors(b["author"]), old.get("authors"))
                if "narrator" in want:
                    new["narrators"] = [n.strip() for n in b["narrator"].split(",") if n.strip()]
                if "tags" in want:
                    new["genres"] = [t.strip() for t in b["tags"].split(",") if t.strip()]
                if "series" in want:
                    have = old.get("series") or []
                    s = {**ids_for([b["series"]], have)[0], "sequence": fmt_index(b["series_index"]) or None}
                    others = [x for x in have if squash(x.get("name")) != squash(b["series"])]
                    new["series"] = [s] + (others if len(have) > 1 else [])     # a single wrong series is replaced
                back = {k: old.get(k) for k in new}
                before.append([l["item_id"], bid, back])
                sv.call(f"/api/items/{l['item_id']}/media", "PATCH", {"metadata": new})
                with store.tx() as c:
                    c.execute("UPDATE abs_links SET differs=0, diff='{}' WHERE book_id=?", (bid,))
                ok += 1
            except Trouble as e:
                bad += 1
                job.log(f"{b['title']}: {e}")
                if before and before[-1][1] == bid:
                    before.pop()
                if bad >= 3 and ok == 0:
                    raise
            job.step()
            if ok % 20 == 0:
                keep()
    finally:
        keep()
        if not before:
            with store.tx() as c:
                c.execute("DELETE FROM batches WHERE id=?", (batch,))
    return f"{ok:,} updated in Audiobookshelf" + (f", {bad:,} failed (see details)" if bad else "")


def put_back(store, rows):
    sv = Server(store)
    for item, _, old in reversed(rows):
        md = dict(old)
        for k in ("authors", "series"):
            if k in md:
                md[k] = [{kk: x.get(kk) for kk in ("id", "name", "sequence") if kk in x} for x in md[k] or []]
        sv.call(f"/api/items/{item}/media", "PATCH", {"metadata": md})
