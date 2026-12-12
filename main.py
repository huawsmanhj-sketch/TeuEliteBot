
import os
import logging
import threading
import requests
import telebot

from flask import Flask, jsonify

# =========================
# CONFIG
# =========================

BOT_TOKEN = os.getenv("BOT_TOKEN")
CERTVIET_API_KEY = os.getenv("CERTVIET_API_KEY")
CERTVIET_API_URL = os.getenv("CERTVIET_API_URL")

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing")

bot = telebot.TeleBot(BOT_TOKEN)
app = Flask(__name__)


# =========================
# FLASK SERVER
# =========================

@app.route("/")
def home():
    return jsonify({
        "name": "TeuEliteBot",
        "status": "running"
    })


@app.route("/health")
def health():
    return jsonify({"status": "ok"})


# =========================
# CERTVIET API
# =========================

def certviet_request(action):
    if not CERTVIET_API_KEY or not CERTVIET_API_URL:
        raise RuntimeError("CertViet API not configured")

    response = requests.get(
        CERTVIET_API_URL,
        params={
            "api_key": CERTVIET_API_KEY,
            "action": action
        },
        timeout=20
    )

    response.raise_for_status()
    return response.json()


# =========================
# TELEGRAM COMMANDS
# =========================

@bot.message_handler(commands=["start"])
def start(message):
    bot.reply_to(
        message,
        "👑 WELCOME TO TEU ELITE\n\n"
        "Chào mừng bạn đến với TeuEliteBot!\n\n"
        "💰 /balance - Kiểm tra số dư\n"
        "📦 /services - Danh sách dịch vụ\n"
        "🛒 /buy - Hướng dẫn mua hàng\n"
        "🔎 /check - Kiểm tra đơn hàng\n"
        "📥 /download - Hướng dẫn nhận sản phẩm"
    )


@bot.message_handler(commands=["balance"])
def balance(message):
    try:
        data = certviet_request("balance")
        bot.reply_to(message, f"💰 SỐ DƯ:\n{data}")
    except Exception:
        logger.exception("Balance error")
        bot.reply_to(message, "⚠️ Không thể kiểm tra số dư.")


@bot.message_handler(commands=["services"])
def services(message):
    try:
        data = certviet_request("services")
        bot.reply_to(message, f"📦 DỊCH VỤ:\n{data}")
    except Exception:
        logger.exception("Services error")
        bot.reply_to(message, "⚠️ Không thể tải danh sách dịch vụ.")


@bot.message_handler(commands=["buy"])
def buy(message):
    bot.reply_to(
        message,
        "🛒 TEU ELITE STORE\n\n"
        "Chức năng mua hàng sẽ được kích hoạt "
        "sau khi xác nhận API và thanh toán."
    )


@bot.message_handler(commands=["check"])
def check(message):
    bot.reply_to(
        message,
        "🔎 Vui lòng cung cấp mã đơn hàng.\n"
        "Chức năng tra cứu đang chờ tích hợp."
    )


@bot.message_handler(commands=["download"])
def download(message):
    bot.reply_to(
        message,
        "📥 Vui lòng kiểm tra trạng thái đơn hàng "
        "để nhận sản phẩm hợp pháp."
    )


# =========================
# START TELEGRAM POLLING
# =========================

def start_bot():
    logger.info("TeuEliteBot is starting...")

    bot.infinity_polling(
        skip_pending=True,
        timeout=30,
        long_polling_timeout=30
    )


bot_thread = threading.Thread(
    target=start_bot,
    daemon=True
)
bot_thread.start()


# =========================
# RUN FLASK
# =========================

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)

