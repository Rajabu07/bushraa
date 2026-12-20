"""
The Bot client + the two ways to run it:

  * single-bot mode  (BOT_TOKEN)                    -> exactly like the original project
  * multi-bot mode   (BOT_TOKEN_1, BOT_TOKEN_2 ...) -> bot/runner.py, ONE process, ONE service
"""
import asyncio
import functools
import logging

from pyromod import listen  # noqa: F401  (must be imported before a Client is created)
from pyrogram import Client

from .config import Config
from .context import CURRENT, bind_handler, enter as _enter, is_multi
from .database import Database
from helpers.utils import spawn

log = logging.getLogger("bot")


def _install_handler_binding():
    """
    Every Pyrogram handler created while in multi-bot mode (plugins are imported when the first
    bot starts) is bound to the bot that receives the update - see bot.context.bind_handler.
    No effect in single-bot mode.
    """
    try:
        from pyrogram.handlers.handler import Handler
    except Exception:       # pragma: no cover
        return
    if getattr(Handler, "_bot_ctx_patched", False):
        return
    original_init = Handler.__init__

    def init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        if is_multi():
            bind_handler(self)

    Handler.__init__ = init
    Handler._bot_ctx_patched = True


_install_handler_binding()


class Bot(Client):
    """
    One Telegram bot. In multi-bot mode create it (and start it) inside the bot's own task,
    with bot.context.CURRENT set - bot/runner.py does that for you.
    """

    def __init__(self, profile=None, serve_web=True):
        # Every bot needs its own session file, otherwise two bots would fight over it.
        session_name = f"Acceptor_{profile.key}" if profile is not None else "Acceptor"
        # Read this bot's own settings directly - construction must not depend on any task context
        cfg = (lambda k: profile.settings[k]) if profile is not None else (lambda k: getattr(Config, k))
        super().__init__(
            session_name,
            api_id=cfg("api_id"),
            api_hash=cfg("api_hash"),
            bot_token=cfg("bot_token"),
            plugins=dict(root="bot/plugins"),
            workers=100,
            sleep_threshold=10
        )
        self.bot_profile = profile
        self.serve_web = serve_web              # multi-bot mode: ONE shared web server (runner starts it)
        self.db = Database(cfg("database_url"), cfg("db_name"))
        self._web_runner = None
        self._worker_tasks = []

    def add_handler(self, handler, group=0):
        if getattr(self, "bot_profile", None) is not None:      # multi-bot mode only
            bind_handler(handler)
        return super().add_handler(handler, group)

    async def _bind_registered_handlers(self):
        """Safety net: bind any handler that was registered some other way (Pyrogram adds them
        to the dispatcher asynchronously, so look a few times)."""
        groups = getattr(getattr(self, "dispatcher", None), "groups", None)
        if groups is None or getattr(self, "bot_profile", None) is None:
            return
        for _ in range(10):
            for group in list(groups.values()):
                for handler in list(group):
                    bind_handler(handler)
            await asyncio.sleep(0.1)
        total = sum(len(g) for g in groups.values())
        bound = sum(1 for g in groups.values() for h in g if getattr(h, "_bot_ctx_bound", False))
        log.info("Bot %s: %d/%d handlers bound to this bot's context", self.bot_profile.key, bound, total)

    async def start(self):
        _enter(self)
        await super().start()
        # Clean duplicates and create database indexes to prevent high MongoDB read costs
        try:
            await self.db.clean_duplicates()
            await self.db.load_banned()
        except Exception as e:
            log.error(f"Failed to create indexes: {e}")

        await self._bind_registered_handlers()
        self.me = await self.get_me()
        log.info(f"Bot started as {self.me.first_name} (@{self.me.username}) - ready to accept requests")

        # Background workers (each one is isolated: a failure in one never stops the bot)
        self._start_worker("bot.plugins.owner_session_manager", "monitor_userbot_session", "userbot-monitor")
        self._start_worker("bot.plugins.owner_channel_post", "auto_delete_worker", "auto-delete")
        self._start_worker("helpers.followup_helper", "followup_worker", "followup")

        # Web server for Railway health checks + optional webhook (single-bot mode only here)
        if self.serve_web:
            try:
                from .webserver import start_web_server
                self._web_runner = await start_web_server(self)
            except Exception as e:
                log.warning(f"Web server could not start: {e}")
        return self

    def _start_worker(self, module_name, func_name, task_name):
        try:
            module = __import__(module_name, fromlist=[func_name])
            func = getattr(module, func_name)

            async def run_worker():
                _enter(self)            # workers belong to this bot, whatever task they were created from
                await func(self)

            self._worker_tasks.append(spawn(run_worker(), name=task_name))
        except Exception as e:
            log.warning(f"Could not start worker {task_name}: {e}")

    async def stop(self, *args):
        _enter(self)
        # Stop this bot's own workers first (a restarted bot must not leave duplicates behind)
        for task in self._worker_tasks:
            task.cancel()
        self._worker_tasks = []
        if self._web_runner:
            try:
                await self._web_runner.cleanup()
            except Exception:
                pass
        try:
            from helpers.old_request_helper import close_user_client
            await close_user_client()
        except Exception:
            pass
        try:
            await super().stop()
        finally:
            try:
                self.db._client.close()
            except Exception:
                pass
        log.info("Bot stopped. Bye.")


def main():
    """Entry point: picks single-bot or multi-bot mode from the environment."""
    from . import context
    from .config import load_profiles, ConfigError

    try:
        profiles = load_profiles()
    except ConfigError as e:
        log.critical(f"Multi-bot configuration problem: {e}")
        raise SystemExit(2)

    if not profiles:
        log.info("Single-bot mode (BOT_TOKEN)")
        Bot().run()          # original behaviour, untouched
        return

    context.set_multi(True)
    from .runner import run_multi
    loop = asyncio.get_event_loop()
    code = loop.run_until_complete(run_multi(profiles, functools.partial(Bot, serve_web=False)))
    raise SystemExit(code)
