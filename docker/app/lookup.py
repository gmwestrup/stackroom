"""Stackroom - web lookup.

Asks several book services at once, throws away look-alikes ("Summary of ...",
another author's book with the same title), and only calls a book VERIFIED when
an ISBN/ASIN matches or independent services agree on title and author. Each field
is then taken from the service that is best at it, and remembers where it came from.
"""
import concurrent.futures as cf
import hashlib
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from html import unescape

import core
import dedupe
import enrich
from library_db import author_key
from names import clean_title, normalize_author
from store import fmt_index, split_authors, language

APP = "Stackroom"                                # web.py adds the version
GAP = {"openlibrary.org": 1.05, "www.googleapis.com": 0.25, "api.audible.com": 0.5, "api.audnex.us": 0.35,
       "api.hardcover.app": 1.05, "comicvine.gamespot.com": 1.1,
       "itunes.apple.com": 3.1, "librivox.org": 1.0, "api.audiobookcovers.com": 1.0}
SOURCES = ("Hardcover", "Open Library", "Google Books", "Audible", "Apple Books", "LibriVox")
REGIONS = {"us": "com", "uk": "co.uk", "ca": "ca", "au": "com.au", "de": "de", "fr": "fr", "it": "it", "es": "es", "in": "in", "jp": "co.jp"}
APPLE = {"uk": "gb"}


class SourceDown(Exception):
    pass


class Net:
    """Polite fetching: one queue per service, slows down when asked to."""

    def __init__(self):
        self.next, self.locks, self.off = {}, {}, {}
        self.guard = threading.Lock()
        self.contact = ""

    def get(self, url, data=None, headers=None, timeout=20):
        host = urllib.parse.urlparse(url).netloc
        with self.guard:
            lock = self.locks.setdefault(host, threading.Lock())
        with lock:
            until, why = self.off.get(host, (0, ""))
            if time.time() < until:
                raise SourceDown(why)
            for attempt in range(3):
                gap = GAP.get(host, 0.5)
                if host == "openlibrary.org" and self.contact:
                    gap = 0.36                       # identified apps may ask three times a second
                time.sleep(max(0, self.next.get(host, 0) - time.time()))
                self.next[host] = time.time() + gap
                ua = f"{APP} ({self.contact})" if self.contact else APP
                try:
                    return self._raw(url, data, {"User-Agent": ua, **(headers or {})}, timeout)
                except urllib.error.HTTPError as e:
                    if e.code == 404:
                        return {}
                    if e.code in (429, 503) and attempt < 2 and host != "www.googleapis.com":
                        try:
                            wait = min(60, int(e.headers.get("Retry-After") or 0))
                        except ValueError:
                            wait = 0
                        time.sleep(wait or 5 * (attempt + 1))
                        continue
                    why = {401: "the key was refused", 403: "access was refused (daily limit or key)",
                           429: "daily limit reached"}.get(e.code, f"error {e.code}")
                    if e.code in (401, 403, 429):
                        self.off[host] = (time.time() + 1800, why)   # stop knocking for half an hour
                    raise SourceDown(why)
                except (OSError, ValueError) as e:
                    if attempt == 2:
                        self.off[host] = (time.time() + 60, "can't be reached")
                        raise SourceDown("can't be reached") from e
                    time.sleep(1 + attempt)
            raise SourceDown("not answering")

    def _raw(self, url, data, headers, timeout):
        req = urllib.request.Request(url, data=data, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read(12_000_000).decode("utf-8", "ignore"))


net = Net()


def plain(s):
    s = re.sub(r"(?i)<\s*(?:br|/p)[^>]*>", "\n", s or "")
    s = unescape(re.sub(r"<[^>]+>", "", s))
    return re.sub(r"\n\s*\n+", "\n\n", re.sub(r"[ \t\r]+", " ", s)).strip()


# ---------------------------------------------------------------------------
# One function per service -> list of records in the same shape
# ---------------------------------------------------------------------------
def openlibrary(title, author, isbn, keys):
    p = {"limit": 6, "fields": "key,title,subtitle,author_name,first_publish_year,isbn,cover_i,publisher,language,"
                               "subject,edition_count,series_name,series_position"}
    if isbn:
        p["isbn"] = isbn
    else:
        p["title"] = title
        if author:
            p["author"] = author
    d = net.get("https://openlibrary.org/search.json?" + urllib.parse.urlencode(p))
    out = []
    for x in d.get("docs", []):
        first = lambda v: (v[0] if isinstance(v, list) and v else v) or ""
        out.append({"title": x.get("title", ""), "subtitle": x.get("subtitle", ""), "authors": x.get("author_name") or [],
                    "year": str(x.get("first_publish_year") or ""), "isbns": x.get("isbn") or [],
                    "series": str(first(x.get("series_name"))), "index": str(first(x.get("series_position"))),
                    "cover": f"https://covers.openlibrary.org/b/id/{x['cover_i']}-L.jpg" if x.get("cover_i") else "",
                    "pop": x.get("edition_count") or 0})
    return out


