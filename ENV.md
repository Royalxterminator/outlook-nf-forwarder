# Unified email-management configuration

The unified admin flow uses numeric Telegram IDs and `web_<id>` Web IDs. No
additional environment variable is required, but persistent storage must be
configured for both `USER_EMAIL_ASSIGNMENTS` and `WEB_USER_EMAIL_ASSIGNMENTS`.
Web-only accounts do not require a Telegram chat or notification setting.
Cross-backend duplicate detection requires both assignment stores to remain on
the configured persistent storage.

# 🔐 Environment Variables Guide (ENV.md)

This guide explains each variable in `.env` file in detail.

**Quick tip:** Copy `.env.example` to `.env` and fill in the values using this guide.

---

## 📋 Table of Contents

- [Required Variables](#-required-variables)
- [Recommended Variables](#-recommended-variables)
- [Web Admin Variables](#-web-admin-variables)
- [Optional Variables](#-optional-variables)
- [Setup Checklist](#-setup-checklist)

---

## 🔴 Required Variables

These variables are **REQUIRED**. The bot won't work without them!

### `BOT_TOKEN`

**What it is:** Your Telegram Bot's authentication token

**Format:** `123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghij`

**How to get:**
1. Open Telegram
2. Search for **@BotFather**
3. Send `/newbot`
4. Follow the instructions:
   - Give your bot a name (example: "Gmail Forwarding Bot")
   - Give your bot a username (example: "gmail_forward_bot")
5. @BotFather will send you a token - copy it exactly

**Example:**
```env
BOT_TOKEN=987654321:XYZabcdefghijklmnopqrstuvwxyz1234567
```

**Note:** This token is like a password for your bot. Never share it publicly!

---

### `MAILBOX_ENCRYPTION_KEY`

**What it is:** A secret key used to encrypt stored Microsoft OAuth tokens at rest.

**How to generate:**
```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

**Note:** `IMAP_ENCRYPTION_KEY` is accepted as an alias. If it is missing, the
**Configure Outlook** page disables Microsoft sign-in because tokens cannot be
stored securely.

---

### Microsoft OAuth variables

Mailboxes are connected through Microsoft 365 / Outlook OAuth (see
[MICROSOFT_SETUP.md](MICROSOFT_SETUP.md) for the full Entra setup):

| Variable | Example | Notes |
|----------|---------|-------|
| `MICROSOFT_CLIENT_ID` | `xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx` | Entra app registration ID |
| `MICROSOFT_CLIENT_SECRET` | secret **Value** from Entra | Never commit or log this |
| `MICROSOFT_TENANT_ID` | `common` | `common` for personal + M365 accounts |
| `MICROSOFT_REDIRECT_URI` | `https://your-app.up.railway.app/auth/microsoft/callback` | Must match Entra exactly |

```env
MICROSOFT_CLIENT_ID=xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
MICROSOFT_CLIENT_SECRET=your-client-secret-value
MICROSOFT_TENANT_ID=common
MICROSOFT_REDIRECT_URI=https://your-app.up.railway.app/auth/microsoft/callback
```

**Troubleshooting:**
- If the **Configure Outlook** page shows "Microsoft OAuth is not configured",
  one of the variables above (or `MAILBOX_ENCRYPTION_KEY`) is missing.
- The redirect URI must match the Entra registration **exactly** (scheme,
  host, path, no trailing slash).
- `EMAIL_USER` / `EMAIL_PASS` are **no longer used**.

---

### `ADMIN_ID`

**What it is:** Your Telegram user ID (gives you admin access to the bot)

**Format:** Just numbers, example: `123456789`

**How to get:**
1. Open Telegram
2. Search for **@userinfobot**
3. Send any message to it
4. It will reply with your ID in the format: `Your ID: 123456789`
5. Copy the number

**Example:**
```env
ADMIN_ID=987654321
```

**Note:** Only you (with this ID) can use admin commands like `/admin`, `/approve`, `/backup`

---

## 🟠 Recommended Variables

These are **highly recommended** for security and functionality.

### `FLASK_SECRET_KEY`

**What it is:** A secret key that encrypts your web dashboard login sessions

**Why needed:** Without this, anyone could hijack your web dashboard session

**Format:** Long random string of letters and numbers

**How to generate:**

**Windows PowerShell:**
```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

**Mac/Linux Terminal:**
```bash
python3 -c "import secrets; print(secrets.token_hex(32))"
```

This will print something like:
```
a7f3b8c2d9e4f1a6b3c8d7e2f9a4b1c6d3e8f7a2b9c4d1e6f3a8b5c0d7e4
```

**Example:**
```env
FLASK_SECRET_KEY=a7f3b8c2d9e4f1a6b3c8d7e2f9a4b1c6d3e8f7a2b9c4d1e6f3a8b5c0d7e4
```

**⚠️ Important:**
- Generate a NEW one (don't use the example!)
- Keep it secret
- Don't share it
- Use different one for production

---

### `FLASK_PORT`

**What it is:** The port number for the web dashboard

**Format:** A number like `5000`, `8000`, `3000`

**Default:** `5000`

**How to use:**
- Default: `http://localhost:5000`
- Custom: `http://localhost:8000` (if you set port to 8000)

**When to change:**
- If you get error "Address already in use: ('0.0.0.0', 5000)"
- Try: `FLASK_PORT=8000` or `FLASK_PORT=3000`

**Example:**
```env
FLASK_PORT=5000
```

---

## 🔵 Web Admin Variables

These create the first admin account for the web dashboard.

### `WEB_ADMIN_USERNAME`

**What it is:** Username to log into web dashboard

**Format:** Text, no spaces (example: `admin`, `yourname`)

**Default:** `admin`

**Example:**
```env
WEB_ADMIN_USERNAME=admin
```

**Note:** Only used if no web users exist (first time setup)

---

### `WEB_ADMIN_PASSWORD`

**What it is:** Password to log into web dashboard

**Format:** Any text (can have spaces, special characters)

**⚠️ SECURITY WARNING:**
- Change from `admin123` after first login!
- Use something strong: `MySecure@Pass123!`
- Don't use obvious passwords: `password`, `123456`, `admin`

**Example:**
```env
WEB_ADMIN_PASSWORD=MySecure@Pass123!
```

---

### `WEB_ADMIN_TELEGRAM_ID`

**What it is:** Your Telegram ID to send admin notifications (optional)

**Format:** Just numbers, example: `123456789`

**Purpose:** When something important happens, bot sends you a Telegram message

**Leave blank if:** You don't want Telegram notifications

**How to get:** Same as `ADMIN_ID` - message @userinfobot

**Example:**
```env
WEB_ADMIN_TELEGRAM_ID=987654321
```

---

## 🟢 Optional Variables

These are optional and can be left blank to disable features.

### `ADMIN_CHANNEL_ID`

**What it is:** A Telegram channel where the bot sends admin notifications

**Format:** Negative number like `-1001234567890`

**Purpose:**
- Get notifications when users request access
- Broadcast messages to channel
- Archive important messages

**Leave blank to:** Disable channel notifications

**How to get:**

1. **Create a Telegram channel:**
   - Open Telegram
   - Click "+" → "New Channel"
   - Choose name, description
   - Set to "Private" if you want only you to see it

2. **Add your bot to channel:**
   - Go to channel settings
   - Add members
   - Search for your bot name
   - Add it with admin privileges

3. **Find channel ID:**
   - Send any message in the channel
   - Go to @RawDataBot
   - Send `/start`
   - Forward the message from your channel to @RawDataBot
   - It will show your channel ID
   - Format will be: `-1001234567890`

**Example:**
```env
ADMIN_CHANNEL_ID=-1001234567890
```

---

### `PUBLIC_API_URL`

**What it is:** The public URL where your bot is hosted

**Format:** Full URL, example: `https://my-bot.railway.app`

**When needed:**
- You're deploying to Railway, Heroku, etc.
- You want users to access dashboard from outside
- You need to share a public link

**Leave blank if:** Using locally only

**Examples:**

For Railway:
```env
PUBLIC_API_URL=https://gmail-bot-production.up.railway.app
```

For Heroku:
```env
PUBLIC_API_URL=https://my-gmail-bot.herokuapp.com
```

---

### `USE_PREMIUM_EMOJI`

**What it is:** Use fancy emojis in Telegram messages

**Format:** `true` or `false`

**Purpose:**
- `true` = Fancy animated emojis (looks nicer)
- `false` = Basic emojis (compatible everywhere)

**Default:** `false` (works everywhere)

**Example:**
```env
USE_PREMIUM_EMOJI=false
```

---

## ✅ Setup Checklist

Follow this checklist to set up your `.env` file:

```
REQUIRED VARIABLES:
  [ ] BOT_TOKEN
      - Get from @BotFather on Telegram
      - Looks like: 123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ...
      
  [ ] ADMIN_ID
      - Your Telegram user ID from @userinfobot
      - Just numbers: 987654321

MICROSOFT MAILBOX VARIABLES (see MICROSOFT_SETUP.md):
  [ ] MICROSOFT_CLIENT_ID
      - From your Entra app registration
  [ ] MICROSOFT_CLIENT_SECRET
      - Secret Value from Entra (never commit)
  [ ] MICROSOFT_TENANT_ID
      - 'common' works for personal + M365 accounts
  [ ] MICROSOFT_REDIRECT_URI
      - https://your-app.up.railway.app/auth/microsoft/callback
  [ ] MAILBOX_ENCRYPTION_KEY
      - Generate with: python -c "import secrets; print(secrets.token_hex(32))"

RECOMMENDED VARIABLES:
  [ ] FLASK_SECRET_KEY
      - Generate with: python -c "import secrets; print(secrets.token_hex(32))"
      - Don't use the example from .env.example
      
  [ ] FLASK_PORT
      - Default: 5000
      - Change if port 5000 is already in use

WEB ADMIN VARIABLES:
  [ ] WEB_ADMIN_USERNAME
      - Default: admin
      
  [ ] WEB_ADMIN_PASSWORD
      - Change from admin123!
      - Use something strong
      
  [ ] WEB_ADMIN_TELEGRAM_ID (optional)
      - For admin notifications

OPTIONAL VARIABLES:
  [ ] ADMIN_CHANNEL_ID
      - For channel notifications (leave blank if not needed)
      
  [ ] PUBLIC_API_URL
      - For deployed bots (leave blank if local only)
      
  [ ] USE_PREMIUM_EMOJI
      - true or false (default: false)
```

---

## 🔒 Security Tips

1. **Never share `.env` file**
   - It contains secrets
   - Keep it private

2. **Don't commit `.env` to GitHub**
   - Make sure `.gitignore` includes `.env`
   - Use `.env.example` as template instead

3. **Protect Microsoft credentials**
   - Never commit `MICROSOFT_CLIENT_SECRET`
   - Set `MAILBOX_ENCRYPTION_KEY` so OAuth tokens are stored encrypted

4. **Change default web passwords**
   - Don't keep `admin123`
   - Use strong passwords

5. **Keep tokens secret**
   - Don't share BOT_TOKEN
   - Don't share FLASK_SECRET_KEY
   - Don't share ADMIN_ID

---

## ❓ Common Questions

### Q: Do I need all variables?

**A:** No. Only REQUIRED variables are mandatory. RECOMMENDED and OPTIONAL can be left blank.

---

### Q: What if I lose my BOT_TOKEN?

**A:** Message @BotFather `/mybots` and select your bot to see the token again.

---

### Q: Can I change these values later?

**A:** Yes! Just edit `.env` and restart the bot: `python app.py`

---

### Q: A mailbox shows offline / authentication error?

**A:** Open **Configure Outlook** on the web dashboard and click **Test**, or
remove and reconnect the mailbox with **Sign in with Microsoft**. The stored
OAuth tokens are refreshed automatically; if refresh fails, reconnect.

---

### Q: How do I reset my WEB_ADMIN_PASSWORD?

**A:** 
- Stop the bot
- Delete `data/web_users.db`
- Restart bot
- It will reset to default (WEB_ADMIN_PASSWORD value)

---

## 📞 Still Need Help?

- See [README.md](README.md) for general guide
- See [TROUBLESHOOTING.md](TROUBLESHOOTING.md) for common problems
- See [QUICK_START.md](QUICK_START.md) for quick setup

