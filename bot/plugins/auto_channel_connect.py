import logging
from pyrogram import Client, enums
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.config import Config
from helpers.broadcast import PREVIEW_OPTIONS
from helpers.moderation import user_html, channel_html, mod_markup

log = logging.getLogger(__name__)


async def _notify_owners(client, chat, admin_user, link, banned=False):
    """
    Tells every owner who added the bot where (user + channel link) with ban / leave buttons.
    Best effort: a failed DM to one owner never affects the channel setup.
    """
    chat_id = chat.id
    kind = "📢 Channel" if chat.type == enums.ChatType.CHANNEL else "👥 Group"
    public_link = f"https://t.me/{chat.username}" if getattr(chat, "username", None) else link

    members = None
    try:
        members = await client.get_chat_members_count(chat_id)
    except Exception:
        pass

    head = "🚫 <b>Banned user tried to add the bot — bot left automatically</b>" if banned else "🔔 <b>New Channel Connected</b>"
    text = (
        f"{head}\n\n"
        f"👤 <b>User:</b> {user_html(admin_user.id, admin_user.first_name, admin_user.username)}\n"
        f"{kind}: {channel_html(chat.title, public_link, chat_id)}"
    )
    if members:
        text += f"\n👥 <b>Members:</b> <code>{members:,}</code>"

    markup = await mod_markup(client, admin_user.id, 0 if banned else chat_id)
    for owner_id in Config.owner:
        try:
            await client.send_message(owner_id, text, parse_mode=enums.ParseMode.HTML,
                                      reply_markup=markup, **PREVIEW_OPTIONS)
        except Exception as e:
            log.warning(f"Could not notify owner {owner_id}: {e}")


@Client.on_chat_member_updated()
async def auto_channel_connect(client, chat_member_updated):
    """
    Automatically detects when the bot is added to a Channel or Group as Admin.
    Zero-command setup: registers channel to the user and messages them in PM.
    """
    new_member = chat_member_updated.new_chat_member
    old_member = chat_member_updated.old_chat_member
    
    # Check if this update is about our bot
    if not new_member or new_member.user.id != client.me.id:
        return

    # Check if bot became an administrator
    if new_member.status in [enums.ChatMemberStatus.ADMINISTRATOR, enums.ChatMemberStatus.OWNER]:
        chat = chat_member_updated.chat
        admin_user = chat_member_updated.from_user

        if not admin_user:
            return

        chat_id = chat.id
        chat_title = chat.title or "Channel"

        # Banned users can't use the bot: leave right away and tell the owners
        if admin_user.id not in Config.owner and client.db.is_banned(admin_user.id):
            log.info(f"Banned user {admin_user.id} added the bot to {chat_title} ({chat_id}); leaving.")
            try:
                await client.leave_chat(chat_id)
            except Exception as e:
                log.warning(f"Could not leave {chat_id}: {e}")
            await _notify_owners(client, chat, admin_user, None, banned=True)
            return

        # Generate invite link if possible
        invite_link = None
        try:
            invite = await client.create_chat_invite_link(chat_id)
            invite_link = invite.invite_link
        except Exception:
            clean_id = str(chat_id).replace("-100", "")
            invite_link = f"https://t.me/c/{clean_id}/1"

        # Save to database with admin_id attached
        await client.db.new_channel(
            channel_id=chat_id,
            admin_id=admin_user.id,
            title=chat_title,
            link=invite_link
        )
        log.info(f"Bot connected to {chat_title} ({chat_id}) by user {admin_user.first_name} ({admin_user.id})")

        # Notify the owners (user + channel link + Ban / Leave buttons)
        was_admin = bool(old_member and old_member.status in (enums.ChatMemberStatus.ADMINISTRATOR, enums.ChatMemberStatus.OWNER))
        if not was_admin and admin_user.id not in Config.owner:
            await _notify_owners(client, chat, admin_user, invite_link)

        # Notify admin in private chat with inline action buttons
        buttons = [
            [
                InlineKeyboardButton("✏️ Set Welcome Message", callback_data=f"set_wc_{chat_id}"),
                InlineKeyboardButton("⚡ Accept Old Requests", callback_data=f"start_old_req_{chat_id}")
            ],
            [
                InlineKeyboardButton("⚙️ Change Mode (Auto/Manual)", callback_data=f"toggle_mode_{chat_id}"),
                InlineKeyboardButton("📢 All My Channels", callback_data="user_channels")
            ]
        ]

        try:
            await client.send_message(
                chat_id=admin_user.id,
                text=(
                    f"🎉 **Channel Successfully Connected!**\n\n"
                    f"📢 **Title:** [{chat_title}]({invite_link})\n"
                    f"🆔 **ID:** `{chat_id}`\n"
                    f"⚙️ **Default Mode:** `Auto-Approve`\n\n"
                    f"You don't need to type any commands! Use the buttons below to manage this channel:"
                ),
                reply_markup=InlineKeyboardMarkup(buttons),
                disable_web_page_preview=True
            )
        except Exception as e:
            log.warning(f"Could not PM admin {admin_user.id}: {e}")

    # Check if bot was removed, kicked, or demoted from administrator
    elif new_member.status in [enums.ChatMemberStatus.BANNED, enums.ChatMemberStatus.LEFT, enums.ChatMemberStatus.RESTRICTED, enums.ChatMemberStatus.MEMBER]:
        chat_id = chat_member_updated.chat.id
        await client.db.delete_channel(chat_id)
        log.info(f"Bot was removed or demoted from channel {chat_id}, removed from database.")
