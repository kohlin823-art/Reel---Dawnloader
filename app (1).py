"""
ReelLoad - Instagram Reel downloader website (Flask + yt-dlp)

User pastes a public Instagram reel / video post link -> site gives an MP4 download.
Deploy free on Render.com (see the steps in chat).

Change the site name: set SITE_NAME below (or an environment variable on Render).
"""
import os
import re
import tempfile
import threading
import time
from collections import defaultdict, deque
from urllib.parse import unquote, urljoin, urlparse

import requests
import yt_dlp
from flask import (Flask, Response, jsonify, render_template_string, request,
                   stream_with_context)

app = Flask(__name__)

SITE_NAME = os.environ.get("SITE_NAME", "ReelLoad")
UA = ("Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Mobile Safari/537.36")

# ---------------------------------------------------------------------------
# Optional Instagram cookies. Only needed if you keep getting the
# "Instagram is blocking requests" error. On Render: Environment ->
# Secret Files -> filename "cookies.txt". Use a SPARE Instagram account.
# ---------------------------------------------------------------------------
def _load_cookie_text():
    path = "/etc/secrets/cookies.txt"
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    return os.environ.get("IG_COOKIES", "").strip()


COOKIE_TEXT = _load_cookie_text()

# Accepts /reel/, /reels/, /p/, /tv/ links (with or without ?igsh=... at the end)
IG_URL_RE = re.compile(
    r"https?://(?:www\.|m\.)?instagram\.com/(?:[A-Za-z0-9_.]+/)?"
    r"(reel|reels|p|tv)/([A-Za-z0-9_-]{5,})"
)

# New-style share links from the Instagram app: instagram.com/share/XXXX or
# instagram.com/share/reel/XXXX. They redirect to the real /reel/CODE/ link.
SHARE_RE = re.compile(
    r"https?://(?:www\.|m\.)?instagram\.com/share/(?:(?:reel|p|r)/)?[A-Za-z0-9_-]+/?"
)
CODE_IN_PATH_RE = re.compile(r"(?<!/share)/(reel|reels|p|tv)/([A-Za-z0-9_-]{5,})")
OG_URL_RE = re.compile(
    r'property="og:url"\s+content="[^"]*?(?<!/share)/(reel|reels|p|tv)/([A-Za-z0-9_-]{5,})'
)

# Media files may only be proxied from Instagram's own CDN (prevents abuse)
ALLOWED_MEDIA_HOSTS = (".cdninstagram.com", ".fbcdn.net")

# ---------------------------------------------------------------------------
# Simple protection: max 6 lookups per minute per visitor, and a 10-minute
# cache so the same reel isn't fetched from Instagram again and again.
# (Fewer requests to Instagram = less chance your server gets blocked.)
# ---------------------------------------------------------------------------
RATE_LIMIT, RATE_WINDOW = 6, 60
CACHE_SECONDS = 600
_hits = defaultdict(deque)
_cache = {}
_lock = threading.Lock()


def client_ip():
    fwd = request.headers.get("X-Forwarded-For", "")
    return fwd.split(",")[0].strip() if fwd else (request.remote_addr or "?")


def rate_limited(ip):
    now = time.time()
    with _lock:
        q = _hits[ip]
        while q and now - q[0] > RATE_WINDOW:
            q.popleft()
        if len(q) >= RATE_LIMIT:
            return True
        q.append(now)
        if len(_hits) > 5000:  # keep memory small
            for k in [k for k, v in _hits.items() if not v or now - v[-1] > RATE_WINDOW]:
                del _hits[k]
    return False


def cache_get(key):
    with _lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < CACHE_SECONDS:
            return hit[1]
        _cache.pop(key, None)
    return None


def cache_put(key, value):
    with _lock:
        if len(_cache) > 500:
            _cache.clear()
        _cache[key] = (time.time(), value)


def friendly_error(msg):
    m = msg.lower()
    if any(w in m for w in ("login", "rate-limit", "rate limit", "401", "429", "checkpoint")):
        return ("Instagram is blocking requests right now (login required / rate limit). "
                "Please try again in a few minutes.")
    if "private" in m:
        return "This account is private. Only public posts can be downloaded."
    if "no video" in m:
        return "This post has no video. Photo posts are not supported yet."
    if any(w in m for w in ("not available", "404", "unable to extract", "does not exist")):
        return "Post not found. It may be deleted, or the link is wrong."
    return "Could not fetch this link. Please check it and try again."


def _is_instagram_host(url):
    host = (urlparse(url).hostname or "").lower()
    return host == "instagram.com" or host.endswith(".instagram.com")


