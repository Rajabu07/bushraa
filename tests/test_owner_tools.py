"""
Tests for the owner tools (ban list, moderation buttons, inactive-user cleanup, approve-all).
Pyrogram / motor are stubbed ONLY when they are not installed, so this also runs in a bare CI.
"""
import sys
import types
import unittest
from unittest.mock import patch, AsyncMock


def _install_stubs():
    try:
        import pyrogram  # noqa: F401
    except ImportError:
        class _Err(Exception):
            pass

        class FloodWait(_Err):
            def __init__(self, value=0):
                self.value = value

        errors = types.ModuleType("pyrogram.errors")
        errors.FloodWait = FloodWait
        for n in ("UserIsBlocked", "InputUserDeactivated", "PeerIdInvalid"):
            setattr(errors, n, type(n, (_Err,), {}))

        class Btn:
            def __init__(self, text, callback_data=None, url=None):
                self.text, self.callback_data, self.url = text, callback_data, url

        class Markup:
            def __init__(self, rows):
                self.inline_keyboard = rows

        ptypes = types.ModuleType("pyrogram.types")
        ptypes.InlineKeyboardButton, ptypes.InlineKeyboardMarkup = Btn, Markup

        enums = types.ModuleType("pyrogram.enums")
        enums.ChatAction = types.SimpleNamespace(CANCEL="cancel")
        enums.ParseMode = types.SimpleNamespace(HTML="html")

        pyro = types.ModuleType("pyrogram")
        pyro.enums, pyro.errors, pyro.types = enums, errors, ptypes
        sys.modules.update({"pyrogram": pyro, "pyrogram.errors": errors,
                            "pyrogram.types": ptypes, "pyrogram.enums": enums})
    try:
        import motor  # noqa: F401
    except ImportError:
        class _FakeDB:
            def __getattr__(self, name):
                return None

        class _FakeClient:
            def __init__(self, *a, **k):
                pass

            def __getitem__(self, name):
                return _FakeDB()

        motor = types.ModuleType("motor")
        motor_asyncio = types.ModuleType("motor.motor_asyncio")
        motor_asyncio.AsyncIOMotorClient = _FakeClient
        motor.motor_asyncio = motor_asyncio
        pymongo = types.ModuleType("pymongo")
        pm_errors = types.ModuleType("pymongo.errors")
        pm_errors.DuplicateKeyError = type("DuplicateKeyError", (Exception,), {})
        pymongo.errors = pm_errors
        sys.modules.update({"motor": motor, "motor.motor_asyncio": motor_asyncio,
                            "pymongo": pymongo, "pymongo.errors": pm_errors})


_install_stubs()

from pyrogram.errors import FloodWait, UserIsBlocked, InputUserDeactivated, PeerIdInvalid  # noqa: E402
from helpers import owner_jobs as jobs  # noqa: E402
from helpers.moderation import user_html, channel_html, mod_markup, leave_channel  # noqa: E402
from bot.database.database import Database  # noqa: E402


# ---------------------------------------------------------------- fakes
class FakeMsg:
    def __init__(self):
        self.texts = []

    async def edit_text(self, text, **kw):
        self.texts.append(text)


class FakeCursor:
    def __init__(self, docs):
        self._docs = list(docs)

    def __aiter__(self):
        async def gen():
            for d in self._docs:
                yield d
        return gen()

    async def close(self):
        pass

    async def to_list(self, length=None):
        return self._docs


class FakeDB:
    def __init__(self, user_ids=(), channels=(), banned=()):
        self.users = set(user_ids)
        self.channels = list(channels)
        self.banned = set(banned)
        self.deleted_batches = []
        self.deleted_channels = []

    def is_banned(self, uid):
        return int(uid) in self.banned

    async def get_channel(self, cid):
        return next((c for c in self.channels if c["channel_id"] == int(cid)), None)

    async def get_user_channels(self, uid):
        return [c for c in self.channels if c.get("admin_id") == int(uid)]

    async def delete_channel(self, cid):
        self.deleted_channels.append(int(cid))
        self.channels = [c for c in self.channels if c["channel_id"] != int(cid)]

    async def total_users_count(self):
        return len(self.users)

    async def get_all_users(self):
        return FakeCursor([{"id": u} for u in sorted(self.users)])

    async def delete_users(self, ids):
        self.deleted_batches.append(list(ids))
        before = len(self.users)
        self.users -= set(ids)
        return before - len(self.users)

    async def get_all_channels(self):
        return FakeCursor(self.channels)


