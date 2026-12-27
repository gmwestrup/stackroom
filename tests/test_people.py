"""People and their rights, KOReader, mail, lookups. With real servers too when STACKROOM_LIVE names their folder."""
import os, shutil, sys
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path[:0] = [os.path.join(HERE, "..", "docker", "app"), os.path.join(HERE, "..", "docker", "app", "engine"), HERE]
for tool in ("ffmpeg",):
    if not shutil.which(tool): print("Skipped: this test needs", tool); sys.exit(0)
import sys,os,tempfile,json,zipfile,subprocess,shutil,time,hashlib,io,threading,base64
import media as mk
T=tempfile.mkdtemp(prefix="pp"); os.environ["DATA_DIR"]=T+"/data"; A=T+"/Books"; C=T+"/kg"
mk.epub(A+"/Bram Stoker/Dracula/Dracula.epub","Dracula","Bram Stoker"); mk.epub(A+"/Jane Austen/Emma/Emma.epub","Emma","Jane Austen")
mk.audio(A+"/Robert Louis Stevenson/Treasure Island/ti.m4b",6,{"title":"Treasure Island","artist":"Robert Louis Stevenson","album":"Treasure Island"})
mk.audio(A+"/George Eliot/Middlemarch/m.mp3",6,{"title":"Middlemarch","artist":"George Eliot","album":"Middlemarch"})
KG=os.path.join(os.environ.get("STACKROOM_LIVE", T), "kg/comics"); shutil.rmtree(KG,ignore_errors=True); os.makedirs(KG)
for i in (1,2,3): mk.cbz(f"{KG}/Clockwork/Clockwork {i:03d} (2019).cbz",4)
import web, fake_web as FW, lookup as LK
REAL=LK.net._raw; LK.net._raw=FW.raw; LK.GAP=dict.fromkeys(LK.GAP,0)
db,app=web.db,web.app
n=0; 
def ok(x,m):
    global n
    if not x: print("FAIL:",m); os._exit(1)
    n+=1
HD={"X-Stackroom":"1"}
class U:
    def __init__(s): s.c=app.test_client()
    def get(s,u,**k): return s.c.get(u,**k)
    def j(s,u): r=s.c.get(u); assert r.status_code==200,(u,r.status_code,r.data[:300]); return r.json
    def post(s,u,j=None,code=200): r=s.c.post(u,json=j or {},headers=HD); assert r.status_code==code,(u,r.status_code,r.data[:300]); return r.json
def wait(good=True):
    time.sleep(.15)
    while web.jobs.busy(): time.sleep(.05)
    j=list(web.jobs.jobs.values())[-1]; assert (j.state=="done")==good,(j.name,j.state,j.msg,list(j.logs)); return j.msg
g=U(); g.post("/api/libraries",{"path":A,"name":"Books"}); wait(); g.post("/api/libraries",{"path":KG,"name":"Comics"}); wait()
print([(b["title"],b["author"],b["kind"]) for b in g.j("/api/books?per=200")["books"]]); S=g.j("/api/summary"); la,lc=[l["id"] for l in S["libraries"]]; B={b["title"]:b for b in g.j("/api/books?per=200")["books"]}; dr=B["Dracula"]["id"]; co=next(b for b in B.values() if b["kind"]=="comic")["id"]
g.post(f"/api/book/{dr}/progress",{"pos":{"c":0,"f":.2},"pct":.2}); g.post("/api/fav",{"ids":[dr],"on":True}); g.post("/api/shelves",{"name":"Mine","ids":[dr]})
# --- people
ok(g.j("/api/users")["users"]==[],"open to begin with")
ok("6 characters" in g.post("/api/users",{"name":"Robin","password":"abc"},400)["error"],"short pw")
g.post("/api/users",{"name":"Robin","password":"geheim1","rights":[]}); ok(g.j("/api/me")["name"]=="Robin" and "admin" in g.j("/api/me")["rights"],"first is admin and stays signed in")
d=g.j(f"/api/book/{dr}"); ok(d["pct"]==.2 and d["fav"] and len(g.j("/api/shelves"))==1,"what was here moves along")
x=U(); ok(x.get("/api/books").status_code==401 and x.get(f"/cover/{dr}").status_code==401 and x.get("/").status_code==200,"locked now")
ok(x.post("/api/login",{"name":"Robin","password":"nope12"},403)["error"].startswith("That name"),"")
allr=["download","upload","edit","remove","request"]
P={}
for nm,r,l in (("Reader",[],None),("Loader",["download"],None),("Upper",["upload"],None),("Editor",["edit"],None),("Remover",["remove"],None),("Asker",["request"],None),("Kid",["download"],[lc])):
    g.post("/api/users",{"name":nm,"password":"pass-"+nm,"rights":r,"libs":l}); P[nm]=U(); P[nm].post("/api/login",{"name":nm.lower(),"password":"pass-"+nm})
    ok(P[nm].j("/api/me")["name"]==nm,nm)
