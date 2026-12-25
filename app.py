import os
import gc
import glob
import json
import sqlite3
import random
import threading
import logging
import fcntl
import atexit
import urllib.request as _urllib_request
from flask import Flask, render_template, request, jsonify, send_from_directory, make_response

app = Flask(__name__, static_folder="static", template_folder="templates")

DB_FILE = os.getenv("DB_FILE", "database.db")
GAMES_DIR = os.getenv("GAMES_DIR", "games")
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DEFAULT_ADMIN_ID = int(os.getenv("ADMIN_ID", "7255100997"))
ADMIN_API_KEY = os.getenv("ADMIN_API_KEY", "").strip()
LOCK_FILE = os.getenv("APP_LOCK_FILE", "/tmp/goldengame_app.lock")

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# قفل لمنع تشغيل نسختين من app.py في نفس الوقت
_lock_fd = None

def acquire_single_instance_lock():
    global _lock_fd
    try:
        _lock_fd = open(LOCK_FILE, "w")
        fcntl.flock(_lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        _lock_fd.write(str(os.getpid()))
        _lock_fd.flush()
        atexit.register(release_single_instance_lock)
        return True
    except (IOError, OSError):
        logger.warning("⚠️ نسخة أخرى من app.py تعمل بالفعل — تم إيقاف تشغيل النسخة المكررة.")
        return False

def release_single_instance_lock():
    global _lock_fd
    if _lock_fd:
        try:
            fcntl.flock(_lock_fd.fileno(), fcntl.LOCK_UN)
            _lock_fd.close()
        except Exception:
            pass
        _lock_fd = None

WHEEL_KEYS = [
    "wheel_prob_luck", "wheel_prob_5", "wheel_prob_10", "wheel_prob_15",
    "wheel_prob_try_again", "wheel_prob_25", "wheel_prob_50", "wheel_prob_100",
    "wheel_prob_250", "wheel_prob_dep_bonus_20", "wheel_prob_500", "wheel_prob_1000",
]
WHEEL_DEFAULTS = {
    "wheel_prob_luck": 35.0,
    "wheel_prob_5": 20.0,
    "wheel_prob_10": 15.0,
    "wheel_prob_15": 10.0,
    "wheel_prob_try_again": 10.0,
    "wheel_prob_25": 5.0,
    "wheel_prob_50": 3.0,
    "wheel_prob_100": 1.3,
    "wheel_prob_250": 0.5,
    "wheel_prob_dep_bonus_20": 0.15,
    "wheel_prob_500": 0.04,
    "wheel_prob_1000": 0.01,
}

# ----------------------------------------------------
# CORS & Headers
# ----------------------------------------------------
@app.after_request
def add_cors_and_headers(response):
    origin = request.headers.get("Origin", "*")
    response.headers["Access-Control-Allow-Origin"] = origin if origin else "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, X-Admin-Key"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    if request.path.startswith("/games/") or request.path.startswith("/static/"):
        response.headers.setdefault("Cache-Control", "public, max-age=86400")
    return response

@app.route("/api/<path:subpath>", methods=["OPTIONS"])
def api_options(subpath):
    return make_response("", 204)

def _is_admin_authorized():
    if not ADMIN_API_KEY:
        return True
    provided = (
        request.headers.get("X-Admin-Key", "")
        or (request.json.get("admin_key", "") if request.is_json else "")
        or request.args.get("admin_key", "")
    )
    return provided == ADMIN_API_KEY

# ----------------------------------------------------
# 1. تهيئة قاعدة البيانات الموحدة وترقية الأعمدة بأمان
# ----------------------------------------------------
def get_db():
    conn = sqlite3.connect(DB_FILE, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn

def _ensure_column(cursor, table, column, definition):
    cursor.execute(f"PRAGMA table_info({table})")
    cols = {row[1] for row in cursor.fetchall()}
    if column not in cols:
        cursor.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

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
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    for col, defn in [
        ("username", "TEXT DEFAULT ''"),
        ("step", "TEXT DEFAULT 'start'"),
        ("is_verified", "INTEGER DEFAULT 0"),
        ("device_verified", "INTEGER DEFAULT 0"),
        ("device_override_approved", "INTEGER DEFAULT 0"),
        ("device_id", "TEXT"),
        ("device_ip", "TEXT"),
        ("device_country", "TEXT"),
        ("device_city", "TEXT"),
        ("referred_by", "INTEGER"),
        ("referral_rewarded", "INTEGER DEFAULT 0"),
    ]:
        _ensure_column(cursor, "users", col, defn)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS game_settings (
            game_id TEXT PRIMARY KEY,
            loss_rate REAL DEFAULT 60.0,
            normal_rate REAL DEFAULT 25.0,
            medium_rate REAL DEFAULT 10.0,
            high_rate REAL DEFAULT 4.5,
            mega_rate REAL DEFAULT 0.5,
            normal_max REAL DEFAULT 3.0,
            medium_max REAL DEFAULT 7.0,
            high_max REAL DEFAULT 25.0,
            mega_max REAL DEFAULT 100.0,
            profit_mode TEXT DEFAULT 'balanced'
        )
    """)

    for col, defn in [
        ("normal_max", "REAL DEFAULT 3.0"),
        ("medium_max", "REAL DEFAULT 7.0"),
        ("high_max", "REAL DEFAULT 25.0"),
        ("mega_max", "REAL DEFAULT 100.0"),
        ("profit_mode", "TEXT DEFAULT 'balanced'"),
    ]:
        _ensure_column(cursor, "game_settings", col, defn)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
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

    conn.commit()
    conn.close()

init_db()

# ----------------------------------------------------
# 1.1 تنظيف تلقائي لبيانات النقرات والسجلات المؤقتة (مع إبقاء الرصيد ومعلومات الجوال)
# ----------------------------------------------------
def cleanup_user_temp_logs(user_id=None, keep_recent_seconds=300):
    """
    يمسح سجلات اللعب والنقرات المؤقتة لتوفير الذاكرة وقاعدة البيانات.
    لا يمس جدول users (الرصيد، الجوال، اللفات، التحقق) ولا game_settings ولا settings.
    """
    try:
        conn = get_db()
        cursor = conn.cursor()
        if user_id:
            cursor.execute(
                "DELETE FROM logs WHERE user_id = ? AND (action LIKE 'لعب %' OR action LIKE 'دوران عجلة الحظ%')",
                (str(user_id),),
            )
        else:
            cursor.execute(
                "DELETE FROM logs WHERE (action LIKE 'لعب %' OR action LIKE 'دوران عجلة الحظ%') "
                "AND created_at <= datetime('now', ?)",
                (f"-{int(keep_recent_seconds)} seconds",),
            )
        conn.commit()
        conn.close()
    except Exception as e:
        logger.warning(f"Cleanup logs error: {e}")
    finally:
        gc.collect()

# ----------------------------------------------------
# 2. قراءة مجلد الألعاب ديناميكياً
# ----------------------------------------------------
def load_games():
    games = {}
    if not os.path.exists(GAMES_DIR):
        os.makedirs(GAMES_DIR, exist_ok=True)

    conn = get_db()
    cursor = conn.cursor()

    json_files = glob.glob(os.path.join(GAMES_DIR, "*.json")) + glob.glob(os.path.join(GAMES_DIR, "*", "*.json"))

    for filepath in json_files:
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                gdata = json.load(f)
                g_id = gdata.get("id")
                if not g_id:
                    continue

                cursor.execute("SELECT * FROM game_settings WHERE game_id = ?", (g_id,))
                row = cursor.fetchone()

                if row:
                    algo = {
                        "loss_rate": row["loss_rate"],
                        "normal_rate": row["normal_rate"],
                        "medium_rate": row["medium_rate"],
                        "high_rate": row["high_rate"],
                        "mega_rate": row["mega_rate"],
                        "normal_max": row["normal_max"] or 3.0,
                        "medium_max": row["medium_max"] or 7.0,
                        "high_max": row["high_max"] or 25.0,
                        "mega_max": row["mega_max"] or 100.0,
                        "profit_mode": row["profit_mode"] or "balanced",
                    }
                else:
                    default_algo = gdata.get("default_algo", {
                        "loss_rate": 60.0,
                        "normal_rate": 25.0,
                        "medium_rate": 10.0,
                        "high_rate": 4.5,
                        "mega_rate": 0.5,
                        "normal_max": 3.0,
                        "medium_max": 7.0,
                        "high_max": 25.0,
                        "mega_max": 100.0,
                        "profit_mode": "balanced",
                    })
                    cursor.execute("""
                        INSERT OR IGNORE INTO game_settings (
                            game_id, loss_rate, normal_rate, medium_rate, high_rate, mega_rate,
                            normal_max, medium_max, high_max, mega_max, profit_mode
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        g_id,
                        default_algo.get("loss_rate", 60.0),
                        default_algo.get("normal_rate", 25.0),
                        default_algo.get("medium_rate", 10.0),
                        default_algo.get("high_rate", 4.5),
                        default_algo.get("mega_rate", 0.5),
                        default_algo.get("normal_max", 3.0),
                        default_algo.get("medium_max", 7.0),
                        default_algo.get("high_max", 25.0),
                        default_algo.get("mega_max", 100.0),
                        default_algo.get("profit_mode", "balanced"),
                    ))
                    conn.commit()
                    algo = default_algo

                gdata["algo"] = algo
                games[g_id] = gdata
        except Exception as e:
            logger.error(f"خطأ في تحميل اللعبة {filepath}: {e}")

    conn.close()
    return games

# ----------------------------------------------------
# 3. الصفحات الرئيسية والـ Health Check
# ----------------------------------------------------
@app.route("/", methods=["GET", "HEAD"])
def index():
    index_file = os.path.join(app.template_folder, "index.html")
    if os.path.exists(index_file):
        try:
            return render_template("index.html")
        except Exception as e:
            logger.error(f"خطأ في عرض index.html: {e}")
    return "Web API is running!", 200

@app.route("/health", methods=["GET", "HEAD"])
@app.route("/ping", methods=["GET", "HEAD"])
def health_check():
    return jsonify({"status": "ok", "message": "Web API is running!"}), 200

@app.route("/games", methods=["GET", "HEAD"])
def games_page():
    games_file = os.path.join(app.template_folder, "games.html")
    if os.path.exists(games_file):
        return render_template("games.html")
    return "Games Page", 200

@app.route("/wheel", methods=["GET", "HEAD"])
def wheel_page():
    wheel_file = os.path.join(app.template_folder, "wheel.html")
    if os.path.exists(wheel_file):
        return render_template("wheel.html")
    return "Wheel Page", 200

@app.route("/play/<game_id>")
def play_live_game(game_id):
    subfolder_html = os.path.join(GAMES_DIR, game_id, "index.html")
    if os.path.exists(subfolder_html):
        return send_from_directory(os.path.join(GAMES_DIR, game_id), "index.html")
    standalone_html = os.path.join(GAMES_DIR, f"{game_id}.html")
    if os.path.exists(standalone_html):
        return send_from_directory(GAMES_DIR, f"{game_id}.html")
    return f"Game {game_id}", 200

@app.route("/games/<path:filename>")
def serve_game_files(filename):
    return send_from_directory(GAMES_DIR, filename)

# ----------------------------------------------------
# 4. APIs بيانات المستخدمين والألعاب
# ----------------------------------------------------
@app.route("/api/user/get", methods=["GET"])
def get_user():
    user_id = request.args.get("user_id") or request.args.get("telegram_id")
    if not user_id:
        return jsonify({"success": False, "message": "user_id مطلوب"}), 400

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT user_id, full_name, balance, free_spins FROM users WHERE user_id = ?", (user_id,))
    user = cursor.fetchone()

    if not user:
        cursor.execute(
            "INSERT INTO users (user_id, full_name, balance, free_spins) VALUES (?, ?, 0.0, 0)",
            (user_id, f"User_{user_id}"),
        )
        conn.commit()
        balance, free_spins, full_name = 0.0, 0, f"User_{user_id}"
    else:
        balance = float(user["balance"] or 0.0)
        free_spins = int(user["free_spins"] or 0)
        full_name = user["full_name"] or f"User_{user_id}"

    conn.close()
    return jsonify({
        "success": True,
        "user_id": int(user_id),
        "full_name": full_name,
        "balance": balance,
        "free_spins": free_spins,
    })

@app.route("/api/games", methods=["GET"])
def api_games():
    games = load_games()
    return jsonify({"success": True, "games": list(games.values())})

# مسار اختياري يمكن للواجهة الأمامية استدعاؤه عند خروج اللاعب لمسح نقراته فوراً
@app.route("/api/session/cleanup", methods=["POST"])
def api_session_cleanup():
    data = request.json or {}
    user_id = data.get("user_id") or data.get("telegram_id")
    cleanup_user_temp_logs(user_id=user_id)
    return jsonify({"success": True, "message": "تم تنظيف بيانات الجلسة المؤقتة بنجاح"})

# ----------------------------------------------------
# 5. محرك تشغيل اللعبة (تحكم أدق بالربح والسقوف + تنظيف تلقائي)
# ----------------------------------------------------
@app.route("/api/play", methods=["POST"])
def play_game():
    data = request.json or {}
    user_id = str(data.get("user_id") or data.get("telegram_id", ""))
    game_id = data.get("game_id", "")

    try:
        bet_amount = round(float(data.get("bet_amount", 0)), 2)
    except (ValueError, TypeError):
        return jsonify({"success": False, "message": "مبلغ الرهان غير صالح"}), 400

    if not user_id or not game_id or bet_amount <= 0:
        return jsonify({"success": False, "message": "بيانات غير صالحة"}), 400

    games = load_games()
    if game_id not in games:
        return jsonify({"success": False, "message": "اللعبة غير موجودة"}), 404

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,))
    user = cursor.fetchone()
    if not user:
        conn.close()
        return jsonify({"success": False, "message": "المستخدم غير موجود"}), 404

    current_balance = float(user["balance"] or 0.0)
    if current_balance < bet_amount:
        conn.close()
        return jsonify({"success": False, "message": "رصيدك غير كافٍ للعب"}), 400

    algo = games[game_id]["algo"]
    profit_mode = (algo.get("profit_mode") or "balanced").lower()

    loss_r = float(algo.get("loss_rate", 60.0))
    normal_r = float(algo.get("normal_rate", 25.0))
    medium_r = float(algo.get("medium_rate", 10.0))
    high_r = float(algo.get("high_rate", 4.5))
    mega_r = float(algo.get("mega_rate", 0.5))

    if profit_mode == "house_boost":
        loss_r += 10.0
        mega_r = max(0.0, mega_r * 0.5)
    elif profit_mode == "promo":
        loss_r = max(10.0, loss_r - 10.0)
        normal_r += 10.0

    tiers = ["loss", "normal", "medium", "high", "mega"]
    weights = [max(0.0, loss_r), max(0.0, normal_r), max(0.0, medium_r), max(0.0, high_r), max(0.0, mega_r)]
    if sum(weights) <= 0:
        weights = [100.0, 0.0, 0.0, 0.0, 0.0]

    chosen_tier = random.choices(tiers, weights=weights, k=1)[0]

    normal_max = max(1.1, float(algo.get("normal_max", 3.0)))
    medium_max = max(normal_max + 0.5, float(algo.get("medium_max", 7.0)))
    high_max = max(medium_max + 1.0, float(algo.get("high_max", 25.0)))
    mega_max = max(high_max + 5.0, float(algo.get("mega_max", 100.0)))

    if chosen_tier == "loss":
        multiplier = 0.0
        tier_label = "خسارة"
    elif chosen_tier == "normal":
        multiplier = round(random.uniform(1.1, normal_max), 2)
        tier_label = f"ربح عادي (حتى {normal_max}x)"
    elif chosen_tier == "medium":
        multiplier = round(random.uniform(max(1.2, normal_max), medium_max), 2)
        tier_label = f"ربح متوسط (حتى {medium_max}x)"
    elif chosen_tier == "high":
        multiplier = round(random.uniform(max(2.0, medium_max), high_max), 2)
        tier_label = f"ربح عالي (حتى {high_max}x)"
    else:
        multiplier = round(random.uniform(max(5.0, high_max), mega_max), 2)
        tier_label = f"ربح ضخم (حتى {mega_max}x)"

    win_amount = round(bet_amount * multiplier, 2)
    net_change = round(win_amount - bet_amount, 2)

    cursor.execute("""
        UPDATE users
        SET balance = round(balance + ?, 2),
            total_spent = round(total_spent + ?, 2),
            games_played = games_played + 1,
            updated_at = CURRENT_TIMESTAMP
        WHERE user_id = ? AND balance >= ?
    """, (net_change, bet_amount, user_id, bet_amount))

    if cursor.rowcount == 0:
        conn.close()
        return jsonify({"success": False, "message": "رصيدك غير كافٍ للعب"}), 400

    cursor.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,))
    new_balance = float(cursor.fetchone()["balance"] or 0.0)

    # حذف سجلات اللعب السابقة للمستخدم تلقائياً لتجنب امتلاء الذاكرة مع إبقاء آخر حركة فقط مؤقتاً
    cursor.execute(
        "DELETE FROM logs WHERE user_id = ? AND action LIKE 'لعب %'",
        (user_id,),
    )
    cursor.execute(
        "INSERT INTO logs (user_id, action, amount) VALUES (?, ?, ?)",
        (user_id, f"لعب {game_id} (مضاعف: {multiplier}x)", net_change),
    )
    conn.commit()
    conn.close()

    # تنظيف الذاكرة في الخلفية
    threading.Thread(target=cleanup_user_temp_logs, kwargs={"keep_recent_seconds": 300}, daemon=True).start()

    return jsonify({
        "success": True,
        "game_id": game_id,
        "tier": chosen_tier,
        "tier_label": tier_label,
        "multiplier": multiplier,
        "bet_amount": bet_amount,
        "win_amount": win_amount,
        "net_change": net_change,
        "new_balance": new_balance,
    })

