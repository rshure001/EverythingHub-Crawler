#!/usr/bin/env python3
import hashlib,hmac,json,os,re,sqlite3,tempfile,time,threading
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse
ROOT=Path(os.getenv("UTOPIA_DATA_DIR","/data")).resolve()
OBJECTS=ROOT/"objects"; TMP=ROOT/"tmp"; DB=ROOT/"metadata.sqlite3"
TOKEN=os.getenv("UTOPIA_STORAGE_TOKEN",""); MAX_BYTES=int(os.getenv("UTOPIA_MAX_OBJECT_BYTES","268435456"))
VALID=re.compile(r"^[a-f0-9]{64}$"); LOCK=threading.Lock()
def db():
 c=sqlite3.connect(DB,timeout=30); c.row_factory=sqlite3.Row; return c
def init():
 ROOT.mkdir(parents=True,exist_ok=True); OBJECTS.mkdir(exist_ok=True); TMP.mkdir(exist_ok=True)
 with db() as c:
  c.execute("PRAGMA journal_mode=WAL"); c.execute("PRAGMA synchronous=FULL")
  c.execute("CREATE TABLE IF NOT EXISTS objects(sha256 TEXT PRIMARY KEY CHECK(length(sha256)=64),size_bytes INTEGER NOT NULL,content_type TEXT NOT NULL,created_at INTEGER NOT NULL)")
def objpath(d):
 if not VALID.fullmatch(d): raise ValueError("invalid id")
 return OBJECTS/d[:2]/d[2:4]/d
class H(BaseHTTPRequestHandler):
 server_version="UtopiaStorage/1.0"
 def reply(self,n,x):
  b=json.dumps(x,separators=(",",":")).encode(); self.send_response(n); self.send_header("Content-Type","application/json"); self.send_header("Content-Length",str(len(b))); self.send_header("Cache-Control","no-store"); self.end_headers(); self.wfile.write(b)
 def authorized(self):
  ok=bool(TOKEN) and hmac.compare_digest(self.headers.get("Authorization",""),"Bearer "+TOKEN)
  if not ok:self.reply(401,{"error":"unauthorized"})
  return ok
 def do_GET(self):
  p=urlparse(self.path).path
  if p=="/healthz":
   try:
    with db() as c:c.execute("SELECT 1")
    self.reply(200,{"status":"ok","service":"utopia-storage"})
   except Exception:self.reply(503,{"status":"unavailable"})
   return
  if not self.authorized():return
  if p=="/v1/stats":
   with db() as c:r=c.execute("SELECT COUNT(*) n,COALESCE(SUM(size_bytes),0) b FROM objects").fetchone()
   self.reply(200,{"objects":r["n"],"bytes":r["b"],"max_object_bytes":MAX_BYTES});return
  if p.startswith("/v1/objects/"):
   d=p.rsplit("/",1)[-1]
   if not VALID.fullmatch(d):self.reply(400,{"error":"invalid_object_id"});return
   f=objpath(d)
   with db() as c:r=c.execute("SELECT size_bytes,content_type FROM objects WHERE sha256=?",(d,)).fetchone()
   if r is None or not f.is_file():self.reply(404,{"error":"not_found"});return
   self.send_response(200);self.send_header("Content-Type",r["content_type"]);self.send_header("Content-Length",str(r["size_bytes"]));self.send_header("ETag",'"'+d+'"');self.send_header("X-Content-SHA256",d);self.send_header("Cache-Control","private, no-store");self.end_headers()
   with f.open("rb") as s:
    while True:
     b=s.read(1024*1024)
     if not b:break
     self.wfile.write(b)
   return
  self.reply(404,{"error":"not_found"})
 def do_POST(self):
  if urlparse(self.path).path!="/v1/objects":self.reply(404,{"error":"not_found"});return
  if not self.authorized():return
  try:n=int(self.headers.get("Content-Length",""))
  except ValueError:self.reply(411,{"error":"content_length_required"});return
  if n<0 or n>MAX_BYTES:self.reply(413,{"error":"object_too_large","max_bytes":MAX_BYTES});return
  typ=(self.headers.get("Content-Type") or "application/octet-stream").split(";")[0][:255]
  fd,tmp=tempfile.mkstemp(prefix="put-",dir=TMP); h=hashlib.sha256(); left=n
  try:
   with os.fdopen(fd,"wb") as out:
    while left:
     b=self.rfile.read(min(left,1024*1024))
     if not b:raise ConnectionError("incomplete upload")
     out.write(b);h.update(b);left-=len(b)
    out.flush();os.fsync(out.fileno())
   d=h.hexdigest(); dest=objpath(d);dest.parent.mkdir(parents=True,exist_ok=True)
   with LOCK:
    if dest.exists():os.unlink(tmp)
    else:
     os.replace(tmp,dest); q=os.open(dest.parent,os.O_DIRECTORY);os.fsync(q);os.close(q)
    with db() as c:c.execute("INSERT OR IGNORE INTO objects VALUES(?,?,?,?)",(d,n,typ,int(time.time())))
   self.reply(201,{"id":d,"sha256":d,"size_bytes":n,"content_type":typ,"immutable":True})
  except Exception as e:
   try:os.unlink(tmp)
   except FileNotFoundError:pass
   self.reply(500,{"error":"storage_write_failed","detail":str(e)[:120]})
 def log_message(self,fmt,*args):print(self.log_date_time_string(),fmt%args,flush=True)
if __name__=="__main__":
 if len(TOKEN)<32:raise SystemExit("UTOPIA_STORAGE_TOKEN must be at least 32 characters")
 init();ThreadingHTTPServer((os.getenv("UTOPIA_STORAGE_HOST","0.0.0.0"),int(os.getenv("UTOPIA_STORAGE_PORT","8080"))),H).serve_forever()
