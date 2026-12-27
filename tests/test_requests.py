"""ReadMeABook and Mylar3, answered in the shapes of their published code."""
import os, shutil, sys
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path[:0] = [os.path.join(HERE, "..", "docker", "app"), os.path.join(HERE, "..", "docker", "app", "engine"), HERE]
import sys,os,tempfile,json,threading
os.environ["DATA_DIR"]=tempfile.mkdtemp()
import web,arr as A
from http.server import *; from urllib.parse import *
db=web.db; log=[]; st={"status":"awaiting_approval","progress":0}
class H(BaseHTTPRequestHandler):
    def log_message(s,*a): pass
    def out(s,c,j): d=json.dumps(j).encode(); s.send_response(c); s.send_header("Content-Length",str(len(d))); s.end_headers(); s.wfile.write(d)
    def do_GET(s):
        u=urlparse(s.path); q=dict(parse_qsl(u.query)); log.append(("GET",s.path))
        if u.path=="/api" :                                      # Mylar3, shapes from mylar/api.py and mb.py
            if q["cmd"]=="findComic": return s.out(200,[{"name":"Zed","comicyear":"1999","comicid":"77","issues":"2","publisher":"P","description":"d","haveit":"No","comicimage":"http://x/i.jpg"}])
            if q["cmd"]=="addComic": return s.out(200,{"success":True,"data":"Successfully queued up addding id: 77"})
            if q["cmd"]=="getComic": return s.out(200,{"success":True,"data":{"comic":[{"id":"77","name":"Zed","status":"Active"}],"issues":[{"status":"Downloaded"},{"status":"Snatched"}],"annuals":[]}})
        if s.headers.get("Authorization")!="Bearer rmab_k": return s.out(401,{"error":"Unauthorized","message":"no"})
        if u.path=="/api/auth/me": return s.out(200,{"user":{"username":"robin","role":"admin"}})
        if u.path=="/api/requests": return s.out(200,{"success":True,"requests":[{"id":"r-1",**st,"errorMessage":None,"audiobook":{}}],"nextCursor":None})
    def do_POST(s):
        b=json.loads(s.rfile.read(int(s.headers["Content-Length"]))); log.append(("POST",s.path,b))
        if b["audiobook"]["asin"]=="DUP": return s.out(409,{"error":"AlreadyAvailable","message":"This audiobook is already in your library"})
        s.out(201,{"success":True,"request":{"id":"r-1",**st}})
sv=ThreadingHTTPServer(("127.0.0.1",0),H); threading.Thread(target=sv.serve_forever,daemon=True).start(); U=f"http://127.0.0.1:{sv.server_address[1]}"
for s,k in (("readmeabook","rmab_k"),("mylar","k"*32)): db.set_setting(s+"_url",U); db.set_setting(s+"_key",k)
print(A.test(db,"readmeabook"))
it={"ref":"B1","asin":"B1","title":"T","authors":["A One","B Two"],"narrator":"N","cover":"http://c","description":""}
print(A.ask(db,"readmeabook",it)); b=log[-1][2]["audiobook"]; assert b=={"asin":"B1","title":"T","author":"A One, B Two","narrator":"N","coverArtUrl":"http://c"},b
try: A.ask(db,"readmeabook",{**it,"asin":"DUP"}); assert 0
except ValueError as e: print(e)
row=lambda s:tuple(db.one("select state,msg from wants where svc=?",(s,)))
st.update(status="downloading",progress=40); assert A.follow(db)==set() and row("readmeabook")==("coming","40%"),row("readmeabook")
st.update(status="available"); assert A.follow(db)=={"audio"} and row("readmeabook")==("here",""); assert A.follow(db)==set()
r=A.search(db,"comic","zed"); print(r[0]["title"],r[0]["ref"],r[0]["added"]); print(A.ask(db,"mylar",r[0])); assert A.follow(db)==set() and row("mylar")==("coming","1 on the way, 1 of 2 here"),row("mylar")
db.set_setting("readmeabook_key","bad")
try: A.test(db,"readmeabook"); assert 0
except ValueError as e: print(e)
print("All request checks passed"); os._exit(0)
