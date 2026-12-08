# Bale TikTok Downloader

A Python Bale bot for inspecting TikTok links, selecting available video formats, and requesting music recognition.

## Important security note

The original uploaded source contained credentials. They have been removed from this version. Revoke/rotate the exposed Bale bot token and AudD API key, then use the new values only as environment variables. Do not commit `.env` or real credentials to GitHub.

## Deploy to GitHub and Render

1. Create a new **private** GitHub repository (recommended).
2. Upload all files in this folder to the repository root.
3. In Render, choose **New + → Blueprint**, connect the repository, and apply `render.yaml`.
4. In the Render service's **Environment** settings, add:
   - `BOT_TOKEN`: your newly rotated Bale bot token
   - `AUDD_API_TOKEN`: your newly rotated AudD API key (optional for video downloads; required for music recognition)
5. Deploy. Check the service logs and open `/health` on its `onrender.com` address; it should return `{"status":"ok"...}`.

You can also create a Web Service manually using the Dockerfile. The health endpoint listens on Render's `PORT`.

## Free Render limitation

This bot uses long polling (`getUpdates`). Render's free tier does **not** offer free Background Workers, and free Web Services spin down after 15 minutes without inbound HTTP/WebSocket traffic. Therefore this free deployment is suitable for testing, but it is **not guaranteed to stay online** and may stop receiving Bale updates while asleep. For reliable 24/7 polling, use an always-on host/paid worker or redesign the bot around a supported webhook flow.

The local download folder is temporary and can be cleared whenever the free service restarts or redeploys. The bot sends downloaded media before deleting temporary files, so do not treat the instance filesystem as permanent storage.

## Local run

```bash
python -m venv .venv
# activate the virtual environment, then:
pip install -r requirements.txt
# Install FFmpeg separately if you want AudD music recognition.
export BOT_TOKEN='YOUR_NEW_TOKEN'
export AUDD_API_TOKEN='YOUR_NEW_AUDD_KEY'
python bot.py
```
