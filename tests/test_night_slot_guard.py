"""IOG-26: checks on the real automations/iog_battery_guard.yaml (night slot restore + watchdog)."""

import json
import pathlib
import sys

import pytest

yaml = pytest.importorskip("yaml")
jinja2 = pytest.importorskip("jinja2")
from jinja2.nativetypes import NativeEnvironment  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
PATH = ROOT / "automations" / "iog_battery_guard.yaml"
sys.path.insert(0, str(ROOT / "scripts"))

START = "time.givtcp_sd2145g043_charge_start_time_slot_1"
END = "time.givtcp_sd2145g043_charge_end_time_slot_1"
SWITCH = "switch.givtcp_sd2145g043_enable_charge_schedule"
TARGET = "number.givtcp_sd2145g043_target_soc"
FC = "select.givtcp_sd2145g043_force_charge"
SOC = "sensor.givtcp_sd2145g043_soc"
HELPER = "input_number.iog_night_start_soc"
GOOD = {
    START: "23:30:00",
    END: "05:30:00",
    SWITCH: "on",
    TARGET: "92",
    FC: "Normal",
}
NIGHT = {"night_start": "23:30:00", "night_end": "05:30:00", "night_target": 92}


@pytest.fixture(scope="module")
def autos():
    text = PATH.read_text(encoding="utf-8")
    return {a["id"]: a for a in yaml.safe_load(text)}


def walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from walk(v)


def ev(tpl, states, extra=None):
    """Render a real HA template with fake states. Returns a native value."""
    env = NativeEnvironment()

    def is_number(v):
        try:
            float(v)
            return True
        except (TypeError, ValueError):
            return False

    env.globals.update(states=lambda e: states.get(e, "unknown"), is_number=is_number)
    return env.from_string(tpl).render(**{**NIGHT, **(extra or {})})


def ok(tpl, states, extra=None):
    return str(ev(tpl, states, extra)).strip() == "True"


def with_(**kw):
    s = dict(GOOD)
    for k, v in kw.items():
        s[globals()[k]] = v
    return s


WRONG = [
    with_(START="05:30:00", END="06:00:00"),  # the 08-12-26 failure
    with_(START="00:00:00"),
    with_(END="06:00:00"),
    with_(TARGET="100"),
    with_(TARGET="100.0"),
]
NOT_ACTIONABLE = [
    with_(START="unavailable"),
    with_(END="unknown"),
    with_(TARGET="unavailable"),
    with_(FC="Running"),
    with_(FC="30"),
    with_(FC="unavailable"),
]


# ---- the off-window automation ---------------------------------------------------------


def test_night_values_are_named_once(autos):
    off = autos["iog_offwindow_charge"]
    named = dict(off["variables"])
    assert ev(named.pop("night_target"), {}) == 92
    assert named == {k: v for k, v in NIGHT.items() if k != "night_target"}


def restore_step(off):
    return off["actions"][0]["then"][0]["repeat"]["sequence"][0]


def test_restore_runs_before_any_rearm_and_after_the_stop_block(autos):
    off = autos["iog_offwindow_charge"]
    seq = off["actions"][0]["then"][0]["repeat"]["sequence"]
    assert "if" in seq[0] and "choose" in seq[1]
    # the same step (YAML alias) runs in the stop block and after the loop only
    stop_then = off["actions"][1]["then"]
    assert stop_then[-1] is seq[0] and stop_then[-2] == {"delay": "00:00:45"}
    run_then = off["actions"][0]["then"]
    assert run_then[-1] is seq[0] and run_then[-2] == {"delay": "00:00:45"}
    # never an unconditional trailing restore (not every 5 minutes, 24/7)
    assert all(a is not seq[0] for a in off["actions"])


def test_restore_writes_only_what_differs_and_waits(autos):
    step = restore_step(autos["iog_offwindow_charge"])
    text = json.dumps(step)
    for act in ("time.set_value", "number.set_value", "persistent_notification.create"):
        assert act in text
    assert text.count('"condition": "template"') >= 4  # gate + one per entity
    waits = [d for d in walk(step) if "wait_template" in d]
    assert len(waits) == 1 and waits[0]["timeout"] == "00:02:00"