def google(title, author, isbn, keys):
    q = f"isbn:{isbn}" if isbn else f'intitle:"{title}"' + (f' inauthor:"{author}"' if author else "")
    p = {"q": q, "maxResults": 8, "printType": "books"}
    if keys.get("google"):
        p["key"] = keys["google"]
    d = net.get("https://www.googleapis.com/books/v1/volumes?" + urllib.parse.urlencode(p))
    out = []
    for it in d.get("items", []):
        v = it.get("volumeInfo", {})
        img = v.get("imageLinks") or {}
        c = img.get("extraLarge") or img.get("large") or img.get("medium") or img.get("thumbnail") or ""
        if c:
            c = re.sub(r"&zoom=\d", "", c.replace("http://", "https://").replace("&edge=curl", "")) + "&fife=w1000"
        out.append({"title": v.get("title", ""), "subtitle": v.get("subtitle", ""), "authors": v.get("authors") or [],
                    "edition_year": (v.get("publishedDate") or "")[:4], "publisher": v.get("publisher", ""),
                    "description": plain(v.get("description")), "language": v.get("language", ""),
                    "isbns": [i.get("identifier", "") for i in v.get("industryIdentifiers", [])], "cover": c,
                    "tags": [t.split("/")[-1].strip() for t in v.get("categories") or []],
                    "pop": v.get("ratingsCount") or 0})
    return out


def audible(title, author, isbn, keys, asin="", duration=0):
    base = f"https://api.audible.{REGIONS.get(keys.get('region'), 'com')}/1.0/catalog/products"
    g = {"response_groups": enrich.AUDIBLE_GROUPS, "image_sizes": "2400,1024,500"}
    if asin:
        d = net.get(f"{base}/{urllib.parse.quote(asin)}?" + urllib.parse.urlencode(g))
        prods = [d["product"]] if (d.get("product") or {}).get("title") else []
        if not prods:                                       # sold in another country, or no longer sold
            return audnexus_book(asin, keys.get("region") or "us")
    else:
        p = {**g, "title": title, "num_results": 10, "products_sort_by": "Relevance"}
        if author:
            p["author"] = author
        prods = net.get(base + "?" + urllib.parse.urlencode(p)).get("products", [])
    return audible_rows(prods)


def audible_rows(prods):
    out = []
    for x in prods:
        if not x.get("title"):
            continue
        r = enrich._audible_record(x)
        out.append({"title": r["title"], "subtitle": r["subtitle"], "asin": r["asin"], "runtime": r["runtime"],
                    "authors": [a.get("name", "") for a in x.get("authors") or []
                                if not re.search(r" - (translator|introduction|foreword|editor|contributor|afterword)", a.get("name", ""), re.I)],
                    "narrator": r["narrator"], "series": r["series"], "index": r["series_index"],
                    "edition_year": r["year"], "publisher": r["publisher"], "language": r["language"],
                    "description": plain(x.get("publisher_summary") or r["description"]),
                    "tags": [t.strip() for t in r["genres"].split(",") if t.strip()], "cover": r["cover_url"]})
    return out


def audible_words(q, keys):
    """One box with title and author in it."""
    base = f"https://api.audible.{REGIONS.get(keys.get('region'), 'com')}/1.0/catalog/products?"
    d = net.get(base + urllib.parse.urlencode({"response_groups": enrich.AUDIBLE_GROUPS, "image_sizes": "1024,500", "keywords": q,
                                               "num_results": 15, "products_sort_by": "Relevance"}))
    return audible_rows(d.get("products", []))


def audnexus_book(asin, first="us"):
    for reg in dict.fromkeys((first, "us", "uk", "ca", "au", "de")):
        x = net.get(f"https://api.audnex.us/books/{urllib.parse.quote(asin)}?region={reg}")
        if x.get("title"):
            s = x.get("seriesPrimary") or {}
            no = re.search(r"\d+(?:\.\d+)?", str(s.get("position") or ""))
            return [{"title": x["title"], "subtitle": x.get("subtitle") or "", "asin": x.get("asin") or asin,
                     "runtime": (x.get("runtimeLengthMin") or 0) * 60, "authors": [a.get("name", "") for a in x.get("authors") or []],
                     "narrator": ", ".join(a.get("name", "") for a in x.get("narrators") or []), "series": s.get("name") or "",
                     "index": no.group(0) if no else "", "edition_year": (x.get("releaseDate") or "")[:4], "publisher": x.get("publisherName") or "",
                     "language": x.get("language") or "", "description": plain(x.get("summary") or x.get("description")),
                     "tags": [t.get("name", "") for t in x.get("genres") or [] if t.get("type") == "genre"], "cover": x.get("image") or ""}]
    return []


