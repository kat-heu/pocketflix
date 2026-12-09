#!/usr/bin/env python3
"""PocketFlix - a free, tiny, Netflix-style media server for an old Android phone.

Runs in Termux with nothing but Python (ffmpeg optional, for thumbnails).
No transcoding: videos play directly, so the phone stays cool.

  python pocketflix.py --media ~/storage/shared/Movies ~/storage/shared/TV --password mysecret
"""
import argparse, hashlib, json, os, re, socket, subprocess, shutil, threading, time, urllib.parse
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from http import cookies

VERSION = "1.0"
VIDEO_EXT = {".mp4", ".m4v", ".mkv", ".webm", ".mov", ".avi"}
MIME = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/mp4",
        ".mkv": "video/webm",  # lets Chrome play H.264/AAC mkv files directly
        ".webm": "video/webm", ".avi": "video/x-msvideo"}
IMG_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
EP_RE = re.compile(r"[Ss](\d{1,2})[ ._-]*[Ee](\d{1,3})")
EP_RE2 = re.compile(r"\b(\d{1,2})x(\d{2,3})\b")
SEASON_DIR_RE = re.compile(r"^(season|series|s)[ ._-]*(\d{1,2})$", re.I)
YEAR_RE = re.compile(r"[\(\[\. ](19\d\d|20\d\d)[\)\]\. ]")
JUNK_RE = re.compile(r"\b(2160p|1080p|720p|480p|4k|uhd|x264|x265|h\.?264|h\.?265|hevc|bluray|blu-ray|brrip|bdrip|"
                     r"webrip|web-dl|webdl|web|hdrip|dvdrip|hdtv|aac\d?|ac3|dts|ddp?5\.?1|yify|yts|10bit|hdr|"
                     r"proper|repack|extended|remastered)\b.*$", re.I)
GENERIC_DIRS = {"tv", "tv shows", "shows", "series", "media", "videos", "video", "movies", "films",
                "download", "downloads", "anime", "specials"}


# ---------------------------------------------------------------- parsing
def clean(name):
    name = re.sub(r"[._]+", " ", name)
    name = JUNK_RE.sub("", name)
    name = re.sub(r"[\(\[]\s*[\)\]]", "", name)
    return re.sub(r"\s+", " ", name).strip(" -[(")


def split_year(name):
    s = " " + name + " "
    m = YEAR_RE.search(s)
    if m and m.start() > 0:
        return s[:m.start()], int(m.group(1))
    return name, None


def parse(rel):
    parts = rel.split(os.sep)
    base = os.path.splitext(parts[-1])[0]
    folders = parts[:-1]
    m = EP_RE.search(base) or EP_RE2.search(base)
    season = episode = None
    if m:
        season, episode = int(m.group(1)), int(m.group(2))
    elif folders and SEASON_DIR_RE.match(folders[-1].strip()):
        season = int(SEASON_DIR_RE.match(folders[-1].strip()).group(2))
        n = re.match(r"^\D*?(\d{1,3})", base)
        episode = int(n.group(1)) if n else 0
    if season is not None:
        show = None
        for f in reversed(folders):
            if SEASON_DIR_RE.match(f.strip()) or f.strip().lower() in GENERIC_DIRS:
                continue
            show = f
            break
        if not show:
            show = base[:m.start()] if m else base
        show = clean(split_year(show)[0]) or "Unknown show"
        ep_title = clean(base[m.end():]) if m else clean(re.sub(r"^\D*?\d{1,3}", "", base))
        return dict(kind="episode", show=show, season=season, episode=episode,
                    title=ep_title or f"Episode {episode}")
    name = base
    if folders and YEAR_RE.search(" " + folders[-1] + " "):
        name = folders[-1]  # "Inception (2010)/inception.mkv"
    title, year = split_year(name)
    return dict(kind="movie", title=clean(title) or clean(base), year=year)


def find_sub(full):
    d, fn = os.path.split(full)
    stem = os.path.splitext(fn)[0]
    try:
        names = os.listdir(d)
    except OSError:
        return None
    best = None
    for n in sorted(names):
        low = n.lower()
        if n.startswith(stem) and low.endswith((".vtt", ".srt")):
            if best is None or ".en" in low or ".eng" in low:
                best = os.path.join(d, n)
    return best


