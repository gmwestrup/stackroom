#!/usr/bin/env python3
"""
Smoke test for Stackroom.

A quick guard (seconds, no network, nothing outside a temporary folder)
against the failures that would hurt most:

  1. The Windows and Docker editions drifting apart (app/ must stay byte-identical).
  2. A naming or matching "fix" that quietly merges two different books or people.
  3. A release going out with mismatched versions or without notes.

The larger tests next to this file import whole libraries; see CONTRIBUTING.md.

Run:  python tests/test_smoke.py
Exits non-zero (and prints what failed) on any problem.
"""
import filecmp
import os
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace

sys.dont_write_bytecode = True
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix="stackroom-smoke-")
os.environ["DATA_DIR"] = os.path.join(TMP, "data")
APP = os.path.join(REPO_ROOT, "docker", "app")
sys.path[:0] = [APP, os.path.join(APP, "engine")]

failures = []


def check(label, condition):
    print(f"  {'ok  ' if condition else 'FAIL'}  {label}")
    if not condition:
        failures.append(label)


def section(title):
    print(f"\n== {title} ==")


def read(*rel):
    with open(os.path.join(REPO_ROOT, *rel), encoding="utf-8") as f:
        return f.read()


def tree(folder):
    out = set()
    for d, ds, fs in os.walk(folder):
        ds[:] = [x for x in ds if x != "__pycache__"]
        out |= {os.path.relpath(os.path.join(d, f), folder) for f in fs}
    return out


# ---------------------------------------------------------------------------
section("Edition parity (Windows == Docker)")
# ---------------------------------------------------------------------------
D, W = (os.path.join(REPO_ROOT, e, "app") for e in ("docker", "windows"))
files = tree(D) | tree(W)
differ = sorted(f for f in files if not (os.path.isfile(os.path.join(D, f)) and os.path.isfile(os.path.join(W, f))
                                         and filecmp.cmp(os.path.join(D, f), os.path.join(W, f), shallow=False)))
check(f"all {len(files)} files of app/ identical in docker/ and windows/" + (f" - these differ: {differ}" if differ else ""),
      len(files) > 20 and not differ)
check("requirements.txt identical in both editions",
      filecmp.cmp(os.path.join(REPO_ROOT, "docker", "requirements.txt"), os.path.join(REPO_ROOT, "windows", "requirements.txt"), shallow=False))
# 1.3.0 and older kept these in the main folder. Left behind, they would be released, or run, a second time.
old = [p for p in ("app", "Dockerfile", ".dockerignore", "Stackroom.pyw", "Install (run once).bat", "docker-compose.yml",
                   "docker-compose.host.yml", "docker-compose.portainer.yml", "PUSH.md", "docs/images/audiobookshelf.png",
                   ".github/workflows/docker.yml") if os.path.exists(os.path.join(REPO_ROOT, *p.split("/")))]
check("no leftovers of the old layout" + (f" - delete these: {', '.join(old)}" if old else ""), not old)

# ---------------------------------------------------------------------------
section("Every Python file compiles")
# ---------------------------------------------------------------------------
broken, count = [], 0
for top in ("docker", "windows", "tests", "tools"):
    for f in sorted(tree(os.path.join(REPO_ROOT, top))):
        if f.endswith((".py", ".pyw")):
            count += 1
            try:
                py_compile.compile(os.path.join(REPO_ROOT, top, f), cfile=os.path.join(TMP, "c.pyc"), doraise=True)
            except py_compile.PyCompileError as e:
                broken.append(f"{top}/{f}: {e.msg.strip().splitlines()[-1]}")
check(f"{count} files compile" + (f" - {broken}" if broken else ""), count > 40 and not broken)

import authors  # noqa: E402
import dedupe  # noqa: E402
import lookup  # noqa: E402
import people  # noqa: E402
import store  # noqa: E402
import sync  # noqa: E402
from names import author_sort, clean_title, normalize_author  # noqa: E402
from scan import parse_comic  # noqa: E402

