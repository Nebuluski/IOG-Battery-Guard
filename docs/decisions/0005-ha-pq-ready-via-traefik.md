# 0005 — Make Home Assistant PQ ready through a Traefik front

- **Date:** 2026-12-10
- **Status:** Accepted
- **Deciders:** Owner, Claude session

## Context
Net-Audit check PQ-G13 (NETAUD-227) found two plain services on HA `haos`
(192.168.0.126). Port 8123 serves plain HTTP. The Mosquitto add-on exposes 1883
plain, and 8883 is refused. On 05-12-26 the owner asked that every service be PQ
ready (post-quantum key exchange).

Limits:
- HA must stay on VLAN 1 with its IP unchanged.
- HAOS has no host firewall.
- The router cannot filter same-VLAN traffic. A rule "8123 closed from Default
  LAN" is not possible.

Card: IOG-25. Related: NETAUD-227, SVC-516.

## Decision
Do it in four stages.

**A (IOG).** Make a read-only survey of the LAN clients of 8123 and of the
Mosquitto clients. Our scripts already read `HA_URL`, so no code change.

**B (Homelab-Services, SVC-516).** Add a Traefik file-provider route on
svc-web01 (10.0.60.191):
- Host `hass.lab.webber-family.org.uk`, wildcard cert, websocket on.
- TLS group X25519MLKEM768.
- Backend `http://192.168.0.126:8123`.
- Add DNS with `unifi-dns.ps1` when the route is up.
- `ha.lab` stays on .126.

**C (IOG + owners).**
- Set HA `http` with `trusted_proxies` 10.0.60.191 and `use_x_forwarded_for`.
  Run `ha core check` before the restart.
- Move clients to `https://hass.lab.webber-family.org.uk`: IOG `.env`, the
  svc-jobs01 alarm job, pvepbs shelf jobs, Claudia, Kuma, the phone app,
  Homepage. Set `internal_url`.
- Proof: 48 h with no direct :8123 hits.

**D (adversarial check first).**
- Remove the Mosquitto host port 1883. GivTCP uses the internal hassio network.
- The router rule script allows 8123 and 1883 cross-VLAN only from 10.0.60.191.
- Point `ha.lab` at Traefik.
- Optional D2: HA native TLS on 8123 with a private cert that Traefik pins
  (pattern: Homelab-Services ADR 0168). It has the highest lockout risk.
  Recovery: HAOS console or SSH add-on, Nabu Casa as break-glass.

Pass test proposed to Net-Audit:
- A TLS probe of `hass.lab` shows X25519MLKEM768.
- 8123 and 1883 are closed cross-VLAN, except from Traefik.
- The Mosquitto host port 1883 is removed.

## Alternatives considered
- **HA native TLS only** — rejected. HA's Python TLS has no PQ group control,
  and the lockout risk is high.
- **Leave as is** — rejected. It fails PQ-G13.

## Consequences
- The HA restart in stage C is the first lockout risk.
- A wrong router rule cuts a client on another VLAN.
- Rollback: restore the add-on port, revert the HA yaml, run the rule script
  with `-Rollback`.
- Stage D runs only after the adversarial check and the owner's go.
