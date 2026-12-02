import os
import sys
import fcntl
import signal
import atexit
import socket
import threading
from http.server import HTTPServer, BaseHTTPRequestHandler


# Force IPv4 on macOS to eliminate 15-30s IPv6 DNS timeouts
_orig_getaddrinfo = socket.getaddrinfo
def _ipv4_getaddrinfo(*args, **kwargs):
    responses = _orig_getaddrinfo(*args, **kwargs)
    ipv4_res = [r for r in responses if r[0] == socket.AF_INET]
    return ipv4_res if ipv4_res else responses
socket.getaddrinfo = _ipv4_getaddrinfo

import json
import re
import math
import time
import datetime
import telebot
from telebot import types, apihelper

apihelper.READ_TIMEOUT = 300
apihelper.CONNECT_TIMEOUT = 30
apihelper.CUSTOM_REQUEST_TIMEOUT = (30, 300)

TOKEN = os.environ.get("BOT_TOKEN", "8996284156:AAEl6oYSxqszHXUP-yS7FKBTYq5g3tKLLIo")
CHANNEL_STORAGE_ID = -1004467297667
bot = telebot.TeleBot(TOKEN, parse_mode="HTML")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MANIFEST_PATH = os.path.join(BASE_DIR, "files_manifest.json")
DOWNLOADS_DIR = os.path.join(BASE_DIR, "downloaded_files")
USERS_DB_PATH = os.path.join(BASE_DIR, "users_db.json")
WELCOME_BANNER_PATH = os.path.join(BASE_DIR, "welcome_banner_640x360.jpg")
if not os.path.exists(WELCOME_BANNER_PATH):
    WELCOME_BANNER_PATH = os.path.join(BASE_DIR, "welcome_banner.jpg")

BOT_USERNAME = os.environ.get("BOT_USERNAME", "")
if not BOT_USERNAME:
    try:
        BOT_USERNAME = bot.get_me().username or "materialwallahbot"
    except Exception:
        BOT_USERNAME = "materialwallahbot"
ADMIN_IDS = [8371163996, 5893196884]  # Owner & Admin IDs

# States
broadcast_states = {}   # admin_chat_id -> True
request_states = {}     # user_id -> True
reply_states = {}       # admin_chat_id -> target_user_id

# ================= USER DATABASE ================= #

TG_CACHE_PATH = os.path.join(BASE_DIR, "telegram_file_cache.json")
tg_cache = {}
if os.path.exists(TG_CACHE_PATH):
    try:
        with open(TG_CACHE_PATH, "r", encoding="utf-8") as f:
            tg_cache = json.load(f)
    except Exception:
        tg_cache = {}

