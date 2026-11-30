#!/usr/bin/env python3
"""Utopia: two-independent-disk object storage with replicated local SQLite metadata."""
import hashlib,hmac,json,os,re,shutil,sqlite3,tempfile,threading
from datetime import datetime,timezone
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote,urlsplit
API_TOKEN=os.environ["UTOPIA_STORAGE_API_TOKEN"].encode()
ROOTS=[Path(p).resolve() for p in os.environ.get("UTOPIA_STORAGE_ROOTS","/data/disk-a,/data/disk-b").split(",") if p]
MAX_BYTES=int(os.environ.get("UTOPIA_MAX_OBJECT_BYTES",str(100*1024*1024)))
MIN_FREE_BYTES=int(os.environ.get("UTOPIA_MIN_FREE_BYTES",str(1024*1024*1024)))
BUCKET_RE=re.compile(r"^[a-z0-9][a-z0-9._-]{1,62}$")
LOCK=threading.RLock()
def metadata_path(root): return root/"metadata.sqlite3"
def metadata_connect(root):
 c=sqlite3.connect(metadata_path(root),timeout=30);c.row_factory=sqlite3.Row
 c.execute("PRAGMA synchronous=FULL");return c
def initialize_metadata(root):
 root.mkdir(parents=True,exist_ok=True)
 with metadata_connect(root) as c:
  c.execute("PRAGMA journal_mode=WAL")
  c.execute("""CREATE TABLE IF NOT EXISTS objects(bucket TEXT NOT NULL,object_key TEXT NOT NULL,version INTEGER NOT NULL,sha256 TEXT NOT NULL CHECK(length(sha256)=64),byte_size INTEGER NOT NULL CHECK(byte_size>=0),content_type TEXT NOT NULL,deleted_at TEXT,PRIMARY KEY(bucket,object_key,version))""")
  c.execute("""CREATE TABLE IF NOT EXISTS events(event_id INTEGER PRIMARY KEY AUTOINCREMENT,bucket TEXT NOT NULL,object_key TEXT NOT NULL,version INTEGER NOT NULL,action TEXT NOT NULL CHECK(action IN ('PUT','SOFT_DELETE')),sha256 TEXT NOT NULL,created_at TEXT NOT NULL,UNIQUE(bucket,object_key,version,action,sha256))""")
  c.execute("CREATE INDEX IF NOT EXISTS objects_current_idx ON objects(bucket,object_key,version DESC)")
def metadata_ready():
 try:
  for root in ROOTS:
   with metadata_connect(root) as c:c.execute("SELECT COUNT(*) FROM objects").fetchone()
  return True
 except Exception:return False
def physical_device_id(root):
 st=os.stat(root)
 sysdev=Path("/sys/dev/block")/f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"
 if not sysdev.exists(): return None
 node=sysdev.resolve()
 if (node/"partition").exists(): node=node.parent
 def leaves(name,seen):
  if name in seen:return None
  seen.add(name)
  cls=Path("/sys/class/block")/name
  if not cls.exists() or (cls/"loop"/"backing_file").exists():return None
  resolved=cls.resolve()
  if (resolved/"partition").exists():return leaves(resolved.parent.name,seen)
  slaves=cls/"slaves"
  children=list(slaves.iterdir()) if slaves.exists() else []
  if children:
   result=set()
   for child in children:
    part=leaves(child.name,seen)
    if part is None:return None
    result.update(part)
   return result
  if name.startswith(("loop","ram","zram")):return None
  return {name}
 found=leaves(node.name,set())
 return ",".join(sorted(found)) if found else None

