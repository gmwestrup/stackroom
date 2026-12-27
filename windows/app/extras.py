"""Stackroom - converting, sending to an e-reader, chapters, and KOReader's place in a book."""
import hashlib
import io
import json
import mimetypes
import os
import re
import shutil
import smtplib
import ssl
import subprocess
import tempfile
import time
import zipfile
from email.message import EmailMessage

import core
import features as F
import files
import lookup
from store import AUDIO, split_authors

FROM = (".epub", ".azw3", ".mobi", ".azw", ".fb2", ".docx", ".htmlz", ".lit", ".prc", ".pdb", ".rtf", ".txt", ".pdf")
TO = ("epub", "azw3", "mobi", "pdf", "docx", "fb2", "txt")


def source(store, bid, to=""):
    fl = {f["ext"]: f for f in store.files(bid) if os.path.isfile(f["path"])}
    return next((fl[e] for e in FROM if e in fl and e != "." + to), None)


def convert(store, bid, to, job, keep=True):
    """Make another format. In a library Stackroom runs it joins the book; elsewhere it waits as a download."""
    if to not in TO + ("cbz",):
        raise RuntimeError("Stackroom can't make that format.")
    b = store.one("SELECT b.*, l.managed FROM books b JOIN libraries l ON l.id=b.lib_id WHERE b.id=?", (bid,))
    job.say(f"Converting {b['title']}")
    os.makedirs(os.path.join(store.data, "converted"), exist_ok=True)
    with tempfile.TemporaryDirectory(dir=store.data) as td:
        out = os.path.join(td, "book." + to)
        if to == "cbz":
            f = next((f for f in store.files(bid) if f["ext"] == ".cbr"), None)
            if not f:
                raise RuntimeError("Only CBR comics can be turned into CBZ.")
            F.cbr_to_cbz(b, f["path"], out)
            with zipfile.ZipFile(out) as z:
                if z.testzip() or len(z.namelist()) < 2:
                    raise RuntimeError("The new comic didn't come out right, so nothing was changed.")
        else:
            tool, f = files.calibre_tool("ebook-convert"), source(store, bid, to)
            if not tool:
                raise RuntimeError("Converting needs Calibre's converter. In Docker, use the image that ends in :full. On Windows, install Calibre; it doesn't have to be running.")
            if not f:
                raise RuntimeError("This book has no format that can be converted.")
            src = os.path.join(td, "src" + f["ext"])
            shutil.copyfile(f["path"], src)
            env = {**os.environ, "CALIBRE_CONFIG_DIRECTORY": os.path.join(store.data, "calibre-tools"), "QTWEBENGINE_DISABLE_SANDBOX": "1", "QT_QPA_PLATFORM": "offscreen"}
            env.pop("PYTHONPATH", None)
            p = subprocess.Popen([tool, src, out], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="ignore", env=env, **files.quiet())
            tail = []
            try:
                for line in p.stdout:
                    tail = (tail + [line.strip()])[-15:]
                    if job.stop:
                        p.kill()
                    m = re.match(r"(\d+)% (.*)", line)
                    if m:
                        job.total, job.done, job.msg = 100, int(m.group(1)), f"Converting {b['title']}"
            finally:
                p.wait()
            job.check()
            if p.returncode or not os.path.exists(out):
                why = next((t for t in reversed(tail) if "DRM" in t or "Error" in t), "")
                raise RuntimeError("This book is copy-protected, so it can't be converted." if "DRM" in why else f"The converter couldn't do it. {why[:160]}")
            if to == "epub":
                files.write_epub(out, b, F.to_jpeg(F.raw_cover(store, b), 1600) if b["cover_v"] else b"")
        if b["managed"] and keep:
            import manage
            if to == "cbz":
                manage.put_file(store, bid, out, ".cbz", f"Converted {b['title']} to CBZ")
                drop_cbr(store, bid)
            else:
                manage.put_file(store, bid, out, "." + to, f"Added {to.upper()} of {b['title']}")
            return f"{b['title']} now comes as {to.upper()} too"
        dst = os.path.join(store.data, "converted", f"{bid}.{to}")
        shutil.move(out, dst)
        for old in os.scandir(os.path.dirname(dst)):              # converted copies are kept for a week
            if time.time() - old.stat().st_mtime > 7 * 86400:
                os.remove(old.path)
    return f"The {to.upper()} of {b['title']} is ready to download"


