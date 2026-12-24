import os
import sys
import random
import string
import logging
import asyncio
import re
import json
import time
import gc
import sqlite3
import threading
import fcntl
import hashlib
import urllib.request
from datetime import datetime, timedelta

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardRemove,
    WebAppInfo
)
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters
)

# ----------------------------------------------------
# 1. إعدادات التسجيل والبيئة والتوكن
# ----------------------------------------------------
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.getenv("BOT_TOKEN", "9255994713:AAE7MNzque0Jf59MMe00RmQmBVuzUEsCkBU")
DEFAULT_ADMIN_ID = int(os.getenv("ADMIN_ID", "7255100997"))

RAW_SERVER_URL = os.getenv("SERVER_URL", "https://my-bot-j658.onrender.com")
extracted_urls = re.findall(r'https?://[^\s\)\]]+', RAW_SERVER_URL)
SERVER_URL = extracted_urls[0].rstrip('/') if extracted_urls else "https://my-bot-j658.onrender.com"

# دعم قاعدة بيانات خارجية من Neon.tech (PostgreSQL) عند ضبط DATABASE_URL
RAW_DATABASE_URL = os.getenv("DATABASE_URL", "").strip().strip('"').strip("'")
if RAW_DATABASE_URL.startswith("DATABASE_URL="):
    RAW_DATABASE_URL = RAW_DATABASE_URL.split("=", 1)[1].strip().strip('"').strip("'")
if RAW_DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = "postgresql://" + RAW_DATABASE_URL[len("postgres://"):]
else:
    DATABASE_URL = RAW_DATABASE_URL

NEON_ERROR_REASON = ""
USE_NEON = bool(DATABASE_URL and DATABASE_URL.startswith("postgresql://"))
if not DATABASE_URL:
    NEON_ERROR_REASON = "متغير البيئة DATABASE_URL غير مضبوط في السيرفر."
elif not USE_NEON:
    NEON_ERROR_REASON = "رابط DATABASE_URL لا يبدأ بـ postgres:// أو postgresql://"

if USE_NEON:
    try:
        import psycopg2
        import psycopg2.extras
    except ImportError:
        NEON_ERROR_REASON = "مكتبة psycopg2 غير مثبتة! ثبّت psycopg2-binary في requirements.txt."
        logger.warning("psycopg2 غير مثبت! سيتم استخدام SQLite المحلي database.db. ثبّت psycopg2-binary لتفعيل Neon.")
        USE_NEON = False

# ----------------------------------------------------
# 2. قفل النسخة الواحدة (Single Instance Lock) لمنع تكرار التشغيل مع gunicorn app:app
# ----------------------------------------------------
_INSTANCE_LOCK_FD = None