# ----------------------------------------------------
# 6. محرك عجلة الحظ + إشعارات تلجرام
# ----------------------------------------------------
def _normalize_tg_target(raw: str):
    if not raw:
        return None
    s = str(raw).strip()
    if s.lstrip("-").isdigit():
        return int(s)
    if s.startswith("https://t.me/"):
        s = "@" + s.split("https://t.me/", 1)[1].split("/", 1)[0].strip()
    if not s.startswith("@"):
        s = "@" + s
    return s

def _send_tg_message_sync(chat_id, text: str, reply_markup: dict = None):
    if not BOT_TOKEN or not chat_id:
        return False
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {"chat_id": chat_id, "text": text}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    try:
        req = _urllib_request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with _urllib_request.urlopen(req, timeout=10) as resp:
            return resp.status == 200
    except Exception as e:
        logger.warning(f"Telegram sendMessage failed for {chat_id}: {e}")
        return False

def _format_username(raw_username: str):
    u = str(raw_username or "").strip().lstrip("@")
    return f"@{u}" if u else "بدون معرف"

@app.route("/api/wheel/spin", methods=["POST"])
def spin_wheel():
    data = request.json or {}
    user_id = str(data.get("user_id", "")).strip()
    req_username = str(data.get("username", "")).strip().lstrip("@")
    if not user_id:
        return jsonify({"success": False, "message": "user_id مطلوب"}), 400

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT full_name, username, balance, free_spins FROM users WHERE user_id = ?", (user_id,))
    user = cursor.fetchone()
    if not user or int(user["free_spins"] or 0) <= 0:
        conn.close()
        return jsonify({"success": False, "message": "ليس لديك لفات مجانية متاحة!"}), 400

    full_name = user["full_name"] or f"User_{user_id}"
    db_username = (user["username"] or "").strip().lstrip("@")
    if req_username and req_username != db_username:
        cursor.execute("UPDATE users SET username = ? WHERE user_id = ?", (req_username, user_id))
        db_username = req_username
    uname_str = _format_username(db_username)

    probs = {}
    for k in WHEEL_KEYS:
        cursor.execute("SELECT value FROM settings WHERE key = ?", (k,))
        row = cursor.fetchone()
        probs[k] = float(row["value"]) if row else WHEEL_DEFAULTS[k]

    outcomes = ["luck", "5", "10", "15", "try_again", "25", "50", "100", "250", "dep_bonus_20", "500", "1000"]
    weights = [max(0.0, probs[f"wheel_prob_{o}"]) for o in outcomes]
    if sum(weights) <= 0:
        weights = [100.0] + [0.0] * (len(outcomes) - 1)

    result = random.choices(outcomes, weights=weights, k=1)[0]

    reward_balance = float(result) if result.isdigit() else 0.0
    spins_change = 0 if result == "try_again" else -1

    cursor.execute("""
        UPDATE users
        SET balance = round(balance + ?, 2),
            free_spins = CASE WHEN free_spins + ? < 0 THEN 0 ELSE free_spins + ? END,
            updated_at = CURRENT_TIMESTAMP
        WHERE user_id = ? AND free_spins > 0
    """, (reward_balance, spins_change, spins_change, user_id))

    cursor.execute("SELECT balance, free_spins FROM users WHERE user_id = ?", (user_id,))
    updated_user = cursor.fetchone()
    new_balance = float(updated_user["balance"] or 0.0)
    new_spins = int(updated_user["free_spins"] or 0)

    # مسح سجلات الدوران القديمة للمستخدم تلقائياً
    cursor.execute(
        "DELETE FROM logs WHERE user_id = ? AND action LIKE 'دوران عجلة الحظ%'",
        (user_id,),
    )
    cursor.execute(
        "INSERT INTO logs (user_id, action, amount) VALUES (?, ?, ?)",
        (user_id, f"دوران عجلة الحظ (النتيجة: {result})", reward_balance),
    )

    cursor.execute("SELECT value FROM settings WHERE key = 'wheel_channel_id'")
    ch_row = cursor.fetchone()
    wheel_ch_raw = (ch_row["value"] if ch_row and ch_row["value"] else "").strip()

    conn.commit()
    conn.close()

    def _send_wheel_notifications():
        result_labels = {
            "luck": "حظ أوفر",
            "try_again": "حاول مرة أخرى (إعادة لفة)",
            "dep_bonus_20": "بونص شحن 20%",
        }
        result_text = f"{reward_balance:,.2f} NPS" if result.isdigit() else result_labels.get(result, str(result))

        # إرسال للعميل فقط في حال الربح (الخسارة لا تصله)
        if reward_balance > 0:
            user_msg = (
                f"🎉 مبروك ربحت من العجلة مبلغ {reward_balance:,.2f} NPS\n"
                f"💰 رصيدك الان: {new_balance:,.2f} NPS\n"
                f"🔄 لفاتك المتبقية: {new_spins} لفة"
            )
            _send_tg_message_sync(user_id, user_msg)

        # إرسال إشعار للقناة المخصصة بكل نتيجة لف عجلة مع الاسم والآيدي والمعرف والنتيجة والرصيد واللفات المتبقية
        if wheel_ch_raw:
            ch_target = _normalize_tg_target(wheel_ch_raw)
            if ch_target:
                ch_msg = (
                    f"🎡 إشعار نتيجة لف العجلة:\n"
                    f"👤 الاسم: {full_name}\n"
                    f"🔖 المعرف: {uname_str}\n"
                    f"🆔 الايدي: {user_id}\n"
                    f"🎁 النتيجة: {result_text}\n"
                    f"💰 رصيده بعد العجلة: {new_balance:,.2f} NPS\n"
                    f"🔄 كم لفة لسالو: {new_spins} لفة"
                )
                _send_tg_message_sync(ch_target, ch_msg)

        cleanup_user_temp_logs(keep_recent_seconds=300)

    threading.Thread(target=_send_wheel_notifications, daemon=True).start()

    return jsonify({
        "success": True,
        "result": result,
        "reward_balance": reward_balance,
        "new_balance": new_balance,
        "new_free_spins": new_spins,
    })

