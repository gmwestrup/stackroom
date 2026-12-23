"""Build a small messy library (public-domain titles, drawn covers) for tests and screenshots."""
import io, json, os, sqlite3, struct, sys, zipfile, random, wave
from PIL import Image, ImageDraw, ImageFont

PAL = [("#17352b", "#d8b45a"), ("#6b1f24", "#f0ddb8"), ("#223a5e", "#e8e4d2"), ("#d9c7a0", "#3a2a1c"), ("#0f4c5c", "#fb8b24"),
       ("#3b2a4a", "#e0c3fc"), ("#e4572e", "#fff4e0"), ("#2d3a3a", "#9fd8cb"), ("#8d6b3f", "#fffaf0"), ("#1d1d3b", "#f4d35e")]


def font(s):
    for p in ("/usr/share/fonts/truetype/dejavu/DejaVuSerif-Bold.ttf", "/usr/share/fonts/truetype/liberation/LiberationSerif-Bold.ttf"):
        if os.path.exists(p):
            return ImageFont.truetype(p, s)
    return ImageFont.load_default(s)


def cover(title, author, seed, size=(600, 900)):
    r = random.Random(seed); bg, fg = PAL[seed % len(PAL)]
    im = Image.new("RGB", size, bg); d = ImageDraw.Draw(im); W, H = size
    k = seed % 5
    for i in range(9):
        if k == 0: d.ellipse([W * .5 - 40 * i, H * .7 - 40 * i, W * .5 + 40 * i, H * .7 + 40 * i], outline=fg, width=3)
        elif k == 1: d.polygon([(0, H - 40 * i), (r.random() * W, H * .45 + 30 * i), (W, H - 30 * i)], outline=fg)
        elif k == 2: d.line([(i * W / 8, H * .45), (W - i * W / 8, H)], fill=fg, width=5)
        elif k == 3: d.rectangle([60 + 20 * i, H * .5 + 18 * i, W - 60 - 20 * i, H - 50 - 18 * i], outline=fg, width=4)
        else: x, y, q = r.random() * W, H * (.5 + r.random() * .45), 20 + r.random() * 70; d.ellipse([x, y, x + q, y + q], fill=fg)
    y, words, line = 70, title.split(), ""
    for w in words + [None]:
        if w is None or len(line + w) > 13:
            d.text((44, y), line.strip(), font=font(62), fill=fg); y += 74; line = ""
        if w: line += w + " "
    d.text((44, y + 12), author, font=font(30), fill=fg)
    b = io.BytesIO(); im.save(b, "JPEG", quality=85); return b.getvalue()


PARA = ("It was a bright cold morning, and the shelves had not yet been dusted. ", "She turned the page and found the margin full of notes in a small, exact hand. ",
        "Nobody had asked for the book in eleven years, which made the request all the stranger. ", "He read until the lamp guttered, and then he read by the window. ")


