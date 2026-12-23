"""Stackroom - author and title rules.

House style: a period after every initial and a space between them
("J. K. Rowling", "James S. A. Corey"); titles carry no brackets, no
"read by", no author name and no series name.
"""
import re

import core
from library_db import strip_diacritics

NOT_INITIALS = {"DR", "ST", "MR", "MS", "JR", "SR", "II", "IV", "VI", "MD", "TV", "BBC", "DC", "UK", "US",
                "USA", "NPR", "CBS", "NASA", "III", "PHD", "LLC", "LTD", "INC", "BBC", "HBR", "MTG", "DK"}
SUFFIX = {"jr", "sr", "ii", "iii", "iv", "phd", "md", "esq"}
ORG = re.compile(r"\b(press|magazine|society|institute|university|staff|editors?|publishing|publications|"
                 r"books|anonymous|various|unknown|team|company|group|association|department|association)\b", re.I)


def normalize_author(name):
    s = re.sub(r"\s+", " ", (name or "").replace("|", ",")).strip(" ;,")
    if not s:
        return ""
    if s.lower() in ("unknown", "unknown author", "various", "various authors", "anonymous"):
        return "" if s.lower().startswith("unknown") else s.title()
    # "Rowling, J. K." -> "J. K. Rowling"
    if s.count(",") == 1 and not ORG.search(s):
        last, first = (p.strip() for p in s.split(","))
        if last and first and len(last.split()) <= 3 and len(first.split()) <= 4 \
                and not re.search(r"\d", s):
            s = f"{last}, {first}" if first.lower().strip(".") in SUFFIX else f"{first} {last}"
    if ORG.search(s):
        return s
    s = core.title_case_if_shouty(s) if len(s) > 4 and " " in s else s
    toks = s.split(" ")
    out = []
    for i, t in enumerate(toks):
        last = i == len(toks) - 1
        t = re.sub(r"(?<![^\W\d_])([^\W\d_])\.(?=[^\W\d_])", r"\1. ", t)        # J.K. -> J. K.
        if re.fullmatch(r"(?:[^\W\d_]\. )+[^\W\d_]", t) and not last:
            t += "."
        if not last and re.fullmatch(r"[A-Z]", t):
            t += "."                                                             # J -> J.
        elif not last and re.fullmatch(r"[A-Z]{2,3}", t) and t not in NOT_INITIALS \
                and (len(t) == 2 or not re.search(r"[AEIOUY]", t)):
            t = " ".join(c + "." for c in t)                                     # JK -> J. K.
        out.append(t)
    return re.sub(r"\s+", " ", " ".join(out)).strip()


def author_sort(name):
    parts = name.replace(",", "").split()
    if len(parts) < 2 or ORG.search(name):
        return name
    tail = []
    while len(parts) > 2 and parts[-1].lower().strip(".") in SUFFIX:
        tail.insert(0, parts.pop())
    i = len(parts) - 1
    while i > 1 and parts[i - 1].lower() in ("van", "von", "de", "der", "den", "la", "le", "du", "di", "da", "ten"):
        i -= 1
    return " ".join(parts[i:] + tail) + ", " + " ".join(parts[:i])


def title_sort(t):
    s = strip_diacritics(t or "").lower().lstrip("\"'\u201c\u2018([ ")
    s = re.sub(r"^(the|a|an)\s+(?=\S)", "", s)
    return re.sub(r"\d+", lambda m: m.group().zfill(6), s)


# ---------------------------------------------------------------------------
# Title clean-up: proposes, never applies
# ---------------------------------------------------------------------------
READBY = re.compile(r"\s*[-,:(\[]*\s*\b(?:read|narrated|performed)\s+by\s+([^)\]]+?)\s*[)\]]*\s*$", re.I)
SER_PAREN = re.compile(r"\s*[(\[]\s*(?:the\s+)?(?P<s>[^()\[\]#]*?[^\W\d_][^()\[\]#]*?)"
                       r"(?:\s*(?:series|saga|trilogy))?\s*[,:;-]?\s*"
                       r"(?:#|\b(?:book|bk|vol(?:ume)?|no|part)\b\.?\s*#?)\s*(?P<n>\d{1,3}(?:\.\d+)?)\s*[)\]]", re.I)
SER_LEAD = re.compile(r"^(?P<s>[^\W\d_][^-:]{2,60}?)\s+(?:#|book\s*|bk\.?\s*|vol\.?\s*)?(?P<n>\d{1,3}(?:\.\d+)?)"
                      r"\s*(?:-|:|\u2013)\s+(?P<t>\S.*)$", re.I)
CONTENT = re.compile(r"\b(?:vol(?:ume)?|books?|parts?|omnibus|collection|complete|box\s*set)\b|\d\s*[-\u2013]\s*\d", re.I)


