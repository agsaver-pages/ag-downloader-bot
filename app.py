#!/usr/bin/env python3
"""A.G Downloader Telegram bot - scoped webhook build.

Scope (hard-enforced):
- Downloads ONLY public Facebook / Instagram / X(Twitter) video links.
- YouTube: playback guidance only, never downloads.
- Every other site: rejected.
- Open to everyone (owner chose public). No logins, no cookies, no proxies.
"""
import os, re, json, html, threading, time, subprocess, tempfile, shutil, logging
from urllib.parse import urlparse
import requests
from flask import Flask, request, abort

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("agbot")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
API_BASE = os.environ.get("API_BASE", "https://api.telegram.org").rstrip("/")
PAIRING_CODE = os.environ.get("PAIRING_CODE", "")
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "")
WEBHOOK_BASE = os.environ.get("WEBHOOK_BASE", "").rstrip("/")  # e.g. https://service.onrender.com
OWNER_ID_ENV = os.environ.get("OWNER_ID", "")
API = f"{API_BASE}/bot{BOT_TOKEN}"
STATE_FILE = "/tmp/ag_bot_owner.json"
# Telegram cloud Bot API caps bot sends at ~50MB; a local Bot API server (API_BASE
# env) allows up to 2000MB. MAX_SEND_MB controls the advertised limit.
MAX_SEND_MB = int(os.environ.get("MAX_SEND_MB", "45"))
MAX_SEND_BYTES = MAX_SEND_MB * 1024 * 1024
LADDER = [240, 360, 480, 720, 1080, 1440, 2160]

DL_SITES = ("facebook.com", "fb.watch", "instagram.com", "x.com", "twitter.com")
YT_SITES = ("youtube.com", "youtu.be")

app = Flask(__name__)
_seen_updates = set()
_state_lock = threading.Lock()

# ---------- scope ----------
def host_of(url):
    try:
        h = urlparse(url if "://" in url else "https://" + url).netloc.lower()
        return h[4:] if h.startswith("www.") else h
    except Exception:
        return ""

def classify(url):
    h = host_of(url)
    if not h:
        return "invalid"
    for s in YT_SITES:
        if h == s or h.endswith("." + s) or h == "m.youtube.com" or h == "music.youtube.com":
            return "youtube"
    for s in DL_SITES:
        if h == s or h.endswith("." + s):
            return "download"
    return "unsupported"

# ---------- owner gating ----------
def load_owner():
    try:
        with open(STATE_FILE) as f:
            return json.load(f).get("owner_id")
    except Exception:
        return None

def save_owner(cid):
    try:
        with open(STATE_FILE, "w") as f:
            json.dump({"owner_id": cid}, f)
    except Exception as e:
        log.warning("state save failed: %s", e)

def owner_id():
    return int(OWNER_ID_ENV) if OWNER_ID_ENV else load_owner()

def is_owner(cid):
    o = owner_id()
    return o is not None and int(cid) == int(o)

# ---------- telegram ----------
def tg(method, **kw):
    try:
        r = requests.post(f"{API}/{method}", json=kw, timeout=30)
        if not r.ok:
            log.warning("tg %s failed: %s %s", method, r.status_code, r.text[:300])
        return r.json() if r.ok else None
    except Exception as e:
        log.warning("tg %s error: %s", method, e)
        return None

def send(cid, text, **kw):
    return tg("sendMessage", chat_id=cid, text=text, **kw)

def answer_cb(qid, text=None):
    return tg("answerCallbackQuery", callback_query_id=qid, **({"text": text} if text else {}))

# ---------- yt-dlp (scoped) ----------
def ydl_opts(extra=None):
    o = {
        "quiet": True, "no_warnings": True, "noplaylist": True,
        "ignoreconfig": True,          # never read user/system yt-dlp config
        "cookiejar": None, "cookiesfrombrowser": None,
        "socket_timeout": 30, "retries": 2,
        "restrictfilenames": False,
    }
    o.update(extra or {})
    return o

def probe(url):
    import yt_dlp
    with yt_dlp.YoutubeDL(ydl_opts()) as y:
        return y.extract_info(url, download=False)

def fmt_size(f, dur):
    fs = f.get("filesize") or f.get("filesize_approx")
    if not fs and dur and f.get("tbr"):
        fs = int(f["tbr"] * 1000 / 8 * dur)
    return fs

def human(n):
    if not n:
        return "؟"
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024

