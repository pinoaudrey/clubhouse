import json,sys
from datetime import datetime,timezone
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
snap=json.load(open(sys.argv[1]))
class H(BaseHTTPRequestHandler):
    protocol_version="HTTP/1.1"
    def do_GET(self):
        b=json.dumps({**snap,"generated_at":datetime.now(timezone.utc).isoformat()}).encode()
        self.send_response(200); self.send_header("Content-Length",str(len(b))); self.end_headers(); self.wfile.write(b)
    def log_message(self,*a): pass
ThreadingHTTPServer(("127.0.0.1",8737),H).serve_forever()
