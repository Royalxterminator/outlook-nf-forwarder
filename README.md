# 🎬 Netflix Access Web

A **Flask web application + optional Telegram bot** for managing and searching
forwarded Netflix emails. Administrators connect Microsoft 365 / Outlook
mailboxes, map custom domains to each mailbox, and users can look up Netflix
codes / links for any email or domain through a public search page or an
authenticated API.

> **In Simple Terms:** Imagine shared Netflix account emails forwarded into a
> central Outlook mailbox. This app lets you search those emails, extract the
> login/verification codes and links, and hand access out to web users with
> expiry dates — all through a clean web dashboard.

---

## 🎯 What It Does

### For **Visitors (public)**
- Open the site and search any email or domain to fetch codes/links
- No account or login required
- Admins can optionally gate searches behind a single password

### For **Web Users**
- Create an account with a Web ID (see `register`)
- Admins approve the account and assign emails with expiry dates
- View your assigned emails, expiry dates, and renew/request access
- Generate an API key to query your emails from other apps

### For **Admins**
- Manage web users: approve, pause, assign emails, edit expiry, change roles
- Connect **Microsoft 365 / Outlook mailboxes** via OAuth (no passwords stored)
- Map custom domains to mailboxes and route searches correctly
- Toggle search-password protection, change the admin password
- View audit logs and download a full data backup

### For **The System**
- Connects to mailboxes with **Microsoft Graph** (OAuth 2.0, delegated
  permissions: `Mail.Read`, `User.Read`)
- Encrypts stored OAuth tokens with `MAILBOX_ENCRYPTION_KEY`
- Extracts Netflix codes/links from emails (2FA, reset, household, verify
  email, TV login)
- Stores everything in SQLite + JSON on a persistent volume
- Optional **Telegram bot** for the same management flows

---

## 🔌 REST API

Web users can query their assigned emails from another application.

- Base URL = `PUBLIC_API_URL` (e.g. `https://vistaraapex.com`, no trailing `/api`)
- Create a named API key in **Profile** and keep it private
- Authenticate with the recommended Bearer header:

```bash
curl -H "Authorization: Bearer YOUR_API_KEY" \
  https://your-domain.com/api/emails
```

Alternative header: `X-Api-Key: YOUR_API_KEY`.

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/health` | Public health check |
| GET | `/api/emails` | List the authenticated user's assigned emails |
| GET | `/api/permissions` | List the user's enabled categories |
| POST | `/api/fetch` | Fetch assigned email content |

`POST /api/fetch` uses JSON — `email` (one) or `emails` (list), plus `choice`
such as `2FA`, `reset`, `household`, `verify_email`, `verification`,
`tv_login`:

```bash
curl -X POST \
  -H "Authorization: Bearer YOUR_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"email":"shared@example.com","choice":"2FA"}' \
  https://your-domain.com/api/fetch
```

The account needs the matching category permission and an active email
assignment. Responses: `401` invalid/missing key, `403` permissions/assignment
problem, `400` bad request data. Never commit keys to Git, put them in browser
JavaScript, or share them publicly.

---

## 📋 Prerequisites

1. **Python 3.8+** — [python.org](https://www.python.org/downloads/) (check
   "Add Python to PATH" on Windows)
2. **Git** (recommended) — [git-scm.com](https://git-scm.com/)
3. **A Microsoft 365 / Outlook mailbox** (e.g. `inbox@outlook.com`) with the
   domains you want forwarded into it
4. **A Microsoft Entra app registration** for OAuth (see
   [MICROSOFT_SETUP.md](MICROSOFT_SETUP.md))
5. **A Telegram bot token** (optional — only if you want the Telegram bot;
   get it from [@BotFather](https://t.me/botfather))
6. **A hosting service** (optional for 24/7): **Railway** (recommended) —
   [railway.app](https://railway.app), or run on your own computer

---

## 🚀 Quick Start (Local)

### 1. Install dependencies

```bash
pip install -r requirements.txt
```

### 2. Create your `.env`

```bash
cp .env.example .env
```

Then fill in the values (see [ENV.md](ENV.md) for every option). The core set:

```env
FLASK_SECRET_KEY=your-secret-key
WEB_ADMIN_USERNAME=admin
WEB_ADMIN_PASSWORD=strong-password
SESSION_COOKIE_SECURE=false
FLASK_PORT=8000
PUBLIC_API_URL=http://localhost:8000

MICROSOFT_CLIENT_ID=xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
MICROSOFT_CLIENT_SECRET=your-client-secret
MICROSOFT_TENANT_ID=common
MICROSOFT_REDIRECT_URI=http://localhost:8000/auth/microsoft/callback
MAILBOX_ENCRYPTION_KEY=long-random-string
```

Generate secrets with:

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

### 3. Run it

```bash
python app.py
```

Open `http://localhost:8000` — the public **search** page loads immediately.
Sign in at `/login` with your `WEB_ADMIN_USERNAME` / `WEB_ADMIN_PASSWORD` to
manage mailboxes and users.

> Without `BOT_TOKEN`, the app runs in **web-only mode** (the Telegram bot is
> disabled) — this is the default and recommended setup.

---

## 🏗️ Project Structure