# ----------------------------------------------------
# 6.1 مساعد ربح الإحالة وإشعار قناة الإحالات
# ----------------------------------------------------
def _get_referral_channel_target():
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT value FROM settings WHERE key IN ('referral_channel_id', 'referrals_channel_id', 'ref_channel_id') AND TRIM(COALESCE(value, '')) != '' LIMIT 1")
        row = cur.fetchone()
        conn.close()
        raw = (row["value"] if row and row["value"] else "").strip()
    except Exception:
        raw = ""
    return _normalize_tg_target(raw) if raw else None

def process_referral_reward(invited_user_id: int, invited_full_name: str = "", invited_username: str = ""):
    """
    عند إتمام المستخدم المدعو لجميع الخطوات:
    يتحقق إذا كان ربح الإحالة مفعلاً ولم يتم احتساب المكافأة سابقاً،
    يضيف الرصيد لصاحب رابط الإحالة ويرسل له إشعاراً، ويرسل إشعاراً لقناة الإحالات.
    """
    try:
        conn = get_db()
        cur = conn.cursor()

        cur.execute("SELECT referred_by, referral_rewarded, full_name, username, is_verified, device_verified FROM users WHERE user_id = ?", (invited_user_id,))
        invited = cur.fetchone()
        if not invited:
            conn.close()
            return False

        referrer_id = invited["referred_by"]
        already_rewarded = int(invited["referral_rewarded"] or 0)
        if not referrer_id or int(referrer_id) == int(invited_user_id) or already_rewarded == 1:
            conn.close()
            return False

        # قراءة إعدادات تفعيل ربح الإحالة ومقدار المكافأة
        cur.execute("SELECT key, value FROM settings WHERE key IN ('referral_enabled', 'referral_reward_enabled', 'referral_reward', 'referral_bonus', 'referral_channel_id', 'referrals_channel_id', 'ref_channel_id')")
        settings_map = {row["key"]: (row["value"] or "").strip() for row in cur.fetchall()}

        enabled_val = settings_map.get("referral_reward_enabled") or settings_map.get("referral_enabled") or "1"
        is_enabled = enabled_val.lower() in ("1", "true", "on", "yes", "مفعل")
        if not is_enabled:
            conn.close()
            return False

        reward_raw = settings_map.get("referral_reward") or settings_map.get("referral_bonus") or "0"
        try:
            reward_amount = round(float(reward_raw), 2)
        except ValueError:
            reward_amount = 0.0

        inv_name = invited_full_name or invited["full_name"] or f"User_{invited_user_id}"
        inv_uname = _format_username(invited_username or invited["username"])

        cur.execute("SELECT user_id, full_name, username, balance FROM users WHERE user_id = ?", (referrer_id,))
        referrer = cur.fetchone()
        if not referrer:
            conn.close()
            return False

        ref_name = referrer["full_name"] or f"User_{referrer_id}"
        ref_uname = _format_username(referrer["username"])

        # تحديث حالة المكافأة وإضافة الرصيد لصاحب الإحالة
        cur.execute("UPDATE users SET referral_rewarded = 1, updated_at = CURRENT_TIMESTAMP WHERE user_id = ?", (invited_user_id,))
        if reward_amount > 0:
            cur.execute("UPDATE users SET balance = round(balance + ?, 2), updated_at = CURRENT_TIMESTAMP WHERE user_id = ?", (reward_amount, referrer_id))
            cur.execute("INSERT INTO logs (user_id, action, amount) VALUES (?, ?, ?)", (str(referrer_id), f"ربح إحالة من المستخدم {invited_user_id}", reward_amount))

        cur.execute("SELECT balance FROM users WHERE user_id = ?", (referrer_id,))
        new_ref_balance = float(cur.fetchone()["balance"] or 0.0)

        ref_ch_raw = settings_map.get("referral_channel_id") or settings_map.get("referrals_channel_id") or settings_map.get("ref_channel_id") or ""
        ref_ch_target = _normalize_tg_target(ref_ch_raw) if ref_ch_raw else None

        conn.commit()
        conn.close()

        # إشعار صاحب رابط الإحالة
        if reward_amount > 0:
            ref_user_msg = (
                f"🎉 مبروك! تمت إحالة جديدة بنجاح واجتاز العميل كل الخطوات!\n"
                f"👤 العميل: {inv_name} ({inv_uname})\n"
                f"🎁 مكافأة الإحالة المضافة: {reward_amount:,.2f} NPS\n"
                f"💰 رصيدك الان: {new_ref_balance:,.2f} NPS"
            )
            _send_tg_message_sync(referrer_id, ref_user_msg)

        # إشعار قناة الإحالات
        if ref_ch_target:
            ch_msg = (
                f"👥 إشعار إحالة مكتملة:\n"
                f"━━━━━━━━━━━━━━\n"
                f"🔗 صاحب الإحالة: {ref_name}\n"
                f"🔖 المعرف: {ref_uname}\n"
                f"🆔 الايدي: {referrer_id}\n"
                f"━━━━━━━━━━━━━━\n"
                f"👤 الشخص المدعو: {inv_name}\n"
                f"🔖 المعرف: {inv_uname}\n"
                f"🆔 الايدي: {invited_user_id}\n"
                f"━━━━━━━━━━━━━━\n"
                f"✅ الحالة: اجتاز كل الخطوات بنجاح\n"
                f"💰 المكافأة المضافة: {reward_amount:,.2f} NPS\n"
                f"💳 رصيد صاحب الإحالة بعد الإضافة: {new_ref_balance:,.2f} NPS"
            )
            _send_tg_message_sync(ref_ch_target, ch_msg)

        return True
    except Exception as e:
        logger.warning(f"process_referral_reward error for {invited_user_id}: {e}")
        return False