@pytest.mark.parametrize("states", WRONG)
def test_restore_gate_fires_when_slot_or_target_wrong(autos, states):
    gate = restore_step(autos["iog_offwindow_charge"])["if"][0]["value_template"]
    assert ok(gate, states)


@pytest.mark.parametrize("states", [GOOD, *NOT_ACTIONABLE])
def test_restore_gate_silent_when_right_or_unusable(autos, states):
    gate = restore_step(autos["iog_offwindow_charge"])["if"][0]["value_template"]
    assert not ok(gate, states)  # second run writes nothing; unknown writes nothing


def test_rearm_requires_night_slot(autos):
    off = autos["iog_offwindow_charge"]
    choose = off["actions"][0]["then"][0]["repeat"]["sequence"][1]["choose"][0]
    slot_conds = [c for c in choose["conditions"] if START in c["value_template"]]
    assert len(slot_conds) == 1
    tpl = slot_conds[0]["value_template"]
    assert ok(tpl, GOOD)
    for s in WRONG[:3]:
        assert not ok(tpl, s)  # slot wrong: never re-arm
    assert not ok(tpl, with_(START="unavailable"))


def test_force_start_is_only_the_rearm_branch(autos):
    off = autos["iog_offwindow_charge"]
    starts = [
        d
        for d in walk(off["actions"])
        if d.get("action") == "select.select_option" and d["data"]["option"] == "{{ mins }}"
    ]
    assert len(starts) == 1


# ---- the watchdog ----------------------------------------------------------------------


def check_branch(autos):
    return autos["iog_night_charge_watchdog"]["actions"][0]["choose"][1]


def test_watchdog_triggers(autos):
    w = autos["iog_night_charge_watchdog"]
    trig = w["triggers"]
    assert {"trigger": "time", "at": "23:00:00", "id": "check"} in trig
    assert {"trigger": "time", "at": "23:20:00", "id": "check"} in trig
    assert {"trigger": "homeassistant", "event": "start", "id": "check_start"} in trig
    assert {"trigger": "time", "at": "23:30:00", "id": "snapshot"} in trig
    assert w["variables"] == autos["iog_offwindow_charge"]["variables"]
    assert (w["mode"], w["max"], w["max_exceeded"]) == ("queued", 5, "silent")


@pytest.mark.parametrize(
    "states", [*WRONG, with_(SWITCH="off"), with_(START="05:30:00", END="05:30:00", SWITCH="off")]
)
def test_watchdog_fires_when_wrong(autos, states):
    tpl = check_branch(autos)["conditions"][1]["value_template"]
    assert ok(tpl, states)


@pytest.mark.parametrize("states", [GOOD, *NOT_ACTIONABLE, with_(SWITCH="unavailable")])
def test_watchdog_silent_when_right_running_or_unknown(autos, states):
    tpl = check_branch(autos)["conditions"][1]["value_template"]
    assert not ok(tpl, states)


def test_watchdog_fixes_every_part_then_notifies(autos):
    seq = check_branch(autos)["sequence"]
    text = json.dumps(seq)
    for act in ("time.set_value", "number.set_value", "switch.turn_on"):
        assert act in text
    assert "fixed" in text
    assert seq[-1]["sequence"][0]["action"] == "persistent_notification.create"


def test_snapshot_stores_soc_only_when_known(autos):
    snap = autos["iog_night_charge_watchdog"]["actions"][0]["choose"][0]
    assert {"condition": "trigger", "id": "snapshot"} in snap["conditions"]
    tpl = snap["conditions"][1]["value_template"]
    assert ok(tpl, {SOC: "55"})
    assert not ok(tpl, {SOC: "unavailable"})
    assert not ok(tpl, {})
    act = snap["sequence"][0]
    assert act["action"] == "input_number.set_value"
    assert act["target"]["entity_id"] == HELPER


# ---- the morning check -----------------------------------------------------------------


def morning(autos, soc_now, soc_start):
    m = autos["iog_night_charge_morning_check"]
    assert m["triggers"] == [{"trigger": "time", "at": "05:45:00"}]
    states = {SOC: soc_now, HELPER: soc_start}
    extra = {}
    for name, tpl in m["actions"][0]["variables"].items():
        extra[name] = ev(tpl, states, extra)
    return ok(m["actions"][1]["if"][0]["value_template"], states, extra)


