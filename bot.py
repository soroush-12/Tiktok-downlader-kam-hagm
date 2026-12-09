# -*- coding: utf-8 -*-
"""
TikTok Downloader for Bale - upgraded build
Install:
    pip install -U requests yt-dlp

Media fallback stack: yt-dlp, gallery-dl, Instaloader, you-get, and direct media URLs.
Install FFmpeg separately for media merging/conversion.
"""

import os
import re
import time
import json
import uuid
import queue
import logging
import threading
import hashlib
import hmac
import mimetypes
from collections import deque
import difflib
import unicodedata
import subprocess
import sys
import urllib.parse
import ipaddress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests
import yt_dlp

# -------------------- CONFIG --------------------
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
BASE_URL = f"https://tapi.bale.ai/bot{BOT_TOKEN}/"
BALE_WEBHOOK_SECRET = os.getenv("BALE_WEBHOOK_SECRET", "").strip()
BALE_WEBHOOK_URL = os.getenv("BALE_WEBHOOK_URL", "").strip()
WEBHOOK_PATH = f"/bale/{BALE_WEBHOOK_SECRET}" if BALE_WEBHOOK_SECRET else ""
MAX_UPLOAD_MB = 45
POLL_TIMEOUT = 25
CHANNEL_ID = os.getenv("CHANNEL_ID", "@gallery_tiktok").strip()  # Optional media destination
JOIN_CHANNEL = os.getenv("JOIN_CHANNEL", "@KhabarinoNews").strip()
JOIN_CHANNEL_URL = os.getenv("JOIN_CHANNEL_URL", "https://ble.ir/KhabarinoNews").strip()
HEARTBEAT_CHANNEL_ID = JOIN_CHANNEL
HEARTBEAT_INTERVAL_SECONDS = 8 * 60
DOWNLOAD_DIR = Path("tiktok_downloads")
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Linux; Android 14; SM-S928B) AppleWebKit/537.36 Chrome/130.0.0.0 Mobile Safari/537.36",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 Version/18.1 Mobile/15E148 Safari/604.1",
]

# Each request owns a snapshot of its metadata and a cancellation event.
STATES = {}
MENU_MESSAGES = {}
JOBS = {}
DOWNLOAD_QUEUE = queue.Queue(maxsize=100)
QUEUE_LOCK = threading.Lock()
ACTIVE_JOB = {"id": None}
SESSION_LOCAL = threading.local()
STATE_LOCK = threading.RLock()
REQUEST_LOCK = threading.Lock()
REQUEST_VERSIONS = {}
RATE_LOCK = threading.Lock()
USER_LAST_REQUEST = {}
STOP = object()
STOP_EVENT = threading.Event()
WEBHOOK_SEEN_IDS = deque()
WEBHOOK_SEEN_SET = set()
WEBHOOK_SEEN_LOCK = threading.Lock()
WEBHOOK_DEDUPE_LIMIT = 2000

# Private owner controls. No admin buttons or labels are shown in ordinary menus.
OWNER_ID = int(os.getenv("OWNER_ID", "0") or "0")
DATA_FILE = Path("bot_private_data.json")
DATA_LOCK = threading.RLock()
OWNER_DATA = {"users": [], "opted_out": [], "schedule": None}

