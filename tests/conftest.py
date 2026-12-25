# coding=utf-8
"""Lets the tests import the plugin without OctoPrint or flask installed.

``octoprint_printbutler/__init__.py`` subclasses OctoPrint's plugin mixins and
imports flask. Both are replaced with small stand-ins here, so the plugin's own
logic can be tested on a plain Python install.

No test can shut down the machine it runs on: starting any process other than
the Python interpreter running the tests fails the test (see ``plugin``).
"""
import datetime
import logging
import os
import subprocess
import sys
import threading
import types

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


class Aborted(Exception):
    """Raised by the flask.abort() stand-in, like the real one raises."""

    def __init__(self, code):
        super(Aborted, self).__init__(code)
        self.code = code


def _abort(code):
    raise Aborted(code)


def _install_stubs():
    def module(name, **attrs):
        mod = types.ModuleType(name)
        mod.__dict__.update(attrs)
        sys.modules[name] = mod

    mixins = (
        "SettingsPlugin",
        "TemplatePlugin",
        "AssetPlugin",
        "StartupPlugin",
        "EventHandlerPlugin",
        "SimpleApiPlugin",
    )
    module("octoprint")
    module("octoprint.plugin", **dict((name, type(name, (object,), {})) for name in mixins))
    sys.modules["octoprint"].plugin = sys.modules["octoprint.plugin"]
    module("octoprint.access")
    module("octoprint.access.permissions", Permissions=types.SimpleNamespace())
    module("octoprint.events", Events=types.SimpleNamespace(PRINT_DONE="PrintDone", PRINT_STARTED="PrintStarted"))
    module("octoprint.filemanager")
    module("octoprint.filemanager.destinations", FileDestinations=types.SimpleNamespace(LOCAL="local"))
    module("flask", abort=_abort, jsonify=lambda data: data)


_install_stubs()

import octoprint_printbutler  # noqa: E402


class FakeSettings(object):
    def __init__(self, values):
        self.values = values
        self.saved = 0

    def get(self, path):
        return self.values.get(path[0])

    def global_get(self, path):
        assert path == ["plugins", "mqtt", "publish", "baseTopic"]
        return "octoPrint/"

    def set_boolean(self, path, value, force=False):
        self.values[path[0]] = value

    def save(self):
        self.saved += 1


class FakePluginManager(object):
    def __init__(self):
        self.messages = []

    def send_plugin_message(self, identifier, data):
        self.messages.append((identifier, data))


class FakePrinter(object):
    def __init__(self):
        self.bed = 20.0
        self.tool = 20.0
        self.state = "idle"

    def is_printing(self):
        return self.state == "printing"

    def is_paused(self):
        return self.state == "paused"

    def get_current_temperatures(self):
        return {"bed": {"actual": self.bed}, "tool0": {"actual": self.tool}}


class FakeClock(object):
    """Stands in for the plugin's ``time`` module; sleeping only moves it on."""

    def __init__(self):
        self.now = 1000000.0

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    fake = FakeClock()
    monkeypatch.setattr(octoprint_printbutler, "time", fake)
    return fake


@pytest.fixture
def plugin(clock, monkeypatch):
    """A plugin instance with default settings; ``p.published`` collects MQTT messages."""

    def guarded_popen(args, **kwargs):
        if args[0] != sys.executable:
            pytest.fail("test tried to start a real command: {}".format(args))
        return subprocess.Popen(args, **kwargs)

    monkeypatch.setattr(
        octoprint_printbutler,
        "subprocess",
        types.SimpleNamespace(
            Popen=guarded_popen,
            DEVNULL=subprocess.DEVNULL,
            TimeoutExpired=subprocess.TimeoutExpired,
        ),
    )

    p = octoprint_printbutler.PrintButlerPlugin()
    p._settings = FakeSettings(p.get_settings_defaults())
    p._logger = logging.getLogger("test.printbutler")
    p._plugin_version = "test"
    p._identifier = "printbutler"
    p._plugin_manager = FakePluginManager()
    p._printer = FakePrinter()
    p.published = []

    def publish(topic, payload, **kwargs):
        p.published.append((topic, payload))
        return True

    p._mqtt_helpers = {"mqtt_publish": publish}
    return p


@pytest.fixture
def set_time(monkeypatch):
    """Sets the wall clock used for quiet hours: ``set_time("22:30")``."""

    def set_to(text):
        hour, minute = (int(part) for part in text.split(":"))

        class FrozenDatetime(datetime.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 11, 15, hour, minute)

        monkeypatch.setattr(
            octoprint_printbutler,
            "datetime",
            types.SimpleNamespace(datetime=FrozenDatetime, time=datetime.time),
        )

    return set_to


@pytest.fixture
def allow(monkeypatch):
    """Grants exactly the given permissions: ``allow("CONTROL")``."""

    def set_to(*granted):
        monkeypatch.setattr(
            octoprint_printbutler,
            "Permissions",
            types.SimpleNamespace(**dict(
                (name, types.SimpleNamespace(can=lambda name=name: name in granted))
                for name in ("CONTROL", "SETTINGS")
            )),
        )

    return set_to


@pytest.fixture
def sync_threads(monkeypatch):
    """Threads the plugin starts run to completion inside ``start()``."""

    class SyncThread(object):
        def __init__(self, target, name=None, daemon=None):
            self.start = target

    monkeypatch.setattr(
        octoprint_printbutler,
        "threading",
        types.SimpleNamespace(Thread=SyncThread, Timer=threading.Timer),
    )
