# coding=utf-8
"""Reading on/off from the MQTT messages of other devices."""
import json

import pytest

# what Zigbee2MQTT sends for a plug that is off
PLUG_OFF = {"state": "OFF", "indicator_mode": "off/on", "power_on_behavior": "ON", "voltage": 230}


@pytest.mark.parametrize(
    "payload, match, key, expected",
    [
        (json.dumps(PLUG_OFF), "ON", "state", False),
        (json.dumps(dict(PLUG_OFF, state="ON")), "ON", "state", True),
        (json.dumps(dict(PLUG_OFF, state="ON")).encode(), "ON", "state", True),
        # without a key the whole payload has to match, not a part of it
        (json.dumps(dict(PLUG_OFF, state="ON")), "ON", "", False),
        ('{"other": "ON"}', "ON", "state", False),
        ('{"relay": true}', "true", "relay", True),
        ("ON", "ON", "", True),
        (b" on\n", "ON", "", True),
        ('"ON"', "ON", "state", True),
        ("ON", "ON", "state", True),
        ("offline-ON", "ON", "", False),
        ("OFF", "ON", "", False),
        ("", "ON", "state", False),
        (b"\xff\xfe", "ON", "state", False),
        ("1", "1", "", True),
        ("ON", None, "", True),
    ],
)
def test_payload_is_on(plugin, payload, match, key, expected):
    assert plugin._payload_is_on(payload, match, json_key=key) is expected


def test_peer_repeating_its_state_publishes_nothing(plugin):
    plugin._settings.values.update(shared_light_enabled=True, shared_light_set_topic="light/set")
    plugin._this_printer_active = False
    plugin._shared_light_desired = False
    for voltage in (229, 230, 231):
        message = json.dumps(dict(PLUG_OFF, state="ON", voltage=voltage))
        plugin._on_peer_state_message("peer", message.encode())
    assert plugin.published == [("light/set", "ON")]
    plugin._on_peer_state_message("peer", json.dumps(PLUG_OFF).encode())
    assert plugin.published == [("light/set", "ON"), ("light/set", "OFF")]
