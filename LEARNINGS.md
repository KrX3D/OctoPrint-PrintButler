# Design notes / lessons learned

Working notes from building PrintButler, kept so the reasoning behind
non-obvious decisions doesn't have to be rediscovered later. Not a changelog -
see the PR history for that.

## MQTT

- **Reuse OctoPrint's own MQTT plugin, don't manage a broker connection.**
  `octoprint.plugin.manager.get_helpers("mqtt", "mqtt_publish", "mqtt_subscribe",
  "mqtt_unsubscribe")` gives you the already-configured connection from
  `OctoPrint/OctoPrint-MQTT`. No separate credentials, no second connection to
  the same broker.
- **There's no public "am I connected" helper.** `mqtt_publish(..., allow_queueing=False)`
  returns `False` immediately if the broker link is down, so a throwaway
  non-retained publish doubles as a connectivity probe without reaching into
  the other plugin's private state.
- **Zigbee2MQTT publishes a full JSON state object, not just the field that
  changed.** A naive substring search for `"ON"` will false-positive on
  unrelated fields (`"indicator_mode":"off/on"` contains `"on"`). Parse JSON
  and compare a specific key (`state` by default, configurable) instead.
- **Zigbee2MQTT devices republish their whole state on every minor sensor
  tick** (power/voltage/energy readings drift constantly on metered plugs),
  not just on real on/off changes. Any handler reacting to a state topic
  needs to check whether the *decoded value* actually changed before doing
  anything - otherwise you get a publish storm from a device that's just
  idling. Same applies to log lines: log on change, not on every message.
- **Zigbee2MQTT publishes an optimistic state update immediately on
  receiving a `/set` command, then a second confirmed update once the
  physical device responds.** Mesh jitter between those two can make a
  "did my command actually stick" check see a transient stale reading and
  retrigger itself. Debounce any self-heal/re-assert logic (a few seconds is
  enough) rather than reacting to every single message.
- **Don't retain `/set` (command) topics** - only state topics should be
  retained. A retained command gets replayed to the device on every broker
  reconnect/Zigbee2MQTT restart, which is rarely what you want.