@pytest.mark.parametrize(
    "now,start,want",
    [
        ("40", "40", True),  # no charge at all
        ("50", "35", True),  # gain 15, under 80
        ("79", "60", True),  # gain 19
        ("60", "40", False),  # gain 20
        ("92", "40", False),  # charged
        ("85", "85", False),  # high already, no gain needed
        ("80", "80", False),  # 80 is not under 80
        ("unavailable", "40", False),
        ("40", "unknown", False),
        ("unknown", "unavailable", False),
    ],
)
def test_morning_check(autos, now, start, want):
    assert morning(autos, now, start) is want


def test_morning_notify_has_both_values(autos):
    seq = autos["iog_night_charge_morning_check"]["actions"][1]["then"]
    text = json.dumps(seq)
    assert "did not charge last night" in text
    assert "soc_start" in text and "soc_now" in text


# ---- notify + deploy -------------------------------------------------------------------


def test_notify_reaches_persistent_and_every_mobile_app(autos):
    wd = check_branch(autos)["sequence"][-1]
    services = [a["action"] for a in wd["sequence"]]
    assert services[0] == "persistent_notification.create"
    mobile = {s for s in services if s.startswith("notify.mobile_app_")}
    assert mobile == {
        "notify.mobile_app_tonys_iphone_16e",
        "notify.mobile_app_tonys_iphone_se",
        "notify.mobile_app_tonys_ipad_pro_2",
    }
    for a in wd["sequence"][1:]:
        assert a["continue_on_error"] is True  # a removed device must not stop the rest
    morning_last = autos["iog_night_charge_morning_check"]["actions"][1]["then"][-1]
    assert morning_last is wd  # one shared notify step


def test_push_script_sends_the_new_automations():
    import ha_push_automations as push

    ids = [a["id"] for a in push.render(PATH.read_text(encoding="utf-8"), "abc")]
    assert "iog_night_charge_watchdog" in ids and "iog_night_charge_morning_check" in ids


def test_helper_is_created_by_the_card_script():
    import ha_inverter_card as card

    assert "iog_night_start_soc" in card.NUM_HELPERS
    h = yaml.safe_load(
        (ROOT / "ha" / "helpers" / "input_number_iog_night_start_soc.yaml").read_text()
    )
    assert h["iog_night_start_soc"]["max"] == 100


def test_automation_file_has_lf_endings():
    assert b"\r" not in PATH.read_bytes()


# ---- review fixes (IOG-26) -------------------------------------------------------------


def test_delay_before_rearm_after_a_force_ends(autos):
    seq = autos["iog_offwindow_charge"]["actions"][0]["then"][0]["repeat"]["sequence"]
    last = seq[-1]  # "our force ended" branch: wait 45 s, next pass re-reads slot 1
    assert {"delay": "00:00:45"} in last["then"]
    # the next pass restores first and the re-arm still needs the night slot
    assert "if" in seq[0] and "choose" in seq[1]


def test_user_stop_still_cleared_on_the_off_window_path(autos):
    last = autos["iog_offwindow_charge"]["actions"][-1]
    assert last["then"][0]["target"]["entity_id"] == "input_boolean.iog_offwindow_user_stop"


def test_every_slot_write_continues_on_error(autos):
    n = 0
    for name in ("iog_offwindow_charge", "iog_night_charge_watchdog"):
        for d in walk(autos[name]["actions"]):
            if d.get("action") in ("time.set_value", "number.set_value", "switch.turn_on"):
                n += 1
                assert d["continue_on_error"] is True
    assert n >= 7  # restore step (alias walked 3x) + watchdog


def fix_vars(autos, states, trig_id):
    seq = check_branch(autos)["sequence"]
    var_step = [s for s in seq if isinstance(s, dict) and "still_wrong" in s.get("variables", {})]
    assert len(var_step) == 1
    extra = {"trigger": {"id": trig_id}, "was": "slot 05:30:00-06:00:00"}
    for name, tpl in var_step[0]["variables"].items():
        extra[name] = ev(tpl, states, extra)
    return extra


