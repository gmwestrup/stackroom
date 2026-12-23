"""Stand-in for the book services: same reply shapes, no internet."""
import json, re, urllib.error, urllib.parse

# title, subtitle, author, year, series, no, isbn, asin
WORLD = [("Treasure Island", "", "Robert Louis Stevenson", 1883, "", "", "9780141321004", "B000000001"),
         ("Middlemarch", "", "George Eliot", 1871, "", "", "9780141439549", "B000000002"),
         ("The Moonstone", "", "Wilkie Collins", 1868, "", "", "9780140434088", "B000000003"),
         ("The Hound of the Baskervilles", "", "Arthur Conan Doyle", 1902, "Sherlock Holmes", "5", "9780140437867", "B000000004"),
         ("A Princess of Mars", "", "Edgar Rice Burroughs", 1912, "Barsoom Series", "1", "9780143104889", "B000000005"),
         ("Emma", "", "Jane Austen", 1815, "Penguin Classics", "", "9780141439587", "B000000006"),
         ("Emma", "", "Alexander McCall Smith", 2014, "", "", "9780804197953", "B000000007"),
         ("Summary of Dracula", "", "Quick Reads", 2015, "", "", "9781111111113", ""),
         ("Dracula", "", "Bram Stoker", 1897, "", "", "9780141439846", "B000000008"),
         ("The Invisible Man", "A Grotesque Romance", "H.G. Wells", 1897, "", "", "9780141439983", "B000000009"),
         ("Invisible Man", "", "Ralph Ellison", 1952, "", "", "9780679732761", "B000000010"),
         ("White Fang", "", "Jack London", 1906, "", "", "9780141321110", "B000000011"),
         ("The Marvelous Land of Oz", "", "L. Frank Baum", 1904, "Oz (Baum)", "2", "9780486206929", "B000000012")]
CALLS, DOWN = [], set()


def pick(title, author, isbn):
    n = lambda s: re.sub(r"\W+", " ", (s or "").lower()).strip()
    if isbn: return [w for w in WORLD if w[6] == isbn]
    return [w for w in WORLD if n(title) in n(w[0]) or n(w[0]) in n(title) or n(title) in n(w[0] + " " + w[2])] if n(title) else []


def raw(url, data, headers, timeout):
    u = urllib.parse.urlparse(url); q = dict(urllib.parse.parse_qsl(u.query)); CALLS.append(url)
    if u.netloc in DOWN: raise OSError("down")
    if u.netloc == "openlibrary.org":
        return {"docs": [{"title": w[0], "subtitle": w[1], "author_name": [w[2]], "first_publish_year": w[3], "isbn": [w[6]], "cover_i": 7} for w in pick(q.get("title"), q.get("author"), q.get("isbn"))]}
    if u.netloc == "www.googleapis.com":
        if "key" not in q: raise urllib.error.HTTPError(url, 429, "quota", {}, None)
        t = re.search(r'intitle:"([^"]*)"', q["q"]); i = re.search(r"isbn:(\d+)", q["q"])
        return {"items": [{"volumeInfo": {"title": w[0], "authors": [w[2]], "publishedDate": "2003-05-01", "publisher": "Penguin", "language": "en", "description": "<p>" + "A long description. " * 5 + "</p>", "categories": ["Fiction / Classics"], "industryIdentifiers": [{"type": "ISBN_13", "identifier": w[6]}]}} for w in pick(t and t[1], "", i and i[1])]}
    if u.netloc == "api.audible.com":
        ps = [w for w in WORLD if w[7] and (u.path.endswith(w[7]) or w in pick(q.get("title") or q.get("keywords"), "", ""))]
        r = [{"title": w[0], "asin": w[7], "authors": [{"name": w[2]}], "narrators": [{"name": "Sam Reader"}], "runtime_length_min": 2, "release_date": "2010-01-01", "publisher_name": "Audio Co", "language": "english", "series": [{"title": w[4], "sequence": w[5]}] if w[4] else []} for w in ps]
        return {"product": r[0]} if u.path.count("/") > 4 and r else {"products": r}
    if u.netloc == "itunes.apple.com":
        n = q["term"].lower()
        return {"results": [{"collectionName": w[0] + " (Unabridged)", "artistName": w[2], "releaseDate": "2011-02-03T08:00:00Z", "description": "Apple says so. " * 6, "primaryGenreName": "Classics",
                             "artworkUrl100": "https://is1.mzstatic.com/x/100x100bb.jpg"} for w in WORLD if w[0].lower() in n]}
    if u.netloc == "librivox.org":
        t = q["title"].lstrip("^").lower()
        return {"books": [{"title": w[0], "authors": [{"first_name": w[2].rsplit(" ", 1)[0], "last_name": w[2].rsplit(" ", 1)[1]}], "copyright_year": str(w[3]), "totaltimesecs": 120, "language": "English",
                           "description": "Read by volunteers. " * 5, "genres": [{"name": "Adventure"}], "coverart_jpg": "https://archive.org/c.jpg",
                           "sections": [{"readers": [{"display_name": "Vera Volunteer"}]}]} for w in WORLD if t in w[0].lower()]}
    if u.netloc == "api.audiobookcovers.com":
        return [{"versions": {"jpeg": {"original": "https://covers.example/big.jpg"}}}]
    if u.netloc == "api.audnex.us" and u.path.endswith("/chapters"):
        return {"chapters": [{"title": "Opening Credits", "startOffsetMs": 0}, {"title": "The Old Sea Dog", "startOffsetMs": 2000}, {"title": "Black Dog", "startOffsetMs": 4000}], "runtimeLengthMs": 6000, "isAccurate": True, "brandIntroDurationMs": 0}
    if u.netloc == "api.audnex.us" and u.path.endswith("B0ONLYUK01"):
        return {"asin": "B0ONLYUK01", "title": "Middlemarch", "authors": [{"name": "George Eliot"}], "narrators": [{"name": "Juliet Uk"}], "runtimeLengthMin": 1, "publisherName": "UK Audio", "releaseDate": "2011-01-01T00:00:00Z", "language": "english"} if q.get("region") == "uk" else {}
    if u.netloc == "api.audible.co.uk": u = u._replace(netloc="api.audible.com")
    if u.netloc == "api.audnex.us":
        w = next((w for w in WORLD if w[7] and u.path.endswith(w[7])), WORLD[0]); return {"seriesPrimary": {"name": w[4], "position": w[5]}} if w[4] else {}
    if u.netloc == "api.hardcover.app":
        s = json.loads(data)["variables"]["q"]; ws = pick("", "", s) or [w for w in WORLD if w[0].lower() in s.lower()]
        return {"data": {"search": {"results": {"hits": [{"document": {"title": w[0], "author_names": [w[2]], "release_year": w[3], "isbns": [w[6]], "featured_series": {"position": float(w[5]), "series": {"name": w[4]}} if w[5] else {}, "featured_series_position": float(w[5]) if w[5] else None, "genres": ["Classics", "Fiction"], "description": "Hardcover's description of this fine book, long enough to be of use."}} for w in ws]}}}}
    raise OSError("unexpected " + u.netloc)
