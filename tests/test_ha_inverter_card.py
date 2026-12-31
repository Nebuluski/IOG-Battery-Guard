import importlib.util
import pathlib

import pytest

yaml = pytest.importorskip("yaml")

PATH = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "ha_inverter_card.py"
spec = importlib.util.spec_from_file_location("ha_inverter_card", PATH)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
ACC = "a_0a1b2c3d"
ARGS = ["--octopus-account", ACC]
REAL_STATE = mod.Ha.state


def test_read_env_missing_and_empty(tmp_path):
    assert mod.read_env(tmp_path / "none.env") == {}
    empty = tmp_path / "e.env"
    empty.write_text("")
    assert mod.read_env(empty) == {}


def test_read_env_parses(tmp_path):
    f = tmp_path / "x.env"
    f.write_text("# c\nHA_BASE_URL=http://h:8123\nHA_TOKEN=\n")
    assert mod.read_env(f) == {"HA_BASE_URL": "http://h:8123", "HA_TOKEN": ""}


def test_main_without_token_exits_nonzero(monkeypatch, tmp_path):
    monkeypatch.setattr(mod, "ENV", tmp_path / "missing.env")
    assert mod.main(ARGS) != 0


def test_yaml_files_load():
    assert mod.load_yaml("dashboard/inverter-controls.yaml", ACC)
    for sid in mod.SCRIPT_IDS:
        assert "sequence" in mod.load_yaml(f"scripts/{sid}.yaml")[sid]


def test_insert_card_twice_does_not_stack():
    card = mod.load_yaml("dashboard/inverter-controls.yaml")
    conf = {
        "views": [
            {
                "path": "default_view",
                "cards": [{"type": "custom:givtcp-power-flow-card"}, {"type": "x"}],
            }
        ]
    }
    mod.insert_card(conf, card)
    mod.insert_card(conf, card)
    cards = conf["views"][0]["cards"]
    assert len(cards) == 3
    assert cards[1] == card


def test_insert_card_no_default_view_raises():
    with pytest.raises(ValueError, match="default_view"):
        mod.insert_card({"views": [{"path": "other", "cards": []}]}, {"type": "x"})
    with pytest.raises(ValueError, match="default_view"):
        mod.insert_card({}, {"type": "x"})


def test_insert_card_sections_view_refused():
    conf = {"views": [{"path": "default_view", "sections": []}]}
    with pytest.raises(ValueError, match="cards"):
        mod.insert_card(conf, {"type": "x"})


ALL_HELPERS = [f"{d}.{i}" for d, ids in mod.SS_HELPERS.items() for i in ids]


class FakeHa:
    states = {}
    get_states_reply = None

    def __init__(self, base, token):
        self.ws = type("W", (), {"close": lambda self: None})()
        self.calls = 0

    def call(self, msg):
        if msg["type"] == "get_states":
            if FakeHa.get_states_reply is not None:
                return FakeHa.get_states_reply
            return {
                "success": True,
                "result": [
                    {"entity_id": k, "state": v}
                    for k, v in {**FakeHa.states, **dict.fromkeys(ALL_HELPERS, "off")}.items()
                ],
            }
        if msg["type"].endswith("/create"):
            return {"success": True, "result": {"id": mod.slug(msg["name"])}}
        if msg["type"] == "lovelace/config":
            return {"success": True, "result": {"views": [{"path": "default_view", "cards": []}]}}
        return {"success": True, "result": []}

    def rest(self, method, path, body=None):
        return 200

    def state(self, eid):
        return REAL_STATE(self, eid)

    def lovelace(self, url_path):
        return self.call({"type": "lovelace/config"}).get("result")


@pytest.fixture
def fake_main(monkeypatch, tmp_path):
    env = tmp_path / ".env"
    env.write_text("HA_BASE_URL=http://h:8123\nHA_TOKEN=t\n")
    monkeypatch.setattr(mod, "ENV", env)
    monkeypatch.setattr(mod, "Ha", FakeHa)
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    FakeHa.get_states_reply = None
    FakeHa.states = {}
    return mod.main