def find_image(full, show_level=False):
    d, fn = os.path.split(full)
    stem = os.path.splitext(fn)[0]
    dirs = [d]
    if show_level and SEASON_DIR_RE.match(os.path.basename(d).strip()):
        dirs.insert(0, os.path.dirname(d))
    cands = []
    if not show_level:
        cands += [os.path.join(d, stem + e) for e in IMG_MIME]
        cands += [os.path.join(d, stem + "-poster" + e) for e in IMG_MIME]
    for dd in dirs:
        for n in ("poster", "folder", "cover"):
            cands += [os.path.join(dd, n + e) for e in IMG_MIME]
    for c in cands:
        if os.path.isfile(c):
            return c
    return None


# ---------------------------------------------------------------- library
class Library:
    def __init__(self, roots, data_dir, ffmpeg=None):
        self.roots = [os.path.abspath(os.path.expanduser(r)) for r in roots]
        self.data_dir = data_dir
        self.thumb_dir = os.path.join(data_dir, "thumbs")
        os.makedirs(self.thumb_dir, exist_ok=True)
        self.items = {}
        self.lock = threading.Lock()
        self.thumb_lock = threading.Lock()
        self.ffmpeg = ffmpeg if ffmpeg and os.access(ffmpeg, os.X_OK) else shutil.which("ffmpeg")
        self.progress_file = os.path.join(data_dir, "progress.json")
        try:
            with open(self.progress_file) as f:
                self.progress = json.load(f)
        except (OSError, ValueError):
            self.progress = {}

    def scan(self):
        items = {}
        for root in self.roots:
            if not os.path.isdir(root):
                print(f"  ! media folder not found: {root}")
                continue
            for dp, dns, fns in os.walk(root, followlinks=True):
                dns[:] = [x for x in dns if not x.startswith(".")]
                for fn in fns:
                    ext = os.path.splitext(fn)[1].lower()
                    if ext not in VIDEO_EXT or fn.startswith("."):
                        continue
                    full = os.path.join(dp, fn)
                    try:
                        st = os.stat(full)
                    except OSError:
                        continue
                    info = parse(os.path.relpath(full, root))
                    iid = hashlib.sha1(full.encode()).hexdigest()[:12]
                    info.update(id=iid, path=full, size=st.st_size, added=int(st.st_mtime), ext=ext,
                                sub=find_sub(full), poster=find_image(full),
                                show_poster=find_image(full, True) if info["kind"] == "episode" else None)
                    items[iid] = info
        with self.lock:
            self.items = items
        return len(items)

    def public(self):
        with self.lock:
            out = []
            for it in self.items.values():
                p = {k: v for k, v in it.items() if k not in ("path", "sub", "poster", "show_poster")}
                p["has_sub"] = bool(it["sub"])
                p["browser_ok"] = it["ext"] in (".mp4", ".m4v", ".webm", ".mkv", ".mov")
                out.append(p)
        return {"items": out, "progress": self.progress, "version": VERSION}

    def get(self, iid):
        with self.lock:
            return self.items.get(iid)

    def save_progress(self, iid, pos, dur):
        with self.lock:
            if iid not in self.items:
                return
            prev = self.progress.get(iid, {})
            done = dur > 0 and pos / dur > 0.92
            self.progress[iid] = {"pos": 0 if done else round(pos, 1), "dur": round(dur, 1),
                                  "watched": done or (prev.get("watched", False) and pos < 5),
                                  "t": int(time.time())}
            tmp = self.progress_file + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.progress, f)
            os.replace(tmp, self.progress_file)

    def thumb(self, it, show=False):
        if show and it.get("show_poster"):
            return it["show_poster"]
        if it.get("poster"):
            return it["poster"]
        if not self.ffmpeg:
            return None
        out = os.path.join(self.thumb_dir, it["id"] + ".jpg")
        if os.path.isfile(out):
            return out
        if os.path.isfile(out + ".fail"):
            return None
        with self.thumb_lock:  # one ffmpeg at a time keeps the phone cool
            if os.path.isfile(out):
                return out
            for ss in ("120", "15", "1"):
                try:
                    subprocess.run([self.ffmpeg, "-y", "-loglevel", "error", "-ss", ss, "-i", it["path"],
                                    "-frames:v", "1", "-vf", "scale=480:-2", "-q:v", "5", out],
                                   timeout=40, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except (subprocess.SubprocessError, OSError):
                    pass
                if os.path.isfile(out) and os.path.getsize(out) > 0:
                    return out
            open(out + ".fail", "w").close()
        return None


def srt_to_vtt(text):
    text = text.replace("\r\n", "\n").lstrip("\ufeff")
    if text.startswith("WEBVTT"):
        return text
    text = re.sub(r"(\d\d:\d\d:\d\d),(\d\d\d)", r"\1.\2", text)
    return "WEBVTT\n\n" + text


# ---------------------------------------------------------------- web
class Handler(BaseHTTPRequestHandler):
    server_version = "PocketFlix/" + VERSION
    lib = None
    token = None

    def log_message(self, fmt, *args):
        pass

    def authed(self, q):
        if not self.token:
            return True
        if q.get("k", [""])[0] == self.token:
            return True
        c = cookies.SimpleCookie(self.headers.get("Cookie", ""))
        return "pfx" in c and c["pfx"].value == self.token

    def send(self, code, body, ctype="text/html; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_json(self, obj):
        self.send(200, json.dumps(obj), "application/json", {"Cache-Control": "no-store"})

    def send_file(self, path, ctype, cache=False):
        try:
            size = os.path.getsize(path)
            f = open(path, "rb")
        except OSError:
            return self.send(404, "not found", "text/plain")
        with f:
            start, end, status = 0, size - 1, 200
            rng = self.headers.get("Range")
            m = re.match(r"bytes=(\d*)-(\d*)", rng or "")
            if m and (m.group(1) or m.group(2)):
                status = 206
                if m.group(1):
                    start = int(m.group(1))
                    if m.group(2):
                        end = min(int(m.group(2)), size - 1)
                else:
                    start = max(0, size - int(m.group(2)))
                if start >= size or start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
            length = end - start + 1
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "max-age=86400" if cache else "no-cache")
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            if self.command == "HEAD":
                return
            try:
                sent = 0
                try:
                    while sent < length:
                        n = os.sendfile(self.connection.fileno(), f.fileno(), start + sent, min(4 << 20, length - sent))
                        if n == 0:
                            break
                        sent += n
                except (AttributeError, OSError) as e:
                    if isinstance(e, (BrokenPipeError, ConnectionResetError)):
                        return
                    f.seek(start + sent)
                    while sent < length:
                        chunk = f.read(min(1 << 20, length - sent))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        sent += len(chunk)
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                pass

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        p = u.path
        if p == "/login":
            return self.send(200, LOGIN_HTML)
        if p == "/manifest.json":
            return self.send(200, MANIFEST, "application/manifest+json")
        if p == "/icon.svg":
            return self.send(200, ICON, "image/svg+xml", {"Cache-Control": "max-age=604800"})
        if not self.authed(q):
            if p.startswith(("/api", "/stream", "/img", "/sub")):
                return self.send(401, "login required", "text/plain")
            return self.send(302, "", extra={"Location": "/login"})
        if p == "/":
            return self.send(200, APP_HTML)
        if p == "/api/library":
            return self.send_json(self.lib.public())
        parts = p.strip("/").split("/")
        if len(parts) == 2 and parts[0] in ("stream", "img", "sub"):
            it = self.lib.get(parts[1].split(".")[0])
            if not it:
                return self.send(404, "not found", "text/plain")
            if parts[0] == "stream":
                return self.send_file(it["path"], MIME.get(it["ext"], "application/octet-stream"))
            if parts[0] == "img":
                img = self.lib.thumb(it, show=q.get("show", ["0"])[0] == "1")
                if not img:
                    return self.send(404, "", "text/plain")
                return self.send_file(img, IMG_MIME.get(os.path.splitext(img)[1].lower(), "image/jpeg"), cache=True)
            if parts[0] == "sub" and it["sub"]:
                with open(it["sub"], "rb") as f:
                    raw = f.read()
                for enc in ("utf-8", "cp1256", "latin-1"):
                    try:
                        text = raw.decode(enc)
                        break
                    except UnicodeDecodeError:
                        continue
                return self.send(200, srt_to_vtt(text), "text/vtt; charset=utf-8")
        return self.send(404, "not found", "text/plain")

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(min(n, 65536)).decode("utf-8", "replace")
        if u.path == "/login":
            pw = urllib.parse.parse_qs(body).get("password", [""])[0]
            if self.token and hashlib.sha256(("pocketflix:" + pw).encode()).hexdigest() == self.token:
                return self.send(302, "", extra={"Location": "/", "Set-Cookie":
                                 f"pfx={self.token}; Path=/; Max-Age=31536000; SameSite=Lax"})
            return self.send(302, "", extra={"Location": "/login?bad=1"})
        if not self.authed(urllib.parse.parse_qs(u.query)):
            return self.send(401, "login required", "text/plain")
        if u.path == "/api/progress":
            try:
                d = json.loads(body)
                self.lib.save_progress(str(d["id"]), float(d["pos"]), float(d["dur"]))
            except (ValueError, KeyError, TypeError):
                return self.send(400, "bad request", "text/plain")
            return self.send_json({"ok": True})
        if u.path == "/api/rescan":
            return self.send_json({"count": self.lib.scan()})
        return self.send(404, "not found", "text/plain")


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def main():
    ap = argparse.ArgumentParser(description="PocketFlix media server")
    ap.add_argument("--media", nargs="+", required=True, help="folders with your movies / shows")
    ap.add_argument("--port", type=int, default=8097)
    ap.add_argument("--password", default=os.environ.get("POCKETFLIX_PASSWORD"), help="optional login password")
    ap.add_argument("--data", default=os.path.expanduser("~/.pocketflix"), help="where progress and thumbnails live")
    ap.add_argument("--rescan-minutes", type=int, default=15)
    ap.add_argument("--ffmpeg", help="path to ffmpeg for thumbnails (default: ffmpeg on PATH)")
    a = ap.parse_args()

    os.makedirs(a.data, exist_ok=True)
    lib = Library(a.media, a.data, a.ffmpeg)
    print(f"PocketFlix {VERSION} - scanning...")
    print(f"  found {lib.scan()} videos" + ("" if lib.ffmpeg else "  (install ffmpeg for automatic thumbnails)"))
    Handler.lib = lib
    if a.password:
        Handler.token = hashlib.sha256(("pocketflix:" + a.password).encode()).hexdigest()

    def rescanner():
        while True:
            time.sleep(max(1, a.rescan_minutes) * 60)
            try:
                lib.scan()
            except Exception as e:  # keep the server alive no matter what
                print("rescan failed:", e)
    threading.Thread(target=rescanner, daemon=True).start()

    srv = ThreadingHTTPServer(("0.0.0.0", a.port), Handler)
    srv.daemon_threads = True
    print(f"  open  http://{lan_ip()}:{a.port}  on any device on your Wi-Fi")
    print(f"  (or   http://localhost:{a.port}  on the phone itself)   Ctrl+C to stop")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


# ---------------------------------------------------------------- front end
ICON = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="14" fill="#0b0b10"/><path d="M24 18v28l22-14z" fill="#e50914"/></svg>"""

MANIFEST = json.dumps({"name": "PocketFlix", "short_name": "PocketFlix", "start_url": "/", "display": "standalone",
                       "background_color": "#0b0b10", "theme_color": "#0b0b10",
                       "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}]})

LOGIN_HTML = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>PocketFlix</title><link rel="icon" href="/icon.svg"><style>
body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0b0b10;color:#fff;font-family:system-ui,sans-serif}
form{background:#16161e;padding:32px;border-radius:16px;width:min(320px,85vw)}h1{margin:0 0 20px;color:#e50914;letter-spacing:-.5px}
input,button{width:100%;box-sizing:border-box;padding:14px;border-radius:10px;border:0;font-size:16px;margin-top:10px}
input{background:#23232d;color:#fff}button{background:#e50914;color:#fff;font-weight:600;cursor:pointer}
p{color:#ff6b6b;font-size:14px;margin:8px 0 0;display:none}</style></head><body>
<form method="post" action="/login"><h1>PocketFlix</h1><input type="password" name="password" placeholder="Password" autofocus>
<button>Sign in</button><p id="e">Wrong password</p></form>
<script>if(location.search.includes('bad'))document.getElementById('e').style.display='block'</script></body></html>"""

APP_HTML = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#0b0b10"><link rel="manifest" href="/manifest.json"><link rel="icon" href="/icon.svg">
<title>PocketFlix</title>
<style>
:root{--bg:#0b0b10;--card:#16161e;--muted:#9a9aa8;--red:#e50914}
*{box-sizing:border-box}html,body{margin:0;background:var(--bg);color:#fff;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
a{color:inherit;text-decoration:none}button{font:inherit;cursor:pointer}
header{position:sticky;top:0;z-index:20;display:flex;align-items:center;gap:12px;padding:12px 4vw;
 background:linear-gradient(#0b0b10 60%,#0b0b1000)}
.logo{font-weight:800;font-size:22px;color:var(--red);letter-spacing:-.5px}
nav{display:flex;gap:14px;font-size:14px;color:var(--muted)}nav a.on{color:#fff;font-weight:600}
.search{margin-left:auto;background:#1c1c25;border:0;color:#fff;border-radius:20px;padding:8px 14px;flex:0 1 220px;min-width:0;width:100%;font-size:14px}
@media(max-width:480px){header{gap:10px}.logo{font-size:19px}nav{gap:10px;font-size:13px}.search{padding:7px 10px}}
body{overflow-x:hidden}
.hero{position:relative;height:min(56vw,460px);min-height:260px;margin-bottom:10px;overflow:hidden}
.hero .bg{position:absolute;inset:0;background-size:cover;background-position:center;filter:saturate(1.1)}
.hero:after{content:"";position:absolute;inset:0;background:linear-gradient(90deg,#0b0b10ee 10%,#0b0b1000 70%),linear-gradient(0deg,var(--bg),#0b0b1000 45%)}
.hero .in{position:absolute;z-index:2;left:4vw;bottom:12%;max-width:560px}
.hero h1{font-size:clamp(26px,5vw,48px);margin:0 0 8px;line-height:1.05}
.hero p{color:#ddd;margin:0 0 16px}
.btn{display:inline-flex;align-items:center;gap:8px;border:0;border-radius:8px;padding:10px 20px;font-weight:700;background:#fff;color:#000}
.btn.ghost{background:#ffffff26;color:#fff}.btn+.btn{margin-left:8px}
.row{margin:6px 0 22px}.row h2{font-size:17px;margin:0 4vw 10px}
.strip{display:flex;gap:10px;overflow-x:auto;padding:0 4vw 6px;scroll-snap-type:x mandatory;scrollbar-width:none}
.strip::-webkit-scrollbar{display:none}
.card{flex:0 0 auto;width:clamp(120px,22vw,190px);scroll-snap-align:start}
.card.wide{width:clamp(200px,40vw,300px)}
.pic{position:relative;aspect-ratio:2/3;border-radius:8px;overflow:hidden;background:linear-gradient(135deg,#2a1a3a,#151520)}
.wide .pic{aspect-ratio:16/9}
.pic img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.pic .ph{position:absolute;inset:0;display:flex;align-items:flex-end;padding:10px;font-weight:700;font-size:15px;line-height:1.15}
.pic .bar{position:absolute;left:0;bottom:0;height:4px;background:var(--red)}
.pic .tick{position:absolute;top:6px;right:6px;background:#000a;border-radius:10px;padding:1px 7px;font-size:12px}
.card .t{font-size:13px;margin-top:6px;color:#ddd;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.card .s{font-size:12px;color:var(--muted)}
.card:hover .pic{outline:2px solid #fff}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(130px,1fr));gap:14px;padding:0 4vw 40px}
.grid .card{width:auto}
.page{padding:0 4vw 40px}.top{display:flex;gap:20px;align-items:flex-end;margin:10px 0 18px}
.top .pic{width:min(150px,32vw);flex:0 0 auto}.top h1{margin:0 0 6px;font-size:clamp(24px,5vw,40px)}
.tabs{display:flex;gap:8px;flex-wrap:wrap;margin-bottom:14px}
.tabs button{background:#1c1c25;color:#fff;border:0;border-radius:18px;padding:7px 14px}.tabs button.on{background:#fff;color:#000}
.ep{display:flex;gap:12px;align-items:center;padding:10px;border-radius:10px}.ep:hover{background:#16161e}
.ep .pic{width:min(180px,36vw);aspect-ratio:16/9;flex:0 0 auto}.ep b{display:block;margin-bottom:3px}
.ep span{color:var(--muted);font-size:13px}
.empty{padding:60px 4vw;color:var(--muted);text-align:center;line-height:1.6}
#player{position:fixed;inset:0;background:#000;z-index:50;display:none}
#player video{width:100%;height:100%;background:#000}
#player .bar{position:absolute;top:0;left:0;right:0;display:flex;gap:10px;align-items:center;padding:12px;
 background:linear-gradient(#000c,#0000);transition:opacity .3s}
#player .bar.hide{opacity:0;pointer-events:none}
#player .x{background:#ffffff26;border:0;color:#fff;border-radius:50%;width:40px;height:40px;font-size:20px}
#player .ttl{font-weight:600;flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#player .msg{position:absolute;inset:0;display:none;place-items:center;text-align:center;padding:20px}
#player .msg div{background:#16161ef0;padding:24px;border-radius:14px;max-width:420px}
#next{position:absolute;right:20px;bottom:90px;display:none}
.foot{color:#55556a;font-size:12px;text-align:center;padding:10px 0 30px}
.foot button{background:none;border:0;color:#77778a;text-decoration:underline}
</style></head><body>
<header><a class="logo" href="#/">PocketFlix</a>
<nav><a href="#/" data-n="home">Home</a><a href="#/movies" data-n="movies">Movies</a><a href="#/shows" data-n="shows">Shows</a></nav>
<input class="search" id="q" type="search" placeholder="Search"></header>
<main id="app"><div class="empty">Loading…</div></main>
<div class="foot"><span id="count"></span> · <button onclick="rescan()">Rescan library</button></div>
<div id="player"><video id="v" controls playsinline preload="metadata"></video>
<div class="bar" id="pbar"><button class="x" onclick="closePlayer()">✕</button><div class="ttl" id="ptitle"></div>
<a class="btn ghost" id="vlc" style="padding:8px 12px;font-size:13px">Open in VLC</a></div>
<button class="btn" id="next" onclick="playNext()">Next episode ▸</button>
<div class="msg" id="pmsg"><div><h3 style="margin-top:0">Can't play this here</h3>
<p style="color:#bbb">Your browser doesn't support this file's video or audio format. Open it in VLC instead, or convert it to MP4 (H.264 + AAC).</p>
<a class="btn" id="vlc2">Open in VLC</a></div></div></div>
<script>
let L={items:[],progress:{}},byId={},shows={},cur=null,saveT=0,hideT=0;
const $=s=>document.querySelector(s),app=$('#app'),V=$('#v');
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const pad=n=>String(n).padStart(2,'0');
const epCode=e=>`S${pad(e.season)}E${pad(e.episode)}`;
async function load(){
  const r=await fetch('/api/library');if(r.status==401){location='/login';return}
  L=await r.json();byId={};shows={};
  for(const it of L.items){byId[it.id]=it;if(it.kind=='episode')(shows[it.show]??=[]).push(it)}
  for(const s in shows)shows[s].sort((a,b)=>a.season-b.season||a.episode-b.episode||a.title.localeCompare(b.title));
  $('#count').textContent=`${L.items.filter(i=>i.kind=='movie').length} movies · ${Object.keys(shows).length} shows`;
  route();
}
const prog=id=>L.progress[id]||{};
function nextUp(show){const eps=shows[show];if(!eps)return null;
  let last=-1;eps.forEach((e,i)=>{if(prog(e.id).watched||prog(e.id).pos>0)last=i});
  const p=last>=0?prog(eps[last].id):null;
  if(last>=0&&p.pos>0&&!p.watched)return eps[last];return eps[last+1]||null}
function card(it,opt={}){
  const p=prog(it.id),isShow=opt.show,wide=opt.wide;
  const href=isShow?`#/show/${encodeURIComponent(it.show)}`:`#/play/${it.id}`;
  const title=isShow?it.show:(it.kind=='episode'&&!wide?it.show:it.title);
  const sub=opt.sub??(isShow?`${new Set(shows[it.show].map(e=>e.season)).size} season(s)`:it.kind=='episode'?`${epCode(it)} · ${it.show}`:(it.year||''));
  const bar=!isShow&&p.pos&&p.dur?`<div class="bar" style="width:${Math.min(100,p.pos/p.dur*100)}%"></div>`:'';
  const tick=!isShow&&p.watched?'<div class="tick">✓</div>':'';
  return `<a class="card${wide?' wide':''}" href="${href}"><div class="pic"><div class="ph">${esc(title)}</div>
  <img loading="lazy" src="/img/${it.id}${isShow?'?show=1':''}" onerror="this.remove()" alt="">${bar}${tick}</div>
  <div class="t">${esc(wide&&it.kind=='episode'?it.show:title)}</div><div class="s">${esc(sub)}</div></a>`}
const row=(t,html)=>html?`<section class="row"><h2>${t}</h2><div class="strip">${html}</div></section>`:'';
function home(){
  if(!L.items.length){app.innerHTML=`<div class="empty"><h2>No videos found yet</h2>Put movies in the folders you started PocketFlix with,<br>then tap “Rescan library” below.</div>`;return}
  const movies=L.items.filter(i=>i.kind=='movie');
  const cont=L.items.filter(i=>prog(i.id).pos>20&&!prog(i.id).watched).sort((a,b)=>prog(b.id).t-prog(a.id).t);
  const seen=new Set(),contU=[];for(const c of cont){const k=c.kind=='episode'?c.show:c.id;if(!seen.has(k)){seen.add(k);contU.push(c)}}
  const upnext=Object.keys(shows).map(s=>nextUp(s)).filter(e=>e&&!prog(e.id).pos&&shows[e.show].some(x=>prog(x.id).watched));
  const recent=[...L.items].sort((a,b)=>b.added-a.added);const rs=new Set(),recentU=[];
  for(const r of recent){const k=r.kind=='episode'?'s:'+r.show:r.id;if(!rs.has(k)){rs.add(k);recentU.push(r)}if(recentU.length>=20)break}
  const heroIt=contU[0]||recentU[Math.floor(Math.random()*Math.min(5,recentU.length))];
  const hShow=heroIt.kind=='episode';const hPlay=hShow?(nextUp(heroIt.show)||heroIt):heroIt;
  app.innerHTML=`<div class="hero"><div class="bg" style="background-image:url('/img/${heroIt.id}${hShow?'?show=1':''}')"></div>
   <div class="in"><h1>${esc(hShow?heroIt.show:heroIt.title)}</h1><p>${hShow?esc(epCode(hPlay)+' · '+hPlay.title):esc(heroIt.year||'')}</p>
   <a class="btn" href="#/play/${hPlay.id}">▶ ${prog(hPlay.id).pos?'Resume':'Play'}</a>${hShow?`<a class="btn ghost" href="#/show/${encodeURIComponent(heroIt.show)}">Episodes</a>`:''}</div></div>`+
   row('Continue watching',contU.map(i=>card(i,{wide:true})).join(''))+
   row('Up next',upnext.map(i=>card(i,{wide:true})).join(''))+
   row('Recently added',recentU.map(i=>i.kind=='episode'?card(i,{show:true}):card(i)).join(''))+
   row('Movies',movies.sort((a,b)=>a.title.localeCompare(b.title)).slice(0,40).map(i=>card(i)).join(''))+
   row('TV shows',Object.keys(shows).sort().map(s=>card(shows[s][0],{show:true})).join(''));
}
function grid(list,title){app.innerHTML=`<div class="page"><h2>${title}</h2></div>`+(list.length?`<div class="grid">${list.join('')}</div>`:'<div class="empty">Nothing here yet.</div>')}
function showPage(name,season){
  const eps=shows[name];if(!eps){app.innerHTML='<div class="empty">Show not found.</div>';return}
  const seasons=[...new Set(eps.map(e=>e.season))];season=season??(nextUp(name)||eps[0]).season;
  const nu=nextUp(name)||eps[0];
  app.innerHTML=`<div class="page"><div class="top"><div class="pic"><div class="ph">${esc(name)}</div><img src="/img/${eps[0].id}?show=1" onerror="this.remove()"></div>
  <div><h1>${esc(name)}</h1><p style="color:var(--muted);margin:0 0 12px">${seasons.length} season(s) · ${eps.length} episodes</p>
  <a class="btn" href="#/play/${nu.id}">▶ ${prog(nu.id).pos?'Resume':'Play'} ${epCode(nu)}</a></div></div>
  <div class="tabs">${seasons.map(s=>`<button class="${s==season?'on':''}" onclick="showPage(${esc(JSON.stringify(name))},${s})">Season ${s}</button>`).join('')}</div>
  ${eps.filter(e=>e.season==season).map(e=>{const p=prog(e.id);return `<a class="ep" href="#/play/${e.id}"><div class="pic"><img loading="lazy" src="/img/${e.id}" onerror="this.remove()">
   ${p.pos&&p.dur?`<div class="bar" style="width:${p.pos/p.dur*100}%"></div>`:''}${p.watched?'<div class="tick">✓</div>':''}</div>
   <div><b>${e.episode}. ${esc(e.title)}</b><span>${e.size>=1073741824?(e.size/1073741824).toFixed(1)+' GB':Math.round(e.size/1048576)+' MB'}</span></div></a>`}).join('')}</div>`;
}
function vlcUrl(it){const u=new URL(`/stream/${it.id}${it.ext}`,location.href);
  const k=document.cookie.match(/pfx=([^;]+)/);if(k)u.searchParams.set('k',k[1]);
  return /Android/i.test(navigator.userAgent)?`intent:${u.href.replace(/^https?:/,'')}#Intent;scheme=${location.protocol.slice(0,-1)};package=org.videolan.vlc;type=video/*;end`:`vlc://${u.href}`}
function play(id){
  const it=byId[id];if(!it){location.hash='#/';return}
  cur=it;$('#player').style.display='block';$('#pmsg').style.display='none';
  $('#ptitle').textContent=it.kind=='episode'?`${it.show} · ${epCode(it)} · ${it.title}`:it.title;
  $('#vlc').href=$('#vlc2').href=vlcUrl(it);
  V.innerHTML='';V.src=`/stream/${it.id}`;
  if(it.has_sub){const t=document.createElement('track');t.kind='subtitles';t.src=`/sub/${it.id}`;t.srclang='en';t.label='Subtitles';t.default=true;V.appendChild(t)}
  const p=prog(id);V.onloadedmetadata=()=>{if(p.pos&&!p.watched&&p.pos<V.duration-10)V.currentTime=p.pos};
  V.play().catch(()=>{});showBar();$('#next').style.display='none';
  if(document.documentElement.requestFullscreen&&matchMedia('(pointer:coarse)').matches)document.documentElement.requestFullscreen().catch(()=>{});
}
function nextOf(it){if(!it||it.kind!='episode')return null;const e=shows[it.show];return e[e.indexOf(it)+1]||null}
function playNext(){const n=nextOf(cur);if(n)location.hash='#/play/'+n.id}
function save(){if(!cur||!V.duration||isNaN(V.duration))return;
  const d={id:cur.id,pos:V.currentTime,dur:V.duration};
  L.progress[cur.id]={...prog(cur.id),pos:d.pos,dur:d.dur,t:Date.now()/1000,watched:d.pos/d.dur>.92||prog(cur.id).watched};
  if(d.pos/d.dur>.92)L.progress[cur.id].pos=0;
  fetch('/api/progress',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(d),keepalive:true}).catch(()=>{})}
V.ontimeupdate=()=>{if(Date.now()-saveT>10000){saveT=Date.now();save()}
  const n=nextOf(cur);$('#next').style.display=n&&V.duration&&V.duration-V.currentTime<40?'block':'none'};
V.onpause=save;V.onended=()=>{save();if(nextOf(cur))playNext()};
V.onerror=()=>{if(cur)$('#pmsg').style.display='grid'};
function showBar(){$('#pbar').classList.remove('hide');clearTimeout(hideT);hideT=setTimeout(()=>{if(!V.paused)$('#pbar').classList.add('hide')},3000)}
$('#player').addEventListener('pointermove',showBar);$('#player').addEventListener('touchstart',showBar);
function closePlayer(){save();V.pause();V.removeAttribute('src');V.load();cur=null;$('#player').style.display='none';
  if(document.fullscreenElement)document.exitFullscreen().catch(()=>{});history.length>1?history.back():location.hash='#/'}
document.addEventListener('keydown',e=>{if(!cur)return;if(e.key=='Escape')closePlayer();
  if(e.key==' '&&e.target==document.body){e.preventDefault();V.paused?V.play():V.pause()}
  if(e.key=='ArrowRight')V.currentTime+=10;if(e.key=='ArrowLeft')V.currentTime-=10});
function route(){
  const h=decodeURIComponent(location.hash.slice(1)||'/'),[_,a,b]=h.split('/');
  if(a!='play'&&cur){save();V.pause();V.removeAttribute('src');V.load();cur=null;$('#player').style.display='none'}
  document.querySelectorAll('nav a').forEach(x=>x.classList.toggle('on',x.dataset.n==(a||'home')));
  if(a=='play')return play(b);
  scrollTo(0,0);
  if(a=='movies')return grid(L.items.filter(i=>i.kind=='movie').sort((x,y)=>x.title.localeCompare(y.title)).map(i=>card(i)),'Movies');
  if(a=='shows')return grid(Object.keys(shows).sort().map(s=>card(shows[s][0],{show:true})),'TV shows');
  if(a=='show')return showPage(h.slice(6));
  if(a=='search'){const q=(b||'').toLowerCase();
    const m=L.items.filter(i=>i.kind=='movie'&&i.title.toLowerCase().includes(q)).map(i=>card(i));
    const s=Object.keys(shows).filter(n=>n.toLowerCase().includes(q)).map(n=>card(shows[n][0],{show:true}));
    const e=L.items.filter(i=>i.kind=='episode'&&i.title.toLowerCase().includes(q)).slice(0,30).map(i=>card(i,{wide:true}));
    return grid([...s,...m,...e],`Results for “${esc(b)}”`)}
  home();
}
let qT;$('#q').oninput=e=>{clearTimeout(qT);qT=setTimeout(()=>{const v=e.target.value.trim();location.hash=v?'#/search/'+encodeURIComponent(v):'#/'},250)};
async function rescan(){$('#count').textContent='Scanning…';await fetch('/api/rescan',{method:'POST'});load()}
addEventListener('hashchange',route);load();
</script></body></html>"""

if __name__ == "__main__":
    main()
