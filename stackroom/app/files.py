"""Stackroom - saving details and covers into the book files themselves.

A file is never changed in place. A copy next to it gets the new details, is checked
(does it still open, is it as long, are all pages there), and only then takes the old
file's place. What the file said before is kept, so History can put it back.
"""
import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import threading
import time
import zipfile
from xml.dom import minidom

import core
import enrich
from store import AUDIO, lang_code, split_authors

DC = "http://purl.org/dc/elements/1.1/"
OPFNS = "http://www.idpf.org/2007/opf"
KINDLE = (".mobi", ".azw3", ".azw", ".prc", ".fb2", ".docx", ".rtf", ".lit", ".lrf", ".pdb", ".htmlz")
TAGGED = (".mp3", ".m4b", ".m4a", ".mp4", ".flac", ".ogg", ".oga", ".opus")
SIDE = ("metadata.opf", "metadata.json")
KEEP_BYTES = 3 * 1024 ** 3


class CantSave(Exception):
    """This file can't hold details; the reason is for people to read."""


# ---------------------------------------------------------------------------
# Undo: what a file said before
# ---------------------------------------------------------------------------
class Before:
    """One zip per batch: old details and old covers, each picture stored once."""

    def __init__(self, store, batch):
        d = os.path.join(store.data, "undo")
        os.makedirs(d, exist_ok=True)
        self.path = os.path.join(d, f"{batch}.zip")
        self.z = zipfile.ZipFile(self.path, "a", zipfile.ZIP_DEFLATED)
        self.items, self.have = [], set()

    def blob(self, data):
        if data is None:
            return None
        h = hashlib.sha1(data).hexdigest()
        if h not in self.have:
            self.have.add(h)
            self.z.writestr("b/" + h, data)
        return h

    def note(self, book, path, how, was, size):
        self.items.append({"book": book, "path": path, "how": how, "was": was, "size": size})

    def close(self):
        self.z.writestr("items.json", json.dumps(self.items))
        self.z.close()


def prune(store):
    """Old undo information makes way once it takes more than 3 GB."""
    d = os.path.join(store.data, "undo")
    fs = sorted((os.path.getmtime(p), os.path.getsize(p), p) for p in (os.path.join(d, f) for f in os.listdir(d)))
    total = sum(s for _, s, _ in fs)
    for _, s, p in fs[:-1]:
        if total <= KEEP_BYTES:
            break
        os.remove(p)
        total -= s


def put_back(store, c, batch):
    p = os.path.join(store.data, "undo", f"{batch}.zip")
    if not os.path.exists(p):
        raise ValueError("The details from before this change are no longer kept (only the newest 3 GB are).")
    with zipfile.ZipFile(p) as z:
        items = json.loads(z.read("items.json"))
        get = lambda h: None if h is None else z.read("b/" + h)
        books = set()
        for it in reversed(items):
            path, how, was = it["path"], it["how"], it["was"]
            row = c.execute("SELECT path FROM files WHERE book_id=? AND path=?", (it["book"], path)).fetchone()
            books.add(it["book"])
            try:
                if how == "side":
                    if was is None:
                        if os.path.exists(path):
                            os.remove(path)
                    else:
                        write_small(path, get(was))
                    continue
                if not os.path.exists(path) or os.path.getsize(path) != it["size"]:
                    continue                                   # replaced since: not ours to change any more
                if how == "zip":
                    swap(path, lambda t: patch_zip(t, {k: get(v) for k, v in was.items()}))
                elif how == "pdf":
                    def cut(t):
                        with open(t, "r+b") as fh:
                            fh.truncate(was)
                    swap(path, cut)
                elif how == "whole":
                    swap(path, lambda t: write_small(t, get(was)))
                elif how == "tags":
                    swap(path, lambda t: load_tags(t, was, get))
                if row:
                    c.execute("UPDATE files SET size=? WHERE book_id=? AND path=?", (os.path.getsize(path), it["book"], path))
            except Exception as e:
                print("undo:", path, e, flush=True)
        for b in books:
            c.execute("UPDATE books SET dirty=?, size=(SELECT COALESCE(SUM(size),0) FROM files WHERE book_id=?) WHERE id=?", (time.time(), b, b))