def test_main_fails_when_force_entity_missing(fake_main, capsys):
    FakeHa.states = {mod.FC: "Normal"}
    assert fake_main(["--no-save", *ARGS]) == 1
    assert "missing" in capsys.readouterr().err


def test_main_fails_when_all_entities_missing(fake_main):
    assert fake_main(["--no-save", *ARGS]) == 1


def test_state_error_reply_raises():
    ha = FakeHa("h", "t")
    FakeHa.get_states_reply = {"success": False, "error": {"message": "boom"}}
    with pytest.raises(RuntimeError, match="get_states failed"):
        REAL_STATE(ha, mod.FC)
    FakeHa.get_states_reply = {"success": True}
    assert REAL_STATE(ha, mod.FC) is None


def test_main_fails_on_get_states_error(fake_main, capsys):
    FakeHa.get_states_reply = {"success": False, "error": {"message": "boom"}}
    assert fake_main(["--no-save", *ARGS]) == 1
    assert "get_states failed" in capsys.readouterr().err


def test_main_passes_when_entities_present(fake_main):
    FakeHa.states = {mod.FC: "Normal", mod.FE: "Normal"}
    assert fake_main(["--no-save", *ARGS]) == 0


def _no_ha(monkeypatch, tmp_path):
    """Fail the test if main reads .env or builds an Ha connection."""

    def boom(*a, **k):
        raise AssertionError("main touched .env or HA before parsing flags")

    monkeypatch.setattr(mod, "Ha", boom)
    monkeypatch.setattr(mod, "read_env", boom)


def test_main_help_exits_zero_without_ha(monkeypatch, tmp_path, capsys):
    _no_ha(monkeypatch, tmp_path)
    with pytest.raises(SystemExit) as e:
        mod.main(["--help"])
    assert e.value.code == 0
    assert "--no-save" in capsys.readouterr().out


def test_main_unknown_flag_exits_two_without_ha(monkeypatch, tmp_path, capsys):
    _no_ha(monkeypatch, tmp_path)
    with pytest.raises(SystemExit) as e:
        mod.main([*ARGS, "--bogus"])
    assert e.value.code == 2
    assert "--bogus" in capsys.readouterr().err


# ---- IOG-30: Saving Sessions helpers and Power Up entities ---------------------------


class RecHa:
    """Records every call. Derives the entity id from the NAME of a create, as HA does."""

    def __init__(self, registry=None, existing=(), fail_service=None, drop=()):
        self.registry, self.existing, self.sent = registry or {}, set(existing), []
        self.fail_service, self.drop, self.made = fail_service, set(drop), []

    def call(self, msg):
        self.sent.append(msg)
        t = msg["type"]
        if t.endswith("/list"):
            return {"success": True, "result": [{"id": i, "name": i} for i in self.existing]}
        if t.endswith("/create"):
            hid = mod.slug(msg["name"])  # HA: slugify(name), never the YAML key
            self.made.append(f"{t.split('/')[0]}.{hid}")
            return {"success": True, "result": {"id": hid, "name": msg["name"]}}
        if t == "get_states":
            ents = [
                *self.made,
                *(f"{d}.{i}" for d, i in (e.split(".") for e in ALL_HELPERS) if i in self.existing),
            ]
            return {
                "success": True,
                "result": [{"entity_id": e} for e in ents if e not in self.drop],
            }
        if t == "config/entity_registry/get":
            ent = self.registry.get(msg["entity_id"])
            return {"success": ent is not None, "result": ent}
        if t == "call_service" and msg["domain"] == self.fail_service:
            return {"success": False, "error": {"message": "boom"}}
        return {"success": True, "result": {}}


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)


def test_every_ss_helper_has_yaml_with_a_name():
    for domain, ids in mod.SS_HELPERS.items():
        conf = mod.load_yaml(f"helpers/{domain}_saving_sessions.yaml")
        assert set(conf) == set(ids)
        assert all(conf[i]["name"] and mod.DEFAULT_KEY in conf[i] for i in ids)
        assert not any("initial" in conf[i] for i in ids)


