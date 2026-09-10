# 🚀 Deployment Guide — Netflix Access Web on Railway

This guide covers deploying **Netflix Access Web** to **Railway** (recommended,
$5/month free credit for new users), including environment variables, persistent
storage, a custom domain, and the fixes for common "Application failed to
respond" / 502 errors.

---

## 🏗️ Runtime Overview

- **Server:** Gunicorn (production WSGI) via the `Procfile`
- **Entry point:** `app:app` — the Flask app in `app.py`
- **Port:** Gunicorn binds to Railway's `$PORT` automatically
- **Data:** SQLite + JSON on a persistent volume mounted at `/data`
- **Mode:** web-only by default; add `BOT_TOKEN`/`ADMIN_ID` for the Telegram bot

---

## 📋 Prerequisites

1. **Git** installed and configured
2. A **GitHub** account and an empty repository
3. Your **Microsoft Entra app registration** values (see
   [MICROSOFT_SETUP.md](MICROSOFT_SETUP.md)) — required for mailbox login
4. Credentials ready: `FLASK_SECRET_KEY`, `MAILBOX_ENCRYPTION_KEY`,
   `WEB_ADMIN_USERNAME`, `WEB_ADMIN_PASSWORD`

---

## Step 1 — Push the Code to GitHub

```bash
git init
git add .
git commit -m "Initial commit"
git branch -M main
git remote add origin https://github.com/YOUR_USERNAME/REPO.git
git push -u origin main
```

`.env`, SQLite files, and secrets are already ignored via `.gitignore`.

---

## Step 2 — Create the Railway Service

1. Go to [railway.app](https://railway.app) and sign in with GitHub
2. **New Project → Deploy from GitHub repo** → select your repo
3. Railway auto-detects Python, installs `requirements.txt`, and runs the
   `Procfile`:

   ```text
   web: gunicorn app:app --workers 2 --threads 4 --timeout 120 --bind 0.0.0.0:${PORT:-8000}
   ```

   This makes Gunicorn bind to Railway's `PORT` automatically — do **not** use
   Flask's development server for production.

---

## Step 3 — Generate a Public Domain

1. Open the service → **Settings → Networking**
2. Click **Generate Domain** → you get e.g.
   `https://outlook-nf-forwarder-production.up.railway.app`
3. Note the exact URL — you'll use it for `PUBLIC_API_URL` and
   `MICROSOFT_REDIRECT_URI`.

---

## Step 4 — Add Environment Variables

Open **Variables** → **+ Add Variable**. These are required:

| Variable | Value |
|---|---|
| `FLASK_SECRET_KEY` | long random string — `python -c "import secrets; print(secrets.token_hex(32))"` |
| `WEB_ADMIN_USERNAME` | e.g. `admin` |
| `WEB_ADMIN_PASSWORD` | strong unique password |
| `MAILBOX_ENCRYPTION_KEY` | long random string (32+ chars) — encrypts OAuth tokens |
| `SESSION_COOKIE_SECURE` | `true` (Railway serves HTTPS) |
| `PUBLIC_API_URL` | `https://your-app.up.railway.app` (your Railway URL or custom domain) |
| `RAILWAY_VOLUME_MOUNT_PATH` | `/data` (must match the volume mount path) |

Required for Outlook / Microsoft mailbox login:

| Variable | Value |
|---|---|
| `MICROSOFT_CLIENT_ID` | Application (client) ID from your Entra app registration |
| `MICROSOFT_CLIENT_SECRET` | Client secret **Value** from Entra (shown only once) |
| `MICROSOFT_TENANT_ID` | `common` |
| `MICROSOFT_REDIRECT_URI` | `https://your-app.up.railway.app/auth/microsoft/callback` — must **exactly** match the URI registered in Entra |

Optional:

| Variable | Value |
|---|---|
| `BOT_TOKEN` | Telegram bot token (from @BotFather) — enables the Telegram bot |
| `ADMIN_ID` | Your numeric Telegram user ID |
| `ADMIN_CHANNEL_ID` | Telegram channel ID for notifications (optional) |
| `MAX_EMAILS_PER_MESSAGE` | `20` |
| `MAX_ADMIN_EMAILS_PER_MESSAGE` | `500` |
| `CACHE_TTL` | `300` |
| `USE_PREMIUM_EMOJI` / `USE_PREMIUM_INLINE_BUTTONS` | `false` |

> Do **not** set `PORT` — Railway sets it automatically and Gunicorn binds to
> it. The port shown in **Networking** must equal the app's `PORT` (see the
> troubleshooting section below).

You can promote variables to **shared variables** (Project Settings) so
multiple services stay in sync.

---

## Step 5 — Add Persistent Storage

The app must persist its SQLite database and JSON state, otherwise everything
resets on every restart.

