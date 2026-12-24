# 0006 — Saving Sessions, the reserve manager and the override switches

- **Date:** 2026-12-22
- **Status:** Accepted
- **Deciders:** Owner, Claude session

## Context
Octopus Power Down sessions pay Octopoints for each kWh not used from the grid
in a 1 h window (16:00 or 17:00 start, announced 12:10-13:00 the same day).
Power Up sessions pay for extra use. None was ever joined here. The battery is
16.384 kWh, 2600 W. Card: IOG-30. Follows ADR 0002, 0003, 0004.

## Decision
Priority: owner override > car guard > Power Down > Power Up > smart-slot charge > normal.

- **Override switches** (`input_boolean`, "on" = that feature is OFF, so a
  missing helper means the feature runs): `iog_off_all`, `iog_off_guard`,
  `iog_off_smart_charge`, `iog_off_power_down`, `iog_off_auto_join`,
  `iog_off_ev_block`, `iog_off_power_up`. `iog_off_all` implies all of them,
  including the night watchdog and the morning check. A switch lets go of what
  its feature holds. Cleanup of state we own (owned force, stopped Zappi, held
  reserve) runs whatever the switches say.
- **`iog_power_down_join`** joins each offered session that starts later and is
  not in `joined_events` (match by id), then waits up to 5 min for the id to
  appear (up to 20 min: the Octopus coordinator refreshes about every 15 min, so a
  shorter wait gives false FAILED messages). Phone messages use the numeric session id, which only rises.
  `input_text.iog_power_down_last_code` = `joined:<highest id told>,failed:<highest id told>` plus one `p:<id>` per pending failed id.
  A joined message goes out for an id above the stored joined id, or for the id in `p` (told
  FAILED, not yet told joined: a LIST, so every failed id that later joins is told). A failed message goes out for an id
  above the stored failed id; its text says to check the Octopus app. Todo runs in
  ascending id. The memory is written and read back BEFORE the message; if it did not
  store, no message goes out (a missing helper gives silence, not a loop). A non-numeric
  id is joined but never announced. An old-format or empty value counts as 0. There is no
  capped list, so a code can never look new again. It retries quietly until the start. The id compare is by string, because HA turns the numeric id into an int.
- **`iog_reserve_manager`** is the only writer of the inverter reserve. Base =
  `input_number.iog_reserve_soc` (default 10). From now to the start of a joined
  session that starts within 12 h: hold = min(95, base + ceil(hours x
  `iog_session_load_kw` / 16.384 x 100) + 5). The rule: if target is below the
  present reserve, write it; else write min(target, SOC) only if it is above the
  present reserve. So the reserve never goes above the SOC and never ratchets
  down as the SOC falls. Unknown SOC or reserve: write nothing. It releases at
  the session start and when the session vanishes. `iog_off_power_down` alone: no
  hold, the base is kept. `iog_off_all`: a running hold is released to the base
  (retried each tick until the reserve reads back), `iog_hold_until` is reset to
  2000-01-01 only after that, and then the manager writes nothing, so the owner has
  full manual control. With the event entity
  unavailable it keeps the reserve only until `input_datetime.iog_hold_until`
  (the known start). A failed write is read back and retried at the next 5 min tick.
