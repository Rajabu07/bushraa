import os
import re

from bot.context import NoBotContext, is_multi, resolve_profile

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

DEFAULT_OWNER = "7652736472"
DEFAULT_API_HASH = "0540168c2c5ef173522ac027349e87f6"
DEFAULT_API_ID = 37561073


def _b(get, name, default=False):
    val = get(name, None)
    if val is None:
        return default
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def _f(get, name, default):
    try:
        return float(get(name, default))
    except (TypeError, ValueError):
        return float(default)


def _i(get, name, default):
    try:
        return int(get(name, default))
    except (TypeError, ValueError):
        return int(default)


def read_settings(get, multi=False):
    """
    Builds every PER-BOT setting from `get(NAME, default)`.
    Single-bot mode passes os.getenv (identical to the original behaviour).
    Multi-bot mode passes a getter that understands NAME_1 / NAME_2 ... (see load_profiles).
    """
    force_sub_env = get("FORCE_SUB", None)
    if force_sub_env and (force_sub_env.isdigit() or (force_sub_env.startswith('-') and force_sub_env[1:].isdigit())):
        force_sub = int(force_sub_env)
    else:
        force_sub = force_sub_env

    owner_id_env = (get("OWNER_ID", "" if multi else DEFAULT_OWNER) or "").strip()
    owner = [int(u) for u in owner_id_env.replace(",", " ").split() if u.isdigit()]
    if not owner and not multi:
        owner = [int(DEFAULT_OWNER)]          # original behaviour: fall back to the built-in owner

    return {
        "api_hash": get("API_HASH", DEFAULT_API_HASH),
        "api_id": int(get("API_ID", DEFAULT_API_ID)),
        "bot_token": get("BOT_TOKEN", ""),
        "database_url": get("DATABASE_URL", "mongodb://localhost:27017"),
        "db_name": (get("DB_NAME", "approve") or "approve").strip() or "approve",
        "force_sub": force_sub,
        "log_channel": get("LOG_CHANNEL", None),
        "owner": owner,
        # Mandatory permanent button on all welcome messages (Owner sponsor/promotion)
        "mandatory_btn_text": get("MANDATORY_BTN_TEXT", "💲💲 Join Now 💲💲"),
        "mandatory_btn_url": get("MANDATORY_BTN_URL", "https://t.me/+9b9PYr2PPZ9lODI1"),
        "webhook_secret": (get("WEBHOOK_SECRET", "") or "").strip(),
        "followup_days": _f(get, "FOLLOWUP_DAYS", 3),
        "followup_default_enabled": _b(get, "FOLLOWUP_ENABLED", True),
        "broadcast_batch": max(1, _i(get, "BROADCAST_BATCH", 20)),
        # 0 = OFF (default). >0 keeps every sent message id in RAM until deleted
        "broadcast_auto_delete_hours": _f(get, "BROADCAST_AUTO_DELETE_HOURS", 0),
        "channels_per_page": int(get("CHANNELS_PER_PAGE", 10)),
        "posts_per_page": int(get("POSTS_PER_PAGE", 10)),
        # Optional Userbot Session for approving old/pre-existing backlog requests
        "user_session": get("USER_SESSION", None),
    }


PER_BOT_KEYS = frozenset(read_settings(lambda n, d=None: d).keys())
_BASE = read_settings(os.getenv)


class _ConfigMeta(type):
    """Config.<per-bot setting> resolves to the CURRENT bot's value (multi-bot mode)."""

    def __getattribute__(cls, name):
        if name in PER_BOT_KEYS:
            profile = resolve_profile()
            if profile is not None:
                return profile.settings[name]
            if is_multi():
                raise NoBotContext(f"Config.{name} was read outside of a bot context")
        return type.__getattribute__(cls, name)


