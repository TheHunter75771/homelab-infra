"""Fake Recorder for proxy_check.sh: echoes the path and the identity headers the proxy forwarded."""
import http.server, json
class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        n=int(self.headers.get('Content-Length',0)); self.rfile.read(n)
        out=json.dumps({"path":self.path,"u":self.headers.get("X-Limit-U"),"d":self.headers.get("X-Limit-D"),"auth":self.headers.get("Authorization"),**({"fm":self.headers["X-FM-User"]} if "X-FM-User" in self.headers else {})}).encode()
        self.send_response(200); self.send_header('Content-Length',str(len(out))); self.end_headers(); self.wfile.write(out)
    do_GET=do_POST
    def log_message(self,*a): pass
http.server.HTTPServer(("127.0.0.1", int(__import__("sys").argv[1])),H).serve_forever()
