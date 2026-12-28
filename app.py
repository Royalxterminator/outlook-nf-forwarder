import os
import sqlite3
import hashlib
import secrets
import re
import threading
import json
from functools import wraps
from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify
from datetime import datetime, timedelta
from werkzeug.security import generate_password_hash, check_password_hash

# Import bot modules
from email_bot import storage, expiry, permissions, email_fetcher, utils, extractors
from email_bot import mailbox_manager, microsoft_auth, microsoft_graph, mailbox_crypto, hold_monitor, hold_rules
from email_bot import reset_csv_bot
from email_bot.config import DATA_DIR, logger, IST, UTC, DATE_FORMAT, ADMIN_ID, SQLITE_DB_PATH
from email_bot.api import api_bp, init_api
from email_bot.utils import log_user_access, notify_main_admin

# ---------------------- Flask Setup ----------------------
app = Flask(__name__)
app.secret_key = os.environ.get('FLASK_SECRET_KEY') or secrets.token_hex(32)
if not os.environ.get('FLASK_SECRET_KEY'):
    logger.warning('FLASK_SECRET_KEY is not configured; sessions will reset on restart.')
secure_cookie = os.environ.get('SESSION_COOKIE_SECURE', '').strip().lower() in {'1', 'true', 'yes', 'on'}
app.config['SESSION_COOKIE_SECURE'] = secure_cookie
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_PERMANENT'] = True
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=30)

# ---------------------- Register API Blueprint ----------------------
runtime_ctx = {
    'get_user_assigned_emails_with_expired': storage.get_user_assigned_emails_with_expired,
    'get_user_email_expiry': storage.get_user_email_expiry,
    'is_user_email_expired': expiry.is_user_email_expired,
    'get_user_permissions': permissions.get_user_permissions,
    'can_user_access_email': permissions.can_user_access_email,
    'fetch_emails_concurrently': email_fetcher.fetch_emails_concurrently,
    'validate_api_token': storage.validate_any_token,
    'log_user_access': log_user_access,
    'get_web_user_permissions': storage.get_web_user_permissions,
    'user_email_assignments': storage.USER_EMAIL_ASSIGNMENTS,
}
init_api(runtime_ctx)
app.register_blueprint(api_bp)

# ---------------------- Web Users DB ----------------------
WEB_DB_PATH = SQLITE_DB_PATH

def normalize_telegram_id(value):
    if value is None or str(value).strip() == '':
        return None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None

def init_web_db():
    storage.init_sqlite_database()
    mailbox_manager.init_mailbox_schema()
    with sqlite3.connect(WEB_DB_PATH) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT OR IGNORE INTO app_settings(key, value) VALUES ('search_protection_enabled', '0')")
        conn.execute("INSERT OR IGNORE INTO app_settings(key, value) VALUES ('search_password_hash', '')")
    conn = sqlite3.connect(WEB_DB_PATH)
    c = conn.cursor()
    # Check existing columns
    c.execute("PRAGMA table_info(web_users)")
    columns = [col[1] for col in c.fetchall()]
    if 'approved' not in columns:
        c.execute("ALTER TABLE web_users ADD COLUMN approved INTEGER DEFAULT 0")
    if 'api_token' not in columns:
        c.execute("ALTER TABLE web_users ADD COLUMN api_token TEXT")
    c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_web_users_api_token ON web_users(api_token)")
    if 'permissions' not in columns:
        c.execute("ALTER TABLE web_users ADD COLUMN permissions TEXT")

    # Ensure super admin exists/updated from environment
    default_username = os.environ.get('WEB_ADMIN_USERNAME', 'admin')
    default_password = os.environ.get('WEB_ADMIN_PASSWORD')
    default_telegram_id = normalize_telegram_id(os.environ.get('WEB_ADMIN_TELEGRAM_ID'))

    c.execute('SELECT id FROM web_users WHERE role = "super_admin"')
    row = c.fetchone()
    if not row:
        if not default_password:
            default_password = secrets.token_urlsafe(24)
            logger.warning(
                "WEB_ADMIN_PASSWORD is not set. A temporary administrator password was generated: %s",
                default_password,
            )
        pwd_hash = generate_password_hash(default_password)
        c.execute('''
            INSERT INTO web_users (username, password_hash, full_name, telegram_id, role, approved)
            VALUES (?, ?, ?, ?, ?, ?)
        ''', (default_username, pwd_hash, 'Super Admin', default_telegram_id, 'super_admin', 1))
        logger.info(f"Created super admin user '{default_username}' with password from environment.")
    # Note: the super-admin password is NOT overwritten from WEB_ADMIN_PASSWORD on
    # every restart, so an administrator can change it from the Settings page and
    # keep it. Set the variable on a fresh database to seed the initial password.
    conn.commit()
    conn.close()

init_web_db()

storage.load_approved_users()
storage.load_sub_admin_users()
storage.load_sub_admin_assignments()
storage.load_user_email_assignments()
storage.load_web_user_email_assignments()
storage.load_renewal_decisions()
storage.load_admin_expiry_permissions()

def sync_telegram_users_to_web():
    """Keep linked web accounts approved when their Telegram account is approved."""
    try:
        with sqlite3.connect(WEB_DB_PATH) as conn:
            rows = conn.execute('SELECT telegram_id, active FROM users WHERE telegram_id IS NOT NULL').fetchall()
            for telegram_id, active in rows:
                telegram_id = normalize_telegram_id(telegram_id)
                if telegram_id is not None:
                    conn.execute(
                        'UPDATE web_users SET approved = ? WHERE telegram_id = ?',
                        (1 if active else 0, telegram_id),
                    )
                    conn.execute(
                        "UPDATE unified_accounts SET approved = ?, updated_at = CURRENT_TIMESTAMP "
                        "WHERE id IN (SELECT account_id FROM account_identities "
                        "WHERE identity_type = 'telegram' AND identity_id = ?)",
                        (1 if active else 0, str(telegram_id)),
                    )
    except sqlite3.Error as exc:
        logger.error('Could not synchronize Telegram approvals to web users: %s', exc)

sync_telegram_users_to_web()

def get_user_display_identity(telegram_id):
    telegram_id = normalize_telegram_id(telegram_id)
    with sqlite3.connect(WEB_DB_PATH) as conn:
        row = conn.execute(
            'SELECT username, full_name FROM web_users WHERE telegram_id = ?',
            (telegram_id,)
        ).fetchone()
    approved = storage.APPROVED_USERS.get(telegram_id, {})
    bot_name = approved.get('name') if isinstance(approved, dict) else None
    return {
        'username': row[0] if row else f'user_{telegram_id}',
        'full_name': (row[1] if row and row[1] else None) or bot_name or f'User {telegram_id}',
    }

def _web_user_from_row(row):
    if not row:
        return None
    try:
        permissions_value = json.loads(row[8]) if row[8] else []
        permissions_value = permissions_value if isinstance(permissions_value, list) else []
    except (TypeError, ValueError, json.JSONDecodeError):
        logger.warning('Ignoring malformed permissions JSON for web user %s', row[0])
        permissions_value = []
    return {
        'id': row[0],
        'web_id': storage.format_web_user_id(row[0]),
        'username': row[1],
        'password_hash': row[2],
        'full_name': row[3],
        'telegram_id': normalize_telegram_id(row[4]),
        'role': row[5],
        'approved': bool(row[6]),
        'api_token': row[7],
        'permissions': permissions_value
    }

def _check_user_password(user, password):
    if not user or not isinstance(password, str):
        return False
    stored = user.get('password_hash') or ''
    try:
        valid = check_password_hash(stored, password)
    except (ValueError, TypeError):
        valid = secrets.compare_digest(hashlib.sha256(password.encode()).hexdigest(), stored)
    if valid and not stored.startswith(('scrypt:', 'pbkdf2:')):
        with sqlite3.connect(WEB_DB_PATH) as conn:
            conn.execute('UPDATE web_users SET password_hash = ? WHERE id = ?',
                         (generate_password_hash(password), user['id']))
    return valid

def get_web_user(username):
    username = username.strip() if isinstance(username, str) else ''
    conn = sqlite3.connect(WEB_DB_PATH)
    c = conn.cursor()
    c.execute('SELECT id, username, password_hash, full_name, telegram_id, role, approved, api_token, permissions FROM web_users WHERE lower(username) = lower(?)', (username,))
    row = c.fetchone()
    conn.close()
    return _web_user_from_row(row)

def get_web_user_by_id(user_id):
    conn = sqlite3.connect(WEB_DB_PATH)
    c = conn.cursor()
    c.execute('SELECT id, username, password_hash, full_name, telegram_id, role, approved, api_token, permissions FROM web_users WHERE id = ?', (user_id,))
    row = c.fetchone()
    conn.close()
    return _web_user_from_row(row)

WEB_PERMISSION_KEYS = ['Household', 'Reset', 'Login Code', 'Verification Code', 'Verification Code After Login', 'Verify Email', 'TV Login', 'API Access']

def get_current_telegram_id():
    user = get_web_user_by_id(session.get('user_id')) if session.get('user_id') else None
    return normalize_telegram_id(user.get('telegram_id')) if user else None

def get_current_admin_permissions():
    user = get_web_user_by_id(session.get('user_id')) if session.get('user_id') else None
    if not user:
        return []
    if user['role'] == 'super_admin':
        return WEB_PERMISSION_KEYS[:]
    return [p for p in user.get('permissions', []) if p in WEB_PERMISSION_KEYS]


def _web_user_approved_by(web_id, approver_id):
    """Return whether the web account's current approval was made by approver_id."""
    try:
        with sqlite3.connect(WEB_DB_PATH) as conn:
            row = conn.execute(
                """SELECT l.actor_type, l.actor_id
                   FROM account_audit_log l
                   JOIN account_identities i ON i.account_id = l.account_id
                   WHERE i.identity_type = 'web' AND i.identity_id = ?
                     AND l.action = 'approve_account'
                   ORDER BY l.id DESC LIMIT 1""",
                (str(web_id),),
            ).fetchone()
        return bool(row and row[0] == 'web' and str(row[1]) == str(approver_id))
    except sqlite3.Error:
        return False


def _manageable_scope():
    """Return (Telegram IDs, web IDs) visible/manageable by the current admin."""
    current_user = get_web_user_by_id(session.get('user_id')) if session.get('user_id') else None
    if not current_user:
        return set(), set()
    if current_user['role'] == 'super_admin':
        return set(storage.list_telegram_user_ids()) | set(storage.APPROVED_USERS.keys()), set(
            storage.WEB_USER_EMAIL_ASSIGNMENTS.keys()
        ) | {u['id'] for u in _get_dashboard_web_users()}

    tg_id = get_current_telegram_id()
    telegram_ids = set(permissions.get_manageable_users(tg_id, include_self=True) if tg_id else [])
    web_ids = {current_user['id']}
    with sqlite3.connect(WEB_DB_PATH) as conn:
        rows = conn.execute('SELECT id, telegram_id, approved FROM web_users').fetchall()
    for web_id, linked_tg, approved in rows:
        if not approved:
            continue
        if linked_tg is not None and normalize_telegram_id(linked_tg) in telegram_ids:
            web_ids.add(web_id)
        elif _web_user_approved_by(web_id, current_user['id']):
            web_ids.add(web_id)
    return telegram_ids, web_ids


