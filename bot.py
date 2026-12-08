# -*- coding: utf-8 -*-
"""
TikTok Downloader for Bale - upgraded build
Install:
    pip install -U requests yt-dlp

Music recognition uses AudD. Set AUDD_API_TOKEN in the environment and install
FFmpeg on the server to extract a short audio sample before recognition.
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
import mimetypes
import difflib
import unicodedata
import subprocess
import tempfile
from pathlib import Path

import requests
import yt_dlp
from flask import Flask, jsonify

# -------------------- CONFIG --------------------
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
# Credentials must be configured as Render environment variables.
AUDD_API_TOKEN = os.getenv("AUDD_API_TOKEN", "").strip()
AUDD_ENDPOINT = "https://api.audd.io/"
BASE_URL = f"https://tapi.bale.ai/bot{BOT_TOKEN}/" if BOT_TOKEN else ""
MAX_UPLOAD_MB = 45
POLL_TIMEOUT = 25
CHANNEL_ID = os.getenv("CHANNEL_ID", "@gallery_tiktok").strip()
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
DOWNLOAD_QUEUE = queue.Queue()
QUEUE_LOCK = threading.Lock()
ACTIVE_JOB = {"id": None}
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "BaleTikTokDownloader/2.0"})
STOP = object()


# -------------------- BALE API --------------------
def api(method, data=None, files=None, timeout=90):
    try:
        response = SESSION.post(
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
        response = SESSION.get(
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
    else:
        method, field = "sendVideo", "video"
        mime = mimetypes.guess_type(path.name)[0] or "video/mp4"
    data = {"chat_id": chat_id, "caption": caption[:1000]}
    if kind != "audio":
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
        return {"ok": False, "description": "ارسال ویدیو/موسیقی ناموفق بود"}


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
    while True:
        time.sleep(HEARTBEAT_INTERVAL_SECONDS)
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


def valid_tiktok_url(url):
    return bool(re.match(
        r"^https?://(?:www\.|vm\.|vt\.)?tiktok\.com/",
        (url or "").strip(), re.IGNORECASE
    ))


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
    state = state or STATES.get(str(chat_id), {})
    for key in ("photo_message_id", "section_message_id"):
        message_id = state.get(key)
        if message_id:
            delete_message(chat_id, message_id)
            state[key] = None


def clear_user_section(chat_id):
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
    if download:
        opts.update({
            "outtmpl": output_template,
            "format": fmt or "best[ext=mp4]/best",
            "continuedl": True,
            "overwrites": True,
        })
    return opts


def extract_video_info(url):
    errors = []
    # Retry a small number of distinct header profiles, not pretend websites.
    for index in range(len(USER_AGENTS)):
        try:
            logging.info("TikTok extraction attempt %d/%d", index + 1, len(USER_AGENTS))
            with yt_dlp.YoutubeDL(make_ydl_options(index)) as ydl:
                info = ydl.extract_info(url, download=False)
            if info and info.get("formats"):
                info["_fallback_profile"] = index
                return info
            errors.append(f"تلاش {index + 1}: کیفیتی پیدا نشد")
        except Exception as exc:
            errors.append(str(exc)[:180])
            logging.warning("TikTok profile %d failed: %s", index + 1, exc)
    raise RuntimeError(
        "دریافت اطلاعات از تیک‌تاک ناموفق بود. ممکن است ویدیو خصوصی، حذف‌شده، "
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
            STATES[chat_key]["photo_message_id"] = photo_id
            menu_result = send_message(chat_id, "👇 کیفیت ویدیو یا دریافت موسیقی رو انتخاب کن:", keyboard)
            STATES[chat_key]["section_message_id"] = (menu_result.get("result") or {}).get("message_id")
            return

    menu_result = send_message(chat_id, caption, keyboard)
    STATES[chat_key]["section_message_id"] = (menu_result.get("result") or {}).get("message_id")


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
    JOBS[job_id] = job
    DOWNLOAD_QUEUE.put(job)
    queue_status(chat_id, status_id, job_id)


def cancel_job(job_id, chat_id):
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
    for job in list(JOBS.values()):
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


def recognize_music_with_audd(info):
    """Download a short TikTok audio sample and identify it with AudD."""
    if not AUDD_API_TOKEN:
        raise RuntimeError(
            "کلید AudD تنظیم نشده است. متغیر محیطی AUDD_API_TOKEN را روی سرور تنظیم کن."
        )

    source_url = info.get("webpage_url") or info.get("original_url")
    if not source_url:
        raise RuntimeError("لینک اصلی ویدئوی TikTok برای شناسایی آهنگ پیدا نشد.")

    # AudD's standard endpoint analyzes up to 12 seconds and accepts files up to 10 MB.
    # FFmpeg is used to make a small audio-only sample from the downloaded TikTok media.
    with tempfile.TemporaryDirectory(prefix="audd_music_") as temp_dir:
        media_template = str(Path(temp_dir) / "source.%(ext)s")
        opts = {
            "quiet": True, "no_warnings": True, "noplaylist": True,
            "socket_timeout": 30, "retries": 2,
            "format": "bestaudio/best", "outtmpl": media_template,
            "cachedir": False,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([source_url])

        media_files = [f for f in Path(temp_dir).glob("source.*") if f.is_file()]
        if not media_files:
            raise RuntimeError("دریافت صدای ویدئو برای شناسایی آهنگ ناموفق بود.")

        sample_path = Path(temp_dir) / "sample.mp3"
        try:
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(media_files[0]), "-t", "12",
                 "-vn", "-ac", "2", "-ar", "44100", "-b:a", "128k", str(sample_path)],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=60,
            )
        except FileNotFoundError:
            raise RuntimeError("برای شناسایی آهنگ با AudD باید FFmpeg روی سرور نصب باشد.")
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            raise RuntimeError("ساخت نمونه صوتی برای AudD ناموفق بود.")

        if not sample_path.exists() or sample_path.stat().st_size == 0:
            raise RuntimeError("نمونه صوتی معتبری برای شناسایی ساخته نشد.")
        if sample_path.stat().st_size > 10 * 1024 * 1024:
            raise RuntimeError("حجم نمونه صوتی از محدودیت ۱۰ مگابایتی AudD بیشتر شد.")

        try:
            with sample_path.open("rb") as audio_file:
                response = requests.post(
                    AUDD_ENDPOINT,
                    data={"api_token": AUDD_API_TOKEN},
                    files={"file": ("sample.mp3", audio_file, "audio/mpeg")},
                    timeout=45,
                )
            response.raise_for_status()
            payload = response.json()
        except requests.RequestException as exc:
            raise RuntimeError("ارتباط با سرویس شناسایی موسیقی AudD ناموفق بود.") from exc
        except ValueError as exc:
            raise RuntimeError("پاسخ AudD قابل خواندن نبود.") from exc

    if payload.get("status") != "success":
        error = payload.get("error") or {}
        code = error.get("error_code", "نامشخص")
        raise RuntimeError(f"AudD درخواست را نپذیرفت (کد {code}). کلید و اعتبار حساب را بررسی کن.")

    result = payload.get("result")
    if not isinstance(result, dict) or not result.get("title"):
        raise RuntimeError("AudD آهنگ مشخصی در صدای این ویدئو تشخیص نداد.")

    track = clean_text(result.get("title"), 120)
    artist = clean_text(result.get("artist"), 90)
    logging.info("AudD successfully identified a track")
    return track, artist


def search_music_results(info):
    # Identify the actual audio first; do not infer a song from TikTok's video title.
    track, artist = recognize_music_with_audd(info)
    query = " ".join(part for part in (track, artist) if part).strip()
    search_query = f'"{track}" {artist}'.strip()
    logging.info("Searching YouTube for the track identified by AudD")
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

    if not ranked:
        raise RuntimeError("AudD آهنگ را شناسایی کرد، اما نسخه قابل دریافت آن پیدا نشد.")
    ranked.sort(key=lambda pair: pair[0], reverse=True)
    best_score, best_item = ranked[0]
    minimum_score = 0.48 if artist else 0.58
    if best_score < minimum_score:
        raise RuntimeError("آهنگ شناسایی شد، اما نتیجه قابل دریافت تطابق کافی نداشت.")
    return [best_item], query, track, artist


def download_music_item(job, item, index, query, track, artist):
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
            "🎵 نتیجه ۱ از ۱\n"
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
                     "🔎 در حال شناسایی صدای ویدئو با AudD و یافتن یک نتیجه دقیق...")
        results, query, track, artist = search_music_results(info)
        if is_cancelled(job):
            edit_message(chat_id, status_id, "❌ درخواست دریافت موسیقی لغو شد.")
            return
        item = results[0]
        edit_message(chat_id, status_id,
                     f"🎵 آهنگ شناسایی‌شده: {track[:100]}\n"
                     "⏳ در حال دریافت یک نتیجه... ")
        user_ok, error = download_music_item(job, item, 1, query, track, artist)
        if is_cancelled(job):
            edit_message(chat_id, status_id, "❌ دریافت موسیقی لغو شد.")
        elif user_ok:
            edit_message(chat_id, status_id, "✅ یک نتیجه موسیقی برای شما ارسال شد. ❤️")
        else:
            logging.warning("Single music result could not be delivered: %s", error or "unknown")
            edit_message(chat_id, status_id,
                         "❌ دریافت یا ارسال موسیقی ناموفق بود. لطفاً کمی بعد دوباره تلاش کن.")
    except Exception as exc:
        logging.exception("Music search failed")
        edit_message(chat_id, status_id,
                     f"❌ آهنگ دقیق با اطمینان پیدا نشد یا دریافت آن ناموفق بود.\n{str(exc)[:350]}")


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
        except Exception:
            logging.exception("Queue worker crashed")
        finally:
            with QUEUE_LOCK:
                ACTIVE_JOB["id"] = None
            JOBS.pop(job["id"], None)
            DOWNLOAD_QUEUE.task_done()


# -------------------- LINK PROCESSING --------------------
def process_link_async(chat_id, url):
    def task():
        status = send_message(chat_id, "🔎 دارم ویدیو و کیفیت‌های واقعی رو بررسی می‌کنم...")
        status_id = (status.get("result") or {}).get("message_id")
        try:
            info = extract_video_info(url)
            if status_id:
                delete_message(chat_id, status_id)
            show_video_info(chat_id, info)
        except Exception as exc:
            if status_id:
                delete_message(chat_id, status_id)
            logging.exception("Metadata extraction failed")
            send_message(chat_id, f"❌ نتونستم اطلاعات ویدیو رو دریافت کنم.\n{str(exc)[:650]}")
    threading.Thread(target=task, daemon=True).start()


# -------------------- UI / UPDATE HANDLERS --------------------
def home(chat_id, first_name="دوست من"):
    old = STATES.pop(str(chat_id), None)
    if old:
        clear_preview(chat_id, old)
    greeting = (
        f"درود 👋 {first_name}، خیلی خوش اومدی! ⚘️❤️\n\n"
        "لینک ویدیوی TikTok رو بفرست تا بررسیش کنم؛\n"
        "ویدیوش رو برات بفرستم 🚀🔥"
    )
    show_menu(chat_id, greeting, [[
        {"text": "دانلود ویدیو📥", "callback_data": "download"},
        {"text": "راهنما❗️", "callback_data": "help"},
    ]])


def show_help(chat_id):
    text = (
        "📌 راهنمای تیک‌تاک دانلودر\n\n"
        "۱) روی «دانلود ویدیو» بزن.\n"
        "۲) لینک عمومی ویدیو را بفرست.\n"
        "۳) کیفیت دلخواه را انتخاب کن تا دانلود شود.\n"
        "۴) برای پیدا کردن موسیقی مرتبط، «دریافت موسیقی» را بزن.\n\n"
        "🎵 ربات حداکثر سه نتیجه صوتی مرتبط را جست‌وجو می‌کند.\n"
        "⚠️ ویدیوهای خصوصی، حذف‌شده یا محدود ممکن است قابل دریافت نباشند.\n"
        "⚠️ نتیجه موسیقی از جست‌وجوی اینترنتی می‌آید و ممکن است نسخه دقیق صدای اصلی نباشد.\n"
        "ℹ️ برای بررسی عضویت، ربات باید در کانال عضویت اجباری دسترسی لازم را داشته باشد."
    )
    show_menu(chat_id, text, [[{"text": "⬅️ بازگشت", "callback_data": "home"}]])


def handle_message(message):
    chat_id = (message.get("chat") or {}).get("id")
    if chat_id is None:
        return
    user = message.get("from") or {}
    if not require_membership(chat_id, user.get("id")):
        return
    text_in = (message.get("text") or "").strip()
    if text_in.startswith("/start"):
        home(chat_id, get_name(user))
    elif text_in.startswith("/help"):
        show_help(chat_id)
    elif valid_tiktok_url(text_in):
        # Remove previous preview/section before starting a new link workflow.
        old = STATES.pop(str(chat_id), None)
        if old:
            clear_preview(chat_id, old)
        process_link_async(chat_id, text_in)
    elif text_in:
        send_message(
            chat_id, "لینک ویدیوی TikTok رو بفرست تا بررسیش کنم. 🎬",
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
    state = STATES.get(chat_key)

    if data == "home":
        cancel_user_jobs(chat_id)
        STATES.pop(chat_key, None)
        if state:
            clear_preview(chat_id, state)
        home(chat_id, get_name(query.get("from") or {}))
        return

    if data == "help":
        STATES.pop(chat_key, None)
        if state:
            clear_preview(chat_id, state)
        show_help(chat_id)
        return

    if data == "download":
        cancel_user_jobs(chat_id)
        STATES.pop(chat_key, None)
        if state:
            clear_preview(chat_id, state)
        show_menu(chat_id, "🔗 حالا لینک ویدیوی TikTok رو همین‌جا بفرست.", [
            [{"text": "⬅️ بازگشت", "callback_data": "home"}]
        ])
        return

    if data == "cancel":
        cancel_user_jobs(chat_id)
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
            STATES.pop(chat_key, None)
            enqueue_job(chat_id, "video", payload)
        except Exception:
            logging.exception("Could not enqueue video")
            send_message(chat_id, "انتخاب کیفیت نامعتبر بود؛ دوباره لینک را بفرست.")
        return


# Render free Web Services require an HTTP listener. This endpoint is only a health check;
# it does not prevent Render's documented idle spin-down.
health_app = Flask(__name__)

@health_app.get("/")
@health_app.get("/health")
def health():
    return jsonify({"status": "ok", "service": "bale-tiktok-bot"}), 200


def start_health_server():
    port = int(os.getenv("PORT", "10000"))
    health_app.run(host="0.0.0.0", port=port, threaded=True, use_reloader=False)


def main():
    threading.Thread(target=start_health_server, daemon=True).start()
    if not BOT_TOKEN:
        print("BOT_TOKEN تنظیم نشده است.")
        return
    me = api("getMe", timeout=20)
    if not me.get("ok"):
        print("اتصال به ربات بله ناموفق بود. توکن و اینترنت را بررسی کن.")
        return

    bot_name = (me.get("result") or {}).get("username", "Bale TikTok Bot")
    print(f"Bot connected: {bot_name}")
    print("برای توقف ربات Ctrl+C را بزن.")

    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=heartbeat_worker, daemon=True).start()
    offset = 0
    while True:
        try:
            updates = get_updates(offset)
            for update in updates:
                offset = max(offset, update.get("update_id", 0) + 1)
                if update.get("message"):
                    handle_message(update["message"])
                elif update.get("callback_query"):
                    handle_callback(update["callback_query"])
        except KeyboardInterrupt:
            print("Bot stopped.")
            break
        except Exception as exc:
            logging.error("Main loop error: %s", type(exc).__name__)
            time.sleep(3)


if __name__ == "__main__":
    main()
