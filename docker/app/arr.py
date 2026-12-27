"""Stackroom - finding and fetching new books with programs you already run.

  Listenarr, ReadMeABook   audiobooks
  Kapowarr, Mylar3         comics
  Komga                    told when comics change here, and asked once what you already read
Stackroom only passes the request on. What they do with it is set up in those programs.
"""
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

import dedupe
import lookup
from library_db import author_key
from store import split_authors

SERVICES = {"listenarr": ("Listenarr", "audio"), "readmeabook": ("ReadMeABook", "audio"),
            "kapowarr": ("Kapowarr", "comic"), "mylar": ("Mylar3", "comic"), "komga": ("Komga", "")}
TEXT = {"asked": "Asked", "looking": "Looking for it", "coming": "Downloading", "part": "Some issues are here",
        "here": "Arrived", "trouble": "Needs a look", "approve": "Waiting for approval", "stopped": "Cancelled"}


def ready(store, svc):
    return bool(store.setting(f"{svc}_url") and store.setting(f"{svc}_key"))


def ask_http(store, svc, path, data=None, params=None, timeout=60, url=None, key=None):
    url, key = (url or store.setting(f"{svc}_url")).rstrip("/"), key or store.setting(f"{svc}_key")
    name = SERVICES[svc][0]
    p, h = dict(params or {}), {"Accept": "application/json", "User-Agent": "Stackroom"}
    if svc == "listenarr":
        h["X-Api-Key"] = key
    elif svc == "komga":
        h["X-API-Key"] = key
    elif svc == "readmeabook":
        h["Authorization"] = "Bearer " + key
    elif svc == "kapowarr":
        p["api_key"] = key
    else:
        p["apikey"] = key
    if data is not None:
        h["Content-Type"] = "application/json"
        data = json.dumps(data).encode()
    req = urllib.request.Request(url + path + ("?" + urllib.parse.urlencode(p, doseq=True) if p else ""), data=data, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read(60_000_000)
    except urllib.error.HTTPError as e:
        try:
            j = json.loads(e.read(100_000) or b"{}")
        except ValueError:
            j = {}
        if e.code in (401, 403):
            raise ValueError(f"{name} refused the key. Copy it again from its settings.")
        e2 = ValueError(said(name, j, e.code))
        e2.code, e2.body = e.code, j
        raise e2
    except OSError as e:
        raise ValueError(f"{name} isn't answering at {url}. Check the address, and that it is running.") from e
    try:
        return json.loads(body) if body else {}
    except ValueError:
        raise ValueError(f"Something answered at {url}, but it isn't {name}.")


def said(name, j, code):
    if not isinstance(j, dict):
        j = {}
    m = j.get("message") or j.get("error") or ""
    if isinstance(m, dict):
        m = m.get("message", "")
    r = j.get("result")
    if name == "Kapowarr" and isinstance(r, dict) and r.get("key") == "comicvine_api_key":
        m = "it needs its own ComicVine key first (Settings, General)"
    elif name == "Kapowarr" and m == "VolumeAlreadyAdded":
        m = "it already has this series"
    if "quality profile" in str(m).lower():
        m = "it needs a quality profile first. Make one in Listenarr under Settings, Quality Profiles, and mark it as the default"
    return f"{name}: {m or f'error {code}'}"


def test(store, svc, url=None, key=None):
    kw = {"url": url, "key": key, "timeout": 20}
    if svc == "listenarr":
        i = ask_http(store, svc, "/api/v1/system/info", **kw)
        n = len(ask_http(store, svc, "/api/v1/library", **kw))
        if "version" not in i:
            raise ValueError("Something answered, but it isn't Listenarr.")
        prof = ask_http(store, svc, "/api/v1/qualityprofile", **kw)
        return f"Connected to Listenarr {i['version']}, {n:,} audiobooks." + ("" if prof else " It has no quality profile yet, so it can't take requests until you make one there.")
    if svc == "readmeabook":
        u = ask_http(store, svc, "/api/auth/me", **kw)
        u = u.get("user", u)
        ask_http(store, svc, "/api/requests", params={"take": 1}, **kw)
        return f"Connected to ReadMeABook as {u.get('username') or u.get('plexUsername') or 'you'}."
    if svc == "kapowarr":
        ask_http(store, svc, "/api/auth/check", data={}, **kw)
        n, r = ask_http(store, svc, "/api/volumes", **kw)["result"], ask_http(store, svc, "/api/rootfolder", **kw)["result"]
        return f"Connected to Kapowarr, {len(n):,} series." + ("" if r else " It has no root folder yet, so it can't take requests until you add one there.")
    if svc == "mylar":
        d = ask_http(store, svc, "/api", params={"cmd": "getIndex"}, **kw)
        if not isinstance(d, dict) or not d.get("success"):
            raise ValueError("Mylar3 refused the key. Turn the API on in its settings (Web Interface) and copy the key again.")
        return f"Connected to Mylar3, {len(d['data']):,} series."
    libs = ask_http(store, "komga", "/api/v1/libraries", **kw)
    if not isinstance(libs, list):
        raise ValueError("Something answered, but it isn't Komga.")
    return f"Connected to Komga, {len(libs)} librar{'y' if len(libs) == 1 else 'ies'}: {', '.join(l['name'] for l in libs[:5])}."


# ---------------------------------------------------------------------------
# Finding
# ---------------------------------------------------------------------------
def own(store, r, kind):
    """Do we have it? By ASIN, or by title and author."""
    if r.get("asin"):
        b = store.one("SELECT id FROM books WHERE status='ok' AND asin=? LIMIT 1", (r["asin"],))
        if b:
            return b["id"]
    t = dedupe.norm_title(r["title"])
    if kind == "comic":
        b = store.one("SELECT id FROM books WHERE status='ok' AND kind='comic' AND lower(series)=? LIMIT 1", (r["title"].lower(),))
        return b["id"] if b else None
    for a in r["authors"][:1]:
        for b in store.all("""SELECT id, title FROM books WHERE status='ok' AND listen=1 AND id IN (SELECT x.book_id FROM book_authors x
                              JOIN authors a ON a.id=x.author_id WHERE a.name=?)""", (store.canon_authors(a),)):
            if dedupe.norm_title(b["title"]) == t:
                return b["id"]
    return None


def search(store, kind, q, author=""):
    out = []
    if kind == "audio":
        keys = lookup.keys_of(store)
        asin = q.strip().upper() if re.fullmatch(r"(?=.*\d)[A-Z0-9]{10}", q.strip().upper()) else ""
        try:
            rs = lookup.audible(q, author, "", keys, asin=asin)
            if len(rs) < 3 and not asin:                      # "project hail mary andy weir" typed in one box
                seen = {r["asin"] for r in rs}
                rs += [r for r in lookup.audible_words(q, keys) if r["asin"] not in seen]
        except lookup.SourceDown as e:
            raise ConnectionError(f"Audible {e}") from e
        for r in rs[:20]:
            out.append({"ref": r["asin"], "title": r["title"], "subtitle": r.get("subtitle", ""), "authors": r["authors"], "narrator": r.get("narrator", ""),
                        "series": r.get("series", ""), "index": r.get("index", ""), "year": r.get("edition_year", ""), "cover": r.get("cover", ""),
                        "asin": r["asin"], "publisher": r.get("publisher", ""), "language": r.get("language", ""),
                        "description": (r.get("description") or "")[:1500], "minutes": round((r.get("runtime") or 0) / 60)})
    else:
        svc = next((s for s in ("kapowarr", "mylar") if ready(store, s)), None)
        if not svc:
            raise ValueError("Connect Kapowarr or Mylar3 under Settings to look for comics.")
        if svc == "kapowarr":
            for v in ask_http(store, svc, "/api/volumes/search", params={"query": q})["result"][:30]:
                out.append({"ref": str(v["comicvine_id"]), "title": v["title"], "authors": [], "year": str(v.get("year") or ""), "publisher": v.get("publisher") or "",
                            "cover": v.get("cover_link") or "", "issues": v.get("issue_count"), "description": lookup.plain(v.get("description"))[:600],
                            "added": False})
        else:
            d = ask_http(store, svc, "/api", params={"cmd": "findComic", "name": q})
            if isinstance(d, dict):
                raise ValueError(f"Mylar3: {(d.get('error') or {}).get('message') or 'the search did not work'}")
            for v in d[:30]:
                out.append({"ref": str(v.get("comicid")), "title": v.get("name") or "", "authors": [], "year": str(v.get("comicyear") or ""),
                            "publisher": v.get("publisher") or "", "cover": v.get("comicthumb") or v.get("comicimage") or "", "issues": v.get("issues"),
                            "description": lookup.plain(v.get("description") or v.get("deck") or "")[:600], "added": v.get("haveit") not in (None, "No", False)})
    asked = {(r["kind"], r["asin"] or r["ref"]): r["state"] for r in store.all("SELECT * FROM wants WHERE state<>'stopped'")}
    for r in out:
        r["have"] = own(store, r, kind)
        r["state"] = asked.get((kind, r["asin"] if kind == "audio" else r["ref"]), "")
    return out


# ---------------------------------------------------------------------------
# Asking
# ---------------------------------------------------------------------------
def ask(store, svc, r, user=0):
    name, kind = SERVICES[svc]
    if not ready(store, svc) or not kind:
        raise ValueError(f"{name} isn't connected.")
    ref, state, msg = r["ref"], "looking", ""
    if svc == "listenarr":
        reg = store.setting("region") or "us"
        meta = {"asin": r["asin"], "title": r["title"], "subtitle": r.get("subtitle") or None, "authors": r["authors"], "source": "Audible", "region": reg,
                "narrators": [n.strip() for n in (r.get("narrator") or "").split(",") if n.strip()], "imageUrl": r.get("cover") or None,
                "publishYear": r.get("year") or None, "publisher": r.get("publisher") or None, "language": r.get("language") or None,
                "description": r.get("description") or None, "runtime": r.get("minutes") or None,
                "series": r.get("series") or None, "seriesNumber": r.get("index") or None}
        try:
            d = ask_http(store, svc, "/api/v1/library/add", {"metadata": {k: v for k, v in meta.items() if v}, "monitored": True, "autoSearch": True})
        except ValueError as e:
            if getattr(e, "code", 0) != 409 or not (e.body or {}).get("audiobook"):
                raise
            d = e.body                                            # it knows the book already: let it search again
            if not d["audiobook"].get("filePath"):
                ask_http(store, svc, "/api/v1/download/search-and-download", {"audiobookId": d["audiobook"]["id"]}, timeout=120)
        ref = str(d["audiobook"]["id"])
    elif svc == "readmeabook":
        d = ask_http(store, svc, "/api/requests", {"audiobook": {k: v for k, v in {
            "asin": r["asin"], "title": r["title"], "author": ", ".join(r["authors"]), "narrator": r.get("narrator"),
            "description": r.get("description"), "coverArtUrl": r.get("cover")}.items() if v}})
        ref, state = str(d["request"]["id"]), rmab_state(d["request"].get("status"))
    elif svc == "kapowarr":
        roots = ask_http(store, svc, "/api/rootfolder")["result"]
        if not roots:
            raise ValueError("Kapowarr has no root folder yet. Add one there under Settings, Media Management.")
        have = next((v for v in ask_http(store, svc, "/api/volumes")["result"] if v.get("comicvine_id") == int(r["ref"])), None)
        d = {"result": have} if have else ask_http(store, svc, "/api/volumes", {"comicvine_id": int(r["ref"]), "root_folder_id": roots[0]["id"], "monitor": True,
                                                  "monitoring_scheme": "all", "monitor_new_issues": True, "auto_search": True, "special_version": "auto"}, timeout=120)
        ref = str(d["result"]["id"])
        if have:                                                  # it knows this series: let it look again for what is missing
            ask_http(store, svc, "/api/system/tasks", {"cmd": "auto_search", "volume_id": have["id"]})
    else:
        d = ask_http(store, svc, "/api", params={"cmd": "addComic", "id": r["ref"]}, timeout=120)
        if not (isinstance(d, dict) and d.get("success")):
            raise ValueError(f"Mylar3: {((d or {}).get('error') or {}).get('message') if isinstance(d, dict) else 'it did not accept the request'}")
    with store.tx() as c:
        c.execute("""INSERT INTO wants(svc,ref,kind,title,author,asin,cover,state,msg,ts,user) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                     ON CONFLICT(svc,ref) DO UPDATE SET state=excluded.state, msg='', ts=excluded.ts""",
                  (svc, ref, kind, r["title"], " & ".join(r["authors"]), r.get("asin", "") if kind == "audio" else r["ref"], r.get("cover", ""), state, msg, time.time(), user))
    return {"state": state, "text": TEXT[state], "service": name}


def rmab_state(s):
    return {"awaiting_approval": "approve", "pending": "looking", "searching": "looking", "awaiting_search": "looking", "awaiting_release": "looking",
            "downloading": "coming", "processing": "coming", "awaiting_import": "coming", "downloaded": "here", "available": "here",
            "failed": "trouble", "warn": "trouble", "denied": "stopped", "cancelled": "stopped"}.get(s or "", "looking")


# ---------------------------------------------------------------------------
# Following up
# ---------------------------------------------------------------------------
def follow(store):
    """Ask each program how its requests are doing. Returns the kinds that just arrived."""
    news = set()
    for svc, (name, kind) in SERVICES.items():
        ws = store.all("SELECT * FROM wants WHERE svc=? AND (state NOT IN ('here','stopped') OR (state='part'))", (svc,)) if kind and ready(store, svc) else []
        if not ws:
            continue
        try:
            now = look(store, svc, ws)
        except ValueError as e:
            now = {}
            store.set_setting(f"{svc}_err", str(e))
        else:
            store.set_setting(f"{svc}_err", "")
        with store.tx() as c:
            for w in ws:
                st, msg = now.get(w["ref"], (w["state"], w["msg"]))
                if (st, msg) != (w["state"], w["msg"]):
                    c.execute("UPDATE wants SET state=?, msg=?, ts=? WHERE id=?", (st, msg, time.time(), w["id"]))
                    if st in ("here", "part"):
                        news.add(kind)
    return news


def look(store, svc, ws):
    out = {}
    if svc == "listenarr":
        have = {str(b["id"]): b for b in ask_http(store, svc, "/api/v1/library")}
        busy = {}
        for d in ask_http(store, svc, "/api/v1/downloads/active"):
            busy[str(d.get("audiobookId"))] = d
        for w in ws:
            b, d = have.get(w["ref"]), busy.get(w["ref"])
            if not b:
                out[w["ref"]] = ("stopped", "No longer in Listenarr")
            elif b.get("fileCount"):
                out[w["ref"]] = ("here", "")
            elif d:
                out[w["ref"]] = ("coming", f"{float(d.get('progress') or 0):.0f}%")
            else:
                out[w["ref"]] = ("looking", "")
    elif svc == "readmeabook":
        want, cur = {w["ref"] for w in ws}, None
        for _ in range(20):
            d = ask_http(store, svc, "/api/requests", params={"take": 100, **({"cursor": cur} if cur else {})})
            for r in d.get("requests", []):
                if str(r["id"]) in want:
                    st = rmab_state(r.get("status"))
                    out[str(r["id"])] = (st, (r.get("errorMessage") or "")[:200] if st == "trouble" else f"{r.get('progress') or 0}%" if st == "coming" else "")
            cur = d.get("nextCursor")
            if not cur or want <= set(out):
                break
        else:
            return out
        for w in want - set(out):
            out[w] = ("stopped", "No longer in ReadMeABook")
    elif svc == "kapowarr":
        queue = {}
        for q in ask_http(store, svc, "/api/activity/queue")["result"]:
            queue.setdefault(str(q.get("volume_id")), []).append(q)
        have = {str(v["id"]): v for v in ask_http(store, svc, "/api/volumes")["result"]}
        for w in ws:
            v = have.get(w["ref"])
            if not v:
                out[w["ref"]] = ("stopped", "No longer in Kapowarr")
                continue
            got, n = v.get("issues_downloaded") or 0, v.get("issue_count") or 0
            out[w["ref"]] = ("here", "") if n and got >= n else ("coming", f"{len(queue[w['ref']])} on the way, {got} of {n} here") if w["ref"] in queue \
                else ("part", f"{got} of {n} issues") if got else ("looking", "")
    else:
        for w in ws:
            d = ask_http(store, svc, "/api", params={"cmd": "getComic", "id": w["ref"]})
            d = (d.get("data") or {}) if isinstance(d, dict) else {}
            iss = d.get("issues") or []
            got, on = sum(i.get("status") in ("Downloaded", "Archived") for i in iss), sum(i.get("status") == "Snatched" for i in iss)
            if d.get("comic"):
                out[w["ref"]] = ("here", "") if iss and got >= len(iss) else ("coming", f"{on} on the way, {got} of {len(iss)} here") if on \
                    else ("part", f"{got} of {len(iss)} issues") if got else ("looking", "")
    return out


def settle(store):
    """Point a finished request at the book it became."""
    with store.tx() as c:
        for w in c.execute("SELECT * FROM wants WHERE state IN ('here','part') AND book_id IS NULL").fetchall():
            bid = own(store, {"asin": w["asin"] if w["kind"] == "audio" else "", "title": w["title"], "authors": split_authors(w["author"])}, w["kind"])
            if bid:
                c.execute("UPDATE wants SET book_id=? WHERE id=?", (bid, w["id"]))


# ---------------------------------------------------------------------------
# Komga
# ---------------------------------------------------------------------------
def comics_sig(store):
    r = store.one("""SELECT COUNT(*), COALESCE(SUM(f.size),0), COALESCE(SUM(length(f.path)),0) FROM files f JOIN books b ON b.id=f.book_id
                     WHERE b.kind IN ('comic','magazine') AND b.status='ok'""")
    return "|".join(map(str, r))


def tell_komga(store):
    """Comics changed on disk: Komga reads its libraries again, and with them the details inside the files."""
    now, was = comics_sig(store), store.setting("komga_sig")
    if now == was:
        return False
    if was:
        for l in ask_http(store, "komga", "/api/v1/libraries"):
            if not l.get("unavailable"):
                ask_http(store, "komga", f"/api/v1/libraries/{l['id']}/scan", data={})
    store.set_setting("komga_sig", now)
    return bool(was)


def komga_read(store, user, job):
    """Bring over what was read in Komga. A place you have here already is kept if it is further along."""
    n = page = 0
    job.start(0, "Asking Komga what you've read")
    miss = 0
    while True:
        d = ask_http(store, "komga", "/api/v1/books", params={"read_status": ["READ", "IN_PROGRESS"], "size": 500, "page": page})
        for b in d.get("content", []):
            p = b.get("readProgress") or {}
            pages = (b.get("media") or {}).get("pagesCount") or 0
            pct = 1.0 if p.get("completed") else (p.get("page") or 0) / pages if pages else 0
            name = os.path.basename((b.get("url") or b.get("name") or "").replace("\\", "/"))
            hit = [r for r in store.all("SELECT f.book_id, f.path FROM files f JOIN books x ON x.id=f.book_id WHERE f.size=? AND x.status='ok'", (b.get("sizeBytes") or -1,))
                   if os.path.basename(r["path"].replace("\\", "/")) == name or len(name) < 4]
            if len(hit) == 1 and pct:
                n += keep_place(store, user, hit[0]["book_id"], {"p": max(0, (p.get("page") or 1) - 1)}, pct, p.get("readDate"))
            else:
                miss += 1
            job.step()
        page += 1
        if d.get("last", True):
            break
    return f"{n:,} comics marked with your place from Komga" + (f"; {miss:,} aren't in Stackroom or have changed since" if miss else "")


def keep_place(store, user, bid, pos, pct, when=None):
    was = store.one("SELECT pct FROM progress WHERE user=? AND book_id=?", (user, bid))
    if was and was["pct"] >= pct:
        return 0
    ts = time.time()
    if when:
        from datetime import datetime
        try:
            ts = datetime.fromisoformat(str(when).replace("Z", "+00:00")).timestamp() if not isinstance(when, (int, float)) else when / 1000
        except ValueError:
            pass
    with store.tx() as c:
        c.execute("INSERT OR REPLACE INTO progress(user,book_id,pos,pct,ts) VALUES(?,?,?,?,?)", (user, bid, json.dumps(pos), min(1, pct), ts))
    return 1
