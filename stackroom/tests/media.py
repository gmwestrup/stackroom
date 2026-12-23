import os,sys,subprocess,zipfile,shutil,io
from PIL import Image
def jpg(c,s=(300,450)):
    b=io.BytesIO(); Image.new("RGB",s,c).save(b,"JPEG"); return b.getvalue()
def epub(p,title,author,v="3.0",cover=True,extra="",drm=False,prefix=False):
    os.makedirs(os.path.dirname(p),exist_ok=True)
    three=v.startswith("3")
    cr=(f'<dc:creator id="c1">{author}</dc:creator><meta refines="#c1" property="role" scheme="marc:relators">aut</meta><meta refines="#c1" property="file-as">Zz</meta>'
        '<dc:creator id="c2">Tina Translator</dc:creator><meta refines="#c2" property="role">trl</meta><meta property="dcterms:modified">2010-01-01T00:00:00Z</meta>') if three else f'<dc:creator opf:role="aut" opf:file-as="Zz">{author}</dc:creator>\n<dc:creator opf:role="trl">Tina Translator</dc:creator>'
    c=('<item id="cv" href="images/cover-art.jpg" media-type="image/jpeg"'+(' properties="cover-image"' if three else '')+'/>') if cover else ''
    opf=f'''<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="{v}" unique-identifier="uid">
<!-- keep me --><metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">
<dc:title id="t1">{title}</dc:title>{cr}
<dc:identifier id="uid">urn:uuid:1234</dc:identifier><dc:language>en-GB</dc:language><dc:rights>Public domain</dc:rights>{extra}
{'<meta name="cover" content="cv"/>' if cover and not three else ''}</metadata>
<manifest>{c}<item id="x" href="a.xhtml" media-type="application/xhtml+xml"/><item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/></manifest><spine toc="ncx"><itemref idref="x"/></spine></package>'''
    with zipfile.ZipFile(p,"w") as z:
        z.writestr("mimetype","application/epub+zip",zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml",'<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OPS/book.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        z.writestr("OPS/book.opf",opf); z.writestr("OPS/a.xhtml",'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>x</title></head><body><h1>One</h1><p>'+'Hello there. '*300+'</p></body></html>',zipfile.ZIP_DEFLATED)
        z.writestr("OPS/toc.ncx",'<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1"><head/><docTitle><text>x</text></docTitle><navMap><navPoint id="a" playOrder="1"><navLabel><text>One</text></navLabel><content src="a.xhtml"/></navPoint></navMap></ncx>')
        if cover: z.writestr("OPS/images/cover-art.jpg",jpg("red"))
        if drm: z.writestr("META-INF/rights.xml","<x/>")
def audio(p,sec=4,tags=None,chap=0):
    os.makedirs(os.path.dirname(p),exist_ok=True)
    a=["ffmpeg","-v","error","-y","-f","lavfi","-i",f"sine=440:duration={sec}"]
    if chap:
        m=p+".txt"; open(m,"w").write(";FFMETADATA1\n"+"".join(f"[CHAPTER]\nTIMEBASE=1/1\nSTART={i*sec//chap}\nEND={(i+1)*sec//chap}\ntitle=Part {i+1}\n" for i in range(chap)))
        a+=["-i",m,"-map_metadata","1","-map_chapters","1"]
    for k,v in (tags or {}).items(): a+=["-metadata",f"{k}={v}"]
    f=["-f","ipod"] if p.endswith("m4b") else []
    subprocess.run(a+f+[p],check=True)
    if chap: os.remove(m)
def pdf(p,n=3):
    import pymupdf
    os.makedirs(os.path.dirname(p),exist_ok=True)
    d=pymupdf.open(); [d.new_page().insert_text((50,50),f"p{i}") for i in range(n)]; d.set_metadata({"title":"old","creator":"Scanner"}); d.save(p)
def cbz(p,n=3,info=None):
    os.makedirs(os.path.dirname(p),exist_ok=True)
    with zipfile.ZipFile(p,"w") as z:
        for i in range(n): z.writestr(f"{i:03d}.jpg",jpg((i*40,90,90)))
        if info: z.writestr("ComicInfo.xml",info)