def acquire_single_instance_lock() -> bool:
    global _INSTANCE_LOCK_FD
    lock_path = "/tmp/golden_games_bot.lock"
    try:
        _INSTANCE_LOCK_FD = open(lock_path, "w")
        fcntl.flock(_INSTANCE_LOCK_FD, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _INSTANCE_LOCK_FD.write(str(os.getpid()))
        _INSTANCE_LOCK_FD.flush()
        return True
    except (IOError, OSError):
        logger.warning("يوجد نسخة أخرى من البوت تعمل بالفعل في هذه العملية/السيرفر. تم إيقاف تشغيل النسخة المكررة.")
        return False

# ----------------------------------------------------
# 3. تخفيف الضغط وحماية السبام وتفريغ الذاكرة اليومي
# ----------------------------------------------------
USER_LAST_CLICK = {}
RATE_LIMIT_INTERVAL = 0.6

def is_rate_limited(user_id: int) -> bool:
    now = time.time()
    if len(USER_LAST_CLICK) > 3000:
        cutoff = now - 60
        for k in [uid for uid, ts in USER_LAST_CLICK.items() if ts < cutoff]:
            USER_LAST_CLICK.pop(k, None)
    last_time = USER_LAST_CLICK.get(user_id, 0)
    if now - last_time < RATE_LIMIT_INTERVAL:
        return True
    USER_LAST_CLICK[user_id] = now
    return False

SUPPORT_ACTIVE_REPLIERS = {}  # {admin_id: {"ticket_id": int, "user_id": int, "group_msg_id": int}}

def _is_same_support_group(chat_id, supp_group_id: str) -> bool:
    """مقارنة مرنة لمعرف كروب الدعم (سواء كان رقمياً مع/بدون -100 أو معرف @username)."""
    if not supp_group_id:
        return False
    c_str = str(chat_id).strip()
    s_str = str(supp_group_id).strip()
    if c_str == s_str:
        return True
    # إزالة -100 للمقارنة في حال ترقية الكروب إلى Supergroup
    c_clean = c_str.replace("-100", "").lstrip("-")
    s_clean = s_str.replace("-100", "").lstrip("-")
    if c_clean.isdigit() and s_clean.isdigit() and c_clean == s_clean:
        return True
    return False

async def daily_memory_cleanup_task():
    """
    تفريغ الذاكرة المؤقتة والبيانات غير اللازمة يومياً (كل 24 ساعة) لمنع امتلاء ذاكرة Render.
    يشمل تفريغ نتائج العجلة ورسائل الدعم الفني يومياً.
    """
    while True:
        try:
            await asyncio.sleep(86400)  # 24 ساعة
            now = time.time()
            cutoff = now - 3600
            for k in [uid for uid, ts in list(USER_LAST_CLICK.items()) if ts < cutoff]:
                USER_LAST_CLICK.pop(k, None)
            SETTINGS_CACHE.clear()
            BUTTONS_CACHE.clear()
            SUPPORT_ACTIVE_REPLIERS.clear()
            CHANNELS_CACHE["data"] = None
            CHANNELS_CACHE["ts"] = 0
            ADMINS_CACHE["data"] = None
            ADMINS_CACHE["ts"] = 0
            try:
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("DELETE FROM logs WHERE created_at < datetime('now', '-30 days')")
                cursor.execute("DELETE FROM logs WHERE (action LIKE '%عجلة%' OR action LIKE '%لفة%' OR action LIKE '%wheel%') AND created_at < datetime('now', '-1 day')")
                cursor.execute("DELETE FROM support_tickets WHERE created_at < datetime('now', '-1 day')")
                conn.commit()
                cursor.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                conn.close()
            except Exception as db_e:
                logger.warning(f"Daily DB cleanup warning: {db_e}")
            collected = gc.collect()
            logger.info(f"[Memory Cleanup] Daily cleanup completed. Cleared wheel results & support messages. GC collected {collected} objects.")
        except Exception as e:
            logger.error(f"Error in daily_memory_cleanup_task: {e}")

# ----------------------------------------------------
# 4. دعم الأزرار الملونة (Bot API 9.4+) والإيموجي المخصص
# ----------------------------------------------------
def make_btn(text: str, style: str = None, custom_emoji_id: str = None, **kwargs) -> InlineKeyboardButton:
    api_kwargs = {}
    if style in ("primary", "success", "danger"):
        api_kwargs["style"] = style
    if custom_emoji_id:
        api_kwargs["icon_custom_emoji_id"] = str(custom_emoji_id).strip()
    if api_kwargs:
        kwargs["api_kwargs"] = api_kwargs
    try:
        return InlineKeyboardButton(text, **kwargs)
    except TypeError:
        kwargs.pop("api_kwargs", None)
        return InlineKeyboardButton(text, **kwargs)

DEFAULT_BUTTONS = {
    "btn_games": ("دخول موقع الألعاب | Golden Games", "primary", ""),
    "btn_wheel": ("عجلة الحظ الكبرى", "success", ""),
    "btn_offers": ("العروض الحالية", "primary", ""),
    "btn_deposit": ("شحن حسابك", "success", ""),
    "btn_withdraw": ("سحب الأرباح", "danger", ""),
    "btn_account": ("ملف الحساب", "primary", ""),
    "btn_referral": ("رابط الإحالة", "primary", ""),
    "btn_send_proof": ("إرسال إثبات الفوز", "primary", ""),
    "btn_gift": ("استخدام كود هدية", "success", ""),
    "btn_logs": ("سجل العمليات", "primary", ""),
    "btn_support": ("الدعم الفني المباشر", "primary", ""),
    "btn_dev_channel": ("قناة المبرمج", "primary", ""),
    "btn_admin_panel": ("لوحة الإدارة العليا", "danger", "")
}

# ----------------------------------------------------
# 5. الربط بقاعدة البيانات الموحدة (SQLite database.db) + مزامنة كاملة مع Neon PostgreSQL
# ----------------------------------------------------
DB_FILE = "database.db"

def get_db():
    conn = sqlite3.connect(DB_FILE, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA cache_size=-16000;")
    conn.execute("PRAGMA temp_store=MEMORY;")
    return conn

def get_neon_conn():
    global NEON_ERROR_REASON
    if not USE_NEON:
        return None
    try:
        conn_kwargs = {"connect_timeout": 10}
        if "sslmode=" not in DATABASE_URL:
            conn_kwargs["sslmode"] = "require"
        conn = psycopg2.connect(DATABASE_URL, **conn_kwargs)
        NEON_ERROR_REASON = ""
        return conn
    except Exception as e:
        NEON_ERROR_REASON = f"فشل الاتصال: {e}"
        logger.warning(f"Neon PostgreSQL connection failed: {e}")
        return None

def init_neon_db():
    """إنشاء جميع جداول المزامنة في PostgreSQL (Neon.tech) لحفظ المستخدمين وإعدادات لوحة الإدارة."""
    if not USE_NEON:
        return
    try:
        nconn = get_neon_conn()
        if not nconn:
            return
        cur = nconn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS users_sync (
                user_id BIGINT PRIMARY KEY,
                full_name TEXT,
                phone TEXT,
                balance DOUBLE PRECISION DEFAULT 0.0,
                free_spins INTEGER DEFAULT 0,
                games_played INTEGER DEFAULT 0,
                total_spent DOUBLE PRECISION DEFAULT 0.0,
                referred_by BIGINT,
                referral_code TEXT,
                referrals_count INTEGER DEFAULT 0,
                active_referrals_count INTEGER DEFAULT 0,
                referral_mode TEXT,
                is_verified INTEGER DEFAULT 0,
                phone_verified INTEGER DEFAULT 0,
                device_verified INTEGER DEFAULT 0,
                device_id TEXT,
                device_ip TEXT,
                device_country TEXT,
                device_city TEXT,
                device_override_approved INTEGER DEFAULT 0,
                welcome_bonus_claimed INTEGER DEFAULT 0,
                referral_credited INTEGER DEFAULT 0,
                is_banned INTEGER DEFAULT 0,
                captcha_answer TEXT,
                step TEXT DEFAULT 'start',
                custom_boost DOUBLE PRECISION DEFAULT 0.0,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        alter_cols = [
            ("referred_by", "BIGINT"),
            ("referral_code", "TEXT"),
            ("referral_mode", "TEXT"),
            ("is_verified", "INTEGER DEFAULT 0"),
            ("phone_verified", "INTEGER DEFAULT 0"),
            ("device_verified", "INTEGER DEFAULT 0"),
            ("device_id", "TEXT"),
            ("device_ip", "TEXT"),
            ("device_country", "TEXT"),
            ("device_city", "TEXT"),
            ("device_override_approved", "INTEGER DEFAULT 0"),
            ("welcome_bonus_claimed", "INTEGER DEFAULT 0"),
            ("referral_credited", "INTEGER DEFAULT 0"),
            ("captcha_answer", "TEXT"),
            ("step", "TEXT DEFAULT 'start'"),
            ("custom_boost", "DOUBLE PRECISION DEFAULT 0.0"),
        ]
        for cname, ctype in alter_cols:
            try:
                cur.execute(f"ALTER TABLE users_sync ADD COLUMN IF NOT EXISTS {cname} {ctype}")
            except Exception:
                nconn.rollback()

        cur.execute("""
            CREATE TABLE IF NOT EXISTS settings_sync (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS admins_sync (
                user_id BIGINT PRIMARY KEY
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS channels_sync (
                channel_id TEXT PRIMARY KEY,
                channel_title TEXT,
                channel_link TEXT
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS button_configs_sync (
                btn_key TEXT PRIMARY KEY,
                label TEXT,
                style TEXT,
                custom_emoji_id TEXT
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS deposit_methods_sync (
                id INTEGER PRIMARY KEY,
                method_name TEXT,
                account_details TEXT
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS offers_sync (
                id INTEGER PRIMARY KEY,
                title TEXT,
                description TEXT,
                link TEXT
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS gift_codes_sync (
                code TEXT PRIMARY KEY,
                amount DOUBLE PRECISION,
                uses_left INTEGER
            )
        """)
        nconn.commit()
        cur.close()
        nconn.close()
        logger.info("Neon PostgreSQL sync tables initialized successfully.")
    except Exception as e:
        logger.warning(f"Failed to init Neon DB: {e}")

def restore_from_neon_to_sqlite():
    """استعادة جميع المستخدمين وإعدادات لوحة الإدارة من Neon.tech إلى SQLite عند إعادة تشغيل السيرفر على Render."""
    if not USE_NEON:
        return
    try:
        nconn = get_neon_conn()
        if not nconn:
            return
        cur = nconn.cursor()
        sconn = get_db()
        scur = sconn.cursor()

        cur.execute("""
            SELECT user_id, full_name, phone, balance, free_spins, games_played, total_spent,
                   referred_by, referral_code, referrals_count, active_referrals_count, referral_mode,
                   is_verified, phone_verified, device_verified, device_id, device_ip,
                   device_country, device_city, device_override_approved,
                   welcome_bonus_claimed, referral_credited,
                   is_banned, captcha_answer, step, custom_boost
            FROM users_sync
        """)
        users_rows = cur.fetchall()
        for r in users_rows:
            scur.execute("""
                INSERT OR REPLACE INTO users (
                    user_id, full_name, phone, balance, free_spins, games_played, total_spent,
                    referred_by, referral_code, referrals_count, active_referrals_count, referral_mode,
                    is_verified, phone_verified, device_verified, device_id, device_ip,
                    device_country, device_city, device_override_approved,
                    welcome_bonus_claimed, referral_credited,
                    is_banned, captcha_answer, step, custom_boost, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            """, r)

        cur.execute("SELECT key, value FROM settings_sync")
        for k, v in cur.fetchall():
            scur.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (k, v))

        cur.execute("SELECT user_id FROM admins_sync")
        for (aid,) in cur.fetchall():
            scur.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (aid,))

        cur.execute("SELECT channel_id, channel_title, channel_link FROM channels_sync")
        ch_rows = cur.fetchall()
        if ch_rows:
            scur.execute("DELETE FROM channels")
            for r in ch_rows:
                scur.execute("INSERT OR REPLACE INTO channels (channel_id, channel_title, channel_link) VALUES (?, ?, ?)", r)

        cur.execute("SELECT btn_key, label, style, custom_emoji_id FROM button_configs_sync")
        for r in cur.fetchall():
            scur.execute("INSERT OR REPLACE INTO button_configs (btn_key, label, style, custom_emoji_id) VALUES (?, ?, ?, ?)", r)

        cur.execute("SELECT id, method_name, account_details FROM deposit_methods_sync")
        dm_rows = cur.fetchall()
        if dm_rows:
            scur.execute("DELETE FROM deposit_methods")
            for r in dm_rows:
                scur.execute("INSERT OR REPLACE INTO deposit_methods (id, method_name, account_details) VALUES (?, ?, ?)", r)

        cur.execute("SELECT id, title, description, link FROM offers_sync")
        off_rows = cur.fetchall()
        if off_rows:
            scur.execute("DELETE FROM offers")
            for r in off_rows:
                scur.execute("INSERT OR REPLACE INTO offers (id, title, description, link) VALUES (?, ?, ?, ?)", r)

        cur.execute("SELECT code, amount, uses_left FROM gift_codes_sync")
        gc_rows = cur.fetchall()
        if gc_rows:
            scur.execute("DELETE FROM gift_codes")
            for r in gc_rows:
                scur.execute("INSERT OR REPLACE INTO gift_codes (code, amount, uses_left) VALUES (?, ?, ?)", r)

        sconn.commit()
        sconn.close()
        cur.close()
        nconn.close()
        logger.info(f"Restored {len(users_rows)} users and admin settings from Neon PostgreSQL.")
    except Exception as e:
        logger.warning(f"Failed to restore from Neon DB: {e}")

def sync_user_to_neon(user_data: dict):
    """مزامنة أرصدة وبيانات اللاعب كاملة مع Neon.tech في الخلفية."""
    if not USE_NEON:
        return
    def _do_sync():
        try:
            nconn = get_neon_conn()
            if not nconn:
                return
            cur = nconn.cursor()
            cur.execute("""
                INSERT INTO users_sync (
                    user_id, full_name, phone, balance, free_spins, games_played, total_spent,
                    referred_by, referral_code, referrals_count, active_referrals_count, referral_mode,
                    is_verified, phone_verified, device_verified, device_id, device_ip,
                    device_country, device_city, device_override_approved,
                    welcome_bonus_claimed, referral_credited,
                    is_banned, captcha_answer, step, custom_boost, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
                ON CONFLICT (user_id) DO UPDATE SET
                    full_name = EXCLUDED.full_name,
                    phone = EXCLUDED.phone,
                    balance = EXCLUDED.balance,
                    free_spins = EXCLUDED.free_spins,
                    games_played = EXCLUDED.games_played,
                    total_spent = EXCLUDED.total_spent,
                    referred_by = EXCLUDED.referred_by,
                    referral_code = EXCLUDED.referral_code,
                    referrals_count = EXCLUDED.referrals_count,
                    active_referrals_count = EXCLUDED.active_referrals_count,
                    referral_mode = EXCLUDED.referral_mode,
                    is_verified = EXCLUDED.is_verified,
                    phone_verified = EXCLUDED.phone_verified,
                    device_verified = EXCLUDED.device_verified,
                    device_id = EXCLUDED.device_id,
                    device_ip = EXCLUDED.device_ip,
                    device_country = EXCLUDED.device_country,
                    device_city = EXCLUDED.device_city,
                    device_override_approved = EXCLUDED.device_override_approved,
                    welcome_bonus_claimed = EXCLUDED.welcome_bonus_claimed,
                    referral_credited = EXCLUDED.referral_credited,
                    is_banned = EXCLUDED.is_banned,
                    captcha_answer = EXCLUDED.captcha_answer,
                    step = EXCLUDED.step,
                    custom_boost = EXCLUDED.custom_boost,
                    updated_at = CURRENT_TIMESTAMP
            """, (
                int(user_data["user_id"]),
                user_data.get("full_name", "لاعب"),
                user_data.get("phone", ""),
                float(user_data.get("balance", 0.0)),
                int(user_data.get("free_spins", 0)),
                int(user_data.get("games_played", 0)),
                float(user_data.get("total_spent", 0.0)),
                int(user_data["referred_by"]) if user_data.get("referred_by") else None,
                user_data.get("referral_code"),
                int(user_data.get("referrals_count", 0)),
                int(user_data.get("active_referrals_count", 0)),
                user_data.get("referral_mode"),
                int(user_data.get("is_verified", 0)),
                int(user_data.get("phone_verified", 0)),
                int(user_data.get("device_verified", 0)),
                user_data.get("device_id", ""),
                user_data.get("device_ip", ""),
                user_data.get("device_country", ""),
                user_data.get("device_city", ""),
                int(user_data.get("device_override_approved", 0)),
                int(user_data.get("welcome_bonus_claimed", 0)),
                int(user_data.get("referral_credited", 0)),
                int(user_data.get("is_banned", 0)),
                user_data.get("captcha_answer", ""),
                user_data.get("step", "start"),
                float(user_data.get("custom_boost", 0.0))
            ))
            nconn.commit()
            cur.close()
            nconn.close()
        except Exception as e:
            logger.warning(f"Neon sync failed for user {user_data.get('user_id')}: {e}")
    threading.Thread(target=_do_sync, daemon=True).start()

def sync_setting_to_neon(key: str, value: str):
    if not USE_NEON:
        return
    def _do():
        try:
            nconn = get_neon_conn()
            if not nconn:
                return
            cur = nconn.cursor()
            cur.execute("""
                INSERT INTO settings_sync (key, value) VALUES (%s, %s)
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
            """, (str(key), str(value)))
            nconn.commit()
            cur.close()
            nconn.close()
        except Exception as e:
            logger.warning(f"Neon setting sync failed ({key}): {e}")
    threading.Thread(target=_do, daemon=True).start()

def sync_button_to_neon(btn_key: str, label: str, style: str, custom_emoji_id: str):
    if not USE_NEON:
        return
    def _do():
        try:
            nconn = get_neon_conn()
            if not nconn:
                return
            cur = nconn.cursor()
            cur.execute("""
                INSERT INTO button_configs_sync (btn_key, label, style, custom_emoji_id)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (btn_key) DO UPDATE SET
                    label = EXCLUDED.label,
                    style = EXCLUDED.style,
                    custom_emoji_id = EXCLUDED.custom_emoji_id
            """, (btn_key, label, style, custom_emoji_id))
            nconn.commit()
            cur.close()
            nconn.close()
        except Exception as e:
            logger.warning(f"Neon button sync failed: {e}")
    threading.Thread(target=_do, daemon=True).start()

def sync_table_to_neon(table_name: str):
    """مزامنة سريعة لأي جدول إداري (admins, channels, deposit_methods, offers, gift_codes) مع Neon."""
    if not USE_NEON:
        return
    def _do():
        try:
            sconn = get_db()
            scur = sconn.cursor()
            nconn = get_neon_conn()
            if not nconn:
                sconn.close()
                return
            ncur = nconn.cursor()
            if table_name == "admins":
                rows = scur.execute("SELECT user_id FROM admins").fetchall()
                ncur.execute("DELETE FROM admins_sync")
                for r in rows:
                    ncur.execute("INSERT INTO admins_sync (user_id) VALUES (%s) ON CONFLICT DO NOTHING", (r[0],))
            elif table_name == "channels":
                rows = scur.execute("SELECT channel_id, channel_title, channel_link FROM channels").fetchall()
                ncur.execute("DELETE FROM channels_sync")
                for r in rows:
                    ncur.execute("INSERT INTO channels_sync (channel_id, channel_title, channel_link) VALUES (%s, %s, %s)", (r[0], r[1], r[2]))
            elif table_name == "deposit_methods":
                rows = scur.execute("SELECT id, method_name, account_details FROM deposit_methods").fetchall()
                ncur.execute("DELETE FROM deposit_methods_sync")
                for r in rows:
                    ncur.execute("INSERT INTO deposit_methods_sync (id, method_name, account_details) VALUES (%s, %s, %s)", (r[0], r[1], r[2]))
            elif table_name == "offers":
                rows = scur.execute("SELECT id, title, description, link FROM offers").fetchall()
                ncur.execute("DELETE FROM offers_sync")
                for r in rows:
                    ncur.execute("INSERT INTO offers_sync (id, title, description, link) VALUES (%s, %s, %s, %s)", (r[0], r[1], r[2], r[3]))
            elif table_name == "gift_codes":
                rows = scur.execute("SELECT code, amount, uses_left FROM gift_codes").fetchall()
                ncur.execute("DELETE FROM gift_codes_sync")
                for r in rows:
                    ncur.execute("INSERT INTO gift_codes_sync (code, amount, uses_left) VALUES (%s, %s, %s)", (r[0], r[1], r[2]))
            nconn.commit()
            ncur.close()
            nconn.close()
            sconn.close()
        except Exception as e:
            logger.warning(f"Neon table sync failed ({table_name}): {e}")
    threading.Thread(target=_do, daemon=True).start()

def generate_unique_ref_code(cursor) -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    while True:
        code = "GLD" + "".join(random.choices(alphabet, k=8))
        cursor.execute("SELECT 1 FROM users WHERE referral_code = ?", (code,))
        if not cursor.fetchone():
            return code

def init_db():
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            full_name TEXT,
            phone TEXT,
            balance REAL DEFAULT 0.0,
            free_spins INTEGER DEFAULT 0,
            games_played INTEGER DEFAULT 0,
            total_spent REAL DEFAULT 0.0,
            referred_by INTEGER,
            referral_code TEXT,
            referrals_count INTEGER DEFAULT 0,
            active_referrals_count INTEGER DEFAULT 0,
            referral_mode TEXT,
            is_verified INTEGER DEFAULT 0,
            phone_verified INTEGER DEFAULT 0,
            device_verified INTEGER DEFAULT 0,
            device_id TEXT,
            device_ip TEXT,
            device_country TEXT,
            device_city TEXT,
            device_override_approved INTEGER DEFAULT 0,
            welcome_bonus_claimed INTEGER DEFAULT 0,
            referral_credited INTEGER DEFAULT 0,
            is_banned INTEGER DEFAULT 0,
            captcha_answer TEXT,
            step TEXT DEFAULT 'start',
            custom_boost REAL DEFAULT 0.0,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    existing_cols = [row[1] for row in cursor.execute("PRAGMA table_info(users)").fetchall()]
    cols_to_add = [
        ("referred_by", "INTEGER"),
        ("referral_code", "TEXT"),
        ("referrals_count", "INTEGER DEFAULT 0"),
        ("active_referrals_count", "INTEGER DEFAULT 0"),
        ("referral_mode", "TEXT"),
        ("is_verified", "INTEGER DEFAULT 0"),
        ("phone_verified", "INTEGER DEFAULT 0"),
        ("device_verified", "INTEGER DEFAULT 0"),
        ("device_id", "TEXT"),
        ("device_ip", "TEXT"),
        ("device_country", "TEXT"),
        ("device_city", "TEXT"),
        ("device_override_approved", "INTEGER DEFAULT 0"),
        ("welcome_bonus_claimed", "INTEGER DEFAULT 0"),
        ("referral_credited", "INTEGER DEFAULT 0"),
        ("is_banned", "INTEGER DEFAULT 0"),
        ("captcha_answer", "TEXT"),
        ("step", "TEXT DEFAULT 'start'"),
        ("custom_boost", "REAL DEFAULT 0.0")
    ]
    for col_name, col_type in cols_to_add:
        if col_name not in existing_cols:
            try:
                cursor.execute(f"ALTER TABLE users ADD COLUMN {col_name} {col_type}")
            except Exception as e:
                logger.warning(f"Note on adding {col_name}: {e}")

    cursor.execute("CREATE INDEX IF NOT EXISTS idx_users_phone ON users(phone);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_users_device_id ON users(device_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_users_banned ON users(is_banned);")
    cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_ref_code ON users(referral_code) WHERE referral_code IS NOT NULL;")

    cursor.execute("SELECT user_id FROM users WHERE referral_code IS NULL OR referral_code = ''")
    for row in cursor.fetchall():
        new_code = generate_unique_ref_code(cursor)
        cursor.execute("UPDATE users SET referral_code = ? WHERE user_id = ?", (new_code, row[0]))

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS admins (
            user_id INTEGER PRIMARY KEY
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS gift_codes (
            code TEXT PRIMARY KEY,
            amount REAL,
            uses_left INTEGER
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS channels (
            channel_id TEXT PRIMARY KEY,
            channel_title TEXT,
            channel_link TEXT
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS deposit_methods (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            method_name TEXT,
            account_details TEXT
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS deposits (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            method TEXT,
            amount REAL,
            tx_id TEXT,
            photo_file_id TEXT,
            status TEXT DEFAULT 'pending',
            timestamp TEXT,
            channel_msg_id INTEGER DEFAULT 0
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS withdrawals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            method TEXT,
            acc_code TEXT,
            amount REAL,
            net_amount REAL,
            fee REAL,
            status TEXT DEFAULT 'pending',
            timestamp TEXT,
            channel_msg_id INTEGER DEFAULT 0
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT,
            action TEXT,
            amount REAL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_logs_user ON logs(user_id);")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS offers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT,
            description TEXT,
            link TEXT
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS code_restrictions (
            user_id INTEGER PRIMARY KEY,
            last_used INTEGER
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS button_configs (
            btn_key TEXT PRIMARY KEY,
            label TEXT,
            style TEXT,
            custom_emoji_id TEXT
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS support_tickets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            group_msg_id INTEGER,
            status TEXT DEFAULT 'open',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    defaults = [
        ('maintenance_mode', '1'),
        ('welcome_bonus', '50'),
        ('welcome_bonus_enabled', '1'),
        ('referral_reward', '50'),
        ('referral_reward_enabled', '0'),
        ('referral_spin_enabled', '1'),
        ('active_ref_profit_percent', '10'),
        ('active_ref_dist_days', '5'),
        ('last_ref_dist_ts', '0'),
        ('deposit_bonus_percent', '0'),
        ('withdraw_commission_percent', '0'),
        ('min_withdraw', '1500'),
        ('min_deposit', '50'),
        ('tx_channel_id', ''),
        ('withdraw_channel_id', ''),
        ('entry_channel_id', ''),
        ('ref_channel_id', ''),
        ('bonus_channel_id', ''),
        ('device_channel_id', '@mobailegoldn'),
        ('wheel_channel_id', ''),
        ('codes_channel_id', ''),
        ('support_group_id', ''),
        ('wheel_prob_luck', '25'),
        ('wheel_prob_5', '20'),
        ('wheel_prob_10', '15'),
        ('wheel_prob_15', '10'),
        ('wheel_prob_try_again', '15'),
        ('wheel_prob_25', '7'),
        ('wheel_prob_50', '4'),
        ('wheel_prob_100', '2'),
        ('wheel_prob_250', '1'),
        ('wheel_prob_dep_bonus_20', '0.8'),
        ('wheel_prob_500', '0.15'),
        ('wheel_prob_1000', '0.05')
    ]
    for key, val in defaults:
        cursor.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (key, str(val)))

    # تعيين قناة معلومات الجوال الافتراضية إذا كانت فارغة
    cursor.execute("UPDATE settings SET value = '@mobailegoldn' WHERE key = 'device_channel_id' AND (value IS NULL OR TRIM(value) = '')")

    # حذف زر طلب بوت إن كان موجوداً سابقاً
    cursor.execute("DELETE FROM button_configs WHERE btn_key = 'btn_buy_bot'")

    for b_key, (b_label, b_style, b_emoji) in DEFAULT_BUTTONS.items():
        cursor.execute(
            "INSERT OR IGNORE INTO button_configs (btn_key, label, style, custom_emoji_id) VALUES (?, ?, ?, ?)",
            (b_key, b_label, b_style, b_emoji)
        )

    if DEFAULT_ADMIN_ID and DEFAULT_ADMIN_ID != 0:
        cursor.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (DEFAULT_ADMIN_ID,))

    cursor.execute("SELECT COUNT(*) FROM deposit_methods")
    if cursor.fetchone()[0] == 0:
        cursor.execute("INSERT INTO deposit_methods (id, method_name, account_details) VALUES (1, 'شام كاش', 'a612b862fc9960e61333d48b86d0dcd3')")
        cursor.execute("INSERT INTO deposit_methods (id, method_name, account_details) VALUES (2, 'سيريتل كاش', '00973427')")

    cursor.execute("DELETE FROM channels WHERE channel_id IN ('@golden_game_b', '@goldennlera')")
    cursor.execute(
        "INSERT OR IGNORE INTO channels (channel_id, channel_title, channel_link) VALUES (?, ?, ?)",
        ('@lerafree', 'قناة المبرمج', 'https://t.me/lerafree')
    )

    conn.commit()
    conn.close()
    init_neon_db()
    restore_from_neon_to_sqlite()

init_db()

# ----------------------------------------------------
# 6. ذاكرة تخزين مؤقتة خفيفة (Cache)
# ----------------------------------------------------
SETTINGS_CACHE = {}
BUTTONS_CACHE = {}
CHANNELS_CACHE = {"data": None, "ts": 0}
ADMINS_CACHE = {"data": None, "ts": 0}
BROADCAST_STATE = {"running": False, "sent": 0, "failed": 0, "total": 0}

bot_loop = None
tg_app = None

def get_setting(key: str, default: str = "") -> str:
    now = time.time()
    cached = SETTINGS_CACHE.get(key)
    if cached and (now - cached[1] < 10):
        return cached[0]
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT value FROM settings WHERE key = ?", (key,))
    row = cursor.fetchone()
    conn.close()
    val = row["value"] if row else default
    SETTINGS_CACHE[key] = (val, now)
    return val

def set_setting(key: str, value: str):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, str(value)))
    conn.commit()
    conn.close()
    SETTINGS_CACHE[key] = (str(value), time.time())
    sync_setting_to_neon(key, str(value))

def get_button_cfg(btn_key: str) -> dict:
    now = time.time()
    cached = BUTTONS_CACHE.get(btn_key)
    if cached and (now - cached[1] < 15):
        return cached[0]
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT label, style, custom_emoji_id FROM button_configs WHERE btn_key = ?", (btn_key,))
    row = cursor.fetchone()
    conn.close()
    if row:
        cfg = {"label": row["label"], "style": row["style"], "custom_emoji_id": row["custom_emoji_id"] or ""}
    else:
        d = DEFAULT_BUTTONS.get(btn_key, ("زر", "primary", ""))
        cfg = {"label": d[0], "style": d[1], "custom_emoji_id": d[2]}
    BUTTONS_CACHE[btn_key] = (cfg, now)
    return cfg

def update_button_cfg(btn_key: str, label: str = None, style: str = None, custom_emoji_id: str = None):
    curr = get_button_cfg(btn_key)
    new_label = label if label is not None else curr["label"]
    new_style = style if style is not None else curr["style"]
    new_emoji = custom_emoji_id if custom_emoji_id is not None else curr["custom_emoji_id"]
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        "INSERT OR REPLACE INTO button_configs (btn_key, label, style, custom_emoji_id) VALUES (?, ?, ?, ?)",
        (btn_key, new_label, new_style, new_emoji)
    )
    conn.commit()
    conn.close()
    BUTTONS_CACHE[btn_key] = ({"label": new_label, "style": new_style, "custom_emoji_id": new_emoji}, time.time())
    sync_button_to_neon(btn_key, new_label, new_style, new_emoji)

def get_cached_channels() -> list:
    now = time.time()
    if CHANNELS_CACHE["data"] is not None and (now - CHANNELS_CACHE["ts"] < 20):
        return CHANNELS_CACHE["data"]
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM channels")
    chans = [dict(row) for row in cursor.fetchall()]
    conn.close()
    CHANNELS_CACHE["data"] = chans
    CHANNELS_CACHE["ts"] = now
    return chans

def invalidate_channels_cache():
    CHANNELS_CACHE["data"] = None
    CHANNELS_CACHE["ts"] = 0

def get_admin_ids() -> list:
    now = time.time()
    if ADMINS_CACHE["data"] is not None and (now - ADMINS_CACHE["ts"] < 20):
        return ADMINS_CACHE["data"]
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT user_id FROM admins")
    ids = [row[0] for row in cursor.fetchall()]
    conn.close()
    if DEFAULT_ADMIN_ID and DEFAULT_ADMIN_ID not in ids:
        ids.append(DEFAULT_ADMIN_ID)
    ADMINS_CACHE["data"] = ids
    ADMINS_CACHE["ts"] = now
    return ids

def invalidate_admins_cache():
    ADMINS_CACHE["data"] = None
    ADMINS_CACHE["ts"] = 0

def is_maintenance_active() -> bool:
    return get_setting("maintenance_mode", "1") == "1"

def is_admin_user(user_id: int) -> bool:
    if DEFAULT_ADMIN_ID and user_id == DEFAULT_ADMIN_ID:
        return True
    return user_id in get_admin_ids()

def get_user(user_id: int):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
    row = cursor.fetchone()
    if row:
        u = dict(row)
        if not u.get("referral_code"):
            new_code = generate_unique_ref_code(cursor)
            cursor.execute("UPDATE users SET referral_code = ? WHERE user_id = ?", (new_code, user_id))
            conn.commit()
            u["referral_code"] = new_code
        conn.close()
        return u
    conn.close()
    return None

def get_user_by_ref_code(ref_code: str):
    if not ref_code:
        return None
    clean_code = ref_code.strip().upper()
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM users WHERE UPPER(referral_code) = ?", (clean_code,))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None

def save_user(user_data: dict):
    conn = get_db()
    cursor = conn.cursor()
    ref_code = user_data.get("referral_code")
    if not ref_code:
        ref_code = generate_unique_ref_code(cursor)
        user_data["referral_code"] = ref_code
    cursor.execute("""
        INSERT OR REPLACE INTO users (
            user_id, full_name, phone, balance, free_spins, games_played, total_spent,
            referred_by, referral_code, referrals_count, active_referrals_count, referral_mode,
            is_verified, phone_verified, device_verified, device_id, device_ip,
            device_country, device_city, device_override_approved,
            welcome_bonus_claimed, referral_credited,
            is_banned, captcha_answer, step, custom_boost, updated_at
        ) VALUES (
            ?, ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?,
            ?, ?, ?,
            ?, ?,
            ?, ?, ?, ?, CURRENT_TIMESTAMP
        )
    """, (
        user_data["user_id"],
        user_data.get("full_name", "لاعب"),
        user_data.get("phone", ""),
        float(user_data.get("balance", 0.0)),
        int(user_data.get("free_spins", 0)),
        int(user_data.get("games_played", 0)),
        float(user_data.get("total_spent", 0.0)),
        user_data.get("referred_by"),
        ref_code,
        int(user_data.get("referrals_count", 0)),
        int(user_data.get("active_referrals_count", 0)),
        user_data.get("referral_mode"),
        int(user_data.get("is_verified", 0)),
        int(user_data.get("phone_verified", 0)),
        int(user_data.get("device_verified", 0)),
        user_data.get("device_id", ""),
        user_data.get("device_ip", ""),
        user_data.get("device_country", ""),
        user_data.get("device_city", ""),
        int(user_data.get("device_override_approved", 0)),
        int(user_data.get("welcome_bonus_claimed", 0)),
        int(user_data.get("referral_credited", 0)),
        int(user_data.get("is_banned", 0)),
        user_data.get("captcha_answer", ""),
        user_data.get("step", "start"),
        float(user_data.get("custom_boost", 0.0))
    ))
    conn.commit()
    conn.close()
    sync_user_to_neon(user_data)

def create_user(user_id: int, full_name: str, referred_by=None, step="phone"):
    existing = get_user(user_id)
    if existing:
        return existing
    conn = get_db()
    cursor = conn.cursor()
    ref_code = generate_unique_ref_code(cursor)
    conn.close()
    u = {
        "user_id": user_id,
        "full_name": full_name or "لاعب",
        "phone": "",
        "balance": 0.0,
        "free_spins": 0,
        "games_played": 0,
        "total_spent": 0.0,
        "referred_by": referred_by,
        "referral_code": ref_code,
        "referrals_count": 0,
        "active_referrals_count": 0,
        "referral_mode": None,
        "is_verified": 0,
        "phone_verified": 0,
        "device_verified": 0,
        "device_id": "",
        "device_ip": "",
        "device_country": "",
        "device_city": "",
        "device_override_approved": 0,
        "welcome_bonus_claimed": 0,
        "referral_credited": 0,
        "is_banned": 0,
        "captcha_answer": "",
        "step": step,
        "custom_boost": 0.0
    }
    save_user(u)
    return u

def add_log(user_id: int, action: str, amount: float = 0.0):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("INSERT INTO logs (user_id, action, amount) VALUES (?, ?, ?)",
                   (str(user_id), action, float(amount)))
    conn.commit()
    conn.close()

# ----------------------------------------------------
# 6.1 دوال إشعارات فوز العجلة وحساب أرباح الإحالات النشطة
# ----------------------------------------------------
async def notify_wheel_result_to_channel(bot, user_id: int, result_text: str):
    """إرسال نتيجة تدوير العجلة فوراً إلى قناة إشعارات العجلة."""
    try:
        u = get_user(user_id)
        full_name = (u.get("full_name") or "لاعب") if u else "لاعب"
        spins_left = int(u.get("free_spins", 0)) if u else 0
        ch_msg = (
            f"🎡 **إشعار نتيجة عجلة الحظ:**\n"
            f"✨ ─────────────────── ✨\n"
            f"👤 **اسم المستخدم:** {full_name}\n"
            f"🆔 **ايدي الحساب:** `{user_id}`\n"
            f"🎁 **نتيجة العجلة:** {result_text}\n"
            f"🔄 **اللفات المتبقية:** `{spins_left}` لفة\n"
            f"✨ ─────────────────── ✨"
        )
        await send_to_channel(bot, "wheel_channel_id", ch_msg)
    except Exception as e:
        logger.warning(f"Failed to send wheel result to channel for {user_id}: {e}")

async def notify_wheel_win(bot, user_id: int, win_amount: float):
    """إرسال إشعار للعميل داخل البوت عند لف العجلة والربح بالمبلغ فقط، وإرساله لقناة إشعارات العجلة."""
    try:
        await bot.send_message(
            chat_id=user_id,
            text=(
                f"🎉 **مبروك! ربحت في عجلة الحظ!** 🎡\n"
                f"✨ ─────────────────── ✨\n"
                f"🎁 **مبلغ الربح:** `{win_amount:,.2f}` NPS\n"
                f"✨ ─────────────────── ✨"
            ),
            parse_mode="Markdown"
        )
        await notify_wheel_result_to_channel(bot, user_id, f"`{win_amount:,.2f}` NPS")
    except Exception as e:
        logger.warning(f"Failed to send wheel win notification to {user_id}: {e}")

def calculate_active_referral_payouts():
    profit_pct = float(get_setting("active_ref_profit_percent", "10"))
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute("""
        SELECT DISTINCT referred_by
        FROM users
        WHERE referred_by IS NOT NULL AND referral_credited = 1
    """)
    referrer_ids = [row[0] for row in cursor.fetchall() if row[0]]

    total_active_refs = 0
    eligible_list = []
    ineligible_list = []
    total_due_amount = 0.0

    for ref_id in referrer_ids:
        ref_user = cursor.execute("SELECT user_id, full_name FROM users WHERE user_id = ?", (ref_id,)).fetchone()
        if not ref_user:
            continue

        cursor.execute("""
            SELECT user_id, COALESCE(total_spent, 0.0) AS spent
            FROM users
            WHERE referred_by = ? AND referral_credited = 1
        """, (ref_id,))
        refs = cursor.fetchall()
        active_count = len(refs)
        if active_count == 0:
            continue
        total_active_refs += active_count

        ref_child_ids = [r["user_id"] for r in refs]
        total_burn = sum(float(r["spent"] or 0.0) for r in refs)

        placeholders = ",".join("?" for _ in ref_child_ids)
        cursor.execute(
            f"SELECT COALESCE(SUM(amount), 0.0) FROM withdrawals WHERE user_id IN ({placeholders}) AND status IN ('approved', 'pending')",
            tuple(ref_child_ids)
        )
        total_withdrawn = float(cursor.fetchone()[0] or 0.0)

        net_burn = total_burn - total_withdrawn
        if total_withdrawn >= total_burn or net_burn <= 0:
            ineligible_list.append({
                "user_id": ref_id,
                "full_name": ref_user["full_name"] or "لاعب",
                "active_count": active_count,
                "total_burn": total_burn,
                "total_withdrawn": total_withdrawn,
                "net_burn": net_burn,
                "due": 0.0
            })
        else:
            due = round(net_burn * (profit_pct / 100.0), 2)
            if due > 0:
                total_due_amount += due
                eligible_list.append({
                    "user_id": ref_id,
                    "full_name": ref_user["full_name"] or "لاعب",
                    "active_count": active_count,
                    "total_burn": total_burn,
                    "total_withdrawn": total_withdrawn,
                    "net_burn": net_burn,
                    "due": due
                })
            else:
                ineligible_list.append({
                    "user_id": ref_id,
                    "full_name": ref_user["full_name"] or "لاعب",
                    "active_count": active_count,
                    "total_burn": total_burn,
                    "total_withdrawn": total_withdrawn,
                    "net_burn": net_burn,
                    "due": 0.0
                })

    conn.close()
    return {
        "profit_pct": profit_pct,
        "total_active_refs": total_active_refs,
        "eligible_count": len(eligible_list),
        "ineligible_count": len(ineligible_list),
        "total_due_amount": round(total_due_amount, 2),
        "eligible": eligible_list,
        "ineligible": ineligible_list
    }

async def distribute_active_referral_profits(bot, admin_notify_id: int = None):
    report = calculate_active_referral_payouts()
    paid_count = 0
    total_paid = 0.0

    for item in report["eligible"]:
        uid = int(item["user_id"])
        due = float(item["due"])
        t_user = get_user(uid)
        if not t_user:
            continue
        t_user["balance"] = float(t_user.get("balance", 0.0)) + due
        save_user(t_user)
        add_log(uid, f"توزيع أرباح الإحالة النشطة ({report['profit_pct']}%)", due)
        paid_count += 1
        total_paid += due
        try:
            await bot.send_message(
                chat_id=uid,
                text=(
                    f"🎉 **تم توزيع أرباح الإحالة النشطة!**\n"
                    f"✨ ─────────────────── ✨\n"
                    f"💰 **المبلغ الذي حصلت عليه:** `{due:,.2f}` NPS\n"
                    f"📊 **إجمالي حرق إحالاتك:** `{item['total_burn']:,.2f}` NPS\n"
                    f"💸 **إجمالي سحب إحالاتك:** `{item['total_withdrawn']:,.2f}` NPS\n"
                    f"💵 **رصيدك الحالي:** `{t_user['balance']:,.2f}` NPS\n"
                    f"✨ ─────────────────── ✨"
                ),
                parse_mode="Markdown"
            )
        except Exception:
            pass

    for item in report["ineligible"]:
        uid = int(item["user_id"])
        try:
            await bot.send_message(
                chat_id=uid,
                text=(
                    f"ℹ️ **تحديث توزيع أرباح الإحالة النشطة:**\n"
                    f"⚠️ **أنت غير مؤهل** في هذه الدورة لأن إجمالي سحب إحالاتك (`{item['total_withdrawn']:,.2f}` NPS) أعلى من أو يساوي إجمالي الحرق (`{item['total_burn']:,.2f}` NPS)."
                ),
                parse_mode="Markdown"
            )
        except Exception:
            pass

    set_setting("last_ref_dist_ts", str(int(time.time())))

    if admin_notify_id:
        try:
            await bot.send_message(
                chat_id=admin_notify_id,
                text=(
                    f"✅ **اكتمل توزيع أرباح الإحالة النشطة بنجاح!**\n"
                    f"👥 **عدد المستحقين المدفوع لهم:** `{paid_count}`\n"
                    f"🚫 **غير المؤهلين (تم إشعارهم):** `{len(report['ineligible'])}`\n"
                    f"💰 **إجمالي المبلغ الموزع:** `{total_paid:,.2f}` NPS"
                ),
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[make_btn("الإحالات النشطة والمستحقات", style="primary", callback_data="adm_active_referrals")]])
            )
        except Exception:
            pass
    return paid_count, total_paid

async def auto_ref_distribution_task(application: Application):
    while True:
        try:
            await asyncio.sleep(3600)
            dist_days = max(1, int(float(get_setting("active_ref_dist_days", "5"))))
            last_ts = int(float(get_setting("last_ref_dist_ts", "0")))
            now_ts = int(time.time())
            if last_ts == 0:
                set_setting("last_ref_dist_ts", str(now_ts))
                continue
            if (now_ts - last_ts) >= (dist_days * 86400):
                await distribute_active_referral_profits(application.bot, admin_notify_id=DEFAULT_ADMIN_ID)
        except Exception as e:
            logger.error(f"Error in auto_ref_distribution_task: {e}")

# ----------------------------------------------------
# 7. إشعارات القنوات المخصصة فقط (دون إرسال إشعارات للبوت)
# ----------------------------------------------------
async def is_bot_admin_in_channel(bot, channel_id_or_username: str) -> bool:
    try:
        if not channel_id_or_username:
            return False
        me = await bot.get_me()
        member = await bot.get_chat_member(chat_id=channel_id_or_username, user_id=me.id)
        return member.status in ['administrator', 'creator']
    except Exception as e:
        logger.warning(f"Bot status check in channel '{channel_id_or_username}' failed: {e}")
        return False

async def send_to_channel_with_status(bot, setting_key: str, text: str, reply_markup=None, photo_file_id: str = None) -> tuple:
    ch_raw = get_setting(setting_key, "").strip()
    if not ch_raw:
        return None, False, "لم يتم تحديد قناة لهذا القسم"
    candidates = []
    norm = _normalize_chat_target(ch_raw)
    if norm is not None:
        candidates.append(norm)
    if ch_raw.lstrip("-").isdigit():
        iv = int(ch_raw)
        if iv not in candidates:
            candidates.append(iv)
        if iv > 0:
            neg = int("-100" + str(iv))
            if neg not in candidates:
                candidates.append(neg)
    if ch_raw not in candidates:
        candidates.append(ch_raw)

    last_err = "تعذر الوصول للقناة"
    for target in candidates:
        try:
            if photo_file_id:
                msg = await bot.send_photo(chat_id=target, photo=photo_file_id, caption=text, parse_mode="Markdown", reply_markup=reply_markup)
            else:
                msg = await bot.send_message(chat_id=target, text=text, parse_mode="Markdown", reply_markup=reply_markup)
            # إذا كانت القناة خاصة وتم التحقق من معرفها الرقمي الصحيح، احفظه لتسريع الإرسال
            if isinstance(target, int) and str(target) != ch_raw:
                set_setting(setting_key, str(target))
            return msg, True, "يعمل"
        except Exception as e:
            last_err = str(e)
            logger.warning(f"send_to_channel {setting_key} target={target} failed: {e}")
    logger.error(f"Error sending notice to {setting_key} ({ch_raw}): {last_err}")
    return None, False, last_err

async def send_to_channel(bot, setting_key: str, text: str, reply_markup=None, photo_file_id: str = None):
    msg, _, _ = await send_to_channel_with_status(bot, setting_key, text, reply_markup=reply_markup, photo_file_id=photo_file_id)
    return msg


def get_device_accounts_count(device_id: str, exclude_user_id: int = None) -> int:
    if not device_id:
        return 0
    conn = get_db()
    cursor = conn.cursor()
    if exclude_user_id is not None:
        cursor.execute(
            "SELECT COUNT(DISTINCT user_id) FROM users WHERE device_id = ? AND device_verified = 1 AND user_id != ?",
            (device_id, int(exclude_user_id))
        )
    else:
        cursor.execute(
            "SELECT COUNT(DISTINCT user_id) FROM users WHERE device_id = ? AND device_verified = 1",
            (device_id,)
        )
    row = cursor.fetchone()
    conn.close()
    return int(row[0] or 0) if row else 0

def get_device_owner_id(device_id: str, exclude_user_id: int = None):
    if not device_id:
        return None
    conn = get_db()
    cursor = conn.cursor()
    if exclude_user_id is not None:
        cursor.execute(
            "SELECT user_id FROM users WHERE device_id = ? AND device_verified = 1 AND user_id != ? ORDER BY user_id ASC LIMIT 1",
            (device_id, int(exclude_user_id))
        )
    else:
        cursor.execute(
            "SELECT user_id FROM users WHERE device_id = ? AND device_verified = 1 ORDER BY user_id ASC LIMIT 1",
            (device_id,)
        )
    row = cursor.fetchone()
    conn.close()
    return int(row[0]) if row else None

def _normalize_chat_target(raw: str):
    if not raw:
        return None
    s = str(raw).strip()
    if s.startswith("https://t.me/c/"):
        parts = s.split("https://t.me/c/", 1)[1].split("/", 1)[0].strip()
        if parts.isdigit():
            return int("-100" + parts)
    if s.lstrip("-").isdigit():
        val = int(s)
        if val > 0 and len(str(val)) >= 10:
            return int("-100" + str(val))
        return val
    if s.startswith("https://t.me/") or s.startswith("http://t.me/"):
        slug = re.sub(r'^https?://t\.me/', '', s).split("/", 1)[0].strip()
        if slug.startswith("+"):
            return None
        s = "@" + slug.lstrip("@")
    elif not s.startswith("@"):
        s = "@" + s
    return s

async def send_device_info_to_channel(bot, user_id: int, full_name: str, username: str, ip: str, location: str, device_id: str, is_duplicate: bool = False, is_vpn: bool = False, accounts_count: int = None):
    uname_str = f"@{username}" if username else "بدون معرف"
    safe_name = (full_name or "لاعب").replace("*", "").replace("`", "")
    safe_loc = (location or "غير معروف").replace("*", "").replace("`", "")
    target_raw = (get_setting("device_channel_id", "@mobailegoldn") or "@mobailegoldn").strip()
    if accounts_count is None:
        existing_others = get_device_accounts_count(device_id, exclude_user_id=user_id)
        u_curr = get_user(user_id)
        already_counted = 1 if (u_curr and u_curr.get("device_id") == device_id and u_curr.get("device_verified") == 1) else 0
        accounts_count = existing_others + (1 if already_counted else (1 if is_duplicate else 1))
    if is_duplicate:
        text = (
            f"🚨 تنبيه: شخص فات من حساب تاني من نفس الجوال!\n"
            f"✨ ─────────────────── ✨\n"
            f"👤 الاسم: {safe_name}\n"
            f"🔖 المعرف: {uname_str}\n"
            f"🆔 ايدي الحساب: {user_id}\n"
            f"📱 ايدي الجوال (Device ID): {device_id}\n"
            f"🔢 عدد حساباته في جواله: {accounts_count}\n"
            f"🌐 IP: {ip}\n"
            f"📍 الموقع: {safe_loc}\n"
            f"✨ ─────────────────── ✨"
        )
        kb = InlineKeyboardMarkup([[make_btn("تمشيها؟", style="success", callback_data=f"allow_dev_{user_id}")]])
    elif is_vpn:
        text = (
            f"⚠️ تنبيه: شخص فات ومشغل VPN!\n"
            f"✨ ─────────────────── ✨\n"
            f"👤 الاسم: {safe_name}\n"
            f"🔖 المعرف: {uname_str}\n"
            f"🆔 ايدي الحساب: {user_id}\n"
            f"📱 ايدي الجوال (Device ID): {device_id}\n"
            f"🔢 عدد حساباته في جواله: {accounts_count}\n"
            f"🌐 IP: {ip}\n"
            f"📍 موقع الـ VPN: {safe_loc}\n"
            f"✨ ─────────────────── ✨"
        )
        kb = None
    else:
        text = (
            f"📱 معلومات جوال عميل جديد:\n"
            f"✨ ─────────────────── ✨\n"
            f"👤 الاسم: {safe_name}\n"
            f"🔖 المعرف: {uname_str}\n"
            f"🆔 ايدي الحساب: {user_id}\n"
            f"📱 ايدي الجوال (Device ID): {device_id}\n"
            f"🔢 عدد حساباته في جواله: {accounts_count}\n"
            f"🌐 IP: {ip}\n"
            f"📍 الموقع: {safe_loc}\n"
            f"✨ ─────────────────── ✨"
        )
        kb = None

    candidates = []
    t1 = _normalize_chat_target(target_raw)
    if t1 is not None:
        candidates.append(t1)
    t2 = _normalize_chat_target("@mobailegoldn")
    if t2 is not None and t2 not in candidates:
        candidates.append(t2)

    for ch in candidates:
        try:
            await bot.send_message(chat_id=ch, text=text, reply_markup=kb)
            logger.info(f"Device info sent to channel {ch} for user {user_id}")
            return
        except Exception as e:
            logger.error(f"Failed sending device info to {ch}: {e}")

async def send_deposit_to_channel(bot, dep_id: int, user, method: str, amount: float, tx_id: str, photo_file_id: str = None):
    caption = (
        f"📥 **طلب شحن جديد (# {dep_id})** ⚡\n"
        f"✨ ─────────────────── ✨\n"
        f"👤 **اللاعب:** {user.full_name}\n"
        f"🆔 **المعرف:** `{user.id}`\n"
        f"💳 **وسيلة الشحن:** {method}\n"
        f"💰 **المبلغ المطلوب:** `{amount:,.2f}` NPS\n"
        f"📝 **الإشعار/العملية:** `{tx_id}`\n"
        f"⏳ **الحالة:** قيد المراجعة\n"
        f"✨ ─────────────────── ✨"
    )
    kb = InlineKeyboardMarkup([
        [
            make_btn("موافقة وتعبئة", style="success", callback_data=f"app_dep_{dep_id}"),
            make_btn("رفض", style="danger", callback_data=f"rej_dep_{dep_id}")
        ]
    ])
    msg = await send_to_channel(bot, "tx_channel_id", caption, reply_markup=kb, photo_file_id=photo_file_id)
    if msg:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("UPDATE deposits SET channel_msg_id = ? WHERE id = ?", (msg.message_id, dep_id))
        conn.commit()
        conn.close()
        return msg.message_id
    return 0

async def notify_channel_deposit_status(bot, dep: dict, status: str):
    try:
        ch_id = get_setting("tx_channel_id", "").strip()
        if not ch_id or not dep.get("channel_msg_id"):
            return
        status_text = "✅ **تمت الموافقة على الشحن وتعبئة الرصيد بنجاح!**" if status == "approved" else "❌ **تم رفض طلب الشحن.**"
        await bot.send_message(
            chat_id=ch_id,
            text=f"{status_text}\n📋 طلب رقم #{dep['id']} للعميل `{dep['user_id']}`",
            reply_to_message_id=dep["channel_msg_id"],
            parse_mode="Markdown"
        )
    except Exception as e:
        logger.warning(f"Failed to send deposit channel reply: {e}")

async def send_withdraw_to_channel(bot, w_id: int, user, method: str, acc_code: str, amount: float, net_amount: float):
    caption = (
        f"💸 **طلب سحب جديد (# {w_id})** 🪙\n"
        f"✨ ─────────────────── ✨\n"
        f"👤 **اللاعب:** {user.full_name}\n"
        f"🆔 **المعرف:** `{user.id}`\n"
        f"💳 **وسيلة السحب:** {method}\n"
        f"🔢 **الحساب/المحفظة:** `{acc_code}`\n"
        f"💰 **المبلغ المطلوب:** `{amount:,.2f}` NPS\n"
        f"💵 **الصافي للدفع:** `{net_amount:,.2f}` NPS\n"
        f"⏳ **الحالة:** قيد المراجعة\n"
        f"✨ ─────────────────── ✨"
    )
    kb = InlineKeyboardMarkup([
        [
            make_btn("موافقة ودفع", style="success", callback_data=f"app_w_{w_id}"),
            make_btn("رفض", style="danger", callback_data=f"rej_w_{w_id}")
        ]
    ])
    target_key = "withdraw_channel_id" if get_setting("withdraw_channel_id", "").strip() else "tx_channel_id"
    msg = await send_to_channel(bot, target_key, caption, reply_markup=kb)
    if msg:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("UPDATE withdrawals SET channel_msg_id = ? WHERE id = ?", (msg.message_id, w_id))
        conn.commit()
        conn.close()
        return msg.message_id
    return 0

async def notify_channel_withdrawal_status(bot, w: dict, status: str):
    try:
        ch_id = get_setting("withdraw_channel_id", "").strip() or get_setting("tx_channel_id", "").strip()
        if not ch_id or not w.get("channel_msg_id"):
            return
        status_text = "✅ **تمت الموافقة على السحب وتحويل الأرباح!**" if status == "approved" else "❌ **تم رفض طلب السحب وإعادة الرصيد للعميل.**"
        await bot.send_message(
            chat_id=ch_id,
            text=f"{status_text}\n📋 طلب رقم #{w['id']} للعميل `{w['user_id']}`",
            reply_to_message_id=w["channel_msg_id"],
            parse_mode="Markdown"
        )
    except Exception as e:
        logger.warning(f"Failed to send withdraw channel reply: {e}")

# ----------------------------------------------------
# 8. التفاعل والاشتراك الإجباري والبونص الترحيبي الصارم ونظام الإحالة الفعلي
# ----------------------------------------------------
async def send_start_reaction(context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int):
    try:
        reactions = ["🔥", "⚡", "🌙", "👑"]
        selected_emoji = random.choice(reactions)
        await context.bot.set_message_reaction(
            chat_id=chat_id,
            message_id=message_id,
            reaction=[{"type": "emoji", "emoji": selected_emoji}]
        )
    except Exception as e:
        logger.warning(f"Reaction failed: {e}")

async def check_user_channels_subscription(bot, user_id: int) -> tuple[bool, list]:
    try:
        channels = get_cached_channels()
        if not channels:
            return True, []

        unsubscribed = []
        for ch in channels:
            try:
                member = await bot.get_chat_member(chat_id=ch["channel_id"], user_id=user_id)
                if member.status in ['left', 'kicked']:
                    unsubscribed.append(ch)
            except Exception as e:
                logger.warning(f"Failed to check membership for channel {ch['channel_id']}: {e}")
                unsubscribed.append(ch)

        return (len(unsubscribed) == 0), unsubscribed
    except Exception as e:
        logger.error(f"Error checking channel sub: {e}")
        return True, []

def build_sub_keyboard(unsubscribed_channels: list) -> InlineKeyboardMarkup:
    keyboard = []
    for ch in unsubscribed_channels:
        title = ch.get("channel_title") or "قناة الاشتراك الإجباري"
        keyboard.append([make_btn(title, style="primary", url=ch["channel_link"])])
    keyboard.append([make_btn("تحقق من الاشتراك الآن", style="success", callback_data="check_subscription_status")])
    return InlineKeyboardMarkup(keyboard)

def build_device_verify_keyboard(user_id: int) -> InlineKeyboardMarkup:
    verify_url = f"{SERVER_URL}/play/verify_device?uid={user_id}"
    return InlineKeyboardMarkup([
        [make_btn("التحقق من الهاتف", style="danger", web_app=WebAppInfo(url=verify_url))]
    ])

def cancel_keyboard(target="back_to_main"):
    return InlineKeyboardMarkup([[make_btn("إلغاء العملية والعودة", style="danger", callback_data=target)]])

async def process_referral_on_join(user_id: int, invited_name: str, context: ContextTypes.DEFAULT_TYPE):
    try:
        is_sub, _ = await check_user_channels_subscription(context.bot, user_id)
        if not is_sub:
            return

        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT referred_by, referral_mode, device_verified, device_override_approved FROM users WHERE user_id = ?", (user_id,))
        row = cursor.fetchone()
        if not row:
            conn.close()
            return

        if not (row["device_verified"] == 1 or row["device_override_approved"] == 1):
            conn.close()
            return

        ref_id = row["referred_by"]
        ref_mode = row["referral_mode"]
        if not ref_id or int(ref_id) == int(user_id) or ref_mode == "joined_counted":
            conn.close()
            return

        ref_spin_enabled = get_setting("referral_spin_enabled", "1") == "1"
        spin_inc = 1 if ref_spin_enabled else 0

        cursor.execute(
            "UPDATE users SET referral_mode = 'joined_counted', updated_at = CURRENT_TIMESTAMP WHERE user_id = ? AND (referral_mode IS NULL OR referral_mode != 'joined_counted')",
            (user_id,)
        )
        if cursor.rowcount == 0:
            conn.commit()
            conn.close()
            return

        cursor.execute(
            """
            UPDATE users
            SET referrals_count = COALESCE(referrals_count, 0) + 1,
                free_spins = COALESCE(free_spins, 0) + ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE user_id = ?
            """,
            (spin_inc, int(ref_id))
        )
        conn.commit()
        conn.close()

        ref_user = get_user(int(ref_id))
        if ref_user:
            sync_user_to_neon(ref_user)

        if spin_inc > 0:
            add_log(int(ref_id), f"لفة إحالة مجانية (انضمام اللاعب {user_id})", 0.0)

        try:
            ref_msg = (
                f"🎉 **تم احتساب إحالة جديدة بانضمام لاعب عبر رابطك!**\n"
                f"👤 **اللاعب:** {invited_name} (`{user_id}`)\n"
            )
            if spin_inc > 0:
                ref_msg += "🎡 **تمت إضافة `1` لفة مجانية فعلية لحسابك يمكنك تدويرها في عجلة الحظ!**"
            await context.bot.send_message(chat_id=int(ref_id), text=ref_msg, parse_mode="Markdown")
        except Exception:
            pass

        ch_msg = (
            f"🔗 **إشعار إحالة جديدة (انضمام):**\n"
            f"✨ ─────────────────── ✨\n"
            f"👤 **المُحيل:** `{ref_id}`\n"
            f"🆕 **اللاعب المدعو:** {invited_name} (`{user_id}`)\n"
            f"🎁 **ما تم منحه:** {'1 لفة مجانية فعلية' if spin_inc > 0 else 'تسجيل إحالة بدون لفة (موقوف)'}\n"
            f"📅 **الوقت:** `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`\n"
            f"✨ ─────────────────── ✨"
        )
        await send_to_channel(context.bot, "ref_channel_id", ch_msg)
    except Exception as e:
        logger.error(f"Error processing referral on join: {e}")

async def activate_referral_on_first_deposit(user_id: int, context: ContextTypes.DEFAULT_TYPE):
    try:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT referred_by, referral_credited, full_name FROM users WHERE user_id = ?", (user_id,))
        row = cursor.fetchone()
        if not row:
            conn.close()
            return

        ref_id = row["referred_by"]
        already_credited = int(row["referral_credited"] or 0)
        invited_name = row["full_name"] or "لاعب"

        if not ref_id or int(ref_id) == int(user_id) or already_credited == 1:
            conn.close()
            return

        cursor.execute(
            """
            UPDATE users
            SET referral_credited = 1,
                updated_at = CURRENT_TIMESTAMP
            WHERE user_id = ? AND referral_credited = 0
            """,
            (user_id,)
        )
        if cursor.rowcount == 0:
            conn.commit()
            conn.close()
            return

        ref_reward_enabled = get_setting("referral_reward_enabled", "0") == "1"
        ref_reward_amt = float(get_setting("referral_reward", "50")) if ref_reward_enabled else 0.0
        bal_inc = ref_reward_amt if ref_reward_amt > 0 else 0.0

        cursor.execute(
            """
            UPDATE users
            SET active_referrals_count = COALESCE(active_referrals_count, 0) + 1,
                balance = COALESCE(balance, 0.0) + ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE user_id = ?
            """,
            (bal_inc, int(ref_id))
        )
        conn.commit()
        conn.close()

        ref_user = get_user(int(ref_id))
        if ref_user:
            sync_user_to_neon(ref_user)

        if bal_inc > 0:
            add_log(int(ref_id), f"مكافأة إحالة نشطة (أول شحن للعميل {user_id})", bal_inc)

        try:
            ref_text = (
                f"🔥 **أصبحت إحالتك نشطة الآن!**\n"
                f"✨ ─────────────────── ✨\n"
                f"👤 **العميل المدعو:** {invited_name}\n"
                f"🆔 **المعرف:** `{user_id}`\n"
                f"✅ **أتم أول عملية شحن ناجحة وتم احتسابه ضمن الإحالات النشطة!**"
            )
            if bal_inc > 0:
                ref_text += f"\n💰 **حصلت على `{bal_inc:,.2f}` NPS مكافأة!**"
            ref_text += "\n✨ ─────────────────── ✨"
            await context.bot.send_message(chat_id=int(ref_id), text=ref_text, parse_mode="Markdown")
        except Exception:
            pass

        ch_msg = (
            f"🔥 **إشعار إحالة نشطة (أول شحن):**\n"
            f"✨ ─────────────────── ✨\n"
            f"👤 **المُحيل:** `{ref_id}`\n"
            f"🆕 **اللاعب المدعو:** {invited_name} (`{user_id}`)\n"
            f"🎁 **ما تم منحه:** `{bal_inc:,.2f}` NPS\n"
            f"📅 **الوقت:** `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`\n"
            f"✨ ─────────────────── ✨"
        )
        await send_to_channel(context.bot, "ref_channel_id", ch_msg)
    except Exception as e:
        logger.error(f"Error activating referral on first deposit: {e}")

async def process_welcome_bonus(user_id: int, context: ContextTypes.DEFAULT_TYPE):
    try:
        welcome_enabled = get_setting("welcome_bonus_enabled", "1") == "1"
        if not welcome_enabled:
            return

        welcome_bonus = float(get_setting("welcome_bonus", "50"))
        if welcome_bonus <= 0:
            return

        u = get_user(user_id)
        if not u or u.get("is_banned") == 1:
            return
        if u.get("captcha_answer") != "passed" or u.get("phone_verified") != 1:
            return
        if not (u.get("device_verified") == 1 or u.get("device_override_approved") == 1):
            return
        if u.get("welcome_bonus_claimed", 0) == 1:
            return

        conn = get_db()
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE users
            SET welcome_bonus_claimed = 1,
                balance = balance + ?,
                updated_at = CURRENT_TIMESTAMP
            WHERE user_id = ?
              AND welcome_bonus_claimed = 0
              AND phone_verified = 1
              AND (device_verified = 1 OR device_override_approved = 1)
              AND is_banned = 0
            """,
            (welcome_bonus, user_id)
        )
        updated = cursor.rowcount
        conn.commit()
        conn.close()

        if updated == 1:
            add_log(user_id, "بونص ترحيبي صارم لمرة واحدة", welcome_bonus)
            updated_u = get_user(user_id)
            if updated_u:
                sync_user_to_neon(updated_u)
            try:
                await context.bot.send_message(
                    chat_id=user_id,
                    text=f"🎁 **مبارك! حصلت على البونص الترحيبي قدره `{welcome_bonus}` NPS لمرة واحدة لإتمام التوثيق والاشتراك بنجاح!**",
                    parse_mode="Markdown"
                )
            except Exception:
                pass
            ch_msg = (
                f"🎁 **إشعار استلام بونص ترحيبي:**\n"
                f"✨ ─────────────────── ✨\n"
                f"👤 **اللاعب:** {u.get('full_name', 'لاعب')}\n"
                f"🆔 **المعرف:** `{user_id}`\n"
                f"💰 **قيمة البونص:** `{welcome_bonus:,.2f}` NPS\n"
                f"📅 **الوقت:** `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`\n"
                f"✨ ─────────────────── ✨"
            )
            await send_to_channel(context.bot, "bonus_channel_id", ch_msg)
    except Exception as e:
        logger.error(f"Error processing strict welcome bonus: {e}")

# ----------------------------------------------------
# 9. إذاعة جماعية في الخلفية
# ----------------------------------------------------
async def run_background_broadcast(bot, admin_chat_id: int, user_ids: list, text: str = None, photo_file_id: str = None):
    if BROADCAST_STATE["running"]:
        try:
            await bot.send_message(chat_id=admin_chat_id, text="⚠️ **توجد إذاعة جماعية قيد الإرسال حالياً. يرجى انتظار انتهائها.**", parse_mode="Markdown")
        except Exception:
            pass
        return

    BROADCAST_STATE["running"] = True
    BROADCAST_STATE["sent"] = 0
    BROADCAST_STATE["failed"] = 0
    BROADCAST_STATE["total"] = len(user_ids)

    try:
        batch_size = 20
        for i in range(0, len(user_ids), batch_size):
            batch = user_ids[i:i + batch_size]
            tasks = []
            for uid in batch:
                if photo_file_id:
                    tasks.append(bot.send_photo(chat_id=uid, photo=photo_file_id, caption=text or "", parse_mode="Markdown"))
                else:
                    tasks.append(bot.send_message(chat_id=uid, text=text, parse_mode="Markdown"))

            results = await asyncio.gather(*tasks, return_exceptions=True)
            for res in results:
                if isinstance(res, Exception):
                    BROADCAST_STATE["failed"] += 1
                else:
                    BROADCAST_STATE["sent"] += 1

            await asyncio.sleep(0.8)

        await bot.send_message(
            chat_id=admin_chat_id,
            text=(
                f"✅ **اكتملت الإذاعة الجماعية بنجاح دون توقف البوت!**\n"
                f"👥 **الإجمالي:** `{BROADCAST_STATE['total']}`\n"
                f"📨 **تم الإرسال:** `{BROADCAST_STATE['sent']}`\n"
                f"⚠️ **تعذر الإرسال:** `{BROADCAST_STATE['failed']}`"
            ),
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[make_btn("لوحة الإدارة العليا", style="danger", callback_data="open_admin_panel")]])
        )
    except Exception as e:
        logger.error(f"Background broadcast error: {e}")
    finally:
        BROADCAST_STATE["running"] = False

# ----------------------------------------------------
# 10. القوائم ولوحات التحكم الحديثة
# ----------------------------------------------------
def _cfg_btn(btn_key: str, **kwargs) -> InlineKeyboardButton:
    cfg = get_button_cfg(btn_key)
    return make_btn(
        cfg["label"],
        style=cfg["style"],
        custom_emoji_id=cfg["custom_emoji_id"] or None,
        **kwargs
    )

def main_menu_keyboard(is_admin=False):
    games_url = f"{SERVER_URL}/games"
    wheel_url = f"{SERVER_URL}/wheel"

    keyboard = [
        [_cfg_btn("btn_games", web_app=WebAppInfo(url=games_url))],
        [_cfg_btn("btn_wheel", web_app=WebAppInfo(url=wheel_url))],
        [_cfg_btn("btn_offers", callback_data="btn_offers"), _cfg_btn("btn_deposit", callback_data="btn_deposit")],
        [_cfg_btn("btn_withdraw", callback_data="btn_withdraw"), _cfg_btn("btn_account", callback_data="btn_account")],
        [_cfg_btn("btn_referral", callback_data="btn_referral"), _cfg_btn("btn_send_proof", callback_data="btn_send_proof")],
        [_cfg_btn("btn_gift", callback_data="btn_gift")],
        [_cfg_btn("btn_logs", callback_data="btn_logs"), _cfg_btn("btn_support", callback_data="btn_support")],
        [_cfg_btn("btn_dev_channel", url="https://t.me/lerafree")]
    ]
    if is_admin:
        keyboard.insert(0, [_cfg_btn("btn_admin_panel", callback_data="open_admin_panel")])
    return InlineKeyboardMarkup(keyboard)

def admin_wheel_algo_keyboard():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT key, value FROM settings WHERE key LIKE 'wheel_prob_%'")
    probs = {row['key']: row['value'] for row in cursor.fetchall()}
    conn.close()

    def p(k, default="0"):
        return probs.get(k, default)

    keyboard = [
        [make_btn(f"حظ أوفر: {p('wheel_prob_luck', '25')}%", style="danger", callback_data="adm_set_wheel_prob_luck")],
        [make_btn(f"حاول مرة أخرى: {p('wheel_prob_try_again', '15')}%", style="primary", callback_data="adm_set_wheel_prob_try_again")],
        [make_btn(f"5 NPS: {p('wheel_prob_5', '20')}%", style="primary", callback_data="adm_set_wheel_prob_5"), make_btn(f"10 NPS: {p('wheel_prob_10', '15')}%", style="primary", callback_data="adm_set_wheel_prob_10")],
        [make_btn(f"15 NPS: {p('wheel_prob_15', '10')}%", style="primary", callback_data="adm_set_wheel_prob_15"), make_btn(f"25 NPS: {p('wheel_prob_25', '7')}%", style="primary", callback_data="adm_set_wheel_prob_25")],
        [make_btn(f"50 NPS: {p('wheel_prob_50', '4')}%", style="success", callback_data="adm_set_wheel_prob_50"), make_btn(f"100 NPS: {p('wheel_prob_100', '2')}%", style="success", callback_data="adm_set_wheel_prob_100")],
        [make_btn(f"250 NPS: {p('wheel_prob_250', '1')}%", style="success", callback_data="adm_set_wheel_prob_250"), make_btn(f"بونص 20%: {p('wheel_prob_dep_bonus_20', '0.8')}%", style="primary", callback_data="adm_set_wheel_prob_dep_bonus_20")],
        [make_btn(f"500 NPS: {p('wheel_prob_500', '0.15')}%", style="success", callback_data="adm_set_wheel_prob_500"), make_btn(f"1000 NPS: {p('wheel_prob_1000', '0.05')}%", style="success", callback_data="adm_set_wheel_prob_1000")],
        [make_btn("قسم العجلة والحظ", style="danger", callback_data="adm_sec_wheel")]
    ]
    return InlineKeyboardMarkup(keyboard)

def admin_panel_keyboard():
    maint_active = is_maintenance_active()
    maint_label = "وضع الصيانة: مغلق حالياً" if maint_active else "وضع الصيانة: البوت يعمل"
    maint_style = "danger" if maint_active else "success"
    verify_url = f"{SERVER_URL}/play/verify_device"

    keyboard = [
        [make_btn(maint_label, style=maint_style, callback_data="adm_toggle_maint")],
        [make_btn("الأسعار والحدود والبونصات", style="primary", callback_data="adm_sec_prices"), make_btn("خوارزمية العجلة والحظ", style="primary", callback_data="adm_sec_wheel")],
        [make_btn("الشحن والسحب والطلبات", style="success", callback_data="adm_sec_finance"), make_btn("إدارة اللاعبين والأرصدة", style="primary", callback_data="adm_sec_users")],
        [make_btn("الأكواد والهدايا والعروض", style="primary", callback_data="adm_sec_codes"), make_btn("إدارة قنوات البوت", style="primary", callback_data="adm_sec_channels")],
        [make_btn("الإذاعة والرسائل الجماعية", style="primary", callback_data="adm_sec_broadcast"), make_btn("تخصيص الأزرار والإيموجي", style="primary", callback_data="adm_sec_buttons")],
        [make_btn("موقع تحقق جوال", style="danger", web_app=WebAppInfo(url=verify_url)), make_btn("الإحصائيات والأدمنية", style="primary", callback_data="adm_sec_system")],
        [make_btn("العودة للقائمة الرئيسية", style="danger", callback_data="back_to_main")]
    ]
    return InlineKeyboardMarkup(keyboard)

def admin_sec_prices_keyboard():
    welcome_enabled = get_setting("welcome_bonus_enabled", "1") == "1"
    welcome_status = "مفعل" if welcome_enabled else "معطل"
    welcome_amt = get_setting("welcome_bonus", "50")

    ref_enabled = get_setting("referral_reward_enabled", "0") == "1"
    ref_status = "مفعل" if ref_enabled else "معطل"
    ref_amt = get_setting("referral_reward", "50")

    ref_spin_enabled = get_setting("referral_spin_enabled", "1") == "1"
    ref_spin_status = "مفعل" if ref_spin_enabled else "معطل"

    active_ref_pct = get_setting("active_ref_profit_percent", "10")
    active_ref_days = get_setting("active_ref_dist_days", "5")

    dep_bonus = get_setting("deposit_bonus_percent", "0")
    w_comm = get_setting("withdraw_commission_percent", "0")
    min_dep = get_setting("min_deposit", "50")
    min_w = get_setting("min_withdraw", "1500")

    return InlineKeyboardMarkup([
        [make_btn(f"البونص الترحيبي ({welcome_amt} NPS): {welcome_status}", style="success" if welcome_enabled else "danger", callback_data="adm_toggle_welcome"),
         make_btn("تعديل قيمة الترحيبي", style="primary", callback_data="adm_set_welcome_amt")],
        [make_btn(f"مكافأة الإحالة ({ref_amt} NPS): {ref_status}", style="success" if ref_enabled else "danger", callback_data="adm_toggle_ref_bonus"),
         make_btn("تعديل قيمة الإحالة", style="primary", callback_data="adm_set_ref_amt")],
        [make_btn(f"نسبة أرباح الإحالة النشطة ({active_ref_pct}%)", style="success", callback_data="adm_set_active_ref_pct"),
         make_btn(f"التوزيع كل ({active_ref_days}) أيام", style="primary", callback_data="adm_set_active_ref_days")],
        [make_btn(f"لفة الإحالة المجانية (فوري عند الانضمام): {ref_spin_status}", style="success" if ref_spin_enabled else "danger", callback_data="adm_toggle_ref_spin")],
        [make_btn(f"بونص الشحن ({dep_bonus}%)", style="primary", callback_data="adm_set_dep_bonus"),
         make_btn(f"عمولة السحب ({w_comm}%)", style="primary", callback_data="adm_set_w_commission")],
        [make_btn(f"حد الشحن الأدنى ({min_dep})", style="primary", callback_data="adm_set_min_dep"),
         make_btn(f"حد السحب الأدنى ({min_w})", style="primary", callback_data="adm_set_min_w")],
        [make_btn("لوحة الإدارة العليا", style="danger", callback_data="open_admin_panel")]
    ])

def admin_sec_wheel_keyboard():
    return InlineKeyboardMarkup([
        [make_btn("تعديل نسب خوارزمية العجلة", style="primary", callback_data="adm_wheel_algo")],
        [make_btn("منح لفات مجانية", style="success", callback_data="adm_grant_spins_menu")],
        [make_btn("لوحة الإدارة العليا", style="danger", callback_data="open_admin_panel")]
    ])

def admin_sec_finance_keyboard():
    return InlineKeyboardMarkup([
        [make_btn("طلبات الشحن المعلقة", style="success", callback_data="adm_deposits"),
         make_btn("طلبات السحب المعلقة", style="danger", callback_data="adm_withdraws")],
        [make_btn("إدارة حسابات ووسائل الشحن", style="primary", callback_data="adm_dep_methods")],
        [make_btn("لوحة الإدارة العليا", style="danger", callback_data="open_admin_panel")]
    ])

def admin_sec_users_keyboard():
    return InlineKeyboardMarkup([
        [make_btn("إضافة رصيد للاعب", style="success", callback_data="adm_add_bal"),
         make_btn("خصم رصيد من لاعب", style="danger", callback_data="adm_sub_bal")],
        [make_btn("تفاصيل عميل كاملة", style="primary", callback_data="adm_user_info"),
         make_btn("سجل ونقاط اللاعبين", style="primary", callback_data="adm_players_log")],
        [make_btn("الإحالات النشطة والمستحقات", style="primary", callback_data="adm_active_referrals")],
        [make_btn("تصفير كامل الأرصدة إلى 50 ليرة", style="danger", callback_data="adm_reset_all_bal_confirm")],
        [make_btn("حظر مستخدم", style="danger", callback_data="adm_ban"),
         make_btn("فك الحظر", style="success", callback_data="adm_unban")],
        [make_btn("لوحة الإدارة العليا", style="danger", callback_data="open_admin_panel")]
    ])

def admin_sec_codes_keyboard():
    return InlineKeyboardMarkup([
        [make_btn("توليد أكواد دفعة", style="success", callback_data="adm_batch_codes"),
         make_btn("إنشاء كود فردي", style="success", callback_data="adm_make_gift")],
        [make_btn("الأكواد النشطة وإلغاء كود", style="primary", callback_data="adm_active_codes"),
         make_btn("إلغاء تقييد الأكواد", style="primary", callback_data="adm_code_restrictions")],
        [make_btn("إدارة العروض الحالية", style="primary", callback_data="adm_offers_menu")],
        [make_btn("لوحة الإدارة العليا", style="danger", callback_data="open_admin_panel")]
    ])

def admin_sec_channels_keyboard():
    entry_ch = get_setting("entry_channel_id", "") or "غير محددة"
    ref_ch = get_setting("ref_channel_id", "") or "غير محددة"
    tx_ch = get_setting("tx_channel_id", "") or "غير محددة"
    w_ch = get_setting("withdraw_channel_id", "") or "غير محددة"
    bonus_ch = get_setting("bonus_channel_id", "") or "غير محددة"
    device_ch = get_setting("device_channel_id", "@mobailegoldn") or "@mobailegoldn"
    wheel_ch = get_setting("wheel_channel_id", "") or "غير محددة"
    codes_ch = get_setting("codes_channel_id", "") or "غير محددة"
    supp_grp = get_setting("support_group_id", "") or "غير محددة"
    return InlineKeyboardMarkup([
        [make_btn("قنوات الاشتراك الإجباري", style="primary", callback_data="adm_channels_menu")],
        [make_btn(f"قناة إشعارات الدخول: {entry_ch}", style="primary", callback_data="adm_set_ch_entry")],
        [make_btn(f"قناة إشعارات الإحالات: {ref_ch}", style="primary", callback_data="adm_set_ch_ref")],
        [make_btn(f"قناة طلبات الشحن: {tx_ch}", style="success", callback_data="adm_set_ch_tx")],
        [make_btn(f"قناة طلبات السحب: {w_ch}", style="danger", callback_data="adm_set_ch_withdraw")],
        [make_btn(f"قناة البونص الترحيبي: {bonus_ch}", style="primary", callback_data="adm_set_ch_bonus")],
        [make_btn(f"قناة معلومات الجوال: {device_ch}", style="danger", callback_data="adm_set_ch_device")],
        [make_btn(f"اشعارات العجلة: {wheel_ch}", style="primary", callback_data="adm_set_ch_wheel")],
        [make_btn(f"قناة اشعارات الاكواد: {codes_ch}", style="success", callback_data="adm_set_ch_codes")],
        [make_btn(f"كروب الدعم (نظام التذاكر): {supp_grp}", style="success", callback_data="adm_set_ch_support")],
        [make_btn("🧪 إرسال إشعارات تجريبية", style="success", callback_data="adm_test_channels_menu")],
        [make_btn("لوحة الإدارة العليا", style="danger", callback_data="open_admin_panel")]
    ])

def admin_sec_broadcast_keyboard():
    status_lbl = "الإذاعة تعمل بالخلفية حالياً" if BROADCAST_STATE["running"] else "جاهز للإرسال دون توقف البوت"
    return InlineKeyboardMarkup([
        [make_btn(f"الحالة: {status_lbl}", style="success" if not BROADCAST_STATE["running"] else "danger", callback_data="adm_bc_status")],
        [make_btn("إذاعة جماعية نصية", style="primary", callback_data="adm_bc_txt"),
         make_btn("إذاعة جماعية مصورة", style="primary", callback_data="adm_bc_img")],
        [make_btn("إرسال رسالة خاصة لعميل", style="success", callback_data="adm_pm_txt")],
        [make_btn("لوحة الإدارة العليا", style="danger", callback_data="open_admin_panel")]
    ])

def admin_sec_system_keyboard():
    neon_status = "متصل" if USE_NEON else "غير مفعل (SQLite محلي)"
    return InlineKeyboardMarkup([
        [make_btn("الإحصائيات الشاملة للمنصة", style="success", callback_data="adm_stats")],
        [make_btn(f"حالة Neon.tech: {neon_status}", style="primary", callback_data="adm_neon_status")],
        [make_btn("عرض قائمة الأدمنية", style="primary", callback_data="adm_list_admins")],
        [make_btn("إضافة أدمن", style="success", callback_data="adm_add_admin"),
         make_btn("إزالة أدمن", style="danger", callback_data="adm_del_admin")],
        [make_btn("لوحة الإدارة العليا", style="danger", callback_data="open_admin_panel")]
    ])

def admin_sec_buttons_keyboard():
    kb = []
    keys = list(DEFAULT_BUTTONS.keys())
    for i in range(0, len(keys), 2):
        row = []
        for k in keys[i:i+2]:
            cfg = get_button_cfg(k)
            row.append(make_btn(cfg["label"], style=cfg["style"], callback_data=f"adm_edit_btn_{k}"))
        kb.append(row)
    kb.append([make_btn("لوحة الإدارة العليا", style="danger", callback_data="open_admin_panel")])
    return InlineKeyboardMarkup(kb)

def admin_single_button_edit_keyboard(btn_key: str):
    return InlineKeyboardMarkup([
        [make_btn("تعديل اسم الزر", style="primary", callback_data=f"adm_btn_rename_{btn_key}")],
        [make_btn("إضافة أو تعديل إيموجي بروميوم", style="primary", callback_data=f"adm_btn_emoji_{btn_key}"),
         make_btn("حذف الإيموجي المخصص", style="danger", callback_data=f"adm_btn_clremoji_{btn_key}")],
        [make_btn("أزرق (Primary)", style="primary", callback_data=f"adm_btn_style_{btn_key}_primary"),
         make_btn("أخضر (Success)", style="success", callback_data=f"adm_btn_style_{btn_key}_success"),
         make_btn("أحمر (Danger)", style="danger", callback_data=f"adm_btn_style_{btn_key}_danger")],
        [make_btn("العودة لقائمة الأزرار", style="danger", callback_data="adm_sec_buttons")]
    ])

# ----------------------------------------------------
# 11. المعالجات والأوامر الرئيسية
# ----------------------------------------------------
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        user = update.effective_user
        chat_id = update.effective_chat.id

        await send_start_reaction(context, chat_id, update.message.message_id)

        if is_maintenance_active() and not is_admin_user(user.id):
            await update.message.reply_text("🛠️ **السيرفر حالياً في حالة صيانة وتحديثات دورية.**\nيرجى المحاولة لاحقاً.")
            return

        u = get_user(user.id)
        is_admin = is_admin_user(user.id)

        # الأدمن الأساسي يدخل للبوت فوراً دون أي خطوات أمان
        if DEFAULT_ADMIN_ID and user.id == DEFAULT_ADMIN_ID:
            if not u:
                u = create_user(user.id, user.full_name, referred_by=None, step='main')
            u["is_verified"] = 1
            u["phone_verified"] = 1
            u["captcha_answer"] = "passed"
            u["device_verified"] = 1
            u["device_override_approved"] = 1
            u["step"] = "main"
            save_user(u)
            await send_main_dashboard(chat_id, user.id, user.full_name, True, context)
            return

        if u and u.get("is_banned"):
            await update.message.reply_text("❌ حسابك محظور من استخدام السيرفر.")
            return

        if not u:
            ref_id = None
            if context.args:
                raw_arg = context.args[0].strip()
                ref_owner = get_user_by_ref_code(raw_arg)
                if ref_owner and int(ref_owner["user_id"]) != int(user.id):
                    ref_id = int(ref_owner["user_id"])
                elif raw_arg.isdigit():
                    cand = int(raw_arg)
                    if cand != user.id:
                        ref_id = cand

            u = create_user(user.id, user.full_name, referred_by=ref_id, step='phone')

            username_str = f" (@{user.username})" if user.username else ""
            ref_msg = f"\n🔗 **تمت الإحالة بواسطة:** `{ref_id}`" if ref_id else ""

            entry_msg = (
                f"🔔 **إشعار دخول لاعب جديد للبوت:** ✨\n"
                f"✨ ─────────────────── ✨\n"
                f"👤 **الاسم:** {user.full_name}{username_str}\n"
                f"🆔 **المعرف (ID):** `{user.id}`{ref_msg}\n"
                f"📅 **الوقت:** `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`\n"
                f"✨ ─────────────────── ✨"
            )
            await send_to_channel(context.bot, "entry_channel_id", entry_msg)

            btn = ReplyKeyboardMarkup([[KeyboardButton("مشاركة الرقم للتوثيق", request_contact=True)]], resize_keyboard=True, one_time_keyboard=True)
            msg = (
                f"👋 **أهلاً بك يا {user.full_name} في منصة Golden Games!** 🎮\n\n"
                f"📱 **الخطوة 1:** يرجى مشاركة رقم هاتفك الشخصي لمرة واحدة لتأكيد الحساب والبدء:"
            )
            await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=btn)
            return

        step = u.get("step", "main")

        # 1) مشاركة الرقم
        if not u.get("phone_verified") or step == "phone":
            btn = ReplyKeyboardMarkup([[KeyboardButton("مشاركة الرقم للتوثيق", request_contact=True)]], resize_keyboard=True, one_time_keyboard=True)
            await update.message.reply_text("📱 **الخطوة 1:** يرجى مشاركة رقمك لمرة واحدة فقط لتأكيد الحساب والبدء:", reply_markup=btn)
            return

        # 2) حلاوة الجبن
        if u.get("captcha_answer") != "passed" or step == "captcha":
            u["step"] = "captcha"
            save_user(u)
            await update.message.reply_text("⚠️ **الخطوة 2 - اختبار الأمان:**\nما هي الحلاوة الجبن الأصلية؟ (حمصية أم حموية؟)\n✍️ أرسل إجابتك:")
            return

        # 3) التحقق من الهاتف عبر صفحة الويب (حصراً سوريا + منع تكرار الجوال)
        dev_id_curr = (u.get("device_id") or "").strip()
        if dev_id_curr and u.get("device_override_approved", 0) != 1:
            owner_id = get_device_owner_id(dev_id_curr, exclude_user_id=user.id)
            if owner_id is not None:
                u["device_verified"] = 0
                u["step"] = "device_verify"
                save_user(u)
                acc_cnt = get_device_accounts_count(dev_id_curr, exclude_user_id=user.id) + 1
                loc_str = f"{u.get('device_country', '')} - {u.get('device_city', '')}".strip(" -") or "غير معروف"
                await send_device_info_to_channel(
                    context.bot, user.id, user.full_name, user.username or "",
                    u.get("device_ip", "unknown"), loc_str, dev_id_curr,
                    is_duplicate=True, is_vpn=False, accounts_count=acc_cnt
                )
                await update.message.reply_text("🚫 مابصير تاخد حسابين من نفس الجوال، لكل جوال حساب")
                return

        if not (u.get("device_verified") == 1 or u.get("device_override_approved") == 1) or step == "device_verify":
            u["step"] = "device_verify"
            save_user(u)
            dv_msg = await update.message.reply_text(
                "🛡️ **الخطوة 3 - حماية الجهاز:**\n"
                "اضغط على زر **التحقق من الهاتف** أدناه لفحص جهازك وموقعك (يجب أن تكون في سوريا وبدون VPN):",
                parse_mode="Markdown",
                reply_markup=build_device_verify_keyboard(user.id)
            )
            context.user_data["device_verify_msg_id"] = dv_msg.message_id
            return

        # 4) الاشتراك الإجباري
        is_subscribed, unsubscribed = await check_user_channels_subscription(context.bot, user.id)
        if not is_subscribed:
            await update.message.reply_text("⚠️ **يرجى الاشتراك بالقنوات أولاً للحصول على البونص واستخدام البوت:**", reply_markup=build_sub_keyboard(unsubscribed), parse_mode="Markdown")
            return

        if u.get("referred_by") and u.get("referral_mode") != "joined_counted":
            await process_referral_on_join(user.id, user.full_name, context)

        await process_welcome_bonus(user.id, context)
        await send_main_dashboard(chat_id, user.id, user.full_name, is_admin, context)
    except Exception as e:
        logger.error(f"Error in start_command: {e}")

async def send_main_dashboard(chat_id, user_id, full_name, is_admin, context):
    try:
        u = get_user(user_id)
        bal = u.get("balance", 0.0) if u else 0.0
        spins = u.get("free_spins", 0) if u else 0
        maint_msg = "\n🛠️ **ملاحظة:** البوت في وضع الصيانة حالياً (يمكنك التحكم من لوحة الإدارة)." if is_maintenance_active() else ""

        text = (
            f"👑 **مرحباً بك في منصة الألعاب Golden Games 2026** 🎰{maint_msg}\n"
            f"✨ ─────────────────── ✨\n"
            f"👤 **اللاعب:** {full_name}\n"
            f"🆔 **المعرف (ID):** `{user_id}`\n"
            f"💰 **رصيدك الحالي:** `{bal:,.2f}` NPS\n"
            f"🎡 **اللفات المجانية:** `{spins}` لفة\n"
            f"✨ ─────────────────── ✨\n\n"
            f"👇 اختر اللعبة أو القسم المراد من الأزرار أدناه:"
        )
        await context.bot.send_message(chat_id=chat_id, text=text, parse_mode="Markdown", reply_markup=main_menu_keyboard(is_admin))
    except Exception as e:
        logger.error(f"Error in send_main_dashboard: {e}")

# ----------------------------------------------------
# 12. معالجة نظام تذاكر الدعم الفني وإرسالها لكروب الدعم المخصص
# ----------------------------------------------------
async def create_support_ticket(context: ContextTypes.DEFAULT_TYPE, user, text: str = "", photo_file_id: str = None):
    supp_group = get_setting("support_group_id", "").strip()
    if not supp_group:
        logger.warning("Support group is not configured.")
        return

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("INSERT INTO support_tickets (user_id, group_msg_id, status) VALUES (?, 0, 'open')", (user.id,))
    ticket_id = cursor.lastrowid
    cursor.execute("SELECT COUNT(*) FROM deposits WHERE user_id = ? AND status = 'approved'", (user.id,))
    dep_count = int(cursor.fetchone()[0] or 0)
    conn.commit()
    conn.close()

    u = get_user(user.id) or {}
    uname_str = f"@{user.username}" if getattr(user, "username", None) else "لا يوجد"
    bal = float(u.get("balance", 0.0))
    total_refs = int(u.get("referrals_count", 0))
    active_refs = int(u.get("active_referrals_count", 0))
    inactive_refs = max(0, total_refs - active_refs)
    spins_left = int(u.get("free_spins", 0))

    ticket_text = (
        f"🎫 **تذكرة دعم فني جديدة (# {ticket_id})**\n"
        f"✨ ─────────────────── ✨\n"
        f"👤 **الاسم:** {user.full_name}\n"
        f"🔖 **المعرف:** {uname_str}\n"
        f"🆔 **ايدي الحساب:** `{user.id}`\n"
        f"💳 **عدد الشحنات:** `{dep_count}`\n"
        f"💰 **الرصيد:** `{bal:,.2f}` NPS\n"
        f"🟢 **الإحالات النشطة:** `{active_refs}`\n"
        f"⚪ **الإحالات غير النشطة:** `{inactive_refs}`\n"
        f"🎡 **اللفات المتبقية:** `{spins_left}` لفة\n"
        f"✨ ─────────────────── ✨\n"
        f"📝 **الرسالة:** {text or 'صورة مرفقة'}\n"
        f"✨ ─────────────────── ✨\n"
        f"💡 للرد على العميل: يجب الضغط على زر **رد** أولاً."
    )
    kb = InlineKeyboardMarkup([
        [
            make_btn("رد", style="success", callback_data=f"tkt_reply_{ticket_id}_{user.id}"),
            make_btn("إغلاق التذكرة", style="danger", callback_data=f"tkt_close_{ticket_id}_{user.id}")
        ]
    ])
    try:
        if photo_file_id:
            msg = await context.bot.send_photo(chat_id=supp_group, photo=photo_file_id, caption=ticket_text, parse_mode="Markdown", reply_markup=kb)
        else:
            msg = await context.bot.send_message(chat_id=supp_group, text=ticket_text, parse_mode="Markdown", reply_markup=kb)
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("UPDATE support_tickets SET group_msg_id = ? WHERE id = ?", (msg.message_id, ticket_id))
        conn.commit()
        conn.close()
    except Exception as e:
        logger.error(f"Failed to send support ticket to group {supp_group}: {e}")

# ----------------------------------------------------
# 13. معالجة الصور والإثباتات وصور الدعم الفني والإذاعة
# ----------------------------------------------------
async def handle_photo_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        user = update.effective_user
        chat = update.effective_chat
        message = update.message
        supp_group_id = get_setting("support_group_id", "").strip()
        if chat.type in ("group", "supergroup") and (_is_same_support_group(chat.id, supp_group_id) or user.id in SUPPORT_ACTIVE_REPLIERS):
            if user.id in SUPPORT_ACTIVE_REPLIERS:
                active_info = SUPPORT_ACTIVE_REPLIERS[user.id]
                tkt_id = active_info["ticket_id"]
                target_uid = active_info["user_id"]
                photo_file_id = message.photo[-1].file_id
                caption = message.caption or ""
                try:
                    await context.bot.send_photo(
                        chat_id=int(target_uid),
                        photo=photo_file_id,
                        caption=f"💬 **رد من الإدارة:**\n\n{caption}" if caption else "💬 **رد من الإدارة:**",
                        parse_mode="Markdown"
                    )
                    SUPPORT_ACTIVE_REPLIERS.pop(user.id, None)
                    await message.reply_text(f"✅ تم إرسال رد الإدارة (صورة) للعميل بنجاح (تذكرة #{tkt_id}).")
                except Exception as send_e:
                    logger.error(f"Support photo reply failed: {send_e}")
                    await message.reply_text("❌ تعذر إرسال الصورة للعميل.")
                return
        if is_rate_limited(user.id):
            return

        if is_maintenance_active() and not is_admin_user(user.id):
            await update.message.reply_text("🛠️ **السيرفر في حالة صيانة حالياً.**")
            return

        u = get_user(user.id)
        if not u or u.get("is_banned"):
            return

        step = u.get("step", "main")
        photo_file_id = update.message.photo[-1].file_id
        caption = update.message.caption or "بدون وصف"

        if step == "input_support_msg":
            u["step"] = "main"
            save_user(u)
            await create_support_ticket(context, user, text=caption, photo_file_id=photo_file_id)
            await update.message.reply_text(
                "✅ **تم فتح تذكرة الدعم وإرسال صورتك لفريق الدعم الفني بنجاح.**",
                reply_markup=InlineKeyboardMarkup([[make_btn("القائمة الرئيسية", style="primary", callback_data="back_to_main")]])
            )
            return

        if step == "user_upload_proof":
            u["step"] = "main"
            save_user(u)
            msg_text = (
                f"📸 **إثبات إصابة/فوز جديد من عميل:**\n"
                f"✨ ─────────────────── ✨\n"
                f"👤 **الاسم:** {user.full_name}\n"
                f"🆔 **المعرف:** `{user.id}`\n"
                f"📝 **التفاصيل/الوصف:** {caption}"
            )
            await send_to_channel(context.bot, "entry_channel_id", msg_text, photo_file_id=photo_file_id)
            await update.message.reply_text("✅ **تم إرسال صورة الإثبات إلى الإدارة بنجاح!**", reply_markup=InlineKeyboardMarkup([[make_btn("القائمة الرئيسية", style="primary", callback_data="back_to_main")]]))
            return

        if step == "deposit_step_tx":
            amt = context.user_data.get("dep_amount", 0.0)
            method = context.user_data.get("dep_method", "غير محدد")

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO deposits (user_id, method, amount, tx_id, photo_file_id, status, timestamp, channel_msg_id)
                VALUES (?, ?, ?, ?, ?, 'pending', ?, 0)
            """, (user.id, method, float(amt), f"إيصال مصور: {caption}", photo_file_id, datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
            dep_id = cursor.lastrowid
            conn.commit()
            conn.close()

            u["step"] = "main"
            save_user(u)

            await update.message.reply_text("✅ **تم تقديم طلب الشحن مع صورة الإيصال بنجاح وهو قيد المراجعة.**", reply_markup=InlineKeyboardMarkup([[make_btn("القائمة الرئيسية", style="primary", callback_data="back_to_main")]]))
            await send_deposit_to_channel(context.bot, dep_id, user, method, amt, f"إيصال مصور: {caption}", photo_file_id)
            return

        if is_admin_user(user.id) and step.startswith("adm_input_rep_supp_"):
            target_id = int(step.replace("adm_input_rep_supp_", ""))
            try:
                await context.bot.send_photo(chat_id=target_id, photo=photo_file_id, caption=f"💬 **رد من الإدارة:**\n\n{caption}", parse_mode="Markdown")
                u["step"] = "main"
                save_user(u)
                await update.message.reply_text(f"✅ تم إرسال الصورة والرد من الإدارة للعميل `{target_id}` بنجاح.")
            except Exception:
                await update.message.reply_text("❌ تعذر إرسال الصورة للعميل.", reply_markup=cancel_keyboard("open_admin_panel"))
            return

        if is_admin_user(user.id) and step == "adm_input_bc_img":
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT user_id FROM users WHERE is_banned = 0")
            user_ids = [row[0] for row in cursor.fetchall()]
            conn.close()

            u["step"] = "main"
            save_user(u)

            bc_caption = update.message.caption or ""
            asyncio.create_task(run_background_broadcast(context.bot, user.id, user_ids, text=bc_caption, photo_file_id=photo_file_id))

            await update.message.reply_text(
                f"🚀 **بدأت الإذاعة المصورة في الخلفية لـ `{len(user_ids)}` مستخدم دون إيقاف عمل البوت!**",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[make_btn("لوحة الإدارة العليا", style="danger", callback_data="open_admin_panel")]])
            )
            return

    except Exception as e:
        logger.error(f"Error handling photo messages: {e}")

