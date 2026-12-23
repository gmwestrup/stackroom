"""Stackroom - reading audiobook folders with the Shelf Sweeper engine.

Shelf Sweeper was tuned on real audiobook packs, so it does the reading here.
The Library Organizer engine is the second opinion for the few names it can't sort.
Nothing is copied or moved: only its scan is used.
"""
import os
import re
from collections import Counter

import core
import dedupe
import shelf_sweeper as ss

PACK = re.compile(r"(?i)(?:the\s+)?(?:(?:audio\s*-?)?books?|audiobooks?)?\s*packs?\b.*|audio\s*books?|new folder.*|downloads?|unsorted")


def pack_roots(root):
    """'Books/Packs 1-9/.../Pack 5': start reading at the packs
    themselves, so the folders that only hold packs are never taken for authors."""
    out = []

    def walk(d, depth):
        try:
            with os.scandir(d) as it:
                es = list(it)
        except OSError:
            return
        subs = [e for e in es if e.is_dir() and not ss.skip_dir_name(e.name) and not e.name.startswith(".")]
        files = any(e.is_file() and os.path.splitext(e.name)[1].lower() in ss.AUDIO_EXT for e in es)
        packs = [e for e in subs if PACK.fullmatch(e.name)]
        if packs and not files and len(packs) == len(subs) and depth < 6:
            for e in packs:
                walk(e.path, depth + 1)
        else:
            out.append(d)
    walk(root, 0)
    return sorted(out, key=core.natural_key) or [root]


_tags, _audio = ss.book_tags, ss.audio_tags


def cached(store):
    """Each file's tags are read once; a rescan only opens files that changed."""
    def wrap(kind, fn):
        def f(path, *a):
            if not path:
                return fn(path, *a)
            try:
                st = os.stat(path)
            except OSError:
                return fn(path, *a)
            key = f"ss:{kind}:{ss.disp(path)}|{st.st_size}|{int(st.st_mtime)}"
            v = store.decisions.cache_get(key, 3650)
            if v is None:
                v = fn(path, *a)
                store.decisions.cache_put(key, v)
            return tuple(v) if kind == "audio" else v
        return f
    ss.book_tags, ss.audio_tags = wrap("tags", _tags), wrap("audio", _audio)