def chapters(asin, region="us"):
    """Chapter names and times from Audible, by way of Audnexus."""
    for reg in dict.fromkeys((region or "us", "us", "uk")):
        d = net.get(f"https://api.audnex.us/books/{urllib.parse.quote(asin)}/chapters?region={reg}")
        if d.get("chapters"):
            return {"length": (d.get("runtimeLengthMs") or 0) / 1000, "sure": bool(d.get("isAccurate")),
                    "intro": (d.get("brandIntroDurationMs") or 0) / 1000,
                    "chapters": [{"t": c.get("title") or f"Chapter {i}", "s": (c.get("startOffsetMs") or 0) / 1000}
                                 for i, c in enumerate(d["chapters"], 1)]}
    return None


def apple(title, author, isbn, keys):
    """Apple Books: a second opinion on audiobooks, with large covers."""
    reg = keys.get("region") or "us"
    p = {"term": f"{title} {author}".strip(), "media": "audiobook", "entity": "audiobook", "limit": 10, "country": APPLE.get(reg, reg)}
    d = net.get("https://itunes.apple.com/search?" + urllib.parse.urlencode(p))
    out = []
    for x in d.get("results", []):
        t = x.get("collectionName") or x.get("trackName") or ""
        if not t:
            continue
        t = re.sub(r"\s*[(\[](?:un)?abridged[^)\]]*[)\]]", "", t, flags=re.I)
        ser = re.search(r"\s*[(\[:]\s*([^()\[\]:]+?),?\s+(?:book|volume|vol\.?)\s+(\d+(?:\.\d+)?)\s*[)\]]?\s*$", t, re.I)
        parts, who = re.split(r"\s*(?:,|&)\s*", x.get("artistName") or ""), []
        for a in parts:                                         # "Rick Hanson, PhD" is one person
            if a and " " not in a and who:
                continue
            if a:
                who.append(a)
        out.append({"title": t[:ser.start()].strip() if ser else t, "subtitle": "", "authors": who[:4],
                    "series": ser.group(1).strip() if ser else "", "index": ser.group(2) if ser else "",
                    "edition_year": (x.get("releaseDate") or "")[:4], "description": plain(x.get("description")),
                    "tags": [x["primaryGenreName"]] if x.get("primaryGenreName") not in (None, "Audiobooks") else [],
                    "cover": re.sub(r"/\d+x\d+bb(?=\.\w+$)", "/1400x1400bb", x.get("artworkUrl100") or x.get("artworkUrl60") or "")})
    return out


def librivox(title, author, isbn, keys):
    """Free recordings of old books, read by volunteers: no shop knows these."""
    t = re.sub(r"(?i)^(?:the|an?)\s+", "", title)
    d = net.get("https://librivox.org/api/feed/audiobooks/?" + urllib.parse.urlencode(
        {"title": "^" + t, "format": "json", "extended": 1, "coverart": 1, "limit": 8}))
    out = []
    for x in d.get("books") or [] if isinstance(d.get("books"), list) else []:
        read = []
        for s in x.get("sections") or []:
            read += [r.get("display_name", "") for r in s.get("readers") or []]
        names = list(dict.fromkeys(r for r in read if r))
        out.append({"title": x.get("title", ""), "subtitle": "", "authors": [f"{a.get('first_name', '')} {a.get('last_name', '')}".strip() for a in x.get("authors") or []],
                    "narrator": ", ".join(names) if len(names) <= 4 else "LibriVox Volunteers", "runtime": x.get("totaltimesecs") or 0,
                    "year": str(x.get("copyright_year") or "") if str(x.get("copyright_year") or "0") != "0" else "", "publisher": "LibriVox",
                    "language": x.get("language") or "", "description": plain(x.get("description")),
                    "tags": [g.get("name", "") for g in x.get("genres") or []], "cover": x.get("coverart_jpg") or ""})
    return out


def audiobook_covers(title, author):
    d = net.get("https://api.audiobookcovers.com/cover/bytext/?" + urllib.parse.urlencode({"q": f"{title} {author}".strip()}))
    out = []
    for x in d[:8] if isinstance(d, list) else []:
        v = x.get("versions") or {}
        u = ((v.get("jpeg") or v.get("webp") or v.get("png") or {}).get("original")) or ""
        if u:
            out.append({"url": u, "source": "AudiobookCovers"})
    return out


def audnexus(asin):
    d = net.get(f"https://api.audnex.us/books/{urllib.parse.quote(asin)}?region=us")
    s = d.get("seriesPrimary") or {}
    return s.get("name") or "", str(s.get("position") or "")


