"""
Tiny HTTP server for Railway.

  GET  /, /health          -> health check (200 OK + uptime)
  POST /webhook/<secret>   -> optional Telegram Bot API webhook for `chat_join_request`
                              (enable with WEBHOOK_SECRET; register with WEBHOOK_URL)

NOTE: The bot itself talks to Telegram over MTProto (Pyrogram) and needs NO webhook to work.
The webhook endpoint is an extra, redundant path for join requests - duplicates are ignored.
"""
import hmac
import time
import logging
from aiohttp import web, ClientSession, ClientTimeout

from bot.config import Config
from bot.context import CURRENT
from helpers.utils import extract_join_request, format_uptime, START_TIME, spawn
from helpers.join_helper import handle_join_request

log = logging.getLogger(__name__)


def web_server_enabled():
    mode = Config.web_server
    if mode in ("1", "true", "yes", "on"):
        return True
    if mode in ("0", "false", "no", "off"):
        return False
    return bool(__import__("os").getenv("PORT"))  # auto: Railway always sets PORT


def _same(a, b):
    return hmac.compare_digest(str(a).encode(), str(b).encode())


def match_webhook(secret_in_path, header, candidates):
    """
    candidates: [(secret, target)]. Returns the target whose secret matches the URL
    (and the optional Telegram secret header), else None.
    """
    for secret, target in candidates:
        if secret and _same(secret_in_path, secret):
            if header is not None and not _same(header, secret):
                return None
            return target
    return None


async def _read_join_request(request):
    try:
        update = await request.json()
    except Exception:
        return None, web.Response(status=400, text="bad json")
    return extract_join_request(update), None


def build_app(client):
    """Single-bot mode (unchanged behaviour)."""
    app = web.Application()

    async def health(request):
        return web.json_response({
            "status": "ok",
            "bot": getattr(getattr(client, "me", None), "username", None),
            "uptime": format_uptime(time.time() - START_TIME),
        })

    async def webhook(request):
        target = match_webhook(
            request.match_info.get("secret", ""),
            request.headers.get("X-Telegram-Bot-Api-Secret-Token"),
            [(Config.webhook_secret, client)],
        )
        if target is None:
            return web.Response(status=403, text="forbidden")
        jr, bad = await _read_join_request(request)
        if bad is not None:
            return bad
        if jr:
            spawn(
                handle_join_request(client, jr["chat_id"], jr["user_id"], jr["name"], jr["title"]),
                name="webhook-join-request",
            )
        return web.Response(text="ok")  # always answer fast so Telegram does not retry

    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    app.router.add_post("/webhook/{secret}", webhook)
    return app


def build_multi_app(runners):
    """Multi-bot mode: one server for every bot. `runners` are bot.runner.BotRunner objects."""
    from bot.runner import overall_status
    app = web.Application()

    async def health(request):
        status = overall_status(runners)
        return web.json_response({
            "status": status,
            "uptime": format_uptime(time.time() - START_TIME),
            "bots": [r.snapshot() for r in runners],
        }, status=503 if status == "down" else 200)

    async def webhook(request):
        candidates = [(r.profile.settings.get("webhook_secret", ""), r) for r in runners if not r.profile.error]
        runner = match_webhook(
            request.match_info.get("secret", ""),
            request.headers.get("X-Telegram-Bot-Api-Secret-Token"),
            candidates,
        )
        if runner is None:
            return web.Response(status=403, text="forbidden")
        jr, bad = await _read_join_request(request)
        if bad is not None:
            return bad
        if jr:
            if runner.bot is None or runner.status != "running":
                return web.Response(status=503, text="bot not ready")   # Telegram will retry later
            token = CURRENT.set(runner.profile)      # the handler must run as THAT bot
            try:
                spawn(
                    handle_join_request(runner.bot, jr["chat_id"], jr["user_id"], jr["name"], jr["title"]),
                    name=f"webhook-join-request-bot{runner.key}",
                )
            finally:
                CURRENT.reset(token)
        return web.Response(text="ok")

    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    app.router.add_post("/webhook/{secret}", webhook)
    return app


async def register_webhook_for(settings):
    """Registers the Bot API webhook of ONE bot (settings = that bot's settings dict)."""
    secret, token = settings.get("webhook_secret"), settings.get("bot_token")
    if not (Config.webhook_url and secret and token and web_server_enabled()):
        return
    await _set_webhook(token, secret)


async def _register_webhook():
    if not (Config.webhook_url and Config.webhook_secret and Config.bot_token):
        return
    await _set_webhook(Config.bot_token, Config.webhook_secret)


async def _set_webhook(bot_token, secret):
    url = f"{Config.webhook_url}/webhook/{secret}"
    try:
        async with ClientSession(timeout=ClientTimeout(total=15)) as session:
            async with session.post(
                f"https://api.telegram.org/bot{bot_token}/setWebhook",
                json={"url": url, "secret_token": secret,
                      "allowed_updates": ["chat_join_request"], "drop_pending_updates": False},
            ) as resp:
                data = await resp.json()
                if data.get("ok"):
                    log.info("Webhook registered for chat_join_request")
                else:
                    log.warning(f"setWebhook failed: {data.get('description')}")
    except Exception as e:
        log.warning(f"Could not register webhook: {e}")


async def start_web_server(client):
    """Returns the AppRunner (call .cleanup() on shutdown) or None when disabled."""
    if not web_server_enabled():
        log.info("Web server disabled (set WEB_SERVER=true or deploy on Railway to enable)")
        return None
    runner = web.AppRunner(build_app(client), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", Config.port)
    await site.start()
    log.info(f"Web server listening on 0.0.0.0:{Config.port} (/health)")
    await _register_webhook()
    return runner


async def start_multi_web_server(runners):
    """Multi-bot mode: ONE shared server. Returns the AppRunner or None when disabled."""
    if not web_server_enabled():
        log.info("Web server disabled (set WEB_SERVER=true or deploy on Railway to enable)")
        return None
    runner = web.AppRunner(build_multi_app(runners), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", Config.port)
    await site.start()
    log.info(f"Web server listening on 0.0.0.0:{Config.port} (/health) for {len(runners)} bots")
    return runner