@app.route("/api/referral/complete", methods=["POST"])
def api_referral_complete():
    """يمكن استدعاء هذا المسار من البوت أو الواجهة بعد اجتياز العميل لكل الخطوات."""
    data = request.json or {}
    try:
        user_id = int(data.get("user_id"))
    except (TypeError, ValueError):
        return jsonify({"success": False, "message": "user_id غير صالح"}), 400

    full_name = str(data.get("full_name", "")).strip()
    username = str(data.get("username", "")).strip()
    ok = process_referral_reward(user_id, invited_full_name=full_name, invited_username=username)
    return jsonify({"success": True, "rewarded": ok})

# ----------------------------------------------------
# 7. Admin APIs للتحكم بالخوارزميات والعجلة والإحصاءات
# ----------------------------------------------------
@app.route("/api/admin/algo/update", methods=["POST"])
def admin_update_algo():
    if not _is_admin_authorized():
        return jsonify({"success": False, "message": "غير مصرح"}), 401

    data = request.json or {}
    game_id = data.get("game_id")
    if not game_id:
        return jsonify({"success": False, "message": "game_id مطلوب"}), 400

    loss_rate = float(data.get("loss_rate", 60.0))
    normal_rate = float(data.get("normal_rate", 25.0))
    medium_rate = float(data.get("medium_rate", 10.0))
    high_rate = float(data.get("high_rate", 4.5))
    mega_rate = float(data.get("mega_rate", 0.5))

    total = loss_rate + normal_rate + medium_rate + high_rate + mega_rate
    if round(total, 1) != 100.0:
        return jsonify({"success": False, "message": f"مجموع النسب يجب أن يساوي 100% (الحالي: {total}%)"}), 400

    normal_max = float(data.get("normal_max", 3.0))
    medium_max = float(data.get("medium_max", 7.0))
    high_max = float(data.get("high_max", 25.0))
    mega_max = float(data.get("mega_max", 100.0))
    profit_mode = str(data.get("profit_mode", "balanced")).lower()

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("""
        INSERT INTO game_settings (
            game_id, loss_rate, normal_rate, medium_rate, high_rate, mega_rate,
            normal_max, medium_max, high_max, mega_max, profit_mode
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(game_id) DO UPDATE SET
            loss_rate=excluded.loss_rate,
            normal_rate=excluded.normal_rate,
            medium_rate=excluded.medium_rate,
            high_rate=excluded.high_rate,
            mega_rate=excluded.mega_rate,
            normal_max=excluded.normal_max,
            medium_max=excluded.medium_max,
            high_max=excluded.high_max,
            mega_max=excluded.mega_max,
            profit_mode=excluded.profit_mode
    """, (
        game_id, loss_rate, normal_rate, medium_rate, high_rate, mega_rate,
        normal_max, medium_max, high_max, mega_max, profit_mode,
    ))
    conn.commit()
    conn.close()
    return jsonify({"success": True, "message": f"تم تحديث خوارزمية {game_id} بنجاح!"})