def save_tg_cache():
    try:
        with open(TG_CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump(tg_cache, f, indent=2)
    except Exception as e:
        print("Error saving telegram cache:", e)

users_data = {}
if os.path.exists(USERS_DB_PATH):
    try:
        with open(USERS_DB_PATH, "r", encoding="utf-8") as f:
            users_data = json.load(f)
    except Exception:
        users_data = {}

last_db_backup_time = 0
last_pinned_backup_id = None
backup_lock = threading.Lock()
users_data_lock = threading.Lock()


def _merge_user_records(base_rec, incoming_rec):
    """Merge two user records without losing downloads_count or newer metadata."""
    if not isinstance(base_rec, dict):
        return dict(incoming_rec) if isinstance(incoming_rec, dict) else {}
    if not isinstance(incoming_rec, dict):
        return dict(base_rec)

    merged = dict(base_rec)
    for k, v in incoming_rec.items():
        if k not in merged or merged[k] in (None, ""):
            merged[k] = v

    merged["downloads_count"] = max(
        int(base_rec.get("downloads_count", 0) or 0),
        int(incoming_rec.get("downloads_count", 0) or 0),
    )

    base_joined = base_rec.get("joined_at")
    inc_joined = incoming_rec.get("joined_at")
    if base_joined and inc_joined:
        merged["joined_at"] = min(base_joined, inc_joined)

    # Prefer the record with the newer updated_at timestamp for profile fields
    if (incoming_rec.get("updated_at", 0) or 0) >= (base_rec.get("updated_at", 0) or 0):
        if incoming_rec.get("first_name"):
            merged["first_name"] = incoming_rec["first_name"]
        if incoming_rec.get("username"):
            merged["username"] = incoming_rec["username"]
        if incoming_rec.get("updated_at"):
            merged["updated_at"] = incoming_rec["updated_at"]
    return merged


def _merge_cloud_users_unlocked(cloud_users):
    """Merge cloud_users dict into in-memory users_data (caller must hold users_data_lock)."""
    if not isinstance(cloud_users, dict):
        return
    for uid, udata in cloud_users.items():
        if uid not in users_data:
            users_data[uid] = udata
        else:
            users_data[uid] = _merge_user_records(users_data[uid], udata)


def _write_local_users_unlocked():
    """Atomically persist users_data to USERS_DB_PATH (caller must hold users_data_lock)."""
    tmp_path = f"{USERS_DB_PATH}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(users_data, f, indent=2, ensure_ascii=False)
    os.replace(tmp_path, USERS_DB_PATH)


def _fetch_latest_cloud_db():
    """Fetch the current pinned #DB_PERSISTENCE_MASTER from Telegram Cloud Storage."""
    chat = bot.get_chat(CHANNEL_STORAGE_ID)
    pinned = chat.pinned_message
    if pinned and pinned.document and pinned.caption and '#DB_PERSISTENCE_MASTER' in pinned.caption:
        file_info = bot.get_file(pinned.document.file_id)
        content = bot.download_file(file_info.file_path)
        cloud_users = json.loads(content.decode('utf-8'))
        if isinstance(cloud_users, dict):
            return pinned.message_id, cloud_users
    return None, None


def load_cloud_db():
    """Load persistent users database from Telegram Cloud Storage Channel."""
    global last_pinned_backup_id
    try:
        pinned_id, cloud_users = _fetch_latest_cloud_db()
        if cloud_users is not None:
            with users_data_lock:
                _merge_cloud_users_unlocked(cloud_users)
                last_pinned_backup_id = pinned_id
                _write_local_users_unlocked()
            print(f"✅ Loaded {len(users_data)} users from Telegram Cloud Master DB!", flush=True)
    except Exception as e:
        print("Cloud DB load error (falling back to local):", e, flush=True)


def backup_db_to_cloud():
    """Pull-merge latest Cloud DB, then upload & pin merged master without overwriting other bots."""
    global last_db_backup_time, last_pinned_backup_id
    with backup_lock:
        now = time.time()
        # Debounce: avoid uploading more than once every 15 seconds per instance
        if now - last_db_backup_time < 15:
            return
        last_db_backup_time = now

        try:
            # 1. Pull & merge latest Cloud DB first so other bots' writes are never overwritten
            latest_pinned_id = last_pinned_backup_id
            try:
                fetched_id, cloud_users = _fetch_latest_cloud_db()
                if fetched_id:
                    latest_pinned_id = fetched_id
                if cloud_users:
                    with users_data_lock:
                        _merge_cloud_users_unlocked(cloud_users)
                        _write_local_users_unlocked()
            except Exception as fetch_err:
                print("Pre-backup Cloud DB merge warning:", fetch_err, flush=True)

            # 2. Snapshot merged users_data atomically
            with users_data_lock:
                snapshot = json.loads(json.dumps(users_data, ensure_ascii=False))

            temp_db_path = f"/tmp/users_db_cloud_{int(now)}_{os.getpid()}.json"
            with open(temp_db_path, "w", encoding="utf-8") as f:
                json.dump(snapshot, f, indent=2, ensure_ascii=False)

            with open(temp_db_path, "rb") as f:
                doc_msg = bot.send_document(
                    CHANNEL_STORAGE_ID,
                    f,
                    caption=f"#DB_PERSISTENCE_MASTER | Users: {len(snapshot)} | {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
                )

            if doc_msg and doc_msg.message_id:
                bot.pin_chat_message(CHANNEL_STORAGE_ID, doc_msg.message_id)
                last_pinned_backup_id = doc_msg.message_id
                if latest_pinned_id and latest_pinned_id != doc_msg.message_id:
                    try:
                        bot.delete_message(CHANNEL_STORAGE_ID, latest_pinned_id)
                    except Exception:
                        pass

            if os.path.exists(temp_db_path):
                os.remove(temp_db_path)
        except Exception as e:
            print("Failed to backup DB to Telegram Cloud:", e, flush=True)

# Initial load from cloud DB
load_cloud_db()

def save_users():
    try:
        with users_data_lock:
            _write_local_users_unlocked()
        threading.Thread(target=backup_db_to_cloud, daemon=True).start()
    except Exception as e:
        print("Error saving users db:", e)

def notify_admins(text, markup=None):
    for admin_id in ADMIN_IDS:
        try:
            bot.send_message(admin_id, text, reply_markup=markup, parse_mode="HTML")
        except Exception as e:
            print(f"Failed to alert admin {admin_id}:", e)

def get_or_create_user(user_id, first_name="", username=""):
    uid_str = str(user_id)
    now_ts = int(time.time())
    with users_data_lock:
        is_new = uid_str not in users_data
        if is_new:
            users_data[uid_str] = {
                "first_name": first_name or "Student",
                "username": username or "",
                "downloads_count": 0,
                "joined_at": now_ts,
                "updated_at": now_ts,
            }
        else:
            if first_name:
                users_data[uid_str]["first_name"] = first_name
            if username:
                users_data[uid_str]["username"] = username
            if first_name or username:
                users_data[uid_str]["updated_at"] = now_ts
        user_rec = users_data[uid_str]
        total_users = len(users_data)

    if is_new:
        save_users()

        # Real-time Admin Alert
        now_str = datetime.datetime.now().strftime("%d %b %Y, %I:%M %p")
        user_handle = f"@{username}" if username else "No username"
        admin_alert = (
            "🔔 <b>NEW USER JOINED!</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 <b>Name:</b> {first_name}\n"
            f"🏷️ <b>Username:</b> {user_handle}\n"
            f"🆔 <b>User ID:</b> <code>{user_id}</code>\n"
            f"👥 <b>Total Bot Users:</b> <code>{total_users}</code>\n"
            f"⏰ <b>Joined:</b> {now_str}\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━"
        )
        notify_admins(admin_alert)

    return user_rec, is_new

# ================= CATALOG DATA ================= #

files_db = []
if os.path.exists(MANIFEST_PATH):
    with open(MANIFEST_PATH, "r", encoding="utf-8") as f:
        files_db = json.load(f)
print(f"Loaded {len(files_db)} files from manifest.")

def clean_name(s):
    if not s:
        return ""
    s = s.replace("ðŸ“š", "📚").replace("âžª", "➔").replace("Ar!hant", "Arihant")
    s = s.replace("ð", "").replace("â", "").replace("Â", "").replace("ï", "").strip()
    return re.sub(r'\s+', ' ', s)

categories = {}
for f in files_db:
    path_parts = [p.strip() for p in clean_name(f["path"]).split("/") if p.strip()]
    if not path_parts:
        continue
    root = path_parts[0]
    sub = path_parts[1] if len(path_parts) > 2 else "General"
    
    if root not in categories:
        categories[root] = {}
    if sub not in categories[root]:
        categories[root][sub] = []
    
    f["clean_name"] = clean_name(f["name"])
    f["clean_path"] = clean_name(f["path"])
    categories[root][sub].append(f)

def find_local_file(file_info):
    name = file_info["name"]
    clean_p = clean_name(file_info["path"])
    p1 = os.path.join(DOWNLOADS_DIR, clean_p)
    if os.path.exists(p1) and os.path.getsize(p1) > 1000:
        return p1
    p2 = os.path.join(DOWNLOADS_DIR, file_info["path"])
    if os.path.exists(p2) and os.path.getsize(p2) > 1000:
        return p2
    for root, _, files in os.walk(DOWNLOADS_DIR):
        for fl in files:
            if fl == name or clean_name(fl) == clean_name(name):
                fp = os.path.join(root, fl)
                if os.path.getsize(fp) > 1000:
                    return fp
    return None

# ================= ADMIN PANEL HANDLERS ================= #

@bot.message_handler(commands=['admin'])
def handle_admin_panel(message):
    if message.from_user.id not in ADMIN_IDS:
        bot.send_message(message.chat.id, "⛔ Access denied. You are not authorized as an Admin.")
        return
    show_admin_dashboard(message.chat.id)

def show_admin_dashboard(chat_id, message_id=None):
    total_users = len(users_data)
    total_downloads = sum(u.get("downloads_count", 0) for u in users_data.values())
    
    local_count = 0
    if os.path.exists(DOWNLOADS_DIR):
        for _, _, files in os.walk(DOWNLOADS_DIR):
            local_count += len([f for f in files if f.endswith(".pdf")])

    text = (
        "🛠️ <b>ADMIN CONTROL DASHBOARD</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 <b>Total Registered Users:</b> <code>{total_users}</code>\n"
        f"📥 <b>Total Books Downloaded:</b> <code>{total_downloads}</code>\n"
        f"⚡ <b>Local Downloaded Books:</b> <code>{local_count}</code> / {len(files_db)}\n"
        f"🚀 <b>Bot Polling Status:</b> <code>Online & Active</code>\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        "Select an administrative action below:"
    )

    markup = types.InlineKeyboardMarkup(row_width=2)
    btn_broadcast = types.InlineKeyboardButton("📢 Broadcast Message", callback_data="admin:broadcast_prompt")
    btn_users = types.InlineKeyboardButton("👥 View Recent Users", callback_data="admin:recent_users")
    btn_stats = types.InlineKeyboardButton("📊 Detailed Stats", callback_data="admin:detailed_stats")
    btn_refresh = types.InlineKeyboardButton("🔄 Refresh Dashboard", callback_data="admin:refresh")

    markup.add(btn_broadcast)
    markup.add(btn_users, btn_stats)
    markup.add(btn_refresh)

    if message_id:
        try:
            bot.edit_message_text(text, chat_id, message_id, reply_markup=markup)
            return
        except Exception:
            pass
    bot.send_message(chat_id, text, reply_markup=markup)

@bot.message_handler(commands=['broadcast'])
def handle_broadcast_cmd(message):
    if message.from_user.id not in ADMIN_IDS:
        return
    prompt_broadcast(message.chat.id)

def prompt_broadcast(chat_id):
    broadcast_states[chat_id] = True
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("❌ Cancel Broadcast", callback_data="admin:cancel_broadcast"))
    bot.send_message(
        chat_id,
        "📢 <b>BROADCAST TO ALL USERS</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Send the message, photo, document, or forward any message that you want to broadcast to <b>ALL {len(users_data)} registered students</b>.\n\n"
        "<i>(Type /cancel or click Cancel below to abort)</i>",
        reply_markup=markup
    )

