"""IOG-30: checks on the real automations (Saving Sessions, reserve, Zappi, guard, Power Up).

The real Jinja templates are rendered from the YAML with a small fake of states, state_attr,
is_state, as_timestamp and now. No network, no port.
"""

import datetime
import importlib.util
import json
import pathlib
import re
import types

import pytest

yaml = pytest.importorskip("yaml")
jinja2 = pytest.importorskip("jinja2")
from jinja2.nativetypes import NativeEnvironment  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
GUARD_PATH = ROOT / "automations" / "iog_battery_guard.yaml"
SS_PATH = ROOT / "automations" / "iog_saving_sessions.yaml"
ACC, DEV = "a_0a1b2c3d", "dev0001"
PD = f"event.octopus_energy_{ACC}_octoplus_power_down_events"
PU = f"event.octopus_energy_{ACC}_octoplus_power_up_events"
DISPATCH = f"binary_sensor.octopus_energy_{DEV}_intelligent_dispatching"
RES = "number.givtcp_sd2145g043_battery_power_reserve"
SOC = "sensor.givtcp_sd2145g043_soc"
ZMODE = "select.myenergi_zappi_16103438_charge_mode"
ZPLUG = "sensor.myenergi_zappi_16103438_plug_status"
ZPOW = "sensor.myenergi_zappi_16103438_power_ct_internal_load"
NOW = datetime.datetime(2026, 12, 22, 15, 0, tzinfo=datetime.timezone.utc)
SEC = datetime.timedelta


def load(path):
    text = path.read_text(encoding="utf-8").replace("<octopus_account>", ACC)
    return {a["id"]: a for a in yaml.safe_load(text.replace("<octopus_device>", DEV))}


@pytest.fixture(scope="module")
def autos():
    return {**load(GUARD_PATH), **load(SS_PATH)}


def walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from walk(v)


def at(minutes, now=NOW):
    return (now + SEC(minutes=minutes)).isoformat()


def session(start_min, length_min=60, now=NOW, **extra):
    return {"id": 1, "start": at(start_min, now), "end": at(start_min + length_min, now), **extra}


def ha_as_timestamp(v, default=None):
    if isinstance(v, datetime.datetime):
        return v.timestamp()
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    if isinstance(v, str):
        try:
            return datetime.datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return default
    return default


class Fake:
    """states / attrs / last_changed, as HA would give them to a template."""

    def __init__(self, states=None, attrs=None, changed=None, now=NOW):
        self.s, self.a, self.c, self.now = states or {}, attrs or {}, changed or {}, now

    def env(self):
        if getattr(self, "_env", None) is not None:
            return self._env
        env = self._env = NativeEnvironment()
        self._tpl = {}
        fake = self

        class States:
            def __call__(self, e):
                return fake.s.get(e, "unknown")

            def __getattr__(self, domain):
                def obj(name):
                    eid = f"{domain}.{name}"
                    if eid not in fake.s and eid not in fake.c:
                        return None  # HA gives None for a missing entity
                    return types.SimpleNamespace(last_changed=fake.c.get(eid))

                return _Dom(obj)

        class _Dom:
            def __init__(self, f):
                self.f = f

            def __getattr__(self, name):
                return self.f(name)

        def is_number(v):
            try:
                float(v)
                return True
            except (TypeError, ValueError):
                return False

        env.filters["timestamp_custom"] = lambda v, f="%H:%M", local=True: (
            datetime.datetime.fromtimestamp(float(v), datetime.timezone.utc).strftime(f)
        )
        env.globals.update(
            states=States(),
            state_attr=lambda e, a: self.a.get(e, {}).get(a),
            is_state=lambda e, s: self.s.get(e, "unknown") == s,
            is_number=is_number,
            as_timestamp=ha_as_timestamp,
            now=lambda: self.now,
            timedelta=datetime.timedelta,
        )
        return env

    def render(self, tpl, ctx=None):
        env = self.env()
        if tpl not in self._tpl:
            self._tpl[tpl] = env.from_string(tpl)
        return self._tpl[tpl].render(**(ctx or {}))

    def variables(self, block, ctx=None):
        """Render a `variables:` block in order, like HA does. Returns the context."""
        ctx = dict(ctx or {})
        for k, v in block.items():
            ctx[k] = self.render(v, ctx) if isinstance(v, str) and ("{{" in v or "{%" in v) else v
        return ctx

    def truth(self, tpl, ctx=None):
        return self.render(tpl, ctx) in (True, "True", "true")


def vars_of(auto):
    return auto["actions"][0]["variables"]


# ---- iog_reserve_manager ----------------------------------------------------------------


def reserve(
    autos,
    base="10",
    soc="55",
    cur="4",
    load=None,
    joined="default",
    ev="2026-12-22T14:55:00+00:00",
    hold_until=0,
    off=(),
    now=NOW,
):
    if joined == "default":
        joined = [session(60, now=now)]
    states = {
        "input_number.iog_reserve_soc": base,
        SOC: soc,
        RES: cur,
        PD: ev,
        "input_number.iog_session_load_kw": load or "unknown",
        **{f"input_boolean.{o}": "on" for o in off},
    }
    attrs = {PD: {} if ev == "unavailable" else {"joined_events": joined}}
    attrs["input_datetime.iog_hold_until"] = {"timestamp": hold_until}
    fake = Fake(states, attrs, now=now)
    return fake.variables(vars_of(autos["iog_reserve_manager"])), fake


def wv(ctx):
    return ctx["write_val"]


def test_reserve_manager_has_the_right_triggers_and_mode(autos):
    a = autos["iog_reserve_manager"]
    assert a["mode"] == "restart"
    t = a["triggers"]
    assert {"trigger": "time_pattern", "minutes": "/5"} in t
    assert {"trigger": "state", "entity_id": PD} in t
    assert {"trigger": "homeassistant", "event": "start"} in t
    watched = next(x["entity_id"] for x in t if isinstance(x.get("entity_id"), list))
    assert set(watched) == {
        "input_number.iog_reserve_soc",
        "input_boolean.iog_off_all",
        "input_boolean.iog_off_power_down",
    }


def test_hold_level_maths(autos):
    # 1 h x 1.8 kW / 16.384 kWh = 10.99 % -> 11, plus base 10 plus 5 = 26
    ctx, _ = reserve(autos)
    assert ctx["hold_level"] == 26 and ctx["target"] == 26 and wv(ctx) == 26


def test_hold_level_uses_the_load_helper_and_session_length(autos):
    ctx, _ = reserve(autos, load="2.6", joined=[session(60, 120)])
    # 2 h x 2.6 / 16.384 = 31.74 -> 32; 10 + 32 + 5 = 47
    assert ctx["hold_level"] == 47


def test_hold_is_capped_at_95(autos):
    ctx, _ = reserve(autos, base="90", joined=[session(60, 180)], soc="100")
    assert ctx["hold_level"] == 95 and wv(ctx) == 95


def test_base_above_cap_is_never_lowered_by_the_cap(autos):
    ctx, _ = reserve(autos, base="96", soc="100", cur="96")
    assert ctx["hold_level"] == 96


def test_no_hold_above_soc(autos):
    ctx, _ = reserve(autos, soc="20", cur="4")
    assert wv(ctx) == 20  # target 26, SOC 20


def test_no_downward_ratchet_as_soc_falls(autos):
    ctx, _ = reserve(autos, soc="15", cur="20")
    assert wv(ctx) is None  # cand 15 is below the present 20: write nothing


def test_no_write_when_already_at_target(autos):
    ctx, _ = reserve(autos, soc="80", cur="26")
    assert wv(ctx) is None


def test_hold_raised_again_when_soc_rises(autos):
    ctx, _ = reserve(autos, soc="40", cur="20")
    assert wv(ctx) == 26


def test_session_beyond_12_hours_is_not_held(autos):
    ctx, _ = reserve(autos, joined=[session(13 * 60)], cur="4")
    assert ctx["sess_start"] is None and wv(ctx) == 10  # base, raised from 4


def test_release_at_session_start(autos):
    # the session is running now: no future start, so the target is the base
    ctx, _ = reserve(autos, joined=[session(-1)], cur="26", soc="60")
    assert ctx["sess_start"] is None and wv(ctx) == 10


def test_release_when_session_cancelled(autos):
    ctx, fake = reserve(autos, joined=[], cur="26", soc="60", hold_until=NOW.timestamp() + 3600)
    assert ctx["ev_known"] is True and ctx["freeze"] is False and wv(ctx) == 10


def test_release_when_event_unavailable_and_hold_expired(autos):
    ctx, _ = reserve(autos, ev="unavailable", cur="26", soc="60", hold_until=NOW.timestamp() - 5)
    assert ctx["ev_known"] is False and ctx["freeze"] is False and wv(ctx) == 10


def test_event_unavailable_keeps_reserve_until_known_start(autos):
    ctx, _ = reserve(autos, ev="unavailable", cur="26", soc="60", hold_until=NOW.timestamp() + 600)
    assert ctx["freeze"] is True and wv(ctx) is None


def test_missing_joined_list_counts_as_unknown(autos):
    ctx, _ = reserve(autos, joined=None, cur="26", soc="60", hold_until=NOW.timestamp() + 600)
    assert ctx["ev_known"] is False and wv(ctx) is None


@pytest.mark.parametrize(
    "kw",
    [
        {"soc": "unknown"},
        {"soc": "unavailable"},
        {"cur": "unknown"},
        {"cur": "unavailable"},
        {"base": "unknown"},
        {"base": "unavailable"},
    ],
)
def test_unknown_inputs_write_nothing(autos, kw):
    ctx, _ = reserve(autos, **kw)
    assert wv(ctx) is None


def test_unknown_load_defaults_to_1_8(autos):
    ctx, _ = reserve(autos, load=None)
    assert ctx["load"] == 1.8


PAST_HOLD = NOW.timestamp() - 100  # a hold recorded earlier (after 2001: "pending")


def test_off_power_down_alone_gives_back_the_base_and_keeps_it(autos):
    ctx, _ = reserve(autos, off=("iog_off_power_down",), cur="26", soc="60")
    assert ctx["allowed"] is False and ctx["target"] == 10 and wv(ctx) == 10
    ctx, _ = reserve(autos, off=("iog_off_power_down",), cur="4", soc="60")
    assert wv(ctx) == 10  # the base is still kept


def test_off_all_releases_a_running_hold_to_the_base(autos):
    ctx, _ = reserve(autos, off=("iog_off_all",), cur="26", soc="60", hold_until=PAST_HOLD)
    assert ctx["pending"] is True and wv(ctx) == 10


def test_off_all_writes_nothing_once_released_or_never_held(autos):
    for kw in (
        {"cur": "26", "hold_until": 0},  # no hold recorded: the owner's value stays
        {"cur": "4", "hold_until": PAST_HOLD},  # released already: never raised
        {"cur": "10", "hold_until": PAST_HOLD},
        {"cur": "50", "hold_until": 946684800},  # the 2000-01-01 default is "no hold"
    ):
        ctx, _ = reserve(autos, off=("iog_off_all",), soc="60", **kw)
        assert wv(ctx) is None, kw


def test_off_all_retries_until_the_reserve_reads_back(autos):
    ctx, _ = reserve(autos, off=("iog_off_all",), cur="26", soc="60", hold_until=PAST_HOLD)
    assert wv(ctx) == 10
    ctx, _ = reserve(autos, off=("iog_off_all",), cur="10", soc="60", hold_until=PAST_HOLD)
    assert wv(ctx) is None


def reserve_steps(autos):
    steps = autos["iog_reserve_manager"]["actions"]
    return steps[1], steps[2], steps[-1]  # record, write, clear


def test_hold_until_is_recorded_before_the_write(autos):
    record, write, _ = reserve_steps(autos)
    assert record["then"][0]["data"] == {"timestamp": "{{ sess_start | int }}"}
    assert "number.set_value" in json.dumps(write)
    ctx, fake = reserve(autos, hold_until=0)
    assert fake.truth(record["if"][0]["value_template"], ctx) is True
    ctx, fake = reserve(autos, hold_until=0, off=("iog_off_all",))
    assert fake.truth(record["if"][0]["value_template"], ctx) is False


