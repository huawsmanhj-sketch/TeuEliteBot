
def polling_loop() -> None:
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

        logger.info("Retrying Telegram polling in 5 seconds.")
        stop_event.wait(5)

    logger.info("Telegram polling thread exited.")
