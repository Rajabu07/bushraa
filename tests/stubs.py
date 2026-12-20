"""
Offline stand-ins for pyrogram / pyromod / motor / pymongo / aiohttp, used ONLY when the real
packages are not installed. They are permissive on purpose: any `pyrogram.xxx` name works,
decorators like `@Client.on_message(...)` simply return the function. This lets the tests
import every plugin and run the bot code without Telegram, MongoDB or a network.
"""
import importlib.abc
import importlib.machinery
import sys
import types
from types import SimpleNamespace


def have(name):
    try:
        __import__(name)
        return True
    except ImportError:
        return False


class _Auto(types.ModuleType):
    """Module whose unknown attributes are auto-created dummy classes (exceptions in *.errors)."""

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        base = Exception if self.__name__.endswith("errors") else object
        ns = {} if base is Exception else {"__init__": lambda self, *a, **k: None}
        cls = type(name, (base,), ns)
        setattr(self, name, cls)
        return cls


class _AutoFinder(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def __init__(self, prefix):
        self.prefix = prefix

    def find_spec(self, fullname, path=None, target=None):
        if fullname.startswith(self.prefix + "."):
            return importlib.machinery.ModuleSpec(fullname, self)
        return None

    def create_module(self, spec):
        return _Auto(spec.name)

    def exec_module(self, module):
        module.__path__ = []


class _Filter:
    def __init__(self, *a, **k):
        pass

    def __call__(self, *a, **k):
        return _Filter()

    __and__ = __rand__ = __or__ = __ror__ = lambda self, other: _Filter()
    __invert__ = lambda self: _Filter()


class _NS:
    def __getattr__(self, name):
        return name.lower()


class FloodWait(Exception):
    def __init__(self, value=0):
        super().__init__(f"FloodWait {value}")
        self.value = value


class _ClientMeta(type):
    def __getattr__(cls, name):
        if name.startswith("on_"):
            return lambda *a, **k: (lambda fn: fn)
        raise AttributeError(name)


class Client(metaclass=_ClientMeta):
    """Minimal pyrogram.Client: enough for bot.app.Bot (no network)."""

    def __init__(self, name=None, **kwargs):
        self.name, self.kwargs = name, kwargs
        self.is_connected = False
        self.me = None

    def add_handler(self, handler, group=0):
        self.handlers = getattr(self, "handlers", []) + [handler]

    async def start(self):
        self.is_connected = True
        return self

    async def stop(self, *a):
        if not self.is_connected:
            raise ConnectionError("Client is already terminated")
        self.is_connected = False

    async def disconnect(self):
        self.is_connected = False

    async def get_me(self):
        return SimpleNamespace(first_name="Bot", username=f"bot_{self.name}")

    def run(self):
        self.ran = True


def install():
    if not have("pyrogram"):
        pyro = _Auto("pyrogram")
        pyro.__path__ = []
        errors = _Auto("pyrogram.errors")
        errors.FloodWait = FloodWait
        types_mod = _Auto("pyrogram.types")

        class Btn:      # same shape as the stand-ins in test_owner_tools.py (a superset keeps both happy)
            def __init__(self, text, callback_data=None, url=None, **kw):
                self.text, self.callback_data, self.url = text, callback_data, url

        class Markup:
            def __init__(self, rows):
                self.inline_keyboard = rows

        types_mod.InlineKeyboardButton, types_mod.InlineKeyboardMarkup = Btn, Markup
        enums = _Auto("pyrogram.enums")
        for n in ("ChatAction", "ParseMode", "ChatMemberStatus", "ChatType", "MessageMediaType"):
            setattr(enums, n, _NS())
        filters = _Auto("pyrogram.filters")
        filters.__getattr__ = lambda name: _Filter()   # not used by module getattr; see below
        for n in ("private", "incoming", "channel", "group", "me", "all"):
            setattr(filters, n, _Filter())
        for n in ("command", "regex", "create", "user", "chat"):
            setattr(filters, n, _Filter())
        pyro.Client, pyro.errors, pyro.types, pyro.enums, pyro.filters = Client, errors, types_mod, enums, filters

        class Handler:      # same shape as pyrogram.handlers.handler.Handler
            def __init__(self, callback, filters=None):
                self.callback, self.filters = callback, filters

            async def check(self, client, update):
                return True

        handlers = _Auto("pyrogram.handlers")
        handlers.__path__ = []
        handler_mod = _Auto("pyrogram.handlers.handler")
        handler_mod.Handler = Handler
        handlers.handler = handler_mod
        pyro.handlers = handlers
        sys.modules.update({"pyrogram.handlers": handlers, "pyrogram.handlers.handler": handler_mod})
        sys.modules.update({"pyrogram": pyro, "pyrogram.errors": errors, "pyrogram.types": types_mod,
                            "pyrogram.enums": enums, "pyrogram.filters": filters})
        sys.meta_path.insert(0, _AutoFinder("pyrogram"))
    if not have("pyromod"):
        pm = _Auto("pyromod")
        pm.listen = SimpleNamespace()
        sys.modules["pyromod"] = pm
    if not have("motor"):
        class _FakeDB:
            def __getattr__(self, name):
                return None

        class _FakeClient:
            def __init__(self, *a, **k):
                self.kwargs = k

            def __getitem__(self, name):
                return _FakeDB()

            def close(self):
                pass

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
    if not have("aiohttp"):
        class _Resp:
            def __init__(self, text=None, status=200, body=None):
                self.text, self.status, self.body = text, status, body

        class _Router:
            def __init__(self):
                self.routes = {}

            def add_get(self, path, handler):
                self.routes[("GET", path)] = handler

            def add_post(self, path, handler):
                self.routes[("POST", path)] = handler

        class _App:
            def __init__(self):
                self.router = _Router()

        web = types.ModuleType("aiohttp.web")
        web.Application = _App
        web.Response = _Resp
        web.json_response = lambda data, status=200: _Resp(body=data, status=status)
        web.AppRunner = type("AppRunner", (), {"__init__": lambda s, *a, **k: None})
        web.TCPSite = type("TCPSite", (), {"__init__": lambda s, *a, **k: None})
        aio = types.ModuleType("aiohttp")
        aio.web, aio.ClientSession, aio.ClientTimeout = web, type("ClientSession", (), {}), type("ClientTimeout", (), {})
        sys.modules.update({"aiohttp": aio, "aiohttp.web": web})
