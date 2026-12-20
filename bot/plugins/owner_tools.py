"""
Owner-only tools:

  /ban <user_id>      /unban <user_id>      /banned
  /leave <channel_id> (bot leaves that channel)
  /approveall         (approve pending requests of ALL channels)
  /cleanup            (remove users who blocked the bot / deleted their account)

plus the buttons used by the "new channel connected" notification and the Owner Panel.
"""
import logging
from pyrogram import Client, filters, enums
from bot.context import enter, leave
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.config import Config
from helpers import owner_jobs as jobs
from helpers import broadcast as bc
from helpers.moderation import esc, mod_markup, leave_channel, leave_all_channels_of
from helpers.utils import spawn, normalize_channel_id

log = logging.getLogger(__name__)
HTML = enums.ParseMode.HTML


async def _owner_check(_, client, message):
    # async + binds the bot itself: must not depend on which task Pyrogram evaluates filters in
    token = enter(client)
    try:
        return bool(message.from_user and message.from_user.id in Config.owner)
    finally:
        leave(token)


owner_only = filters.create(_owner_check)


# ==========================================================================
# 1. BAN / UNBAN / LEAVE  (buttons from the "new channel" notification)
# ==========================================================================
@Client.on_callback_query(filters.regex(r"^ow_(ban|unban|leave|banleave|leaveall)_(\d+)_(-?\d+)$"))
async def cb_moderation(client, query):
    if query.from_user.id not in Config.owner:
        return await query.answer("⛔ Owner only.", show_alert=True)

    action = query.matches[0].group(1)
    uid, cid = int(query.matches[0].group(2)), int(query.matches[0].group(3))
    notes = []

    if action in ("ban", "banleave"):
        if uid in Config.owner:
            return await query.answer("⚠️ You can't ban an owner.", show_alert=True)
        newly = await client.db.ban_user(uid, by=query.from_user.id)
        notes.append("🚫 User banned" if newly else "🚫 User was already banned")

    if action == "unban":
        removed = await client.db.unban_user(uid)
        notes.append("✅ User unbanned" if removed else "ℹ️ User was not banned")

    if action in ("leave", "banleave") and cid:
        ok = await leave_channel(client, cid)
        notes.append("🚪 Bot left the channel" if ok else "🚪 Removed from DB (could not leave - already out?)")

    if action == "leaveall":
        left, failed = await leave_all_channels_of(client, uid)
        notes.append(f"🚪 Left {left} channel(s)" + (f", {failed} failed" if failed else ""))

    try:
        await query.message.edit_reply_markup(await mod_markup(client, uid, cid))
    except Exception:
        pass  # MessageNotModified
    await query.answer("\n".join(notes) or "Done", show_alert=True)


@Client.on_message(filters.command("ban") & filters.private & owner_only)
async def cmd_ban(client, message):
    parts = message.command
    if len(parts) < 2 or not parts[1].isdigit():
        return await message.reply("Usage: `/ban <user_id>`", quote=True)
    uid = int(parts[1])
    if uid in Config.owner:
        return await message.reply("⚠️ You can't ban an owner.", quote=True)
    newly = await client.db.ban_user(uid, by=message.from_user.id)
    await message.reply(
        f"🚫 User <code>{uid}</code> {'banned' if newly else 'was already banned'}.\n"
        f"They can no longer use the bot and are removed from broadcasts.",
        parse_mode=HTML, quote=True, reply_markup=await mod_markup(client, uid, 0)
    )


@Client.on_message(filters.command("unban") & filters.private & owner_only)
async def cmd_unban(client, message):
    parts = message.command
    if len(parts) < 2 or not parts[1].isdigit():
        return await message.reply("Usage: `/unban <user_id>`", quote=True)
    removed = await client.db.unban_user(int(parts[1]))
    await message.reply("✅ Unbanned." if removed else "ℹ️ That user was not banned.", quote=True)


@Client.on_message(filters.command("banned") & filters.private & owner_only)
async def cmd_banned(client, message):
    rows = await client.db.get_banned_users(limit=40)
    if not rows:
        return await message.reply("✅ No banned users.", quote=True)
    lines = [f"• <a href=\"tg://user?id={r['user_id']}\">{r['user_id']}</a>" for r in rows]
    await message.reply("🚫 <b>Banned users</b>\n\n" + "\n".join(lines) + "\n\nUse <code>/unban &lt;id&gt;</code> to remove.",
                        parse_mode=HTML, quote=True)


@Client.on_message(filters.command("leave") & filters.private & owner_only)
async def cmd_leave(client, message):
    cid = normalize_channel_id(message.command[1]) if len(message.command) > 1 else None
    if cid is None:
        return await message.reply("Usage: `/leave -100xxxxxxxxxx`  (channel id)", quote=True)
    ok = await leave_channel(client, cid)
    await message.reply(
        f"🚪 Bot left <code>{cid}</code> and it was removed from the database." if ok else
        f"⚠️ Could not leave <code>{cid}</code> (maybe the bot is already out). Removed from the database anyway.",
        parse_mode=HTML, quote=True
    )