def disk_status():
 disks=[]
 for root in ROOTS:
  root.mkdir(parents=True,exist_ok=True);u=shutil.disk_usage(root)
  physical=physical_device_id(root);mounted=os.path.ismount(root)
  disks.append({"path":str(root),"physical_device":physical,"mounted":mounted,"total_bytes":u.total,"used_bytes":u.used,"free_bytes":u.free,"capacity_ready":u.free>=MIN_FREE_BYTES})
 identities=[set(x.split(",")) if x else set() for x in (d["physical_device"] for d in disks)]
 distinct=len(set().union(*identities)) if identities else 0
 independent=len(ROOTS)>=2 and all(identities) and all(d["mounted"] for d in disks) and all(identities[i].isdisjoint(identities[j]) for i in range(len(identities)) for j in range(i+1,len(identities)))
 return {"configured_disks":len(ROOTS),"distinct_devices":distinct,"redundancy_ready":bool(independent),"capacity_ready":bool(disks) and all(d["capacity_ready"] for d in disks),"minimum_free_bytes":MIN_FREE_BYTES,"disks":disks}
def object_path(root,digest):
 if not re.fullmatch(r"[a-f0-9]{64}",digest):raise ValueError("Invalid SHA-256 digest")
 return root/"objects"/digest[:2]/digest[2:4]/digest
def write_replica(root,digest,payload):
 target=object_path(root,digest);target.parent.mkdir(parents=True,exist_ok=True)
 if target.exists():
  if hashlib.sha256(target.read_bytes()).hexdigest()!=digest:raise RuntimeError("Existing object failed integrity check")
  return
 fd,tmp=tempfile.mkstemp(prefix=".utopia-",dir=str(target.parent))
 try:
  with os.fdopen(fd,"wb") as f:f.write(payload);f.flush();os.fsync(f.fileno())
  os.replace(tmp,target);d=os.open(str(target.parent),os.O_RDONLY)
  try:os.fsync(d)
  finally:os.close(d)
 finally:
  if os.path.exists(tmp):os.unlink(tmp)
def validate_name(bucket,key):
 if not BUCKET_RE.fullmatch(bucket):raise ValueError("Invalid bucket name")
 parts=key.split("/")
 if not key or len(key)>1024 or any(p in ("",".","..") for p in parts) or any("\\" in p or "\x00" in p for p in parts):raise ValueError("Invalid object key")
def latest_metadata(bucket,key):
 rows=[]
 for root in ROOTS:
  with metadata_connect(root) as c:
   r=c.execute("SELECT bucket,object_key,version,sha256,byte_size,content_type,deleted_at FROM objects WHERE bucket=? AND object_key=? ORDER BY version DESC LIMIT 1",(bucket,key)).fetchone()
   if r:rows.append(dict(r))
 if not rows:return None
 v=max(r["version"] for r in rows);same=[r for r in rows if r["version"]==v]
 return max(same,key=lambda r:r["deleted_at"] is not None)
def record_object(bucket,key,digest,size,content_type):
 with LOCK:
  latest=latest_metadata(bucket,key)
  if latest and latest["sha256"]==digest and not latest["deleted_at"]:version=latest["version"]
  else:
   versions=[]
   for root in ROOTS:
    with metadata_connect(root) as c:versions.append(c.execute("SELECT COALESCE(MAX(version),0) FROM objects WHERE bucket=? AND object_key=?",(bucket,key)).fetchone()[0])
   version=max(versions,default=0)+1
  created=datetime.now(timezone.utc).isoformat()
  for root in ROOTS:
   with metadata_connect(root) as c:
    c.execute("INSERT OR IGNORE INTO objects(bucket,object_key,version,sha256,byte_size,content_type,deleted_at) VALUES(?,?,?,?,?,?,NULL)",(bucket,key,version,digest,size,content_type))
    c.execute("INSERT OR IGNORE INTO events(bucket,object_key,version,action,sha256,created_at) VALUES(?,?,?,'PUT',?,?)",(bucket,key,version,digest,created))
  return version
