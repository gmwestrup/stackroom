"""python tests/test_stackroom.py  - end-to-end checks on a throwaway library."""
import hashlib, json, os, shutil, sys, tempfile, time, zipfile
H = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, H)
T = tempfile.mkdtemp(prefix="stackroom-"); os.environ["DATA_DIR"] = T + "/data"
import names_bridge, make_library  # noqa
LIB = T + "/lib"; make_library.build(LIB)
import web, features as F, names as N, scan as S  # noqa
c = web.app.test_client(); HD = {"X-Stackroom": "1"}; n_ok = 0


def ok(x, msg):
    global n_ok
    if not x: print("FAIL:", msg); raise SystemExit(1)
    n_ok += 1


def get(u): r = c.get(u); assert r.status_code == 200, (u, r.status_code, r.data[:300]); return r.json


def post(u, j=None, code=200): r = c.post(u, json=j or {}, headers=HD); assert r.status_code == code, (u, r.status_code, r.data[:300]); return r.json


def wait():
    while web.jobs.busy(): time.sleep(.05)
    j = list(web.jobs.jobs.values())[-1]; ok(j.state == "done", f"{j.name}: {j.msg} {list(j.logs)}"); return j.msg


def snap(d): return {os.path.relpath(os.path.join(a, f), d): hashlib.md5(open(os.path.join(a, f), "rb").read()).hexdigest() for a, _, fs in os.walk(d) for f in fs}


def find(q, **k): return get("/api/books?q=" + q + "".join(f"&{a}={b}" for a, b in k.items()))["books"]


before = snap(LIB)
ids = {}
for name, kind in (("Calibre", None), ("Books", "books"), ("Audio", "audio"), ("Comics", "comics")):
    ids[name] = post("/api/libraries", {"path": f"{LIB}/{name}", "kind": kind})["id"]; wait()
