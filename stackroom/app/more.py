"""Stackroom - the newer pages' API: people, shelves, getting books, uploads, saving into
files, renaming, converting, e-readers and KOReader. web.py hands itself over in attach()."""
import json
import os
import re
import tempfile
import time

from flask import abort, jsonify, request, send_file

import arr as A
import core
import extras as X
import features as F
import files as W
import lookup as L
import manage as M
import people as P
import scan as S
import sync as Y
from store import AUDIO

web = None


def attach(module):
    global web
    web = module
    app, db, jobs, people, me = module.app, module.db, module.jobs, module.people, module.me
    plural = module.plural

    # -- people ---------------------------------------------------------------
    @app.get("/api/me")
    def who():
        u = me()
        return jsonify(name=u["name"], rights=sorted(u["rights"]), people=people.on(), id=u["id"])

    @app.post("/api/me")
    def my_password():
        j, u = request.json, me()
        if not u["id"]:
            raise ValueError("This sign-in uses the password from the compose file. Change it there.")
        people.password(u["id"], j.get("old"), j.get("new"))
        from flask import session
        session["tag"] = people.tag(u["id"], app.secret_key.encode())
        return jsonify(ok=True)

    @app.post("/api/logout")
    def logout():
        from flask import session
        session.clear()
        return jsonify(ok=True)

    @app.get("/api/users")
    def users():
        seen = dict(db.all("SELECT user, MAX(ts) FROM progress GROUP BY user"))
        return jsonify(rights=P.RIGHTS, me=me()["id"], users=[
            {"id": r["id"], "name": r["name"], "rights": json.loads(r["rights"] or "[]"), "libs": json.loads(r["libs"]) if r["libs"] else None,
             "off": r["off"], "read": seen.get(r["id"])} for r in people.all()])

    @app.post("/api/users")
    def user_add():
        first = not people.on()
        uid = people.save(request.json)
        if first:                                                   # you just made yourself the admin: stay signed in
            from flask import session
            session["uid"], session["tag"], session.permanent = uid, people.tag(uid, app.secret_key.encode()), True
        return jsonify(id=uid)

    @app.post("/api/users/<int:uid>")
    def user_change(uid):
        if request.json.get("delete"):
            people.remove(uid)
        else:
            people.save(request.json, uid)
            if uid == me()["id"]:
                from flask import session
                session["tag"] = people.tag(uid, app.secret_key.encode())
        return jsonify(ok=True)

    @app.post("/api/fav")
    def fav():
        ids, on, u = module.pick(request.json), bool(request.json.get("on")), me()["id"]
        with db.tx() as c:
            c.executemany("INSERT OR IGNORE INTO favs VALUES(?,?)" if on else "DELETE FROM favs WHERE user=? AND book_id=?", [(u, i) for i in ids])
        return jsonify(n=len(ids))

    # -- shelves --------------------------------------------------------------
    @app.route("/api/shelves", methods=["GET", "POST"])
    def shelves():
        u = me()["id"]
        if request.method == "POST":
            j = request.json
            name = (j.get("name") or "").strip()[:80]
            if not name:
                raise ValueError("Give the shelf a name.")
            rule = {k: str(v) for k, v in (j.get("rule") or {}).items() if k in ("kind", "lib", "author", "series", "format", "need", "fav", "reading", "q") and v}
            if j.get("rule") is not None and not rule:
                raise ValueError("Search or filter first, so the shelf knows what belongs on it.")
            ids = module.pick(j) if j.get("ids") or j.get("filter") is not None else []
            with db.tx() as c:
                i = c.execute("INSERT INTO shelves(name,rule,ts,user) VALUES(?,?,?,?)", (name, json.dumps(rule) if rule else "", time.time(), u)).lastrowid
                c.executemany("INSERT OR IGNORE INTO shelf_books VALUES(?,?,?)", [(i, b, time.time()) for b in ids])
            return jsonify(id=i, n=len(ids))
        return jsonify([dict(r) for r in db.all("SELECT id,name,rule,shared,user=? own FROM shelves WHERE user=? OR shared=1 ORDER BY name COLLATE NOCASE", (u, u))])

    @app.post("/api/shelves/<int:i>")
    def shelf(i):
        sh, j = module.shelf_row(i), request.json
        if sh["user"] != me()["id"] and "admin" not in me()["rights"]:
            raise ValueError("That shelf belongs to someone else.")
        ids = module.pick(j) if j.get("add") or j.get("take") else []
        if ids and sh["rule"]:
            raise ValueError("This shelf fills itself from a search, so books can't be put on it by hand.")
        with db.tx() as c:
            if j.get("delete"):
                c.execute("DELETE FROM shelf_books WHERE shelf_id=?", (i,))
                c.execute("DELETE FROM shelves WHERE id=?", (i,))
            elif j.get("add"):
                c.executemany("INSERT OR IGNORE INTO shelf_books VALUES(?,?,?)", [(i, b, time.time()) for b in ids])
            elif j.get("take"):
                c.executemany("DELETE FROM shelf_books WHERE shelf_id=? AND book_id=?", [(i, b) for b in ids])
            if j.get("name"):
                c.execute("UPDATE shelves SET name=? WHERE id=?", (j["name"].strip()[:80], i))
            if "shared" in j:
                c.execute("UPDATE shelves SET shared=? WHERE id=?", (int(bool(j["shared"])), i))
        return jsonify(n=len(ids))

    # -- adding books ---------------------------------------------------------
    @app.get("/api/places")
    def places():
        """Where may an upload go?"""
        return jsonify([{"id": l["id"], "name": l["name"], "kind": l["kind"], "managed": l["managed"]} for l in
                        db.all("SELECT * FROM libraries WHERE allow_changes=1 AND kind<>'calibre' ORDER BY managed DESC, name")
                        if me()["libs"] is None or l["id"] in me()["libs"]])

    @app.post("/api/upload")
    def upload():
        wish = int(request.form.get("lib") or 0) or None
        if me()["libs"] is not None and wish not in me()["libs"]:
            raise ValueError("Choose one of your own libraries.")
        ups = request.files.getlist("files")
        if not ups:
            raise ValueError("Choose at least one file.")
        done, notes, ids, libs = 0, [], [], {}
        with tempfile.TemporaryDirectory(dir=db.data) as td:
            sound, units = [], []
            for n, up in enumerate(ups):
                name = core.sanitize(os.path.basename((up.filename or "").replace("\\", "/")))
                ext = os.path.splitext(name)[1].lower()
                if ext not in S.ALL_EXTS:
                    notes.append(f"{name}: not a kind of book Stackroom reads")
                    continue
                (sound if ext in AUDIO else units).append((name, up))
            tops = []
            if len(sound) > 1:                                      # several audio files at once are one audiobook
                stem = re.sub(r"[\s\-_.#([]*\d*$", "", os.path.commonprefix([os.path.splitext(n)[0] for n, _ in sound])).strip(" -_.")
                d = os.path.join(td, "a", stem if len(stem) > 2 else os.path.splitext(sound[0][0])[0])
                os.makedirs(d)
                for n, up in sound:
                    up.save(os.path.join(d, n))
                tops.append((os.path.join(td, "a"), d))
            else:
                units += sound
            for k, (n, up) in enumerate(units):
                d = os.path.join(td, str(k))
                os.makedirs(d)
                up.save(os.path.join(d, n))
                tops.append((d, os.path.join(d, n)))
            for top, unit in tops:
                rows = M.read_unit(db, top, unit)
                if not rows:
                    notes.append(f"{os.path.basename(unit)}: couldn't be read")
                for row in rows:
                    try:
                        bid, lib = M.add_book(db, row, wish)
                        done += 1
                        if bid:
                            ids.append(bid)
                        else:
                            libs[lib["id"]] = lib
                    except (FileExistsError, M.Doubt) as e:
                        notes.append(f"{row[2].get('title') or os.path.basename(unit)}: {e}")
        ids = list(dict.fromkeys(ids))
        if ids:
            with db.tx() as c:
                db.new_batch(c, f"Added {plural(len(ids), 'book')}", added=ids)
            after(ids)
        job = [module.start_scan(l).id for l in libs.values()]
        return jsonify(added=done, notes=notes, ids=ids, books=[dict(r) for r in db.all(f"SELECT id, title FROM books WHERE id IN ({','.join(map(str, ids[:12])) or 0})")], job=job[0] if job else None)

    def after(ids):
        """New books: tidy titles, look them up, save into the files if that is on."""
        how = M.drop_set(db)["look"]

        def go(x):
            F.run_cleanup(db, x, ids)
            kinds = ("ebook", "audio", *(("comic",) if db.setting("comicvine_key") else ()))      # magazines are in no catalogue
            look = [i for i in ids if db.val("SELECT kind FROM books WHERE id=?", (i,)) in kinds]
            if not look:
                return "Ready"
            return F.run_metadata(db, look, how, x) if how != "off" else "Ready"
        return jobs.add(f"New books: look up {plural(len(ids), 'book')}", go)
    module.after_new = after

    @app.post("/api/book/<int:bid>/file")
    def book_file(bid):
        module.see(bid)
        up = request.files.get("file")
        name = core.sanitize(os.path.basename(((up and up.filename) or "").replace("\\", "/")))
        ext = os.path.splitext(name)[1].lower()
        if ext not in S.ALL_EXTS:
            raise ValueError("That isn't a kind of book Stackroom reads.")
        with tempfile.TemporaryDirectory(dir=db.data) as td:
            t = os.path.join(td, "x" + ext)
            up.save(t)
            batch, _ = M.put_file(db, bid, t, ext, f"Added a {ext[1:].upper()} file")
        return jsonify(batch=batch)

    # -- files: saving, renaming, trash ---------------------------------------
    @app.post("/api/run/save")
    def run_save():
        ids = module.pick(request.json)
        if not ids:
            raise ValueError("Everything is already in the files.")
        ok = db.val(f"""SELECT COUNT(*) FROM books b JOIN libraries l ON l.id=b.lib_id WHERE l.allow_changes=1 AND l.kind<>'calibre'
                        AND b.id IN ({','.join(map(str, ids[:5000]))})""")
        if not ok:
            raise ValueError("The files of these books are read-only for Stackroom. Under Libraries, let Stackroom run the library or allow file changes.")
        return jsonify(job=jobs.add(f"Save details of {plural(len(ids), 'book')}", lambda x: W.run_save(db, ids, x)).id)

    @app.post("/api/organise/preview")
    def org_preview():
        return jsonify(M.preview(db, module.pick(request.json)))

    @app.post("/api/run/organise")
    def org_run():
        ids = module.pick(request.json)
        return jsonify(job=jobs.add(f"Rename folders of {plural(len(ids), 'book')}", lambda x: M.organise(db, ids, x)).id)

    @app.get("/api/trash")
    def trash():
        return jsonify(M.trash_info(db))

    @app.post("/api/trash/<int:lid>")
    def trash_empty(lid):
        return jsonify(job=jobs.add("Empty the trash", lambda x: M.empty_trash(db, lid) or "The trash is empty").id)

    @app.post("/api/run/drop")
    def run_drop():
        s = M.drop_set(db)
        if not s["path"] or not os.path.isdir(s["path"]):
            raise ValueError("Choose a drop folder under Settings first.")
        units = sorted(e.path for e in os.scandir(s["path"]) if e.name not in M.ASIDE and not e.name.startswith("."))
        return jsonify(job=start_drop(units).id)

    def start_drop(units=None):
        def go(x):
            msg, ids, libs = M.intake(db, x, units)
            for l in libs:
                module.start_scan(l)
            if ids:
                after(ids)
            return msg
        return jobs.add("Drop folder", go)
    module.start_drop = start_drop

    # -- converting and e-readers ---------------------------------------------
    @app.post("/api/convert")
    def convert():
        j = request.json
        bid, to = module.see(int(j["id"])), str(j.get("to"))
        return jsonify(job=jobs.add(f"Convert {db.val('SELECT title FROM books WHERE id=?', (bid,))}", lambda x: X.convert(db, bid, to, x)).id)

    @app.get("/converted/<int:bid>.<to>")
    def converted(bid, to):
        module.see(bid)
        p = os.path.join(db.data, "converted", f"{bid}.{re.sub(r'[^a-z0-9]', '', to)}")
        if not os.path.isfile(p):
            raise ValueError("That converted copy is no longer here. Convert it again.")
        return send_file(p, as_attachment=True, download_name=core.sanitize(db.val("SELECT title FROM books WHERE id=?", (bid,))) + "." + to)

    def devices():
        try:
            return json.loads(db.setting(f"devices_{me()['id']}") or "[]")
        except ValueError:
            return []

    @app.route("/api/devices", methods=["GET", "POST"])
    def device_list():
        if request.method == "POST":
            out = []
            for d in request.json.get("devices", [])[:20]:
                mail = str(d.get("email", "")).strip()
                if not re.fullmatch(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+", mail):
                    raise ValueError(f"{mail or 'That'} isn't an email address.")
                out.append({"name": (str(d.get("name", "")).strip() or mail)[:60], "email": mail})
            db.set_setting(f"devices_{me()['id']}", json.dumps(out))
        s = X.mail_set(db)
        return jsonify(devices=devices(), mail=bool(s["host"]), sender=s["from"] or s["user"])

    @app.post("/api/send")
    def send():
        j = request.json
        ids, to = module.pick(j), str(j.get("to", ""))
        if to not in [d["email"] for d in devices()]:
            raise ValueError("Add that e-reader first.")
        if not X.mail_set(db)["host"]:
            raise ValueError("An admin has to set up outgoing mail under Settings first.")
        if len(ids) > 25:
            raise ValueError("Send at most 25 books at a time, or the mail server may block you.")
        return jsonify(job=jobs.add(f"Send {plural(len(ids), 'book')} to {to}", lambda x: X.send(db, ids, to, x)).id)

    @app.post("/api/mail/test")
    def mail_test():
        to = str(request.json.get("to") or X.mail_set(db)["from"] or X.mail_set(db)["user"])
        X.post(db, to, "Stackroom test", "Outgoing mail works.")
        return jsonify(msg=f"Sent. Look for it at {to}.")

    @app.route("/api/book/<int:bid>/chapters", methods=["GET", "POST"])
    def chapters(bid):
        module.see(bid)
        return jsonify(X.chapters(db, bid) if request.method == "GET" else X.find_chapters(db, bid))

    # -- getting new books ----------------------------------------------------
    @app.get("/api/get")
    def wants():
        A.settle(db)
        errs = [db.setting(f"{s}_err") for s in A.SERVICES if db.setting(f"{s}_err")]
        rows = db.all(f"""SELECT w.*, b.cover_v FROM wants w LEFT JOIN books b ON b.id=w.book_id
                         {'' if 'admin' in me()['rights'] else 'WHERE w.user=' + str(int(me()['id']))} ORDER BY w.ts DESC LIMIT 200""")
        names = {p["id"]: p["name"] for p in people.all()}
        return jsonify(ready={s: A.ready(db, s) for s in A.SERVICES}, errors=errs,
                       items=[{**dict(w), "service": A.SERVICES[w["svc"]][0], "text": A.TEXT.get(w["state"], ""), "by": names.get(w["user"], "")} for w in rows])

    @app.get("/api/get/search")
    def get_search():
        q = (request.args.get("q") or "").strip()
        if len(q) < 2:
            raise ValueError("Type a title or an author.")
        return jsonify(A.search(db, "comic" if request.args.get("kind") == "comic" else "audio", q, (request.args.get("author") or "").strip()))

    @app.post("/api/get/ask")
    def get_ask():
        j = request.json
        return jsonify(A.ask(db, j["svc"], j["item"], me()["id"]))

    @app.post("/api/get/check")
    def get_check():
        arrivals(A.follow(db))
        return jsonify(ok=True)

    @app.post("/api/get/<int:i>/forget")
    def get_forget(i):
        with db.tx() as c:
            c.execute("DELETE FROM wants WHERE id=? AND (user=? OR ?)", (i, me()["id"], int("admin" in me()["rights"])))
        return jsonify(ok=True)

    def arrivals(kinds):
        for l in db.all("SELECT * FROM libraries WHERE kind<>'calibre'") if kinds else []:
            if ("audio" in kinds and l["kind"] in ("audio", "mixed")) or ("comic" in kinds and l["kind"] in ("comics", "mixed")):
                module.start_scan(l)
    module.arrivals = arrivals

    @app.post("/api/svc/<svc>/test")
    def svc_test(svc):
        if svc not in A.SERVICES:
            abort(404)
        if not A.ready(db, svc):
            raise ValueError("Fill in the address and the key first.")
        return jsonify(msg=A.test(db, svc))

    @app.post("/api/run/places/<svc>")
    def bring_places(svc):
        u = me()["id"]
        if svc == "komga":
            return jsonify(job=jobs.add("Bring over your place from Komga", lambda x: A.komga_read(db, u, x)).id)
        if svc != "abs":
            abort(404)

        def go(x):
            s, n, miss = Y.Abs(db), 0, 0
            x.start(0, "Asking Audiobookshelf")
            links = dict(db.all("SELECT item_id, book_id FROM sync_items WHERE service='abs' AND item_id<>''"))
            if not links:
                raise RuntimeError("Press \u201cCheck now\u201d for Audiobookshelf under Two-way sync once, so Stackroom knows which book is which.")
            for p in s.call("/api/me").get("mediaProgress") or []:
                bid = links.get(p.get("libraryItemId"))
                pct = 1.0 if p.get("isFinished") else float(p.get("progress") or 0)
                if not bid or p.get("episodeId"):
                    miss += 1
                elif pct > 0:
                    n += A.keep_place(db, u, bid, spot(bid, float(p.get("currentTime") or 0)), pct, p.get("lastUpdate"))
            return f"{n:,} audiobooks marked with your place from Audiobookshelf" + (f"; {miss:,} aren't linked to a book here" if miss else "")
        return jsonify(job=jobs.add("Bring over your place from Audiobookshelf", go).id)

    def spot(bid, t):
        """A time in the whole book -> which file, and where in it."""
        fl = [f for f in db.files(bid) if f["ext"] in AUDIO]
        if len(fl) < 2:
            return {"i": 0, "t": t}
        for i, f in enumerate(fl):
            try:
                n = core.mutagen.File(f["path"]).info.length
            except Exception:
                return {"i": 0, "t": 0}
            if t < n or i == len(fl) - 1:
                return {"i": i, "t": min(t, n)}
            t -= n

    # -- KOReader progress sync -----------------------------------------------
    def ko_user():
        if not people.on() and not module.password():
            return P.OPEN
        ip = request.remote_addr
        if module.too_many(ip):
            return None
        n, k = request.headers.get("x-auth-user", ""), request.headers.get("x-auth-key", "")
        if module.password() and k and module.same(k, P.ko_key(module.password())):
            return P.OPEN
        u = people.check(n, k, ko=True) if people.on() else None
        if not u:
            module.failed(ip)
        return u

    @app.post("/koreader/users/create")
    def ko_create():
        return jsonify(message="Use the name and password you use for Stackroom, and press Login instead of Register."), 402

    @app.get("/koreader/users/auth")
    def ko_auth():
        return (jsonify(authorized="OK"), 200) if ko_user() else (jsonify(message="Unauthorized"), 401)

    @app.get("/koreader/healthcheck")
    def ko_health():
        return jsonify(state="OK")

    @app.put("/koreader/syncs/progress")
    def ko_put():
        u, j = ko_user(), request.get_json(force=True, silent=True) or {}
        if not u:
            return jsonify(message="Unauthorized"), 401
        doc = str(j.get("document") or "")[:200]
        if not doc or "percentage" not in j:
            return jsonify(message="Invalid request"), 403
        ts, pct = int(time.time()), max(0.0, min(1.0, float(j["percentage"])))
        with db.tx() as c:
            c.execute("INSERT OR REPLACE INTO kosync(user,doc,progress,pct,device,device_id,ts) VALUES(?,?,?,?,?,?,?)",
                      (u["id"], doc, str(j.get("progress") or "")[:2000], pct, str(j.get("device") or "")[:100], str(j.get("device_id") or "")[:100], ts))
            b = c.execute("SELECT book_id FROM docs WHERE hash=?", (doc,)).fetchone()
            if b:                                                   # the reader here opens at the same share of the book
                c.execute("INSERT OR REPLACE INTO progress(user,book_id,pos,pct,ts) VALUES(?,?,?,?,?)", (u["id"], b[0], json.dumps({"pct": pct}), pct, ts))
        return jsonify(document=doc, timestamp=ts)

    @app.get("/koreader/syncs/progress/<doc>")
    def ko_get(doc):
        u = ko_user()
        if not u:
            return jsonify(message="Unauthorized"), 401
        r = db.one("SELECT * FROM kosync WHERE user=? AND doc=?", (u["id"], doc))
        return jsonify({"document": doc, "progress": r["progress"], "percentage": r["pct"], "device": r["device"], "device_id": r["device_id"], "timestamp": r["ts"]} if r else {})


# ---------------------------------------------------------------------------
# Settings of the newer parts
# ---------------------------------------------------------------------------
def settings_in(j):
    db = web.db
    if "region" in j:
        if j["region"] not in L.REGIONS:
            raise ValueError("Choose one of the listed countries.")
        db.set_setting("region", j["region"])
    if "sources_off" in j:
        db.set_setting("sources_off", ",".join(x for x in j["sources_off"] if x in L.SOURCES + ("AudiobookCovers",)))
    for svc in A.SERVICES:
        if f"{svc}_url" in j:
            u = str(j[f"{svc}_url"]).strip()
            if u and not re.match(r"https?://", u):
                raise ValueError("The address needs to start with http:// or https://")
            db.set_setting(f"{svc}_url", u)
        if f"{svc}_key" in j:
            db.set_setting(f"{svc}_key", str(j[f"{svc}_key"]).strip())
    if "mail" in j:
        m = j["mail"]
        if not str(m.get("port") or "").isdigit():
            raise ValueError("The mail port is a number, usually 587.")
        db.set_setting("mail", json.dumps({"host": str(m.get("host") or "").strip(), "port": int(m["port"]), "user": str(m.get("user") or "").strip(), "from": str(m.get("from") or "").strip()}))
        if m.get("pass"):
            db.set_setting("mail_pass", m["pass"])
    if "drop" in j:
        d, s = j["drop"], M.drop_set(db)
        s.update({k: d[k] for k in ("path", "on", "look", "ebook", "audio", "comic") if k in d})
        if s["look"] not in ("fill", "fix", "none", "off"):
            raise ValueError("Choose what to do with new books.")
        if s["path"]:
            s["path"] = os.path.abspath(s["path"])
            if not os.path.isdir(s["path"]):
                raise ValueError(f"There's no folder at {s['path']}.")
            for l in db.all("SELECT name, path FROM libraries"):
                a, b = os.path.normcase(s["path"]) + os.sep, os.path.normcase(os.path.abspath(l["path"])) + os.sep
                if a.startswith(b) or b.startswith(a):
                    raise ValueError(f"The drop folder can't be inside \u201c{l['name']}\u201d, or around it. Choose a separate folder.")
            if s["on"] and not M.writable(s["path"]):
                raise ValueError("Stackroom has to be able to move files out of the drop folder, but it can't write there.")
        elif s["on"]:
            raise ValueError("Choose the drop folder first.")
        db.set_setting("drop", json.dumps(s))


def settings_out():
    db = web.db
    m = X.mail_set(db)
    return {"region": db.setting("region") or "us", "regions": list(L.REGIONS), "off": [x for x in db.setting("sources_off").split(",") if x],
            "mail": {**m, "pass": bool(db.setting("mail_pass"))}, "drop": M.drop_set(db),
            "svc": {s: {"name": n, "url": db.setting(f"{s}_url"), "key": bool(db.setting(f"{s}_key"))} for s, (n, _) in A.SERVICES.items()}}


# ---------------------------------------------------------------------------
# In the background
# ---------------------------------------------------------------------------
def housekeeping():
    n = 0
    while True:
        time.sleep(15)
        n += 1
        for fn in (auto_save, drop, *((requests, komga) if n % 8 == 0 else ())):
            try:
                fn(web.db, web.jobs)
            except Exception as e:
                print(f"{fn.__name__}: {e}", flush=True)


def auto_save(db, jobs):
    """Libraries set to save by themselves: half a minute after the last change."""
    if jobs.busy() or time.time() - (db.val("SELECT MAX(ts) FROM batches") or 0) < 30:
        return
    ids = [r[0] for r in db.all("""SELECT b.id FROM books b JOIN libraries l ON l.id=b.lib_id WHERE b.status='ok' AND b.dirty>0 AND b.dirty<?
                                   AND l.save='auto' AND l.allow_changes=1 AND l.kind<>'calibre' AND b.author<>'' LIMIT 2000""", (time.time() - 30,))]
    ids = [i for i in ids if _tried.get(i, 0) < (db.val("SELECT dirty FROM books WHERE id=?", (i,)) or 0)]
    if ids:
        for i in ids:
            _tried[i] = time.time()                                  # a file that can't be written is not tried again every minute
        jobs.add(f"Save details of {web.plural(len(ids), 'book')}", lambda x: W.run_save(db, ids, x))


_tried = {}


def drop(db, jobs):
    s = M.drop_set(db)
    if s["on"] and s["path"] and os.path.isdir(s["path"]) and not jobs.busy():
        units = M.waiting(s["path"])
        if units:
            web.start_drop(units)


def requests(db, jobs):
    if db.val("SELECT 1 FROM wants WHERE state NOT IN ('here','stopped') LIMIT 1"):
        web.arrivals(A.follow(db))


def komga(db, jobs):
    if A.ready(db, "komga") and not jobs.busy():
        A.tell_komga(db)