1. Open the service → **Settings → Volumes → Add Volume**
2. **Mount path:** `/data` (this must equal `RAILWAY_VOLUME_MOUNT_PATH`)
3. **Size:** 1 GB (enough for this workload)

After deploy, the logs should show:

```text
SQLite database ready at: /data/email_bot.sqlite3
Data directory is writable and configured at: /data
```

---

## Step 6 — Deploy & Verify

1. The service builds automatically. Open **Deployments → View Logs** and
   confirm Gunicorn started:

   ```text
   [INFO] Starting gunicorn 26.2.0
   [INFO] Listening at: http://0.0.0.0:8080
   [INFO] Booting worker with pid: 2
   ```

2. Open your Railway URL → the public **search** page should load.
3. Log in at `/login` with `WEB_ADMIN_USERNAME` / `WEB_ADMIN_PASSWORD`.
4. In **Configure Outlook** (`/mailboxes`), click **Sign in with Microsoft** to
   connect a mailbox, then map your custom domains to it.

---

## Step 7 — Custom Domain (e.g. `vistaraapex.com`)

1. Railway → **Settings → Networking → Custom Domain** → add your domain
2. Railway shows the target and DNS records. At your DNS provider add:

   | Type | Host | Value |
   |---|---|---|
   | `CNAME` | `@` (root) | `your-app.up.railway.app` |
   | `CNAME` | `www` | `your-app.up.railway.app` |

   If the provider doesn't support root CNAMEs, use Cloudflare (CNAME
   flattening) or the A records Railway displays.
3. Railway auto-issues an SSL certificate once DNS propagates.
4. Update the variables to use the custom domain and redeploy:
   - `PUBLIC_API_URL=https://vistaraapex.com`
   - `MICROSOFT_REDIRECT_URI=https://vistaraapex.com/auth/microsoft/callback`
5. Add the same redirect URI in **Entra → App registration → Authentication**.
6. Make sure the custom domain's target port matches the app's `PORT` (usually
   `8080` — see troubleshooting).

---

## 🔄 Updating the App

Railway auto-redeploys on every push to `main`:

```bash
git add .
git commit -m "Your change"
git push origin main
```

---

## 🚨 Troubleshooting

### "Application failed to respond" / 502 Bad Gateway

- **Port mismatch (most common):** the app binds to Railway's `PORT` (check
  logs — usually `8080`), but the Networking/custom-domain port is set to
  something else (e.g. `8067`). Make the Networking target port **equal** the
  app's `PORT`.
- **Development server:** ensure the start command / Procfile uses Gunicorn
  (not `python app.py`). The Flask dev server is single-threaded and times out
  behind Railway's proxy. Check the log for `Starting gunicorn`.
- **Old build:** if the log still shows "This is a development server", Railway
  is running old code. Deploy from the latest commit on `main` (Deploy →
  repository → latest commit).
- **Custom domain not live yet:** DNS can take minutes/hours to propagate.
  Test the Railway `*.up.railway.app` URL first — if it loads, the app is fine
  and only the domain/DNS needs attention.

### Build failed

- Check the build log for errors.
- Verify `requirements.txt` is at the repo root.
- Run `python -m py_compile app.py` locally to catch syntax errors.

### Data resets on every deploy

- The volume is missing or the mount path doesn't match
  `RAILWAY_VOLUME_MOUNT_PATH=/data`.

### Mailbox sign-in fails after deploy

- `MICROSOFT_REDIRECT_URI` must exactly match the Entra redirect URI
  (including `https`, no trailing slash, correct domain).
- All of `MICROSOFT_CLIENT_ID`, `MICROSOFT_CLIENT_SECRET`,
  `MICROSOFT_REDIRECT_URI`, and `MAILBOX_ENCRYPTION_KEY` must be set.

---

## 💰 Cost

| Service | Free tier |
|---|---|
| **Railway** | $5/month credit (paid plans start ~$5/month) |

---

## ✅ Production Checklist

- [ ] `WEB_ADMIN_PASSWORD` is strong and unique
- [ ] Random `FLASK_SECRET_KEY` and `MAILBOX_ENCRYPTION_KEY`
- [ ] `SESSION_COOKIE_SECURE=true`
- [ ] Volume mounted at `/data`
- [ ] `PUBLIC_API_URL` and `MICROSOFT_REDIRECT_URI` use the final domain
- [ ] Entra redirect URI matches `MICROSOFT_REDIRECT_URI`
- [ ] Gunicorn confirmed in logs (`Starting gunicorn`, `Listening at`)
- [ ] Networking port matches the app's `PORT`
- [ ] `.env` is never committed (check `.gitignore`)
- [ ] Connected a mailbox in **Configure Outlook** and mapped domains