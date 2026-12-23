"""A stand-in Audiobookshelf server. Remembers what it is sent."""
import json, re, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
ITEMS, SENT = {}, []


def add(i, path, **md):
    ITEMS[i] = {"id": i, "path": path, "media": {"duration": md.pop("duration", 0), "metadata": {"title": "", "subtitle": None, "authors": [], "narrators": [], "series": [], "genres": [], "publishedYear": None, "asin": None, "isbn": None, "description": None, "publisher": None, "language": None, **md}}}


def mini(x):
    m = x["media"]["metadata"]; s = ", ".join(a["name"] + (f" #{a['sequence']}" if a.get("sequence") else "") for a in m["series"])
    return {**x, "media": {"duration": x["media"]["duration"], "metadata": {**{k: v for k, v in m.items() if k not in ("authors", "series", "narrators")}, "authorName": ", ".join(a["name"] for a in m["authors"]), "seriesName": s, "narratorName": ", ".join(m["narrators"])}}}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def out(self, d, code=200):
        b = json.dumps(d).encode(); self.send_response(code); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def go(self):
        u = urlparse(self.path); q = parse_qs(u.query)
        if self.headers.get("Authorization") != "Bearer good": return self.out({}, 401)
        if u.path == "/api/libraries": return self.out({"libraries": [{"id": "l1", "name": "Audiobooks", "mediaType": "book"}, {"id": "l2", "name": "Shows", "mediaType": "podcast"}]})
        if u.path == "/api/libraries/l1/items":
            v = [mini(x) for x in ITEMS.values()]; p, n = int(q["page"][0]), 2; return self.out({"results": v[p * n:(p + 1) * n], "total": len(v)})
        m = re.fullmatch(r"/api/items/(\w+)(/media)?", u.path)
        if not m or m.group(1) not in ITEMS: return self.out({}, 404)
        it = ITEMS[m.group(1)]
        if self.command == "PATCH":
            b = json.loads(self.rfile.read(int(self.headers["Content-Length"]))); SENT.append((m.group(1), b)); it["media"]["metadata"].update(b["metadata"])
        self.out(it)
    do_GET = do_PATCH = go


def start():
    s = ThreadingHTTPServer(("127.0.0.1", 0), H); threading.Thread(target=s.serve_forever, daemon=True).start(); return f"http://127.0.0.1:{s.server_port}"
