# coding=utf-8
"""When the auto-shutdown watch may fire, and above all when it must not."""
import pytest

POLL = 10  # seconds between two checks of the real loop
HOT = 200
COLD = 25


class Watch(object):
    """Runs the real ``_cooldown_loop`` for a number of polls, without waiting."""

    def __init__(self, plugin, clock):
        self.plugin = plugin
        self.clock = clock
        self.shutdowns = 0
        self.errors = []
        plugin._do_safe_shutdown = self._shutdown
        # the loop swallows exceptions, which would hide a broken test
        plugin._logger = type("Logger", (object,), dict(
            info=lambda *a: None,
            warning=lambda *a: None,
            exception=lambda _self, message: self.errors.append(message),
        ))()

    def _shutdown(self):
        self.shutdowns += 1

    def run(self, seconds, temperature=None, bed=None, tool=None):
        printer = self.plugin._printer
        printer.bed = temperature if bed is None else bed
        printer.tool = temperature if tool is None else tool
        self.plugin._cooldown_stop = StopAfter(seconds // POLL, self.clock)
        self.plugin._cooldown_loop()
        assert self.errors == []


class StopAfter(object):
    def __init__(self, polls, clock):
        self.polls = polls
        self.clock = clock

    def is_set(self):
        return self.polls < 0

    def wait(self, seconds):
        assert seconds == POLL
        self.polls -= 1
        if self.polls >= 0:
            self.clock.sleep(seconds)


@pytest.fixture
def watch(plugin, clock, sync_threads):
    plugin._settings.values["shutdown_enabled"] = True
    return Watch(plugin, clock)


def test_restart_while_cold_never_shuts_down(watch):
    """The bug that once shut down the real host."""
    watch.run(3600, COLD)
    assert watch.shutdowns == 0
    assert watch.plugin._cooldown_since is None


def test_shuts_down_once_after_cooling_and_disarms(watch):
    watch.run(POLL, HOT)
    watch.run(60, COLD)
    assert watch.shutdowns == 0, "fired before the confirm time was over"
    watch.run(POLL, COLD)
    assert watch.shutdowns == 1
    assert watch.plugin._auto_shutdown_armed is False
    assert watch.plugin._plugin_manager.messages == [
        ("printbutler", {"event": "armed_changed", "armed": False, "version": 1})
    ]
    watch.run(POLL, HOT)
    watch.run(3600, COLD)
    assert watch.shutdowns == 1


def test_confirm_time_is_configurable(watch):
    watch.plugin._settings.values["auto_shutdown_confirm_seconds"] = "300"
    watch.run(POLL, HOT)
    watch.run(300, COLD)
    assert watch.shutdowns == 0
    watch.run(POLL, COLD)
    assert watch.shutdowns == 1


def test_getting_warm_again_restarts_the_countdown(watch):
    watch.run(POLL, HOT)
    watch.run(60, COLD)
    watch.run(POLL, HOT)
    watch.run(60, COLD)
    assert watch.shutdowns == 0


@pytest.mark.parametrize("state", ["printing", "paused"])
def test_active_print_stops_the_countdown(watch, state):
    watch.run(POLL, HOT)
    watch.run(30, COLD)
    assert watch.plugin._cooldown_since is not None
    watch.plugin._printer.state = state
    watch.run(3600, COLD)
    assert watch.shutdowns == 0
    assert watch.plugin._cooldown_since is None


@pytest.mark.parametrize("bed, tool", [(COLD, HOT), (HOT, COLD), (COLD, 40.1), (40.1, COLD)])
def test_bed_and_nozzle_both_have_to_be_cool(watch, bed, tool):
    watch.run(POLL, HOT)
    watch.run(600, bed=bed, tool=tool)
    assert watch.shutdowns == 0


def test_threshold_itself_counts_as_cool(watch):
    watch.run(POLL, HOT)
    watch.run(70, 40)
    assert watch.shutdowns == 1


def test_missing_temperatures_are_not_cool(watch):
    watch.run(POLL, HOT)
    watch.plugin._printer.get_current_temperatures = lambda: {}
    watch.run(600, COLD)
    assert watch.shutdowns == 0


@pytest.mark.parametrize("missing", [
    {},
    None,
    {"bed": {"actual": None}, "tool0": {"actual": None}},
    {"bed": {"actual": COLD}},
    {"tool0": {"actual": COLD}},
])
def test_no_readings_then_cold_never_shuts_down(watch, monkeypatch, missing):
    """Connecting a cold printer after a start without one is not a cooldown."""
    with monkeypatch.context() as disconnected:
        disconnected.setattr(watch.plugin._printer, "get_current_temperatures", lambda: missing)
        watch.run(600)
    watch.run(3600, COLD)
    assert watch.shutdowns == 0
    assert watch.plugin._cooldown_since is None


@pytest.mark.parametrize("bed, tool", [(COLD, HOT), (HOT, COLD), (None, HOT), (HOT, None)])
def test_one_hot_reading_is_enough_to_count_as_hot(watch, bed, tool):
    watch.run(POLL, bed=bed, tool=tool)
    watch.run(70, COLD)
    assert watch.shutdowns == 1


@pytest.mark.parametrize("key", ["enabled", "shutdown_enabled"])
@pytest.mark.parametrize("value", [False, "false"])
def test_switched_off_never_shuts_down(watch, key, value):
    watch.plugin._settings.values[key] = value
    watch.run(POLL, HOT)
    watch.run(600, COLD)
    assert watch.shutdowns == 0


def test_safe_shutdown_is_off_by_default(plugin):
    assert plugin.get_settings_defaults()["shutdown_enabled"] is False


def test_disarming_stops_the_countdown_and_forgets_the_heat(watch, allow):
    allow("CONTROL")
    watch.run(POLL, HOT)
    watch.run(30, COLD)
    result = watch.plugin.on_api_command("set_armed", {"armed": False})
    assert result == {"success": True, "armed": False, "version": 1}
    assert watch.plugin._cooldown_since is None
    watch.run(600, COLD)
    assert watch.shutdowns == 0

    # armed again while cold: needs a new hot reading first
    watch.plugin.on_api_command("set_armed", {"armed": True})
    watch.run(600, COLD)
    assert watch.shutdowns == 0
    watch.run(POLL, HOT)
    watch.run(70, COLD)
    assert watch.shutdowns == 1


def test_disarming_and_arming_between_two_polls_starts_over(watch, allow):
    """The loop never sees the disarmed state here, so the API has to reset the watch."""
    allow("CONTROL")
    watch.run(POLL, HOT)
    watch.run(30, COLD)
    watch.plugin.on_api_command("set_armed", {"armed": False})
    watch.plugin.on_api_command("set_armed", {"armed": True})
    watch.run(600, COLD)
    assert watch.shutdowns == 0


@pytest.mark.parametrize("zero", [0, "0"])
def test_confirm_time_of_zero_fires_on_the_first_cool_check(watch, zero):
    watch.plugin._settings.values["auto_shutdown_confirm_seconds"] = zero
    watch.run(POLL, HOT)
    assert watch.shutdowns == 0
    watch.run(POLL, COLD)
    assert watch.shutdowns == 1


def test_confirm_time_of_zero_still_needs_to_have_been_hot(watch):
    watch.plugin._settings.values["auto_shutdown_confirm_seconds"] = 0
    watch.run(3600, COLD)
    assert watch.shutdowns == 0


@pytest.mark.parametrize("empty", [None, ""])
def test_empty_confirm_time_means_sixty_seconds(watch, empty):
    watch.plugin._settings.values["auto_shutdown_confirm_seconds"] = empty
    watch.run(POLL, HOT)
    watch.run(60, COLD)
    assert watch.shutdowns == 0
    watch.run(POLL, COLD)
    assert watch.shutdowns == 1
