"""IOG-21/IOG-30: push the iog_ helpers + scripts to HA and put the inverter control card on Home.

Usage: py -3 scripts/ha_inverter_card.py --octopus-account a_xxxxxxxx [--no-save] [--help]
Reads HA_BASE_URL and HA_TOKEN from <repo root>/.env. Reads YAML from ha/.
Never prints the token. Safe to run twice: each helper is created only if missing
(defaults set on creation), scripts are overwritten, and the card is replaced, not stacked.
IOG-30: it also enables the Power Up event and calendar entities, but only when the
entity registry says they are disabled by the integration.
Needs: pip install websocket-client pyyaml
"""

import argparse
import datetime
import json
import pathlib
import re
import sys
import time
import urllib.request

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
HA_DIR = ROOT / "ha"
ENV = ROOT / ".env"
BACKUPS = ROOT / "ha" / "backups"
MARK = "Inverter controls"
BOOL_HELPERS = ("iog_offwindow_owned", "iog_offwindow_user_stop")
NUM_HELPERS = ("iog_night_start_soc",)  # IOG-26: SOC at 23:30, read by the morning check
# IOG-30: Saving Sessions helpers. One YAML file per domain: ha/helpers/<domain>_saving_sessions.yaml
SS_HELPERS = {
    "input_boolean": (
        "iog_off_all",
        "iog_off_guard",
        "iog_off_smart_charge",
        "iog_off_power_down",
        "iog_off_auto_join",
        "iog_off_ev_block",
        "iog_off_power_up",
        "iog_zappi_stopped",
        "iog_power_up_joined",
    ),
    "input_number": ("iog_reserve_soc", "iog_session_load_kw", "iog_night_target"),
    "input_text": (
        "iog_power_down_last_code",
        "iog_power_up_last_code",
        "iog_ev_block_skip",
        "iog_alert_told",
        "iog_power_up_ev_told",
        "iog_power_up_tk_told",
    ),
    "input_datetime": (
        "iog_hold_until",
        "iog_ev_restore_at",
        "iog_power_up_until",
        "iog_power_up_deadline",
    ),
    "input_select": ("iog_zappi_saved_mode",),
}
ACCOUNT_PLACEHOLDER = "<octopus_account>"
ACCOUNT_RE = re.compile(r"^a_[0-9a-z]{8}$")
SCRIPT_IDS = ("iog_force_charge", "iog_force_export", "iog_force_stop")
P = "givtcp_sd2145g043"
FC, FE = f"select.{P}_force_charge", f"select.{P}_force_export"


def read_env(path):
    """Return KEY=VALUE pairs from an env file. Empty or missing file gives {}."""
    if not path.is_file():
        return {}
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def load_yaml(rel, account=None):
    """Load a YAML file under ha/. With an account, <octopus_account> is replaced first."""
    text = (HA_DIR / rel).read_text(encoding="utf-8")
    if account:
        text = text.replace(ACCOUNT_PLACEHOLDER, account)
    return yaml.safe_load(text)


def power_up_entities(account):
    """The Power Up entities that ship disabled in the entity registry."""
    return (
        f"event.octopus_energy_{account}_octoplus_power_up_events",
        f"calendar.octopus_energy_{account}_octoplus_power_up",
    )


DEFAULT_KEY = "x_default"
# How each helper type gets its default after creation (never `initial`: HA resets a
# helper with `initial` at every restart).
SET_DEFAULT = {
    "input_boolean": ("turn_off", lambda hid, v: {}),
    "input_number": ("set_value", lambda hid, v: {"value": v}),
    "input_text": ("set_value", lambda hid, v: {"value": v}),
    "input_select": ("select_option", lambda hid, v: {"option": v}),
    "input_datetime": ("set_datetime", lambda hid, v: {"datetime": v}),
}


