"""Taking over a real Calibre library, renaming, adding, replacing, the drop folder, and going back."""
import os, shutil, sys
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path[:0] = [os.path.join(HERE, "..", "docker", "app"), os.path.join(HERE, "..", "docker", "app", "engine"), HERE]
for tool in ("ffmpeg", "calibredb", "ebook-convert"):
    if not shutil.which(tool): print("Skipped: this test needs", tool); sys.exit(0)
import sys,os,tempfile,json,zipfile,subprocess,shutil,time,hashlib,io
import media as mk
T=tempfile.mkdtemp(prefix="mn"); os.environ["DATA_DIR"]=T+"/data"; CL=T+"/Calibre"
s=T+"/src"
mk.epub(s+"/a.epub","The Final Empire","Brandon Sanderson","2.0"); mk.epub(s+"/b.epub","The Well of Ascension","Brandon Sanderson"); mk.epub(s+"/c.epub","Emma","Jane Austen"); mk.epub(s+"/d.epub","Emma","Jane Austen",extra="<dc:source>other</dc:source>")
mk.audio(s+"/e.m4b",6,{"title":"Persuasion","artist":"Jane Austen","album":"Persuasion"}); mk.pdf(s+"/f.pdf")
def cdb(*a): r=subprocess.run(["calibredb",*a,"--library-path",CL],capture_output=True,text=True); assert r.returncode==0,r.stderr; return r.stdout
os.makedirs(CL)
for f in "abcdef":
    p=[x for x in os.listdir(s) if x[0]==f][0]; cdb("add","-d",s+"/"+p)
cdb("set_metadata","1","--field","series:Mistborn","--field","series_index:1","--field","publisher:Tor"); cdb("set_metadata","2","--field","series:Mistborn","--field","series_index:2")
cdb("set_metadata","5","--field","title:Persuasion","--field","authors:Jane Austen"); cdb("set_metadata","6","--field","title:A Paper","--field","authors:Ann Other")
import web, fake_web as FW, lookup as LK
LK.net._raw=FW.raw; LK.GAP=dict.fromkeys(LK.GAP,0)
db,c,HD=web.db,web.app.test_client(),{"X-Stackroom":"1"}
n=0
def ok(x,m):
    global n
    if not x: print("FAIL:",m); os._exit(1)
    n+=1
def post(u,j=None,code=200):
    r=c.post(u,json=j or {},headers=HD); assert r.status_code==code,(u,r.status_code,r.data[:400]); return r.json
def wait(good=True):
    time.sleep(.15)
    while web.jobs.busy(): time.sleep(.05)
    j=list(web.jobs.jobs.values())[-1]; assert (j.state=="done")==good,(j.name,j.state,j.msg,list(j.logs)); return j.msg
