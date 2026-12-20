"""
Long-running owner jobs (one at a time, with live progress + Stop button):

  * run_cleanup      - removes users who blocked the bot / deleted their account
  * run_approve_all  - approves the pending join requests of EVERY connected channel
"""
import time
import uuid
import asyncio
import logging
from bot.context import PerBot
from types import SimpleNamespace

from pyrogram import enums
from pyrogram.errors import FloodWait, UserIsBlocked, InputUserDeactivated
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.config import Config
from helpers.moderation import esc
from helpers.utils import progress_bar, format_uptime

log = logging.getLogger(__name__)

APPROVE_ALL_LIMIT = 100000          # per channel, per run
PROGRESS_EVERY = 4                  # seconds between status edits
# ONLY these two mean "this user is really gone". PeerIdInvalid & co. are NOT in this
# list on purpose: they can happen to perfectly active users (e.g. after a redeploy).
DEAD_ERRORS = (UserIsBlocked, InputUserDeactivated)

_LOCK = PerBot(lambda: SimpleNamespace(lock=None))   # one owner job at a time PER BOT
_ACTIVE = PerBot(dict)


def _get_lock():
    if _LOCK.lock is None:
        _LOCK.lock = asyncio.Lock()
    return _LOCK.lock


def is_busy():
    return _get_lock().locked()


def request_stop(job_id):
    state = _ACTIVE.get(job_id)
    if state:
        state["cancel"] = True
        return True
    return False


def _stop_markup(job_id):
    return InlineKeyboardMarkup([[InlineKeyboardButton("🛑 Stop", callback_data=f"job_stop_{job_id}")]])


async def safe_edit(msg, text, markup=None):
    try:
        await msg.edit_text(text, reply_markup=markup, parse_mode=enums.ParseMode.HTML)
    except Exception:
        pass  # MessageNotModified / FloodWait etc. - progress display only


# ----------------------------------------------------------------------
# 1. Inactive-user cleanup
# ----------------------------------------------------------------------
async def probe_user(client, user_id):
    """
    Silent reachability check (a 'cancel typing' action - nothing is shown to the user).
    Returns 'ok' | 'dead' (blocked the bot / deleted account) | 'unknown' (could not verify).
    """
    for _ in range(3):
        try:
            await client.send_chat_action(int(user_id), enums.ChatAction.CANCEL)
            return "ok"
        except DEAD_ERRORS:
            return "dead"
        except FloodWait as e:
            await asyncio.sleep(min(e.value + 1, 60))
        except Exception:
            return "unknown"
    return "unknown"


def _cleanup_text(state, final=False):
    if final:
        head = "🛑 <b>Cleanup Stopped</b>" if state["cancel"] else "✅ <b>Cleanup Finished</b>"
    else:
        head = "🧹 <b>Cleaning inactive users...</b>"
    elapsed = time.time() - state["start"]
    text = (
        f"{head}\n\n"
        f"{progress_bar(state['checked'], state['total'])}\n"
        f"📊 <b>{state['checked']} / {state['total']}</b> checked\n\n"
        f"🗑 Removed (blocked / deleted): <code>{state['removed']}</code>\n"
        f"❔ Could not verify (kept): <code>{state['unknown']}</code>\n"
        f"⏱ <code>{format_uptime(elapsed)}</code>"
    )
    if final and state.get("left") is not None:
        text += f"\n👥 Users now in DB: <code>{state['left']}</code>"
    return text


async def run_cleanup(client, report_chat_id, status_msg=None):
    """Probe every user, delete the dead ones. Never raises."""
    lock = _get_lock()
    if lock.locked():
        await client.send_message(report_chat_id, "⏳ Another owner job is already running.")
        return None

    async with lock:
        job_id = uuid.uuid4().hex[:6]
        state = {"total": 0, "checked": 0, "removed": 0, "unknown": 0,
                 "cancel": False, "start": time.time(), "left": None}
        _ACTIVE[job_id] = state
        markup = _stop_markup(job_id)
        try:
            state["total"] = await client.db.total_users_count()
            text = _cleanup_text(state)
            if status_msg is None:
                status_msg = await client.send_message(
                    report_chat_id, text, reply_markup=markup, parse_mode=enums.ParseMode.HTML)
            else:
                await safe_edit(status_msg, text, markup)

            cursor = await client.db.get_all_users()
            last_edit = 0.0

            async def flush(ids):
                nonlocal last_edit
                t0 = time.time()
                results = await asyncio.gather(*[probe_user(client, u) for u in ids], return_exceptions=True)
                results = ["unknown" if isinstance(r, Exception) else r for r in results]
                dead = [u for u, r in zip(ids, results) if r == "dead"]
                state["checked"] += len(ids)
                state["unknown"] += results.count("unknown")
                if dead:
                    try:
                        state["removed"] += await client.db.delete_users(dead)
                    except Exception as e:
                        log.warning(f"Cleanup: could not delete {len(dead)} users: {e}")
                spent = time.time() - t0
                if spent < 1.0:
                    await asyncio.sleep(1.0 - spent)      # stay under ~20 requests/second
                if time.time() - last_edit >= PROGRESS_EVERY:
                    last_edit = time.time()
                    await safe_edit(status_msg, _cleanup_text(state), markup)

            batch = []
            async for user in cursor:
                if state["cancel"]:
                    break
                uid = user.get("id")
                if uid is None:
                    continue
                batch.append(int(uid))
                if len(batch) >= Config.broadcast_batch:
                    await flush(batch)
                    batch = []
            if batch and not state["cancel"]:
                await flush(batch)
            try:
                await cursor.close()
            except Exception:
                pass
        except Exception as e:
            log.error(f"Cleanup crashed: {e}", exc_info=True)
            try:
                await client.send_message(report_chat_id, f"⚠️ Cleanup stopped because of an error:\n<code>{esc(e)}</code>",
                                          parse_mode=enums.ParseMode.HTML)
            except Exception:
                pass
        finally:
            _ACTIVE.pop(job_id, None)

        try:
            state["left"] = await client.db.total_users_count()
        except Exception:
            pass
        log.info(f"Cleanup done: checked={state['checked']} removed={state['removed']} unknown={state['unknown']}")
        if status_msg is not None:
            await safe_edit(status_msg, _cleanup_text(state, final=True))
        return state


