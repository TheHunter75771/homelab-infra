"""End to end with a real Caddy (run.sh calls it when `caddy` is on PATH; docs/CONTRACTS.md §18.13): the member site
of the members-on Caddyfile, the real accounts service with its member listener, and a fake Recorder.
A map link from the admin page, a password, the session cookie, family-only data, a message with a queued push.
Usage: members_check.py <Caddyfile-mem> <scratch>"""
import base64
import json
import os
import pathlib
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = pathlib.Path(__file__).resolve().parent
src, tmp = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
ADMIN = "Basic " + base64.b64encode(b"admin:s3cret").decode()
SESS = ""
SAME = {"Sec-Fetch-Site": "same-origin"}
APPLE = "https://web.push.apple.com/QGuQyavXutnMH5Hd5cw5AvrfYMXCYq0D"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())


def fail(msg):
    print("members_check: " + msg, file=sys.stderr)
    sys.exit(1)


def req(port, method, path, body=None, headers=None, form=False):
    h = dict(headers or {})
    data = None
    if body is not None:
        if form:
            data = urllib.parse.urlencode(body).encode()
            h.setdefault("Content-Type", "application/x-www-form-urlencoded")
        else:
            data = json.dumps(body).encode()
            h.setdefault("Content-Type", "application/json")
    r = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), data=data, method=method, headers=h)
    try:
        with opener.open(r, timeout=10) as resp:
            return resp.status, dict(resp.headers), resp.read().decode()
    except urllib.error.HTTPError as e:
        out = e.read().decode()
        e.close()
        return e.code, dict(e.headers), out


class Recorder(BaseHTTPRequestHandler):
    seen = []

    def do_GET(self):
        Recorder.seen.append(self.path)
        if self.path == "/api/0/last":
            out = [{"username": u, "device": "phone", "lat": 1, "lon": 2, "tst": 3} for u in ("sammy", "alex", "zed")]
        else:
            out = {"data": [{"lat": 1, "lon": 2, "tst": 3}]}
        b = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def log_message(self, *a):
        pass


hash_ = subprocess.run(["caddy", "hash-password", "--plaintext", "s3cret"], capture_output=True, text=True,
                       check=True).stdout.strip()
conf = src.read_text()
for a, b in (("172.29.17.2:8083", "127.0.0.1:29083"), ("172.29.17.3:8080", "127.0.0.1:29080"),
             ("172.29.17.5:8090", "127.0.0.1:29090"), ("172.29.17.5:8091", "127.0.0.1:29091"),
             ("172.29.17.5:8092", "127.0.0.1:29092")):
    conf = conf.replace(a, b)
for port in (8086, 8087, 8088, 8089):
    conf = re.sub(r"^:%d \{" % port, ":2%d {" % (port - 8000 + 9000), conf, flags=re.M)
key = tmp / "admin-m.key"
key.write_text(os.urandom(32).hex())
conf = conf.replace("{file./run/family-map/admin.key}", "{file.%s}" % key)
conf = conf.replace("$2a$14$ABCDEFGHIJKLMNOPQRSTUuabcdefghijklmnopqrstuvwxyz01234", hash_)
conf = conf.replace("root * /srv/web", "root * %s" % (HERE.parent / "files" / "web"))
(tmp / "Caddyfile.mem").write_text(conf)
data = tmp / "memdata"
data.mkdir(exist_ok=True)
pub = tmp / "vapid-public"
pub.write_text("B" + "A" * 86 + "\n")
env = dict(os.environ, XDG_DATA_HOME=str(tmp / "d3"), XDG_CONFIG_HOME=str(tmp / "c3"))
log = open(tmp / "caddy-mem.log", "w")
rec = ThreadingHTTPServer(("127.0.0.1", 29083), Recorder)
threading.Thread(target=rec.serve_forever, daemon=True).start()
procs = [
    subprocess.Popen([sys.executable, "-I", str(HERE.parent / "files" / "family_accounts.py"), "--data", str(data),
                      "--public-url", "https://box.example.ts.net:8451/pub", "--host", "127.0.0.1",
                      "--public-port", "29090", "--admin-port", "29091", "--admin-key-file", str(key),
                      "--member-port", "29092", "--member-url", "https://box.example.ts.net:8454",
                      "--recorder", "http://127.0.0.1:29083", "--vapid-public-file", str(pub)]),
    subprocess.Popen(["caddy", "run", "--config", str(tmp / "Caddyfile.mem"), "--adapter", "caddyfile"],
                     stdout=log, stderr=log, env=env),
]
M = 29089


def admin(method, path, form=None):
    return req(29088, method, path, form, {"Cookie": SESS, "Sec-Fetch-Site": "same-origin"}, form=True)


