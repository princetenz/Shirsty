#!/usr/bin/env python3
"""Prince Downloader — video/audio from almost any link, at the quality
the video actually offers. Engine: yt-dlp (YouTube, Instagram, Pinterest,
X, Facebook, TikTok, Vimeo, Reddit, SoundCloud, direct MP4/MP3, 1000+ sites).

Local:  python3 server.py        -> http://localhost:8765
Hosted: PORT env is honoured; binds 0.0.0.0 when PORT is set.
"""
import ipaddress, json, os, re, socket, subprocess, threading, time, uuid
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
PY = os.path.expanduser("~/workspace/video-tools/pyenv/bin/python")
YTDLP = [PY, "-m", "yt_dlp"] if os.path.exists(PY) else ["yt-dlp"]
if os.environ.get("NO_CHECK_CERTIFICATES") == "1" or os.path.exists(PY):
    # Local sandbox proxy presents its own certificate; public hosts don't need this.
    YTDLP.append("--no-check-certificates")
OUT = os.environ.get("DOWNLOAD_DIR") or os.path.expanduser("~/workspace/downloads/universal")
os.makedirs(OUT, exist_ok=True)
JOBS = {}
HITS = defaultdict(list)          # ip -> [timestamps], simple abuse guard
MAX_CONCURRENT = 3
MAX_PER_HOUR = 20

QUALITY = lambda h: (f"bv*[height<={h}]+ba/b[height<={h}]/bv*+ba/b"
                     if str(h).isdigit() else "bv*+ba/b")

def valid_url(u):
    if not isinstance(u, str) or not re.match(r"^https?://[^\s]+$", u.strip()):
        return False
    host = (urlparse(u.strip()).hostname or "").lower()
    if host in ("localhost",) or host.endswith(".local"):
        return False
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_global
    except ValueError:
        return bool(host) and "." in host

def clean_error(text, fallback):
    lines = [l for l in (text or "").strip().splitlines() if l.strip()]
    msg = lines[-1][:280] if lines else fallback
    msg = re.sub(r"^ERROR:\s*", "", msg)
    if "Sign in to confirm" in msg or "not a bot" in msg:
        return "This site is asking the server to sign in, so the video can't be fetched from here."
    if "Private video" in msg or "private" in msg.lower():
        return "This video is private, so it can't be downloaded."
    if "Unsupported URL" in msg:
        return "This site or link type is not supported."
    return msg or fallback

def probe(url):
    r = subprocess.run(YTDLP + ["-J", "--no-playlist", "--no-warnings", url],
                       capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError(clean_error(r.stderr, "This link could not be read."))
    d = json.loads(r.stdout)
    formats = d.get("formats") or []
    duration = d.get("duration") or 0

    audio = [f for f in formats if f.get("acodec") not in (None, "none")
             and f.get("vcodec") in (None, "none")]
    best_audio = max(audio, key=lambda f: f.get("abr") or 0, default=None)
    audio_size = None
    if best_audio:
        audio_size = best_audio.get("filesize") or best_audio.get("filesize_approx")
        if not audio_size and duration and best_audio.get("abr"):
            audio_size = int(duration * best_audio["abr"] * 1000 / 8)

    # One row per height the video really offers — never invent 4K for a 1080p video.
    by_height = {}
    for f in formats:
        h = f.get("height")
        if not h or f.get("vcodec") in (None, "none"):
            continue
        if h not in by_height or (f.get("tbr") or 0) > (by_height[h].get("tbr") or 0):
            by_height[h] = f
    qualities = []
    for h in sorted(by_height, reverse=True):
        f = by_height[h]
        size = f.get("filesize") or f.get("filesize_approx")
        if not size and duration and f.get("tbr"):
            size = int(duration * f["tbr"] * 1000 / 8)
        if size and audio_size and f.get("acodec") in (None, "none"):
            size += audio_size
        label = f"{h}p" + (" · 4K" if h >= 2160 else " · 2K" if h >= 1440 else "")
        detail = "MP4" + (f" · {round(f['fps'])} fps" if (f.get("fps") or 0) > 30 else "")
        qualities.append({"height": h, "label": label, "detail": detail, "size": size})

    if not qualities and formats:
        # Direct media file: the site reports no heights, so offer the
        # original file as-is instead of inventing resolutions.
        f = formats[-1]
        qualities = [{"height": "max", "label": "Original",
                      "detail": (f.get("ext") or "file").upper(),
                      "size": f.get("filesize") or f.get("filesize_approx")}]
    return {"title": d.get("title"), "uploader": d.get("uploader") or d.get("channel"),
            "duration": duration or None, "thumbnail": d.get("thumbnail"),
            "site": d.get("extractor_key"), "qualities": qualities,
            "has_audio": bool(best_audio) or any(
                f.get("acodec") not in (None, "none") for f in formats)
                or any((f.get("ext") or "") in
                       ("mp4", "mov", "webm", "mkv", "mp3", "m4a", "wav", "ogg")
                       for f in formats),
            "audio_bitrate": (best_audio or {}).get("abr"),
            "audio_size": audio_size}

def run_job(job_id, url, quality, mode):
    job = JOBS[job_id]
    tmpl = os.path.join(OUT, f"{job_id}-%(title).70s [%(id)s].%(ext)s")
    cmd = YTDLP + ["--no-playlist", "--no-warnings", "--newline",
                   "--progress-template",
                   "PROGRESS %(progress._percent_str)s · %(progress._speed_str)s",
                   "-o", tmpl, "--print", "after_move:FILEPATH %(filepath)s"]
    if mode in ("mp3", "m4a"):
        cmd += ["-f", "ba/b", "-x", "--audio-format", mode, "--audio-quality", "0"]
    else:
        cmd += ["-f", QUALITY(quality), "--merge-output-format", "mp4",
                "--remux-video", "mp4"]
    cmd.append(url)
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True)
        for line in p.stdout:
            line = line.strip()
            if line.startswith("PROGRESS"):
                job["progress"] = line[9:].strip()
            elif line.startswith("FILEPATH "):
                job["file"] = line[9:].strip()
            elif line:
                job["log"] = line[:280]
        p.wait()
        if p.returncode == 0 and job.get("file") and os.path.exists(job["file"]):
            job.update(status="done", size=os.path.getsize(job["file"]),
                       name=re.sub(rf"^{job_id}-", "", os.path.basename(job["file"])))
        else:
            job.update(status="error",
                       error=clean_error(job.get("log"), "Download failed. Try another quality."))
    except Exception as e:
        job.update(status="error", error=str(e)[:280])

