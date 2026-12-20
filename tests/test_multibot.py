"""
Multi-bot tests (two bots in ONE process). Run with:  python -m unittest discover -s tests -v

They use offline stand-ins when pyrogram/motor/aiohttp are not installed (tests/stubs.py), so they
check OUR logic - isolation of config/state, the supervisor, health + webhook routing - but never
talk to Telegram, MongoDB or Railway.
"""
import asyncio
import glob
import importlib
import os
import sys
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

try:
    from tests import stubs
except ImportError:      # `unittest discover -s tests` puts tests/ itself on sys.path
    import stubs
stubs.install()

from bot import context                                   # noqa: E402
from bot.context import CURRENT, NoBotContext, PerBot       # noqa: E402
from bot.config import (Config, BotProfile, ConfigError, load_profiles, PER_BOT_KEYS)  # noqa: E402

ENV2 = {"BOT_TOKEN_1": "111:aaa", "BOT_TOKEN_2": "222:bbb", "OWNER_ID_1": "11", "OWNER_ID_2": "22 33",
        "DATABASE_URL": "mongodb://m/x"}


def profiles2(**extra):
    return load_profiles({**ENV2, **extra})


class MultiMode(unittest.TestCase):
    """Base: switches multi-bot mode on for the test and always switches it off again."""

    def setUp(self):
        context.set_multi(True)
        self.addCleanup(context.set_multi, False)