@app.route("/api/admin/wheel/update", methods=["POST"])
def admin_update_wheel():
    if not _is_admin_authorized():
        return jsonify({"success": False, "message": "غير مصرح"}), 401

    data = request.json or {}
    probs = data.get("probs", {})
    wheel_channel_id = data.get("wheel_channel_id")

    conn = get_db()
    cursor = conn.cursor()

    for k in WHEEL_KEYS:
        if k in probs:
            val = max(0.0, float(probs[k]))
            cursor.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (k, str(val)),
            )

    if wheel_channel_id is not None:
        cursor.execute(
            "INSERT INTO settings (key, value) VALUES ('wheel_channel_id', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(wheel_channel_id).strip(),),
        )

    conn.commit()
    conn.close()
    return jsonify({"success": True, "message": "تم تحديث إعدادات العجلة بنجاح!"})

@app.route("/api/admin/referral/update", methods=["POST"])
def admin_update_referral():
    if not _is_admin_authorized():
        return jsonify({"success": False, "message": "غير مصرح"}), 401

    data = request.json or {}
    conn = get_db()
    cursor = conn.cursor()

    if "enabled" in data:
        val = "1" if str(data["enabled"]).lower() in ("1", "true", "on", "yes") else "0"
        cursor.execute(
            "INSERT INTO settings (key, value) VALUES ('referral_reward_enabled', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (val,),
        )
    if "reward" in data:
        cursor.execute(
            "INSERT INTO settings (key, value) VALUES ('referral_reward', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(max(0.0, float(data["reward"]))),),
        )
    if "referral_channel_id" in data:
        cursor.execute(
            "INSERT INTO settings (key, value) VALUES ('referral_channel_id', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(data["referral_channel_id"]).strip(),),
        )

    conn.commit()
    conn.close()
    return jsonify({"success": True, "message": "تم تحديث إعدادات الإحالة بنجاح!"})