def _admin_can_use_email(email):
    """Email authorization for management actions; expired mail remains manageable."""
    current_user = get_web_user_by_id(session.get('user_id')) if session.get('user_id') else None
    if current_user and current_user['role'] == 'super_admin':
        return True
    tg_id = get_current_telegram_id()
    if not tg_id:
        return False
    email = str(email).strip().lower()
    return email in {str(value).strip().lower() for value in storage.USER_EMAIL_ASSIGNMENTS.get(tg_id, {})}


def _authorized_email_list(emails):
    return [email for email in emails if _admin_can_use_email(email)]


def _email_action_allowed(user_id, email):
    """Check both target-user scope and mailbox ownership for a management action."""
    telegram_ids, web_ids = _manageable_scope()
    web_id = _get_web_user_id(user_id)
    if web_id is not None:
        return web_id in web_ids and _admin_can_use_email(email)
    try:
        return int(user_id) in telegram_ids and _admin_can_use_email(email)
    except (TypeError, ValueError):
        return False

def create_web_user(username, password, full_name, role='user', telegram_id=None):
    pwd_hash = generate_password_hash(password)
    telegram_id = normalize_telegram_id(telegram_id)
    conn = sqlite3.connect(WEB_DB_PATH)
    c = conn.cursor()
    try:
        c.execute('INSERT INTO web_users (username, password_hash, full_name, telegram_id, role, approved) VALUES (?, ?, ?, ?, ?, ?)',
                  (username, pwd_hash, full_name, telegram_id, role, 0))
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False
    finally:
        conn.close()

def is_strong_password(password):
    if not isinstance(password, str):
        return False
    if len(password) < 8:
        return False
    if not re.search(r'[A-Z]', password):
        return False
    if not re.search(r'[a-z]', password):
        return False
    if not re.search(r'\d', password):
        return False
    if not re.search(r'[!@#$%^&*()_+\-=\[\]{};:"\\|,.<>/?]', password):
        return False
    return True

# ---------------------- App settings & per-category protection ----------------------
CATEGORY_KEYS = [
    'login_code', 'reset', 'household', 'verify_email', 'tv_login',
    'verification_code', 'verification_code_after_login',
]

_CATEGORY_LABELS = {
    'login_code': 'Login Code',
    'reset': 'Reset Link',
    'household': 'Household',
    'verify_email': 'Verify Email',
    'tv_login': 'TV Login',
    'verification_code': 'Verification Code',
    'verification_code_after_login': 'Verification Code After Login',
}


def category_label(key):
    return _CATEGORY_LABELS.get(key, key)


def get_app_setting(key, default=None):
    try:
        with sqlite3.connect(WEB_DB_PATH) as conn:
            row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default
    except sqlite3.Error:
        return default


