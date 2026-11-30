import hashlib,http.client,importlib.util,os,tempfile,threading,unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
class UtopiaStorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.token="t"*48
        self.env=patch.dict(os.environ,{"UTOPIA_DATA_DIR":self.tmp.name,"UTOPIA_API_TOKEN":self.token,"UTOPIA_MAX_OBJECT_BYTES":"1024"})
        self.env.start()
        spec=importlib.util.spec_from_file_location("utopia_server",Path(__file__).parents[1]/"server.py")
        self.mod=importlib.util.module_from_spec(spec); spec.loader.exec_module(self.mod); self.mod.initialize()
        self.httpd=ThreadingHTTPServer(("127.0.0.1",0),self.mod.Handler)
        self.thread=threading.Thread(target=self.httpd.serve_forever,daemon=True); self.thread.start()
        self.port=self.httpd.server_address[1]
    def tearDown(self):
        self.httpd.shutdown(); self.httpd.server_close(); self.thread.join(timeout=2)
        self.env.stop(); self.tmp.cleanup()
    def request(self,method,path,body=None,auth=True):
        conn=http.client.HTTPConnection("127.0.0.1",self.port,timeout=3)
        headers={"Content-Type":"application/octet-stream"}
        if auth: headers["Authorization"]="Bearer "+self.token
        if body is not None: headers["Content-Length"]=str(len(body))
        conn.request(method,path,body=body,headers=headers); response=conn.getresponse()
        result=response.status,{k.lower():v for k,v in response.getheaders()},response.read(); conn.close()
        return result
    def test_health_is_public_and_minimal(self):
        status,_,body=self.request("GET","/healthz",auth=False)
        self.assertEqual(status,200); self.assertEqual(body,b'{"status":"ok","service":"utopia-storage"}')
    def test_upload_is_content_addressed_and_idempotent(self):
        data=b"Utopia keeps this object intact"; digest=hashlib.sha256(data).hexdigest()
        status,_,body=self.request("PUT",f"/v1/objects/{digest}",data)
        self.assertEqual(status,201); self.assertIn(b'"stored":true',body)
        status,_,body=self.request("PUT",f"/v1/objects/{digest}",data)
        self.assertEqual(status,200); self.assertIn(b'"stored":false',body)
        status,headers,downloaded=self.request("GET",f"/v1/objects/{digest}")
        self.assertEqual(status,200); self.assertEqual(downloaded,data); self.assertEqual(headers["x-content-sha256"],digest)
    def test_rejects_hash_mismatch_and_unauthorized_access(self):
        status,_,_=self.request("PUT","/v1/objects/"+"0"*64,b"not-the-hash"); self.assertEqual(status,400)
        status,_,_=self.request("GET","/v1/objects/"+"0"*64,auth=False); self.assertEqual(status,401)
    def test_rejects_oversized_upload(self):
        data=b"x"*1025; digest=hashlib.sha256(data).hexdigest()
        status,_,_=self.request("PUT",f"/v1/objects/{digest}",data); self.assertEqual(status,413)
if __name__=="__main__": unittest.main()