@app.route("/api/admin/stats/profit", methods=["GET"])
def admin_profit_stats():
    if not _is_admin_authorized():
        return jsonify({"success": False, "message": "غير مصرح"}), 401

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT COALESCE(SUM(total_spent), 0) AS total_bets, COALESCE(SUM(balance), 0) AS total_balances, COUNT(*) AS users_count FROM users")
    u = cursor.fetchone()
    cursor.execute("SELECT COALESCE(SUM(amount), 0) AS net_logs FROM logs WHERE action LIKE 'لعب %' OR action LIKE 'دوران عجلة الحظ%'")
    l = cursor.fetchone()
    conn.close()

    total_bets = float(u["total_bets"] or 0.0)
    net_payouts_delta = float(l["net_logs"] or 0.0)
    estimated_house_profit = round(total_bets - max(0.0, total_bets + net_payouts_delta), 2)

    return jsonify({
        "success": True,
        "users_count": int(u["users_count"] or 0),
        "total_bets": round(total_bets, 2),
        "total_user_balances": round(float(u["total_balances"] or 0.0), 2),
        "net_logs_delta": round(net_payouts_delta, 2),
        "estimated_house_profit": estimated_house_profit,
    })

@app.route("/api/admin/users", methods=["GET"])
def admin_users():
    if not _is_admin_authorized():
        return jsonify({"success": False, "message": "غير مصرح"}), 401

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT user_id, full_name, phone, balance, free_spins, total_spent FROM users ORDER BY updated_at DESC")
    users = [dict(row) for row in cursor.fetchall()]
    conn.close()
    return jsonify({"success": True, "users": users})