class Config(metaclass=_ConfigMeta):
    # ---------------- Per-bot settings (see read_settings) ----------------
    api_hash = _BASE["api_hash"]
    api_id = _BASE["api_id"]
    bot_token = _BASE["bot_token"]
    database_url = _BASE["database_url"]
    db_name = _BASE["db_name"]            # use a different DB_NAME per bot when sharing one MongoDB
    force_sub = _BASE["force_sub"]
    log_channel = _BASE["log_channel"]
    owner = _BASE["owner"]
    mandatory_btn_text = _BASE["mandatory_btn_text"]
    mandatory_btn_url = _BASE["mandatory_btn_url"]
    webhook_secret = _BASE["webhook_secret"]                  # enables /webhook/<secret>
    followup_days = _BASE["followup_days"]                    # default: 3 days after approval
    followup_default_enabled = _BASE["followup_default_enabled"]
    broadcast_batch = _BASE["broadcast_batch"]                # parallel sends per second
    broadcast_auto_delete_hours = _BASE["broadcast_auto_delete_hours"]
    channels_per_page = _BASE["channels_per_page"]
    posts_per_page = _BASE["posts_per_page"]
    user_session = _BASE["user_session"]

    # ---------------- Process-wide settings (shared by all bots) ----------------
    log_level = os.getenv("LOG_LEVEL", "INFO").upper()
    log_file = os.getenv("LOG_FILE", "")  # optional rotating file, e.g. bot.log
    # WEB_SERVER: "auto" (default) = start only when Railway provides PORT
    web_server = os.getenv("WEB_SERVER", "auto").strip().lower()
    port = _i(os.getenv, "PORT", 8080)
    webhook_url = os.getenv("WEBHOOK_URL", "").strip().rstrip("/")   # https://your-app.up.railway.app

    # Telegram Admin permissions for deep links (including Ban Users & Add Admins)
    # restrict_members = Ban Users
    # promote_members = Add New Admins
    admin_permissions = "change_info+post_messages+edit_messages+delete_messages+restrict_members+invite_users+pin_messages+promote_members+manage_chat"

    @classmethod
    def get_add_channel_url(cls, bot_username):
        return f"https://t.me/{bot_username}?startchannel=true&admin={cls.admin_permissions}"

    @classmethod
    def get_add_group_url(cls, bot_username):
        return f"https://t.me/{bot_username}?startgroup=true&admin={cls.admin_permissions}"


# ======================================================================
# Multi-bot profiles:  BOT_TOKEN_1, BOT_TOKEN_2, ...   (one process, one service)
# ======================================================================
# Never inherited from the un-suffixed variable (sharing them would mix the bots up):
_NO_FALLBACK = frozenset({"BOT_TOKEN", "USER_SESSION", "WEBHOOK_SECRET", "DB_NAME"})


class ConfigError(Exception):
    """Two bots would collide (same token / same database / same session ...)."""


class BotProfile:
    """One bot of a multi-bot deployment: its key ("1", "2"...), settings and config error."""

    def __init__(self, key, settings=None, error=None):
        self.key = str(key)
        self.settings = settings or {}
        self.error = error

    def __repr__(self):
        return f"<BotProfile {self.key} error={self.error!r}>"


def discover_bot_ids(environ=None):
    environ = os.environ if environ is None else environ
    ids = []
    for k, v in environ.items():
        m = re.fullmatch(r"BOT_TOKEN_(\d+)", k)
        if m and str(v).strip():
            ids.append(int(m.group(1)))
    return sorted(set(ids))


def _make_getter(environ, n):
    def get(name, default=None):
        key = f"{name}_{n}"
        if key in environ:
            return environ[key]
        if name in _NO_FALLBACK:
            return default
        return environ.get(name, default)
    return get


def load_profiles(environ=None):
    """Returns the list of BotProfile (empty list = single-bot mode). Raises ConfigError on conflicts."""
    environ = os.environ if environ is None else environ
    ids = discover_bot_ids(environ)
    profiles = []
    for n in ids:
        get = _make_getter(environ, n)
        try:
            s = read_settings(get, multi=True)
            s["bot_token"] = str(environ[f"BOT_TOKEN_{n}"]).strip()
            db_name = (environ.get(f"DB_NAME_{n}") or "").strip()
            if not db_name:
                # bot 1 keeps the original database ("approve" / DB_NAME) so existing data stays;
                # every other bot gets its own database on the same MongoDB.
                db_name = ((environ.get("DB_NAME") or "").strip() or "approve") if n == 1 else f"approve_{n}"
            s["db_name"] = db_name
            err = None if s["owner"] else f"OWNER_ID_{n} (or OWNER_ID) is missing / has no valid numeric id"
            profiles.append(BotProfile(n, s, err))
        except Exception as e:   # e.g. API_ID_2=abc - only THAT bot is disabled, the others keep running
            profiles.append(BotProfile(n, {}, f"invalid settings: {e.__class__.__name__}: {e}"))

    ok = [p for p in profiles if not p.error]
    problems = []

    def _dups(label, values):
        seen = {}
        for p, v in values:
            if v in seen:
                problems.append(f"bots {seen[v]} and {p.key} use the same {label}")
            else:
                seen[v] = p.key

    _dups("BOT_TOKEN", [(p, p.settings["bot_token"]) for p in ok])
    _dups("database (DATABASE_URL + DB_NAME) - their data would be mixed up",
          [(p, (p.settings["database_url"], p.settings["db_name"])) for p in ok])
    _dups("USER_SESSION (Telegram would revoke it)",
          [(p, p.settings["user_session"]) for p in ok if p.settings["user_session"]])
    _dups("WEBHOOK_SECRET", [(p, p.settings["webhook_secret"]) for p in ok if p.settings["webhook_secret"]])
    if problems:
        raise ConfigError("; ".join(problems))
    return profiles