def clean_title(title, author="", series="", index="", narrator="", known_series=frozenset()):
    """Return ({field: new value}, [reasons], score 0-100)."""
    t0 = t = re.sub(r"\s+", " ", title or "").strip()
    new, why, score = {}, [], 95
    first_author = re.split(r"\s+&\s+", author or "")[0]
    t2 = re.sub(r"\.(?:epub|mobi|azw3?|pdf|docx?|txt|rtf|lit|html?)$", "", t, flags=re.I)
    if " " not in t2 and t2.count("_") >= 1:
        t2 = t2.replace("_", " ")
    if t2 != t:
        t = t2
        why.append("file name leftovers")
    m = READBY.search(t)
    if m and m.start() > 0:
        if not narrator:
            new["narrator"] = m.group(1).strip()
        t = t[:m.start()].strip()
        why.append("\u201cread by\u201d")
    m = SER_PAREN.search(t)
    if m and m.start() > 0 and not re.fullmatch(r"(?i)(a|the)?\s*(novel|unabridged|book)?", m.group("s").strip()):
        s = m.group("s").strip(" -,:;")
        if not series:
            new["series"], new["series_index"] = s, m.group("n")
            why.append("series moved to its own field")
        elif not index and core.similar(s, series) > 0.7:
            new["series_index"] = m.group("n")
            why.append("series number")
        else:
            why.append("series in brackets")
        t = (t[:m.start()] + t[m.end():]).strip()
    # author at either end
    for a in re.split(r"\s+&\s+", author or ""):
        a = a.strip()
        if len(a) < 4:
            continue
        flipped = " ".join(a.split()[1:] + a.split()[:1]) if len(a.split()) == 2 else a
        forms = {a, a.replace(". ", "."), a.replace(".", ""), flipped, author_sort(a)}
        pat = "|".join(re.escape(x) for x in sorted(forms, key=len, reverse=True))
        t2 = re.sub(r"^(?:%s)\s*[-:\u2013]\s*(?=\S)" % pat, "", t, flags=re.I)
        t2 = re.sub(r"(?<=\S)\s*(?:[-\u2013]\s*|[(\[]\s*|\s+by\s+)(?:%s)\s*[)\]]?\s*$" % pat, "", t2, flags=re.I)
        if t2 != t and t2.strip():
            t = t2.strip()
            why.append("author name")
    ser = new.get("series") or series
    if ser:
        e = re.escape(ser)
        m = re.match(r"^(?:the\s+)?%s\s*(?:series)?\s*[,#-]*\s*(?:book|bk|vol(?:ume)?|part)?\.?\s*#?"
                     r"(?P<n>\d{1,3}(?:\.\d+)?)\s*[-:.\u2013]+\s*(?P<t>\S.*)$" % e, t, re.I)
        m2 = m or re.match(r"^(?P<t>.+?)\s*[-:,\u2013]\s*(?:the\s+)?%s\s*(?:series)?\s*,?\s*(?:book|bk|vol(?:ume)?)?\.?\s*#?"
                           r"(?P<n>\d{1,3}(?:\.\d+)?)?\s*$" % e, t, re.I)
        m3 = m2 or re.match(r"^(?:the\s+)?%s\s*[-:\u2013]\s+(?P<t>\S.*)$" % e, t, re.I)
        if m3 and len(m3.group("t").strip()) > 1:
            n = m3.groupdict().get("n")
            if n and not (index or new.get("series_index")):
                new["series_index"] = n
            t = m3.group("t").strip()
            why.append("series name")
            if m2 and not m and not n:           # "Star Wars: Adventures in Wild Space" - which half is the title?
                score = min(score, 70)
    else:
        m = SER_LEAD.match(t)
        if m and not re.search(r"\b(?:19|20)\d\d\b", m.group("s")):
            s = m.group("s").strip(" -,:#")
            known = s.lower() in known_series
            new["series"], new["series_index"], t = s, m.group("n"), m.group("t").strip()
            why.append("series moved to its own field")
            score = min(score, 90 if known else 70)
    t2, narr = core.clean_text(t, first_author, ser)
    # core.clean_text also turns "Word- " into "Word: "; keep only real clean-ups
    if narr and not narrator:
        new.setdefault("narrator", narr)
    if t2 and re.sub(r"\W", "", t2) != re.sub(r"\W", "", t):
        t = t2
        why.append("release tags")
    elif t2 and "_ " in t:
        t = t2
        why.append("stray underscore")
    for m in list(re.finditer(r"\s*[(\[]([^()\[\]]*)[)\]]", t)):
        rest = t.replace(m.group(0), "", 1).strip()
        if rest and not CONTENT.search(m.group(1)):
            t = rest
            why.append("brackets")
            score = min(score, 88)
    t2 = re.sub(r"^\d{1,3}\s*[-.]\s+(?=[^\W\d_])", "", t)
    if t2 != t and len(t2) > 2:
        if ser and not (index or new.get("series_index")):
            new["series_index"] = re.match(r"\d+", t).group().lstrip("0") or "0"
        t = t2
        why.append("leading number")
        score = min(score, 75)
    letters = [c for c in t if c.isalpha()]
    if len(letters) > 4 and " " in t:
        t2 = core.title_case_if_shouty(t)
        if t2 != t:
            t = t2
            why.append("capitals")
    t = re.sub(r"\s+", " ", t).strip(" -_,;")
    if t and t != t0:
        new["title"] = t
    if len(re.sub(r"\W", "", new.get("title", t0))) < 2 and "title" in new:
        return {}, [], 0
    return new, list(dict.fromkeys(why)), score
