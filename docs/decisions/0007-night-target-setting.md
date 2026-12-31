# 0007 - The night charge target is a setting

- **Date:** 2026-12-31
- **Status:** Accepted
- **Deciders:** Owner, Claude session

## Context
The night target was fixed at 92 in the automations and in the alarm. The owner
wants to change it. Card: IOG-31. Follows ADR 0004, 0006.

## Decision
- `input_number.iog_night_target` (19-100 %, step 1, default 92, no `initial`) holds it.
- 19 means "not set": HA starts an unset number at its minimum. Targets are 20-100.
- A missing, unknown, non-numeric or out-of-range value means 92.
- The card's "Charge to (%)" changes the helper, not the inverter.
- A change starts the night watchdog after 10 s. It writes the inverter when no
  force runs. It sends no alert for that change unless the write fails or
  something else was wrong too.
- The watchdog runs `queued` (max 5), so no run cuts another one short.
- The off-window automation reads the helper again before it restores after a force.
- The morning check and the alarm want min(80, target - 2) %, or a gain of 20.

## Alternatives considered
- **Wait for the 23:00 watchdog** - rejected; it is late and sends a "fixed" alert.
- **Keep the inverter number on the card** - rejected; the watchdog would undo it.

## Consequences
- A change during a force waits until the force ends. After a force the owner
  started from the card, it can wait until the 23:00 check.
- With `iog_off_all` on, nothing writes the new target to the inverter.
- A change made directly on the inverter number is put back to the helper value.
