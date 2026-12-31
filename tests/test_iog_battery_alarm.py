import importlib.util
import json
import pathlib
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

PATH = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "iog_battery_alarm.py"
spec = importlib.util.spec_from_file_location("iog_battery_alarm", PATH)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

TOKEN = "test-token-xyz"
BEAT_ID = "test-beat-abc"


def good_states():
    return {
        mod.E_START: "23:30:00",
        mod.E_END: "05:30:00",
        mod.E_ENABLE: "on",
        mod.E_TARGET: "92",
        mod.E_SOC: "95",
        mod.E_SNAP: "10",
    }


class Fake:
    def __init__(self):
        self.states = good_states()
        self.history = "10"  # SOC at 23:30; None = empty history
        self.status = 200
        self.delay = 0.0
        self.raw = None
        self.raw_history = None
        self.auth = []
        self.beats = []
        self.beat_status = 200


@pytest.fixture
def ha(monkeypatch):
    fake = Fake()

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path.startswith("/api/push/"):
                fake.beats.append(self.path)
                self.send_response(fake.beat_status)
                self.end_headers()
                return
            fake.auth.append(self.headers.get("Authorization"))
            if fake.delay:
                time.sleep(fake.delay)
            if fake.status != 200:
                self.send_response(fake.status)
                self.end_headers()
                return
            if fake.raw is not None:
                body = fake.raw
            elif self.path.startswith("/api/states"):
                body = json.dumps(
                    [
                        {"entity_id": k, "state": v, "last_updated": "2026-12-09T00:00:00+00:00"}
                        for k, v in fake.states.items()
                    ]
                ).encode()
            elif self.path.startswith("/api/history/period") and fake.raw_history is not None:
                body = fake.raw_history
            elif self.path.startswith("/api/history/period"):
                data = [[{"entity_id": mod.E_SOC, "state": fake.history}]] if fake.history else []
                body = json.dumps(data).encode()
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("IOG_HA_URL", f"http://127.0.0.1:{srv.server_port}")
    monkeypatch.setenv("IOG_HA_TOKEN", TOKEN)
    monkeypatch.setenv(mod.BEAT_VAR, f"http://127.0.0.1:{srv.server_port}/api/push/{BEAT_ID}")
    yield fake
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def notify(monkeypatch, tmp_path):
    log = tmp_path / "notify.log"
    stub = tmp_path / "stub.py"
    stub.write_text(
        "import sys\n"
        "a = sys.argv\n"
        f"open({str(log)!r}, 'w').write(a[a.index('-Subject')+1] + '\\n' + open(a[a.index('-BodyFile')+1]).read())\n"
    )
    monkeypatch.setenv("IOG_NOTIFY_SHELL", sys.executable)
    monkeypatch.setenv("IOG_NOTIFY_SCRIPT", str(stub))
    return log


def test_night_pass(ha, notify, capsys):
    assert mod.run("night") == 0
    assert capsys.readouterr().out.startswith("OK night")
    assert not notify.exists()
    assert ha.auth[0] == f"Bearer {TOKEN}"


def test_night_accepts_hhmm(ha, notify):
    ha.states[mod.E_START] = "23:30"
    assert mod.run("night") == 0


@pytest.mark.parametrize(
    ("eid", "bad"),
    [
        ("start", "22:00:00"),
        ("end", "04:00:00"),
        ("enable", "off"),
        ("target", "80"),
        ("target", "unknown"),
        ("start", "unavailable"),
    ],
)
def test_night_faults(ha, notify, eid, bad):
    key = {
        "start": mod.E_START,
        "end": mod.E_END,
        "enable": mod.E_ENABLE,
        "target": mod.E_TARGET,
    }[eid]
    ha.states[key] = bad
    assert mod.run("night") == 1
    text = notify.read_text()
    assert "night charge slot WRONG" in text
    assert bad in text
    assert "setup-guide.md" in text


def test_night_missing_entity_is_fault(ha, notify):
    del ha.states[mod.E_TARGET]
    assert mod.run("night") == 1