def test_hold_until_is_cleared_only_after_the_reserve_reads_back_at_base(autos):
    _, _, clear = reserve_steps(autos)
    assert clear["then"][0]["data"] == {"datetime": "2000-01-01 00:00:00"}
    cond = clear["if"][0]["value_template"]
    ctx, fake = reserve(autos, joined=[], cur="10", hold_until=PAST_HOLD)
    assert fake.truth(cond, ctx) is True
    ctx, fake = reserve(autos, off=("iog_off_all",), cur="10", hold_until=PAST_HOLD)
    assert fake.truth(cond, ctx) is True
    # the write did not take: keep the hold so the next tick retries
    ctx, fake = reserve(autos, off=("iog_off_all",), cur="26", hold_until=PAST_HOLD)
    assert fake.truth(cond, ctx) is False
    # a hold that is still wanted, or an unavailable event with the start ahead
    ctx, fake = reserve(autos, cur="10", hold_until=NOW.timestamp() + 3600)
    assert fake.truth(cond, ctx) is False
    ctx, fake = reserve(autos, ev="unavailable", cur="10", hold_until=NOW.timestamp() + 600)
    assert fake.truth(cond, ctx) is False
    ctx, fake = reserve(autos, cur="10", hold_until=0)
    assert fake.truth(cond, ctx) is False


def test_reserve_write_is_read_back_and_logged(autos):
    acts = reserve_steps(autos)[1]["then"]
    kinds = [a.get("action") or next(iter(a)) for a in acts]
    assert kinds[:2] == ["number.set_value", "wait_template"]
    assert acts[0]["continue_on_error"] is True
    blob = json.dumps(acts)
    assert "persistent_notification.create" in blob and "logbook.log" in blob
    assert "notify.mobile_app" not in blob  # a failed write is persistent only


def test_reserve_manager_is_the_only_reserve_writer(autos):
    for aid, a in autos.items():
        wrote = any(d.get("action") == "number.set_value" and RES in json.dumps(d) for d in walk(a))
        assert wrote == (aid == "iog_reserve_manager"), aid
    assert (
        "battery_power_reserve"
        not in (ROOT / "ha" / "scripts" / "iog_force_charge.yaml").read_text()
    )


# ---- iog_power_down_join -----------------------------------------------------------------


def join_todo(autos, available, joined, now=NOW):
    attrs = {PD: {}}
    if available != "missing":
        attrs[PD]["available_events"] = available
    if joined != "missing":
        attrs[PD]["joined_events"] = joined
    fake = Fake(attrs=attrs, now=now)
    return fake.variables(vars_of(autos["iog_power_down_join"]))["todo"]


def offer(code="EVENT_1", sid=9547, start_min=60, **kw):
    return {
        "id": sid,
        "code": code,
        "start": at(start_min),
        "end": at(start_min + 60),
        "octopoints_per_kwh": 51,
        **kw,
    }


@pytest.mark.parametrize("avail", [[], None, "missing"])
@pytest.mark.parametrize("joined", [[], None, "missing"])
def test_join_empty_none_or_missing_lists_do_not_crash(autos, avail, joined):
    assert join_todo(autos, avail, joined) == []


def test_join_offers_a_future_event(autos):
    todo = join_todo(autos, [offer()], [])
    assert [t["code"] for t in todo] == ["EVENT_1"]
    assert todo[0]["id"] == "9547" and todo[0]["points"] == 51


def test_join_skips_already_joined_by_id_even_with_int_vs_str(autos):
    assert join_todo(autos, [offer()], [{"id": "9547", "start": at(60), "end": at(120)}]) == []
    assert join_todo(autos, [offer()], [{"id": 9547, "start": at(60), "end": at(120)}]) == []


def test_join_skips_past_started_and_codeless_events(autos):
    avail = [
        offer("A", 1, -30),
        offer("B", 2, 60) | {"code": ""},
        offer("C", 3, 60) | {"code": None},
        {k: v for k, v in offer("D", 4).items() if k != "code"},
        {k: v for k, v in offer("E", 5).items() if k != "start"},
        offer("F", 6, 60) | {"start": "garbage"},
        offer("G", 7, 90),
    ]
    assert [t["code"] for t in join_todo(autos, avail, [])] == ["G"]


def test_join_handles_two_offers_and_one_joined(autos):
    todo = join_todo(autos, [offer("A", 1), offer("B", 2, 120)], [session(60) | {"id": 1}])
    assert [t["code"] for t in todo] == ["B"]


def test_join_call_waits_then_notifies_once_per_code(autos):
    a = autos["iog_power_down_join"]
    rep = next(d for d in walk(a["actions"]) if "repeat" in d)["repeat"]["sequence"]
    join = next(d for d in rep if d.get("action", "").startswith("octopus_energy.join_"))
    assert join["action"] == "octopus_energy.join_octoplus_power_down_session_event"
    assert join["continue_on_error"] is True
    assert join["target"] == {"entity_id": PD} and join["data"] == {"event_code": "{{ code }}"}
    wait = next(d for d in rep if "wait_template" in d)
    assert wait["timeout"] == "00:20:00" and wait["continue_on_timeout"] is True
    conds = [c["conditions"][0]["value_template"] for c in rep[-1]["choose"]]
    fake = Fake()
    ctx = {"sid_n": 5, "mem_j": 5, "mem_f": 5}
    assert fake.truth(conds[0], {**ctx, "joined_ok": True}) is False  # id not above the memory
    assert fake.truth(conds[0], {**ctx, "sid_n": 6, "joined_ok": True}) is True
    assert fake.truth(conds[1], {**ctx, "joined_ok": False}) is False
    assert fake.truth(conds[1], {**ctx, "sid_n": 6, "joined_ok": False}) is True
    assert fake.truth(conds[1], {**ctx, "sid_n": 0, "mem_f": 0, "joined_ok": False}) is False


def test_join_respects_switches(autos):
    cond = autos["iog_power_down_join"]["conditions"][0]["value_template"]
    assert Fake().truth(cond) is True  # helpers unknown: runs
    assert Fake({"input_boolean.iog_off_all": "on"}).truth(cond) is False
    assert Fake({"input_boolean.iog_off_auto_join": "on"}).truth(cond) is False


# ---- guard truth table -------------------------------------------------------------------


def guard(autos, dispatch="on", zappi="0", joined=None, off=()):
    states = {DISPATCH: dispatch, ZPOW: zappi, **{f"input_boolean.{o}": "on" for o in off}}
    fake = Fake(states, {PD: {"joined_events": joined}} if joined is not None else {})
    return fake.variables(vars_of(autos["iog_battery_guard"]))


NO_SESSION, IN_SESSION = [], [session(-10)]


@pytest.mark.parametrize(
    "dispatch,zappi,joined,need,clear",
    [
        ("on", "0", NO_SESSION, True, False),
        ("on", "0", IN_SESSION, False, True),  # session: battery covers the house
        ("on", "500", IN_SESSION, True, False),  # the car draws power: guard wins
        ("on", "unknown", IN_SESSION, True, False),  # unknown Zappi keeps the pause
        ("on", "unavailable", IN_SESSION, True, False),
        ("on", "unknown", NO_SESSION, True, False),
        ("off", "0", NO_SESSION, False, True),
        ("off", "0", IN_SESSION, False, True),
        ("off", "500", NO_SESSION, True, False),
        ("off", "unknown", NO_SESSION, False, False),
        ("unavailable", "0", NO_SESSION, False, False),
        ("unavailable", "500", NO_SESSION, True, False),
        ("on", "0", None, True, False),  # event attribute missing: not a session
        ("on", "0", [session(60)], True, False),  # session not started yet
        ("on", "0", [session(-70)], True, False),  # session over
    ],
)
def test_guard_truth_table(autos, dispatch, zappi, joined, need, clear):
    v = guard(autos, dispatch, zappi, joined)
    assert (v["need_pause"], v["known_clear"]) == (need, clear)


def test_guard_session_exemption_is_off_with_the_power_down_switch(autos):
    v = guard(autos, "on", "0", IN_SESSION, off=("iog_off_power_down",))
    assert v["need_pause"] is True and v["known_clear"] is False


def test_guard_switches_disable_it(autos):
    assert guard(autos)["guard_disabled"] is False
    assert guard(autos, off=("iog_off_guard",))["guard_disabled"] is True
    assert guard(autos, off=("iog_off_all",))["guard_disabled"] is True
    assert guard(autos, off=("iog_off_smart_charge",))["guard_disabled"] is False


def test_guard_toggle_cancels_the_pause_once_then_stops(autos):
    g = autos["iog_battery_guard"]
    trig = next(t for t in g["triggers"] if t.get("id") == "guard_off")
    assert trig["to"] == "on"
    assert set(trig["entity_id"]) == {"input_boolean.iog_off_guard", "input_boolean.iog_off_all"}
    step = g["actions"][1]
    blob = json.dumps(step)
    assert "guard_off" in blob and '"Cancel"' in blob and '"stop"' in blob
    # the disable test sits before the pause/release logic
    assert g["actions"][2]["value_template"] == "{{ not guard_disabled }}"
    assert "choose" in g["actions"][3]


def test_guard_still_never_touches_force_or_reserve(autos):
    blob = json.dumps(autos["iog_battery_guard"])
    assert "force_charge" not in blob
    # IOG-33: the guard reads the reserve but never writes it
    assert "number.set_value" not in blob and f'"entity_id": "{RES}"' not in blob


# ---- off-window reasons --------------------------------------------------------------------


def reason_tpl(autos):
    return autos["iog_offwindow_charge"]["actions"][0]["if"][0]["value_template"]


def reason(
    autos,
    now=NOW,
    dispatch="on",
    planned="smart",
    pu=None,
    joined="on",
    pd=None,
    off=(),
    pu_until="auto",
):
    states = {
        DISPATCH: dispatch,
        "input_boolean.iog_power_up_joined": joined,
        **{f"input_boolean.{o}": "on" for o in off},
    }
    attrs = {DISPATCH: {"planned_dispatches": []}, PU: {}, PD: {}}
    if planned:
        attrs[DISPATCH]["planned_dispatches"] = [
            {"source": planned, "start": at(-10, now), "end": at(20, now)}
        ]
    if pu is not None:
        attrs[PU]["events"] = pu
    if pu_until == "auto":  # the end stored once by the Power Up automation
        pu_until = ha_as_timestamp(pu[0]["end"]) if pu else 0
    attrs["input_datetime.iog_power_up_until"] = {"timestamp": pu_until}
    if pd is not None:
        attrs[PD]["joined_events"] = pd
    return Fake(states, attrs, now=now).truth(reason_tpl(autos))


def test_reason_smart_dispatch(autos):
    assert reason(autos) is True


def test_reason_boost_dispatch_is_not_enough(autos):
    assert reason(autos, planned="boost") is False
    assert reason(autos, planned="unknown") is False


def test_reason_power_up_joined_current_session(autos):
    pu = [session(-10)]
    assert reason(autos, dispatch="off", planned=None, pu=pu) is True


def test_reason_power_up_only_up_to_the_stored_end(autos):
    a, b = session(-10, 30), session(20, 60)  # A ends +20; B is listed and starts when A ends
    pu = [a, b]
    stored_end = ha_as_timestamp(a["end"])
    assert reason(autos, dispatch="off", planned=None, pu=pu, pu_until=stored_end) is True
    later = NOW + SEC(minutes=30)  # inside B, after the stored A end
    assert (
        reason(autos, now=later, dispatch="off", planned=None, pu=pu, pu_until=stored_end) is False
    )
    assert reason(autos, dispatch="off", planned=None, pu=pu, pu_until=0) is False  # none stored
    assert reason(autos, dispatch="off", planned=None, pu=pu, pu_until=946684800.0) is False


def test_reason_power_up_not_joined_never_charges(autos):
    assert reason(autos, dispatch="off", planned=None, pu=[session(-10)], joined="off") is False
    assert reason(autos, dispatch="off", planned=None, pu=[session(-10)], joined="unknown") is False


