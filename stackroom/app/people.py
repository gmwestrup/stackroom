"""Stackroom - people: who may sign in, and what each of them may do."""
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time

RIGHTS = {"download": "Download files, use reading apps and send to an e-reader",
          "upload": "Add books and new formats",
          "edit": "Edit details, look books up and save them into the files",
          "remove": "Remove books and clean up duplicates",
          "request": "Ask for new books",
          "admin": "Admin: everything, including libraries, settings and people"}
ALL = frozenset(RIGHTS)
OPEN = {"id": 0, "name": "", "rights": ALL, "libs": None}

# What each address needs. The first match counts; anything not listed is for admins only.
ANY = ""
RULES = [(m, re.compile(rf"(?:{p})\Z"), need) for m, p, need in (
    ("GET", r"/|/static/.*|/cover/\d+", ANY),
    ("GET", r"/api/(?:me|summary|books|authors|series|upnext|shelves)", ANY),
    ("GET", r"/api/book/\d+(?:/(?:epub|pages|chapters))?", ANY),
    ("GET", r"/(?:read/\d+/.*|page/\d+/\d+|listen/\d+|view/\d+)", ANY),
    ("POST", r"/api/(?:me|mark|fav|logout|shelves(?:/\d+)?)", ANY),
    ("POST", r"/api/book/\d+/progress", ANY),
    ("GET", r"/file/\d+|/opds.*|/api/book/\d+/zip|/converted/.*", "download"),
    ("GET", r"/api/devices", "download"),
    ("POST", r"/api/(?:send|devices)", "download"),
    ("POST", r"/api/upload|/api/libraries/\d+/upload|/api/book/\d+/file", "upload"),
    ("GET", r"/api/places", "upload"),
    ("POST", r"/api/convert", "edit"),
    ("GET", r"/api/(?:fixups|author-groups|history|sources/test)|/api/book/\d+/lookup", "edit"),
    ("POST", r"/api/(?:edit|fixups/\w+|authors/\w+|undo/\d+|run/(?:metadata|cleanup|save))|/api/book/\d+/(?:cover|chapters)", "edit"),
    ("GET", r"/api/dupes", "remove"),
    ("POST", r"/api/(?:remove|dupes/\w+|run/dupes)", "remove"),
    ("GET", r"/api/get(?:/\w+)?", "request"),
    ("POST", r"/api/get(?:/\w+)*", "request"),
    ("GET", r"/api/jobs", ("edit", "upload", "remove")),
    ("POST", r"/api/jobs/\d+/stop", ("edit", "upload", "remove")))]


def needs(method, path):
    m = "GET" if method == "HEAD" else method
    for how, rx, need in RULES:
        if how == m and rx.match(path):
            return need
    return "admin"


def may(user, need):
    r = user["rights"]
    return need == ANY or "admin" in r or (bool(r & set(need)) if isinstance(need, tuple) else need in r)


# ---------------------------------------------------------------------------
# Passwords
# ---------------------------------------------------------------------------
def scramble(pw, salt=None):
    salt = salt or secrets.token_bytes(16)
    return salt.hex() + ":" + hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1).hex()


def right(pw, saved):
    try:
        return hmac.compare_digest(scramble(pw, bytes.fromhex(saved.split(":")[0])), saved)
    except (ValueError, AttributeError):
        return False


def ko_key(pw):
    return hashlib.md5(pw.encode()).hexdigest()          # what KOReader sends instead of the password


