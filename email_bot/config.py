"""Imports, environment validation, logging, data directory, and TeleBot creation.

Loaded by email_bot.main into one shared runtime context.
"""

import os
import sys
import logging
from dotenv import load_dotenv
from telebot import TeleBot, types
from datetime import datetime, timedelta
import pytz
import re
import threading
import time
import html
import concurrent.futures

# Load environment variables
load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_ID = os.getenv("ADMIN_ID")
ADMIN_CHANNEL_ID = os.getenv("ADMIN_CHANNEL_ID", "").strip()
PUBLIC_API_URL = os.getenv("PUBLIC_API_URL", "").strip()

# Microsoft 365 / Outlook mailbox configuration (OAuth). These are read by
# email_bot.microsoft_auth at runtime; they are optional so the app still
# boots without them (the admin panel then reports "not configured").
MICROSOFT_CLIENT_ID = os.getenv("MICROSOFT_CLIENT_ID")
MICROSOFT_CLIENT_SECRET = os.getenv("MICROSOFT_CLIENT_SECRET")
MICROSOFT_TENANT_ID = os.getenv("MICROSOFT_TENANT_ID")
MICROSOFT_REDIRECT_URI = os.getenv("MICROSOFT_REDIRECT_URI")

# Encryption key for OAuth tokens at rest. ``IMAP_ENCRYPTION_KEY`` is accepted
# as a backward-compatible alias for ``MAILBOX_ENCRYPTION_KEY``.
MAILBOX_ENCRYPTION_KEY = os.getenv("MAILBOX_ENCRYPTION_KEY") or os.getenv("IMAP_ENCRYPTION_KEY")

# The Telegram bot is optional (web-only deployments run without BOT_TOKEN).
if not BOT_TOKEN:
    logger = logging.getLogger(__name__)
    logger.warning("BOT_TOKEN is not set. Running in web-only mode (Telegram bot disabled).")

try:
    ADMIN_ID = int(ADMIN_ID) if ADMIN_ID else 0
except (TypeError, ValueError):
    ADMIN_ID = 0

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)

# ==============================================================================
# DATA STORAGE CONFIGURATION
# ==============================================================================

# Determine the data directory
if os.getenv('RAILWAY_VOLUME_MOUNT_PATH') and os.path.isdir(os.getenv('RAILWAY_VOLUME_MOUNT_PATH')):
    DATA_DIR = os.getenv('RAILWAY_VOLUME_MOUNT_PATH')
elif os.path.exists('/data'):
    DATA_DIR = '/data'
else:
    DATA_DIR = os.path.dirname(os.path.abspath(__file__))
    logger.warning(f"No persistent volume found. Falling back to local directory: {DATA_DIR}")

os.makedirs(DATA_DIR, exist_ok=True)

def verify_data_directory():
    """Verify that the data directory is writable and ready."""
    test_file = os.path.join(DATA_DIR, "write_test.tmp")
    try:
        with open(test_file, 'w') as f:
            f.write("test")
        os.remove(test_file)
        logger.info(f"Data directory is writable and configured at: {DATA_DIR}")
        return True
    except Exception as e:
        logger.error(f"FATAL: Data directory '{DATA_DIR}' is not writable: {e}")
        return False

# ==============================================================================
# BOT & STATE INITIALIZATION
# ==============================================================================

bot = TeleBot(BOT_TOKEN) if BOT_TOKEN else None

# ==============================================================================
# BOT STATE, CONSTANTS & RUNTIME DICTIONARIES
# ==============================================================================

APPROVED_USERS = {
    ADMIN_ID: {
        "permissions": ["Household", "Reset", "Login Code", "Verification Code", "Verification Code After Login", "Verify Email", "TV Login"],
        "approved_by": ADMIN_ID,
        "name": "Super Admin"
    }
}

SUB_ADMIN_USERS = set()
SUB_ADMIN_ASSIGNMENTS = {}
USER_EMAIL_ASSIGNMENTS = {}
ADMIN_CAN_EDIT_EXPIRY = {}

APPROVED_URLS = [
    "https://www.netflix.com/account/travel/",
    "https://www.netflix.com/account/update-primary-location?",
    "https://www.netflix.com/account/confirmdevice?",
    "https://www.netflix.com/password?",
    "https://www.netflix.com/verifyemail",
    "https://www.netflix.com/ilum?"
]

user_email_state = {}
user_category_state = {}
progress_messages = {}
seen_emails = {}
broadcast_state = {}
approval_state = {}
expiry_renewal_state = {}
RENEWAL_DECISIONS = {}
_expiry_reminder_thread_started = False
_expiry_reminder_last_run_slot = None
_expiry_channel_report_last_run_date = None

IST = pytz.timezone("Asia/Kolkata")
UTC = pytz.UTC
DATE_FORMAT = "%Y-%m-%d"
DEFAULT_EXPIRY_DAYS = 30

MAX_EMAILS_TO_DISPLAY = 50
EMAILS_PER_MANAGEMENT_PAGE = 50
MAX_INPUT_LENGTH = 4000
MAX_EMAILS_PER_MESSAGE = int(os.getenv("MAX_EMAILS_PER_MESSAGE", "20"))
MAX_ADMIN_EMAILS_PER_MESSAGE = int(os.getenv("MAX_ADMIN_EMAILS_PER_MESSAGE", "500"))
RATE_LIMIT_WINDOW_SECONDS = 60
RATE_LIMIT_MAX_REQUESTS = 30

STATE_LOCK = threading.Lock()
SQLITE_DB_PATH = os.path.join(DATA_DIR, "email_bot.sqlite3")
SQLITE_READY = False
CACHE_TTL = int(os.getenv("CACHE_TTL", "300"))