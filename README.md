# A.G Downloader bot (scoped)

Private, owner-only Telegram bot. Downloads public videos from Facebook,
Instagram and X with a quality choice (144p-1080p, MP3), shows playback
guidance for YouTube links, and rejects every other site.

- Webhook-only (no polling), private chats only.
- Owner binds with a one-time pairing code; everyone else is refused.
- No logins, cookies, proxies, or DRM bypass. Public links only.
- Secrets (BOT_TOKEN, PAIRING_CODE, WEBHOOK_SECRET) are environment
  variables, never stored in this repo.

Deploys as a Docker web service (see Dockerfile). Env: BOT_TOKEN,
PAIRING_CODE, WEBHOOK_SECRET, WEBHOOK_BASE (public service URL),
optional OWNER_ID. Health check: /health.
