# coding=utf-8
"""The shutdown sequence, and undoing it when the host does not go down."""
import json
import shlex
import sys

import pytest

import octoprint_printbutler

TRIGGER = "printer/shutdown"
LIGHT = "light/set"


def python(code):
    """A harmless real command, in the form the settings hold it."""
    return "{} -c {}".format(shlex.quote(sys.executable), shlex.quote(code))


@pytest.fixture
def plugin(plugin):
    plugin._settings.values.update(
        shutdown_enabled=True,
        shutdown_trigger_topic=TRIGGER,
        shared_light_enabled=True,
        shared_light_set_topic=LIGHT,
        shutdown_command=python("pass"),
    )
    plugin._shared_light_desired = True
    return plugin


def test_trigger_is_published_before_the_command_runs(plugin, clock):
    seen = []
    start = clock.now
    plugin._run_shutdown_command = lambda cmd: seen.append((cmd, list(plugin.published), clock.now - start))
    plugin._do_safe_shutdown()
    assert seen == [(python("pass"), [(LIGHT, "OFF"), (TRIGGER, "ON")], 3)]
    # success: the trigger stays on, so the power gets cut
    assert plugin.published == [(LIGHT, "OFF"), (TRIGGER, "ON")]
    assert plugin._this_printer_active is False


@pytest.mark.parametrize("command", [python("raise SystemExit(1)"), "'unbalanced quote"])
def test_failed_command_takes_the_trigger_back(plugin, command):
    plugin._settings.values["shutdown_command"] = command
    plugin._do_safe_shutdown()
    assert plugin.published == [(LIGHT, "OFF"), (TRIGGER, "ON"), (LIGHT, "ON"), (TRIGGER, "OFF")]
    assert plugin._this_printer_active is True
    assert any("Safe shutdown aborted" in line for line in plugin._log_entries)


def test_missing_command_takes_the_trigger_back(plugin, monkeypatch):
    def popen(*args, **kwargs):
        raise FileNotFoundError("sudo")

    monkeypatch.setattr(octoprint_printbutler.subprocess, "Popen", popen)
    plugin._do_safe_shutdown()
    assert plugin.published[-1] == (TRIGGER, "OFF")
    assert plugin._this_printer_active is True


def test_can_run_again_after_a_failure(plugin):
    plugin._settings.values["shutdown_command"] = python("raise SystemExit(1)")
    plugin._do_safe_shutdown()
    assert plugin._shutdown_running is False
    del plugin.published[:]
    plugin._settings.values["shutdown_command"] = python("pass")
    plugin._do_safe_shutdown()
    assert plugin.published[-1] == (TRIGGER, "ON")


def test_second_shutdown_while_one_is_running_does_nothing(plugin):
    commands = []

    def run(cmd):
        commands.append(cmd)
        plugin._do_safe_shutdown()

    plugin._run_shutdown_command = run
    plugin._do_safe_shutdown()
    assert len(commands) == 1
    assert plugin.published.count((TRIGGER, "ON")) == 1


def test_without_trigger_topic_only_the_command_runs(plugin):
    commands = []
    plugin._settings.values.update(shutdown_trigger_topic="", shutdown_command="")
    plugin._run_shutdown_command = commands.append
    plugin._do_safe_shutdown()
    assert commands == [octoprint_printbutler.DEFAULT_SHUTDOWN_COMMAND]
    assert plugin.published == [(LIGHT, "OFF")]


def test_exit_code_decides_if_the_command_failed(plugin):
    plugin._run_shutdown_command(python("pass"))
    with pytest.raises(RuntimeError, match="code 3"):
        plugin._run_shutdown_command(python("raise SystemExit(3)"))


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_command_killed_by_the_shutdown_is_not_a_failure(plugin):
    plugin._run_shutdown_command(python("import os; os.kill(os.getpid(), 15)"))


def test_command_still_running_is_not_a_failure(plugin, monkeypatch):
    monkeypatch.setattr(octoprint_printbutler, "SHUTDOWN_COMMAND_TIMEOUT", 0.1)
    plugin._run_shutdown_command(python("import time; time.sleep(2)"))


def test_startup_resets_the_trigger(plugin, sync_threads):
    plugin._cooldown_loop = lambda: None
    plugin._plugin_manager.get_helpers = lambda *names: plugin._mqtt_helpers
    plugin._check_mqtt_connected = lambda: True
    plugin.on_after_startup()
    assert plugin.published == [(TRIGGER, "OFF")]


def test_json_trigger_has_state_and_timestamp(plugin, clock):
    plugin._settings.values["shutdown_trigger_json"] = True
    plugin._set_shutdown_trigger(True)
    (topic, payload), = plugin.published
    data = json.loads(payload)
    assert topic == TRIGGER
    assert (data["state"], data["timestamp"]) == ("ON", int(clock.now))


def test_trigger_test_button_does_not_run_the_command(plugin, allow):
    allow("SETTINGS")
    plugin._run_shutdown_command = lambda cmd: pytest.fail("shutdown command ran")
    assert plugin.on_api_command("test_shutdown_trigger", {})["success"] is True
    assert plugin.published == [(TRIGGER, "ON")]