def test_second_run_same_result(ha, notify):
    ha.states[mod.E_ENABLE] = "off"
    assert mod.run("night") == 1
    notify.unlink()
    assert mod.run("night") == 1
    assert notify.exists()
    ha.states[mod.E_ENABLE] = "on"
    assert mod.run("night") == 0


def test_morning_pass_charged(ha, notify, capsys):
    ha.history, ha.states[mod.E_SOC] = "10", "95"
    assert mod.run("morning") == 0
    out = capsys.readouterr().out
    assert out.startswith("OK morning")
    assert "source=HA history" in out
    assert "cross-check ok" in out


def test_morning_pass_already_full(ha, notify):
    ha.history, ha.states[mod.E_SOC] = "90", "92"
    assert mod.run("morning") == 0


def test_morning_fault_not_charged(ha, notify):
    ha.history, ha.states[mod.E_SOC] = "30", "35"
    ha.states[mod.E_SNAP] = "30"
    assert mod.run("morning") == 1
    text = notify.read_text()
    assert "did NOT charge last night" in text
    assert "35" in text


def test_morning_uses_history_not_helper(ha, notify, capsys):
    # helper says 10 (would pass), history says 70 (gain 5 at soc 75 -> fault)
    ha.history, ha.states[mod.E_SOC], ha.states[mod.E_SNAP] = "70", "75", "10"
    assert mod.run("morning") == 1
    assert "MISMATCH" in notify.read_text()


def test_morning_helper_mismatch_is_not_a_fault(ha, notify, capsys):
    ha.history, ha.states[mod.E_SOC], ha.states[mod.E_SNAP] = "10", "95", "50"
    assert mod.run("morning") == 0
    assert "MISMATCH" in capsys.readouterr().out


@pytest.mark.parametrize("snap", ["unknown", "unavailable"])
def test_morning_helper_unusable_is_not_a_fault(ha, notify, capsys, snap):
    ha.states[mod.E_SNAP] = snap
    assert mod.run("morning") == 0
    assert "not usable" in capsys.readouterr().out


def test_morning_helper_missing_is_not_a_fault(ha, notify):
    del ha.states[mod.E_SNAP]
    assert mod.run("morning") == 0


def test_morning_no_history_is_cannot_read(ha, notify):
    ha.history = None
    assert mod.run("morning") == 2
    assert "cannot read Home Assistant" in notify.read_text()


def test_morning_history_unknown_is_cannot_read(ha, notify):
    ha.history = "unavailable"
    assert mod.run("morning") == 2


@pytest.mark.parametrize("check", ["night", "morning"])
def test_empty_states_is_read_error(ha, notify, check):
    ha.states = {}
    assert mod.run(check) == 2
    assert "cannot read Home Assistant" in notify.read_text()


@pytest.mark.parametrize("check", ["night", "morning"])
def test_no_expected_entities_is_read_error(ha, notify, check):
    ha.states = {"sensor.unrelated": "1"}
    assert mod.run(check) == 2
    assert "cannot read Home Assistant" in notify.read_text()


@pytest.mark.parametrize("soc", ["unavailable", "unknown", "garbage", None])
def test_morning_soc_unreadable_is_read_error(ha, notify, soc):
    if soc is None:
        del ha.states[mod.E_SOC]
    else:
        ha.states[mod.E_SOC] = soc
    assert mod.run("morning") == 2
    assert "cannot read Home Assistant" in notify.read_text()


def test_history_window_before_2330(ha):
    # 09:00 UTC -> window starts the previous evening 23:30 local
    now = datetime(2026, 12, 9, 9, 0, tzinfo=timezone.utc)
    assert mod.history_soc_at_2330(mod.os.environ["IOG_HA_URL"], TOKEN, now) == 10.0


def test_401_is_read_error(ha, notify):
    ha.status = 401
    assert mod.run("night") == 2
    assert "cannot read Home Assistant" in notify.read_text()
    assert TOKEN not in notify.read_text()


def test_bad_json(ha, notify):
    ha.raw = b"not json"
    assert mod.run("night") == 2