# ---------------------------------------------------------------------------
section("Author names (house style)")
# ---------------------------------------------------------------------------
for given, want in (("J.K. Rowling", "J. K. Rowling"), ("Rowling, J. K.", "J. K. Rowling"), ("JRR Tolkien", "J. R. R. Tolkien"),
                    ("James S.A. Corey", "James S. A. Corey"), ("Jane Austen", "Jane Austen"),
                    ("Martin Luther King, Jr.", "Martin Luther King, Jr."), ("Penguin Books", "Penguin Books"), ("Unknown", "")):
    got = normalize_author(given)
    check(f"{given!r} -> {want!r}" + ("" if got == want else f", got {got!r}"), got == want)
check("sorted by surname: 'Ursula K. Le Guin' under Le", author_sort("Ursula K. Le Guin") == "Le Guin, Ursula K.")

# ---------------------------------------------------------------------------
section("Titles: only the title stays")
# ---------------------------------------------------------------------------
for given, author, want in (("A Study in Scarlet (Sherlock Holmes #1)", "Arthur Conan Doyle", {"title": "A Study in Scarlet", "series": "Sherlock Holmes", "series_index": "1"}),
                            ("Dracula - Bram Stoker", "Bram Stoker", {"title": "Dracula"}),
                            ("Emma, read by Juliet Stevenson", "Jane Austen", {"title": "Emma", "narrator": "Juliet Stevenson"}),
                            ("Persuasion", "Jane Austen", {}), ("1984", "George Orwell", {}), ("Catch-22", "Joseph Heller", {})):
    got = clean_title(given, author)[0]
    check(f"{given!r} -> {want or 'left alone'}" + ("" if got == want else f", got {got}"), got == want)

# ---------------------------------------------------------------------------
section("Comics and magazines")
# ---------------------------------------------------------------------------
c = parse_comic("Saga 012 (2013) (Digital)")
check("'Saga 012 (2013) (Digital)' is Saga, issue 12, 2013", (c["series"], c["number"], c["year"]) == ("Saga", "12", "2013"))
m = parse_comic("The Economist 12 March 2022")
check("'The Economist 12 March 2022' is a dated issue", (m["series"], m["year"], m["month"], m["day"]) == ("The Economist", "2022", 3, 12))

# ---------------------------------------------------------------------------
section("Merging authors: sure, unsure, and never")
# ---------------------------------------------------------------------------


def grouped(*names):
    """Confidence with which these spellings are put together, or None."""
    for g in authors.cluster({n: 1 for n in names}):
        if len(g["variants"]) > 1 and {v for v, _ in g["variants"]} == set(names):
            return g["confidence"]
    return None


check("'J. K. Rowling' = 'J.K. Rowling' (high)", grouped("J. K. Rowling", "J.K. Rowling") == "high")
check("'Brandon Sanderson' ~ 'Brandon Sandersen' is suggested, not certain", grouped("Brandon Sanderson", "Brandon Sandersen") in ("medium", "low"))
check("'Martin Luther King' and 'Martin Luther King Jr.' never above low", grouped("Martin Luther King", "Martin Luther King Jr.") in (None, "low"))
check("MUST NOT MATCH: 'Stephen King' and 'Tabitha King'", grouped("Stephen King", "Tabitha King") is None)
check("MUST NOT MATCH: 'John Grisham' and 'John Green'", grouped("John Grisham", "John Green") is None)
key = tuple(sorted(authors.author_key(n) for n in ("Brandon Sanderson", "Brandon Sandersen")))
check("a pair you rejected stays apart", authors.cluster({"Brandon Sanderson": 5, "Brandon Sandersen": 1}, rejected={key}) == [])

# ---------------------------------------------------------------------------
section("Duplicates: one book, or two?")
# ---------------------------------------------------------------------------


def book(title, author, kind="ebook", series="", index="", **k):
    return SimpleNamespace(**{"title": title, "author": author, "kind": kind, "series": series, "series_index": index,
                              "status": "ok", "files": [title + ".epub"], **k})


