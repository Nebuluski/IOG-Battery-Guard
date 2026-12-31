#!/usr/bin/env python3
"""IOG battery alarm: runs on svc-jobs01 and tells the owner when HA's night charge is wrong.

Python 3 stdlib only. Env: IOG_HA_TOKEN and IOG_BATTERY_ALARM_KUMA_PUSH_URL (both required), IOG_HA_URL, IOG_NOTIFY_SCRIPT, IOG_NOTIFY_SHELL (default pwsh).
Exit codes: 0 = OK and Kuma beat sent, 1 = fault found or beat failed, 2 = config or read error.
A beat is sent only after a passing check, so a fault sends none and the monitor goes Down.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

DEFAULT_URL = "https://hass.lab.webber-family.org.uk"
DEFAULT_NOTIFY = "/opt/svc-jobs01/shared/notify-owner.ps1"
GUIDE_URL = "https://github.com/Nebuluski/IOG-Battery-Guard/blob/main/docs/setup-guide.md"
PFX = "givtcp_sd2145g043_"
E_START = f"time.{PFX}charge_start_time_slot_1"
E_END = f"time.{PFX}charge_end_time_slot_1"
E_ENABLE = f"switch.{PFX}enable_charge_schedule"
E_TARGET = f"number.{PFX}target_soc"
E_SOC = f"sensor.{PFX}soc"
E_SNAP = "input_number.iog_night_start_soc"
E_NIGHT_TARGET = "input_number.iog_night_target"
DEFAULT_TARGET = 92
EXPECTED = (E_START, E_END, E_ENABLE, E_TARGET, E_SOC)
BAD = {"unknown", "unavailable", "none", ""}
HTTP_TIMEOUT = 10
BEAT_VAR = "IOG_BATTERY_ALARM_KUMA_PUSH_URL"

SUBJ_NIGHT = "IOG battery: night charge slot WRONG"
SUBJ_MORNING = "IOG battery: did NOT charge last night"
SUBJ_READ = "IOG battery alarm: cannot read Home Assistant"


class ReadError(Exception):
    """HA cannot be read (HTTP error, timeout, 401, bad JSON)."""


def _get(base: str, token: str, path: str):
    req = urllib.request.Request(
        base.rstrip("/") + path, headers={"Authorization": f"Bearer {token}"}
    )
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:  # noqa: S310
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise ReadError(f"HTTP {exc.code} from Home Assistant for {path.split('?')[0]}") from exc
    except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError) as exc:
        raise ReadError(f"cannot reach Home Assistant: {exc}") from exc
    except ValueError as exc:
        raise ReadError(f"bad JSON from Home Assistant for {path.split('?')[0]}") from exc


def get_states(base: str, token: str) -> dict[str, dict]:
    data = _get(base, token, "/api/states")
    if not isinstance(data, list):
        raise ReadError("bad JSON from Home Assistant: /api/states is not a list")
    states = {s["entity_id"]: s for s in data if isinstance(s, dict) and "entity_id" in s}
    if not any(eid in states for eid in EXPECTED):
        raise ReadError("Home Assistant returned none of the expected entities")
    return states


def _val(states: dict, eid: str) -> str:
    s = states.get(eid)
    return "missing" if s is None else str(s.get("state", "")).strip()


def _time_is(value: str, want: str) -> bool:
    return value in (want, want[:5])


def night_target(states: dict) -> int:
    """The owner's night target; 92 when the helper is absent, not a number or out of range."""
    v = _num(_val(states, E_NIGHT_TARGET))
    return int(v) if v is not None and 20 <= v <= 100 else DEFAULT_TARGET


def check_night(states: dict) -> list[str]:
    """Return a list of problems (empty = OK)."""
    problems = []
    for eid, want in ((E_START, "23:30:00"), (E_END, "05:30:00")):
        v = _val(states, eid)
        if v.lower() in BAD or v == "missing" or not _time_is(v, want):
            problems.append(f"{eid} is '{v}' (want {want})")
    for eid, want in ((E_ENABLE, "on"), (E_TARGET, str(night_target(states)))):
        v = _val(states, eid)
        ok = v.lower() not in BAD and v != "missing"
        if ok and eid == E_TARGET:
            try:
                ok = int(float(v)) == int(want)
            except (ValueError, OverflowError):
                ok = False
        elif ok:
            ok = v == want
        if not ok:
            problems.append(f"{eid} is '{v}' (want {want})")
    return problems