s = get("/api/summary"); k = s["kinds"]
ok(k["ebook"] == 30 + 5 and k["audio"] == 2 and k["comic"] == 6 and k["magazine"] == 2, k)
# import
ok(find("emma")[0]["author"] == "Jane Austen", "flipped author"); ok(find("time machine")[0]["author"] == "H. G. Wells", "initials")
ok(find("invisible")[0]["author"] == "H. G. Wells", "HG"); ok(find("oz", sort="series")[0]["author"] == "L. Frank Baum", "L")
ok({b["title"] for b in find("barrie")} == {"Peter and Wendy"}, "matching sidecar only applies to its own book")
ok(find("willows")[0]["author"] == "Kenneth Grahame", "sidecar must not leak")
ok(get("/api/books?need=problem")["total"] == 2, "damaged files flagged")
wf = find("white fang"); ok(len(wf) == 1 and wf[0]["author"] == "Jack London", wf); d = get(f"/api/book/{wf[0]['id']}")
ok(len(d["files"]) == 3 and 100 < d["duration"] < 150, d["duration"])
ch = find("clockwork", sort="series"); ok([b["series_index"] for b in ch] == ["1", "2", "2", "4"], ch)
ok(find("astronomer")[0]["kind"] == "magazine", "magazine")
# clean-up
fx = get("/api/fixups?kind=clean"); p = {i["title"]: dict((a, z) for a, _, z in i["changes"]) for i in fx["items"]}
ok(p["A Study in Scarlet (Sherlock Holmes #1)"] == {"title": "A Study in Scarlet", "series": "Sherlock Holmes", "series_index": "1"}, p)
ok(p["Dracula - Bram Stoker"] == {"title": "Dracula"}, p); ok(p["The War of the Worlds [retail]"]["title"] == "The War of the Worlds", p)
r = post("/api/fixups/apply", {"ids": [i["id"] for i in fx["items"]]}); ok(r["applied"] == len(fx["items"]), r); ok(find("scarlet")[0]["series"] == "Sherlock Holmes", "applied")
# authors
g = get("/api/author-groups"); lv = {x["level"]: x for x in g}; ok(any(x["canonical"] == "Jane Austen" for x in g), g)
ok(any({"Arthur Conan Doyle", "Sir Arthur Conan Doyle"} == {n for n, _ in x["names"]} for x in g), "Sir is spotted"); ok(lv["glued"]["canonical"] == "Mark Twain & Charles Dudley Warner", g)
r = post("/api/authors/merge", {"merges": [{"names": ["Jane Austin"], "canonical": "Jane Austen"}, {"names": [lv["glued"]["names"][0][0]], "canonical": lv["glued"]["canonical"]}]})
ok(r["books"] == 2 and find("persuasion")[0]["author"] == "Jane Austen", r); mb = r["batch"]
ok(get("/api/books?author=Mark+Twain")["total"] == 1, "split author")
post(f"/api/undo/{mb}"); ok(find("persuasion")[0]["author"] == "Jane Austin", "undo merge"); post("/api/authors/merge", {"merges": [{"names": ["Jane Austin"], "canonical": "Jane Austen"}]})
# edits survive a rescan
b = find("middlemarch")[0]; post("/api/edit", {"ids": [b["id"]], "fields": {"title": "Middlemarch!", "tags": "Mine"}})
post(f"/api/libraries/{ids['Calibre']}", {"action": "scan"}); wait(); x = get(f"/api/book/{b['id']}"); ok(x["title"] == "Middlemarch!" and x["tags"] == "Mine", "edit kept")
ok(find("persuasion")[0]["author"] == "Jane Austen", "merge kept"); ok(get("/api/summary")["total"] == s["total"], "no doubles")
post(f"/api/libraries/{ids['Books']}", {"action": "scan"}); ok("5 books" in wait(), "incremental")
# duplicates, no permission to touch files
post("/api/run/dupes"); wait(); du = get("/api/dupes"); by = {i["books"][0]["title"].split(" #")[0]: i for i in du["items"]}
ok(set(by) == {"Alice's Adventures in Wonderland", "The Moonstone", "Frankenstein", "Clockwork Harbor"}, list(by)); ok(du["sure"] == 1 and by["The Moonstone"]["merge"] == 1, du)
ok("New folder" not in [b for b in by["Alice's Adventures in Wonderland"]["books"] if b["id"] == by["Alice's Adventures in Wonderland"]["keep"]][0]["path"], "keeps the tidy copy")
r = post("/api/dupes/resolve", {"group": by["The Moonstone"]["id"], "how": "merge"}); m = find("moonstone"); ok(len(m) == 1 and len(get(f"/api/book/{m[0]['id']}")["files"]) == 2, "formats merged")
r = post("/api/dupes/resolve", {"group": by["Frankenstein"]["id"]}); ok(r["files_moved"] == 0 and len(find("frankenstein")) == 1, r)
post("/api/dupes/dismiss", {"group": by["Clockwork Harbor"]["id"]})
ok(snap(LIB) == before, "library must be untouched so far")
# with permission: file goes to trash and comes back
post(f"/api/libraries/{ids['Books']}", {"allow_changes": True}); r = post("/api/dupes/resolve", {"all_sure": True}); wait()
ok(len(find("alice")) == 1, "one alice"); tr = f"{LIB}/Books/.stackroom-trash"; ok(any(f.endswith(".epub") for _, _, fs in os.walk(tr) for f in fs), "in trash")
post(f"/api/libraries/{ids['Books']}", {"action": "scan"}); wait(); ok(len(find("alice")) == 1, "trash not rescanned")
post(f"/api/undo/{get('/api/history')[0]['id']}"); ok(len(find("alice")) == 2, "undone"); now = snap(LIB); now.pop("Books/.stackroom-trash/.ignore"); ok(now == before, "files back in place")
post("/api/run/dupes"); wait(); ok(all("Clockwork" not in i["books"][0]["title"] for i in get("/api/dupes")["items"]), "dismissal remembered")
# readers
b = find("persuasion")[0]["id"]; e = get(f"/api/book/{b}/epub"); ok(len(e["spine"]) == 6 and e["toc"][0] == {"t": "Chapter 1", "i": 0}, e)
r = c.get(f"/read/{b}/{e['spine'][0]}"); h = r.data.decode(); ok("<script" not in h and "<title></title>" in h and "default-src 'none'" in r.headers["Content-Security-Policy"], h[:300])
b = find("tin orchard")[0]["id"]; ok(get(f"/api/book/{b}/pages")["pages"] == 6, "pages"); ok(c.get(f"/page/{b}/0").content_type == "image/jpeg", "page")
b = [x for x in get("/api/books?need=problem")["books"]]; ok(all(c.get(f"/api/book/{x['id']}/{'epub' if x['kind'] == 'ebook' else 'pages'}").status_code == 400 for x in b), "damaged files say so")
f = d["files"][0]["id"]; r = c.get(f"/file/{f}?view=1", headers={"Range": "bytes=0-99"}); ok(r.status_code == 206 and len(r.data) == 100, "seekable audio")
import io; z = zipfile.ZipFile(io.BytesIO(c.get(f"/api/book/{wf[0]['id']}/zip").data)); ok(len(z.namelist()) == 3 and z.testzip() is None, "zip")
ok(c.get(f"/cover/{wf[0]['id']}").data[:2] == b"\xff\xd8", "cover")
import xml.etree.ElementTree as ET
for u in ("/opds", "/opds/books?sort=added", "/opds/books?q=oz", "/opds/search.xml"): ET.fromstring(c.get(u).data); ok(True, u)
# clean copy
out = T + "/clean"; os.makedirs(out); post("/api/run/export", {"filter": {}, "dest": out}); m = wait(); have = set(snap(out))
for p in ("Jane Austen/Persuasion/Persuasion.epub", "Arthur Conan Doyle/Sherlock Holmes/A Study in Scarlet/A Study in Scarlet.epub", "Arthur Conan Doyle/Sherlock Holmes/A Study in Scarlet/metadata.opf",
          "Jack London/White Fang/White Fang - 02.mp3", "Jack London/White Fang/metadata.json", "Comics/Clockwork Harbor/Clockwork Harbor #001 (2019).cbz", "Magazines/Backyard Astronomer/Backyard Astronomer 2022-01.cbz"): ok(p in have, (p, m, sorted(have)))