# ---------------------------------------------------------------------------
# Safe replacing
# ---------------------------------------------------------------------------
def like_parent(path):
    """In Docker Stackroom runs as root: what it makes should belong to whoever owns the folder it is in."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        try:
            st = os.stat(os.path.dirname(path))
            if os.stat(path).st_uid == 0 and st.st_uid:
                os.chown(path, st.st_uid, st.st_gid)
        except OSError:
            pass


def make_dirs(d):
    """os.makedirs, with every new folder owned like the one above it."""
    new = []
    while d and not os.path.isdir(d):
        new.append(d)
        d = os.path.dirname(d)
    for x in reversed(new):
        os.makedirs(x, exist_ok=True)
        like_parent(x)


def write_small(path, data):
    t = path + ".part"
    with open(t, "wb") as fh:
        fh.write(data)
    os.replace(t, path)
    like_parent(path)


def swap(path, change, check=None):
    """Copy, change the copy, check the copy, put it in the original's place."""
    st = os.stat(path)
    d, n = os.path.split(path)
    if shutil.disk_usage(d or ".").free < st.st_size + 50_000_000:
        raise CantSave("not enough free space to do this safely")
    tmp = os.path.join(d, f".stackroom-{os.getpid()}-{threading.get_ident()}{os.path.splitext(n)[1]}")
    try:
        shutil.copyfile(path, tmp)
        out = change(tmp)
        if check:
            check(tmp)
        try:
            shutil.copymode(path, tmp)
            if hasattr(os, "chown"):
                os.chown(tmp, st.st_uid, st.st_gid)
        except OSError:
            pass
        os.replace(tmp, path)
        return out
    except PermissionError as e:
        raise CantSave("the file is read-only, or open in another program") from e
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def patch_zip(path, new):
    """Replace, add (bytes) or take out (None) entries. Returns what was there before."""
    with zipfile.ZipFile(path) as z:
        infos, names = z.infolist(), set(z.namelist())
        old = {k: (z.read(k) if k in names else None) for k in new}
        if not any(k in names for k in new):                   # only additions: nothing else has to be touched
            z.close()
            with zipfile.ZipFile(path, "a") as za:
                for k, v in new.items():
                    if v is not None:
                        za.writestr(k, v, zipfile.ZIP_DEFLATED)
            return old
        tmp = path + ".z"
        try:
            with zipfile.ZipFile(tmp, "w") as zo:
                done = set()
                for i in infos:
                    if i.filename in new:
                        if new[i.filename] is not None and i.filename not in done:
                            zo.writestr(i, new[i.filename])
                            done.add(i.filename)
                        continue
                    if i.flag_bits & 1:
                        raise CantSave("it is locked with a password")
                    with z.open(i) as a, zo.open(i, "w") as b:
                        shutil.copyfileobj(a, b, 1 << 20)
                for k, v in new.items():
                    if v is not None and k not in done and k not in names:
                        zo.writestr(k, v, zipfile.ZIP_DEFLATED)
            z.close()
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
    return old


# ---------------------------------------------------------------------------
# EPUB, and Calibre's metadata.opf
# ---------------------------------------------------------------------------
def _kids(n):
    return [x for x in n.childNodes if x.nodeType == 1]


def _local(n):
    return n.tagName.split(":")[-1]