fid=d["files"][0]["id"]; aud=g.j(f"/api/book/{B['Treasure Island']['id']}")["files"][0]["id"]
can={"read":lambda u:u.get(f"/read/{dr}/OPS/a.xhtml").status_code,"listen":lambda u:u.get(f"/view/{aud}").status_code,"download":lambda u:u.get(f"/file/{fid}").status_code,"zip":lambda u:u.get(f"/api/book/{dr}/zip").status_code,"opds":lambda u:u.get("/opds").status_code,
 "upload":lambda u:u.c.post("/api/upload",headers=HD,data={"files":(io.BytesIO(b"x"),"x.txt.zip")},content_type="multipart/form-data").status_code,"replace":lambda u:u.c.post(f"/api/book/{dr}/file",headers=HD,data={"file":(io.BytesIO(b"x"),"x.zip")},content_type="multipart/form-data").status_code,
 "edit":lambda u:u.c.post("/api/edit",json={"ids":[dr],"fields":{"year":"1897"}},headers=HD).status_code,"look":lambda u:u.get(f"/api/book/{dr}/lookup").status_code,"save":lambda u:u.c.post("/api/run/save",json={"ids":[]},headers=HD).status_code,
 "remove":lambda u:u.c.post("/api/remove",json={"ids":[]},headers=HD).status_code,"dupes":lambda u:u.get("/api/dupes").status_code,"ask":lambda u:u.get("/api/get").status_code,
 "users":lambda u:u.get("/api/users").status_code,"settings":lambda u:u.get("/api/settings").status_code,"libs":lambda u:u.c.post(f"/api/libraries/{la}",json={"action":"scan"},headers=HD).status_code,"browse":lambda u:u.get("/api/browse").status_code,"sync":lambda u:u.get("/api/sync").status_code,"organise":lambda u:u.c.post("/api/run/organise",json={"ids":[]},headers=HD).status_code,"trash":lambda u:u.get("/api/trash").status_code,"export":lambda u:u.c.post("/api/run/export",json={"ids":[],"dest":"/"},headers=HD).status_code,"mail":lambda u:u.c.post("/api/mail/test",json={},headers=HD).status_code}
own={"Reader":set(),"Loader":{"download","zip","opds"},"Upper":{"upload","replace"},"Editor":{"edit","look","save"},"Remover":{"remove","dupes"},"Asker":{"ask"}}
for who,may in own.items():
    for k,f in can.items():
        st=f(P[who]); ok((st!=403)==(k in may or k in ("read","listen")),(who,k,st))