```text
app.py                    # Flask app entry point (routes, web dashboard)
Procfile                  # Gunicorn start command (Railway)
requirements.txt          # Python dependencies
.env.example              # Template for environment variables

email_bot/                # Core logic modules
├── config.py             # Env loading, logging, data directory, global state
├── storage.py            # SQLite + JSON persistence, user & assignment storage
├── permissions.py        # Role checks (super admin / sub admin / user)
├── expiry.py             # Expiry dates, renewal, reminders
├── email_fetcher.py      # Search routing to mailboxes + Netflix extraction
├── extractors.py         # Regex extraction of codes/links from emails
├── mailbox_manager.py    # Mailbox CRUD, domain mapping, routing
├── microsoft_auth.py     # Microsoft OAuth sign-in / token refresh
├── microsoft_graph.py    # Microsoft Graph API access (headers, bodies)
├── mailbox_crypto.py     # Encrypted storage of OAuth tokens
├── messages.py           # Telegram message templates
├── api.py                # Public REST API blueprint
├── cache.py              # Search result caching
└── utils.py              # Shared helpers

templates/                # Web page templates (search, login, dashboard, ...)
static/                   # CSS / JavaScript
```

---

## 🌐 Web Dashboard

| Page | Access | Purpose |
|---|---|---|
| `/` (Search) | Public | Fetch codes/links for any email/domain |
| `/login`, `/register` | Public | Sign in / create a web account |
| `/profile` | Logged in | Manage profile + API keys |
| `/dashboard` | Admin | Overview of users, emails, mailbox status |
| `/users` | Admin | Manage web users, roles, permissions, assignments |
| `/emails` | Admin | All assigned emails + bulk actions |
| `/renewals` | Admin | Renewal decisions |
| `/mailboxes` | Admin | **Configure Outlook** — connect mailboxes, map domains |
| `/settings` | Admin | Search-password protection + change admin password |
| `/logs` | Admin | Audit logs |
| `/download-data` | Admin | Download a full data backup |
| `/api-guide` | Logged in | Interactive API documentation |

---

## 🤖 Optional Telegram Bot

Set these variables to enable the Telegram bot alongside the web app:

```env
BOT_TOKEN=123456:ABC...
ADMIN_ID=123456789
ADMIN_CHANNEL_ID=-1001234567890   # optional
```

Without them the app runs web-only. The bot supports the same management
flows (approve/deny users, assign emails, set/rename expiry, sub-admins,
broadcasts, backups) and web accounts are managed from the bot as `web_<id>`
targets.

---

## 🗄️ Data & Persistence

All state is stored in the persistent **data directory** (local folder by
default, or `/data` on Railway):

```text
email_bot.sqlite3             # SQLite database (users, assignments, history)
approved_users.json           # Approved users + permissions
sub_admin_users.json          # Sub-admin IDs
sub_admin_assignments.json    # Which users each sub-admin manages
user_email_assignments.json   # Assigned emails + expiry dates
renewal_decisions.json        # Renewal yes/no decisions
admin_expiry_permissions.json # Per-admin expiry edit permissions
access_log.txt                # Audit / access log
backups/                      # Automatic daily backups (00:00 IST)
```

On Railway this lives on a **persistent volume** mounted at `/data`, so data
survives restarts and redeploys.

---

## 🔐 Security Tips

1. Never commit `.env` or real secrets to Git (`.gitignore` excludes them)
2. Use strong, random `FLASK_SECRET_KEY` and `MAILBOX_ENCRYPTION_KEY`
3. Set `SESSION_COOKIE_SECURE=true` when serving over HTTPS
4. Keep `MICROSOFT_CLIENT_SECRET` private — it is only shown once in Entra
5. Keep API keys private; revoke from **Profile** if exposed
6. Back up data regularly (`/download-data` or the bot's `/backup`)

---

## 🧰 Troubleshooting

- **`ModuleNotFoundError`** → `pip install -r requirements.txt`
- **Mailbox offline / auth failed** → check `MICROSOFT_CLIENT_ID`,
  `MICROSOFT_CLIENT_SECRET`, `MICROSOFT_REDIRECT_URI` (must match Entra
  exactly) and `MAILBOX_ENCRYPTION_KEY`; reconnect the mailbox in
  **Configure Outlook**
- **"No mailbox is configured for this domain."** → map the domain to a
  connected mailbox in **Configure Outlook**
- **Port in use locally** → change `FLASK_PORT` in `.env` (e.g. to `8000`)
- **Data resets on Railway** → make sure a volume is mounted at `/data`
- **502 on Railway** → confirm the app listens on Railway's `PORT` (Gunicorn
  does this automatically) and the Networking/custom-domain port matches

See [TROUBLESHOOTING.md](TROUBLESHOOTING.md) for more.

---

## 📄 Other Documentation

- [DEPLOYMENT.md](DEPLOYMENT.md) — full Railway deployment guide (steps, variables, custom domain)
- [MICROSOFT_SETUP.md](MICROSOFT_SETUP.md) — create the Entra app, permissions, client secret
- [ENV.md](ENV.md) — every environment variable explained
- [QUICK_START.md](QUICK_START.md) — short setup reference