- **A retained trigger/command topic needs an explicit reset, or it gets
  stuck.** If you publish "on" once and never publish "off" again, a fresh
  subscriber (or a restart of whatever's watching it) sees a permanently
  stale "on". Reset it back to "off" on your own next startup if nothing
  else will.

## Safe shutdown

- **A host cannot reliably cut its own mains power.** Once a shutdown
  command runs, the process issuing it (and its MQTT connection) can die at
  any point during the sequence - there's no way to guarantee an in-process
  "wait N seconds then cut power" step actually completes. The only robust
  design: publish a trigger topic *before* shutting down, and let something
  that stays alive independently of this host (e.g. a Home Assistant
  automation) confirm the host is actually down before cutting power.
- **"Is this printer powered on" doesn't need MQTT if the plugin runs on the
  same host the plug powers.** OctoPrint being alive already answers that
  question locally and instantly - subscribing to the plug's own state topic
  to ask a question you can answer for free is pointless indirection, and
  couples a purely-local fact to network/broker reliability. This only
  applies to *this* printer, though - a peer printer's state genuinely can't
  be known without MQTT.
- **A temperature-based auto-trigger must distinguish "already cold" from
  "just cooled down".** Watching for "temperature below X while idle" and
  firing as soon as that's true will false-trigger on every routine restart
  where the printer happens to already be idle and cold (e.g. a reboot for a
  plugin update, no print involved) - not just after a real print. Require
  having observed a hot reading since the watch last armed before a cool
  reading is allowed to start any countdown. Hot means a real reading above
  the threshold, not merely "not cool": a disconnected printer has no
  readings at all, and counting that as hot shut the host down about a
  minute after a cold printer was connected.
- **A failed shutdown command must roll back the state it already changed.**
  `_do_safe_shutdown` marks this printer inactive and publishes the "going
  down" trigger *before* actually running the shutdown command (see above -
  the trigger has to leave the host while it's still up). If `Popen` itself
  raises (missing binary) or the command exits non-zero (`sudo` without
  passwordless rights starts fine and then fails, so catching exceptions
  alone misses it), the host never actually
  shuts down, so leaving `_this_printer_active` false and the trigger topic
  "on" is actively dangerous: an automation watching that topic would cut
  mains power to a printer that's still running. Revert both on failure.
  The later "off" does not stop an automation that already started its delay,
  so that automation must also check that the host is offline before cutting
  power.

## OctoPrint plugin mechanics

- **A `SimpleApiPlugin` is open to anonymous visitors by default.** Declare
  `is_api_protected()` and check a permission per command in
  `on_api_command`: OctoPrint before 1.11.2 ignores the former, and a login
  alone also lets read-only users through.
- **jQuery treats any non-2xx HTTP response as a failure**, routing it to
  `.fail()` instead of `.done()` - even if the response body is a
  well-formed `{"success": false, "message": "..."}`. If you want the
  frontend to show the real reason for an "expected" failure (missing
  config, already running, etc.), return a plain 200 with the message in the
  body. Reserve non-2xx for genuinely unexpected/invalid requests.
- **Navbar plugin templates must NOT be wrapped in `<li>`.** OctoPrint core's
  own bundled navbar plugins (`announcements`, `health_check`) use a bare
  `<a class="pull-right">`. Wrapping in `<li>` breaks the DOM structure
  enough to interfere with both layout and Knockout bindings.
- **A plugin's `type: "sidebar"` template can't be inserted inside an
  existing core panel** (e.g. between the State panel's progress bar and its
  Print/Pause/Cancel buttons) - plugin sidebar sections are always appended
  below the built-in Connection/State/Files ones, as their own separate
  accordion section. The only way to land content literally inside a core
  panel is `replaces`, which means reimplementing that panel's entire markup
  and behavior yourself and keeping it in sync with OctoPrint core forever.
  Not worth it for one checkbox - a small dedicated sidebar section is the
  safe choice (the instance owner can still drag it wherever they want via
  Settings -> Appearance -> Sidebar).
- **A Knockout `checked` binding on a real `<input type="checkbox">` has
  already flipped by the time a same-element `click` handler runs.** Don't
  compute the new desired state as `!observable()` inside that handler (a
  leftover pattern from a plain non-checkbox click target like the navbar
  icon) - read `event.target.checked` directly instead, and roll the
  observable back in `.fail()` if the API call the click triggered doesn't
  confirm it.
- **`type: github_release` compares against tagged releases, not commits on
  main.** A version bump alone does nothing for the "Update" button unless a
  matching GitHub Release is *also* tagged (bare semver, no `v` prefix -
  checked against [jneilliii/OctoPrint-ActiveFiltersExtended](https://github.com/jneilliii/OctoPrint-ActiveFiltersExtended),
  a real working example: tags `0.1.0`, `0.0.2`, no `v`). Automated by
  `.github/workflows/tag-release-on-version-bump.yml`, which tags+releases
  on every push to `main` that touches `octoprint_printbutler/__init__.py`
  (skipping if a release for that version already exists) - so bumping
  `__plugin_version__` is now sufficient on its own again. Before that
  workflow existed, releases had to be created by hand and were easy to
  forget, which is exactly what silently broke "Update" for a while.
- **The `pip=` URL template's placeholder is `{target_version}`, not
  `{target}`.** OctoPrint's software update checker substitutes
  `{target_version}` with the release tag when constructing the install
  command; a template containing `{target}` instead just breaks silently (or
  errors) since that key is never provided. This was wrong here for multiple
  versions before being caught - always diff `get_update_information()`
  against a known-working plugin (like the one linked above) rather than
  trusting it because it "looks right".
- **A `ko.computed` that short-circuits before reading an observable never
  subscribes to it**, and won't re-evaluate when that observable later
  changes. Read every observable your computed depends on unconditionally
  (or guard the whole thing so the short-circuit only ever happens once,
  before any real data exists) rather than early-returning past one.
  This bit `autoShutdownFeatureEnabled` for real: it guarded with
  `self.settings && self.settings.shutdown_enabled()`, where `self.settings`
  is only assigned later in `onBeforeBinding` - so on the computed's first,
  eager evaluation (during construction, `self.settings` still `null`) the
  `&&` short-circuited before `shutdown_enabled()` was ever called, and the
  computed locked onto `false` forever, regardless of the actual setting.
- **Don't "fix" that by reading `settingsViewModel.settings.plugins.<id>`
  directly at construction time either** - that was the first attempt here,
  and it made things much worse. A `ko.computed` evaluates its function
  *immediately*, synchronously, during construction, to discover its
  dependencies - and `settingsViewModel.settings.plugins.<id>` isn't
  guaranteed populated yet at that point (it's filled in later, from an
  async request). Reading into it throws, and since the whole viewmodel
  constructor runs as one synchronous block, that exception aborts building
  the *entire* viewmodel - every template this plugin has (settings,
  navbar, sidebar) is left with `data-bind` attributes that never got
  wired to anything. From the user's side this looked exactly like "all my
  settings got reset": checkboxes in the settings dialog still render
  (raw, unbound HTML defaults to unchecked) and *look* interactive, but
  toggling them does nothing to the real observable, so whatever was saved
  before keeps getting sent back unchanged on every Save. The actual fix:
  create the computed inside `onBeforeBinding` instead of in the
  constructor - OctoPrint guarantees that hook only runs once the settings
  data genuinely exists (that's the entire reason `self.settings` itself
  gets assigned there rather than at construction), so by then reading
  `self.settings.shutdown_enabled()` unconditionally is both safe and
  correctly reactive.
- **Don't bind a sidebar checkbox two-way onto `settings.<key>` plus a
  `click` handler calling `OctoPrint.settings.save(...)` to persist it
  immediately.** This looked like the obvious way to let a sidebar control
  edit a real plugin setting without waiting for the Settings dialog's Save
  button - reuse the same shared observable `settingsViewModel` already
  owns, then push just that one key via a partial `OctoPrint.settings.save`
  patch. In practice it was unreliable: clicking the checkbox worked once,
  then further clicks stopped taking effect, and the Settings dialog could
  end up showing a different value than what was actually persisted.
  `OctoPrint.settings.save()`'s response causes OctoPrint core to remap the
  *entire* settings tree back onto the shared observables
  (`ko.mapping.fromJS(response, self.settings)`), so a save triggered from
  outside the normal Settings-dialog flow can race with or clobber the very
  value it just set, and everything bound to that shared observable (both
  the sidebar and the Settings dialog) inherits whatever confusion results.
  The reliable fix: give the sidebar control its own plugin-owned
  observable (`ko.observable`, not `settings.<key>`) and a dedicated
  `SimpleApiPlugin` command that explicitly does
  `self._settings.set_boolean([...], value); self._settings.save()`
  server-side - the exact same pattern this plugin already used for `armed`
  before this setting existed. Sync the Settings-dialog's own observable
  from that command's response (and from a `send_plugin_message` push, for
  other open tabs) only on a confirmed, explicit change - never from the
  periodic status-refresh poll, which would otherwise stomp an unsaved
  in-progress edit in the Settings dialog every few seconds.
- **Only delete local files, never SD-card ones, from a "delete after
  print" style feature.** `self._file_manager.remove_file()` only handles
  local storage; removing an SD-card file needs a different call
  (`self._printer.delete_sd_file()`) with different failure modes (printer
  must be connected, etc.). Not worth the extra complexity/risk for a
  cleanup convenience feature - skip and log if the finished print's
  `origin` isn't `FileDestinations.LOCAL`.
- **`self._settings.set_xxx(path, value)` silently deletes the key instead
  of storing it whenever `value` equals that key's default** (that's what
  `force=False`, the default, does - it's how OctoPrint keeps `config.yaml`
  free of redundant "explicitly set to the default" entries). For a toggle
  whose default is `False`, this means every "turn it off" call takes a
  structurally different code path through the settings layer than every
  "turn it on" call. `armed` never hit this because it's a plain instance
  attribute, never routed through settings at all - the very first plugin
  setting that's both defaulted to `False` *and* toggled from outside the
  normal Settings-dialog Save flow (`delete_finished_file_enabled`, via the
  sidebar) hit it immediately, looking like "the checkbox can't be
  unchecked." Pass `force=True` on a settings write you want stored
  unconditionally regardless of the default.