def same(a, b):
    return bool(dedupe.find_groups({1: a, 2: b}))


check("same title and author, other spelling: found", same(book("The Hobbit", "J. R. R. Tolkien"), book("Hobbit (Retail)", "J.R.R. Tolkien")))
check("subtitle on one copy only: found", same(book("Dracula", "Bram Stoker"), book("Dracula: A Mystery Story", "Bram Stoker")))
check("MUST NOT MATCH: same title, another author", not same(book("Emma", "Jane Austen"), book("Emma", "Alexander McCall Smith")))
check("MUST NOT MATCH: volume 1 and volume 2", not same(book("The Complete Stories Volume 1", "Isaac Asimov"), book("The Complete Stories Volume 2", "Isaac Asimov")))
check("MUST NOT MATCH: two numbers in one series", not same(book("Foundation", "Isaac Asimov", series="Foundation", index="1"),
                                                            book("Foundation", "Isaac Asimov", series="Foundation", index="2")))
check("MUST NOT MATCH: the ebook and the audiobook", not same(book("Emma", "Jane Austen"), book("Emma", "Jane Austen", kind="audio")))
check("MUST NOT MATCH: a radio drama and the full reading", not same(book("Emma", "Jane Austen", kind="audio", files=["Emma (Full Cast Dramatisation).m4b"]),
                                                              book("Emma", "Jane Austen", kind="audio", files=["Emma.m4b"])))
check("... but two full readings of it: found", same(book("Emma", "Jane Austen", kind="audio", files=["a/Emma.m4b"]), book("Emma", "Jane Austen", kind="audio", files=["b/Emma.m4b"])))

# ---------------------------------------------------------------------------
section("Web lookup: which result is this book?")
# ---------------------------------------------------------------------------


def score(title, author, mine_title="Dracula", mine_author="Bram Stoker", isbn="", **r):
    mine = {"title": mine_title, "author": mine_author, "duration": 0, "narrator": "", "series": "", "series_index": ""}
    return lookup.judge({"title": title, "authors": [author], "source": "test", **r}, mine, isbn, "")


right_one = score("Dracula", "Bram Stoker")
check(f"the right book scores high ({right_one})", right_one >= 95)
check("MUST NOT MATCH: 'Summary of Dracula'", score("Summary of Dracula", "Quick Reads") < 50)
check("MUST NOT MATCH: a study guide filed under the author's own name", score("Dracula: Study Guide", "Bram Stoker") < 70)
check("MUST NOT MATCH: a book of the same name by someone else", score("Emma", "Alexander McCall Smith", "Emma", "Jane Austen") < 85)
check("an ISBN-10 and its ISBN-13 are the same book", lookup.same_isbn("0-14-143984-X", ["9780141439846"]))
check("another ISBN is not", not lookup.same_isbn("9780141439846", ["9780141439587"]))

# ---------------------------------------------------------------------------
section("Two-way sync: who changed what")
# ---------------------------------------------------------------------------


def sides(mine, theirs, before):
    b = {k: "" for k in sync.FIELDS["abs"]}
    b.update(title=mine, author="Jane Austen", match="", cover_v=0)
    diff = sync.work("abs", b, {"title"}, {"title": before}, {"title": theirs, "author": "Jane Austen"})[0]
    return diff.get("title", [None, None, None])[2]


check("changed here only: sent", sides("Emma", "Ema", ["Ema", "Ema"]) == "push")
check("changed there only: brought in", sides("Ema", "Emma", ["Ema", "Ema"]) == "pull")
check("changed on both sides: you decide, nothing is overwritten", sides("Emma", "Emma!", ["Ema", "Ema"]) == "conflict")

