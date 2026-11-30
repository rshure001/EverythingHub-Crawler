#!/usr/bin/env python3
"""Utopia Disk Storage Center: private, content-addressed object vault."""
import hashlib,hmac,json,os,re,sqlite3,tempfile,threading
from datetime import datetime,timezone
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
DATA_DIR=Path(os.environ.get("UTOPIA_DATA_DIR","/var/lib/utopia")).resolve()
OBJECT_DIR,TMP_DIR,DB_PATH=DATA_DIR/"objects",DATA_DIR/"tmp",DATA_DIR/"metadata.sqlite3"
TOKEN=os.environ.get("UTOPIA_API_TOKEN","")
MAX_OBJECT_BYTES=int(os.environ.get("UTOPIA_MAX_OBJECT_BYTES",str(2*1024**3)))
HASH_RE=re.compile(r"^[a-f0-9]{64}$")
DB_LOCK=threading.RLock()
def initialize():
    if len(TOKEN)<32: raise RuntimeError("UTOPIA_API_TOKEN must contain at least 32 characters")
    if MAX_OBJECT_BYTES<1: raise RuntimeError("UTOPIA_MAX_OBJECT_BYTES must be positive")
    OBJECT_DIR.mkdir(parents=True,exist_ok=True); TMP_DIR.mkdir(parents=True,exist_ok=True)
    with sqlite3.connect(DB_PATH) as db:
        db.execute("PRAGMA journal_mode=WAL"); db.execute("PRAGMA synchronous=FULL")
        db.execute("""CREATE TABLE IF NOT EXISTS objects (
        sha256 TEXT PRIMARY KEY CHECK(length(sha256)=64),
        size_bytes INTEGER NOT NULL CHECK(size_bytes>=0),
        content_type TEXT NOT NULL, created_at TEXT NOT NULL)""")
def object_path(digest):
    if not HASH_RE.fullmatch(digest): raise ValueError("invalid object digest")
    return OBJECT_DIR/digest[:2]/digest[2:4]/digest
def file_sha256(path):
    h=hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda:stream.read(1024*1024),b""): h.update(chunk)
    return h.hexdigest()
class Handler(BaseHTTPRequestHandler):
    server_version="UtopiaStorage/1.0"
    def log_message(self,fmt,*args): print("utopia-storage: "+(fmt%args),flush=True)
    def _json(self,status,payload):
        body=json.dumps(payload,separators=(",",":")).encode()
        self.send_response(status); self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(body))); self.send_header("Cache-Control","no-store")
        self.end_headers(); self.wfile.write(body)
    def _authorized(self):
        if not hmac.compare_digest(self.headers.get("Authorization",""),"Bearer "+TOKEN):
            self._json(401,{"error":"unauthorized"}); return False
        return True
    def _digest_from_path(self):
        parts=urlsplit(self.path).path.strip("/").split("/")
        if len(parts)!=3 or parts[:2]!=["v1","objects"] or not HASH_RE.fullmatch(parts[2]):
            self._json(404,{"error":"not_found"}); return None
        return parts[2]
    def do_GET(self):
        if urlsplit(self.path).path=="/healthz":
            self._json(200,{"status":"ok","service":"utopia-storage"}); return
        if not self._authorized(): return
        digest=self._digest_from_path()
        if digest is None: return
        path=object_path(digest)
        if not path.is_file(): self._json(404,{"error":"object_not_found"}); return
        if file_sha256(path)!=digest: self._json(500,{"error":"integrity_check_failed"}); return
        with DB_LOCK,sqlite3.connect(DB_PATH) as db:
            row=db.execute("SELECT content_type FROM objects WHERE sha256=?",(digest,)).fetchone()
        self.send_response(200); self.send_header("Content-Type",row[0] if row else "application/octet-stream")
        self.send_header("Content-Length",str(path.stat().st_size)); self.send_header("ETag",'"'+digest+'"')
        self.send_header("X-Content-SHA256",digest); self.send_header("Cache-Control","private, no-store")
        self.end_headers()
        with path.open("rb") as stream:
            for chunk in iter(lambda:stream.read(1024*1024),b""): self.wfile.write(chunk)
    def do_HEAD(self):
        if not self._authorized(): return
        digest=self._digest_from_path()
        if digest is None: return
        path=object_path(digest)
        if not path.is_file(): self._json(404,{"error":"object_not_found"}); return
        self.send_response(200); self.send_header("Content-Length",str(path.stat().st_size))
        self.send_header("ETag",'"'+digest+'"'); self.send_header("X-Content-SHA256",digest); self.end_headers()
    def do_PUT(self):
        if not self._authorized(): return
        digest=self._digest_from_path()
        if digest is None: return
        try: length=int(self.headers.get("Content-Length","-1"))
        except ValueError: self._json(400,{"error":"invalid_content_length"}); return
        if length<0 or length>MAX_OBJECT_BYTES:
            self._json(413,{"error":"object_size_not_allowed","max_bytes":MAX_OBJECT_BYTES}); return
        target=object_path(digest); target.parent.mkdir(parents=True,exist_ok=True)
        fd,temp_name=tempfile.mkstemp(prefix="upload-",dir=TMP_DIR)
        actual_hash,received=hashlib.sha256(),0
        try:
            with os.fdopen(fd,"wb") as stream:
                while received<length:
                    chunk=self.rfile.read(min(1024*1024,length-received))
                    if not chunk: self._json(400,{"error":"incomplete_body"}); return
                    received+=len(chunk); actual_hash.update(chunk); stream.write(chunk)
                stream.flush(); os.fsync(stream.fileno())
            actual=actual_hash.hexdigest()
            if not hmac.compare_digest(actual,digest):
                self._json(400,{"error":"sha256_mismatch","actual_sha256":actual}); return
            if target.exists():
                if file_sha256(target)!=digest: self._json(500,{"error":"existing_object_corrupt"}); return
                self._json(200,{"sha256":digest,"size_bytes":length,"stored":False}); return
            os.replace(temp_name,target)
            dir_fd=os.open(target.parent,os.O_RDONLY)
            try: os.fsync(dir_fd)
            finally: os.close(dir_fd)
            content_type=self.headers.get("Content-Type","application/octet-stream")[:255]
            created=datetime.now(timezone.utc).isoformat()
            with DB_LOCK,sqlite3.connect(DB_PATH) as db:
                db.execute("PRAGMA synchronous=FULL")
                db.execute("INSERT OR IGNORE INTO objects(sha256,size_bytes,content_type,created_at) VALUES(?,?,?,?)",
                           (digest,length,content_type,created))
            self._json(201,{"sha256":digest,"size_bytes":length,"stored":True})
        finally:
            try: os.unlink(temp_name)
            except FileNotFoundError: pass
def main():
    initialize()
    host,port=os.environ.get("UTOPIA_BIND","0.0.0.0"),int(os.environ.get("UTOPIA_PORT","8080"))
    server=ThreadingHTTPServer((host,port),Handler); server.daemon_threads=True
    print(f"Utopia Storage listening on {host}:{port}; data={DATA_DIR}",flush=True)
    server.serve_forever()
if __name__=="__main__": main()