import core; ok(core.read_epub_metadata(f"{out}/Arthur Conan Doyle/Sherlock Holmes/A Study in Scarlet/A Study in Scarlet.epub")["title"] == "A Study in Scarlet", "written into the copy")
ok("held back" in m and not any("Unknown" in x for x in have), "unidentified books are held back"); now = snap(LIB); now.pop("Books/.stackroom-trash/.ignore"); ok(now == before, "originals untouched by export"); post("/api/run/export", {"filter": {}, "dest": LIB + "/Books"}); time.sleep(.2)
while web.jobs.busy(): time.sleep(.05)
ok(list(web.jobs.jobs.values())[-1].state == "failed", "refuses to export into the library")
# upload
def up(files, **f): r = c.post("/api/upload", headers=HD, data={"files": files, **f}, content_type="multipart/form-data"); assert r.status_code == 200, r.data; r.json["added"] and wait(); return r.json
r = up([(open(f"{LIB}/Books/Unsorted/peter.epub", "rb"), "x.epub")], lib=ids["Books"]); ok(r["added"] == 0 and "already have" in r["notes"][0], ("same file twice", r))
import zipfile as _z
_b = io.BytesIO(open(f"{LIB}/Books/Unsorted/peter.epub", "rb").read()); _z.ZipFile(_b, "a").writestr("extra.txt", "another copy"); _b.seek(0)
r = up([(_b, "x.epub")], lib=ids["Books"]); ok(r["added"] == 1, r)
ok(os.path.exists(f"{LIB}/Books/J. M. Barrie/Peter Pan/Peter Pan.epub"), "filed on arrival")
# safety
ok(c.post("/api/remove", json={"ids": [1]}).status_code == 403, "needs header"); ok(c.get("/read/1/../../etc/passwd").status_code == 404, "traversal")
shutil.move(f"{LIB}/Books", f"{LIB}/BooksX"); os.makedirs(f"{LIB}/Books"); t = get("/api/summary")["total"]; post(f"/api/libraries/{ids['Books']}", {"action": "scan"})
while web.jobs.busy(): time.sleep(.05)
ok(list(web.jobs.jobs.values())[-1].state == "failed" and get("/api/summary")["total"] == t, "an unmounted drive must not empty the library")
# web lookup
import lookup as L, fake_web as W
L.net._raw = W.raw; L.GAP = dict.fromkeys(L.GAP, 0); L.time.sleep = lambda s: None; png = make_library.cover("x", "y", 1); F.fetch_image = lambda u: png
W.DOWN |= {"openlibrary.org", "api.audible.com", "itunes.apple.com", "librivox.org"}; r = c.get(f"/api/book/{wf[0]['id']}/lookup"); ok(r.status_code == 502 and "can't be reached" in r.json["error"], r.data); W.DOWN.clear(); L.net.off.clear()
def book_id(q): return find(q)[0]["id"]
def look(t): return get(f"/api/book/{book_id(t)}/lookup")
x = look("emma"); ok(x["level"] == "verified" and x["fields"]["author"] == "Jane Austen" and x["fields"]["year"] == "1815" and "series" not in x["fields"], x)   # not McCall Smith; a publisher's shelf is no series
x = look("invisible"); ok(x["fields"]["author"] == "H. G. Wells" and x["level"] == "verified", x)      # not Ralph Ellison
x = look("dracula"); ok(x["fields"]["title"] == "Dracula" and x["fields"]["author"] == "Bram Stoker", x)  # not "Summary of Dracula"
x = look("princess mars"); ok(x["fields"]["series"] == "Barsoom" and x["fields"]["series_index"] == "1" and not x["change"], x)
x = look("marvelous"); ok(x["fields"]["series"] == "Oz" and x["fields"]["series_index"] == "2", x)
x = look("anne of green"); ok(x["level"] == "none" and x["matches"] == [], x)
x = look("white fang"); ok(x["level"] == "verified" and x["fields"]["narrator"] == "Sam Reader" and x["fields"]["year"] == "1906", x)
r = get("/api/sources/test"); ok({i["source"]: i["ok"] for i in r}["Hardcover"] is None, r)
post("/api/settings", {"hardcover_token": "Bearer t", "google_key": "k"}); x = post("/api/settings"); ok(x["hardcover"] is True and "t" not in json.dumps(x["hardcover"]).strip("true"), "keys stay on the server")
x = look("hound"); ok(x["sources"]["series"] == "Hardcover" and x["change"]["author"] == "Arthur Conan Doyle", x)
hid = book_id("hound"); post("/api/run/metadata", {"ids": [hid], "auto": "fill"}); wait(); x = get(f"/api/book/{hid}")
ok(x["author"] == "Sir Arthur Conan Doyle" and x["prov"]["*"] == "Calibre" and x["match"] == "verified", "a correction waits for you")
f1 = [i for i in get("/api/fixups?kind=online")["items"] if i["book_id"] == hid][0]; post("/api/fixups/apply", {"ids": [f1["id"]], "only": {f1["id"]: ["author"]}}); x = get(f"/api/book/{hid}"); ok(x["author"] == "Arthur Conan Doyle" and x["prov"]["author"] in ("Hardcover", "Open Library", "Google Books"), x["prov"])
tid = book_id("treasure"); post("/api/edit", {"ids": [tid], "fields": {"author": "R. L. Stevenson"}}); post("/api/run/metadata", {"ids": [tid], "auto": "fix"}); wait(); ok(get(f"/api/book/{tid}")["author"] == "R. L. Stevenson", "never argues with you")
t0 = get("/api/summary")["verified"]; r = post("/api/run/metadata", {"filter": {"need": "nolookup"}, "auto": "fix"}); wait(); ok(get("/api/summary")["verified"] > t0, "bulk")
n = len(W.CALLS); x = look("dracula"); ok(len(W.CALLS) == n, "answers are remembered")
post("/api/edit", {"ids": [tid], "fields": {}, "confirm": True}); ok(get(f"/api/book/{tid}")["match"] == "yours", "confirmed by you")
import urllib.error
def quota(*a): raise urllib.error.HTTPError("u", 429, "", {}, None)
L.net._raw = quota; L.net.off.clear(); r = c.get(f"/api/book/{book_id('gilded')}/lookup?again=1"); ok(r.status_code == 502 and "limit" in r.json["error"], r.data)
for a, b in ((("The Stormlight Archive", "The Way of Kings", ["Brandon Sanderson"]), "The Stormlight Archive"), (("Penguin Classics", "Emma", []), ""), (("Jack Reacher Series", "x", []), "Jack Reacher"), (("Dean Koontz: From the Vault", "x", ["Dean Koontz"]), "From the Vault"), (("Miss Marple Mysteries", "x", []), "Miss Marple Mysteries"), (("The Wheel of Time (Book 1)", "x", []), "The Wheel of Time")): ok(L.tidy_series(*a) == b, (a, L.tidy_series(*a)))
ok(L.to13("0140434089") == "9780140434088", "isbn"); import store as ST; ok(ST.language("eng, en-GB") == "English", "language")
# Shelf Sweeper 3.8: genre shelves and one-book "series" named like the book
ok(L.tidy_series("Western Short Stories Collection", "Spy Killer", []) == L.tidy_series("Mystery Short Story", "x", []) == L.tidy_series("Historical Fiction", "x", []) == "", "genre shelves")
rec = lambda t, s, i, src: dict(title=t, series=s, index=i, source=src)
ok(L.own_name("Innocence", rec("Innocence", "Innocence", "1", "Audible"), {}) and not L.own_name("Necroscope", rec("Necroscope", "Necroscope", "1", "Audible"), {"necroscope": "Necroscope"}) and not L.own_name("Dune", rec("Dune", "Dune", "1", "Hardcover"), {}) and not L.own_name("Rogue Angel", rec("Destiny", "Rogue Angel", "1", "Audible"), {}), "one-book series")
x = L.record_fields({"title": "Innocence", "authors": ["Dean Koontz"], "series": "Innocence", "index": "1", "source": "Audible"}, "audio", {}); ok("series" not in x and "series_index" not in x and x["title"] == "Innocence", x)
os.environ["STACKROOM_PASSWORD"] = "pw"; ok(c.get("/api/summary").status_code == 401 and c.get("/file/1").status_code == 401 and c.get("/opds").status_code == 401, "locked")
ok(c.get("/opds", auth=("x", "pw")).status_code == 200, "opds login"); ok(c.post("/api/login", json={"password": "no"}, headers=HD).status_code == 403, "wrong"); post("/api/login", {"password": "pw"}); get("/api/summary")
del os.environ["STACKROOM_PASSWORD"]
for a, b in (("JK Rowling", "J. K. Rowling"), ("Corey, James S.A.", "James S. A. Corey"), ("Malcolm X", "Malcolm X")): ok(N.normalize_author(a) == b, a)
for t in ("1984", "Catch-22", "11/22/63", "2001: A Space Odyssey", "Fahrenheit 451"): ok(not N.clean_title(t, "X Y")[0], t)
# the messy ways audiobook folders get named
P = "Packs 1-2/Pack 1/"; SW = P + "Star Wars AudioBooks/"
REAL = {P + "Clive Cussler AUDIObooks/2008 - Dirk Pitt 20 - Arctic Drift (read by Scott Brick)/2_ Part II - Black Kobluna/2_ Part II - Black Kobluna - Chapter 35.mp3": ("Clive Cussler", "Dirk Pitt", "20", "Arctic Drift"),
        P + "Clive Barker AUDIObooks/Barker, Clive - Cabal/Clive Barker - Cabal 1.mp3": ("Clive Barker", "", "", "Cabal"),
        P + "Tom Clancy - Jack Ryan Universe (Ryanverse) 1-23/1998 - Ryanverse 10 - Tom Clancy - Rainbow Six.mp3": ("Tom Clancy", "Ryanverse", "10", "Rainbow Six"),
        P + "Tom Clancy - Jack Ryan Universe (Ryanverse) 1-23/1988 - Ryanverse 05 - Tom Clancy - The Cardinal of the Kremlin.mp3": ("Tom Clancy", "Ryanverse", "5", "The Cardinal of the Kremlin"),
        P + "R.A. Salvatore - Legend of Drizzt Audiobooks/Legend Of Drizzt Book 01 - The Dark Elf Trilogy - Homeland.mp3": ("R. A. Salvatore", "Legend Of Drizzt", "1", "Homeland"),
        P + "R.A. Salvatore - Legend of Drizzt Audiobooks/Legend Of Drizzt Book 20 - Transitions - The Orc King.mp3": ("R. A. Salvatore", "Legend Of Drizzt", "20", "The Orc King"),
        P + "R.A. Salvatore - Legend of Drizzt Audiobooks/Legend Of Drizzt Book 21 - Transitions - The Pirate King.mp3": ("R. A. Salvatore", "Legend Of Drizzt", "21", "The Pirate King"),
        P + "Piers Anthony Xanth Audiobooks/Piers Anthony. Xanth #7. Dragon On A Pedestal. Audiobook Full.mp3": ("Piers Anthony", "Xanth", "7", "Dragon On A Pedestal"),
        P + "Piers Anthony Xanth Audiobooks/Piers Anthony. Xanth #1. A Spell For Chameleon. Audiobook Full.mp3": ("Piers Anthony", "Xanth", "1", "A Spell For Chameleon"),
        P + "Gene Wolfe/1978 - The Doctor of Death Island (Braun) 64k 01.57.11 {53.7mb}.mp3": ("Gene Wolfe", "", "", "The Doctor of Death Island"),
        P + "Gene Wolfe/1996 - Counting Cats in Zanzibar (DeLotel) 64k 00.44.00 {20.3mb}.mp3": ("Gene Wolfe", "", "", "Counting Cats in Zanzibar"),
        SW + "Legends/Unabridged (Talking Books)/The New Jedi Order Series/13 - Traitor/13 Prologue.mp3": ("", "The New Jedi Order", "13", "Traitor"),
        SW + "Legends/Abridged/Death Star/Death Star Part 01.mp3": ("", "", "", "Death Star"),
        SW + "Canon/The High Republic/Star Wars - The High Republic - Out of the Shadows.m4b": ("", "The High Republic", "", "Out of the Shadows"),
        SW + "Canon/The High Republic/Star Wars - The High Republic - Rising Storm.m4b": ("", "The High Republic", "", "Rising Storm"),
        SW + "Canon/The High Republic/Star Wars The High Republic A Test of Courage.m4b": ("", "The High Republic", "", "A Test of Courage"),
        SW + "Canon/The High Republic/Star Wars - The High Republic - Tempest Runner.mp3": ("", "The High Republic", "", "Tempest Runner"),
        P + "The Dark Tower Complete Chronological Collection/Audiobooks/The Dark Tower 2 - The Drawing of the Three/Read by Frank Muller/01 - Argument.mp3": ("", "The Dark Tower", "2", "The Drawing of the Three"),
        SW + "Canon/Audio Dramas/Star Wars - Dooku - Jedi Lost.m4b": ("", "", "", "Dooku: Jedi Lost")}