def resolve_share_link(share_url):
    """Open an instagram.com/share/... link and find the real reel code.
    Returns (kind, code) or None."""
    url = share_url
    for _ in range(4):  # follow at most 4 redirects, only on instagram.com
        try:
            r = requests.get(url, allow_redirects=False, stream=True, timeout=10,
                             headers={"User-Agent": UA})
        except requests.RequestException:
            return None
        try:
            loc = r.headers.get("Location")
            if not loc:
                if r.status_code == 200:  # no redirect: read the page's og:url
                    html = r.raw.read(300_000, decode_content=True).decode("utf-8", "ignore")
                    m = OG_URL_RE.search(html)
                    if m:
                        return m.group(1), m.group(2)
                return None
        finally:
            r.close()
        loc = urljoin(url, loc)
        # works for /reel/CODE/ and also for login?next=%2Freel%2FCODE%2F
        m = CODE_IN_PATH_RE.search(unquote(loc))
        if m:
            return m.group(1), m.group(2)
        if not _is_instagram_host(loc):
            return None
        url = loc
    return None


def _pick_video_url(entry):
    """Return a direct https MP4 link (video + audio if possible)."""
    if entry.get("url") and (entry.get("protocol") or "https") in ("http", "https"):
        return entry["url"]
    formats = [f for f in (entry.get("formats") or [])
               if f.get("url") and f.get("protocol") in ("http", "https")
               and f.get("vcodec") != "none"]
    with_audio = [f for f in formats if f.get("acodec") != "none"]
    best = (with_audio or formats)
    return best[-1]["url"] if best else None


def extract(url):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "format": "best/bv*",  # single file with video+audio (no ffmpeg needed)
        "socket_timeout": 20,
        "http_headers": {"User-Agent": UA},
    }
    cookie_path = None
    if COOKIE_TEXT:
        fd, cookie_path = tempfile.mkstemp(suffix=".txt")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(COOKIE_TEXT + "\n")
        opts["cookiefile"] = cookie_path
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    finally:
        if cookie_path:
            try:
                os.remove(cookie_path)
            except OSError:
                pass

    entries = [e for e in (info.get("entries") or [info]) if e]
    items = []
    for e in entries:
        video = _pick_video_url(e)
        if video:
            items.append({"video": video, "thumb": e.get("thumbnail"),
                          "duration": e.get("duration")})
    title = (info.get("title") or info.get("description") or "Instagram video").strip()
    uploader = info.get("uploader") or info.get("channel") or ""
    return {"title": title[:120], "uploader": uploader, "items": items}


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.get("/")
def home():
    return render_template_string(PAGE, site_name=SITE_NAME)


@app.post("/api/info")
def api_info():
    if rate_limited(client_ip()):
        return jsonify(error="Too many requests. Wait a minute and try again."), 429

    data = request.get_json(silent=True) or {}
    text = str(data.get("url", ""))[:500]

    share = SHARE_RE.search(text)
    if share:
        found = resolve_share_link(share.group(0))
        if not found:
            return jsonify(error="Could not open this share link. Make sure the reel is public, "
                                 "or copy the link again and retry."), 400
        kind, code = found
    else:
        m = IG_URL_RE.search(text)
        if not m:
            return jsonify(error="Please paste a valid Instagram reel or post link."), 400
        kind, code = m.group(1), m.group(2)

    kind = "reel" if kind == "reels" else kind
    url = f"https://www.instagram.com/{kind}/{code}/"

    cached = cache_get(code)
    if cached:
        return jsonify(cached)

    try:
        result = extract(url)
    except yt_dlp.utils.DownloadError as e:
        app.logger.warning("yt-dlp error for %s: %s", url, e)
        return jsonify(error=friendly_error(str(e))), 502
    except Exception:  # noqa: BLE001
        app.logger.exception("Unexpected error for %s", url)
        return jsonify(error="Something went wrong. Please try again."), 500

    if not result["items"]:
        return jsonify(error="No video found in this post. Photo posts are not supported yet."), 404

    cache_put(code, result)
    return jsonify(result)


def _media_url_ok(u):
    try:
        p = urlparse(u)
    except ValueError:
        return False
    host = (p.hostname or "").lower()
    return p.scheme == "https" and host.endswith(ALLOWED_MEDIA_HOSTS)