- **The "burst of identical requests per click" was `checked` + `click` on
  the same checkbox, not a mystery.** Knockout's `click` binding calls
  `preventDefault()` unless the handler returns `true`. On a checkbox that
  makes the browser undo the toggle once the event has finished. The
  `checked` binding had already written the new value into the observable
  and the click handler had already sent `set_armed`, but the box itself
  snapped back to the old state. The user saw "nothing happened" and
  clicked again, which sent the *same* value again: several identical
  `set_armed`/`set_delete_finished_file_enabled` calls in a row, not an
  alternating sequence. Reproduced in headless Chromium with Knockout
  3.5.1: three clicks gave `requests=[false,false,false]` with the DOM still
  checked and `armed()` already `false`. The same mismatch (observable
  right, DOM wrong) is the "Knockout isn't repainting" symptom below, and
  `armedTooltip` updating while the box didn't is exactly what it predicts.
  Fixed for good by binding `checked` only and sending from a
  `subscribe()` (see further down). The busy observables are now only an
  in-flight lock via `enable:` (so overlapping requests can't make a
  `.fail()` roll back to the wrong value); the extra busy check inside the
  subscribe handler and the `_syncCheckboxDom` DOM-forcing workaround were
  removed in 0.5.8.
- **A periodic status poll racing a user-triggered toggle can silently undo
  it** - and did: after the busyObservable fix above, the actual remaining
  bug turned out to be `refreshStatus()`'s 5-second `setInterval` poll,
  which unconditionally overwrites `armed`/`deleteFinishedFileEnabled` from
  whatever `/api/plugin/printbutler` last returned. That poll doesn't wait
  for the previous one to finish and isn't synchronized with anything else,
  so a poll already in flight *before* a click can have its (now-stale,
  pre-toggle) response arrive *after* the toggle's own response and stomp
  the just-applied new value straight back to the old one - intermittent,
  since it depends on how the two requests happen to race. Symptom: the
  Settings-dialog checkbox (only ever written by an explicit, confirmed
  change) showed the correct value, while the sidebar's own observable
  (also written by every routine poll) kept snapping back. Fixed with a
  generation counter per toggle-able field (`_armedGeneration`,
  `_deleteFinishedFileGeneration`), bumped synchronously the moment a
  toggle actually sends its request; `refreshStatus` captures the current
  generation *before* sending its own request and only applies that one
  field from the response if the generation is still unchanged when the
  response arrives - i.e., no toggle completed in the meantime. Everything
  else in the same poll response still applies normally; this only guards
  the specific fields that can also change from outside the poll.
