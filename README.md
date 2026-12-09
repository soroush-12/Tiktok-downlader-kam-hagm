# TikTok Downloader for Bale — Render deployment

This package keeps the original bot features and adds deployment configuration for GitHub and Render.
The Python bot remains a long-polling Bale bot; a small HTTP `/health` endpoint is included because Render web services require an HTTP listener.

## Security first

The source file originally contained a bot token. It has been removed from the prepared source and replaced with the `BOT_TOKEN` environment variable. **Revoke the exposed token and issue a new one before deploying.** Never commit a real token, `.env`, or `bot_private_data.json` to GitHub.

## Files

- `tiktok_downloader_bale_upgraded.py` — original bot source with environment-based configuration and Render health endpoint.
- `requirements.txt` — Python dependencies, including optional fallback download engines.
- `render.yaml` — Render Blueprint for a Python web service.
- `.gitignore` — excludes secrets, runtime data, and downloads.
- `.env.example` — names of configurable environment variables; contains no real token.

## Deploy to GitHub

1. Create a new **private** GitHub repository (recommended).
2. Upload all files in this folder, keeping the filenames and folder structure.
3. Confirm that `.env`, real tokens, `bot_private_data.json`, and downloaded media are not committed.

## Deploy to Render

1. Create a Render account and choose **New → Blueprint**.
2. Connect the GitHub repository containing these files.
3. Review the `render.yaml` service and create it.
4. In the Render service's **Environment** settings, set:
   - `BOT_TOKEN`: the newly generated Bale bot token (required)
   - `OWNER_ID`: the numeric owner ID (default shown in `.env.example`; change if needed)
   - Check `CHANNEL_ID`, `JOIN_CHANNEL`, `JOIN_CHANNEL_URL`, and `HEARTBEAT_CHANNEL_ID` against your actual channels.
5. Deploy and inspect the service logs. A successful startup should log `Bot connected: ...`.
6. Visit `https://YOUR-SERVICE.onrender.com/health`; it should return `ok`.

## Free-tier limitations

Render's free web service can spin down after inactivity and has limited monthly usage. This project uses long polling in the same process, so **free hosting is not guaranteed to keep the bot online continuously**. A sleeping/restarting service can temporarily stop bot responses. For reliable 24/7 operation, use an always-on worker/instance on a suitable plan or another host that supports persistent background processes. Do not rely on an external ping as a guarantee of uptime.

The filesystem on a free instance is ephemeral. `bot_private_data.json` and downloaded temporary files may be lost when the service restarts or redeploys. The bot's runtime downloads are temporary by design; persistent owner data would need external storage if it must survive restarts.

## Local run

Python 3.11+ is recommended.

```bash
python -m venv .venv
# Windows: .venv\\Scripts\\activate
# Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
# Set BOT_TOKEN in your shell or load values from a local .env using your own environment manager.
python tiktok_downloader_bale_upgraded.py
```

FFmpeg is optional for some yt-dlp formats and merging separate audio/video streams. If a selected format requires merging, install FFmpeg in the runtime image/environment.