# ==========================================================================
# 2. APPROVE REQUESTS OF ALL CHANNELS
# ==========================================================================
async def _approve_all_confirm(client):
    raw = await (await client.db.get_all_channels()).to_list(length=1000)
    n = len([c for c in raw if c.get("channel_id") and int(c["channel_id"]) != 0])
    text = (
        "⚡ <b>Approve requests of ALL channels</b>\n\n"
        f"📢 Connected channels: <b>{n}</b>\n\n"
        "• Queued requests are approved by the bot.\n"
        "• Old Telegram-side backlog needs the <b>Userbot Session</b> (channels without it are listed at the end).\n"
        "• Paced at ~0.4s per request to stay inside Telegram limits, so big backlogs take a while.\n"
        "• 🛑 Stop works after the current channel finishes."
    )
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("▶️ Start Now", callback_data="owner_approve_all_go")],
        [InlineKeyboardButton("🔙 Back to Owner Panel", callback_data="owner_panel")],
    ])
    return text, markup


@Client.on_callback_query(filters.regex(r"^owner_approve_all$"))
async def cb_approve_all(client, query):
    if query.from_user.id not in Config.owner:
        return await query.answer("⛔ Owner only.", show_alert=True)
    text, markup = await _approve_all_confirm(client)
    await query.message.edit_text(text, reply_markup=markup, parse_mode=HTML)


@Client.on_message(filters.command("approveall") & filters.private & owner_only)
async def cmd_approve_all(client, message):
    text, markup = await _approve_all_confirm(client)
    await message.reply(text, reply_markup=markup, parse_mode=HTML, quote=True)


@Client.on_callback_query(filters.regex(r"^owner_approve_all_go$"))
async def cb_approve_all_go(client, query):
    if query.from_user.id not in Config.owner:
        return await query.answer("⛔ Owner only.", show_alert=True)
    if jobs.is_busy():
        return await query.answer("⏳ Another owner job is already running.", show_alert=True)
    await query.answer("🚀 Started")
    spawn(jobs.run_approve_all(client, query.message.chat.id, query.message), name="approve-all")


# ==========================================================================
# 3. INACTIVE USERS CLEANUP
# ==========================================================================
async def _cleanup_confirm(client):
    total = await client.db.total_users_count()
    mins = max(1, int(total / max(1, Config.broadcast_batch) / 60) + 1)
    text = (
        "🧹 <b>Clean inactive users</b>\n\n"
        f"👥 Users in DB: <b>{total}</b>  (≈ {mins} min)\n\n"
        "Removes users who <b>blocked the bot</b> or <b>deleted their account</b> "
        "(detected with a silent check - nobody receives anything).\n"
        "Users that can't be verified are <b>kept</b>."
    )
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("▶️ Start Cleanup", callback_data="owner_cleanup_go")],
        [InlineKeyboardButton("🔙 Back to Owner Panel", callback_data="owner_panel")],
    ])
    return text, markup


@Client.on_callback_query(filters.regex(r"^owner_cleanup$"))
async def cb_cleanup(client, query):
    if query.from_user.id not in Config.owner:
        return await query.answer("⛔ Owner only.", show_alert=True)
    text, markup = await _cleanup_confirm(client)
    await query.message.edit_text(text, reply_markup=markup, parse_mode=HTML)


@Client.on_message(filters.command("cleanup") & filters.private & owner_only)
async def cmd_cleanup(client, message):
    text, markup = await _cleanup_confirm(client)
    await message.reply(text, reply_markup=markup, parse_mode=HTML, quote=True)


@Client.on_callback_query(filters.regex(r"^owner_cleanup_go$"))
async def cb_cleanup_go(client, query):
    if query.from_user.id not in Config.owner:
        return await query.answer("⛔ Owner only.", show_alert=True)
    if jobs.is_busy() or bc.is_running():
        return await query.answer("⏳ A broadcast / another owner job is running. Try again after it finishes.", show_alert=True)
    await query.answer("🚀 Started")
    spawn(jobs.run_cleanup(client, query.message.chat.id, query.message), name="user-cleanup")


# ==========================================================================
# 4. STOP BUTTON (shared by both jobs)
# ==========================================================================
@Client.on_callback_query(filters.regex(r"^job_stop_(\w+)$"))
async def cb_job_stop(client, query):
    if query.from_user.id not in Config.owner:
        return await query.answer("⛔ Owner only.", show_alert=True)
    ok = jobs.request_stop(query.matches[0].group(1))
    await query.answer("🛑 Stopping..." if ok else "Already finished.", show_alert=not ok)
