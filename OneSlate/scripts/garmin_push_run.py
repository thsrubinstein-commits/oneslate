#!/usr/bin/env python3
"""
Put today's Inkboard run on the Garmin calendar, so it shows up on the watch.

  1. Get today's coach decision:
       - the pin the app already saved for today (boards.data.coachPinSync), or
       - if there is none yet (or sleep landed after it), run the real index.html in a
         headless browser and read the pin it makes. Same coach code, nothing re-implemented.
         The page only gets a stand-in login. Its database reads are answered here, limited
         to one user, and every write it tries is swallowed, so this can't change the board.
  2. Turn it into a Garmin workout (warm up / reps / cool down on workout days).
  3. Schedule it for today, replacing the one this script made earlier. Rest day = remove it.

It only ever deletes workouts that carry its own marker. It stops once today's run is logged.
This repo is public, so its Actions logs are too: never print the workout or health data.

Env: same as garmin_sync.py. Optional: RUN_TZ (default America/New_York), DRY_RUN=1 (local
only: print the workout, don't touch Garmin), CHROMIUM_PATH.
"""

import datetime as dt
import functools
import hashlib
import http.server
import json
import os
import pathlib
import re
import sys
import threading
import time
import urllib.parse
from zoneinfo import ZoneInfo

import garth
import requests

import garmin_sync as gs

# A secret pasted with a line break at the end makes an invalid URL or header.
for _k in ("SUPABASE_URL", "SUPABASE_SERVICE_KEY", "SUPABASE_USER_ID"):
    if _k in os.environ:
        os.environ[_k] = os.environ[_k].strip()

ROOT = pathlib.Path(__file__).resolve().parents[2]
TZ_NAME = os.environ.get("RUN_TZ") or "America/New_York"
TZ = ZoneInfo(TZ_NAME)
DRY_RUN = os.environ.get("DRY_RUN", "") not in ("", "0", "false")
PREFIX = "Inkboard: "
MARKER = "inkboard-auto"
MILE = 1609.344
READ_TABLES = {"boards", "sleep", "runs", "running_settings"}


def log(event, **kv):
    print(f"[garmin-run] {event} " + " ".join(f"{k}={v}" for k, v in kv.items()), flush=True)


# ------------------------------------------------------------------ Supabase (read only)
def sb_get(table, **params):
    url, key, uid = gs._sb()
    r = requests.get(f"{url}/rest/v1/{table}", params={**params, "user_id": f"eq.{uid}"},
                     headers={"apikey": key, "Authorization": f"Bearer {key}"}, timeout=30)
    r.raise_for_status()
    return r.json()


def parse_ts(s):
    t = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def ran_today(today):
    since = dt.datetime.combine(today, dt.time(), TZ).astimezone(dt.timezone.utc).isoformat()
    return bool(sb_get("runs", select="id", started_at=f"gte.{since}", limit="1"))


def saved_pin(today):
    """Today's pin from the app, unless it is older than last night's sleep data."""
    rows = sb_get("boards", select="pin:data->coachPinSync")
    sync = (rows[0].get("pin") if rows else None) or {}
    pin = sync.get("pin") or {}
    m = re.search(r"get COACH_PIN_V\(\) \{ return (\d+); \}", (ROOT / "index.html").read_text("utf-8"))
    if sync.get("date") != today.isoformat() or not pin.get("coach") or not m or pin.get("v") != int(m[1]):
        return None
    # A rest day stands: it may come from a sick/sore check-in that only the app knows about.
    # So does a run you swapped in yourself: new sleep doesn't undo your own choice.
    if pin["coach"].get("nextType") != "rest" and not pin["coach"].get("swapped"):
        sleep = sb_get("sleep", select="updated_at", date=f"eq.{today.isoformat()}")
        if sleep and sleep[0].get("updated_at") and parse_ts(sleep[0]["updated_at"]).timestamp() * 1000 > (sync.get("at") or 0):
            return None
    return pin["coach"]


# ------------------------------------------------------------------ run the real coach
class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