def squash(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def scan(store, root, job):
    cached(store)
    roots = pack_roots(root)
    ss.LIBRARY_ROOTS.clear()
    ss.LIBRARY_ROOTS.update(os.path.normcase(os.path.normpath(ss.long_path(os.path.abspath(r), force=True))) for r in roots)

    class Stop:
        def is_set(self):
            return job.stop
    n = [0]

    def log(msg):
        if msg.startswith("  "):
            n[0] += 1
            if n[0] % 25 == 0:
                job.say(f"Reading folders ({n[0]:,} so far)")
        else:
            job.log(msg)
        if "Skipped" in msg or "Can't read" in msg:
            job.log(msg.strip())
    items = ss.scan(roots, "audio", None, {"skip_duplicates": False, "check_library": False, "hold_back": True,
                                           "skip_non_book": False, "read_tags": True}, log=log, cancel=Stop())
    job.check()
    subs = {}
    for it in items:                                         # "Drizzt Book 20 - Transitions - The Orc King", "21 - Transitions - ..."
        if it.subtitle and it.series and it.index is not None:
            subs.setdefault((it.series, ss.dup_key(it.title)), set()).add(it.index)
    for it in items:
        if it.subtitle and it.series and len(subs.get((it.series, ss.dup_key(it.title)), ())) > 1:
            it.title, it.subtitle = it.subtitle, ""
        it.sources = [ss.disp(f) for f in it.sources]
        it.covers = [ss.disp(f) for f in it.covers]
        settle(it)
    agree(items)
    dramas(items)
    return items


def dramas(items):
    """Shelf Sweeper 3.8's rule: with both a full reading and a radio drama of a book, the drama says so in its title."""
    groups = {}
    for it in items:
        play = bool(dedupe.DRAMA.search(f"{it.sources[0]} {it.src_dir or ''}"))
        groups.setdefault((ss.author_key(it.author), ss.dup_key(it.title)), ([], []))[play].append(it)
    for (who, title), (plain, plays) in groups.items():
        if not (who and title and plain and plays):
            continue
        ref = next((x for x in plain if x.index is not None), plain[0])
        for it in plays:
            if it.index is None and ref.index is not None and (not it.series or ss.series_key(it.series) == ss.series_key(ref.series)):
                it.series, it.index = ref.series, ref.index
            if not re.search(r"\b(?:BBC|drama|dramati[sz]ed)\b", it.title, re.I):
                it.title += " - BBC" if re.search(r"\bBBC\b", f"{it.sources[0]} {it.src_dir or ''}") else " - Dramatized"


def agree(items):
    """Let the rest of the library settle what one name can't: a series used by several books is not a person."""
    series, people = {}, Counter()
    for it in items:
        if it.series:
            series.setdefault(ss.series_key(it.series), Counter())[it.series] += 1
        for a in it.authors:
            people[squash(a)] += 1
    known = lambda x: series[ss.series_key(x)].most_common(1)[0][0] if x and sum(series.get(ss.series_key(x), {}).values()) > 1 else ""
    for it in items:
        sure = it.author_src in ("tag", "meta") or it.from_metadata
        a = it.authors[0] if it.authors else ""
        if a and not sure and not it.series:
            if known(a) and not known(it.title):                                 # "The High Republic" is not the author
                it.series, it.authors = known(a), []
            elif known(it.title) and people[squash(a)] == 1:                     # "Star Wars - The High Republic - Tempest Runner"
                it.series, it.title, it.authors = known(it.title), a, []
                it.flags.append("Author unknown")
            elif (it.extra or {}).get("_franchise") and people[squash(a)] == 1 and not ss.looks_like_person(a):
                it.title, it.authors = f"{a}: {it.title}", []                    # "Yoda - Dark Rendezvous" on the Star Wars shelf
                it.flags.append("Author unknown")
        elif it.series and not it.from_metadata:
            it.series = known(it.series) or it.series                            # one spelling per series


TITLE_TROUBLE = re.compile(r"part of a book|no title found|looks cut off|jumbled|only the series name|doesn't look like a title")


def settle(it):
    """Tidy the few things the engine leaves for a person to decide."""
    author = it.authors[0] if it.authors else ""
    folder = os.path.basename(os.path.dirname(it.sources[0]))
    stem = os.path.splitext(os.path.basename(it.sources[0]))[0]
    dirs = it.sources[0].replace("\\", "/").split("/")[:-1]
    above = {ss.series_key(core._bare(p)) for p in dirs}
    sure = it.author_src in ("tag", "meta") or it.from_metadata
    bare = lambda x: squash(re.sub(r"\s*[(\[][^)\]]*[)\]]", "", ss.fix_underscores(x)))
    # "The Empire Strikes / Back": one title cut in two
    if it.series and it.index is None and it.title and not it.from_metadata and ss.series_key(it.series) not in above:
        whole = squash(f"{it.series} {it.title}")
        if (whole in bare(folder) or whole in bare(stem)) and \
                not re.search(re.escape(it.series) + r"\s*[-:,_(\[]", f"{folder}\n{stem}", re.I):
            it.title, it.series = f"{it.series} {it.title}", ""
    if author and not sure and not it.series:            # "The Iron Druid Chronicles 8.4" is a series and a number
        m = re.match(r"^(.*?[A-Za-z])\s+(\d{1,3}(?:\.\d+)?)$", author)
        if m and not ss.looks_like_person(m.group(1)):
            it.series, it.index = m.group(1), ss.to_float(m.group(2))
            if it.index is not None and ss.dup_key(it.title) and it.subtitle:
                it.title, it.subtitle = it.subtitle, ""
    if author and not sure:
        shared = it.extra.get("_franchise") and it.author_src in ("folder", "parent", "layout") and \
            not (ss.looks_like_person(author) and it.author_src == "layout")
        if shared or core._is_generic(author) or re.search(r"\d", author) or squash(author) == squash(it.title):
            if shared and not it.series and squash(author) not in (squash(it.title), "") and not core._is_generic(author):
                it.series = author                       # "Star Wars/Abridged/New Jedi Order/...": a series folder
            it.authors, author = [], ""
    # a side, track or fragment is not a title: the folder knows better
    if TITLE_TROUBLE.search(" ".join(it.flags[:2])) or not re.search(r"[^\W\d_]{2}", it.title or ""):
        for name in (folder, dirs[-2] if len(dirs) > 1 else ""):
            if not name or core._is_junk_folder(name) or core._is_generic(name) or ss.FORMAT_DIR.fullmatch(name.strip()):
                continue
            p = core.parse_name(name)
            t = ss.clean_title(ss.fix_underscores(p.get("title") or ""), p.get("series") or it.series) or ""
            t = re.sub(r"\s*[(\[][^)\]]*[)\]]$", "", t).strip()
            if len(t) > 2 and not ss.CANT_TITLE.fullmatch(t) and not ss.looks_like_person(t):
                it.title = t
                if p.get("series") and not it.series:
                    it.series, it.index = p["series"], ss.to_float(p.get("series_index")) or it.index
                break
    if it.series and not it.from_metadata:               # "The New Jedi Order Edge of Victory" in that series
        key = re.sub(r"(?i)^the\s+|\s+(?:series|saga|trilogy|duology)$", "", it.series)
        m = re.match(r"(?i)^(?:the\s+)?%s(?:\s+(?:series|saga|trilogy))?\s*[-:,]?\s+(?P<t>.+)$" % re.escape(key), it.title)
        if m and len(key) > 3 and (m.group("t")[0].isupper() or m.group("t")[0].isdigit()) and len(m.group("t")) > 2 \
                and not re.match(r"(?i)(?:of|and|in|to|the\s+\w+$|[ivx]+\b|\d+$|books?\b)", m.group("t")):
            it.title = m.group("t").strip()
    if it.series and it.index is None and squash(it.series) == squash(it.title):
        it.series = ""


NOTE = ((r"Author unknown", "No author found"), (r"Author guessed|parent folder", "Author guessed from the folder"),
        (r"author/title order", "Author and title may be swapped"), (r"may be a series", "The author may be a series"),
        (r"doesn't look like a person", "That author doesn't look like a person's name"),
        (r"Missing (?:track|part)", "Tracks may be missing"), (r"Runtime short", "Shorter than its folder says"),
        (r"Can't sort", "Couldn't work out what this is"))


def fields(it):
    x = it.extra or {}
    g = x.get("genres")
    note = next((text for f in it.flags for pat, text in NOTE if re.search(pat, f)), "")
    conf = 90 if it.from_metadata else 75 if it.author_src in ("tag", "meta") else 65
    if it.status == "can't sort":
        conf = 20
    elif it.status.startswith("held"):
        conf = 40
    sub = it.subtitle or ((it.abs_meta or {}).get("subtitle") if isinstance(it.abs_meta, dict) else "") or ""
    f = {"title": it.title, "subtitle": sub, "author": " & ".join(a.replace(" & ", " and ") for a in it.authors[:6]), "series": it.series,
         "series_index": ss.fmt_index(it.index) if it.index is not None and it.series else "",
         "narrator": it.narrator, "year": it.year, "publisher": x.get("publisher", ""), "asin": (x.get("asin") or "").upper(),
         "description": x.get("description", ""), "tags": ", ".join(g) if isinstance(g, list) else g or ""}
    raw = it.abs_meta if isinstance(it.abs_meta, dict) else {}
    for k, src in (("publisher", "publisher"), ("asin", "asin"), ("isbn", "isbn"), ("description", "description"), ("language", "language")):
        if raw.get(src) and not f.get(k):
            f[k] = raw[src]
    if raw.get("genres") and not f["tags"]:
        f["tags"] = ", ".join(raw["genres"])
    return f, conf, note


def ebook_name(stem):
    """Best reading of an ebook's file name from both engines:
    'Killing Floor (Jack Reacher, #1)', 'The Wolf King (Lauren Palphreyman)', 'Dune - Frank Herbert',
    'Pratchett, Terry - Discworld 01 - The Colour of Magic'."""
    s = core.strip_release_junk(re.sub(r"(?i)\s*[(\[](?:retail|epub|mobi|azw3?|pdf|v\d[\d.]*|z-?lib[^)\]]*|[^)\]]*\b(?:z-library|libgen)\b[^)\]]*|97[89]\d{10})[)\]]", "", stem))
    if " " not in s.strip() and s.count("_") > 1:
        s = s.replace("-", " - ", 1).replace("_", " ")
    s = re.sub(r"\s+-\s+\[([^\]]+?)\s+(\d+(?:\.\d+)?)\]\s+-\s+", r" - \1 \2 - ", s)      # "- [Jack Reacher 05] -"
    a = ss.parse_ebook_name(s)
    out = {"title": a.get("title") or "", "author": " & ".join(a.get("authors") or []), "series": a.get("series") or "",
           "series_index": ss.fmt_index(a["index"]) if a.get("index") is not None else ""}
    if not out["author"]:
        b = core.parse_name(s)
        if b.get("author") and ss.looks_like_person(ss.normalize_author(b["author"])):
            out.update(author=b["author"], title=b.get("title") or out["title"], series=b.get("series") or out["series"],
                       series_index=b.get("series_index") or out["series_index"])
    m = re.match(r"^(?P<s>[^\W\d_][^-]*?),?\s+(?:book\s+|#\s*)?(?P<n>\d{1,3}(?:\.\d+)?)\s+-\s+(?P<t>\S.*)$", out["title"], re.I)
    if m and out["author"] and not out["series"]:
        out.update(series=m.group("s").strip(), series_index=ss.fmt_index(ss.to_float(m.group("n"))), title=m.group("t").strip())
    return out