@bot.message_handler(commands=['cancel'])
def handle_cancel(message):
    chat_id = message.chat.id
    cancelled = False
    if chat_id in broadcast_states:
        del broadcast_states[chat_id]
        cancelled = True
    if chat_id in request_states:
        del request_states[chat_id]
        cancelled = True
    if chat_id in reply_states:
        del reply_states[chat_id]
        cancelled = True
    if cancelled:
        bot.send_message(chat_id, "❌ Action cancelled.")
    else:
        bot.send_message(chat_id, "ℹ️ No active action to cancel.")

def execute_broadcast(admin_chat_id, message):
    if admin_chat_id in broadcast_states:
        del broadcast_states[admin_chat_id]

    status_msg = bot.send_message(admin_chat_id, f"🚀 <b>Broadcasting to {len(users_data)} users...</b>\nPlease wait.")
    sent = 0
    failed = 0

    for uid in list(users_data.keys()):
        try:
            target_id = int(uid)
            bot.copy_message(target_id, message.chat.id, message.message_id)
            sent += 1
            time.sleep(0.04)
        except Exception:
            failed += 1

    summary = (
        "✅ <b>BROADCAST COMPLETED!</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📤 <b>Successfully Delivered:</b> <code>{sent}</code>\n"
        f"❌ <b>Blocked / Failed:</b> <code>{failed}</code>\n"
        f"👥 <b>Total Audience:</b> <code>{len(users_data)}</code>\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━"
    )
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("🛠️ Return to Admin Dashboard", callback_data="admin:refresh"))
    bot.edit_message_text(summary, admin_chat_id, status_msg.message_id, reply_markup=markup)