ok(not {"path"}&set(P["Reader"].j("/api/summary")["libraries"][0]),"no folder names for readers")
# every address: none is open by accident
import people as PP
opened=sorted({(m,str(r)) for r in app.url_map.iter_rules() for m in r.methods-{"HEAD","OPTIONS"} if PP.needs(m,str(r).replace("<int:bid>","5").replace("<int:fid>","5").replace("<int:i>","5").replace("<int:n>","5").replace("<path:name>","a").replace("<path:p>","a").replace("<int:uid>","5").replace("<int:lid>","5").replace("<int:batch>","5"))==""}); ok(len(opened)==25,("an address became open to everyone",opened))
# kid sees one library
k=P["Kid"]; s=k.j("/api/summary"); ok(s["total"]==3 and s["listen"]==0 and len(s["libraries"])==1,s); ok(k.j("/api/books")["total"]==3,""); ok(k.get(f"/api/book/{dr}").status_code==404 and k.get(f"/file/{fid}").status_code==404 and k.get(f"/cover/{dr}").status_code==404 and k.get(f"/read/{dr}/OPS/a.xhtml").status_code==404 and k.get(f"/view/{aud}").status_code==404,"kid can't reach others"); ok(k.get(f"/page/{co}/0").status_code==200,"kid reads comic")
ok([a["name"] for a in k.j("/api/authors")["items"]]==[] and k.j("/api/series")["total"]==1,k.j("/api/series")); ok(k.post("/api/mark",{"ids":[dr],"read":True})["n"]==0,"can't mark hidden"); ok(b"Dracula" not in k.get("/opds/books?q=dracula").data,"opds too"); ok(k.j("/api/books?lib=%d"%la)["total"]==0,"asking for the other library")
# everyone their own place
r1=P["Reader"]; r1.post(f"/api/book/{dr}/progress",{"pos":{"c":0,"f":.9},"pct":.9}); ok(g.j(f"/api/book/{dr}")["pct"]==.2 and r1.j(f"/api/book/{dr}")["pct"]==.9 and not r1.j(f"/api/book/{dr}")["fav"],"own place"); ok(r1.j("/api/books?reading=1")["total"]==1 and P["Loader"].j("/api/books?reading=1")["total"]==0,""); ok(r1.j("/api/shelves")==[],"private shelf")
sid=g.j("/api/shelves")[0]["id"]; g.post(f"/api/shelves/{sid}",{"shared":True}); ok(r1.j("/api/shelves")[0]["name"]=="Mine" and r1.j(f"/api/books?shelf={sid}")["total"]==1,"shared shelf"); ok(r1.post(f"/api/shelves/{sid}",{"delete":True},400),"")
r=g.post("/api/shelves",{"name":"Austen","rule":{"q":"austen"}}); ok([b["title"] for b in g.j(f"/api/books?shelf={r['id']}")["books"]]==["Emma"],"smart shelf")
# undo: only your own
P["Editor"].post("/api/edit",{"ids":[dr],"fields":{"publisher":"Ed"}}); h=P["Editor"].j("/api/history"); ok(h and all("Dracula" in z["label"] for z in h),h); hb=g.j("/api/history")[0]; ok(hb["by"]=="Editor",hb)
g.post("/api/edit",{"ids":[dr],"fields":{"publisher":"Boss"}}); gb=g.j("/api/history")[0]["id"]; ok("admin" in P["Editor"].post(f"/api/undo/{gb}",code=400)["error"],"not somebody else's")
# reading apps, KOReader
au=lambda n,p:{"Authorization":"Basic "+base64.b64encode(f"{n}:{p}".encode()).decode()}
z=app.test_client(); ok(z.get("/opds").status_code==401 and z.get("/opds",headers=au("Loader","pass-Loader")).status_code==200 and z.get("/opds",headers=au("Loader","x")).status_code==401 and z.get("/opds",headers=au("Reader","pass-Reader")).status_code==403,"opds sign-in")
data=z.get(f"/file/{fid}",headers=au("Loader","pass-Loader")).data
import extras as X
doc=X.ko_hash(data); K=lambda n:{"x-auth-user":n,"x-auth-key":hashlib.md5(f"pass-{n}".encode()).hexdigest()}
ok(z.get("/koreader/users/auth",headers=K("Loader")).status_code==200 and z.get("/koreader/users/auth",headers={"x-auth-user":"Loader","x-auth-key":"0"*32}).status_code==401,"ko auth")
ok(z.put("/koreader/syncs/progress",json={"document":doc,"progress":"/body/DocFragment[3]","percentage":.42,"device":"Kindle","device_id":"Q"},headers=K("Loader")).status_code==200,"ko put"); q=z.get("/koreader/syncs/progress/"+doc,headers=K("Loader")).json; ok(q["percentage"]==.42 and q["progress"].startswith("/body"),q); ok(P["Loader"].j(f"/api/book/{dr}")["pct"]==.42 and g.j(f"/api/book/{dr}")["pct"]==.2,"place shows here, only for them"); ok(z.get("/koreader/syncs/progress/"+doc,headers=K("Upper")).json=={},"not for others")
# KOReader's own recipe for the hash
def ref(p):
    h=hashlib.md5(); f=open(p,"rb")
    for i in range(-1,11):
        f.seek(256 if i<0 else 1024*4**i); b=f.read(1024)
        if b: h.update(b)
        else: break
    return h.hexdigest()
