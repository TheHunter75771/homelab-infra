"""End to end with a real Caddy (run.sh calls it when `caddy` is on PATH; docs/CONTRACTS.md §18.9): the accounts
Caddyfile, the real accounts service and a fake Recorder. A family, an invite, a join, an approval, the one-tap
setup link, then a phone post that lands under the joined user. Usage: accounts_check.py <Caddyfile-acc> <scratch>"""
import base64
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
src, tmp = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
ADMIN = "Basic " + base64.b64encode(b"admin:s3cret").decode()
SESS = ""
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())


def fail(msg):
    print("accounts_check: " + msg, file=sys.stderr)
    sys.exit(1)


def req(port, method, path, form=None, headers=None):
    data = urllib.parse.urlencode(form).encode() if form is not None else None
    h = {"Content-Type": "application/x-www-form-urlencoded"} if data is not None else {}
    h.update(headers or {})
    r = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), data=data, method=method, headers=h)
    try:
        with opener.open(r, timeout=10) as resp:
            return resp.status, dict(resp.headers), resp.read().decode()
    except urllib.error.HTTPError as e:
        body = e.read().decode()
        e.close()
        return e.code, dict(e.headers), body


def admin(method, path, form=None):
    global SESS
    return req(19088, method, path, form, {"Cookie": SESS, "Sec-Fetch-Site": "same-origin"})


hash_ = subprocess.run(["caddy", "hash-password", "--plaintext", "s3cret"], capture_output=True, text=True,
                       check=True).stdout.strip()
conf = src.read_text()
for a, b in (("172.29.17.2:8083", "127.0.0.1:19083"), ("172.29.17.3:8080", "127.0.0.1:19080"),
             ("172.29.17.5:8090", "127.0.0.1:19090"), ("172.29.17.5:8091", "127.0.0.1:19091")):
    conf = conf.replace(a, b)
conf = re.sub(r"^:8086 \{", ":19086 {", conf, flags=re.M)
conf = re.sub(r"^:8087 \{", ":19087 {", conf, flags=re.M)
conf = re.sub(r"^:8088 \{", ":19088 {", conf, flags=re.M)
key = tmp / "admin.key"
key.write_text(os.urandom(32).hex())
if conf.count("{file./run/family-map/admin.key}") != 12:   # the admin site; the map's families.json, places.json, 3 writes;
    # §18.14 sign-in, sign-out and session check on both sites
    fail("the admin key placeholder")