def test_reason_power_up_needs_a_current_session(autos):
    for pu in ([session(30)], [session(-90)], [], None):
        assert reason(autos, dispatch="off", planned=None, pu=pu) is False


def test_reason_power_down_blocks_both_reasons(autos):
    pd = [session(-10)]
    assert reason(autos, pd=pd) is False
    assert reason(autos, dispatch="off", planned=None, pu=[session(-10)], pd=pd) is False
    assert reason(autos, pd=[session(30)]) is True  # not started yet
    assert reason(autos, pd=None) is True


@pytest.mark.parametrize(
    "off,smart,power_up",
    [
        ((), True, True),
        (("iog_off_smart_charge",), False, True),
        (("iog_off_power_up",), True, False),
        (("iog_off_all",), False, False),
        (("iog_off_guard", "iog_off_power_down", "iog_off_ev_block"), True, True),
    ],
)
def test_reason_each_override(autos, off, smart, power_up):
    assert reason(autos, off=off, pu=[session(-10)], joined="on") is (smart or power_up)
    assert reason(autos, off=off) is smart
    assert reason(autos, dispatch="off", planned=None, pu=[session(-10)], off=off) is power_up


@pytest.mark.parametrize(
    "hh,mm,want", [(23, 45, False), (2, 0, False), (5, 29, False), (5, 30, True)]
)
def test_reason_never_in_the_cheap_window(autos, hh, mm, want):
    now = NOW.replace(hour=hh, minute=mm)
    assert reason(autos, now=now) is want
    assert reason(autos, now=now, dispatch="off", planned=None, pu=[session(-10, now=now)]) is want


def test_force_length_follows_a_power_up_session_end(autos):
    seq = next(
        d
        for d in walk(autos["iog_offwindow_charge"]["actions"])
        if "mins" in (d.get("variables") or {})
    )["variables"]
    states = {DISPATCH: "off", "input_boolean.iog_power_up_joined": "on"}
    attrs = {
        DISPATCH: {"current_end": None},
        PU: {"events": [session(-10, 57)]},
        "input_datetime.iog_power_up_until": {"timestamp": NOW.timestamp() + 47 * 60},
    }
    ctx = Fake(states, attrs).variables(seq)
    assert ctx["pu_end"] == pytest.approx(NOW.timestamp() + 47 * 60) and ctx["mins"] == 60
    # not joined: no power-up end, the old 30 minute default
    states["input_boolean.iog_power_up_joined"] = "off"
    ctx = Fake(states, attrs).variables(seq)
    assert ctx["pu_end"] is None and ctx["mins"] == 30


def test_user_stop_reset_uses_the_combined_reason(autos):
    off = autos["iog_offwindow_charge"]["actions"]
    cond_state, cond_not = off[-1]["if"]
    assert cond_state == {"condition": "state", "entity_id": DISPATCH, "state": "off"}
    assert cond_not["condition"] == "not"
    assert cond_not["conditions"][0]["value_template"] == reason_tpl(autos)


@pytest.mark.parametrize(
    "sensor,planned,forgets",
    [
        ("off", None, True),  # dispatch over, no reason
        ("on", None, False),  # planned_dispatches refresh lacks the entry for a moment
        ("on", "smart", False),
        ("unknown", None, False),
        ("unavailable", None, False),
    ],
)
def test_user_stop_is_forgotten_only_on_dispatch_off_and_no_reason(autos, sensor, planned, forgets):
    cond_state, cond_not = autos["iog_offwindow_charge"]["actions"][-1]["if"]
    attrs = {DISPATCH: {"planned_dispatches": []}}
    if planned:
        attrs[DISPATCH]["planned_dispatches"] = [
            {"source": "smart", "start": at(-10), "end": at(20)}
        ]
    fake = Fake({DISPATCH: sensor}, attrs)
    no_reason = not fake.truth(cond_not["conditions"][0]["value_template"])
    assert (sensor == cond_state["state"] and no_reason) is forgets


def test_loop_and_start_share_the_reason_and_cancel_only_owned(autos):
    off = autos["iog_offwindow_charge"]["actions"]
    loop = off[0]["then"][0]["repeat"]["while"]
    assert loop[0]["value_template"] == reason_tpl(autos)
    stop = off[1]
    assert stop["if"][0] == {
        "condition": "state",
        "entity_id": "input_boolean.iog_offwindow_owned",
        "state": "on",
    }


def test_offwindow_wait_wakes_on_the_switches(autos):
    waits = [d for d in walk(autos["iog_offwindow_charge"]["actions"]) if "wait_for_trigger" in d]
    ids = json.dumps(waits[0]["wait_for_trigger"])
    for sw in ("iog_off_all", "iog_off_smart_charge", "iog_off_power_up"):
        assert sw in ids


def test_watchdog_and_morning_check_honour_only_off_all(autos):
    for aid in ("iog_night_charge_watchdog", "iog_night_charge_morning_check"):
        cond = autos[aid]["conditions"][0]["value_template"]
        assert "iog_off_all" in cond and "iog_off_guard" not in cond
        assert Fake().truth(cond) is True
        assert Fake({"input_boolean.iog_off_all": "on"}).truth(cond) is False
        assert Fake({"input_boolean.iog_off_guard": "on"}).truth(cond) is True


# ---- Zappi stop and restore ----------------------------------------------------------------

CHARGE = ("Fast", "Eco", "Eco+")
BRANCHES = ("owner", "resend", "restore", "stop", "alert")


def marker_for(joined):
    return f"ok:{int(ha_as_timestamp(joined[0]['start']))}"


def ev_branch(
    autos,
    flag=False,
    mode="Fast",
    plug="EV Connected",
    joined="active",
    ev="2026-12-22T14:58:00+00:00",
    restore_at=0,
    flag_age=600,
    skip="",
    told="",
    marker=False,
    zappi="500",
    dispatch="off",
    now=NOW,
    off=(),
):
    if joined == "active":
        joined = [session(-10, now=now)]
    if marker:
        skip = marker_for(joined)
    states = {
        PD: ev,
        ZMODE: mode,
        ZPLUG: plug,
        ZPOW: zappi,
        DISPATCH: dispatch,
        "input_boolean.iog_zappi_stopped": "on" if flag else "off",
        "input_select.iog_zappi_saved_mode": "Eco",
        "input_text.iog_ev_block_skip": skip,
        "input_text.iog_alert_told": told,
        **{f"input_boolean.{o}": "on" for o in off},
    }
    attrs = {
        PD: {} if ev == "unavailable" else {"joined_events": joined},
        "input_datetime.iog_ev_restore_at": {"timestamp": restore_at},
    }
    changed = {"input_boolean.iog_zappi_stopped": now - SEC(seconds=flag_age)}
    fake = Fake(states, attrs, changed, now=now)
    a = autos["iog_power_down_ev_block"]
    ctx = fake.variables(vars_of(a))
    for name, br in zip(BRANCHES, a["actions"][1]["choose"], strict=True):
        if fake.truth(br["conditions"][0]["value_template"], ctx):
            return name, ctx
    return None, ctx


def test_zappi_stops_for_a_session_with_a_car_really_charging(autos):
    for mode in CHARGE:
        assert ev_branch(autos, mode=mode)[0] == "stop"


def test_zappi_stops_when_the_dispatch_is_on_even_if_idle(autos):
    assert ev_branch(autos, zappi="0", dispatch="on")[0] == "stop"
    assert ev_branch(autos, zappi="unknown", dispatch="on")[0] == "stop"


@pytest.mark.parametrize(
    "kw",
    [
        {"zappi": "0"},  # plugged in and idle: left alone (re-powering can start the car)
        {"zappi": "200"},
        {"zappi": "unknown"},
        {"zappi": "unavailable"},
        {"zappi": "0", "dispatch": "unknown"},
        {"plug": "EV Disconnected"},
        {"plug": "unknown"},
        {"mode": "Stopped"},
        {"mode": "unavailable"},
        {"joined": []},
        {"joined": [session(30)]},
        {"ev": "unavailable"},
        {"off": ("iog_off_all",)},
        {"off": ("iog_off_power_down",)},
        {"off": ("iog_off_ev_block",)},
    ],
)
def test_zappi_not_stopped_when(autos, kw):
    assert ev_branch(autos, **kw)[0] is None


def test_zappi_not_stopped_again_after_a_hand_change_in_the_same_session(autos):
    _, ctx = ev_branch(autos)
    key = ctx["key"]
    assert ev_branch(autos, skip=f"skip:{key}")[0] is None
    assert ev_branch(autos, skip="skip:123")[0] == "stop"
    assert ev_branch(autos, skip=f"ok:{key}")[0] == "stop"  # a stale marker never blocks a stop


def test_zappi_restore_when_the_session_ends(autos):
    assert ev_branch(autos, flag=True, mode="Stopped", joined=[session(-70)])[0] == "restore"
    assert ev_branch(autos, flag=True, mode="Stopped", joined=[])[0] == "restore"  # cancelled
    # with no marker the saved mode is sent even if the select does not read Stopped
    assert ev_branch(autos, flag=True, mode="Eco", joined=[])[0] == "restore"


@pytest.mark.parametrize("sw", ["iog_off_all", "iog_off_power_down", "iog_off_ev_block"])
def test_zappi_restore_when_a_switch_goes_on(autos, sw):
    assert ev_branch(autos, flag=True, mode="Stopped", marker=True, off=(sw,))[0] == "restore"


def test_zappi_stays_stopped_during_the_session(autos):
    assert ev_branch(autos, flag=True, mode="Stopped", marker=True)[0] is None
    # Stopped reads back but the marker is missing: record it (resend branch)
    assert ev_branch(autos, flag=True, mode="Stopped")[0] == "resend"


def test_zappi_event_unavailable_restores_only_after_the_stored_end(autos):
    past, future = NOW.timestamp() - 60, NOW.timestamp() + 600
    kw = {"flag": True, "mode": "Stopped", "ev": "unavailable", "marker": False}
    assert ev_branch(autos, restore_at=past, **kw)[0] == "restore"
    assert ev_branch(autos, restore_at=future, **kw)[0] is None


def test_zappi_hand_change_needs_the_marker_and_300_s(autos):
    kw = {"flag": True, "mode": "Eco+"}
    assert ev_branch(autos, flag_age=600, marker=True, mode="Eco+", flag=True)[0] == "owner"
    # a failed stop (no marker) is NOT an owner change: Stopped is sent again
    assert ev_branch(autos, flag_age=600, **kw)[0] == "resend"
    assert ev_branch(autos, flag_age=30, marker=True, **kw)[0] is None
    assert ev_branch(autos, flag_age=290, marker=True, **kw)[0] is None
    assert ev_branch(autos, flag_age=310, marker=True, **kw)[0] == "owner"


def test_zappi_orphan_alert_branch(autos):
    night = NOW.replace(hour=23, minute=45)
    kw = {"mode": "Stopped", "joined": [session(-70, now=night)], "now": night}
    assert ev_branch(autos, **kw)[0] == "alert"
    assert (
        ev_branch(autos, dispatch="on", **{**kw, "now": NOW, "joined": [session(-70)]})[0]
        == "alert"
    )
    assert (
        ev_branch(autos, **{**kw, "now": NOW, "joined": [session(-70)]})[0] is None
    )  # day, no dispatch
    assert ev_branch(autos, plug="EV Disconnected", **kw)[0] is None
    assert ev_branch(autos, **{**kw, "joined": [session(-10, now=night)]})[0] is None  # session on
    assert ev_branch(autos, flag=True, **kw)[0] == "restore"
    # once per night: the same key blocks a second message
    _, ctx = ev_branch(autos, **kw)
    assert ev_branch(autos, told=f"o:{ctx['od']}", **kw)[0] is None
    assert ev_branch(autos, told="o:2026-12-21", **kw)[0] == "alert"
    # an old "alert:" value in the skip helper is harmless
    assert ev_branch(autos, skip=f"alert:{ctx['od']}:n", **kw)[0] == "alert"


def ev_seq(autos, which):
    return autos["iog_power_down_ev_block"]["actions"][1]["choose"][BRANCHES.index(which)][
        "sequence"
    ]


