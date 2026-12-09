# 0004 — Restore the night charge slot after a force, plus a watchdog

- **Date:** 2026-12-09
- **Status:** Accepted
- **Deciders:** Owner, Claude session

## Context
A GivTCP timed force charge writes its own temp slot into charge slot 1. It
saves the old slot as "previous" and restores it at the end. On 08-12-26 the
off-window automation re-armed a second force 2 s after the first ended. GivTCP
then saved the temp slot (05:30-06:00) as "previous". Slot 1 stayed wrong and
the battery did not charge 23:30-05:30. The same happened 29-11 to 03-12.
`target_soc` also stayed at 100 instead of 92. Card: IOG-26. Follows ADR 0002, 0003.

## Decision
- `iog_offwindow_charge` holds the night setup once, as variables: slot
  23:30:00-05:30:00 and target 92.
- After every force end (natural end or Cancel) it writes slot 1 and target back
  (only what differs), then waits up to 2 min for slot 1 to read the night window.
- It never starts or re-arms a force while slot 1 is not the night window.
- New automation `iog_night_charge_watchdog` (23:00, 23:20, HA start): if force
  is not running and slot 1, the charge schedule switch or target SOC is wrong,
  it fixes them and notifies. At 23:30 it stores the SOC in
  `input_number.iog_night_start_soc`.
- New automation `iog_night_charge_morning_check` (05:45): SOC under 80 and gain
  under 20 points since 23:30 gives a "did not charge" alert.
- Alerts go to a persistent notification and every `notify.mobile_app_*` device.
  No e-mail notify service exists in HA, so there is no e-mail alert.
- Any unknown or unavailable value means: do nothing, write nothing.

## Alternatives considered
- **Delay the re-arm only** — rejected; it hides the race and leaves a wrong slot.
- **Fix it in GivTCP** — rejected; not our code.

## Consequences
- The helper is made by `scripts/ha_inverter_card.py`. Run it before the push.
- A slot the owner changes on purpose is put back to the night window.
- The morning check trusts the 23:30 value. If HA misses 23:30, the old value stays.