def patch_opf(xml, b, cover=None):
    """Put our details in an OPF and leave everything else in it alone.
    cover: (href, media type) of a picture to add when the book has none."""
    doc = minidom.parseString(xml)
    pkg = doc.documentElement
    md = next((x for x in _kids(pkg) if _local(x) == "metadata"), None)
    if md is None:
        raise CantSave("its details section is missing")
    inner = next((x for x in _kids(md) if _local(x) == "dc-metadata"), None)      # very old files
    box = inner if inner is not None else md
    v3 = (pkg.getAttribute("version") or "2").startswith("3")
    pre = pkg.tagName.split(":")[0] + ":" if ":" in pkg.tagName else ""
    has = lambda name: any(e.hasAttribute(name) for e in (pkg, md, box))
    if not has("xmlns:dc"):
        md.setAttribute("xmlns:dc", DC)
    if not has("xmlns:opf"):
        md.setAttribute("xmlns:opf", OPFNS)
    dc = lambda t: [x for x in _kids(box) if _local(x) == t and x.tagName != "meta"]
    metas = lambda: [x for x in _kids(md) + (_kids(inner) if inner is not None else []) if _local(x) == "meta"]

    def drop(n):
        i = n.getAttribute("id")
        for m in metas() if i else []:
            if m.getAttribute("refines") == "#" + i:
                m.parentNode.removeChild(m)
        if n.nextSibling is not None and n.nextSibling.nodeType == 3 and not n.nextSibling.data.strip():
            n.parentNode.removeChild(n.nextSibling)
        n.parentNode.removeChild(n)

    def text(n, v):
        while n.firstChild:
            n.removeChild(n.firstChild)
        n.appendChild(doc.createTextNode(v))

    def add(tag, v, before=None, where=None, **at):
        n = doc.createElement(tag)
        for k, x in at.items():
            n.setAttribute(k.replace("__", ":").replace("_", "-") if k != "id" else k, x)
        if v:
            n.appendChild(doc.createTextNode(v))
        w = where if where is not None else box
        w.insertBefore(n, before)
        w.insertBefore(doc.createTextNode("\n    "), before)
        return n

    def meta(name, content):
        n = doc.createElement(pre + "meta")
        n.setAttribute("name", name)
        n.setAttribute("content", content)
        md.appendChild(n)
        md.appendChild(doc.createTextNode("\n    "))

    def refine(i, prop, v, **at):
        n = doc.createElement(pre + "meta")
        n.setAttribute("refines", "#" + i)
        n.setAttribute("property", prop)
        for k, x in at.items():
            n.setAttribute(k, x)
        n.appendChild(doc.createTextNode(v))
        md.appendChild(n)
        md.appendChild(doc.createTextNode("\n    "))
    g = lambda k: (b[k] or "").strip()
    # title
    t = dc("title")
    main = next((x for x in t if any(m.getAttribute("refines") == "#" + (x.getAttribute("id") or "?") and m.getAttribute("property") == "title-type"
                                     and "".join(c.data for c in m.childNodes if c.nodeType == 3).strip() == "main" for m in metas())), t[0] if t else None)
    if main is not None:
        text(main, g("title"))
    else:
        add("dc:title", g("title"), box.firstChild)
    # authors: ours replace the book's, translators and illustrators stay
    if g("author"):
        def role(n):
            r = n.getAttribute("opf:role") or n.getAttribute("role")
            i = n.getAttribute("id")
            return r or next(("".join(c.data for c in m.childNodes if c.nodeType == 3).strip() for m in metas()
                              if i and m.getAttribute("refines") == "#" + i and m.getAttribute("property") == "role"), "aut")
        old = [x for x in dc("creator") if role(x) == "aut"]
        spot = old[-1].nextSibling if old else None
        from names import author_sort
        for n, a in enumerate(split_authors(g("author")), 1):
            if v3:
                add("dc:creator", a, spot, id=f"stackroom-aut{n}")
            else:
                add("dc:creator", a, spot, **{"opf__role": "aut", "opf__file_as": author_sort(a)})
        for x in old:
            drop(x)
        if v3:
            for n, a in enumerate(split_authors(g("author")), 1):
                for m in metas():
                    if m.getAttribute("refines") == f"#stackroom-aut{n}":
                        md.removeChild(m)
                refine(f"stackroom-aut{n}", "role", "aut", scheme="marc:relators")
                refine(f"stackroom-aut{n}", "file-as", author_sort(a))
    for k, tag, v in (("publisher", "publisher", g("publisher")), ("description", "description", g("description")),
                      ("language", "language", lang_code(g("language")))):
        have = dc(tag)
        if v and have:
            if k != "language" or lang_code(core_lang(have[0])) != v:       # en-GB is English too: leave it
                text(have[0], v)
        elif v:
            add("dc:" + tag, v)
    if g("year"):
        have = [x for x in dc("date") if (x.getAttribute("opf:event") or "publication") == "publication"]
        if have and not _text(have[0]).startswith(g("year")):
            text(have[0], g("year"))
        elif not have:
            add("dc:date", g("year"))
    if g("tags"):
        for x in dc("subject"):
            drop(x)
        for s in dict.fromkeys(x.strip() for x in g("tags").split(",") if x.strip()):
            add("dc:subject", s)
    # the unique identifier is never touched: fonts can be locked to it
    uid = pkg.getAttribute("unique-identifier")
    for k, scheme in (("isbn", "ISBN"), ("asin", "ASIN")):
        if not g(k):
            continue
        same = [x for x in dc("identifier") if x.getAttribute("opf:scheme").upper() == scheme or _text(x).lower().startswith(f"urn:{k}:")]
        if any(re.sub(r"(?i)^urn:\w+:|-", "", _text(x)) == g(k) for x in same):
            continue
        free = next((x for x in same if x.getAttribute("id") != uid or not uid), None)
        val = f"urn:{k}:{g(k)}" if v3 else g(k)
        if free is not None:
            text(free, val)
        else:
            add("dc:identifier", val, **({} if v3 else {"opf__scheme": scheme}))
    # series: the way Calibre writes it, which nearly every reader knows, plus the EPUB 3 way
    for m in metas():
        if m.getAttribute("name") in ("calibre:series", "calibre:series_index", "stackroom:subtitle"):
            m.parentNode.removeChild(m)
    for m in [m for m in metas() if m.getAttribute("property") == "belongs-to-collection"]:
        drop(m)
    if g("series"):
        meta("calibre:series", g("series"))
        no = re.match(r"\d+(?:\.\d+)?", g("series_index"))
        if no:
            meta("calibre:series_index", no.group(0))
        if v3:
            n = doc.createElement(pre + "meta")
            n.setAttribute("property", "belongs-to-collection")
            n.setAttribute("id", "stackroom-series")
            n.appendChild(doc.createTextNode(g("series")))
            md.appendChild(n)
            refine("stackroom-series", "collection-type", "series")
            if no:
                refine("stackroom-series", "group-position", no.group(0))
    if g("subtitle"):
        meta("stackroom:subtitle", g("subtitle"))
    if v3:
        for m in metas():
            if m.getAttribute("property") == "dcterms:modified":
                text(m, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    if cover:
        man = next((x for x in _kids(pkg) if _local(x) == "manifest"), None)
        if man is not None:
            i = doc.createElement(pre + "item")
            for k, v in (("id", "stackroom-cover"), ("href", cover[0]), ("media-type", cover[1])):
                i.setAttribute(k, v)
            if v3:
                i.setAttribute("properties", "cover-image")
            man.appendChild(i)
            for m in metas():
                if m.getAttribute("name") == "cover":
                    m.parentNode.removeChild(m)
            meta("cover", "stackroom-cover")
    out = doc.toxml("utf-8")
    minidom.parseString(out)
    return out


def _text(n):
    return "".join(c.data for c in n.childNodes if c.nodeType in (3, 4)).strip()


def core_lang(n):
    from store import language
    return language(_text(n))


def opf_name(z):
    c = minidom.parseString(z.read("META-INF/container.xml"))
    for r in c.getElementsByTagName("*"):
        if _local(r) == "rootfile":
            return r.getAttribute("full-path")
    raise CantSave("this EPUB has no contents file")


def epub_cover(z, opf, xml):
    """Name of the cover picture inside, or ''."""
    import posixpath
    import urllib.parse
    doc = minidom.parseString(xml)
    items = [x for x in doc.getElementsByTagName("*") if _local(x) == "item"]
    want = next((m.getAttribute("content") for m in doc.getElementsByTagName("*") if _local(m) == "meta" and m.getAttribute("name") == "cover"), "")
    it = next((i for i in items if "cover-image" in i.getAttribute("properties").split()), None) or \
        next((i for i in items if want and want in (i.getAttribute("id"), i.getAttribute("href"))), None)
    if it is None or not it.getAttribute("media-type").startswith("image/"):
        return ""
    n = posixpath.normpath(posixpath.join(posixpath.dirname(opf), urllib.parse.unquote(it.getAttribute("href"))))
    return n if n in z.namelist() else ""


def as_format(jpg, ext):
    if ext in (".jpg", ".jpeg"):
        return jpg
    from PIL import Image
    o = io.BytesIO()
    Image.open(io.BytesIO(jpg)).convert("RGB").save(o, {".png": "PNG", ".gif": "GIF", ".webp": "WEBP"}.get(ext, "JPEG"))
    return o.getvalue()


def epub_changes(path, b, jpg):
    import posixpath
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        if "META-INF/rights.xml" in names or "META-INF/sinf.xml" in names:
            raise CantSave("this EPUB is copy-protected, so it was left alone")
        opf = opf_name(z)
        xml = z.read(opf)
        new, extra = {}, None
        if jpg:
            n = epub_cover(z, opf, xml)
            if n:
                new[n] = as_format(jpg, posixpath.splitext(n)[1].lower())
            else:
                n = posixpath.join(posixpath.dirname(opf), "stackroom-cover.jpg")
                new[n] = jpg
                extra = ("stackroom-cover.jpg", "image/jpeg")
        new[opf] = patch_opf(xml, b, extra)
        if new[opf] == xml:
            new.pop(opf)
    return new


def write_epub(path, b, jpg=b""):
    """Change this very file (use swap for one that matters)."""
    old = patch_zip(path, epub_changes(path, b, jpg))
    with zipfile.ZipFile(path) as z:
        if z.testzip():
            raise CantSave("the new copy didn't come out right")
    return old


# ---------------------------------------------------------------------------
# Comics
# ---------------------------------------------------------------------------
def patch_comicinfo(xml, b):
    edits = json.loads(b["edits"] or "{}")
    doc = minidom.parseString(xml) if xml else minidom.parseString(b"<ComicInfo></ComicInfo>")
    root = doc.documentElement
    mag = b["kind"] == "magazine"
    t = b["title"] or ""
    t = re.sub(r"^.{1,150}? (?:#[^\s:]+|v\d+)(?::\s*|$)", "", t) if not mag else t      # "Hero #4: The Fall" -> "The Fall"
    t = "" if t == (b["series"] or "") and not mag else t
    v = {"Title": t, "Series": b["series"], "Number": "" if mag else b["series_index"], "Year": b["year"], "Publisher": b["publisher"],
         "Genre": b["tags"], "Summary": b["description"], "LanguageISO": lang_code(b["language"])}
    m = re.fullmatch(r"\d{4}(\d\d)(\d\d)?", b["series_index"] or "") if mag else None
    if m and int(m.group(1)):
        v["Month"] = str(int(m.group(1)))
        if m.group(2):
            v["Day"] = str(int(m.group(2)))
    if mag:
        v["Format"] = "Magazine"
    have = {_local(x): x for x in _kids(root)}
    if "author" in edits or not ({"Writer", "Penciller"} & set(have)):       # writer and artist are one field here: don't mix them up
        v["Writer"] = ", ".join(split_authors(b["author"]))
    pages = have.get("Pages")
    for k, x in v.items():
        if not x:
            continue
        n = have.get(k)
        if n is None:
            n = doc.createElement(k)
            root.insertBefore(n, pages)
        while n.firstChild:
            n.removeChild(n.firstChild)
        n.appendChild(doc.createTextNode(str(x)))
    return doc.toxml("utf-8")


# ---------------------------------------------------------------------------
# Audio
# ---------------------------------------------------------------------------
def dump_tags(path, keep, cover=True):
    """Everything the tags say, in a form that can be put back. A cover that isn't going
    to change is only named, not stored: 60 parts would mean 60 copies of it."""
    from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm
    ext = os.path.splitext(path)[1].lower()
    b64 = lambda x: base64.b64encode(x).decode()
    if ext in (".m4b", ".m4a", ".mp4"):
        out = []
        for k, v in (MP4(path).tags or {}).items():
            if k == "covr" and not cover:
                continue
            vs = []
            for x in v if isinstance(v, list) else [v]:
                if isinstance(x, MP4Cover):
                    vs.append(["cover", keep(bytes(x)), int(x.imageformat)])
                elif isinstance(x, MP4FreeForm):
                    vs.append(["free", b64(bytes(x)), int(x.dataformat), x.version])
                elif isinstance(x, bytes):
                    vs.append(["bytes", b64(x)])
                elif isinstance(x, tuple):
                    vs.append(["pair", list(x)])
                else:
                    vs.append(["v", x])
            out.append([k, vs, isinstance(v, list)])
        return {"f": "mp4", "t": out, "cover": cover}
    if ext == ".mp3":
        with open(path, "rb") as fh:
            h = fh.read(10)
            if h[:3] != b"ID3":
                return {"f": "id3", "t": None}
            n = (h[6] & 127) << 21 | (h[7] & 127) << 14 | (h[8] & 127) << 7 | (h[9] & 127)
            rest = [h + fh.read(n)]
        for f in core.mutagen.id3.ID3(path).getall("APIC"):
            i = next((i for i, x in enumerate(rest) if isinstance(x, bytes) and len(f.data) > 2000 and f.data in x), None)
            if i is not None:
                a, b = rest[i].split(f.data, 1)
                rest[i:i + 1] = [a, [f.data], b]
        return {"f": "id3", "t": [["t", keep(x)] if isinstance(x, bytes) else ["pic", keep(x[0])] if cover else ["same", hashlib.sha1(x[0]).hexdigest()] for x in rest]}
    f = core.mutagen.File(path)
    return {"f": "vorbis", "t": [list(x) for x in (f.tags or [])],
            "p": [keep(p.write()) for p in getattr(f, "pictures", [])] if cover else None}


def load_tags(path, was, get):
    from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm
    if was["f"] == "mp4":
        f = MP4(path)
        if f.tags is None:
            f.add_tags()
        now = f.tags.get("covr")
        f.tags.clear()
        if now and not was.get("cover", True):
            f.tags["covr"] = now
        for k, vs, many in was["t"]:
            o = []
            for x in vs:
                o.append(MP4Cover(get(x[1]), imageformat=x[2]) if x[0] == "cover" else
                         MP4FreeForm(base64.b64decode(x[1]), dataformat=x[2], version=x[3]) if x[0] == "free" else
                         base64.b64decode(x[1]) if x[0] == "bytes" else tuple(x[1]) if x[0] == "pair" else x[1])
            f.tags[k] = o if many else o[0]
        f.save()
    elif was["f"] == "id3":
        from mutagen.id3 import ID3
        pics = {hashlib.sha1(f.data).hexdigest(): f.data for f in ID3(path).getall("APIC")}
        block = b"".join(pics.get(h, b"") if how == "same" else get(h) for how, h in was["t"] or [])
        if any(how == "same" and h not in pics for how, h in was["t"] or []):
            raise CantSave("its cover changed since")
        ID3(path).delete(path, delete_v1=False)
        if block:                                             # the old tag block goes back byte for byte
            with open(path, "rb") as fh:
                body = fh.read()
            with open(path, "wb") as fh:
                fh.write(block + body)
    else:
        f = core.mutagen.File(path)
        if f.tags is None:
            f.add_tags()
        f.tags.clear()
        for k, v in was["t"]:
            f.tags.append((k, v))
        if hasattr(f, "clear_pictures") and was["p"] is not None:
            from mutagen.flac import Picture
            f.clear_pictures()
            for p in was["p"]:
                f.add_picture(Picture(get(p)))
        f.save()


GONE = {  # field you emptied -> tags to take out
    "series": (["\xa9mvn", "\xa9mvi", "----:com.apple.iTunes:SERIES", "----:com.apple.iTunes:SERIES-PART"], ["MVNM", "MVIN", "TXXX:SERIES", "TXXX:SERIES-PART", "TXXX:series", "TXXX:series-part"], ["series", "series-part", "seriespart"]),
    "series_index": (["\xa9mvi", "----:com.apple.iTunes:SERIES-PART"], ["MVIN", "TXXX:SERIES-PART", "TXXX:series-part"], ["series-part"]),
    "narrator": (["\xa9wrt", "\xa9nrt"], ["TCOM"], ["composer", "narrator"]),
    "description": (["desc", "ldes"], ["COMM"], ["description"]),
    "asin": (["----:com.apple.iTunes:ASIN"], ["TXXX:ASIN"], ["asin"]),
    "isbn": (["----:com.apple.iTunes:ISBN"], ["TXXX:ISBN"], ["isbn"]),
}


def write_audio(path, x, jpg, n, total, empty):
    """x: the engine's book. Chapter titles of multi-part books are left as they are."""
    ext = os.path.splitext(path)[1].lower()
    logs = []
    f = core.mutagen.File(path)
    if f is None:
        raise CantSave("this audio file can't be read")
    if f.tags is not None and empty:
        col = 0 if ext in (".m4b", ".m4a", ".mp4") else 1 if ext == ".mp3" else 2
        hit = False
        for k in empty:
            for t in GONE.get(k, ([], [], []))[col]:
                if col == 1:
                    hit = bool(f.tags.getall(t)) or hit
                    f.tags.delall(t)
                elif t in f.tags:
                    del f.tags[t]
                    hit = True
        if hit:
            f.save()
    if core.embed_tags(x, [path], logs.append, number=(n, total)) != 1:
        raise CantSave((logs or ["the tags couldn't be written"])[0].strip())
    if jpg and enrich.embed_cover([path], jpg, logs.append) != 1:
        raise CantSave((logs or ["the cover couldn't be written"])[0].strip())


def same_sound(path):
    """A check that the changed copy is as long as the original."""
    a = getattr(getattr(core.mutagen.File(path), "info", None), "length", 0) or 0

    def check(tmp):
        f = core.mutagen.File(tmp)
        n = getattr(getattr(f, "info", None), "length", 0) or 0
        if abs(a - n) > max(1.0, a * 0.002):
            raise CantSave("the new copy came out a different length, so the original was kept")
    return check


# ---------------------------------------------------------------------------
# PDF and Kindle
# ---------------------------------------------------------------------------
def write_pdf(path, b):
    import pymupdf
    from xml.sax.saxutils import escape as e
    d = pymupdf.open(path)
    try:
        if d.needs_pass or d.is_encrypted:
            raise CantSave("this PDF is locked with a password")
        if d.is_repaired or not d.can_save_incrementally():
            raise CantSave("this PDF is slightly damaged, so it was left alone")
        if d.get_sigflags() > 0:
            raise CantSave("this PDF is digitally signed, and a change would break the signature")
        n, m = d.page_count, d.metadata or {}
        old = d.get_xml_metadata() or ""
        ser = f"{b['series']}" + (f" #{b['series_index']}" if b["series_index"] and b["kind"] != "magazine" else "") if b["series"] else ""
        d.set_metadata({"title": b["title"] or "", "author": ", ".join(split_authors(b["author"])) or m.get("author") or "",
                        "subject": ser or m.get("subject") or "", "keywords": b["tags"] or m.get("keywords") or "",
                        **{k: m.get(k) or "" for k in ("creator", "producer", "creationDate", "modDate", "trapped")}})
        if "pdfaid" not in old:
            li = lambda xs: "".join(f"<rdf:li>{e(x)}</rdf:li>" for x in xs)
            alt = lambda t, v: f'<dc:{t}><rdf:Alt><rdf:li xml:lang="x-default">{e(v)}</rdf:li></rdf:Alt></dc:{t}>' if v else ""
            tags = [t.strip() for t in (b["tags"] or "").split(",") if t.strip()]
            no = re.match(r"\d+(?:\.\d+)?", b["series_index"] or "")
            d.set_xml_metadata(
                '<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?><x:xmpmeta xmlns:x="adobe:ns:meta/"><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
                '<rdf:Description rdf:about="" xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:calibre="http://calibre-ebook.com/xmp-namespace" '
                'xmlns:calibreSI="http://calibre-ebook.com/xmp-namespace-series-index" xmlns:prism="http://prismstandard.org/namespaces/basic/2.0/">'
                + alt("title", b["title"]) + (f"<dc:creator><rdf:Seq>{li(split_authors(b['author']))}</rdf:Seq></dc:creator>" if b["author"] else "")
                + alt("description", b["description"]) + (f"<dc:publisher><rdf:Bag>{li([b['publisher']])}</rdf:Bag></dc:publisher>" if b["publisher"] else "")
                + (f"<dc:subject><rdf:Bag>{li(tags)}</rdf:Bag></dc:subject>" if tags else "")
                + (f"<dc:date><rdf:Seq>{li([b['year']])}</rdf:Seq></dc:date>" if b["year"] else "")
                + (f"<prism:isbn>{e(b['isbn'])}</prism:isbn>" if b["isbn"] else "")
                + (f'<calibre:series rdf:parseType="Resource"><rdf:value>{e(b["series"])}</rdf:value>'
                   + (f"<calibreSI:series_index>{float(no.group(0)):.2f}</calibreSI:series_index>" if no else "") + "</calibre:series>" if b["series"] else "")
                + '</rdf:Description></rdf:RDF></x:xmpmeta><?xpacket end="w"?>')
        d.saveIncr()
    finally:
        d.close()
    with pymupdf.open(path) as d:
        if d.page_count != n or (d.metadata or {}).get("title") != (b["title"] or ""):
            raise CantSave("the new copy didn't come out right")


def calibre_tool(name):
    """ebook-convert / ebook-meta, if Calibre's command-line tools are on this computer."""
    for d in (os.environ.get("CALIBRE_BIN", ""), "", r"C:\Program Files\Calibre2", r"C:\Program Files (x86)\Calibre2",
              "/opt/calibre", "/Applications/calibre.app/Contents/MacOS"):
        p = shutil.which(os.path.join(d, name)) if d else shutil.which(name)
        if p:
            return p
    return ""


def quiet():
    return {"creationflags": 0x08000000} if os.name == "nt" else {}


def write_kindle(path, b, jpg):
    tool = calibre_tool("ebook-meta")
    if not tool:
        raise CantSave("saving into this format needs Calibre's converter, so the details went into a small file next to it")
    a = [tool, path, "--title", b["title"], "--authors", b["author"] or "Unknown", "--tags", b["tags"] or "",
         "--series", b["series"] or "", "--comments", b["description"] or ""]
    no = re.match(r"\d+(?:\.\d+)?", b["series_index"] or "")
    for k, v in (("--index", no and no.group(0)), ("--publisher", b["publisher"]), ("--date", b["year"]), ("--isbn", b["isbn"]),
                 ("--language", lang_code(b["language"]))):
        if v:
            a += [k, v]
    c = path + ".jpg"
    try:
        if jpg:
            with open(c, "wb") as fh:
                fh.write(jpg)
            a += ["--cover", c]
        r = subprocess.run(a, capture_output=True, text=True, timeout=180, **quiet())
        if r.returncode:
            raise CantSave("Calibre's tool couldn't write to it")
    finally:
        if os.path.exists(c):
            os.remove(c)


# ---------------------------------------------------------------------------
# One book
# ---------------------------------------------------------------------------
def alone(paths):
    """The folder, if everything readable in it belongs to this book."""
    dirs = {os.path.dirname(p) for p in paths}
    if len(dirs) != 1:
        return ""
    d, mine = dirs.pop(), {os.path.normcase(p) for p in paths}
    from scan import ALL_EXTS
    for f in os.listdir(d):
        if os.path.splitext(f)[1].lower() in ALL_EXTS and os.path.normcase(os.path.join(d, f)) not in mine:
            return ""
    return d


def save_book(store, b, before, log):
    """Returns (files changed, reasons some weren't)."""
    import features as F
    fl = [f for f in store.files(b["id"]) if os.path.isfile(f["path"])]
    if not fl:
        raise CantSave("its files aren't there")
    if not b["title"] or (b["kind"] in ("ebook", "audio") and not b["author"]):
        raise CantSave("it has no author yet")
    jpg = F.raw_cover(store, b) if b["cover_v"] else b""
    if jpg:
        jpg = F.to_jpeg(jpg, 1600)
    x = F.engine_book(store, b)
    x.author = " & ".join(split_authors(b["author"]))
    edits = json.loads(b["edits"] or "{}")
    empty = [k for k in GONE if k in edits and not b[k]]
    sound = [f for f in fl if f["ext"] in AUDIO]
    done, why, need_side = 0, [], False
    for f in fl:
        path, ext = f["path"], f["ext"]
        try:
            if ext == ".epub":
                was = swap(path, lambda t: write_epub(t, b, jpg))
                how, was = "zip", {k: before.blob(v) for k, v in was.items()}
            elif ext in (".cbz", ".cbr", ".cb7", ".cbt"):
                if not zipfile.is_zipfile(path):
                    raise CantSave(f"a {ext[1:].upper()} comic can't hold details; convert it to CBZ first")

                def comic(t):
                    with zipfile.ZipFile(t) as z:
                        n = next((n for n in z.namelist() if n.lower().split("/")[-1] == "comicinfo.xml"), "")
                        new = {n or "ComicInfo.xml": patch_comicinfo(z.read(n) if n else b"", b)}
                    return patch_zip(t, new)
                was = swap(path, comic, lambda t: zipfile.ZipFile(t).close())
                how, was = "zip", {k: before.blob(v) for k, v in was.items()}
            elif ext == ".pdf":
                n = os.path.getsize(path)
                swap(path, lambda t: write_pdf(t, b))
                how, was = "pdf", n
            elif ext in TAGGED:
                was = dump_tags(path, before.blob, bool(jpg))
                n = sound.index(f) + 1
                swap(path, lambda t: write_audio(t, x, jpg, n, len(sound), empty), same_sound(path))
                how = "tags"
            elif ext in KINDLE:
                with open(path, "rb") as fh:
                    data = fh.read()
                swap(path, lambda t: write_kindle(t, b, jpg))
                how, was = "whole", before.blob(data)
            else:
                raise CantSave(f"{ext[1:].upper()} files can't hold details")
        except CantSave as e:
            need_side = need_side or b["kind"] in ("ebook", "audio")
            why.append(str(e))
            continue
        except (OSError, zipfile.BadZipFile, ValueError, KeyError, RuntimeError, core.mutagen.MutagenError) as e:
            why.append(f"{os.path.basename(path)}: {e or type(e).__name__}")
            continue
        except Exception as e:                                  # a broken file never stops the rest
            why.append(f"{os.path.basename(path)}: {type(e).__name__} {e}")
            continue
        size = os.path.getsize(path)
        before.note(f["book_id"], path, how, was, size)
        with store.tx() as c:
            c.execute("UPDATE files SET size=? WHERE id=?", (size, f["id"]))
        done += 1
    d = alone([f["path"] for f in fl]) if b["kind"] in ("ebook", "audio") else ""
    if d:
        side(b, x, d, jpg, before, need_side, bool(sound))
        done += need_side and not done
    with store.tx() as c:
        c.execute("UPDATE books SET size=(SELECT COALESCE(SUM(size),0) FROM files WHERE book_id=?), dirty=CASE WHEN dirty<=? THEN 0 ELSE dirty END WHERE id=?",
                  (b["id"], b["dirty"] or 0, b["id"]))
    return done, why


def side(b, x, d, jpg, before, need, audio):
    """Small files next to the book, only where they are already used or are the only way."""
    def old(p):
        if not os.path.isfile(p):
            return None
        with open(p, "rb") as fh:
            return fh.read()
    p = os.path.join(d, "metadata.opf")
    was = old(p)
    if was is not None or need:
        if was is None:
            core.write_metadata_opf(x, d, "cover.jpg" if os.path.isfile(os.path.join(d, "cover.jpg")) else "")
        else:
            try:
                write_small(p, patch_opf(was, b))
            except Exception:
                core.write_metadata_opf(x, d)
        like_parent(p)
        before.note(b["id"], p, "side", before.blob(was), 0)
    p = os.path.join(d, "metadata.json")
    was = old(p)
    if audio or was is not None:
        core.write_metadata_json(x, d)
        like_parent(p)
        before.note(b["id"], p, "side", before.blob(was), 0)
    p = os.path.join(d, "cover.jpg")
    if jpg:
        was = old(p)
        write_small(p, jpg)
        before.note(b["id"], p, "side", before.blob(was), 0)


def run_save(store, ids, job):
    """Save details into the files of these books: one entry in History per 1,000 books."""
    libs = {l["id"]: l for l in store.all("SELECT * FROM libraries")}
    job.start(len(ids), "Saving details into the files")
    t = {"files": 0, "books": 0, "locked": 0, "why": {}}
    for i in range(0, len(ids), 1000):
        if shutil.disk_usage(store.data).free < 500_000_000:
            raise RuntimeError("Stopped: the disk with Stackroom's own data is nearly full, so changes could no longer be undone.")
        save_some(store, ids[i:i + 1000], job, libs, t)
    top = max(t["why"], key=t["why"].get) if t["why"] else ""
    return f"{t['books']:,} book{'' if t['books'] == 1 else 's'} saved" + (f"; {sum(t['why'].values()):,} files couldn't be: {top}" if top else "") + \
        (f"; {t['locked']:,} skipped because their library is read-only" if t["locked"] else "")


def save_some(store, ids, job, libs, total):
    with store.tx() as c:
        batch = store.new_batch(c, "Saved details into files")
    before = Before(store, batch)
    n = books = 0
    try:
        for bid in ids:
            b = store.one("SELECT * FROM books WHERE id=? AND status='ok'", (bid,))
            l = libs.get(b["lib_id"]) if b else None
            if not b or not l["allow_changes"] or l["kind"] == "calibre":
                total["locked"] += bool(b)
                job.step()
                continue
            job.say(f"Saving {b['title']}")
            try:
                k, why = save_book(store, b, before, job.log)
                n, books = n + k, books + bool(k)
            except CantSave as e:
                why = [str(e)]
            for w in set(why):
                total["why"][w] = total["why"].get(w, 0) + 1
                job.log(f"{b['title']}: {w}")
            job.step()
    finally:
        total["files"] += n
        total["books"] += books
        before.close()
        with store.tx() as c:
            if before.items:
                c.execute("UPDATE batches SET label=?, meta=? WHERE id=?",
                          (f"Saved details into {n:,} file{'' if n == 1 else 's'} ({books:,} book{'' if books == 1 else 's'})", json.dumps({"saved": n}), batch))
            else:
                c.execute("DELETE FROM batches WHERE id=?", (batch,))
                os.remove(before.path)
        prune(store)