for p in list(REAL) + [P + f"The Dark Tower Complete Chronological Collection/Audiobooks/The Dark Tower 2 - The Drawing of the Three/Read by Frank Muller/{i:02} - {t}.mp3" for i, t in enumerate(("Prologue", "The Door", "Detta", "The Pusher"), 3)] + [P + "Clive Cussler AUDIObooks/2008 - Dirk Pitt 20 - Arctic Drift (read by Scott Brick)/3_ Part III - Silent Ice/3_ Part III - Silent Ice - Chapter 50.mp3", P + "The Dark Tower Complete Chronological Collection/Audiobooks/The Dark Tower 2 - The Drawing of the Three/Read by Frank Muller/02 - The Sailor.mp3"]:
    os.makedirs(os.path.dirname(f"{T}/real/{p}"), exist_ok=True)
    with open(f"{T}/real/{p}", "wb") as fh: fh.truncate(200_000_000 if p in REAL and REAL[p][3].lower() in os.path.basename(p).lower() else 5_000_000)   # sparse: size tells books from chapters
post("/api/libraries", {"path": T + "/real", "kind": "audio"}); wait()
for p, w in REAL.items():
    r = web.db.one("SELECT b.* FROM files f JOIN books b ON b.id=f.book_id WHERE f.path=?", (f"{T}/real/{p}",)); s = web.db.one("SELECT proposal FROM suggestions WHERE book_id=? AND kind='clean'", (r["id"],))
    g = {**dict(r), **(json.loads(s[0]) if s else {})}; ok((g["author"], g["series"], g["series_index"], g["title"]) == w, (p, (g["author"], g["series"], g["series_index"], g["title"])))