def drop_cbr(store, bid):
    """The CBZ took over: the CBR moves to the trash folder."""
    b = store.one("SELECT b.title, l.path AS root FROM books b JOIN libraries l ON l.id=b.lib_id WHERE b.id=?", (bid,))
    f = store.one("SELECT * FROM files WHERE book_id=? AND ext='.cbr'", (bid,))
    import manage
    t = os.path.join(b["root"], F.TRASH, time.strftime("%Y-%m-%d_%H%M%S"), os.path.relpath(f["path"], b["root"]))
    os.makedirs(os.path.dirname(t), exist_ok=True)
    os.rename(f["path"], t)
    with store.tx() as c:
        c.execute("DELETE FROM files WHERE id=?", (f["id"],))
        manage.refresh_formats(c, bid)


def fresh_epub(store, b, path):
    """The EPUB with today's details in it, for a download. The file on disk stays as it is."""
    try:
        with tempfile.TemporaryDirectory(dir=store.data) as td:
            t = os.path.join(td, "book.epub")
            shutil.copyfile(path, t)
            files.write_epub(t, b, F.to_jpeg(F.raw_cover(store, b), 1600) if b["cover_v"] else b"")
            with open(t, "rb") as fh:
                return fh.read()
    except Exception:
        return None


# ---------------------------------------------------------------------------
# E-readers
# ---------------------------------------------------------------------------
def mail_set(store):
    try:
        return {"host": "", "port": 587, "user": "", "from": "", **json.loads(store.setting("mail") or "{}")}
    except ValueError:
        return {"host": "", "port": 587, "user": "", "from": ""}


def post(store, to, subject, text, name="", data=b"", mime="application/octet-stream"):
    s, pw = mail_set(store), store.setting("mail_pass")
    if not s["host"] or not (s["from"] or s["user"]):
        raise ValueError("Set up outgoing mail under Settings first.")
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = s["from"] or s["user"], to, subject
    m.set_content(text)
    if data:
        a, b = mime.split("/", 1)
        m.add_attachment(data, maintype=a, subtype=b, filename=name)
    try:
        port, ctx = int(s["port"]), ssl.create_default_context()
        with (smtplib.SMTP_SSL(s["host"], port, timeout=90, context=ctx) if port == 465 else smtplib.SMTP(s["host"], port, timeout=90)) as c:
            if port != 465:
                c.ehlo()
                if c.has_extn("starttls"):
                    c.starttls(context=ctx)
                    c.ehlo()
                elif pw:
                    raise ValueError("That mail server offers no encryption, so the password was not sent.")
            if pw:
                c.login(s["user"], pw)
            c.send_message(m)
    except smtplib.SMTPAuthenticationError:
        raise ValueError("The mail server refused the user name or password. Gmail and Outlook need an app password here.")
    except smtplib.SMTPResponseException as e:
        raise ValueError(f"The mail server said no: {e.smtp_error.decode('utf-8', 'ignore')[:200]}")
    except (OSError, smtplib.SMTPException) as e:
        raise ValueError(f"Couldn't reach the mail server ({e}).")


def send(store, ids, to, job):
    job.start(len(ids), "Sending")
    n, bad = 0, []
    for bid in ids:
        b = store.one("SELECT * FROM books WHERE id=? AND status='ok'", (bid,))
        f = next((x for e in (".epub", ".pdf", ".docx", ".txt", ".rtf") for x in store.files(bid) if x["ext"] == e and os.path.isfile(x["path"])), None) if b else None
        try:
            if not b:
                continue
            data, ext = b"", ""
            if f:
                ext = f["ext"]
                data = ext == ".epub" and fresh_epub(store, b, f["path"]) or open(f["path"], "rb").read()
            elif source(store, bid, "epub") and files.calibre_tool("ebook-convert"):
                convert(store, bid, "epub", job, keep=False)
                p, ext = os.path.join(store.data, "converted", f"{bid}.epub"), ".epub"
                data = open(p, "rb").read()
            else:
                raise ValueError("no format an e-reader takes by email (EPUB or PDF)")
            if len(data) > 50_000_000:
                raise ValueError(f"{len(data) / 1e6:.0f} MB is too large to email")
            job.say(f"Sending {b['title']}")
            name = core.sanitize(" - ".join([b["title"], *split_authors(b["author"])[:1]])) + ext
            post(store, to, b["title"], "Sent from Stackroom.", name, data, mimetypes.guess_type(name)[0] or "application/octet-stream")
            n += 1
        except ValueError as e:
            if len(ids) == 1:
                raise RuntimeError(str(e))
            bad.append(b["title"])
            job.log(f"{b['title']}: {e}")
        job.step()
    return f"{n:,} sent to {to}" + (f", {len(bad)} not (see details)" if bad else "")


