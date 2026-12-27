# ha-integrations (gungors)

Home-grown Home Assistant integration (domain `gungors`): wrapper entities that drive hidden
original entities and add behaviour on top. Installed through HACS as a custom repository
(category **Integration**). Platforms are configured in YAML (`cover:`, `climate:`, `light:`,
`event:` with `- platform: gungors`); the YAML lives in the `ha-configs` repository
(`gungors/packages/<domain>.yaml`: `cover.yaml`, `climate.yaml`, `light.yaml`, `event.yaml`,
`calendar.yaml`, presets in `gungors.yaml`).

## Features

A gungors entity is a domain base class plus an ordered list of features:

```yaml
cover:
  - platform: gungors
    name: sercan
    device_class: blind
    features:
      - program
      - window: binary_sensor.sercan_window_contact
      - direction
      - link: cover.sercan_blind
```

The features are combined by inheritance in list order (`core.py` has the rules): put features
that intercept requests (`program`, `window`) first; `link` is always last. Exactly one feature may
write to an entity (the link writes the original, `valve` the TRV numbers, `pwm` the switch); an
entry that breaks a rule is not created and the log says why.

| Feature | Domains | Value | What it does |
|---|---|---|---|
| `program` | all | - or `{preheat: {rate, max}}` | The presets of the default chain (below), clamped by the active entries of `calendar.program`; keeps the selected preset; put it first. `preheat` (climate) reaches a coming program's temperature `min` by its start (below) |
| `link` | all | entity id, or a list (group) | The original the wrapper drives; the wrapper is unavailable while it is. With only `link` the wrapper is the original: it keeps no state of its own and changes only when the original reports; other features change the behaviour. Cover: a cover or an `input_number`/`number` 0-100 (a list: their average). Climate: a climate (mode and target are the thermostat's). Light: a light or a switch |
| `direction` | cover | - or `{start_timeout, stop_silence}` | Movement tracking for blinds that only report positions (IKEA via Z2M) |
| `travel_time` | cover | - or `{z2m_base_topic}` | Position estimation for curtain motors that report only at the end (Tuya via Z2M) |
| `invert` | cover | - | The device's open is the room's close |
| `window` | cover | binary_sensor | Holds remote commands while the window is open; wall buttons (pushbutton blueprint, `gungors_physical_cover`) are physical and always go through |
| `occupancy` | light | binary_sensor, or `{sensor, brightness_pct, transition, after_sunset_only}` | A motion sensor lights the light (`brightness_pct` 50, `transition` 2 s, only after sunset unless `after_sunset_only: false`) and darkens it when the motion ends, but only if the sensor lit it. A light that is on wins over motion and belongs to whoever turned it on; every request that is not the sensor's (dashboard, pushbutton, automation, program, the device itself) is the user's and takes the light over. Put it after `program`, before `link` |
| `temperature` | climate | sensor | Room temperature |
| `pid` | climate | `{kp, ki, kd, keep_alive, force_off, ...}` | Heating demand 0-100 (ScratMan's PID, vendored) |
| `valve` | climate | `{opening, closing, min}` | Demand onto the TRV valve opening/closing degree numbers |
| `pwm` | climate | `{entity, period, min_cycle_duration}` | Demand onto an on/off heater by pulse-width modulation |
| `buttons` | event | list of functions | Pushbutton ready functions `light`, `cover`, `climate`, `program`, `custom`, placed on keys by the location rule (below) |
| `custom` | event | `{<slot>: {action, target, data}}` | Any action on a free slot of a pushbutton (`2_hold`); `hold: null` on a light / cover frees its slot |
| `relay` | event | `{<key>: switch or light}` | A key's LED relay follows the key's function: on while one of its targets is on (below) |

Each feature module's docstring (`features/*.py`) is its full reference: behaviour, options,
attributes. Base classes: `cover.py`, `climate.py`, `light.py`.

Attributes other repositories read: cover `actual_position`, `pending_position`,
`physical_buttons` (true with `window`; the pushbutton blueprint sends those covers the
`gungors_physical_cover` event, the others the normal cover services),
`calibrated`, `position_source`, `open_time`, `close_time`; climate `hvac_action`,
`physical_thermostat`, `control_output`, `heater_value`, `kp`, `ki`,
`kd`, `pid_i`, `pid_mode`, `preheat`, `preheat_last` (with `program: {preheat: ...}`); every entity with `program`:
`program` (its active programs: `uid`, `summary`, `start`, `end`, `rules`), `preset` (the selected
preset), `presets` (their values now, clamped), `program_suspended` (the end of a suspension, only
while one runs). A group wrapper has `entity_id`
(its members) so `expand()` works.

Cover `toggle` is one tap, the same on every gungors cover: moving -> stop, closed -> open,
anything else -> close (HA's own toggle depends on the last move's direction). "Moving" comes
from `direction` / `travel_time`, or from the linked covers (a link-only group is moving while
one of its members is). Dashboards tap covers with `cover.toggle`. Open while opening and close
while closing stop the cover too (IKEA blinds do this themselves, Tuya motors ignore it).

Services: `gungors.set_pid_gain`, `gungors.set_pid_mode`,
`gungors.clear_integral`, `gungors.blink` (lights: `rgb_color`, `count`; flashes the original
and puts it back as it was; not a request, so no rule or `occupancy` sees it; a real request
ends it), `gungors.reload` (reloads the YAML of all platforms; Python changes still need a
restart).

## Configure (UI)

Since 1.20.0 gungors has one config entry (Settings > Devices & services > Gungor
Customizations, `config_flow.py`, logo in `brand/`). Configure opens a menu Ev konfigürasyonu /
Services; Services is a menu Immich / Budget Thuis. Forms use closed sections that their header
opens and closes (Home Assistant does not nest sections, so the menus give the upper level).
Each form saves on submit:

- Ev konfigürasyonu (3.0.0): the fields of the fixed classes (one section each). Each mixin of a fixed class (`home_times`, `cover_insulation`, `frost_protection`) has its own section too, its values saved under its own name; the section title is in `translations/*.json` (`sections`). Program mixins are asked in the program card instead.
  The classes themselves are YAML, `gungors: defaults:` (ha-configs `gungors/packages/gungors.yaml`,
  since 3.0.3; `gungors.reload` applies a change; without it the built-in `defaults.yaml`).
- Services > Immich: sections general, users, people, trips, Partou. Users are a list (add /
  remove, name + API key; HA's list editor also edits it as YAML); a stored key shows empty and
  stays when left empty. People and the trip details are YAML fields. An empty address turns
  Immich off.
- Services > Budget Thuis: e-mail, mailbox app password (optional, shown empty, empty keeps it) and
  scan interval (default 3600 s). Budget Thuis has no password, so a new login mails a link: with the
  app password the form saves at once and gungors reads that mail over IMAP and logs in in the
  background (status `giriş yapılıyor`, then `tamam` or `hata` with the reason on the sensors);
  without it, copy the link (do not click) into the page that follows. Empty
  e-mail: off.

Saving applies at once (no restart, no `gungors.reload`). The entry options hold
`{"defaults": "<the chain YAML>", "immich": {...}, ...}`. Wrappers, features and the program
calendar stay in YAML.

Migration: on the first start without an entry, `gungors: defaults:` (or the older `presets:`)
and `gungors: immich:` from YAML are imported into a new entry (secrets included). With an
entry, these YAML keys are ignored (still accepted, so a restart never fails) and a Repairs
warning asks to remove them. gungors 2.0 turns the entry's older `presets` (Configure >
Presetler) into the chain once: light `default` gives `on` its brightness and colour, `dim`
and `night` stay, a cover sun template becomes `global` 100 plus `gece` 0; the `presets` key is
kept so a rollback to 1.x still finds it.

## Default classes (gungors 3)

What a device does by default, and what it may do, comes from classes (`classes.py`,
`defaults.py`; YAML `gungors: defaults:`, else the built-in `defaults.yaml`). The developer writes the
classes; the user makes instances: fixed ones in Configure > Ev konfigürasyonu, program ones in the
program card (calendar entries, below).

```yaml
classes:
  global:
    ui: fixed                         # one instance, target all, the bottom of every stack
    fields:
      heat_preset: {default: cozy, selector: {select: {options: [warm, cozy, rest]}}}
      color_preset: {default: warm, selector: {select: {options: [warm, white]}}}
      cozy_temperature: {default: 21, selector: {number: {min: 5, max: 30, step: 0.5}}}
    defaults:
      constants:                      # inherited, never overridden
        light: {dim: {brightness_pct: 50}, full: {brightness_pct: 100}, warm: {color_temp_kelvin: 2200},
                color: "{{ fields.color_preset }}"}   # an alias: a name, or a template that gives one
        climate: {cozy: {temperature: "{{ fields.cozy_temperature }}"}, 'on': "{{ fields.heat_preset }}"}
    events:
      on_entry: {climate: 'off'}
      on_single: {light: ['full+color', 'off']}   # a list toggles / cycles; `+` combines presets
  bedroom:
    ui: program                       # offered in the program card
    base: "{{ ['global'] + (['nightlight'] if fields.nightlight else []) }}"
    fields:
      heat_preset: {default: "{{ global.heat_preset }}", selector: {select: {options: [warm, cozy, rest]}}}
      nightlight: {default: false, selector: boolean}
    defaults:
      constants: {light: {night: {rgb_color: red}}}
      variables: {light: {color: night}}   # inherited too, but a more specific class overrides it
    limits: {light: {brightness_pct: {max: dim}, rgb_color: [night]}}
    events: {on_entry: {climate: 'on'}, on_morning: null}
  nightlight:
    mixin: bedroom                    # never offered; added by a class's base
    events: {on_entry: {light: nightlamp}}
```

- `defaults` has two parts per domain. **Constants** are inherited and never overridden (a later
  class giving a name already defined is ignored, with a warning). **Variables** are inherited
  and a more specific class overrides them: the most derived class wins, and a mixin counts as
  more specific than the class it refines (3.10). When a constant and a variable of one domain
  have the same name, the variable wins. The older form (`defaults: {light: {...}}`, no
  `constants`/`variables`) still reads: all constants, an alias of a built-in name a variable.
- A name is a preset (a mapping of attributes) or an alias: a preset name, or a template that
  gives one (`color: "{{ fields.color_preset }}"`, `'on': "{{ fields.heat_preset }}"`). Aliases are
  worked out when used, so a template may read `fields` and `program` (`elapsed_hours`,
  `remaining_hours` of the program on top; far away without one or without an end): deepsleep
  makes `on` the edge preset in the first and last `deepsleep_hours` and the normal heat in
  between; its `on_after_start` and `on_before_end` events (`hours: deepsleep_hours`) say `on`
  again at the two edges. A changed value is applied by no one but an event.
- `on` and `off` are built in for every domain: light `on` turns on with the remembered state,
  climate `on` heats, cover `on` opens, `off` closes. A class may give them only as aliases
  (climate `on` = `heat_preset`, climate `off` = frost with the `frost_protection` mixin); a
  built-in name is never defined with attributes.
- An event may combine presets with `+` (`full+color`): each part is worked out first (aliases
  followed), then merged left to right, a later colour replacing an earlier one; a part `off`
  makes the whole `off`. An unknown part is a warning for that event only.
- `base`: a class, a list or a template on the class's fields. A mixin comes after the class
  that adds it (it refines it), other bases before. Fields: `default: inherit` takes the base's
  value; a default template sees `global` (the global class's field values) and `fields`, so a
  program class's field starts at the house value (`"{{ global.heat_preset }}"`); a plain value
  in a subclass fixes the field (it is not asked). Values saved under the names before 3.10
  (`heat`, `light`) count for `heat_preset` and `color_preset`.
- `coverlight` (mixin of the bedroom class) follows the sun like the night lamp: the cover is shut while
  the sun is up and ajar (`open_position`, 15 %) while it is down; the sun rising or setting moves it
  (`on_morning` / `on_evening`), the program's entry and sync apply the current one.
- `away: skip | run` (default `skip`): what Away mode does to the class's programs (see Programs):
  switch them off, or leave them running (`away: run`, e.g. watering).
- `limits`: per axis `min`/`max` or a colour list, values may name presets (`max: dim`). Any
  Home Assistant name: brightness/brightness_pct are one axis, rgb/hs/xy/color_temp_kelvin
  another. A light without colours takes a near-white colour as its nearest colour
  temperature (in its range); a colour it can't show is an error in the log.
- `events` (merged per domain, the most derived class wins, `null` disables): `on_entry` (an
  instance becomes the top of an entity's stack: its start, or the end of the one above it),
  `on_single`/`on_double`/`on_hold` (pushbuttons), `on_emergency` (five button presses on,
  off, on, off, on within 3 s each: the limits are lifted for a minute), `on_morning`/
  `on_evening` (sun.sun), `on_after_start`/`on_before_end` (with `hours`). A value is a preset,
  a list (the next one after the current) or a template.
- Fields use Home Assistant's own field schema (as in a script's `fields:`): `name`,
  `description`, `required`, `advanced`, `example`, `default` and `selector`, any Home Assistant
  selector as it is (`boolean: {}`, `time: {}`, `number`, `select: {options: [...]}`...). Other
  keys and unknown selectors are refused. A plain value instead of a mapping fixes the field.
  The fields of a class's mixins are offered in the program card too (shown once their checkbox is on).
- Preheat (`on_preheat`, the `preheat` mixin of the bedroom and livingroom classes, switched on by
  their `preheat` field): `on_preheat: {rate: °C/h, hours: longest lead (3)}` reaches the program's
  heating preset (its `on_entry` climate, or `climate: <preset>`) by its start: (target - room
  temperature) / rate before the start the preset is applied; pausing or deleting the program
  before its start returns the heating. The room temperature is the thermostat's `temperature`
  feature. `mixin:` takes a class or a list (every program class that offers it).
- `off` of a domain can be an alias (`variables: climate: {'off': frost}`): the classes above just
  say `off`, what it means is decided low. The `frost_protection` mixin of `global` (its field
  switches it on, with the `frost` constant and `frost_temperature`) makes climate `off` frost
  protection; without it `off` is a real off. `cover_insulation` (the `insulation` field, with
  `season`) is a mixin of `global` too: a fixed class can add mixins from its own fields in
  `base`, and the fields of its mixins are set in Configure with its own.
- Light is never part of `on_entry` (a program ending does not switch the light). `on_sync` is
  the explicit way: it holds what a program's devices should be (light included); each class
  gives its own difference (global: light off, climate off, covers closed, cameras on; bedroom:
  climate on, covers closed; `cover_insulation`: keepoptimal); `gungors.sync_program` (`uid`, the program card's sync button) runs it on
  every device of the running class program, over what the user did meanwhile.
- `gungors.sync` and the button `button.gungor_customizations_evi_senkronla` (the integration's
  page, Settings > Devices & services > gungors) sync the whole house: every device runs `on_sync`
  of the layer on its top (a program, else the fixed classes). `camera: 'on'` in `on_sync` is the
  only use of the `camera` domain (events only, no presets): every camera is switched on, also
  one switched off by hand; a camera without on/off (Eufy) through its device's
  `..._camera_enabled` switch.
- Baseline (the Gereksiz menu, 3.11): websocket `gungors/baseline` (`mode: global|calendar`, optional
  `entity_ids`) says for each gungors device where it should be and whether it deviates, no
  state kept. `global` reads `on_sync` of the fixed classes alone, `calendar` the layer on top
  (the open programs together, as the sync button does); nothing defined for the domain means
  `off` (cover: closed); a device in no open program is judged by the fixed classes. The
  comparison is exact (no tolerance): light off / on and its brightness, colour, colour
  temperature; climate off (frost alias counts) / heating and the target temperature; cover
  position. Each answer: `entity_id`, `mode`, `preset`, `expected` (`state` off|on|heat|position,
  values), `deviates`. Entities that are not gungors devices are not answered (their baseline is
  off). Service `gungors.apply_baseline` (`entity_id`, `mode`) brings a device to it.
- Climate `off` as an alias (frost protection) keeps the physical thermostat heating at the frost
  temperature, but the wrapper reports `hvac_mode: off` / `hvac_action: off` to Home Assistant
  (thermostat screen, automations); `is_off` (every gungors entity has it) says the same for cards.
  `climate.set_hvac_mode heat` from it brings back the remembered temperature (never the frost one,
  nor the thermostat's lowest), `off` applies the frost preset. Without the `frost_protection`
  mixin `off` is a real off; a room left at 5 °C by the alias then shows Heat until the next event
  (program, button) or the sync button.
- The climate wrapper has presets (`preset_modes`): the class presets with a temperature, except
  the one `off` is an alias of (`warm`, `cozy`, `rest`, ...); `climate.set_preset_mode` applies one.
- A field may carry `visibility: {other_field: value | [values]}`: the program card shows it only
  while the other fields have those values (`deepsleep_hours` and `deepsleep_preset` follow
  `deepsleep_heat: true`, `preheat_rate` follows `preheat: true`). The field's saved value is kept
  while hidden.
- Home Assistant drops empty mappings from package YAML, so `selector: {boolean: {}}` arrives as
  `{}` and the classes are refused: write `selector: boolean` (or `time`).
- The stack of an entity: the fixed instances, then the active programs by start. Its top
  gives the presets, limits and events. A device has one memory for its whole life (light:
  brightness and colour; climate: the temperature), carried from layer to layer. Per axis the
  order is: limit, then the event that set it (`on_entry` and the other engine events replace
  the axes their preset sets and leave the other axes to the user), then the user's choice, then
  the defaults of the layer (the `color` constant for a colour). `on_sync` is a hard reset: it
  clears the user's choice. Only the user teaches the memory: the device's reports of our own
  requests (events, corrections, a motion sensor) and what a device reports when it comes back
  from `unavailable` (a bulb's power-on white) are not choices. Moving to another layer
  re-translates the preset names with the new layer's values and applies nothing; only an event
  applies values, or the end or change of a limit, which brings the device back to the user's
  selection. A light that is turned on without a colour (a motion sensor, `light.turn_on`) gets
  the user's colour, else the layer's default colour, never the bulb's own. An engine event on
  a light that is off only remembers its axes; the next turn-on uses them.
- Entry options: `defaults` (the classes YAML; an older chain is replaced by the built-in
  classes and kept in `defaults_2x`), `fields` (`{"": {house fields}, "global": {...}}`).
  Websocket `gungors/classes`: the house fields, the fixed classes' fields and the program
  classes with the fields they ask (a `preset` selector as a select of the class's presets).
- `cover_insulation` has the field `season` (`winter`: open by day, closed at night; `summer`:
  the other way round), set in Configure > Alanlar; a change moves the covers at once.
- Entity attributes: `preset` (the selected one), `presets` (their values now), `layer` (the
  top layer: `fixed:<class>`, `program:<uid>`, `rules:<uid>`).

## Pushbuttons

`event: - platform: gungors` mirrors a button device's own event entity (Zigbee2MQTT
`event.<device>_action`, enabled with Z2M's Home Assistant option for event entities) and acts
on its presses (`event.py`, `features/button.py` are the full reference):

```yaml
event:
  - platform: gungors
    name: bebek
    target: {area_id: bebek}        # optional: the device's area otherwise
    keys: 3                         # keys on the device
    door: right                     # side of the door it is on; leave out where there is none
    features:
      - buttons:
          - light                   # near the door: 3_*
          - cover                   # far: 1_*
          - climate                 # middle single: 2_single
          - program: "Bebek uyku"   # middle double: 2_double
          - custom: {action: switch.toggle, target: {entity_id: switch.x}}  # middle hold
          - light: {button: 2, target: {area_id: araba}}   # own key and target
      - link: event.bebek_pushbutton_action
```

- Location rule: near the door = `light` (all three gestures), farthest = `cover` (all three),
  middle key of a three-key device = `climate` single, `program` double, `custom` hold. Moes key 1
  is the leftmost: `door: left` makes 1 near, `right` makes the last key near. A one-key device
  has only near; a two-key device has no middle, so climate / program / custom need a `button`;
  without `door` every function needs one. Each function takes optional `button` (its key) and
  `target` (else the wrapper's, else the device's area). A function the rule cannot place, a key
  the device lacks or a slot taken twice is a config error. The old `{<button>: <function>}`
  form still reads.
- Slots are `<button>_<gesture>` (`single`, `double`, `hold`; a one-button model's are button
  1's). The `custom` feature (`{<slot>: {action, target, data}}`) takes any slot left free.
  A `light` or `cover` gesture set to null leaves its slot free for a `custom` on the same key:
  `- light: {button: 1, hold: null}` and `- custom: {button: 1, action: script.turn_on, ...}`.
- Each gesture is first the targets' class event (`on_single`, `on_double`, `on_hold`, one
  decision for the whole target from its first lit entity); when the class does not define it,
  or the button names a preset (`single:`, `double:`, `hold:`), the old function below runs.
  Built in: light single `on`/`off`, double `dim`/`on` (`on` goes back to the state before
  `dim`), hold `warm`/`white`; climate single `on`/`off`; cover single `open`, double `closed`,
  hold the floor (old function). A press while a cover moves stops it.
- `light` (old function): single `off` / `on`; double `dim`; hold `night`, with their
  remembered state plus the gesture's axis. Five single presses on, off, on, off, on, each
  within 3 s, run the class's `on_emergency` (else full white) past the limits for a minute.
- `climate`: toggles `off` / `heat` (one blink: green on, blue off; red when a program keeps the
  heating on). `program` (a program name, or a list): the press is the program's switch: one
  that is on turns off, else a paused timing goes on or the first program starts (two blinks).
- `cover`: single open, double close (physical: through an open window), a press while it moves stops it; hold closes the whole
  floor with a backup scene, or restores it.
- A press a program still changed (an `off` a brightness floor keeps on) blinks the lights twice
  in red.
- `relay: {1: switch.yemek_1}` (wall switches whose key LEDs are wired to relays without a load):
  the relay is on while the key's function is on (`light` a target light on, `climate` not off,
  `cover` not closed, `program` running, `custom` a target `on`). It is written only when it
  differs (a press does not switch it; a relay switched by hand goes back), synced at startup and
  reload, left alone while the targets or the relay are unavailable, and waits while a target
  light blinks. The relay is claimed. Attribute `relays`: `{key: {entity_id, on}}`. A key the
  device lacks or a key without a function is a config error.

Tests: `pip install pytest-homeassistant-custom-component`, then `pytest`.

## Programs

**Since 3.19 a program is YAML** (`programs_yaml.py`), and `calendar.program` is read-only:
the calendar shows the entries made from the programs, a user cannot create, change or delete
one in it (`gungors.save_program` / `gungors.delete_program` do). The program, one text:

```yaml
name: Kaan uyku
class: bedroom
target: {area_id: bebek}
fields: {heat_preset: cozy, coverlight: true}
when:
  - {start: kaan_sleep_time, end: wakeup_time}            # every day
  - {start: "13:00", end: "15:00", days: [mon, wed]}      # on these weekdays
```

- `when` elements: a timing (`start`, `end`: a clock time, `sunrise` / `sunset` or a house time
  field, with an optional offset; `days`: `mon`..`sun`, every day without). `when` may be empty or
  missing: the program then only runs when its switch is turned on. (`- on_demand: 3h`, gone in
  4.0, is read and dropped.) A body may also be a rules program (`light:`, `climate:`, `cover:`).
- `gungors.save_program` (`yaml`, optional `uid` of the program to change; answers `{uid}`) makes the
  program and its calendar entries (one per timing); an edit keeps the entries' uids, so pauses
  and pins stay. `gungors.delete_program` (`uid`: its uid or its name). Websocket
  `gungors/program_defs` lists the programs as YAML with `on` (their switch); `gungors/program_parse` (`yaml`) turns one into the card's form fields
  (`name`, `class`, `target`, `fields`, `when`, `form`: false when it has a body the form can't show);
  `gungors/programs` still lists the calendar entries.
- Saving an edit of a program applies it at once: a running timing syncs its devices (`on_sync`, as `gungors.sync_program`), so a thermostat moved by hand or left on an older preset follows the new fields. Old field names (`heat`, `light`) are rewritten to the current ones (`heat_preset`, `color_preset`) when a program is read or saved.
- A name is unique; the entries of a class program share it.
- Stores before 3.19 are converted on the first start: class entries with one name (before ` · `) are one
  program (the weekly timings in `days`), on-demand entries join them, an entry that has no YAML
  form (one-off, an odd repeat) stays an entry in the store, the old store is kept as
  `gungors.program.entries`. Entries the integration keeps itself (runs, those leftovers) are
  not part of any program.


`calendar.program` (`calendar: - platform: gungors`, see `calendar.py`) holds the programs.
Each entry is a time window (it may repeat) whose description is the program, in YAML.

Since 3.0 an entry is best an instance of a program class (above):

```yaml
class: bedroom
target: {area_id: yatak}
fields: {heat: cozy, nightlight: false}   # only the fields the class asks
start: parents_sleep_time+1h              # optional: sunrise/sunset or a house time field
end: wakeup_time
```

The class must be `ui: program`, the fields must be ones it asks, a time field must exist.
Several class entries with the same name (case and accents ignored; a title after " · " is
left out: "Salon · mamadag" is a timing of "Salon") are one instance at
several times (a weekday and a weekend entry): saving one gives the others its class, target and
fields (each keeps its own times and start / end), and overlapping or back-to-back timings are
one layer (`on_entry` runs once).

The older form (rules programs) still works: limits grouped by domain, then by axis (format
5, gungors 2.0); it is a layer of the class below it:

```yaml
target: {area_id: bebek}         # or [Salon, light.melike]: area ids/names, entity ids
light:
  brightness_pct: {max: 30}      # min and/or max; a fixed value is min = max
  rgb_color: [red]               # a choice of colours (names or [r, g, b])
  enforced_presets: [dim]        # optional: keep the light at these presets
climate:
  temperature: {min: 23}
cover:
  current_position: {max: 15}
```

- `target`: area ids or names and entity ids (entities with the `program` feature). Areas
  are resolved again at every start.
- `start`, `end` (optional): the start or end relative to the sun instead of the entry's own
  time: `sunrise` or `sunset` with an optional offset (`sunset-30m`, `sunrise+2h`,
  `sunrise+1h30m`). Every occurrence of a repeating entry takes its own day's sun. A sun end
  that falls before the start is the next day's (`22:00` -> `end: sunrise` runs through the
  night); an occurrence whose sun start comes at or after its fixed end is left out. The
  entry's stored time then only marks the day; the calendar, conflicts and the card all use
  the real times.
- Axes: light `brightness_pct`, `rgb_color`, `color_temp_kelvin`; climate `temperature`;
  cover `current_position`. A program sets no values: it clamps every preset of the chain
  (`min` lifts `off`, `max` lowers `on`; a colour goes to the nearest of the list) and every
  request. A light brightness `min` above 0 or any climate temperature `min` makes the device
  impossible to turn off (`off` is then on / heating at the `min`). `enforced_presets` (light
  `off`/`on`/`dim`/`night`/`warm`, climate `off`/`heat`, cover `savecost`) keeps the domain at those
  presets (`[dim, night]` both axes; `on` can't go with `dim`, `night` or `warm`).
- Older entries (format 4) are read and written again once: `eq` or a plain number -> min =
  max, an exact colour -> a list of one, light `state: "off"` -> `enforced_presets: [off]`,
  climate `state` -> `enforced_presets`, light `state: "on"`, `on_start`, `set` and `allow`
  are dropped (logged). The store as it was stays in `.storage/gungors.program.format4`.
- While active: a user's request (dashboard, app, a script they run) outside the limits is
  brought to the nearest allowed value and a browser_mod popup on their browsers says so, with
  "Yine de uygula" (`gungors.program_allow`, target the entity): that suspends the programs
  for this entity for one minute and applies the request as given. Automations are clamped
  silently; wall switches and dials are brought back. When a suspension ends the selected
  preset runs again. Suspensions are forgotten over a restart.
- An entry that two programs can't both hold on an entity while they overlap (limits that
  don't meet, colour lists without a common colour, different enforced presets, `off`
  enforced against a floor) is refused with an error (also from Home Assistant's calendar
  dialog), as is an unreadable one.
- The calendar's older `defaults:` option is ignored (a warning); its `defaults` attribute
  shows the chain in use as text.

- `gungors.pause_program` / `gungors.resume_program` (target `calendar.program`, field
  `uid`): a paused running occurrence counts as ended (its limits lift, the selected presets
  run again) until it is resumed, which applies it again as at a start, or until it ends. The
  calendar's `paused` attribute lists the paused entries' uids.
- Every program can be started and stopped by hand (4.0; there is no timeless or on-demand
  program any more). `gungors.start_program` (`uid` or the name, optional `duration`, 3 h when
  not given; optional `start`, now when not given or past) is the program's switch turned on: a
  paused occurrence of its own timing goes on, a running one is left as it is, else it adds a
  run: a one-off calendar entry from `start` whose description carries `run: <uid>`
  (`timeless:` before 4.0). `gungors.stop_program` is the switch turned off: it ends the run now
  (or cancels one waiting to start) and pauses a running timing of the program until its own end.
  A stop, the run's end or deleting the program removes the run's entry, so a program has at
  most one run entry, while it runs or waits; starting a waiting one replaces it. A change to
  the program applies to its running run at once.
  Runs are not checked for conflicts on saving: while a run is active it pauses every
  running rules entry it conflicts with (a shared entity and an attribute both can't hold), also
  one that starts later, and resumes them when it ends or is paused; the newest run wins
  over an older one the same way. An entry the user pauses meanwhile stays paused; one the
  user resumes is not paused again (it then keeps the entity as the earlier one).
- Away (Home/Away): the switch `switch.gungor_customizations_tatil_modu` (on = away; also
  `gungors.hold_programs` / `gungors.resume_programs`, which are the same without the house sync).
  The calendar itself never stops. While away the calendar starts no program whose class says
  `away: skip` (the class key; the default, also for rules programs): a running one ends at once,
  a run stops. A class with `away: run` (watering, covers) keeps running. A run started by hand
  while away goes on. Coming home, a program inside its window starts at once, a missed start
  included; runs are not restarted. The switch then syncs the house (`on_sync` of the layer on
  each device's top). The state is stored (calendar attribute `on_hold`); nothing else is, a
  program has no persistent "off".
- Every program is a switch (4.0, replaces the selects): `switch.gungor_customizations_<name>`
  (the program's name). On = the program runs: its calendar timing or a run started by hand.
  Turning it on is `gungors.start_program`, turning it off `gungors.stop_program` (see above);
  the calendar turns it on and off at the `when` times. Attributes `program_state`,
  `program_uids`, `away`. The old selects (`timed_*`, `timeless_*`) are removed at the first
  start; the stores' `disabled`, `rearm`, `no_resume` and `od` entries are ignored (the run
  entries of a program with an on-demand element are renamed to the program's uid).
- One program per room, the calendar first: a running timed class program on a device that a
  run also holds ends the run the moment they meet (a run cannot be started meanwhile:
  `gungors.start_program` refuses with an error), whichever started first. A run ends the moment a
  timing of its own program starts (the switch stays on).
- Preheat: a thermostat with `- program: {preheat: {rate: 1.5}}` (°C per hour; `max`
  how early at most, 3 h when not given) is at a program's temperature `min` by the
  program's start. (target - room temperature) / rate before the
  start the program's temperature rule applies as if it had started: requests are brought
  to it like any rule, and it goes before the temperature rules of programs running then.
  Once open the window stays open until the start (also over a restart); pausing the
  program (`gungors.pause_program` works on it then, the pause lasts until its end) or
  deleting it closes it and the heating returns as at a program's end. Programs with
  `climate: preheat: false` and runs are not preheated for. The thermostat's
  `preheat` attribute is the plan (`target`, `at`, `start`, `rate`, `active`),
  `preheat_last` the latest outcome (`reached`, `late_min`); the calendar's `preheating`
  attribute lists the programs being preheated for, and in `gungors/programs` such a
  program has state `preheating` and `preheat: {start, active}`.
- `gungors.pin_program` (`uid`, `pinned: false` to unpin) pins an entry or a program
  for everyone; the program card lists the pinned ones first. The calendar's
  `pinned` attribute lists their uids (so a change updates its state).
- Websocket `gungors/programs`: every entry (a series once) and every program without timings
  with `state` (`running`, `paused`, `scheduled`, `preheating`, `done`, `idle`, `invalid`), the
  current or next `start`/`end`, `all_day`, `pinned`, `preheat`, `paused_by` (the program whose run
  paused it), `timings` (false for a program without timings: its row is `idle` or its run) and
  `run` (the uid of the program's run entry, else null; for pause/resume). `program_uid`, and `run_state` / `run_start` / `run_end` when the program runs by hand (a run
  is what the program does now; the switch attribute `program_state` follows it). A run waiting to start
  is `scheduled` with its `start`/`end`.

`rules.py` (format, conflicts), `program.py` (the manager) and `features/program.py`
(enforcement) are the full reference.

## Immich rules and the Foto view

`immich_ui.py` (gungors 4.3.0) serves the `gungors-immich-card` of ha-dashboards and runs the rules'
own checks. Rules live in `gungors/immich_rules.yaml` of the HA config folder (ha-configs
`gungors/immich_rules.yaml`, read on every use; its header documents every key). Since 4.9.0 every rule
derives from the file's `defaults:` (the common base; `{rule}` and `{name}` in its strings) and writes
only what differs. Per rule: `name`, `description`, `icon` (tile), `settings` (HA field schema like the
class fields: `name`, `description`, `default`, `selector`, `on_save`; asked in Configure > Services >
Immich, one closed section per rule under Users, in file order; saved under the entry's
`immich_rules`), `run` (below) and `dashboard`, the rule's page on the Foto tab: left out = the
default dashboard, `dashboard: null` = no tile or page (the `trip` rule: its settings `distance_km` and
`advanced` are the old `trips:` section). Dashboard keys: `title`, `explanation`, `photos` (one of
`tag`, `album`, `trips: true` = one list per trip album), `progress: {of: [tags]}` (null = none) and
`buttons` (`id`, `text`, `icon`, `style` primary / success / danger / plain, `confirm`, `action`:
`remove_tag`, `add_tag`, `trash: true` = Immich trash, restorable, or `trash: <setting slug>` lets a rule
setting choose `trash` or `delete` (permanent, `force`); a button without `action` is disabled).
`run.videos: true` (4.7.0) also decides videos from the multi-frame scan record (`faces` > 0 -> `found`,
0 -> `missing`; an unscanned video is left alone; the rules run again when the scan finishes).
`run`: `check: face`, `found`
and `missing` tags. `run` is applied by every gungors Immich run (after an upload through the Immich
workflow, on `button.immich_sync` and on the timer) to every image of each user that has neither tag
yet, once Immich's face detection queue is empty (a face = `GET /faces`, else a person or unassigned face on the asset); an image tagged `missing` is checked again on every run and moves to `found` when a face shows up; videos are not checked. Tags are written with the
owner's key (`PUT /tags`, `PUT /tags/assets`); the tag search uses `tagIds` (deprecated in Immich 3.2).
Websocket `gungors/immich_rules`, `immich_items` (`rule`, `list`), `immich_count` (`rule`: listed and
total), `immich_action` (`rule`, `button`, `asset`), `immich_asset` (`asset`, optional `rule`); media at
`/api/gungors/immich/<asset id>/thumbnail|video` (signed path, the Immich keys stay in HA).

Face page session (4.27.0, `run.recognize.committed`): the queue comes from Immich's face data and the
video scan, never from name tags. A name chip writes / removes `<person_tag><name>` on that one photo at
once (`immich_person`); `immich_visit` stores where the page stands and which photos were looked at
(store `face_sessions`); Save (`immich_commit`) puts the looked-at photos into the person albums and
adds `committed` in bulk (answer `written` / `failed` / `total`; failed ones stay in the session);
only `committed` takes a photo off the queue. Cancel (`immich_cancel`) forgets the session and touches
no tag. Sync only ever adds tags.

## Immich albums

Immich settings (Configure > Servisler > Immich; before 1.20.0 `gungors: immich:` in YAML,
`immich.py`, shown here in the stored shape) fill Immich albums
through the Immich API, with one API key per Immich user (faces and photos are per user):

- People: every photo or video with a named person (`people: {Kaan: Kaan}`, the name as given in
  Immich, in each user's library) goes to that person's album, owned by `owner` and shared with
  the other users as editors.
- Trips: per user, a trip starts at the first photo farther than `distance_km` from `zone.home`
  and ends at the next photo taken at home; days without photos in between do not matter, up
  to `max_gap_days` (10 calendar days; few photos at home carry GPS).
  Camera photos without GPS taken during it belong to it. Trips less than `max_gap_days` apart
  are one trip (also of different users), unless a user of the later one came home in between.
  A trip with fewer than `min_assets` (3) photos is no trip. Countries match by name
  (`The Netherlands` = `netherlands`, `Türkiye` = `turkey`). Album name: every place in visit
  order + the start year, ascii lowercase: the `detail` field (state or city) for the countries
  listed there (Turkey: il, Netherlands: city), else the country's Turkish name (built in,
  `names:` over it): `ankara_samsun_2024`, `ispanya_2025`. A trip in more than one country
  (`home_country`, default `netherlands`, not counted) is named by its countries
  (`ispanya_fransa_almanya_2023`); a place or country with less than `name_min_share` (0.1) of
  the photos or a country with fewer than `name_min_photos` (2) photos (a stopover) is left out of the name; `_2` on a clash. `min_days: {netherlands: 2}`: a trip mostly
  in that country that spans fewer calendar days is not a trip. A trip's album opens with its
  first photo and is renamed once at its end if the name changed and nobody renamed it.
- The old faceless rule (`faceless:`, 1.25.0-4.4.0) is gone since 4.5.0: the `face` rule of `immich_rules.yaml` replaces it. A stored `faceless:` is ignored.
- Faces in videos (`videos:` with `ml_url`, since 4.6.0 the settings are the `video_*` settings of the `face` rule (ML address, interval, frames) and of the `recognize` rule (`scores`: per person min/max), Configure > Services > Immich, the rule sections (before: its own "Videolarda yüz" section; stored values show there until saved); `video_faces.py`):
  Immich looks for faces on one preview frame of a video, so a video without the person in that
  frame never reaches the person album. gungors takes up to `frames` (10) frames per video, one
  every `every` (3) seconds or spread evenly (ffmpeg in HA, `nice -n 19`, one thread), sends them
  to Immich's machine-learning server (`/predict`, the same `buffalo_l` face model; ha-configs
  `immich-ml` host, LAN only) and compares every face with reference faces of each person: up to
  `ref_per_month` (3) per month from the person's photos (the face Immich assigned, matched by
  box), `REFS_PER_RUN` (12) made per run, videos wait until all are made. A video's score is the
  best cosine similarity against the references within `ref_days` (120) of its date (all of them
  when none is that close). Per person (`videos: scores: {Kaan: {min, max}}`, default from `match`/`maybe`): score >= max ->
  the person album; min..max -> unsure: tagged `rule/recognize/candidate` for the "Yüz tanıma" page
  (no `_aday` album since 4.10.0); under min: not the person. The scan runs in the background, apart from the album runs, until
  no video is left (no per-run limit; started by every run, so also at every HA or gungors
  start), newest first, albums updated every `VIDEO_BATCH` (10) videos, a pause between
  model calls; each video is scanned once (score in `.storage`), videos Immich already found for
  every person, hidden motion-photo parts, Partou uploads and files over `max_mb` (500) are left
  out, a video failing `VIDEO_TRIES` (3) times too.  `sensor.immich_processing` `videos`: `referans`, `bekleyen`, `taranan`, `yüzsüz`, `eşleşen`, `aday`,
  `skorlar` (videos per 0.1 score bucket and person), `hata`. `sensor.immich_video_queue` ("Immich video kuyruğu"): videos waiting (live, after each
  video), attributes `taranan`, `taranıyor`, `eşleşen`, `aday`. `sensor.immich_photo_queue` ("Immich fotoğraf
  kuyruğu"): jobs in Immich's own photo pipeline (metadata, thumbnails, face detection and
  recognition; per queue in the attributes), polled every minute: a new photo reaches the person
  albums after these. `sensor.immich_processing` is `çalışıyor` during a run.
- There is no mode switch (`select.immich` was removed in 3.13.0): the rules always write, `Deneme` is gone. `sensor.immich_processing` ("Immich işleme"; `sensor.immich` before 1.34.0, renamed in place) (`çalışıyor` / `tamam` / `hata`) carries the last run: new assets
  per person album, the trips (name, dates, assets, new ones), the rule counts, the error.
  A run every `scan_interval` (600 s; `0`: no timer), on
  `button.immich_sync`, on `gungors.immich_run` and, with `on_upload`, after uploads.
- `gungors.immich_detect_faces` (4.5.1): starts Immich's face detection job for assets it has not looked at ("Missing"); needs an admin key; returns `started` or the refusal per user.
- Run on upload (`on_upload: true`, Configure > Immich > Genel "Yeni fotoğraf yüklenince
  çalış"): gungors registers an HA webhook (local only, id in `.storage`) and, with each
  user's API key, creates or updates a workflow named `gungors` in that user's Immich account
  (Immich workflows are per owner): trigger `AssetMetadataExtraction` (after EXIF, so trips
  have GPS), one step `immich-plugin-core#webhook` that POSTs to the webhook at HA's internal
  URL. A webhook call starts one wait (further calls join it; no fixed delay). Immich's workflow
  triggers fire before face recognition, so gungors checks the `metadataExtraction`,
  `thumbnailGeneration`, `faceDetection` and `facialRecognition` queues every `QUEUE_POLL` (5 s)
  and runs as soon as they are empty on two checks in a row (at most 30 min; 10 min when the
  queues are not readable). An upload that arrives during the run starts another round. The wait
  shows on `sensor.immich_processing` `upload` and on `sensor.immich_photo_queue`: `kuyruk`
  (bekleniyor / dolu / boş / okunamadı). The video scan (`sensor.immich_video_queue`) runs after the
  run and re-runs the rules when it is done, so the face page queue includes its result. A face Immich recognises later
  (deferred faces, a manual assignment) is picked up by the next run: the person rule searches
  all assets of the person every run. The timer keeps running (missed
  calls); with `on_upload` an hour is enough. Turning it off disables the workflows. The API
  keys need `workflow.read`, `workflow.create` and `workflow.update`; a refusal shows per user
  on `sensor.immich_processing` `upload` (`durum`, `workflow`, `adres`, `son_yükleme`, `yeni`: calls
  before the last run). Partou stays on its daily time.
- `share_albums: true`: every album a user owns (also ones made by hand or by the phone app) is
  shared with the other users as editors; the old faceless albums stay private.
- Each asset is added to an album once (`.storage/gungors.immich`): one removed by hand stays out;
- Partou (`partou:` with `username`, `password`, optional `albums: {Kaan: kaan_partou}`, `after:
  "18:00"`, `partou.py`): once a day after `after` (local) and on `gungors.immich_run` /
  `button.immich_sync`, the photos and videos of each child's album in the Partou parent portal
  (full size, 2400 px) are uploaded to the `owner`'s library, each Partou item once
  (`.storage`), with the EXIF capture time (videos: the portal's day at noon) and into monthly
  albums `kaan_partou_mart_2026`. This always writes.
  The uploads stay out of the person and trip rules. `sensor.immich_processing` `partou`: per
  child `toplam`, `yeni`, `albümler`, or `hata`.

## Budget Thuis

`budget_thuis.py` reads the daily usage of the current month from the (unofficial) API of the
Budget Thuis app: login with the app's OAuth2 PKCE flow (client `mobile`, no secret): authorize
-> `/inloglink-aanvragen` mails a link -> the link (read from the mailbox, or pasted) is followed
(also a self-posting confirm page) to `budgetthuis://login_success?code=` -> `/connect/token`.
Mail reading: IMAP over SSL on the address's server (`imap.gmail.com` for Gmail, else
`imap.<domain>`), the address and its app password, INBOX, mails `FROM "budget"` sent
after the request (the used login mail goes to the trash: Gmail's Trash label, else deleted); the link is the "Direct inloggen" URL
(`mijn.budgetthuis.nl/autologin/<strategy>/?token=&email=`), else a URL that says
`inloglink`/`login`/`token` (the hosts are logged when none matches). That link starts the
website's login (client `onlineReact`), so its `token`, `email` and `strategy` are sent to
`/connect/authorize` with the app's client and PKCE challenge instead. Login errors are
logged at warning level. Only the refresh token
is kept (entry options at login, then `.storage/gungors.budget_thuis` as it rotates); a refused
one logs in again by mail when the app password is stored (at most every 6 h), otherwise, or
when that fails, sets `status: hata`, `error: yeniden giriş gerekli`; contracts via
`/home/v1/contactPerson` and `/energy/v2/customer/productPicker` (refused for the whole list: per relation, then
`api.budgetthuis.nl/energy/v1/contractees/<Klantnummer>/contracts` with each number from contactPerson; a
refusal of every relation, the token claims and contactPerson field names are logged; the usual
refusal of the Mobile relation only at debug level), usage via
`/energy/v1/contract/<id>/usagecosts/details?PeriodDuration=Day`, summed over all contracts.
Every `usage*` block of a day with a `rawUsage` counts: electricity consumption, electricity
production, gas. The field names of the first run are logged at info level.

Sensors (from the config entry, unavailable while not configured), the month so far,
`total_increasing` (0 again at a new month), so the Energy dashboard takes them:

| Entity | Unit |
| --- | --- |
| `sensor.budget_thuis_elektrik` | kWh |
| `sensor.budget_thuis_gaz` | m³ |
| `sensor.budget_thuis_teruglevering` | kWh |

Attributes: `last_day` and `last_day_value` (the newest day with a reading; readings lag a day
or two), `month_start`, `last_run`, `status` (`tamam` / `hata`), `error`.

## Media player (TV)

One `media_player` wrapper for a TV that is reached through several integrations. It keeps no
state of its own: it mirrors the originals and sends each command to the first available one
that can do it (ha-configs `gungors/packages/media_player.yaml`). The module docstring of
`features/link_media_player.py` has the measurements behind the choices.

| Role | Original (example) | Used for |
| --- | --- | --- |
| `remote` | Android TV Remote | on/off state (2 s), power, volume, mute, transport |
| `keys` | its `remote.*` entity | D-pad keys of the YouTube profile pick (optional, else adb) |
| `adb` | Android TV (ADB) | starting apps (`apps`: name -> package), screenshot, explicit sleep/wake keys |
| `tv` | Philips TV (`philips_js`) | HDMI / Watch TV sources only (it says "on" ~25 s late) |
| `cast` | Cast (Spotify) | volume level, play_media, now playing |
| `wake`, `wake_address` | MAC, the TV's IP | Wake-on-LAN straight to the TV |
| `foreground` | `sensor.tv_foreground_app` | the app in front (the adb entity reports the launcher whatever runs) |

- State: `on`/`off` from the remote (else adb, else the Philips entity if it is all there is);
  originals that are `unavailable` (the TV is off the network) mean off. Never `unavailable`.
- Off: the remote's `turn_off`, else adb `KEYCODE_SLEEP`. Nothing is sent to a TV that is off
  (the Philips standby key and the remote's power key are toggles) and a running turn on is cancelled.
- On: returns at once and shows `on`. The remote's `turn_on` (adb `KEYCODE_WAKEUP` without it);
  a TV that left the network (about 20 s after it was turned off) first gets magic packets sent to
  `wake_address` and broadcast. Needs the `wake_on_lan` integration. A failure is a persistent
  notification.
- Source: inputs go to the Philips entity, apps start through adb. While the TV is off, or its
  entity is not ready yet, the TV is turned on first and the source chosen when ready; the call
  returns at once.
- The wrapper is a device of Gungor Customizations (Settings > Devices & services > gungors).
  Its settings are in Configure > "TV: YouTube profilleri": a list of the profiles on YouTube's
  "Who's watching?" screen in screen order (first row = first profile), each with its HA `person`,
  and one row can be the default. Choosing the YouTube source from a dashboard picks the caller's
  profile (the HA user -> `person` -> row); with no known user the default row is used, with no
  default nothing is pressed. The screen is recognised from a screenshot (red YouTube logo, dark
  corners), so nothing is pressed when YouTube opens straight on a profile.

## Wrappers drive hidden originals

Every gungors entity drives an original device entity, which is hidden in Home Assistant:
dashboards and automations use the wrapper (`cover.sercan`, `climate.<room>`),
never the original (`cover.sercan_blind`, `climate.<room>_climate`). The wrapper-to-original
pairs are the `link` values in ha-configs `gungors/packages/cover.yaml`, `gungors/packages/climate.yaml` and
`gungors/packages/light.yaml`.

## Naming

Wrappers and the physical devices they drive follow one convention, in every repository
(ha-configs packages, dashboards, cards, Blender page ids map to these entity ids):

| Kind | Entity id | YAML `name` | Example |
|---|---|---|---|
| Wrapper | `<domain>.<room>[_<role>]` | `<room>[_<role>]` | `light.salon`, `climate.salon`, `cover.yatak_window`, `event.yemek` |
| Physical | `<domain>.phys_<room>[<role>]_<domain>` | (named in Zigbee2MQTT) | `light.phys_salon_light`, `cover.phys_yatakwindow_cover` |

- A wrapper's id never repeats its domain: `light.araba`, not `light.araba_light`. Wrappers have
  no device, so `light.sercan`, `cover.sercan`, `climate.sercan` and `event.sercan` do not clash.
  Pushbuttons are `event.<room>` whatever the hardware (Moes, ESPHome switchbutton); the device
  type shows on the physical side.
- A physical id keeps the domain suffix: a room's lamp and TRV are two Zigbee devices, and
  device names must differ. Rename physical devices in Zigbee2MQTT, never only in Home Assistant
  (ha-configs README, "Naming physical devices").
- A wrapper's friendly name is set in the Home Assistant entity registry, readable Turkish
  (`Salon ışığı`, `Yatak kapı perdesi`, `Salon termostatı`, `Yemek butonu`), not in YAML.
- `unique_id` is permanent: keep it when a wrapper is renamed (older ones still carry the old
  name, e.g. `unique_id: araba_light`). Rename the entity id in the registry
  (`ha_set_entity(new_entity_id=..., name=...)`), then change the YAML `name` and every
  reference in ha-configs in the same change. Since 1.16.2 a registry rename keeps the
  wrapper's state and claims; claims are keyed by `<domain>.<name>`.

## Related repositories

- **ha-configs**: the YAML that configures these platforms (`gungors/packages/<domain>.yaml`).
  Naming rule for the physical devices behind the wrappers:
  https://github.com/gungorser/ha-configs#naming-physical-devices
- **ha-floorplan / ha-dashboards**: the 3D floor view shows the wrapper entities.

## Releasing

Bump `version` in `custom_components/gungors/manifest.json`, commit, publish a GitHub release
(`vX.Y.Z`), update it in HACS and restart Home Assistant.

Claude: no agent; the main session works here following [CLAUDE.md](CLAUDE.md) (rules, release checklist).

## Icon set

The integration serves `/gungors_static/gungors-icons.js` and loads it in every frontend, which registers the
`gungors` icon set. `icon: gungors:logo` (e.g. a dashboard in `lovelace:`) shows the Gungors logo (house + G) as a
one-colour icon in the theme colour.

### Face recognition rule (4.10.0)

The `recognize` rule ("Yüz tanıma", `run: {recognize: {candidate, done, manual}}`) keeps the tag
`rule/recognize/candidate` on: scanned videos inside a person's score band (min <= score < max) and
images the `face` rule left `rule/face/manual`; ones tagged `done` are skipped. Its page
(`dashboard: people: true`) shows the configured `people` (Configure > Immich) as chips next to the
photo; a button with `action: assign_people: true` puts the photo into each picked person's album
(Immich gets no faces) and `remove_tag`/`add_tag` may be lists. Button ids must not be `yes`/`no`
(YAML reads them as booleans): the file uses `accept` / `reject` (Evet / Hayır; reject = `trash:
delete_mode`). Websocket `gungors/immich_action` takes `people: [names]`; `gungors/immich_rules` lists
`people` of a rule page.

Since 4.11.0 the people list is a setting of the recognition rule (`settings: people`, an object
selector with rows name / album / min / max in Configure > Services > Immich > Yüz tanıma); it
replaces the old "Kişi albümleri" section and feeds `people:` and `videos: scores:`. Stored people
start as rows (a second spelling of a name, `kaan` next to `Kaan`, is left out).

Video strip (4.12.0): a dashboard with `scrubber: strip` (the recognition page) shows a row of 8
frames below the video instead of the position bar (tap = jump, the playing frame is outlined) and no
sound controls; `scrubber: bar` (default) is the old player bar. The frames are made on first use
(ffmpeg on the downloaded original, up to 500 MB) and kept in `.storage/gungors_strips` (the newest
300 videos). Websocket `gungors/immich_strip` (`asset` -> `times`), media `.../<id>/frame<i>`. Every
video page shows the Immich thumbnail as poster before play.

Face tags (4.12.1): `rule/face/ok` = Immich found a face; `rule/face/manual` = none found, waiting for the
user's decision (the face page lists these); Sakla moves it to `rule/face/manual_ok` (`run: kept:`, never
checked again). The recognition rule reads `manual_ok` (its `manual:` key), not `manual`, plus videos in a
person's score band; its Evet only adds `rule/recognize/ok` and the person albums.

Recognized people (4.13.0): an Evet on the recognition page also records the picked people in gungors'
own store (`.storage/gungors.immich`, `recognized: {asset: {people, u, at}}`; Immich gets no faces),
besides the person albums and the `rule/recognize/ok` tag. The run summary shows `kayıtlı` (records).

Sync (4.14.0): `button.immich_sync`, `gungors.immich_run` and "sync now" after saving the form run
`async_sync`: Immich face detection (`Missing`, an admin key) and the video scan start together, the
run (rules, albums) follows when Immich's face queue and the scan are idle (up to 6 h, then the summary
says `sync: kısmi`). `sensor.immich_processing` stays `çalışıyor` with the stage in `summary.sync.aşama`.
The upload hook is unchanged: Immich detects by itself, gungors runs after the queues are empty.

Face result in tags, delete icon, person tags (4.16.0; 4.15.0 used a gungors store, removed again):
`run: {check: face, missing: rule/face/manual, answered: [rule/face/ok, rule/face/nok], videos: true}`.
Three states travel with the photo as tags: `manual` (no face found, waits for the user) and the final
`ok` (user: there is a face) / `nok` (user: none). A face found by Immich gets no tag; a `manual` item
that gains a face loses its tag. Answered items are skipped. Every page has a delete icon at the top right
(`dashboard: delete: {confirm}`; `delete: null` = none), going by the rule's `delete_mode` (default
trash). The recognition rule is `face_recognition` (before: `recognize`; saved settings carry over): its
source is `rule/face/ok` plus the video score band, and each person found (Evet, or a video over the max
score) gets the tag `rule/face_recognition/<name, lowercase>`; Hayır tags `.../none`. A button with
`needs_people: true` stays disabled until a person is picked.

Sources (4.18.0): `sources:` in `gungors/immich_rules.yaml` (next to `rules:`) lists what brings photos and videos
INTO Immich from outside; `partou` is the first (name, description, icon, `settings` like a rule's). Each source
has its own section `source_<id>` in Configure > Services > Immich; the values stay under the entry's `immich`
option, key = the source id (so Partou's saved settings carry over). Sync pulls the sources first, then Immich face
detection and the video scan, then the rules (`sync.aşama`: `kaynaklar`). Websocket `gungors/immich_sources` lists
them (`id`, `name`, `description`, `icon`, `enabled`, `last`). Without `sources:` in the file the form keeps Partou.

Owner / source badge (4.19.0): `gungors/immich_asset` also returns `owner_name` (the gungors user that owns the asset,
from `ownerId`) and `source` (the name of the source when the asset has a `source/<id>` tag; it wins over the owner).
Photos the Partou source uploads get the tag `source/partou`; the photos uploaded before are tagged once on the next
Partou run (`partou._tagged`). The card (1.6.0) shows the badge on the photo.

One face rule (4.20.0): Yüz bulma and Yüz tanıma are the single rule `face` ("Yüz tanıma", one page).
`run: recognize: {faceless, none, person_tag, exclude}`: the queue (no tag, no storage: computed
from Immich and the video scan at every Sync, kept in memory; `photos: {queue: true}`) holds scanned
videos in a person's score band and, with
`faceless: true`, images Immich found no face in and scanned videos without one. The button's
`assign_people: {tag_prefix, none}` tags the picked people, or `none` when nobody is picked (no face); with
a person tag or `none` the item is answered and leaves the queue (a `none` item in which Immich or the video
scan later finds a face loses `none` and is asked again). 
`exclude: {sources: [id]}` keeps the photos
of those sources (tag `source/<id>`) out of the queue; `immich_count` answers `computing: true` until the first run has
computed the queue (after a restart). The tags: `rule/face/by_person/<name>` and the keyword `rule/face/none`
(4.26.0: `none` is not a person, so it stays outside `by_person`); trips `rule/trip/by_name/<name>`,
`rule/trip/by_date/<year>`, `rule/trip/by_loc/<place>`. Saved settings of `face` (video scan, delete mode) and of `face_recognition`/`recognize`
(people) are merged into the new `face` section; the settings of the old Yüz bulma sit in it now.
`gungors/immich_rules` and `immich_count` know only `face`; the summary key is `face`.

Trip tags (4.25.0): every trip's photos and videos also get `rule/trip/<trip name>`, `rule/trip/by_date/<year>`
and `rule/trip/by_loc/<place>`: the trip's name split in its year and its place part (`ispanya_2026` ->
`2026`, `ispanya`), next to the album: the tags are the way to browse trips without album folders. Written in every mode that writes (not `Deneme`).

Sync redesign (4.28.0): the timer only pulls Partou (a full run if `on_upload` is off). `async_sync` runs at
HA start (`force=False`, catches what was missed while HA was down) and on `button.immich_sync`; it no longer
starts Immich's `Missing` face detection (`gungors.immich_detect_faces` stays as a service). Uploads wait for
the Immich queues (polled every 5 s, idle twice), then the video scan, then one rule run; `sensor.immich_photo_queue`
shows `kuyruk`. A second workflow `gungors-tagged` (trigger `AssetTagged`) takes a photo with the
`committed` tag off the in-memory face queue without a run.

Monthly rule (4.29.0): `run: {monthly: {prefix: kaan, source: partou}}` puts every photo and video tagged
`source/<source>` (the owner's) into `<prefix>_<source>_<month>_<year>` (e.g. `kaan_partou_mart_2026`) by capture
time (`fileCreatedAt`, local), add only, no tag written; existing albums are reused. The Partou source itself only
downloads and tags (`source/partou`); its `albums` option is ignored.

Album class (4.30.0): a rule in `immich_rules.yaml` makes albums only with `album: {share: [names]}` (the person
albums of `face`, trip albums of `trip`, the monthly albums of `monthly`); without `album` it makes none (people
are still found and counted). `share` names are matched to Immich users by name, first name or e-mail name (case
ignored, read from `GET /users` each run, unknown names are logged); the owner is always a member. Add only,
nobody is removed from an album. The global `share_albums` option still shares every album with all gungors users.

Settings cleanup (4.31.0): the webhook and the `gungors` / `gungors-tagged` workflows are always on (`on_upload` is
ignored); `scan_interval` and `share_albums` are ignored (old entries still load). The only timer pulls the sources
every `every` seconds (Partou: Configure > Immich > Partou, "Ne sıklıkla çekilsin", default 24 h; `after` is ignored).
Albums: the `share` names come from the rule's saved `share` setting (face: the `share` of the person's row), else
from `album: {share: [..]}` in the YAML. The `monthly` rule's `prefix` and `source` are settings of the rule too.

Daily list (4.32.0): the `daily` rule's setting `items` is a list, one row per source: `source`, `prefix`, `share` and the
source's own settings (Partou: `username`, `password`, `every`; stored in `immich.partou`, not with the rule's items).
Each row splits the photos tagged `source/<source>` into `<prefix>_<source>_<month>_<year>`. Settings saved before
(`prefix`, `source`, `share` of the rule) are read as the Partou row. The separate Partou section of Configure is gone.

Sources list (4.33.0): Configure > Immich > Kaynaklar is a list, one row per source (Partou is one element): `source` and
that source's settings (Partou: `username`, `password`, `every`, stored in `immich.partou`). The `daily` rule's items
only hold the album settings (`source`, `prefix`, `share`); `source` names a row of the sources list.

One pipeline, two inputs (4.36.0): an upload webhook carries the asset id (`data.id`, or `data.asset.id`). After the Immich
queues are empty (and the video scan, see above) `async_run(only_new=True)` makes the same run as the Sync button and
HA start (people, trips, rules; the same steps in the same order, `summary.mod: yeni` or `tam`); only the input
differs: the new assets (`scope`, read with one request each) instead of the whole library. A step judges its input
and replaces its old answer for that input: the face queue (`_queues`) keeps the other entries, a photo that now has a
person leaves it; the trip albums are checked in every run. Rules that take no scope (`daily`) run after the timer
pulled something from a source and in a full run. A full run is made instead when no full run has happened yet or
more than 500 assets are new. A webhook without an asset id looks at what changed since the last round
(`updatedAfter`, 1 h margin). A full run still catches what a round cannot see (e.g. old photos Immich recognises
later). `sensor.immich_processing` `summary.süre` holds the seconds of each step (partou and dizin only in a full run;
a round has foto bilgisi) and `toplam`.

### Faster full Sync (4.35.0)

The face rule asks Immich "has a face" for up to 8 photos at the same time and skips photos Immich already
assigned to a person (the library search returns `people`). People, trips and the rules run side by side.
`sensor.immich_processing` `summary.süre_yüz` shows the face rule's sub-steps (library search, face requests and
their count, photos skipped because a person is assigned). Nothing is cached: every full Sync still looks at
everything.

### Deleted trip albums (4.35.1)

A full run (Sync button, HA start) checks that each trip's album still exists. A deleted one is made again
under the same name, shared as the `trip` rule says, and the trip's photos are added again (add only). Since 4.36.0
every round does this, not only a full run.

### Motion photos (4.35.2)

An Android motion photo is two Immich assets: the still and its hidden video half. Every search result of every
rule goes through `ImmichManager._own`, which drops hidden and locked assets, so the video half is never
counted in a trip and never put into any album. The trip index skips them as well.

The round for new photos (4.35.3) ignores hidden and locked assets too: the video half of a newly uploaded
motion photo no longer turns the round into a full run.

### What is stored and what is asked from Immich (4.36.1)

Immich is the truth, `.storage/gungors.immich` only remembers intent. Every run reads each album from Immich
(`_album`) and compares its members with the share list, for every kind of album (person, trip, monthly):
a changed share list takes effect at the next run, with no HA restart. Sharing only ever adds users. The trip
record no longer keeps a second copy of the album id (`albums` is the only one). A full run forgets the scan
records (`videos`) of videos that are gone, trashed or hidden (`rules.face["video kaydı silindi"]`).
Kept on purpose: `added` (what gungors already put into an album: a photo you remove from an album by hand is
not added again) and `partou` (each Partou item is uploaded once).

### Partou: the portal is the truth (4.36.2)

Every Partou pull (Sync button, the source's own timer) compares the portal's list with the stored mapping
(Partou item -> Immich asset) and with the assets tagged `source/partou` in Immich, and repairs the difference
(add only, nothing is removed, no tag is removed or moved): an item whose asset is gone for good is
downloaded and uploaded again (`yeniden yüklendi`), an asset that exists without the tag gets it
(`etiket eklendi`), an asset in the Immich trash is left alone (`çöpte`: trash a Partou photo you do not want, do
not delete it for good, it would come back), an item the portal gives without a download address cannot be
fetched (`adres yok`, tried again at every pull). `sensor.immich_processing` `summary.partou.<child>` holds the
counts and `liste`: up to 25 lines `date file group` for the items that are not normal. This repair runs only
for a source whose item in the `daily` list has `overrides_source` (below).

### Fetch button and override flags (4.37.0)

Each source has a Fetch button (`button.immich_fetch_<source>`, "Partou çek"): it pulls the content of that source
now. The source's timer (`every`) does the same, one code path. The Sync button and the start of HA no longer
fetch; what a fetch uploads comes back as Immich upload webhooks and starts the normal round, what it only repaired
(a tag added) gets the monthly albums run right after the fetch. A fetch does not start while a run, a Sync or another
fetch is going on. Its report is `summary.partou` (per child `toplam`, `yeni`, `yeniden yüklendi`, `etiket eklendi`,
`çöpte`, `adres yok`, `liste`, and `son`, the time of the fetch); it is kept in `.storage` and stays through every
later round and a restart.

Two flags, two things. `overrides_source` is a property of the source (Configure > Kaynaklar > Partou, default from
`sources:` in the YAML): the portal is the truth, so the fetch repairs the difference described above (a photo deleted
for good in Immich is uploaded again at every fetch; trash it instead to keep it away). `overrides_album` (the
`album:` block of a rule, `album: {share: [...], overrides_album: true}`, and per `daily` item): the rule's albums
forget the `added` memory and take back a photo removed from them by hand. Both default to false; only Partou sets
them true in the YAML. Person, trip and other albums keep respecting hand removals. An item of `daily` without
`overrides_album` takes the `run.monthly` one of the YAML when it is the same source, else false. `yeni` of the albums
counts what Immich really added.

### Person albums also from the person tag (4.37.1)

A full run (Sync, HA start) fills a person album from the people Immich recognised and also from the photos
tagged by hand on the recognition page (`rule/face/by_person/<name>`, the face rule's `recognize.person_tag`, only
when that tag exists; the tag is read, never created). Without it an album deleted and made again lost every
person named by hand. Round after an upload still looks at the new photos' Immich people only. Add only.

### The recognition page makes its queue when it opens (4.37.2)

`async_run(faces_only=True)` runs only the recognition rules over the whole library (the face queue), no
sources, people, trips or other rules; one run at a time like every run. The websocket command
`gungors/immich_refresh` (sent by the card when the page opens, card 1.11.0) calls it unless the last refresh is
under 30 s old, waits for a run that is going on, and answers after at most 10 s (`refreshed` false: the page shows the
queue it has). The menu shows no counts. Photos Immich's face detection has not reached yet are skipped as before
("yüz kuyruğu dolu, sonra").