# ================= USER COMMAND HANDLERS ================= #

@bot.message_handler(commands=['start'])
def handle_start(message):
    user_id = message.from_user.id
    first_name = message.from_user.first_name or "Aspirant"
    username = message.from_user.username or ""

    # Parse direct file parameter
    direct_file_id = None
    args = message.text.split()
    if len(args) > 1:
        param = args[1]
        if param.startswith("file_"):
            direct_file_id = param.replace("file_", "")

    get_or_create_user(user_id, first_name, username)

    # If direct file requested via inline search
    if direct_file_id:
        send_file_to_user(message.chat.id, user_id, direct_file_id)
        return

    show_main_menu(message.chat.id, user_id, first_name)

def get_main_reply_keyboard(user_id=None):
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    b1 = types.KeyboardButton("🎯 IIT-JEE")
    b2 = types.KeyboardButton("🩺 NEET-UG")
    b3 = types.KeyboardButton("🌟 Mix Crunch")
    b4 = types.KeyboardButton("🔍 Search Materials")
    b7 = types.KeyboardButton("📝 Request Material")
    b8 = types.KeyboardButton("👨‍💻 Student Support")
    b9 = types.KeyboardButton("📊 Bot Stats")
    b10 = types.KeyboardButton("ℹ️ Help & FAQ")

    markup.add(b1, b2)
    markup.add(b3, b4)
    markup.add(b7, b8)
    if user_id and int(user_id) in ADMIN_IDS:
        b_admin = types.KeyboardButton("🛠️ Admin Panel")
        markup.add(b9, b10)
        markup.add(b_admin)
    else:
        markup.add(b9, b10)
    return markup

def show_category_menu(chat_id, cat_name):
    subcats = categories.get(cat_name, {})
    markup = types.InlineKeyboardMarkup(row_width=1)
    for sub_name, flist in sorted(subcats.items()):
        label = f"📁 {sub_name} ({len(flist)})"
        markup.add(types.InlineKeyboardButton(label, callback_data=f"subcat:{cat_name}:{sub_name[:20]}"))
    markup.add(types.InlineKeyboardButton("⬅️ Back to Main Menu", callback_data="main_menu"))
    bot.send_message(chat_id, f"📂 <b>{cat_name} Sections:</b>\nChoose a topic below to view available materials:", reply_markup=markup, parse_mode="HTML")

def show_main_menu(chat_id, user_id, first_name="Aspirant", message_id=None):
    get_or_create_user(user_id)

    welcome_text = (
        f"👋 <b>Welcome {first_name} to JEE NEET Books! 📚</b>\n\n"
        f"Your ultimate preparation library for <b>IIT-JEE & NEET-UG</b> examinations.\n\n"
        f"⚡ <b>Available Library:</b> <code>{len(files_db)}</code> Books & Modules\n"
        f"🔓 <b>Access Status:</b> <b>100% Free & Unlimited Downloads</b>\n\n"
        f"📂 <b>Key Materials Available:</b>\n"
        f" • 🎯 <b>IIT-JEE:</b> Coaching Modules, Cengage, Physics Galaxy, Kota Notes\n"
        f" • 🩺 <b>NEET-UG:</b> PW Modules, 34-39 Yrs PYQs, NCERT Simplifiers\n"
        f" • 🌟 <b>Mix Crunch:</b> Handbooks & CBSE Champions\n\n"
        f"👇 <i>Select any option from the bottom menu to get started!</i>"
    )

    reply_kb = get_main_reply_keyboard(user_id)

    if message_id:
        try:
            bot.delete_message(chat_id, message_id)
        except Exception:
            pass

    if os.path.exists(WELCOME_BANNER_PATH):
        try:
            with open(WELCOME_BANNER_PATH, "rb") as banner:
                bot.send_photo(chat_id, banner, caption=welcome_text, reply_markup=reply_kb, parse_mode="HTML")
            return
        except Exception as e:
            print("Failed to send welcome banner photo:", e)

    bot.send_message(chat_id, welcome_text, reply_markup=reply_kb, parse_mode="HTML")

@bot.message_handler(commands=['request'])
def handle_request_cmd(message):
    start_material_request(message.chat.id)

def start_material_request(chat_id):
    request_states[chat_id] = True
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("❌ Cancel", callback_data="action:cancel_request"))
    bot.send_message(
        chat_id,
        "📝 <b>REQUEST STUDY MATERIAL / BOOKS</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        "Can't find a specific book, coaching module, or formula sheet?\n\n"
        "Send the <b>Book Title, Author, or Coaching Name</b> below.\n"
        "Our team will search, index, and upload it to the bot for you!\n\n"
        "<i>(Type /cancel to abort)</i>",
        reply_markup=markup
    )