class People:
    def __init__(self, store):
        self.s = store
        self.ok, self.lock, self.rows = {}, threading.Lock(), None

    def all(self):
        if self.rows is None:
            self.rows = [dict(r) for r in self.s.all("SELECT * FROM users ORDER BY name COLLATE NOCASE")]
        return self.rows

    def on(self):
        """True once somebody has an account."""
        return bool(self.all())

    def view(self, r):
        rights = frozenset(json.loads(r["rights"] or "[]"))
        return {"id": r["id"], "name": r["name"], "rights": ALL if "admin" in rights else rights,
                "libs": None if "admin" in rights or not r["libs"] else json.loads(r["libs"])}

    def get(self, uid):
        r = next((r for r in self.all() if r["id"] == uid), None)
        return r and not r["off"] and self.view(r) or None

    def tag(self, uid, secret):
        """Goes in the sign-in cookie: a new password signs every device out."""
        r = next((r for r in self.all() if r["id"] == uid), None)
        return hmac.new(secret, f"{uid}:{r['pw']}".encode(), "sha256").hexdigest() if r else ""

    def check(self, name, pw, ko=False):
        """Name and password, or KOReader's key. Remembered for ten minutes, because checking is slow on purpose."""
        r = next((r for r in self.all() if r["name"].lower() == (name or "").strip().lower()), None)
        if not r or r["off"] or not pw:
            scramble(pw or "x", b"0" * 16)                 # a wrong name takes as long as a wrong password
            return None
        k = hashlib.sha256(f"{r['id']}|{r['pw']}|{ko}|{pw}".encode()).digest()
        if self.ok.get(k, 0) > time.time():
            return self.view(r)
        if right(pw, r["ko"] if ko else r["pw"]):
            with self.lock:
                if len(self.ok) > 500:
                    self.ok.clear()
                self.ok[k] = time.time() + 600
            return self.view(r)
        return None

    # -- changes --------------------------------------------------------------
    def save(self, j, uid=None):
        name = (j.get("name") or "").strip()
        rights = [r for r in RIGHTS if r in (j.get("rights") or [])]
        libs = j.get("libs")
        old = next((dict(r) for r in self.all() if r["id"] == uid), None) if uid else None
        if uid and not old:
            raise ValueError("That person is no longer here.")
        if not re.fullmatch(r"[^\s:/\\<>\"']{1,40}(?: [^\s:/\\<>\"']{1,40}){0,3}", name):
            raise ValueError("Give a name of letters or numbers.")
        if any(r["name"].lower() == name.lower() and r["id"] != uid for r in self.all()):
            raise ValueError(f"There is already someone called {name}.")
        pw = j.get("password") or ""
        if (not old or pw) and len(pw) < 6:
            raise ValueError("The password needs at least 6 characters.")
        off = int(bool(j.get("off")))
        if not self.on():
            rights = ["admin"]                                      # somebody has to hold the keys
        admins = [r["id"] for r in self.all() if "admin" in (r["rights"] or "") and not r["off"]]
        if old and old["id"] in admins and len(admins) == 1 and ("admin" not in rights or off):
            raise ValueError("This is the only admin. Make someone else an admin first.")
        first = not self.on()
        with self.s.tx() as c:
            v = (name, json.dumps(rights), json.dumps([int(x) for x in libs]) if libs is not None and "admin" not in rights else "", off)
            if old:
                c.execute("UPDATE users SET name=?, rights=?, libs=?, off=? WHERE id=?", (*v, uid))
            else:
                uid = c.execute("INSERT INTO users(name,rights,libs,off,ts) VALUES(?,?,?,?,?)", (*v, time.time())).lastrowid
            if pw:
                c.execute("UPDATE users SET pw=?, ko=? WHERE id=?", (scramble(pw), scramble(ko_key(pw)), uid))
            if first:                                               # what was read before there were accounts belongs to them
                for t in ("progress", "favs", "kosync"):
                    c.execute(f"UPDATE OR IGNORE {t} SET user=? WHERE user=0", (uid,))
                c.execute("UPDATE shelves SET user=? WHERE user=0", (uid,))
        self.rows = None
        return uid

    def remove(self, uid):
        admins = [r["id"] for r in self.all() if "admin" in (r["rights"] or "") and not r["off"]]
        if admins == [uid] and len(self.all()) > 1:
            raise ValueError("This is the only admin. Make someone else an admin first.")
        last = len(self.all()) == 1
        with self.s.tx() as c:
            for t in ("progress", "favs", "kosync"):
                if last:                                            # back to one shared library without sign-in
                    c.execute(f"UPDATE OR IGNORE {t} SET user=0 WHERE user=?", (uid,))
                c.execute(f"DELETE FROM {t} WHERE user=?", (uid,))
            if last:
                c.execute("UPDATE shelves SET user=0 WHERE user=?", (uid,))
            else:
                c.execute("DELETE FROM shelf_books WHERE shelf_id IN (SELECT id FROM shelves WHERE user=? AND shared=0)", (uid,))
                c.execute("DELETE FROM shelves WHERE user=? AND shared=0", (uid,))
            c.execute("DELETE FROM users WHERE id=?", (uid,))
        self.rows = None

    def password(self, uid, old, new):
        r = next((r for r in self.all() if r["id"] == uid), None)
        if not r or not right(old or "", r["pw"]):
            raise ValueError("The current password isn't right.")
        if len(new or "") < 6:
            raise ValueError("The new password needs at least 6 characters.")
        with self.s.tx() as c:
            c.execute("UPDATE users SET pw=?, ko=? WHERE id=?", (scramble(new), scramble(ko_key(new)), uid))
        self.rows = None