def set_app_setting(key, value):
    with sqlite3.connect(WEB_DB_PATH) as conn:
        conn.execute(
            "INSERT INTO app_settings(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def _current_user_record():
    user_id = session.get('user_id')
    return get_web_user_by_id(user_id) if user_id else None


def category_has_code(key):
    return bool(get_app_setting(f'cat_hash_{key}', ''))


def category_protection_enabled(key):
    return get_app_setting(f'cat_enabled_{key}', '0') == '1'


def category_access_ok(key):
    """A protected category requires its private code, unless the visitor has
    already unlocked it (or is a signed-in administrator)."""
    if not category_protection_enabled(key) or not category_has_code(key):
        return True
    user = _current_user_record()
    if user and user['role'] in ('admin', 'super_admin'):
        return True
    unlocked = session.get('unlocked_categories') or []
    return key in unlocked


def _mark_category_unlocked(key):
    unlocked = set(session.get('unlocked_categories') or [])
    unlocked.add(key)
    session['unlocked_categories'] = list(unlocked)


# ---------------------- Search audit / dashboard stats ----------------------
def classify_search_status(message):
    """Return 'success' when a search produced a code/link, else 'failure'.

    Not-found, unconfigured-domain, and error results count as failure.
    """
    if not isinstance(message, str):
        return 'failure'
    msg = message.strip()
    failure_markers = (
        'No new', 'No relevant', 'No matching', 'No mailbox',
        'Error:', 'Not assigned', 'denied', 'Invalid', 'Please provide',
        'Incorrect', 'No 4-digit', 'No 6-digit',
    )
    return 'failure' if any(marker in msg for marker in failure_markers) else 'success'


def get_daily_search_stats():
    """Return today's search counts (IST) from the audit log."""
    now = datetime.now(IST)
    day_start_ist = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start_utc = day_start_ist.astimezone(UTC)
    end_utc = (day_start_ist + timedelta(days=1)).astimezone(UTC)
    try:
        with sqlite3.connect(WEB_DB_PATH) as conn:
            rows = conn.execute(
                "SELECT message FROM access_logs WHERE created_at >= ? AND created_at < ?",
                (start_utc.isoformat(), end_utc.isoformat()),
            ).fetchall()
    except sqlite3.Error:
        return {'total': 0, 'success': 0, 'failures': 0}
    total = len(rows)
    success = sum(1 for (m,) in rows if classify_search_status(m) == 'success')
    return {'total': total, 'success': success, 'failures': total - success}


def _recent_searches(limit=25):
    with sqlite3.connect(WEB_DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute('''
            SELECT id, user_id, category, email, fetch_time, message, created_at,
                   user_type, username, full_name, telegram_id
            FROM access_logs ORDER BY id DESC LIMIT ?
        ''', (limit,)).fetchall()
    searches = []
    for row in rows:
        item = dict(row)
        item['status'] = classify_search_status(item.get('message'))
        item['display_name'] = item.get('full_name') or item.get('username') or f"ID {item.get('user_id')}"
        searches.append(item)
    return searches

# ---------------------- Auth Decorators ----------------------
def _get_csrf_token():
    token = session.get('_csrf_token')
    if not token:
        token = secrets.token_urlsafe(32)
        session['_csrf_token'] = token
    return token

@app.context_processor
def inject_csrf_token():
    return {'csrf_token': _get_csrf_token()}

@app.before_request
def protect_browser_state_changes():
    if request.method in {'POST', 'PUT', 'PATCH', 'DELETE'} and (not request.path.startswith('/api/') or request.path == '/api/search'):
        supplied = request.form.get('_csrf_token') or request.headers.get('X-CSRF-Token')
        if not supplied or not secrets.compare_digest(supplied, session.get('_csrf_token', '')):
            return jsonify({'ok': False, 'error': 'Invalid or missing CSRF token.'}), 400

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            if request.path.startswith('/api/'):
                return jsonify({'ok': False, 'error': 'Please log in again.'}), 401
            flash('Please log in first.', 'warning')
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated

def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            flash('Please log in first.', 'warning')
            return redirect(url_for('login'))
        user = get_web_user_by_id(session['user_id'])
        if not user or not user['approved'] or user['role'] not in ('admin', 'super_admin'):
            session.clear()
            flash('Admin access required.', 'danger')
            return redirect(url_for('my_emails_page'))
        return f(*args, **kwargs)
    return decorated

# ---------------------- Context Processor ----------------------
@app.context_processor
def inject_globals():
    user = None
    if 'user_id' in session:
        user = get_web_user_by_id(session['user_id'])
    # API base URL from environment or fallback to request host
    api_base_url = os.environ.get('PUBLIC_API_URL', request.host_url.rstrip('/'))
    return {
        'app_name': 'Outlook',
        'current_user': user,
        'is_admin_user': user and user['role'] in ('admin', 'super_admin'),
        'is_super_admin_user': user and user['role'] == 'super_admin',
        'today': datetime.now(IST).strftime(DATE_FORMAT),
        'request': request,
        'api_base_url': api_base_url,
    }

@app.route('/api-guide')
@login_required
def api_guide():
    return render_template('api_guide.html')

# ---------------------- Web Routes ----------------------
@app.route('/')
def splash():
    return redirect(url_for('search_page'))

@app.route('/home')
def home():
    return redirect(url_for('search_page'))

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        remember = request.form.get('remember') == 'on'
        user = get_web_user(username)
        valid_password = False
        if user and isinstance(password, str):
            valid_password = _check_user_password(user, password)
        if user and valid_password:
            if user['role'] == 'super_admin':
                user['approved'] = True
            if not user['approved']:
                flash(f"Your account is pending admin approval. Web ID: {user['web_id']}. Give this ID or your username to a sub-admin or super-admin for approval.", 'warning')
                return render_template('login.html')
            session.clear()
            session['user_id'] = user['id']
            session['telegram_id'] = user.get('telegram_id')
            session.permanent = remember
            flash('Logged in successfully.', 'success')
            logger.info(f"User '{username}' logged in successfully.")
            if user['role'] in ('admin', 'super_admin'):
                return redirect(url_for('dashboard'))
            else:
                return redirect(url_for('my_emails_page'))
        flash('Invalid credentials.', 'danger')
        logger.warning(f"Failed login attempt for username '{username}'")
    return render_template('login.html')

@app.route('/register', methods=['GET', 'POST'])
def register():
    flash('Public registration is disabled. The search page is open to everyone.', 'info')
    return redirect(url_for('search_page'))

@app.route('/profile', methods=['GET', 'POST'])
@login_required
def profile():
    user = get_web_user_by_id(session['user_id'])
    if request.method == 'POST':
        if request.form.get('action') == 'link_telegram':
            telegram_id = normalize_telegram_id(request.form.get('telegram_id'))
            link_password = request.form.get('link_password', '')
            if not telegram_id:
                flash('Enter a valid numeric Telegram ID.', 'danger')
                return render_template('profile.html', user=user)
            if not _check_user_password(user, link_password):
                flash('Password is incorrect.', 'danger')
                return render_template('profile.html', user=user)
            if telegram_id not in storage.APPROVED_USERS:
                flash('That Telegram user is not approved yet.', 'danger')
                return render_template('profile.html', user=user)
            if telegram_id != ADMIN_ID and not storage.USER_EMAIL_ASSIGNMENTS.get(telegram_id):
                flash('That Telegram user has no email assignments.', 'danger')
                return render_template('profile.html', user=user)
            conn = sqlite3.connect(WEB_DB_PATH)
            c = conn.cursor()
            c.execute('SELECT id FROM web_users WHERE telegram_id = ? AND id != ?', (telegram_id, user['id']))
            if c.fetchone():
                conn.close()
                flash('That Telegram ID is already linked to another web account.', 'danger')
                return render_template('profile.html', user=user)
            c.execute('UPDATE web_users SET telegram_id = ? WHERE id = ?', (telegram_id, user['id']))
            conn.commit()
            conn.close()
            flash('Telegram account linked successfully.', 'success')
            return redirect(url_for('profile'))
        # Change password
        current = request.form.get('current_password')
        new_pwd = request.form.get('new_password')
        confirm = request.form.get('confirm_password')
        if not _check_user_password(user, current):
            flash('Current password is incorrect.', 'danger')
            return render_template('profile.html', user=user)
        if new_pwd != confirm:
            flash('New passwords do not match.', 'danger')
            return render_template('profile.html', user=user)
        if not is_strong_password(new_pwd):
            flash('Password must be at least 8 characters, include uppercase, lowercase, digit, and special character.', 'danger')
            return render_template('profile.html', user=user)
        new_hash = generate_password_hash(new_pwd)
        conn = sqlite3.connect(WEB_DB_PATH)
        c = conn.cursor()
        c.execute('UPDATE web_users SET password_hash = ? WHERE id = ?', (new_hash, user['id']))
        conn.commit()
        conn.close()
        flash('Password updated successfully.', 'success')
        return redirect(url_for('profile'))
    api_keys = storage.list_api_keys(user['id'], 'web')
    return render_template('profile.html', user=user, api_keys=api_keys)


@app.route('/profile/create-api-key', methods=['POST'])
@login_required
def create_api_key():
    user = get_web_user_by_id(session['user_id'])
    name = (request.form.get('key_name') or '').strip()
    if not name:
        flash('Please enter a name for the API key.', 'danger')
        return redirect(url_for('profile'))
    try:
        key = storage.create_api_key(user['id'], 'web', name)
    except Exception as e:
        logger.exception('Failed to create API key')
        key = None
    if key:
        flash(f'API key created: {key}', 'success')
    else:
        flash('Failed to create API key.', 'danger')
    return redirect(url_for('profile'))


@app.route('/profile/delete-api-key/<int:key_id>', methods=['POST'])
@login_required
def delete_api_key(key_id):
    user = get_web_user_by_id(session['user_id'])
    try:
        ok = storage.revoke_api_key(key_id, user['id'], 'web')
    except Exception:
        logger.exception('Failed to revoke API key')
        ok = False
    if ok:
        flash('API key revoked.', 'success')
    else:
        flash('API key not found or not yours.', 'danger')
    return redirect(url_for('profile'))

@app.route('/logout')
def logout():
    session.clear()
    flash('Logged out.', 'info')
    return redirect(url_for('login'))

# ---------------------- Dashboard (Admin only) ----------------------
def _get_dashboard_web_users():
    """Return all web users as a list of dicts (id, username, full_name, role, approved, telegram_id)."""
    conn = sqlite3.connect(WEB_DB_PATH)
    c = conn.cursor()
    c.execute('SELECT id, username, full_name, role, approved, telegram_id FROM web_users')
    rows = c.fetchall()
    conn.close()
    return [
        {
            'id': r[0], 'username': r[1], 'full_name': r[2],
            'web_id': storage.format_web_user_id(r[0]),
            'role': r[3], 'approved': bool(r[4]), 'telegram_id': r[5],
        }
        for r in rows
    ]


@app.route('/dashboard')
@admin_required
def dashboard():
    stats = get_daily_search_stats()
    recent_searches = _recent_searches(limit=25)
    return render_template('dashboard.html', stats=stats, recent_searches=recent_searches)


@app.route('/api/dashboard/stats')
@admin_required
def dashboard_stats_api():
    return jsonify(get_daily_search_stats())

# ---------------------- Users Management ----------------------
@app.route('/users')
@admin_required
def users_page():
    query = request.args.get('q', '')
    status_filter = request.args.get('status', 'all')
    current_user = get_web_user_by_id(session['user_id'])
    grantable_permissions = get_current_admin_permissions()
    manageable_telegram_users = set(storage.list_telegram_user_ids()) if current_user['role'] == 'super_admin' else set(
        permissions.get_manageable_users(get_current_telegram_id(), include_self=True) if get_current_telegram_id() else []
    )
    user_list = []
    # Pending Telegram accounts must remain visible so an admin can approve
    # them from the web directory. Scope filtering below still applies to
    # sub-admins.
    for account in storage.list_unified_accounts(include_pending=True):
        tg_id = account['telegram_id']
        web_id = account['web_id']
        is_current_web_account = web_id == current_user['id']
        if current_user['role'] != 'super_admin' and not is_current_web_account:
            if (not tg_id or tg_id not in manageable_telegram_users) and web_id not in _manageable_scope()[1]:
                continue
        if tg_id == ADMIN_ID and current_user['role'] != 'super_admin' and not is_current_web_account:
            continue
        username = account['username'] or (f'user_{tg_id}' if tg_id else f'web_{web_id}')
        name = account['full_name'] or username
        role = 'super_admin' if tg_id == ADMIN_ID else 'user'
        if web_id:
            web = storage.get_web_user_by_id(web_id)
            role = (web or {}).get('role', role)
        status = 'approved' if account['approved'] else 'pending'
        searchable = f"{account['id']} {tg_id or ''} {web_id or ''} {username} {name}".lower()
        if query.lower() not in searchable or (status_filter != 'all' and status_filter != status):
            continue
        email_count = len(storage.USER_EMAIL_ASSIGNMENTS.get(tg_id, {})) if tg_id else 0
        if web_id:
            email_count = max(email_count, len(storage.WEB_USER_EMAIL_ASSIGNMENTS.get(web_id, {})))
        user_list.append({'id': str(tg_id) if tg_id else f'web_{web_id}', 'full_name': name,
                          'username': username, 'web_id': storage.format_web_user_id(web_id) if web_id else None,
                          'telegram_id': tg_id, 'role': role, 'status': status,
                          'email_count': email_count, 'created_at': 'N/A', 'unified_id': account['id']})

    return render_template('users.html', users=user_list, query=query, status=status_filter, grantable_permissions=grantable_permissions)

@app.route('/users/approve-by-username', methods=['POST'])
@admin_required
def approve_user_by_username():
    """Approve any web account by username or stable Web ID."""
    lookup = (request.form.get('username') or request.form.get('web_id') or '').strip()
    if not lookup:
        flash('Enter a username or Web ID to approve.', 'danger')
        return redirect(url_for('users_page'))

    current_user = get_web_user_by_id(session['user_id'])
    normalized_id = lookup.upper().replace('-', '')
    query = 'SELECT id, username, approved FROM web_users WHERE lower(username) = lower(?) OR (id = ? AND ? LIKE ?)'
    params = [lookup.lstrip('@'), None, normalized_id, 'WEB%']
    if normalized_id.startswith('WEB') and normalized_id[3:].isdigit():
        params[1] = int(normalized_id[3:])

    permission_keys = ['Household', 'Reset', 'Login Code', 'Verification Code', 'Verification Code After Login', 'Verify Email', 'TV Login', 'API Access']
    requested_permissions = list(dict.fromkeys(request.form.getlist('permissions')))
    if current_user['role'] == 'super_admin':
        granted_permissions = [p for p in requested_permissions if p in permission_keys]
    else:
        own_permissions = get_current_admin_permissions()
        if any(p not in own_permissions for p in requested_permissions):
            flash('You can only provide permissions assigned to you.', 'danger')
            return redirect(url_for('users_page'))
        granted_permissions = requested_permissions

    with sqlite3.connect(WEB_DB_PATH) as conn:
        row = conn.execute(query, params).fetchone()
        if not row:
            flash('No web account was found with that username or Web ID.', 'danger')
            return redirect(url_for('users_page'))
        if row[2]:
            flash('That user is already approved.', 'info')
            return redirect(url_for('users_page'))
        conn.execute('UPDATE web_users SET permissions = ? WHERE id = ?', (json.dumps(granted_permissions), row[0]))

    if not storage.sync_account_approval('web', row[0], True, 'web', session.get('user_id')):
        flash('The account could not be approved.', 'danger')
        return redirect(url_for('users_page'))

    flash(f'User @{row[1]} ({storage.format_web_user_id(row[0])}) approved successfully.', 'success')
    return redirect(url_for('users_page'))

@app.route('/users/<user_id>')
@admin_required
def user_detail(user_id):
    if _is_web_user_id(user_id):
        web_id = _get_web_user_id(user_id)
        if not _is_manageable_user(user_id):
            flash('You do not have permission to view this user.', 'danger')
            return redirect(url_for('users_page'))
        conn = sqlite3.connect(WEB_DB_PATH)
        c = conn.cursor()
        c.execute('SELECT id, username, full_name, role, approved, telegram_id, permissions FROM web_users WHERE id = ?', (web_id,))
        row = c.fetchone()
        conn.close()
        if not row:
            flash('User not found.', 'danger')
            return redirect(url_for('users_page'))
        target = {
            'id': f"web_{row[0]}",
            'username': row[1],
            'full_name': row[2],
            'role': row[3],
            'status': 'approved' if row[4] else 'pending',
            'telegram_id': row[5],
            'permissions': _safe_permissions(row[6])
        }
        # Get web user email assignments
        emails = []
        email_map = storage.WEB_USER_EMAIL_ASSIGNMENTS.get(web_id, {})
        for email, expiry_date in email_map.items():
            if not _admin_can_use_email(email):
                continue
            try:
                exp_date = expiry.parse_expiry_date(expiry_date)
                status = 'expired' if exp_date < expiry.today_ist() else 'active'
            except:
                status = 'active'
            emails.append({
                'id': f"web_{web_id}_{email}",
                'email_norm': email,
                'expiry_date': expiry_date,
                'status': status
            })
        emails.sort(key=lambda x: x['expiry_date'] or '9999-12-31')

        perm_dict = {p: True for p in target['permissions']}
        permissions_list = {
            'Household': 'Household',
            'Reset': 'Reset',
            'Login Code': 'Login Code',
            'Verification Code': 'Verification Code',
            'Verification Code After Login': 'Verification Code After Login',
            'Verify Email': 'Verify Email',
            'TV Login': 'TV Login',
            'API Access': 'API Access'
        }
        perms_for_template = {}
        for key, label in permissions_list.items():
            perms_for_template[key] = {'label': label, 'enabled': key in perm_dict}
        return render_template('user_detail.html',
                               target=target,
                               emails=emails,
                               perms=perms_for_template,
                               default_expiry=(expiry.today_ist() + timedelta(days=30)).strftime(DATE_FORMAT),
                               searches=[])
    else:
        try:
            uid = int(user_id)
        except ValueError:
            flash('Invalid user ID.', 'danger')
            return redirect(url_for('users_page'))
        # Authorization check
        current_user = get_web_user_by_id(session['user_id'])
        if current_user['role'] == 'super_admin':
            manageable = storage.list_telegram_user_ids()
        else:
            tg_id = get_current_telegram_id()
            manageable = permissions.get_manageable_users(tg_id, include_self=True) if tg_id else []
        if uid not in manageable:
            flash('You do not have permission to view this user.', 'danger')
            return redirect(url_for('users_page'))

        target = {'id': uid}
        telegram_user = storage.get_telegram_user(uid)
        if telegram_user:
            identity = get_user_display_identity(uid)
            target['full_name'] = identity['full_name']
            target['username'] = identity['username']
            target['role'] = 'super_admin' if uid == ADMIN_ID else ('admin' if uid in storage.SUB_ADMIN_USERS else 'user')
            target['status'] = 'active' if telegram_user['active'] else 'pending'
        else:
            flash('User not found.', 'danger')
            return redirect(url_for('users_page'))

        emails = []
        for email in storage.get_user_assigned_emails_with_expired(uid):
            expiry_date = expiry.normalize_expiry_date(storage.get_user_email_expiry(uid, email))
            emails.append({
                'id': f"{uid}_{email}",
                'email_norm': email,
                'expiry_date': expiry_date,
                'status': 'expired' if expiry.is_user_email_expired(uid, email) else 'active'
            })
        emails.sort(key=lambda x: x['expiry_date'] or '9999-12-31')

        perms = permissions.get_user_permissions(uid)
        perm_dict = {p: True for p in perms}
        permissions_list = {
            'Household': 'Household',
            'Reset': 'Reset',
            'Login Code': 'Login Code',
            'Verification Code': 'Verification Code',
            'Verification Code After Login': 'Verification Code After Login',
            'Verify Email': 'Verify Email',
            'TV Login': 'TV Login',
            'API Access': 'API Access'
        }
        perms_for_template = {}
        for key, label in permissions_list.items():
            perms_for_template[key] = {'label': label, 'enabled': key in perm_dict}
        searches = []
        return render_template('user_detail.html',
                               target=target,
                               emails=emails,
                               perms=perms_for_template,
                               default_expiry=(expiry.today_ist() + timedelta(days=30)).strftime(DATE_FORMAT),
                               searches=searches)

@app.route('/users/<user_id>/reset-password', methods=['POST'])
@admin_required
def reset_web_user_password(user_id):
    if not _is_web_user_id(user_id) or not _is_manageable_user(user_id):
        flash('You do not have permission to reset this user password.', 'danger')
        return redirect(url_for('users_page'))

    web_id = _get_web_user_id(user_id)
    new_password = request.form.get('new_password', '')
    confirm_password = request.form.get('confirm_password', '')
    if not is_strong_password(new_password):
        flash('Password must be at least 8 characters and include uppercase, lowercase, a digit, and a special character.', 'danger')
        return redirect(url_for('user_detail', user_id=user_id))
    if new_password != confirm_password:
        flash('The new passwords do not match.', 'danger')
        return redirect(url_for('user_detail', user_id=user_id))

    with sqlite3.connect(WEB_DB_PATH) as conn:
        updated = conn.execute(
            'UPDATE web_users SET password_hash = ? WHERE id = ?',
            (generate_password_hash(new_password), web_id),
        ).rowcount
    if not updated:
        flash('User not found.', 'danger')
    else:
        flash('Web user password reset successfully. The username and account data were preserved.', 'success')
    return redirect(url_for('user_detail', user_id=user_id))

def _is_manageable_user(user_id):
    current_user = get_web_user_by_id(session['user_id'])
    if current_user['role'] == 'super_admin':
        if isinstance(user_id, int) or str(user_id).isdigit():
            return storage.get_telegram_user(int(user_id)) is not None
        web_id = _get_web_user_id(user_id)
        return web_id is not None and get_web_user_by_id(web_id) is not None
    telegram_ids, web_ids = _manageable_scope()
    web_id = _get_web_user_id(user_id)
    if web_id is not None:
        return web_id in web_ids
    try:
        return int(user_id) in telegram_ids
    except (TypeError, ValueError):
        return False

def _is_web_user_id(user_id_str):
    return _get_web_user_id(user_id_str) is not None

def _get_web_user_id(user_id_str):
    parts = str(user_id_str).split('_')
    if len(parts) == 2 and parts[0] == 'web' and parts[1].isdigit() and int(parts[1]) > 0:
        return int(parts[1])
    return None

def _safe_permissions(value):
    try:
        parsed = json.loads(value) if value else []
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    return parsed if isinstance(parsed, list) else []

@app.route('/users/<user_id>/status', methods=['POST'])
@admin_required
def update_user_status(user_id):
    if _is_web_user_id(user_id):
        web_id = _get_web_user_id(user_id)
        if web_id is None or not _is_manageable_user(user_id):
            flash('You do not have permission to update this user.', 'danger')
            return redirect(url_for('users_page'))
        status = request.form.get('status', 'pending')
        approved = 1 if status == 'approved' else 0
        if not storage.sync_account_approval('web', web_id, approved, 'web', session.get('user_id')):
            flash('Web user not found.', 'danger')
            return redirect(url_for('users_page'))
        flash(f'Web user status updated to {status}.', 'success')
        return redirect(url_for('user_detail', user_id=user_id))
    else:
        try:
            uid = int(user_id)
        except ValueError:
            flash('Invalid user ID.', 'danger')
            return redirect(url_for('users_page'))
        if not _is_manageable_user(uid) or uid == ADMIN_ID:
            flash('You do not have permission to update this user.', 'danger')
            return redirect(url_for('users_page'))
        status = request.form.get('status', 'active')
        if status not in ('active', 'pending', 'blocked', 'rejected'):
            flash('Invalid user status.', 'danger')
            return redirect(url_for('user_detail', user_id=user_id))
        if not storage.sync_account_approval('telegram', uid, status == 'active', 'web', session.get('user_id')):
            flash('Telegram user not found.', 'danger')
            return redirect(url_for('users_page'))
        flash(f'User status updated to {status}.', 'success')
        return redirect(url_for('user_detail', user_id=user_id))

@app.route('/users/<user_id>/role', methods=['POST'])
@admin_required
def update_user_role(user_id):
    if get_current_telegram_id() != ADMIN_ID:
        flash('Only the super admin can update roles.', 'danger')
        return redirect(url_for('user_detail', user_id=user_id))
    if _is_web_user_id(user_id):
        web_id = _get_web_user_id(user_id)
        role = request.form.get('role', 'user')
        if role not in ('user', 'admin'):
            flash('Only user and admin roles can be assigned here.', 'danger')
            return redirect(url_for('user_detail', user_id=user_id))
        with sqlite3.connect(WEB_DB_PATH) as conn:
            updated = conn.execute(
                'UPDATE web_users SET role = ? WHERE id = ? AND role != "super_admin"',
                (role, web_id),
            ).rowcount
        if not updated:
            flash('Web user not found or cannot be modified.', 'danger')
        else:
            linked_user = get_web_user_by_id(web_id)
            telegram_id = normalize_telegram_id(linked_user.get('telegram_id')) if linked_user else None
            if telegram_id is not None:
                if role == 'admin':
                    storage.SUB_ADMIN_USERS.add(telegram_id)
                else:
                    storage.SUB_ADMIN_USERS.discard(telegram_id)
                storage.save_sub_admin_users()
                permissions.update_user_commands(telegram_id)
            flash(f'Web user role updated to {role}.', 'success')
        return redirect(url_for('user_detail', user_id=user_id))
    try:
        uid = int(user_id)
    except ValueError:
        flash('Invalid user ID.', 'danger')
        return redirect(url_for('users_page'))
    role = request.form.get('role', 'user')
    if role not in ('user', 'admin'):
        flash('Invalid role.', 'danger')
        return redirect(url_for('user_detail', user_id=user_id))
    with sqlite3.connect(WEB_DB_PATH) as conn:
        conn.execute('UPDATE web_users SET role = ? WHERE telegram_id = ?', (role, uid))
    if role == 'admin':
        storage.SUB_ADMIN_USERS.add(uid)
    else:
        storage.SUB_ADMIN_USERS.discard(uid)
    storage.save_sub_admin_users()
    flash('User role updated.', 'success')
    return redirect(url_for('user_detail', user_id=user_id))

@app.route('/users/<user_id>/permission', methods=['POST'])
@admin_required
def update_user_permission(user_id):
    permission = request.form.get('permission_key', '').strip()
    allowed = {'Household', 'Reset', 'Login Code', 'Verification Code', 'Verification Code After Login', 'Verify Email', 'TV Login', 'API Access'}
    if permission not in allowed:
        return jsonify({'ok': False, 'error': 'Invalid permission'}), 400

    if _is_web_user_id(user_id):
        web_id = _get_web_user_id(user_id)
        if web_id is None or not _is_manageable_user(user_id):
            return jsonify({'ok': False, 'error': 'Permission denied'}), 403
        current_user = get_web_user_by_id(session['user_id'])
        if current_user['role'] != 'super_admin':
            if permission not in get_current_admin_permissions():
                return jsonify({'ok': False, 'error': 'You can only grant permissions assigned to you.'}), 403
        conn = sqlite3.connect(WEB_DB_PATH)
        c = conn.cursor()
        c.execute('SELECT permissions FROM web_users WHERE id = ?', (web_id,))
        row = c.fetchone()
        try:
            perms = json.loads(row[0]) if row and row[0] else []
            perms = perms if isinstance(perms, list) else []
        except (TypeError, ValueError, json.JSONDecodeError):
            perms = []
        if permission in perms:
            perms.remove(permission)
            enabled = False
        else:
            perms.append(permission)
            enabled = True
        c.execute('UPDATE web_users SET permissions = ? WHERE id = ?', (json.dumps(perms), web_id))
        conn.commit()
        conn.close()
        return jsonify({'ok': True, 'enabled': enabled})
    else:
        try:
            uid = int(user_id)
        except ValueError:
            return jsonify({'ok': False, 'error': 'Invalid user ID'}), 400
        if not _is_manageable_user(uid):
            return jsonify({'ok': False, 'error': 'Permission denied'}), 403
        data = storage.APPROVED_USERS.get(uid)
        if not isinstance(data, dict):
            return jsonify({'ok': False, 'error': 'User not found'}), 404
        perms = data.setdefault('permissions', [])
        if permission in perms:
            perms.remove(permission)
            enabled = False
        else:
            perms.append(permission)
            enabled = True
        storage.save_approved_users()
        return jsonify({'ok': True, 'enabled': enabled})

# ---------------------- Email Assignment Actions (support both types) ----------------------
def _assignment_expiry_from_form():
    """Return a normalized expiry date selected in the Web assignment form."""
    duration = (request.form.get('expiry_duration') or '30').strip().lower()

    if duration == 'custom_months':
        try:
            months = int((request.form.get('custom_months') or '').strip())
        except (TypeError, ValueError):
            return None
        if not 1 <= months <= 24:
            return None
        return (expiry.today_ist() + timedelta(days=months * 30)).strftime(DATE_FORMAT)

    if duration == 'custom_date':
        return expiry.normalize_expiry_date(request.form.get('expiry_date'))

    try:
        days = int(duration)
    except (TypeError, ValueError):
        return None
    if days not in (30, 60, 90, 180):
        return None
    return (expiry.today_ist() + timedelta(days=days)).strftime(DATE_FORMAT)


@app.route('/users/<user_id>/assign', methods=['POST'])
@admin_required
def assign_user_emails(user_id):
    expiry_date = _assignment_expiry_from_form()
    if not expiry_date:
        flash('Choose a valid expiry duration, month count, or calendar date.', 'danger')
        return redirect(url_for('user_detail', user_id=user_id))

    if _is_web_user_id(user_id):
        web_id = _get_web_user_id(user_id)
        if not _is_manageable_user(user_id):
            flash('You do not have permission to manage this user.', 'danger')
            return redirect(url_for('users_page'))
        emails = utils.parse_admin_emails(request.form.get('emails', ''))
        emails = _authorized_email_list(emails)
        assignments = [(email, expiry_date) for email in emails]
        added, already, invalid = storage.assign_web_user_emails_bulk(web_id, assignments)
        flash(f'Added {len(added)} email(s); already assigned {len(already)}; invalid {len(invalid)}.', 'success')
        return redirect(url_for('user_detail', user_id=user_id))
    else:
        try:
            uid = int(user_id)
        except ValueError:
            flash('Invalid user ID.', 'danger')
            return redirect(url_for('users_page'))
        if not _is_manageable_user(uid):
            flash('You do not have permission to manage this user.', 'danger')
            return redirect(url_for('users_page'))
        emails = utils.parse_admin_emails(request.form.get('emails', ''))
        emails = _authorized_email_list(emails)
        assignments = [(email, expiry_date) for email in emails]
        added, already, invalid = expiry.assign_emails_to_user_bulk(uid, assignments)
        flash(f'Added {len(added)} email(s); already assigned {len(already)}; invalid {len(invalid)}.', 'success')
        return redirect(url_for('user_detail', user_id=user_id))

@app.route('/users/<user_id>/bulk-remove', methods=['POST'])
@admin_required
def bulk_remove_user_emails(user_id):
    if _is_web_user_id(user_id):
        web_id = _get_web_user_id(user_id)
        if not _is_manageable_user(user_id):
            flash('You do not have permission to manage this user.', 'danger')
            return redirect(url_for('users_page'))
        emails = _authorized_email_list(utils.parse_admin_emails(request.form.get('emails', '')))
        removed = sum(storage.remove_web_user_email(web_id, email) for email in emails)
        flash(f'Removed {removed} email(s).', 'success')
        return redirect(url_for('user_detail', user_id=user_id))
    else:
        try:
            uid = int(user_id)
        except ValueError:
            flash('Invalid user ID.', 'danger')
            return redirect(url_for('users_page'))
        if not _is_manageable_user(uid):
            flash('You do not have permission to manage this user.', 'danger')
            return redirect(url_for('users_page'))
        emails = _authorized_email_list(utils.parse_admin_emails(request.form.get('emails', '')))
        removed = sum(expiry.remove_email_from_user(uid, email) for email in emails)
        flash(f'Removed {removed} email(s).', 'success')
        return redirect(url_for('user_detail', user_id=user_id))

@app.route('/users/<user_id>/bulk-expiry', methods=['POST'])
@admin_required
def bulk_update_user_expiry(user_id):
    if _is_web_user_id(user_id):
        web_id = _get_web_user_id(user_id)
        if not _is_manageable_user(user_id):
            flash('You do not have permission to manage this user.', 'danger')
            return redirect(url_for('users_page'))
        mode = request.form.get('mode', 'shared')
        raw_lines = request.form.get('emails', '')
        if mode == 'per_line':
            updates, invalid = expiry.parse_bulk_expiry_updates(raw_lines)
        else:
            shared_date = expiry.normalize_expiry_date(request.form.get('expiry_date'))
            emails = utils.parse_admin_emails(raw_lines)
            updates = [(email, shared_date) for email in emails] if shared_date else []
            invalid = [] if shared_date else emails
        updates = [(email, date) for email, date in updates if _admin_can_use_email(email)]
        changed = 0
        for email, date in updates:
            if storage.set_web_user_email_expiry(web_id, email, date):
                changed += 1
        flash(f'Updated {changed} email expiry date(s); invalid {len(invalid)}; not assigned {max(0, len(updates) - changed)}.', 'success')
        return redirect(url_for('user_detail', user_id=user_id))
    else:
        try:
            uid = int(user_id)
        except ValueError:
            flash('Invalid user ID.', 'danger')
            return redirect(url_for('users_page'))
        if not _is_manageable_user(uid):
            flash('You do not have permission to manage this user.', 'danger')
            return redirect(url_for('users_page'))
        mode = request.form.get('mode', 'shared')
        raw_lines = request.form.get('emails', '')
        if mode == 'per_line':
            updates, invalid = expiry.parse_bulk_expiry_updates(raw_lines)
        else:
            shared_date = expiry.normalize_expiry_date(request.form.get('expiry_date'))
            emails = utils.parse_admin_emails(raw_lines)
            updates = [(email, shared_date) for email in emails] if shared_date else []
            invalid = [] if shared_date else emails
        updates = [(email, date) for email, date in updates if _admin_can_use_email(email)]
        changed = sum(expiry.set_user_email_expiry(uid, email, date) for email, date in updates)
        flash(f'Updated {changed} email expiry date(s); invalid {len(invalid)}; not assigned {max(0, len(updates) - changed)}.', 'success')
        return redirect(url_for('user_detail', user_id=user_id))

@app.route('/users/<user_id>/replace', methods=['POST'])
@admin_required
def replace_user_emails(user_id):
    if _is_web_user_id(user_id):
        web_id = _get_web_user_id(user_id)
        if not _is_manageable_user(user_id):
            flash('You do not have permission to manage this user.', 'danger')
            return redirect(url_for('users_page'))
        replacements, invalid = expiry.parse_email_replacement_pairs(request.form.get('replacements', ''))
        changed = 0
        for old, new in replacements:
            if not _admin_can_use_email(old) or not _admin_can_use_email(new):
                continue
            old_expiry = storage.get_web_user_email_expiry(web_id, old)
            if old_expiry and not storage.get_web_user_email_expiry(web_id, new):
                if storage.remove_web_user_email(web_id, old):
                    added, _, _ = storage.assign_web_user_emails_bulk(web_id, [(new, old_expiry)])
                    changed += bool(added)
        flash(f'Replaced {changed} email(s); invalid {len(invalid)}.', 'success')
        return redirect(url_for('user_detail', user_id=user_id))
    else:
        try:
            uid = int(user_id)
        except ValueError:
            flash('Invalid user ID.', 'danger')
            return redirect(url_for('users_page'))
        if not _is_manageable_user(uid):
            flash('You do not have permission to manage this user.', 'danger')
            return redirect(url_for('users_page'))
        replacements, invalid = expiry.parse_email_replacement_pairs(request.form.get('replacements', ''))
        replacements = [(old, new) for old, new in replacements
                        if _admin_can_use_email(old) and _admin_can_use_email(new)]
        changed = sum(expiry.replace_user_email(uid, old, new) for old, new in replacements)
        flash(f'Replaced {changed} email(s); invalid {len(invalid)}.', 'success')
        return redirect(url_for('user_detail', user_id=user_id))

# ---------------------- Email Management (list all) ----------------------
def _parse_assignment_id(assignment_id):
    if not assignment_id:
        return None, None
    if isinstance(assignment_id, str):
        if assignment_id.startswith('web_'):
            parts = assignment_id.split('_', 2)
            if len(parts) == 3:
                return f"web_{parts[1]}", parts[2]
            return None, None
        elif '_' in assignment_id:
            user_id_str, email = assignment_id.split('_', 1)
            try:
                return int(user_id_str), email
            except ValueError:
                return None, None
    return None, None

@app.route('/emails')
@admin_required
def emails_page():
    query = request.args.get('q', '').strip().lower()
    filter_key = request.args.get('filter', 'all')
    current_user = get_web_user_by_id(session['user_id'])
    manageable_telegram, manageable_web = _manageable_scope()
    manageable_telegram = list(manageable_telegram)
    manageable_web = list(manageable_web)
    rows = []
    # Telegram emails
    for uid in manageable_telegram:
        email_map = storage.USER_EMAIL_ASSIGNMENTS.get(uid, {})
        if not isinstance(email_map, dict):
            continue
        for email, expiry_date in email_map.items():
            if not _admin_can_use_email(email):
                continue
            expiry_date = expiry.normalize_expiry_date(expiry_date)
            if query and query not in str(email).lower() and query not in str(uid).lower():
                continue
            if filter_key == 'active' and expiry.is_user_email_expired(uid, email):
                continue
            if filter_key == 'expired' and not expiry.is_user_email_expired(uid, email):
                continue
            if filter_key == 'tomorrow':
                tomorrow_str = (expiry.today_ist() + timedelta(days=1)).strftime(DATE_FORMAT)
                if expiry.normalize_expiry_date(expiry_date) != tomorrow_str:
                    continue
            if filter_key == 'next7':
                today_str = expiry.today_ist().strftime(DATE_FORMAT)
                end_date_str = (expiry.today_ist() + timedelta(days=7)).strftime(DATE_FORMAT)
                if not expiry_date or not (today_str <= expiry_date <= end_date_str):
                    continue
            identity = get_user_display_identity(uid)
            username = identity['username']
            full_name = identity['full_name']
            rows.append({
                'id': f"{uid}_{email}",
                'email_norm': email,
                'user_id': uid,
                'username': username,
                'full_name': full_name,
                'expiry_date': expiry_date,
                'status': 'expired' if expiry.is_user_email_expired(uid, email) else 'active',
                'type': 'telegram'
            })
    # Web emails
    for web_id in manageable_web:
        email_map = storage.WEB_USER_EMAIL_ASSIGNMENTS.get(web_id, {})
        if not isinstance(email_map, dict):
            continue
        for email, expiry_date in email_map.items():
            if not _admin_can_use_email(email):
                continue
            expiry_date = expiry.normalize_expiry_date(expiry_date)
            if query and query not in str(email).lower() and query not in str(web_id).lower():
                continue
            try:
                exp_date = expiry.parse_expiry_date(expiry_date) if expiry_date else None
                status = 'expired' if exp_date and exp_date < expiry.today_ist() else 'active'
            except:
                status = 'active'
            if filter_key == 'active' and status != 'active':
                continue
            if filter_key == 'expired' and status != 'expired':
                continue
            if filter_key == 'tomorrow':
                tomorrow_str = (expiry.today_ist() + timedelta(days=1)).strftime(DATE_FORMAT)
                if expiry.normalize_expiry_date(expiry_date) != tomorrow_str:
                    continue
            if filter_key == 'next7':
                today_str = expiry.today_ist().strftime(DATE_FORMAT)
                end_date_str = (expiry.today_ist() + timedelta(days=7)).strftime(DATE_FORMAT)
                if not expiry_date or not (today_str <= expiry_date <= end_date_str):
                    continue
            conn = sqlite3.connect(WEB_DB_PATH)
            c = conn.cursor()
            c.execute('SELECT username, full_name FROM web_users WHERE id = ?', (web_id,))
            row = c.fetchone()
            conn.close()
            username = row[0] if row else f'web_{web_id}'
            full_name = row[1] if row else ''
            rows.append({
                'id': f"web_{web_id}_{email}",
                'email_norm': email,
                'user_id': f"web_{web_id}",
                'username': username,
                'full_name': full_name,
                'expiry_date': expiry_date,
                'status': status,
                'type': 'web'
            })
    rows.sort(key=lambda x: x['expiry_date'] or '9999-12-31')
    return render_template('emails.html', rows=rows, today=datetime.now(IST).strftime(DATE_FORMAT), q=query, filter_key=filter_key)

@app.route('/emails/bulk-action', methods=['POST'])
@admin_required
def bulk_email_action():
    bulk_action = request.form.get('bulk_action')
    assignment_ids = request.form.getlist('assignment_ids')
    bulk_expiry_date = request.form.get('bulk_expiry_date')
    current_user = get_web_user_by_id(session['user_id'])
    manageable_telegram, manageable_web = _manageable_scope()

    if not assignment_ids:
        flash('No emails selected.', 'warning')
        return redirect(url_for('emails_page'))

    changed = 0
    for assignment_id in assignment_ids:
        user_id, email = _parse_assignment_id(assignment_id)
        if not user_id or not email:
            continue
        if not _email_action_allowed(user_id, email):
            continue
        web_id = _get_web_user_id(user_id)
        if web_id is not None:
            if web_id not in manageable_web:
                continue
            if bulk_action == 'remove':
                if storage.remove_web_user_email(web_id, email):
                    changed += 1
            elif bulk_action == 'renew':
                current_expiry = storage.get_web_user_email_expiry(web_id, email)
                if current_expiry:
                    new_expiry = expiry.add_exact_subscription_days(current_expiry, expiry.DEFAULT_EXPIRY_DAYS)
                    if storage.set_web_user_email_expiry(web_id, email, new_expiry):
                        changed += 1
            elif bulk_action == 'expiry' and bulk_expiry_date:
                if storage.set_web_user_email_expiry(web_id, email, bulk_expiry_date):
                    changed += 1
        else:
            uid = int(user_id)
            if uid not in manageable_telegram:
                continue
            if bulk_action == 'remove':
                if expiry.remove_email_from_user(uid, email):
                    changed += 1
            elif bulk_action == 'renew':
                current_expiry = expiry.get_user_email_expiry(uid, email)
                if current_expiry:
                    new_expiry = expiry.add_exact_subscription_days(current_expiry, expiry.DEFAULT_EXPIRY_DAYS)
                    if expiry.set_user_email_expiry(uid, email, new_expiry):
                        changed += 1
            elif bulk_action == 'expiry' and bulk_expiry_date:
                if expiry.set_user_email_expiry(uid, email, bulk_expiry_date):
                    changed += 1

    flash(f'Applied bulk action to {changed} email(s).', 'success')
    return redirect(url_for('emails_page'))

@app.route('/emails/update-expiry/<assignment_id>', methods=['POST'])
@admin_required
def update_assignment_expiry(assignment_id):
    user_id, email = _parse_assignment_id(assignment_id)
    if not user_id or not email:
        flash('Invalid assignment.', 'danger')
        return redirect(url_for('emails_page'))
    if not _email_action_allowed(user_id, email):
        flash('You are not allowed to manage this email.', 'danger')
        return redirect(url_for('emails_page'))
    new_expiry = request.form.get('expiry_date')
    if not new_expiry:
        flash('Expiry date required.', 'danger')
        return redirect(url_for('emails_page'))
    web_id = _get_web_user_id(user_id)
    if web_id is not None:
        if storage.set_web_user_email_expiry(web_id, email, new_expiry):
            flash('Expiry updated.', 'success')
        else:
            flash('Could not update expiry.', 'danger')
    else:
        try:
            uid = int(user_id)
        except ValueError:
            flash('Invalid user ID.', 'danger')
            return redirect(url_for('emails_page'))
        if expiry.set_user_email_expiry(uid, email, new_expiry):
            flash('Expiry updated.', 'success')
        else:
            flash('Could not update expiry.', 'danger')
    return redirect(url_for('emails_page'))

@app.route('/emails/renew/<assignment_id>', methods=['POST'])
@admin_required
def renew_assignment(assignment_id):
    user_id, email = _parse_assignment_id(assignment_id)
    if not user_id or not email:
        flash('Invalid assignment.', 'danger')
        return redirect(url_for('emails_page'))
    if not _email_action_allowed(user_id, email):
        flash('You are not allowed to manage this email.', 'danger')
        return redirect(url_for('emails_page'))
    web_id = _get_web_user_id(user_id)
    if web_id is not None:
        current_expiry = storage.get_web_user_email_expiry(web_id, email)
        if current_expiry:
            new_expiry = expiry.add_exact_subscription_days(current_expiry, expiry.DEFAULT_EXPIRY_DAYS)
            if storage.set_web_user_email_expiry(web_id, email, new_expiry):
                flash('Email renewed successfully.', 'success')
                return redirect(url_for('emails_page'))
    else:
        try:
            uid = int(user_id)
        except ValueError:
            flash('Invalid user ID.', 'danger')
            return redirect(url_for('emails_page'))
        current_expiry = expiry.get_user_email_expiry(uid, email)
        if current_expiry:
            new_expiry = expiry.add_exact_subscription_days(current_expiry, expiry.DEFAULT_EXPIRY_DAYS)
            if expiry.set_user_email_expiry(uid, email, new_expiry):
                flash('Email renewed successfully.', 'success')
                return redirect(url_for('emails_page'))
    flash('Could not renew email.', 'danger')
    return redirect(url_for('emails_page'))

@app.route('/emails/remove/<assignment_id>', methods=['POST'])
@admin_required
def remove_assignment(assignment_id):
    user_id, email = _parse_assignment_id(assignment_id)
    if not user_id or not email:
        flash('Invalid assignment.', 'danger')
        return redirect(url_for('emails_page'))
    if not _email_action_allowed(user_id, email):
        flash('You are not allowed to manage this email.', 'danger')
        return redirect(url_for('emails_page'))
    web_id = _get_web_user_id(user_id)
    if web_id is not None:
        if storage.remove_web_user_email(web_id, email):
            flash('Email removed.', 'success')
        else:
            flash('Could not remove email.', 'danger')
    else:
        try:
            uid = int(user_id)
        except ValueError:
            flash('Invalid user ID.', 'danger')
            return redirect(url_for('emails_page'))
        if expiry.remove_email_from_user(uid, email):
            flash('Email removed.', 'success')
        else:
            flash('Could not remove email.', 'danger')
    return redirect(url_for('emails_page'))

# ---------------------- Renewals (list expiring tomorrow for both) ----------------------
@app.route('/renewals')
@admin_required
def renewals_page():
    tomorrow_str = (expiry.today_ist() + timedelta(days=1)).strftime(DATE_FORMAT)
    current_user = get_web_user_by_id(session['user_id'])
    manageable_telegram, manageable_web = _manageable_scope()
    groups = []
    # Telegram users
    for uid in manageable_telegram:
        email_map = storage.USER_EMAIL_ASSIGNMENTS.get(uid, {})
        if isinstance(email_map, dict):
            expiring = [email for email, ed in email_map.items() if expiry.normalize_expiry_date(ed) == tomorrow_str]
            if expiring:
                identity = get_user_display_identity(uid)
                username = identity['username']
                full_name = identity['full_name']
                groups.append({
                    'user_id': uid,
                    'username': username,
                    'full_name': full_name,
                    'email_count': len(expiring),
                    'type': 'telegram'
                })
    # Web users
    for web_id in manageable_web:
        email_map = storage.WEB_USER_EMAIL_ASSIGNMENTS.get(web_id, {})
        if isinstance(email_map, dict):
            expiring = [email for email, ed in email_map.items() if expiry.normalize_expiry_date(ed) == tomorrow_str]
            if expiring:
                conn = sqlite3.connect(WEB_DB_PATH)
                c = conn.cursor()
                c.execute('SELECT username, full_name FROM web_users WHERE id = ?', (web_id,))
                row = c.fetchone()
                conn.close()
                username = row[0] if row else f'web_{web_id}'
                full_name = row[1] if row else ''
                groups.append({
                    'user_id': f"web_{web_id}",
                    'username': username,
                    'full_name': full_name,
                    'email_count': len(expiring),
                    'type': 'web'
                })
    history = []
    return render_template('renewals.html', tomorrow=tomorrow_str, groups=groups, history=history)

# ---------------------- Search ----------------------
@app.route('/search')
def search_page():
    categories = {
        'login_code': {'label': 'Login Code', 'icon': '🔑', 'permission': 'Login Code'},
        'reset': {'label': 'Reset Link', 'icon': '🔒', 'permission': 'Reset'},
        'household': {'label': 'Household', 'icon': '🏠', 'permission': 'Household'},
        'verify_email': {'label': 'Verify Email', 'icon': '✉️', 'permission': 'Verify Email'},
        'tv_login': {'label': 'TV Login', 'icon': '📺', 'permission': 'TV Login'},
        'verification_code': {'label': 'Verification Code', 'icon': '🔢', 'permission': 'Verification Code'},
        'verification_code_after_login': {'label': 'Verification Code After Login', 'icon': '🔐', 'permission': 'Verification Code After Login'},
    }
    for key in categories:
        categories[key]['needs_code'] = not category_access_ok(key)
    return render_template('search.html', categories=categories)


@app.route('/api/unlock-category', methods=['POST'])
def unlock_category():
    data = request.get_json(silent=True) or {}
    key = str(data.get('category', '')).strip()
    if key not in CATEGORY_KEYS:
        return jsonify({'ok': False, 'error': 'Invalid category'}), 400
    if not category_protection_enabled(key) or not category_has_code(key):
        _mark_category_unlocked(key)
        return jsonify({'ok': True})
    code = str(data.get('code', ''))
    stored = get_app_setting(f'cat_hash_{key}', '')
    if stored and check_password_hash(stored, code):
        _mark_category_unlocked(key)
        return jsonify({'ok': True})
    return jsonify({'ok': False, 'error': 'Incorrect code for this category.'}), 403

@app.route('/api/search', methods=['POST'])
def api_search():
    data = request.get_json()
    category_key = data.get('category')
    emails_text = data.get('emails', '').strip()
    if not emails_text:
        return jsonify({'ok': False, 'error': 'No emails provided'}), 400

    if category_key not in CATEGORY_KEYS:
        return jsonify({'ok': False, 'error': 'Invalid category'}), 400

    if not category_access_ok(category_key):
        return jsonify({
            'ok': False,
            'error': f"This category is protected. Enter the access code for {category_label(category_key)} first.",
        }), 403

    cat_map = {
        'login_code': 'Login Code',
        'reset': 'Reset',
        'household': 'Household',
        'verify_email': 'Verify Email',
        'tv_login': 'TV Login',
        'verification_code': 'Verification Code',
        'verification_code_after_login': 'Verification Code After Login'
    }
    category = cat_map.get(category_key)
    if not category:
        return jsonify({'ok': False, 'error': 'Invalid category'}), 400

    def _classify(term):
        term = term.strip().lower().lstrip('@').strip()
        if re.fullmatch(r'[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}', term):
            return 'email'
        if re.fullmatch(r'[a-zA-Z0-9\-]+(\.[a-zA-Z0-9\-]+)+', term):
            return 'domain'
        return None

    lines = [line.strip().lower() for line in re.split(r'[,\n]+', emails_text) if line.strip()]
    if not lines:
        return jsonify({'ok': False, 'error': 'No valid emails found'}), 400

    class GuestUser:
        id = 0
        identity = {
            'id': 0,
            'type': 'web',
            'username': 'guest',
            'full_name': 'Guest',
            'telegram_id': None,
        }
    guest = GuestUser()

    results = []
    for raw_term in lines:
        term_type = _classify(raw_term)
        if term_type is None:
            results.append({
                'email': raw_term,
                'status': 'error',
                'result': 'Please provide a valid email address or domain.',
                'fetch_time': 0,
                'items': []
            })
            continue

        if term_type == 'email':
            email = raw_term
            content, fetch_time = email_fetcher.fetch_email_for_account(email, category)
            status = 'found' if 'Error:' not in content and 'No new' not in content and 'No relevant' not in content else 'not_found'
            try:
                log_user_access(guest, category, email, fetch_time, content, notify=False)
            except Exception as e:
                logger.error(f"Audit log failed for {email}: {e}")
            results.append({
                'email': email,
                'status': status,
                'result': content,
                'fetch_time': fetch_time,
                'items': _extract_search_items(category, content) if status == 'found' else []
            })
        else:
            # MODE 2: domain search -> mailbox mapped to the domain only.
            domain = raw_term
            rows, error, fetch_time = email_fetcher.fetch_emails_for_domain(domain, category)
            if error:
                try:
                    log_user_access(guest, category, domain, fetch_time, error, notify=False)
                except Exception as e:
                    logger.error(f"Audit log failed for {domain}: {e}")
                results.append({
                    'email': domain,
                    'status': 'error',
                    'result': error,
                    'fetch_time': fetch_time,
                    'items': []
                })
                continue
            if not rows:
                try:
                    log_user_access(guest, category, domain, fetch_time, 'No matching email found.', notify=False)
                except Exception as e:
                    logger.error(f"Audit log failed for {domain}: {e}")
                results.append({
                    'email': domain,
                    'status': 'not_found',
                    'result': 'No matching email found.',
                    'fetch_time': fetch_time,
                    'items': []
                })
                continue
            for recipient, content, row_time in rows:
                try:
                    log_user_access(guest, category, recipient, row_time, content, notify=False)
                except Exception as e:
                    logger.error(f"Audit log failed for {recipient}: {e}")
                results.append({
                    'email': recipient,
                    'status': 'found',
                    'result': content,
                    'fetch_time': row_time,
                    'items': _extract_search_items(category, content)
                })

    return jsonify({'ok': True, 'results': results})


def _extract_search_items(category, content):
    """Extract the code/link items from a found result using existing logic."""
    items = []
    if not content:
        return items
    if 'Login Code' in category:
        code = extractors.extract_login_code(content)
        if code != "No 4-digit code found.":
            items.append(code)
    elif category == 'Verification Code':
        code = extractors.extract_verification_code(content)
        if code != "No 6-digit verification code found.":
            items.append(code)
    elif category == 'Verification Code After Login':
        code = extractors.extract_verification_code_after_login('', content)
        if code:
            items.append(code)
    elif 'Reset' in category:
        link = extractors.extract_reset_link(content)
        if link != "No reset link found.":
            items.append(link)
    elif 'Household' in category:
        links = extractors.extract_household_links(content)
        if links != "No household links found.":
            items = links.split('\n')
    elif 'Verify Email' in category:
        link = extractors.extract_verify_email_link(content)
        if link != "No verification link found.":
            items.append(link)
    elif 'TV Login' in category:
        link = extractors.extract_tv_login_link(content)
        if link != "No TV login link found.":
            items.append(link)
    return items

# ---------------------- My Emails (fixed JSON serialization) ----------------------
@app.route('/my-emails')
@login_required
def my_emails_page():
    user = get_web_user_by_id(session['user_id'])
    telegram_id = normalize_telegram_id(user.get('telegram_id'))
    if telegram_id:
        emails = []
        for email in storage.get_user_assigned_emails_with_expired(telegram_id):
            expiry_date = expiry.normalize_expiry_date(storage.get_user_email_expiry(telegram_id, email))
            emails.append({'email_norm': email, 'expiry_date': expiry_date, 'status': 'expired' if expiry.is_user_email_expired(telegram_id, email) else 'active'})
        emails.sort(key=lambda x: x['expiry_date'] or '9999-12-31')
    else:
        web_id = user['id']
        email_map = storage.WEB_USER_EMAIL_ASSIGNMENTS.get(web_id, {})
        emails = []
        for email, expiry_date in email_map.items():
            try:
                exp_date = expiry.parse_expiry_date(expiry_date)
                status = 'expired' if exp_date < expiry.today_ist() else 'active'
            except:
                status = 'active'
            emails.append({'email_norm': email, 'expiry_date': expiry_date, 'status': status})
        emails.sort(key=lambda x: x['expiry_date'] or '9999-12-31')

    now = datetime.now(IST)
    month = request.args.get('month', now.strftime('%Y-%m'))
    try:
        y, m = map(int, month.split('-'))
        current_month = datetime(y, m, 1)
    except:
        current_month = now.replace(day=1)
    import calendar
    cal = calendar.Calendar(firstweekday=0)
    month_days = cal.monthdayscalendar(current_month.year, current_month.month)
    weeks = []
    for week in month_days:
        week_cells = []
        for day in week:
            if day == 0:
                # Out-of-month days – provide empty JSON-serializable values
                week_cells.append({
                    'date': None,
                    'date_str': '',
                    'in_month': False,
                    'is_today': False,
                    'emails': [],
                    'emails_json': []   # ensure JSON serializable
                })
            else:
                date_obj = current_month.replace(day=day)
                date_str = date_obj.strftime(DATE_FORMAT)
                day_emails = [e for e in emails if e['expiry_date'] == date_str]
                # Convert to plain dicts to avoid Undefined issues in JSON
                emails_json = [{'email': e['email_norm'], 'status': e['status']} for e in day_emails]
                week_cells.append({
                    'date': date_obj,
                    'date_str': date_str,
                    'in_month': True,
                    'is_today': date_str == now.strftime(DATE_FORMAT),
                    'emails': day_emails,
                    'emails_json': emails_json
                })
        weeks.append(week_cells)
    prev_month = (current_month - timedelta(days=1)).replace(day=1).strftime('%Y-%m')
    next_month = (current_month + timedelta(days=32)).replace(day=1).strftime('%Y-%m')
    month_count = len([e for e in emails if e['expiry_date'] and e['expiry_date'] >= now.strftime(DATE_FORMAT) and e['expiry_date'] <= (now + timedelta(days=30)).strftime(DATE_FORMAT)])
    return render_template('my_emails.html',
                           emails=emails,
                           today=now.strftime(DATE_FORMAT),
                           month_count=month_count,
                           current_month=current_month,
                           weeks=weeks,
                           prev_month=prev_month,
                           next_month=next_month)

# ---------------------- Admin Actions ----------------------
@app.route('/renew/user/<user_id>', methods=['POST'])
@admin_required
def renew_user_tomorrow(user_id):
    if _is_web_user_id(user_id):
        web_id = _get_web_user_id(user_id)
        tomorrow_str = (expiry.today_ist() + timedelta(days=1)).strftime(DATE_FORMAT)
        email_map = storage.WEB_USER_EMAIL_ASSIGNMENTS.get(web_id, {})
        expiring = [email for email, ed in email_map.items() if expiry.normalize_expiry_date(ed) == tomorrow_str]
        renewed = 0
        for email in expiring:
            current_expiry = storage.get_web_user_email_expiry(web_id, email)
            if current_expiry:
                new_expiry = expiry.add_exact_subscription_days(current_expiry, expiry.DEFAULT_EXPIRY_DAYS)
                if storage.set_web_user_email_expiry(web_id, email, new_expiry):
                    renewed += 1
        flash(f'Renewed {renewed} emails for web user.', 'success')
        return redirect(url_for('renewals_page'))
    else:
        try:
            uid = int(user_id)
        except ValueError:
            flash('Invalid user ID.', 'danger')
            return redirect(url_for('renewals_page'))
        tomorrow_str = (expiry.today_ist() + timedelta(days=1)).strftime(DATE_FORMAT)
        renewed, skipped = expiry.renew_emails_for_user_on_date(uid, tomorrow_str, admin_user_id=get_current_telegram_id())
        flash(f'Renewed {len(renewed)} emails. Skipped {len(skipped)}.', 'success')
        return redirect(url_for('renewals_page'))

@app.route('/logs')
@admin_required
def logs_page():
    rows = _recent_searches(limit=500)
    searches = []
    events = []
    for item in rows:
        status = item['status']
        searches.append(item)
        events.append({
            'created_at': item['created_at'],
            'message': f"{item['display_name']} ({item['user_type']} ID: {item['user_id']}) accessed {item['email']}",
            'event_type': item['category'],
        })
    return render_template('logs.html', events=events, searches=searches)

@app.route('/settings')
@admin_required
def settings_page():
    categories = []
    for key in CATEGORY_KEYS:
        categories.append({
            'key': key,
            'label': category_label(key),
            'enabled': category_protection_enabled(key),
            'has_code': category_has_code(key),
        })
    return render_template('settings.html', categories=categories, settings=[])


@app.route('/settings', methods=['POST'])
@admin_required
def settings_save():
    action = request.form.get('action')
    key = str(request.form.get('category', '')).strip()
    if key not in CATEGORY_KEYS:
        flash('Unknown category.', 'danger')
        return redirect(url_for('settings_page'))

    if action == 'category_protection':
        enabled = request.form.get('enabled') == 'on'
        if enabled and not category_has_code(key):
            flash(f'Set a private code for {category_label(key)} first.', 'danger')
        else:
            set_app_setting(f'cat_enabled_{key}', '1' if enabled else '0')
            flash(f"{category_label(key)} protection turned {'on.' if enabled else 'off.'}", 'success')
    elif action == 'set_category_code':
        code = request.form.get('code', '')
        if len(code) < 4:
            flash('The private code must be at least 4 characters.', 'danger')
        else:
            set_app_setting(f'cat_hash_{key}', generate_password_hash(code))
            set_app_setting(f'cat_enabled_{key}', '1')
            flash(f'Private code set for {category_label(key)} and protection enabled.', 'success')
    return redirect(url_for('settings_page'))


@app.route('/admin/change-password', methods=['POST'])
@admin_required
def change_admin_password():
    user = get_web_user_by_id(session['user_id'])
    current = request.form.get('current_password', '')
    new_password = request.form.get('new_password', '')
    confirm = request.form.get('confirm_password', '')
    if not _check_user_password(user, current):
        flash('Current password is incorrect.', 'danger')
        return redirect(url_for('settings_page'))
    if new_password != confirm:
        flash('New passwords do not match.', 'danger')
        return redirect(url_for('settings_page'))
    if not is_strong_password(new_password):
        flash('Password must be at least 8 characters, include uppercase, lowercase, a digit, and a special character.', 'danger')
        return redirect(url_for('settings_page'))
    with sqlite3.connect(WEB_DB_PATH) as conn:
        conn.execute('UPDATE web_users SET password_hash = ? WHERE id = ?',
                     (generate_password_hash(new_password), user['id']))
    flash('Your login password was updated successfully.', 'success')
    return redirect(url_for('settings_page'))

# ---------------------- Outlook Mailbox Management (Microsoft OAuth) ----------------------
@app.route('/admin/mailboxes')
@admin_required
def mailboxes_page():
    mailboxes = mailbox_manager.list_mailboxes()
    return render_template(
        'mailboxes.html',
        mailboxes=mailboxes,
        ms_configured=microsoft_auth.microsoft_config_present(),
        ms_missing=microsoft_auth.missing_config_vars(),
        encryption_ready=mailbox_crypto.is_encryption_ready(),
    )


@app.route('/admin/mailboxes/export')
@admin_required
def mailboxes_export():
    import io
    from flask import send_file
    payload = json.dumps(mailbox_manager.export_mailboxes(), indent=2).encode('utf-8')
    return send_file(io.BytesIO(payload), mimetype='application/json', as_attachment=True,
                     download_name='outlook_mailboxes_export.json')


@app.route('/admin/mailboxes/import', methods=['POST'])
@admin_required
def mailboxes_import():
    upload = request.files.get('export_file')
    if not upload or not upload.filename:
        flash('Choose an export file first.', 'danger')
        return redirect(url_for('mailboxes_page'))
    try:
        data = json.loads(upload.read(2_000_000).decode('utf-8'))
        summary = mailbox_manager.import_mailboxes(data)
    except (ValueError, UnicodeDecodeError) as exc:
        flash(f'Import failed: {exc}', 'danger')
        return redirect(url_for('mailboxes_page'))
    flash(f"Imported {len(summary['added'])} mailbox(es) with {summary['domains_added']} domain(s). "
          f"Skipped {len(summary['skipped_mailboxes'])} already present mailbox(es) and "
          f"{len(summary['domains_skipped'])} already mapped domain(s). Click Test on each imported mailbox.",
          'success')
    return redirect(url_for('mailboxes_page'))


@app.route('/auth/microsoft/start')
@admin_required
def microsoft_oauth_start():
    if not microsoft_auth.microsoft_config_present():
        flash('Microsoft OAuth is not configured. Check MICROSOFT_CLIENT_ID, MICROSOFT_CLIENT_SECRET and MICROSOFT_REDIRECT_URI.', 'danger')
        return redirect(url_for('mailboxes_page'))
    if not mailbox_crypto.is_encryption_ready():
        flash('MAILBOX_ENCRYPTION_KEY is not set. OAuth tokens cannot be stored securely, so Microsoft sign-in is disabled.', 'danger')
        return redirect(url_for('mailboxes_page'))
    state = microsoft_auth.generate_oauth_state()
    session['microsoft_oauth_state'] = state
    authorize_url = microsoft_auth.build_authorize_url(state)
    return redirect(authorize_url)


@app.route('/auth/microsoft/callback')
@app.route('/admin/outlook/oauth/callback')
@admin_required
def microsoft_oauth_callback():
    expected_state = session.pop('microsoft_oauth_state', None)
    supplied_state = request.args.get('state')
    if not expected_state or not supplied_state or not secrets.compare_digest(str(expected_state), str(supplied_state)):
        flash('Microsoft sign-in failed: invalid OAuth state. Please try again.', 'danger')
        return redirect(url_for('mailboxes_page'))

    if request.args.get('error'):
        flash(f"Microsoft sign-in failed: {request.args.get('error_description') or request.args.get('error')}", 'danger')
        return redirect(url_for('mailboxes_page'))

    auth_code = request.args.get('code')
    if not auth_code:
        flash('Microsoft sign-in failed: no authorization code was returned.', 'danger')
        return redirect(url_for('mailboxes_page'))

    try:
        token_data = microsoft_auth.exchange_code_for_token(auth_code)
    except microsoft_auth.MicrosoftOAuthError as exc:
        logger.error('Microsoft OAuth code exchange failed: %s', exc)
        flash('Microsoft sign-in failed. The authorization code could not be exchanged. Try again.', 'danger')
        return redirect(url_for('mailboxes_page'))

    access_token = token_data.get('access_token')
    refresh_token = token_data.get('refresh_token')
    expires_in = token_data.get('expires_in')
    if not access_token:
        flash('Microsoft sign-in failed: no access token was returned.', 'danger')
        return redirect(url_for('mailboxes_page'))

    try:
        mailbox_email = microsoft_graph.get_signed_in_user(access_token)
    except microsoft_auth.MicrosoftGraphError as exc:
        logger.error('Could not resolve signed-in mailbox: %s', exc)
        flash('Microsoft sign-in failed: could not read the mailbox identity.', 'danger')
        return redirect(url_for('mailboxes_page'))

    mailbox_manager.create_or_update_mailbox(mailbox_email, access_token, refresh_token, expires_in)
    flash(f'Microsoft mailbox {mailbox_email} connected successfully.', 'success')
    return redirect(url_for('mailboxes_page'))


@app.route('/admin/mailboxes/<int:mailbox_id>/add-domain', methods=['POST'])
@admin_required
def mailbox_add_domain(mailbox_id):
    domain = (request.form.get('domain') or '').strip()
    ok, message = mailbox_manager.add_domain(mailbox_id, domain)
    flash(message, 'success' if ok else 'danger')
    return redirect(url_for('mailboxes_page'))


@app.route('/admin/mailboxes/<int:mailbox_id>/remove-domain/<int:domain_id>', methods=['POST'])
@admin_required
def mailbox_remove_domain(mailbox_id, domain_id):
    if mailbox_manager.remove_domain(domain_id):
        flash('Domain mapping removed.', 'success')
    else:
        flash('Domain mapping not found.', 'danger')
    return redirect(url_for('mailboxes_page'))


@app.route('/admin/mailboxes/<int:mailbox_id>/test', methods=['POST'])
@admin_required
def mailbox_test(mailbox_id):
    ok, message = mailbox_manager.test_mailbox(mailbox_id)
    flash(message, 'success' if ok else 'danger')
    return redirect(url_for('mailboxes_page'))


@app.route('/admin/mailboxes/<int:mailbox_id>/remove', methods=['POST'])
@admin_required
def mailbox_remove(mailbox_id):
    mailbox = mailbox_manager.get_mailbox(mailbox_id)
    if mailbox is None:
        flash('Mailbox not found.', 'danger')
        return redirect(url_for('mailboxes_page'))
    if mailbox_manager.remove_mailbox(mailbox_id):
        flash(f'Mailbox {mailbox["email"]} and its domain mappings were removed.', 'success')
    else:
        flash('Mailbox could not be removed.', 'danger')
    return redirect(url_for('mailboxes_page'))

@app.route('/download-data')
@admin_required
def download_data():
    import io
    import zipfile
    from flask import send_file

    in_memory = io.BytesIO()
    with zipfile.ZipFile(in_memory, 'w', zipfile.ZIP_DEFLATED) as zf:
        path = SQLITE_DB_PATH
        if os.path.exists(path):
            with open(path, 'rb') as fh:
                zf.writestr(os.path.basename(path), fh.read())
    in_memory.seek(0)
    return send_file(in_memory, mimetype='application/zip', as_attachment=True, download_name='dashboard_data.zip')

# ---------------------- API Token management routes ----------------------
@app.route('/profile/generate-api-token', methods=['POST'])
@login_required
def generate_api_token():
    user = get_web_user_by_id(session['user_id'])
    token = storage.generate_web_api_token(user['id'])
    if token:
        flash('API token generated.', 'success')
    else:
        flash('Failed to generate token.', 'danger')
    return redirect(url_for('profile'))

@app.route('/profile/regenerate-api-token', methods=['POST'])
@login_required
def regenerate_api_token():
    user = get_web_user_by_id(session['user_id'])
    token = storage.generate_web_api_token(user['id'])
    if token:
        flash('API token regenerated.', 'success')
    else:
        flash('Failed to regenerate token.', 'danger')
    return redirect(url_for('profile'))

# ---------------------- Hold monitor (Netflix payment on hold) ----------------------
@app.template_filter('ist_dt')
def ist_dt_filter(value):
    """Format an ISO timestamp (UTC) as an IST date/time string."""
    if not value:
        return '—'
    try:
        parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return str(value)
    if parsed.tzinfo is None:
        parsed = UTC.localize(parsed)
    return parsed.astimezone(IST).strftime('%d %b %Y, %I:%M %p IST')


@app.template_filter('flag')
def flag_filter(code):
    return hold_rules.flag_emoji(code)


@app.template_filter('country_name')
def country_name_filter(code):
    entry = extractors.FLAG_EMOJIS.get((code or '').upper())
    return entry[2] if entry else (code or '')


@app.route('/info')
@admin_required
def hold_info():
    return render_template(
        'hold_info.html',
        status=hold_monitor.get_status(),
        holds=hold_monitor.list_hold_accounts(),
        cleared=hold_monitor.list_recently_cleared(),
        errors=hold_monitor.list_check_errors(),
        subjects=hold_monitor.get_subjects(),
        builtin_subjects=hold_monitor.get_builtin_subjects(),
        seen_subjects=hold_monitor.list_seen_subjects(),
        lookback_days=hold_monitor.get_lookback_days(),
    )


@app.route('/info/check-now', methods=['POST'])
@admin_required
def hold_check_now():
    days = hold_monitor.get_lookback_days()
    if hold_monitor.run_check_async('manual'):
        flash(f'Check started (scanning last {days} days).', 'success')
    else:
        flash('A check is already running.', 'danger')
    return redirect(url_for('hold_info'))


@app.route('/info/progress')
@admin_required
def hold_progress():
    status = hold_monitor.get_status()
    running = status['running']
    return jsonify({
        'running': bool(running),
        'checked': running['checked'] if running else 0,
        'errors': running['errors'] if running else 0,
        'total': running['total'] if running else 0,
    })


@app.route('/info/settings', methods=['POST'])
@admin_required
def hold_settings_save():
    subjects = hold_monitor.set_subjects(request.form.get('subjects', '').splitlines())
    raw_days = request.form.get('lookback_days')
    if raw_days:
        try:
            hold_monitor.set_lookback_days(int(raw_days))
        except ValueError:
            pass
    days = hold_monitor.get_lookback_days()
    flash(f'Saved ({days}-day window, {len(subjects)} extra hold subject(s)).', 'success')
    return redirect(url_for('hold_info'))


@app.route('/info/seen-subject', methods=['POST'])
@admin_required
def hold_seen_subject_action():
    subject = request.form.get('subject', '').strip()
    if subject and request.form.get('action') == 'add':
        hold_monitor.add_subject(subject)
        flash('Added as a hold subject. It will be used from the next check.', 'success')
    elif subject:
        hold_monitor.dismiss_seen_subject(subject)
    return redirect(url_for('hold_info'))


# ---------------------- Error Handlers ----------------------
@app.errorhandler(404)
def not_found(e):
    return render_template('error.html', code=404, title='Page Not Found', message='The requested page does not exist.'), 404

@app.errorhandler(500)
def server_error(e):
    return render_template('error.html', code=500, title='Server Error', message='An internal error occurred.'), 500

_BOT_LOCK_FILE = None


def start_bot_worker():
    """Start the Telegram bot worker when BOT_TOKEN is configured.

    Uses an exclusive file lock so that, under gunicorn with multiple workers,
    only one worker polls Telegram (avoids 409 conflicts from getUpdates).
    """
    from email_bot.config import bot, DATA_DIR
    if bot is None:
        logger.info('Web-only mode: Telegram bot worker disabled.')
        return None
    global _BOT_LOCK_FILE
    lock_path = os.path.join(DATA_DIR, 'reset_csv_bot.lock')
    try:
        import fcntl
        lock_file = open(lock_path, 'w')
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (OSError, ImportError):
        logger.info('Telegram bot worker: another process holds the lock; skipping polling.')
        return None
    _BOT_LOCK_FILE = lock_file
    reset_csv_bot.start_polling()
    logger.info('Telegram bot worker started.')
    return bot

def init_runtime():
    storage.init_sqlite_database()
    storage.load_approved_users()
    storage.load_sub_admin_users()
    storage.load_sub_admin_assignments()
    storage.load_user_email_assignments()
    storage.load_web_user_email_assignments()
    storage.load_renewal_decisions()
    storage.load_admin_expiry_permissions()

init_runtime()
hold_monitor.init_schema()
hold_monitor.start_scheduler()

start_bot_worker()

if __name__ == '__main__':
    port = int(os.environ.get('PORT') or os.environ.get('FLASK_PORT', 5000))
    app.run(host='0.0.0.0', port=port, debug=False, threaded=True, use_reloader=False)