def test_watchdog_reads_back_after_writes(autos):
    seq = check_branch(autos)["sequence"]
    i_wait = next(i for i, s in enumerate(seq) if "wait_template" in s)
    i_var = next(i for i, s in enumerate(seq) if "still_wrong" in s.get("variables", {}))
    writes = [
        i
        for i, s in enumerate(seq)
        if json.dumps(s).count("set_value") or "switch" in json.dumps(s)
    ]
    assert max(w for w in writes if w < i_wait) < i_wait < i_var
    assert seq[i_wait]["timeout"] == "00:01:00" and seq[i_wait]["continue_on_timeout"] is True


def test_watchdog_says_could_not_fix_when_still_wrong(autos):
    bad = with_(START="05:30:00", END="06:00:00")
    v = fix_vars(autos, bad, "check")
    assert v["still_wrong"] is True
    assert "could NOT fix the night slot" in v["notify_message"]
    assert "COULD" not in v["notify_title"] and "NOT fix" in v["notify_title"]
    assert "fixed the night charge" not in v["notify_message"]


def test_watchdog_says_fixed_when_read_back_is_right(autos):
    v = fix_vars(autos, GOOD, "check")
    assert v["still_wrong"] is False
    assert v["notify_title"] == "IOG night charge fixed"
    assert "fixed the night charge setup" in v["notify_message"]


@pytest.mark.parametrize(
    "trig,has,hasnt",
    [
        ("check", "before 23:30:00", "after HA restart"),
        ("check_start", "after HA restart", "before 23:30:00"),
    ],
)
def test_watchdog_message_matches_trigger(autos, trig, has, hasnt):
    for states in (GOOD, with_(START="00:00:00")):
        msg = fix_vars(autos, states, trig)["notify_message"]
        assert has in msg and hasnt not in msg


def test_watchdog_check_branch_takes_both_check_ids(autos):
    cond = check_branch(autos)["conditions"][0]
    assert cond == {"condition": "trigger", "id": ["check", "check_start", "target"]}


# ---- IOG-31: the night target setting ----------------------------------------------------

NT = "input_number.iog_night_target"


@pytest.mark.parametrize(
    "value,want",
    [
        ("80", 80),
        ("80.0", 80),
        ("20", 20),
        ("100", 100),
        ("19", 92),  # the helper min: not set
        ("101", 92),
        ("unknown", 92),
        ("unavailable", 92),
        ("abc", 92),
        (None, 92),
    ],
)
def test_night_target_template(autos, value, want):
    tpl = autos["iog_night_charge_watchdog"]["variables"]["night_target"]
    assert ev(tpl, {} if value is None else {NT: value}) == want


def test_target_change_reaches_the_watchdog(autos):
    w = autos["iog_night_charge_watchdog"]
    trig = next(t for t in w["triggers"] if t.get("id") == "target")
    assert trig["entity_id"] == NT
    assert "target" in check_branch(autos)["conditions"][0]["id"]
    gate = check_branch(autos)["conditions"][1]["value_template"]
    assert ok(gate, GOOD, {"night_target": 80})
    assert not ok(gate, with_(FC="30", TARGET="100"), {"night_target": 80})  # force runs


@pytest.mark.parametrize(
    "trig,states,failed,notify",
    [
        ("target", GOOD, False, False),
        ("target", GOOD, True, True),
        ("target", with_(START="00:00:00"), False, True),
        ("check", GOOD, False, True),
    ],
)
def test_no_alert_for_the_owners_own_change(autos, trig, states, failed, notify):
    seq = check_branch(autos)["sequence"]
    own = ev(seq[0]["variables"]["own_change"], states, {"trigger": {"id": trig}})
    cond = seq[-2]["value_template"]
    assert ok(cond, states, {"own_change": own, "still_wrong": failed}) is notify


def test_restore_reads_the_target_again_after_a_force(autos):
    off = autos["iog_offwindow_charge"]
    for then in (off["actions"][0]["then"], off["actions"][1]["then"]):
        assert then[-3]["variables"]["night_target"] == off["variables"]["night_target"]


@pytest.mark.parametrize("target,now,want", [("60", "58", False), ("60", "57", True)])
def test_morning_check_with_a_low_target(autos, target, now, want):
    m = autos["iog_night_charge_morning_check"]
    states = {SOC: now, HELPER: "50", NT: target}
    extra = {}
    for name, tpl in m["actions"][0]["variables"].items():
        extra[name] = ev(tpl, states, extra)
    assert ok(m["actions"][1]["if"][0]["value_template"], states, extra) is want
