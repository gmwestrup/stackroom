"""Saving details into real files of every kind, read back with other programs, then undone."""
import os, shutil, sys
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path[:0] = [os.path.join(HERE, "..", "docker", "app"), os.path.join(HERE, "..", "docker", "app", "engine"), HERE]
for tool in ("ffmpeg", "ffprobe", "ebook-meta", "ebook-convert"):
    if not shutil.which(tool): print("Skipped: this test needs", tool); sys.exit(0)
import sys,os,tempfile,json,zipfile,subprocess,shutil,time,hashlib
import media as mk
T=tempfile.mkdtemp(prefix="wr"); L=T+"/lib"; os.environ["DATA_DIR"]=T+"/data"
import web
db=web.db; c=web.app.test_client(); HD={"X-Stackroom":"1"}
n=0
def ok(x,m):
    global n
    if not x: print("FAIL:",m); os._exit(1)
    n+=1
def post(u,j=None,code=200):
    r=c.post(u,json=j or {},headers=HD); assert r.status_code==code,(u,r.status_code,r.data[:400]); return r.json
def wait(good=True):
    time.sleep(.1)
    while web.jobs.busy(): time.sleep(.05)
    j=list(web.jobs.jobs.values())[-1]; assert (j.state=="done")==good,(j.name,j.state,j.msg,list(j.logs)); return j.msg
web.more_after=None
mk.epub(L+"/E3/three.epub","Old Three","Wrong Name")
mk.epub(L+"/E2/two.epub","Old Two","Wrong Name","2.0")
mk.epub(L+"/EN/nocover.epub","No Cover","Wrong Name","2.0",cover=False)
mk.epub(L+"/ED/drm.epub","Locked","Some One",drm=True)
mk.pdf(L+"/P/paper.pdf")
mk.audio(L+"/M/Jane Roe/Song Book/song.mp3",tags={"title":"Song Book","artist":"Jane Roe","album":"Song Book","comment":"keep","encoded_by":"me"})
mk.audio(L+"/B/Jane Roe/Chapter Book/chap.m4b",12,{"title":"Chapter Book","artist":"Jane Roe","album":"Chapter Book"},chap=3)
for i in (1,2,3): mk.audio(f"{L}/Q/Jane Roe/Parts/Parts {i:02d}.mp3",3,{"title":f"Kapitel {i}","artist":"Jane Roe","album":"Parts"})
mk.audio(L+"/F/Jane Roe/Flac Book/f.flac",tags={"title":"Flac Book","artist":"Jane Roe","album":"Flac Book"})
mk.audio(L+"/G/Jane Roe/Ogg Book/g.ogg",tags={"title":"Ogg Book","artist":"Jane Roe","album":"Ogg Book"})
mk.cbz(L+"/C/Hero 004 (2001).cbz",info='<?xml version="1.0"?><ComicInfo><Series>Hero</Series><Number>4</Number><Penciller>P Enc</Penciller><Writer>W Rite</Writer><PageCount>3</PageCount><Pages><Page Image="0" Type="FrontCover"/></Pages></ComicInfo>')
mk.cbz(L+"/C2/Plain 001.cbz")
mk.cbz(L+"/Magazines/Sky/Sky 2020-05.cbz")
subprocess.run(["ebook-convert",L+"/E2/two.epub",T+"/k.azw3"],capture_output=True); os.makedirs(L+"/K"); shutil.copy(T+"/k.azw3",L+"/K/kindle.azw3")
mk.audio(L+"/W/Jane Roe/Wave/w.wav")
snap=lambda: {os.path.relpath(os.path.join(a,f),L):hashlib.md5(open(os.path.join(a,f),"rb").read()).hexdigest() for a,_,fs in os.walk(L) for f in fs}
s0=snap()
post("/api/libraries",{"path":L,"kind":"mixed","name":"T"}); wait()
ok(snap()==s0,"adding reads only")
B=lambda q:next(b for b in c.get("/api/books?per=200").json["books"] if b["id"] and q in db.one("SELECT group_concat(path) p FROM files WHERE book_id=?",(b["id"],))["p"])["id"]
new=dict(title='Fish & "Chips" <1>',author="J. K. Rowling & Éva Ünal",series="Big <Series>",series_index="2.5",year="1999",publisher="Pan & Co",language="French",isbn="9780141321004",tags="Food, Sea",description="Line one\n\nLine two & more")
ids={k:B(v) for k,v in dict(e3="three.epub",e2="two.epub",en="nocover.epub",ed="drm.epub",pdf="paper.pdf",mp3="song.mp3",m4b="chap.m4b",parts="Parts 01",flac="f.flac",ogg="g.ogg",cbz="Hero 004",plain="Plain",mag="Sky",kin="kindle",wav="w.wav").items()}
post("/api/run/save",{"ids":[ids["e3"]]},400)
lid=c.get("/api/summary").json["libraries"][0]["id"]; post(f"/api/libraries/{lid}",{"allow_changes":True})
for k in ("e3","e2","en","ed","pdf","kin"): post("/api/edit",{"ids":[ids[k]],"fields":new})
for k in ("mp3","m4b","parts","flac","ogg","wav"): post("/api/edit",{"ids":[ids[k]],"fields":{**new,"narrator":"Nora Voice","asin":"B00TEST123"}})
post("/api/edit",{"ids":[ids["cbz"]],"fields":{"series":"Super Hero","publisher":"X & Y","year":"2002"}})
post("/api/edit",{"ids":[ids["plain"]],"fields":{"publisher":"PP"}}); post("/api/edit",{"ids":[ids["mag"]],"fields":{"publisher":"Sky Ltd"}})
with db.tx() as x:
    bt=db.new_batch(x,"covers")
    for k in ("e3","e2","en","mp3","m4b","flac","ogg","kin"): web.F.set_cover(db,x,bt,ids[k],mk.jpg("blue",(600,900)))