@bot.message_handler(commands=['help'])
def handle_help(message):
    text = (
        "📖 <b>JEE NEET Books Quick Guide & Commands:</b>\n\n"
        "1️⃣ <b>Browse Materials:</b> Click /start to explore IIT-JEE, NEET-UG, and Mix Crunch categories.\n\n"
        "2️⃣ <b>Direct Search:</b> Simply send any book title or topic in this chat. For example:\n"
        "   • <code>Physics Galaxy</code>\n"
        "   • <code>Arihant Mathematics</code>\n"
        "   • <code>Allen Modules</code>\n"
        "   • <code>Biology NCERT</code>\n"
        "   • <code>PYQ 2024</code>\n\n"
        f"3️⃣ <b>Inline Search:</b> Type <code>@{BOT_USERNAME} physics</code> in ANY chat or group to share books instantly!\n\n"
        "4️⃣ <b>Request Material:</b> Use /request to ask for any study material not yet in our library.\n\n"
        "5️⃣ <b>Download Policy:</b>\n"
        "   • <b>100% Free & Unlimited Access</b> for all students — unlimited searches, unlimited downloads, and unlimited repeated PDF downloads!"
    )
    bot.send_message(message.chat.id, text)

@bot.message_handler(commands=['stats'])
def handle_stats(message):
    jee_count = sum(len(sub) for sub in categories.get("IIT-JEE", {}).values())
    neet_count = sum(len(sub) for sub in categories.get("NEET-UG", {}).values())
    mix_count = sum(len(sub) for sub in categories.get("Mix Crunch", {}).values())
    
    local_count = 0
    if os.path.exists(DOWNLOADS_DIR):
        for _, _, files in os.walk(DOWNLOADS_DIR):
            local_count += len([f for f in files if f.endswith(".pdf")])

    total_users = len(users_data)

    text = (
        "📊 <b>JEE NEET Books Statistics</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📚 <b>Total Materials Indexed:</b> <code>{len(files_db)}</code>\n"
        f"🎯 <b>IIT-JEE Materials:</b> <code>{jee_count}</code>\n"
        f"🩺 <b>NEET-UG Materials:</b> <code>{neet_count}</code>\n"
        f"🌟 <b>Mix Crunch Materials:</b> <code>{mix_count}</code>\n"
        f"⚡ <b>Ready Instant Downloads:</b> <code>{local_count}</code> Books\n"
        f"👥 <b>Total Active Students:</b> <code>{total_users}</code>\n"
        f"🔓 <b>Access Mode:</b> <code>Unlimited Free Access</code>\n"
        "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        "🚀 <i>Status: High-Speed Official Servers Connected</i>"
    )
    bot.send_message(message.chat.id, text)

# ================= CALLBACK QUERY HANDLER ================= #

@bot.callback_query_handler(func=lambda call: True)
def handle_callbacks(call):
    data = call.data
    user_id = call.from_user.id
    chat_id = call.message.chat.id

    # Admin actions
    if data.startswith("admin:"):
        if user_id not in ADMIN_IDS:
            bot.answer_callback_query(call.id, "Unauthorized.")
            return

        action = data.split(":", 1)[1]
        if action == "refresh":
            show_admin_dashboard(chat_id, call.message.message_id)
            bot.answer_callback_query(call.id, "Refreshed!")
        elif action == "broadcast_prompt":
            prompt_broadcast(chat_id)
            bot.answer_callback_query(call.id)
        elif action == "cancel_broadcast":
            if chat_id in broadcast_states:
                del broadcast_states[chat_id]
            bot.answer_callback_query(call.id, "Broadcast cancelled.")
            show_admin_dashboard(chat_id, call.message.message_id)
        elif action == "recent_users":
            bot.answer_callback_query(call.id)
            u_list = list(users_data.items())[-10:]
            msg_lines = ["👥 <b>RECENT USERS (Last 10):</b>\n"]
            for uid, info in reversed(u_list):
                u_h = f"@{info.get('username')}" if info.get('username') else "No username"
                msg_lines.append(f"• <b>{info.get('first_name', 'User')}</b> ({u_h}) | <code>{uid}</code>\n  Downloads: {info.get('downloads_count', 0)}")
            
            markup = types.InlineKeyboardMarkup()
            markup.add(types.InlineKeyboardButton("🔙 Back to Dashboard", callback_data="admin:refresh"))
            bot.edit_message_text("\n".join(msg_lines), chat_id, call.message.message_id, reply_markup=markup)
        elif action == "detailed_stats":
            handle_stats(call.message)
            bot.answer_callback_query(call.id)
        return

    # User Actions
    if data == "main_menu":
        show_main_menu(chat_id, user_id, call.from_user.first_name, message_id=call.message.message_id)

    elif data == "action:request_material":
        start_material_request(chat_id)
        bot.answer_callback_query(call.id)

    elif data == "action:cancel_request":
        if chat_id in request_states:
            del request_states[chat_id]
        bot.answer_callback_query(call.id, "Request cancelled.")
        show_main_menu(chat_id, user_id, call.from_user.first_name)

    elif data == "action:search_hint":
        bot.answer_callback_query(call.id)
        bot.send_message(
            chat_id,
            "🔍 <b>Direct Book Search:</b>\n\nSimply send any title, author, or publisher name in this chat.\n\nExamples:\n• <code>Physics Galaxy</code>\n• <code>Arihant Chemistry</code>\n• <code>Allen Test Series</code>\n• <code>NEET PYQ 2024</code>"
        )

    elif data == "action:stats":
        handle_stats(call.message)
        bot.answer_callback_query(call.id)

    elif data == "action:help":
        handle_help(call.message)
        bot.answer_callback_query(call.id)

    elif data.startswith("cat:"):
        cat_name = data.split(":", 1)[1]
        subcats = categories.get(cat_name, {})

        markup = types.InlineKeyboardMarkup(row_width=1)
        for sub_name, flist in sorted(subcats.items()):
            label = f"📁 {sub_name} ({len(flist)})"
            markup.add(types.InlineKeyboardButton(label, callback_data=f"subcat:{cat_name}:{sub_name[:20]}"))

        markup.add(types.InlineKeyboardButton("⬅️ Back to Main Menu", callback_data="main_menu"))

        bot.edit_message_text(
            f"📂 <b>{cat_name} Sections:</b>\nChoose a topic below to view available materials:",
            chat_id,
            call.message.message_id,
            reply_markup=markup
        )

    elif data.startswith("subcat:"):
        parts = data.split(":")
        cat_name = parts[1]
        sub_prefix = parts[2]
        
        subcats = categories.get(cat_name, {})
        full_sub = None
        for k in subcats.keys():
            if k.startswith(sub_prefix):
                full_sub = k
                break

        if not full_sub:
            bot.answer_callback_query(call.id, "Section not found.")
            return

        file_list = subcats[full_sub]
        page = int(parts[3]) if len(parts) > 3 else 0
        show_file_list_page(call.message, file_list, title=f"{cat_name} > {full_sub}", page=page, callback_prefix=f"subcat:{cat_name}:{sub_prefix}")

    elif data.startswith("page:"):
        parts = data.split(":")
        q = parts[1]
        page = int(parts[2])
        results = search_files(q)
        show_file_list_page(call.message, results, title=f"Results for '{q}'", page=page, callback_prefix=f"page:{q}")

    elif data.startswith("file:"):
        file_id = data.split(":", 1)[1]
        send_file_to_user(chat_id, user_id, file_id)
        bot.answer_callback_query(call.id)