def slug(name):
    """The id HA builds from a helper name: lower case, runs of other characters become _."""
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def missing_entities(ha):
    """Every Saving Sessions helper entity id that get_states does not list."""
    r = ha.call({"type": "get_states"})
    have = {s["entity_id"] for s in (r.get("result") or [])} if r.get("success") else set()
    return [f"{d}.{i}" for d, ids in SS_HELPERS.items() for i in ids if f"{d}.{i}" not in have]


def create_ss_helpers(ha):
    """Create each missing Saving Sessions helper, then set its default by a service call.

    HA builds the entity id from the NAME sent to <domain>/create, never from the YAML key.
    So create with name = id with spaces (the slug equals the id), then <domain>/update with
    the friendly name (update does not change the entity id). An existing helper is matched
    on id only and never touched. If the create worked but the default could not be set,
    print the helper and value to fix, and return False. After all creates, every helper
    entity must exist in get_states, else return False and name each one.
    """
    ok = True
    for domain, ids in SS_HELPERS.items():
        conf = load_yaml(f"helpers/{domain}_saving_sessions.yaml")
        existing = ha.call({"type": f"{domain}/list"}).get("result") or []
        for hid in ids:
            h = {k: v for k, v in conf[hid].items() if k != DEFAULT_KEY}
            if any(e.get("id") == hid for e in existing):
                print(f"helper {domain}.{hid}: exists (left as is)")
                continue
            plain = hid.replace("_", " ")
            if slug(plain) != hid:
                print(f"helper {domain}.{hid}: FAILED name {plain!r} does not slug to the id")
                ok = False
                continue
            r = ha.call({"type": f"{domain}/create", **{**h, "name": plain}})
            made = r.get("result") or {}
            if not r.get("success") or not made.get("id"):
                print(f"helper {domain}.{hid}: FAILED {r.get('error')}")
                ok = False
                continue
            r = ha.call({"type": f"{domain}/update", f"{domain}_id": made["id"], **h})
            if not r.get("success"):
                print(
                    f"helper {domain}.{hid}: created but the friendly name FAILED "
                    f"({r.get('error')}); the entity id is right"
                )
                ok = False
            default = conf[hid].get(DEFAULT_KEY)
            service, data = SET_DEFAULT[domain]
            r = ha.call(
                {
                    "type": "call_service",
                    "domain": domain,
                    "service": service,
                    "service_data": {"entity_id": f"{domain}.{hid}", **data(hid, default)},
                }
            )
            if r.get("success"):
                print(f"helper {domain}.{hid}: created, default set")
            else:
                print(
                    f"helper {domain}.{hid}: created but the DEFAULT FAILED ({r.get('error')}). "
                    f"FIX: set {domain}.{hid} to {default!r} by hand "
                    f"(Developer Tools > Actions: {domain}.{service})."
                )
                ok = False
    gone = missing_entities(ha)
    for _ in range(2):
        if not gone:
            break
        time.sleep(2)
        gone = missing_entities(ha)
    for eid in gone:
        print(f"helper {eid}: MISSING after create (the entity id is wrong or HA did not make it)")
    return ok and not gone


def enable_power_up_entities(ha, account):
    """Enable a Power Up entity only if it is disabled by the integration. Returns True if ok."""
    ok = True
    for eid in power_up_entities(account):
        r = ha.call({"type": "config/entity_registry/get", "entity_id": eid})
        ent = r.get("result") or {} if r.get("success") else {}
        if not ent:
            print(f"entity {eid}: not in the registry (left as is)")
        elif ent.get("disabled_by") != "integration":
            print(f"entity {eid}: not disabled by the integration (left as is)")
        else:
            r = ha.call(
                {"type": "config/entity_registry/update", "entity_id": eid, "disabled_by": None}
            )
            good = bool(r.get("success"))
            print(f"entity {eid}: " + ("enabled" if good else f"FAILED {r.get('error')}"))
            ok = ok and good
    return ok