def compute_pin(today):
    from playwright.sync_api import sync_playwright

    url, key, uid = gs._sb()
    page_src = (ROOT / "index.html").read_text("utf-8")
    page_sb = re.search(r"SB_URL = '(https://([a-z0-9]+)\.supabase\.co)'", page_src)
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(_Quiet, directory=str(ROOT)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://localhost:{server.server_port}"
    session = {
        "access_token": "stand-in", "refresh_token": "stand-in", "token_type": "bearer",
        "expires_in": 86400, "expires_at": int(time.time()) + 86400,
        "user": {"id": uid, "aud": "authenticated", "role": "authenticated", "email": "",
                 "app_metadata": {}, "user_metadata": {}, "created_at": "2026-01-01T00:00:00Z"},
    }
    held, seen = [], set()

    def answer(route):
        """Answer one of the page's reads with the owner's own rows."""
        req = route.request
        parts = urllib.parse.urlsplit(req.url)
        table = parts.path.rsplit("/", 1)[-1]
        q = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query) if k != "user_id"]
        r = requests.get(f"{url}/rest/v1/{table}", params=q + [("user_id", f"eq.{uid}")],
                         headers={"apikey": key, "Authorization": f"Bearer {key}",
                                  "Accept": req.headers.get("accept", "application/json")}, timeout=30)
        route.fulfill(status=r.status_code, content_type="application/json", body=r.text,
                      headers={"access-control-allow-origin": "*"})
        seen.add(table)

    def handle(route):
        req = route.request
        parts = urllib.parse.urlsplit(req.url)
        if req.url.startswith(base):
            return route.continue_()
        # weather, and the CDN the app itself loads React from
        if parts.hostname in ("api.open-meteo.com", "unpkg.com"):
            return route.continue_()
        cors = {"access-control-allow-origin": "*", "access-control-allow-headers": "*",
                "access-control-allow-methods": "*"}
        if page_sb and req.url.startswith(page_sb[1]):
            table = parts.path.rsplit("/", 1)[-1]
            if req.method == "GET" and parts.path.startswith("/rest/v1/") and table in READ_TABLES:
                if table == "runs":
                    return held.append(route)   # released last, see below
                return answer(route)
            return route.fulfill(status=200, headers=cors, content_type="application/json", body="[]")
        return route.abort()

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=os.environ.get("CHROMIUM_PATH") or None)
            ctx = browser.new_context(timezone_id=TZ_NAME, locale="en-US", service_workers="block")
            ctx.add_init_script(
                f"if (!localStorage.getItem('sb-{page_sb[2]}-auth-token')) localStorage.setItem("
                f"'sb-{page_sb[2]}-auth-token', {json.dumps(json.dumps(session))});")
            page = ctx.new_page()
            page.on("requestfinished", lambda r: "open-meteo" in r.url and seen.add("weather"))
            page.on("requestfailed", lambda r: "open-meteo" in r.url and seen.add("weather"))
            page.route("**/*", handle)
            page.goto(base + "/index.html", wait_until="domcontentloaded")
            # The app decides again when runs arrive, so let everything else land first.
            need, end = {"boards", "sleep", "running_settings", "weather"}, time.time() + 45
            while time.time() < end and not (held and need <= seen):
                page.wait_for_timeout(250)
            if not held or not (need - {"weather"}) <= seen:
                raise RuntimeError("Inkboard page did not load its data")
            page.wait_for_timeout(1500)
            page.evaluate("localStorage.removeItem('oneslate:coachpin')")
            end, raw = time.time() + 20, None
            while time.time() < end and not raw:
                while held:
                    answer(held.pop())
                page.wait_for_timeout(250)
                raw = page.evaluate("localStorage.getItem('oneslate:coachpin')")
            browser.close()
    finally:
        server.shutdown()
    pin = json.loads(raw) if raw else {}
    coach = (pin.get("pin") or {}).get("coach")
    if pin.get("date") != today.isoformat() or not coach:
        raise RuntimeError("Inkboard page made no plan for today")
    return coach


# ------------------------------------------------------------------ coach -> Garmin workout
STEP = {"warmup": 1, "cooldown": 2, "interval": 3, "recovery": 4}


def pace_range(text):
    """'7:10–7:22 /mi' -> (slow, fast) in m/s, else None."""
    m = re.search(r"(\d+):(\d\d)\s*[–-]\s*(\d+):(\d\d)\s*/mi", text or "")
    if not m:
        return None
    a, b = int(m[1]) * 60 + int(m[2]), int(m[3]) * 60 + int(m[4])
    return tuple(sorted((MILE / a, MILE / b))) if a and b else None