def test_zappi_triggers_include_dispatch_on_and_power_above_200(autos):
    t = autos["iog_power_down_ev_block"]["triggers"]
    assert {"trigger": "state", "entity_id": DISPATCH, "to": "on"} in t
    assert {"trigger": "numeric_state", "entity_id": ZPOW, "above": 200, "for": "00:00:10"} in t


def test_zappi_waits(autos):
    waits = [d for d in walk(autos["iog_power_down_ev_block"]["actions"]) if "wait_template" in d]
    long = sorted(w["timeout"] for w in waits if w["timeout"] != "00:00:05")
    assert long == ["00:00:30", "00:03:00", "00:03:00", "00:03:00"]
    assert "00:00:05" in [w["timeout"] for w in waits]  # the told-slot read back


def test_zappi_stop_saves_clears_flags_and_checks_the_flag_before_the_call(autos):
    seq = ev_seq(autos, "stop")
    acts = [s.get("action") or next(iter(s)) for s in seq]
    call = [i for i, s in enumerate(seq) if s.get("data", {}).get("option") == "Stopped"][0]
    assert (
        acts.index("input_boolean.turn_on") < acts.index("wait_template") < acts.index("condition")
    )
    assert acts.index("condition") < call
    assert acts.index("input_select.select_option") < acts.index("input_boolean.turn_on")
    assert acts.index("input_datetime.set_datetime") < acts.index("input_boolean.turn_on")
    clear = seq[acts.index("input_text.set_value")]
    assert clear["data"]["value"] == "" and acts.index("input_text.set_value") < acts.index(
        "input_boolean.turn_on"
    )
    assert seq[call]["continue_on_error"] is True
    assert "input_boolean.iog_zappi_stopped" in seq[acts.index("condition")]["value_template"]
    assert "ok:{{ key }}" in json.dumps(seq)  # the read-back marker


def test_zappi_restore_alerts_before_the_restore_call(autos):
    seq = ev_seq(autos, "restore")
    idx = lambda f: [i for i, s in enumerate(seq) if f(s)][0]  # noqa: E731
    alert = idx(
        lambda s: "if" in s and "iog_ss_notify" in json.dumps(s) or "notify_id" in json.dumps(s)
    )
    call = idx(lambda s: "if" in s and "select.select_option" in json.dumps(s))
    assert alert < call
    assert "overdue" in seq[alert]["if"][0]["value_template"]
    assert "has_marker" in seq[call]["if"][0]["value_template"]


def test_zappi_flag_goes_off_only_after_the_mode_is_verified(autos):
    final = ev_seq(autos, "restore")[-1]
    ok = final["choose"][0]
    assert "'Stopped'" in ok["conditions"][0]["value_template"]
    assert any(s.get("action") == "input_boolean.turn_off" for s in ok["sequence"])
    default = json.dumps(final["default"])
    assert "input_boolean.turn_off" not in default and "persistent_notification.create" in default


def test_zappi_flag_age_survives_a_missing_helper(autos):
    tpl = vars_of(autos["iog_power_down_ev_block"])["flag_age"]
    assert Fake().render(tpl, {"flag": True, "now_ts": 5000.0}) == 0.0  # no helper: no error
    changed = {"input_boolean.iog_zappi_stopped": NOW - SEC(seconds=400)}
    fake = Fake({"input_boolean.iog_zappi_stopped": "on"}, changed=changed)
    assert fake.render(tpl, {"flag": True, "now_ts": NOW.timestamp()}) == pytest.approx(400)


def day_rate_step(autos):
    ok = ev_seq(autos, "restore")[-1]["choose"][0]["sequence"]
    return ok, [s.get("action") or next(iter(s)) for s in ok]


def test_after_a_verified_restore_waits_10_min_then_checks_the_day_rate(autos):
    seq, acts = day_rate_step(autos)
    assert acts.index("input_boolean.turn_off") < acts.index("delay") < len(acts) - 1
    assert seq[acts.index("delay")]["delay"] == "00:10:00"


@pytest.mark.parametrize(
    "zappi,dispatch,hh,want",
    [
        ("500", "off", 12, True),
        ("500", "on", 12, False),
        ("500", "unknown", 12, True),
        ("100", "off", 12, False),
        ("unknown", "off", 12, False),
        ("500", "off", 23, False),
        ("500", "off", 3, False),
        ("500", "off", 5, False),
    ],
)
def test_day_rate_notice_condition(autos, zappi, dispatch, hh, want):
    seq, acts = day_rate_step(autos)
    step = seq[-1]
    now = NOW.replace(hour=hh, minute=45 if hh == 23 else 0)
    fake = Fake({ZPOW: zappi, DISPATCH: dispatch}, now=now)
    ctx = {"told": ["", "", "", ""], "rk": 0}
    assert fake.truth(step["if"][0]["value_template"], ctx) is want
    assert fake.truth(step["if"][0]["value_template"], {**ctx, "told": ["", "", "", "0"]}) is False
    assert "iog_zappi_day_rate" in json.dumps(step["then"])


def test_zappi_hand_change_branch_never_calls_the_zappi(autos):
    seq = ev_seq(autos, "owner")
    assert ZMODE not in json.dumps(seq)
    assert "skip:{{ key }}" in json.dumps(seq)


# ---- a tiny interpreter: run the real action lists, carry state from tick to tick ---------


class Stop(Exception):
    pass


class Sim:
    """Runs the YAML actions of one automation against a Fake, applying their effects."""

    def __init__(self, autos, states, attrs, now=NOW):
        self.autos, self.fake = autos, Fake(states, attrs, {}, now=now)
        self.lag, self.pending, self.phone, self.zcalls, self.log = False, [], [], [], []

    @property
    def s(self):
        return self.fake.s

    def at_minutes(self, minutes):
        self.fake.now = NOW + SEC(minutes=minutes)

    def render(self, v, ctx):
        if isinstance(v, str) and ("{{" in v or "{%" in v):
            return self.fake.render(v, ctx)
        if isinstance(v, dict):
            return {k: self.render(x, ctx) for k, x in v.items()}
        if isinstance(v, list):
            return [self.render(x, ctx) for x in v]
        return v

    def cond(self, c, ctx):
        kind = c["condition"]
        if kind == "template":
            return self.fake.truth(c["value_template"], ctx)
        if kind == "state":
            return self.s.get(c["entity_id"], "unknown") == c["state"]
        if kind == "trigger":
            ids = c["id"] if isinstance(c["id"], list) else [c["id"]]
            return ctx["trigger"].id in ids
        if kind == "not":
            return not all(self.cond(x, ctx) for x in c["conditions"])
        raise AssertionError(kind)

    def tick(self, auto_id, minutes=None, trigger="tick"):
        self.phone, self.zcalls = [], []
        if minutes is not None:
            self.at_minutes(minutes)
        a = self.autos[auto_id]
        ctx = {"trigger": types.SimpleNamespace(id=trigger)}
        if not all(self.cond(c, ctx) for c in a.get("conditions", [])):
            return self
        try:
            self.steps(a["actions"], ctx)
        except Stop:
            pass
        return self

    def steps(self, steps, ctx):
        for st in steps:
            if "variables" in st:
                for k, v in st["variables"].items():
                    ctx[k] = self.render(v, ctx)
            elif "action" in st:
                self.service(
                    st["action"], st.get("target", {}), self.render(st.get("data", {}), ctx)
                )
            elif "if" in st:
                if all(self.cond(c, ctx) for c in st["if"]):
                    self.steps(st["then"], ctx)
                else:
                    self.steps(st.get("else", []), ctx)
            elif "choose" in st:
                for br in st["choose"]:
                    if all(self.cond(c, ctx) for c in br["conditions"]):
                        self.steps(br["sequence"], ctx)
                        break
                else:
                    self.steps(st.get("default", []), ctx)
            elif "repeat" in st:
                for item in self.render(st["repeat"]["for_each"], ctx):
                    self.steps(
                        st["repeat"]["sequence"],
                        {**ctx, "repeat": types.SimpleNamespace(item=item)},
                    )
            elif "sequence" in st:
                self.steps(st["sequence"], ctx)
            elif "condition" in st:
                if not self.cond(st, ctx):
                    raise Stop
            elif "stop" in st:
                raise Stop
            elif "wait_template" in st or "delay" in st:
                pass  # time does not pass inside a tick; the tests move the clock between ticks
            else:
                raise AssertionError(st)

    def service(self, name, target, data):
        eid = target.get("entity_id") if target else None
        if name == "input_boolean.turn_on" or name == "input_boolean.turn_off":
            self.s[eid] = "on" if name.endswith("on") else "off"
            self.fake.c[eid] = self.fake.now
        elif name == "input_select.select_option":
            self.s[eid] = data["option"]
        elif name == "input_text.set_value":
            if eid not in self.refuse:  # a broken or missing helper never stores
                self.s[eid] = str(data["value"])
        elif name == "input_datetime.set_datetime":
            ts = (
                float(data["timestamp"])
                if "timestamp" in data
                else datetime.datetime.fromisoformat(data["datetime"])
                .replace(tzinfo=datetime.timezone.utc)
                .timestamp()
            )
            self.fake.a.setdefault(eid, {})["timestamp"] = ts
        elif name == "select.select_option":
            self.zcalls.append(data["option"])
            (self.pending.append if self.lag else self.apply)(data["option"])
        elif name == "number.set_value":
            self.s[eid] = str(data["value"])
        elif name.startswith("notify.mobile_app"):
            self.phone.append(data["data"]["tag"])
        elif name == "octopus_energy.join_octoplus_power_down_session_event":
            for o in self.fake.a[PD].get("offers", []):
                if o["code"] == data["event_code"] and o["code"] in self.join_ok:
                    self.fake.a[PD]["joined_events"].append(
                        {"id": o["id"], "start": o["start"], "end": o["end"]}
                    )
        elif name in (
            "persistent_notification.create",
            "persistent_notification.dismiss",
            "logbook.log",
        ):
            self.log.append((name, data))
        else:
            raise AssertionError(name)

    join_ok = ()
    refuse = ()

    def apply(self, option):
        self.s[ZMODE] = option

    def land(self):
        """The myenergi cloud finally applies every queued Zappi write, in order."""
        for opt in self.pending:
            self.apply(opt)
        self.pending = []


def zsim(autos, joined, mode="Eco", zappi="500", dispatch="off", plug="EV Connected"):
    states = {
        PD: "2026-12-22T14:55:00+00:00",
        ZMODE: mode,
        ZPLUG: plug,
        ZPOW: zappi,
        DISPATCH: dispatch,
        "input_boolean.iog_zappi_stopped": "off",
        "input_select.iog_zappi_saved_mode": "none",
        "input_text.iog_ev_block_skip": "",
    }
    attrs = {PD: {"joined_events": joined}, "input_datetime.iog_ev_restore_at": {"timestamp": 0}}
    return Sim(autos, states, attrs)


EV = "iog_power_down_ev_block"
FLAG = "input_boolean.iog_zappi_stopped"
SKIP = "input_text.iog_ev_block_skip"
SESSION = [session(10, 60)]  # 15:10-16:10
MARK = marker_for(SESSION)


def stopped_for_the_session(autos):
    sim = zsim(autos, SESSION)
    sim.tick(EV, 0)
    assert sim.s[ZMODE] == "Eco" and sim.s[FLAG] == "off"  # session not started
    sim.tick(EV, 15)
    return sim


def test_seq_normal_stop_hold_and_restore(autos):
    sim = stopped_for_the_session(autos)
    assert (sim.s[ZMODE], sim.s[FLAG], sim.s[SKIP]) == ("Stopped", "on", MARK)
    assert sim.s["input_select.iog_zappi_saved_mode"] == "Eco"
    sim.tick(EV, 40)
    assert (sim.s[ZMODE], sim.s[FLAG], sim.zcalls) == ("Stopped", "on", [])
    sim.tick(EV, 71)  # the session is over
    assert (sim.s[ZMODE], sim.s[FLAG], sim.s[SKIP]) == ("Eco", "off", "")
    assert sim.s["input_select.iog_zappi_saved_mode"] == "none"
    sim.tick(EV, 76)
    assert sim.zcalls == [] and sim.phone == []  # stable afterwards