try:
    for _ in range(100):
        try:
            if req(M, "GET", "/healthz")[0] == 200 and req(29092, "GET", "/healthz")[0] == 200:
                break
        except OSError:
            pass
        time.sleep(0.1)
    # §18.14: the admin signs in once; the session cookie stands in for the password from here on.
    SESS = req(29088, "GET", "/fm-signin", headers={"Authorization": ADMIN})[1]["Set-Cookie"].split(";")[0]
    # Two families straight into the state through the admin site.
    for name in ("Hunters", "Others"):
        if admin("POST", "/admin/family", {"name": name})[0] != 303:
            fail("create family")
    page = admin("GET", "/admin/")[2]
    fids = re.findall(r"name='family' value='([a-f0-9]{12})'", page)
    # Join three people through invites (the real flow), two in the first family.
    fam_ids = list(dict.fromkeys(fids))
    for fid, user in ((fam_ids[0], "sammy"), (fam_ids[0], "alex"), (fam_ids[1], "zed")):
        admin("POST", "/admin/invite", {"family": fid, "days": "7", "uses": "1"})
        codes = re.findall(r"/join/([A-Za-z0-9_-]{22,})</code>", admin("GET", "/admin/")[2])
        ok = False
        for code in codes:
            st, hdr, _ = req(29086, "POST", "/join/" + code, {"display": user.title(), "username": user}, form=True)
            if st == 303:
                ok = True
                break
        if not ok:
            fail("join " + user)
        rid = re.search(r"name='id' value='([a-f0-9]{12})'", admin("GET", "/admin/")[2]).group(1)
        admin("POST", "/admin/approve", {"id": rid})
    # The page and its files are public (they hold nothing); every data call needs the session.
    st, hdr, out = req(M, "GET", "/")
    if st != 200 or "<title>Family map</title>" not in out or "manifest-src 'self'" not in hdr.get("Content-Security-Policy", ""):
        fail("member page: %s" % st)
    if json.loads(req(M, "GET", "/config.json")[2]) != {"adminPort": None, "member": True}:
        fail("config.json")
    for path in ("/api/0/last", "/families.json", "/places.json", "/m/me", "/m/messages"):
        if req(M, "GET", path)[0] != 401:
            fail("no session but not 401: " + path)
    if req(M, "GET", "/api/0/list")[0] != 404 and "<title>" not in req(M, "GET", "/api/0/list")[2]:
        fail("other Recorder API reachable")
    if req(M, "GET", "/admin/")[0] == 200 and "Family map accounts" in req(M, "GET", "/admin/")[2]:
        fail("admin pages on the member site")
    # A map link from the admin page.
    out = admin("POST", "/admin/maplink", {"user": "sammy"})[2]
    tok = re.search(r"https://box\.example\.ts\.net:8454/#start=([A-Za-z0-9_-]+)", out).group(1)
    if req(M, "POST", "/m/start", {"token": tok, "password": "correct horse battery"})[0] != 403:
        fail("a POST without Sec-Fetch-Site was accepted")
    st, hdr, out = req(M, "POST", "/m/start", {"token": tok, "password": "correct horse battery"}, SAME)
    if st != 200 or "HttpOnly" not in hdr.get("Set-Cookie", ""):
        fail("start: %s %s" % (st, out[:200]))
    cookie = {"Cookie": hdr["Set-Cookie"].split(";")[0]}
    st, hdr, out = req(M, "GET", "/api/0/last", headers=cookie)
    if st != 200 or sorted(r["username"] for r in json.loads(out)) != ["alex", "sammy"]:
        fail("last: %s %s" % (st, out[:200]))
    if hdr.get("Cache-Control") != "no-store" or hdr.get("Content-Security-Policy", "").count("default-src") != 1:
        fail("headers on the data: %r" % hdr)
    q = "?user=alex&device=phone&from=2026-12-13T05:00:00&to=2026-12-14T05:00:00&format=json"
    if req(M, "GET", "/api/0/locations" + q, headers=cookie)[0] != 200:
        fail("locations of a family member")
    if req(M, "GET", "/api/0/locations" + q.replace("alex", "zed"), headers=cookie)[0] != 404:
        fail("locations of someone in another family")
    if not any(p.startswith("/api/0/locations?user=alex") for p in Recorder.seen) or \
            any("zed" in p for p in Recorder.seen if p.startswith("/api/0/locations")):
        fail("Recorder calls: %r" % Recorder.seen)
    fam = json.loads(req(M, "GET", "/families.json", headers=cookie)[2])["families"]
    if [m["user"] for m in fam[0]["members"]] != ["alex", "sammy"] or len(fam) != 1:
        fail("families: %r" % fam)
    # Only Noah sets alert levels and places (Noah 2026-12-13: "only I can set certain settings like speed
    # notification thresholds"): a signed-in member reaches no write path for them, whatever the spelling.
    def admin_state():
        return [admin("GET", p)[2] for p in ("/admin/places.json", "/admin/families.json")] + \
            [re.sub(r"[0-9a-f]{8,}|\d{1,2}:\d\d", "", admin("GET", "/admin/")[2])]
    # Every probe below targets something real (a live invite, a saved place), so the same body would succeed on
    # the admin site; a member route that reached it would change the snapshot or answer below 400.
    fid = fam_ids[0]
    admin("POST", "/admin/invite", {"family": fid, "days": "7", "uses": "5"})
    code = re.findall(r"/join/([A-Za-z0-9_-]{22,})</code>", admin("GET", "/admin/")[2])
    admin("POST", "/admin/placesave", {"name": "Home", "lat": "1", "lon": "1", "r": "100", "icon": "home"})
    pids = [x["id"] for x in json.loads(admin("GET", "/admin/places.json")[2])["places"]]
    if not code or not pids:
        fail("probe set-up: invite %r, places %r" % (code, pids))
    before = admin_state()
    writes = {"/places/settings": {"speed": "5", "speed_units": "mph", "battery": "50"},
              "/places/save": {"name": "Sneaky", "lat": "1", "lon": "1", "r": "100", "icon": "home"},
              "/places/delete": {"id": pids[0]}, "/admin/settings": {"speed": "5", "speed_units": "mph"},
              "/admin/placesave": {"name": "S", "lat": "1", "lon": "1", "r": "100", "icon": "home"},
              "/admin/placedel": {"id": pids[0]}, "/m/settings": {"speed": "5"}, "/m/../admin/settings": {"speed": "5"},
              "/m/%2e%2e/admin/settings": {"speed": "5"}, "//admin/settings": {"speed": "5"},
              "/admin/rename": {"family": fid, "name": "Hacked"}, "/admin/family": {"name": "Hacked"},
              "/admin/invite": {"family": fid, "days": "7", "uses": "5"},
              "/admin/revoke": {"code": code[0]}, "/admin/remove": {"user": "alex"},
              "/admin/relink": {"user": "alex"}, "/admin/maplink": {"user": "alex"}}
    for path, body in writes.items():
        for form in (False, True):
            st, _, out = req(M, "POST", path, body, dict(cookie, **SAME), form=form)
            if st < 400 or "start=" in out:
                fail("a member reached a write through %s (%s)" % (path, st))
    if admin_state() != before:
        fail("a member changed places, alert settings, families, invites or accounts")
    if req(M, "POST", "/m/push", {"endpoint": APPLE, "p256dh": "B" + "C" * 86, "auth": "D" * 22},
           dict(cookie, **SAME))[0] != 200:
        fail("push subscribe")
    st, _, out = req(M, "POST", "/m/send", {"to": "alex", "kind": "msg", "text": "On my way"}, dict(cookie, **SAME))
    if st != 200:
        fail("send: %s %s" % (st, out))
    if req(M, "POST", "/m/send", {"to": "zed", "kind": "ping"}, dict(cookie, **SAME))[0] != 404:
        fail("a ping to another family")
    # Sammy has the subscription; a message from alex reaches it as an outbox file.
    tok = re.search(r"/#start=([A-Za-z0-9_-]+)", admin("POST", "/admin/maplink", {"user": "alex"})[2]).group(1)
    st, hdr, _ = req(M, "POST", "/m/start", {"token": tok, "password": "another good one"}, SAME)
    alex = {"Cookie": hdr["Set-Cookie"].split(";")[0]}
    msgs = json.loads(req(M, "GET", "/m/messages?after=0", headers=alex)[2])["messages"]
    if [m["text"] for m in msgs] != ["On my way"]:
        fail("alex's messages: %r" % msgs)
    if json.loads(req(M, "POST", "/m/send", {"to": "*", "kind": "ping"}, dict(alex, **SAME))[2])["pushed"] != 1:
        fail("family ping not queued for sammy's device")
    if len(os.listdir(data / "outbox")) != 1:
        fail("outbox: %r" % os.listdir(data / "outbox"))
    if req(M, "POST", "/m/logout", {}, dict(alex, **SAME))[0] != 200 or req(M, "GET", "/m/me", headers=alex)[0] != 401:
        fail("logout")
    # The admin key never works on the member site, and the admin listener isn't reachable through it.
    if req(M, "GET", "/m/../admin/families.json", headers={"X-FM-Admin": key.read_text()})[0] not in (401, 404):
        fail("admin path through the member site")
    time.sleep(0.3)
    log.flush()
    text = (tmp / "caddy-mem.log").read_text()
    for secret in (cookie["Cookie"].split("=", 1)[1], alex["Cookie"].split("=", 1)[1], "correct horse", "On my way"):
        if secret in text:
            fail("a session, password or message reached Caddy's log")
    if "from=2026" in text:
        fail("a query reached Caddy's log")
    print("members_check: passed")
finally:
    for p in procs:
        p.terminate()
    for p in procs:
        p.wait(timeout=10)
    rec.shutdown()
    log.close()