- **`iog_power_down_ev_block`** sets the Zappi to Stopped during a joined session
  only when it matters: the car is plugged in AND (the Zappi power is known and above
  200 W, or the dispatch sensor is on). A plugged-in idle car is left alone, because
  re-powering the Zappi can start the Tesla at the day rate. It saves the mode and sets `iog_zappi_stopped` BEFORE
  the call. It restores the saved mode when the session ends, a switch goes on, on
  HA start and every 5 min, and clears the flag only after the mode reads back. A
  hand change away from Stopped (flag older than 300 s) is respected for that
  session, but only after Stopped was really read back: that is the marker
  `ok:<session start>` in `input_text.iog_ev_block_skip`. Flag on, session running,
  no marker, mode not Stopped means a failed or lagging stop: Stopped is sent again
  every tick. After the flag turns on the run goes on to the Stop call only if the
  flag reads on. On restore with no marker the saved mode is sent even if the select
  does not read Stopped, so a late Stop cannot win. The overdue check and the
  "Zappi still STOPPED" phone alert run BEFORE the restore call (the run may abort at
  the call). An alert-only branch (no write) covers a crash that lost the flag:
  flag off, mode Stopped, car plugged in, no joined session running, and a dispatch
  on or the time inside 23:30-05:30 gives one phone message per night or dispatch
  (`alert:<date>:<n|d>` in the same text helper). Zappi waits are 3 min (myenergi polls slowly). After a verified restore it
  waits 10 min, then sends one phone message if the Zappi draws over 200 W with no
  dispatch outside 23:30-05:30 (car charging at the day rate). **Rule: every phone message is once per event, never on a timer.**
  The Zappi alerts use `input_text.iog_alert_told`, one fixed slot per kind:
  `s:<k>,n:<k>,o:<k>,d:<k>`. `s` = "Zappi still STOPPED", once per stopped session (key = the
  stored session end), sent as soon as it is overdue or a restore after an override switch failed
  (one message for both). `n` = one reminder for the same key at the first tick inside
  23:30-05:30 with the flag on, the mode Stopped and a car plugged in, so a stuck Zappi gives two
  messages at most. `o` = the orphan alert, once per night date. `d` = the day-rate notice, once
  per session key. The shared step RE-READS the slot, so two alerts in one run cannot both go out. The slot is
  written and read back BEFORE the phone message. A missing or refusing helper gives no phone
  message but ONE persistent notice (fixed id) with the alert text that names the broken helper;
  the join and Power Up memories do the same. The `o` key is the night date plus `n` (inside
  23:30-05:30) or `d`: time decides, never the dispatch, so one by day and one by night. The restore
  retries stay on every tick. `iog_ev_block_skip` holds only `ok:`/`skip:`; an old `alert:` value
  is ignored. A missing key in any Octopus event item never raises (`default(none)`). With the
  event entity unavailable it restores once `iog_ev_restore_at` (the session end)
  has passed.
- **`iog_power_up_notify`** sends one phone message per run for free sessions (every new start epoch, in start order while the 255-character list fits) and one per date for token slots.
  Free sessions are remembered by start epoch in `input_text.iog_power_up_ev_told` (`e:<epoch>`
  tokens); one phone message per run covers all sessions not told yet, so a session on the same
  or an earlier date than one already told is still told. Token slots are remembered by date in
  `input_text.iog_power_up_tk_told` (`t:<date>`): one message per date, and an earlier new date is
  allowed. The old `input_text.iog_power_up_last_code` (`c:` list, `ev:<date>,tk:<date>`) is read
  only: a date there covers sessions on that date or earlier. **List rule (all memories):** a list
  holds only entries still in the future or pending; an entry is dropped only when its session has
  started or it was told joined. A live entry is NEVER dropped to make room: if the new value does
  not fit in 100 characters, no phone message goes out and the logbook says the list is full. So a
  full list gives silence, never a repeat. A session counts when it is in `events` (future, no token
  needed: the owner opts in through the Octopus email, then turns on `iog_power_up_joined`)
  or in `available_events` (a slot the owner BUYS with tokens) with availability not FULL,
  a numeric `token_cost` and a known numeric token balance (`sensor.octopus_energy_<octopus_account>_octoplus_weekend_happy_hours`, not the points balance)
  at least that cost. Too few or unknown tokens: no message. The token text says: it
  costs N tokens, book it in the Octopus app, the battery does NOT charge by itself
  (use Force charge on the Inverter controls card); `iog_offwindow_charge` reads only
  `events`. The memory is written and read back BEFORE the notify; if it did not store,
  nothing is sent. The switch
  covers ONE session: while it is on and no end is stored, the end of the earliest
  current or future session is stored once in `input_datetime.iog_power_up_until`.
  It goes off when now is past that end (no `known` test, no `last_changed`), and
  the helper is reset to 2000-01-01. A second helper, `iog_power_up_deadline`
  (now + 24 h, set when the switch turns on or when none is set), switches it off
  if no end was ever stored; it survives a restart and is never a session end.
  Turning the switch on clears a stale stored end. `iog_offwindow_charge` uses
  Power Up only up to the stored end.
