# coding=utf-8
import pytest

NIGHT = ("22:00", "10:00")
DAY = ("13:00", "15:00")


def configure(plugin, window, prefix="quiet_hours"):
    plugin._settings.values.update({prefix + "_start": window[0], prefix + "_end": window[1]})


@pytest.mark.parametrize(
    "window, now, quiet",
    [
        (NIGHT, "21:59", False),
        (NIGHT, "22:00", True),
        (NIGHT, "23:59", True),
        (NIGHT, "00:00", True),
        (NIGHT, "10:00", True),
        (NIGHT, "10:01", False),
        (DAY, "12:59", False),
        (DAY, "13:00", True),
        (DAY, "15:00", True),
        (DAY, "15:01", False),
        (DAY, "00:00", False),
    ],
)
def test_window(plugin, set_time, window, now, quiet):
    configure(plugin, window)
    set_time(now)
    assert plugin._in_quiet_hours() is quiet


@pytest.mark.parametrize("value", [False, "false"])
def test_disabled(plugin, set_time, value):
    plugin._settings.values["quiet_hours_enabled"] = value
    set_time("23:00")
    assert plugin._in_quiet_hours() is False


@pytest.mark.parametrize("start", ["late", "22", "22:00:00"])
def test_unreadable_time_means_not_quiet(plugin, set_time, start):
    configure(plugin, (start, "10:00"))
    set_time("23:00")
    assert plugin._in_quiet_hours() is False


@pytest.mark.parametrize(
    "now, expected",
    [
        ("12:00", ["finish", "light"]),
        ("14:00", ["finish"]),  # only the light's own window
        ("23:00", ["light"]),  # only the notification's window
    ],
)
def test_print_done_respects_both_windows(plugin, set_time, now, expected):
    configure(plugin, NIGHT)
    configure(plugin, DAY, "finish_light_quiet_hours")
    plugin._settings.values.update(
        finish_enabled=True,
        finish_topic="finish",
        finish_revert_after=0,
        finish_light_enabled=True,
        finish_light_topic="light",
    )
    plugin._delete_finished_file = lambda payload: None
    set_time(now)
    plugin.on_event("PrintDone", {})
    assert [topic for topic, _ in plugin.published] == expected
