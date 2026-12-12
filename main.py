
import os
import time
import logging
import threading
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

import requests
import telebot
from flask import Flask, jsonify


# ==================================================
# 1. LOGGING
# ==================================================

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format=(
        "%(asctime)s | %(levelname)s | "
        "%(name)s | %(message)s"
    ),
)

logger = logging.getLogger("teu_elite_bot")


# ==================================================
# 2. CONFIGURATION
# ==================================================

BOT_TOKEN = (os.getenv("BOT_TOKEN") or "").strip()

CERTVIET_API_KEY = (
    os.getenv("CERTVIET_API_KEY") or ""
).strip()

CERTVIET_API_URL = (
    os.getenv("CERTVIET_API_URL")
    or "https://certviet.vn/api"
).strip()

CERTVIET_API_METHOD = "GET"

try:
    API_TIMEOUT = max(
        3,
        min(60, int(os.getenv("API_TIMEOUT", "15"))),
    )
except (TypeError, ValueError):
    API_TIMEOUT = 15

try:
    WATCHDOG_INTERVAL = max(
        2,
        min(30, int(os.getenv("WATCHDOG_INTERVAL", "5"))),
    )
except (TypeError, ValueError):
    WATCHDOG_INTERVAL = 5


def parse_allowed_users() -> set[int]:
    raw = os.getenv("BALANCE_ALLOWED_USER_IDS", "")
    result: set[int] = set()

    for item in raw.split(","):
        item = item.strip()

        if not item:
            continue

        try:
            result.add(int(item))
        except ValueError:
            logger.warning(
                "Ignoring invalid Telegram user ID."
            )

    return result


BALANCE_ALLOWED_USER_IDS = parse_allowed_users()


def validate_api_url():
    parsed = urlparse(CERTVIET_API_URL)

    if parsed.scheme not in ("http", "https"):
        raise RuntimeError(
            "CERTVIET_API_URL must use HTTP or HTTPS."
        )

    if not parsed.netloc:
        raise RuntimeError(
            "CERTVIET_API_URL is invalid."
        )


if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing.")

if not BALANCE_ALLOWED_USER_IDS:
    logger.warning(
        "BALANCE_ALLOWED_USER_IDS is empty; "
        "/balance is disabled."
    )

validate_api_url()

bot = telebot.TeleBot(
    BOT_TOKEN,
    threaded=True,
    num_threads=4,
    parse_mode=None,
)

app = Flask(__name__)


# ==================================================
# 3. HTTP SESSION
# ==================================================

_thread_local = threading.local()


def get_http_session():
    session = getattr(_thread_local, "session", None)

    if session is None:
        session = requests.Session()
        session.headers.update({
            "Accept": "application/json",
            "User-Agent": "TEU-ELITE-BOT/2.2.2",
        })
        _thread_local.session = session

    return session


# ==================================================
# 4. POLLING STATE
# ==================================================

polling_lock = threading.Lock()
watchdog_lock = threading.Lock()

polling_thread = None
watchdog_thread = None

stop_event = threading.Event()


def is_polling_alive():
    return (
        polling_thread is not None
        and polling_thread.is_alive()
    )


def polling_loop():
    logger.info("Telegram polling thread started.")

    while not stop_event.is_set():
        try:
            bot.infinity_polling(
                skip_pending=False,
                timeout=30,
                long_polling_timeout=30,
                logger_level=logging.INFO,
            )

            if not stop_event.is_set():
                logger.warning(
                    "Telegram polling stopped unexpectedly."
                )

        except Exception:
            if not stop_event.is_set():
                logger.exception(
                    "Telegram polling failed with full traceback."
                )

        if stop_event.is_set():
            break

        logger.info(
            "Retrying Telegram polling in 5 seconds."
        )
        stop_event.wait(5)

    logger.info("Telegram polling thread exited.")


def start_polling_thread_locked():
    global polling_thread

    if is_polling_alive():
        return

    polling_thread = threading.Thread(
        target=polling_loop,
        name="telegram-polling",
        daemon=True,
    )

    polling_thread.start()

    logger.info("Telegram polling thread launched.")