def menu_for(info):
    """{height: (size_or_None, is_conversion)}. Standard ladder 240p up to the
    source's real max, transcoding when a rung is not native; source max always
    included. Nothing above the source's max."""
    dur = info.get("duration") or 0
    real = {}
    for f in info.get("formats") or []:
        h = f.get("height")
        if not h or not (f.get("vcodec") and f.get("vcodec") != "none"):
            continue
        sz = fmt_size(f, dur)
        if h not in real or (sz and (not real[h] or sz < real[h])):
            real[h] = sz
    if not real:
        return {}
    top = max(real)
    menu = {}
    for h in LADDER:
        if h <= top:
            menu[h] = (real.get(h), h not in real)
    if top not in menu:
        menu[top] = (real[top], False)
    return dict(sorted(menu.items()))

def safe_name(title, ext):
    t = re.sub(r"[\\/:*?\"<>|\n\r]+", " ", (title or "video")).strip()[:80] or "video"
    return f"{t}.{ext}"

def _probe_height(path):
    try:
        out = subprocess.run(["ffprobe", "-v", "quiet", "-select_streams", "v:0",
                              "-show_entries", "stream=height", "-of", "csv=p=0", path],
                             capture_output=True, text=True, timeout=30)
        return int(out.stdout.strip().splitlines()[0].strip(",").split(",")[0])
    except Exception:
        return None

def download(url, height, outdir):
    """Returns (path, title). Converts down (never up) when the requested height
    is not directly available."""
    import yt_dlp
    if height == "mp3":
        opts = ydl_opts({
            "format": "bestaudio/best",
            "outtmpl": os.path.join(outdir, "%(title).80s.%(ext)s"),
            "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3"}],
        })
        with yt_dlp.YoutubeDL(opts) as y:
            info = y.extract_info(url, download=True)
            path = os.path.splitext(y.prepare_filename(info))[0] + ".mp3"
            return path, info.get("title")
    cap = int(height)
    opts = ydl_opts({
        # exact native rung first; otherwise the smallest source at-or-above the
        # target (cheap to pull, then downscale); never a taller upscale
        "format": f"best[height={cap}]/worst[height>={cap}]/best[height<={cap}]/best",
        "outtmpl": os.path.join(outdir, "%(title).80s.%(ext)s"),
        "merge_output_format": "mp4",
    })
    with yt_dlp.YoutubeDL(opts) as y:
        info = y.extract_info(url, download=True)
        path = y.prepare_filename(info)
        if not path.endswith(".mp4") and os.path.exists(os.path.splitext(path)[0] + ".mp4"):
            path = os.path.splitext(path)[0] + ".mp4"
    got_h = _probe_height(path)
    if got_h and int(height) < got_h:
        scaled = os.path.join(outdir, f"scaled_{height}p.mp4")
        subprocess.run(["ffmpeg", "-y", "-i", path, "-vf", f"scale=-2:{int(height)}",
                        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "27",
                        "-c:a", "copy", scaled],
                       check=True, capture_output=True, timeout=1200)
        path = scaled
    return path, info.get("title")

# ---------- chat flow ----------
PENDING = {}  # chat_id -> {"url":..., "msg_id":...}

def handle_message(msg):
    cid = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()
    if msg.get("chat", {}).get("type") != "private":
        return  # private chats only
    if text.startswith("/start"):
        send(cid, "أهلاً 👋 ابعت لينك فيديو من فيسبوك أو إنستجرام أو X وهجهّزهولك.")
        return
    m = re.search(r"https?://\S+", text)
    if not m:
        send(cid, "ابعت لينك فيديو من فيسبوك أو إنستجرام أو X.")
        return
    url = m.group(0).rstrip(").,،")
    kind = classify(url)
    if kind == "youtube":
        send(cid, "لينك يوتيوب: البوت مابينزلش من يوتيوب. تقدر تتفرج عليه من يوتيوب نفسه، أو احفظه من زر التنزيل في تطبيق يوتيوب لو متاح عندك.")
        return
    if kind != "download":
        send(cid, "اللينك ده مش مدعوم. البوت بينزل من فيسبوك وإنستجرام وX بس.")
        return
    send(cid, "بي فحص اللينك… ⏳")
    try:
        info = probe(url)
    except Exception as e:
        log.info("probe failed: %s", e)
        send(cid, "معرفتش أفحص اللينك ده. اتأكد إنه عام ومش محتاج تسجيل دخول، وجرب تاني.")
        return
    menu = menu_for(info)
    if not menu:
        send(cid, "مفيش جودات فيديو متاحة للتنزيل من اللينك ده.")
        return
    PENDING[cid] = {"url": url, "title": info.get("title"), "sizes": menu}
    big = [h for h, (sz, conv) in menu.items() if sz and sz > MAX_SEND_BYTES]
    kb = [[{"text": f"{h}p" + (f" ({human(sz)})" if sz else "") + (" · تحويل" if conv else ""),
             "callback_data": f"q:{h}"}] for h, (sz, conv) in menu.items()]
    kb.append([{"text": "🎵 صوت بس MP3", "callback_data": "q:mp3"}])
    title = (info.get("title") or "")[:120]
    note = f"\n⚠️ الجودات اللي فوق {MAX_SEND_MB}MB مش بتتبعت على تيليجرام." if big else ""
    send(cid, f"🎬 {title}\nاختار الجودة:{note}", reply_markup={"inline_keyboard": kb})