conf = conf.replace("{file./run/family-map/admin.key}", "{file.%s}" % key)
conf = conf.replace("$2a$14$ABCDEFGHIJKLMNOPQRSTUuabcdefghijklmnopqrstuvwxyz01234", hash_)
(tmp / "Caddyfile.acc").write_text(conf)
data = tmp / "accdata"
data.mkdir(exist_ok=True)
env = dict(os.environ, XDG_DATA_HOME=str(tmp / "d2"), XDG_CONFIG_HOME=str(tmp / "c2"))
log = open(tmp / "caddy-acc.log", "w")
procs = [
    subprocess.Popen([sys.executable, str(HERE / "fake_recorder.py"), "19083"]),
    subprocess.Popen([sys.executable, "-I", str(HERE.parent / "files" / "family_accounts.py"), "--data", str(data),
                      "--public-url", "https://box.example.ts.net:8451/pub", "--host", "127.0.0.1",
                      "--public-port", "19090", "--admin-port", "19091", "--admin-key-file", str(key)]),
    subprocess.Popen(["caddy", "run", "--config", str(tmp / "Caddyfile.acc"), "--adapter", "caddyfile"],
                     stdout=log, stderr=log, env=env),
]
try:
    for _ in range(100):
        try:
            if req(19086, "GET", "/healthz")[0] == 200 and req(19090, "GET", "/healthz")[0] == 200:
                break
        except OSError:
            pass
        time.sleep(0.1)
    # §18.14: no session sends the browser to /fm-signin, which asks for the password once and sets the cookie.
    st, hdr, _ = req(19088, "GET", "/admin/")
    if st != 303 or hdr.get("Location") != "/fm-signin":
        fail("admin pages without a session: %s %r" % (st, hdr.get("Location")))
    if req(19088, "GET", "/admin/", headers={"Authorization": ADMIN})[0] != 303:
        fail("the password alone opened an admin page (only /fm-signin takes it)")
    if req(19088, "GET", "/fm-signin")[0] != 401 or req(19087, "GET", "/fm-signin",
                                                        headers={"Authorization": "Basic " + base64.b64encode(
                                                            b"admin:wrong").decode()})[0] != 401:
        fail("sign-in without the right password")
    st, hdr, _ = req(19088, "GET", "/fm-signin", headers={"Authorization": ADMIN})
    ck = hdr.get("Set-Cookie", "")
    if st != 303 or hdr.get("Location") != "/" or not re.match(r"fma=[A-Za-z0-9_-]{43}; Path=/; Max-Age=7776000; "
                                                                  r"HttpOnly; Secure; SameSite=Strict$", ck):
        fail("sign-in: %s %r" % (st, ck))
    SESS = ck.split(";")[0]
    for bad in ("fma=" + "A" * 43, "fma=x", "fm=" + SESS.split("=", 1)[1], SESS + "; fma=" + "B" * 43):
        if req(19088, "GET", "/admin/", headers={"Cookie": bad})[0] != 303:
            fail("a made-up session opened the admin site: %s" % bad[:12])
    # One sign-in covers both sites (cookies ignore the port).
    st, hdr, out = req(19087, "GET", "/families.json", headers={"Cookie": SESS})
    if st != 200:
        fail("the web map with the session: %s %r %s" % (st, hdr.get("Location"), out[:200]))
    # Sign out: this browser only, then everywhere (two sessions, one sign-out ends both).
    st, hdr, _ = req(19088, "GET", "/fm-signin", headers={"Authorization": ADMIN})
    other = hdr["Set-Cookie"].split(";")[0]
    st, hdr, _ = req(19088, "POST", "/fm-signout", {}, {"Cookie": other, "Sec-Fetch-Site": "same-origin"})
    if st != 303 or hdr.get("Location") != "/fm-signedout" or "Max-Age=0" not in hdr.get("Set-Cookie", ""):
        fail("sign out: %s %r" % (st, hdr))
    if req(19088, "GET", "/admin/", headers={"Cookie": other})[0] != 303 or \
            req(19088, "GET", "/admin/", headers={"Cookie": SESS})[0] != 200:
        fail("sign out ended the wrong session")
    if req(19088, "POST", "/fm-signout", {}, {"Cookie": SESS})[0] != 403:
        fail("a sign-out without Sec-Fetch-Site was accepted")
    if req(19088, "GET", "/fm-signedout")[0] != 200:
        fail("signed-out page")
    a = req(19088, "GET", "/fm-signin", headers={"Authorization": ADMIN})[1]["Set-Cookie"].split(";")[0]
    b = req(19087, "GET", "/fm-signin", headers={"Authorization": ADMIN})[1]["Set-Cookie"].split(";")[0]
    req(19088, "POST", "/fm-signout", {"all": "1"}, {"Cookie": a, "Sec-Fetch-Site": "same-origin"})
    if any(req(19088, "GET", "/admin/", headers={"Cookie": c})[0] != 303 for c in (a, b, SESS)):
        fail("sign out everywhere left a session")
    SESS = req(19088, "GET", "/fm-signin", headers={"Authorization": ADMIN})[1]["Set-Cookie"].split(";")[0]
    # The session cookie never reaches the Recorder or the page's own calls.
    st = req(19087, "GET", "/api/0/last", headers={"Cookie": SESS})[0]
    if st != 200:
        fail("api with the session: %s" % st)
    # The map site no longer serves the admin pages (its origin shows member-controlled text).
    st, _, out = req(19087, "GET", "/admin/", headers={"Cookie": SESS})
    if st == 200 and "Family map accounts" in out:
        fail("admin pages on the web map site")
    # Straight to the admin listener (as another container on the network could): no key, no admin.
    if req(19091, "POST", "/admin/family", {"name": "X"}, {"Sec-Fetch-Site": "same-origin"})[0] != 403:
        fail("admin listener answered without the key")
    # A client-sent key header is replaced by Caddy's: a wrong one doesn't matter, and the right one isn't needed.
    st = req(19088, "GET", "/admin/", headers={"Cookie": SESS, "X-FM-Admin": "00" * 32})[0]
    if st != 200:
        fail("admin site with the login: %d" % st)
    if req(19086, "GET", "/admin/")[0] != 404 or req(19086, "GET", "/auth")[0] != 404:
        fail("accounts admin or /auth reachable on the phone site")
    r = admin("POST", "/admin/family", {"name": "Fam"})
    if r[0] != 303:
        fail("create family: %s %s" % (r[0], r[2][:200]))
    for h in ({"Sec-Fetch-Site": "cross-site"}, {}):
        if req(19088, "POST", "/admin/family", {"name": "X"}, dict(h, Cookie=SESS))[0] != 403:
            fail("admin POST accepted with %r" % h)
    fid = re.search(r"name='family' value='([a-f0-9]{12})'", admin("GET", "/admin/")[2]).group(1)
    if admin("POST", "/admin/invite", {"family": fid, "days": "7", "uses": "2"})[0] != 303:
        fail("create invite")
    code = re.search(r"/join/([A-Za-z0-9_-]{22,})</code>", admin("GET", "/admin/")[2]).group(1)
    if req(19086, "GET", "/join/" + code)[0] != 200:
        fail("invite page")
    if req(19086, "DELETE", "/join/" + code)[0] != 404:
        fail("other methods on /join")
    st, hdr, _ = req(19086, "POST", "/join/" + code, {"display": "Sam", "username": "sammy"})
    if st != 303:
        fail("join POST: %d" % st)
    token = hdr["Location"].rsplit("/", 1)[1]
    if "Waiting" not in req(19086, "GET", "/join/s/" + token)[2]:
        fail("status before approval")
    rid = re.search(r"name='id' value='([a-f0-9]{12})'", admin("GET", "/admin/")[2]).group(1)
    if admin("POST", "/admin/approve", {"id": rid})[0] != 303:
        fail("approve")
    if "owntracks://" in req(19086, "GET", "/join/s/" + token)[2]:
        fail("a GET of the status page showed the setup link")
    body = req(19086, "POST", "/join/s/" + token, {})[2]
    cfg = json.loads(base64.b64decode(re.search(r"inline=([A-Za-z0-9+/=]+)", body).group(1)))
    if (cfg["username"], cfg["url"], cfg["mode"]) != ("sammy", "https://box.example.ts.net:8451/pub", 3):
        fail("setup link: %r" % {k: v for k, v in cfg.items() if k != "password"})
    login = "Basic " + base64.b64encode(("sammy:" + cfg["password"]).encode()).decode()
    want = {"path": "/pub", "u": "sammy", "d": "phone", "auth": None}
    st, _, out = req(19086, "POST", "/pub?u=bob&d=x", {"x": "1"},
                     {"Authorization": login, "X-FM-User": "bob", "X-Limit-U": "bob"})
    if st != 200 or json.loads(out) != want:
        fail("identity not pinned to the joined user: %s %s" % (st, out))
    if req(19086, "POST", "/pub", {"x": "1"}, {"X-FM-User": "sammy"})[0] != 401:
        fail("X-FM-User without a login was trusted")
    bad = "Basic " + base64.b64encode(b"sammy:nope").decode()
    if req(19086, "POST", "/pub", {"x": "1"}, {"Authorization": bad})[0] != 401:
        fail("wrong password not 401")
    if "already opened" not in req(19086, "POST", "/join/s/" + token, {})[2]:
        fail("setup link worked twice")
    # §18.10: the web map gets family names and members through its own site, with the admin login only.
    st, hdr, out = req(19087, "GET", "/families.json", headers={"Cookie": SESS})
    fam = json.loads(out)["families"] if st == 200 else None
    if not fam or fam[0]["name"] != "Fam" or fam[0]["members"] != [{"user": "sammy", "name": "Sam"}]:
        fail("families.json on the map site: %s %s" % (st, out[:200]))
    if hdr.get("Content-Security-Policy", "").count("default-src") != 1 or hdr.get("Cache-Control") != "no-store":
        fail("families.json headers: %r" % hdr)
    if req(19087, "GET", "/families.json")[0] != 303:
        fail("families.json without the login")
    if req(19086, "GET", "/families.json")[0] != 404:
        fail("families.json on the phone site")
    if req(19087, "GET", "/admin/families.json", headers={"Cookie": SESS})[0] != 404:
        fail("the admin path reachable on the map site")
    if req(19087, "POST", "/families.json", {"x": "1"}, {"Cookie": SESS})[0] != 404:
        fail("POST families.json")
    # §18.12: the map reads places and may write only places and alert settings, from its own origin.
    same = {"Cookie": SESS, "Sec-Fetch-Site": "same-origin", "Accept": "application/json"}
    st, hdr, out = req(19087, "POST", "/places/save", {"name": "Home", "lat": "40", "lon": "-105", "r": "100"}, same)
    if st != 200 or json.loads(out)["places"][0]["name"] != "Home" or "default-src" not in hdr.get("Content-Security-Policy", ""):
        fail("places/save on the map site: %s %s" % (st, out[:200]))
    pid = json.loads(out)["places"][0]["id"]
    st, _, out = req(19087, "POST", "/places/settings", {"speed": "80"}, same)
    if st != 200 or json.loads(out)["speed"] != 80:
        fail("places/settings: %s %s" % (st, out[:200]))
    st, _, out = req(19087, "GET", "/places.json", headers={"Cookie": SESS})
    if st != 200 or len(json.loads(out)["places"]) != 1 or "names" in json.loads(out):
        fail("places.json: %s %s" % (st, out[:200]))
    if req(19087, "POST", "/places/save", {"name": "X", "lat": "1", "lon": "1", "r": "100"},
           dict(same, **{"Sec-Fetch-Site": "cross-site"}))[0] != 403:
        fail("a cross-site place write was not refused")
    if req(19087, "POST", "/places/delete", {"id": pid}, {"Sec-Fetch-Site": "same-origin"})[0] != 303:
        fail("a place write without the login")
    for path in ("/places/approve", "/places/../admin/approve", "/places/family"):
        if req(19087, "POST", path, {"id": "x"}, same)[0] != 404:
            fail("the map site reached another admin action: " + path)
    if req(19087, "POST", "/places/delete", {"id": pid}, same)[0] != 200:
        fail("places/delete")
    rules = json.loads((data / "rules.json").read_text())
    if rules["places"] != [] or rules["speed"] != 80 or rules["names"] != {"sammy": "Sam"}:
        fail("rules.json: %r" % rules)
    friends = (data / "friends.wanted").read_text()
    if friends != 'sammy-phone ["sammy/phone"]\n':
        fail("friends file: %r" % friends)
    # With the accounts service gone, Caddy answers 502 and writes an error line: it must be redacted too.
    procs[1].terminate()
    procs[1].wait(timeout=10)
    if req(19086, "GET", "/join/" + code + "?u=leaky")[0] != 502:
        fail("expected 502 with the accounts service stopped")
    time.sleep(0.3)
    log.flush()
    text = (tmp / "caddy-acc.log").read_text()
    if "leaky" in text:
        fail("a query reached Caddy's error log")
    if code in text or token in text or cfg["password"] in text:
        fail("an invite code, status token or password reached Caddy's log")
    if "u=bob" in text or "d=x" in text or "/pub?" not in text:
        fail("the query's user/device names reached Caddy's log (or /pub wasn't logged)")
    if key.read_text() in text:
        fail("the admin key reached Caddy's log")
    print("accounts_check: passed")
finally:
    for p in procs:
        p.terminate()
    for p in procs:
        p.wait(timeout=10)
    log.close()
