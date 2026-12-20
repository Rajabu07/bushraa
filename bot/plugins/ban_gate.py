"""
Banned users are ignored everywhere. Runs in group -2 so it fires BEFORE force_sub
(group -1) and every normal handler; the ban check is an in-memory set lookup (no DB hit).
"""
from pyrogram import Client, filters
from bot.config import Config


def _is_blocked(user, client):
    return bool(user and user.id not in Config.owner and client.db.is_banned(user.id))


@Client.on_message(filters.private & filters.incoming, group=-2)
async def ban_gate_message(client, message):
    if _is_blocked(message.from_user, client):
        message.stop_propagation()


@Client.on_callback_query(group=-2)
async def ban_gate_callback(client, query):
    if _is_blocked(query.from_user, client):
        try:
            await query.answer("🚫 You are banned from using this bot.", show_alert=True)
        except Exception:
            pass
        query.stop_propagation()