HC = """query S($q: String!) { search(query: $q, query_type: "Book", per_page: 8, page: 1) { results } }"""


def hardcover(title, author, isbn, keys):
    tok = re.sub(r"(?i)^bearer\s+", "", keys["hardcover"].strip())
    d = net.get("https://api.hardcover.app/v1/graphql", json.dumps(
        {"query": HC, "variables": {"q": isbn or f"{title} {author}".strip()}}).encode(),
        {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})
    if d.get("errors"):
        raise SourceDown(str(d["errors"][0].get("message", "refused the question"))[:120])
    r = ((d.get("data") or {}).get("search") or {}).get("results") or {}
    if isinstance(r, str):
        r = json.loads(r)
    hits = r.get("hits", []) if isinstance(r, dict) else r
    out = []
    for h in hits:
        x = h.get("document", h)
        fs = x.get("featured_series") or {}
        name = ((fs.get("series") or {}).get("name") or fs.get("name") or "") if isinstance(fs, dict) else str(fs)
        pos = x.get("featured_series_position")
        if pos is None and isinstance(fs, dict):
            pos = fs.get("position")
        img = x.get("image")
        out.append({"title": x.get("title", ""), "subtitle": x.get("subtitle") or "", "authors": x.get("author_names") or [],
                    "year": str(x.get("release_year") or ""), "series": name or (x.get("series_names") or [""])[0],
                    "index": "" if pos is None else str(pos), "description": plain(x.get("description")),
                    "isbns": x.get("isbns") or [], "tags": x.get("genres") or [],
                    "cover": (img.get("url") if isinstance(img, dict) else img) or "", "pop": x.get("users_count") or 0})
    return out


# ---------------------------------------------------------------------------
# Judging
# ---------------------------------------------------------------------------
LOOKALIKE = re.compile(r"\b(summary|study guide|sparknotes|cliffsnotes|workbook|analysis|companion|trivia|quiz|coloring|"
                       r"colouring|unofficial|conversation starters|sampler|preview|excerpt|teacher'?s guide|lesson plans?|"
                       r"boxed? set|bundle|collection|omnibus|books? \d+\s*[-\u2013]\s*\d+|screenplay|graphic novel|"
                       r"abridged|adaptation|dramati[sz]ed)\b", re.I)
SHELF = re.compile(r"\b(collection|library|classics|bestsellers?|reads|book club|penguin|vintage|gateway|masterworks|"
                   r"short stor(?:y|ies)|(?:non-?\s*)?fiction|genre|anthology|audiobooks?|omnibus|box ?set)\b", re.I)


def ratio(a, b):
    a, b = dedupe.norm_title(a), dedupe.norm_title(b)
    if not a or not b:
        return 0.0
    try:
        from rapidfuzz import fuzz
        return fuzz.ratio(a, b) / 100
    except ImportError:
        return core.similar(a, b)


def title_match(r, title):
    main = re.split(r"\s*:\s+", title)[0]
    full = f"{r['title']} {r.get('subtitle') or ''}"
    s = max(ratio(r["title"], title), ratio(full, title))
    if s < 0.9 and len(main) > 3:                       # subtitle on one side only
        s = max(s, 0.95 * max(ratio(r["title"], main), ratio(re.split(r"\s*:\s+", r["title"])[0], main)))
    if dedupe.numbers(dedupe.norm_title(r["title"])) != dedupe.numbers(dedupe.norm_title(title)) and s < 0.97:
        s -= 0.25                                       # "Book 1" is never "Book 2"
    return s


def author_match(r, author):
    mine = [author_key(a) for a in split_authors(author)]
    best = 0.0
    for a in r["authors"]:
        k = author_key(normalize_author(a))
        for m in mine:
            if k == m:
                return 1.0
            kt, mt = k.split(), m.split()
            if kt and mt and kt[-1] == mt[-1]:          # same surname: "S. King" / "Stephen King"
                same_initial = kt[0][:1] == mt[0][:1]
                best = max(best, 0.9 if same_initial and (len(kt[0]) == 1 or len(mt[0]) == 1 or kt[0] == mt[0])
                           else 0.75 if same_initial else 0.45)
            try:
                from rapidfuzz import fuzz
                s = fuzz.token_sort_ratio(k, m) / 100
            except ImportError:
                s = core.similar(k, m)
            best = max(best, s if s >= 0.85 else s * 0.5)
    return best


