# A.G Downloader bot (scoped)

Public Telegram bot. Downloads public videos from Facebook,
Instagram and X with a quality choice (all real qualities of the video, plus MP3), shows playback
guidance for YouTube links, and rejects every other site.

- Webhook-only (no polling), private chats only.
- No logins, cookies, proxies, or DRM bypass. Public links only.
- Secrets (BOT_TOKEN, WEBHOOK_SECRET) are environment
  variables, never stored in this repo.

Deploys as a Docker web service (see Dockerfile). Env: BOT_TOKEN,
PAIRING_CODE, WEBHOOK_SECRET, WEBHOOK_BASE (public service URL),
optional OWNER_ID. Health check: /health.
