# Development notes

Working notes for `sems_plus` and its client library,
[`sems-plus-client`](https://github.com/haids3/sems-plus-client). Read this
before changing either.

The API research behind both (endpoint reference, request shapes, what the
decompiled app got wrong) lives in the predecessor fork:
[`docs/sems-plus-api-notes.md`](https://github.com/haids3/goodwe-sems-home-assistant/blob/feat/alarms-and-grid-status/docs/sems-plus-api-notes.md).
That fork (`haids3/goodwe-sems-home-assistant`, branch
`feat/alarms-and-grid-status`) is frozen; new work happens here.

## Why this exists

The fork of `TimSoethout/goodwe-sems-home-assistant` had diverged too far to
keep rebasing. It carried a legacy-API fallback that is dead code for SEMS+
accounts (the SEMS+ gateway 404s every classic route), and one config entry per
station, which made several stations on one account share a password and burst
the API into HTTP 429.

## Layout

| piece | role |
|---|---|
| `sems_plus_client` | aiohttp client: login and signing, request spacing, rate-limit pause, typed models. No Home Assistant dependency. |
| `__init__.py` | one client per account entry; one coordinator per station subentry |
| `coordinator.py` | polls one station; caches slow data; reads controls only when allowed |
| `entity.py` | device info, base entity, entity ID scheme, subentry-aware entity adding |
| `sensor.py` / `binary_sensor.py` | descriptions keyed by SEMS+ factor codes |
| `switch.py` / `number.py` / `select.py` / `button.py` / `time.py` / `control.py` | inverter controls, work modes, TOU slots, battery immediate charging |
| `config_flow.py` | account flow plus the station subentry flow |

### Design decisions

- **SEMS+ only.** No legacy fallback.
- **One entry per account, stations as subentries.** An installer account can
  see hundreds of stations belonging to other people; only chosen ones are
  added. Setup preselects all of them when there are 8 or fewer, otherwise the
  first 8, because every station shares the account's request queue.
- **Controls are opt-in per station and off by default.** SEMS+ gives no
  reliable "this station is mine" signal (`isShared` is true even on an owner's
  station). With them on, they also need the station's `permissions` to include
  `INVERTER_REMOTE`, the check the web portal makes before enabling any
  control. With controls off, the inverter's control menus are never read, but
  the work mode and TOU schedule are, read-only, whenever the station grants
  `INVERTER_REMOTE_READ`: a work-mode sensor and one sensor per TOU slot,
  which exist in both modes so toggling controls does not churn entities.
- **Values keyed by SEMS+ factor codes** (`pAc`, `MPPT-1:Vpv`, `soc`,
  `proPvStatsToday`), not renamed to the old integration's legacy keys.
- **A sensor is created once its value has been seen.** Devices list factors
  they never fill (a meter's phase voltage), and SEMS+ returns nothing at all
  for offline devices, which are not polled and show as unavailable.
- **Controls are discovered, not hard-coded.** Inverter controls come from the
  device's `GENERAL_FUNCTIONS` menu (the web device page's quick settings,
  about 40 KB against 175 KB for the full tree), matched by the `_ControlSpec`
  table in `coordinator.py`: key, widget type, and where needed unit and menu.
  Keys and `funcKey`s both repeat (two `PWLimitThr` limits on an All-in-One,
  a W and a % `limit_setting` on a grid-tie inverter), so neither alone is
  enough. Run/stop (45218) is a write-only command whose cached value is only
  the last command sent, so it is a pair of Start and Stop buttons, not a
  switch; the device status sensor shows whether the inverter runs. Not every
  All-in-One offers it. Grid-tie inverters have no `run_stop`; they get Start
  and Shut down buttons. Number controls are only created for `gain: 1` functions until the
  write scaling is confirmed.
  Immediate charging comes from a battery system's `GENERAL_FUNCTIONS` menu.
  Battery writes send the battery's `translateCode` (e.g. `mppt1_battery`) as
  the device name, as the old integration did.
- **Work modes and TOU go through named settings** (`remote/get`, `remote/set`)
  rather than registers: the register groups in the menu are not in slot
  order. They are read for battery inverters on every work-mode version
  (`get-work-mode`), in one request per poll. Version 1 runs one exclusive
  mode: `SelfUseMode`/`BackupMode`/`TOUMode`/`OffGridMode` each read as their
  code (0/2/3/1) while selected, and a "Configured mode" select writes the
  chosen one's code, as the web does (it has no way to switch a mode off).
  Its TOU slots are 4, in whole percent, switched with 255/0, and written
  without months or cutoff SOC, so those entities and the limit select are
  not created. Built from the web JS only; no version 1 inverter has been
  seen. A TOU write sends the whole slot with the
  same audit log the web sends. Enabling a slot that has no days or months
  fills in all of them, or it would never run. A slot is edited the way the web
  editor does it: a mode select (charge at zero or negative power, discharge
  above zero), a 0–100 % power, and, on firmware with ARMFunction4 bit 12, a
  discharge limit select (battery or export, stored as month `12`). A
  discharge slot cannot have zero power; that change is refused. The limit
  select only appears when the inverter reports ARMFunction4 bit 12, as in the
  web; some All-in-One firmware returns no ARMFunction4 at all. Slots live on
  the work-mode device: the status sensor as a sensor and everything else,
  the on/off switch included, as configuration of TOU mode, all named "TOU slot N …" so a slot's
  entities sort together. Slots were briefly devices of their own; setup
  removes those once they have no entities left.
- **The export limit is shown read-only without controls** (an Export limit
  binary sensor and an Export limit power sensor, present in both modes):
  with controls off only its two registers are read, and only with
  `INVERTER_REMOTE_READ`. SEMS+ hides export limiting from owner logins
  entirely (neither the quick settings nor the full tree list it), so those
  get no export limit entities.
- **Work modes are one device per inverter** ("All-in-One 1 Work mode"),
  with the running-mode sensor as its main entity, mode switches as controls
  and their settings as configuration. Only modes the web shows for the
  inverter (the visible children of the `WORK_MODE` menu) get entities.
  Peak shaving and delayed charge share `DemandOrDelayed1`/`2`; which holds
  which follows the web (`assign_demand_slots`), and the switch writes the
  week-enable code (252/3 and 250/5; delayed charge also writes
  `DelayedChargeEnable`). Conflicting modes are refused the way the web
  refuses them. Backup grid charging is register 47870, which SEMS+ only
  caches after a write, so it starts unknown (assumed state).
- **A control shows the value being written** until the read after the write
  (`SemsPlusEntity._async_pending`, `shows_pending`). Writes wait for the
  device (6–30 s on hardware), and meanwhile the frontend would flip the
  toggle back. Writes to one inverter queue behind each other, and a slot is
  built once it is its turn, from what the write before it left: a slot is
  written whole, so an older copy would undo it. The refresh runs once, after all of an action's writes, so a
  read that lands mid-write cannot clear the value; a failed write drops it.
- **Device status uses the web's labels** (5 running, 4 shutdown, 1 online, ...)
  and is a main sensor on inverters, diagnostic elsewhere. **Grid status** is
  `gridConnStu` from device information ("1" on-grid, "0"/"2" off-grid), the
  only place SEMS+ has it, so an inverter's information is read every poll;
  other devices' every 6 hours.
- **Firmware updates are a binary sensor, not an update entity.**
  `device-upgrade-list` names each waiting release (component, version, date)
  but SEMS+ gives no installed version per component, which an update entity
  needs. Read hourly for inverters and dongles; it needs no controls. The
  station-level `exist-remind` stays false even with updates waiting.
  `can_apply` mirrors the web's upgrade button: the station grants
  `FIRMWARE_UPGRADE` (the installer who owns it), or `exist-force-upgrade`
  says `canOwnerForceUpgrade` for a forced release. Shared stations get
  neither, so the web shows no button there.
- **Live flow over MQTT.** One `SemsPlusLiveFeed` per account subscribes to
  each station's second-data topic. A push only rewrites the flow sensors
  (`StationSensorDescription.live`), not every entity, and a poll returning an
  older `refreshTime` does not overwrite a newer push. Device topics are not
  used yet.
- **Station energy totals only when they add information.** Production,
  import, export and battery charge/discharge are created on the station only
  when it has several inverters or meters (the sum), or none (import/export
  exist only at station level then). With exactly one they duplicate that
  device.

### Naming

- Account entry: titled with the login email.
- Station subentry: `<station name> Station`.
- Station device: `<station name> Station`, so each device page's "Connected
  via" says whose it is. Other devices keep SEMS+'s names ("All-in-One 1",
  "Battery Rack 1", "Meter 1", "BAT1").
- Entity IDs: `<domain>.sems_plus_<station>_<device>_<key>`, built from
  description keys rather than translated names, so they are language-proof and
  unique across stations while displayed names stay short.

HA remembers deleted entities and restores their old entity ID when the same
unique ID returns, so a changed ID scheme does not apply to existing
installations by deleting and re-adding the entry. Use the entity table's
**Recreate entity IDs** action instead.

## API behaviour worth knowing

- **Multi-year statistics are all zeros.** `stations/statistics` with
  `dimension: "year"` over a range spanning more than one calendar year returns
  every year as 0.0; a single-year range is correct. Lifetime totals are one
  request per year from `StationInfo.created`, past years cached for a day, and
  a failed year keeps the last complete sum (a partial one would make a
  `total_increasing` sensor drop). Unconfirmed whether the trigger is "several
  years" or "starts before the station existed"; per-year avoids both.
- **Period counters roll over late.** Around midnight SEMS+ serves the previous
  day's `*Today`/`Week`/`Month`/`Year` counters for several minutes; they are
  held from 23:58 to 00:20.
- **Derived station totals dip.** SEMS+ recalculates station consumption and
  self-use as device data arrives, so the day's figure (and the lifetime sum
  that includes it) can drop by a few percent and recover; seen on three
  stations, up to ~25 dips in 3 days. Station energy sensors hold the highest
  value seen that day (lifetime: ever); the hold starts over when HA restarts.
  "That day" is the day the statistics were asked for, not the clock's: a poll
  that starts before midnight can end after it.