def test_seq_idle_plugged_car_is_left_alone_until_it_draws_power(autos):
    sim = zsim(autos, SESSION, zappi="0")
    sim.tick(EV, 15)
    assert sim.s[ZMODE] == "Eco" and sim.zcalls == []
    sim.s[ZPOW] = "600"
    sim.tick(EV, 20, "zappi")
    assert (sim.s[ZMODE], sim.s[FLAG]) == ("Stopped", "on")


def test_seq_failed_stop_is_not_an_owner_change_and_is_resent(autos):
    sim = zsim(autos, SESSION)
    sim.lag = True  # the write never lands
    sim.tick(EV, 15)
    assert (sim.s[ZMODE], sim.s[FLAG], sim.s[SKIP]) == ("Eco", "on", "")  # no marker
    for m in (20, 25, 30, 35):  # well past 300 s: still not read as an owner change
        sim.tick(EV, m)
        assert sim.s[FLAG] == "on" and sim.zcalls == ["Stopped"], m
    assert sim.s[SKIP] == ""


def test_seq_late_stop_lands_then_marker_is_recorded(autos):
    sim = zsim(autos, SESSION)
    sim.lag = True
    sim.tick(EV, 15)
    sim.land()  # the Stop finally lands
    sim.tick(EV, 20)
    assert (sim.s[ZMODE], sim.s[FLAG], sim.s[SKIP]) == ("Stopped", "on", MARK)
    assert sim.zcalls == []  # nothing resent


def test_seq_late_stop_cannot_win_after_the_session(autos):
    sim = zsim(autos, SESSION)
    sim.lag = True
    sim.tick(EV, 15)
    sim.tick(EV, 30)  # Stopped queued twice, never landed
    sim.tick(EV, 71)  # session over, no marker: the saved mode is sent anyway
    assert sim.zcalls == ["Eco"] and sim.s[FLAG] == "off"
    sim.land()  # every queued write lands in order: the restore is last
    assert sim.s[ZMODE] == "Eco"


def test_seq_owner_change_is_respected_and_not_stopped_again(autos):
    sim = stopped_for_the_session(autos)
    sim.s[ZMODE] = "Fast"  # the owner changes the mode by hand
    sim.tick(EV, 17)  # flag is only 2 min old: wait
    assert sim.s[FLAG] == "on" and sim.zcalls == []
    sim.tick(EV, 22)
    assert (sim.s[FLAG], sim.s[SKIP], sim.s[ZMODE]) == (
        "off",
        f"skip:{int(ha_as_timestamp(SESSION[0]['start']))}",
        "Fast",
    )
    sim.tick(EV, 27)
    assert sim.s[ZMODE] == "Fast" and sim.zcalls == []
    sim.tick(EV, 71)
    assert sim.s[ZMODE] == "Fast" and sim.phone == []


def test_seq_session_cancelled_restores(autos):
    sim = stopped_for_the_session(autos)
    sim.fake.a[PD]["joined_events"] = []
    sim.tick(EV, 30)
    assert (sim.s[ZMODE], sim.s[FLAG]) == ("Eco", "off")


@pytest.mark.parametrize("sw", ["iog_off_all", "iog_off_power_down", "iog_off_ev_block"])
def test_seq_switch_on_restores_mid_session(autos, sw):
    sim = stopped_for_the_session(autos)
    sim.s[f"input_boolean.{sw}"] = "on"
    sim.tick(EV, 30, "switch")
    assert (sim.s[ZMODE], sim.s[FLAG]) == ("Eco", "off")
    sim.tick(EV, 35)
    assert sim.s[ZMODE] == "Eco" and sim.zcalls == []  # and it is not stopped again


def test_seq_restart_mid_session_and_after_the_end(autos):
    sim = stopped_for_the_session(autos)
    sim.tick(EV, 40, "start")  # HA restarts: helpers hold the state
    assert (sim.s[ZMODE], sim.s[FLAG], sim.zcalls) == ("Stopped", "on", [])
    sim.tick(EV, 90, "start")  # HA was down across the end
    assert (sim.s[ZMODE], sim.s[FLAG]) == ("Eco", "off")


def test_seq_event_unavailable_restores_after_the_stored_end(autos):
    sim = stopped_for_the_session(autos)
    sim.s[PD] = "unavailable"
    sim.fake.a[PD] = {}
    sim.tick(EV, 40)
    assert (sim.s[ZMODE], sim.s[FLAG]) == ("Stopped", "on")  # before the stored end
    sim.tick(EV, 75)
    assert (sim.s[ZMODE], sim.s[FLAG]) == ("Eco", "off")


def test_seq_overdue_alert_comes_before_the_restore_and_day_rate_check_after(autos):
    sim = stopped_for_the_session(autos)
    sim.tick(EV, 90)  # 20 min after the end, on the :30 alert tick
    assert "iog_zappi_restore" in sim.phone and sim.s[ZMODE] == "Eco"
    assert "iog_zappi_day_rate" in sim.phone  # the car draws 500 W at the day rate
    sim = stopped_for_the_session(autos)
    sim.s[ZPOW] = "0"
    sim.tick(EV, 71)
    assert sim.phone == [] and sim.s[ZMODE] == "Eco"  # on time: no alert, no day-rate message


def test_seq_crash_lost_flag_alerts_once_per_night(autos):
    night = (23 * 60 + 45) - 15 * 60  # minutes after NOW (15:00) to 23:45
    sim = zsim(autos, [session(-300, 60)], mode="Stopped")  # flag lost, session long over
    sim.tick(EV, 30)
    assert sim.phone == []  # daytime, no dispatch: no alert
    sim.tick(EV, night)
    assert set(sim.phone) == {"iog_zappi_orphan"}
    sim.tick(EV, night + 5)
    assert sim.phone == [] and sim.s[ZMODE] == "Stopped"  # alert only: never written
    sim.tick(EV, night + 10)
    assert sim.phone == []
    # a dispatch in the day is its own alert
    sim = zsim(autos, [session(-300, 60)], mode="Stopped", dispatch="on")
    sim.tick(EV, 30)
    assert set(sim.phone) == {"iog_zappi_orphan"}
    sim.tick(EV, 35)
    assert sim.phone == []


# ---- join and Power Up: memory and ONE session ------------------------------------------------


def join_sim(autos, offers, join_ok=()):
    attrs = {PD: {"available_events": offers, "joined_events": [], "offers": offers}}
    sim = Sim(autos, {PD: "x", "input_text.iog_power_down_last_code": ""}, attrs)
    sim.join_ok = set(join_ok)
    return sim


JOIN = "iog_power_down_join"


def test_join_wait_template_matches_a_numeric_id(autos):
    wait = next(d for d in walk(autos[JOIN]["actions"]) if "wait_template" in d)["wait_template"]
    attrs = {PD: {"joined_events": [{"id": 9547, "start": at(60), "end": at(120)}]}}
    fake = Fake(attrs=attrs)
    for sid in (9547, "9547"):  # HA turns the numeric string into an int
        assert fake.truth(wait, {"sid": sid}) is True
    assert fake.truth(wait, {"sid": 9548}) is False


def msgs(total):
    """Phone messages sent: each message goes to 3 devices."""
    assert len(total) % 3 == 0
    return len(total) // 3


def run_ticks(sim, auto_id, n=300, step=1, first=0):
    """Tick n times with unchanged state; return every phone tag sent."""
    sent = []
    for i in range(n):
        sim.tick(auto_id, first + i * step)
        sent += sim.phone
    return sent


def test_join_ids_are_announced_once_and_the_memory_is_the_highest_id(autos):
    offers = [offer("B", 9548, 400), offer("A", 9547, 300)]
    sim = join_sim(autos, offers, join_ok={"A", "B"})
    sent = run_ticks(sim, JOIN)
    assert sorted(set(sent)) == ["iog_power_down_9547", "iog_power_down_9548"]
    assert msgs(sent) == 2
    assert sim.s["input_text.iog_power_down_last_code"] == "joined:9548,failed:0"


def test_join_failure_is_announced_once_but_retried_quietly(autos):
    offers = [offer("A", 9547, 400), offer("B", 9548, 500)]
    sim = join_sim(autos, offers, join_ok=())
    sent = run_ticks(sim, JOIN, n=100)
    assert (
        msgs(sent) == 2
        and sim.s["input_text.iog_power_down_last_code"] == "joined:0,failed:9548,p:9547,p:9548"
    )
    sim.join_ok = {"A"}  # later the join works: "joined" is announced once
    sent = run_ticks(sim, JOIN, n=50, first=100)
    assert sent.count("iog_power_down_9547") == 3 and msgs(sent) == 1
    assert sim.s["input_text.iog_power_down_last_code"] == "joined:9547,failed:9548,p:9548"


def test_join_12_sessions_that_all_fail_fill_the_list_then_stay_silent(autos):
    offers = [offer(f"EVENT_{i}", 9000 + i, 1000 + i) for i in range(12)]
    sim = join_sim(autos, offers, join_ok=())
    sent = run_ticks(sim, JOIN)
    # 100 characters hold 11 pending ids: the 12th is NOT told (a live entry is never dropped)
    assert msgs(sent) == 11
    assert all(sent.count(f"iog_power_down_{9000 + i}") == 3 for i in range(11))
    assert "iog_power_down_9011" not in sent
    mem = sim.s["input_text.iog_power_down_last_code"]
    assert len(mem) <= 100 and mem.count("p:") == 11
    assert any(n == "logbook.log" and "list is full" in d["message"] for n, d in sim.log)
    assert run_ticks(sim, JOIN, n=300, first=300) == []  # a FULL list gives 0 further messages


@pytest.mark.parametrize(
    "old", ["", "unknown", "joined:A,joined:B", "joined:EVENT_1,failed:EVENT_2", "c:EVENT_1", "x"]
)
def test_join_old_or_empty_memory_counts_as_zero(autos, old):
    sim = join_sim(autos, [offer("A", 9547, 400)], join_ok={"A"})
    sim.s["input_text.iog_power_down_last_code"] = old
    assert msgs(run_ticks(sim, JOIN, n=20)) == 1


def test_join_memory_helper_that_never_stores_gives_silence(autos):
    for ok in ({"A"}, ()):
        sim = join_sim(autos, [offer("A", 9547, 400)], join_ok=ok)
        sim.refuse = {"input_text.iog_power_down_last_code"}
        assert run_ticks(sim, JOIN, n=300) == []


def test_join_non_numeric_id_is_joined_but_never_announced(autos):
    sim = join_sim(autos, [offer("A", "abc", 400)], join_ok={"A"})
    assert run_ticks(sim, JOIN, n=20) == []
    assert [j["id"] for j in sim.fake.a[PD]["joined_events"]] == ["abc"]
    sim = join_sim(autos, [offer("A", "abc", 400)], join_ok=())
    assert run_ticks(sim, JOIN, n=20) == []


def test_join_handles_ids_in_ascending_order(autos):
    offers = [offer("C", 9550, 400), offer("A", 9547, 400), offer("B", 9548, 400)]
    sim = join_sim(autos, offers, join_ok={"A", "B", "C"})
    sim.tick(JOIN, 0)
    assert sim.phone[0::3] == ["iog_power_down_9547", "iog_power_down_9548", "iog_power_down_9550"]


PUN = "iog_power_up_notify"
UNTIL = "input_datetime.iog_power_up_until"
DEADLINE = "input_datetime.iog_power_up_deadline"
JOINED = "input_boolean.iog_power_up_joined"
DEFAULT_TS = 946684800.0


def pu_item(code="PU_1", start_min=60, length=60):
    return {
        "code": code,
        "start": at(start_min),
        "end": at(start_min + length),
        "duration_in_minutes": length,
    }


def pu_sim(autos, events=(), available=(), joined="off", until=DEFAULT_TS, deadline=DEFAULT_TS):
    attrs = {
        PU: {"events": list(events), "available_events": list(available)},
        UNTIL: {"timestamp": until},
        DEADLINE: {"timestamp": deadline},
    }
    sim = Sim(autos, {JOINED: joined, "input_text.iog_power_up_last_code": ""}, attrs)
    sim.fake.c[JOINED] = NOW
    return sim


