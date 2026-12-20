"""
Owner moderation helpers: HTML snippets for notifications, the ban / leave button
panel, and "make the bot leave a channel".
"""
import html
import asyncio
import logging

from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

log = logging.getLogger(__name__)


def esc(text):
    return html.escape(str(text or ""), quote=True)


def user_html(user_id, name=None, username=None):
    """Clickable user mention + @username + id (HTML parse mode)."""
    label = esc((name or "").strip() or f"User {user_id}")
    uname = f" • @{esc(username)}" if username else ""
    return f'<a href="tg://user?id={int(user_id)}">{label}</a>{uname} • <code>{int(user_id)}</code>'


def channel_html(title, link, chat_id):
    """Channel title linked to its invite/public link + id (HTML parse mode)."""
    label = esc((title or "").strip() or "Channel")
    if link and str(link).startswith(("http://", "https://")):
        return f'<a href="{esc(link)}">{label}</a> • <code>{int(chat_id)}</code>'
    return f"{label} • <code>{int(chat_id)}</code>"


async def mod_markup(client, user_id, chat_id=0):
    """
    Button panel for the owner. Callback data: ow_<action>_<user_id>_<chat_id>
    (chat_id = 0 means "no channel", e.g. when used from /ban).
    """
    uid, cid = int(user_id), int(chat_id or 0)
    banned = client.db.is_banned(uid)

    present = False
    if cid:
        try:
            present = bool(await client.db.get_channel(cid))
        except Exception:
            present = False

    first = [
        InlineKeyboardButton("✅ Unban User", callback_data=f"ow_unban_{uid}_{cid}")
        if banned else
        InlineKeyboardButton("🚫 Ban User", callback_data=f"ow_ban_{uid}_{cid}")
    ]
    if present:
        first.append(InlineKeyboardButton("🚪 Leave Channel", callback_data=f"ow_leave_{uid}_{cid}"))
    rows = [first]
    if present and not banned:
        rows.append([InlineKeyboardButton("🚫 Ban + Leave", callback_data=f"ow_banleave_{uid}_{cid}")])
    if banned:
        try:
            others = len(await client.db.get_user_channels(uid))
        except Exception:
            others = 0
        if others:
            rows.append([InlineKeyboardButton(
                f"🚪 Leave all their channels ({others})", callback_data=f"ow_leaveall_{uid}_{cid}"
            )])
    return InlineKeyboardMarkup(rows)


async def leave_channel(client, chat_id):
    """
    Bot leaves the chat and the channel is removed from the DB (settings + pending queue).
    Returns True if Telegram confirmed the leave, False if it failed (e.g. bot already removed).
    """
    chat_id = int(chat_id)
    left = True
    try:
        await client.leave_chat(chat_id)
    except Exception as e:
        left = False
        log.warning(f"Could not leave {chat_id}: {e.__class__.__name__}: {e}")
    try:
        await client.db.delete_channel(chat_id)
    except Exception as e:
        log.warning(f"Could not delete channel {chat_id} from DB: {e}")
    try:
        from helpers.old_request_helper import invalidate_pending_cache
        invalidate_pending_cache(chat_id)
    except Exception:
        pass
    return left


async def leave_all_channels_of(client, user_id):
    """Leave every connected channel whose admin_id is this user. Returns (left, failed)."""
    left = failed = 0
    for ch in await client.db.get_user_channels(user_id):
        cid = ch.get("channel_id")
        if not cid:
            continue
        if await leave_channel(client, cid):
            left += 1
        else:
            failed += 1
        await asyncio.sleep(0.3)
    return left, failed