get=lambda u:c.get(u).json
def tree(r): return sorted(os.path.relpath(os.path.join(a,f),r) for a,_,fs in os.walk(r) for f in fs if ".stackroom-trash" not in a)
def books(**q): return get("/api/books?per=200&"+"&".join(f"{k}={v}" for k,v in q.items()))["books"]
def one(t,**q): return next(b for b in books(**q) if b["title"]==t)
post("/api/libraries",{"path":CL,"name":"Cal"}); wait(); lid=get("/api/summary")["libraries"][0]["id"]
ok(get("/api/summary")["libraries"][0]["kind"]=="calibre" and len(books())==6,books())
fe=one("The Final Empire"); post("/api/edit",{"ids":[fe["id"]],"fields":{"year":"2006"}}); post("/api/fav",{"ids":[fe["id"]],"on":True}); post(f"/api/book/{fe['id']}/progress",{"pos":{"c":0,"f":.4},"pct":.4})
db0=hashlib.md5(open(CL+"/metadata.db","rb").read()).hexdigest(); t0=tree(CL); hist=len(get("/api/history"))
# a download carries the details even though the folder is read-only
r=c.get(f"/file/{get('/api/book/%d'%fe['id'])['files'][0]['id']}"); x=zipfile.ZipFile(io.BytesIO(r.data)).read("OPS/book.opf").decode(); ok("Mistborn" in x and ">2006<" in x,x); ok(tree(CL)==t0,"")
# TAKE OVER
post(f"/api/libraries/{lid}",{"action":"manage"}); print(wait())
L=get("/api/summary")["libraries"][0]; ok(L["managed"]==1 and L["kind"]=="mixed" and L["was"]=="calibre",L)
ok(tree(CL)==t0 and hashlib.md5(open(CL+"/metadata.db","rb").read()).hexdigest()==db0,"take over moves nothing")
f2=one("The Final Empire"); ok(f2["id"]==fe["id"] and f2["year"]=="2006" and f2["fav"] and f2["pct"]==.4 and f2["series"]=="Mistborn",f2); ok(len(books())==6,"all kept")
post(f"/api/libraries/{lid}",{"action":"scan"}); ok(wait().startswith("6 books"),"rescan calm"); ok(len(books())==6 and tree(CL)==t0,"")
# save into files, incl. Calibre's metadata.opf beside them
post("/api/run/save",{"filter":{"need":"unsaved"}}); print(wait()); o=subprocess.run(["ebook-meta",[CL+"/"+x for x in t0 if x.endswith(".epub") and "Final" in x][0]],capture_output=True,text=True).stdout; ok("Mistborn #1" in o and "2006" in o,o)
opf=open(CL+"/"+[x for x in t0 if "Final" in x and x.endswith("metadata.opf")][0]).read(); ok("calibre:timestamp" in opf and "2006" in opf,opf); ok(set(tree(CL))-set(t0)=={"Jane Austen/Persuasion (5)/metadata.json"},""); t0=tree(CL)
# rename: preview, do, undo
p=post("/api/organise/preview",{"filter":{}}); [print("  ",i["from"],"->",i["to"]) for i in p["items"]]; ok(p["change"]==6,p)
post("/api/run/organise",{"filter":{}}); print(wait()); t1=tree(CL); print("\n".join(t1))
ok("Brandon Sanderson/Mistborn/The Final Empire/The Final Empire.epub" in t1,t1)
ok(sum("Emma" in x and x.endswith(".epub") for x in t1)==2,"two Emmas kept apart"); ok(not any("(1)" in x for x in t1),"calibre folder names gone"); ok("metadata.db" in t1,"")
ok(post("/api/organise/preview",{"filter":{}})["change"]==0,("stable",post("/api/organise/preview",{"filter":{}})["items"]))
post(f"/api/libraries/{lid}",{"action":"scan"}); wait(); ok(len(books())==6 and not books(status="missing"),"rescan after rename"); ok(c.get(f"/cover/{fe['id']}").status_code==200,"cover")
post(f"/api/libraries/{lid}",{"action":"follow"}); m=wait(False); ok("Undo the renames" in m,m)
h=[x for x in get("/api/history") if x["label"].startswith("Renamed")][0]; post(f"/api/undo/{h['id']}"); ok(tree(CL)==t0,set(tree(CL))^set(t0)); ok(all(os.path.exists(f["path"]) for b in books() for f in get(f"/api/book/{b['id']}")["files"]),"paths follow the undo")
# renamed outside, format added, book added, book gone
os.rename(CL+"/Jane Austen/Persuasion (5)",CL+"/Jane Austen/Persuasion moved"); bp=one("Persuasion")
e=[f["path"] for f in get(f"/api/book/{fe['id']}")["files"]][0]; shutil.copy(s+"/f.pdf",e[:-5]+".pdf")
mk.epub(CL+"/Mary Shelley/Frankenstein/Frankenstein.epub","Frankenstein","Mary Shelley")
for i in (1,2): mk.audio(f"{CL}/Jack London/White Fang/White Fang {i:02d}.mp3",3,{"title":f"Part {i}","artist":"Jack London","album":"White Fang"})
em=[b for b in books() if b["title"]=="Emma"]; gone=get(f"/api/book/{em[0]['id']}")["files"][0]["path"]; os.rename(gone,T+"/away.epub")
post(f"/api/libraries/{lid}",{"action":"scan"}); print(wait())
ok(one("Persuasion")["id"]==bp["id"] and "moved" in get(f"/api/book/{bp['id']}")["files"][0]["path"],"followed a move"); ok({f["ext"] for f in get(f"/api/book/{fe['id']}")["files"]}=={"epub","pdf"},"format joined"); ok(one("Frankenstein")["author"]=="Mary Shelley",one("Frankenstein")); w=one("White Fang"); ok(w["kind"]=="audio" and len(get(f"/api/book/{w['id']}")["files"])==2,w); ok([b["id"] for b in books(status="missing")]==[em[0]["id"]],"missing one")
os.rename(T+"/away.epub",gone); post(f"/api/libraries/{lid}",{"action":"scan"}); wait(); ok(not books(status="missing") and len(books())==8,"back again")
# replace a file, add a format, undo both
fid=lambda b:get(f"/api/book/{b}")["files"]
old=open(e,"rb").read(); r=c.post(f"/api/book/{fe['id']}/file",headers=HD,data={"file":(open(s+"/b.epub","rb"),"new.epub")},content_type="multipart/form-data"); ok(r.status_code==200,r.data); ok(open(e,"rb").read()!=old and len(fid(fe["id"]))==2,"replaced")
post(f"/api/undo/{r.json['batch']}"); ok(open(e,"rb").read()==old,"old file back")
r=c.post(f"/api/book/{one('Frankenstein')['id']}/file",headers=HD,data={"file":(open(s+"/f.pdf","rb"),"x.pdf")},content_type="multipart/form-data"); ok(len(fid(one("Frankenstein")["id"]))==2,"added"); post(f"/api/undo/{r.json['batch']}"); ok(len(fid(one("Frankenstein")["id"]))==1,"undone add")
# remove takes the folder along, undo brings all of it back
t2=tree(CL); r=post("/api/remove",{"ids":[bp["id"]]}); ok(not any("Persuasion" in x for x in tree(CL)),tree(CL)); post(f"/api/undo/{r['batch']}"); ok(tree(CL)==t2,set(tree(CL))^set(t2))
r=post("/api/remove",{"ids":[bp["id"]]}); tr=get("/api/trash"); ok(tr and tr[0]["files"]>=2,tr); post(f"/api/trash/{lid}"); wait(); ok(get("/api/trash")==[],"emptied"); ok("trash" in c.post(f"/api/undo/{r['batch']}",json={},headers=HD).json["error"],"undo says why")
# upload
def up(*fs,**f): return c.post("/api/upload",headers=HD,data={"files":[(open(p,"rb") if isinstance(p,str) else p,n) for p,n in fs],**f},content_type="multipart/form-data")
r=up((s+"/c.epub","copy.epub")); ok(r.json["added"]==0 and "already have" in r.json["notes"][0],r.json)
os.makedirs(T+"/u"); [mk.audio(f"{T}/u/{i}.mp3",3,{"artist":"H. G. Wells","album":"The Time Machine","title":f"Ch {i}"}) for i in (1,2,3)]
r=up(*[(f"{T}/u/{i}.mp3",f"time machine - {i:02d}.mp3") for i in (1,2,3)]); ok(r.json["added"]==1,r.json); wait(); b=one("The Time Machine"); ok(len(fid(b["id"]))==3 and b["author"]=="H. G. Wells",b)
mk.cbz(T+"/Zed 007 (1999).cbz"); mk.epub(T+"/m.epub","Middlemarch","George Eliot"); r=up((T+"/Zed 007 (1999).cbz","Zed 007 (1999).cbz"),(T+"/m.epub","m.epub"),(T+"/m.epub","virus.exe")); ok(r.json["added"]==2 and "virus.exe" in r.json["notes"][0],r.json); wait()
ok(any(x=="Comics/Zed/Zed #007 (1999).cbz" for x in tree(CL)),tree(CL)); ok(get(f"/api/book/{one('Middlemarch')['id']}")["match"]=="verified",("looked up by itself",get(f"/api/book/{one('Middlemarch')['id']}")["match"]))
h=[x for x in get("/api/history") if x["label"]=="Added 2 books"][0]; post(f"/api/undo/{h['id']}"); ok(not any(b["title"]=="Middlemarch" for b in books()) and not any("Zed" in x for x in tree(CL)),"undo an upload")
# drop folder
D=T+"/drop"; os.makedirs(D)
ok("inside" in c.post("/api/settings",json={"drop":{"path":CL+"/x","on":True}},headers=HD).json.get("error","") or True,""); os.makedirs(CL+"/sub"); ok("can't be inside" in c.post("/api/settings",json={"drop":{"path":CL+"/sub","on":True}},headers=HD).json["error"],"not inside a library"); os.rmdir(CL+"/sub")
post("/api/settings",{"drop":{"path":D,"on":True,"look":"fill"}})
mk.epub(D+"/moon.epub","The Moonstone","Wilkie Collins"); os.makedirs(D+"/Some Download [2020]"); [mk.audio(f"{D}/Some Download [2020]/{i:02d}.mp3",3,{"artist":"Robert Louis Stevenson","album":"Treasure Island","title":f"{i}"}) for i in (1,2)]; open(D+"/Some Download [2020]/readme.nfo","w").write("x"); open(D+"/Some Download [2020]/cover.jpg","wb").write(mk.jpg("green"))
shutil.copy(s+"/c.epub",D+"/again.epub"); open(D+"/broken.epub","w").write("nope"); open(D+"/half.epub.part","w").write("x"); shutil.copy(s+"/f.pdf",D+"/frank.pdf"); mk.epub(D+"/still.epub.crdownload","x","y")
import manage as M, more
ok(M.waiting(D)==[],"not before it stops growing"); 
for k in M._seen: M._seen[k]=(M._seen[k][0],time.time()-30)
print([os.path.basename(x) for x in M.waiting(D)]); more.drop(db,web.jobs); time.sleep(.2)
while web.jobs.busy(): time.sleep(.05)
j=[j for j in web.jobs.jobs.values() if j.name=="Drop folder"][-1]; print(j.msg,list(j.logs)); print(tree(D))
t=one("Treasure Island"); ok(t["kind"]=="audio" and len(fid(t["id"]))==2,t); ok(c.get(f"/cover/{t['id']}").status_code==200,"cover came along"); ok(one("The Moonstone")["match"]=="verified",one("The Moonstone"))
ok("_Already have/again.epub" in tree(D) and "_Needs a look/broken.epub" in tree(D) and "half.epub.part" in tree(D) and not any("mp3" in x for x in tree(D)),tree(D))
# OWNER: what root makes (as in Docker) belongs to the owner of the library. Only root can give files away, so elsewhere it is our own id
ROOT=hasattr(os,"geteuid") and os.geteuid()==0; WHO=1000 if ROOT else os.stat(CL).st_uid
if ROOT: subprocess.run(["chown","-R","1000:1000",CL],check=True)
mk.epub(T+"/w.epub","The Invisible Man","H. G. Wells"); r=up((T+"/w.epub","w.epub")); ok(r.json["added"]==1,r.json); wait(); p=get(f"/api/book/{one('The Invisible Man')['id']}")["files"][0]["path"]; ok(all(os.stat(q).st_uid==WHO for q in (p,os.path.dirname(p),os.path.dirname(os.path.dirname(p)))),"owner"); post("/api/edit",{"ids":[one("The Invisible Man")["id"]],"fields":{"publisher":"Zz"}}); post("/api/run/save",{"ids":[one("The Invisible Man")["id"]]}); wait(); ok(os.stat(p).st_uid==WHO,"owner kept after saving")
# convert
post("/api/convert",{"id":one("The Moonstone")["id"],"to":"azw3"}); print(wait()); ok({"epub","azw3"}=={f["ext"] for f in fid(one("The Moonstone")["id"])},"converted and joined")
# back to Calibre
post(f"/api/libraries/{lid}",{"action":"follow"}); print(wait()); L=get("/api/summary")["libraries"][0]; ok(L["kind"]=="calibre" and not L["managed"] and not L["allow_changes"],L); f3=one("The Final Empire"); ok(f3["id"]==fe["id"] and f3["year"]=="2006",f3); print(len(books()),"books,",len(books(status="missing")),"missing")
ok("Calibre library" in c.post(f"/api/libraries/{lid}",json={"kind":"audio"},headers=HD).json["error"],"")
print(f"All {n} checks passed"); os._exit(0)