def stored(sim):
    return sim.fake.a[UNTIL]["timestamp"]


TOKENS = f"sensor.octopus_energy_{ACC}_octoplus_weekend_happy_hours"
POINTS = f"sensor.octopus_energy_{ACC}_octoplus_points"
OLD_MEM = (
    "c:EVENT_181_251226,c:EVENT_176_251226,c:EVENT_177_251226,c:EVENT_178_251226,c:EVENT_179_251226"
)


def slot(hour, day="2026-12-25", cost=2, availability="AVAILABLE", sid=None):
    return {
        "id": str(sid or 9646 + hour),
        "code": f"EVENT_{hour}_{day[2:4]}{day[5:7]}{day[8:10]}",
        "start": f"{day}T{hour:02d}:00:00+00:00",
        "end": f"{day}T{hour + 1:02d}:00:00+00:00",
        "duration_in_minutes": 60.0,
        "availability": availability,
        "token_cost": cost,
    }


def slots(day="2026-12-25", **kw):
    return [slot(h, day, **kw) for h in range(8, 16)]  # 08:00 to 16:00, one per hour


PAST_PUBLIC = [  # 23 past public sessions: string codes "1".."24", no token_cost
    {
        "code": str(i),
        "start": f"2026-11-{i:02d}T17:00:00+00:00",
        "end": f"2026-11-{i:02d}T18:00:00+00:00",
    }
    for i in range(1, 24)
]


def tokens_sim(autos, tokens, avail=None, events=None, memory=""):
    sim = pu_sim(
        autos,
        events=PAST_PUBLIC if events is None else events,
        available=slots() if avail is None else avail,
    )
    sim.s[TOKENS] = tokens
    sim.s["input_text.iog_power_up_last_code"] = memory
    return sim


def pu_texts(sim):
    return [
        d["message"]
        for n, d in sim.log
        if n == "persistent_notification.create"
        and d["notification_id"].startswith("iog_power_up_")
    ]


@pytest.mark.parametrize("tokens", ["0", "1", "unknown", "unavailable", "", "abc"])
@pytest.mark.parametrize("memory", ["", OLD_MEM])
def test_power_up_8_token_slots_with_too_few_or_unknown_tokens_give_no_message(
    autos, tokens, memory
):
    sim = tokens_sim(autos, tokens, memory=memory)
    assert run_ticks(sim, PUN, step=5) == []
    assert sim.s["input_text.iog_power_up_last_code"] == memory  # nothing stored either


@pytest.mark.parametrize("memory", ["", "unknown", OLD_MEM, "c:A,c:B", "2026-13-xx"])
def test_power_up_8_token_slots_with_2_tokens_give_exactly_one_message(autos, memory):
    sim = tokens_sim(autos, "2", memory=memory)
    sent = run_ticks(sim, PUN, step=5)
    assert msgs(sent) == 1 and set(sent) == {"iog_power_up_tk_2026-12-25"}
    assert sim.s["input_text.iog_power_up_tk_told"] == "t:2026-12-25"
    assert sim.s["input_text.iog_power_up_last_code"] == memory  # the old value is read only
    (text,) = pu_texts(sim)
    assert "25-12-26" in text and "08:00-09:00" in text and "15:00-16:00" in text
    assert "2 tokens" in text and "Octopus app" in text
    assert "does NOT charge by itself" in text and "Force charge" in text
    assert "Power Up joined" not in text  # that instruction is for events sessions only


def test_power_up_live_values_points_1672_tokens_0_give_no_message(autos):
    sim = tokens_sim(autos, "0", memory=OLD_MEM)
    sim.s[POINTS] = "1672"  # the points balance is not the token balance
    assert run_ticks(sim, PUN, step=5) == []
    assert "octoplus_points" not in yaml.safe_dump(autos[PUN])


def test_power_up_token_slot_that_is_full_or_costs_more_gives_no_message(autos):
    sim = tokens_sim(autos, "2", avail=slots(availability="FULL"))
    assert run_ticks(sim, PUN, n=50, step=5) == []
    sim = tokens_sim(autos, "2", avail=slots(cost=3))
    assert run_ticks(sim, PUN, n=50, step=5) == []
    bad = [
        {**s, "token_cost": c}
        for s, c in zip(slots(), [None, "x", None, "x", None, "x", None, "x"])
    ]
    sim = tokens_sim(autos, "5", avail=bad)
    assert run_ticks(sim, PUN, n=50, step=5) == []


def test_power_up_only_the_affordable_slots_are_listed(autos):
    avail = [slot(8, availability="FULL"), slot(9), slot(10, cost=5)]
    sim = tokens_sim(autos, "2", avail=avail)
    assert msgs(run_ticks(sim, PUN, n=10, step=5)) == 1
    (text,) = pu_texts(sim)
    assert "09:00-10:00" in text and "08:00" not in text and "10:00-11:00" not in text


def test_power_up_a_later_date_gives_one_more_and_an_earlier_new_date_is_told_too(autos):
    sim = tokens_sim(autos, "2")
    assert msgs(run_ticks(sim, PUN, step=5)) == 1
    sim.fake.a[PU]["available_events"] = slots() + slots("2026-12-26")
    assert msgs(run_ticks(sim, PUN, n=20, step=5, first=1500)) == 1
    assert sim.s["input_text.iog_power_up_tk_told"] == "t:2026-12-25,t:2026-12-26"
    sim.fake.a[PU]["available_events"] = slots("2026-12-24") + slots() + slots("2026-12-26")
    assert msgs(run_ticks(sim, PUN, n=20, step=5, first=1600)) == 1  # an EARLIER new date
    assert run_ticks(sim, PUN, n=300, step=5, first=1700) == []


def test_power_up_events_sessions_need_no_tokens_and_keep_the_promise(autos):
    ev = [pu_item("A", 600, 60)]
    sim = tokens_sim(autos, "0", avail=[], events=PAST_PUBLIC + ev)
    sent = run_ticks(sim, PUN, step=5)
    assert msgs(sent) == 1
    (text,) = pu_texts(sim)
    assert "Power Up joined" in text and "charges the battery from the grid" in text
    assert "tokens" not in text and "does NOT" not in text


def test_power_up_memory_helper_that_never_stores_gives_silence(autos):
    sim = tokens_sim(autos, "2")
    sim.refuse = {"input_text.iog_power_up_tk_told"}
    assert run_ticks(sim, PUN, step=5) == []
    sim = tokens_sim(autos, "0", avail=[], events=PAST_PUBLIC + [pu_item("A", 600, 60)])
    sim.refuse = {"input_text.iog_power_up_ev_told"}
    assert run_ticks(sim, PUN, step=5) == []


@pytest.mark.parametrize("ev", [None, [], [pu_item("P", -30)]])
def test_power_up_nothing_to_announce(autos, ev):
    sim = pu_sim(autos)
    sim.fake.a[PU] = {"events": ev, "available_events": ev}
    sim.tick(PUN, 0)
    assert sim.phone == []


def test_power_up_notice_honours_switches(autos):
    for sw in ("iog_off_power_up", "iog_off_all"):
        sim = pu_sim(autos, available=[pu_item()])
        sim.s[f"input_boolean.{sw}"] = "on"
        sim.tick(PUN, 0)
        assert sim.phone == []


def test_power_up_switch_covers_one_session_only(autos):
    a = pu_item("A", 10, 60)  # 15:10-16:10
    b = pu_item("B", 30, 60)  # B is listed before A ends
    sim = pu_sim(autos, events=[a, b], joined="on", until=NOW.timestamp() - 5000)  # stale end
    sim.tick(PUN, 0, "joined_on")  # turning on clears the stale end, starts the deadline
    assert (
        stored(sim) == DEFAULT_TS and sim.fake.a[DEADLINE]["timestamp"] == NOW.timestamp() + 86400
    )
    sim.tick(PUN, 5)
    assert stored(sim) == ha_as_timestamp(a["end"])  # the EARLIEST session's end, once
    sim.tick(PUN, 40)  # B is current, A is current: nothing changes
    assert stored(sim) == ha_as_timestamp(a["end"]) and sim.s[JOINED] == "on"
    sim.tick(PUN, 71)  # A is over (B still running)
    assert sim.s[JOINED] == "off" and stored(sim) == DEFAULT_TS
    assert sim.fake.a[DEADLINE]["timestamp"] == DEFAULT_TS


def test_power_up_ha_down_across_the_end_switches_off_on_start(autos):
    a = pu_item("A", 10, 60)
    sim = pu_sim(autos, events=[a], joined="on")
    sim.tick(PUN, 5)
    assert stored(sim) == ha_as_timestamp(a["end"])
    sim.tick(PUN, 400, "start")  # HA was down for hours
    assert sim.s[JOINED] == "off" and stored(sim) == DEFAULT_TS


def test_power_up_24h_deadline_survives_restarts_and_is_not_a_session_end(autos):
    sim = pu_sim(autos, joined="on")  # on, no session ever known
    sim.tick(PUN, 0, "joined_on")
    dl = sim.fake.a[DEADLINE]["timestamp"]
    assert dl == NOW.timestamp() + 86400 and stored(sim) == DEFAULT_TS
    sim.tick(PUN, 600, "start")  # restart: the deadline is kept, not restarted
    assert sim.fake.a[DEADLINE]["timestamp"] == dl and sim.s[JOINED] == "on"
    sim.tick(PUN, 24 * 60 + 5)
    assert sim.s[JOINED] == "off" and sim.fake.a[DEADLINE]["timestamp"] == DEFAULT_TS


def test_power_up_deadline_started_when_no_trigger_was_seen(autos):
    sim = pu_sim(autos, joined="on")
    sim.tick(PUN, 0)
    assert sim.fake.a[DEADLINE]["timestamp"] == NOW.timestamp() + 86400


def test_power_up_switch_off_by_hand_clears_the_helpers(autos):
    a = pu_item("A", 10, 60)
    sim = pu_sim(
        autos,
        events=[a],
        joined="on",
        until=ha_as_timestamp(a["end"]),
        deadline=NOW.timestamp() + 99,
    )
    sim.s[JOINED] = "off"
    sim.tick(PUN, 3, "joined_off")
    assert stored(sim) == DEFAULT_TS and sim.fake.a[DEADLINE]["timestamp"] == DEFAULT_TS


def test_power_up_changed_ts_variable_is_gone(autos):
    assert "changed_ts" not in vars_of(autos[PUN]) and "last_changed" not in json.dumps(autos[PUN])


# ---- structure ------------------------------------------------------------------------------


# ---- once per event: no automation may repeat a phone message on unchanged state ---------------

TOLD = "input_text.iog_alert_told"
RESTORE_AT = NOW.timestamp() - 1200  # the stuck session ended 20 min ago
NIGHT_MIN = (23 * 60 + 45) - 15 * 60  # minutes after NOW (15:00) to 23:45


def zstuck(autos, plug="EV Connected", told=""):
    """Flag on, Zappi Stopped, the restore never lands, the session is 20 min over."""
    sim = zsim(autos, [], mode="Stopped", plug=plug)
    sim.lag = True
    sim.s[FLAG] = "on"
    sim.s["input_select.iog_zappi_saved_mode"] = "Eco"
    sim.s[TOLD] = told
    sim.fake.c[FLAG] = NOW - SEC(hours=2)
    sim.fake.a["input_datetime.iog_ev_restore_at"] = {"timestamp": RESTORE_AT}
    return sim


def flapping_orphan(autos, refuse=False):
    """Flag lost, Zappi Stopped, car plugged in, the dispatch sensor flaps every tick."""
    sim = zsim(autos, [session(-300, 60)], mode="Stopped")
    sim.s[TOLD] = ""
    if refuse:
        sim.refuse = {TOLD}
    sent = []
    for i in range(300):
        sim.s[DISPATCH] = "on" if i % 2 == 0 else "off"
        sim.tick(EV, i)
        sent += sim.phone
    return sent


