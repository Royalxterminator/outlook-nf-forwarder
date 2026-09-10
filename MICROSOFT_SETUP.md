# Microsoft 365 / Outlook Mailbox Setup

This app now connects to mailboxes through **Microsoft 365 / Outlook** using
**Microsoft OAuth 2.0** (Authorization Code flow) and **Microsoft Graph**.
The old single-account Gmail/IMAP system (`EMAIL_USER` / `EMAIL_PASS`) has been
removed.

You can connect **multiple** Outlook mailboxes, map your **custom domains** to
each mailbox, and search by exact email, by domain, or by the mailbox itself.

---

## 1. Create the Microsoft Entra (Azure AD) app registration

1. Go to the [Azure portal](https://portal.azure.com) → **Microsoft Entra ID**
   (Azure Active Directory).
2. **App registrations** → **New registration**.
3. **Name**: anything, e.g. `Netflix Bot Mailbox`.
4. **Supported account types**: choose
   - **Accounts in any organizational directory and personal Microsoft accounts**
     (recommended if you use `inbox@outlook.com` personal accounts), **or**
   - **Accounts in any organizational directory** (Microsoft 365 work/school
     accounts only).
5. **Redirect URI**: set the **Web** platform and enter exactly:
   ```
   https://<your-railway-domain>.up.railway.app/auth/microsoft/callback
   ```
   Replace `<your-railway-domain>` with your actual Railway public domain.
   For local testing you may add `http://localhost:5000/auth/microsoft/callback`.
6. Click **Register**.

### API permissions

1. In the app registration → **API permissions** → **Add a permission**.
2. Choose **Microsoft Graph** → **Delegated permissions**.
3. Add these **delegated** (not application) permissions:
   - `Mail.Read` — read mail in the signed-in mailbox
   - `User.Read` — read the signed-in user's profile (to get the mailbox email)
   - `offline_access` — allows token refresh (this is granted automatically,
     no extra permission entry needed in the portal)
4. Click **Add permissions**.
   - These are **delegated** permissions: the app acts on behalf of the
     signed-in administrator, and it **never asks for a password**.

### Client secret

1. App registration → **Certificates & secrets** → **Client secrets** → **New client secret**.
2. Give it a name (e.g. `railway`) and an expiry. Copy the **Value** immediately —
   it is shown only once.

---

## 2. Environment variables (Railway)

Add these to your Railway service **Variables**. Never commit the secret.

| Variable | Example value | Notes |
|----------|---------------|-------|
| `BOT_TOKEN` | `123456:ABC...` | Your Telegram bot token (unchanged) |
| `ADMIN_ID` | `123456789` | Your Telegram user ID (unchanged) |
| `FLASK_SECRET_KEY` | long random string | Web session signing (unchanged) |
| `WEB_ADMIN_USERNAME` | `admin` | Web admin login (unchanged) |
| `WEB_ADMIN_PASSWORD` | strong password | Web admin login (unchanged) |
| `MAILBOX_ENCRYPTION_KEY` | long random string (32+ chars) | Encrypts stored OAuth tokens |
| `MICROSOFT_CLIENT_ID` | `xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx` | From Entra app registration |
| `MICROSOFT_CLIENT_SECRET` | the secret **Value** you copied | From Entra (never commit/log) |
| `MICROSOFT_TENANT_ID` | `common` | `common` for personal + M365 accounts |
| `MICROSOFT_REDIRECT_URI` | `https://your-app.up.railway.app/auth/microsoft/callback` | Must match Entra exactly |
| `RAILWAY_VOLUME_MOUNT_PATH` | `/data` | SQLite persistence (keep as-is) |

Notes:

- `EMAIL_USER` and `EMAIL_PASS` are **no longer required or used**.
- `MAILBOX_ENCRYPTION_KEY` can be any long random string. `IMAP_ENCRYPTION_KEY`
  is accepted as an alias if you already used it.
- If any of `MICROSOFT_CLIENT_ID`, `MICROSOFT_CLIENT_SECRET`,
  `MICROSOFT_REDIRECT_URI` or `MAILBOX_ENCRYPTION_KEY` are missing, the
  **Configure Outlook** page shows **"Microsoft OAuth is not configured."**
  and sign-in is disabled — the app still boots.

---

## 3. Connect a mailbox

1. Log in to the web dashboard as an admin.
2. Open **Configure Outlook** (sidebar → item 09).
3. Click **Sign in with Microsoft**.
4. Sign in on Microsoft's own page and approve the requested permissions
   (the app never sees your password).
5. You are returned to **Configure Outlook** and the mailbox appears as
   **● Online**.
6. **Add domains** to the mailbox (e.g. `domain1.com`, `domain2.com`) using the
   field on each mailbox card.
7. Repeat for every mailbox. A domain can only be mapped to **one** mailbox;
   duplicates are rejected with a clear error.

---

## 4. How searches are routed

| You search | What happens |
|------------|--------------|
| `123@domain2.com` | Domain `domain2.com` is resolved to its mapped mailbox; only **that** mailbox is searched, and only messages whose **original recipient** is exactly `123@domain2.com` are returned |
| `domain2.com` | The mailbox mapped to `domain2.com` is searched; every Netflix message whose original recipient is on `domain2.com` is returned |
| `inbox@outlook.com` | That **configured mailbox** is searched directly (no domain mapping needed) |
| `999@unknown.com` | Returns **"No mailbox is configured for this domain."** |

Forwarded mail is attributed to its original recipient by inspecting the
forwarding headers (`To`, `Delivered-To`, `X-Original-To`, `Envelope-To`,
`X-Envelope-To`, `X-Delivered-To`, `X-Forwarded-To`, `Original-Recipient`,
`Reply-To`). If the original recipient cannot be determined, the app returns
**"No matching email found."** instead of a wrong/latest code.

---

## 5. Railway deployment

1. Push the project to GitHub and create a Railway service from the repo.
2. Add the environment variables from the table above.
3. The existing `Procfile` (`worker: python app.py`) is unchanged.
4. Attach a **Volume** mounted at `RAILWAY_VOLUME_MOUNT_PATH=/data` so the
   SQLite database persists (unchanged behavior).
5. Deploy. Then open **Configure Outlook** and connect your mailboxes.

---

## 6. Testing checklist

1. `inbox@outlook.com` connected, `domain2.com` mapped. A Netflix email is sent
   to `123@domain2.com` and forwarded into `inbox@outlook.com`.
   Search `123@domain2.com` → returns the exact code for `123@domain2.com`.
2. Search `domain2.com` → returns the Netflix emails for that domain only.
3. A Netflix email delivered directly to `inbox@outlook.com`; search
   `inbox@outlook.com` → returns it (no mapping required).
4. Two mailboxes (`inboxA@outlook.com` → `domain1.com`, `inboxB@outlook.com` →
   `domain2.com`): search `123@domain1.com` queries only A, `123@domain2.com`
   queries only B.
5. Search `999@domain-does-not-exist.com` → **"No mailbox is configured for
   this domain."**
6. Two messages `111@domain2.com` and `222@domain2.com`: search
   `222@domain2.com` returns only the code for `222@domain2.com`.

---

## 7. OAuth redirect URI

```
https://<your-railway-domain>.up.railway.app/auth/microsoft/callback
```

- Must be registered in Entra as a **Web** redirect URI.
- Must equal `MICROSOFT_REDIRECT_URI` exactly (including `https`, no trailing slash).
- Use `https` in production.

## 8. Required Microsoft API permissions (delegated)

- `Mail.Read`
- `User.Read`
- `offline_access` (granted automatically for token refresh)