def _parse_ts(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _num(text: str) -> float | None:
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def window_2330_utc(now: datetime) -> tuple[datetime, datetime]:
    """23:30 London time on the latest evening that is not after now, as UTC."""
    london = ZoneInfo("Europe/London")
    local = now.astimezone(london)
    day = local.date()
    if local.replace(hour=23, minute=30, second=0, microsecond=0) > local:
        day -= timedelta(days=1)
    start = datetime(day.year, day.month, day.day, 23, 30, tzinfo=london)
    start_utc = start.astimezone(timezone.utc)
    return start_utc, start_utc + timedelta(minutes=1)


def history_soc_at_2330(base: str, token: str, now: datetime) -> float | None:
    start, end = window_2330_utc(now)
    q = urllib.parse.urlencode(
        {"end_time": end.isoformat(), "filter_entity_id": E_SOC, "minimal_response": ""}
    )
    path = "/api/history/period/" + urllib.parse.quote(start.isoformat()) + "?" + q
    data = _get(base, token, path)
    if not isinstance(data, list):
        raise ReadError("bad JSON from Home Assistant: history is not a list")
    if not data or data[0] == []:
        return None
    if not isinstance(data[0], list) or not isinstance(data[0][0], dict):
        raise ReadError("bad JSON from Home Assistant: odd history row")
    return _num(data[0][0].get("state"))


def check_morning(
    states: dict, base: str, token: str, now: datetime | None = None
) -> tuple[list[str], str]:
    """Return (problems, info). History at 23:30 is the primary start level.

    The HA helper is a cross-check only: a mismatch is reported, never a fault.
    No history value, or no usable battery level, raises ReadError (exit 2).
    """
    now = now or datetime.now(timezone.utc)
    soc = _num(_val(states, E_SOC))
    if soc is None:
        raise ReadError(f"{E_SOC} is '{_val(states, E_SOC)}' (cannot read battery level)")
    start = history_soc_at_2330(base, token, now)
    if start is None:
        raise ReadError("no battery level in HA history at or before 23:30")
    gain = soc - start
    info = f"soc_now={soc:g} soc_2330={start:g} gain={gain:g} source=HA history"
    snap = states.get(E_SNAP)
    snap_val = _num(_val(states, E_SNAP)) if snap else None
    if snap_val is None:
        info += f"; cross-check: {E_SNAP} is '{_val(states, E_SNAP)}' (not usable)"
    elif abs(snap_val - start) > 2:
        info += f"; cross-check MISMATCH: {E_SNAP}={snap_val:g} but history says {start:g}"
    else:
        info += f"; cross-check ok ({E_SNAP}={snap_val:g})"
    problems: list[str] = []
    want = min(80, night_target(states) - 2)  # a low night target is not a fault
    if soc < want and gain < 20:
        problems.append(
            f"battery is {soc:g}% now, was {start:g}% at 23:30 (gain {gain:g}); "
            f"want {want}% or more, or a gain of 20 or more"
        )
    return problems, info


def build_body(subject: str, problems: list[str], check: str, target: int | None = None) -> str:
    aim = "your night target" if target is None else f"target {target}%"
    lines = [subject, "", "What the alarm found:"]
    lines += [f"- {p}" for p in problems]
    lines += [
        "",
        "What Home Assistant does by itself: its watchdog automation tries to set the "
        f"night charge slot (23:30 to 05:30, {aim}) again. This alarm only reads "
        "and tells you. It changes nothing.",
        "",
        f"Check that ran: {check}",
        f"Guide: {GUIDE_URL}",
    ]
    return "\n".join(lines) + "\n"


def notify(subject: str, body: str, dry_run: bool) -> bool:
    if dry_run:
        print(f"DRY RUN: would send notify with subject: {subject}\n{body}")
        return True
    script = os.environ.get("IOG_NOTIFY_SCRIPT", DEFAULT_NOTIFY)
    fd, path = tempfile.mkstemp(prefix="iog-alarm-", suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(body)
        shell = os.environ.get("IOG_NOTIFY_SHELL", "").strip() or "pwsh"
        cmd = [shell]
        if os.path.basename(shell).lower().startswith(("pwsh", "powershell")):
            cmd += ["-NoProfile", "-File"]
        cmd += [script, "-Subject", subject, "-BodyFile", path]
        try:
            proc = subprocess.run(  # noqa: S603
                cmd,
                capture_output=True,
                text=True,
                timeout=120,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"notify failed to run: {exc}", file=sys.stderr)
            return False
        if proc.returncode != 0:
            print(
                f"notify failed (exit {proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}",
                file=sys.stderr,
            )
            return False
        return True
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def send_beat() -> int:
    """GET the Kuma push URL after a passing check. 0 = sent, 2 = URL unset, 1 = push failed."""
    url = os.environ.get(BEAT_VAR, "").strip()
    if not url.startswith(("http://", "https://")):
        print(f"ERROR: {BEAT_VAR} is unset or not an http(s) URL (value withheld)", file=sys.stderr)
        return 2
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:  # noqa: S310
            resp.read()
    except Exception as exc:  # noqa: BLE001 -- any push failure must fail the unit
        print(f"ERROR: Kuma beat failed ({type(exc).__name__}); value withheld", file=sys.stderr)
        return 1
    print("heartbeat sent")
    return 0


def run(check: str, dry_run: bool = False, now: datetime | None = None) -> int:
    token = os.environ.get("IOG_HA_TOKEN", "").strip()
    base = os.environ.get("IOG_HA_URL", "").strip() or DEFAULT_URL
    if not token:
        problems = ["IOG_HA_TOKEN is not set on the job host"]
        print("ERROR: IOG_HA_TOKEN is not set", file=sys.stderr)
        notify(SUBJ_READ, build_body(SUBJ_READ, problems, check), dry_run)
        return 2
    try:
        states = get_states(base, token)
        target = night_target(states)
        if check == "night":
            problems, info = check_night(states), ""
            subject = SUBJ_NIGHT
        else:
            problems, info = check_morning(states, base, token, now)
            subject = SUBJ_MORNING
    except ReadError as exc:
        problems = [f"cannot read HA: {exc}"]
        print(f"ERROR: {problems[0]}", file=sys.stderr)
        notify(SUBJ_READ, build_body(SUBJ_READ, problems, check), dry_run)
        return 2
    if not problems:
        if check == "night":
            print(f"OK night slot 23:30-05:30 enabled, target {target}")
        else:
            print(f"OK morning {info}")
        return 0 if dry_run else send_beat()
    if info:
        problems.append(info)
    print(f"FAULT {check}: " + "; ".join(problems), file=sys.stderr)
    notify(subject, build_body(subject, problems, check, target), dry_run)
    return 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", required=True, choices=["night", "morning"])
    ap.add_argument("--dry-run", action="store_true", help="do not call notify; print it")
    args = ap.parse_args(argv)
    return run(args.check, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