# Shelf Sweeper 3.8: tagged files, sizes like whole books
from mutagen.id3 import ID3, TALB, TPE1
def mp3(path, artist, album, size, seed=b"\0"):
    path = f"{T}/tagged/{path}"; os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh: fh.write((b"\xff\xfb\x90\x00" + seed * 413) * 40)
    t = ID3(); t.add(TPE1(encoding=3, text=artist)); t.add(TALB(encoding=3, text=album)); t.save(path); os.truncate(path, size); return path
RA, NE, LC = "Graphic Audio Collection/Alex Archer/rogueangel/", "Brian Lumley Necroscope Audiobooks/", "John le Carre Audiobooks/"
TAGGED = {mp3(RA + "1. Alex Archer - Rogue Angel 01 Destiny.mp3", "Alex Archer", "Rogue Angel", 330_000_000): ("Alex Archer", "Rogue Angel", "1", "Destiny"),
       mp3(RA + "2. Alex Archer - Rogue Angel 02 Solomon's Jar.mp3", "Alex Archer", "Rogue Angel", 331_000_000): ("Alex Archer", "Rogue Angel", "2", "Solomon's Jar"),
       mp3(RA + "10. Alex Archer - Rogue Angel 10 Serpent's Kiss.mp3", "Alex Archer", "Rogue Angel", 332_000_000): ("Alex Archer", "Rogue Angel", "10", "Serpent's Kiss"),
       mp3(NE + "Necroscope Book 1 - Necroscope.mp3", "Brian Lumley", "Necroscope Series", 333_000_000): ("Brian Lumley", "Necroscope", "1", "Necroscope"),
       mp3(NE + "Necroscope Book 2 - Vamphyri.mp3", "Brian Lumley", "Necroscope Series", 334_000_000): ("Brian Lumley", "Necroscope", "2", "Vamphyri"),
       mp3("Brad Thor Audiobooks/harvath 1 - the lions of lucerne.mp3", "Brad Thor", "", 335_000_000): ("Brad Thor", "Harvath", "1", "The Lions of Lucerne"),
       mp3("Brad Thor Audiobooks/harvath 2 - path of the assassin.mp3", "Brad Thor", "", 336_000_000): ("Brad Thor", "Harvath", "2", "Path of the Assassin"),
       mp3(LC + "Audiobooks/John le Carr\u00e9 - The Russia House/The Russia House - 001.mp3", "John le Carr\u00e9", "The Russia House", 4_000_000): ("John le Carr\u00e9", "", "", "The Russia House"),
       mp3(LC + "BBC Radio Drama/John le Carr\u00e9 - The Russia House - BBC/The Russia House - 001.mp3", "John le Carr\u00e9", "The Russia House", 2_000_000): ("John le Carr\u00e9", "", "", "The Russia House - BBC"),
       mp3("Copy/John le Carr\u00e9 - The Russia House/The Russia House - 001.mp3", "John le Carr\u00e9", "The Russia House", 4_100_000, b"\1"): ("John le Carr\u00e9", "", "", "The Russia House")}