def test_timeout(ha, notify, monkeypatch):
    monkeypatch.setattr(mod, "HTTP_TIMEOUT", 0.2)
    ha.delay = 1.0
    assert mod.run("night") == 2
    assert "cannot read Home Assistant" in notify.read_text()


def test_timeout_is_at_most_20s():
    assert mod.HTTP_TIMEOUT <= 20


def test_unreachable(monkeypatch, notify):
    monkeypatch.setenv("IOG_HA_TOKEN", TOKEN)
    monkeypatch.setenv("IOG_HA_URL", "http://127.0.0.1:1")
    assert mod.run("night") == 2
    assert "cannot read Home Assistant" in notify.read_text()


def test_missing_token(monkeypatch, notify, capsys):
    monkeypatch.delenv("IOG_HA_TOKEN", raising=False)
    assert mod.run("night") == 2
    assert "IOG_HA_TOKEN" in capsys.readouterr().err
    assert "cannot read Home Assistant" in notify.read_text()


def test_dry_run_does_not_notify(ha, notify, capsys):
    ha.states[mod.E_ENABLE] = "off"
    assert mod.run("night", dry_run=True) == 1
    assert not notify.exists()
    assert "DRY RUN" in capsys.readouterr().out


def test_notify_failure_still_nonzero(ha, monkeypatch, tmp_path, capsys):
    stub = tmp_path / "fail.py"
    stub.write_text("import sys\nsys.stderr.write('boom')\nsys.exit(3)\n")
    monkeypatch.setenv("IOG_NOTIFY_SHELL", sys.executable)
    monkeypatch.setenv("IOG_NOTIFY_SCRIPT", str(stub))
    ha.states[mod.E_ENABLE] = "off"
    assert mod.run("night") == 1
    assert "notify failed" in capsys.readouterr().err


def test_temp_file_removed(ha, notify, monkeypatch, tmp_path):
    monkeypatch.setattr(mod.tempfile, "tempdir", str(tmp_path))
    ha.states[mod.E_ENABLE] = "off"
    mod.run("night")
    assert not list(tmp_path.glob("iog-alarm-*"))


def test_token_never_printed(ha, notify, capsys):
    ha.states[mod.E_ENABLE] = "off"
    mod.run("night")
    cap = capsys.readouterr()
    assert TOKEN not in cap.out + cap.err


def test_main_cli(ha, notify):
    assert mod.main(["--check", "night"]) == 0


def test_window_gmt_and_bst():
    utc = timezone.utc
    # winter: London == UTC
    start, end = mod.window_2330_utc(datetime(2026, 12, 9, 5, 50, tzinfo=utc))
    assert start == datetime(2026, 12, 8, 23, 30, tzinfo=utc)
    assert end - start == timedelta(minutes=1)
    # summer (BST): 23:30 London is 22:30 UTC
    start, _ = mod.window_2330_utc(datetime(2026, 7, 9, 4, 50, tzinfo=utc))
    assert start == datetime(2026, 7, 8, 22, 30, tzinfo=utc)


def test_window_across_clock_changes():
    utc = timezone.utc
    # clocks go forward 29-03-26 01:00 UTC; 28-03 evening is still GMT
    start, _ = mod.window_2330_utc(datetime(2026, 3, 29, 4, 50, tzinfo=utc))
    assert start == datetime(2026, 3, 28, 23, 30, tzinfo=utc)
    # morning after: 30-03 05:50 BST = 04:50 UTC, 29-03 23:30 BST = 22:30 UTC
    start, _ = mod.window_2330_utc(datetime(2026, 3, 30, 4, 50, tzinfo=utc))
    assert start == datetime(2026, 3, 29, 22, 30, tzinfo=utc)
    # clocks go back 25-10-26; night of 24-10 is BST, night of 25-10 is GMT
    start, _ = mod.window_2330_utc(datetime(2026, 10, 25, 5, 50, tzinfo=utc))
    assert start == datetime(2026, 10, 24, 22, 30, tzinfo=utc)
    start, _ = mod.window_2330_utc(datetime(2026, 10, 26, 5, 50, tzinfo=utc))
    assert start == datetime(2026, 10, 25, 23, 30, tzinfo=utc)