def judge(r, b, isbn, asin):
    """0-100: how surely this record is this book."""
    t = title_match(r, b["title"])
    a = author_match(r, b["author"]) if b["author"] else None
    r["narrator_swap"] = False
    if b["author"] and (a or 0) < 0.6 and r.get("narrator") and \
            author_key(split_authors(b["author"])[0]) in {author_key(n) for n in r["narrator"].split(",")}:
        a, r["narrator_swap"] = 0.95, True              # the "author" is this edition's narrator
    ids = {re.sub(r"[^0-9Xx]", "", str(i)).upper() for i in r.get("isbns") or []}
    hit = bool(isbn and same_isbn(isbn, ids)) or bool(asin and r.get("asin") == asin)
    s = t * 60 + (0.55 if a is None else a) * 40
    if hit:
        # an ISBN picked out of the wrong page is still wrong: the title must roughly agree
        s = max(s, 97 if t >= 0.55 or (a or 0) >= 0.9 and t > 0.3 else s)
    junk = LOOKALIKE.search(f"{r['title']} {r.get('subtitle') or ''}")
    if junk and not re.search(re.escape(junk.group(1)), b["title"], re.I):
        s -= 35
    if b["duration"] and r.get("runtime"):
        d = abs(r["runtime"] - b["duration"]) / b["duration"]
        s += 6 if d < 0.03 else 0 if d < 0.08 else -15
        if d < 0.03 and t > 0.8:
            hit = True
    if b.get("narrator") and r.get("narrator") and not r["narrator_swap"]:       # which recording is it?
        mine = {author_key(n) for n in re.split(r"\s*[,&;]\s*", b["narrator"]) if n}
        s += 3 if mine & {author_key(n) for n in re.split(r"\s*[,&;]\s*", r["narrator"])} else -4
    if b["series_index"] and r.get("index") and r.get("series") and ratio(r["series"], b["series"]) > 0.8 \
            and fmt_index(r["index"]) != fmt_index(b["series_index"]):
        s -= 15
    if enrich.is_generic_title(b["title"]) and not hit and (a or 0) < 0.85:
        s = min(s, 55)
    r["score"], r["hit"], r["t"], r["a"] = max(0, min(100, round(s))), hit, t, (0 if a is None else a)
    return r["score"]


def to13(i):
    i = re.sub(r"[^0-9Xx]", "", i or "")
    if len(i) == 10:
        d = "978" + i[:9]
        return d + str((10 - sum(int(c) * (1 if n % 2 == 0 else 3) for n, c in enumerate(d)) % 10) % 10)
    return i


def same_isbn(i, ids):
    return to13(i) in {to13(x) for x in ids}


def tidy_series(name, title, authors):
    s = re.sub(r"\s*[(\[][^)\]]*[)\]]\s*$", "", name or "").strip()
    s = re.sub(r"(?i)^(?:the\s+)?(.*?)\s+(?:series|novels?|mysteries|books|chronological order)$",
               lambda m: m.group(0) if m.group(0).lower().endswith("mysteries") else m.group(1), s).strip()
    for a in authors:
        s = re.sub(r"(?i)^%s(?:'s)?\s*[:\-]?\s+(?=\S)" % re.escape(a), "", s)
    s = re.sub(r"\s*(?:#|,?\s*book)\s*\d+$", "", s, flags=re.I).strip(" ,-:")
    if len(s) < 2 or SHELF.search(s) or s.lower() in {a.lower() for a in authors}:
        return ""
    return s


def own_name(s, r, known):
    """Audible gives single books a "series" named after the book ("Innocence" #1). It is only
    a series if your library, or a service that isn't Audible, says so too."""
    return ratio(s, r["title"]) > 0.95 and (not r.get("index") or (
        r["source"] in ("Audible", "Audnexus") and dedupe.norm_title(s) not in known))


def pick(votes, prefer=()):
    """Most common value (by a normalised key), best-ranked source breaking ties."""
    if not votes:
        return None
    keys = Counter(k for k, _, _ in votes)
    rank = {s: i for i, s in enumerate(prefer)}
    return min(votes, key=lambda v: (-keys[v[0]], rank.get(v[2], 9)))