@app.get("/api/file")
def api_file():
    """Streams the video/thumbnail from Instagram's CDN to the visitor.
    dl=1 -> forces a download with a proper file name."""
    u = request.args.get("u", "")
    if not _media_url_ok(u):
        return "Invalid file link.", 400

    try:
        r = requests.get(u, stream=True, timeout=20, allow_redirects=False,
                         headers={"User-Agent": UA})
        if r.is_redirect:  # follow one redirect, only if it stays on Instagram's CDN
            nxt = urljoin(u, r.headers.get("Location", ""))
            r.close()
            if not _media_url_ok(nxt):
                return "Invalid file link.", 400
            r = requests.get(nxt, stream=True, timeout=20, allow_redirects=False,
                             headers={"User-Agent": UA})
    except requests.RequestException:
        return "Could not fetch the file. Try again.", 502

    ctype = r.headers.get("Content-Type", "")
    if r.status_code != 200 or not ctype.startswith(("video/", "image/")):
        r.close()
        return "This link has expired. Paste the reel link again.", 502

    headers = {"Content-Type": ctype, "Cache-Control": "no-store"}
    if r.headers.get("Content-Length"):
        headers["Content-Length"] = r.headers["Content-Length"]
    if request.args.get("dl") == "1":
        ext = "mp4" if ctype.startswith("video/") else "jpg"
        name = f"{SITE_NAME.lower()}_{int(time.time())}.{ext}"
        headers["Content-Disposition"] = f'attachment; filename="{name}"'

    def generate():
        try:
            for chunk in r.iter_content(64 * 1024):
                if chunk:
                    yield chunk
        finally:
            r.close()

    return Response(stream_with_context(generate()), headers=headers)