def _join_stuck(autos):
    return join_sim(autos, [offer(f"E{i}", 9000 + i, 2000 + i) for i in range(5)], join_ok=())


CAPS = {  # every automation that sends a phone message needs an entry
    JOIN: "scenario",
    EV: "scenario",
    PUN: "scenario",
    "iog_night_charge_watchdog": "clock",
    "iog_night_charge_morning_check": "clock",
}


def test_every_notifying_automation_in_both_files_has_a_cap(autos):
    notifying = {
        aid
        for aid, a in autos.items()
        if any(str(d.get("action", "")).startswith("notify.") for d in walk(a))
    }
    assert notifying == set(CAPS)  # a new notifier must get a cap and a test


def test_clock_notifiers_have_no_tick_trigger(autos):
    for aid, kind in CAPS.items():
        if kind == "clock":
            # IOG-31: a change of the night target by the owner is an event, not a tick.
            kinds = {
                tr["trigger"]
                for tr in autos[aid]["triggers"]
                if tr.get("entity_id") != "input_number.iog_night_target"
            }
            assert kinds <= {"time", "homeassistant"}, aid


@pytest.mark.parametrize(
    "name,make,auto_id,step,n,want",
    [
        ("join 5 failing", _join_stuck, JOIN, 1, 300, 5),
        ("stuck zappi, car plugged", zstuck, EV, 5, 288, 2),  # still STOPPED + one night reminder
        ("stuck zappi, car away", lambda a: zstuck(a, plug="EV Disconnected"), EV, 5, 288, 1),
        ("power up 8 token slots", lambda a: tokens_sim(a, "2"), PUN, 5, 300, 1),
    ],
)
def test_unchanged_state_gives_exactly_the_wanted_messages(
    autos, name, make, auto_id, step, n, want
):
    sent = run_ticks(make(autos), auto_id, n=n, step=step)
    assert msgs(sent) == want, name  # the first wanted alert goes out AND nothing repeats


def test_orphan_alert_with_a_flapping_dispatch_is_exactly_one(autos):
    assert msgs(flapping_orphan(autos)) == 1


def test_zappi_alerts_stay_silent_on_the_phone_when_the_helper_refuses(autos):
    assert flapping_orphan(autos, refuse=True) == []  # o
    sim = zstuck(autos)  # s (and n never gets a turn)
    sim.refuse = {TOLD}
    assert run_ticks(sim, EV, n=288, step=5) == []
    assert any(n == "persistent_notification.create" for n, _ in sim.log)  # the notice still shows
    sim = zstuck(autos, told=f"s:{int(RESTORE_AT)},n:,o:,d:")  # n
    assert (
        msgs(run_ticks(zstuck(autos, told=f"s:{int(RESTORE_AT)},n:,o:,d:"), EV, 1, 5, NIGHT_MIN))
        == 1
    )
    sim.refuse = {TOLD}
    assert run_ticks(sim, EV, n=1, step=5, first=NIGHT_MIN) == []
    sim = stopped_for_the_session(autos)  # d
    sim.refuse = {TOLD}
    sim.tick(EV, 71)
    assert sim.phone == []
    sim = stopped_for_the_session(autos)
    sim.tick(EV, 71)
    assert "iog_zappi_day_rate" in sim.phone


def test_session_that_vanishes_and_returns_gives_one_day_rate_notice(autos):
    sim = zsim(autos, SESSION)
    sim.s[TOLD] = ""
    sent = []
    for i in range(4):
        sim.fake.a[PD]["joined_events"] = SESSION
        sim.tick(EV, 12 + 10 * i)  # stop
        sent += sim.phone
        sim.fake.a[PD]["joined_events"] = []
        sim.tick(EV, 17 + 10 * i)  # session gone: restore
        sent += sim.phone
    assert sent.count("iog_zappi_day_rate") == 3  # one message, three devices


def test_failed_join_that_later_succeeds_is_told_as_joined(autos):
    offers = [offer("A", 9547, 400), offer("B", 9548, 500)]
    sim = join_sim(autos, offers, join_ok={"B"})
    run_ticks(sim, JOIN, n=20)
    sim.join_ok = {"A", "B"}
    run_ticks(sim, JOIN, n=20, first=20)
    titles = {}
    for n, d in sim.log:
        if n == "persistent_notification.create":
            titles.setdefault(d["notification_id"], []).append(d["title"])
    assert titles["iog_power_down_9547"] == ["Power Down join FAILED", "Power Down session joined"]
    assert titles["iog_power_down_9548"] == ["Power Down session joined"]
    assert sim.s["input_text.iog_power_down_last_code"] == "joined:9548,failed:9547"


def test_power_up_a_token_date_cannot_silence_a_free_session(autos):
    ev = pu_item("A", 600, 60)
    sim = tokens_sim(autos, "2", avail=[], events=PAST_PUBLIC + [ev], memory="ev:,tk:2099-01-01")
    sent = run_ticks(sim, PUN, n=50, step=5)
    assert msgs(sent) == 1 and set(sent) == {f"iog_power_up_ev_{int(ha_as_timestamp(ev['start']))}"}
    sim = tokens_sim(autos, "2", events=PAST_PUBLIC + [ev])  # both kinds: one each
    sent = run_ticks(sim, PUN, n=50, step=5)
    assert msgs(sent) == 2
    assert sim.s["input_text.iog_power_up_ev_told"] == f"e:{int(ha_as_timestamp(ev['start']))}"
    assert sim.s["input_text.iog_power_up_tk_told"] == "t:2026-12-25"


@pytest.mark.parametrize("key", ["id", "code", "start", "end", "octopoints_per_kwh"])
def test_join_offer_with_a_missing_key_does_not_raise(autos, key):
    o = {k: v for k, v in offer("A", 9547, 400).items() if k != key}
    run_ticks(join_sim(autos, [o]), JOIN, n=3)


@pytest.mark.parametrize("key", ["id", "start", "end"])
def test_joined_event_with_a_missing_key_does_not_raise(autos, key):
    j = {k: v for k, v in session(60).items() if k != key}
    run_ticks(join_sim(autos, [offer("A", 9547, 400)], join_ok=()), JOIN, n=1)
    sim = join_sim(autos, [offer("A", 9547, 400)])
    sim.fake.a[PD]["joined_events"] = [j]
    sim.s.update({"input_number.iog_reserve_soc": "10", SOC: "50", RES: "10"})
    for aid in (JOIN, "iog_reserve_manager", EV):
        sim.tick(aid, 0)
    sim = zsim(autos, [j])
    sim.tick(EV, 15)


@pytest.mark.parametrize("key", ["token_cost", "availability", "code", "start", "end"])
def test_power_up_slot_with_a_missing_key_does_not_raise(autos, key):
    bad = {k: v for k, v in slot(8).items() if k != key}
    run_ticks(tokens_sim(autos, "2", avail=[bad, *slots()[1:]]), PUN, n=3, step=5)
    ev = {k: v for k, v in pu_item("A", 600, 60).items() if k != key}
    run_ticks(tokens_sim(autos, "2", avail=[], events=[ev]), PUN, n=3, step=5)


# ---- IOG-30 review fixes: one test per finding, using the failure itself --------------------


def ev_item(day, hour, code="X"):
    return {
        "code": code,
        "start": f"{day}T{hour:02d}:00:00+00:00",
        "end": f"{day}T{hour + 1:02d}:00:00+00:00",
    }


EV_TOLD = "input_text.iog_power_up_ev_told"


def test_f1_free_sessions_on_the_same_or_an_earlier_date_are_still_told(autos):
    a = ev_item("2026-12-28", 17, "A")
    sim = tokens_sim(autos, "0", avail=[], events=[a])
    assert msgs(run_ticks(sim, PUN, n=20, step=5)) == 1
    b, c = ev_item("2026-12-27", 17, "B"), ev_item("2026-12-28", 18, "C")
    sim.fake.a[PU]["events"] = [a, b, c]
    sent = run_ticks(sim, PUN, n=20, step=5, first=100)
    assert msgs(sent) == 1  # ONE message covers both new sessions
    text = pu_texts(sim)[-1]
    assert "27-12-26 17:00-18:00" in text and "28-12-26 18:00-19:00" in text
    assert "28-12-26 17:00" not in text  # the first one was told already
    assert sim.s[EV_TOLD].count("e:") == 3
    assert run_ticks(sim, PUN, n=300, step=5, first=200) == []


def test_f1_old_live_formats_cause_no_repeat_and_no_error(autos):
    a = ev_item("2026-12-28", 17, "A")
    for old in ("ev:2026-12-28,tk:2026-12-26", OLD_MEM, "ev:,tk:", "garbage", "unknown"):
        sim = tokens_sim(autos, "0", avail=[], events=[a], memory=old)
        sent = run_ticks(sim, PUN, n=100, step=5)
        assert msgs(sent) == (0 if old.startswith("ev:2026-12-28") else 1), old


def test_f1_a_full_free_list_gives_silence_not_a_repeat(autos):
    full = ",".join(f"e:{int(NOW.timestamp()) + 86400 * 30 + i}" for i in range(19))
    assert len(full) <= 255
    sim = tokens_sim(autos, "0", avail=[], events=[ev_item("2026-12-28", 17)])
    sim.s[EV_TOLD] = full
    assert run_ticks(sim, PUN, n=300, step=5) == []
    assert sim.s[EV_TOLD] == full  # nothing dropped to make room
    assert any(n == "logbook.log" and "list is full" in d["message"] for n, d in sim.log)


def test_f2_one_alert_in_a_run_when_overdue_and_a_switch_is_on(autos):
    sim = zstuck(autos)
    sim.s["input_boolean.iog_off_all"] = "on"
    sim.tick(EV, 0)
    assert msgs(sim.phone) == 1
    sim.tick(EV, 5)
    assert sim.phone == []


def test_f3_a_daytime_orphan_does_not_silence_the_night(autos):
    sim = zsim(autos, [session(-300, 60)], mode="Stopped", dispatch="on")
    sim.s[TOLD] = ""
    sent = []
    for i in range(600):  # 15:00 to 01:00, the dispatch flaps every tick
        sim.s[DISPATCH] = "on" if i % 2 == 0 else "off"
        sim.tick(EV, i)
        sent += sim.phone
    assert msgs(sent) == 2
    assert sim.s[TOLD].count("o:2026-12-22") == 1 and "n,o:2026-12-22n" not in sim.s[TOLD]


def test_f4_every_failed_id_that_later_joins_is_told_as_joined(autos):
    offers = [offer("A", 9547, 400), offer("B", 9548, 500)]
    sim = join_sim(autos, offers, join_ok=())
    run_ticks(sim, JOIN, n=10)
    sim.join_ok = {"B"}
    run_ticks(sim, JOIN, n=10, first=10)
    sim.join_ok = {"A", "B"}
    run_ticks(sim, JOIN, n=10, first=20)
    titles = {}
    for n, d in sim.log:
        if n == "persistent_notification.create":
            titles.setdefault(d["notification_id"], []).append(d["title"])
    assert titles["iog_power_down_9547"] == ["Power Down join FAILED", "Power Down session joined"]
    assert titles["iog_power_down_9548"] == ["Power Down join FAILED", "Power Down session joined"]
    assert run_ticks(sim, JOIN, n=300, first=30) == []


def persistent_per_tick(sim, auto_id, n=3):
    out = []
    for i in range(n):
        before = len(sim.log)
        sim.tick(auto_id, i)
        out.append(
            (
                len(sim.phone),
                [d for k, d in sim.log[before:] if k == "persistent_notification.create"],
            )
        )
    return out