for d, n in ((LC + "Audiobooks/John le Carr\u00e9 - The Russia House", 4_000_100), (LC + "BBC Radio Drama/John le Carr\u00e9 - The Russia House - BBC", 2_000_100), ("Copy/John le Carr\u00e9 - The Russia House", 4_100_100)): mp3(d + "/The Russia House - 002.mp3", "John le Carr\u00e9", "The Russia House", n)
post("/api/libraries", {"path": T + "/tagged", "kind": "audio"}); wait(); ids = {}
for p, w in TAGGED.items():
    r = dict(web.db.one("SELECT b.* FROM files f JOIN books b ON b.id=f.book_id WHERE f.path=?", (p,))); ids[p] = r["id"]
    ok((r["author"], r["series"], r["series_index"], r["title"]) == w, (p, (r["author"], r["series"], r["series_index"], r["title"])))
full, bbc, copy = [i for p, i in ids.items() if "Russia" in p]; post("/api/run/dupes"); wait(); gs = [set(json.loads(g["ids"])) for g in web.db.all("SELECT ids FROM dupe_groups WHERE status='open'")]
ok(any({full, copy} <= g for g in gs) and not any(bbc in g for g in gs), ("a radio drama is not a copy of the reading", gs, full, bbc, copy))
# Audiobookshelf
import fake_abs as FA
at = lambda q: web.db.one("SELECT b.*, f.path FROM books b JOIN files f ON f.book_id=b.id AND f.pos=0 WHERE f.path LIKE ?", (f"%{q}%",))
c1, c2, orc, pir, cab, ts = at("Rainbow Six"), at("Cardinal of"), at("Orc King"), at("Pirate King"), at("Cabal"), at("Book 01 - The Dark Elf")
tail = lambda b: "/audiobooks/" + "/".join(b["path"].split("/")[-2:])
FA.add("i1", tail(c1), title="1998 - Ryanverse 10 - Tom Clancy - Rainbow Six", authors=[{"id": "a1", "name": "Tom Clancy"}])
FA.add("i2", tail(c2), title="The Cardinal of the Kremlin", authors=[{"id": "a1", "name": "Tom Clancy"}], series=[{"id": "s9", "name": "Wrong Series", "sequence": "3"}])
FA.add("i3", tail(orc), title="The Orc King", authors=[{"id": "a2", "name": "R. A. Salvatore"}], series=[{"id": "s1", "name": "Legend Of Drizzt", "sequence": "20"}])
FA.add("i4", tail(pir), title="The Pirate King", authors=[{"id": "a3", "name": "R.A. Salvatore"}], series=[{"id": "s1", "name": "Legend Of Drizzt", "sequence": "2"}, {"id": "s2", "name": "Transitions", "sequence": "2"}])
FA.add("i5", "/audiobooks/Elsewhere/Cabal", title="Cabal", authors=[{"id": "a4", "name": "Clive Barker"}])
FA.add("i6", "/audiobooks/Not/Mine", title="Something Else", authors=[{"id": "a5", "name": "No One"}])
sync = lambda: {x["id"]: x for x in get("/api/sync")}["abs"]; which = lambda w: {i["id"]: x for q in ("push", "pull", "conflict", "unsure") for i in get("/api/sync/abs?which=" + q) if (x := {k: (a, b) for k, a, b, h in i["diff"] if h == w})}
ok(c.post("/api/sync/abs/run", json={}, headers=HD).status_code == 400, "needs an address"); ok(c.post("/api/settings", json={"abs_url": "192.168.1.2:13378"}, headers=HD).status_code == 400, "needs http")
post("/api/settings", {"abs_url": FA.start() + "/", "abs_token": "bad"}); r = c.post("/api/sync/abs/test", json={}, headers=HD); ok(r.status_code == 400 and "key" in r.json["error"], r.data)
post("/api/settings", {"abs_token": "good"}); ok(post("/api/sync/abs/test")["msg"].endswith("Audiobooks"), "connected"); ok(b"good" not in c.get("/api/settings").data, "the key is never sent back")
post("/api/sync/abs/run"); ok("5 of" in wait(), "matched"); d = which("unsure")
ok(d[c1["id"]]["title"] == ("1998 - Ryanverse 10 - Tom Clancy - Rainbow Six", "Rainbow Six"), d); ok(which("push")[c1["id"]]["series"] == ("", "Ryanverse") if c1["id"] in which("push") else True, "blank there: ours can go"); ok(orc["id"] not in d and orc["id"] not in which("push"), (d, which("push"))); ok(not FA.SENT, "comparing changes nothing")
was = json.dumps(FA.ITEMS, sort_keys=True); md = lambda i: FA.ITEMS[i]["media"]["metadata"]
post("/api/sync/abs/send", {"ids": [c1["id"], c2["id"], pir["id"]]}); wait(); ok(len(FA.SENT) == 3, FA.SENT)
ok(md("i1")["title"] == "Rainbow Six" and md("i1")["series"][0]["name"] == "Ryanverse" and md("i1")["series"][0]["sequence"] == "10", md("i1")); ok([x["name"] for x in md("i2")["series"]] == ["Ryanverse"], md("i2"))
ok({x["name"]: x["sequence"] for x in md("i4")["series"]} == {"Legend Of Drizzt": "21", "Transitions": "2"}, md("i4")); ok(md("i4")["authors"][0]["name"] == "R. A. Salvatore", md("i4"))
FA.ITEMS["i3"]["media"]["metadata"].update(title="The Orc King, corrected there", publishedYear="2007"); post("/api/sync/abs/run"); wait(); ok(which("pull")[orc["id"]]["title"][0] == "The Orc King, corrected there", which("pull"))
post("/api/sync/abs/take", {"which": "pull"}); wait(); b = get(f"/api/book/{orc['id']}"); ok(b["title"] == "The Orc King, corrected there" and b["year"] == "2007" and b["prov"]["title"] == "Audiobookshelf", b["title"])
FA.ITEMS["i3"]["media"]["metadata"]["title"] = "Theirs"; post("/api/edit", {"ids": [orc["id"]], "fields": {"title": "Ours"}}); n = len(FA.SENT); post("/api/sync/abs/run"); wait(); ok(sync()["conflict"] == 1 and len(FA.SENT) == n, sync())
post("/api/sync/abs/leave", {"ids": [orc["id"]]}); post("/api/sync/abs/run"); wait(); ok(sync()["conflict"] == 0 and md("i3")["title"] == "Theirs", "left alone until one of them changes")
h = [x for x in get("/api/history") if "to Audiobookshelf" in x["label"]][0]; post(f"/api/undo/{h['id']}"); ok(md("i1")["title"].startswith("1998") and not md("i1")["series"] and md("i4")["authors"][0]["name"] == "R.A. Salvatore", (md("i1"), md("i4")))
# 1.2: everything in one library, separate tabs, page counts, colours
import make_library as M
shutil.rmtree(T + "/one", ignore_errors=True); os.makedirs(T + "/one"); M.mp3(T + "/one/Zed Author/Loud Book/Loud Book.mp3", 20, album="Loud Book", artist="Zed Author"); M.epub(T + "/one/Zed Author/Quiet Book.epub", "Quiet Book", "Zed Author"); M.mp3(T + "/one/Zed Author/Old Format/Old Format.wma", 5, album="x")
ok(S.guess_kind(T + "/one") == "mixed" and S.guess_kind(LIB + "/Comics") == "comics" and S.guess_kind(LIB + "/Calibre") == "calibre", "works out what a folder holds")
post("/api/libraries", {"path": T + "/one"}); wait(); ok(find("quiet", kind="ebook") and find("loud", kind="audio") and not find("loud", kind="ebook"), "books and audio from one folder")
ok(find("format", kind="audio"), "WMA is read"); one = [x for x in get("/api/summary")["libraries"] if x["path"].endswith("/one")][0]; post(f"/api/libraries/{one['id']}", {"kind": "audio"}); wait(); ok(not find("quiet") and find("loud"), "type changed"); post(f"/api/libraries/{one['id']}", {"kind": "mixed"}); wait(); ok(find("quiet"), "and back")
if shutil.which("ffmpeg"):
    f = get(f"/api/book/{find('loud')[0]['id']}")["files"][0]["id"]; r = c.get(f"/listen/{f}?t=2"); ok(r.mimetype == "audio/mpeg" and len(r.data) > 20000, len(r.data))