def load_owner_data():
    global OWNER_DATA
    try:
        if DATA_FILE.exists():
            loaded = json.loads(DATA_FILE.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                OWNER_DATA.update(loaded)
    except Exception as exc:
        logging.warning("Private state load failed: %s", type(exc).__name__)

def save_owner_data():
    with DATA_LOCK:
        temp = DATA_FILE.with_suffix(".tmp")
        temp.write_text(json.dumps(OWNER_DATA, ensure_ascii=False), encoding="utf-8")
        temp.replace(DATA_FILE)

def register_user(user_id, reactivate=False):
    if user_id is None:
        return
    uid = int(user_id)
    with DATA_LOCK:
        users = set(int(x) for x in OWNER_DATA.get("users", []))
        users.add(uid)
        OWNER_DATA["users"] = sorted(users)
        opted = set(int(x) for x in OWNER_DATA.get("opted_out", []))
        if reactivate:
            opted.discard(uid)
        OWNER_DATA["opted_out"] = sorted(opted)
        save_owner_data()

def opt_out_user(user_id):
    if user_id is None:
        return
    with DATA_LOCK:
        opted = set(int(x) for x in OWNER_DATA.get("opted_out", []))
        opted.add(int(user_id))
        OWNER_DATA["opted_out"] = sorted(opted)
        save_owner_data()

def owner_command(chat_id, user_id, text_in):
    if int(user_id or 0) != OWNER_ID or str(chat_id) != str(user_id):
        return False
    parts = text_in.strip().split(maxsplit=3)
    command = parts[0].lower()
    allowed = {"/owner", "/owner_help", "/users", "/broadcast", "/schedule", "/unschedule", "/addbot"}
    if command not in allowed:
        return False
    if command in ("/owner", "/owner_help"):
        send_message(chat_id,
            "دستورهای مدیریتی خصوصی:\n"
            "/users — تعداد و شناسه کاربران ثبت‌شده\n"
            "/broadcast متن — پیام به کاربران شروع‌کننده ربات (به‌جز انصراف‌داده‌ها)\n"
            "/schedule شناسه_کانال فاصله_دقیقه متن — ارسال زمان‌بندی‌شده (حداقل ۱۰ دقیقه)\n"
            "/unschedule — توقف ارسال زمان‌بندی‌شده\n"
            "/addbot — راهنمای افزودن ربات به گروه/کانال")
    elif command == "/users":
        with DATA_LOCK:
            ids = [str(x) for x in OWNER_DATA.get("users", [])]
            opted = set(str(x) for x in OWNER_DATA.get("opted_out", []))
        active = [x for x in ids if x not in opted]
        send_message(chat_id, f"کاربران ثبت‌شده: {len(ids)}\nدریافت‌کنندگان فعال: {len(active)}\nشناسه‌ها:\n" + (", ".join(ids) if ids else "هنوز کاربری ثبت نشده است."))
    elif command == "/broadcast":
        body = text_in[len(parts[0]):].strip()
        if not body:
            send_message(chat_id, "فرمت: /broadcast متن پیام")
        else:
            with DATA_LOCK:
                opted = set(int(x) for x in OWNER_DATA.get("opted_out", []))
                recipients = [int(x) for x in OWNER_DATA.get("users", []) if int(x) not in opted]
            sent = failed = 0
            for uid in recipients:
                result = send_message(uid, body)
                if result.get("ok"): sent += 1
                else: failed += 1
                time.sleep(0.06)
            send_message(chat_id, f"ارسال همگانی تمام شد.\nموفق: {sent} | ناموفق: {failed}")
    elif command == "/schedule":
        if len(parts) < 4:
            send_message(chat_id, "فرمت: /schedule شناسه_کانال فاصله_دقیقه متن")
        else:
            try:
                target, minutes, body = parts[1], int(parts[2]), parts[3].strip()
                if minutes < 10 or not body:
                    raise ValueError()
                with DATA_LOCK:
                    OWNER_DATA["schedule"] = {"chat_id": target, "minutes": minutes,
                                              "text": body, "next": time.time() + minutes * 60}
                    save_owner_data()
                send_message(chat_id, f"زمان‌بندی فعال شد؛ هر {minutes} دقیقه یک‌بار ارسال می‌شود. ربات باید در کانال مدیر باشد.")
            except Exception:
                send_message(chat_id, "فرمت نامعتبر است؛ فاصله باید حداقل ۱۰ دقیقه باشد.")
    elif command == "/unschedule":
        with DATA_LOCK:
            OWNER_DATA["schedule"] = None
            save_owner_data()
        send_message(chat_id, "ارسال زمان‌بندی‌شده متوقف شد.")
    elif command == "/addbot":
        send_message(chat_id, "ربات نمی‌تواند خودش را به گروه یا کانال اضافه کند. از حساب مالک، ربات را دستی اضافه کن و برای انتشار، دسترسی ارسال پیام/رسانه بده.")
    return True

def schedule_worker():
    while not STOP_EVENT.wait(5):
        with DATA_LOCK:
            item = dict(OWNER_DATA.get("schedule") or {})
        if not item or time.time() < float(item.get("next", 0)):
            continue
        result = send_message(item.get("chat_id"), item.get("text", ""))
        with DATA_LOCK:
            current = OWNER_DATA.get("schedule")
            if current and current.get("chat_id") == item.get("chat_id") and current.get("text") == item.get("text"):
                current["next"] = time.time() + int(item.get("minutes", 10)) * 60
                save_owner_data()
        if not result.get("ok"):
            logging.warning("Scheduled channel message failed")


def http_session():
    """One requests.Session per thread; requests.Session is not shared across workers."""
    session = getattr(SESSION_LOCAL, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update({"User-Agent": "BaleTikTokDownloader/2.0"})
        SESSION_LOCAL.session = session
    return session


# -------------------- BALE API --------------------
def api(method, data=None, files=None, timeout=90):
    try:
        response = http_session().post(
            BASE_URL + method, data=data or {}, files=files, timeout=timeout
        )
        response.raise_for_status()
        result = response.json()
        if not result.get("ok", False):
            logging.warning("Bale API method %s returned an unsuccessful response", method)
        return result
    except Exception as exc:
        logging.error("Bale API request failed (%s): %s", method, type(exc).__name__)
        return {"ok": False, "description": "خطای ارتباط با سرویس بله"}


def get_updates(offset):
    try:
        response = http_session().get(
            BASE_URL + "getUpdates",
            params={"offset": offset, "timeout": POLL_TIMEOUT},
            timeout=POLL_TIMEOUT + 10,
        )
        response.raise_for_status()
        return response.json().get("result", [])
    except Exception as exc:
        logging.warning("getUpdates failed: %s", type(exc).__name__)
        time.sleep(2)
        return []


def send_message(chat_id, text, keyboard=None, reply_to=None):
    data = {"chat_id": chat_id, "text": text}
    if keyboard:
        data["reply_markup"] = json.dumps(
            {"inline_keyboard": keyboard}, ensure_ascii=False
        )
    if reply_to:
        data["reply_to_message_id"] = reply_to
    return api("sendMessage", data, timeout=30)


def check_channel_membership(user_id):
    """True for confirmed members, False for non-members, None on API errors."""
    if user_id is None:
        return None
    result = api("getChatMember", {"chat_id": JOIN_CHANNEL, "user_id": user_id}, timeout=20)
    if not result.get("ok"):
        logging.warning("Membership lookup failed: %s",
                        clean_text(result.get("description"), 180))
        return None
    member = result.get("result") or {}
    status = member.get("status")
    if status in ("creator", "administrator", "member"):
        return True
    if status == "restricted" and member.get("is_member") is True:
        return True
    if status in ("left", "kicked", "restricted"):
        return False
    return None


def show_join_prompt(chat_id, api_error=False):
    text = (
        "برای استفاده از این بازو باید در چنل های زیر عضو شوی👀👇"
    )
    keyboard = [
        [{"text": "📢 عضویت در کانال", "url": JOIN_CHANNEL_URL}],
        [{"text": "✅ عضو شدم، بررسی کن", "callback_data": "join_check"}],
    ]
    send_message(chat_id, text, keyboard)

def require_membership(chat_id, user_id):
    status = check_channel_membership(user_id)
    if status is True:
        return True
    show_join_prompt(chat_id, api_error=(status is None))
    return False


def delete_message(chat_id, message_id):
    if message_id:
        api("deleteMessage", {"chat_id": chat_id, "message_id": message_id}, timeout=15)


def edit_message(chat_id, message_id, text, keyboard=None):
    if not message_id:
        return
    data = {"chat_id": chat_id, "message_id": message_id, "text": text}
    if keyboard:
        data["reply_markup"] = json.dumps(
            {"inline_keyboard": keyboard}, ensure_ascii=False
        )
    api("editMessageText", data, timeout=25)


def answer_callback(callback_id, text=""):
    if callback_id:
        api("answerCallbackQuery", {
            "callback_query_id": callback_id,
            "text": text[:180],
            "show_alert": False,
        }, timeout=15)


def send_photo(chat_id, photo_url, caption=""):
    return api("sendPhoto", {
        "chat_id": chat_id, "photo": photo_url, "caption": caption[:1000]
    }, timeout=45)


def send_local_media(chat_id, path, caption="", kind="video"):
    """Use dedicated media methods only; video is never sent as a document."""
    path = Path(path)
    if not path.is_file():
        return {"ok": False, "description": "فایل پیدا نشد"}
    if kind == "audio":
        method, field = "sendAudio", "audio"
        mime = mimetypes.guess_type(path.name)[0] or "audio/mpeg"
    elif kind == "photo":
        method, field = "sendPhoto", "photo"
        mime = mimetypes.guess_type(path.name)[0] or "image/jpeg"
    else:
        method, field = "sendVideo", "video"
        mime = mimetypes.guess_type(path.name)[0] or "video/mp4"
    data = {"chat_id": chat_id, "caption": caption[:1000]}
    if kind == "video":
        data["supports_streaming"] = "true"
    try:
        with path.open("rb") as media:
            result = api(method, data=data,
                         files={field: (path.name, media, mime)}, timeout=300)
        if not result.get("ok"):
            logging.error("%s failed: %s", method,
                          clean_text(result.get("description"), 250))
        return result
    except Exception as exc:
        logging.error("%s upload failed: %s", method, type(exc).__name__)
        return {"ok": False, "description": "ارسال رسانه ناموفق بود"}


def publish_to_channel(path, caption, kind):
    """Best-effort internal publication; errors never affect private delivery."""
    try:
        result = send_local_media(CHANNEL_ID, path, caption, kind)
        if not result.get("ok"):
            logging.error("Internal publication failed: %s",
                          clean_text(result.get("description"), 250))
        return result
    except Exception as exc:
        logging.error("Internal publication raised: %s", type(exc).__name__)
        return {"ok": False, "description": "internal publication failed"}


def heartbeat_worker():
    """Post a startup dot, then one dot every eight minutes."""
    try:
        result = send_message(HEARTBEAT_CHANNEL_ID, ".")
        if result.get("ok"):
            logging.info("Startup heartbeat posted to %s", HEARTBEAT_CHANNEL_ID)
        else:
            logging.error("Startup heartbeat failed: %s", clean_text(result.get("description"), 250))
    except Exception as exc:
        logging.error("Startup heartbeat error: %s", type(exc).__name__)
    while not STOP_EVENT.wait(HEARTBEAT_INTERVAL_SECONDS):
        try:
            result = send_message(HEARTBEAT_CHANNEL_ID, ".")
            if result.get("ok"):
                logging.info("Heartbeat posted to %s", HEARTBEAT_CHANNEL_ID)
            else:
                logging.error(
                    "Heartbeat post failed: %s",
                    clean_text(result.get("description"), 250)
                )
        except Exception as exc:
            logging.error("Heartbeat worker error: %s", type(exc).__name__)


# -------------------- GENERAL HELPERS --------------------
def human_size(number):
    if number is None:
        return "نامشخص"
    try:
        value = float(number)
        if value <= 0:
            return "نامشخص"
        for unit in ("B", "KB", "MB", "GB"):
            if value < 1024 or unit == "GB":
                return f"{value:.1f} {unit}"
            value /= 1024
    except Exception:
        pass
    return "نامشخص"


def human_duration(seconds):
    if seconds is None:
        return "نامشخص"
    try:
        seconds = int(seconds)
        h, rem = divmod(seconds, 3600)
        m, s = divmod(rem, 60)
        return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"
    except Exception:
        return "نامشخص"


def valid_media_url(url):
    value = (url or "").strip()
    if len(value) > 2048 or not re.match(r"^https?://", value, re.I):
        return False
    try:
        parsed = urllib.parse.urlparse(value)
        host = (parsed.hostname or "").lower().strip(".")
        if not host or host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
            return False
        try:
            address = ipaddress.ip_address(host)
            if not address.is_global:
                return False
        except ValueError:
            pass
        return True
    except Exception:
        return False


def safe_filename(name):
    name = re.sub(r'[\\/:*?"<>|]+', "_", name or "tiktok_media")
    return name[:65].strip(" ._") or "tiktok_media"


def user_temp_dir(chat_id):
    """Isolate temporary files by user."""
    key = hashlib.sha256(str(chat_id).encode("utf-8")).hexdigest()[:16]
    folder = DOWNLOAD_DIR / key
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def clean_text(value, limit=180):
    return re.sub(r"\s+", " ", str(value or "")).strip()[:limit]


def make_keyboard(rows):
    return rows


def clear_preview(chat_id, state=None):
    """Remove preview and any stale section message belonging to this state."""
    if state is None:
        with STATE_LOCK:
            state = STATES.get(str(chat_id), {})
    for key in ("photo_message_id", "section_message_id"):
        message_id = state.get(key)
        if message_id:
            delete_message(chat_id, message_id)
            state[key] = None


def clear_user_section(chat_id):
    with STATE_LOCK:
        state = STATES.get(str(chat_id))
    if state:
        clear_preview(chat_id, state)
    old_id = MENU_MESSAGES.pop(str(chat_id), None)
    if old_id:
        delete_message(chat_id, old_id)


def show_menu(chat_id, text, keyboard):
    clear_user_section(chat_id)
    result = send_message(chat_id, text, keyboard)
    message_id = (result.get("result") or {}).get("message_id")
    if message_id:
        MENU_MESSAGES[str(chat_id)] = message_id
    return result


def get_name(user):
    if not user:
        return "دوست من"
    return clean_text(user.get("first_name") or user.get("username") or "دوست من", 50)


# -------------------- TIKTOK EXTRACTION --------------------
def make_ydl_options(profile_index=0, download=False, output_template=None, fmt=None):
    ua = USER_AGENTS[profile_index % len(USER_AGENTS)]
    profiles = [
        {},
        {"extractor_args": {"tiktok": {"app_name": ["musical_ly"], "manifest_app_version": ["TikTok 38.5.3"]}}},
        {"extractor_args": {"youtube": {"player_client": ["android"]}}},
        {"extractor_args": {"youtube": {"player_client": ["ios"]}}},
        {"extractor_args": {"youtube": {"player_client": ["web"]}}},
    ]
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 25,
        "retries": 3,
        "fragment_retries": 3,
        "extractor_retries": 2,
        "http_headers": {
            "User-Agent": ua,
            "Referer": "https://www.tiktok.com/",
            "Accept-Language": "en-US,en;q=0.9",
        },
        "cachedir": False,
    }
    opts.update(profiles[profile_index % len(profiles)])
    if download:
        opts.update({
            "outtmpl": output_template,
            "format": fmt or "best[ext=mp4]/best",
            "continuedl": True,
            "overwrites": True,
        })
    return opts


def _extract_photo_entries(info):
    """Collect actual image slides exposed by yt-dlp for TikTok photo posts."""
    found = []
    candidates = info.get("entries") if isinstance(info, dict) else None
    if not candidates and isinstance(info, dict):
        image_info = info.get("image_post_info") or {}
        candidates = info.get("images") or image_info.get("images") or image_info.get("image_post_images")
    for entry in candidates or []:
        if not isinstance(entry, dict):
            continue
        ext = str(entry.get("ext") or "").lower()
        url = entry.get("url") or entry.get("image_url") or entry.get("display_image")
        if not url:
            thumbs = entry.get("thumbnails") or []
            if thumbs:
                url = (thumbs[-1] or {}).get("url")
        if not url:
            url = entry.get("thumbnail")
        url_ext = Path(str(url or "").split("?", 1)[0]).suffix.lower()
        is_image = (
            ext in ("jpg", "jpeg", "png", "webp")
            or url_ext in (".jpg", ".jpeg", ".png", ".webp")
            or entry.get("_type") == "image"
            or str(entry.get("mime_type") or "").lower().startswith("image/")
        )
        if url and str(url).startswith(("https://", "http://")) and is_image:
            found.append({"url": url, "title": clean_text(entry.get("title") or info.get("title"), 120)})
    if isinstance(info, dict):
        for fmt in info.get("formats") or []:
            ext = str(fmt.get("ext") or "").lower()
            url = fmt.get("url")
            if ext in ("jpg", "jpeg", "png", "webp") and url:
                found.append({"url": url, "title": clean_text(info.get("title"), 120)})
        if not found and info.get("_type") == "image":
            url = info.get("url") or info.get("thumbnail")
            if url:
                found.append({"url": url, "title": clean_text(info.get("title"), 120)})
    unique, seen = [], set()
    for item in found:
        if item["url"] not in seen:
            seen.add(item["url"])
            unique.append(item)
    return unique[:20]


def extract_video_info(url):
    errors = []
    # Retry a small number of distinct header profiles, not pretend websites.
    for index in range(5):
        try:
            logging.info("Media extraction profile %d/%d", index + 1, 5)
            with yt_dlp.YoutubeDL(make_ydl_options(index)) as ydl:
                info = ydl.extract_info(url, download=False)
            if info and (info.get("formats") or _extract_photo_entries(info)):
                info["_fallback_profile"] = index
                if _extract_photo_entries(info):
                    info["_content_type"] = "photos"
                    info["_photo_entries"] = _extract_photo_entries(info)
                return info
            errors.append(f"تلاش {index + 1}: رسانه‌ای پیدا نشد")
        except Exception as exc:
            errors.append(str(exc)[:180])
            logging.warning("Media profile %d failed: %s", index + 1, type(exc).__name__)
    return {"_type": "url", "webpage_url": url, "title": "رسانه", "_content_type": "gallery_dl"}
    raise RuntimeError(
        "دریافت اطلاعات از این لینک ناموفق بود. ممکن است رسانه خصوصی، حذف‌شده، "
        "محدود یا موقتاً غیرقابل‌دسترسی باشد.\n" + "\n".join(errors[-2:])
    )


def get_progressive_formats(info):
    found = {}
    for item in info.get("formats") or []:
        if item.get("vcodec") in (None, "none") or item.get("acodec") in (None, "none"):
            continue
        if not item.get("height"):
            continue
        key = (item.get("height"), item.get("ext", "mp4"))
        current = found.get(key)
        size = item.get("filesize") or item.get("filesize_approx") or 0
        old_size = (current or {}).get("filesize") or (current or {}).get("filesize_approx") or 0
        if current is None or size > old_size:
            found[key] = item
    formats = list(found.values())
    mp4_formats = [item for item in formats if item.get("ext") == "mp4"]
    if mp4_formats:
        formats = mp4_formats
    formats.sort(key=lambda x: (x.get("height") or 0, x.get("tbr") or 0))
    return formats


def format_label(item):
    label = f"{item.get('height') or '?'}p"
    if item.get("fps"):
        label += f" · {int(item['fps'])}fps"
    label += f" · {item.get('ext', 'video')} · "
    label += human_size(item.get("filesize") or item.get("filesize_approx"))
    return label


def music_query_from_info(info):
    """Use TikTok's sound metadata; never guess from the video title."""
    music = info.get("music") if isinstance(info.get("music"), dict) else {}
    track = (
        info.get("track") or music.get("title") or info.get("music_title")
        or info.get("music_name") or info.get("sound")
    )
    artist = (
        info.get("artist") or music.get("author") or info.get("music_author")
        or info.get("sound_author")
    )
    track = clean_text(track, 120)
    artist = clean_text(artist, 90)
    # Generic TikTok labels are not reliable track names.
    generic = ("original sound", "صدای اصلی", "sound -", "original audio")
    if not track or any(term in track.lower() for term in generic):
        return "", track, artist
    phrase = " ".join(part for part in (track, artist) if part).strip()
    return phrase, track, artist


def _music_match_score(track, artist, title, uploader):
    """Conservative title/artist match score in the range 0..1."""
    def normalize(value):
        value = unicodedata.normalize("NFKC", str(value or "")).lower()
        value = re.sub(r"\[[^]]*\]|\([^)]*\)", " ", value)
        value = re.sub(r"[^\w\s]", " ", value)
        value = re.sub(r"\b(official|audio|video|lyrics|lyric|hd|4k|visualizer|remaster)\b", " ", value)
        return " ".join(value.split())

    t, a = normalize(track), normalize(artist)
    title_n, uploader_n = normalize(title), normalize(uploader)
    if not t or not title_n:
        return 0.0
    sequence = difflib.SequenceMatcher(None, t, title_n).ratio()
    tokens = set(t.split())
    title_tokens = set(title_n.split())
    overlap = len(tokens & title_tokens) / max(1, len(tokens))
    track_score = max(sequence, overlap)
    if a:
        artist_score = max(
            difflib.SequenceMatcher(None, a, title_n).ratio(),
            1.0 if a in title_n else 0.0,
            1.0 if a in uploader_n else 0.0,
        )
        return 0.78 * track_score + 0.22 * artist_score
    return track_score


def show_video_info(chat_id, info):
    formats = get_progressive_formats(info)
    if not formats:
        send_message(chat_id, "❌ کیفیت ویدیوییِ دارای صدا پیدا نشد.")
        return

    # Keep up to eight real progressive formats.
    unique, seen = [], set()
    for item in formats:
        fid = item.get("format_id")
        if fid and fid not in seen:
            unique.append(item)
            seen.add(fid)
    unique = unique[-8:]

    title = clean_text(info.get("title") or "بدون عنوان", 180)
    uploader = clean_text(info.get("uploader") or info.get("channel") or "نامشخص", 90)
    caption = (
        f"🎬 {title}\n👤 سازنده: {uploader}\n"
        f"⏱ زمان: {human_duration(info.get('duration'))}\n"
        f"📦 حجم تقریبی: {human_size(info.get('filesize') or info.get('filesize_approx'))}\n\n"
        "کیفیت موردنظرت رو انتخاب کن:"
    )

    chat_key = str(chat_id)
    with STATE_LOCK:
        old = STATES.get(chat_key)
        if old:
            clear_preview(chat_id, old)
        STATES[chat_key] = {
        "url": info.get("webpage_url") or info.get("original_url"),
        "info": info,
        "formats": unique,
        "photo_message_id": None,
        "section_message_id": None,
        }

    keyboard = [[{
        "text": f"⬇️ {format_label(item)}",
        "callback_data": f"quality:{index}",
    }] for index, item in enumerate(unique)]
    keyboard += [
        [{"text": "🎵 دریافت موسیقی", "callback_data": "music"}],
        [{"text": "❌ لغو", "callback_data": "cancel"},
         {"text": "🏠 منوی اصلی", "callback_data": "home"}],
    ]

    thumb = info.get("thumbnail")
    if thumb:
        photo_result = send_photo(chat_id, thumb, caption)
        photo_id = (photo_result.get("result") or {}).get("message_id")
        if photo_result.get("ok") and photo_id:
            menu_result = send_message(chat_id, "👇 کیفیت ویدیو یا دریافت موسیقی رو انتخاب کن:", keyboard)
            with STATE_LOCK:
                current = STATES.get(chat_key)
                if current and current.get("url") == (info.get("webpage_url") or info.get("original_url")):
                    current["photo_message_id"] = photo_id
                    current["section_message_id"] = (menu_result.get("result") or {}).get("message_id")
            return

    menu_result = send_message(chat_id, caption, keyboard)
    with STATE_LOCK:
        current = STATES.get(chat_key)
        if current and current.get("url") == (info.get("webpage_url") or info.get("original_url")):
            current["section_message_id"] = (menu_result.get("result") or {}).get("message_id")


# -------------------- DOWNLOAD JOBS / QUEUE --------------------
def progress_text(percent, downloaded, total, speed, eta, title):
    percent_text = f"{percent:.1f}%" if percent is not None else "در حال محاسبه"
    blocks = max(0, min(10, int((percent or 0) // 10)))
    bar = "▰" * blocks + "▱" * (10 - blocks)
    total_line = f" از {human_size(total)}" if total else ""
    speed_text = f"{human_size(speed)}/s" if speed else "در حال محاسبه"
    eta_text = human_duration(eta) if eta is not None else "نامشخص"
    return (
        f"📥 {title}\n\n📊 پیشرفت: {percent_text}\n{bar}\n"
        f"⬇️ دریافت‌شده: {human_size(downloaded)}{total_line}\n"
        f"🚀 سرعت: {speed_text}\n⏱ زمان باقی‌مانده: {eta_text}"
    )


def is_cancelled(job):
    return job["cancel"].is_set()


def queue_status(chat_id, status_id, job_id):
    with QUEUE_LOCK:
        waiting = list(DOWNLOAD_QUEUE.queue)
        active = ACTIVE_JOB["id"]
        ahead = sum(1 for item in waiting if item is not STOP)
        if active:
            ahead += 1
        position = ahead
    edit_message(
        chat_id, status_id,
        f"📥 درخواست ثبت شد.\n\n🔢 جایگاه تقریبی در صف: {max(1, position)}\n"
        "⏳ وضعیت: در انتظار شروع\n"
        "برای لغو، دکمه زیر رو بزن.",
        [[{"text": "❌ لغو درخواست", "callback_data": f"canceljob:{job_id}"},
          {"text": "🏠 منوی اصلی", "callback_data": "home"}]]
    )


def enqueue_job(chat_id, job_type, payload):
    job_id = uuid.uuid4().hex[:12]
    job = {
        "id": job_id,
        "chat_id": chat_id,
        "type": job_type,
        "payload": payload,
        "cancel": threading.Event(),
        "status_id": None,
    }
    result = send_message(
        chat_id, "📥 درخواستت ثبت شد؛ در حال قرار گرفتن در صف..."
    )
    status_id = (result.get("result") or {}).get("message_id")
    if not status_id:
        send_message(chat_id, "❌ پیام وضعیت صف ایجاد نشد؛ دوباره تلاش کن.")
        return
    job["status_id"] = status_id
    with QUEUE_LOCK:
        active_for_chat = sum(1 for existing in JOBS.values() if str(existing.get("chat_id")) == str(chat_id))
        if active_for_chat >= 3:
            send_message(chat_id, "⏳ چند درخواست قبلی هنوز در صف هستند؛ بعد از پایان آن‌ها دوباره تلاش کن.")
            delete_message(chat_id, status_id)
            return
        try:
            DOWNLOAD_QUEUE.put_nowait(job)
        except queue.Full:
            send_message(chat_id, "❌ صف دانلود در حال حاضر پر است؛ کمی بعد دوباره تلاش کن.")
            delete_message(chat_id, status_id)
            return
        JOBS[job_id] = job
    queue_status(chat_id, status_id, job_id)


def cancel_job(job_id, chat_id):
    with QUEUE_LOCK:
        job = JOBS.get(job_id)
    if not job or str(job.get("chat_id")) != str(chat_id):
        send_message(chat_id, "این درخواست دیگر فعال نیست.")
        return
    job["cancel"].set()
    status_id = job.get("status_id")
    if status_id:
        edit_message(chat_id, status_id, "❌ درخواست لغو شد.")
    # If already active, progress hook stops it as soon as yt-dlp reports progress.


def cancel_user_jobs(chat_id):
    """Cancel every queued or active task belonging to this chat."""
    with QUEUE_LOCK:
        jobs = list(JOBS.values())
    for job in jobs:
        if str(job.get("chat_id")) == str(chat_id):
            job["cancel"].set()


def download_video(job):
    chat_id = job["chat_id"]
    status_id = job["status_id"]
    payload = job["payload"]
    info = payload["info"]
    selected = payload["selected"]
    url = payload["url"]
    unique = uuid.uuid4().hex[:8]
    base = safe_filename(info.get("title"))
    job_dir = user_temp_dir(chat_id)
    output = str(job_dir / f"{base}_{unique}.%(ext)s")
    last_edit = {"time": 0.0, "percent": -1}
    file_path = None

    def hook(data):
        if is_cancelled(job):
            raise yt_dlp.utils.DownloadError("دانلود توسط کاربر لغو شد.")
        if data.get("status") != "downloading":
            return
        downloaded = data.get("downloaded_bytes") or 0
        total = data.get("total_bytes") or data.get("total_bytes_estimate")
        percent = downloaded * 100.0 / total if total else None
        now = time.time()
        shown = int(percent) if percent is not None else -1
        if now - last_edit["time"] < 1.5 and shown == last_edit["percent"]:
            return
        edit_message(
            chat_id, status_id,
            progress_text(percent, downloaded, total, data.get("speed"), data.get("eta"), "در حال دانلود ویدیو")
        )
        last_edit.update(time=now, percent=shown)

    try:
        edit_message(chat_id, status_id, "⏳ نوبتت رسید؛ دانلود ویدیو شروع شد...")
        profile = int(info.get("_fallback_profile", 0))
        opts = make_ydl_options(
            profile, download=True, output_template=output,
            fmt=selected.get("format_id")
        )
        opts["progress_hooks"] = [hook]
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
        if is_cancelled(job):
            raise RuntimeError("درخواست توسط کاربر لغو شد.")
        candidates = sorted(
            job_dir.glob(f"{base}_{unique}.*"),
            key=lambda item: item.stat().st_mtime, reverse=True
        )
        if not candidates:
            raise RuntimeError("فایل خروجی ساخته نشد.")
        file_path = candidates[0]
        size = file_path.stat().st_size
        if size > MAX_UPLOAD_MB * 1024 * 1024:
            raise RuntimeError(
                f"حجم فایل {size / 1048576:.1f} مگابایت است؛ سقف تنظیم‌شده {MAX_UPLOAD_MB}MB است."
            )

        caption = (
            f"✅ دانلود ویدیو با موفقیت انجام شد\n"
            f"🎬 {clean_text(info.get('title'), 140)}\n"
            f"📺 کیفیت: {selected.get('height') or 'نامشخص'}p\n"
            f"📦 حجم: {human_size(size)}\n"
            f"⏱ زمان: {human_duration(info.get('duration'))}\n"
            f"#TikTok #TikTokVideo #دانلود_تیک_تاک"
        )
        edit_message(chat_id, status_id, "✅ دانلود تمام شد؛ در حال ارسال ویدیو برای شما...")
        user_result = send_local_media(chat_id, file_path, caption, "video")
        if user_result.get("ok"):
            edit_message(chat_id, status_id, "✅ ویدیو با موفقیت برای شما ارسال شد. ❤️")
        else:
            logging.error("Private video delivery failed: %s",
                          clean_text(user_result.get("description"), 250))
            edit_message(chat_id, status_id, "❌ ارسال ویدیو ناموفق بود. لطفاً کمی بعد دوباره تلاش کن.")
        publish_to_channel(file_path, caption, "video")
    except Exception as exc:
        logging.exception("Video job failed")
        message = "❌ دانلود ویدیو ناموفق بود.\n"
        message += "درخواست لغو شد." if is_cancelled(job) else f"علت: {str(exc)[:500]}"
        edit_message(chat_id, status_id, message)
    finally:
        if file_path and file_path.exists():
            try:
                file_path.unlink()
            except Exception:
                logging.warning("Could not remove temporary file: %s", file_path)
        for candidate in job_dir.glob(f"{base}_{unique}.*"):
            try:
                candidate.unlink()
            except Exception:
                pass


def download_photos(job):
    chat_id, status_id = job["chat_id"], job["status_id"]
    info = job["payload"]["info"]
    entries = info.get("_photo_entries") or _extract_photo_entries(info)
    if not entries:
        edit_message(chat_id, status_id, "❌ تصویر قابل دریافت پیدا نشد.")
        return
    folder = user_temp_dir(chat_id)
    saved = []
    created = []
    total_downloaded = 0
    try:
        edit_message(chat_id, status_id, "⏳ در حال دریافت رسانه...")
        for index, entry in enumerate(entries, 1):
            if is_cancelled(job):
                raise RuntimeError("درخواست توسط کاربر لغو شد.")
            response = http_session().get(entry["url"], timeout=35, stream=True)
            try:
                response.raise_for_status()
                content_type = response.headers.get("Content-Type", "image/jpeg").split(";")[0].lower()
                ext = mimetypes.guess_extension(content_type) or ".jpg"
                if ext not in (".jpg", ".jpeg", ".png", ".webp"):
                    ext = ".jpg"
                path = folder / f"photo_{job['id']}_{index}{ext}"
                created.append(path)
                size = 0
                with path.open("wb") as out:
                    for chunk in response.iter_content(64 * 1024):
                        if is_cancelled(job):
                            raise RuntimeError("درخواست توسط کاربر لغو شد.")
                        if not chunk:
                            continue
                        size += len(chunk)
                        total_downloaded += len(chunk)
                        if total_downloaded > MAX_UPLOAD_MB * 1024 * 1024:
                            raise RuntimeError("حجم مجموع تصاویر از سقف ارسال بیشتر است.")
                        out.write(chunk)
                if size:
                    saved.append(path)
                else:
                    path.unlink(missing_ok=True)
            finally:
                response.close()
        if not saved:
            raise RuntimeError("تصویری برای ارسال دریافت نشد.")
        sent = 0
        for index, path in enumerate(saved, 1):
            if is_cancelled(job):
                break
            caption = f"{clean_text(info.get('title') or 'TikTok', 120)}\n{index}/{len(saved)} #TikTok"
            result = send_local_media(chat_id, path, caption, "photo")
            if result.get("ok"):
                sent += 1
                publish_to_channel(path, caption, "photo")
        if is_cancelled(job):
            edit_message(chat_id, status_id, "❌ درخواست لغو شد.")
        elif sent == len(saved):
            edit_message(chat_id, status_id, "✅ رسانه با موفقیت برای شما ارسال شد. ❤️")
        else:
            edit_message(chat_id, status_id, f"⚠️ {sent} از {len(saved)} تصویر ارسال شد.")
    except Exception as exc:
        logging.exception("Photo download failed")
        edit_message(chat_id, status_id, "❌ دریافت رسانه ناموفق بود.\n" + ("درخواست لغو شد." if is_cancelled(job) else str(exc)[:300]))
    finally:
        for path in created:
            try: path.unlink(missing_ok=True)
            except Exception: pass


def _search_music_candidates(track, artist, limit=3):
    query = " ".join(part for part in (track, artist) if part).strip()
    if not track:
        return [], query
    search_query = f'"{track}" {artist}'.strip()
    opts = {
        "quiet": True, "no_warnings": True, "skip_download": True,
        "extract_flat": False, "noplaylist": True, "socket_timeout": 25,
        "ignoreerrors": True,
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        result = ydl.extract_info(f"ytsearch10:{search_query}", download=False)
    ranked = []
    for item in (result or {}).get("entries") or []:
        if not item or item.get("_type") == "playlist":
            continue
        url = item.get("webpage_url") or item.get("url")
        title = clean_text(item.get("title"), 180)
        uploader = clean_text(item.get("uploader") or item.get("channel") or "", 100)
        if not url or not title:
            continue
        score = _music_match_score(track, artist, title, uploader)
        ranked.append((score, {
            "url": url, "title": title, "uploader": uploader or "نامشخص",
            "duration": item.get("duration"),
        }))
    ranked.sort(key=lambda pair: pair[0], reverse=True)
    minimum_score = 0.48 if artist else 0.58
    selected, seen = [], set()
    for score, item in ranked:
        if score < minimum_score or item["url"] in seen:
            continue
        seen.add(item["url"]); selected.append(item)
        if len(selected) >= limit:
            break
    return selected, query


def search_music_results(info):
    _phrase, metadata_track, metadata_artist = music_query_from_info(info)
    if not metadata_track:
        title = clean_text(info.get("title") or "TikTok sound", 100)
        query = urllib.parse.quote(title + " official music")
        return [], f"https://www.google.com/search?q={query}", "", ""
    results, query = _search_music_candidates(metadata_track, metadata_artist, 3)
    if not results:
        google_query = urllib.parse.quote(" ".join(x for x in (metadata_track, metadata_artist) if x) + " official music")
        return [], f"https://www.google.com/search?q={google_query}", metadata_track, metadata_artist
    return results, query, metadata_track, metadata_artist


def download_music_item(job, item, index, total, query, track, artist):
    chat_id = job["chat_id"]
    status_id = job["status_id"]
    unique = uuid.uuid4().hex[:8]
    job_dir = user_temp_dir(chat_id)
    output = str(job_dir / f"music_{unique}.%(ext)s")
    last_edit = {"time": 0.0, "percent": -1}
    file_path = None

    def hook(data):
        if is_cancelled(job):
            raise yt_dlp.utils.DownloadError("لغو توسط کاربر")
        if data.get("status") != "downloading":
            return
        downloaded = data.get("downloaded_bytes") or 0
        total = data.get("total_bytes") or data.get("total_bytes_estimate")
        percent = downloaded * 100.0 / total if total else None
        now = time.time()
        shown = int(percent) if percent is not None else -1
        if now - last_edit["time"] < 1.5 and shown == last_edit["percent"]:
            return
        edit_message(
            chat_id, status_id,
            progress_text(percent, downloaded, total, data.get("speed"), data.get("eta"),
                          "در حال دریافت موسیقی")
        )
        last_edit.update(time=now, percent=shown)

    try:
        opts = {
            "quiet": True, "no_warnings": True, "noplaylist": True,
            "socket_timeout": 30, "retries": 3, "fragment_retries": 3,
            "format": "bestaudio[ext=m4a]/bestaudio",
            "outtmpl": output, "continuedl": True, "overwrites": True,
            "progress_hooks": [hook], "cachedir": False,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([item["url"]])
        if is_cancelled(job):
            raise RuntimeError("درخواست توسط کاربر لغو شد.")
        candidates = list(job_dir.glob(f"music_{unique}.*"))
        if not candidates:
            raise RuntimeError("فایل موسیقی ساخته نشد.")
        file_path = candidates[0]
        size = file_path.stat().st_size
        if size > MAX_UPLOAD_MB * 1024 * 1024:
            raise RuntimeError("حجم فایل از سقف ارسال بیشتر است.")
        caption = (
            f"🎵 نتیجه {index} از {total}\n"
            f"🎧 {item['title']}\n"
            f"👤 {item['uploader']}\n"
            f"🔎 جست‌وجو: {query[:100]}\n"
            f"📦 حجم: {human_size(size)}\n"
            f"#TikTokMusic #Music #آهنگ_تیک_تاک #موسیقی"
        )
        user_result = send_local_media(chat_id, file_path, caption, "audio")
        if not user_result.get("ok"):
            logging.error("Private audio delivery failed: %s",
                          clean_text(user_result.get("description"), 250))
        publish_to_channel(file_path, caption, "audio")
        return user_result.get("ok"), None
    except Exception as exc:
        logging.exception("Music item %d failed", index)
        return False, str(exc)[:220]
    finally:
        if file_path and file_path.exists():
            try:
                file_path.unlink()
            except Exception:
                pass
        for candidate in job_dir.glob(f"music_{unique}.*"):
            try:
                candidate.unlink()
            except Exception:
                pass


def download_music(job):
    chat_id = job["chat_id"]
    status_id = job["status_id"]
    info = job["payload"]["info"]
    try:
        edit_message(chat_id, status_id,
                     "🔎 در حال شناسایی صدای ویدئو و یافتن نتیجه دقیق...")
        results, query, track, artist = search_music_results(info)
        if not results:
            send_message(chat_id, "🎵 آهنگ دقیق از اطلاعات لینک پیدا نشد. نتیجه‌های وب و نسخه‌های رسمی را از این جست‌وجو ببین:\n" + query)
            edit_message(chat_id, status_id, "ℹ️ نتیجه قطعی آهنگ پیدا نشد؛ پیوند جست‌وجوی وب برایت فرستادم.")
            return
        if is_cancelled(job):
            edit_message(chat_id, status_id, "❌ درخواست دریافت موسیقی لغو شد.")
            return
        successes = 0
        errors = []
        for index, item in enumerate(results, 1):
            if is_cancelled(job):
                break
            edit_message(chat_id, status_id,
                         f"🎵 آهنگ شناسایی‌شده: {track[:100]}\n"
                         f"⏳ در حال دریافت نتیجه {index} از {len(results)}...")
            user_ok, error = download_music_item(job, item, index, len(results), query, track, artist)
            if user_ok:
                successes += 1
            elif error:
                errors.append(error)
        if is_cancelled(job):
            edit_message(chat_id, status_id, "❌ دریافت موسیقی لغو شد.")
        elif successes:
            edit_message(chat_id, status_id, f"✅ {successes} نتیجه موسیقی برای شما ارسال شد. ❤️")
        else:
            logging.warning("Music results could not be delivered: %s", "; ".join(errors[:3]))
            edit_message(chat_id, status_id,
                         "❌ دریافت یا ارسال موسیقی ناموفق بود. لطفاً کمی بعد دوباره تلاش کن.")
    except Exception as exc:
        logging.exception("Music search failed")
        edit_message(chat_id, status_id,
                     f"❌ آهنگ دقیق با اطمینان پیدا نشد یا دریافت آن ناموفق بود.\n{str(exc)[:350]}")



def download_gallery(job):
    chat_id, status_id = job["chat_id"], job["status_id"]
    url = job["payload"]["url"]
    folder = user_temp_dir(chat_id) / ("fallback_" + uuid.uuid4().hex[:8])
    folder.mkdir(parents=True, exist_ok=True)
    errors = []

    def files_found():
        return [x for x in folder.rglob("*") if x.is_file()]

    try:
        ig = re.search(r"instagram\.com/(?:p|reel|tv)/([A-Za-z0-9_-]+)", url, re.I)
        if ig:
            try:
                import instaloader
                from instaloader import Post
                edit_message(chat_id, status_id, "⏳ روش جایگزین اینستاگرام را امتحان می‌کنم...")
                loader = instaloader.Instaloader(dirname_pattern=str(folder / "{target}"),
                    download_comments=False, save_metadata=False, compress_json=False,
                    post_metadata_txt_pattern="")
                post = Post.from_shortcode(loader.context, ig.group(1))
                loader.download_post(post, target="instagram")
            except Exception as exc:
                errors.append("instaloader: " + type(exc).__name__)

        engines = [
            ("gallery-dl", [sys.executable, "-m", "gallery_dl", "-D", str(folder), "--no-mtime", url]),
            ("you-get", [sys.executable, "-m", "you_get", "-o", str(folder), url]),
        ]
        for name, command in engines:
            if files_found():
                break
            edit_message(chat_id, status_id, f"⏳ روش جایگزین {name} را امتحان می‌کنم...")
            try:
                result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        text=True, timeout=240, check=False)
                if result.returncode:
                    errors.append(name + ": " + clean_text(result.stderr or result.stdout, 150))
            except Exception as exc:
                errors.append(name + ": " + type(exc).__name__)

        if not files_found():
            parsed = urllib.parse.urlparse(url)
            ext = Path(parsed.path).suffix.lower()
            if ext in {".jpg", ".jpeg", ".png", ".webp", ".mp4", ".mov", ".m4v", ".webm"}:
                try:
                    response = http_session().get(url, stream=True, timeout=45)
                    response.raise_for_status()
                    if response.headers.get("Content-Type", "").lower().startswith(("image/", "video/")):
                        direct = folder / ("direct" + ext)
                        with direct.open("wb") as out:
                            for chunk in response.iter_content(1024 * 128):
                                if chunk:
                                    out.write(chunk)
                        if direct.stat().st_size == 0:
                            direct.unlink(missing_ok=True)
                except Exception as exc:
                    errors.append("direct-http: " + type(exc).__name__)

        if not files_found():
            try:
                edit_message(chat_id, status_id, "⏳ آخرین روش دریافت را امتحان می‌کنم...")
                opts = make_ydl_options(0, download=True,
                    output_template=str(folder / "%(title).80s.%(ext)s"),
                    fmt="best/bestvideo+bestaudio")
                with yt_dlp.YoutubeDL(opts) as ydl:
                    ydl.download([url])
            except Exception as exc:
                errors.append("yt-dlp-download: " + type(exc).__name__)

        candidates = files_found()
        if not candidates:
            raise RuntimeError("همه روش‌های دریافت ناموفق بودند. " + " | ".join(errors[-3:])[:300])
        sent = 0
        for path in candidates[:20]:
            if is_cancelled(job):
                raise RuntimeError("درخواست توسط کاربر لغو شد.")
            if path.stat().st_size <= 0 or path.stat().st_size > MAX_UPLOAD_MB * 1024 * 1024:
                continue
            ext = path.suffix.lower()
            if ext in {".jpg", ".jpeg", ".png", ".webp"}:
                kind = "photo"
            elif ext in {".mp4", ".mov", ".m4v", ".webm"}:
                kind = "video"
            else:
                continue
            result = send_local_media(chat_id, path, f"✅ دریافت شد ({sent + 1})", kind)
            if result.get("ok"):
                sent += 1
        if sent:
            edit_message(chat_id, status_id, f"✅ {sent} فایل با روش جایگزین ارسال شد.")
        else:
            raise RuntimeError("فایل قابل ارسال پیدا نشد یا حجم آن بیش از حد مجاز بود.")
    except Exception as exc:
        logging.warning("Multi-engine fallback failed: %s", type(exc).__name__)
        edit_message(chat_id, status_id, "❌ روش‌های جایگزین هم نتوانستند این لینک را دریافت کنند. ممکن است صفحه خصوصی یا محدود باشد.\n" + str(exc)[:250])
    finally:
        for path in folder.rglob("*"):
            try:
                if path.is_file():
                    path.unlink()
            except Exception:
                pass
        for path in sorted(folder.rglob("*"), reverse=True):
            try:
                if path.is_dir():
                    path.rmdir()
            except Exception:
                pass
        try:
            folder.rmdir()
        except Exception:
            pass


def worker():
    while True:
        job = DOWNLOAD_QUEUE.get()
        if job is STOP:
            DOWNLOAD_QUEUE.task_done()
            break
        try:
            with QUEUE_LOCK:
                ACTIVE_JOB["id"] = job["id"]
            if is_cancelled(job):
                edit_message(job["chat_id"], job["status_id"], "❌ درخواست پیش از شروع لغو شد.")
            elif job["type"] == "video":
                download_video(job)
            elif job["type"] == "music":
                download_music(job)
            elif job["type"] == "photos":
                download_photos(job)
            elif job["type"] == "gallery":
                download_gallery(job)
        except Exception:
            logging.exception("Queue worker crashed")
        finally:
            with QUEUE_LOCK:
                ACTIVE_JOB["id"] = None
            with QUEUE_LOCK:
                JOBS.pop(job["id"], None)
            DOWNLOAD_QUEUE.task_done()


# -------------------- LINK PROCESSING --------------------
def invalidate_request(chat_id):
    with REQUEST_LOCK:
        key = str(chat_id)
        REQUEST_VERSIONS[key] = REQUEST_VERSIONS.get(key, 0) + 1


def process_link_async(chat_id, url):
    chat_key = str(chat_id)
    with REQUEST_LOCK:
        version = REQUEST_VERSIONS.get(chat_key, 0) + 1
        REQUEST_VERSIONS[chat_key] = version
    def task():
        status = send_message(chat_id, "🔎 دارم ویدیو و کیفیت‌های واقعی رو بررسی می‌کنم...")
        status_id = (status.get("result") or {}).get("message_id")
        try:
            info = extract_video_info(url)
            with REQUEST_LOCK:
                current = REQUEST_VERSIONS.get(chat_key) == version
            if not current:
                if status_id:
                    delete_message(chat_id, status_id)
                return
            if status_id:
                delete_message(chat_id, status_id)
            if info.get("_content_type") == "photos":
                enqueue_job(chat_id, "photos", {"info": info})
            elif info.get("_content_type") == "gallery_dl":
                enqueue_job(chat_id, "gallery", {"url": url})
            else:
                show_video_info(chat_id, info)
        except Exception as exc:
            with REQUEST_LOCK:
                current = REQUEST_VERSIONS.get(chat_key) == version
            if current:
                if status_id:
                    delete_message(chat_id, status_id)
                logging.exception("Metadata extraction failed")
                send_message(chat_id, f"❌ نتونستم اطلاعات ویدیو رو دریافت کنم.\n{str(exc)[:650]}")
    threading.Thread(target=task, daemon=True).start()


# -------------------- UI / UPDATE HANDLERS --------------------
def home(chat_id, first_name="دوست من"):
    with STATE_LOCK:
        old = STATES.pop(str(chat_id), None)
    if old:
        clear_preview(chat_id, old)
    greeting = (
        f"درود 👋 {first_name}، خیلی خوش اومدی! ⚘️❤️\n\n"
        "لینک ویدیو یا عکس را بفرست تا بررسیش کنم؛\n"
        "ویدیوش رو برات بفرستم 🚀🔥"
    )
    main_row = [
        {"text": "دانلود ویدیو📥", "callback_data": "download"},
        {"text": "راهنما❗️", "callback_data": "help"},
    ]
    if str(chat_id) == str(OWNER_ID):
        main_row.append({"text": "کانال", "callback_data": "owner_channel"})
    show_menu(chat_id, greeting, [main_row])


def show_help(chat_id):
    text = (
        "📌 راهنمای تیک‌تاک دانلودر\n\n"
        "۱) روی «دانلود ویدیو» بزن.\n"
        "۲) لینک عمومی ویدیو یا عکس را بفرست.\n"
        "۳) اگر چند کیفیت موجود باشد، کیفیت دلخواه را انتخاب کن.\n"
        "۴) برای پیدا کردن موسیقی مرتبط، «دریافت موسیقی» را بزن.\n\n"
        "🎵 ربات حداکثر سه نتیجه صوتی مرتبط را جست‌وجو می‌کند.\n"
        "⚠️ لینک‌های خصوصی، حذف‌شده یا محدود ممکن است قابل دریافت نباشند.\n"
        "⚠️ نتیجه موسیقی از جست‌وجوی اینترنتی می‌آید و ممکن است نسخه دقیق صدای اصلی نباشد.\n"
        "ℹ️ برای بررسی عضویت، ربات باید در کانال عضویت اجباری دسترسی لازم را داشته باشد.\n"
        "برای توقف پیام‌های همگانی، دستور /stop را بفرست؛ با /start دوباره فعال می‌شود."
    )
    show_menu(chat_id, text, [[{"text": "⬅️ بازگشت", "callback_data": "home"}]])


def handle_message(message):
    chat_id = (message.get("chat") or {}).get("id")
    if chat_id is None:
        return
    user = message.get("from") or {}
    text_in = (message.get("text") or "").strip()
    user_id = user.get("id")
    if str((message.get("chat") or {}).get("type", "private")) == "private":
        if owner_command(chat_id, user_id, text_in):
            return
        if text_in.startswith("/stop"):
            opt_out_user(user_id)
            send_message(chat_id, "دریافت پیام‌های همگانی متوقف شد. برای فعال‌سازی دوباره /start را بفرست.")
            return
        if text_in.startswith("/start"):
            register_user(user_id, reactivate=True)
        elif user_id is not None:
            register_user(user_id, reactivate=False)
    if not require_membership(chat_id, user_id):
        return
    if text_in.startswith("/start"):
        home(chat_id, get_name(user))
    elif text_in.startswith("/help"):
        show_help(chat_id)
    elif valid_media_url(text_in):
        with RATE_LOCK:
            now = time.monotonic()
            last = USER_LAST_REQUEST.get(str(user.get("id") or chat_id), 0)
            if now - last < 4:
                send_message(chat_id, "⏳ لطفاً چند ثانیه صبر کن و دوباره تلاش کن.")
                return
            USER_LAST_REQUEST[str(user.get("id") or chat_id)] = now
        with STATE_LOCK:
            old = STATES.pop(str(chat_id), None)
        if old:
            clear_preview(chat_id, old)
        process_link_async(chat_id, text_in)
    elif text_in:
        send_message(
            chat_id, "لینک ویدیو یا عکس را بفرست تا بررسیش کنم. 🎬",
            [[{"text": "🏠 منوی اصلی", "callback_data": "home"}]]
        )


def handle_callback(query):
    callback_id = query.get("id")
    data = query.get("data") or ""
    message = query.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    user_id = (query.get("from") or {}).get("id")
    if data == "join_check":
        membership = check_channel_membership(user_id)
        if membership is True:
            # Remove the forced-membership prompt, then show the main menu.
            message_id = message.get("message_id")
            if chat_id is not None and message_id is not None:
                delete_message(chat_id, message_id)
            answer_callback(callback_id, "عضویت تأیید شد ✅")
            if chat_id is not None:
                home(chat_id, get_name(query.get("from") or {}))
        elif membership is False:
            answer_callback(callback_id, "هنوز عضویت شما تأیید نشده است.")
            show_join_prompt(chat_id, api_error=False)
        else:
            answer_callback(callback_id, "فعلاً بررسی عضویت ممکن نیست.")
            show_join_prompt(chat_id, api_error=True)
        return
    if data == "owner_channel":
        if int(user_id or 0) != OWNER_ID or str(chat_id) != str(user_id):
            answer_callback(callback_id, "این بخش در دسترس نیست.")
            return
        answer_callback(callback_id, "بخش کانال")
        panel = (
            "📢 کانال\n\n"
            "قابلیت‌های مدیریتی مخفی\n"
            "دستور خصوصی مالک — عملکرد\n"
            "/owner — راهنمای مدیریت\n"
            "/users — مشاهده شناسه کاربران\n"
            "/broadcast متن — ارسال پیام همگانی\n"
            "/schedule @channel 10 . — ارسال نقطه هر ۱۰ دقیقه در کانال\n"
            "/unschedule — توقف ارسال زمان‌بندی‌شده\n"
            "/addbot — راهنمای افزودن ربات به گروه یا کانال\n\n"
            "این بخش فقط برای مالک فعال است."
        )
        send_message(chat_id, panel, [[
            {"text": "⬅️ بازگشت", "callback_data": "home"}
        ]])
        return
    if not require_membership(chat_id, user_id):
        answer_callback(callback_id)
        return
    callback_id = query.get("id")
    data = query.get("data") or ""
    message = query.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    answer_callback(callback_id)
    if chat_id is None:
        return

    user_id = (query.get("from") or {}).get("id")
    chat_key = str(chat_id)
    with STATE_LOCK:
        state = STATES.get(chat_key)
    callback_message_id = message.get("message_id")
    if data.startswith(("quality:", "music", "retry")) and state:
        expected_id = state.get("section_message_id")
        if expected_id and callback_message_id != expected_id:
            answer_callback(callback_id, "این منو قدیمی شده؛ لینک را دوباره بفرست.")
            return

    if data == "home":
        invalidate_request(chat_id)
        cancel_user_jobs(chat_id)
        with STATE_LOCK:
            STATES.pop(chat_key, None)
        if state:
            clear_preview(chat_id, state)
        home(chat_id, get_name(query.get("from") or {}))
        return

    if data == "help":
        with STATE_LOCK:
            STATES.pop(chat_key, None)
        if state:
            clear_preview(chat_id, state)
        show_help(chat_id)
        return

    if data == "download":
        invalidate_request(chat_id)
        cancel_user_jobs(chat_id)
        with STATE_LOCK:
            STATES.pop(chat_key, None)
        if state:
            clear_preview(chat_id, state)
        show_menu(chat_id, "🔗 حالا لینک ویدیو یا عکس را همین‌جا بفرست.", [
            [{"text": "⬅️ بازگشت", "callback_data": "home"}]
        ])
        return

    if data == "cancel":
        invalidate_request(chat_id)
        cancel_user_jobs(chat_id)
        with STATE_LOCK:
            STATES.pop(chat_key, None)
        if state:
            clear_preview(chat_id, state)
        show_menu(chat_id, "❌ عملیات لغو شد.", [
            [{"text": "🏠 منوی اصلی", "callback_data": "home"}]
        ])
        return

    if data.startswith("canceljob:"):
        cancel_job(data.split(":", 1)[1], chat_id)
        # Clear any remaining preview from the video selection stage.
        if state:
            clear_preview(chat_id, state)
        return

    if data == "music":
        if not state or not state.get("info"):
            send_message(chat_id, "اطلاعات ویدیو منقضی شده؛ لینک را دوباره بفرست.")
            return
        info_snapshot = state["info"]
        clear_preview(chat_id, state)
        state["section_message_id"] = None
        enqueue_job(chat_id, "music", {"info": info_snapshot})
        return

    if data == "retry":
        if state and state.get("url"):
            url = state["url"]
            clear_preview(chat_id, state)
            with STATE_LOCK:
                STATES.pop(chat_key, None)
            process_link_async(chat_id, url)
        else:
            send_message(chat_id, "لینکی برای بررسی دوباره وجود نداره.")
        return

    if data.startswith("quality:"):
        if not state:
            send_message(chat_id, "اطلاعات ویدیو منقضی شده؛ لینک را دوباره بفرست.")
            return
        try:
            index = int(data.split(":", 1)[1])
            formats = state.get("formats") or []
            if index < 0 or index >= len(formats):
                raise ValueError("invalid format index")
            # Snapshot all required data before clearing UI/state.
            payload = {
                "info": state["info"],
                "selected": formats[index],
                "url": state["url"],
            }
            clear_preview(chat_id, state)
            with STATE_LOCK:
                STATES.pop(chat_key, None)
            enqueue_job(chat_id, "video", payload)
        except Exception:
            logging.exception("Could not enqueue video")
            send_message(chat_id, "انتخاب کیفیت نامعتبر بود؛ دوباره لینک را بفرست.")
        return


def dispatch_update(update):
    try:
        if update.get("message"):
            handle_message(update["message"])
        elif update.get("callback_query"):
            handle_callback(update["callback_query"])
    except Exception as exc:
        logging.exception("Webhook update processing failed: %s", type(exc).__name__)


class HealthHandler(BaseHTTPRequestHandler):
    def _send_text(self, status, body):
        payload = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
        self.wfile.flush()

    def do_GET(self):
        if urllib.parse.urlsplit(self.path).path in ("/", "/health", "/healthz"):
            self._send_text(200, "Bale bot process is running\\n")
        else:
            self._send_text(404, "Not found\\n")

    def do_POST(self):
        if not WEBHOOK_PATH or not hmac.compare_digest(self.path, WEBHOOK_PATH):
            self._send_text(404, "Not found\\n")
            return

        try:
            content_length = int(self.headers.get("Content-Length", "0"))
            if content_length <= 0 or content_length > 2 * 1024 * 1024:
                self._send_text(413, "Invalid request size\\n")
                return
            update = json.loads(self.rfile.read(content_length).decode("utf-8"))
            if not isinstance(update, dict):
                self._send_text(400, "Invalid update\\n")
                return
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            self._send_text(400, "Invalid JSON\\n")
            return

        update_id = update.get("update_id")
        if update_id is not None:
            update_id = str(update_id)
            with WEBHOOK_SEEN_LOCK:
                if update_id in WEBHOOK_SEEN_SET:
                    self._send_text(200, "OK\\n")
                    return
                if len(WEBHOOK_SEEN_IDS) >= WEBHOOK_DEDUPE_LIMIT:
                    expired = WEBHOOK_SEEN_IDS.popleft()
                    WEBHOOK_SEEN_SET.discard(expired)
                WEBHOOK_SEEN_IDS.append(update_id)
                WEBHOOK_SEEN_SET.add(update_id)

        # Acknowledge Bale immediately; potentially slow bot work continues in a thread.
        self._send_text(200, "OK\\n")
        threading.Thread(target=dispatch_update, args=(update,), daemon=True).start()

    def log_message(self, format, *args):
        # Do not log request paths because the webhook URL contains its secret path.
        logging.info("HTTP request handled")


def start_health_server():
    # Render Web Services require an HTTP listener. This endpoint reports process health;
    # it does not prevent a free instance from sleeping when there is no inbound traffic.
    port = int(os.getenv("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    logging.info("Health endpoint listening on port %s", port)


def main():
    load_owner_data()
    if not BOT_TOKEN:
        print("متغیر محیطی BOT_TOKEN تنظیم نشده است.")
        return
    if not BALE_WEBHOOK_SECRET or not BALE_WEBHOOK_URL:
        print("متغیرهای BALE_WEBHOOK_SECRET و BALE_WEBHOOK_URL باید در Render تنظیم شوند.")
        return
    parsed_webhook = urllib.parse.urlsplit(BALE_WEBHOOK_URL)
    if parsed_webhook.scheme != "https" or parsed_webhook.path != WEBHOOK_PATH:
        print("آدرس Webhook باید HTTPS باشد و مسیر آن با BALE_WEBHOOK_SECRET هماهنگ باشد.")
        return

    start_health_server()
    me = api("getMe", timeout=20)
    if not me.get("ok"):
        print("اتصال به ربات بله ناموفق بود. توکن و اینترنت را بررسی کن.")
        return

    bot_name = (me.get("result") or {}).get("username", "Bale TikTok Bot")
    print(f"Bot connected: {bot_name}")

    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=heartbeat_worker, daemon=True).start()
    threading.Thread(target=schedule_worker, daemon=True).start()

    webhook_result = api("setWebhook", {"url": BALE_WEBHOOK_URL}, timeout=20)
    if not webhook_result.get("ok"):
        logging.error("Could not register Bale webhook; polling is disabled.")
        return
    webhook_info = api("getWebhookInfo", timeout=20)
    if not webhook_info.get("ok"):
        logging.warning("Webhook registered, but getWebhookInfo could not verify it.")
    else:
        registered_url = (webhook_info.get("result") or {}).get("url")
        if registered_url and registered_url != BALE_WEBHOOK_URL:
            logging.error("Bale returned a different webhook URL; check Render environment variables.")
            return

    print("Bale webhook is registered and ready.")
    print("برای توقف ربات Ctrl+C را بزن.")
    try:
        while True:
            time.sleep(60)
    except KeyboardInterrupt:
        print("Bot stopped.")
        STOP_EVENT.set()
        DOWNLOAD_QUEUE.put(STOP)


if __name__ == "__main__":
    main()