- **Values go missing for a poll.** SEMS+ leaves out single factors, or fails
  one request of a poll. The last value is kept for `MAX_HELD_POLLS` polls, as
  after a failed poll; a value still missing then is unknown.
- **Counters read 0 for minutes at a time.** SEMS+ sometimes answers `"0"` for
  a device's energy counters, today's and lifetime alike, and the right values
  again up to about ten minutes later, often mixed with left-out ones (Dec 30
  2026, 23 times in one evening on one meter; the battery and inverter did it
  too, not always on the same poll). The client passes on what SEMS+ says: it
  never turns a missing value into 0. A `total_increasing` sensor would record
  the whole reading again on each return, so a counter that falls to 0 within
  its own day, week, month or year (lifetime: ever) counts as left out. Once
  above 0 any value is taken over, so a real reset loses nothing. A period
  counter that reads 0 in every answer for `MAX_FALSE_ZERO` is believed, in case
  the station's day does not end when Home Assistant's does. What each counter
  last counted is restored after a restart.
- **pGrid is positive while exporting.** The client negates it so
  `PowerFlow.grid` is import-positive, as Home Assistant expects. The earlier
  API notes had this backwards; a day of 1-minute history settled it.
- **Values refresh once a minute** (`refreshTime`, telemetry); the live feed
  pushes every 5 seconds.