mg = find("astronomer", sort="series"); ok(all(x["kind"] == "magazine" for x in mg) and not any(x["kind"] == "magazine" for x in get("/api/books?kind=comic&per=200")["books"]), "separate"); j = get("/api/series?kind=magazine"); ok(j["total"] == len(j["items"]) and "Backyard Astronomer" in [x["name"] for x in j["items"]] and "Clockwork Harbor" not in [x["name"] for x in j["items"]], j)
r = post("/api/edit", {"ids": [mg[0]["id"], find("loud")[0]["id"]], "fields": {"kind": "comic"}}); ok(r["changed"] == 1 and find("loud", kind="audio"), "only comics and magazines can be moved"); cl = [x for x in get("/api/summary")["libraries"] if x["path"].endswith("/Comics")][0]; post(f"/api/libraries/{cl['id']}", {"action": "scan", "full": True}); wait(); ok(get(f"/api/book/{mg[0]['id']}")["kind"] == "comic", "a rescan keeps the move"); post(f"/api/undo/{r['batch']}"); ok(get(f"/api/book/{mg[0]['id']}")["kind"] == "magazine", "undone")
os.makedirs(T + "/z/Magazines"); M.cbz(T + "/z/Magazines/Orbit/Orbit 12.cbz", "Orbit", 3); post("/api/libraries", {"path": T + "/z/Magazines", "kind": "comics"}); wait(); ok(find("orbit")[0]["kind"] == "magazine", "a library that starts at the Magazines folder")
ok(get("/api/authors")["total"] > 5 and get("/api/authors?kind=magazine")["total"] == 0 and get("/api/books?per=5&page=1&kind=ebook")["total"] > 10, "totals for the page box")
post("/api/settings", {"look": {"mode": "dark", "main": "#531d2a", "acc": "#dcb671"}}); ok(b'data-mode="dark" style="--main:#531d2a;--acc:#dcb671"' in c.get("/").data, "colours in the page"); ok(c.post("/api/settings", json={"look": {"mode": "dark", "main": "red;}", "acc": "#000000"}}, headers=HD).status_code == 400, "only colours")
# comics: rules from the Comic & Magazine Organizer
for n, w in {"Batman 012A (2016)": ("Batman", "12A", "", "2016", 0), "PC Magazin Nr. 5 2019": ("PC Magazin", "5", "", "2019", 0), "National Geographic - March-April 2020": ("National Geographic", "", "", "2020", 3), "Wired - 2021 03": ("Wired", "", "", "2021", 3),
             "Naruto c045": ("Naruto", "45", "", "", 0), "Mad #250 [Oct 1984]": ("Mad", "250", "", "1984", 10), "Saga v03 (2014)": ("Saga", "", "3", "2014", 0), "X-Men - Days of Future Past": ("X-Men - Days of Future Past", "", "", "", 0), "Blade Runner 2049 05 (2019)": ("Blade Runner 2049", "5", "", "2019", 0)}.items():
    g = S.parse_comic(n); ok((g["series"], g["number"], g["volume"], g["year"], g["month"]) == w, (n, g))