# ---------------------------------------------------------------------------
# The web page (HTML + CSS + JS in one place)
# ---------------------------------------------------------------------------
PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ site_name }} - Instagram Reel Downloader</title>
<meta name="description" content="Download public Instagram Reels as MP4. Paste the link, tap Download. Free, no login.">
<style>
  :root{
    --bg:#f6f4ff; --card:#ffffff; --text:#1d1b2c; --muted:#6b6880;
    --accent:#6c4cf5; --accent2:#ff6a5c; --border:#e4e0f5; --err:#c62828; --errbg:#fdecec;
  }
  *{box-sizing:border-box}
  body{margin:0;font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
       background:var(--bg);color:var(--text);line-height:1.5}
  .wrap{max-width:560px;margin:0 auto;padding:20px 16px 40px}
  header{display:flex;align-items:center;gap:10px;margin-bottom:28px}
  .logo{width:36px;height:36px;border-radius:10px;
        background:linear-gradient(135deg,var(--accent),var(--accent2));
        display:grid;place-items:center;color:#fff;font-weight:800}
  .brand{font-weight:800;font-size:1.15rem}
  h1{font-size:1.7rem;line-height:1.2;margin:0 0 8px}
  .sub{color:var(--muted);margin:0 0 20px}
  .box{background:var(--card);border:1px solid var(--border);border-radius:18px;padding:16px;
       box-shadow:0 8px 30px rgba(60,40,160,.07)}
  .field{display:flex;gap:8px;border:1.5px solid var(--border);border-radius:12px;padding:6px 6px 6px 12px;
         align-items:center;background:#fbfaff}
  .field:focus-within{border-color:var(--accent)}
  input{flex:1;border:0;outline:0;font-size:1rem;background:transparent;min-width:0;padding:8px 0;color:var(--text)}
  button,.btn{font:inherit;border:0;cursor:pointer;border-radius:10px;text-decoration:none;display:inline-flex;
              align-items:center;justify-content:center;gap:6px}
  .paste{background:#eeeaff;color:var(--accent);padding:8px 12px;font-weight:600;font-size:.9rem}
  .go{width:100%;margin-top:12px;padding:14px;font-size:1.05rem;font-weight:700;color:#fff;
      background:linear-gradient(135deg,var(--accent),var(--accent2))}
  .go:disabled{opacity:.6;cursor:wait}
  .status{display:none;align-items:center;gap:10px;color:var(--muted);margin-top:14px}
  .spin{width:18px;height:18px;border:3px solid #ddd6ff;border-top-color:var(--accent);border-radius:50%;
        animation:s 0.8s linear infinite}
  @keyframes s{to{transform:rotate(360deg)}}
  .error{display:none;margin-top:14px;padding:12px;border-radius:10px;background:var(--errbg);color:var(--err)}
  .results{margin-top:18px;display:grid;gap:14px}
  .item{background:var(--card);border:1px solid var(--border);border-radius:16px;overflow:hidden}
  .item img{width:100%;max-height:420px;object-fit:cover;display:block;background:#eee}
  .meta{padding:12px 14px}
  .title{font-weight:600;margin:0 0 4px;word-break:break-word}
  .by{color:var(--muted);font-size:.9rem;margin:0 0 10px}
  .dl{width:100%;padding:12px;font-weight:700;color:#fff;background:var(--text)}
  .alt{display:block;text-align:center;margin-top:8px;font-size:.85rem;color:var(--muted)}
  .how{margin-top:32px}
  .how h2{font-size:1.1rem}
  .how ol{padding-left:20px;color:var(--muted)}
  footer{margin-top:32px;font-size:.8rem;color:var(--muted);text-align:center}
</style>
</head>
<body>
<div class="wrap">
  <header><div class="logo">&#8595;</div><div class="brand">{{ site_name }}</div></header>

  <h1>Instagram Reel Downloader</h1>
  <p class="sub">Paste a reel link and tap Download. Free, no login, no app.</p>

  <form class="box" id="form" autocomplete="off">
    <div class="field">
      <input id="url" type="url" inputmode="url" placeholder="https://www.instagram.com/reel/..." required>
      <button type="button" class="paste" id="paste">Paste</button>
    </div>
    <button class="go" id="go" type="submit">Download</button>
    <div class="status" id="status"><div class="spin"></div><span id="statusText">Fetching video...</span></div>
    <div class="error" id="error"></div>
  </form>

  <div class="results" id="results"></div>

  <section class="how">
    <h2>How to download a reel</h2>
    <ol>
      <li>Open the reel in Instagram, tap <b>Share</b> and then <b>Copy link</b>.</li>
      <li>Paste the link in the box above.</li>
      <li>Tap <b>Download</b>. The MP4 file saves to your phone.</li>
    </ol>
  </section>

  <footer>
    Only download content you own or have permission to use.<br>
    {{ site_name }} is not affiliated with Instagram or Meta.
  </footer>
</div>

<script>
const $ = id => document.getElementById(id);
const form = $('form'), input = $('url'), go = $('go');
const statusBox = $('status'), statusText = $('statusText'), errorBox = $('error'), results = $('results');
let slowTimer;

$('paste').onclick = async () => {
  try { input.value = (await navigator.clipboard.readText()).trim(); }
  catch (e) { input.focus(); }
};

function proxy(u, dl) { return '/api/file?u=' + encodeURIComponent(u) + (dl ? '&dl=1' : ''); }

function setLoading(on) {
  go.disabled = on;
  statusBox.style.display = on ? 'flex' : 'none';
  clearTimeout(slowTimer);
  if (on) {
    statusText.textContent = 'Fetching video...';
    slowTimer = setTimeout(() => { statusText.textContent = 'Server is waking up, please wait (up to 1 minute)...'; }, 8000);
  }
}

function showError(msg) { errorBox.textContent = msg; errorBox.style.display = 'block'; }

form.onsubmit = async (e) => {
  e.preventDefault();
  const url = input.value.trim();
  if (!url) return;
  errorBox.style.display = 'none';
  results.innerHTML = '';
  setLoading(true);
  try {
    const res = await fetch('/api/info', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({url})
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || 'Something went wrong. Please try again.');
    render(data);
  } catch (err) {
    showError(err.message === 'Failed to fetch' ? 'Network error. Check your internet and try again.' : err.message);
  } finally {
    setLoading(false);
  }
};

function render(data) {
  data.items.forEach((it, i) => {
    const card = document.createElement('div');
    card.className = 'item';
    if (it.thumb) {
      const img = new Image();
      img.src = proxy(it.thumb, false);
      img.alt = 'Reel preview';
      img.loading = 'lazy';
      img.onerror = () => img.remove();
      card.append(img);
    }
    const meta = document.createElement('div');
    meta.className = 'meta';
    const t = document.createElement('p');
    t.className = 'title';
    t.textContent = data.items.length > 1 ? `${data.title} (video ${i + 1})` : data.title;
    meta.append(t);
    if (data.uploader) {
      const by = document.createElement('p');
      by.className = 'by';
      by.textContent = '@' + data.uploader;
      meta.append(by);
    }
    const dl = document.createElement('a');
    dl.className = 'btn dl';
    dl.href = proxy(it.video, true);
    dl.textContent = 'Download MP4';
    const alt = document.createElement('a');
    alt.className = 'alt';
    alt.href = it.video;
    alt.target = '_blank';
    alt.rel = 'noopener noreferrer';
    alt.textContent = 'Not working? Open video in new tab';
    meta.append(dl, alt);
    card.append(meta);
    results.append(card);
  });
  results.scrollIntoView({behavior: 'smooth', block: 'start'});
}
</script>
</body>
</html>
"""

if __name__ == "__main__":
    # For testing on your own phone/computer: python app.py
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=False)