def soft_delete(bucket,key):
 with LOCK:
  row=latest_metadata(bucket,key)
  if not row:return None
  version,digest=row["version"],row["sha256"];stamp=datetime.now(timezone.utc).isoformat()
  for root in ROOTS:
   with metadata_connect(root) as c:
    c.execute("UPDATE objects SET deleted_at=COALESCE(deleted_at,?) WHERE bucket=? AND object_key=? AND version=?",(stamp,bucket,key,version))
    c.execute("INSERT OR IGNORE INTO events(bucket,object_key,version,action,sha256,created_at) VALUES(?,?,?,'SOFT_DELETE',?,?)",(bucket,key,version,digest,stamp))
  return version
class Handler(BaseHTTPRequestHandler):
 server_version="UtopiaStorage/2.0"
 def send_json(self,status,value):
  b=json.dumps(value,separators=(",",":")).encode();self.send_response(status);self.send_header("Content-Type","application/json");self.send_header("Content-Length",str(len(b)));self.send_header("Cache-Control","no-store");self.end_headers();self.wfile.write(b)
 def authorized(self):return bool(API_TOKEN) and hmac.compare_digest(self.headers.get("Authorization","").encode(),b"Bearer "+API_TOKEN)
 def parse_object_path(self):
  raw=urlsplit(self.path).path
  if not raw.startswith("/v1/objects/"):raise ValueError("Unknown endpoint")
  parts=[unquote(x) for x in raw[len("/v1/objects/"):].split("/")]
  if len(parts)<2:raise ValueError("Bucket and object key are required")
  bucket,key=parts[0],"/".join(parts[1:]);validate_name(bucket,key);return bucket,key
 def do_GET(self):
  path=urlsplit(self.path).path
  if path=="/control":
   page=Path(__file__).with_name("control.html").read_bytes()
   self.send_response(200);self.send_header("Content-Type","text/html; charset=utf-8");self.send_header("Content-Length",str(len(page)));self.send_header("Cache-Control","no-store");self.end_headers();self.wfile.write(page);return
  if path=="/healthz":
   disk=disk_status();meta=metadata_ready();ready=disk["redundancy_ready"] and disk["capacity_ready"] and meta
   return self.send_json(200 if ready else 503,{"service":"utopia-storage","ready":ready,"database":meta,"metadata":"replicated-local-sqlite" if meta else "unavailable",**disk})
  if not self.authorized():return self.send_json(401,{"error":"unauthorized"})
  if path=="/v1/status":
   summaries=[]
   for root in ROOTS:
    with metadata_connect(root) as c:
     row=c.execute("""SELECT COUNT(*),COALESCE(SUM(byte_size),0),COUNT(DISTINCT bucket) FROM objects o WHERE deleted_at IS NULL AND version=(SELECT MAX(x.version) FROM objects x WHERE x.bucket=o.bucket AND x.object_key=o.object_key)""").fetchone()
     event=c.execute("SELECT MAX(created_at) FROM events").fetchone()[0]
     summaries.append({"active_objects":row[0],"logical_bytes":row[1],"bucket_count":row[2],"latest_event":event})
   best=max(summaries,key=lambda x:(x["active_objects"],x["logical_bytes"])) if summaries else {"active_objects":0,"logical_bytes":0,"bucket_count":0,"latest_event":None}
   return self.send_json(200,best)
  if path=="/v1/stats":
   out={"objects":0,"bytes":0}
   for root in ROOTS:
    with metadata_connect(root) as c:r=c.execute("SELECT COUNT(*),COALESCE(SUM(byte_size),0) FROM objects WHERE deleted_at IS NULL").fetchone()
    out["objects"]=max(out["objects"],r[0]);out["bytes"]=max(out["bytes"],r[1])
   return self.send_json(200,out)
  try:
   bucket,key=self.parse_object_path();row=latest_metadata(bucket,key)
   if not row or row["deleted_at"]:return self.send_json(404,{"error":"not_found"})
   digest,size,typ,version=row["sha256"],row["byte_size"],row["content_type"],row["version"]
   for root in ROOTS:
    f=object_path(root,digest)
    if f.is_file():
     payload=f.read_bytes()
     if len(payload)==size and hashlib.sha256(payload).hexdigest()==digest:
      self.send_response(200);self.send_header("Content-Type",typ);self.send_header("Content-Length",str(size));self.send_header("ETag",'"'+digest+'"');self.send_header("X-Utopia-Version",str(version));self.end_headers();self.wfile.write(payload);return
   return self.send_json(503,{"error":"all_replicas_missing_or_corrupt"})
  except ValueError as e:return self.send_json(400,{"error":str(e)})
  except Exception:return self.send_json(503,{"error":"metadata_unavailable"})
 def do_HEAD(self):
  if not self.authorized():return self.send_json(401,{"error":"unauthorized"})
  try:
   b,k=self.parse_object_path();r=latest_metadata(b,k)
   if not r or r["deleted_at"]:return self.send_json(404,{"error":"not_found"})
   self.send_response(200);self.send_header("Content-Length",str(r["byte_size"]));self.send_header("ETag",'"'+r["sha256"]+'"');self.send_header("X-Utopia-Version",str(r["version"]));self.end_headers()
  except ValueError as e:return self.send_json(400,{"error":str(e)})
  except Exception:return self.send_json(503,{"error":"metadata_unavailable"})
 def do_PUT(self):
  if not self.authorized():return self.send_json(401,{"error":"unauthorized"})
  try:
   b,k=self.parse_object_path();disk=disk_status()
   if not disk["redundancy_ready"]:return self.send_json(503,{"error":"two_independent_disks_required",**disk})
   if not disk["capacity_ready"] or not metadata_ready():return self.send_json(507,{"error":"storage_capacity_or_metadata_unavailable",**disk})
   n=int(self.headers.get("Content-Length","-1"))
   if n<0 or n>MAX_BYTES:return self.send_json(413,{"error":"invalid_or_oversized_content_length","max_bytes":MAX_BYTES})
   if any(d["free_bytes"]<n+MIN_FREE_BYTES for d in disk["disks"]):return self.send_json(507,{"error":"insufficient_storage_reserve","minimum_free_bytes":MIN_FREE_BYTES,**disk})
   payload=self.rfile.read(n)
   if len(payload)!=n:return self.send_json(400,{"error":"incomplete_upload"})
   digest=hashlib.sha256(payload).hexdigest()
   for root in ROOTS:write_replica(root,digest,payload)
   version=record_object(b,k,digest,n,self.headers.get("Content-Type","application/octet-stream")[:255])
   return self.send_json(201,{"bucket":b,"key":k,"version":version,"sha256":digest,"bytes":n,"replicas":len(ROOTS)})
  except ValueError as e:return self.send_json(400,{"error":str(e)})
  except Exception:return self.send_json(503,{"error":"storage_write_failed"})
 def do_DELETE(self):
  if not self.authorized():return self.send_json(401,{"error":"unauthorized"})
  try:
   b,k=self.parse_object_path();v=soft_delete(b,k)
   if v is None:return self.send_json(404,{"error":"not_found"})
   return self.send_json(200,{"deleted":True,"soft_delete":True,"version":v})
  except ValueError as e:return self.send_json(400,{"error":str(e)})
  except Exception:return self.send_json(503,{"error":"metadata_unavailable"})
 def log_message(self,fmt,*args):print(json.dumps({"event":"http","message":fmt%args}),flush=True)
def main():
 if len(API_TOKEN)<32:raise RuntimeError("UTOPIA_STORAGE_API_TOKEN must contain at least 32 characters")
 for root in ROOTS:initialize_metadata(root)
 server=ThreadingHTTPServer(("0.0.0.0",int(os.environ.get("UTOPIA_PORT","8081"))),Handler);server.daemon_threads=True
 print("Utopia online; object bytes and metadata replicated to two disks; PostgreSQL-independent.",flush=True);server.serve_forever()
if __name__=="__main__":main()