class FakeClient:
    def __init__(self, db, dead=(), deactivated=(), invalid=(), broken=()):
        self.db = db
        self.dead, self.deactivated, self.invalid, self.broken = set(dead), set(deactivated), set(invalid), set(broken)
        self.sent = []
        self.left = []

    async def send_chat_action(self, uid, action):
        if uid in self.dead:
            raise UserIsBlocked()
        if uid in self.deactivated:
            raise InputUserDeactivated()
        if uid in self.invalid:
            raise PeerIdInvalid()
        if uid in self.broken:
            raise RuntimeError("boom")

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))
        return FakeMsg()

    async def leave_chat(self, chat_id):
        self.left.append(chat_id)


def run_no_sleep():
    return patch("asyncio.sleep", new=AsyncMock())


# ---------------------------------------------------------------- tests
class HtmlHelperTests(unittest.TestCase):
    def test_user_html_escapes(self):
        out = user_html(42, "<b>Evil</b>", "na&me")
        self.assertIn("&lt;b&gt;Evil&lt;/b&gt;", out)
        self.assertIn("@na&amp;me", out)
        self.assertIn("tg://user?id=42", out)
        self.assertIn("<code>42</code>", out)

    def test_channel_html_link_rules(self):
        self.assertIn('href="https://t.me/x"', channel_html("T", "https://t.me/x", -1001))
        self.assertNotIn("href", channel_html("T", "javascript:alert(1)", -1001))
        self.assertNotIn("href", channel_html("T", None, -1001))


class ModerationMarkupTests(unittest.IsolatedAsyncioTestCase):
    def _datas(self, markup):
        return [b.callback_data for row in markup.inline_keyboard for b in row]

    async def test_fresh_channel_has_ban_leave_and_combo(self):
        db = FakeDB(channels=[{"channel_id": -1001, "admin_id": 7}])
        datas = self._datas(await mod_markup(FakeClient(db), 7, -1001))
        self.assertEqual(datas, ["ow_ban_7_-1001", "ow_leave_7_-1001", "ow_banleave_7_-1001"])

    async def test_banned_user_gets_unban_and_leave_all(self):
        db = FakeDB(channels=[{"channel_id": -1001, "admin_id": 7}], banned=[7])
        datas = self._datas(await mod_markup(FakeClient(db), 7, -1001))
        self.assertEqual(datas, ["ow_unban_7_-1001", "ow_leave_7_-1001", "ow_leaveall_7_-1001"])

    async def test_no_channel_context(self):
        db = FakeDB()
        datas = self._datas(await mod_markup(FakeClient(db), 7, 0))
        self.assertEqual(datas, ["ow_ban_7_0"])

    async def test_callback_data_fits_telegram_limit(self):
        db = FakeDB(channels=[{"channel_id": -1009999999999, "admin_id": 9999999999}])
        for d in self._datas(await mod_markup(FakeClient(db), 9999999999, -1009999999999)):
            self.assertLessEqual(len(d.encode()), 64, d)

    async def test_leave_channel_removes_from_db_even_if_leave_fails(self):
        db = FakeDB(channels=[{"channel_id": -1001, "admin_id": 7}])
        client = FakeClient(db)
        self.assertTrue(await leave_channel(client, -1001))
        self.assertEqual(client.left, [-1001])
        self.assertEqual(db.deleted_channels, [-1001])

        async def boom(_):
            raise RuntimeError("already out")
        client.leave_chat = boom
        self.assertFalse(await leave_channel(client, -1002))
        self.assertEqual(db.deleted_channels, [-1001, -1002])


class ProbeTests(unittest.IsolatedAsyncioTestCase):
    async def test_classification(self):
        client = FakeClient(FakeDB(), dead={2}, deactivated={3}, invalid={4}, broken={5})
        got = [await jobs.probe_user(client, u) for u in (1, 2, 3, 4, 5)]
        self.assertEqual(got, ["ok", "dead", "dead", "unknown", "unknown"])

    async def test_floodwait_is_retried(self):
        calls = {"n": 0}

        class C(FakeClient):
            async def send_chat_action(self, uid, action):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise FloodWait(0)

        with run_no_sleep():
            self.assertEqual(await jobs.probe_user(C(FakeDB()), 1), "ok")
        self.assertEqual(calls["n"], 2)


class CleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_blocked_and_deactivated_are_deleted(self):
        users = range(1, 46)                      # 45 users -> 3 batches of 20/20/5
        db = FakeDB(user_ids=users)
        client = FakeClient(db, dead={3, 10}, deactivated={44}, invalid={20, 21}, broken={7})
        status = FakeMsg()
        with run_no_sleep():
            state = await jobs.run_cleanup(client, 1, status)
        self.assertEqual(sorted(u for b in db.deleted_batches for u in b), [3, 10, 44])
        self.assertEqual(state["checked"], 45)
        self.assertEqual(state["removed"], 3)
        self.assertEqual(state["unknown"], 3)          # 20, 21 (invalid) + 7 (broken)
        self.assertEqual(state["left"], 42)
        self.assertIn("Cleanup Finished", status.texts[-1])
        # unverifiable users must survive
        self.assertTrue({7, 20, 21} <= db.users)

    async def test_refuses_to_run_twice(self):
        db = FakeDB(user_ids=[1])
        client = FakeClient(db)
        async with jobs._get_lock():
            self.assertIsNone(await jobs.run_cleanup(client, 1, FakeMsg()))
        self.assertTrue(any("already running" in t for _, t in client.sent))


