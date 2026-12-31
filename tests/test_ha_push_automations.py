"""IOG-23: checks on scripts/ha_push_automations.py. No network: only the HTTP layer is mocked."""

import importlib.util
import pathlib

import pytest

pytest.importorskip("yaml")

PATH = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "ha_push_automations.py"
spec = importlib.util.spec_from_file_location("ha_push_automations", PATH)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

DEV = "abc123"
ACC = "a_0a1b2c3d"


IDS = [
    "iog_battery_guard",
    "iog_offwindow_charge",
    "iog_night_charge_watchdog",
    "iog_night_charge_morning_check",
    "iog_power_down_join",
    "iog_reserve_manager",
    "iog_power_down_ev_block",
    "iog_power_up_notify",
]


def test_render_substitutes_device_everywhere():
    autos = mod.render_all(DEV, ACC)
    assert [a["id"] for a in autos] == IDS
    text = str(autos)
    assert "<octopus_device>" not in text and "<octopus_account>" not in text
    assert f"event.octopus_energy_{ACC}_octoplus_power_down_events" in text
    assert f"binary_sensor.octopus_energy_{DEV}_intelligent_dispatching" in text


def test_render_empty_file_raises():
    with pytest.raises(ValueError):
        mod.render("", DEV)


def test_unknown_flag_exits_2():
    with pytest.raises(SystemExit) as e:
        mod.main(["--octopus-device", DEV, "--octopus-account", ACC, "--bogus"])
    assert e.value.code == 2


def test_missing_device_exits_2():
    with pytest.raises(SystemExit) as e:
        mod.main([])
    assert e.value.code == 2


def test_malformed_device_exits_2():
    assert mod.main(["--octopus-device", "<x y>", "--octopus-account", ACC]) == 2


