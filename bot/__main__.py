import asyncio
import logging

# FIX: Explicitly create and set the event loop for modern Python BEFORE importing pyrogram
loop = asyncio.new_event_loop()
asyncio.set_event_loop(loop)

import warnings
warnings.filterwarnings("ignore", category=DeprecationWarning)
warnings.filterwarnings("ignore", message=".*link_preview_options.*")

from .logger import setup_logging, install_loop_exception_handler
setup_logging()
install_loop_exception_handler(loop)
log = logging.getLogger("bot")
log.info("BUSHRA build: multibot-v4 (handler binding + call-stack fallback)")

from .app import Bot, main  # noqa: E402,F401


if __name__ == '__main__':
    main()
