"""python tests/speed_test.py 100000 - how Stackroom behaves with a very large Calibre library."""
import os, random, sys, tempfile, time
H = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, H); N = int(sys.argv[1]) if len(sys.argv) > 1 else 100000
T = tempfile.mkdtemp(); os.environ["DATA_DIR"] = T + "/d"
import names_bridge, make_library as M, resource  # noqa
r = random.Random(1); F = "James Mary John Linda Robert Susan David Karen Sarah Paul Nancy Mark Lisa Laura Peter Ruth Alice Henry Clara Simon Oscar Ivy Max Leo Nora".split()
S = ["".join(p) for p in __import__("itertools").product(["Hart", "Black", "Win", "Ash", "Cole", "Mor", "Bright", "Stan", "Wood", "Hal", "Thorn", "King", "Lang", "Fair"], ["man", "ton", "ley", "field", "well", "ford", "ridge", "s", "er", "son", "by", "wick"])] + ["Smith"] * 12 + ["Jones"] * 8
W = "Shadow River Glass Empire Winter Silent Crown Storm Garden Last Broken Iron Secret Night Ocean Fire Hollow Star Wolf House Bone Paper Light Stone Queen Road Dark City Lost Moon".split()
A = [f"{r.choice(F)} {r.choice(['', '', chr(65 + r.randrange(26)) + '. '])}{r.choice(S)}" for _ in range(N // 4)]
c = M.Calibre(T + "/Calibre"); t = time.time()
for i in range(N):
    a = A[int(r.random() ** 2 * len(A))]; a = a.replace(". ", " ") if r.random() < .03 else a
    title = " ".join(r.sample(W, r.choice([2, 3, 3, 4]))); s = r.random() < .35
    if r.random() < .05: title += r.choice([" (retail)", f" - {a}", " [2014]"])
    c.add(title, [a], f"{r.choice(W)} {r.choice(W)}" if s else None, r.randrange(1, 12), fmts=("EPUB",) if r.random() < .8 else ("EPUB", "MOBI"), real=False, size=r.randrange(200000, 9000000), desc="A long description. " * 20)
c.db.execute("UPDATE books SET last_modified='2026-01-01 10:00:00+00:00'"); c.done(); print(f"made {N:,} in {time.time() - t:.0f}s")
import web; cl = web.app.test_client(); HD = {"X-Stackroom": "1"}


def job(u, j=None):
    t = time.time(); x = cl.post(u, json=j or {}, headers=HD); assert x.status_code == 200, x.data
    while web.jobs.busy(): time.sleep(.05)
    J = list(web.jobs.jobs.values())[-1]; print(f"{J.name:18}{time.time() - t:7.1f}s  {J.state}: {J.msg}"); assert J.state == "done", J.logs


job("/api/libraries", {"path": T + "/Calibre"}); job("/api/libraries/1", {"action": "scan"}); web.db.set_setting("calibre_url", "http://x"); job("/api/libraries/1", {"action": "scan"}); job("/api/run/dupes")
for u in ("/api/summary", "/api/books?sort=title", "/api/books?sort=author&kind=ebook", "/api/books?sort=title&page=1500", f"/api/books?sort=title&page={N // 60 - 1}", f"/api/books?sort=author&kind=ebook&page={N // 60 - 1}", "/api/books?kind=audio", "/api/series?kind=comic&per=60", "/api/authors?page=90", "/api/sync", "/api/books?q=shadow+smith", "/api/books?need=nolookup&sort=author", "/api/authors", "/api/series", "/api/author-groups", "/api/fixups?kind=clean", "/api/dupes", "/api/book/500"):
    t = time.time(); x = cl.get(u); d = (time.time() - t) * 1000; print(f"{d:8.0f} ms  {u}"); assert x.status_code == 200
print("peak memory", resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024, "MB; database", os.path.getsize(T + "/d/stackroom.db") // 2 ** 20, "MB")
import shutil; shutil.rmtree(T)