- **Writes wait for the device** (`waitingForDevice`) for 1–30 s and reply with
  no data; `P0215` means the device refused. The client gives writes 90 s and
  does not hold its request queue while one waits.
- **Function values are raw ÷ gain.** `get-cache-device-function-parameters`
  returns values divided by the function's `gain`. Whether writes expect raw or
  divided values for a `gain ≠ 1` function is unconfirmed; run/stop and the
  immediate-charging controls all have gain 1.
- **Device status codes are partly guessed:** 0 offline (confirmed), 1 and 5
  normal, 2 fault, 3 waiting. The app's `DEVICE_STATUS_MAP` could not be
  decoded. Unknown codes read as unknown.
- **A fresh login may replace another session's token**, so the station
  subentry flow reuses the running client instead of logging in again.

## Tests

```
uv venv .venv --python 3.14
uv pip install --python .venv/bin/python -r requirements_test.txt
.venv/bin/python -m pytest -q
```

- Fixtures in `tests/fixtures/` are **synthetic**: invented values in the real
  response shapes, run through the client's own parsers. Do not commit data
  captured from a live account; accounts can hold other people's stations.
- `tests/conftest.py` defines its own `snapshot` fixture on purpose. Syrupy
  and the Home Assistant test plugin both define one, and when syrupy's wins it
  looks in `__snapshots__` and reports every snapshot missing (this only showed
  up in CI).
- Update snapshots with `--snapshot-update`, then read the diff.

The client library has its own suite (`.venv/bin/python -m pytest` in its
repo). It uses a `FakeSession` rather than `aioresponses`, which is broken on
aiohttp 3.14.

## Running in a development Home Assistant

1. Install the client editable into HA's environment:
   `uv pip install --python <ha-venv>/bin/python -e <path>/sems-plus-client`
2. Symlink `custom_components/sems_plus` into the HA config's
   `custom_components/`.
3. Start HA with `--skip-pip-packages sems-plus-client`. HA treats every URL
   requirement as "not installed" and would otherwise reinstall the pinned git
   commit over the editable copy on each start.

## CI and validation

- **Lint** and **Test** run on every push to `main`.
- **Validate** (manual) runs hassfest and HACS. HACS passes. **hassfest fails**
  on the manifest requirement: it rejects `name @ git+https://…` ("contains a
  space"). The fix is publishing `sems-plus-client` to PyPI and requiring
  `sems-plus-client==x.y.z`.
- After changing the client, push it first, then bump the commit pinned in
  `manifest.json` and `requirements_test.txt`.

## Open items

- **Verified on hardware:** switching TOU slots on and off and a slot's
  discharge limit method (work-mode version 3 All-in-One, 2026-10-10); a
  read-back showed the rest of each slot unchanged. Backup mode on and off,
  with the app and the web following. (Two web-portal offs that seemed not to
  stick had gone to another station's identically named All-in-One.)
- **Not yet exercised on hardware:** every other write: run/stop,
  start/shutdown, restart, export limit, work modes, the other TOU slot fields
  and immediate charging. The request shapes match the web capture.
- **Not seen live:** work-mode version 1 (built from the web JS and synthetic
  fixtures only).
- **Not done yet:** green mode and auto off-grid (both decoded in the API
  notes); live device topics; writes to `gain ≠ 1` numbers.
- **Not carried over from the old integration:** Income Today/Total (legacy-only
  fields, always unknown on SEMS+), Energy Last Month, the HomeKit naming.
- **PyPI release of the client,** which also fixes hassfest.