def test_dry_run_prints_ids_and_makes_no_call(monkeypatch, capsys):
    monkeypatch.setattr(mod, "post", lambda *a: pytest.fail("network used"))
    assert mod.main(["--octopus-device", DEV, "--octopus-account", ACC, "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "iog_offwindow_charge" in out and "iog_battery_guard" in out


def test_no_token_exits_nonzero(monkeypatch, tmp_path):
    monkeypatch.setattr(mod, "ENV", tmp_path / "none.env")
    assert mod.main(["--octopus-device", DEV, "--octopus-account", ACC]) == 2


def _env(monkeypatch, tmp_path):
    f = tmp_path / ".env"
    f.write_text("HA_BASE_URL=http://ha:8123/\nHA_TOKEN=tok-secret\n")
    monkeypatch.setattr(mod, "ENV", f)
    monkeypatch.setattr(mod, "fetch_entity_ids", lambda b, t: set(mod.required_helpers()))


def test_push_posts_each_then_reloads_and_hides_token(monkeypatch, tmp_path, capsys):
    _env(monkeypatch, tmp_path)
    calls = []
    monkeypatch.setattr(mod, "post", lambda b, t, p, body: calls.append((b, p, body)) or 200)
    assert mod.main(["--octopus-device", DEV, "--octopus-account", ACC]) == 0
    assert [c[1] for c in calls] == [
        *(f"/api/config/automation/config/{i}" for i in IDS),
        "/api/services/automation/reload",
    ]
    assert calls[0][0] == "http://ha:8123"
    assert "tok-secret" not in capsys.readouterr().out


def test_push_http_error_exits_1(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    monkeypatch.setattr(mod, "post", lambda b, t, p, body: 400 if "offwindow" in p else 200)
    assert mod.main(["--octopus-device", DEV, "--octopus-account", ACC]) == 1


def test_missing_account_exits_2():
    with pytest.raises(SystemExit) as e:
        mod.main(["--octopus-device", DEV])
    assert e.value.code == 2


@pytest.mark.parametrize("bad", ["<octopus_account>", "A_0A1B2C3D", "a_123", "x_0a1b2c3d", ""])
def test_malformed_account_exits_2(bad):
    assert mod.main(["--octopus-device", DEV, "--octopus-account", bad]) == 2


def test_duplicate_id_across_files_is_an_error(tmp_path):
    one = tmp_path / "one.yaml"
    two = tmp_path / "two.yaml"
    one.write_text("- id: same\n  alias: a\n")
    two.write_text("- id: same\n  alias: b\n")
    with pytest.raises(ValueError, match="duplicate"):
        mod.render_all(DEV, ACC, paths=(one, two))


def test_duplicate_id_exits_2_before_any_call(monkeypatch, tmp_path, capsys):
    one = tmp_path / "one.yaml"
    one.write_text("- id: same\n  alias: a\n- id: same\n  alias: b\n")
    monkeypatch.setattr(mod, "SRCS", (one,))
    monkeypatch.setattr(mod, "post", lambda *a: pytest.fail("network used"))
    monkeypatch.setattr(mod, "ENV", tmp_path / "none.env")
    assert mod.main(["--octopus-device", DEV, "--octopus-account", ACC]) == 2


def run_main(monkeypatch, have):
    posts = []
    monkeypatch.setattr(mod, "read_env", lambda path: {"HA_BASE_URL": "http://ha", "HA_TOKEN": "t"})
    monkeypatch.setattr(mod, "fetch_entity_ids", lambda base, token: set(have))
    monkeypatch.setattr(mod, "post", lambda base, token, path, body: posts.append(path) or 200)
    rc = mod.main(["--octopus-device", DEV, "--octopus-account", ACC])
    return rc, posts


def test_required_helpers_come_from_the_yaml_files():
    names = mod.required_helpers()
    assert "input_text.iog_alert_told" in names and "input_text.iog_power_up_ev_told" in names
    assert all(not n.endswith("_") for n in names)
    assert names == sorted(set(names))


def test_missing_helper_posts_nothing_names_it_and_exits_non_zero(monkeypatch, capsys):
    have = set(mod.required_helpers()) - {"input_text.iog_alert_told"}
    rc, posts = run_main(monkeypatch, have)
    err = capsys.readouterr().err
    assert rc == 1 and posts == []
    assert "input_text.iog_alert_told" in err and "ha_inverter_card.py" in err


def test_all_helpers_present_pushes_every_automation_and_reloads(monkeypatch):
    rc, posts = run_main(monkeypatch, mod.required_helpers())
    assert rc == 0 and len(posts) == len(IDS) + 1 and posts[-1].endswith("/automation/reload")


def test_unreadable_states_pushes_nothing(monkeypatch):
    def boom(base, token):
        raise OSError("down")

    posts = []
    monkeypatch.setattr(mod, "read_env", lambda path: {"HA_BASE_URL": "http://ha", "HA_TOKEN": "t"})
    monkeypatch.setattr(mod, "fetch_entity_ids", boom)
    monkeypatch.setattr(mod, "post", lambda *a: posts.append(a) or 200)
    assert mod.main(["--octopus-device", DEV, "--octopus-account", ACC]) == 1 and posts == []


def test_a_yaml_comment_cannot_add_a_required_helper(tmp_path):
    f = tmp_path / "a.yaml"
    f.write_text(
        "# input_boolean.iog_off_* is a comment\n"
        "- id: x\n  actions:\n    - entity_id: input_boolean.iog_real  # input_text.iog_ghost\n",
        encoding="utf-8",
    )
    assert mod.required_helpers([f]) == ["input_boolean.iog_real"]


def test_missing_night_target_helper_refuses_the_push(monkeypatch, capsys):
    have = set(mod.required_helpers()) - {"input_number.iog_night_target"}
    assert len(have) == len(mod.required_helpers()) - 1
    rc, posts = run_main(monkeypatch, have)
    assert rc == 1 and posts == []
    assert "input_number.iog_night_target" in capsys.readouterr().err