def watchdog_loop():
    logger.info(
        "Telegram watchdog started. Interval: %s seconds.",
        WATCHDOG_INTERVAL,
    )

    while not stop_event.is_set():
        stop_event.wait(WATCHDOG_INTERVAL)

        if stop_event.is_set():
            break

        with polling_lock:
            if not is_polling_alive():
                logger.warning(
                    "Polling thread stopped. Restarting."
                )
                start_polling_thread_locked()


def ensure_bot_background_services():
    global watchdog_thread

    if os.environ.get("WERKZEUG_RUN_MAIN") == "false":
        return

    with polling_lock:
        start_polling_thread_locked()

    with watchdog_lock:
        if (
            watchdog_thread is None
            or not watchdog_thread.is_alive()
        ):
            watchdog_thread = threading.Thread(
                target=watchdog_loop,
                name="telegram-watchdog",
                daemon=True,
            )
            watchdog_thread.start()


# ==================================================
# 5. FLASK ROUTES
# ==================================================

@app.route("/", methods=["GET"])
def home():
    return jsonify({
        "name": "TEU ELITE BOT",
        "status": "running",
        "version": "2.2.2",
    }), 200


@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "telegram_configured": bool(BOT_TOKEN),
        "api_configured": bool(CERTVIET_API_KEY),
        "allowed_users_count": len(
            BALANCE_ALLOWED_USER_IDS
        ),
        "polling_active": is_polling_alive(),
    }), 200


@app.route("/ready", methods=["GET"])
def ready():
    active = is_polling_alive()
    ready_status = bool(BOT_TOKEN) and active

    return jsonify({
        "ready": ready_status,
        "polling_active": active,
    }), 200 if ready_status else 503


# ==================================================
# 6. CERTVIET API
# ==================================================

class CertVietAPIError(Exception):
    pass


def certviet_request(action: str) -> dict:
    if not CERTVIET_API_KEY:
        raise CertVietAPIError(
            "API Key chưa được cấu hình."
        )

    if action != "get-balance":
        raise CertVietAPIError(
            "Action không được hỗ trợ."
        )

    params = {
        "api_key": CERTVIET_API_KEY,
        "action": action,
    }

    try:
        response = get_http_session().get(
            CERTVIET_API_URL,
            params=params,
            timeout=API_TIMEOUT,
        )

        response.raise_for_status()

    except requests.Timeout as exc:
        logger.warning("CertViet API timeout.")
        raise CertVietAPIError(
            "Máy chủ API phản hồi quá thời gian."
        ) from exc

    except requests.HTTPError as exc:
        status = (
            exc.response.status_code
            if exc.response is not None
            else "unknown"
        )

        logger.warning(
            "CertViet API HTTP error: %s",
            status,
        )

        raise CertVietAPIError(
            "Máy chủ API trả về lỗi HTTP."
        ) from exc

    except requests.RequestException as exc:
        logger.warning(
            "CertViet API connection failed: %s",
            type(exc).__name__,
        )

        raise CertVietAPIError(
            "Không thể kết nối máy chủ API."
        ) from exc

    try:
        data = response.json()
    except ValueError as exc:
        raise CertVietAPIError(
            "Dữ liệu API không phải JSON hợp lệ."
        ) from exc

    if not isinstance(data, dict):
        raise CertVietAPIError(
            "Cấu trúc dữ liệu API không hợp lệ."
        )

    return data


# ==================================================
# 7. FORMAT HELPERS
# ==================================================

def format_number(value):
    if value is None or value == "":
        return "N/A"

    if isinstance(value, bool):
        return str(value)

    try:
        cleaned = str(value).replace(",", "").strip()
        number = Decimal(cleaned)

        if not number.is_finite():
            return "N/A"

        if number == 0:
            return "0"

        normalized = number.normalize()
        fixed = format(normalized, "f")

        if "." in fixed:
            fixed = fixed.rstrip("0").rstrip(".")

        parts = fixed.split(".")
        integer = f"{int(parts[0]):,}"

        if len(parts) == 2 and parts[1]:
            return f"{integer}.{parts[1]}"

        return integer

    except (
        InvalidOperation,
        ValueError,
        TypeError,
    ):
        return str(value)