def combine(b, recs, isbn, known_series):
    """Field-by-field best answer from the records that really are this book."""
    good = sorted((r for r in recs if r["score"] >= 80), key=lambda r: (-r["score"], -(r.get("pop") or 0)))
    best = {}
    for r in good:                                     # the best record of each service
        best.setdefault(r["source"], r)
    if not best:
        return {}, {}, ""
    rs = list(best.values())
    hit = any(r["hit"] for r in rs)
    agree = [r for r in rs if r["t"] >= 0.88 and r["a"] >= 0.85]
    level = "verified" if hit or len(agree) >= 2 else "likely" if rs[0]["score"] >= 88 else "check"
    if not b["author"] and level == "check":
        # nothing to compare the author with: do separate services name the same one?
        who = Counter(author_key(r["authors"][0]) for r in rs if r["authors"] and r["t"] >= 0.95)
        if who and who.most_common(1)[0][1] >= 2 and not enrich.is_generic_title(b["title"]):
            top = who.most_common(1)[0][0]
            best = {k: r for k, r in best.items() if r["authors"] and author_key(r["authors"][0]) == top}
            rs, level = list(best.values()), "likely"
    f, src = {}, {}

    def put(k, v, s):
        if v:
            f[k], src[k] = v, s
    # author
    v = [(" ".join(sorted(author_key(a) for a in r["authors"][:3])), r["authors"][:4], r["source"]) for r in rs if r["authors"]]
    p = pick(v, ("Hardcover", "Open Library", "Google Books", "Audible"))
    names = [normalize_author(a) for a in p[1]] if p else []
    put("author", " & ".join(dict.fromkeys(n for n in names if n)), p[2] if p else "")
    # series: only from services that track it, never a publisher's shelf, never the title itself
    v = []
    for r in rs:
        s = tidy_series(r.get("series"), r["title"], names)
        if s and not own_name(s, r, known_series):
            v.append((dedupe.norm_title(s), (s, fmt_index(r.get("index"))), r["source"]))
    p = pick(v, ("Hardcover", "Audnexus", "Audible", "Open Library"))
    if p:
        s, i = p[1]
        i = i or next((x[1][1] for x in v if x[0] == p[0] and x[1][1]), "")
        s = known_series.get(dedupe.norm_title(s), s)   # spell it the way your library already does
        put("series", s, p[2])
        put("series_index", i, p[2])
    # title
    v = []
    for r in rs:
        c = clean_title(r["title"], f.get("author", ""), f.get("series", ""), f.get("series_index", ""))[0].get("title", r["title"])
        v.append((dedupe.norm_title(c), c, r["source"]))
    p = pick(v, ("Hardcover", "Open Library", "Google Books", "Audible"))
    put("title", core.title_case_if_shouty(p[1]), p[2])
    sb = next((((r.get("subtitle") or "").strip(), r["source"]) for r in rs if r.get("subtitle") and r["t"] >= 0.88
               and not re.search(r"(?i)\b(?:book|volume|vol|part)\s*\w+\b.*|^an?\s+(?:novel|thriller|mystery|novella)$|unabridged", r["subtitle"])
               and dedupe.norm_title(r["subtitle"]) not in dedupe.norm_title(f.get("title", ""))
               and not (f.get("series") and dedupe.norm_title(f["series"]) in dedupe.norm_title(r["subtitle"]))), None)
    if sb and ":" not in b["title"]:
        put("subtitle", *sb)
    # first publication, not the year of some reprint
    ys = [(r["year"], r["source"]) for r in rs if re.fullmatch(r"\d{4}", r.get("year") or "") and "1000" < r["year"]]
    if ys:
        put("year", *min(ys))
    elif b["kind"] == "audio" or hit:
        y = next(((r["edition_year"], r["source"]) for r in rs if re.fullmatch(r"\d{4}", r.get("edition_year") or "")), None)
        if y:
            put("year", *y)
    # edition details only from a record that is this very edition
    ed = next((r for r in rs if r["hit"] and r.get("publisher")), None)
    if ed:
        put("publisher", ed["publisher"], ed["source"])
    if isbn and any(r["hit"] for r in rs):
        put("isbn", to13(isbn), "The book itself")
    sound = next((best[s] for s in ("Audible", "LibriVox") if s in best and best[s]["score"] >= 90
                  and (s != "LibriVox" or best[s]["hit"])), None)            # a volunteer's name only when the length matches, too
    if b["kind"] == "audio" and sound:
        for k in ("asin", "narrator", "publisher"):
            put(k, sound.get(k), sound["source"])
    order = ("Audible", "Apple Books", "Hardcover", "LibriVox", "Google Books") if b["kind"] == "audio" else ("Hardcover", "Google Books", "Audible")
    d = [(best[s]["description"], s) for s in order if s in best and len(best[s].get("description") or "") > 60]
    if d:
        put("description", *d[0])
    g = next(((best[s]["tags"], s) for s in ("Hardcover", "Google Books", "Audible", "Apple Books", "LibriVox") if s in best and best[s].get("tags")), None)
    if g:
        put("tags", ", ".join(dict.fromkeys(t for t in g[0][:5] if len(t) < 40)), g[1])
    lg = next(((language(r["language"]), r["source"]) for r in rs if r.get("language")), None)
    if lg:
        put("language", *lg)
    return f, src, level


