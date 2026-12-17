import asyncio
import json
import os
import re
import time
import aiohttp
from aiohttp import web
from TikTokLive import TikTokLiveClient
from TikTokLive.events import EnvelopeEvent, RoomUserSeqEvent

# ==========================================
# 1. إعدادات البوت الأساسية (التوكن مربوط وجاهز)
# ==========================================
TELEGRAM_TOKEN = "9047800107:AAH1jeLYMd5kpA11fiRP-PhuOp6E6XiEJsQ"
ADMIN_ID = ""

# ==========================================
# 2. إعدادات السرعة والانطلاق المبكر (150 مسار + 1.8 ثانية + 20 لايف أو 2.5 دقيقة)
# ==========================================
MAX_USERS = 100              # أقصى عدد حسابات (100 ID)
MAX_CONCURRENT_ROOMS = 150   # 150 مسار متوازي (مثالي للاستضافة المجانية)
SCAN_TIMEOUT_SEC = 1.8       # فحص اللايف في ثانية و8 أجزاء من الثانية
WARMUP_SECONDS = 150         # أقصى مدة تحمية (دقيقتين ونص) مرة واحدة عند التشغيل
EARLY_LAUNCH_CHAIN = 20      # الانطلاق المبكر فوراً إذا اكتملت سلسلة 20 لايف بفرق 7-8 ثواني
HARD_MAX_VIEWERS = 150       # سقف نهائي صارم: ممنوع أي لايف 150 مشاهد أو أكثر

DEFAULT_USER_CONFIG = {
    "max_viewers": 150,      # أقصى حد للمستخدم (لا يتجاوز 150 نهائياً)
    "alert_before_sec": 7,   # التنبيه قبل الفتح بـ 7 ثواني
    "min_gap_sec": 7,        # أقل فرق زمني بين الصناديق لهذا الحساب (7 ثواني)
    "max_gap_sec": 8,        # أقصى فرق زمني (8 ثواني)
    "min_diamonds": 0,       # أقل عدد ماس في الصندوق
    "active": True
}

PRIORITY_ACCOUNTS = [
    "shaddad_live", "abu_noura_pk", "ksa_live_top", "uae_star_live",
    "usa_pk_king", "live_gifts_usa", "arab_live_stars", "riyadh_pk_live",
    "dubai_vip_live", "usa_treasure_live", "khaleej_pk_stars", "american_live_hub"
]

USERS_FILE = "users_config.json"
ADMIN_FILE = "admin_id.txt"

users_config = {}
user_scheduled_times = {}
user_sent_counts = {}

priority_queue = asyncio.Queue()
general_rooms_queue = asyncio.Queue()
active_monitoring = set()

boxes_pool = {}
claimed_lives = {}
pool_lock = asyncio.Lock()

total_scanned_count = 0
bot_start_time = time.time()
warmup_completed = False


def load_data():
    global users_config, ADMIN_ID
    if os.path.exists(ADMIN_FILE):
        try:
            with open(ADMIN_FILE, "r", encoding="utf-8") as f:
                ADMIN_ID = f.read().strip()
        except Exception:
            pass
    if os.path.exists(USERS_FILE):
        try:
            with open(USERS_FILE, "r", encoding="utf-8") as f:
                users_config = json.load(f)
        except Exception:
            users_config = {}

    if ADMIN_ID.isdigit() and ADMIN_ID not in users_config:
        users_config[ADMIN_ID] = DEFAULT_USER_CONFIG.copy()

    for uid in users_config:
        if users_config[uid].get("max_viewers", 150) > HARD_MAX_VIEWERS:
            users_config[uid]["max_viewers"] = HARD_MAX_VIEWERS
        user_scheduled_times[uid] = []
        user_sent_counts[uid] = 0


def save_data():
    try:
        with open(USERS_FILE, "w", encoding="utf-8") as f:
            json.dump(users_config, f, indent=2)
        if ADMIN_ID:
            with open(ADMIN_FILE, "w", encoding="utf-8") as f:
                f.write(str(ADMIN_ID))
    except Exception:
        pass


def get_longest_ready_chain_length(now):
    valid_times = sorted([
        b["unpack_at"] for b in boxes_pool.values()
        if b["unpack_at"] > (now + 7) and b["viewers"] < HARD_MAX_VIEWERS
    ])
    if not valid_times:
        return 0

    best_chain = 1
    for i in range(len(valid_times)):
        chain = 1
        last_t = valid_times[i]
        for j in range(i + 1, len(valid_times)):
            diff = valid_times[j] - last_t
            if diff >= 7:
                chain += 1
                last_t = valid_times[j]
        if chain > best_chain:
            best_chain = chain
    return best_chain


async def handle_ping(request):
    status = "Active Ranked Dispatching" if warmup_completed else "Warming Up (Building 20-Chain)"
    under_50 = sum(1 for b in boxes_pool.values() if b["viewers"] < 50)
    under_100 = sum(1 for b in boxes_pool.values() if 50 <= b["viewers"] < 100)
    under_150 = sum(1 for b in boxes_pool.values() if 100 <= b["viewers"] < 150)
    return web.Response(
        text=(
            f"Status: {status} | Scanned: {total_scanned_count} | "
            f"Pool (0-49: {under_50}, 50-99: {under_100}, 100-149: {under_150}) | "
            f"Active Workers: {len(active_monitoring)}/{MAX_CONCURRENT_ROOMS} | Users: {len(users_config)}/{MAX_USERS}"
        )
    )