open(T+"/dl","wb").write(data); ok(ref(T+"/dl")==doc,"hash")
# passwords and leaving
P["Reader"].post("/api/me",{"old":"bad","new":"newpass1"},400); P["Reader"].post("/api/me",{"old":"pass-Reader","new":"newpass1"}); ok(P["Reader"].j("/api/me")["name"]=="Reader","still in")
us={u["name"]:u for u in g.j("/api/users")["users"]}
g.post(f"/api/users/{us['Loader']['id']}",{"name":"Loader","rights":["download"],"off":True}); ok(P["Loader"].get("/api/books").status_code==401 and z.get("/opds",headers=au("Loader","pass-Loader")).status_code==401,"switched off at once")
g.post(f"/api/users/{us['Upper']['id']}",{"name":"Upper","rights":["upload"],"password":"another1"}); ok(P["Upper"].get("/api/books").status_code==401,"new password signs out")
ok("only admin" in g.post(f"/api/users/{us['Robin']['id']}",{"name":"Robin","rights":["edit"]},400)["error"] and "only admin" in g.post(f"/api/users/{us['Robin']['id']}",{"delete":True},400)["error"],"last admin")
P["Kid"].post("/api/logout"); ok(P["Kid"].get("/api/me").status_code==401,"signed out")
os.environ["STACKROOM_PASSWORD"]="rescue99"; q=U(); q.post("/api/login",{"name":"admin","password":"rescue99"}); ok("admin" in q.j("/api/me")["rights"],"rescue"); del os.environ["STACKROOM_PASSWORD"]; ok(q.get("/api/me").status_code==401,"rescue ends with it")
bad=U(); [bad.c.post("/api/login",json={"name":"Robin","password":"x"},headers=HD) for _ in range(9)]; ok(bad.c.post("/api/login",json={"name":"Robin","password":"geheim1"},headers=HD).status_code==429,"slows guessing"); web._fails.clear()
ok(not [r for r in db.all("SELECT * FROM users") if "geheim1" in str(tuple(r)) or hashlib.md5(b"geheim1").hexdigest() in str(tuple(r))],"passwords scrambled")
# --- lookups
ti,mm=B["Treasure Island"]["id"],B["Middlemarch"]["id"]
r=g.j(f"/api/book/{ti}/lookup"); src={m["source"] for m in r["matches"]}; ok({"Audible","Apple Books","LibriVox","Open Library"}<=src,src); ok(r["level"]=="verified" and any(cv["source"]=="AudiobookCovers" for cv in r["covers"]) and any("1400x1400" in cv["url"] for cv in r["covers"]),r["covers"])
FW.CALLS.clear(); g.post("/api/run/metadata",{"ids":[ti],"auto":"fill","again":True}); wait(); ok(not any("itunes" in u for u in FW.CALLS),"Apple only when needed")
g.post("/api/edit",{"ids":[mm],"fields":{"asin":"B0ONLYUK01"}}); r=g.j(f"/api/book/{mm}/lookup"); ok(any(m["fields"].get("narrator")=="Juliet Uk" and m["hit"] for m in r["matches"]),[m["fields"] for m in r["matches"]])
g.post("/api/settings",{"region":"uk","sources_off":["Apple Books"]}); FW.CALLS.clear(); r=g.j(f"/api/book/{ti}/lookup?again=1"); ok(any("audible.co.uk" in u for u in FW.CALLS) and not any("itunes" in u for u in FW.CALLS),FW.CALLS); g.post("/api/settings",{"region":"us","sources_off":[]}); ok(any(s["source"]=="LibriVox" and s["ok"] for s in g.j("/api/sources/test")),"")
# chapters
g.post("/api/edit",{"ids":[ti],"fields":{"asin":"B000000001"}}); ok(g.j(f"/api/book/{ti}/chapters")["chapters"]==[],""); q=g.post(f"/api/book/{ti}/chapters"); ok([c["t"] for c in q["chapters"]]==["Opening Credits","The Old Sea Dog","Black Dog"],q); ok(g.j(f"/api/book/{ti}/chapters")["source"]=="Audible","kept")
LIVE = os.environ.get('STACKROOM_LIVE')
if LIVE:
    # --- the real servers
    key=lambda f:open(LIVE+"/"+f).read().strip()
    g.post("/api/settings",{"listenarr_url":"http://127.0.0.1:4545","listenarr_key":key("la.key"),"kapowarr_url":"http://127.0.0.1:5656/","kapowarr_key":key("ka.key"),"komga_url":"http://127.0.0.1:25600","komga_key":json.load(open(LIVE+"/kg.json"))["key"]})
    for s in ("listenarr","kapowarr","komga"): print(g.post(f"/api/svc/{s}/test")["msg"])
    g.post("/api/settings",{"mylar_url":"http://127.0.0.1:8091","mylar_key":"0123456789abcdef0123456789abcdef"}); print(g.post("/api/svc/mylar/test")["msg"]); g.post("/api/settings",{"mylar_key":"bad"}); print(g.post("/api/svc/mylar/test",code=400)["error"]); g.post("/api/settings",{"mylar_url":""})
    g.post("/api/settings",{"kapowarr_key":"wrong"}); ok("refused the key" in g.post("/api/svc/kapowarr/test",code=400)["error"],""); g.post("/api/settings",{"kapowarr_key":key("ka.key")})
    r=g.j("/api/get/search?kind=audio&q=the hound of the baskervilles"); ok(r[0]["asin"]=="B000000004" and not r[0]["have"],r); ok(g.j("/api/get/search?kind=audio&q=treasure island")[0]["have"]==ti,"have it")
    q=g.post("/api/get/ask",{"svc":"listenarr","item":r[0]}); print(q); w=g.j("/api/get")["items"]; ok(len(w)==1 and w[0]["title"]=="The Hound of the Baskervilles",w); q=g.post("/api/get/ask",{"svc":"listenarr","item":r[0]}); ok(len(g.j("/api/get")["items"])==1,"asking twice is one request")
    lib=json.loads(subprocess.run(["curl","-s","-H","X-Api-Key: "+key("la.key"),"http://127.0.0.1:4545/api/v1/library"],capture_output=True).stdout); ok(any(x["title"]=="The Hound of the Baskervilles" and x["authors"]==["Arthur Conan Doyle"] and x["asin"]=="B000000004" and x["monitored"] for x in lib),lib)
    r=g.j("/api/get/search?kind=comic&q=zed"); ok(r[0]["title"]=="Zed Hero" and r[0]["issues"]==3,r); print(g.post("/api/get/ask",{"svc":"kapowarr","item":r[0]})); ok(len(g.j("/api/get")["items"])==2 and g.post("/api/get/ask",{"svc":"kapowarr","item":r[0]}) and len(g.j("/api/get")["items"])==2,"asking again picks up the same series")
    g.post("/api/get/check"); w={i["title"]:i for i in g.j("/api/get")["items"]}; print({k:(v["state"],v["text"],v["msg"]) for k,v in w.items()}); ok(w["Zed Hero"]["state"] in("looking","coming") and not g.j("/api/get")["errors"],g.j("/api/get"))
    asker=P["Asker"]; ok(asker.j("/api/get")["items"]==[],"people see their own requests")
    # Komga: real library, read a comic there, change one here
    kk={"X-API-Key":json.load(open(LIVE+"/kg.json"))["key"],"Content-Type":"application/json"}
    def kom(m,p,j=None): r=subprocess.run(["curl","-s","-X",m,*sum((["-H",f"{a}: {b}"] for a,b in kk.items()),[]),*(["-d",json.dumps(j)] if j is not None else []),"http://127.0.0.1:25600"+p],capture_output=True).stdout; return json.loads(r) if r else {}
    for l in kom("GET","/api/v1/libraries"): kom("DELETE","/api/v1/libraries/"+l["id"])
    kom("POST","/api/v1/libraries",{"name":"Comics","root":KG,"importComicInfoBook":True,"importComicInfoSeries":True,"importComicInfoCollection":True,"importComicInfoReadList":True,"importComicInfoSeriesAppendVolume":True,"importEpubBook":True,"importEpubSeries":True,"importMylarSeries":True,"importLocalArtwork":True,"importBarcodeIsbn":False,"scanForceModifiedTime":False,"scanInterval":"DISABLED","scanOnStartup":False,"scanCbx":True,"scanPdf":True,"scanEpub":True,"scanDirectoryExclusions":[],"repairExtensions":False,"convertToCbz":False,"emptyTrashAfterScan":False,"seriesCover":"FIRST","hashFiles":True,"hashPages":False,"hashKoreader":False,"analyzeDimensions":True})
    def books(): return {b["name"]:b for b in kom("GET","/api/v1/books?size=50").get("content",[]) if b["media"]["status"]=="READY"}
    for _ in range(60):
        if len(books())==3: break
        time.sleep(1)
    kb=books(); ok(len(kb)==3,kom("GET","/api/v1/books")); a,b2,c3=[kb[x] for x in sorted(kb)]
    kom("PATCH",f"/api/v1/books/{a['id']}/read-progress",{"completed":True}); kom("PATCH",f"/api/v1/books/{b2['id']}/read-progress",{"page":2})
    g.post("/api/run/places/komga"); print(wait()); cb=sorted((b for b in g.j("/api/books?kind=comic")["books"]),key=lambda b:b["title"]); ok([b["pct"] for b in cb]==[1,.5,None],[(b["title"],b["pct"]) for b in cb])
    import arr as AR
    ok(AR.tell_komga(db) is False,"first look only remembers"); g.post(f"/api/libraries/{lc}",{"allow_changes":True}); g.post("/api/edit",{"ids":[cb[0]["id"]],"fields":{"publisher":"Stackroom Press"}}); g.post("/api/run/save",{"ids":[cb[0]["id"]]}); wait(); ok(AR.tell_komga(db) is True and AR.tell_komga(db) is False,"told once")
    for _ in range(40):
        s=kom("GET","/api/v1/series/"+a["seriesId"])["metadata"].get("publisher")
        if s: break
        time.sleep(1)
    ok(s=="Stackroom Press",("Komga picked it up from the file",s))

