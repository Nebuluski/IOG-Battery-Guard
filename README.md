# IOG-Battery-Guard

Home Assistant automation that pauses GivEnergy battery discharge while Octopus
Intelligent Go is dispatching cheap power, then restores normal Eco when it ends.
A second automation force charges the battery during a daytime dispatch
([ADR 0002](docs/decisions/0002-force-charge-during-daytime-dispatch.md)).
See **[docs/setup-guide.md](docs/setup-guide.md)** for the full newbie walkthrough.

## Remit
- **Owns:** the Home Assistant automation that pauses GivEnergy battery
  discharge during Octopus Intelligent Go dispatch windows and restores Eco
  mode afterwards, and the Octopus Saving Sessions (Power Down / Power Up)
  handling around it: joining, the battery reserve hold, the Zappi stop and the
  override switches ([ADR 0006](docs/decisions/0006-saving-sessions-and-reserve.md)).
- **Owns:** the HA GivEnergy power overview and inverter control card (`ha/` folder,
  [ADR 0001](docs/decisions/0001-ha-dashboard-and-inverter-controls.md)).
- **Does not own:** broader homelab services (Homelab-Services) or host
  provisioning (Homelab-Forge, board 20).
- **Cross-project needs:** file a card on the owning project's Vikunja board —
  never edit a sibling repo directly.

## Saving Sessions package (IOG-30)
Files: `automations/iog_battery_guard.yaml` and `automations/iog_saving_sessions.yaml`.
Decision: [ADR 0006](docs/decisions/0006-saving-sessions-and-reserve.md).

### What each automation does
| Id | Does |
|---|---|
| `iog_battery_guard` | Pauses discharge for Zappi charging or a dispatch. In a joined Power Down session a dispatch alone does not pause. Unknown Zappi keeps the pause. |
| `iog_offwindow_charge` | The only force-charge starter. Reasons: a SMART dispatch, or a current Power Up session with `iog_power_up_joined` on. Never in 23:30-05:30 or in a joined Power Down session. |
| `iog_night_charge_watchdog`, `iog_night_charge_morning_check` | Night slot checks. Only `iog_off_all` stops them. |
| `iog_power_down_join` | Joins offered Power Down sessions. Phone messages once per event: memory `joined:<id>,failed:<id>` plus a capped list of `p:<id>` (every failed id still pending, so a late join is told as joined). A full list goes silent (logbook only), never a repeat. Never on a timer. |
| `iog_reserve_manager` | The only writer of the inverter reserve: base, or a hold before a joined session. `iog_off_power_down` alone keeps the base; `iog_off_all` releases a running hold to the base, then writes nothing. |
| `iog_power_down_ev_block` | Stops the Zappi in a joined session only if the car really charges (over 200 W) or a dispatch is on; restores the saved mode after, then warns if the car charges at the day rate. Stopped must read back (marker) before a hand change counts; a failed stop is sent again; a lost flag with the Zappi still Stopped at a cheap rate gives one alert. Every Zappi phone message is once per event (never on a timer), told through `iog_alert_told` (`s:`, `n:`, `o:`, `d:` slots). |
| `iog_power_up_notify` | Free sessions: one message per run listing every new start epoch (list in `iog_power_up_ev_told`, 255 chars; sessions are taken in start order while the list fits). Token slots: one message per date (`iog_power_up_tk_told`, 255 chars). A full list goes silent (logbook only), never a repeat. Token slots count only when the token balance covers them, and the text says the battery does not charge by itself for them. `iog_power_up_joined` covers ONE session: its end is stored once in `iog_power_up_until`; the switch goes off after it. A 24 h deadline (`iog_power_up_deadline`) covers "on, no session known". |

### Helpers (made by `scripts/ha_inverter_card.py`, YAML in `ha/helpers/`)
HA makes the entity id from the NAME in the create call. The script creates each helper with the id as its name
(spaces for underscores), then updates it to the friendly name, matches existing helpers on id only, and
checks get_states for every helper entity (non-zero exit if one is missing).
Created without `initial` (HA would reset them at every restart). The default sits in `x_default`
and is set by a service call right after the create; an existing helper is never reset. If a
default fails, the script exits non-zero and prints the helper to set by hand.
- Switches ("on" = feature OFF): `iog_off_all`, `iog_off_guard`, `iog_off_smart_charge`,
  `iog_off_power_down`, `iog_off_auto_join`, `iog_off_ev_block`, `iog_off_power_up`.