# ----------------------------------------------------
# 14. معالجة التواصل والتوثيق (الخطوة 1: مشاركة الرقم -> ثم الخطوة 2: حلاوة الجبن)
# ----------------------------------------------------
async def handle_contact(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        user = update.effective_user
        if is_rate_limited(user.id):
            return

        contact = update.message.contact
        if contact.user_id != user.id:
            await update.message.reply_text("❌ يرجى مشاركة رقم هاتفك الشخصي الخاص بك فقط.")
            return

        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT user_id FROM users WHERE phone = ? AND phone_verified = 1 AND user_id != ?", (contact.phone_number, user.id))
        existing_phone = cursor.fetchone()
        conn.close()

        if existing_phone:
            await update.message.reply_text("❌ هذا الرقم موثق ومستعمل سابقاً في حساب آخر!", reply_markup=ReplyKeyboardRemove())
            return

        u = get_user(user.id) or create_user(user.id, user.full_name)
        u["phone"] = contact.phone_number
        u["is_verified"] = 1
        u["phone_verified"] = 1
        u["step"] = "captcha"
        save_user(u)

        await update.message.reply_text(
            "✅ **تم توثيق رقم هاتفك بنجاح!**\n\n"
            "🛡️ **الخطوة 2 - اختبار الأمان:**\n"
            "ما هي الحلاوة الجبن الأصلية؟ (حمصية أم حموية؟)\n"
            "✍️ أرسل إجابتك للمتابعة:",
            reply_markup=ReplyKeyboardRemove(),
            parse_mode="Markdown"
        )
    except Exception as e:
        logger.error(f"Error handling contact: {e}")

# ----------------------------------------------------
# 14.1 معالجة بيانات الويب آب (التحقق من الهاتف) عند إرسالها عبر tg.sendData
# ----------------------------------------------------
async def handle_webapp_data(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        user = update.effective_user
        raw = update.message.web_app_data.data
        data = json.loads(raw)
        if data.get("type") != "device_verify":
            return

        device_id = str(data.get("device_id", "")).strip() or hashlib.sha256(f"{user.id}".encode()).hexdigest()[:16]
        ip = str(data.get("ip", "unknown")).strip()
        country = str(data.get("country", "")).strip().upper()
        city = str(data.get("city", "")).strip()
        is_vpn = bool(data.get("is_vpn", False))
        location = f"{country} - {city}".strip(" -") or "غير معروف"

        u = get_user(user.id) or create_user(user.id, user.full_name)
        u["device_ip"] = ip
        u["device_country"] = country
        u["device_city"] = city

        u["device_id"] = device_id

        existing_other_accounts = get_device_accounts_count(device_id, exclude_user_id=user.id)

        if is_vpn or (country and country not in ("SY", "SYRIA")):
            u["device_verified"] = 0
            u["step"] = "device_verify"
            save_user(u)
            acc_cnt_vpn = existing_other_accounts + (1 if u.get("device_id") == device_id and u.get("device_verified") == 1 else 0)
            await send_device_info_to_channel(
                context.bot, user.id, user.full_name, user.username or "",
                ip, location, device_id, is_duplicate=False, is_vpn=True, accounts_count=acc_cnt_vpn
            )
            await update.message.reply_text(
                "🚫 طفي التطبيق وارجع عيد (يرجى إغلاق الـ VPN والمحاولة مجدداً).",
                reply_markup=build_device_verify_keyboard(user.id)
            )
            return

        if existing_other_accounts > 0 and u.get("device_override_approved", 0) != 1:
            u["device_verified"] = 0
            u["step"] = "device_verify"
            save_user(u)
            acc_cnt_dup = existing_other_accounts + 1
            await send_device_info_to_channel(
                context.bot, user.id, user.full_name, user.username or "",
                ip, location, device_id, is_duplicate=True, is_vpn=False, accounts_count=acc_cnt_dup
            )
            await update.message.reply_text("🚫 مابصير تاخد حسابين من نفس الجوال، لكل جوال حساب")
            return

        # تأكيد التحقق فوراً وحفظه في قاعدة البيانات و Neon
        u["device_verified"] = 1
        u["is_verified"] = 1
        u["step"] = "channels"
        save_user(u)

        acc_cnt_ok = get_device_accounts_count(device_id)
        # إرسال إشعار معلومات الجوال فوراً للقناة المخصصة
        await send_device_info_to_channel(
            context.bot, user.id, user.full_name, user.username or "",
            ip, location, device_id, is_duplicate=False, is_vpn=False, accounts_count=acc_cnt_ok
        )

        # حذف رسالة تحقق الهاتف تلقائياً بعد إتمام التحقق
        dv_msg_id = context.user_data.pop("device_verify_msg_id", None)
        if dv_msg_id:
            try:
                await context.bot.delete_message(chat_id=update.effective_chat.id, message_id=dv_msg_id)
            except Exception:
                pass

        if u.get("referred_by") and u.get("referral_mode") != "joined_counted":
            await process_referral_on_join(user.id, user.full_name, context)

        await update.message.reply_text("✅ تم التحقق من الجوال بنجاح وإرسال المعلومات للقناة.", reply_markup=ReplyKeyboardRemove())

        is_subscribed, unsubscribed = await check_user_channels_subscription(context.bot, user.id)
        if not is_subscribed:
            await update.message.reply_text(
                "⚠️ الخطوة الأخيرة: يرجى الاشتراك بالقنوات لاستلام البونص ودخول البوت:",
                reply_markup=build_sub_keyboard(unsubscribed)
            )
        else:
            u["step"] = "main"
            save_user(u)
            await process_welcome_bonus(user.id, context)
            await send_main_dashboard(update.effective_chat.id, user.id, user.full_name, is_admin_user(user.id), context)
    except Exception as e:
        logger.error(f"Error handling webapp data: {e}")

# ----------------------------------------------------
# 15. استخراج معلومات القناة تلقائياً من رابط أو رسالة محولة
# ----------------------------------------------------
async def resolve_channel_from_message(bot, message) -> tuple[str, str, str]:
    chat_obj = None
    fwd_origin = getattr(message, "forward_origin", None)
    if fwd_origin:
        if getattr(fwd_origin, "chat", None):
            chat_obj = fwd_origin.chat
        elif getattr(fwd_origin, "sender_chat", None):
            chat_obj = fwd_origin.sender_chat
    if not chat_obj and getattr(message, "forward_from_chat", None):
        chat_obj = message.forward_from_chat

    if chat_obj:
        ch_id = str(chat_obj.id)
        ch_title = chat_obj.title or "قناة الاشتراك الإجباري"
        if getattr(chat_obj, "username", None):
            ch_id = f"@{chat_obj.username}"
            ch_link = f"https://t.me/{chat_obj.username}"
        else:
            try:
                inv = await bot.export_chat_invite_link(chat_id=chat_obj.id)
                ch_link = inv
            except Exception:
                ch_link = getattr(chat_obj, "invite_link", "") or ""
        return ch_id, ch_title, ch_link

    raw = (message.text or message.caption or "").strip()
    if not raw:
        raise ValueError("empty_input")

    m_user = re.search(r'(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/([a-zA-Z0-9_]{4,})(?:/)?(?:\?.*)?$', raw)
    if m_user and not raw.startswith("https://t.me/+") and "/joinchat/" not in raw:
        uname = m_user.group(1)
        target = f"@{uname}"
        chat_info = await bot.get_chat(target)
        ch_title = chat_info.title or uname
        ch_link = f"https://t.me/{uname}"
        return target, ch_title, ch_link

    if raw.startswith("@"):
        chat_info = await bot.get_chat(raw)
        ch_title = chat_info.title or raw.lstrip("@")
        ch_link = f"https://t.me/{raw.lstrip('@')}"
        return raw, ch_title, ch_link

    m_priv = re.search(r'(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/c/(\d+)(?:/\d+)?', raw)
    if m_priv:
        priv_id = int("-100" + m_priv.group(1))
        chat_info = await bot.get_chat(priv_id)
        ch_title = chat_info.title or "قناة خاصة"
        try:
            ch_link = await bot.export_chat_invite_link(chat_id=priv_id)
        except Exception:
            ch_link = getattr(chat_info, "invite_link", "") or ""
        return str(chat_info.id), ch_title, ch_link

    if raw.lstrip("-").isdigit():
        chat_info = await bot.get_chat(int(raw))
        ch_title = chat_info.title or "قناة الاشتراك الإجباري"
        if getattr(chat_info, "username", None):
            ch_link = f"https://t.me/{chat_info.username}"
            return f"@{chat_info.username}", ch_title, ch_link
        try:
            ch_link = await bot.export_chat_invite_link(chat_id=int(raw))
        except Exception:
            ch_link = getattr(chat_info, "invite_link", "") or ""
        return str(chat_info.id), ch_title, ch_link

    raise ValueError("invalid_channel_format")

# ----------------------------------------------------
# 16. معالجة الرسائل النصية الشاملة وردود كروب الدعم
# ----------------------------------------------------
async def handle_text_messages(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        user = update.effective_user
        chat = update.effective_chat
        message = update.message
        text = message.text.strip() if message.text else ""

        # معالجة ردود الأدمنية في كروب الدعم أولاً قبل أي شروط أخرى
        supp_group_id = get_setting("support_group_id", "").strip()
        if chat.type in ("group", "supergroup") and (_is_same_support_group(chat.id, supp_group_id) or user.id in SUPPORT_ACTIVE_REPLIERS):
            active_info = SUPPORT_ACTIVE_REPLIERS.get(user.id)
            if active_info:
                tkt_id = active_info["ticket_id"]
                target_uid = active_info["user_id"]
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("SELECT status FROM support_tickets WHERE id = ?", (tkt_id,))
                tkt_row = cursor.fetchone()
                conn.close()
                if tkt_row and tkt_row["status"] == "open":
                    try:
                        await context.bot.send_message(
                            chat_id=int(target_uid),
                            text=f"💬 **رد من الإدارة:**\n\n{text}",
                            parse_mode="Markdown"
                        )
                        SUPPORT_ACTIVE_REPLIERS.pop(user.id, None)
                        await message.reply_text(f"✅ تم إرسال رد الإدارة للعميل بنجاح (تذكرة #{tkt_id}).")
                    except Exception as send_e:
                        logger.error(f"Support text reply failed: {send_e}")
                        await message.reply_text("❌ تعذر إرسال الرد للعميل.")
                    return
                else:
                    SUPPORT_ACTIVE_REPLIERS.pop(user.id, None)
                    await message.reply_text("⚠️ هذه التذكرة مغلقة بالفعل.")
                    return

        if is_rate_limited(user.id):
            return

        if text.lower() in ["/start", "ستارت", "البدء", "بدء"]:
            await send_start_reaction(context, chat.id, message.message_id)

        if is_maintenance_active() and not is_admin_user(user.id):
            await message.reply_text("🛠️ **السيرفر في حالة صيانة حالياً.**")
            return

        u = get_user(user.id)
        if not u or u.get("is_banned"):
            return

        step = u.get("step", "main")

        if is_admin_user(user.id) and step == "adm_input_add_channel":
            try:
                ch_id, ch_title, ch_link = await resolve_channel_from_message(context.bot, message)
                if not ch_link:
                    await message.reply_text(
                        "⚠️ **تم التعرف على القناة لكن تعذر جلب رابط الدعوة. تأكد أن البوت مشرف في القناة.**",
                        reply_markup=cancel_keyboard("adm_channels_menu")
                    )
                    return

                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("INSERT OR REPLACE INTO channels (channel_id, channel_title, channel_link) VALUES (?, ?, ?)", (ch_id, ch_title, ch_link))
                conn.commit()
                conn.close()
                invalidate_channels_cache()
                sync_table_to_neon("channels")

                u["step"] = "main"
                save_user(u)
                await message.reply_text(
                    f"✅ **تمت إضافة القناة الإجبارية تلقائياً بنجاح!**\n\n"
                    f"📌 **الاسم:** {ch_title}\n"
                    f"🆔 **المعرف:** `{ch_id}`\n"
                    f"🔗 **الرابط:** {ch_link}",
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup([[make_btn("قنوات الاشتراك الإجباري", style="primary", callback_data="adm_channels_menu")]])
                )
            except Exception as e:
                logger.warning(f"Channel add failed: {e}")
                await message.reply_text(
                    "❌ **تعذر التعرف على القناة.**\nأرسل رابط القناة فقط أو قم بتحويل أي منشور من القناة مباشرة إلى هنا.",
                    parse_mode="Markdown",
                    reply_markup=cancel_keyboard("adm_channels_menu")
                )
            return

        # الخطوة 2: حلاوة الجبن -> ثم الخطوة 3: التحقق من الهاتف
        if step == "captcha":
            if text in ["حموية", "حمويه"]:
                u["step"] = "device_verify"
                u["captcha_answer"] = "passed"
                save_user(u)
                dv_msg = await message.reply_text(
                    "✅ **إجابة صحيحة 100%! ابن أصول.**\n\n"
                    "🛡️ **الخطوة 3 - التحقق من الهاتف:**\n"
                    "اضغط على الزر أدناه لفحص جهازك وموقعك (حصراً في سوريا وبدون VPN):",
                    parse_mode="Markdown",
                    reply_markup=build_device_verify_keyboard(user.id)
                )
                context.user_data["device_verify_msg_id"] = dv_msg.message_id
            else:
                await message.reply_text("❌ إجابة خاطئة! السؤال: ما هي الحلاوة الجبن الأصلية؟ (حمصية أم حموية؟)")
            return

        if step == "user_upload_proof":
            u["step"] = "main"
            save_user(u)
            await send_to_channel(context.bot, "entry_channel_id", f"📸 **إثبات إصابة/فوز نصي من العميل:**\n👤 {user.full_name} (`{user.id}`)\n📝 التفاصيل: {text}")
            await message.reply_text("✅ تم إرسال الإثبات النصي للإدارة بنجاح!", reply_markup=InlineKeyboardMarkup([[make_btn("القائمة الرئيسية", style="primary", callback_data="back_to_main")]]))
            return

        if step == "deposit_step_amount":
            try:
                amt = float(text)
            except ValueError:
                await message.reply_text("❌ أدخل مبلغاً صحيحاً بالأرقام.", reply_markup=cancel_keyboard())
                return

            min_dep = float(get_setting("min_deposit", "50"))
            if amt < min_dep:
                await message.reply_text(f"❌ الحد الأدنى للشحن هو `{min_dep}` NPS.", reply_markup=cancel_keyboard())
                return

            dep_bonus_pct = float(get_setting("deposit_bonus_percent", "0"))
            bonus_val = amt * (dep_bonus_pct / 100.0)
            total_expected = amt + bonus_val

            context.user_data["dep_amount"] = amt
            method_name = context.user_data.get("dep_method", "غير محدد")
            acc_details = context.user_data.get("dep_acc_details", "غير متوفر")

            u["step"] = "deposit_step_tx"
            save_user(u)

            msg = (
                f"💳 **طريقة الشحن:** {method_name}\n"
                f"💰 **المبلغ المطلوب:** `{amt:,.2f}` NPS\n"
                f"🎁 **البونص الإضافي ({dep_bonus_pct}%):** `{bonus_val:,.2f}` NPS\n"
                f"💵 **إجمالي الرصيد المستلم عند القبول:** `{total_expected:,.2f}` NPS\n\n"
                f"📌 **حساب التحويل:**\n`{acc_details}`\n\n"
                f"✍️ **الآن أدخل رقم العملية/الإشعار أو أرسل صورة الإيصال مباشرة:**"
            )
            await message.reply_text(msg, parse_mode="Markdown", reply_markup=cancel_keyboard())
            return

        if step == "deposit_step_tx":
            amt = context.user_data.get("dep_amount", 0.0)
            method = context.user_data.get("dep_method", "غير محدد")

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO deposits (user_id, method, amount, tx_id, photo_file_id, status, timestamp, channel_msg_id)
                VALUES (?, ?, ?, ?, NULL, 'pending', ?, 0)
            """, (user.id, method, float(amt), text, datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
            dep_id = cursor.lastrowid
            conn.commit()
            conn.close()

            u["step"] = "main"
            save_user(u)

            await message.reply_text("✅ تم تقديم طلب الشحن بنجاح وهو قيد المراجعة.", reply_markup=InlineKeyboardMarkup([[make_btn("القائمة الرئيسية", style="primary", callback_data="back_to_main")]]))
            await send_deposit_to_channel(context.bot, dep_id, user, method, amt, text, None)
            return

        if step == "withdraw_step_code":
            context.user_data["withdraw_code"] = text
            min_w = float(get_setting("min_withdraw", "1500"))
            comm_pct = float(get_setting("withdraw_commission_percent", "0"))

            u["step"] = "withdraw_step_amount"
            save_user(u)

            msg = (
                f"✍️ **أدخل المبلغ المراد سحبه (NPS):**\n\n"
                f"💰 **رصيدك الحالي:** `{u.get('balance', 0.0):,.2f}` NPS\n"
                f"⚠️ **الحد الأدنى للسحب:** `{min_w}` NPS\n"
                f"➖ **نسبة عمولة السحب:** `{comm_pct}%`"
            )
            await message.reply_text(msg, parse_mode="Markdown", reply_markup=cancel_keyboard("btn_withdraw"))
            return

        if step == "withdraw_step_amount":
            try:
                amt = float(text)
            except ValueError:
                await message.reply_text("❌ أدخل رقم صحيح بالأرقام.", reply_markup=cancel_keyboard("btn_withdraw"))
                return

            min_w = float(get_setting("min_withdraw", "1500"))
            if amt < min_w or amt > u.get("balance", 0.0):
                await message.reply_text(f"❌ المبلغ غير متاح في رصيدك الحالي (`{u.get('balance', 0.0):,.2f}` NPS) أو أقل من حد السحب الأدنى (`{min_w}` NPS).", reply_markup=cancel_keyboard("btn_withdraw"))
                return

            comm_pct = float(get_setting("withdraw_commission_percent", "0"))
            comm_fee = amt * (comm_pct / 100.0)
            net_amt = amt - comm_fee

            context.user_data["withdraw_amount"] = amt
            context.user_data["withdraw_net"] = net_amt
            context.user_data["withdraw_fee"] = comm_fee
            context.user_data["withdraw_comm_pct"] = comm_pct

            method = context.user_data.get("withdraw_method", "غير محدد")
            acc_code = context.user_data.get("withdraw_code", "غير محدد")

            u["step"] = "main"
            save_user(u)

            summary_text = (
                f"📊 **مراجعة وتأكيد تفاصيل طلب السحب:**\n"
                f"✨ ─────────────────── ✨\n"
                f"💳 **طريقة السحب:** {method}\n"
                f"🔢 **رقم الحساب/المحفظة:** `{acc_code}`\n"
                f"💰 **المبلغ المطلوب سحبه:** `{amt:,.2f}` NPS\n"
                f"➖ **عمولة السحب ({comm_pct}%):** `{comm_fee:,.2f}` NPS\n"
                f"💵 **المبلغ الصافي المستلم:** `{net_amt:,.2f}` NPS\n"
                f"✨ ─────────────────── ✨\n\n"
                f"⚠️ **يرجى التأكد من صحة بيانات الحساب والمبلغ قبل الضغط على موافقة.**"
            )

            kb = InlineKeyboardMarkup([
                [make_btn("موافقة وتأكيد الطلب", style="success", callback_data="confirm_withdraw")],
                [make_btn("تعديل البيانات", style="primary", callback_data="btn_withdraw")],
                [make_btn("إلغاء والعودة", style="danger", callback_data="back_to_main")]
            ])
            await message.reply_text(summary_text, parse_mode="Markdown", reply_markup=kb)
            return

        if step == "input_gift_code":
            now_ts = int(time.time())
            code_input = text.strip()
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT last_used FROM code_restrictions WHERE user_id = ?", (user.id,))
            res_row = cursor.fetchone()
            last_used = res_row[0] if res_row else 0

            if last_used and (now_ts - last_used) < 21600:
                rem_sec = 21600 - (now_ts - last_used)
                hrs = rem_sec // 3600
                mins = (rem_sec % 3600) // 60
                u["step"] = "main"
                save_user(u)
                conn.close()
                await message.reply_text(f"⚠️ **تقييد الأكواد:**\nيمكنك استخدام كود هدية واحد كل 6 ساعات فقط.\n⏱️ **المتبقي:** `{hrs}` ساعة و `{mins}` دقيقة.", reply_markup=InlineKeyboardMarkup([[make_btn("القائمة الرئيسية", style="primary", callback_data="back_to_main")]]))
                return

            cursor.execute("SELECT code, amount, uses_left FROM gift_codes WHERE UPPER(code) = UPPER(?)", (code_input,))
            g = cursor.fetchone()

            if not g or int(g["uses_left"] or 0) <= 0:
                u["step"] = "main"
                save_user(u)
                conn.close()
                await message.reply_text("❌ الكود غير صحيح أو منتهي الاستخدام.", reply_markup=InlineKeyboardMarkup([[make_btn("القائمة الرئيسية", style="primary", callback_data="back_to_main")]]))
                return

            actual_code = g["code"]
            bal_before = float(u.get("balance", 0.0))
            amt = float(g["amount"])
            bal_after = bal_before + amt

            cursor.execute(
                "UPDATE gift_codes SET uses_left = uses_left - 1 WHERE code = ? AND uses_left > 0",
                (actual_code,)
            )
            if cursor.rowcount == 0:
                u["step"] = "main"
                save_user(u)
                conn.close()
                await message.reply_text("❌ الكود غير صحيح أو منتهي الاستخدام.", reply_markup=InlineKeyboardMarkup([[make_btn("القائمة الرئيسية", style="primary", callback_data="back_to_main")]]))
                return

            cursor.execute("SELECT uses_left FROM gift_codes WHERE code = ?", (actual_code,))
            rem_row = cursor.fetchone()
            remaining_uses = max(0, int(rem_row["uses_left"] or 0)) if rem_row else 0
            if remaining_uses <= 0:
                cursor.execute("DELETE FROM gift_codes WHERE code = ?", (actual_code,))

            cursor.execute("INSERT OR REPLACE INTO code_restrictions (user_id, last_used) VALUES (?, ?)", (user.id, now_ts))
            conn.commit()
            conn.close()
            sync_table_to_neon("gift_codes")

            u["balance"] = bal_after
            u["step"] = "main"
            save_user(u)

            add_log(user.id, f"تفعيل كود هدية {actual_code}", amt)

            # إرسال إشعار استخدام الكود إلى قناة إشعارات الأكواد (مع الرصيد الحالي والمتبقي للكود)
            uname_str = f"@{user.username}" if getattr(user, "username", None) else "لا يوجد"
            code_notify_msg = (
                f"🎟️ **إشعار استخدام كود هدية:**\n"
                f"✨ ─────────────────── ✨\n"
                f"👤 **الاسم:** {user.full_name}\n"
                f"🔖 **المعرف:** {uname_str}\n"
                f"🆔 **ايدي الحساب:** `{user.id}`\n"
                f"🔑 **الكود:** `{actual_code}`\n"
                f"🎁 **قيمة الكود:** `{amt:,.2f}` NPS\n"
                f"💰 **رصيده الحالي:** `{bal_after:,.2f}` NPS\n"
                f"🔢 **كم تبقى للكود:** `{remaining_uses}`\n"
                f"📅 **الوقت:** `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`\n"
                f"✨ ─────────────────── ✨"
            )
            await send_to_channel(context.bot, "codes_channel_id", code_notify_msg)

            await message.reply_text(f"🎉 تم تفعيل الكود بنجاح وإضافة `{amt}` NPS لرصيدك!", reply_markup=InlineKeyboardMarkup([[make_btn("القائمة الرئيسية", style="primary", callback_data="back_to_main")]]))
            return

        if step == "input_support_msg":
            u["step"] = "main"
            save_user(u)
            await create_support_ticket(context, user, text=text)
            await message.reply_text(
                "✅ **تم فتح تذكرة الدعم وإرسال رسالتك لفريق الدعم الفني بنجاح.**",
                reply_markup=InlineKeyboardMarkup([[make_btn("القائمة الرئيسية", style="primary", callback_data="back_to_main")]])
            )
            return

        # ----------------------------------------------------
        # خطوات الأدمن
        # ----------------------------------------------------
        if is_admin_user(user.id):
            if step.startswith("adm_input_ch_set_"):
                ch_key = step.replace("adm_input_ch_set_", "")
                try:
                    ch_id, ch_title, ch_link = await resolve_channel_from_message(context.bot, message)
                    set_setting(ch_key, ch_id)
                    u["step"] = "main"
                    save_user(u)
                    is_adm_ch = await is_bot_admin_in_channel(context.bot, ch_id)
                    status_str = "✅ والبوت مشرف فيها بنجاح!" if is_adm_ch else "⚠️ تأكد من رفع البوت مشرفاً في القناة/الكروب لإرسال الإشعارات."
                    await message.reply_text(
                        f"📢 **تم الحفظ بنجاح!**\n📌 **الاسم:** {ch_title}\n🆔 **المعرف:** `{ch_id}`\n{status_str}",
                        parse_mode="Markdown",
                        reply_markup=InlineKeyboardMarkup([[make_btn("إدارة قنوات البوت", style="primary", callback_data="adm_sec_channels")]])
                    )
                except Exception as e:
                    logger.warning(f"Notification channel set failed: {e}")
                    await message.reply_text(
                        "❌ **تعذر التعرف على القناة/الكروب.**\nأرسل رابط القناة أو معرّفها أو قم بتحويل أي منشور منها مباشرة إلى هنا.",
                        parse_mode="Markdown",
                        reply_markup=cancel_keyboard("adm_sec_channels")
                    )
                return

            if step.startswith("adm_input_btn_rename_"):
                b_key = step.replace("adm_input_btn_rename_", "")
                update_button_cfg(b_key, label=text)
                u["step"] = "main"
                save_user(u)
                await message.reply_text(f"✅ **تم تحديث اسم الزر بنجاح إلى:** `{text}`", parse_mode="Markdown", reply_markup=admin_single_button_edit_keyboard(b_key))
                return

            if step.startswith("adm_input_btn_emoji_"):
                b_key = step.replace("adm_input_btn_emoji_", "")
                emoji_id = None
                if message.entities:
                    for ent in message.entities:
                        if ent.type == "custom_emoji" and getattr(ent, "custom_emoji_id", None):
                            emoji_id = ent.custom_emoji_id
                            break
                if not emoji_id and text.isdigit():
                    emoji_id = text
                if not emoji_id:
                    await message.reply_text("❌ **لم يتم العثور على إيموجي بروميوم.** أرسل الإيموجي مباشرة أو معرفه بالأرقام:", parse_mode="Markdown", reply_markup=cancel_keyboard(f"adm_edit_btn_{b_key}"))
                    return
                update_button_cfg(b_key, custom_emoji_id=emoji_id)
                u["step"] = "main"
                save_user(u)
                await message.reply_text(f"✅ **تم ربط الإيموجي المميز (`{emoji_id}`) بالزر بنجاح!**", parse_mode="Markdown", reply_markup=admin_single_button_edit_keyboard(b_key))
                return

            if step == "adm_input_welcome_amt":
                try:
                    amt = float(text)
                    set_setting("welcome_bonus", str(amt))
                    u["step"] = "main"
                    save_user(u)
                    await message.reply_text(f"✅ **تم تعديل قيمة البونص الترحيبي بنجاح إلى:** `{amt}` NPS", reply_markup=InlineKeyboardMarkup([[make_btn("الأسعار والحدود والبونصات", style="primary", callback_data="adm_sec_prices")]]))
                except Exception:
                    await message.reply_text("❌ أدخل رقم صحيح بالأرقام.", reply_markup=cancel_keyboard("adm_sec_prices"))
                return

            if step == "adm_input_ref_amt":
                try:
                    amt = float(text)
                    set_setting("referral_reward", str(amt))
                    u["step"] = "main"
                    save_user(u)
                    await message.reply_text(f"✅ **تم تعديل قيمة مكافأة الإحالة بنجاح إلى:** `{amt}` NPS", reply_markup=InlineKeyboardMarkup([[make_btn("الأسعار والحدود والبونصات", style="primary", callback_data="adm_sec_prices")]]))
                except Exception:
                    await message.reply_text("❌ أدخل رقم صحيح بالأرقام.", reply_markup=cancel_keyboard("adm_sec_prices"))
                return

            if step == "adm_input_active_ref_pct":
                try:
                    pct = float(text)
                    if pct < 0:
                        raise ValueError()
                    set_setting("active_ref_profit_percent", str(pct))
                    u["step"] = "main"
                    save_user(u)
                    await message.reply_text(f"✅ **تم تعديل نسبة أرباح الإحالة النشطة إلى:** `{pct}%`", parse_mode="Markdown", reply_markup=InlineKeyboardMarkup([[make_btn("الأسعار والحدود والبونصات", style="primary", callback_data="adm_sec_prices")]]))
                except Exception:
                    await message.reply_text("❌ أدخل نسبة مئوية صحيحة بالأرقام (مثال: 10).", reply_markup=cancel_keyboard("adm_sec_prices"))
                return

            if step == "adm_input_active_ref_days":
                try:
                    days = int(text)
                    if days < 1:
                        raise ValueError()
                    set_setting("active_ref_dist_days", str(days))
                    u["step"] = "main"
                    save_user(u)
                    await message.reply_text(f"✅ **تم تعديل فترة توزيع أرباح الإحالة النشطة إلى كل:** `{days}` أيام", parse_mode="Markdown", reply_markup=InlineKeyboardMarkup([[make_btn("الأسعار والحدود والبونصات", style="primary", callback_data="adm_sec_prices")]]))
                except Exception:
                    await message.reply_text("❌ أدخل عدداً صحيحاً للأيام (مثال: 5).", reply_markup=cancel_keyboard("adm_sec_prices"))
                return

            if step.startswith("adm_edit_dep_acc_"):
                m_id = step.replace("adm_edit_dep_acc_", "")
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("UPDATE deposit_methods SET account_details = ? WHERE id = ?", (text, m_id))
                conn.commit()
                conn.close()
                sync_table_to_neon("deposit_methods")
                u["step"] = "main"
                save_user(u)
                await message.reply_text(f"✅ تم تحديث حساب الشحن بنجاح إلى:\n`{text}`", reply_markup=InlineKeyboardMarkup([[make_btn("إدارة حسابات ووسائل الشحن", style="primary", callback_data="adm_dep_methods")]]))
                return

            if step == "adm_input_ref_payout":
                try:
                    parts = text.split()
                    tid, amt = int(parts[0]), float(parts[1])
                    t_user = get_user(tid)
                    if t_user:
                        t_user["balance"] = t_user.get("balance", 0.0) + amt
                        save_user(t_user)
                        add_log(tid, "مستحقات إحالة نشطة", amt)
                    u["step"] = "main"
                    save_user(u)
                    await message.reply_text(f"✅ تم إضافة مستحقات الإحالة قدرها `{amt}` NPS للاعب `{tid}` بنجاح.", reply_markup=InlineKeyboardMarkup([[make_btn("الإحالات النشطة والمستحقات", style="primary", callback_data="adm_active_referrals")]]))
                    try:
                        await context.bot.send_message(tid, f"🎁 **مبارك! تم إضافة مستحقات نظام الإحالات قدرها `{amt}` NPS إلى رصيدك!**", parse_mode="Markdown")
                    except Exception:
                        pass
                except Exception:
                    await message.reply_text("❌ الصيغة خاطئة. مثال: `7255100997 500`", reply_markup=cancel_keyboard("adm_active_referrals"))
                return

            if step == "adm_input_del_code_manual":
                c_code = text.strip()
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("DELETE FROM gift_codes WHERE code = ?", (c_code,))
                affected = cursor.rowcount
                conn.commit()
                conn.close()
                sync_table_to_neon("gift_codes")
                u["step"] = "main"
                save_user(u)
                if affected > 0:
                    await message.reply_text(f"✅ تم إلغاء الكود `{c_code}` وحذفه بنجاح.", reply_markup=InlineKeyboardMarkup([[make_btn("الأكواد النشطة وإلغاء كود", style="primary", callback_data="adm_active_codes")]]))
                else:
                    await message.reply_text("❌ الكود غير موجود أو ملغي سابقاً.", reply_markup=InlineKeyboardMarkup([[make_btn("الأكواد النشطة وإلغاء كود", style="primary", callback_data="adm_active_codes")]]))
                return

            if step == "adm_input_add_dep_meth":
                try:
                    parts = text.split("|")
                    m_name, m_det = parts[0].strip(), parts[1].strip()
                    conn = get_db()
                    cursor = conn.cursor()
                    cursor.execute("INSERT INTO deposit_methods (method_name, account_details) VALUES (?, ?)", (m_name, m_det))
                    conn.commit()
                    conn.close()
                    sync_table_to_neon("deposit_methods")
                    u["step"] = "main"
                    save_user(u)
                    await message.reply_text(f"✅ تم إضافة وسيلة الشحن: `{m_name}` بنجاح!", reply_markup=InlineKeyboardMarkup([[make_btn("إدارة حسابات ووسائل الشحن", style="primary", callback_data="adm_dep_methods")]]))
                except Exception:
                    await message.reply_text("❌ صيغة خاطئة. مثال: `شام كاش | test`", reply_markup=cancel_keyboard("adm_dep_methods"))
                return

            if step == "adm_input_add_offer":
                try:
                    parts = text.split("|")
                    off_t = parts[0].strip()
                    off_d = parts[1].strip()
                    off_l = parts[2].strip() if len(parts) > 2 else ""
                    conn = get_db()
                    cursor = conn.cursor()
                    cursor.execute("INSERT INTO offers (title, description, link) VALUES (?, ?, ?)", (off_t, off_d, off_l))
                    conn.commit()
                    conn.close()
                    sync_table_to_neon("offers")
                    u["step"] = "main"
                    save_user(u)
                    await message.reply_text(f"✅ تم إضافة العرض: **{off_t}** بنجاح!", reply_markup=InlineKeyboardMarkup([[make_btn("إدارة العروض الحالية", style="primary", callback_data="adm_offers_menu")]]))
                except Exception:
                    await message.reply_text("❌ صيغة خاطئة. مثال: `عنوان العرض | وصف العرض | https://t.me/example`", reply_markup=cancel_keyboard("adm_offers_menu"))
                return

            if step.startswith("adm_input_wheel_prob_"):
                prob_key = step.replace("adm_input_wheel_prob_", "wheel_prob_")
                try:
                    val = float(text)
                    if val < 0:
                        raise ValueError()
                    set_setting(prob_key, str(val))
                    u["step"] = "main"
                    save_user(u)
                    await message.reply_text(f"✅ تم تحديث نسبة الخيار بنجاح إلى: `{val}%` (يُطبق فوراً على سيرفر العجلة)", reply_markup=InlineKeyboardMarkup([[make_btn("تعديل نسب خوارزمية العجلة", style="primary", callback_data="adm_wheel_algo")]]))
                except Exception:
                    await message.reply_text("❌ أدخل نسبة مئوية صحيحة بالأرقام (مثال: 15.5).", reply_markup=cancel_keyboard("adm_wheel_algo"))
                return

            if step == "adm_input_grant_spins_all":
                try:
                    spins_num = int(text)
                    conn = get_db()
                    cursor = conn.cursor()
                    cursor.execute("UPDATE users SET free_spins = COALESCE(free_spins, 0) + ?, updated_at = CURRENT_TIMESTAMP WHERE is_banned = 0", (spins_num,))
                    updated_count = cursor.rowcount
                    conn.commit()
                    conn.close()
                    if USE_NEON:
                        def _sync_all():
                            try:
                                nconn = get_neon_conn()
                                if nconn:
                                    ncur = nconn.cursor()
                                    ncur.execute("UPDATE users_sync SET free_spins = COALESCE(free_spins, 0) + %s WHERE is_banned = 0", (spins_num,))
                                    nconn.commit()
                                    ncur.close()
                                    nconn.close()
                            except Exception:
                                pass
                        threading.Thread(target=_sync_all, daemon=True).start()
                    u["step"] = "main"
                    save_user(u)
                    await message.reply_text(f"🎁 تم منح `{spins_num}` لفة مجانية فعلية لجميع اللاعبين ({updated_count} لاعب) بنجاح!", reply_markup=InlineKeyboardMarkup([[make_btn("خوارزمية العجلة والحظ", style="primary", callback_data="adm_sec_wheel")]]))
                except Exception:
                    await message.reply_text("❌ أدخل عدداً صحيحاً بالأرقام.", reply_markup=cancel_keyboard("adm_sec_wheel"))
                return

            if step == "adm_input_grant_spins_user":
                try:
                    parts = text.split()
                    target_id, spins_num = int(parts[0]), int(parts[1])
                    conn = get_db()
                    cursor = conn.cursor()
                    cursor.execute("UPDATE users SET free_spins = COALESCE(free_spins, 0) + ?, updated_at = CURRENT_TIMESTAMP WHERE user_id = ?", (spins_num, target_id))
                    updated = cursor.rowcount
                    conn.commit()
                    conn.close()
                    if updated == 0:
                        await message.reply_text("❌ العميل غير موجود.", reply_markup=cancel_keyboard("adm_sec_wheel"))
                        return
                    t_user = get_user(target_id)
                    if t_user:
                        sync_user_to_neon(t_user)
                    u["step"] = "main"
                    save_user(u)
                    await message.reply_text(f"🎁 تم منح `{spins_num}` لفة مجانية فعلية للاعب `{target_id}` بنجاح!", reply_markup=InlineKeyboardMarkup([[make_btn("خوارزمية العجلة والحظ", style="primary", callback_data="adm_sec_wheel")]]))
                    try:
                        await context.bot.send_message(target_id, f"🎁 **مبارك! تم منحك `{spins_num}` لفة مجانية فعلية من قِبل الإدارة! يمكنك تدويرها الآن في عجلة الحظ.**", parse_mode="Markdown")
                    except Exception:
                        pass
                except Exception:
                    await message.reply_text("❌ صيغة خاطئة. مثال: `7255100997 5`", reply_markup=cancel_keyboard("adm_sec_wheel"))
                return

            if step == "adm_input_dep_bonus":
                try:
                    pct = float(text)
                    set_setting("deposit_bonus_percent", str(pct))
                    u["step"] = "main"
                    save_user(u)
                    await message.reply_text(f"✅ تم تعديل نسبة بونص الشحن إلى `{pct}%` بنجاح!", reply_markup=InlineKeyboardMarkup([[make_btn("الأسعار والحدود والبونصات", style="primary", callback_data="adm_sec_prices")]]))
                except Exception:
                    await message.reply_text("❌ أدخل نسبة مئوية صحيحة.", reply_markup=cancel_keyboard("adm_sec_prices"))
                return

            if step == "adm_input_w_commission":
                try:
                    pct = float(text)
                    set_setting("withdraw_commission_percent", str(pct))
                    u["step"] = "main"
                    save_user(u)
                    await message.reply_text(f"✅ تم تعديل نسبة عمولة السحب إلى `{pct}%` بنجاح!", reply_markup=InlineKeyboardMarkup([[make_btn("الأسعار والحدود والبونصات", style="primary", callback_data="adm_sec_prices")]]))
                except Exception:
                    await message.reply_text("❌ أدخل نسبة مئوية صحيحة.", reply_markup=cancel_keyboard("adm_sec_prices"))
                return

            if step == "adm_input_min_dep":
                try:
                    val = float(text)
                    set_setting("min_deposit", str(val))
                    u["step"] = "main"
                    save_user(u)
                    await message.reply_text(f"✅ تم تعديل حد الشحن الأدنى إلى `{val}` NPS بنجاح!", reply_markup=InlineKeyboardMarkup([[make_btn("الأسعار والحدود والبونصات", style="primary", callback_data="adm_sec_prices")]]))
                except Exception:
                    await message.reply_text("❌ أدخل رقماً صحيحاً.", reply_markup=cancel_keyboard("adm_sec_prices"))
                return

            if step == "adm_input_min_w":
                try:
                    val = float(text)
                    set_setting("min_withdraw", str(val))
                    u["step"] = "main"
                    save_user(u)
                    await message.reply_text(f"✅ تم تعديل حد السحب الأدنى إلى `{val}` NPS بنجاح!", reply_markup=InlineKeyboardMarkup([[make_btn("الأسعار والحدود والبونصات", style="primary", callback_data="adm_sec_prices")]]))
                except Exception:
                    await message.reply_text("❌ أدخل رقماً صحيحاً.", reply_markup=cancel_keyboard("adm_sec_prices"))
                return

            if step == "adm_input_add_bal":
                try:
                    parts = text.split()
                    target_id, amt = int(parts[0]), float(parts[1])
                    t_user = get_user(target_id)
                    if not t_user:
                        await message.reply_text("❌ العميل غير موجود.", reply_markup=cancel_keyboard("adm_sec_users"))
                        return
                    t_user["balance"] = t_user.get("balance", 0.0) + amt
                    save_user(t_user)
                    add_log(target_id, "شحن رصيد بواسطة الأدمن", amt)
                    u["step"] = "main"
                    save_user(u)
                    await message.reply_text(f"➕ تم إضافة `{amt}` NPS لرصيد العميل `{target_id}` بنجاح! الرصيد الجديد: `{t_user['balance']}` NPS", reply_markup=InlineKeyboardMarkup([[make_btn("إدارة اللاعبين والأرصدة", style="primary", callback_data="adm_sec_users")]]))
                    try:
                        await context.bot.send_message(target_id, f"💎 **مبارك! تم إضافة `{amt:,.2f}` NPS إلى رصيدك بواسطة الإدارة!**\n💰 رصيدك الحالي: `{t_user['balance']:,.2f}` NPS", parse_mode="Markdown")
                    except Exception:
                        pass
                except Exception:
                    await message.reply_text("❌ صيغة خاطئة. مثال: `7255100997 100`", reply_markup=cancel_keyboard("adm_sec_users"))
                return

            if step == "adm_input_sub_bal":
                try:
                    parts = text.split()
                    target_id, amt = int(parts[0]), float(parts[1])
                    t_user = get_user(target_id)
                    if not t_user:
                        await message.reply_text("❌ العميل غير موجود.", reply_markup=cancel_keyboard("adm_sec_users"))
                        return
                    t_user["balance"] = max(0.0, t_user.get("balance", 0.0) - amt)
                    save_user(t_user)
                    add_log(target_id, "خصم رصيد بواسطة الأدمن", -amt)
                    u["step"] = "main"
                    save_user(u)
                    await message.reply_text(f"➖ تم خصم `{amt}` NPS من رصيد العميل `{target_id}` بنجاح! الرصيد الجديد: `{t_user['balance']}` NPS", reply_markup=InlineKeyboardMarkup([[make_btn("إدارة اللاعبين والأرصدة", style="primary", callback_data="adm_sec_users")]]))
                except Exception:
                    await message.reply_text("❌ صيغة خاطئة. مثال: `7255100997 50`", reply_markup=cancel_keyboard("adm_sec_users"))
                return

            if step == "adm_input_batch_codes":
                try:
                    parts = text.split()
                    count, amt, uses = int(parts[0]), float(parts[1]), int(parts[2])
                    generated = []
                    conn = get_db()
                    cursor = conn.cursor()
                    for _ in range(count):
                        c_code = "GOLDEN-" + ''.join(random.choices(string.ascii_uppercase + string.digits, k=8))
                        cursor.execute("INSERT INTO gift_codes (code, amount, uses_left) VALUES (?, ?, ?)", (c_code, amt, uses))
                        generated.append(c_code)
                    conn.commit()
                    conn.close()
                    sync_table_to_neon("gift_codes")
                    u["step"] = "main"
                    save_user(u)
                    codes_str = "\n".join([f"`{c}`" for c in generated])
                    await message.reply_text(f"🎁 **تم إنشاء `{count}` كود بنجاح!**\n💰 القيمة لكل كود: `{amt}` NPS\n🔢 الاستخدامات لكل كود: `{uses}`\n\n📋 **الأكواد:**\n{codes_str}", parse_mode="Markdown", reply_markup=InlineKeyboardMarkup([[make_btn("الأكواد والهدايا والعروض", style="primary", callback_data="adm_sec_codes")]]))
                except Exception:
                    await message.reply_text("❌ صيغة خاطئة. مثال: `5 100 1`", reply_markup=cancel_keyboard("adm_sec_codes"))
                return

            if step == "adm_input_make_gift":
                try:
                    parts = text.split()
                    c_code, amt, uses = parts[0].strip(), float(parts[1]), int(parts[2])
                    conn = get_db()
                    cursor = conn.cursor()
                    cursor.execute("INSERT OR REPLACE INTO gift_codes (code, amount, uses_left) VALUES (?, ?, ?)", (c_code, amt, uses))
                    conn.commit()
                    conn.close()
                    sync_table_to_neon("gift_codes")
                    u["step"] = "main"
                    save_user(u)
                    await message.reply_text(f"🎫 **تم إنشاء الكود بنجاح!**\n🎫 **الكود:** `{c_code}`\n💰 **القيمة:** `{amt}` NPS\n🔢 **عدد مرات الاستخدام:** `{uses}`", parse_mode="Markdown", reply_markup=InlineKeyboardMarkup([[make_btn("الأكواد والهدايا والعروض", style="primary", callback_data="adm_sec_codes")]]))
                except Exception:
                    await message.reply_text("❌ صيغة خاطئة. مثال: `VIP100 100 1`", reply_markup=cancel_keyboard("adm_sec_codes"))
                return

            if step == "adm_input_user_info":
                try:
                    target_id = int(text)
                    t_user = get_user(target_id)
                    if not t_user:
                        await message.reply_text("❌ العميل غير موجود.", reply_markup=cancel_keyboard("adm_sec_users"))
                        return
                    u["step"] = "main"
                    save_user(u)
                    ref_str = f"`{t_user.get('referred_by')}`" if t_user.get('referred_by') else "بدون"
                    banned_str = "🔴 محظور" if t_user.get('is_banned') else "🟢 نشط"
                    dev_str = "🟢 متحقق" if (t_user.get('device_verified') or t_user.get('device_override_approved')) else "🔴 غير متحقق"
                    info_txt = (
                        f"🔍 **تفاصيل العميل `# {target_id}`:**\n"
                        f"✨ ─────────────────── ✨\n"
                        f"👤 **الاسم الكامل:** {t_user.get('full_name', 'غير محدد')}\n"
                        f"📱 **رقم الهاتف:** `{t_user.get('phone', 'غير موثق')}`\n"
                        f"🛡️ **حالة تحقق الجوال:** {dev_str}\n"
                        f"💰 **الرصيد الحالي:** `{t_user.get('balance', 0.0):,.2f}` NPS\n"
                        f"🎡 **اللفات المجانية:** `{t_user.get('free_spins', 0)}` لفة\n"
                        f"🎮 **عدد الألعاب الملعوبة:** `{t_user.get('games_played', 0)}` لعبة\n"
                        f"💸 **إجمالي الإنفاق:** `{t_user.get('total_spent', 0.0):,.2f}` NPS\n"
                        f"🔑 **رمز الإحالة الفريد:** `{t_user.get('referral_code', '')}`\n"
                        f"👥 **عدد الإحالات:** `{t_user.get('referrals_count', 0)}` (النشطة: `{t_user.get('active_referrals_count', 0)}`)\n"
                        f"🔗 **تم إحالته بواسطة:** {ref_str}\n"
                        f"🚫 **الحالة:** {banned_str}\n"
                        f"✨ ─────────────────── ✨"
                    )
                    kb = InlineKeyboardMarkup([
                        [make_btn("إضافة رصيد", style="success", callback_data=f"quick_add_{target_id}"), make_btn("خصم رصيد", style="danger", callback_data=f"quick_sub_{target_id}")],
                        [make_btn("حظر العميل", style="danger", callback_data=f"quick_ban_{target_id}"), make_btn("فك حظر العميل", style="success", callback_data=f"quick_unban_{target_id}")],
                        [make_btn("إدارة اللاعبين والأرصدة", style="primary", callback_data="adm_sec_users")]
                    ])
                    await message.reply_text(info_txt, parse_mode="Markdown", reply_markup=kb)
                except Exception:
                    await message.reply_text("❌ أدخل معرف ID صحيح بالأرقام.", reply_markup=cancel_keyboard("adm_sec_users"))
                return

            if step == "adm_input_ban_id":
                try:
                    target_id = int(text)
                    t_user = get_user(target_id)
                    if t_user:
                        t_user["is_banned"] = 1
                        save_user(t_user)
                    u["step"] = "main"
                    save_user(u)
                    await message.reply_text(f"🔴 تم حظر العميل `{target_id}` بنجاح.", reply_markup=InlineKeyboardMarkup([[make_btn("إدارة اللاعبين والأرصدة", style="primary", callback_data="adm_sec_users")]]))
                except Exception:
                    await message.reply_text("❌ أدخل ID صحيح.", reply_markup=cancel_keyboard("adm_sec_users"))
                return

            if step == "adm_input_unban_id":
                try:
                    target_id = int(text)
                    t_user = get_user(target_id)
                    if t_user:
                        t_user["is_banned"] = 0
                        save_user(t_user)
                    u["step"] = "main"
                    save_user(u)
                    await message.reply_text(f"🟢 تم فك حظر العميل `{target_id}` بنجاح.", reply_markup=InlineKeyboardMarkup([[make_btn("إدارة اللاعبين والأرصدة", style="primary", callback_data="adm_sec_users")]]))
                except Exception:
                    await message.reply_text("❌ أدخل ID صحيح.", reply_markup=cancel_keyboard("adm_sec_users"))
                return

            if step == "adm_input_bc_txt":
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("SELECT user_id FROM users WHERE is_banned = 0")
                user_ids = [row[0] for row in cursor.fetchall()]
                conn.close()
                u["step"] = "main"
                save_user(u)
                asyncio.create_task(run_background_broadcast(context.bot, user.id, user_ids, text=text, photo_file_id=None))
                await message.reply_text(f"🚀 **بدأت الإذاعة النصية في الخلفية لـ `{len(user_ids)}` مستخدم دون إيقاف عمل البوت!**", parse_mode="Markdown", reply_markup=InlineKeyboardMarkup([[make_btn("لوحة الإدارة العليا", style="danger", callback_data="open_admin_panel")]]))
                return

            if step == "adm_input_pm_txt":
                try:
                    parts = text.split("|")
                    target_id, pm_msg = int(parts[0].strip()), parts[1].strip()
                    await context.bot.send_message(chat_id=target_id, text=f"📩 **رسالة من الإدارة:**\n\n{pm_msg}", parse_mode="Markdown")
                    u["step"] = "main"
                    save_user(u)
                    await message.reply_text(f"✅ تم إرسال الرسالة الخاصة للعميل `{target_id}` بنجاح.", reply_markup=InlineKeyboardMarkup([[make_btn("الإذاعة والرسائل الجماعية", style="primary", callback_data="adm_sec_broadcast")]]))
                except Exception:
                    await message.reply_text("❌ صيغة خاطئة. مثال: `7255100997 | أهلاً بك في منصتنا`", reply_markup=cancel_keyboard("adm_sec_broadcast"))
                return

            if step == "adm_input_add_admin":
                try:
                    new_adm = int(text)
                    conn = get_db()
                    cursor = conn.cursor()
                    cursor.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (new_adm,))
                    conn.commit()
                    conn.close()
                    invalidate_admins_cache()
                    sync_table_to_neon("admins")
                    u["step"] = "main"
                    save_user(u)
                    await message.reply_text(f"👮 تم إعطاء صلاحيات الأدمن للمستخدم `{new_adm}` بنجاح.", reply_markup=InlineKeyboardMarkup([[make_btn("الإحصائيات والأدمنية", style="primary", callback_data="adm_sec_system")]]))
                except Exception:
                    await message.reply_text("❌ أدخل ID صحيح.", reply_markup=cancel_keyboard("adm_sec_system"))
                return

            if step == "adm_input_del_admin":
                try:
                    del_adm = int(text)
                    conn = get_db()
                    cursor = conn.cursor()
                    cursor.execute("DELETE FROM admins WHERE user_id = ?", (del_adm,))
                    conn.commit()
                    conn.close()
                    invalidate_admins_cache()
                    sync_table_to_neon("admins")
                    u["step"] = "main"
                    save_user(u)
                    await message.reply_text(f"❌ تم سحب صلاحيات الأدمن من المستخدم `{del_adm}`.", reply_markup=InlineKeyboardMarkup([[make_btn("الإحصائيات والأدمنية", style="primary", callback_data="adm_sec_system")]]))
                except Exception:
                    await message.reply_text("❌ أدخل ID صحيح.", reply_markup=cancel_keyboard("adm_sec_system"))
                return

            if step.startswith("adm_input_rep_supp_"):
                target_id = int(step.replace("adm_input_rep_supp_", ""))
                try:
                    await context.bot.send_message(chat_id=target_id, text=f"💬 **رد من الإدارة:**\n\n{text}", parse_mode="Markdown")
                    u["step"] = "main"
                    save_user(u)
                    await message.reply_text(f"✅ تم إرسال رد الإدارة للعميل `{target_id}` بنجاح.")
                except Exception:
                    await message.reply_text("❌ تعذر إرسال الرد للعميل.", reply_markup=cancel_keyboard("open_admin_panel"))
                return

    except Exception as e:
        logger.error(f"Error handling text messages: {e}")

# ----------------------------------------------------
# 17. معالجة الضغط على الأزرار (Callback Query Handler)
# ----------------------------------------------------
async def handle_callback_query(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user = query.from_user

    if is_rate_limited(user.id):
        await query.answer("⏱️ يرجى الانتظار لحظة...", show_alert=False)
        return

    data = query.data
    u = get_user(user.id) or create_user(user.id, user.full_name)

    if u.get("is_banned"):
        await query.answer("❌ حسابك محظور.", show_alert=True)
        return

    if not (DEFAULT_ADMIN_ID and user.id == DEFAULT_ADMIN_ID) and not data.startswith("allow_dev_") and not data.startswith("tkt_"):
        dev_id_cb = (u.get("device_id") or "").strip()
        if dev_id_cb and u.get("device_override_approved", 0) != 1:
            owner_id_cb = get_device_owner_id(dev_id_cb, exclude_user_id=user.id)
            if owner_id_cb is not None:
                await query.answer("🚫 مابصير تاخد حسابين من نفس الجوال، لكل جوال حساب", show_alert=True)
                return

    if is_maintenance_active() and not is_admin_user(user.id) and not data.startswith("tkt_"):
        await query.answer("🛠️ السيرفر في حالة صيانة حالياً.", show_alert=True)
        return

    try:
        await query.answer()

        # زر تمشيها؟ في قناة معلومات الجوال
        if data.startswith("allow_dev_") and is_admin_user(user.id):
            target_uid = int(data.replace("allow_dev_", ""))
            t_user = get_user(target_uid)
            if t_user:
                t_user["device_override_approved"] = 1
                t_user["device_verified"] = 1
                t_user["step"] = "channels"
                save_user(t_user)
                if t_user.get("referred_by") and t_user.get("referral_mode") != "joined_counted":
                    await process_referral_on_join(target_uid, t_user.get("full_name", "لاعب"), context)
                try:
                    await query.edit_message_text(
                        query.message.text + f"\n\n✅ **تمت الموافقة (تمشيها؟) بواسطة الإدارة للعميل `{target_uid}`.**",
                        parse_mode="Markdown"
                    )
                except Exception:
                    pass
                try:
                    is_sub, unsub = await check_user_channels_subscription(context.bot, target_uid)
                    if not is_sub:
                        await context.bot.send_message(
                            chat_id=target_uid,
                            text="✅ **تم قبول دخولك من قبل الإدارة!**\n⚠️ يرجى الاشتراك بالقنوات التالية للدخول:",
                            reply_markup=build_sub_keyboard(unsub),
                            parse_mode="Markdown"
                        )
                    else:
                        await process_welcome_bonus(target_uid, context)
                        await context.bot.send_message(chat_id=target_uid, text="✅ **تم قبول دخولك من قبل الإدارة! مرحباً بك.**", parse_mode="Markdown")
                        await send_main_dashboard(target_uid, target_uid, t_user.get("full_name", "لاعب"), is_admin_user(target_uid), context)
                except Exception:
                    pass
            return

        if data == "check_device_verified":
            u = get_user(user.id)
            if u and (u.get("device_verified") == 1 or u.get("device_override_approved") == 1):
                if u.get("referred_by") and u.get("referral_mode") != "joined_counted":
                    await process_referral_on_join(user.id, user.full_name, context)
                is_sub, unsub = await check_user_channels_subscription(context.bot, user.id)
                if not is_sub:
                    await query.edit_message_text(
                        "⚠️ **الخطوة الأخيرة: يرجى الاشتراك بالقنوات لاستلام البونص ودخول البوت:**",
                        reply_markup=build_sub_keyboard(unsub),
                        parse_mode="Markdown"
                    )
                else:
                    await process_welcome_bonus(user.id, context)
                    await query.edit_message_text("✅ تم التحقق! مرحباً بك.")
                    await send_main_dashboard(query.message.chat_id, user.id, user.full_name, is_admin_user(user.id), context)
            else:
                await query.answer("لم يكتمل التحقق من الهاتف بعد. اضغط على زر التحقق من الهاتف أولاً.", show_alert=True)
            return

        if data == "back_to_main":
            u["step"] = "main"
            save_user(u)
            bal = u.get("balance", 0.0)
            spins = u.get("free_spins", 0)
            maint_msg = "\n🛠️ **ملاحظة:** البوت في وضع الصيانة حالياً." if is_maintenance_active() else ""
            text = (
                f"👑 **مرحباً بك في منصة الألعاب Golden Games 2026** 🎰{maint_msg}\n"
                f"✨ ─────────────────── ✨\n"
                f"👤 **اللاعب:** {user.full_name}\n"
                f"🆔 **المعرف (ID):** `{user.id}`\n"
                f"💰 **رصيدك الحالي:** `{bal:,.2f}` NPS\n"
                f"🎡 **اللفات المجانية:** `{spins}` لفة\n"
                f"✨ ─────────────────── ✨\n\n"
                f"👇 اختر اللعبة أو القسم المراد من الأزرار أدناه:"
            )
            await query.edit_message_text(text, parse_mode="Markdown", reply_markup=main_menu_keyboard(is_admin_user(user.id)))
            return

        if data == "check_subscription_status":
            is_sub, unsub = await check_user_channels_subscription(context.bot, user.id)
            if is_sub:
                if u.get("referred_by") and u.get("referral_mode") != "joined_counted":
                    await process_referral_on_join(user.id, user.full_name, context)
                await process_welcome_bonus(user.id, context)
                await query.edit_message_text("✅ **تم التحقق من اشتراكك بنجاح! مرحباً بك.**", parse_mode="Markdown")
                await send_main_dashboard(query.message.chat_id, user.id, user.full_name, is_admin_user(user.id), context)
            else:
                await query.edit_message_text("⚠️ **لم تقم بالاشتراك بجميع القنوات المطلوب الاشتراك بها بعد:**", reply_markup=build_sub_keyboard(unsub), parse_mode="Markdown")
            return

        # ----------------------------------------------------
        # أقسام لوحة الإدارة العليا
        # ----------------------------------------------------
        if data == "open_admin_panel" and is_admin_user(user.id):
            u["step"] = "main"
            save_user(u)
            await query.edit_message_text("🛑 **لوحة الإدارة العليا والتحكم الشامل:**\nاختر القسم المراد إدارته:", parse_mode="Markdown", reply_markup=admin_panel_keyboard())
            return

        if data == "adm_sec_prices" and is_admin_user(user.id):
            u["step"] = "main"
            save_user(u)
            await query.edit_message_text("💰 **قسم الأسعار والحدود والبونصات:**", parse_mode="Markdown", reply_markup=admin_sec_prices_keyboard())
            return

        if data == "adm_set_active_ref_pct" and is_admin_user(user.id):
            u["step"] = "adm_input_active_ref_pct"
            save_user(u)
            await query.edit_message_text("✍️ **أدخل نسبة أرباح الإحالة النشطة الجديدة بالأرقام (مثال: 10):**", parse_mode="Markdown", reply_markup=cancel_keyboard("adm_sec_prices"))
            return

        if data == "adm_set_active_ref_days" and is_admin_user(user.id):
            u["step"] = "adm_input_active_ref_days"
            save_user(u)
            await query.edit_message_text("✍️ **أدخل عدد الأيام بين كل توزيع تلقائي لأرباح الإحالة النشطة (مثال: 5):**", parse_mode="Markdown", reply_markup=cancel_keyboard("adm_sec_prices"))
            return

        if data == "adm_sec_wheel" and is_admin_user(user.id):
            u["step"] = "main"
            save_user(u)
            await query.edit_message_text("🎡 **قسم خوارزمية العجلة والحظ:**", parse_mode="Markdown", reply_markup=admin_sec_wheel_keyboard())
            return

        if data == "adm_sec_finance" and is_admin_user(user.id):
            u["step"] = "main"
            save_user(u)
            await query.edit_message_text("💳 **قسم الشحن والسحب والطلبات:**", parse_mode="Markdown", reply_markup=admin_sec_finance_keyboard())
            return

        if data == "adm_sec_users" and is_admin_user(user.id):
            u["step"] = "main"
            save_user(u)
            await query.edit_message_text("👥 **قسم إدارة اللاعبين والأرصدة:**", parse_mode="Markdown", reply_markup=admin_sec_users_keyboard())
            return

        if data == "adm_sec_codes" and is_admin_user(user.id):
            u["step"] = "main"
            save_user(u)
            await query.edit_message_text("🎟️ **قسم الأكواد والهدايا والعروض:**", parse_mode="Markdown", reply_markup=admin_sec_codes_keyboard())
            return

        if data == "adm_sec_channels" and is_admin_user(user.id):
            u["step"] = "main"
            save_user(u)
            await query.edit_message_text(
                "📢 **إدارة قنوات البوت والإشعارات المخصصة:**\nكل قناة يصل إليها إشعارها المخصص فقط دون وصول الإشعارات للبوت:",
                parse_mode="Markdown",
                reply_markup=admin_sec_channels_keyboard()
            )
            return

        if data == "adm_test_channels_menu" and is_admin_user(user.id):
            test_items = [
                ("entry_channel_id", "قناة الدخول"),
                ("ref_channel_id", "قناة الإحالات"),
                ("tx_channel_id", "قناة الشحن"),
                ("withdraw_channel_id", "قناة السحب"),
                ("bonus_channel_id", "قناة البونص"),
                ("device_channel_id", "قناة الجوال"),
                ("wheel_channel_id", "قناة العجلة"),
                ("codes_channel_id", "قناة الأكواد"),
                ("support_group_id", "كروب الدعم"),
            ]
            kb = []
            row = []
            for key, lbl in test_items:
                ch_val = (get_setting(key, "") or "").strip()
                status_icon = "✅" if ch_val else "⚠️"
                row.append(make_btn(f"{status_icon} {lbl}", style="primary", callback_data=f"adm_test_ch_{key}"))
                if len(row) == 2:
                    kb.append(row)
                    row = []
            if row:
                kb.append(row)
            kb.append([make_btn("العودة لقنوات البوت", style="danger", callback_data="adm_sec_channels")])
            await query.edit_message_text(
                "🧪 **اختبار إرسال إشعارات تجريبية لقنوات البوت:**\nاختر أي قناة لإرسال إشعار تجريبي وفحص هل تعمل أم لا:",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup(kb)
            )
            return

        if data.startswith("adm_test_ch_") and is_admin_user(user.id):
            key = data.replace("adm_test_ch_", "")
            ch_val = (get_setting(key, "") or "").strip()
            test_names = {
                "entry_channel_id": "قناة إشعارات الدخول",
                "ref_channel_id": "قناة إشعارات الإحالات",
                "tx_channel_id": "قناة طلبات الشحن",
                "withdraw_channel_id": "قناة طلبات السحب",
                "bonus_channel_id": "قناة إشعارات البونص الترحيبي",
                "device_channel_id": "قناة معلومات الجوال",
                "wheel_channel_id": "قناة إشعارات العجلة",
                "codes_channel_id": "قناة إشعارات الأكواد",
                "support_group_id": "كروب الدعم الفني",
            }
            lbl = test_names.get(key, key)
            if not ch_val:
                await query.answer(f"⚠️ {lbl}: لا يعمل (القناة غير محددة)", show_alert=True)
                return
            sample_text = (
                f"🧪 **إشعار تجريبي — {lbl}**\n"
                f"✨ ─────────────────── ✨\n"
                f"👤 **المستخدم:** {user.full_name} (`{user.id}`)\n"
                f"💰 **الرصيد الحالي:** `{u.get('balance', 0.0):,.2f}` NPS\n"
                f"🎟️ **مثال كود:** `TEST-CODE` | **المتبقي:** `1`\n"
                f"📅 **الوقت:** `{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}`\n"
                f"✨ ─────────────────── ✨"
            )
            msg, ok, err_msg = await send_to_channel_with_status(context.bot, key, sample_text)
            if ok:
                status_report = f"✅ **يعمل** — تم إرسال الإشعار التجريبي بنجاح إلى `{lbl}` (`{get_setting(key, ch_val)}`)."
                alert_txt = f"✅ {lbl}: يعمل"
            else:
                status_report = f"❌ **لا يعمل** — فشل إرسال الإشعار التجريبي إلى `{lbl}` (`{ch_val}`).\nالسبب: `{err_msg}`"
                alert_txt = f"❌ {lbl}: لا يعمل"
            await query.answer(alert_txt, show_alert=False)
            await query.edit_message_text(
                status_report,
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([
                    [make_btn("🔄 إعادة الفحص", style="primary", callback_data=data)],
                    [make_btn("🧪 قائمة قنوات الاختبار", style="success", callback_data="adm_test_channels_menu")],
                    [make_btn("العودة لقنوات البوت", style="danger", callback_data="adm_sec_channels")]
                ])
            )
            return

        ch_map = {
            "adm_set_ch_entry": ("entry_channel_id", "قناة إشعارات الدخول"),
            "adm_set_ch_ref": ("ref_channel_id", "قناة إشعارات الإحالات"),
            "adm_set_ch_tx": ("tx_channel_id", "قناة طلبات الشحن"),
            "adm_set_ch_withdraw": ("withdraw_channel_id", "قناة طلبات السحب"),
            "adm_set_ch_bonus": ("bonus_channel_id", "قناة إشعارات البونص الترحيبي"),
            "adm_set_ch_device": ("device_channel_id", "قناة معلومات الجوال"),
            "adm_set_ch_wheel": ("wheel_channel_id", "قناة اشعارات العجلة"),
            "adm_set_ch_codes": ("codes_channel_id", "قناة اشعارات الاكواد"),
            "adm_set_ch_support": ("support_group_id", "كروب رسائل الدعم الفني (نظام التذاكر)"),
        }
        if data in ch_map and is_admin_user(user.id):
            s_key, s_label = ch_map[data]
            u["step"] = f"adm_input_ch_set_{s_key}"
            save_user(u)
            await query.edit_message_text(
                f"✍️ **أرسل رابط {s_label} أو قم بتحويل أي منشور منها مباشرة إلى هنا (حتى لو كانت قناة خاصة):**\n"
                f"⚠️ تأكد من رفع البوت مشرفاً فيها.",
                parse_mode="Markdown",
                reply_markup=cancel_keyboard("adm_sec_channels")
            )
            return

        if data.startswith("tkt_reply_"):
            parts = data.split("_")
            tkt_id, target_uid = int(parts[2]), int(parts[3])
            # السماح لأي مشرف في الكروب أو أدمن البوت بالرد بعد الضغط على زر الرد
            is_grp_admin = False
            try:
                member = await context.bot.get_chat_member(chat_id=query.message.chat_id, user_id=user.id)
                if member.status in ('administrator', 'creator'):
                    is_grp_admin = True
            except Exception:
                pass
            if not (is_admin_user(user.id) or is_grp_admin):
                await query.answer("❌ هذا الزر مخصص للمشرفين والإدارة فقط.", show_alert=True)
                return

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT status FROM support_tickets WHERE id = ?", (tkt_id,))
            tkt_row = cursor.fetchone()
            conn.close()
            if not tkt_row or tkt_row["status"] != "open":
                await query.answer("⚠️ هذه التذكرة مغلقة بالفعل.", show_alert=True)
                return

            # تحديث معرف الكروب تلقائياً إن كان مختلفاً لضمان تطابق الرسائل
            if not _is_same_support_group(query.message.chat_id, get_setting("support_group_id", "")):
                set_setting("support_group_id", str(query.message.chat_id))

            SUPPORT_ACTIVE_REPLIERS[user.id] = {
                "ticket_id": tkt_id,
                "user_id": target_uid,
                "group_msg_id": query.message.message_id
            }
            admin_name = user.full_name or "مشرف"
            await context.bot.send_message(
                chat_id=query.message.chat_id,
                text=f"👮 **الأدمن {admin_name} استلم الرسالة للرد (تذكرة #{tkt_id}).**\n✍️ أرسل رسالتك الآن في الكروب لتصل للعميل بعنوان «رد من الإدارة» دون إظهار اسمك.",
                reply_to_message_id=query.message.message_id,
                parse_mode="Markdown"
            )
            return

        if data.startswith("tkt_close_"):
            parts = data.split("_")
            tkt_id, target_uid = int(parts[2]), int(parts[3])
            is_grp_admin = False
            try:
                member = await context.bot.get_chat_member(chat_id=query.message.chat_id, user_id=user.id)
                if member.status in ('administrator', 'creator'):
                    is_grp_admin = True
            except Exception:
                pass
            if not (is_admin_user(user.id) or is_grp_admin):
                await query.answer("❌ هذا الزر مخصص للمشرفين والإدارة فقط.", show_alert=True)
                return

            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("UPDATE support_tickets SET status = 'closed' WHERE id = ?", (tkt_id,))
            conn.commit()
            conn.close()
            for aid in [k for k, v in list(SUPPORT_ACTIVE_REPLIERS.items()) if v.get("ticket_id") == tkt_id]:
                SUPPORT_ACTIVE_REPLIERS.pop(aid, None)
            try:
                orig_text = query.message.text or query.message.caption or f"تذكرة دعم فني (# {tkt_id})"
                closed_text = f"{orig_text}\n\n🔒 **تم إغلاق الجلسة في الكروب فقط (بواسطة {user.full_name}).**"
                if query.message.photo:
                    await query.edit_message_caption(caption=closed_text, parse_mode="Markdown", reply_markup=None)
                else:
                    await query.edit_message_text(text=closed_text, parse_mode="Markdown", reply_markup=None)
            except Exception:
                pass
            # لا يصل للعميل أي إشعار بإغلاق الجلسة
            return

        if data == "adm_neon_status" and is_admin_user(user.id):
            if USE_NEON:
                test_conn = get_neon_conn()
                if test_conn:
                    test_conn.close()
                    msg = "Neon.tech متصل ويعمل على مزامنة أرصدة وعدد اللاعبين وإعدادات الإدارة!"
                else:
                    msg = f"Neon.tech مفعل لكن الاتصال فشل: {NEON_ERROR_REASON[:150]}"
            else:
                msg = f"Neon.tech غير مفعل (SQLite محلي). السبب: {NEON_ERROR_REASON[:150]}"
            await query.answer(msg, show_alert=True)
            return

        if data == "adm_sec_broadcast" and is_admin_user(user.id):
            u["step"] = "main"
            save_user(u)
            await query.edit_message_text("📣 **قسم الإذاعة والرسائل الجماعية:**", parse_mode="Markdown", reply_markup=admin_sec_broadcast_keyboard())
            return

        if data == "adm_bc_status" and is_admin_user(user.id):
            if BROADCAST_STATE["running"]:
                await query.answer(f"جاري الإرسال: {BROADCAST_STATE['sent']} / {BROADCAST_STATE['total']}", show_alert=True)
            else:
                await query.answer("لا توجد إذاعة نشطة حالياً.", show_alert=True)
            return

        if data == "adm_sec_system" and is_admin_user(user.id):
            u["step"] = "main"
            save_user(u)
            await query.edit_message_text("📊 **قسم الإحصائيات والأدمنية:**", parse_mode="Markdown", reply_markup=admin_sec_system_keyboard())
            return

        if data == "adm_sec_buttons" and is_admin_user(user.id):
            u["step"] = "main"
            save_user(u)
            await query.edit_message_text("🎨 **تخصيص أسماء وألوان وإيموجي الأزرار:**", parse_mode="Markdown", reply_markup=admin_sec_buttons_keyboard())
            return

        if data.startswith("adm_edit_btn_") and is_admin_user(user.id):
            b_key = data.replace("adm_edit_btn_", "")
            cfg = get_button_cfg(b_key)
            emoji_disp = cfg["custom_emoji_id"] if cfg["custom_emoji_id"] else "لا يوجد"
            await query.edit_message_text(
                f"🎛️ **تخصيص الزر:** `{cfg['label']}`\n🎨 **اللون:** `{cfg['style']}`\n✨ **الإيموجي:** `{emoji_disp}`",
                parse_mode="Markdown",
                reply_markup=admin_single_button_edit_keyboard(b_key)
            )
            return

        if data.startswith("adm_btn_rename_") and is_admin_user(user.id):
            b_key = data.replace("adm_btn_rename_", "")
            u["step"] = f"adm_input_btn_rename_{b_key}"
            save_user(u)
            await query.edit_message_text("✍️ **أرسل الاسم الجديد للزر:**", parse_mode="Markdown", reply_markup=cancel_keyboard(f"adm_edit_btn_{b_key}"))
            return

        if data.startswith("adm_btn_emoji_") and is_admin_user(user.id):
            b_key = data.replace("adm_btn_emoji_", "")
            u["step"] = f"adm_input_btn_emoji_{b_key}"
            save_user(u)
            await query.edit_message_text("✨ **أرسل الإيموجي المميز مباشرة أو رقم ID الخاص به:**", parse_mode="Markdown", reply_markup=cancel_keyboard(f"adm_edit_btn_{b_key}"))
            return

        if data.startswith("adm_btn_clremoji_") and is_admin_user(user.id):
            b_key = data.replace("adm_btn_clremoji_", "")
            update_button_cfg(b_key, custom_emoji_id="")
            await query.edit_message_text("✅ **تم حذف الإيموجي المخصص من الزر.**", parse_mode="Markdown", reply_markup=admin_single_button_edit_keyboard(b_key))
            return

        if data.startswith("adm_btn_style_") and is_admin_user(user.id):
            rest = data.replace("adm_btn_style_", "")
            b_key, new_style = rest.rsplit("_", 1)
            update_button_cfg(b_key, style=new_style)
            await query.edit_message_text(f"✅ **تم تغيير لون الزر إلى `{new_style}` بنجاح!**", parse_mode="Markdown", reply_markup=admin_single_button_edit_keyboard(b_key))
            return

        if data == "adm_wheel_algo" and is_admin_user(user.id):
            await query.edit_message_text("🎡 **إعدادات ونسب خوارزمية عجلة الحظ:**\nاضغط على أي زر لتعديل النسبة المئوية فوراً:", parse_mode="Markdown", reply_markup=admin_wheel_algo_keyboard())
            return

        if data.startswith("adm_set_wheel_prob_") and is_admin_user(user.id):
            prob_key = data.replace("adm_set_wheel_prob_", "")
            names_map = {
                "luck": "حظ أوفر", "try_again": "حاول مرة أخرى", "5": "5 NPS", "10": "10 NPS",
                "15": "15 NPS", "25": "25 NPS", "50": "50 NPS", "100": "100 NPS",
                "250": "250 NPS", "dep_bonus_20": "بونص 20%", "500": "500 NPS", "1000": "1000 NPS"
            }
            label = names_map.get(prob_key, prob_key)
            u["step"] = f"adm_input_wheel_prob_{prob_key}"
            save_user(u)
            await query.edit_message_text(f"✍️ **أدخل النسبة المئوية الجديدة لخيار ({label}) بالأرقام (مثال: 25):**", parse_mode="Markdown", reply_markup=cancel_keyboard("adm_wheel_algo"))
            return

        if data == "adm_toggle_maint" and is_admin_user(user.id):
            curr = get_setting("maintenance_mode", "1")
            set_setting("maintenance_mode", "0" if curr == "1" else "1")
            await query.edit_message_text("🛑 **تم تحديث وضع الصيانة بنجاح!**", parse_mode="Markdown", reply_markup=admin_panel_keyboard())
            return

        if data == "adm_toggle_welcome" and is_admin_user(user.id):
            curr = get_setting("welcome_bonus_enabled", "1")
            set_setting("welcome_bonus_enabled", "0" if curr == "1" else "1")
            await query.edit_message_text("🛑 **تم تحديث حالة البونص الترحيبي!**", parse_mode="Markdown", reply_markup=admin_sec_prices_keyboard())
            return

        if data == "adm_set_welcome_amt" and is_admin_user(user.id):
            u["step"] = "adm_input_welcome_amt"
            save_user(u)
            await query.edit_message_text("✍️ **أدخل القيمة الجديدة للبونص الترحيبي بالأرقام (NPS):**", parse_mode="Markdown", reply_markup=cancel_keyboard("adm_sec_prices"))
            return

        if data == "adm_toggle_ref_bonus" and is_admin_user(user.id):
            curr = get_setting("referral_reward_enabled", "0")
            set_setting("referral_reward_enabled", "0" if curr == "1" else "1")
            await query.edit_message_text("🛑 **تم تحديث حالة مكافأة الإحالة!**", parse_mode="Markdown", reply_markup=admin_sec_prices_keyboard())
            return

        if data == "adm_set_ref_amt" and is_admin_user(user.id):
            u["step"] = "adm_input_ref_amt"
            save_user(u)
            await query.edit_message_text("✍️ **أدخل القيمة الجديدة لمكافأة الإحالة بالأرقام (NPS):**", parse_mode="Markdown", reply_markup=cancel_keyboard("adm_sec_prices"))
            return

        if data == "adm_toggle_ref_spin" and is_admin_user(user.id):
            curr = get_setting("referral_spin_enabled", "1")
            set_setting("referral_spin_enabled", "0" if curr == "1" else "1")
            await query.edit_message_text("🛑 **تم تحديث حالة لفة الإحالة المجانية (فوري عند الانضمام)!**", parse_mode="Markdown", reply_markup=admin_sec_prices_keyboard())
            return

        if data == "btn_offers":
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM offers")
            offers = [dict(row) for row in cursor.fetchall()]
            conn.close()
            if not offers:
                await query.edit_message_text("🔴 **لا توجد عروض ترويجية متاحة حالياً.**", reply_markup=InlineKeyboardMarkup([[make_btn("القائمة الرئيسية", style="primary", callback_data="back_to_main")]]))
            else:
                text = "🎁 **العروض الترويجية الحالية 🔥:**\n✨ ─────────────────── ✨\n"
                kb = []
                for off in offers:
                    text += f"📌 **{off['title']}**\n📝 {off['description']}\n\n"
                    if off.get('link'):
                        kb.append([make_btn(off['title'], style="success", url=off['link'])])
                kb.append([make_btn("القائمة الرئيسية", style="primary", callback_data="back_to_main")])
                await query.edit_message_text(text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))
            return

        if data == "btn_deposit":
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM deposit_methods")
            methods = [dict(row) for row in cursor.fetchall()]
            conn.close()
            min_dep = float(get_setting("min_deposit", "50"))
            dep_bonus_pct = float(get_setting("deposit_bonus_percent", "0"))
            if not methods:
                await query.edit_message_text("⚠️ **لا توجد وسائل شحن متاحة حالياً.**", reply_markup=InlineKeyboardMarkup([[make_btn("القائمة الرئيسية", style="primary", callback_data="back_to_main")]]))
                return
            kb = [[make_btn(m['method_name'], style="success", callback_data=f"dep_meth_{m['id']}")] for m in methods]
            kb.append([make_btn("القائمة الرئيسية", style="danger", callback_data="back_to_main")])
            bonus_txt = f"\n🎁 **بونص شحن إضافي حالي:** `{dep_bonus_pct}%`" if dep_bonus_pct > 0 else ""
            await query.edit_message_text(f"🚨 **قسم شحن الحساب ⚡**\n💰 **حد الشحن الأدنى:** `{min_dep}` NPS{bonus_txt}\n\n👇 **اختر وسيلة الشحن:**", parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))
            return

        if data.startswith("dep_meth_"):
            m_id = int(data.replace("dep_meth_", ""))
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM deposit_methods WHERE id = ?", (m_id,))
            method = cursor.fetchone()
            conn.close()
            if not method:
                await query.edit_message_text("❌ وسيلة الشحن غير متوفرة.", reply_markup=InlineKeyboardMarkup([[make_btn("القائمة الرئيسية", style="primary", callback_data="back_to_main")]]))
                return
            context.user_data["dep_method"] = method["method_name"]
            context.user_data["dep_acc_details"] = method["account_details"]
            u["step"] = "deposit_step_amount"
            save_user(u)
            min_dep = float(get_setting("min_deposit", "50"))
            await query.edit_message_text(f"💳 **وسيلة الشحن:** {method['method_name']}\n📌 **الحساب:**\n`{method['account_details']}`\n\n✍️ **أدخل المبلغ المراد شحنه (الحد الأدنى `{min_dep}` NPS):**", parse_mode="Markdown", reply_markup=cancel_keyboard("btn_deposit"))
            return

        if data == "btn_withdraw":
            min_w = float(get_setting("min_withdraw", "1500"))
            comm_pct = float(get_setting("withdraw_commission_percent", "0"))
            bal = u.get("balance", 0.0)
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM deposit_methods")
            methods = [dict(row) for row in cursor.fetchall()]
            conn.close()
            if bal < min_w:
                await query.edit_message_text(f"❌ **رصيدك غير كافٍ للسحب!**\n💰 رصيدك: `{bal:,.2f}` NPS\n⚠️ الحد الأدنى: `{min_w}` NPS", parse_mode="Markdown", reply_markup=InlineKeyboardMarkup([[make_btn("القائمة الرئيسية", style="primary", callback_data="back_to_main")]]))
                return
            kb = [[make_btn(m['method_name'], style="primary", callback_data=f"w_meth_{m['id']}")] for m in methods]
            kb.append([make_btn("القائمة الرئيسية", style="danger", callback_data="back_to_main")])
            await query.edit_message_text(f"🥊 **قسم سحب الأرباح 🪙**\n💰 رصيدك: `{bal:,.2f}` NPS\n⚠️ الحد الأدنى: `{min_w}` NPS\n➖ العمولة: `{comm_pct}%`\n\n👇 **اختر وسيلة التحويل:**", parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))
            return

        if data.startswith("w_meth_"):
            m_id = int(data.replace("w_meth_", ""))
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM deposit_methods WHERE id = ?", (m_id,))
            method = cursor.fetchone()
            conn.close()
            if not method:
                await query.edit_message_text("❌ وسيلة السحب غير متوفرة.", reply_markup=InlineKeyboardMarkup([[make_btn("القائمة الرئيسية", style="primary", callback_data="back_to_main")]]))
                return
            context.user_data["withdraw_method"] = method["method_name"]
            u["step"] = "withdraw_step_code"
            save_user(u)
            await query.edit_message_text(f"💳 **طريقة السحب:** {method['method_name']}\n\n✍️ **أدخل رقم المحفظة / الحساب للتحويل:**", parse_mode="Markdown", reply_markup=cancel_keyboard("btn_withdraw"))
            return

        if data == "confirm_withdraw":
            amt = context.user_data.get("withdraw_amount", 0.0)
            net_amt = context.user_data.get("withdraw_net", 0.0)
            comm_fee = context.user_data.get("withdraw_fee", 0.0)
            method = context.user_data.get("withdraw_method", "غير محدد")
            acc_code = context.user_data.get("withdraw_code", "غير محدد")
            bal = u.get("balance", 0.0)
            if amt <= 0 or amt > bal:
                await query.edit_message_text("❌ **رصيدك الحالي لا يكفي لإتمام الطلب.**", reply_markup=InlineKeyboardMarkup([[make_btn("القائمة الرئيسية", style="primary", callback_data="back_to_main")]]))
                return
            u["balance"] = bal - amt
            save_user(u)
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO withdrawals (user_id, method, acc_code, amount, net_amount, fee, status, timestamp, channel_msg_id)
                VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, 0)
            """, (user.id, method, acc_code, float(amt), float(net_amt), float(comm_fee), datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
            w_id = cursor.lastrowid
            conn.commit()
            conn.close()
            add_log(user.id, f"طلب سحب أرباح #{w_id}", -amt)
            await query.edit_message_text(
                f"✅ **تم تقديم طلب السحب (# {w_id}) بنجاح!**\n💰 المبلغ: `{amt:,.2f}` NPS\n💵 الصافي: `{net_amt:,.2f}` NPS",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[make_btn("القائمة الرئيسية", style="primary", callback_data="back_to_main")]])
            )
            await send_withdraw_to_channel(context.bot, w_id, user, method, acc_code, amt, net_amt)
            return

        if data == "btn_account":
            bal = u.get("balance", 0.0)
            spins = u.get("free_spins", 0)
            games = u.get("games_played", 0)
            spent = u.get("total_spent", 0.0)
            refs = u.get("referrals_count", 0)
            active_refs = u.get("active_referrals_count", 0)
            ver = "🟢 موثق" if u.get("is_verified") else "🔴 غير موثق"
            text = (
                f"📌 **الملف الشخصي للعميل 📊**\n"
                f"👤 **الاسم:** {u.get('full_name', 'لاعب')}\n"
                f"🆔 **المعرف:** `{user.id}`\n"
                f"💰 **الرصيد:** `{bal:,.2f}` NPS\n"
                f"🛡️ **التوثيق:** {ver}\n"
                f"🎡 **اللفات المجانية:** `{spins}` لفة\n"
                f"🎮 **الألعاب:** `{games}` | 💸 **الإنفاق:** `{spent:,.2f}` NPS\n"
                f"👥 **الإحالات:** `{refs}` (النشطة: `{active_refs}`)"
            )
            await query.edit_message_text(text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup([[make_btn("القائمة الرئيسية", style="primary", callback_data="back_to_main")]]))
            return

        if data == "btn_referral" or data == "regen_ref_code":
            if data == "regen_ref_code":
                conn = get_db()
                cursor = conn.cursor()
                new_code = generate_unique_ref_code(cursor)
                cursor.execute("UPDATE users SET referral_code = ? WHERE user_id = ?", (new_code, user.id))
                conn.commit()
                conn.close()
                u["referral_code"] = new_code
                sync_user_to_neon(u)
            ref_code = u.get("referral_code")
            bot_me = await context.bot.get_me()
            ref_link = f"https://t.me/{bot_me.username}?start={ref_code}"
            refs = u.get("referrals_count", 0)
            active_refs = u.get("active_referrals_count", 0)
            ref_spin_enabled = get_setting("referral_spin_enabled", "1") == "1"
            rew_desc = "🎡 1 لفة مجانية فعلية فور انضمام صديقك للبوت!" if ref_spin_enabled else "مكافآت الإحالة النشطة"
            profit_pct = get_setting("active_ref_profit_percent", "10")
            dist_days = get_setting("active_ref_dist_days", "5")
            text = (
                f"🎯 **نظام الإحالة ودعوة الأصدقاء 🚀**\n"
                f"🔗 **رابط الإحالة:**\n`{ref_link}`\n\n"
                f"🎁 **المكافأة:** {rew_desc}\n"
                f"💰 **نسبة أرباح الإحالة النشطة:** `{profit_pct}%` (توزيع كل `{dist_days}` أيام)\n"
                f"👥 **إجمالي الإحالات:** `{refs}` | 🟢 **النشطة:** `{active_refs}`"
            )
            kb = InlineKeyboardMarkup([
                [make_btn("مشاركة الرابط المميز", style="success", url=f"https://t.me/share/url?url={ref_link}&text=انضم%20إلى%20Golden%20Games!")],
                [make_btn("توليد رابط إحالة جديد", style="primary", callback_data="regen_ref_code")],
                [make_btn("القائمة الرئيسية", style="danger", callback_data="back_to_main")]
            ])
            await query.edit_message_text(text, parse_mode="Markdown", reply_markup=kb)
            return

        if data == "btn_send_proof":
            u["step"] = "user_upload_proof"
            save_user(u)
            await query.edit_message_text("🏮 **أرسل الآن صورة الإثبات أو النص:**", parse_mode="Markdown", reply_markup=cancel_keyboard("back_to_main"))
            return

        if data == "btn_gift":
            u["step"] = "input_gift_code"
            save_user(u)
            await query.edit_message_text("🎟️ **أدخل كود الهدية هنا:**", parse_mode="Markdown", reply_markup=cancel_keyboard("back_to_main"))
            return

        if data == "btn_logs":
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute("SELECT action, amount, created_at FROM logs WHERE user_id = ? ORDER BY id DESC LIMIT 10", (str(user.id),))
            logs = cursor.fetchall()
            conn.close()
            if not logs:
                await query.edit_message_text("🛑 **لا توجد عمليات مسجلة في حسابك حتى الآن.**", reply_markup=InlineKeyboardMarkup([[make_btn("القائمة الرئيسية", style="primary", callback_data="back_to_main")]]))
            else:
                text = "🛑 **سجل العمليات الأخير 📑:**\n"
                for l in logs:
                    amt_str = f" (`{l['amount']:+,.2f}` NPS)" if l['amount'] != 0 else ""
                    text += f"🔹 {l['action']}{amt_str} — `{l['created_at']}`\n"
                await query.edit_message_text(text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup([[make_btn("القائمة الرئيسية", style="primary", callback_data="back_to_main")]]))
            return

        if data == "btn_support":
            u["step"] = "input_support_msg"
            save_user(u)
            await query.edit_message_text("🌶️ **أكتب استفسارك أو أرسل صورة المشكلة وسيتم فتح تذكرة دعم فني مباشرة:**", parse_mode="Markdown", reply_markup=cancel_keyboard("back_to_main"))
            return

        # ----------------------------------------------------
        # Admin Buttons Handlers
        # ----------------------------------------------------
        if is_admin_user(user.id):
            if data.startswith("app_dep_"):
                dep_id = int(data.replace("app_dep_", ""))
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM deposits WHERE id = ?", (dep_id,))
                dep = cursor.fetchone()
                if not dep:
                    await query.answer("❌ طلب الشحن غير موجود.", show_alert=True)
                    conn.close()
                    return
                dep_dict = dict(dep)
                if dep_dict["status"] != "pending":
                    await query.answer("⚠️ تم معالجة هذا الطلب سابقاً.", show_alert=True)
                    conn.close()
                    return
                cursor.execute("UPDATE deposits SET status = 'approved' WHERE id = ?", (dep_id,))
                conn.commit()
                dep_user_id = dep_dict["user_id"]
                dep_amount = float(dep_dict["amount"])
                dep_bonus_pct = float(get_setting("deposit_bonus_percent", "0"))
                bonus_amt = dep_amount * (dep_bonus_pct / 100.0)
                total_credit = dep_amount + bonus_amt
                target_user = get_user(dep_user_id)
                if target_user:
                    target_user["balance"] = target_user.get("balance", 0.0) + total_credit
                    save_user(target_user)
                    add_log(dep_user_id, f"تعبئة رصيد شحن مقبول #{dep_id}", total_credit)
                conn.close()
                await activate_referral_on_first_deposit(dep_user_id, context)
                await notify_channel_deposit_status(context.bot, dep_dict, "approved")
                try:
                    await context.bot.send_message(chat_id=dep_user_id, text=f"✅ **تم قبول طلب الشحن (# {dep_id}) وإضافة `{total_credit:,.2f}` NPS!**", parse_mode="Markdown")
                except Exception:
                    pass
                await query.edit_message_text(f"✅ **تمت الموافقة على طلب الشحن #{dep_id}!**", parse_mode="Markdown")
                return

            if data.startswith("rej_dep_"):
                dep_id = int(data.replace("rej_dep_", ""))
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM deposits WHERE id = ?", (dep_id,))
                dep = cursor.fetchone()
                if not dep:
                    await query.answer("❌ طلب الشحن غير موجود.", show_alert=True)
                    conn.close()
                    return
                dep_dict = dict(dep)
                if dep_dict["status"] != "pending":
                    await query.answer("⚠️ تم معالجة هذا الطلب سابقاً.", show_alert=True)
                    conn.close()
                    return
                cursor.execute("UPDATE deposits SET status = 'rejected' WHERE id = ?", (dep_id,))
                conn.commit()
                conn.close()
                await notify_channel_deposit_status(context.bot, dep_dict, "rejected")
                try:
                    await context.bot.send_message(chat_id=dep_dict["user_id"], text=f"❌ **تم رفض طلب الشحن (# {dep_id}).**", parse_mode="Markdown")
                except Exception:
                    pass
                await query.edit_message_text(f"❌ **تم رفض طلب الشحن #{dep_id}.**", parse_mode="Markdown")
                return

            if data.startswith("app_w_"):
                w_id = int(data.replace("app_w_", ""))
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM withdrawals WHERE id = ?", (w_id,))
                w = cursor.fetchone()
                if not w:
                    await query.answer("❌ طلب السحب غير موجود.", show_alert=True)
                    conn.close()
                    return
                w_dict = dict(w)
                if w_dict["status"] != "pending":
                    await query.answer("⚠️ تم معالجة هذا الطلب سابقاً.", show_alert=True)
                    conn.close()
                    return
                cursor.execute("UPDATE withdrawals SET status = 'approved' WHERE id = ?", (w_id,))
                conn.commit()
                conn.close()
                await notify_channel_withdrawal_status(context.bot, w_dict, "approved")
                try:
                    await context.bot.send_message(chat_id=w_dict["user_id"], text=f"✅ **تمت الموافقة على طلب السحب (# {w_id}) وتحويل `{w_dict['net_amount']:,.2f}` NPS!**", parse_mode="Markdown")
                except Exception:
                    pass
                await query.edit_message_text(f"✅ **تمت الموافقة على طلب السحب #{w_id}!**", parse_mode="Markdown")
                return

            if data.startswith("rej_w_"):
                w_id = int(data.replace("rej_w_", ""))
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM withdrawals WHERE id = ?", (w_id,))
                w = cursor.fetchone()
                if not w:
                    await query.answer("❌ طلب السحب غير موجود.", show_alert=True)
                    conn.close()
                    return
                w_dict = dict(w)
                if w_dict["status"] != "pending":
                    await query.answer("⚠️ تم معالجة هذا الطلب سابقاً.", show_alert=True)
                    conn.close()
                    return
                cursor.execute("UPDATE withdrawals SET status = 'rejected' WHERE id = ?", (w_id,))
                conn.commit()
                conn.close()
                refund_amt = float(w_dict["amount"])
                target_user = get_user(w_dict["user_id"])
                if target_user:
                    target_user["balance"] = target_user.get("balance", 0.0) + refund_amt
                    save_user(target_user)
                    add_log(w_dict["user_id"], f"إعادة رصيد سحب مرفوض #{w_id}", refund_amt)
                await notify_channel_withdrawal_status(context.bot, w_dict, "rejected")
                try:
                    await context.bot.send_message(chat_id=w_dict["user_id"], text=f"❌ **تم رفض طلب السحب (# {w_id}) وإعادة `{refund_amt:,.2f}` NPS لرصيدك.**", parse_mode="Markdown")
                except Exception:
                    pass
                await query.edit_message_text(f"❌ **تم رفض طلب السحب #{w_id} وإعادة الرصيد.**", parse_mode="Markdown")
                return

            if data.startswith("quick_add_"):
                target_id = int(data.replace("quick_add_", ""))
                u["step"] = "adm_input_add_bal"
                save_user(u)
                await query.edit_message_text(f"✍️ **أدخل المبلغ للاعب `{target_id}` (مثال: `{target_id} 100`):**", reply_markup=cancel_keyboard("adm_sec_users"))
                return

            if data.startswith("quick_sub_"):
                target_id = int(data.replace("quick_sub_", ""))
                u["step"] = "adm_input_sub_bal"
                save_user(u)
                await query.edit_message_text(f"✍️ **أدخل المبلغ للخصم من `{target_id}` (مثال: `{target_id} 50`):**", reply_markup=cancel_keyboard("adm_sec_users"))
                return

            if data.startswith("quick_ban_"):
                target_id = int(data.replace("quick_ban_", ""))
                t_user = get_user(target_id)
                if t_user:
                    t_user["is_banned"] = 1
                    save_user(t_user)
                await query.edit_message_text(f"🔴 تم حظر اللاعب `{target_id}`.", reply_markup=InlineKeyboardMarkup([[make_btn("إدارة اللاعبين والأرصدة", style="primary", callback_data="adm_sec_users")]]))
                return

            if data.startswith("quick_unban_"):
                target_id = int(data.replace("quick_unban_", ""))
                t_user = get_user(target_id)
                if t_user:
                    t_user["is_banned"] = 0
                    save_user(t_user)
                await query.edit_message_text(f"🟢 تم فك حظر اللاعب `{target_id}`.", reply_markup=InlineKeyboardMarkup([[make_btn("إدارة اللاعبين والأرصدة", style="primary", callback_data="adm_sec_users")]]))
                return

            if data == "adm_active_referrals":
                rep = calculate_active_referral_payouts()
                dist_days = get_setting("active_ref_dist_days", "5")
                txt = (
                    f"📊 **ملخص الإحالات النشطة والمستحقات:**\n"
                    f"✨ ─────────────────── ✨\n"
                    f"🟢 **إجمالي الإحالات النشطة:** `{rep['total_active_refs']}`\n"
                    f"📈 **نسبة الأرباح الحالية:** `{rep['profit_pct']}%` (كل `{dist_days}` أيام)\n"
                    f"👥 **عدد المستحقين للدفع:** `{rep['eligible_count']}`\n"
                    f"🚫 **غير المؤهلين (السحب >= الحرق):** `{rep['ineligible_count']}`\n"
                    f"💰 **المبلغ المستحق للدفع:** `{rep['total_due_amount']:,.2f}` NPS\n"
                    f"✨ ─────────────────── ✨\n"
                )
                if rep["eligible"]:
                    txt += "\n**أبرز المستحقين:**\n"
                    for it in rep["eligible"][:10]:
                        txt += f"👤 {it['full_name']} (`{it['user_id']}`) | نشطة: `{it['active_count']}` | مستحق: `{it['due']:,.2f}` NPS\n"
                kb = InlineKeyboardMarkup([
                    [make_btn("توزيع الأرباح الآن وإرسال الإشعارات", style="success", callback_data="adm_distribute_ref_now")],
                    [make_btn("صرف مستحقات إحالة يدوي", style="primary", callback_data="adm_pay_ref_due")],
                    [make_btn("تعديل النسبة / المدة", style="primary", callback_data="adm_sec_prices")],
                    [make_btn("إدارة اللاعبين والأرصدة", style="danger", callback_data="adm_sec_users")]
                ])
                await query.edit_message_text(txt, parse_mode="Markdown", reply_markup=kb)
                return

            if data == "adm_distribute_ref_now":
                await query.edit_message_text("⏳ **جاري توزيع أرباح الإحالة النشطة وإرسال الإشعارات للعملاء...**", parse_mode="Markdown")
                await distribute_active_referral_profits(context.bot, admin_notify_id=user.id)
                return

            if data == "adm_pay_ref_due":
                u["step"] = "adm_input_ref_payout"
                save_user(u)
                await query.edit_message_text("✍️ **أدخل معرف العميل والمبلغ (مثال: `7255100997 500`):**", reply_markup=cancel_keyboard("adm_active_referrals"))
                return

            if data == "adm_grant_spins_menu":
                kb = InlineKeyboardMarkup([
                    [make_btn("منح لفات لجميع اللاعبين", style="success", callback_data="adm_grant_spins_all")],
                    [make_btn("منح لفات للاعب معين", style="primary", callback_data="adm_grant_spins_user")],
                    [make_btn("خوارزمية العجلة والحظ", style="danger", callback_data="adm_sec_wheel")]
                ])
                await query.edit_message_text("🎰 **منح اللفات المجانية الفعلية:**", reply_markup=kb)
                return

            if data == "adm_grant_spins_all":
                u["step"] = "adm_input_grant_spins_all"
                save_user(u)
                await query.edit_message_text("✍️ **أدخل عدد اللفات لجميع اللاعبين:**", reply_markup=cancel_keyboard("adm_sec_wheel"))
                return

            if data == "adm_grant_spins_user":
                u["step"] = "adm_input_grant_spins_user"
                save_user(u)
                await query.edit_message_text("✍️ **أدخل معرف العميل وعدد اللفات (مثال: `7255100997 5`):**", reply_markup=cancel_keyboard("adm_sec_wheel"))
                return

            if data == "adm_channels_menu":
                chans = get_cached_channels()
                txt = "📢 **قنوات الاشتراك الإجباري الحالية:**\n"
                kb = []
                for ch in chans:
                    txt += f"🔹 **{ch['channel_title']}** (`{ch['channel_id']}`)\n"
                    kb.append([make_btn(f"حذف {ch['channel_title']}", style="danger", callback_data=f"adm_del_ch_{ch['channel_id']}")])
                kb.append([make_btn("إضافة قناة إجبارية جديدة", style="success", callback_data="adm_add_channel")])
                kb.append([make_btn("إدارة قنوات البوت", style="danger", callback_data="adm_sec_channels")])
                await query.edit_message_text(txt, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))
                return

            if data == "adm_add_channel":
                u["step"] = "adm_input_add_channel"
                save_user(u)
                await query.edit_message_text("✍️ **أرسل رابط القناة أو حوّل منشوراً منها هنا:**", parse_mode="Markdown", reply_markup=cancel_keyboard("adm_channels_menu"))
                return

            if data.startswith("adm_del_ch_"):
                ch_id = data.replace("adm_del_ch_", "")
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("DELETE FROM channels WHERE channel_id = ?", (ch_id,))
                conn.commit()
                conn.close()
                invalidate_channels_cache()
                sync_table_to_neon("channels")
                await query.edit_message_text(f"✅ تم حذف القناة `{ch_id}`.", reply_markup=InlineKeyboardMarkup([[make_btn("قنوات الاشتراك الإجباري", style="primary", callback_data="adm_channels_menu")]]))
                return

            if data == "adm_dep_methods":
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM deposit_methods")
                methods = cursor.fetchall()
                conn.close()
                txt = "💳 **وسائل الشحن الحالية:**\n"
                kb = []
                for m in methods:
                    txt += f"💳 **{m['method_name']}** (`{m['account_details']}`)\n"
                    kb.append([make_btn(f"تعديل {m['method_name']}", style="primary", callback_data=f"adm_edit_dep_m_{m['id']}"), make_btn("حذف", style="danger", callback_data=f"adm_del_dep_m_{m['id']}")])
                kb.append([make_btn("إضافة وسيلة شحن جديدة", style="success", callback_data="adm_add_dep_meth")])
                kb.append([make_btn("الشحن والسحب والطلبات", style="danger", callback_data="adm_sec_finance")])
                await query.edit_message_text(txt, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))
                return

            if data == "adm_add_dep_meth":
                u["step"] = "adm_input_add_dep_meth"
                save_user(u)
                await query.edit_message_text("✍️ **أدخل بالصيغة:** `الاسم | التفاصيل`", parse_mode="Markdown", reply_markup=cancel_keyboard("adm_dep_methods"))
                return

            if data.startswith("adm_edit_dep_m_"):
                m_id = data.replace("adm_edit_dep_m_", "")
                u["step"] = f"adm_edit_dep_acc_{m_id}"
                save_user(u)
                await query.edit_message_text(f"✍️ **أدخل التفاصيل الجديدة لوسيلة #{m_id}:**", reply_markup=cancel_keyboard("adm_dep_methods"))
                return

            if data.startswith("adm_del_dep_m_"):
                m_id = data.replace("adm_del_dep_m_", "")
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("DELETE FROM deposit_methods WHERE id = ?", (m_id,))
                conn.commit()
                conn.close()
                sync_table_to_neon("deposit_methods")
                await query.edit_message_text(f"✅ تم حذف وسيلة #{m_id}.", reply_markup=InlineKeyboardMarkup([[make_btn("إدارة حسابات ووسائل الشحن", style="primary", callback_data="adm_dep_methods")]]))
                return

            if data == "adm_deposits":
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM deposits WHERE status = 'pending' ORDER BY id DESC LIMIT 10")
                deps = cursor.fetchall()
                conn.close()
                if not deps:
                    await query.edit_message_text("📥 **لا توجد طلبات شحن معلقة.**", reply_markup=InlineKeyboardMarkup([[make_btn("الشحن والسحب والطلبات", style="danger", callback_data="adm_sec_finance")]]))
                else:
                    txt = "📥 **طلبات الشحن المعلقة:**\n"
                    kb = []
                    for d in deps:
                        txt += f"#{d['id']} | `{d['user_id']}` | `{d['amount']}` NPS\n"
                        kb.append([make_btn(f"قبول #{d['id']}", style="success", callback_data=f"app_dep_{d['id']}"), make_btn(f"رفض #{d['id']}", style="danger", callback_data=f"rej_dep_{d['id']}")])
                    kb.append([make_btn("الشحن والسحب والطلبات", style="danger", callback_data="adm_sec_finance")])
                    await query.edit_message_text(txt, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))
                return

            if data == "adm_withdraws":
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM withdrawals WHERE status = 'pending' ORDER BY id DESC LIMIT 10")
                ws = cursor.fetchall()
                conn.close()
                if not ws:
                    await query.edit_message_text("💸 **لا توجد طلبات سحب معلقة.**", reply_markup=InlineKeyboardMarkup([[make_btn("الشحن والسحب والطلبات", style="danger", callback_data="adm_sec_finance")]]))
                else:
                    txt = "💸 **طلبات السحب المعلقة:**\n"
                    kb = []
                    for w in ws:
                        txt += f"#{w['id']} | `{w['user_id']}` | `{w['amount']}` NPS\n"
                        kb.append([make_btn(f"موافقة #{w['id']}", style="success", callback_data=f"app_w_{w['id']}"), make_btn(f"رفض #{w['id']}", style="danger", callback_data=f"rej_w_{w['id']}")])
                    kb.append([make_btn("الشحن والسحب والطلبات", style="danger", callback_data="adm_sec_finance")])
                    await query.edit_message_text(txt, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))
                return

            if data == "adm_offers_menu":
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM offers")
                offs = cursor.fetchall()
                conn.close()
                txt = "🎁 **العروض الحالية:**\n"
                kb = []
                for o in offs:
                    txt += f"📌 **{o['title']}**\n"
                    kb.append([make_btn(f"حذف {o['title']}", style="danger", callback_data=f"adm_del_offer_{o['id']}")])
                kb.append([make_btn("إضافة عرض جديد", style="success", callback_data="adm_add_offer")])
                kb.append([make_btn("الأكواد والهدايا والعروض", style="danger", callback_data="adm_sec_codes")])
                await query.edit_message_text(txt, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))
                return

            if data == "adm_add_offer":
                u["step"] = "adm_input_add_offer"
                save_user(u)
                await query.edit_message_text("✍️ **أدخل العرض بالصيغة:** `العنوان | الوصف | الرابط`", parse_mode="Markdown", reply_markup=cancel_keyboard("adm_offers_menu"))
                return

            if data.startswith("adm_del_offer_"):
                off_id = data.replace("adm_del_offer_", "")
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("DELETE FROM offers WHERE id = ?", (off_id,))
                conn.commit()
                conn.close()
                sync_table_to_neon("offers")
                await query.edit_message_text(f"✅ تم حذف العرض #{off_id}.", reply_markup=InlineKeyboardMarkup([[make_btn("إدارة العروض الحالية", style="primary", callback_data="adm_offers_menu")]]))
                return

            if data == "adm_code_restrictions":
                kb = InlineKeyboardMarkup([[make_btn("إلغاء جميع التقييدات", style="success", callback_data="adm_reset_code_restrictions")], [make_btn("الأكواد والهدايا والعروض", style="danger", callback_data="adm_sec_codes")]])
                await query.edit_message_text("🔓 **إلغاء تقييدات الأكواد الزمنية:**", reply_markup=kb)
                return

            if data == "adm_reset_code_restrictions":
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("DELETE FROM code_restrictions")
                conn.commit()
                conn.close()
                await query.edit_message_text("✅ **تم إلغاء التقييد الزمني للجميع.**", reply_markup=InlineKeyboardMarkup([[make_btn("الأكواد والهدايا والعروض", style="danger", callback_data="adm_sec_codes")]]))
                return

            if data == "adm_active_codes":
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("SELECT * FROM gift_codes")
                codes = cursor.fetchall()
                conn.close()
                txt = "🎟️ **الأكواد النشطة:**\n" if codes else "🎟️ **لا توجد أكواد نشطة.**"
                kb = [[make_btn(f"إلغاء {c['code']}", style="danger", callback_data=f"adm_del_code_{c['code']}")] for c in codes]
                kb.append([make_btn("إلغاء كود يدوياً", style="danger", callback_data="adm_del_code_manual")])
                kb.append([make_btn("الأكواد والهدايا والعروض", style="danger", callback_data="adm_sec_codes")])
                await query.edit_message_text(txt, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(kb))
                return

            if data.startswith("adm_del_code_") and data != "adm_del_code_manual":
                c_code = data.replace("adm_del_code_", "")
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("DELETE FROM gift_codes WHERE code = ?", (c_code,))
                conn.commit()
                conn.close()
                sync_table_to_neon("gift_codes")
                await query.edit_message_text(f"✅ تم إلغاء الكود `{c_code}`.", reply_markup=InlineKeyboardMarkup([[make_btn("الأكواد النشطة وإلغاء كود", style="primary", callback_data="adm_active_codes")]]))
                return

            if data == "adm_del_code_manual":
                u["step"] = "adm_input_del_code_manual"
                save_user(u)
                await query.edit_message_text("✍️ **أدخل رمز الكود لحذفه:**", reply_markup=cancel_keyboard("adm_active_codes"))
                return

            if data == "adm_set_dep_bonus":
                u["step"] = "adm_input_dep_bonus"
                save_user(u)
                await query.edit_message_text("✍️ **أدخل نسبة بونص الشحن الجديدة:**", parse_mode="Markdown", reply_markup=cancel_keyboard("adm_sec_prices"))
                return

            if data == "adm_set_w_commission":
                u["step"] = "adm_input_w_commission"
                save_user(u)
                await query.edit_message_text("✍️ **أدخل نسبة عمولة السحب الجديدة:**", parse_mode="Markdown", reply_markup=cancel_keyboard("adm_sec_prices"))
                return

            if data == "adm_set_min_dep":
                u["step"] = "adm_input_min_dep"
                save_user(u)
                await query.edit_message_text("✍️ **أدخل حد الشحن الأدنى الجديد:**", parse_mode="Markdown", reply_markup=cancel_keyboard("adm_sec_prices"))
                return

            if data == "adm_set_min_w":
                u["step"] = "adm_input_min_w"
                save_user(u)
                await query.edit_message_text("✍️ **أدخل حد السحب الأدنى الجديد:**", parse_mode="Markdown", reply_markup=cancel_keyboard("adm_sec_prices"))
                return

            if data == "adm_add_bal":
                u["step"] = "adm_input_add_bal"
                save_user(u)
                await query.edit_message_text("✍️ **أدخل ID العميل والمبلغ (مثال: `7255100997 100`):**", parse_mode="Markdown", reply_markup=cancel_keyboard("adm_sec_users"))
                return

            if data == "adm_sub_bal":
                u["step"] = "adm_input_sub_bal"
                save_user(u)
                await query.edit_message_text("✍️ **أدخل ID العميل والمبلغ للخصم (مثال: `7255100997 50`):**", parse_mode="Markdown", reply_markup=cancel_keyboard("adm_sec_users"))
                return

            if data == "adm_reset_all_bal_confirm":
                kb = InlineKeyboardMarkup([
                    [make_btn("نعم، تصفير جميع الأرصدة إلى 50 ليرة", style="danger", callback_data="adm_reset_all_bal_execute")],
                    [make_btn("إلغاء والعودة", style="primary", callback_data="adm_sec_users")]
                ])
                await query.edit_message_text(
                    "⚠️ **تحذير خطير!**\n\nهل أنت متأكد من تصفير **كامل أرصدة جميع اللاعبين** وإرجاعها جميعاً إلى **`50.00` ليرة (NPS)**؟\nلا يمكن التراجع عن هذه العملية بعد تنفيذها.",
                    parse_mode="Markdown",
                    reply_markup=kb
                )
                return

            if data == "adm_reset_all_bal_execute":
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("UPDATE users SET balance = 50.0, updated_at = CURRENT_TIMESTAMP")
                updated_count = cursor.rowcount
                conn.commit()
                conn.close()
                if USE_NEON:
                    def _sync_reset_all():
                        try:
                            nconn = get_neon_conn()
                            if nconn:
                                ncur = nconn.cursor()
                                ncur.execute("UPDATE users_sync SET balance = 50.0, updated_at = CURRENT_TIMESTAMP")
                                nconn.commit()
                                ncur.close()
                                nconn.close()
                        except Exception as ne:
                            logger.warning(f"Neon reset all balances sync failed: {ne}")
                    threading.Thread(target=_sync_reset_all, daemon=True).start()
                add_log(user.id, f"تصفير كامل أرصدة اللاعبين إلى 50 ليرة ({updated_count} لاعب)", 50.0)
                await query.edit_message_text(
                    f"✅ **تم تصفير كامل أرصدة اللاعبين بنجاح!**\n👥 **عدد الحسابات المحدثة:** `{updated_count}` لاعب\n💰 **الرصيد الجديد لكل لاعب:** `50.00` ليرة (NPS)",
                    parse_mode="Markdown",
                    reply_markup=InlineKeyboardMarkup([[make_btn("إدارة اللاعبين والأرصدة", style="primary", callback_data="adm_sec_users")]])
                )
                return

            if data == "adm_batch_codes":
                u["step"] = "adm_input_batch_codes"
                save_user(u)
                await query.edit_message_text("✍️ **أدخل:** `العدد المبلغ الاستخدامات`", parse_mode="Markdown", reply_markup=cancel_keyboard("adm_sec_codes"))
                return

            if data == "adm_make_gift":
                u["step"] = "adm_input_make_gift"
                save_user(u)
                await query.edit_message_text("✍️ **أدخل:** `الكود المبلغ الاستخدامات`", parse_mode="Markdown", reply_markup=cancel_keyboard("adm_sec_codes"))
                return

            if data == "adm_user_info":
                u["step"] = "adm_input_user_info"
                save_user(u)
                await query.edit_message_text("✍️ **أدخل معرف ID العميل:**", reply_markup=cancel_keyboard("adm_sec_users"))
                return

            if data == "adm_players_log":
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("SELECT full_name, user_id, games_played, total_spent, balance FROM users ORDER BY games_played DESC LIMIT 10")
                top_players = cursor.fetchall()
                conn.close()
                txt = "🏆 **أبرز اللاعبين:**\n"
                for p in top_players:
                    txt += f"👤 {p['full_name']} (`{p['user_id']}`) | لعب: `{p['games_played']}` | رصيد: `{p['balance']:,.2f}`\n"
                await query.edit_message_text(txt, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup([[make_btn("إدارة اللاعبين والأرصدة", style="danger", callback_data="adm_sec_users")]]))
                return

            if data == "adm_list_admins":
                adms = get_admin_ids()
                txt = "👮 **قائمة الأدمنية:**\n" + "\n".join([f"👑 `{a}`" for a in adms])
                kb = InlineKeyboardMarkup([[make_btn("إضافة أدمن", style="success", callback_data="adm_add_admin"), make_btn("إزالة أدمن", style="danger", callback_data="adm_del_admin")], [make_btn("الإحصائيات والأدمنية", style="danger", callback_data="adm_sec_system")]])
                await query.edit_message_text(txt, parse_mode="Markdown", reply_markup=kb)
                return

            if data == "adm_stats":
                conn = get_db()
                cursor = conn.cursor()
                cursor.execute("SELECT COUNT(*), SUM(balance), SUM(games_played), SUM(total_spent) FROM users")
                total_users, total_bal, total_games, total_spent = cursor.fetchone()
                cursor.execute("SELECT SUM(amount) FROM deposits WHERE status = 'approved'")
                approved_deps = cursor.fetchone()[0] or 0.0
                cursor.execute("SELECT SUM(amount) FROM withdrawals WHERE status = 'approved'")
                approved_ws = cursor.fetchone()[0] or 0.0
                conn.close()
                txt = (
                    f"📊 **الإحصائيات الشاملة:**\n"
                    f"👥 اللاعبين: `{total_users or 0}`\n"
                    f"💰 الأرصدة: `{total_bal or 0.0:,.2f}` NPS\n"
                    f"📥 الشحن المقبول: `{approved_deps:,.2f}` NPS\n"
                    f"💸 السحب المقبول: `{approved_ws:,.2f}` NPS\n"
                    f"🎮 الألعاب: `{total_games or 0}`\n"
                    f"💵 الإنفاق: `{total_spent or 0.0:,.2f}` NPS"
                )
                await query.edit_message_text(txt, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup([[make_btn("الإحصائيات والأدمنية", style="danger", callback_data="adm_sec_system")]]))
                return

            if data == "adm_ban":
                u["step"] = "adm_input_ban_id"
                save_user(u)
                await query.edit_message_text("✍️ **أدخل ID العميل لحذره:**", reply_markup=cancel_keyboard("adm_sec_users"))
                return

            if data == "adm_unban":
                u["step"] = "adm_input_unban_id"
                save_user(u)
                await query.edit_message_text("✍️ **أدخل ID العميل لفك حظره:**", reply_markup=cancel_keyboard("adm_sec_users"))
                return

            if data == "adm_bc_txt":
                u["step"] = "adm_input_bc_txt"
                save_user(u)
                await query.edit_message_text("✍️ **أرسل النص المراد إذاعته:**", reply_markup=cancel_keyboard("adm_sec_broadcast"))
                return

            if data == "adm_bc_img":
                u["step"] = "adm_input_bc_img"
                save_user(u)
                await query.edit_message_text("🖼️ **أرسل الصورة مع الوصف للإذاعة:**", reply_markup=cancel_keyboard("adm_sec_broadcast"))
                return

            if data == "adm_pm_txt":
                u["step"] = "adm_input_pm_txt"
                save_user(u)
                await query.edit_message_text("✍️ **أدخل:** `ID_العميل | النص`", parse_mode="Markdown", reply_markup=cancel_keyboard("adm_sec_broadcast"))
                return

            if data == "adm_add_admin":
                u["step"] = "adm_input_add_admin"
                save_user(u)
                await query.edit_message_text("✍️ **أدخل ID المستخدم لمنحه صلاحيات الأدمن:**", reply_markup=cancel_keyboard("adm_sec_system"))
                return

            if data == "adm_del_admin":
                u["step"] = "adm_input_del_admin"
                save_user(u)
                await query.edit_message_text("✍️ **أدخل ID المستخدم لسحب صلاحياته:**", reply_markup=cancel_keyboard("adm_sec_system"))
                return

    except Exception as e:
        logger.error(f"Error in handle_callback_query: {e}")