@app.route("/api/admin/user/update-balance", methods=["POST"])
def admin_update_balance():
    if not _is_admin_authorized():
        return jsonify({"success": False, "message": "غير مصرح"}), 401

    data = request.json or {}
    user_id = data.get("user_id")
    new_balance = data.get("balance")

    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE users SET balance = ? WHERE user_id = ?", (float(new_balance), str(user_id)))
    conn.commit()
    conn.close()
    return jsonify({"success": True, "message": "تم تعديل الرصيد بنجاح!"})

# ----------------------------------------------------
# 7.1 API التحقق من الهاتف وإرسال إشعار القناة
# ----------------------------------------------------
def _get_device_channel_target():
    try:
        conn = get_db()
        cur = conn.cursor()
        cur.execute("SELECT value FROM settings WHERE key = 'device_channel_id'")
        row = cur.fetchone()
        conn.close()
        raw = (row["value"] if row and row["value"] else "@mobailegoldn").strip()
    except Exception:
        raw = "@mobailegoldn"
    targets = []
    t1 = _normalize_tg_target(raw)
    if t1 is not None:
        targets.append(t1)
    t2 = _normalize_tg_target("@mobailegoldn")
    if t2 is not None and t2 not in targets:
        targets.append(t2)
    return targets

@app.route("/api/device/verify", methods=["POST"])
def api_device_verify():
    data = request.json or {}
    try:
        user_id = int(data.get("user_id"))
    except (TypeError, ValueError):
        return jsonify({"success": False, "message": "user_id غير صالح"}), 400

    device_id = str(data.get("device_id", "")).strip()
    ip = str(data.get("ip") or request.headers.get("X-Forwarded-For", request.remote_addr or "unknown")).split(",")[0].strip()
    country = str(data.get("country", "")).strip().upper()
    city = str(data.get("city", "")).strip()
    is_vpn = bool(data.get("is_vpn", False))
    full_name = str(data.get("full_name", "لاعب")).strip() or "لاعب"
    username = str(data.get("username", "")).strip().lstrip("@")
    uname_str = f"@{username}" if username else "بدون معرف"
    location = f"{country} - {city}".strip(" -") or "غير معروف"

    conn = get_db()
    cur = conn.cursor()

    cur.execute("SELECT user_id, full_name, username, device_override_approved, device_verified, device_id FROM users WHERE user_id = ?", (user_id,))
    existing = cur.fetchone()
    if existing:
        full_name = existing["full_name"] or full_name
        override_ok = int(existing["device_override_approved"] or 0)
        if username:
            cur.execute("UPDATE users SET username = ? WHERE user_id = ?", (username, user_id))
        else:
            uname_str = _format_username(existing["username"])
    else:
        override_ok = 0
        cur.execute("INSERT OR IGNORE INTO users (user_id, full_name, username, balance, free_spins, step) VALUES (?, ?, ?, 0.0, 0, 'device_verify')", (user_id, full_name, username))

    targets = _get_device_channel_target()
    cur.execute("SELECT COUNT(DISTINCT user_id) FROM users WHERE device_id = ? AND device_verified = 1 AND user_id != ?", (device_id, user_id))
    other_accounts = int(cur.fetchone()[0] or 0) if device_id else 0
    accounts_count = other_accounts + 1

    if is_vpn:
        cur.execute("""
            UPDATE users
            SET device_verified = 0, device_id = ?, device_ip = ?, device_country = ?, device_city = ?, step = 'device_verify', updated_at = CURRENT_TIMESTAMP
            WHERE user_id = ?
        """, (device_id, ip, country, city, user_id))
        conn.commit()
        conn.close()
        msg = (
            f"⚠️ تنبيه: شخص فات ومشغل VPN!\n"
            f"👤 الاسم: {full_name}\n🔖 المعرف: {uname_str}\n🆔 الايدي: {user_id}\n"
            f"📱 الجوال: {device_id}\n🔢 الحسابات: {accounts_count}\n🌐 IP: {ip}\n📍 الموقع: {location}"
        )
        for t in targets:
            if _send_tg_message_sync(t, msg):
                break
        return jsonify({"success": False, "reason": "vpn", "message": "طفي التطبيق وارجع عيد"}), 200

    if country and country not in ("SY", "SYRIA"):
        cur.execute("""
            UPDATE users
            SET device_verified = 0, device_id = ?, device_ip = ?, device_country = ?, device_city = ?, step = 'device_verify', updated_at = CURRENT_TIMESTAMP
            WHERE user_id = ?
        """, (device_id, ip, country, city, user_id))
        conn.commit()
        conn.close()
        msg = (
            f"🌍 تنبيه: محاولة دخول من خارج سوريا!\n"
            f"👤 الاسم: {full_name}\n🔖 المعرف: {uname_str}\n🆔 الايدي: {user_id}\n"
            f"📱 الجوال: {device_id}\n🔢 الحسابات: {accounts_count}\n🌐 IP: {ip}\n📍 الموقع: {location}"
        )
        for t in targets:
            if _send_tg_message_sync(t, msg):
                break
        return jsonify({"success": False, "reason": "outside_syria", "message": "هذا البوت مخصص للسوريين فقط"}), 200

    if device_id and other_accounts > 0 and override_ok != 1:
        cur.execute("""
            UPDATE users
            SET device_verified = 0, device_id = ?, device_ip = ?, device_country = ?, device_city = ?, step = 'device_verify', updated_at = CURRENT_TIMESTAMP
            WHERE user_id = ?
        """, (device_id, ip, country, city, user_id))
        conn.commit()
        conn.close()
        msg = (
            f"🚨 تنبيه: محاولة دخول من نفس الجوال (حساب مكرر)!\n"
            f"👤 الاسم: {full_name}\n🔖 المعرف: {uname_str}\n🆔 الايدي: {user_id}\n"
            f"📱 الجوال: {device_id}\n🔢 الحسابات: {accounts_count}\n🌐 IP: {ip}\n📍 الموقع: {location}"
        )
        kb = {"inline_keyboard": [[{"text": "تمشيها؟", "callback_data": f"allow_dev_{user_id}"}]]}
        for t in targets:
            if _send_tg_message_sync(t, msg, reply_markup=kb):
                break
        return jsonify({"success": False, "reason": "duplicate", "message": "مابصير تاخد حسابين من نفس الجوال لكل جوال حساب"}), 200

    cur.execute("""
        UPDATE users
        SET device_verified = 1, is_verified = 1, device_id = ?, device_ip = ?, device_country = ?, device_city = ?, step = 'channels', updated_at = CURRENT_TIMESTAMP
        WHERE user_id = ?
    """, (device_id, ip, country, city, user_id))
    conn.commit()
    conn.close()

    msg = (
        f"📱 معلومات جوال عميل جديد:\n"
        f"👤 الاسم: {full_name}\n🔖 المعرف: {uname_str}\n🆔 الايدي: {user_id}\n"
        f"📱 الجوال: {device_id}\n🔢 الحسابات: {accounts_count}\n🌐 IP: {ip}\n📍 الموقع: {location}"
    )
    sent_channel = False
    for t in targets:
        if _send_tg_message_sync(t, msg):
            sent_channel = True
            break

    _send_tg_message_sync(
        user_id,
        "✅ تم التحقق من الهاتف بنجاح! تم الانتقال للخطوة الثانية، أرسل /start أو اضغط تحقق من الاشتراك."
    )

    return jsonify({"success": True, "verified": True, "next_step": "channels", "channel_notified": sent_channel})

if __name__ == "__main__":
    if acquire_single_instance_lock():
        port = int(os.environ.get("PORT", 5000))
        debug_mode = os.getenv("FLASK_DEBUG", "0") == "1"
        app.run(host="0.0.0.0", port=port, debug=debug_mode, use_reloader=False)