# ---------------------------------------------------------------------------
section("Rights and small helpers")
# ---------------------------------------------------------------------------
check("an address nobody listed is for admins only", people.needs("POST", "/api/something-new") == "admin")
check("settings are for admins only", people.needs("GET", "/api/settings") == "admin")
check("removing books needs the remove right", people.needs("POST", "/api/remove") == "remove")
check("a longer address doesn't slip past a rule", people.needs("GET", "/api/books/../settings") == "admin")
check("passwords are stored scrambled and still checked", people.right("open sesame", people.scramble("open sesame")) and not people.right("Open sesame", people.scramble("open sesame")))
check("series number 1.0 is shown as 1, 1.5 stays", (store.fmt_index("1.0"), store.fmt_index("1.5")) == ("1", "1.5"))
check("co-authors are split on &, not on 'and'", store.split_authors("Terry Pratchett & Neil Gaiman") == ["Terry Pratchett", "Neil Gaiman"] and len(store.split_authors("Simon and Schuster")) == 1)

# ---------------------------------------------------------------------------
section("Versions and release notes")
# ---------------------------------------------------------------------------


def versions(root):
    def v(pattern, *rel):
        with open(os.path.join(root, *rel), encoding="utf-8") as f:
            found = re.findall(pattern, f.read(), re.M)
        return found[0] if len(found) == 1 else None
    return [v(r'^VERSION = "([^"]+)"', "docker", "app", "web.py"), v(r'^VERSION = "([^"]+)"', "windows", "app", "web.py"),
            v(r"badge/version-([0-9.]+)-", "README.md")]


def run(root, tool, *args):
    return subprocess.run([sys.executable, os.path.join(root, "tools", tool), *args], capture_output=True, text=True, encoding="utf-8")


now = versions(REPO_ROOT)
check(f"one version everywhere: {now}", len(set(now)) == 1 and bool(re.fullmatch(r"\d+\.\d+\.\d+", now[0] or "")))
check("no other version number in the code", not re.search(r"Stackroom/\d", read("docker", "app", "lookup.py")))
check("the changelog has notes for this version", bool(run(REPO_ROOT, "changelog_section.py", now[0]).stdout.strip()))
check("a version without notes stops the release", run(REPO_ROOT, "changelog_section.py", "99.0.0").returncode != 0)
check("the changelog starts with Unreleased", re.findall(r"^## \[([^\]]+)\]", read("CHANGELOG.md"), re.M)[0] == "Unreleased")

copy = os.path.join(TMP, "copy")
for rel in ("docker/app/web.py", "windows/app/web.py", "README.md", "CHANGELOG.md", "tools/bump_version.py", "tools/changelog_section.py"):
    os.makedirs(os.path.dirname(os.path.join(copy, rel)), exist_ok=True)
    shutil.copy(os.path.join(REPO_ROOT, *rel.split("/")), os.path.join(copy, rel))
log = os.path.join(copy, "CHANGELOG.md")
with open(log, encoding="utf-8") as f:
    t = f.read()
with open(log, "w", encoding="utf-8", newline="\n") as f:
    f.write(t.replace("## [Unreleased]\n", "## [Unreleased]\n\n### Fixed\n\n- A note for the smoke test.\n", 1))
r = run(copy, "bump_version.py", "98.7.6")
check("bump_version.py changes every place" + ("" if r.returncode == 0 else r.stderr), versions(copy) == ["98.7.6"] * 3)
check("... moves the Unreleased notes", "A note for the smoke test." in run(copy, "changelog_section.py", "98.7.6").stdout and run(copy, "changelog_section.py", "Unreleased").returncode != 0)
with open(log, encoding="utf-8") as f:
    t = f.read()
check("... and fixes the links", "/compare/v98.7.6...HEAD" in t and f"[98.7.6]: https://github.com/gmwestrup/stackroom/compare/v{now[0]}...v98.7.6" in t)
check("bump_version.py refuses anything but X.Y.Z", run(copy, "bump_version.py", "2.0").returncode != 0 and versions(copy) == ["98.7.6"] * 3)

shutil.rmtree(TMP, ignore_errors=True)
print()
if failures:
    print(f"{len(failures)} FAILED:")
    for f in failures:
        print("  -", f)
    sys.exit(1)
print("Smoke test passed")
