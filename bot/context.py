"""
Per-bot context, so several bots can live inside ONE Python process.

How it works
------------
* Every bot is started inside its own asyncio task with ``CURRENT`` set to that bot's
  profile. Every task created from there on (Pyrogram handler workers, background workers,
  handler callbacks, ``spawn()``) inherits the value automatically (contextvars).
* ``Config.<setting>`` (see bot/config.py) and every ``PerBot`` container below look at
  ``CURRENT`` - so the same plugin code reads the right owner / DB / caches for the bot
  that is handling the update. Nothing is shared by accident.
* Single-bot mode never sets ``CURRENT`` and behaves exactly like the original project.
* In multi-bot mode, touching a per-bot value WITHOUT a bot context raises ``NoBotContext``
  instead of silently using another bot's data.
"""
import contextvars
import functools
import inspect
import sys

CURRENT = contextvars.ContextVar("current_bot", default=None)   # BotProfile | None
_MULTI = False


class NoBotContext(RuntimeError):
    """A per-bot value was used outside of any bot's context (multi-bot mode only)."""


def set_multi(flag: bool):
    global _MULTI
    _MULTI = bool(flag)


def is_multi() -> bool:
    return _MULTI


_INFERRING = False


def _infer_from_stack():
    """
    Last-resort fallback (multi-bot mode, no context set): find the bot from the call stack - the
    nearest frame whose `client` / `bot` / `self` is one of our Bot objects. Only used when the
    explicit binding below did not happen; it makes a missing binding harmless instead of fatal.
    Looks at plain instance attributes only (getattr_static), so it never triggers __getattr__
    magic (PerBot, mocks) and can never recurse.
    """
    global _INFERRING
    if _INFERRING:
        return None
    _INFERRING = True
    try:
        frame = sys._getframe(1)
        for _ in range(100):
            if frame is None:
                return None
            local = frame.f_locals
            for name in ("client", "bot", "self"):
                obj = local.get(name)
                if obj is None or isinstance(obj, PerBot):
                    continue
                prof = inspect.getattr_static(obj, "bot_profile", None)
                if prof is not None and isinstance(getattr(prof, "settings", None), dict) \
                        and isinstance(getattr(prof, "key", None), str):
                    return prof
            frame = frame.f_back
        return None
    finally:
        _INFERRING = False


def resolve_profile():
    """The bot this code is working for: context first, call stack as fallback (multi-bot mode)."""
    profile = CURRENT.get()
    if profile is not None or not _MULTI:
        return profile
    return _infer_from_stack()


def current_key() -> str:
    profile = resolve_profile()
    if profile is not None:
        return profile.key
    if _MULTI:
        raise NoBotContext(
            "Per-bot data was used outside of a bot context. "
            "Run the code from a bot's own task (see bot/runner.py)."
        )
    return "default"


class PerBot:
    """
    Drop-in replacement for a module-level dict / set / OrderedDict / SimpleNamespace that
    is kept separately for every bot::

        _SEEN = PerBot(dict)             # then use _SEEN exactly like a dict
        _state = PerBot(lambda: SimpleNamespace(client=None))   # _state.client = ...
    """

    def __init__(self, factory):
        object.__setattr__(self, "_factory", factory)
        object.__setattr__(self, "_items", {})

    def _obj(self):
        key = current_key()
        items = self._items
        if key not in items:
            items[key] = self._factory()
        return items[key]

    # attribute access (get/pop/add/clear/setdefault/popitem/... and namespace fields)
    def __getattr__(self, name):
        return getattr(self._obj(), name)

    def __setattr__(self, name, value):
        setattr(self._obj(), name, value)

    # container protocol (special methods are looked up on the type, so spell them out)
    def __getitem__(self, k):
        return self._obj()[k]

    def __setitem__(self, k, v):
        self._obj()[k] = v

    def __delitem__(self, k):
        del self._obj()[k]

    def __contains__(self, k):
        return k in self._obj()

    def __iter__(self):
        return iter(self._obj())

    def __len__(self):
        return len(self._obj())

    def __bool__(self):
        return bool(self._obj())


# ----------------------------------------------------------------------------------------
# Explicit binding. Pyrogram runs filters/handlers in ITS OWN tasks (sometimes a fresh task per
# update), and those tasks do not reliably inherit our context. So the context is also set by
# the handler itself, from the `client` argument Pyrogram always passes in.
# ----------------------------------------------------------------------------------------
def enter(client):
    """Makes `client`'s bot the current bot for this task. Returns a token for leave()."""
    profile = getattr(client, "bot_profile", None)
    return CURRENT.set(profile) if profile is not None else None


def leave(token):
    if token is not None:
        CURRENT.reset(token)


def bind_handler(handler):
    """Wraps handler.callback and handler.check so they run as the bot given by `client`.
    Idempotent, and safe to share one handler object between several bots."""
    if getattr(handler, "_bot_ctx_bound", False):
        return False
    callback = getattr(handler, "callback", None)
    if callable(callback):
        @functools.wraps(callback)
        async def bound_callback(client, *args, **kwargs):
            token = enter(client)
            try:
                result = callback(client, *args, **kwargs)
                if inspect.isawaitable(result):
                    result = await result
                return result
            finally:
                leave(token)
        handler.callback = bound_callback
    check = getattr(handler, "check", None)
    if callable(check):
        async def bound_check(client, update):
            token = enter(client)
            try:
                result = check(client, update)
                if inspect.isawaitable(result):
                    result = await result
                return result
            finally:
                leave(token)
        handler.check = bound_check
    handler._bot_ctx_bound = True
    return True