class ApproveAllTests(unittest.IsolatedAsyncioTestCase):
    async def test_runs_every_real_channel_and_reports_issues(self):
        fake = types.ModuleType("helpers.old_request_helper")
        calls, issues = [], {-1002: "Userbot session is not active"}

        async def approve_batch_requests(client, cid, count=100):
            calls.append((cid, count))
            if cid == -1003:
                raise RuntimeError("kaboom")
            return {-1001: 5, -1002: 2}.get(cid, 0)

        fake.approve_batch_requests = approve_batch_requests
        fake.get_last_issue = lambda cid: issues.get(cid)
        channels = [{"channel_id": -1001, "title": "A"}, {"channel_id": -1002, "title": "B"},
                    {"channel_id": -1003, "title": "C"}, {"channel_id": 0, "title": "ghost"}]
        client = FakeClient(FakeDB(channels=channels))
        status = FakeMsg()
        with patch.dict(sys.modules, {"helpers.old_request_helper": fake}), run_no_sleep():
            state = await jobs.run_approve_all(client, 1, status)
        self.assertEqual([c for c, _ in calls], [-1001, -1002, -1003])   # ghost channel skipped
        self.assertEqual(state["approved"], 7)
        self.assertEqual(state["done"], 3)
        final = status.texts[-1]
        self.assertIn("Approve-All Finished", final)
        self.assertIn("Userbot session is not active", final)
        self.assertIn("kaboom", final)

    async def test_stop_after_current_channel(self):
        fake = types.ModuleType("helpers.old_request_helper")
        seen = []

        async def approve_batch_requests(client, cid, count=100):
            seen.append(cid)
            for jid in list(jobs._ACTIVE):
                jobs.request_stop(jid)       # owner taps Stop during the first channel
            return 1

        fake.approve_batch_requests = approve_batch_requests
        fake.get_last_issue = lambda cid: None
        channels = [{"channel_id": -1001}, {"channel_id": -1002}, {"channel_id": -1003}]
        client = FakeClient(FakeDB(channels=channels))
        with patch.dict(sys.modules, {"helpers.old_request_helper": fake}), run_no_sleep():
            state = await jobs.run_approve_all(client, 1, FakeMsg())
        self.assertEqual(seen, [-1001])
        self.assertTrue(state["cancel"])


class _FakeCol:
    def __init__(self):
        self.docs, self.deleted = {}, 0

    async def update_one(self, flt, upd, upsert=False):
        key = flt["user_id"]
        new = key not in self.docs
        if new and upsert:
            self.docs[key] = upd.get("$setOnInsert", {})
        return types.SimpleNamespace(upserted_id=key if new else None)

    async def delete_one(self, flt):
        n = 1 if self.docs.pop(flt["user_id"], None) is not None else 0
        return types.SimpleNamespace(deleted_count=n)

    async def delete_many(self, flt):
        return types.SimpleNamespace(deleted_count=0)


class DatabaseBanTests(unittest.IsolatedAsyncioTestCase):
    def _db(self):
        db = Database("mongodb://localhost:27017", "t")
        db.banned, db.col, db.followups = _FakeCol(), _FakeCol(), _FakeCol()
        db.inserted = []

        async def insert_one(doc):
            db.inserted.append(doc)
        db.col.insert_one = insert_one
        return db

    async def test_ban_unban_cycle(self):
        db = self._db()
        self.assertFalse(db.is_banned(5))
        self.assertTrue(await db.ban_user(5, by=1))
        self.assertTrue(db.is_banned(5))
        self.assertFalse(await db.ban_user(5, by=1))      # already banned
        self.assertTrue(await db.unban_user(5))
        self.assertFalse(db.is_banned(5))
        self.assertFalse(await db.unban_user(5))

    async def test_banned_user_is_not_re_added(self):
        db = self._db()
        await db.ban_user(9)
        await db.add_user(9)
        self.assertEqual(db.inserted, [])
        await db.add_user(10)
        self.assertEqual(len(db.inserted), 1)

    def test_is_banned_handles_garbage(self):
        db = self._db()
        self.assertFalse(db.is_banned(None))
        self.assertFalse(db.is_banned("abc"))


if __name__ == "__main__":
    unittest.main()