# ---------------------------------------------------------------------------
# Chapters
# ---------------------------------------------------------------------------
def chapters(store, bid):
    r = store.one("SELECT * FROM chapters WHERE book_id=?", (bid,))
    if r:
        return {"source": r["src"], "chapters": json.loads(r["data"])}
    fl = [f for f in store.files(bid) if f["ext"] in AUDIO and os.path.isfile(f["path"])]
    out, src = [], ""
    if len(fl) == 1:
        try:
            p = subprocess.run(["ffprobe", "-v", "error", "-show_chapters", "-of", "json", fl[0]["path"]], capture_output=True, timeout=60, **files.quiet())
            out = [{"t": (c.get("tags") or {}).get("title") or f"Chapter {i}", "s": round(float(c["start_time"]), 2)}
                   for i, c in enumerate(json.loads(p.stdout or b"{}").get("chapters", []), 1)]
            src = "The file" if len(out) > 1 else ""
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        if len(out) < 2:
            out = []
            try:
                with open(os.path.join(os.path.dirname(fl[0]["path"]), "metadata.json"), encoding="utf-8") as fh:
                    out = [{"t": c.get("title") or f"Chapter {i}", "s": float(c.get("start") or 0)} for i, c in enumerate(json.load(fh).get("chapters") or [], 1)]
                src = "Audiobookshelf" if out else ""
            except (OSError, ValueError, AttributeError, TypeError):
                pass
        if out:
            keep_chapters(store, bid, src, out)
    return {"source": src, "chapters": out, "one": len(fl) == 1}


def keep_chapters(store, bid, src, out):
    with store.tx() as c:
        c.execute("INSERT OR REPLACE INTO chapters VALUES(?,?,?)", (bid, src, json.dumps(out)))


def find_chapters(store, bid):
    b = store.one("SELECT * FROM books WHERE id=?", (bid,))
    fl = [f for f in store.files(bid) if f["ext"] in AUDIO]
    if len(fl) != 1:
        raise ValueError("This book comes in separate files, and those are its chapters.")
    if not b["asin"]:
        raise ValueError("Look the book up first: chapters are found by its Audible number (ASIN).")
    try:
        r = lookup.chapters(b["asin"], store.setting("region"))
    except lookup.SourceDown as e:
        raise ConnectionError(f"The chapter service {e}") from e
    if not r:
        raise ValueError("Audible has no chapter list for this book.")
    d, off = b["duration"] or 0, 0.0
    if d and r["length"] and abs(d - r["length"]) > 5:
        if abs(d - (r["length"] - r["intro"])) <= 5:              # a file without Audible's spoken intro
            off = r["intro"]
        elif abs(d - r["length"]) > max(30, d * 0.005):
            raise ValueError(f"Audible's edition is {abs(d - r['length']) / 60:.0f} minutes {'longer' if r['length'] > d else 'shorter'} than your file, so its chapters wouldn't line up.")
    out = [{"t": c["t"], "s": max(0, round(c["s"] - off, 2))} for c in r["chapters"]]
    keep_chapters(store, bid, "Audible", out)
    return {"source": "Audible", "chapters": out}


# ---------------------------------------------------------------------------
# KOReader
# ---------------------------------------------------------------------------
def ko_hash(data):
    """KOReader knows a book by a few samples of its file."""
    h = hashlib.md5()
    fh = io.BytesIO(data) if isinstance(data, bytes) else open(data, "rb")
    with fh:
        for i in range(-1, 11):
            fh.seek(1024 << (2 * i) if i >= 0 else 256)
            s = fh.read(1024)
            if not s:
                break
            h.update(s)
    return h.hexdigest()


def remember(store, bid, name, data):
    try:
        ks = [ko_hash(data), hashlib.md5(name.encode()).hexdigest()]
    except OSError:
        return
    with store.tx() as c:
        c.executemany("INSERT OR REPLACE INTO docs VALUES(?,?)", [(k, bid) for k in ks])