def find(store, b, keys, force=False, isbn_scan=True, runner=None, wide=False):
    """Everything the web knows about one book."""
    b = {k: (b[k] if b[k] is not None else "") for k in ("id", "kind", "title", "author", "series", "series_index", "isbn", "asin", "duration", "narrator")}
    isbn = enrich.valid_isbn(b["isbn"])
    paths = [f["path"] for f in store.files(b["id"])] if b["id"] else []
    from_text = False
    if not isbn and isbn_scan and b["kind"] == "ebook" and paths:
        class X:
            files = paths[:3]
        try:
            isbn = enrich.find_isbn(enrich.ebook_front_text(X))
            from_text = bool(isbn)
        except Exception:
            pass
    asin = b["asin"].upper() if b["kind"] == "audio" and re.fullmatch(r"[A-Z0-9]{10}", b["asin"].upper()) else ""
    title = clean_title(b["title"], b["author"], b["series"], b["series_index"])[0].get("title", b["title"])
    title = re.sub(r"\s*[(\[][^)\]]*[)\]]", "", title).strip() or b["title"]
    if b["kind"] == "audio":
        title = re.sub(r"\s+-\s+(?:BBC|Dramatized)$", "", title)      # the shop knows it by the book's name
    b["title"] = title
    who = (split_authors(b["author"]) or [""])[0]
    short = re.split(r"\s*:\s+", title)[0] if len(title) > 40 else title
    calls = []
    if keys.get("hardcover"):
        calls.append(("Hardcover", hardcover, {}))
    calls.append(("Open Library", openlibrary, {}))
    if keys.get("google") or not (set(keys) - {"region", "off"}):
        calls.append(("Google Books", google, {}))
    calls.append(("Audible", audible, {"asin": asin}))        # for ebooks too: it knows series numbers

    def ask(name, fn, kw, t, a, i):
        key = "sr2:" + hashlib.sha1(json.dumps([name, t.lower(), a.lower(), i, kw] + ([keys["region"]] if keys.get("region", "us") != "us" and name in ("Audible", "Apple Books") else [])).encode()).hexdigest()
        r = None if force else store.decisions.cache_get(key, 90)
        if r is None:
            r = fn(t, a, i, keys, **kw)
            store.decisions.cache_put(key, r)
        return [dict(x, source=name) for x in r if x.get("title")]

    def one(c):
        name, fn, kw = c
        recs = []
        if isbn and name != "Audible":
            recs = ask(name, fn, kw, "", "", isbn)
        for r in recs:
            judge(r, b, isbn, asin)
        if not any(r["score"] >= 90 for r in recs):
            recs += ask(name, fn, kw, title, who, "")
            if kw.get("asin") and not recs:
                recs = ask(name, fn, {"asin": ""}, title, who, "")
            for r in recs:
                judge(r, b, isbn, asin)
            if not any(r["score"] >= 80 for r in recs) and (short != title or b["kind"] == "audio" and who):
                more = ask(name, fn, {"asin": ""} if kw else {}, short, "" if short == title else who, "")
                for r in more:
                    judge(r, b, isbn, asin)
                recs += more
        if name == "Audible":
            recs.sort(key=lambda r: -r["score"])
            if recs and recs[0]["score"] >= 85 and recs[0].get("asin"):
                try:
                    key = "ax:" + recs[0]["asin"]
                    got = None if force else store.decisions.cache_get(key, 90)
                    if got is None:
                        got = audnexus(recs[0]["asin"])
                        store.decisions.cache_put(key, got)
                    s, i = got
                    if s:
                        recs[0]["series"], recs[0]["index"] = s, i or recs[0].get("index", "")
                except SourceDown:
                    pass
        return recs
    recs, down = [], {}
    ex = runner or cf.ThreadPoolExecutor(5)
    calls = [c for c in calls if c[0] not in keys.get("off", ())]
    more = [c for c in (("Apple Books", apple, {}), ("LibriVox", librivox, {})) if b["kind"] == "audio" and c[0] not in keys.get("off", ())]

    def go(cs):
        futs = {ex.submit(one, c): c[0] for c in cs}
        for fu in cf.as_completed(futs):
            try:
                recs.extend(fu.result())
            except SourceDown as e:
                down[futs[fu]] = str(e)
            except Exception as e:
                down[futs[fu]] = f"sent something unexpected ({type(e).__name__})"
    go(calls + (more if wide else []))
    if more and not wide and combine(b, recs, isbn, series_names(store))[2] != "verified":
        go(more)                                                # Apple allows few questions a minute, so only when it helps
        calls = calls + more
    elif wide:
        calls = calls + more
    if not runner:
        ex.shutdown()
    if down and len(down) == len(calls):
        raise ConnectionError("None of the book services could be reached: " +
                              "; ".join(f"{k} {v}" for k, v in down.items()))
    known = series_names(store)
    f, src, level = combine(b, recs, isbn, known)
    if isbn and from_text and not any(r["hit"] for r in recs):
        f.pop("isbn", None)
    cov = covers(recs, b["kind"])
    if wide and b["kind"] == "audio" and "AudiobookCovers" not in keys.get("off", ()):
        try:
            cov += audiobook_covers(title, who)
        except Exception:
            pass                                                # only extra pictures: never worth an error
    recs.sort(key=lambda r: -r["score"])
    seen, matches = set(), []
    for r in recs:
        k = (r["source"], dedupe.norm_title(r["title"]), r.get("index"), tuple(r["authors"][:1]))
        if r["score"] < 40 or k in seen:
            continue
        seen.add(k)
        matches.append({"source": r["source"], "score": r["score"], "hit": r["hit"], "cover": r.get("cover", ""),
                        "fields": record_fields(r, b["kind"], known)})
    return {"level": level or "none", "fields": f, "sources": src, "covers": cov, "matches": matches[:15], "down": down,
            "swap": any(r.get("narrator_swap") and r["score"] >= 90 for r in recs)}