def insert_card(conf, card):
    """Put card under the GivTCP power overview on the default view. Replaces an old copy."""
    view = next((v for v in conf.get("views") or [] if v.get("path") == "default_view"), None)
    if view is None:
        raise ValueError("no view with path 'default_view' in the dashboard")
    if view.get("cards") is None:
        raise ValueError("default_view has no 'cards' key (sections view?); refusing to edit it")
    cards = [
        c
        for c in view["cards"]
        if not (
            c.get("type") == "vertical-stack" and (c.get("cards") or [{}])[0].get("heading") == MARK
        )
    ]
    givtcp = [
        i for i, c in enumerate(cards[:4]) if str(c.get("type", "")).startswith("custom:givtcp-")
    ]
    idx = max(givtcp) if givtcp else 0
    cards.insert(idx + 1, card)
    view["cards"] = cards
    return idx + 1


class Ha:
    def __init__(self, base, token):
        import websocket

        self.base, self.token, self.n = base, token, 0
        self.ws = websocket.create_connection(
            base.replace("http", "ws", 1) + "/api/websocket", timeout=30
        )
        self.ws.recv()
        self.ws.send(json.dumps({"type": "auth", "access_token": token}))
        if json.loads(self.ws.recv())["type"] != "auth_ok":
            raise RuntimeError("HA auth failed")

    def call(self, msg):
        self.n += 1
        msg["id"] = self.n
        self.ws.send(json.dumps(msg))
        while True:
            r = json.loads(self.ws.recv())
            if r.get("id") == self.n:
                return r

    def rest(self, method, path, body=None):
        req = urllib.request.Request(
            self.base + path,
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status

    def state(self, eid):
        r = self.call({"type": "get_states"})
        if not r.get("success"):
            raise RuntimeError(f"get_states failed: {r.get('error')}")
        for s in r.get("result") or []:
            if s["entity_id"] == eid:
                return s["state"]
        return None

    def lovelace(self, url_path):
        m = {"type": "lovelace/config"}
        if url_path:
            m["url_path"] = url_path
        return self.call(m).get("result")

    def save(self, url_path, conf):
        m = {"type": "lovelace/config/save", "config": conf}
        if url_path:
            m["url_path"] = url_path
        return self.call(m)


def parse_args(argv):
    """Parse flags. An unknown flag exits 2; --help exits 0. Both happen before any I/O."""
    ap = argparse.ArgumentParser(
        prog="ha_inverter_card.py",
        description="Push the iog_ helper + scripts to HA and put the inverter card on Home.",
    )
    ap.add_argument("--no-save", action="store_true", help="skip the dashboard backup and save")
    ap.add_argument(
        "--octopus-account",
        required=True,
        help="Octopus account part of the Octopus entity ids, lower case, form a_xxxxxxxx",
    )
    return ap.parse_args(argv)


def main(argv):
    args = parse_args(argv)
    no_save = args.no_save
    account = args.octopus_account.strip()
    if not ACCOUNT_RE.match(account):
        print("error: --octopus-account must look like a_xxxxxxxx (lower case)", file=sys.stderr)
        return 2
    cfg = read_env(ENV)
    base, token = cfg.get("HA_BASE_URL", "").rstrip("/"), cfg.get("HA_TOKEN", "")
    if not base or not token:
        print("error: set HA_BASE_URL and HA_TOKEN in .env", file=sys.stderr)
        return 2
    ok = True
    ha = Ha(base, token)

    # 1. helper (created only if missing)
    helper = load_yaml("helpers/input_select_iog_force_duration.yaml")["iog_force_duration"]
    existing = ha.call({"type": "input_select/list"}).get("result") or []
    if any(
        h.get("id") == "iog_force_duration" or h.get("name") == helper["name"] for h in existing
    ):
        print("helper: exists (left as is)")
    else:
        r = ha.call({"type": "input_select/create", **helper})
        print("helper: created" if r.get("success") else f"helper: FAILED {r.get('error')}")
        ok = ok and bool(r.get("success"))

    # 1b. input_booleans the off-window automation (IOG-23) keeps its state in
    booleans = ha.call({"type": "input_boolean/list"}).get("result") or []
    for bid in BOOL_HELPERS:
        bh = load_yaml(f"helpers/input_boolean_{bid}.yaml")[bid]
        if any(h.get("id") == bid or h.get("name") == bh["name"] for h in booleans):
            print(f"helper {bid}: exists (left as is)")
            continue
        r = ha.call({"type": "input_boolean/create", **bh})
        print(
            f"helper {bid}: created"
            if r.get("success")
            else f"helper {bid}: FAILED {r.get('error')}"
        )
        ok = ok and bool(r.get("success"))

    # 1c. input_numbers the night charge check (IOG-26) keeps its state in
    numbers = ha.call({"type": "input_number/list"}).get("result") or []
    for nid in NUM_HELPERS:
        nh = load_yaml(f"helpers/input_number_{nid}.yaml")[nid]
        if any(h.get("id") == nid or h.get("name") == nh["name"] for h in numbers):
            print(f"helper {nid}: exists (left as is)")
            continue
        r = ha.call({"type": "input_number/create", **nh})
        print(
            f"helper {nid}: created"
            if r.get("success")
            else f"helper {nid}: FAILED {r.get('error')}"
        )
        ok = ok and bool(r.get("success"))

    # 1d. IOG-30: Saving Sessions helpers and the disabled Power Up entities
    ok = create_ss_helpers(ha) and ok
    ok = enable_power_up_entities(ha, account) and ok

    # 2. scripts (overwritten)
    for sid in SCRIPT_IDS:
        body = load_yaml(f"scripts/{sid}.yaml")[sid]
        st = ha.rest("POST", f"/api/config/script/config/{sid}", body)
        print(f"script {sid}: HTTP {st}")
        ok = ok and st == 200
    time.sleep(3)

    # 3. dry runs: no inverter change
    try:
        before = (ha.state(FC), ha.state(FE))
    except RuntimeError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if None in before:
        print(
            f"error: force select entity missing ({FC} / {FE}); cannot check state", file=sys.stderr
        )
        return 1
    for sid in SCRIPT_IDS:
        r = ha.call(
            {
                "type": "call_service",
                "domain": "script",
                "service": sid,
                "service_data": {"dry_run": True},
            }
        )
        print(f"dry run {sid}: success={r.get('success')} {r.get('error', '')}")
        ok = ok and bool(r.get("success"))
    time.sleep(2)
    try:
        after = (ha.state(FC), ha.state(FE))
    except RuntimeError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if None in after:
        print("error: force select entity missing after dry runs", file=sys.stderr)
        return 1
    print(f"force selects unchanged={before == after}")
    ok = ok and before == after

    # 4. card (backup first)
    card = load_yaml("dashboard/inverter-controls.yaml", account)
    d0 = ha.lovelace(None)
    if not d0 or "views" not in d0:
        print("error: dashboard config empty or not storage mode", file=sys.stderr)
        return 1
    if not no_save:
        BACKUPS.mkdir(parents=True, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y-%m-%dT%H-%M-%S")
        (BACKUPS / f"lovelace_default_{stamp}.json").write_text(
            json.dumps(d0, indent=1), encoding="utf-8"
        )
        try:
            pos = insert_card(d0, card)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        r = ha.save(None, d0)
        print(f"saved default: success={r.get('success')} card at index {pos} {r.get('error', '')}")
        ok = ok and bool(r.get("success"))
        d1 = ha.lovelace("lovelace")
        if d1 and json.dumps(d1, sort_keys=True) != json.dumps(ha.lovelace(None), sort_keys=True):
            (BACKUPS / f"lovelace_lovelace_{stamp}.json").write_text(
                json.dumps(d1, indent=1), encoding="utf-8"
            )
            try:
                pos = insert_card(d1, card)
            except ValueError as e:
                print(f"error: {e}", file=sys.stderr)
                return 1
            r = ha.save("lovelace", d1)
            print(f"saved lovelace (separate store): success={r.get('success')} index {pos}")
            ok = ok and bool(r.get("success"))
        print("backup stamp:", stamp)
    ha.ws.close()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