def cleanup():
    while True:
        time.sleep(900)
        cutoff = time.time() - 3600
        for name in os.listdir(OUT):
            path = os.path.join(OUT, name)
            try:
                if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                    os.remove(path)
            except OSError:
                pass

class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send_json(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def rate_ok(self):
        now = time.time()
        hits = [t for t in HITS[self.client_address[0]] if now - t < 3600]
        HITS[self.client_address[0]] = hits
        return len(hits) < MAX_PER_HOUR

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            b = open(os.path.join(HERE, "index.html"), "rb").read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif u.path == "/health":
            self.send_json({"ok": True})
        elif u.path == "/api/info":
            url = (q.get("url") or [""])[0].strip()
            if not valid_url(url):
                return self.send_json({"error": "Paste a full https:// link."}, 400)
            try:
                self.send_json(probe(url))
            except Exception as e:
                self.send_json({"error": str(e)[:280]}, 422)
        elif u.path.startswith("/api/job/"):
            job = JOBS.get(u.path.split("/")[-1])
            if not job:
                return self.send_json({"error": "Job not found."}, 404)
            self.send_json({k: job.get(k) for k in
                            ("status", "progress", "size", "name", "error")})
        elif u.path.startswith("/api/file/"):
            job = JOBS.get(u.path.split("/")[-1])
            if not job or job.get("status") != "done" or not os.path.exists(job["file"]):
                return self.send_json({"error": "File is not ready."}, 404)
            size = os.path.getsize(job["file"])
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition",
                             f'attachment; filename="{job["name"]}"')
            self.send_header("Content-Length", str(size))
            self.end_headers()
            with open(job["file"], "rb") as f:
                while chunk := f.read(1 << 20):
                    self.wfile.write(chunk)
        else:
            self.send_json({"error": "Not found."}, 404)

    def do_POST(self):
        if urlparse(self.path).path != "/api/download":
            return self.send_json({"error": "Not found."}, 404)
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        except Exception:
            return self.send_json({"error": "Bad request."}, 400)
        url = (body.get("url") or "").strip()
        if not valid_url(url):
            return self.send_json({"error": "Paste a full https:// link."}, 400)
        if not self.rate_ok():
            return self.send_json({"error": "Too many downloads this hour. Please wait a little."}, 429)
        if sum(1 for j in JOBS.values() if j.get("status") == "running") >= MAX_CONCURRENT:
            return self.send_json({"error": "The server is busy right now. Try again in a minute."}, 503)
        HITS[self.client_address[0]].append(time.time())
        job_id = uuid.uuid4().hex[:12]
        JOBS[job_id] = {"status": "running", "progress": "Starting…"}
        threading.Thread(target=run_job,
                         args=(job_id, url, body.get("quality", "max"),
                               body.get("mode", "video")),
                         daemon=True).start()
        self.send_json({"job": job_id})

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8765"))
    host = "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"
    threading.Thread(target=cleanup, daemon=True).start()
    print(f"Prince Downloader: http://{host}:{port}")
    ThreadingHTTPServer((host, port), H).serve_forever()