async def start_web_server():
    app = web.Application()
    app.router.add_get('/', handle_ping)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT", 8080))
    site = web.TCPSite(runner, '0.0.0.0', port)
    await site.start()


async def send_telegram(chat_id, message):
    url = f"https://telegram.org{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": int(chat_id),
        "text": message,
        "disable_web_page_preview": True
    }
    async with aiohttp.ClientSession() as session:
        try:
            await session.post(url, json=payload, timeout=5)
        except Exception:
            pass


async def admin_control_panel():
    global ADMIN_ID
    offset = 0
    url = f"https://telegram.org{TELEGRAM_TOKEN}/getUpdates"
    async with aiohttp.ClientSession() as session:
        while True:
            try:
                async with session.get(url, params={"offset": offset, "timeout": 30}, timeout=35) as resp:
                    data = await resp.json()
                    for update in data.get("result", []):
                        offset = update["update_id"] + 1
                        msg = update.get("message", {})
                        sender_id = str(msg.get("chat", {}).get("id", ""))
                        text = msg.get("text", "").strip()

                        if not sender_id:
                            continue

                        if not ADMIN_ID:
                            ADMIN_ID = sender_id
                            if ADMIN_ID not in users_config:
                                users_config[ADMIN_ID] = DEFAULT_USER_CONFIG.copy()
                                user_scheduled_times[ADMIN_ID] = []
                                user_sent_counts[ADMIN_ID] = 0
                            save_data()
                            await send_telegram(
                                ADMIN_ID,
                                f"✅ تم تفعيلك كأدمن! (ID: {ADMIN_ID})\n"
                                f"🚀 البوت شغال:\n"
                                f"• يبدأ الإرسال فوراً أول ما يظبط سلسلة 20 لايف بفرق 7-8 ثواني (أو بحد أقصى دقيقتين ونص)."
                            )

                        if sender_id != ADMIN_ID:
                            if text == "/start":
                                await send_telegram(sender_id, "⛔ هذا البوت خاص.")
                            continue

                        if text in ("/start", "/help"):
                            elapsed = int(time.time() - bot_start_time)
                            if warmup_completed:
                                status_txt = "الإرسال المستمر نشط الآن ✅"
                            else:
                                rem = max(0, WARMUP_SECONDS - elapsed)
                                status_txt = f"جاري التجميع (باقي {rem} ث أو اكتمال 20 لايف)"
                            help_msg = (
                                f"🎛️ لوحة التحكم (ID: {ADMIN_ID}):\n"
                                f"📡 الحالة: {status_txt}\n\n"
                                "➕ إضافة حساب:\n/add 123456789\n\n"
                                "⚙️ تخصيص إعدادات حساب:\n"
                                "/set ID viewers 150 (أقصى مشاهدين - الحد الأقصى 150)\n"
                                "/set ID alert 7 (التنبيه قبل الفتح)\n"
                                "/set ID gap 7 (الفرق الزمني)\n"
                                "/set ID diamonds 0 (أقل ماس)\n\n"
                                "🔍 عرض إعدادات حساب:\n/info 123456789\n\n"
                                "➖ حذف حساب:\n/del 123456789\n\n"
                                "📋 عرض كل الحسابات:\n/list\n\n"
                                f"📦 صناديق المخزن: {len(boxes_pool)}\n"
                                f"⚡ المفحوص: {total_scanned_count} | نشط: {len(active_monitoring)}"
                            )
                            await send_telegram(ADMIN_ID, help_msg)

                        elif text.startswith("/add "):
                            new_id = text.replace("/add ", "").strip()
                            if new_id.isdigit():
                                if new_id in users_config:
                                    await send_telegram(ADMIN_ID, f"⚠️ موجود بالفعل: {new_id}")
                                elif len(users_config) >= MAX_USERS:
                                    await send_telegram(ADMIN_ID, f"❌ القائمة مكتملة ({MAX_USERS}/{MAX_USERS})")
                                else:
                                    users_config[new_id] = DEFAULT_USER_CONFIG.copy()
                                    user_scheduled_times[new_id] = []
                                    avg_sent = min(user_sent_counts.values()) if user_sent_counts else 0
                                    user_sent_counts[new_id] = avg_sent
                                    save_data()
                                    await send_telegram(ADMIN_ID, f"✅ تمت إضافة {new_id} ({len(users_config)}/{MAX_USERS})")
                            else:
                                await send_telegram(ADMIN_ID, "❌ اكتب الرقم صح بعد /add")

                        elif text.startswith("/set "):
                            parts = text.split()
                            if len(parts) == 4 and parts[1] in users_config and parts[3].isdigit():
                                target_id, key, val = parts[1], parts[2].lower(), int(parts[3])