# ----------------------------------------------------
# 18. نقطة التشغيل الرئيسية (مع قفل النسخة الواحدة ومسح الجلسات السابقة وتنظيف الذاكرة)
# ----------------------------------------------------
async def _post_init(application: Application):
    try:
        await application.bot.delete_webhook(drop_pending_updates=True)
        logger.info("Cleared old webhook and pending updates.")
    except Exception as e:
        logger.warning(f"delete_webhook warning: {e}")
    asyncio.create_task(daily_memory_cleanup_task())
    asyncio.create_task(auto_ref_distribution_task(application))


def ensure_verify_device_page():
    """إنشاء صفحة التحقق من الهاتف تلقائياً داخل مجلد games لتعمل عبر مسار app.py الموجود (/play/verify_device) بدون تعديل app.py."""
    try:
        os.makedirs("games", exist_ok=True)
        html_path = os.path.join("games", "verify_device.html")
        html_content = """<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
<title>التحقق من الهاتف - Golden Games</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; font-family: system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif; }
  body {
    background: linear-gradient(135deg, #0f172a 0%, #1e293b 100%);
    color: #f8fafc;
    min-height: 100vh;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 20px;
  }
  .card {
    background: rgba(30, 41, 59, 0.95);
    border: 1px solid rgba(250, 204, 21, 0.35);
    border-radius: 20px;
    padding: 28px 22px;
    width: 100%;
    max-width: 400px;
    text-align: center;
    box-shadow: 0 20px 40px rgba(0,0,0,0.45);
  }
  .icon { font-size: 52px; margin-bottom: 12px; }
  h1 { font-size: 20px; color: #facc15; margin-bottom: 10px; }
  p { font-size: 14px; color: #cbd5e1; line-height: 1.6; margin-bottom: 20px; }
  .status {
    padding: 12px;
    border-radius: 12px;
    background: rgba(15, 23, 42, 0.7);
    font-size: 14px;
    margin-bottom: 18px;
    border: 1px solid rgba(148, 163, 184, 0.2);
  }
  .status.ok { border-color: #22c55e; color: #4ade80; }
  .status.err { border-color: #ef4444; color: #f87171; }
  .spinner {
    width: 32px; height: 32px;
    border: 3px solid rgba(250, 204, 21, 0.2);
    border-top-color: #facc15;
    border-radius: 50%;
    animation: spin 0.9s linear infinite;
    margin: 0 auto 12px;
  }
  @keyframes spin { to { transform: rotate(360deg); } }
  button {
    width: 100%;
    padding: 13px;
    border: none;
    border-radius: 12px;
    font-size: 15px;
    font-weight: 700;
    cursor: pointer;
    background: linear-gradient(90deg, #eab308, #f59e0b);
    color: #0f172a;
    margin-top: 8px;
  }
  button.sec {
    background: #334155;
    color: #f8fafc;
  }
</style>
</head>
<body>
<div class="card">
  <div class="icon">🛡️</div>
  <h1>التحقق من الهاتف</h1>
  <p>جاري فحص بصمة الجهاز والموقع الجغرافي للتأكد من عدم وجود VPN وأن الدخول من داخل سوريا.</p>
  <div id="box" class="status">
    <div class="spinner"></div>
    <div id="msg">جاري الفحص...</div>
  </div>
  <button id="btnRetry" style="display:none;" onclick="runVerify()">إعادة المحاولة</button>
  <button id="btnSend" style="display:none;" onclick="finishAndClose()">تأكيد وإغلاق</button>
</div>
<script>
const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
if (tg) { tg.ready(); tg.expand(); }

let lastPayload = null;

function getStableDeviceId() {
  try {
    let saved = localStorage.getItem('gg_device_id');
    if (saved && saved.length > 6) return saved;
  } catch (e) {}
  const raw = [
    navigator.userAgent || '',
    navigator.language || '',
    screen.width + 'x' + screen.height + 'x' + screen.colorDepth,
    navigator.hardwareConcurrency || '',
    navigator.platform || '',
    Intl.DateTimeFormat().resolvedOptions().timeZone || ''
  ].join('|');
  let h1 = 0xdeadbeef ^ raw.length, h2 = 0x41c6ce57 ^ raw.length;
  for (let i = 0; i < raw.length; i++) {
    const ch = raw.charCodeAt(i);
    h1 = Math.imul(h1 ^ ch, 2654435761);
    h2 = Math.imul(h2 ^ ch, 1597334677);
  }
  h1 = Math.imul(h1 ^ (h1 >>> 16), 2246822507) ^ Math.imul(h2 ^ (h2 >>> 13), 3266489909);
  h2 = Math.imul(h2 ^ (h2 >>> 16), 2246822507) ^ Math.imul(h1 ^ (h1 >>> 13), 3266489909);
  const id = 'DEV-' + (4294967296 * (2097151 & h2) + (h1 >>> 0)).toString(16).toUpperCase();
  try { localStorage.setItem('gg_device_id', id); } catch (e) {}
  return id;
}

async function fetchIpInfo() {
  const apis = [
    async () => {
      const r = await fetch('https://ipapi.co/json/', { cache: 'no-store' });
      const d = await r.json();
      return { ip: d.ip || 'unknown', country: (d.country_code || '').toUpperCase(), city: d.city || d.region || '' };
    },
    async () => {
      const r = await fetch('https://ipwho.is/', { cache: 'no-store' });
      const d = await r.json();
      return { ip: d.ip || 'unknown', country: (d.country_code || '').toUpperCase(), city: d.city || d.region || '' };
    }
  ];
  for (const fn of apis) {
    try {
      const res = await fn();
      if (res && res.ip && res.ip !== 'unknown') return res;
    } catch (e) {}
  }
  return { ip: 'unknown', country: 'SY', city: '' };
}

function sendPayload(payload) {
  lastPayload = payload;
  if (tg && typeof tg.sendData === 'function') {
    try {
      tg.sendData(JSON.stringify(payload));
      return true;
    } catch (e) {}
  }
  return false;
}

function finishAndClose() {
  if (lastPayload) sendPayload(lastPayload);
  if (tg) tg.close();
}

async function runVerify() {
  const box = document.getElementById('box');
  const btnRetry = document.getElementById('btnRetry');
  const btnSend = document.getElementById('btnSend');
  box.className = 'status';
  box.innerHTML = '<div class="spinner"></div><div>جاري فحص الجهاز والموقع...</div>';
  btnRetry.style.display = 'none';
  btnSend.style.display = 'none';

  const device_id = getStableDeviceId();
  const info = await fetchIpInfo();
  const country = (info.country || '').toUpperCase();
  const is_vpn = Boolean(info.is_vpn);
  const is_outside_syria = Boolean(country && country !== 'SY' && country !== 'SYRIA');

  const urlParams = new URLSearchParams(window.location.search);
  const uid = (tg && tg.initDataUnsafe && tg.initDataUnsafe.user && tg.initDataUnsafe.user.id) || urlParams.get('uid') || '';
  const tgUser = (tg && tg.initDataUnsafe && tg.initDataUnsafe.user) || {};
  const full_name = [tgUser.first_name || '', tgUser.last_name || ''].join(' ').trim() || 'لاعب';
  const username = tgUser.username || '';

  try {
    const resp = await fetch('/api/device/verify', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        user_id: uid,
        full_name,
        username,
        device_id,
        ip: info.ip,
        country: country || 'SY',
        city: info.city || '',
        is_vpn: is_vpn
      })
    });
    const resJson = await resp.json();

    if (resJson.reason === 'vpn' || is_vpn) {
      box.className = 'status err';
      box.innerHTML = '🚫 طفي التطبيق وارجع عيد';
      btnRetry.style.display = 'block';
      return;
    }
    if (resJson.reason === 'outside_syria' || is_outside_syria) {
      box.className = 'status err';
      box.innerHTML = '🚫 هذا البوت مخصص للسوريين فقط';
      btnRetry.style.display = 'block';
      return;
    }
    if (resJson.reason === 'duplicate') {
      box.className = 'status err';
      box.innerHTML = '🚫 مابصير تاخد حسابين من نفس الجوال، لكل جوال حساب';
      return;
    }
    if (resJson.success) {
      box.className = 'status ok';
      box.innerHTML = '✅ تم التحقق بنجاح! جاري الانتقال للخطوة الثانية...';
      sendPayload({
        type: 'device_verify',
        device_id,
        ip: info.ip,
        country: country || 'SY',
        city: info.city || '',
        is_vpn: false
      });
      setTimeout(() => { if (tg) tg.close(); }, 900);
      return;
    }
  } catch (e) {}

  if (is_vpn) {
    box.className = 'status err';
    box.innerHTML = '🚫 طفي التطبيق وارجع عيد';
    btnRetry.style.display = 'block';
  } else if (is_outside_syria) {
    box.className = 'status err';
    box.innerHTML = '🚫 هذا البوت مخصص للسوريين فقط';
    btnRetry.style.display = 'block';
  } else {
    box.className = 'status ok';
    box.innerHTML = '✅ تم التحقق بنجاح! جاري الانتقال للخطوة الثانية...';
    sendPayload({ type: 'device_verify', device_id, ip: info.ip, country: country || 'SY', city: info.city || '', is_vpn: false });
    setTimeout(() => { if (tg) tg.close(); }, 900);
  }
}

runVerify();
</script>
</body>
</html>
"""
        with open(html_path, "w", encoding="utf-8") as f:
            f.write(html_content)
        logger.info(f"Ensured device verification page at {html_path}")
    except Exception as e:
        logger.warning(f"Failed creating verify_device.html: {e}")

def run_bot():
    global bot_loop, tg_app
    ensure_verify_device_page()
    if not acquire_single_instance_lock():
        return
    try:
        bot_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(bot_loop)

        tg_app = (
            Application.builder()
            .token(BOT_TOKEN)
            .concurrent_updates(True)
            .post_init(_post_init)
            .build()
        )
        tg_app.add_handler(CommandHandler("start", start_command))
        tg_app.add_handler(CallbackQueryHandler(handle_callback_query))
        tg_app.add_handler(MessageHandler(filters.CONTACT, handle_contact))
        tg_app.add_handler(MessageHandler(filters.StatusUpdate.WEB_APP_DATA, handle_webapp_data))
        tg_app.add_handler(MessageHandler(filters.PHOTO, handle_photo_messages))
        tg_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_messages))
        tg_app.add_handler(MessageHandler(filters.FORWARDED & ~filters.TEXT & ~filters.PHOTO, handle_text_messages))

        logger.info("Starting Optimized Golden Games Bot (Single Instance + Daily Cleanup + Neon Sync + Device Verify)...")
        tg_app.run_polling(drop_pending_updates=True)
    except Exception as e:
        logger.error(f"Bot error: {e}")

if __name__ == "__main__":
    run_bot()