# ==================================================
# 8. TELEGRAM HELPERS
# ==================================================

def safe_reply(message, text):
    try:
        return bot.reply_to(message, text)

    except Exception:
        logger.exception(
            "Telegram reply failed. Chat ID: %s",
            message.chat.id,
        )

        try:
            return bot.send_message(
                message.chat.id,
                text,
            )

        except Exception:
            logger.exception(
                "Telegram fallback send failed."
            )
            return None


def safe_edit_or_reply(
    original_message,
    status_message,
    text,
):
    if status_message is not None:
        try:
            return bot.edit_message_text(
                text,
                chat_id=status_message.chat.id,
                message_id=status_message.message_id,
            )

        except Exception:
            logger.debug(
                "Message edit failed; using reply."
            )

    return safe_reply(original_message, text)


def is_balance_authorized(message):
    user = message.from_user

    if user is None:
        return False

    return user.id in BALANCE_ALLOWED_USER_IDS


# ==================================================
# 9. START
# ==================================================

@bot.message_handler(commands=["start"])
def start_command(message):
    safe_reply(
        message,
        "👑 TEU ELITE\n\n"
        "Chào mừng bạn đến với TEU ELITE BOT.\n\n"
        "📌 DANH SÁCH LỆNH\n\n"
        "💰 /balance - Kiểm tra số dư API\n"
        "📦 /services - Trạng thái dịch vụ\n"
        "🛒 /buy - Thông tin hỗ trợ\n"
        "🔎 /check - Hướng dẫn tra cứu\n"
        "📥 /download - Thông tin hỗ trợ\n"
        "🏓 /ping - Kiểm tra phản hồi bot\n"
        "🆔 /id - Thông tin tài khoản\n"
        "ℹ️ /help - Hướng dẫn sử dụng\n\n"
        "TEU ELITE | Official Bot"
    )


# ==================================================
# 10. HELP
# ==================================================

@bot.message_handler(commands=["help"])
def help_command(message):
    safe_reply(
        message,
        "📚 TEU ELITE – TRỢ GIÚP\n\n"
        "/start - Khởi động bot\n"
        "/balance - Kiểm tra số dư API\n"
        "/services - Trạng thái dịch vụ\n"
        "/buy - Thông tin hỗ trợ\n"
        "/check - Hướng dẫn tra cứu\n"
        "/ping - Kiểm tra phản hồi\n"
        "/id - Xem User ID và Chat ID"
    )


# ==================================================
# 11. PING
# ==================================================

@bot.message_handler(commands=["ping"])
def ping_command(message):
    started = time.monotonic()

    sent = safe_reply(
        message,
        "🏓 Pong! Đang kiểm tra..."
    )

    elapsed = round(
        (time.monotonic() - started) * 1000,
        2,
    )

    safe_edit_or_reply(
        message,
        sent,
        (
            "🏓 TEU ELITE – PONG\n\n"
            f"⏱ Thời gian xử lý: {elapsed} ms\n"
            f"🤖 Polling: "
            f"{'Online' if is_polling_alive() else 'Offline'}"
        ),
    )


# ==================================================
# 12. ID
# ==================================================

@bot.message_handler(commands=["id"])
def id_command(message):
    user = message.from_user

    user_id = user.id if user else "N/A"

    username = (
        f"@{user.username}"
        if user and user.username
        else "Không có"
    )

    safe_reply(
        message,
        "🆔 TEU ELITE – USER INFORMATION\n\n"
        f"• User ID: {user_id}\n"
        f"• Username: {username}\n"
        f"• Chat ID: {message.chat.id}\n"
        f"• Chat type: {message.chat.type}"
    )


# ==================================================
# 13. BALANCE
# ==================================================