def handle_callback(q):
    cid = q["message"]["chat"]["id"]
    answer_cb(q["id"])
    data = q.get("data") or ""
    if not data.startswith("q:"):
        return
    choice = data[2:]
    st = PENDING.get(cid)
    if not st:
        send(cid, "ابعت اللينك تاني الأول.")
        return
    label = "MP3" if choice == "mp3" else f"{choice}p"
    if choice != "mp3":
        est = (st.get("sizes") or {}).get(int(choice))
        if est and est > MAX_SEND_BYTES:
            send(cid, f"الجودة دي حجمها حوالي {human(est)}، وأقصى ملف تيليجرام يقبله من البوت {MAX_SEND_MB}MB. اختار جودة أقل أو MP3.")
            return
    conv_note = " لو اخترت تحويل، ممكن ياخد كام دقيقة على حسب طول الفيديو."
    send(cid, f"بيحضّر {label}… ⏳{conv_note if choice != 'mp3' else ''}")
    outdir = tempfile.mkdtemp(prefix="agdl_")
    try:
        path, title = download(st["url"], choice if choice == "mp3" else int(choice), outdir)
        if not os.path.exists(path):
            send(cid, "التنزيل ما كملش. جرب جودة تانية.")
            return
        size = os.path.getsize(path)
        if size > MAX_SEND_BYTES:
            send(cid, f"الملف كبير ({human(size)}) ومش بيتبعت على تيليجرام (الحد {MAX_SEND_MB}MB). جرب جودة أقل.")
            return
        fname = safe_name(title or st.get("title"), "mp3" if choice == "mp3" else "mp4")
        with open(path, "rb") as f:
            if choice == "mp3":
                r = requests.post(f"{API}/sendAudio", data={"chat_id": cid, "title": (title or "audio")[:100]},
                                  files={"audio": (fname, f)}, timeout=3600)
            else:
                r = requests.post(f"{API}/sendVideo", data={"chat_id": cid, "supports_streaming": "true"},
                                  files={"video": (fname, f)}, timeout=3600)
        if not r.ok:
            log.warning("send failed: %s", r.text[:300])
            send(cid, "حصلت مشكلة في الإرسال. جرب جودة أقل أو لينك تاني.")
    except Exception as e:
        log.info("download failed: %s", e)
        send(cid, "التنزيل ما نجحش للينك ده. جرب جودة تانية أو لينك تاني.")
    finally:
        shutil.rmtree(outdir, ignore_errors=True)

# ---------- webhook ----------
@app.route("/health")
def health():
    return "ok", 200

@app.route(f"/{WEBHOOK_SECRET}" if WEBHOOK_SECRET else "/__hook__", methods=["POST"])
def hook():
    if WEBHOOK_SECRET:
        hdr = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if hdr != WEBHOOK_SECRET:
            abort(403)
    upd = request.get_json(silent=True) or {}
    uid = upd.get("update_id")
    if uid is not None:
        with _state_lock:
            if uid in _seen_updates:
                return "ok", 200
            _seen_updates.add(uid)
            if len(_seen_updates) > 5000:
                _seen_updates.clear()
    if "message" in upd:
        threading.Thread(target=handle_message, args=(upd["message"],), daemon=True).start()
    elif "callback_query" in upd:
        threading.Thread(target=handle_callback, args=(upd["callback_query"],), daemon=True).start()
    return "ok", 200

def register_webhook():
    if not (WEBHOOK_BASE and WEBHOOK_SECRET and BOT_TOKEN):
        log.warning("webhook not registered: missing WEBHOOK_BASE/WEBHOOK_SECRET/BOT_TOKEN")
        return
    url = f"{WEBHOOK_BASE}/{WEBHOOK_SECRET}"
    for attempt in range(5):
        try:
            r = requests.post(f"{API}/setWebhook",
                              json={"url": url, "secret_token": WEBHOOK_SECRET,
                                    "allowed_updates": ["message", "callback_query"],
                                    "drop_pending_updates": False}, timeout=30)
            log.info("setWebhook: %s", r.text[:200])
            if r.ok:
                return
        except Exception as e:
            log.warning("setWebhook attempt %s failed: %s", attempt, e)
        time.sleep(5)

if BOT_TOKEN:
    threading.Thread(target=register_webhook, daemon=True).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "10000")))