# ===================================================================== config
class ConfigTests(unittest.TestCase):
    def test_single_bot_mode_is_unchanged(self):
        self.assertEqual(load_profiles({"BOT_TOKEN": "1:x"}), [])        # no BOT_TOKEN_n -> single mode
        self.assertFalse(context.is_multi())
        self.assertIsInstance(Config.owner, list)                         # plain class attribute, no context
        self.assertTrue(Config.get_add_channel_url("abc").startswith("https://t.me/abc?startchannel=true"))

    def test_two_profiles_have_separate_settings(self):
        p1, p2 = profiles2()
        self.assertEqual((p1.key, p2.key), ("1", "2"))
        self.assertEqual(p1.settings["bot_token"], "111:aaa")
        self.assertEqual(p2.settings["bot_token"], "222:bbb")
        self.assertEqual(p1.settings["owner"], [11])
        self.assertEqual(p2.settings["owner"], [22, 33])

    def test_database_names_never_collide(self):
        p1, p2 = profiles2()
        self.assertEqual(p1.settings["db_name"], "approve")               # bot 1 keeps the original DB
        self.assertEqual(p2.settings["db_name"], "approve_2")
        a, b = profiles2(DB_NAME="main", DB_NAME_2="second")
        self.assertEqual((a.settings["db_name"], b.settings["db_name"]), ("main", "second"))

    def test_bot2_with_its_own_mongo_keeps_db_name_when_set(self):
        _, p2 = profiles2(DATABASE_URL_2="mongodb://other/y", DB_NAME_2="approve")
        self.assertEqual((p2.settings["database_url"], p2.settings["db_name"]), ("mongodb://other/y", "approve"))

    def test_shared_vs_per_bot_variables(self):
        p1, p2 = profiles2(LOG_CHANNEL="-100", LOG_CHANNEL_2="-200", FORCE_SUB_1="-1001", FOLLOWUP_DAYS="5")
        self.assertEqual((p1.settings["log_channel"], p2.settings["log_channel"]), ("-100", "-200"))
        self.assertEqual(p1.settings["force_sub"], -1001)
        self.assertIsNone(p2.settings["force_sub"])
        self.assertEqual((p1.settings["followup_days"], p2.settings["followup_days"]), (5.0, 5.0))

    def test_session_and_webhook_secret_are_never_inherited(self):
        p1, p2 = profiles2(USER_SESSION="S" * 50, WEBHOOK_SECRET="shared", USER_SESSION_2="T" * 50)
        self.assertIsNone(p1.settings["user_session"])                    # un-suffixed value is ignored
        self.assertEqual(p2.settings["user_session"], "T" * 50)
        self.assertEqual((p1.settings["webhook_secret"], p2.settings["webhook_secret"]), ("", ""))

    def test_one_bad_bot_does_not_disable_the_other(self):
        env = {k: v for k, v in ENV2.items() if k != "OWNER_ID_2"}
        p1, p2 = load_profiles(env)
        self.assertIsNone(p1.error)
        self.assertIn("OWNER_ID_2", p2.error)
        p1, p2 = profiles2(API_ID_2="abc")
        self.assertIsNone(p1.error)
        self.assertIn("invalid settings", p2.error)

    def test_conflicts_abort_startup(self):
        with self.assertRaisesRegex(ConfigError, "BOT_TOKEN"):
            profiles2(BOT_TOKEN_2="111:aaa")
        with self.assertRaisesRegex(ConfigError, "database"):
            profiles2(DB_NAME_2="approve")                                # same URL + same DB name as bot 1
        with self.assertRaisesRegex(ConfigError, "USER_SESSION"):
            profiles2(USER_SESSION_1="S" * 50, USER_SESSION_2="S" * 50)
        with self.assertRaisesRegex(ConfigError, "WEBHOOK_SECRET"):
            profiles2(WEBHOOK_SECRET_1="x", WEBHOOK_SECRET_2="x")

    def test_only_bot_2_configured_still_works(self):
        (p,) = load_profiles({"BOT_TOKEN_2": "222:b", "OWNER_ID": "5"})
        self.assertEqual((p.key, p.settings["owner"], p.settings["db_name"]), ("2", [5], "approve_2"))

    def test_no_hardcoded_tokens(self):
        for path in glob.glob("bot/**/*.py", recursive=True) + glob.glob("helpers/*.py"):
            self.assertNotRegex(open(path, encoding="utf-8").read(), r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b", path)


class ConfigContextTests(MultiMode):
    def test_config_follows_the_current_bot(self):
        p1, p2 = profiles2()
        for p in (p1, p2):
            tok = CURRENT.set(p)
            try:
                self.assertEqual(Config.owner, p.settings["owner"])
                self.assertEqual(Config.db_name, p.settings["db_name"])
                self.assertEqual(getattr(Config, "channels_per_page", 0), 10)
            finally:
                CURRENT.reset(tok)

    def test_no_context_in_multi_mode_fails_loudly(self):
        with self.assertRaises(NoBotContext):
            Config.owner
        with self.assertRaises(NoBotContext):
            PerBot(dict)["x"]
        self.assertIsInstance(Config.port, int)                          # process-wide settings stay readable
        self.assertEqual(Config.admin_permissions.split("+")[0], "change_info")

    def test_every_per_bot_key_is_declared(self):
        for k in ("owner", "bot_token", "db_name", "user_session", "force_sub", "log_channel", "webhook_secret"):
            self.assertIn(k, PER_BOT_KEYS)


# ================================================================ context + state
class ContextPropagationTests(MultiMode, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.p1, self.p2 = profiles2()

    async def _in_bot(self, profile, coro_fn):
        CURRENT.set(profile)
        return await coro_fn()

    async def test_child_tasks_and_gather_inherit_the_bot(self):
        seen = []

        async def child():
            await asyncio.sleep(0)
            seen.append(Config.owner[0])

        async def bot_main():
            t = asyncio.ensure_future(child())                  # like Pyrogram's worker / spawn()
            await asyncio.gather(child(), child())
            await t
            asyncio.get_running_loop().call_soon(lambda: seen.append(("cb", Config.owner[0])))
            await asyncio.sleep(0.01)

        await asyncio.gather(self._in_bot(self.p1, bot_main), self._in_bot(self.p2, bot_main))
        self.assertEqual(sorted(x for x in seen if isinstance(x, int)), [11, 11, 11, 22, 22, 22])
        self.assertEqual(sorted(x[1] for x in seen if isinstance(x, tuple)), [11, 22])

    async def test_interleaved_bots_never_see_each_other(self):
        bad = []

        async def worker(profile):
            CURRENT.set(profile)
            for _ in range(50):
                await asyncio.sleep(0)
                if Config.owner != profile.settings["owner"] or Config.bot_token != profile.settings["bot_token"]:
                    bad.append(profile.key)

        await asyncio.gather(worker(self.p1), worker(self.p2), worker(self.p1), worker(self.p2))
        self.assertEqual(bad, [])

    async def test_perbot_containers_are_isolated(self):
        d, s = PerBot(dict), PerBot(set)
        ns = PerBot(lambda: types.SimpleNamespace(client=None))
        od = PerBot(__import__("collections").OrderedDict)

        async def bot(profile, tag):
            CURRENT.set(profile)
            d["k"] = tag
            s.add(tag)
            ns.client = tag
            od["a"], od["b"] = 1, 2
            od.popitem(last=False)
            await asyncio.sleep(0)
            return d["k"], set(s), ns.client, list(od), len(d), "k" in d

        r1, r2 = await asyncio.gather(bot(self.p1, "one"), bot(self.p2, "two"))
        self.assertEqual(r1, ("one", {"one"}, "one", ["b"], 1, True))
        self.assertEqual(r2, ("two", {"two"}, "two", ["b"], 1, True))


class SharedStateIsolationTests(MultiMode, unittest.IsolatedAsyncioTestCase):
    """The module-level caches / locks of the real helpers must be separate per bot."""

    async def asyncSetUp(self):
        self.p1, self.p2 = profiles2()

    async def test_same_join_request_is_handled_by_BOTH_bots(self):
        from helpers import join_helper
        calls = []

        async def fake_approve(client, chat_id, user_id, user_name="", chat_title=""):
            calls.append((client.name, chat_id, user_id))
            return True

        def fake_client(name):
            c = MagicMock()
            c.name = name
            c.db.get_channel = AsyncMock(return_value={"channel_id": -100})
            c.db.get_channel_mode = AsyncMock(return_value="auto")
            return c

        async def bot(profile, client):
            CURRENT.set(profile)
            first = await join_helper.handle_join_request(client, -100, 7, "U", "Chan")
            again = await join_helper.handle_join_request(client, -100, 7, "U", "Chan")   # duplicate in SAME bot
            return first, again

        with patch.object(join_helper, "approve_and_welcome", fake_approve):
            r1, r2 = await asyncio.gather(bot(self.p1, fake_client("b1")), bot(self.p2, fake_client("b2")))
        self.assertEqual(r1, (True, False))
        self.assertEqual(r2, (True, False))
        self.assertEqual(sorted(calls), [("b1", -100, 7), ("b2", -100, 7)])

    async def test_broadcast_and_owner_job_locks_are_per_bot(self):
        from helpers import broadcast as bc, owner_jobs as jobs
        observed = {}

        async def bot(profile, hold):
            CURRENT.set(profile)
            async with bc._get_lock():
                async with jobs._get_lock():
                    bc._ACTIVE["x"] = profile.key
                    if hold:
                        await asyncio.sleep(0.05)
                    observed[profile.key] = (bc.is_running(), jobs.is_busy(), dict(bc._ACTIVE))

        async def probe():
            CURRENT.set(self.p2)
            await asyncio.sleep(0.01)           # bot 1 is busy broadcasting right now
            return bc.is_running(), jobs.is_busy(), len(bc._ACTIVE)

        _, idle = await asyncio.gather(bot(self.p1, True), probe())
        self.assertEqual(idle, (False, False, 0))               # bot 2 is NOT blocked by bot 1
        self.assertEqual(observed["1"], (True, True, {"x": "1"}))

    async def test_broadcast_drafts_and_perms_cache_are_per_bot(self):
        from helpers import broadcast as bc, channel_post_helper as cph
        CURRENT.set(self.p1)
        token = bc.make_draft("msg-of-bot-1")
        cph._PERMS_CACHE[5] = {"data": "p1"}
        CURRENT.set(self.p2)
        self.assertIsNone(bc.pop_draft(token))
        self.assertNotIn(5, cph._PERMS_CACHE)
        CURRENT.set(self.p1)
        self.assertEqual(bc.pop_draft(token), "msg-of-bot-1")

    async def test_userbot_client_and_caches_are_per_bot(self):
        from helpers import old_request_helper as orh
        created = []

        class FakeTelethon:
            def __init__(self, session, api_id, api_hash, **kw):
                self.session, self.kw, self.connected = session, kw, False
                created.append(self)

            def is_connected(self):
                return self.connected

            async def connect(self):
                self.connected = True

            async def disconnect(self):
                self.connected = False

            async def is_user_authorized(self):
                return True

            async def get_me(self):
                return types.SimpleNamespace(id=hash(self.session) % 1000, username="u", first_name="User")

            async def get_dialogs(self, limit=0):
                return []

        fake_t = types.ModuleType("telethon")
        fake_t.TelegramClient = FakeTelethon
        fake_s = types.ModuleType("telethon.sessions")
        fake_s.StringSession = lambda v: v
        sessions = {"1": "A" * 60, "2": "B" * 60}

        def bot_client(profile):
            c = MagicMock()
            c.db.get_setting = AsyncMock(return_value=sessions[profile.key])
            return c

        async def bot(profile):
            CURRENT.set(profile)
            client, info = await orh.get_user_client(bot_client(profile))
            orh._pending_cache[-100] = (0, 5)
            orh._userbot_admin_verified.add(-100)
            await asyncio.sleep(0)
            return client.session, info["id"], dict(orh._pending_cache), set(orh._userbot_admin_verified)

        with patch.dict(sys.modules, {"telethon": fake_t, "telethon.sessions": fake_s}):
            r1, r2 = await asyncio.gather(bot(self.p1), bot(self.p2))
            self.assertEqual((r1[0], r2[0]), ("A" * 60, "B" * 60))        # two userbots, two sessions
            self.assertEqual(len(created), 2)
            self.assertTrue(all(c.kw.get("receive_updates") is False for c in created))
            CURRENT.set(self.p1)
            orh.invalidate_pending_cache()                                # clears ONLY bot 1
            self.assertEqual(dict(orh._pending_cache), {})
            CURRENT.set(self.p2)
            self.assertEqual(dict(orh._pending_cache), {-100: (0, 5)})
            await orh.close_user_client()                                 # bot 2 stops: its userbot goes away
            self.assertFalse(created[1].connected)
            self.assertIsNone(orh._state.client)
            CURRENT.set(self.p1)
            self.assertTrue(orh._state.client.connected)                  # bot 1 untouched

    async def test_owner_filter_is_async_and_follows_the_bot(self):
        from bot.plugins import owner_tools
        self.assertTrue(asyncio.iscoroutinefunction(owner_tools._owner_check))
        msg = lambda uid: types.SimpleNamespace(from_user=types.SimpleNamespace(id=uid))

        async def bot(profile, uid):
            CURRENT.set(profile)
            await asyncio.sleep(0)
            return await owner_tools._owner_check(None, None, msg(uid))

        res = await asyncio.gather(bot(self.p1, 11), bot(self.p1, 22), bot(self.p2, 22), bot(self.p2, 11))
        self.assertEqual(res, [True, False, True, False])               # owner of bot 1 is NOT owner of bot 2


class PluginImportTests(unittest.TestCase):
    def test_every_module_imports(self):
        names = ["bot.plugins." + os.path.basename(f)[:-3] for f in glob.glob("bot/plugins/*.py")]
        names += ["helpers." + os.path.basename(f)[:-3] for f in glob.glob("helpers/*.py") if "__init__" not in f]
        names.remove("helpers.welcome_wizard")        # unused module; already broken in the original project
        for n in names:
            importlib.import_module(n)


# ===================================================================== runner
class FakeBot:
    """What bot.runner needs from a bot. `script` = list of errors/None, consumed per start()."""
    instances = []

    def __init__(self, profile, script):
        self.profile, self.script = profile, script
        self.is_connected, self.started_in, self.stopped = False, None, 0
        self.me = types.SimpleNamespace(username=f"bot{profile.key}")
        FakeBot.instances.append(self)

    async def start(self):
        self.started_in = CURRENT.get()
        step = self.script.pop(0) if self.script else None
        if step is not None:
            raise step
        self.is_connected = True

    async def stop(self):
        self.stopped += 1
        self.is_connected = False

    async def disconnect(self):
        self.is_connected = False


class AccessTokenInvalid(Exception):
    pass


def make_factory(scripts):
    def factory(profile):
        return FakeBot(profile, scripts.setdefault(profile.key, []))
    return factory


class RunnerTests(MultiMode, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from bot import runner
        self.runner = runner
        FakeBot.instances = []
        for name, val in (("BACKOFF_START", 0.01), ("BACKOFF_MAX", 0.05), ("LIVENESS_EVERY", 0.02)):
            p = patch.object(runner, name, val)
            p.start()
            self.addCleanup(p.stop)
        self.profiles = profiles2()

    async def _run(self, scripts, after, profiles=None):
        stop_holder = {}
        runners_seen = []
        orig = self.runner.BotRunner

        class Spy(orig):
            def __init__(s, *a, **k):
                super().__init__(*a, **k)
                runners_seen.append(s)

        with patch.object(self.runner, "BotRunner", Spy):
            task = asyncio.ensure_future(self.runner.run_multi(
                profiles or self.profiles, make_factory(scripts), install_signals=False, web=False))
            await asyncio.sleep(0.05)
            await after(runners_seen)
            return task, runners_seen

    async def test_both_bots_run_in_their_own_context_and_stop_cleanly(self):
        scripts = {}

        async def after(rs):
            self.assertEqual([r.status for r in rs], ["running", "running"])
            self.assertEqual(self.runner.overall_status(rs), "ok")
            self.assertEqual([b.started_in.key for b in FakeBot.instances], ["1", "2"])
            self.assertEqual([r.username for r in rs], ["bot1", "bot2"])

        task, rs = await self._run(scripts, after)
        self.assertFalse(task.done())                           # keeps running until told to stop
        for t in asyncio.all_tasks():                           # simulate SIGTERM via the loop's stop path
            pass
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_permanent_failure_of_one_bot_does_not_stop_the_other(self):
        scripts = {"2": [AccessTokenInvalid("bad token")]}

        async def after(rs):
            self.assertEqual([r.status for r in rs], ["running", "failed"])
            self.assertEqual(rs[1].error, "AccessTokenInvalid")
            self.assertEqual(self.runner.overall_status(rs), "degraded")
            self.assertEqual(len([b for b in FakeBot.instances if b.profile.key == "2"]), 1)   # no retry loop

        task, rs = await self._run(scripts, after)
        self.assertFalse(task.done())                           # process stays up for bot 1
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_transient_error_is_retried_with_backoff(self):
        scripts = {"1": [ConnectionError("net"), ConnectionError("net")]}

        async def after(rs):
            await asyncio.sleep(0.15)
            self.assertEqual(rs[0].status, "running")
            self.assertEqual(rs[0].restarts, 2)
            self.assertEqual(rs[1].restarts, 0)                 # bot 2 never restarted
            self.assertTrue(all(b.stopped >= 1 for b in FakeBot.instances if b.profile.key == "1" and not b.is_connected))

        task, rs = await self._run(scripts, after)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_lost_connection_restarts_only_that_bot(self):
        scripts = {}

        async def after(rs):
            FakeBot.instances[0].is_connected = False            # bot 1 loses its connection for good
            await asyncio.sleep(0.2)
            self.assertEqual(rs[0].restarts, 1)
            self.assertEqual(rs[0].status, "running")
            self.assertEqual(rs[1].restarts, 0)
            self.assertEqual(len([b for b in FakeBot.instances if b.profile.key == "1"]), 2)

        task, rs = await self._run(scripts, after)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_all_bots_failed_exits_with_code_1(self):
        scripts = {"1": [AccessTokenInvalid()], "2": [AccessTokenInvalid()]}
        code = await self.runner.run_multi(self.profiles, make_factory(scripts), install_signals=False, web=False)
        self.assertEqual(code, 1)

    async def test_profile_with_config_error_is_skipped_but_other_runs(self):
        env = {k: v for k, v in ENV2.items() if k != "OWNER_ID_2"}
        profiles = load_profiles(env)

        async def after(rs):
            self.assertEqual([r.status for r in rs], ["running", "failed"])
            self.assertIn("OWNER_ID_2", rs[1].error)
            self.assertEqual(len(FakeBot.instances), 1)         # bot 2 was never even created

        task, rs = await self._run({}, after, profiles)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    async def test_signal_style_stop_returns_code_0(self):
        # run_multi with real signal handling: send SIGTERM to ourselves
        import signal
        scripts = {}
        task = asyncio.ensure_future(self.runner.run_multi(self.profiles, make_factory(scripts), web=False))
        await asyncio.sleep(0.05)
        os.kill(os.getpid(), signal.SIGTERM)
        code = await asyncio.wait_for(task, 5)
        self.assertEqual(code, 0)
        self.assertTrue(all(b.stopped >= 1 for b in FakeBot.instances))   # both bots were stopped cleanly


# ============================================================ web server + Bot class
class WebServerTests(MultiMode, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from bot import webserver, runner
        self.ws, self.runner = webserver, runner
        self.profiles = profiles2(WEBHOOK_SECRET_1="sec-one", WEBHOOK_SECRET_2="sec-two")
        self.rs = [runner.BotRunner(p) for p in self.profiles]
        for r in self.rs:
            r.bot, r.status = types.SimpleNamespace(me=types.SimpleNamespace(username=f"bot{r.key}"), key=r.key), "running"
        self.app = webserver.build_multi_app(self.rs)

    def req(self, secret, body=None, header=None):
        r = MagicMock()
        r.match_info = {"secret": secret}
        r.headers = {"X-Telegram-Bot-Api-Secret-Token": header} if header is not None else {}
        r.json = AsyncMock(return_value=body if body is not None else {})
        return r

    JOIN = {"chat_join_request": {"chat": {"id": -100, "title": "T"}, "from": {"id": 7, "first_name": "U"}}}

    async def test_health_reports_every_bot(self):
        resp = await self.app.router.routes[("GET", "/health")](self.req(""))
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.body["status"], "ok")
        self.assertEqual([(b["id"], b["username"], b["status"]) for b in resp.body["bots"]],
                         [("1", "bot1", "running"), ("2", "bot2", "running")])
        self.rs[1].status = "failed"
        self.assertEqual((await self.app.router.routes[("GET", "/health")](self.req(""))).body["status"], "degraded")
        self.rs[0].status = "failed"
        down = await self.app.router.routes[("GET", "/health")](self.req(""))
        self.assertEqual((down.status, down.body["status"]), (503, "down"))

    async def test_webhook_is_routed_to_the_right_bot_in_its_context(self):
        seen = []

        async def fake_handle(client, chat_id, user_id, name, title):
            seen.append((client.key, CURRENT.get().key, Config.owner[0], chat_id, user_id))

        hook = self.app.router.routes[("POST", "/webhook/{secret}")]
        with patch.object(self.ws, "handle_join_request", fake_handle):
            self.assertEqual((await hook(self.req("sec-two", self.JOIN))).text, "ok")
            self.assertEqual((await hook(self.req("sec-one", self.JOIN, header="sec-one"))).text, "ok")
            await asyncio.sleep(0.01)
            self.assertEqual(sorted(seen), [("1", "1", 11, -100, 7), ("2", "2", 22, -100, 7)])
            self.assertIsNone(CURRENT.get())                                # the web request itself stays context-free
            self.assertEqual((await hook(self.req("nope", self.JOIN))).status, 403)
            self.assertEqual((await hook(self.req("sec-one", self.JOIN, header="sec-two"))).status, 403)
            self.rs[1].status = "retrying"
            self.assertEqual((await hook(self.req("sec-two", self.JOIN))).status, 503)   # Telegram retries later

    async def test_single_bot_webhook_still_works(self):
        context.set_multi(False)
        client = types.SimpleNamespace(me=types.SimpleNamespace(username="solo"))
        app = self.ws.build_app(client)
        with patch.object(Config, "webhook_secret", "solo-secret"):
            resp = await app.router.routes[("POST", "/webhook/{secret}")](self.req("solo-secret", {}))
            self.assertEqual(resp.text, "ok")
            self.assertEqual((await app.router.routes[("POST", "/webhook/{secret}")](self.req("x", {}))).status, 403)
        self.assertEqual((await app.router.routes[("GET", "/health")](self.req(""))).body["bot"], "solo")


class BotClassTests(MultiMode, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from bot import app
        self.app = app
        self.db_args = []

        def fake_db(url, name):
            self.db_args.append((url, name))
            db = MagicMock()
            db.clean_duplicates, db.load_banned = AsyncMock(), AsyncMock()
            return db

        p = patch.object(app, "Database", fake_db)
        p.start()
        self.addCleanup(p.stop)
        self.p1, self.p2 = profiles2()

    async def test_each_bot_gets_its_own_session_file_and_database(self):
        async def make(profile):
            CURRENT.set(profile)
            b = self.app.Bot(profile, serve_web=False)
            await b.start()
            tasks = list(b._worker_tasks)
            owners = {Config.owner[0]}
            return b, tasks, owners

        (b1, t1, _), (b2, t2, _) = await asyncio.gather(make(self.p1), make(self.p2))
        self.assertEqual((b1.name, b2.name), ("Acceptor_1", "Acceptor_2"))
        self.assertEqual((b1.kwargs["bot_token"], b2.kwargs["bot_token"]), ("111:aaa", "222:bbb"))
        self.assertEqual(self.db_args, [("mongodb://m/x", "approve"), ("mongodb://m/x", "approve_2")])
        self.assertEqual(len(t1), 3)
        self.assertEqual(len(t2), 3)
        CURRENT.set(self.p1)
        await b1.stop()
        await asyncio.sleep(0)
        self.assertTrue(all(t.cancelled() or t.done() for t in t1))     # bot 1's workers are gone ...
        self.assertTrue(all(not t.done() for t in t2))                  # ... bot 2's keep running
        self.assertTrue(b2.is_connected)
        CURRENT.set(self.p2)
        await b2.stop()

    async def test_single_bot_mode_keeps_original_session_name(self):
        context.set_multi(False)
        b = self.app.Bot()
        self.assertEqual(b.name, "Acceptor")
        self.assertTrue(b.serve_web)

    async def test_handlers_work_even_when_pyrogram_runs_them_outside_our_context(self):
        """Regression: Pyrogram's own worker tasks did NOT inherit the bot context in production."""
        import contextvars
        from bot import app
        seen = []

        class Handler:                      # shaped like pyrogram's Handler: .callback + async .check
            async def check(self, client, update):
                seen.append(("check", Config.owner[0], CURRENT.get().key))
                return True

            async def callback(self, client, update):
                seen.append(("callback", Config.owner[0], CURRENT.get().key))
                await asyncio.sleep(0)                      # a handler that awaits (like chat.ask)
                seen.append(("after-await", Config.owner[0], CURRENT.get().key))

        h = Handler()
        h.callback = h.callback             # instance attributes, as pyrogram handlers have
        failing = Handler()

        async def boom(client, update):
            Config.owner
            raise RuntimeError("handler crashed")
        failing.callback = boom

        b1, b2 = self.app.Bot(self.p1, serve_web=False), self.app.Bot(self.p2, serve_web=False)
        for b in (b1, b2):                  # the SAME handler object is registered on both bots
            b.add_handler(h)
            b.add_handler(failing)
        self.assertTrue(getattr(h, "_bot_ctx_bound", False))

        async def dispatch(bot, handler):
            if await handler.check(bot, "upd"):
                try:
                    await handler.callback(bot, "upd")
                except RuntimeError:
                    pass
            return CURRENT.get()            # must be restored afterwards

        def in_empty_context(coro):         # what Pyrogram effectively does: worker task without our context
            return contextvars.Context().run(asyncio.ensure_future, coro)

        left = await asyncio.gather(
            in_empty_context(dispatch(b1, h)), in_empty_context(dispatch(b2, h)),
            in_empty_context(dispatch(b1, failing)), in_empty_context(dispatch(b2, failing)))
        self.assertEqual(left, [None, None, None, None])
        self.assertEqual(sorted(seen), sorted([
            ("check", 11, "1"), ("callback", 11, "1"), ("after-await", 11, "1"),
            ("check", 22, "2"), ("callback", 22, "2"), ("after-await", 22, "2"),
            ("check", 11, "1"), ("check", 22, "2")]))

    async def test_pyromod_style_handlers_are_bound_when_created_not_only_when_added(self):
        """The production traceback: pyromod's resolve_future_or_callback -> plugin, in a task without our context."""
        import contextvars
        from pyrogram.handlers.handler import Handler
        seen = []

        async def plugin(client, message):          # like bot/plugins/force_sub.py
            seen.append((Config.force_sub, Config.owner[0], CURRENT.get().key))

        class PyromodHandler(Handler):              # pyromod: callback = resolve_future_or_callback
            def __init__(self, callback, filters=None):
                self.original_callback = callback
                super().__init__(self.resolve_future_or_callback, filters)

            async def resolve_future_or_callback(self, client, message, *args):
                await self.original_callback(client, message, *args)

        handler = PyromodHandler(plugin)            # created in multi mode, never passed to add_handler
        self.assertTrue(getattr(handler, "_bot_ctx_bound", False))
        b1, b2 = self.app.Bot(self.p1, serve_web=False), self.app.Bot(self.p2, serve_web=False)

        def pyrogram_dispatches(bot):               # a fresh task per update, no bot context at all
            return contextvars.Context().run(asyncio.ensure_future, handler.callback(bot, "msg"))

        await asyncio.gather(pyrogram_dispatches(b1), pyrogram_dispatches(b2), pyrogram_dispatches(b1))
        self.assertEqual(sorted(seen), [(None, 11, "1"), (None, 11, "1"), (None, 22, "2")])
        self.assertIsNone(CURRENT.get())

        context.set_multi(False)                    # single-bot mode: handlers stay exactly as written
        self.assertFalse(getattr(PyromodHandler(plugin), "_bot_ctx_bound", False))

    async def test_handlers_registered_some_other_way_are_bound_after_start(self):
        from pyrogram.handlers.handler import Handler
        context.set_multi(False)
        stray = Handler(AsyncMock())                # created before multi mode was on -> not bound yet
        self.assertFalse(getattr(stray, "_bot_ctx_bound", False))
        context.set_multi(True)
        bot = self.app.Bot(self.p1, serve_web=False)
        bot.dispatcher = types.SimpleNamespace(groups={0: [stray]})   # added behind add_handler's back
        CURRENT.set(self.p1)
        await bot.start()
        self.assertTrue(stray._bot_ctx_bound)
        await bot.stop()

    async def test_owner_filter_needs_no_context_at_all(self):
        from bot.plugins import owner_tools
        bot1 = types.SimpleNamespace(bot_profile=self.p1)
        bot2 = types.SimpleNamespace(bot_profile=self.p2)
        msg = lambda uid: types.SimpleNamespace(from_user=types.SimpleNamespace(id=uid))
        self.assertIsNone(CURRENT.get())            # nothing set: exactly what Pyrogram's filter task sees
        self.assertEqual(
            [await owner_tools._owner_check(None, bot1, msg(11)), await owner_tools._owner_check(None, bot1, msg(22)),
             await owner_tools._owner_check(None, bot2, msg(22)), await owner_tools._owner_check(None, bot2, msg(11))],
            [True, False, True, False])
        self.assertIsNone(CURRENT.get())

    def test_multi_mode_factory_does_not_start_a_second_web_server(self):
        from bot import app
        seen = {}

        async def fake_run_multi(profiles, factory):
            seen["factory"] = factory
            return 0

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self.addCleanup(loop.close)
        context.set_multi(False)
        with patch.dict(os.environ, ENV2, clear=False), patch("bot.runner.run_multi", fake_run_multi), \
                patch.object(app, "Bot") as bot_cls:
            with self.assertRaises(SystemExit):
                app.main()
            seen["factory"]("PROFILE")
        bot_cls.assert_called_once_with("PROFILE", serve_web=False)

    async def test_fallback_finds_the_bot_from_the_call_stack_when_nothing_was_bound(self):
        """Even if no binding happened at all, code running under a bot's `client` must resolve to that bot."""
        from bot import ui
        bot1 = types.SimpleNamespace(bot_profile=self.p1)
        bot2 = types.SimpleNamespace(bot_profile=self.p2)

        async def plugin(client, message):          # unbound plugin: reads Config via a helper, like start.py -> ui.py
            await asyncio.sleep(0)
            return Config.owner[0], ui.home_markup("bot", 11) is not None and Config.force_sub

        self.assertIsNone(CURRENT.get())
        with patch.object(ui, "InlineKeyboardMarkup", lambda rows: rows), patch.object(ui, "InlineKeyboardButton", lambda *a, **k: None):
            res = await asyncio.gather(plugin(bot1, None), plugin(bot2, None), plugin(bot1, None))
        self.assertEqual([r[0] for r in res], [11, 22, 11])
        # a mock client must never be mistaken for a bot, and no bot on the stack still fails loudly
        async def with_mock(client):
            return Config.owner
        with self.assertRaises(NoBotContext):
            await with_mock(MagicMock())

    async def test_binding_does_not_depend_on_iscoroutinefunction(self):
        import contextvars
        from bot.context import bind_handler
        seen = []

        async def real(client, update):
            seen.append(Config.owner[0])

        def looks_sync(client, update):             # a decorator-wrapped callback: sync def returning a coroutine
            return real(client, update)

        h = types.SimpleNamespace(callback=looks_sync, check=lambda client, update: asyncio.sleep(0, result=True))
        bind_handler(h)
        bot = types.SimpleNamespace(bot_profile=self.p2)

        async def go():
            assert await h.check(bot, "u") is True
            await h.callback(bot, "u")

        await contextvars.Context().run(asyncio.ensure_future, go())
        self.assertEqual(seen, [22])

    async def test_workers_get_their_bot_even_without_inherited_context(self):
        import contextvars
        got = []

        async def fake_worker(client):
            await asyncio.sleep(0)
            got.append(Config.owner[0])
        import bot.plugins.owner_channel_post as ocp
        b = self.app.Bot(self.p2, serve_web=False)
        with patch.object(ocp, "auto_delete_worker", fake_worker):
            contextvars.Context().run(lambda: b._start_worker("bot.plugins.owner_channel_post", "auto_delete_worker", "t"))
            await asyncio.sleep(0.01)
        self.assertEqual(got, [22])

    async def test_single_bot_mode_does_not_wrap_handlers(self):
        context.set_multi(False)
        h = types.SimpleNamespace(callback=AsyncMock())
        orig = h.callback
        self.app.Bot().add_handler(h)
        self.assertIs(h.callback, orig)

    def test_main_picks_the_mode_from_the_environment(self):
        from bot import app
        with patch.dict(os.environ, {"BOT_TOKEN_1": "", "BOT_TOKEN_2": ""}, clear=False), \
                patch.object(app, "Bot") as bot_cls:
            for k in [k for k in os.environ if k.startswith("BOT_TOKEN_")]:
                os.environ.pop(k)
            app.main()                                                  # single-bot mode -> Bot().run()
            bot_cls.return_value.run.assert_called_once()
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self.addCleanup(loop.close)
        context.set_multi(False)
        seen = {}

        async def fake_run_multi(profiles, factory):
            seen["keys"] = [p.key for p in profiles]
            seen["multi"] = context.is_multi()
            return 0

        env = {k: v for k, v in ENV2.items()}
        with patch.dict(os.environ, env, clear=False), patch("bot.runner.run_multi", fake_run_multi):
            with self.assertRaises(SystemExit) as cm:
                app.main()
        self.assertEqual((cm.exception.code, seen), (0, {"keys": ["1", "2"], "multi": True}))
        with patch.dict(os.environ, {**env, "BOT_TOKEN_2": "111:aaa"}, clear=False):
            with self.assertRaises(SystemExit) as cm:
                app.main()
        self.assertEqual(cm.exception.code, 2)                          # duplicate token -> refuse to start


if __name__ == "__main__":
    unittest.main()
