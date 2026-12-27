"""python tests/start_check.py [address]
Starts Stackroom the way a person would, adds a small library and checks that it was read.
With an address (http://localhost:8790) it only checks that a running copy answers."""
import json, os, subprocess, sys, tempfile, time, urllib.error, urllib.request
H = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.dirname(H); sys.path.insert(0, H)
BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8799"


def call(path, body=None):
    r = urllib.request.Request(BASE + path, None if body is None else json.dumps(body).encode(), {"X-Stackroom": "1", "Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=20) as x: return json.loads(x.read())


def up():
    for _ in range(80):
        try: return call("/api/summary")
        except (OSError, urllib.error.URLError): time.sleep(.5)
    raise SystemExit("FAIL: Stackroom didn't answer within 40 seconds")


if len(sys.argv) > 1:
    print("Answering, version", up()["version"]); raise SystemExit
import make_library
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as T:
    lib = os.path.join(T, "lib"); make_library.build(lib)
    p = subprocess.Popen([sys.executable, os.path.join(ROOT, "windows" if os.name == "nt" else "docker", "app", "web.py")], env={**os.environ, "DATA_DIR": os.path.join(T, "data"), "PORT": "8799", "HOST": "127.0.0.1"})
    try:
        print("Started, version", up()["version"])
        for name, kind in (("Calibre", "calibre"), ("Books", "books"), ("Audio", "audio"), ("Comics", "comics")):
            call("/api/libraries", {"path": os.path.join(lib, name), "kind": kind})
        for _ in range(120):
            k = call("/api/summary")["kinds"]
            if k == {"ebook": 35, "audio": 2, "comic": 6, "magazine": 2}: break
            time.sleep(.5)
        else: raise SystemExit(f"FAIL: read {k}")
        b = call("/api/books?q=emma")["books"][0]
        assert (b["title"], b["author"]) == ("Emma", "Jane Austen"), b
        print("Read 45 books correctly:", k)
    finally:
        p.terminate(); p.wait(15)