@pytest.mark.parametrize("raw", [b"{}", b"[5]", b"[[5]]", b"[[null]]", b'[["x"]]', b'"s"'])
def test_odd_history_shapes_are_read_error(ha, notify, raw):
    ha.raw_history = raw
    assert mod.run("morning") == 2
    assert "cannot read Home Assistant" in notify.read_text()


def test_incomplete_read_is_read_error(monkeypatch):
    import http.client

    def boom(*a, **k):
        raise http.client.IncompleteRead(b"part")

    monkeypatch.setattr(mod.urllib.request, "urlopen", boom)
    with pytest.raises(mod.ReadError):
        mod.get_states("http://x", "t")


def test_incomplete_read_exit_code(ha, notify, monkeypatch):
    import http.client

    def boom(*a, **k):
        raise http.client.RemoteDisconnected("gone")

    monkeypatch.setattr(mod.urllib.request, "urlopen", boom)
    assert mod.run("night") == 2


@pytest.mark.parametrize(
    "helper,target,want",
    [
        (None, "92", 0),  # helper not made yet
        (None, "80", 1),
        ("80.0", "80", 0),
        ("80", "92", 1),
        ("unknown", "92", 0),
        ("unavailable", "92", 0),
        ("abc", "92", 0),
        ("nan", "92", 0),
        ("10", "92", 0),  # out of range
        ("19", "92", 0),  # 19 = not set
        ("101", "92", 0),
    ],
)
def test_night_target_comes_from_the_helper(ha, notify, helper, target, want):
    if helper is not None:
        ha.states[mod.E_NIGHT_TARGET] = helper
    ha.states[mod.E_TARGET] = target
    assert mod.run("night") == want


def test_morning_low_target_is_not_a_fault(ha, notify):
    ha.states[mod.E_NIGHT_TARGET] = "60"
    ha.history, ha.states[mod.E_SOC] = "50", "60"
    assert mod.run("morning") == 0
    ha.states[mod.E_SOC] = "55"
    assert mod.run("morning") == 1


@pytest.mark.parametrize("check", ["night", "morning"])
def test_pass_sends_one_beat_each_run(ha, notify, capsys, check):
    assert mod.run(check) == 0
    assert len(ha.beats) == 1
    assert mod.run(check) == 0
    assert len(ha.beats) == 2
    cap = capsys.readouterr()
    assert "heartbeat sent" in cap.out
    assert BEAT_ID not in cap.out + cap.err


def test_fault_sends_no_beat(ha, notify):
    ha.states[mod.E_ENABLE] = "off"
    assert mod.run("night") == 1
    assert ha.beats == []


def test_read_error_sends_no_beat(ha, notify):
    ha.states = {}
    assert mod.run("night") == 2
    assert ha.beats == []


def test_dry_run_sends_no_beat(ha, notify):
    assert mod.run("night", dry_run=True) == 0
    assert ha.beats == []


@pytest.mark.parametrize("value", [None, "", "  ", "test-beat-abc"])
def test_unset_beat_url_skips_and_exits_2(ha, notify, monkeypatch, capsys, value):
    if value is None:
        monkeypatch.delenv(mod.BEAT_VAR)
    else:
        monkeypatch.setenv(mod.BEAT_VAR, value)
    assert mod.run("night") == 2
    assert ha.beats == []
    cap = capsys.readouterr()
    assert mod.BEAT_VAR in cap.err
    assert "heartbeat sent" not in cap.out
    assert BEAT_ID not in cap.out + cap.err


def test_failed_beat_exits_1_without_url(ha, notify, capsys):
    ha.beat_status = 500
    assert mod.run("night") == 1
    assert len(ha.beats) == 1
    cap = capsys.readouterr()
    assert "Kuma beat failed (HTTPError)" in cap.err
    assert "heartbeat sent" not in cap.out
    assert BEAT_ID not in cap.out + cap.err
    assert "127.0.0.1" not in cap.out + cap.err
    assert not notify.exists()
