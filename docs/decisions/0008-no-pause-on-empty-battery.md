# 0008 - No discharge pause on an empty battery

- **Date:** 2026-12-31
- **Status:** Accepted
- **Deciders:** Owner, Claude session

## Context
On 26-12-26 the battery did not charge at night (one event). The discharge pause
(discharge limit 0) was armed while the battery was at its floor and idle. There
were 18 good nights with the pause off. The likely cause: the inverter does not
wake up to charge. Card: IOG-33.

## Decision
The guard does not arm or re-arm the pause when SOC is at most 1 point over the
lower of the inverter reserve and `input_number.iog_reserve_soc`. All three values must be
numbers; else it pauses as before. Release is unchanged.

## Alternatives considered
- **No force charge after 22:30** - rejected; it leaves the pause on.
- **Cap the force charge at 23:30** - rejected; it leaves the pause on.

## Consequences
- If SOC rises above the floor and no charge runs, the battery can discharge for
  up to about 5 minutes, until the next check arms the pause.
- The cause is not proved until a real early dispatch charges.