- State: `iog_zappi_stopped`, `iog_power_up_joined` (input_boolean);
  `iog_reserve_soc` (default 10, min 4), `iog_session_load_kw` (default 1.8), `iog_night_target` (default 92, 20-100; 19 = not set) (input_number);
  `iog_power_down_last_code`, `iog_power_up_last_code`, `iog_ev_block_skip`, `iog_alert_told` (input_text);
  `iog_hold_until`, `iog_ev_restore_at`, `iog_power_up_until`, `iog_power_up_deadline` (input_datetime);
  `iog_zappi_saved_mode` (input_select). That is 23 helpers in all (new input_text: `iog_alert_told`, `iog_power_up_ev_told`, `iog_power_up_tk_told`); `ha_push_automations.py` refuses to push if one is missing; `scripts/ha_inverter_card.py` creates the missing ones.

### Ids to replace
- `<octopus_device>`: the device id in `binary_sensor.octopus_energy_<octopus_device>_intelligent_dispatching`.
- `<octopus_account>`: the account part of the Octopus entity ids, lower case, form `a_xxxxxxxx`.
- The GivTCP prefix `givtcp_sd2145g043`, the Zappi id `16103438` and the three
  `notify.mobile_app_*` services are this house's. Change them in the YAML for another house.

### Install order
1. `py -3 scripts/ha_inverter_card.py --octopus-account a_xxxxxxxx` (helpers, scripts, card,
   Power Up entities). Wait about a minute for HA to reload the enabled entities.
2. `py -3 scripts/ha_push_automations.py --octopus-device ID --octopus-account a_xxxxxxxx --dry-run`,
   then again without `--dry-run`.

### How to test (no real session needed)
- `--dry-run` lists every id. `py -3 -m pytest tests -q` renders the real templates.
- Developer Tools > States: set `input_boolean.iog_off_all` on. Every automation hands off.
- Reserve: set `input_number.iog_reserve_soc`. The inverter reserve follows within 5 min.
- Watch Settings > Logbook for "IOG Reserve manager" and "IOG Power Down" lines.
- Do not fake `joined_events` on the live entity. Wait for a real session and read the logbook.

### Assumptions
- Power Down `joined_events` items hold `id`, `start`, `end` (no code). `available_events`
  items hold `id`, `code`, `start`, `end`, `octopoints_per_kwh`. **Unverified live.**
- Power Up `events[]` is the session list, `available_events[]` the offered list. There is no
  join action; the owner opts in through the Octopus email. **Unverified.** Unjoined Power Up
  electricity costs the full day rate, so `iog_power_up_joined` gates the charge.
- 800 points = GBP 1 is **unverified**.
- A list that is missing or `None` counts as "unknown" for the reserve and Zappi cleanup,
  and as empty for the join.

### Edge cases
- HA restart: every automation runs on start. State lives in helpers.
- Session cancelled: it vanishes from `joined_events`; the hold releases, the Zappi is restored.
- Event entity unavailable: the reserve hold ends at `iog_hold_until`; the Zappi is restored
  once `iog_ev_restore_at` has passed.
- Battery full or empty, unknown SOC: the manager writes nothing.
- Car unplugged mid-session: the Zappi stays Stopped until the session end, then returns.
- Owner switches: a switch on lets go of what the feature holds (see ADR 0006).

<!-- EVERGREEN:START core:setup -->
## Workflow
1. Pick a card on the board and note its ref — either the `CODE-nn` shown on
   the card or its global task id.
2. `git switch -c task-<ref>-<short-desc>` (card auto-moves to **Doing**).
3. Commit with a task ref: `feat: the thing (CODE-nn)` or `(#<id>)` (hooks
   block a missing ref or a staged secret).
4. Push (a pre-push hook runs CI's checks locally first), open a PR, let CI
   go green, merge.
5. `git pull` on `main` (card auto-moves to **Done**).

See `CONTRIBUTING.md` for setup and the full contribution flow.
<!-- EVERGREEN:END core:setup -->
