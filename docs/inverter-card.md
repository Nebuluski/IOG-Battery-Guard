# Inverter control card

Decision: [ADR 0001](decisions/0001-ha-dashboard-and-inverter-controls.md).

## What the controls do
- **Mode and reserve** — set the inverter mode and the BASE reserve (`input_number.iog_reserve_soc`; the reserve manager writes the inverter, ADR 0006). Acts on tap.
- **Charge / discharge slots** — set the slot times.
- **Charge to (%)** — the night target (`input_number.iog_night_target`, default 92).
  The automations write it to the inverter ([ADR 0007](decisions/0007-night-target-setting.md)).
  The value 19 means "not set": the default 92 applies.
- **Force charge / Force export** — ask first, then run for the minutes in
  `input_select.iog_force_duration` (default 30). GivTCP stops it and restores
  the old mode. A second force does nothing while one runs. During a daytime
  IOG dispatch the off-window charge automation may run its own force
  ([ADR 0002](decisions/0002-force-charge-during-daytime-dispatch.md)); the
  card then shows "Force charge running".
- **Force stop** — cancels a running force.
- **Pause and rate limits** — pause the battery, set charge/discharge rate.

## Files
- `ha/dashboard/inverter-controls.yaml` — the card.
- `ha/scripts/iog_force_*.yaml` — the three scripts (each has a `dry_run` field).
- `ha/helpers/input_select_iog_force_duration.yaml` — the duration helper.

## Rebuild
1. Copy `.env.example` to `.env`. Set `HA_TOKEN` (long-lived token).
2. `pip install websocket-client pyyaml`
3. `py -3 scripts/ha_inverter_card.py --octopus-account a_xxxxxxxx` (add `--no-save` to skip the dashboard save).

The script is safe to run twice. It exits non-zero on failure. It never prints the token.

## Backup and restore
Before each save, the script writes the old dashboard to
`ha/backups/lovelace_default_<time>.json` (gitignored). To restore: in HA open
Home, edit, raw configuration editor, and paste the JSON content.
