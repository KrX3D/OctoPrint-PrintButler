# coding=utf-8
"""Who may use the plugin API."""
import pytest

from conftest import Aborted

NEEDED = {
    "clear_logs": "SETTINGS",
    "set_armed": "CONTROL",
    "set_delete_finished_file_enabled": "CONTROL",
    "test_finish_notify": "SETTINGS",
    "test_finish_light": "SETTINGS",
    "test_shared_light": "SETTINGS",
    "test_shutdown_trigger": "SETTINGS",
}
OTHER = {"SETTINGS": "CONTROL", "CONTROL": "SETTINGS"}


def test_every_command_is_covered(plugin):
    assert set(plugin.get_api_commands()) == set(NEEDED)


def test_api_requires_login(plugin):
    assert plugin.is_api_protected() is True


@pytest.mark.parametrize("command", sorted(NEEDED))
def test_command_without_its_permission_does_nothing(plugin, allow, command):
    plugin._log_entries.append("line")
    before = dict(plugin._settings.values)
    for granted in ([], [OTHER[NEEDED[command]]]):
        allow(*granted)
        with pytest.raises(Aborted) as error:
            plugin.on_api_command(command, {"topic": "t", "armed": False, "enabled": True})
        assert error.value.code == 403
    assert plugin.published == []
    assert plugin._plugin_manager.messages == []
    assert plugin._auto_shutdown_armed is True
    assert plugin._settings.values == before
    assert list(plugin._log_entries) == ["line"]


@pytest.mark.parametrize("command", sorted(NEEDED))
def test_command_with_its_permission_is_accepted(plugin, allow, command):
    # no topic is configured, so the test buttons answer without publishing
    allow(NEEDED[command])
    result = plugin.on_api_command(command, {"armed": True, "enabled": True})
    assert result["success"] is (not command.startswith("test_"))
    assert plugin.published == []


def test_unknown_command_is_rejected(plugin, allow):
    allow("CONTROL", "SETTINGS")
    with pytest.raises(Aborted) as error:
        plugin.on_api_command("shutdown", {})
    assert error.value.code == 400


def test_status_shows_topics_and_log_only_with_settings_permission(plugin, allow):
    plugin._check_mqtt_connected = lambda: True
    plugin._peer_states = {"secret/topic": True}
    plugin._log_entries.append("line")
    allow("CONTROL")
    status = plugin.on_api_get(None)
    assert status["auto_shutdown_armed"] is True
    assert "peer_states" not in status and "logs" not in status
    allow("SETTINGS")
    status = plugin.on_api_get(None)
    assert status["peer_states"] == {"secret/topic": True}
    assert status["logs"] == ["line"]


def test_shutdown_settings_are_admin_only(plugin):
    restricted = plugin.get_settings_restricted_paths()["admin"]
    for key in ("shutdown_command", "shutdown_trigger_topic"):
        assert [key] in restricted
        assert key in plugin.get_settings_defaults()


SWITCH_VALUES = [
    (True, True), ("true", True), ("True", True), ("1", True), (1, True),
    (False, False), ("false", False), ("False", False), ("0", False), (0, False),
    ("off", False), ("", False), (None, False),
]


@pytest.mark.parametrize("sent, expected", SWITCH_VALUES)
def test_set_armed_understands_text(plugin, allow, sent, expected):
    allow("CONTROL")
    plugin._auto_shutdown_armed = not expected
    response = plugin.on_api_command("set_armed", {"armed": sent})
    assert plugin._auto_shutdown_armed is expected
    assert response["armed"] is expected


@pytest.mark.parametrize("sent, expected", SWITCH_VALUES)
def test_set_delete_finished_file_understands_text(plugin, allow, sent, expected):
    allow("CONTROL")
    response = plugin.on_api_command("set_delete_finished_file_enabled", {"enabled": sent})
    assert response["delete_finished_file_enabled"] is expected
    assert plugin._get_bool("delete_finished_file_enabled") is expected