@bot.message_handler(commands=["balance"])
def balance_command(message):
    if not is_balance_authorized(message):
        safe_reply(
            message,
            "🔒 Bạn không có quyền xem số dư API.\n"
            "Vui lòng liên hệ quản trị viên."
        )
        return

    loading = safe_reply(
        message,
        "⏳ Đang kiểm tra số dư API..."
    )

    try:
        data = certviet_request("get-balance")

        code = str(data.get("code", "")).strip()

        if code != "0":
            logger.warning(
                "Balance request rejected. API code: %s",
                code,
            )

            safe_edit_or_reply(
                message,
                loading,
                "⚠️ API chưa trả về số dư hợp lệ."
            )
            return

        raw_data = data.get("data")

        if not isinstance(raw_data, dict):
            raise CertVietAPIError(
                "Dữ liệu số dư không đúng cấu trúc."
            )

        balance = format_number(
            raw_data.get("balance")
        )

        total = format_number(
            raw_data.get("balance_total")
        )

        discount = format_number(
            raw_data.get("discount")
        )

        safe_edit_or_reply(
            message,
            loading,
            (
                "💰 TEU ELITE – API BALANCE\n\n"
                f"• Số dư: {balance}\n"
                f"• Tổng số dư: {total}\n"
                f"• Chiết khấu: {discount}\n\n"
                "🔐 Thông tin tài khoản được bảo vệ."
            ),
        )

    except CertVietAPIError as exc:
        logger.warning(
            "Balance request failed: %s",
            exc,
        )

        safe_edit_or_reply(
            message,
            loading,
            f"⚠️ {exc}"
        )

    except Exception:
        logger.exception(
            "Unexpected balance command error."
        )

        safe_edit_or_reply(
            message,
            loading,
            "⚠️ Đã xảy ra lỗi hệ thống."
        )


# ==================================================
# 14. SERVICES
# ==================================================

@bot.message_handler(commands=["services"])
def services_command(message):
    safe_reply(
        message,
        "📦 TEU ELITE – SERVICE STATUS\n\n"
        "Hệ thống đang xác minh thông tin dịch vụ.\n\n"
        "Trạng thái: Đang cập nhật\n"
        "Giao dịch: Chưa kích hoạt"
    )


# ==================================================
# 15. BUY
# ==================================================

@bot.message_handler(commands=["buy"])
def buy_command(message):
    safe_reply(
        message,
        "🛒 TEU ELITE STORE\n\n"
        "Chức năng giao dịch hiện chưa được kích hoạt."
    )


# ==================================================
# 16. CHECK
# ==================================================

@bot.message_handler(commands=["check"])
def check_command(message):
    safe_reply(
        message,
        "🔎 TEU ELITE – TRA CỨU\n\n"
        "Chức năng tra cứu hiện chưa được kích hoạt."
    )


# ==================================================
# 17. DOWNLOAD
# ==================================================

@bot.message_handler(commands=["download"])
def download_command(message):
    safe_reply(
        message,
        "📥 TEU ELITE – DOWNLOAD\n\n"
        "Chức năng tải xuống hiện chưa được kích hoạt."
    )


# ==================================================
# 18. UNKNOWN COMMAND
# ==================================================

@bot.message_handler(
    func=lambda message: bool(
        message.text
        and message.text.strip().startswith("/")
    )
)
def unknown_command(message):
    safe_reply(
        message,
        "❓ Lệnh không hợp lệ.\n\n"
        "Nhập /help để xem danh sách lệnh."
    )


# ==================================================
# 19. START BACKGROUND SERVICES
# ==================================================

ensure_bot_background_services()


# ==================================================
# 20. LOCAL DEVELOPMENT
# ==================================================

if __name__ == "__main__":
    port = int(os.getenv("PORT", "8080"))

    logger.info(
        "Starting TEU ELITE Flask server on port %s",
        port,
    )

    app.run(
        host="0.0.0.0",
        port=port,
        debug=False,
        use_reloader=False,
    )