def step(kind, note=None, secs=None, meters=None, pace=None):
    s = {
        "type": "ExecutableStepDTO",
        "stepType": {"stepTypeId": STEP[kind], "stepTypeKey": kind},
        "endCondition": {"conditionTypeId": 2, "conditionTypeKey": "time"} if secs
        else {"conditionTypeId": 3, "conditionTypeKey": "distance"},
        "endConditionValue": float(secs or round(meters, 1)),
        "targetType": {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target"},
    }
    if pace:
        s["targetType"] = {"workoutTargetTypeId": 6, "workoutTargetTypeKey": "pace.zone"}
        s["targetValueOne"], s["targetValueTwo"] = round(pace[0], 4), round(pace[1], 4)
    if note:
        s["description"] = note[:200]
    return s


def repeat(n, *steps):
    return {"type": "RepeatGroupDTO", "stepType": {"stepTypeId": 6, "stepTypeKey": "repeat"},
            "numberOfIterations": n, "smartRepeat": False,
            "endCondition": {"conditionTypeId": 7, "conditionTypeKey": "iterations"},
            "endConditionValue": float(n), "workoutSteps": list(steps)}


def quality_steps(body, miles):
    """Read the coach's own session sentence. None if it isn't a shape we know."""
    m = re.search(r"Session: (?P<name>.+?)\. Warm up (?P<wu>\d+)(?:–\d+)? min easy, then (?P<sets>.+?) "
                  r"\((?P<pace>[^()]*)\), then (?P<cd>\d+) min easy", body)
    if not m:
        return None
    sets, pace = m["sets"], pace_range(m["pace"])
    warm, cool = step("warmup", secs=int(m["wu"]) * 60), step("cooldown", secs=int(m["cd"]) * 60)
    t = re.match(r"(\d+)(?:–\d+)? min continuous", sets)
    if t:
        return m["name"], [warm, step("interval", sets, secs=int(t[1]) * 60, pace=pace), cool]
    # a range ("6–8 ×") takes the low end
    r = re.match(r"(\d+)(?:–\d+)? × (\d+(?:\.\d+)?)\s?(mi|m|s)\b", sets)
    if not r:
        return None
    n, size, unit = int(r[1]), float(r[2]), r[3]
    if unit == "s":   # strides on the end of an easy run
        easy = step("interval", "Easy", meters=miles * MILE)
        return m["name"], [easy, repeat(n, step("interval", "Fast, relaxed", secs=int(size)),
                                        step("recovery", "Full recovery", secs=60))]
    j = re.search(r"(\d+)(?:–\d+)?\s?(min|s)\b[^,]*jog", sets)
    jog = int(j[1]) * (60 if j[2] == "min" else 1) if j else 90
    rep = step("interval", sets, meters=size * (MILE if unit == "mi" else 1), pace=pace)
    return m["name"], [warm, repeat(n, rep, step("recovery", "Easy jog", secs=jog)), cool]


def number(steps, start=1):
    """Garmin wants every step numbered in order, groups included."""
    for s in steps:
        s["stepOrder"], start = start, start + 1
        if "workoutSteps" in s:
            start = number(s["workoutSteps"], start)
    return start


def build_workout(coach, today):
    """Garmin workout JSON for today's decision, or None on a rest day."""
    if coach.get("nextType") == "rest":
        return None
    m = re.match(r"([\d.]+) mi$", coach.get("nextLabel") or "")
    if not m or float(m[1]) <= 0:
        raise RuntimeError("today's plan has no distance")
    miles, body, kind = float(m[1]), coach.get("body") or "", coach["nextType"]
    label = coach.get("nextTypeLabel") or "Run"
    note = " · ".join(x for x in (coach.get("paceRange"), coach.get("paceNote")) if x and x != "—")
    steps = None
    if kind == "workout":
        got = quality_steps(body, miles)
        if got:
            label, steps = got
    elif kind == "long":
        f = re.search(r"first (\d+) mi easy, then close the last (\d+) mi at marathon pace \(([^)]*)\)", body)
        if f:
            steps = [step("interval", note, meters=int(f[1]) * MILE),
                     step("interval", "Marathon pace", meters=int(f[2]) * MILE, pace=pace_range(f[3]))]
    steps = steps or [step("interval", note, meters=miles * MILE)]
    number(steps)
    sport = {"sportTypeId": 1, "sportTypeKey": "running"}
    w = {"workoutName": f"{PREFIX}{label} {m[1]} mi"[:80], "sportType": sport,
         "workoutSegments": [{"segmentOrder": 1, "sportType": sport, "workoutSteps": steps}]}
    # Fingerprint the plan itself, not the prose, so small wording changes don't re-upload it.
    fp = hashlib.sha256(json.dumps(w, sort_keys=True).encode()).hexdigest()[:10]
    w["description"] = f"{coach.get('headline') or ''}\n{body}"[:900] + f"\n\n{MARKER} {today.isoformat()} {fp}"
    return w


# ------------------------------------------------------------------ Garmin writes
def garmin_write(method, path, body=None):
    """One attempt: repeating a POST could leave two workouts. The next run cleans up."""
    try:
        return garth.connectapi(path, method=method, **({"json": body} if body is not None else {}))
    except Exception as e:  # noqa: BLE001
        code, resp = gs._status_of(e)
        if code == 429:
            raise gs.RateLimited(gs._retry_after(resp))
        if code in (401, 403):
            raise gs.AuthError(f"garmin {code}")
        raise RuntimeError(f"garmin {method} failed ({code or type(e).__name__})") from None


def my_workouts():
    """[(id, last line of description)] for workouts this script made, and no others."""
    rows = gs.garmin_call("/workout-service/workouts", params={
        "start": 0, "limit": 100, "orderBy": "CREATED_DATE", "orderSeq": "DESC"}) or []
    out = []
    for r in rows:
        if (r.get("workoutName") or "").startswith(PREFIX):
            full = gs.garmin_call(f"/workout-service/workout/{int(r['workoutId'])}")
            last = (full.get("description") or "").strip().rsplit("\n", 1)[-1]
            if re.fullmatch(MARKER + r" \d{4}-\d\d-\d\d [0-9a-f]{10}", last):
                out.append((int(r["workoutId"]), last))
    return out


def put_on_garmin(workout, today):
    gs.authenticate()
    mine = my_workouts()
    want = workout["description"].rsplit("\n", 1)[-1] if workout else None
    keep = next((i for i, last in mine if last == want), None)
    if workout and keep is None:
        made = garmin_write("POST", "/workout-service/workout", workout)
        new_id = int(made["workoutId"])
        try:
            garmin_write("POST", f"/workout-service/schedule/{new_id}", {"date": today.isoformat()})
        except Exception:
            # Off the calendar it is useless, and the next run would take it for done.
            try:
                garmin_write("DELETE", f"/workout-service/workout/{new_id}")
            except Exception:  # noqa: BLE001
                log("cleanup_failed")
            raise
    for i, _ in mine:          # yesterday's, or an older version of today's
        if i != keep:
            garmin_write("DELETE", f"/workout-service/workout/{i}")
    log("done", result="unchanged" if keep else "updated")


def in_window(now):
    """Scheduled runs act from 3am until noon local time. Manual runs always act."""
    return os.environ.get("GITHUB_EVENT_NAME") != "schedule" or 3 <= now.hour < 12


def main():
    now = dt.datetime.now(TZ)
    today = now.date()
    if not in_window(now):
        return log("skip", reason="outside_3am_to_noon")
    if ran_today(today):
        return log("skip", reason="already_ran_today")
    state = gs.read_state()
    nxt = state.get("next_allowed_sync_at")
    if state.get("source_status") == "rate_limited" and nxt and gs.now_utc() < parse_ts(nxt):
        return log("skip", reason="garmin_rate_limited")
    if not sb_get("runs", select="id", limit="1"):
        return log("skip", reason="no_runs_yet")
    coach = saved_pin(today)
    log("plan", source="app" if coach else "computed")
    workout = build_workout(coach or compute_pin(today), today)
    if DRY_RUN:
        if os.environ.get("GITHUB_ACTIONS"):
            return log("dry_run", note="workout_hidden_in_public_logs")
        return print(json.dumps(workout, indent=2, ensure_ascii=False))
    try:
        put_on_garmin(workout, today)
    except gs.RateLimited:
        log("skip", reason="garmin_rate_limited")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001  (short message only: a traceback could show data)
        log("failed", error=type(e).__name__, detail=str(e)[:120] if isinstance(e, (RuntimeError, gs.AuthError)) else "")
        sys.exit(1)