- **That generation-counter fix above only covered the poll - it left the
  exact same race open on the `send_plugin_message` push channel**, and the
  checkbox kept "not updating until F5" because of it. The push and any
  REST response are two *independent* channels with no guaranteed delivery
  order relative to each other: two rapid toggles can easily have the
  *earlier* one's push arrive *after* the *later* one's REST response,
  reverting the checkbox right back. A client-local "generation" bumped
  only by this tab's own toggles can't catch that, since the push didn't
  come from this tab's request at all. The real fix needed a version that
  the *server* attaches to the value itself, bumped on every change from
  *any* path (API command, the auto-disarm-on-trigger path in
  `_cooldown_loop`, even a plain Settings-dialog save for
  `delete_finished_file_enabled`) and included in the poll response, the
  push message, and the toggle's own REST response alike. The client then
  only applies an incoming value if its version is `>=` the last version it
  already applied for that field (a simple per-field "last write wins by
  version" rule, not by arrival time) - correct regardless of which of the
  three channels a given update arrives through, or in what order. Two
  more subtleties that mattered: (1) the version has to be stamped at the
  moment the *server* actually changes the value, not inferred client-side,
  since the client has no visibility into pushes or saves that didn't
  originate from its own click; (2) keep the version bump out of anything
  that fires on every unrelated poll (would make `>=` always-true and
  defeat the whole guard) - only bump it where the value *actually
  changes*.
- **(Superseded - root cause was the `checked`+`click` preventDefault, see
  the burst entry above; the workaround below was removed in 0.5.8.) Even
  with the data layer fully correct, the checkbox still sometimes
  didn't visibly update - confirmed by directly inspecting the request/
  response payloads (`{"armed": true, "version": 14}` etc.) matching
  exactly what was clicked, with a full page reload (F5) always showing
  the right state.** That rules out a data/logic bug entirely - the
  observable was always correct, Knockout's own `checked` binding just
  wasn't reliably repainting the DOM from it every time, and sometimes
  only a plain-text binding fed by the same observable (`armedTooltip`)
  updated instead. Never fully root-caused (would need live DevTools
  access to this specific OctoPrint/theme/browser combination to pin
  down), but not worth chasing further when there's a direct, reliable
  workaround: `self.armed.subscribe(...)` and
  `self.deleteFinishedFileEnabled.subscribe(...)` now force-set
  `checkbox.checked` via a plain `document.querySelectorAll(...)` +
  direct property write on every change, completely bypassing Knockout's
  reactive DOM update for this one piece of UI. A `data-printbutler-field`
  attribute marks which checkboxes to sync, since multiple checkboxes
  share the same observable across the sidebar and Settings dialog. Also
  added `armedTooltip`'s dynamic text next to the Settings-tab checkbox
  (previously only the sidebar had it) and theme-proofed the checkbox
  appearance itself (`accent-color`, `color-scheme: light`, a `:checked`
  outline) in case a dark/custom theme was also making checked vs.
  unchecked hard to tell apart visually even when the DOM was right.
- **"Lag when toggling, and still ~1s even right after a fresh F5"
  pointed away from a repaint bug entirely and toward real latency in how
  fast the checkbox's correct value becomes available in the first
  place.** `on_api_get()` - hit by the 5s status poll *and* once
  immediately on every page load - called `_check_mqtt_connected()` on
  every single invocation, which does a real `mqtt_publish()` round trip
  to probe broker connectivity. If that publish takes any noticeable time
  (broker latency, a busy paho-mqtt loop thread), it sits directly in
  front of the very `armed`/`delete_finished_file_enabled` values a
  checkbox needs to render correctly - on a fresh page load in particular,
  nothing else is populating those fields yet, so this one call's latency
  *is* the delay before the checkbox can show anything but its JS
  default. Connectivity status rarely flips second to second, so there
  was no need to re-probe on literally every status fetch - cached the
  result for a few seconds (`_mqtt_connected_cache` /
  `_mqtt_connected_cache_at`) so only an occasional poll pays for the real
  probe and the rest return instantly. Also plausibly explains the
  "stuck until F5" reports from earlier rounds in a way that doesn't
  require Knockout to be broken at all: a slow, MQTT-probing poll request
  competing for the browser's small per-origin connection pool can delay
  an unrelated toggle click's own request sitting right behind it in the
  queue.
- **The actual root cause of this entire saga, finally found by diffing
  against OctoPrint core's own markup: never combine `checked` and
  `click` on the same checkbox `<input>`.** Core's own checkboxes (e.g.
  the Connection panel's "save connection settings" toggle) bind `checked`
  alone - there is no example anywhere in OctoPrint itself of a checkbox
  also carrying a `click` handler. This plugin did that from the very
  first version of the arm/disarm toggle, and every single "checkbox
  doesn't visibly update" variant reported across many rounds (stuck
  until F5, selects but won't deselect, only the text label updates) was
  ultimately this interaction, however it actually manifests at the
  browser/Knockout internals level (never fully traced further than
  that - didn't need to be, once the fix was obvious). The things tried
  before this that were still worth keeping even though they weren't the
  root cause: the version-tagged state (still needed - a real, separate
  stale-data race) and the MQTT-probe caching above (still a real,
  separate latency source) - neither was wrong, they just weren't *this*
  bug. The actual fix: bind `checked` alone, and move the "send this to
  the server" logic into a `.subscribe()` on the observable instead of a
  `click` handler. That introduces its own new problem - a `.subscribe()`
  fires for *any* change to the observable, including the ones *we*
  make to reflect a poll/push/response, which would otherwise loop
  straight back into sending another API call - solved with a plain
  boolean flag (`_armedSyncing` / `_deleteFinishedFileSyncing`) set
  around every programmatic write, that the subscribe handler checks
  first and bails out on.