- **Guard:** need_pause = Zappi charging OR (dispatch on AND NOT (joined Power Down
  session active AND Zappi known AND under 200 W)). An unknown Zappi keeps the pause.
- **`iog_offwindow_charge`** stays the only starter of a force. A second reason is
  a current Power Up session with `iog_power_up_joined` on, outside 23:30-05:30.
  Never during a joined Power Down session. One "reason still valid" test drives
  the start and the loop. The `user_stop` reset needs the dispatch sensor to read
  "off" AND no valid reason, so a `planned_dispatches` refresh that lacks the entry
  for a moment, or an unknown sensor, never forgets the owner's stop. The wait now times out after 1 min
  (was 5) so a session edge stops the force within about a minute.

## Alternatives considered
- **Grid top-up before a session at the 36.5p day rate** — rejected. 12 sessions
  seen paid 51-234 points/kWh. The round-trip losses and an extra force-charge
  cycle eat the gain. Sessions are announced after midday, when a hold is
  normally enough, and a smart slot still charges the battery.
- **Force export** — rejected. The points seen are below the cost to replace the
  energy, and HA shows no export meter.
- **A solar-forecast charge target** — rejected. Six hours at 2.6 kW reaches only
  80-83 %, so winter always needs the full window.
- **A reserve write straight to the SOC or above** — rejected. A reserve above the
  SOC can make the inverter pull from the grid.
- **`initial` on the helpers** — rejected: it would reset the reserve base and the
  switches at every HA restart.
- **Direct reserve control on the card** — rejected. The manager would undo it, so
  the card now sets `input_number.iog_reserve_soc`.

## Consequences
- HA builds a helper's entity id from the NAME sent to `<domain>/create`, never from
  the YAML key. The script creates each helper with name = the id with spaces (the slug
  equals the id), then calls `<domain>/update` with the friendly name (this does not
  change the entity id). It matches existing helpers on id only. After the creates it
  reads get_states and exits non-zero, naming each helper entity that is missing.
  `iog_reserve_soc` has min 4.
- The package now needs 22 helpers (new: `input_text.iog_alert_told`, `iog_power_up_ev_told`, `iog_power_up_tk_told`). `scripts/ha_push_automations.py` checks that every `iog_` helper the YAML names exists in HA before it posts; a missing one is named and nothing is pushed.
- Memories are capped lists (100 characters; 255 for the two Power Up helpers). Messages are bound by a rising number or by list membership; a list that is full goes silent and logs to the logbook, so it never repeats and never drops a live entry. The cost: a session that does not fit is not told by phone.
- The token balance is `octoplus_weekend_happy_hours` (live 0; `octoplus_points` is the
  points balance, live 1672, and is never used as tokens). The integration plans to remove
  this sensor in March 2027; after that the balance is unknown and token slots give silence.
- `scripts/ha_inverter_card.py --octopus-account a_xxxxxxxx` creates the helpers
  WITHOUT `initial` (HA resets a helper with `initial` at every restart). Each default
  lives in the key `x_default`, which the script strips; right after a successful create
  it sets the default by a service call (boolean off, number, text, select option,
  datetime 2000-01-01). An existing helper is never reset. A failed set exits non-zero
  and prints the helper and value to set by hand and enables the Power Up event and calendar if the registry says
  "disabled by integration". `scripts/ha_push_automations.py` needs both
  `--octopus-device` and `--octopus-account` and refuses duplicate ids.
- **Unverified:** the live shape of `joined_events` (docs say id, start, end,
  duration_in_minutes, rewarded_octopoints, octopoints_per_kwh, no code); all
  Power Up data (`events`, `available_events`, no confirmed join action); the
  value of 800 points = GBP 1.
- A Power Down session starts a force charge stop only at the next minute edge.
  A Power Up force starts at the next 5 min tick or helper change.
- The reserve manager writes the base reserve whatever the switches say; the
  switches only remove the hold.