ok(snap()==s0,"edits don't touch files"); ok(c.get("/api/summary").json["unsaved"]==15,c.get("/api/summary").json["unsaved"])
r=post("/api/run/save",{"filter":{"need":"unsaved"}}); m=wait(); print(m)
hb=c.get("/api/history").json[0]; print(hb["label"])
ok("copy-protected" in " ".join(list(web.jobs.jobs.values())[-1].logs),"drm said")
def meta(p):
    o=subprocess.run(["ebook-meta",p],capture_output=True,text=True).stdout; return o
for p in ("E3/three.epub","E2/two.epub","EN/nocover.epub","K/kindle.azw3"):
    o=meta(L+"/"+p)
    for w in ('Fish & "Chips" <1>',"J. K. Rowling & Éva Ünal","Big <Series> #2.5","1999","Pan & Co","fra","Food, Sea","9780141321004","Line two & more"): ok(w in o or (p[0]=="K" and "Series" in w),(p,w,o))
    subprocess.run(["ebook-meta",L+"/"+p,"--get-cover",T+"/c.jpg"],capture_output=True)
    from PIL import Image; px=Image.open(T+"/c.jpg").convert("RGB").getpixel((50,50)); ok(px[2]>200 and px[0]<60,(p,"cover",px)); os.remove(T+"/c.jpg")
z=zipfile.ZipFile(L+"/E3/three.epub"); x=z.read("OPS/book.opf").decode(); ok("Tina Translator" in x and "<!-- keep me -->" in x and "urn:uuid:1234" in x and "Zz" not in x and "Public domain" in x,x); ok(z.infolist()[0].filename=="mimetype" and z.infolist()[0].compress_type==0,"mimetype first")
ok("belongs-to-collection" in x and x.count("dc:creator")==6,x)
z.close()
o=meta(L+"/P/paper.pdf"); [ok(w in o,(w,o)) for w in ('Fish & "Chips" <1>',"J. K. Rowling & Éva Ünal","Big <Series> #2.5","Pan & Co")]
import mutagen, pymupdf
ok(pymupdf.open(L+"/P/paper.pdf").page_count==3,"pdf pages")
probe=lambda p:json.loads(subprocess.run(["ffprobe","-v","error","-show_format","-show_streams","-show_chapters","-of","json",p],capture_output=True).stdout)
for p in ("M/Jane Roe/Song Book/song.mp3","B/Jane Roe/Chapter Book/chap.m4b","F/Jane Roe/Flac Book/f.flac","G/Jane Roe/Ogg Book/g.ogg"):
    d=probe(L+"/"+p); t={k.lower():v for k,v in {**d["format"].get("tags",{}),**d["streams"][0].get("tags",{})}.items()}
    ok(t.get("album")==new["title"] and t.get("artist")==new["author"] and t.get("composer")=="Nora Voice",(p,t)); ok("series" in " ".join(t).lower() or "Big <Series>" in str(t),(p,t)); ok(any(s["codec_type"]=="video" for s in d["streams"]) or p.endswith("ogg"),(p,"cover"))
