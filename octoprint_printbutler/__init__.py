# coding=utf-8
"""
OctoPrint-PrintButler  -  __init__.py
"""
from __future__ import absolute_import, unicode_literals

import datetime
import json
import shlex
import socket
import subprocess
import threading
import time
import traceback
from collections import deque

import flask
import octoprint.plugin
from octoprint.access.permissions import Permissions
from octoprint.events import Events
from octoprint.filemanager.destinations import FileDestinations

MAX_LOG_ENTRIES = 400
DEFAULT_SHUTDOWN_COMMAND = "sudo -n shutdown -h now"
SHUTDOWN_COMMAND_TIMEOUT = 10


class PrintButlerPlugin(
    octoprint.plugin.SettingsPlugin,
    octoprint.plugin.TemplatePlugin,
    octoprint.plugin.AssetPlugin,
    octoprint.plugin.StartupPlugin,
    octoprint.plugin.EventHandlerPlugin,
    octoprint.plugin.SimpleApiPlugin,
):

    def __init__(self):
        self._log_entries = deque(maxlen=MAX_LOG_ENTRIES)
        self._mqtt_helpers = None
        self._mqtt_connected_cache = None
        self._mqtt_connected_cache_at = 0.0

        # This printer's own presence: OctoPrint runs on the same host the
        # smart plug powers, so "is this printer on" is trivially "is this
        # plugin currently running" - no MQTT round-trip needed. True from
        # startup until _do_safe_shutdown flips it off on its way out.
        self._this_printer_active = True
        self._peer_states = {}           # topic -> True/False
        self._shared_light_desired = None
        self._shared_light_last_reassert = 0.0

        self._finish_revert_timer = None
        self._finish_light_off_timer = None
        self._shutdown_lock = threading.Lock()
        self._shutdown_running = False

        self._cooldown_stop = threading.Event()
        self._cooldown_since = None   # timestamp, or None when not currently counting down
        # Requires an actual hot reading to be observed since the watch last
        # (re)armed, before a cool reading is allowed to start the countdown -
        # otherwise a routine OctoPrint restart while the printer just
        # happens to already be idle/cold would false-trigger a shutdown.
        self._cooldown_seen_hot = False
        # Auto-shutdown-when-cool arm/disarm - live, in-memory, resets to
        # armed on every OctoPrint start (see the sidebar/settings toggle).
        self._auto_shutdown_armed = True
        # Monotonic counters bumped on every change to armed/
        # delete_finished_file_enabled, from *any* path (API command,
        # auto-disarm-on-trigger, Settings dialog save). The client compares
        # these against what it already applied before accepting a new
        # value, since a poll response or a push message can otherwise
        # arrive out of order relative to a more recent change and silently
        # revert it - see LEARNINGS.md.
        self._armed_version = 0
        self._delete_finished_file_version = 0

    # -- SettingsPlugin ----------------------------------------------------

    def get_settings_defaults(self):
        return dict(
            enabled=True,

            # Print finished notification (e.g. WLED trigger topic)
            finish_enabled=False,
            finish_topic="",
            finish_payload_on="true",
            finish_payload_off="false",
            finish_qos=2,
            finish_retain=True,
            finish_revert_after=30,

            # Quiet hours - suppresses finish notify, finish light, and
            # the "turn shared light on because a print finished" action.
            # Does NOT suppress the plug-follows-light mirroring below.
            quiet_hours_enabled=True,
            quiet_hours_start="22:00",
            quiet_hours_end="10:00",

            # Per-printer finish indicator light
            finish_light_enabled=False,
            finish_light_topic="",
            finish_light_payload_on="ON",
            finish_light_payload_off="OFF",
            finish_light_qos=0,
            finish_light_retain=False,
            finish_light_turn_off_after=0,  # 0 = don't auto turn off on a timer
            # If this light is also used as a general/manual light (e.g. a
            # hardware button on the same relay), forcing it off whenever a
            # print starts can fight with that manual control. Defaults to
            # True (matches the original "reset the finish indicator when a
            # new print starts" behavior) - disable if you want manual/
            # hardware toggles to survive a new print starting.
            finish_light_off_on_print_start=True,

            # Quiet hours for the finish light specifically - independent
            # window from the print-finished notification above.
            finish_light_quiet_hours_enabled=True,
            finish_light_quiet_hours_start="22:00",
            finish_light_quiet_hours_end="10:00",

            # Shared work light (stays on while this OR any peer printer is on)
            shared_light_enabled=False,
            shared_light_set_topic="",
            shared_light_payload_on="ON",
            shared_light_payload_off="OFF",
            shared_light_qos=0,
            shared_light_retain=False,
            shared_light_state_topic="",
            shared_light_state_json_key="state",
            shared_light_peer_topics="",
            shared_light_peer_payload_on="ON",
            shared_light_peer_json_key="state",

            # Safe shutdown - this host can't reliably cut its own mains power
            # (it dies mid-shutdown), so PrintButler only publishes a trigger
            # topic beforehand; an external automation (e.g. Home Assistant)
            # is responsible for actually switching the plug off once it has
            # confirmed the host is down.
            shutdown_enabled=False,
            shutdown_command=DEFAULT_SHUTDOWN_COMMAND,
            shutdown_trigger_topic="",
            shutdown_trigger_payload_on="ON",
            shutdown_trigger_payload_off="OFF",
            shutdown_trigger_qos=1,
            shutdown_trigger_retain=False,
            # Wrap the payload as JSON with a timestamp so a consumer (e.g.
            # Home Assistant) can ignore a stale/replayed message.
            shutdown_trigger_json=False,
            shutdown_trigger_settle_seconds=3,

            # Safe Shutdown fires automatically once bed/nozzle stay below
            # threshold for a sustained period after being observed hot (not
            # just already-cold at startup) and the printer isn't printing.
            # Gated by the sidebar arm/disarm toggle too.
            auto_shutdown_bed_threshold=40,
            auto_shutdown_tool_threshold=40,
            auto_shutdown_confirm_seconds=60,

            # Delete the just-printed file once it finishes successfully.
            # Hooked on Events.PRINT_DONE only, which OctoPrint fires
            # exclusively on a genuine successful completion - a failed,
            # cancelled, or disconnected/reset print never reaches this
            # event at all, so nothing extra is needed to leave those files
            # alone.
            delete_finished_file_enabled=False,
        )

    def get_settings_restricted_paths(self):
        return dict(admin=[["shutdown_command"], ["shutdown_trigger_topic"]])

    def on_settings_save(self, data):
        octoprint.plugin.SettingsPlugin.on_settings_save(self, data)
        if "delete_finished_file_enabled" in data:
            # A Settings-dialog save bypasses set_delete_finished_file_enabled
            # entirely, so it has to bump this version itself too - otherwise
            # the sidebar/poll would have no way to tell this was a newer
            # change than whatever it already applied.
            self._delete_finished_file_version += 1
        self._plugin_log("Settings saved.")
        self._rewire_mqtt()

    # -- TemplatePlugin ------------------------------------------------------

    def is_template_autoescaped(self):
        return True

    def get_template_configs(self):
        return [
            dict(
                type="settings",
                name="PrintButler",
                template="printbutler_settings.jinja2",
                custom_bindings=True,
            ),
            # OctoPrint always places plugin sidebar sections below the
            # built-in Connection/State/Files ones and gives plugins no way
            # to inject content inside a core panel (e.g. between the State
            # panel's progress bar and its Print/Pause/Cancel buttons)
            # without fully replacing that panel and reimplementing all of
            # its own behavior. A separate section here is the safe option -
            # the instance owner can drag it higher via Settings ->
            # Appearance -> Sidebar if they want it closer to State.
            dict(
                type="sidebar",
                name="PrintButler",
                icon="snowflake",
                custom_bindings=True,
                template="printbutler_sidebar.jinja2",
            ),
        ]

    # -- AssetPlugin -----------------------------------------------------------

    def get_assets(self):
        return dict(js=["js/printbutler.js"], css=["css/printbutler.css"])

    # -- SoftwareUpdate (hook only) --------------------------------------------

    def get_update_information(self):
        return dict(
            printbutler=dict(
                displayName=__plugin_name__,
                displayVersion=self._plugin_version,
                type="github_release",
                user="KrX3D",
                repo="OctoPrint-PrintButler",
                current=self._plugin_version,
                pip="https://github.com/KrX3D/OctoPrint-PrintButler/archive/{target_version}.zip",
            )
        )

    # -- StartupPlugin ---------------------------------------------------------

    def on_after_startup(self):
        self._plugin_log("PrintButler plugin started (v{})".format(self._plugin_version))

        self._mqtt_helpers = self._plugin_manager.get_helpers(
            "mqtt", "mqtt_publish", "mqtt_subscribe", "mqtt_unsubscribe"
        )
        if not self._mqtt_helpers or "mqtt_publish" not in self._mqtt_helpers:
            self._log(
                "MQTT plugin not found. Install/enable OctoPrint's built-in 'MQTT' "
                "plugin and configure a broker connection - PrintButler reuses it.",
                "WARNING",
            )
        else:
            self._log(
                "MQTT plugin found, broker connected={}.".format(self._check_mqtt_connected())
            )
            self._rewire_mqtt()

        if self._get_bool("shared_light_enabled"):
            self._recompute_shared_light(reason="startup")

        if self._settings.get(["shutdown_trigger_topic"]):
            self._set_shutdown_trigger(False)

        threading.Thread(
            target=self._cooldown_loop, name="printbutler-cooldown", daemon=True
        ).start()

    # -- EventHandlerPlugin ------------------------------------------------

    def on_event(self, event, payload):
        if not self._get_bool("enabled"):
            return
        if event == Events.PRINT_DONE:
            self._handle_print_done()
            self._delete_finished_file(payload)
        elif event == Events.PRINT_STARTED:
            self._handle_print_started()

    def _handle_print_done(self):
        quiet = self._in_quiet_hours()
        self._log("Print finished (quiet_hours={}).".format(quiet))

        if self._get_bool("finish_enabled"):
            if quiet:
                self._log("Finish notify skipped - quiet hours.")
            else:
                self._publish_finish_notify()

        if self._get_bool("finish_light_enabled"):
            light_quiet = self._in_quiet_hours("finish_light_quiet_hours")
            if light_quiet:
                self._log("Finish light skipped - quiet hours.")
            else:
                self._cancel_timer("_finish_light_off_timer")
                self._set_finish_light(True)
                off_after = int(self._settings.get(["finish_light_turn_off_after"]) or 0)
                if off_after > 0:
                    self._log("Finish light will turn off in {}s.".format(off_after))
                    self._finish_light_off_timer = threading.Timer(
                        off_after, lambda: self._set_finish_light(False)
                    )
                    self._finish_light_off_timer.daemon = True
                    self._finish_light_off_timer.start()

        if self._get_bool("shared_light_enabled") and not quiet:
            self._recompute_shared_light(reason="print_done")

    def _handle_print_started(self):
        if self._get_bool("finish_light_enabled") and self._get_bool("finish_light_off_on_print_start"):
            self._cancel_timer("_finish_light_off_timer")
            self._set_finish_light(False)

    # -- Delete finished file ------------------------------------------------

    def _delete_finished_file(self, payload):
        """
        Only ever called from Events.PRINT_DONE, which OctoPrint fires
        exclusively on a genuine successful completion - PRINT_FAILED,
        PRINT_CANCELLED, and a disconnect/reset mid-print are all separate
        events that never reach here, so there's nothing extra to check for
        "don't delete on abort/fail/reset".
        """
        if not self._get_bool("delete_finished_file_enabled"):
            return

        payload = payload or {}
        path = payload.get("path")
        origin = payload.get("origin") or FileDestinations.LOCAL
        if not path:
            self._log("Delete-after-print enabled but the PrintDone event had no file path.", "WARNING")
            return
        if origin != FileDestinations.LOCAL:
            self._log(
                "Delete-after-print skipped - file is on {} storage, not local.".format(origin),
                "WARNING",
            )
            return

        try:
            self._file_manager.remove_file(origin, path)
            self._log("Deleted finished print file: {}".format(path))
            # remove_file() leaves the file selected on the printer (OctoPrint's own
            # delete API unselects it for the same reason); anything reading the
            # selection afterwards (e.g. a preheat button) then hits a missing file.
            threading.Thread(
                target=self._unselect_when_idle, args=(origin, path),
                name="printbutler-unselect", daemon=True,
            ).start()
        except Exception as exc:
            self._log("Failed to delete finished print file {}: {}".format(path, exc), "ERROR")
            self._log(traceback.format_exc(), "DEBUG")

    def _unselect_when_idle(self, origin, path):
        """
        PRINT_DONE fires while the printer is still in its FINISHING state, and
        unselect_file() silently does nothing while busy - so wait for it to
        settle first, then unselect only if the deleted file is still selected.
        """
        try:
            for _ in range(60):
                if not (self._printer.is_printing() or self._printer.is_paused()
                        or self._printer.get_state_id() == "FINISHING"):
                    break
                time.sleep(1)
            current = (self._printer.get_current_job() or {}).get("file") or {}
            if current.get("origin") == origin and current.get("path") == path:
                self._printer.unselect_file()
                self._log("Unselected deleted file: {}".format(path))
        except Exception as exc:
            self._log("Could not unselect deleted file {}: {}".format(path, exc), "WARNING")

    # -- Finish notify / finish light ---------------------------------------

    def _publish_finish_notify(self, overrides=None):
        """
        overrides lets the "Test" button in the UI use whatever is currently
        typed into the settings form, even if it hasn't been saved yet - real
        (event-triggered) calls pass nothing and use the persisted settings.
        """
        overrides = overrides or {}
        topic = overrides.get("topic") or self._settings.get(["finish_topic"])
        if not topic:
            self._log("Finish notify enabled but no topic configured.", "WARNING")
            return False

        qos = int(overrides.get("qos") if overrides.get("qos") is not None
                   else self._settings.get(["finish_qos"]) or 0)
        retain = bool(overrides.get("retain") if "retain" in overrides
                      else self._get_bool("finish_retain"))
        payload_on = overrides.get("payload_on") or self._settings.get(["finish_payload_on"]) or "true"
        payload_off = overrides.get("payload_off") or self._settings.get(["finish_payload_off"]) or "false"

        self._cancel_timer("_finish_revert_timer")
        self._mqtt_publish(topic, payload_on, qos=qos, retain=retain)

        revert_after = int(overrides.get("revert_after") if overrides.get("revert_after") is not None
                            else self._settings.get(["finish_revert_after"]) or 0)
        if revert_after > 0:
            self._finish_revert_timer = threading.Timer(
                revert_after,
                lambda: self._mqtt_publish(topic, payload_off, qos=qos, retain=retain),
            )
            self._finish_revert_timer.daemon = True
            self._finish_revert_timer.start()
        return True

    def _set_finish_light(self, on, overrides=None):
        overrides = overrides or {}
        topic = overrides.get("topic") or self._settings.get(["finish_light_topic"])
        if not topic:
            return False
        qos = int(overrides.get("qos") if overrides.get("qos") is not None
                   else self._settings.get(["finish_light_qos"]) or 0)
        retain = bool(overrides.get("retain") if "retain" in overrides
                      else self._get_bool("finish_light_retain"))
        if on:
            payload = overrides.get("payload_on") or self._settings.get(["finish_light_payload_on"])
        else:
            payload = overrides.get("payload_off") or self._settings.get(["finish_light_payload_off"])
        self._mqtt_publish(topic, payload, qos=qos, retain=retain)
        return True

    # -- MQTT wiring ---------------------------------------------------------

    def _rewire_mqtt(self):
        if not self._mqtt_helpers or "mqtt_subscribe" not in self._mqtt_helpers:
            return

        unsub = self._mqtt_helpers.get("mqtt_unsubscribe")
        if unsub:
            unsub(self._on_peer_state_message)
            unsub(self._on_shared_light_state_message)

        self._peer_states = {}
        sub = self._mqtt_helpers["mqtt_subscribe"]

        if self._get_bool("shared_light_enabled"):
            for peer_topic in self._get_peer_topics():
                sub(peer_topic, self._on_peer_state_message)
                self._log("Subscribed to peer topic: {}".format(peer_topic))

            state_topic = self._settings.get(["shared_light_state_topic"])
            if state_topic:
                sub(state_topic, self._on_shared_light_state_message)
                self._log("Subscribed to shared light state topic: {}".format(state_topic))

    def _get_peer_topics(self):
        raw = self._settings.get(["shared_light_peer_topics"]) or ""
        return [line.strip() for line in raw.splitlines() if line.strip()]

    def _on_peer_state_message(self, topic, payload, retained=None, qos=None, **kwargs):
        val = self._payload_is_on(
            payload,
            self._settings.get(["shared_light_peer_payload_on"]),
            json_key=self._settings.get(["shared_light_peer_json_key"]),
        )
        if self._peer_states.get(topic) == val:
            # Zigbee2MQTT republishes a device's whole state object on every
            # minor sensor tick (power/voltage readings drift) - most of
            # these messages carry no actual on/off change, so skip logging
            # and recomputing for them entirely.
            return
        self._peer_states[topic] = val
        self._log("Peer state -> {} = {}".format(topic, val))
        self._recompute_shared_light(reason="peer_state")

    def _on_shared_light_state_message(self, topic, payload, retained=None, qos=None, **kwargs):
        val = self._payload_is_on(
            payload,
            self._settings.get(["shared_light_payload_on"]),
            json_key=self._settings.get(["shared_light_state_json_key"]),
        )
        if self._shared_light_desired is True and val is False:
            now = time.time()
            if now - self._shared_light_last_reassert < 5:
                # Zigbee2MQTT typically publishes an optimistic state update
                # the instant it receives our /set command, then a second
                # confirmed update once the physical device responds - mesh
                # jitter between those can otherwise make our own re-assert
                # look like it "failed" and retrigger itself repeatedly.
                return
            self._shared_light_last_reassert = now
            self._log("Shared light dropped out unexpectedly, re-asserting ON.", "WARNING")
            self._set_shared_light(True)

    def _recompute_shared_light(self, reason=""):
        if not self._get_bool("shared_light_enabled"):
            return
        active = self._this_printer_active or any(self._peer_states.values())
        if active == self._shared_light_desired:
            # Nothing actually changed - Zigbee2MQTT devices republish their
            # whole state object on every minor sensor tick (power/voltage
            # readings drift), which would otherwise spam a same-value
            # publish on every single one of those unrelated heartbeats.
            return
        self._log(
            "Recompute shared light ({}): this_printer={} peers={} -> active={}".format(
                reason, self._this_printer_active, self._peer_states, active
            )
        )
        self._shared_light_desired = active
        self._set_shared_light(active)

    def _set_shared_light(self, on, overrides=None):
        overrides = overrides or {}
        topic = overrides.get("topic") or self._settings.get(["shared_light_set_topic"])
        if not topic:
            return False
        qos = int(overrides.get("qos") if overrides.get("qos") is not None
                   else self._settings.get(["shared_light_qos"]) or 0)
        retain = bool(overrides.get("retain") if "retain" in overrides
                      else self._get_bool("shared_light_retain"))
        if on:
            payload = overrides.get("payload_on") or self._settings.get(["shared_light_payload_on"])
        else:
            payload = overrides.get("payload_off") or self._settings.get(["shared_light_payload_off"])
        self._mqtt_publish(topic, payload, qos=qos, retain=retain)
        return True

    def _check_mqtt_connected(self):
        """
        The MQTT plugin exposes no public "am I connected" helper, only
        mqtt_publish(). With allow_queueing=False it returns False immediately
        if the broker connection is down, so a throwaway non-retained publish
        doubles as a live connectivity probe without touching the other
        plugin's private state.

        Cached for a few seconds: this runs on every on_api_get() call, which
        the UI hits on every 5s status poll *and* once immediately on every
        page load - a publish() that takes any noticeable time (broker
        latency, a busy paho-mqtt loop thread, etc.) was sitting directly in
        front of the very value (armed/delete_finished_file_enabled) a
        checkbox needed to render its correct state, making that feel
        "laggy" even right after a fresh page load. The actual connectivity
        rarely changes second to second, so re-probing on literally every
        single status fetch was unnecessary cost on the hot path.
        """
        now = time.time()
        if self._mqtt_connected_cache is not None and (now - self._mqtt_connected_cache_at) < 10:
            return self._mqtt_connected_cache

        if not self._mqtt_helpers or "mqtt_publish" not in self._mqtt_helpers:
            result = False
        else:
            publish = self._mqtt_helpers["mqtt_publish"]
            try:
                result = bool(publish(
                    self._expand_topic("{basetopic}/ping"), "1",
                    retained=False, qos=0, allow_queueing=False
                ))
            except Exception:
                result = False

        self._mqtt_connected_cache = result
        self._mqtt_connected_cache_at = now
        return result

    @staticmethod
    def _payload_is_on(raw_payload, match_str, json_key=""):
        """
        Zigbee2MQTT (and similar) publish a full JSON state object, e.g.
        {"state": "ON", "indicator_mode": "off/on", ...} - a naive substring
        search for "ON" would false-positive on unrelated fields like
        "off/on". When json_key is set, parse the payload as JSON and
        compare that field's value exactly; otherwise (or if parsing fails)
        fall back to comparing the whole payload as plain text.
        """
        try:
            if isinstance(raw_payload, (bytes, bytearray)):
                text = raw_payload.decode("utf-8", errors="replace")
            else:
                text = str(raw_payload)
        except Exception:
            text = str(raw_payload)

        match = (match_str or "ON").strip().strip('"').lower()

        if json_key:
            try:
                data = json.loads(text)
            except Exception:
                data = None
            if isinstance(data, dict) and json_key in data:
                return str(data[json_key]).strip().lower() == match

        return text.strip().strip('"').lower() == match

    def _expand_topic(self, topic):
        """Replace the {hostname} / {basetopic} placeholders in a topic."""
        if "{hostname}" in topic:
            topic = topic.replace("{hostname}", socket.gethostname())
        if "{basetopic}" in topic:
            # The MQTT plugin's own base topic (default "octoPrint/"), minus slashes.
            base = (self._settings.global_get(["plugins", "mqtt", "publish", "baseTopic"]) or "").strip("/")
            topic = topic.replace("{basetopic}", base).replace("//", "/").strip("/")
        return topic

    def _mqtt_publish(self, topic, payload, qos=0, retain=False):
        if not topic:
            return False
        topic = self._expand_topic(topic)
        if not self._mqtt_helpers or "mqtt_publish" not in self._mqtt_helpers:
            self._log("MQTT publish skipped (helper unavailable): {}".format(topic), "WARNING")
            return False
        publish = self._mqtt_helpers["mqtt_publish"]
        ok = publish(topic, payload, retained=retain, qos=qos, allow_queueing=True)
        self._log(
            "MQTT publish -> {} = {} (qos={} retain={} ok={})".format(
                topic, payload, qos, retain, ok
            )
        )
        return ok

    # -- Safe shutdown ---------------------------------------------------------

    def _do_safe_shutdown(self):
        """
        This host cannot reliably cut its own mains power: once the shutdown
        command runs, OctoPrint's own process (and its MQTT connection) can
        die at any point during the shutdown sequence, well before a fixed
        in-process delay would elapse. So PrintButler's job ends at publishing
        a trigger topic before shutting down - actually switching the plug
        off is left to something that stays alive independently of this host
        (e.g. a Home Assistant automation watching that topic, which can
        safely wait for/confirm the host is really down before cutting power).
        """
        acquired = self._shutdown_lock.acquire(blocking=False)
        if not acquired:
            self._log("Safe shutdown already in progress.", "WARNING")
            return
        self._shutdown_running = True
        try:
            self._log("=" * 60)
            self._log("Safe shutdown requested.")
            self._cooldown_since = None

            self._this_printer_active = False
            if self._get_bool("shared_light_enabled"):
                self._recompute_shared_light(reason="shutdown")

            if self._settings.get(["shutdown_trigger_topic"]):
                self._set_shutdown_trigger(True)
                settle = int(self._settings.get(["shutdown_trigger_settle_seconds"]) or 0)
                if settle > 0:
                    self._log("Waiting {}s for the trigger to leave the host...".format(settle))
                    time.sleep(settle)
            else:
                self._log(
                    "No shutdown trigger topic configured - nothing will cut "
                    "mains power once this host goes down.",
                    "WARNING",
                )

            cmd = self._settings.get(["shutdown_command"]) or DEFAULT_SHUTDOWN_COMMAND
            self._log("Running shutdown command: {}".format(cmd))
            try:
                self._run_shutdown_command(cmd)
            except Exception as exc:
                self._log("Shutdown command failed: {}".format(exc), "ERROR")
                self._log(traceback.format_exc(), "DEBUG")
                # The host isn't actually going down - undo the "this printer
                # is gone" state and the trigger publish above, otherwise an
                # external automation watching the trigger topic would cut
                # mains power to a printer that's still very much running,
                # and the shared light would stay wrongly marked off until
                # the next OctoPrint restart.
                self._this_printer_active = True
                if self._get_bool("shared_light_enabled"):
                    self._recompute_shared_light(reason="shutdown_failed")
                if self._settings.get(["shutdown_trigger_topic"]):
                    self._set_shutdown_trigger(False)
                self._log("Safe shutdown aborted - host is still up.", "ERROR")
                self._log("=" * 60)
                return

            self._log("Safe shutdown sequence complete - host is going down.")
            self._log("=" * 60)
        finally:
            self._shutdown_running = False
            self._shutdown_lock.release()

    @staticmethod
    def _run_shutdown_command(cmd):
        """
        Raises if the command can't be started or exits with an error (e.g.
        sudo asking for a password). Still running after the timeout, or killed
        by a signal (negative code), both mean the host is already going down.
        """
        proc = subprocess.Popen(shlex.split(cmd), stdin=subprocess.DEVNULL)
        try:
            code = proc.wait(timeout=SHUTDOWN_COMMAND_TIMEOUT)
        except subprocess.TimeoutExpired:
            return
        if code > 0:
            raise RuntimeError("command exited with code {}".format(code))

    def _set_shutdown_trigger(self, on, overrides=None):
        """
        Published ON right before Safe Shutdown runs, and reset back to OFF
        here on the next startup - so a retained topic doesn't get stuck
        "ON" forever, and any automation watching it gets a clean signal
        that this host came back up.
        """
        overrides = overrides or {}
        topic = overrides.get("topic") or self._settings.get(["shutdown_trigger_topic"])
        if not topic:
            return False
        qos = int(overrides.get("qos") if overrides.get("qos") is not None
                   else self._settings.get(["shutdown_trigger_qos"]) or 0)
        retain = bool(overrides.get("retain") if "retain" in overrides
                      else self._get_bool("shutdown_trigger_retain"))
        if on:
            payload = overrides.get("payload_on") or self._settings.get(["shutdown_trigger_payload_on"]) or "ON"
        else:
            payload = overrides.get("payload_off") or self._settings.get(["shutdown_trigger_payload_off"]) or "OFF"
        if overrides.get("json") if "json" in overrides else self._get_bool("shutdown_trigger_json"):
            now = time.time()
            payload = json.dumps({
                "state": payload,
                "timestamp": int(now),
                "iso": datetime.datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds"),
            })
        self._log(
            "Publishing shutdown trigger -> {} = {}{}".format(
                topic, payload,
                " (an external automation is expected to cut mains power once "
                "it confirms this host is actually down)." if on
                else " (reset after startup)."
            )
        )
        return self._mqtt_publish(topic, payload, qos=qos, retain=retain)

    # -- Auto-shutdown when cool ------------------------------------------------

    def _cooldown_loop(self):
        """
        Runs for the plugin's whole lifetime, checked every ~10s. Fires Safe
        Shutdown once bed/nozzle stay below threshold for a sustained period
        while the printer isn't printing - it does not require a print to
        have just finished, matching the original Home Assistant
        automation's "temperature below X for N minutes, not printing"
        trigger. It DOES require having actually observed the printer hot
        at some point since the watch last (re)armed, though: without that,
        a routine OctoPrint restart while the printer just happens to
        already be idle and cold would immediately start counting down and
        false-trigger a shutdown a few minutes later, with no print or
        heating ever having happened in that session.
        Auto-disarms itself after firing so it does not immediately loop.
        """
        was_active = None
        while not self._cooldown_stop.is_set():
            self._cooldown_stop.wait(10)
            if self._cooldown_stop.is_set():
                break

            try:
                active = (
                    self._get_bool("enabled")
                    and self._get_bool("shutdown_enabled")
                    and self._auto_shutdown_armed
                )
                if active != was_active:
                    self._log("Cooldown watch {}.".format("active" if active else "inactive"))
                    was_active = active
                if not active:
                    self._cooldown_since = None
                    self._cooldown_seen_hot = False
                    continue

                if self._printer.is_printing() or self._printer.is_paused():
                    if self._cooldown_since is not None:
                        self._log("Cooldown watch reset - printer is active.")
                    self._cooldown_since = None
                    continue

                bed_thresh = float(self._settings.get(["auto_shutdown_bed_threshold"]) or 40)
                tool_thresh = float(self._settings.get(["auto_shutdown_tool_threshold"]) or 40)
                confirm_secs = self._get_confirm_seconds()

                temps = self._printer.get_current_temperatures() or {}
                bed = (temps.get("bed") or {}).get("actual")
                tool0 = (temps.get("tool0") or {}).get("actual")
                is_cool = (
                    bed is not None and bed <= bed_thresh
                    and tool0 is not None and tool0 <= tool_thresh
                )
                # Not simply "not is_cool": without a printer connected there
                # are no readings at all, which is neither cool nor hot.
                is_hot = (
                    (bed is not None and bed > bed_thresh)
                    or (tool0 is not None and tool0 > tool_thresh)
                )

                now = time.time()
                if is_cool:
                    if not self._cooldown_seen_hot:
                        # Never actually seen this printer hot since arming -
                        # most likely already cold when the watch started,
                        # not a genuine post-heat cooldown. Ignore.
                        continue
                    if self._cooldown_since is None:
                        self._cooldown_since = now
                        self._log(
                            "Bed/nozzle below threshold (bed={} tool={}), confirming "
                            "for {}s...".format(bed, tool0, confirm_secs)
                        )
                    if now - self._cooldown_since >= confirm_secs:
                        self._log("Cooldown confirmed - triggering safe shutdown, disarming.")
                        self._cooldown_since = None
                        self._cooldown_seen_hot = False
                        self._auto_shutdown_armed = False
                        self._armed_version += 1
                        self._plugin_manager.send_plugin_message(
                            self._identifier,
                            {"event": "armed_changed", "armed": False, "version": self._armed_version},
                        )
                        threading.Thread(
                            target=self._do_safe_shutdown, name="printbutler-autoshutdown",
                            daemon=True,
                        ).start()
                else:
                    if is_hot:
                        self._cooldown_seen_hot = True
                    if self._cooldown_since is not None:
                        self._log(
                            "Temperature {}, resetting cooldown timer.".format(
                                "rose again" if is_hot else "reading missing"
                            )
                        )
                    self._cooldown_since = None
            except Exception:
                self._logger.exception("Cooldown watch loop error")

    # -- SimpleApiPlugin -------------------------------------------------------

    def get_api_commands(self):
        return dict(
            clear_logs=[],
            set_armed=["armed"],
            set_delete_finished_file_enabled=["enabled"],
            test_finish_notify=[],
            test_finish_light=[],
            test_shared_light=[],
            test_shutdown_trigger=[],
        )

    def is_api_protected(self):
        return True

    def on_api_command(self, command, data):
        # Checked here too, not just via is_api_protected(): OctoPrint before
        # 1.11.2 ignores that, and being logged in alone is not enough.
        if command in ("set_armed", "set_delete_finished_file_enabled"):
            allowed = Permissions.CONTROL.can()
        else:
            allowed = Permissions.SETTINGS.can()
        if not allowed:
            return flask.abort(403)

        self._plugin_log("API command received: {}".format(command))

        if command == "clear_logs":
            self._log_entries.clear()
            return flask.jsonify({"success": True})

        elif command == "set_armed":
            self._auto_shutdown_armed = self._to_bool(data.get("armed"))
            self._armed_version += 1
            self._log(
                "Auto-shutdown-when-cool {}.".format(
                    "armed" if self._auto_shutdown_armed else "disarmed"
                )
            )
            if not self._auto_shutdown_armed:
                self._cooldown_since = None
                self._cooldown_seen_hot = False
            self._plugin_manager.send_plugin_message(
                self._identifier,
                {"event": "armed_changed", "armed": self._auto_shutdown_armed, "version": self._armed_version},
            )
            return flask.jsonify({
                "success": True, "armed": self._auto_shutdown_armed, "version": self._armed_version
            })

        elif command == "set_delete_finished_file_enabled":
            # Unlike set_armed above, this flips a real persisted setting
            # (not a runtime-only flag) - explicit set_boolean()+save() so
            # the sidebar checkbox can change it immediately without
            # waiting for the Settings dialog's own Save button.
            #
            # force=True matters here specifically: OctoPrint's settings
            # layer treats "set to the same value as the default" as "no
            # override needed" and DELETES the key instead of storing it -
            # harmless for a value that only round-trips through settings,
            # but the default for this key is False, so every "uncheck"
            # hit exactly that path while every "check" (True, not the
            # default) stored normally. force=True stores the explicit
            # value unconditionally either way. armed never needed this -
            # it's a plain instance attribute, not a persisted setting.
            enabled = self._to_bool(data.get("enabled"))
            self._settings.set_boolean(["delete_finished_file_enabled"], enabled, force=True)
            self._settings.save()
            self._delete_finished_file_version += 1
            self._log("Delete-file-after-print {}.".format("enabled" if enabled else "disabled"))
            self._plugin_manager.send_plugin_message(
                self._identifier,
                {
                    "event": "delete_finished_file_enabled_changed",
                    "enabled": enabled,
                    "version": self._delete_finished_file_version,
                },
            )
            return flask.jsonify({
                "success": True,
                "delete_finished_file_enabled": enabled,
                "version": self._delete_finished_file_version,
            })

        elif command == "test_finish_notify":
            if not self._publish_finish_notify(overrides=data):
                return flask.jsonify({
                    "success": False,
                    "message": "No finish topic configured - fill in the Topic field first.",
                })
            return flask.jsonify({
                "success": True,
                "message": "Finish notification published (using the current, possibly unsaved field values).",
            })

        elif command == "test_finish_light":
            if not self._set_finish_light(True, overrides=data):
                return flask.jsonify({
                    "success": False,
                    "message": "No finish light topic configured - fill in the Topic field first.",
                })
            t = threading.Timer(3, lambda: self._set_finish_light(False, overrides=data))
            t.daemon = True
            t.start()
            return flask.jsonify({
                "success": True,
                "message": "Finish light switched on for 3s (using the current, possibly unsaved field values).",
            })

        elif command == "test_shared_light":
            if not self._set_shared_light(True, overrides=data):
                return flask.jsonify({
                    "success": False,
                    "message": "No shared light set topic configured - fill in the field first.",
                })
            t = threading.Timer(3, lambda: self._set_shared_light(False, overrides=data))
            t.daemon = True
            t.start()
            return flask.jsonify({
                "success": True,
                "message": "Shared light switched on for 3s (using the current, possibly unsaved field values).",
            })

        elif command == "test_shutdown_trigger":
            if not self._set_shutdown_trigger(True, overrides=data):
                return flask.jsonify({
                    "success": False,
                    "message": "No trigger topic configured - fill in the field first.",
                })
            return flask.jsonify({
                "success": True,
                "message": "Trigger topic published (shutdown command was NOT run).",
            })

        return flask.abort(400)

    def on_api_get(self, request):
        mqtt_helper_present = bool(
            self._mqtt_helpers and "mqtt_publish" in self._mqtt_helpers
        )
        cooldown_seconds_remaining = None
        if self._cooldown_since is not None:
            confirm_secs = self._get_confirm_seconds()
            cooldown_seconds_remaining = max(
                0, int(confirm_secs - (time.time() - self._cooldown_since))
            )
        status = dict(
            plugin_version=self._plugin_version,
            mqtt_helper_present=mqtt_helper_present,
            mqtt_connected=self._check_mqtt_connected() if mqtt_helper_present else False,
            this_printer_active=self._this_printer_active,
            shared_light_desired=self._shared_light_desired,
            quiet_hours_active=self._in_quiet_hours(),
            shutdown_running=self._shutdown_running,
            auto_shutdown_armed=self._auto_shutdown_armed,
            armed_version=self._armed_version,
            cooldown_counting=self._cooldown_since is not None,
            cooldown_seconds_remaining=cooldown_seconds_remaining,
            delete_finished_file_enabled=self._get_bool("delete_finished_file_enabled"),
            delete_finished_file_version=self._delete_finished_file_version,
        )
        if Permissions.SETTINGS.can():
            # These contain topics and payloads.
            status.update(peer_states=self._peer_states, logs=list(self._log_entries))
        return flask.jsonify(status)

    # -- Quiet hours -------------------------------------------------------

    def _in_quiet_hours(self, prefix="quiet_hours"):
        if not self._get_bool(prefix + "_enabled"):
            return False
        start = self._settings.get([prefix + "_start"]) or "22:00"
        end = self._settings.get([prefix + "_end"]) or "10:00"
        try:
            sh, sm = (int(x) for x in start.split(":"))
            eh, em = (int(x) for x in end.split(":"))
        except Exception:
            return False

        now = datetime.datetime.now().time()
        start_t = datetime.time(sh, sm)
        end_t = datetime.time(eh, em)

        if start_t <= end_t:
            return start_t <= now <= end_t
        # Window crosses midnight (e.g. 22:00 -> 10:00)
        return now >= start_t or now <= end_t

    # -- Helpers -----------------------------------------------------------

    def _get_bool(self, key):
        """
        Safe boolean getter that handles both Python bool and string "true"/"false"
        (KO checkboxes normally send real booleans, but be defensive).
        """
        return self._to_bool(self._settings.get([key]))

    def _get_confirm_seconds(self):
        """Cooldown confirm time. 0 is valid (no wait); only an empty field means 60."""
        val = self._settings.get(["auto_shutdown_confirm_seconds"])
        return 60 if val is None or val == "" else int(val)

    @staticmethod
    def _to_bool(val):
        """Text counts as true only for "true"/"1"/"yes", so "false" is false."""
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            return val.strip().lower() in ("true", "1", "yes")
        return bool(val)

    def _cancel_timer(self, attr_name):
        timer = getattr(self, attr_name, None)
        if timer is not None:
            timer.cancel()
            setattr(self, attr_name, None)

    # -- Logging -------------------------------------------------------------

    def _log(self, message, level="INFO"):
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = "[{}] [{}] {}".format(ts, level, message)
        self._log_entries.append(line)
        if level == "ERROR":
            self._logger.error(message)
        elif level == "WARNING":
            self._logger.warning(message)
        elif level == "DEBUG":
            self._logger.debug(message)
        else:
            self._logger.info(message)

    def _plugin_log(self, message):
        """Logs to octoprint.log only (not the in-UI log buffer)."""
        self._logger.info(message)


# -- Plugin registration -------------------------------------------------------

__plugin_name__         = "PrintButler"
__plugin_identifier__   = "printbutler"
__plugin_pythoncompat__ = ">=3.7,<4"
__plugin_version__      = "0.5.12"
__plugin_description__  = (
    "Print-finished notifications, light/plug automation, and safe shutdown - "
    "all driven from OctoPrint's own state over MQTT, configurable from the "
    "settings UI."
)
__plugin_author__       = "KrX3D"
__plugin_url__          = "https://github.com/KrX3D/OctoPrint-PrintButler"
__plugin_license__      = "MIT"


def __plugin_load__():
    global __plugin_implementation__
    __plugin_implementation__ = PrintButlerPlugin()

    global __plugin_hooks__
    __plugin_hooks__ = {
        "octoprint.plugin.softwareupdate.check_config":
            __plugin_implementation__.get_update_information,
    }