def test_f5_a_broken_helper_gives_no_phone_message_and_one_persistent_notice(autos):
    sim = zsim(autos, [session(-300, 60)], mode="Stopped", dispatch="on")
    sim.refuse = {TOLD}
    for phone, notes in persistent_per_tick(sim, EV):
        assert phone == 0 and [n["notification_id"] for n in notes] == ["iog_alert_helper_broken"]
        assert "iog_alert_told" in notes[0]["message"] and "Zappi is Stopped" in notes[0]["message"]
    sim = join_sim(autos, [offer("A", 9547, 400)], join_ok={"A"})
    sim.refuse = {"input_text.iog_power_down_last_code"}
    for phone, notes in persistent_per_tick(sim, JOIN, n=1):  # later ticks: nothing to join
        assert phone == 0 and [n["notification_id"] for n in notes] == [
            "iog_power_down_9547_memory"
        ]
    sim = tokens_sim(autos, "0", avail=[], events=[ev_item("2026-12-28", 17)])
    sim.refuse = {EV_TOLD}
    for phone, notes in persistent_per_tick(sim, PUN):
        assert phone == 0 and len(notes) == 1 and notes[0]["notification_id"].endswith("_memory")


def test_ids_are_unique_across_both_files():
    ids = [a["id"] for p in (GUARD_PATH, SS_PATH) for a in load(p).values()]
    assert len(ids) == len(set(ids)) == 8


def test_all_automations_have_a_mode_and_files_are_lf():
    for p in (GUARD_PATH, SS_PATH):
        assert b"\r" not in p.read_bytes()
        assert all(a.get("mode") for a in load(p).values())


LIVE = {  # entity ids read from the live HA snapshot (22-12-26); placeholders keep it public
    "binary_sensor.octopus_energy_<octopus_device>_intelligent_dispatching",
    "event.octopus_energy_<octopus_account>_octoplus_power_down_events",
    "sensor.octopus_energy_<octopus_account>_octoplus_points",
    "sensor.octopus_energy_<octopus_account>_octoplus_weekend_happy_hours",
    "input_boolean.iog_offwindow_owned",
    "input_boolean.iog_offwindow_user_stop",
    "input_number.iog_night_start_soc",
    "input_select.iog_force_duration",
    "number.givtcp_sd2145g043_battery_charge_rate",
    "number.givtcp_sd2145g043_battery_discharge_rate",
    "number.givtcp_sd2145g043_battery_power_reserve",
    "number.givtcp_sd2145g043_target_soc",
    "select.givtcp_sd2145g043_force_charge",
    "select.givtcp_sd2145g043_force_export",
    "select.givtcp_sd2145g043_mode",
    "select.givtcp_sd2145g043_temp_pause_charge",
    "select.givtcp_sd2145g043_temp_pause_discharge",
    "select.myenergi_zappi_16103438_charge_mode",
    "sensor.givtcp_sd2145g043_soc",
    "sensor.myenergi_zappi_16103438_plug_status",
    "sensor.myenergi_zappi_16103438_power_ct_internal_load",
    "switch.givtcp_sd2145g043_enable_charge_schedule",
    "switch.givtcp_sd2145g043_enable_discharge_schedule",
    "time.givtcp_sd2145g043_charge_end_time_slot_1",
    "time.givtcp_sd2145g043_charge_start_time_slot_1",
    "time.givtcp_sd2145g043_discharge_end_time_slot_1",
    "time.givtcp_sd2145g043_discharge_end_time_slot_2",
    "time.givtcp_sd2145g043_discharge_start_time_slot_1",
    "time.givtcp_sd2145g043_discharge_start_time_slot_2",
}
# Disabled in the registry; ha_inverter_card.py enables it (disabled_by "integration" only).
ENABLED_BY_SCRIPT = {"event.octopus_energy_<octopus_account>_octoplus_power_up_events"}
SERVICES = {"select_option", "set_value", "turn_on", "turn_off", "set_datetime"}


def helper_ids():
    out = set()
    for f in (ROOT / "ha" / "helpers").glob("*.yaml"):
        domain = f.stem.split("_saving_sessions")[0] if "saving_sessions" in f.stem else None
        data = yaml.safe_load(f.read_text(encoding="utf-8"))
        if domain:
            out |= {f"{domain}.{k}" for k in data}
        else:  # one helper per file: input_boolean_<id>.yaml
            m = re.match(r"(input_[a-z]+)_", f.stem)
            out |= {f"{m.group(1)}.{k}" for k in data}
    return out


def test_every_entity_id_exists_live_or_is_a_defined_helper():
    pattern = re.compile(
        r"\b((?:sensor|binary_sensor|select|number|time|switch|event|calendar|input_[a-z]+)\.[a-z0-9_<>]+)"
    )
    known = LIVE | ENABLED_BY_SCRIPT | helper_ids()
    for p in (GUARD_PATH, SS_PATH, ROOT / "ha" / "dashboard" / "inverter-controls.yaml"):
        for eid in set(pattern.findall(p.read_text(encoding="utf-8"))):
            if eid.split(".", 1)[1] in SERVICES:
                continue
            assert eid in known, f"{p.name}: {eid} is neither live nor a helper"


def test_helper_files_define_what_the_card_script_creates():
    spec = importlib.util.spec_from_file_location(
        "ha_inverter_card", ROOT / "scripts" / "ha_inverter_card.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    want = {f"{d}.{i}" for d, ids in mod.SS_HELPERS.items() for i in ids}
    assert want <= helper_ids()
    conf = mod.load_yaml("helpers/input_number_saving_sessions.yaml")
    assert conf["iog_reserve_soc"]["x_default"] == 10
    assert conf["iog_session_load_kw"]["x_default"] == 1.8
    assert all(
        v["x_default"] is False
        for v in mod.load_yaml("helpers/input_boolean_saving_sessions.yaml").values()
    )


def test_no_real_account_or_device_value_in_the_repo_files():
    for p in (GUARD_PATH, SS_PATH, ROOT / "ha" / "dashboard" / "inverter-controls.yaml"):
        text = p.read_text(encoding="utf-8")
        assert "<octopus_account>" in text and not re.search(r"octopus_energy_a_[0-9a-f]{8}", text)
        assert not re.search(r"octopus_energy_00000000", text)


# ---- last review fixes ---------------------------------------------------------------------


def free_events(n, day="2026-12-28", first_hour=0):
    return [ev_item(day, first_hour + i, f"S{i}") for i in range(n)]


def tag_epochs(sim):
    return sim.s[EV_TOLD].count("e:")


def test_8_free_sessions_at_once_give_one_message_with_all_8_times(autos):
    sim = tokens_sim(autos, "0", avail=[], events=free_events(8, first_hour=8))
    sent = run_ticks(sim, PUN, n=300, step=5)
    assert msgs(sent) == 1 and tag_epochs(sim) == 8
    (text,) = pu_texts(sim)
    for h in range(8, 16):
        assert f"{h:02d}:00-{h + 1:02d}:00" in text


def test_8_token_slots_plus_8_free_sessions_give_two_messages(autos):
    sim = tokens_sim(autos, "2", events=free_events(8, first_hour=8))
    sent = run_ticks(sim, PUN, n=300, step=5)
    assert msgs(sent) == 2 and tag_epochs(sim) == 8
    assert sim.s["input_text.iog_power_up_tk_told"] == "t:2026-12-25"


def test_6_free_sessions_then_2_more_give_one_message_each_time(autos):
    evs = free_events(8, first_hour=8)
    sim = tokens_sim(autos, "0", avail=[], events=evs[:6])
    assert msgs(run_ticks(sim, PUN, n=20, step=5)) == 1
    sim.fake.a[PU]["events"] = evs
    assert msgs(run_ticks(sim, PUN, n=20, step=5, first=100)) == 1
    assert "14:00-15:00" in pu_texts(sim)[-1] and "08:00-09:00" not in pu_texts(sim)[-1]
    assert tag_epochs(sim) == 8
    assert run_ticks(sim, PUN, n=300, step=5, first=200) == []


def test_duplicate_start_times_are_listed_and_stored_once(autos):
    evs = free_events(2, first_hour=8)
    sim = tokens_sim(autos, "0", avail=[], events=[evs[0], dict(evs[0], code="DUP"), evs[1]])
    assert msgs(run_ticks(sim, PUN, n=20, step=5)) == 1
    assert tag_epochs(sim) == 2 and pu_texts(sim)[-1].count("08:00-09:00") == 1


def test_30_free_sessions_at_once_announce_those_that_fit_then_stay_silent(autos):
    evs = [ev_item("2026-12-28", 0, "A")] + [
        {"code": str(i), "start": at(60 * (24 + i)), "end": at(60 * (25 + i))} for i in range(29)
    ]
    sim = tokens_sim(autos, "0", avail=[], events=evs)
    sent = run_ticks(sim, PUN, n=300, step=1)  # 5 h: no listed session has started yet
    assert msgs(sent) == 1
    told = sim.s[EV_TOLD]
    assert 0 < tag_epochs(sim) < 30 and len(told) <= 255
    # the earliest sessions were taken, in start order, and each is listed once
    epochs = sorted(int(x[2:]) for x in told.split(","))
    assert epochs == sorted(epochs) and len(set(epochs)) == len(epochs)
    assert any(n == "logbook.log" and "list is full" in d["message"] for n, d in sim.log)


def test_ev_and_tk_helpers_hold_255_characters():
    conf = yaml.safe_load((ROOT / "ha" / "helpers" / "input_text_saving_sessions.yaml").read_text())
    assert conf["iog_power_up_ev_told"]["max"] == 255 and conf["iog_power_up_tk_told"]["max"] == 255
    assert conf["iog_power_down_last_code"]["max"] == 100


def test_night_date_key_uses_local_time_across_both_clock_changes(autos):
    zi = pytest.importorskip("zoneinfo")
    try:
        london = zi.ZoneInfo("Europe/London")
    except zi.ZoneInfoNotFoundError:
        pytest.skip("no tz database")

    def key(y, m, d, hh, mm):
        now = datetime.datetime(y, m, d, hh, mm, tzinfo=london)
        return ev_branch(autos, now=now, mode="Stopped", joined=[])[1]["od"]

    # autumn change 25-10-26 (02:00 BST -> 01:00 GMT): one night key across it
    assert key(2026, 10, 24, 23, 45) == key(2026, 10, 25, 3, 0) == "2026-10-24n"
    assert key(2026, 10, 25, 6, 0) == "2026-10-25d"
    # spring change 28-03-27 (01:00 GMT -> 02:00 BST)
    assert key(2027, 3, 27, 23, 45) == key(2027, 3, 28, 2, 30) == "2027-03-27n"
    assert key(2027, 3, 28, 14, 0) == "2027-03-28d"


# ---- IOG-33: no pause on an empty battery -----------------------------------------------


def floor_run(autos, soc="4", live="4", base="4", pause="Normal", dispatch="on", trig=None):
    """Render the guard's variables and its three branch conditions: (arm, fail, release)."""
    states = {
        DISPATCH: dispatch,
        ZPOW: "0",
        SOC: soc,
        RES: live,
        "input_number.iog_reserve_soc": base,
        "select.givtcp_sd2145g043_temp_pause_discharge": pause,
    }
    fake = Fake(states, {})
    g = autos["iog_battery_guard"]
    ctx = {"trigger": types.SimpleNamespace(id=trig)} if trig else {}
    v = fake.variables(vars_of(g), ctx)
    return [fake.truth(c["conditions"][0]["value_template"], v) for c in g["actions"][3]["choose"]]


@pytest.mark.parametrize(
    "kw,arm",
    [
        ({"soc": "3"}, False),
        ({"soc": "4"}, False),
        ({"soc": "5"}, False),  # floor + 1 margin
        ({"soc": "6"}, True),
        ({"soc": "unknown"}, True),
        ({"soc": "unavailable"}, True),
        ({"live": "unknown"}, True),
        ({"base": "unknown"}, True),
        ({"soc": "40", "live": "50"}, True),  # raised session reserve: the base counts
        ({"soc": "4", "live": "50"}, False),
    ],
)
def test_guard_does_not_arm_at_the_floor(autos, kw, arm):
    assert floor_run(autos, **kw)[0] is arm


def test_guard_pause_ended_at_the_floor_is_not_re_armed(autos):
    assert floor_run(autos, trig="pause_ended")[0] is False
    assert floor_run(autos, dispatch="unknown", trig="pause_ended")[0] is False
    assert floor_run(autos, soc="6", dispatch="unknown", trig="pause_ended")[0] is True


def test_guard_still_releases_at_the_floor(autos):
    assert floor_run(autos, dispatch="off", pause="Running") == [False, False, True]