# --- mail, with a mail server that listens
import socketserver
got=[]
class M(socketserver.StreamRequestHandler):
    def handle(s):
        w=lambda t:s.wfile.write((t+"\r\n").encode()); w("220 hi"); body=None
        for line in s.rfile:
            t=line.decode("utf-8","ignore").rstrip("\r\n")
            if body is not None:
                if t==".": got.append("\n".join(body)); body=None; w("250 ok")
                else: body.append(t)
            elif t[:4].upper()=="EHLO": w("250-x"); w("250 SIZE 99999999")
            elif t.upper()=="DATA": body=[]; w("354 go")
            elif t.upper()=="QUIT": w("221 bye"); return
            else: w("250 ok")
sv=socketserver.ThreadingTCPServer(("127.0.0.1",0),M); threading.Thread(target=sv.serve_forever,daemon=True).start()
g.post("/api/settings",{"mail":{"host":"127.0.0.1","port":sv.server_address[1],"user":"","from":"me@x.org"}}); g.post("/api/devices",{"devices":[{"name":"Kindle","email":"me@kindle.com"}]}); ok(P["Editor"].get("/api/devices").status_code==403,"")
g.post("/api/send",{"ids":[dr],"to":"other@x.com"},400); g.post("/api/send",{"ids":[dr],"to":"me@kindle.com"}); print(wait())
import email; m=email.message_from_string(got[0]); at=[p for p in m.walk() if p.get_filename()]; ok(at[0].get_filename()=="Dracula - Bram Stoker.epub","name"); xx=zipfile.ZipFile(io.BytesIO(at[0].get_payload(decode=True))).read("OPS/book.opf").decode(); ok("Boss" in xx,xx)
g.post("/api/settings",{"mail":{"host":"127.0.0.1","port":sv.server_address[1],"user":"u","from":"me@x.org","pass":"pw"}}); g.post("/api/send",{"ids":[dr],"to":"me@kindle.com"}); ok("no encryption" in wait(False),"never a password in the clear")
print(f"All {n} checks passed"); os._exit(0)
