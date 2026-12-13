
import os
import time
import logging
import threading
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

import requests
import telebot
from telebot.apihelper import ApiTelegramException
from flask import Flask, jsonify


# ==================================================
# 1. LOGGING
# ==================================================

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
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

try:
    API_TIMEOUT = max(
        3, min(60, int(os.getenv("API_TIMEOUT", "15")))
    )
except (TypeError, ValueError):
    API_TIMEOUT = 15


def parse_allowed_users():
    raw = os.getenv("BALANCE_ALLOWED_USER_IDS", "")
    result = set()

    for item in raw.split(","):
        item = item.strip()

        if not item:
            continue

        try:
            result.add(int(item))
        except ValueError:
            logger.warning("Ignoring invalid Telegram user ID.")

    return result


BALANCE_ALLOWED_USER_IDS = parse_allowed_users()


def validate_api_url():
    parsed = urlparse(CERTVIET_API_URL)

    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise RuntimeError("CERTVIET_API_URL is invalid.")


if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing.")

validate_api_url()

if not BALANCE_ALLOWED_USER_IDS:
    logger.warning("/balance disabled: no authorized user IDs.")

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
            "User-Agent": "TEU-ELITE-BOT/2.3.0",
        })
        _thread_local.session = session

    return session


# ==================================================
# 4. TELEGRAM POLLING
# ==================================================

polling_thread = None
polling_lock = threading.Lock()

stop_event = threading.Event()
auth_failed_event = threading.Event()
telegram_authenticated_event = threading.Event()


def is_polling_alive():
    return (
        polling_thread is not None
        and polling_thread.is_alive()
    )


def telegram_polling_loop():
    logger.info("Telegram polling thread started.")

    # Kiểm tra token trước khi polling
    try:
        me = bot.get_me()

        telegram_authenticated_event.set()

        logger.info(
            "Telegram authentication successful. "
            "Username: @%s | Bot ID: %s",
            me.username,
            me.id,
        )

    except ApiTelegramException as exc:
        if getattr(exc, "error_code", None) == 401:
            auth_failed_event.set()
            logger.critical(
                "Telegram authentication failed: HTTP 401. "
                "Check BOT_TOKEN in Render Environment."
            )
            return

        logger.exception("Telegram authentication API error.")
        return

    except Exception:
        logger.exception("Telegram connection check failed.")
        return

    while not stop_event.is_set():
        try:
            logger.info("Starting Telegram polling.")

            bot.infinity_polling(
                skip_pending=False,
                timeout=30,
                long_polling_timeout=30,
                logger_level=logging.INFO,
            )

            if not stop_event.is_set():
                logger.warning(
                    "Telegram polling returned unexpectedly."
                )

        except ApiTelegramException as exc:
            if getattr(exc, "error_code", None) == 401:
                auth_failed_event.set()
                logger.critical(
                    "Telegram returned HTTP 401. "
                    "Polling stopped."
                )
                return

            logger.exception("Telegram API polling error.")

        except Exception:
            logger.exception("Unexpected polling error.")

        if stop_event.is_set():
            break

        logger.info("Retrying polling in 5 seconds.")
        stop_event.wait(5)

    logger.info("Telegram polling thread exited.")


def start_polling():
    global polling_thread

    with polling_lock:
        if is_polling_alive():
            logger.info("Polling thread already running.")
            return

        if auth_failed_event.is_set():
            logger.error(
                "Polling disabled because authentication failed."
            )
            return

        polling_thread = threading.Thread(
            target=telegram_polling_loop,
            name="telegram-polling",
            daemon=True,
        )

        polling_thread.start()
        logger.info("Telegram polling thread launched.")


# ==================================================
# 5. FLASK ROUTES
# ==================================================

@app.route("/", methods=["GET"])
def home():
    return jsonify({
        "name": "TEU ELITE BOT",
        "status": "running",
        "version": "2.3.0",
    }), 200


@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "telegram_configured": bool(BOT_TOKEN),
        "telegram_authenticated": (
            telegram_authenticated_event.is_set()
        ),
        "telegram_auth_failed": auth_failed_event.is_set(),
        "api_configured": bool(CERTVIET_API_KEY),
        "allowed_users_count": len(
            BALANCE_ALLOWED_USER_IDS
        ),
        "polling_active": is_polling_alive(),
    }), 200


@app.route("/ready", methods=["GET"])
def ready():
    authenticated = telegram_authenticated_event.is_set()
    active = is_polling_alive()

    ready_status = (
        bool(BOT_TOKEN)
        and authenticated
        and active
        and not auth_failed_event.is_set()
    )

    return jsonify({
        "ready": ready_status,
        "telegram_authenticated": authenticated,
        "polling_active": active,
    }), 200 if ready_status else 503


# ==================================================
# 6. CERTVIET API - READ ONLY BALANCE
# ==================================================

class CertVietAPIError(Exception):
    pass


def certviet_request(action):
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
        "action": "get-balance",
    }

    try:
        response = get_http_session().get(
            CERTVIET_API_URL,
            params=params,
            timeout=API_TIMEOUT,
        )

        response.raise_for_status()

    except requests.Timeout as exc:
        raise CertVietAPIError(
            "Máy chủ API phản hồi quá thời gian."
        ) from exc

    except requests.HTTPError as exc:
        status = (
            exc.response.status_code
            if exc.response is not None
            else "unknown"
        )

        logger.warning("CertViet HTTP error: %s", status)

        raise CertVietAPIError(
            "Máy chủ API trả về lỗi HTTP."
        ) from exc

    except requests.RequestException as exc:
        logger.warning(
            "CertViet connection error: %s",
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

        fixed = format(number.normalize(), "f")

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
# 8. TELEGRAM MESSAGE HELPERS
# ==================================================

def safe_reply(message, text):
    try:
        return bot.reply_to(message, text)

    except Exception:
        logger.exception("Telegram reply failed.")

        try:
            return bot.send_message(message.chat.id, text)

        except Exception:
            logger.exception("Telegram fallback reply failed.")
            return None


def safe_edit_or_reply(original, status_message, text):
    if status_message is not None:
        try:
            return bot.edit_message_text(
                text,
                chat_id=status_message.chat.id,
                message_id=status_message.message_id,
            )

        except Exception:
            logger.debug("Message edit failed; using reply.")

    return safe_reply(original, text)


def is_balance_authorized(message):
    user = message.from_user

    return (
        user is not None
        and user.id in BALANCE_ALLOWED_USER_IDS
    )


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

        if str(data.get("code", "")).strip() != "0":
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

        balance = format_number(raw_data.get("balance"))
        total = format_number(raw_data.get("balance_total"))
        discount = format_number(raw_data.get("discount"))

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
        logger.warning("Balance request failed: %s", exc)

        safe_edit_or_reply(
            message,
            loading,
            f"⚠️ {exc}"
        )

    except Exception:
        logger.exception("Unexpected balance command error.")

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

start_polling()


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