# a genuine RAR comic: read it, then turn it into .cbz
import struct, zlib, io; from PIL import Image


def rar(files):
    def block(kind, flags, body, data=b""): h = struct.pack("<BHH", kind, flags, 7 + len(body)) + body; return struct.pack("<H", zlib.crc32(h) & 0xffff) + h + data
    out = b"Rar!\x1a\x07\x00" + block(0x73, 0, b"\0" * 6)
    for n, d in files: out += block(0x74, 0x8000, struct.pack("<IIBIIBBHI", len(d), len(d), 3, zlib.crc32(d), 0x4A214000, 20, 0x30, len(n), 0o100644) + n.encode(), d)
    return out + block(0x7b, 0x4000, b"")


def jpg(c): b = io.BytesIO(); Image.new("RGB", (60, 90), c).save(b, "JPEG"); return b.getvalue()


os.makedirs(T + "/cbr/Hellboy"); pages = [("p2.jpg", jpg("red")), ("p1.jpg", jpg("blue")), ("p10.jpg", jpg("green"))]
open(T + "/cbr/Hellboy/Hellboy 003A (1994).cbr", "wb").write(rar(pages)); open(T + "/cbr/Hellboy/Hellboy 004 (1994).cb7", "wb").write(b"7z\xbc\xaf\x27\x1c" + b"x" * 90); open(T + "/cbr/Wired 2021-03.pdf", "wb").write(b"%PDF-1.4 cut short")
post("/api/libraries", {"path": T + "/cbr", "kind": "comics"}); wait(); hb = find("hellboy", sort="series"); h3 = [x for x in hb if x["series_index"] == "3A"][0]; d = get(f"/api/book/{h3['id']}")
ok(not d["health"] and c.get(f"/page/{h3['id']}/0").status_code == 200 and c.get(f"/page/{h3['id']}/0").data == pages[1][1], (d["health"], "RAR pages in order"))
ok("7-Zip" in get(f"/api/book/{[x for x in hb if x['id'] != h3['id']][0]['id']}")["health"], "7-Zip comic is flagged"); ok("cut short" in get(f"/api/book/{find('wired')[0]['id']}")["health"], "broken PDF flagged")
os.makedirs(T + "/cbzout"); post("/api/run/export", {"ids": [h3["id"]], "dest": T + "/cbzout", "cbz": True}); wait(); z = [os.path.join(a, f) for a, _, fs in os.walk(T + "/cbzout") for f in fs]; ok(len(z) == 1 and z[0].endswith(".cbz"), z)
with zipfile.ZipFile(z[0]) as zz: ok(zz.read("p10.jpg") == pages[2][1] and b"<Number>3A" in zz.read("ComicInfo.xml") and zz.testzip() is None, zz.namelist())
if shutil.which("bsdtar"):   # a compressed RAR (sample from the rarfile project), and a page name bsdtar would take for a pattern
    r = os.path.join(H, "compressed.rar")
    with S.open_archive(r) as zr: ok([len(zr.read(n)) for n in zr.namelist()] == [2048, 2048], "compressed RAR")
    cl = S._rar().tool_setup().open_cmdline(None, "a.rar", "Page [01].jpg"); ok(cl[-1] == "Page ?01?.jpg" and cl[-3] == "a.rar" or "bsdtar" not in cl[0], cl)
# read marks and what comes next
a, b = [web.db.val("SELECT b.id FROM books b JOIN files f ON f.book_id=b.id WHERE f.path LIKE ?", (f"%Xanth #{i}%",)) for i in (1, 7)]
post("/api/mark", {"ids": [a], "read": True}); ok([x["id"] for x in get("/api/upnext")] == [b], get("/api/upnext")); post("/api/mark", {"ids": [a], "read": False}); ok(not get("/api/upnext"), "unread")
print(f"All {n_ok} checks passed"); shutil.rmtree(T, ignore_errors=True)
