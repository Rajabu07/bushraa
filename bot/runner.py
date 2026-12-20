"""
Multi-bot supervisor: runs BOT_TOKEN_1, BOT_TOKEN_2 ... inside ONE Python process.

* Every bot lives in its own task with its own context (bot.context.CURRENT), its own
  Pyrogram client + session file, its own MongoDB database and its own caches/locks.
* One shared web server (health + optional webhooks) reports every bot.
* A bot that crashes / loses its connection is restarted on its own (exponential back-off);
  the other bots keep running. A bot with a permanently bad token / API id is marked
  "failed" and left alone - it never takes the others down.
* The process exits (code 1) only when EVERY bot has failed permanently, so Railway's
  restart policy can kick in. SIGTERM / SIGINT stop everything cleanly (code 0).
"""
import asyncio
import logging
import signal
import time

from .context import CURRENT

log = logging.getLogger("bot.runner")

# Errors that retrying can never fix (matched by class name so no Pyrogram import is needed)
PERMANENT_ERRORS = frozenset({
    "AccessTokenInvalid", "AccessTokenExpired", "ApiIdInvalid", "ApiIdPublishedFlood",
    "AuthKeyUnregistered", "AuthKeyInvalid", "UserDeactivated", "UserDeactivatedBan",
})
BACKOFF_START = 5
BACKOFF_MAX = 300
LIVENESS_EVERY = 60          # seconds
LIVENESS_MISSES = 3          # consecutive "not connected" checks before a restart


class BotRunner:
    """State + supervisor loop of ONE bot."""

    def __init__(self, profile, bot_factory=None, on_started=None):
        self.profile = profile
        self.bot_factory = bot_factory
        self.on_started = on_started      # async callable(runner) after a successful start
        self.bot = None
        self.status = "failed" if profile.error else "starting"   # starting|running|retrying|failed|stopped
        self.error = profile.error
        self.restarts = 0
        self.task = None

    @property
    def key(self):
        return self.profile.key

    @property
    def username(self):
        me = getattr(self.bot, "me", None)
        return getattr(me, "username", None)

    def snapshot(self):
        return {"id": self.key, "username": self.username, "status": self.status,
                "restarts": self.restarts, "error": self.error}

    async def _cleanup(self, bot, stop_timeout=20):
        if bot is None:
            return
        try:
            await asyncio.wait_for(bot.stop(), stop_timeout)
        except Exception as e:      # "already terminated", timeout ... never block the others
            log.debug("stop() of bot %s: %s: %s", self.key, e.__class__.__name__, e)
            try:
                await asyncio.wait_for(bot.disconnect(), 5)
            except Exception:
                pass
        if self.bot is bot:
            self.bot = None

    async def _sleep_or_stop(self, stop_event, seconds):
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def _watch(self, stop_event, bot):
        """Returns when asked to stop; raises ConnectionError if the client stays disconnected."""
        misses = 0
        while not stop_event.is_set():
            await self._sleep_or_stop(stop_event, LIVENESS_EVERY)
            if stop_event.is_set():
                return
            if getattr(bot, "is_connected", True):
                misses = 0
            else:
                misses += 1
                if misses >= LIVENESS_MISSES:
                    raise ConnectionError("client stayed disconnected")

    async def supervise(self, stop_event):
        if self.profile.error:
            log.error("Bot %s is disabled: %s", self.key, self.profile.error)
            return
        CURRENT.set(self.profile)         # every task created from here on belongs to this bot
        delay = BACKOFF_START
        while not stop_event.is_set():
            bot = None
            wait = delay
            try:
                self.status = "starting"
                bot = self.bot_factory(self.profile)
                await bot.start()
                self.bot, self.status, self.error = bot, "running", None
                log.info("Bot %s is running as @%s", self.key, self.username)
                delay = BACKOFF_START
                if self.on_started:
                    try:
                        await self.on_started(self)
                    except Exception as e:
                        log.warning("Bot %s: on_started hook failed: %s", self.key, e)
                await self._watch(stop_event, bot)
            except asyncio.CancelledError:
                self.status = "stopped"
                await self._cleanup(bot)
                raise
            except Exception as e:
                name = e.__class__.__name__
                self.error = f"{name}"
                log.error("Bot %s stopped: %s: %s", self.key, name, e, exc_info=not stop_event.is_set())
                if name in PERMANENT_ERRORS:
                    self.status = "failed"
                    await self._cleanup(bot)
                    return
                self.status = "retrying"
                self.restarts += 1
                if isinstance(getattr(e, "value", None), int):      # FloodWait
                    wait = max(delay, e.value + 1)
            await self._cleanup(bot)
            if stop_event.is_set():
                break
            log.info("Bot %s restarts in %ss", self.key, wait)
            await self._sleep_or_stop(stop_event, wait)
            delay = min(delay * 2, BACKOFF_MAX)
        if self.status != "failed":
            self.status = "stopped"


def overall_status(runners):
    """'ok' | 'degraded' | 'down' for the health endpoint."""
    states = [r.status for r in runners]
    if states and all(s == "failed" for s in states):
        return "down"
    if all(s == "running" for s in states):
        return "ok"
    return "degraded"


async def run_multi(profiles, bot_factory, *, install_signals=True, web=True, start_time=None):
    """Runs every profile until SIGTERM/SIGINT. Returns the process exit code."""
    from .webserver import start_multi_web_server, register_webhook_for

    stop_event = asyncio.Event()
    if install_signals:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except (NotImplementedError, RuntimeError, ValueError):
                pass

    async def _after_start(runner):
        await register_webhook_for(runner.profile.settings)

    runners = [BotRunner(p, bot_factory, _after_start) for p in profiles]
    web_runner = None
    if web:
        try:
            web_runner = await start_multi_web_server(runners)
        except Exception as e:
            log.warning("Web server could not start: %s", e)

    log.info("Multi-bot mode (context-binding v2): %s", ", ".join(f"bot{r.key}" for r in runners))
    for r in runners:
        r.task = asyncio.ensure_future(r.supervise(stop_event))

    all_done = asyncio.ensure_future(asyncio.gather(*[r.task for r in runners], return_exceptions=True))
    stopper = asyncio.ensure_future(stop_event.wait())
    await asyncio.wait({all_done, stopper}, return_when=asyncio.FIRST_COMPLETED)
    stopped_by_signal = stop_event.is_set()
    stop_event.set()
    stopper.cancel()
    try:
        await asyncio.wait_for(all_done, 40)
    except Exception:
        for r in runners:
            if r.task and not r.task.done():
                r.task.cancel()
    if web_runner is not None:
        try:
            await web_runner.cleanup()
        except Exception:
            pass

    if stopped_by_signal:
        return 0
    return 1 if all(r.status == "failed" for r in runners) else 0