def test_create_name_slugs_to_the_id_for_every_helper():
    ha = RecHa()
    assert mod.create_ss_helpers(ha) is True
    creates = [m for m in ha.sent if m["type"].endswith("/create")]
    assert len(creates) == len(ALL_HELPERS) == 23
    assert sorted(f"{m['type'].split('/')[0]}.{mod.slug(m['name'])}" for m in creates) == sorted(
        ALL_HELPERS
    )
    # the friendly name differs from the create name, so it needs the update call
    assert all(m["name"] == mod.slug(m["name"]).replace("_", " ") for m in creates)


def test_friendly_name_is_set_by_update_with_the_id_that_create_returned():
    conf = mod.load_yaml("helpers/input_boolean_saving_sessions.yaml")
    ha = RecHa()
    assert mod.create_ss_helpers(ha) is True
    ups = [m for m in ha.sent if m["type"] == "input_boolean/update"]
    assert len(ups) == 9
    up = next(m for m in ups if m["input_boolean_id"] == "iog_off_all")
    assert (
        up["name"] == conf["iog_off_all"]["name"]
        and "initial" not in up
        and mod.DEFAULT_KEY not in up
    )
    for i, m in enumerate(ha.sent):  # create, then update, then the default
        if m["type"] == "call_service":
            assert ha.sent[i - 1]["type"] == f"{m['domain']}/update"
            assert ha.sent[i - 2]["type"] == f"{m['domain']}/create"


def test_no_create_or_update_payload_contains_initial_or_the_default_key():
    ha = RecHa()
    assert mod.create_ss_helpers(ha) is True
    sent = [m for m in ha.sent if m["type"].endswith(("/create", "/update"))]
    assert len(sent) == 46
    assert not [m for m in sent if "initial" in m or mod.DEFAULT_KEY in m]


def test_a_missing_entity_after_create_is_a_failure_and_named(capsys):
    ha = RecHa(drop={"input_boolean.iog_off_all"})
    assert mod.create_ss_helpers(ha) is False
    assert "input_boolean.iog_off_all: MISSING" in capsys.readouterr().out.replace("helper ", "")


def test_existing_helpers_are_matched_on_id_only_never_on_name():
    conf = mod.load_yaml("helpers/input_boolean_saving_sessions.yaml")
    # a helper with the FRIENDLY name but another id is not "the same helper"
    ha = RecHa(existing=())
    ha.call = (
        lambda orig: (
            lambda m: (
                {"success": True, "result": [{"id": "other", "name": conf["iog_off_all"]["name"]}]}
                if m["type"] == "input_boolean/list"
                else orig(m)
            )
        )
    )(ha.call)
    assert mod.create_ss_helpers(ha) is True
    assert any(m["type"] == "input_boolean/create" and m["name"] == "iog off all" for m in ha.sent)


def test_defaults_set_by_one_service_call_per_type_after_create():
    ha = RecHa()
    assert mod.create_ss_helpers(ha) is True
    calls = [m for m in ha.sent if m["type"] == "call_service"]
    assert len(calls) == 23
    by = {(m["domain"], m["service_data"]["entity_id"]): m for m in calls}
    res = by[("input_number", "input_number.iog_reserve_soc")]
    assert (res["service"], res["service_data"]["value"]) == ("set_value", 10)
    assert by[("input_number", "input_number.iog_session_load_kw")]["service_data"]["value"] == 1.8
    assert by[("input_boolean", "input_boolean.iog_off_all")]["service"] == "turn_off"
    assert by[("input_text", "input_text.iog_ev_block_skip")]["service_data"]["value"] == ""
    sel = by[("input_select", "input_select.iog_zappi_saved_mode")]
    assert (sel["service"], sel["service_data"]["option"]) == ("select_option", "none")
    dt = by[("input_datetime", "input_datetime.iog_hold_until")]
    assert (
        dt["service"] == "set_datetime" and dt["service_data"]["datetime"] == "2000-01-01 00:00:00"
    )