d=probe(L+"/B/Jane Roe/Chapter Book/chap.m4b"); ok([x["tags"]["title"] for x in d["chapters"]]==["Part 1","Part 2","Part 3"],d["chapters"])
d=probe(L+"/M/Jane Roe/Song Book/song.mp3")["format"]["tags"]; ok(d.get("encoded_by")=="me",d)
for i in (1,2,3): d=probe(f"{L}/Q/Jane Roe/Parts/Parts {i:02d}.mp3")["format"]["tags"]; ok(d["title"]==f"Kapitel {i}" and d["track"]==f"{i}/3" and d["album"]==new["title"],d)
x=zipfile.ZipFile(L+"/C/Hero 004 (2001).cbz").read("ComicInfo.xml").decode(); ok("<Series>Super Hero</Series>" in x and "W Rite" in x and "P Enc" in x and 'Type="FrontCover"' in x and "<Year>2002" in x and "X &amp; Y" in x and x.count("<Title>")==0,x)
x=zipfile.ZipFile(L+"/C2/Plain 001.cbz").read("ComicInfo.xml").decode(); ok("<Publisher>PP" in x and "<Number>1<" in x,x)
x=zipfile.ZipFile(L+"/Magazines/Sky/Sky 2020-05.cbz").read("ComicInfo.xml").decode(); ok("<Month>5<" in x and "<Number>" not in x,x)
ok(os.path.exists(L+"/W/Jane Roe/Wave/metadata.opf"),"wav gets a side file"); ok(not os.path.exists(L+"/E3/metadata.opf"),"no clutter")
ok(not [f for a,_,fs in os.walk(L) for f in fs if ".part" in f or f.startswith(".stackroom-")],"no leftovers")
# rescan keeps it all, reads back the same
post(f"/api/libraries/{lid}",{"action":"scan","full":True}); wait()
b=c.get(f"/api/book/{ids['e3']}").json; ok(b["title"]==new["title"] and b["series_index"]=="2.5",b); ok(c.get("/api/books?per=200").json["total"]==15,"same number of books")
ok(c.get("/api/summary").json["unsaved"]==0 and os.path.exists(L+"/ED/metadata.opf"),"locked one got a side file")
# what would a stranger read? a fresh Stackroom on the same files
s1=snap()
# emptying a field takes it out of the file
post("/api/edit",{"ids":[ids["m4b"],ids["mp3"],ids["flac"],ids["e3"]],"fields":{"series":"","series_index":"","narrator":""}}); post("/api/run/save",{"ids":[ids["m4b"],ids["mp3"],ids["flac"],ids["e3"]]}); wait()
for p in ("M/Jane Roe/Song Book/song.mp3","B/Jane Roe/Chapter Book/chap.m4b","F/Jane Roe/Flac Book/f.flac"): t=str(probe(L+"/"+p)); ok("Big <Series>" not in t and "Nora" not in t,(p,t))
ok("Big" not in meta(L+"/E3/three.epub"),"series gone from epub")
H=[h for h in c.get("/api/history").json if h["label"].startswith("Saved")]
post(f"/api/undo/{H[0]['id']}"); t=str(probe(L+"/B/Jane Roe/Chapter Book/chap.m4b")); ok("Big <Series>" in t and "Nora" in t and "Part 2" in t,"undo save m4b")
post(f"/api/undo/{H[1]['id']}")
s2=snap(); diff=sorted(k for k in set(s0)|set(s2) if s0.get(k)!=s2.get(k)); print("not byte-identical after undo:",diff)
for p,w in (("E3/three.epub","Old Three"),("E2/two.epub","Old Two"),("K/kindle.azw3","Old Two"),("P/paper.pdf","old")): ok(w in meta(L+"/"+p),(p,"undone"))
ok(zipfile.ZipFile(L+"/E3/three.epub").read("OPS/book.opf")!=b"" and "Zz" in zipfile.ZipFile(L+"/E3/three.epub").read("OPS/book.opf").decode(),"opf back")
t=probe(L+"/F/Jane Roe/Flac Book/f.flac"); ok("Flac Book" in str(t) and not any(s["codec_type"]=="video" for s in t["streams"]),t)
ok("ComicInfo.xml" not in zipfile.ZipFile(L+"/C2/Plain 001.cbz").namelist(),"added entry gone")
ok(not os.path.exists(L+"/W/Jane Roe/Wave/metadata.opf"),"side file gone")
ok(c.get("/api/summary").json["unsaved"]==15,c.get("/api/summary").json["unsaved"])
# COVERCHECK: a second save without a new cover stores no picture, and undo keeps it
big=mk.jpg("green",(1500,1500)); import core
from mutagen.id3 import ID3,APIC
for i in (1,2,3): t=ID3(f"{L}/Q/Jane Roe/Parts/Parts {i:02d}.mp3"); t.add(APIC(encoding=3,mime="image/jpeg",type=3,desc="c",data=big)); t.save()
post(f"/api/libraries/{lid}",{"action":"scan","full":True}); wait()
h0=[hashlib.md5(open(f"{L}/Q/Jane Roe/Parts/Parts {i:02d}.mp3","rb").read()).hexdigest() for i in (1,2,3)]
post("/api/edit",{"ids":[ids["parts"]],"fields":{"title":"Changed Again"}}); post("/api/run/save",{"ids":[ids["parts"]]}); wait(); hb=c.get("/api/history").json[0]
sz=os.path.getsize(f"{T}/data/undo/{hb['id']}.zip"); print("undo size",sz,"cover",len(big)); ok(sz<9000,sz); ok(len(ID3(f"{L}/Q/Jane Roe/Parts/Parts 02.mp3").getall("APIC"))==1,"cover still there")
post(f"/api/undo/{hb['id']}"); ok(h0==[hashlib.md5(open(f"{L}/Q/Jane Roe/Parts/Parts {i:02d}.mp3","rb").read()).hexdigest() for i in (1,2,3)],"undo exact, cover included")
print(f"All {n} checks passed")
os._exit(0)
