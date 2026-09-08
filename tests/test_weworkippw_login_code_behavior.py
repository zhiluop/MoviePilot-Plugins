import importlib.util
import sys
import types
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PLUGIN_FILE = ROOT / "plugins" / "weworkippw" / "__init__.py"


def _install_stubs():
    app = types.ModuleType("app")
    core = types.ModuleType("app.core")
    event = types.ModuleType("app.core.event")
    config = types.ModuleType("app.core.config")
    helper = types.ModuleType("app.helper")
    cookiecloud = types.ModuleType("app.helper.cookiecloud")
    schemas = types.ModuleType("app.schemas")
    schema_types = types.ModuleType("app.schemas.types")
    log = types.ModuleType("app.log")
    plugins = types.ModuleType("app.plugins")
    apscheduler = types.ModuleType("apscheduler")
    schedulers = types.ModuleType("apscheduler.schedulers")
    background = types.ModuleType("apscheduler.schedulers.background")
    triggers = types.ModuleType("apscheduler.triggers")
    cron = types.ModuleType("apscheduler.triggers.cron")
    cloakbrowser = types.ModuleType("cloakbrowser")

    class Event:
        def __init__(self, event_data=None):
            self.event_data = event_data or {}

    class EventManager:
        def register(self, _event_type):
            return lambda func: func

    class EventType:
        PluginAction = "plugin.action"
        UserMessage = "user.message"

    class MessageChannel:
        Wechat = "wechat"

    class NotificationType:
        Plugin = "plugin"

    class PluginBase:
        def post_message(self, *args, **kwargs):
            self.messages.append((args, kwargs))

        def update_config(self, _config):
            pass

    class BackgroundScheduler:
        pass

    class CronTrigger:
        @staticmethod
        def from_crontab(_expression):
            return object()

    class CookieCloudHelper:
        pass

    class Logger:
        def info(self, *args, **kwargs):
            pass

        def warning(self, *args, **kwargs):
            pass

        def error(self, *args, **kwargs):
            pass

    event.Event = Event
    event.eventmanager = EventManager()
    config.settings = types.SimpleNamespace(TZ="Asia/Shanghai")
    cookiecloud.CookieCloudHelper = CookieCloudHelper
    schema_types.EventType = EventType
    schema_types.MessageChannel = MessageChannel
    schema_types.NotificationType = NotificationType
    log.logger = Logger()
    plugins._PluginBase = PluginBase
    background.BackgroundScheduler = BackgroundScheduler
    cron.CronTrigger = CronTrigger
    cloakbrowser.launch_context = lambda **_kwargs: None

    sys.modules.update({
        "app": app,
        "app.core": core,
        "app.core.event": event,
        "app.core.config": config,
        "app.helper": helper,
        "app.helper.cookiecloud": cookiecloud,
        "app.schemas": schemas,
        "app.schemas.types": schema_types,
        "app.log": log,
        "app.plugins": plugins,
        "apscheduler": apscheduler,
        "apscheduler.schedulers": schedulers,
        "apscheduler.schedulers.background": background,
        "apscheduler.triggers": triggers,
        "apscheduler.triggers.cron": cron,
        "cloakbrowser": cloakbrowser,
    })
    return Event


def _load_plugin():
    event_class = _install_stubs()
    spec = importlib.util.spec_from_file_location("weworkippw_code_plugin", PLUGIN_FILE)
    module = importlib.util.module_from_spec(spec)
    sys.modules["weworkippw_code_plugin"] = module
    spec.loader.exec_module(module)
    return module, event_class


class MobileConfirmPage:
    def wait_for_selector(self, selector, timeout):
        self.selector = selector
        self.timeout = timeout
        return object()


class WeWorkIPPWLoginCodeBehaviorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module, cls.Event = _load_plugin()

    def setUp(self):
        self.plugin = self.module.WeWorkIPPW()
        self.plugin.messages = []
        self.plugin._enabled = True
        self.plugin._service_active = True
        self.plugin._login_cancel_event.clear()
        self.plugin._login_generation = 7
        self.plugin._clear_login_code_wait()

    def test_code_action_rejects_when_not_waiting_and_notifies_sender(self):
        self.plugin.check(self.Event({
            "action": "weworkippw_code",
            "arg_str": "123456",
            "channel": "test-channel",
            "user": "requester",
        }))

        self.assertEqual(self.plugin._code, 0)
        self.assertFalse(self.plugin._login_code_waiting.is_set())
        self.assertEqual(self.plugin.messages[-1][1]["title"], "当前未等待登录验证码")
        self.assertEqual(self.plugin.messages[-1][1]["channel"], "test-channel")
        self.assertEqual(self.plugin.messages[-1][1]["userid"], "requester")

    def test_code_action_accepts_only_current_waiting_generation(self):
        self.plugin._begin_login_code_wait(7)

        self.plugin.check(self.Event({
            "action": "weworkippw_code",
            "arg_str": "123456",
            "channel": "test-channel",
            "user": "requester",
        }))

        self.assertEqual(self.plugin._code, "123456")
        self.assertEqual(self.plugin._login_code_generation, 7)
        self.assertEqual(self.plugin.messages, [])

        self.plugin._login_generation = 8
        self.assertFalse(self.plugin._accept_login_code("654321"))
        self.assertEqual(self.plugin._code, "123456")

    def test_stopping_service_clears_waiting_code_state(self):
        self.plugin._begin_login_code_wait(7)
        self.assertTrue(self.plugin._accept_login_code("123456"))

        self.plugin.stop_service()

        self.assertEqual(self.plugin._code, 0)
        self.assertFalse(self.plugin._login_code_waiting.is_set())
        self.assertIsNone(self.plugin._login_code_generation)

    def test_mobile_confirm_notifies_waiting_login_recipient_and_clears_state(self):
        self.plugin._login_cancel_event.set()

        result = self.plugin._handle_mobile_confirm(
            MobileConfirmPage(),
            login_generation=7,
            channel="login-channel",
            userid="login-user",
        )

        self.assertFalse(result)
        self.assertEqual(self.plugin.messages[-1][1]["channel"], "login-channel")
        self.assertEqual(self.plugin.messages[-1][1]["userid"], "login-user")
        self.assertFalse(self.plugin._login_code_waiting.is_set())
        self.assertIsNone(self.plugin._login_code_generation)
        self.assertEqual(self.plugin._code, 0)


if __name__ == "__main__":
    unittest.main()