def record_fields(r, kind, known):
    names = [normalize_author(a) for a in r["authors"][:4]]
    s = tidy_series(r.get("series"), r["title"], names)
    s = "" if s and own_name(s, r, known) else s
    t = clean_title(r["title"], " & ".join(names), s, r.get("index") or "")[0].get("title", r["title"])
    f = {"title": t, "subtitle": r.get("subtitle") or "", "author": " & ".join(n for n in names if n), "series": known.get(dedupe.norm_title(s), s) if s else "",
         "series_index": fmt_index(r.get("index")) if s else "", "year": r.get("year") or r.get("edition_year", ""),
         "publisher": r.get("publisher", ""), "language": language(r.get("language")),
         "description": r.get("description", ""), "tags": ", ".join((r.get("tags") or [])[:5])}
    if kind == "audio":
        f.update(narrator=r.get("narrator", ""), asin=r.get("asin", ""))
    return {k: v for k, v in f.items() if v}


def covers(recs, kind):
    """Best first; audiobook art is square, so ebooks only fall back to it."""
    order = {"Audible": 0 if kind == "audio" else 9, "Apple Books": 1 if kind == "audio" else 9, "Hardcover": 2, "Google Books": 4, "Open Library": 3, "LibriVox": 5}
    ok = sorted((r for r in recs if r["score"] >= 80 and r.get("cover")), key=lambda r: (order.get(r["source"], 5), -r["score"]))
    return [{"url": u, "source": s} for u, s in dict.fromkeys((r["cover"], r["source"]) for r in ok)][:12]


_ser = {"t": 0, "v": {}}


def series_names(store):
    """normalised name -> the spelling most of your books use."""
    if time.time() - _ser["t"] > 30:
        out = {}
        for s, _ in store.all("SELECT series, COUNT(*) n FROM books WHERE status='ok' AND series<>'' GROUP BY series ORDER BY n"):
            out[dedupe.norm_title(s)] = s
        _ser.update(t=time.time(), v=out)
    return _ser["v"]


def keys_of(store):
    import os
    net.contact = store.setting("contact")
    return {k: v for k, v in (("region", store.setting("region") or "us"), ("off", [x for x in store.setting("sources_off").split(",") if x]),
                              ("hardcover", os.environ.get("HARDCOVER_TOKEN") or store.setting("hardcover_token")),
                              ("google", os.environ.get("GOOGLE_BOOKS_KEY") or store.setting("google_key")),
                              ("comicvine", store.setting("comicvine_key"))) if v}


def test_sources(store):
    """Ask every service about a book we know, and say what came back."""
    keys = keys_of(store)
    net.off.clear()
    tests = [("Open Library", openlibrary, True), ("Hardcover", hardcover, "hardcover" in keys),
             ("Google Books", google, "google" in keys), ("Audible", audible, True), ("Apple Books", apple, True), ("LibriVox", librivox, True)]
    out = []
    for name, fn, on in tests:
        if not on or name in keys.get("off", ()):
            out.append({"source": name, "ok": None, "msg": "Turned off" if name in keys.get("off", ()) else "Not set up"})
            continue
        t = time.time()
        try:
            q = ("Treasure Island", "Robert Louis Stevenson") if name == "LibriVox" else ("The Way of Kings", "Brandon Sanderson")
            r = fn(*q, "", keys)
            x = next((x for x in r if ratio(x["title"], q[0]) > 0.85), None)
            msg = f"Found {x['title']} by {', '.join(x['authors'][:1])}" + \
                (f", {x['series']} #{fmt_index(x.get('index'))}" if x.get("series") else "") if x else "Answered, but didn't find the test book"
            out.append({"source": name, "ok": bool(x), "msg": f"{msg} ({time.time() - t:.1f}s)"})
        except Exception as e:
            out.append({"source": name, "ok": False, "msg": f"{name} {e}" if isinstance(e, SourceDown) else f"{type(e).__name__}: {e}"})
    return out