def epub(path, title, author, img=None, series=None, idx=None, isbn=None, chapters=6, extra=""):
    r = random.Random(title)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("mimetype", "application/epub+zip", zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        from xml.sax.saxutils import escape as e
        z.writestr("OEBPS/content.opf", f'<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="2.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf"><dc:title>{e(title)}</dc:title><dc:creator>{e(author)}</dc:creator><dc:language>en</dc:language>' + (f'<dc:identifier opf:scheme="ISBN">{isbn}</dc:identifier>' if isbn else "") + (f'<meta name="calibre:series" content="{e(series)}"/><meta name="calibre:series_index" content="{idx}"/>' if series else "") + '<meta name="cover" content="cov"/></metadata><manifest><item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>' + ('<item id="cov" href="cover.jpg" media-type="image/jpeg"/>' if img else "") + "".join(f'<item id="c{i}" href="text/ch{i}.xhtml" media-type="application/xhtml+xml"/>' for i in range(1, chapters + 1)) + '</manifest><spine toc="ncx">' + "".join(f'<itemref idref="c{i}"/>' for i in range(1, chapters + 1)) + "</spine></package>")
        z.writestr("OEBPS/toc.ncx", '<?xml version="1.0"?><ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><navMap>' + "".join(f'<navPoint id="n{i}"><navLabel><text>Chapter {i}</text></navLabel><content src="text/ch{i}.xhtml#top"/></navPoint>' for i in range(1, chapters + 1)) + "</navMap></ncx>")
        if img: z.writestr("OEBPS/cover.jpg", img)
        for i in range(1, chapters + 1):
            body = "".join("<p>" + "".join(r.choice(PARA) for _ in range(6)) + "</p>" for _ in range(14))
            z.writestr(f"OEBPS/text/ch{i}.xhtml", f'<?xml version="1.0" encoding="utf-8"?><html xmlns="http://www.w3.org/1999/xhtml"><head><title/><script>parent.HACKED=1</script></head><body><a id="top"/><h2>Chapter {i}</h2>{body}{extra}</body></html>')


def cbz(path, title, seed, pages=6, info=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        for i in range(pages):
            z.writestr(f"page{i + 1}.jpg", cover(title if i == 0 else f"Page {i + 1}", "", seed + i * (i > 0), (500, 760)))
        if info: z.writestr("ComicInfo.xml", info)


def wav(path, secs=3):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with wave.open(path, "wb") as w:
        w.setparams((1, 2, 8000, 0, "NONE", "")); w.writeframes(b"\0\0" * 8000 * secs)


def mp3(path, secs=30, **tags):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    frame = bytes([0xFF, 0xFB, 0x90, 0xC4]) + b"\0" * 413
    with open(path, "wb") as f: f.write(frame * int(secs * 38.28))
    from mutagen.easyid3 import EasyID3
    from mutagen.id3 import ID3
    ID3().save(path); t = EasyID3(path)
    for k, v in tags.items(): t[k] = v
    t.save()


CSCHEMA = """CREATE TABLE books(id INTEGER PRIMARY KEY,title TEXT,sort TEXT,timestamp TEXT,pubdate TEXT,series_index REAL,author_sort TEXT,path TEXT,has_cover INT,uuid TEXT,last_modified TEXT);
CREATE TABLE authors(id INTEGER PRIMARY KEY,name TEXT);CREATE TABLE books_authors_link(id INTEGER PRIMARY KEY,book INT,author INT);
CREATE TABLE series(id INTEGER PRIMARY KEY,name TEXT);CREATE TABLE books_series_link(id INTEGER PRIMARY KEY,book INT,series INT);
CREATE TABLE tags(id INTEGER PRIMARY KEY,name TEXT);CREATE TABLE books_tags_link(id INTEGER PRIMARY KEY,book INT,tag INT);
CREATE TABLE publishers(id INTEGER PRIMARY KEY,name TEXT);CREATE TABLE books_publishers_link(id INTEGER PRIMARY KEY,book INT,publisher INT);
CREATE TABLE languages(id INTEGER PRIMARY KEY,lang_code TEXT);CREATE TABLE books_languages_link(id INTEGER PRIMARY KEY,book INT,lang_code INT);
CREATE TABLE ratings(id INTEGER PRIMARY KEY,rating INT);CREATE TABLE books_ratings_link(id INTEGER PRIMARY KEY,book INT,rating INT);
CREATE TABLE identifiers(id INTEGER PRIMARY KEY,book INT,type TEXT,val TEXT);CREATE TABLE comments(id INTEGER PRIMARY KEY,book INT,text TEXT);
CREATE TABLE data(id INTEGER PRIMARY KEY,book INT,format TEXT,uncompressed_size INT,name TEXT);"""


class Calibre:
    def __init__(self, root):
        os.makedirs(root, exist_ok=True); self.root = root
        self.db = sqlite3.connect(os.path.join(root, "metadata.db")); self.db.executescript(CSCHEMA); self.a, self.s, self.n = {}, {}, 0

    def add(self, title, authors, series=None, idx=1.0, fmts=("EPUB",), year="1900", real=True, img=None, desc="", tags=(), size=None):
        self.n += 1; n, q = self.n, self.db.execute
        folder = f"{authors[0].replace('|', ',')}/{title.replace('/', '_').replace(':', '_').replace('?', '')} ({n})"
        q("INSERT INTO books VALUES(?,?,?,?,?,?,?,?,?,?,?)", (n, title, title, f"2024-01-{n % 28 + 1:02d} 10:00:00+00:00", f"{year}-01-01 00:00:00+00:00", idx, "", folder, int(bool(img)), str(n), ""))
        for a in authors:
            if a not in self.a: self.a[a] = q("INSERT INTO authors(name) VALUES(?)", (a,)).lastrowid
            q("INSERT INTO books_authors_link(book,author) VALUES(?,?)", (n, self.a[a]))
        if series:
            if series not in self.s: self.s[series] = q("INSERT INTO series(name) VALUES(?)", (series,)).lastrowid
            q("INSERT INTO books_series_link(book,series) VALUES(?,?)", (n, self.s[series]))
        if desc: q("INSERT INTO comments(book,text) VALUES(?,?)", (n, f"<p>{desc}</p>"))
        for t in tags:
            r = q("SELECT id FROM tags WHERE name=?", (t,)).fetchone()
            q("INSERT INTO books_tags_link(book,tag) VALUES(?,?)", (n, r[0] if r else q("INSERT INTO tags(name) VALUES(?)", (t,)).lastrowid))
        for f in fmts:
            p = os.path.join(self.root, folder, f"book.{f.lower()}"); s = size or 1000 + n
            if real:
                if f == "EPUB": epub(p, title, authors[0].replace("|", ","), img)
                else:
                    os.makedirs(os.path.dirname(p), exist_ok=True); open(p, "wb").write(f"{title}{n}{f}".encode() * 50)
                s = os.path.getsize(p)
            q("INSERT INTO data(book,format,uncompressed_size,name) VALUES(?,?,?,?)", (n, f, s, "book"))
        if real and img: open(os.path.join(self.root, folder, "cover.jpg"), "wb").write(img)
        return n

    def done(self): self.db.commit(); self.db.close()


BOOKS = [("Pride and Prejudice", ["Jane Austen"], None, 0, 1813), ("Emma", ["Austen| Jane"], None, 0, 1815), ("Persuasion", ["Jane Austin"], None, 0, 1817),
         ("A Study in Scarlet (Sherlock Holmes #1)", ["Arthur Conan Doyle"], None, 0, 1887), ("Sherlock Holmes 02 - The Sign of the Four", ["Arthur Conan Doyle"], None, 0, 1890),
         ("The Hound of the Baskervilles", ["Sir Arthur Conan Doyle"], "Sherlock Holmes", 5, 1902), ("The Time Machine", ["H.G. Wells"], None, 0, 1895), ("The War of the Worlds [retail]", ["H. G. Wells"], None, 0, 1898),
         ("The Invisible Man", ["HG Wells"], None, 0, 1897), ("A Princess of Mars", ["Edgar Rice Burroughs"], "Barsoom", 1, 1912), ("The Gods of Mars", ["Edgar Rice Burroughs"], "Barsoom", 2, 1913),
         ("The Warlord of Mars", ["Edgar Rice Burroughs"], "Barsoom", 3, 1914), ("The Wonderful Wizard of Oz", ["L Frank Baum"], "Oz", 1, 1900), ("The Marvelous Land of Oz", ["L. Frank Baum"], "Oz", 2, 1904),
         ("Ozma of Oz", ["L. Frank Baum"], "Oz", 3, 1907), ("Dracula - Bram Stoker", ["Bram Stoker"], None, 0, 1897), ("Frankenstein", ["Mary Shelley"], None, 0, 1818), ("The Moonstone", ["Wilkie Collins"], None, 0, 1868),
         ("The Woman in White", ["Wilkie Collins"], None, 0, 1859), ("Treasure Island", ["Robert Louis Stevenson"], None, 0, 1883), ("Moby Dick", ["Herman Melville"], None, 0, 1851), ("Middlemarch", ["George Eliot"], None, 0, 1871),
         ("Three Men in a Boat", ["Jerome K Jerome"], None, 0, 1889), ("The Mysterious Affair at Styles", ["Agatha Christie"], "Hercule Poirot", 1, 1920), ("Around the World in Eighty Days", ["Jules Verne"], None, 0, 1873),
         ("Twenty Thousand Leagues under the Sea", ["Jules Verne"], None, 0, 1870), ("The Gilded Age", ["Mark Twain and Charles Dudley Warner"], None, 0, 1873), ("Anne of Green Gables", ["L.M. Montgomery"], "Anne Shirley", 1, 1908)]


def build(root):
    c = Calibre(os.path.join(root, "Calibre"))
    from names_bridge import clean
    for i, (t, a, s, n, y) in enumerate(BOOKS):
        ct = clean(t, a[0]); c.add(t, a, s, n or 1.0, year=str(y), img=cover(ct, a[0].replace("|", ","), i), tags=("Classics", "Fiction"),
              desc=f"{ct} was first published in {y}. This is a sample description for the demonstration library.")
    c.add("The Moonstone", ["Wilkie Collins"], fmts=("MOBI",), year="1868")                          # another format
    c.add("Frankenstein", ["Mary Shelley"], year="1818", img=cover("Frankenstein", "Mary Shelley", 7))   # second copy
    c.done()
    b = os.path.join(root, "Books")
    epub(f"{b}/Lewis Carroll/Alice's Adventures in Wonderland.epub", "Alice's Adventures in Wonderland", "Lewis Carroll", cover("Alice's Adventures in Wonderland", "Lewis Carroll", 4), isbn="9780141439761")
    import shutil
    os.makedirs(f"{b}/New folder (3)"); shutil.copy(f"{b}/Lewis Carroll/Alice's Adventures in Wonderland.epub", f"{b}/New folder (3)/alice copy.epub")
    epub(f"{b}/Unsorted/Kenneth Grahame - The Wind in the Willows.epub", "The Wind in the Willows", "Kenneth Grahame", cover("The Wind in the Willows", "Kenneth Grahame", 8))
    epub(f"{b}/Unsorted/peter.epub", "Peter Pan", "Barrie, J.M.", cover("Peter Pan", "J. M. Barrie", 2))
    open(f"{b}/Unsorted/peter.opf", "w").write('<package xmlns="http://www.idpf.org/2007/opf"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Peter and Wendy</dc:title><dc:creator>J.M. Barrie</dc:creator></metadata></package>')
    open(f"{b}/Unsorted/broken.epub", "wb").write(b"not a zip")
    au = os.path.join(root, "Audio")
    for i in range(1, 4): mp3(f"{au}/Jack London/White Fang/White Fang - {i:02d}.mp3", 40 + i, title=f"Chapter {i}", album="White Fang", artist="Jack London")
    open(f"{au}/Jack London/White Fang/cover.jpg", "wb").write(cover("White Fang", "Jack London", 7, (700, 700)))
    mp3(f"{au}/Rudyard Kipling/The Jungle Book/The Jungle Book.mp3", 90, album="The Jungle Book", artist="Rudyard Kipling")
    k = os.path.join(root, "Comics")
    for i in (1, 2, 4): cbz(f"{k}/Comics/Clockwork Harbor/CLOCKWORK_HARBOR_{i:03d}_(2019).cbz", f"Clockwork Harbor {i}", 20 + i)
    cbz(f"{k}/Comics/Clockwork Harbor/Clockwork Harbor #2 (2019) (digital).cbz", "Clockwork Harbor 2", 33, 4)
    cbz(f"{k}/Comics/Tin Orchard/Tin Orchard 001.cbz", "Tin Orchard", 26, info="<ComicInfo><Series>Tin Orchard</Series><Number>1</Number><Year>2021</Year><Writer>A. Sample</Writer></ComicInfo>")
    cbz(f"{k}/Magazines/Backyard Astronomer/Backyard Astronomer - January 2022.cbz", "Backyard Astronomer Jan", 25)
    cbz(f"{k}/Magazines/Backyard Astronomer/Backyard Astronomer - February 2022.cbz", "Backyard Astronomer Feb", 29)
    open(f"{k}/Comics/bad.cbz", "wb").write(b"PK\x03\x04junk")


if __name__ == "__main__":
    build(sys.argv[1])