def test_reserve_helper_minimum_is_4():
    assert mod.load_yaml("helpers/input_number_saving_sessions.yaml")["iog_reserve_soc"]["min"] == 4


def test_failed_default_exits_nonzero_and_names_the_helper(capsys):
    ha = RecHa(fail_service="input_number")
    assert mod.create_ss_helpers(ha) is False
    out = capsys.readouterr().out
    assert "FIX: set input_number.iog_reserve_soc to 10" in out
    assert "FIX: set input_number.iog_session_load_kw to 1.8" in out
    assert out.count("DEFAULT FAILED") == 3


def test_failed_create_is_reported_and_no_default_is_set():
    class NoCreate(RecHa):
        def call(self, msg):
            if msg["type"] == "input_text/create":
                self.sent.append(msg)
                return {"success": False, "error": {"message": "no"}}
            return super().call(msg)

    ha = NoCreate()
    assert mod.create_ss_helpers(ha) is False
    assert not [m for m in ha.sent if m.get("domain") == "input_text"]


def test_helpers_second_run_creates_nothing():
    ha = RecHa(existing={i for ids in mod.SS_HELPERS.values() for i in ids})
    assert mod.create_ss_helpers(ha) is True
    # an existing helper is never created again and never reset
    assert not [
        m
        for m in ha.sent
        if m["type"].endswith(("/create", "/update")) or m["type"] == "call_service"
    ]


def test_power_up_entities_enabled_only_when_disabled_by_integration():
    ev, cal = mod.power_up_entities(ACC)
    ha = RecHa({ev: {"disabled_by": "integration"}, cal: {"disabled_by": "user"}})
    assert mod.enable_power_up_entities(ha, ACC) is True
    upd = [m for m in ha.sent if m["type"] == "config/entity_registry/update"]
    assert upd == [{"type": "config/entity_registry/update", "entity_id": ev, "disabled_by": None}]


def test_power_up_entities_missing_or_enabled_left_alone():
    ev, _ = mod.power_up_entities(ACC)
    ha = RecHa({ev: {"disabled_by": None}})
    assert mod.enable_power_up_entities(ha, ACC) is True
    assert not [m for m in ha.sent if m["type"] == "config/entity_registry/update"]


def test_bad_account_exits_2_without_ha(monkeypatch, tmp_path):
    _no_ha(monkeypatch, tmp_path)
    assert mod.main(["--octopus-account", "bad"]) == 2


def test_dashboard_holds_reserve_helper_and_account_substituted():
    text = (mod.HA_DIR / "dashboard" / "inverter-controls.yaml").read_text(encoding="utf-8")
    assert "<octopus_account>" in text
    card = mod.load_yaml("dashboard/inverter-controls.yaml", ACC)
    dumped = str(card)
    assert "<octopus_account>" not in dumped and ACC in dumped
    entities = [c.get("entity") for c in card["cards"]]
    assert "input_number.iog_reserve_soc" in entities
    assert "number.givtcp_sd2145g043_battery_power_reserve" not in entities


def test_night_target_helper_default_range_and_no_initial():
    h = mod.load_yaml("helpers/input_number_saving_sessions.yaml")["iog_night_target"]
    assert (h["min"], h["max"], h["step"], h["x_default"]) == (20, 100, 1, 92)
    assert "initial" not in h
    ha = RecHa()
    assert mod.create_ss_helpers(ha) is True
    call = next(
        m
        for m in ha.sent
        if m["type"] == "call_service"
        and m["service_data"]["entity_id"] == "input_number.iog_night_target"
    )
    assert call["service_data"]["value"] == 92


def test_card_sets_the_night_target_helper_not_the_inverter():
    card = str(mod.load_yaml("dashboard/inverter-controls.yaml", ACC))
    assert "input_number.iog_night_target" in card
    assert "number.givtcp_sd2145g043_target_soc" not in card
