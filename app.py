"""Flask webhook receiver for the Bale bot. Run with Gunicorn: app:app"""
import logging
import os
import threading
from collections import deque

from flask import Flask, abort, jsonify, request

import bot

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
app = Flask(__name__)

WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
PUBLIC_BASE_URL = os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
if not bot.BOT_TOKEN:
    raise RuntimeError("Set BALE_BOT_TOKEN in Render Environment")
if not WEBHOOK_SECRET or len(WEBHOOK_SECRET) < 24:
    raise RuntimeError("Set WEBHOOK_SECRET to a random string of at least 24 characters")
if not PUBLIC_BASE_URL.startswith("https://"):
    raise RuntimeError("RENDER_EXTERNAL_URL is missing; deploy this app as a Render Web Service")

WEBHOOK_PATH = "/bale/" + WEBHOOK_SECRET
WEBHOOK_URL = PUBLIC_BASE_URL + WEBHOOK_PATH

# A bounded in-memory cache prevents duplicate webhook deliveries in one process.
_seen_ids = set()
_seen_order = deque()
_seen_lock = threading.Lock()


def _has_seen(update_id):
    if update_id is None:
        return False
    with _seen_lock:
        return str(update_id) in _seen_ids


def _mark_seen(update_id):
    if update_id is None:
        return
    key = str(update_id)
    with _seen_lock:
        if key in _seen_ids:
            return
        _seen_ids.add(key)
        _seen_order.append(key)
        while len(_seen_order) > 2000:
            _seen_ids.discard(_seen_order.popleft())


@app.get("/")
def index():
    return jsonify(service="Bale bot webhook", status="running")


@app.get("/healthz")
def health():
    return jsonify(status="ok"), 200


@app.post(WEBHOOK_PATH)
def bale_webhook():
    update = request.get_json(silent=True)
    if not isinstance(update, dict):
        abort(400, description="Expected a JSON update")

    update_id = update.get("update_id")
    if _has_seen(update_id):
        return jsonify(ok=True, duplicate=True), 200

    try:
        if isinstance(update.get("message"), dict):
            bot.handle_message(update["message"])
        elif isinstance(update.get("callback_query"), dict):
            bot.handle_callback(update["callback_query"])
        else:
            logging.info("Ignoring unsupported update type: %s", list(update.keys()))
        _mark_seen(update_id)
        return jsonify(ok=True), 200
    except Exception:
        logging.exception("Webhook update processing failed; asking Bale to retry")
        # Allow Bale to retry failed deliveries.
        return jsonify(ok=False), 500


def register_webhook():
    """Verify token, then register the exact public HTTPS endpoint with Bale."""
    bot.load_owner_data()
    me = bot.api("getMe", timeout=20)
    if not me.get("ok"):
        raise RuntimeError("Bale getMe failed. Check BALE_BOT_TOKEN.")
    result = bot.api("setWebhook", {"url": WEBHOOK_URL}, timeout=30)
    if not result.get("ok") or result.get("result") is not True:
        raise RuntimeError("Bale setWebhook failed: " + str(result.get("description", "unknown error")))
    bot_name = (me.get("result") or {}).get("username", "")
    bot.BOT_USERNAME = str(bot_name).lstrip("@")
    logging.info("Webhook registered successfully for @%s at %s", bot.BOT_USERNAME, PUBLIC_BASE_URL + "/bale/[secret]")


# Registration happens as the Gunicorn app module loads. A failed registration
# fails startup instead of leaving a green but non-responsive Render service.
register_webhook()