# ----------------------------------------------------------------------
# 2. Approve requests of ALL channels
# ----------------------------------------------------------------------
def _approve_all_text(state, final=False, issues=()):
    if final:
        head = "🛑 <b>Approve-All Stopped</b>" if state["cancel"] else "✅ <b>Approve-All Finished</b>"
    else:
        head = "⚡ <b>Approving requests in all channels...</b>"
    elapsed = time.time() - state["start"]
    text = (
        f"{head}\n\n"
        f"{progress_bar(state['done'], state['total'])}\n"
        f"📢 <b>{state['done']} / {state['total']}</b> channels\n"
        f"✅ Approved: <code>{state['approved']}</code>\n"
        f"⏱ <code>{format_uptime(elapsed)}</code>"
    )
    if not final and state.get("current"):
        text += f"\n\n🔄 Now: {esc(state['current'][:40])}"
    if final and issues:
        lines = [f"• {esc(t[:30])}: {esc(i[:110])}" for t, i in list(issues)[:10]]
        more = f"\n…and {len(issues) - 10} more" if len(issues) > 10 else ""
        text += "\n\n⚠️ <b>Needs attention:</b>\n" + "\n".join(lines) + more
    return text[:4000]


async def run_approve_all(client, report_chat_id, status_msg=None):
    """Runs the existing batch-approval engine for every connected channel, one by one. Never raises."""
    from helpers.old_request_helper import approve_batch_requests, get_last_issue

    lock = _get_lock()
    if lock.locked():
        await client.send_message(report_chat_id, "⏳ Another owner job is already running.")
        return None

    async with lock:
        job_id = uuid.uuid4().hex[:6]
        state = {"total": 0, "done": 0, "approved": 0, "cancel": False,
                 "start": time.time(), "current": ""}
        _ACTIVE[job_id] = state
        markup = _stop_markup(job_id)
        issues = []
        try:
            raw = await (await client.db.get_all_channels()).to_list(length=1000)
            channels = [c for c in raw if c.get("channel_id") and int(c["channel_id"]) != 0]
            state["total"] = len(channels)

            text = _approve_all_text(state)
            if status_msg is None:
                status_msg = await client.send_message(
                    report_chat_id, text, reply_markup=markup, parse_mode=enums.ParseMode.HTML)
            else:
                await safe_edit(status_msg, text, markup)

            last_edit = 0.0
            for ch in channels:
                if state["cancel"]:
                    break
                cid = int(ch["channel_id"])
                title = ch.get("title") or f"Channel {cid}"
                state["current"] = title
                if time.time() - last_edit >= PROGRESS_EVERY:
                    last_edit = time.time()
                    await safe_edit(status_msg, _approve_all_text(state), markup)
                try:
                    n = await approve_batch_requests(client, cid, count=APPROVE_ALL_LIMIT)
                    issue = get_last_issue(cid)
                    if issue:
                        issues.append((title, issue))
                except Exception as e:
                    n = 0
                    issues.append((title, f"{e.__class__.__name__}: {e}"))
                    log.error(f"Approve-all failed for {cid}: {e}", exc_info=True)
                state["approved"] += int(n or 0)
                state["done"] += 1
        except Exception as e:
            log.error(f"Approve-all crashed: {e}", exc_info=True)
            issues.append(("Job", f"{e.__class__.__name__}: {e}"))
        finally:
            _ACTIVE.pop(job_id, None)

        log.info(f"Approve-all done: channels={state['done']}/{state['total']} approved={state['approved']}")
        if status_msg is not None:
            await safe_edit(status_msg, _approve_all_text(state, final=True, issues=issues))
        return state