def show_file_list_page(message, file_list, title, page=0, callback_prefix=""):
    PER_PAGE = 8
    total_pages = math.ceil(len(file_list) / PER_PAGE)
    start = page * PER_PAGE
    end = min(start + PER_PAGE, len(file_list))

    curr_files = file_list[start:end]

    markup = types.InlineKeyboardMarkup(row_width=1)
    for f in curr_files:
        name = clean_name(f["name"])
        if len(name) > 38:
            name = name[:35] + "..."
        local = find_local_file(f)
        icon = "⚡" if (f["id"] in tg_cache or local) else "📄"
        markup.add(types.InlineKeyboardButton(f"{icon} {name}", callback_data=f"file:{f['id']}"))

    nav_buttons = []
    if page > 0:
        nav_buttons.append(types.InlineKeyboardButton("⬅️ Prev", callback_data=f"{callback_prefix}:{page-1}"))
    nav_buttons.append(types.InlineKeyboardButton(f"📄 {page+1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        nav_buttons.append(types.InlineKeyboardButton("Next ➡️", callback_data=f"{callback_prefix}:{page+1}"))

    if nav_buttons:
        markup.row(*nav_buttons)

    markup.add(types.InlineKeyboardButton("🏠 Main Menu", callback_data="main_menu"))

    bot.edit_message_text(
        f"📚 <b>{title}</b>\n(Showing {start+1}-{end} of {len(file_list)} items)\n\n<i>⚡ = Ready PDF Download | 📄 = Cloud Access</i>",
        message.chat.id,
        message.message_id,
        reply_markup=markup
    )

def send_file_to_user(chat_id, user_id, file_id):
    user, _ = get_or_create_user(user_id)

    target = None
    for f in files_db:
        if f["id"] == file_id:
            target = f
            break
    if not target:
        bot.send_message(chat_id, "❌ File details not found.")
        return

    name = clean_name(target["name"])
    local_path = find_local_file(target)

    user["downloads_count"] = user.get("downloads_count", 0) + 1
    save_users()

    # 1. Instant delivery via Telegram Cloud Cache
    if file_id in tg_cache:
        val = tg_cache[file_id]
        if isinstance(val, int) or (isinstance(val, dict) and "msg_id" in val):
            m_id = val["msg_id"] if isinstance(val, dict) else val
            try:
                bot.copy_message(chat_id, CHANNEL_STORAGE_ID, m_id)
                return
            except Exception as e:
                print(f"Failed to copy message {m_id} for {name}: {e}")
        elif isinstance(val, str):
            try:
                bot.send_document(
                    chat_id,
                    val,
                    caption=f"📘 <b>{name}</b>",
                    parse_mode="HTML"
                )
                return
            except Exception as e:
                print(f"Cached file_id invalid for {name}: {e}")
                tg_cache.pop(file_id, None)
                save_tg_cache()

    # 2. Local File Upload
    if local_path:
        file_size_mb = os.path.getsize(local_path) / (1024 * 1024)
        if file_size_mb <= 49.5:
            bot.send_chat_action(chat_id, "upload_document")
            msg = bot.send_message(chat_id, f"⚡ <b>Sending {name}...</b>")
            try:
                with open(local_path, "rb") as doc:
                    sent_msg = bot.send_document(
                        chat_id,
                        doc,
                        caption=f"📘 <b>{name}</b>",
                        parse_mode="HTML",
                        timeout=300
                    )
                if sent_msg and sent_msg.document:
                    tg_cache[file_id] = sent_msg.document.file_id
                    save_tg_cache()
                try:
                    bot.delete_message(chat_id, msg.message_id)
                except Exception:
                    pass
                return
            except Exception as e:
                print("Upload error:", e)
                try:
                    bot.delete_message(chat_id, msg.message_id)
                except Exception:
                    pass

    drive_link = f"https://drive.google.com/file/d/{file_id}/view?usp=sharing"
    direct_link = f"https://drive.google.com/uc?id={file_id}&export=download"

    size_str = ""
    if local_path and os.path.exists(local_path):
        size_mb = os.path.getsize(local_path) / (1024 * 1024)
        size_str = f" ({size_mb:.1f} MB)"
    elif target.get("size"):
        size_mb = target["size"] / (1024 * 1024)
        size_str = f" ({size_mb:.1f} MB)"

    markup = types.InlineKeyboardMarkup(row_width=1)
    markup.add(
        types.InlineKeyboardButton("⬇️ Direct Download PDF", url=direct_link),
        types.InlineKeyboardButton("🌐 Open in Google Drive", url=drive_link)
    )

    bot.send_message(
        chat_id,
        f"📘 <b>{name}</b>{size_str}",
        reply_markup=markup
    )

# ================= INLINE MODE HANDLER ================= #

@bot.inline_handler(lambda query: True)
def handle_inline_search(inline_query):
    q = inline_query.query.strip()
    results = []

    matches = search_files(q) if q else files_db[:20]

    for idx, f in enumerate(matches[:25]):
        name = clean_name(f["name"])
        path = clean_name(f["path"])
        fid = f["id"]

        caption = (
            f"📘 <b>{name}</b>\n\n"
            f"📁 <b>Category:</b> <code>{path}</code>\n\n"
            f"⚡ <i>Available for direct download on @{BOT_USERNAME}</i>"
        )

        markup = types.InlineKeyboardMarkup()
        markup.add(
            types.InlineKeyboardButton("📥 Download PDF via Bot", url=f"https://t.me/{BOT_USERNAME}?start=file_{fid}")
        )

        r = types.InlineQueryResultArticle(
            id=str(idx),
            title=name,
            description=path,
            input_message_content=types.InputTextMessageContent(caption, parse_mode="HTML"),
            reply_markup=markup
        )
        results.append(r)

    bot.answer_inline_query(inline_query.id, results, cache_time=10)

# ================= SEARCH & ALL-PURPOSE MESSAGE HANDLER ================= #

def search_files(query):
    q_tokens = [t.lower() for t in query.split() if t.strip()]
    matches = []
    for f in files_db:
        name_lower = clean_name(f["name"]).lower()
        path_lower = clean_name(f["path"]).lower()
        if all(token in name_lower or token in path_lower for token in q_tokens):
            matches.append(f)
    return matches

@bot.channel_post_handler(func=lambda message: True)
def handle_channel_post(message):
    print(f"🔥 CHANNEL POST DETECTED! Chat ID: {message.chat.id}, Title: {getattr(message.chat, 'title', 'Channel')}")
    try:
        bot.send_message(message.chat.id, f"✅ Storage Dump Connected! Channel ID: <code>{message.chat.id}</code>")
    except Exception as e:
        print("Failed to reply in channel:", e)

@bot.message_handler(func=lambda message: getattr(message, 'forward_from_chat', None) is not None)
def handle_forwarded_post(message):
    chat = message.forward_from_chat
    bot.reply_to(message, f"📌 <b>Detected Channel:</b> {chat.title}\n🆔 <b>Channel ID:</b> <code>{chat.id}</code>\n\n✅ Dump storage ID saved!")

@bot.message_handler(func=lambda message: True, content_types=['text', 'photo', 'document', 'video', 'audio', 'voice', 'forward'])
def handle_incoming_messages(message):
    user_id = message.from_user.id
    chat_id = message.chat.id
    first_name = message.from_user.first_name or "Student"
    username = message.from_user.username or ""

    # Check broadcast mode
    if user_id in ADMIN_IDS and chat_id in broadcast_states:
        execute_broadcast(chat_id, message)
        return

    # Check study material request mode
    if chat_id in request_states:
        del request_states[chat_id]
        req_text = message.text or "[Non-text attachment]"
        bot.send_message(
            chat_id,
            f"✅ <b>Request Received!</b>\n\n"
            f"We have noted your request for:\n<i>\"{req_text}\"</i>\n\n"
            f"Our team will search and upload it to the library soon! 📚"
        )
        now_str = datetime.datetime.now().strftime("%d %b %Y, %I:%M %p")
        u_h = f"@{username}" if username else "No username"
        alert_text = (
            "📩 <b>NEW STUDY MATERIAL REQUEST!</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 <b>Student:</b> {first_name} ({u_h})\n"
            f"🆔 <b>User ID:</b> <code>{user_id}</code>\n"
            f"📖 <b>Requested:</b>\n<i>\"{req_text}\"</i>\n"
            f"⏰ <b>Time:</b> {now_str}\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━━━"
        )
        notify_admins(alert_text)
        return

    # Normal user text search and Reply Keyboard actions
    if message.content_type == 'text':
        txt = message.text.strip()
        if txt == "🎯 IIT-JEE":
            show_category_menu(chat_id, "IIT-JEE")
            return
        elif txt == "🩺 NEET-UG":
            show_category_menu(chat_id, "NEET-UG")
            return
        elif txt == "🌟 Mix Crunch":
            show_category_menu(chat_id, "Mix Crunch")
            return
        elif txt == "🔍 Search Materials":
            bot.send_message(chat_id, "🔍 <b>Direct Book Search:</b>\nSimply send any book title, author, or topic here (e.g. <code>Physics Galaxy</code>, <code>Cengage</code>, <code>Allen</code>):", parse_mode="HTML")
            return
        elif txt == "📝 Request Material":
            start_material_request(chat_id)
            return
        elif txt == "👨‍💻 Student Support":
            markup = types.InlineKeyboardMarkup()
            markup.add(types.InlineKeyboardButton("💬 Open Chat with @athther", url="https://t.me/athther"))
            bot.send_message(
                chat_id,
                "👨‍💻 <b>STUDENT HELPDESK & SUPPORT</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                "Have any questions or issues with downloads?\n\n"
                "You can directly chat with our founder & administrator:\n"
                "👉 <b>Telegram:</b> @athther\n\n"
                "<i>Click below to open direct chat!</i>",
                reply_markup=markup,
                parse_mode="HTML"
            )
            return
        elif txt == "📊 Bot Stats":
            handle_stats(message)
            return
        elif txt == "ℹ️ Help & FAQ":
            handle_help(message)
            return
        elif txt == "🛠️ Admin Panel" and user_id in ADMIN_IDS:
            show_admin_dashboard(chat_id)
            return

        query = txt
        if len(query) < 2:
            bot.send_message(chat_id, "⚠️ Please enter at least 2 characters to search.")
            return

        results = search_files(query)
        if not results:
            markup = types.InlineKeyboardMarkup()
            markup.add(types.InlineKeyboardButton("📝 Request This Material", callback_data="action:request_material"))
            markup.add(types.InlineKeyboardButton("🏠 Back to Main Menu", callback_data="main_menu"))
            bot.send_message(
                chat_id,
                f"❌ <b>No materials found matching '{query}'.</b>\n\n"
                f"Would you like to request our team to upload this book for you?",
                reply_markup=markup
            )
            return

        msg = bot.send_message(chat_id, f"🔍 Searching library for <b>{query}</b>...")
        show_file_list_page(msg, results, title=f"Search Results for '{query}'", page=0, callback_prefix=f"page:{query}")


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-type', 'text/plain')
        self.end_headers()
        self.wfile.write(b"JEE NEET Books Bot is Running Healthy!")
    def log_message(self, format, *args):
        pass

def start_health_server():
    port = int(os.environ.get("PORT", 8080))
    try:
        server = HTTPServer(("0.0.0.0", port), HealthHandler)
        server.serve_forever()
    except Exception as e:
        print("Health server error:", e)


PIDS_DIR = os.path.join(BASE_DIR, ".pids")
_lock_fd = None
_pid_file_path = None
_shutting_down = False


def acquire_process_lock():
    """Ensure only one polling instance runs per bot token using flock + PID file."""
    global _lock_fd, _pid_file_path
    os.makedirs(PIDS_DIR, exist_ok=True)
    bot_id = TOKEN.split(":")[0] if ":" in TOKEN else "default"
    lock_path = os.path.join(PIDS_DIR, f"bot_{bot_id}.lock")
    _pid_file_path = os.path.join(PIDS_DIR, f"bot_{bot_id}.pid")

    fd = open(lock_path, "w", encoding="utf-8")
    try:
        fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, OSError):
        existing_pid = "unknown"
        if os.path.exists(_pid_file_path):
            try:
                with open(_pid_file_path, "r", encoding="utf-8") as pf:
                    existing_pid = pf.read().strip() or "unknown"
            except Exception:
                pass
        print(
            f"❌ Another instance for @{BOT_USERNAME} (bot_id={bot_id}, PID={existing_pid}) is already running. Exiting.",
            flush=True,
        )
        fd.close()
        sys.exit(1)

    _lock_fd = fd
    fd.write(str(os.getpid()))
    fd.flush()
    with open(_pid_file_path, "w", encoding="utf-8") as pf:
        pf.write(str(os.getpid()))


def release_process_lock():
    """Release flock and remove PID file on clean exit."""
    global _lock_fd
    if _pid_file_path and os.path.exists(_pid_file_path):
        try:
            with open(_pid_file_path, "r", encoding="utf-8") as pf:
                if pf.read().strip() == str(os.getpid()):
                    os.remove(_pid_file_path)
        except Exception:
            pass
    if _lock_fd is not None:
        try:
            fcntl.flock(_lock_fd.fileno(), fcntl.LOCK_UN)
            _lock_fd.close()
        except Exception:
            pass
        _lock_fd = None


def _handle_shutdown(signum, frame):
    global _shutting_down
    if _shutting_down:
        return
    _shutting_down = True
    print(f"\n🛑 Received signal {signum} for @{BOT_USERNAME}. Shutting down gracefully...", flush=True)
    try:
        bot.stop_polling()
    except Exception:
        pass
    release_process_lock()
    sys.exit(0)


if __name__ == "__main__":
    acquire_process_lock()
    atexit.register(release_process_lock)
    signal.signal(signal.SIGINT, _handle_shutdown)
    signal.signal(signal.SIGTERM, _handle_shutdown)

    threading.Thread(target=start_health_server, daemon=True).start()
    print(f"🤖 @{BOT_USERNAME} (PID {os.getpid()}) is running with Unlimited Free Access, Inline Mode & Requests...", flush=True)
    while not _shutting_down:
        try:
            bot.infinity_polling(timeout=20, long_polling_timeout=15, allowed_updates=['message', 'callback_query', 'inline_query'])
        except Exception as e:
            if _shutting_down:
                break
            print("Polling reconnecting after error:", e, flush=True)
            time.sleep(3)
