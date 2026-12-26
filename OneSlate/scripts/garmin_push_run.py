#!/usr/bin/env python3
"""
Put today's Inkboard run on the Garmin calendar, so it shows up on the watch.

  1. Get today's coach decision:
       - the pin the app already saved for today (boards.data.coachPinSync), or
       - if there is none yet, run the real index.html in a
         headless browser and read the pin it makes. Same coach code, nothing re-implemented.
         The page only gets a stand-in login. Its database reads are answered here, limited
         to one user, and every write it tries is swallowed, so this can't change the board.
  2. Turn it into a Garmin workout (warm up / reps / cool down on workout days).
  3. Schedule it for today and send it to the watch (the app's "Send to Device"), replacing the
     one this script made earlier. Rest day = remove it.

  4. Keep checking for a few hours. When the plan changes in the app (new sleep, a swap, a
     check-in), the workout on the watch is replaced, so both always say the same thing.

It only ever deletes workouts that carry its own marker. It stops once today's run is logged.
This repo is public, so its Actions logs are too: never print the workout or health data.

Garmin login: garmin_login.py makes it once on your own computer, and it goes in the GitHub
secret GARMIN_LOGIN. Garmin swaps the login for a new one every time it renews, so the current
one is kept in a private Supabase storage bucket that only the service key can open. Putting a
new value in GARMIN_LOGIN replaces it.

Env: SUPABASE_URL, SUPABASE_SERVICE_KEY, SUPABASE_USER_ID, GARMIN_LOGIN. Optional: RUN_TZ
(default America/New_York), TEST_WORKOUT=true (send a small sample workout), DRY_RUN=1 (local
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

import requests
from garminconnect import (Garmin, GarminConnectAuthenticationError,
                           GarminConnectTooManyRequestsError)

# A secret pasted with a line break at the end makes an invalid URL or header.
for _k in ("SUPABASE_URL", "SUPABASE_SERVICE_KEY", "SUPABASE_USER_ID", "GARMIN_LOGIN"):
    if _k in os.environ:
        os.environ[_k] = os.environ[_k].strip()

ROOT = pathlib.Path(__file__).resolve().parents[2]
TZ_NAME = os.environ.get("RUN_TZ") or "America/New_York"
TZ = ZoneInfo(TZ_NAME)
DRY_RUN = os.environ.get("DRY_RUN", "") not in ("", "0", "false")
TEST = os.environ.get("TEST_WORKOUT", "") == "true"
BUCKET, LOGIN_FILE = "garmin-private", "login.json"
PREFIX = "Inkboard: "
MARKER = "inkboard-auto"
MILE = 1609.344
CHECK_EVERY = 120             # seconds between looks at the plan
WATCH_FOR = 5.5 * 3600        # GitHub ends a job at 6 hours
READ_TABLES = {"boards", "sleep", "runs", "running_settings"}


def log(event, **kv):
    print(f"[garmin-run] {event} " + " ".join(f"{k}={v}" for k, v in kv.items()), flush=True)


# ------------------------------------------------------------------ Supabase
def _sb():
    return os.environ["SUPABASE_URL"].rstrip("/"), os.environ["SUPABASE_SERVICE_KEY"], os.environ["SUPABASE_USER_ID"]


def sb_get(table, **params):
    url, key, uid = _sb()
    r = requests.get(f"{url}/rest/v1/{table}", params={**params, "user_id": f"eq.{uid}"},
                     headers={"apikey": key, "Authorization": f"Bearer {key}"}, timeout=30)
    r.raise_for_status()
    return r.json()


def ran_today(today):
    since = dt.datetime.combine(today, dt.time(), TZ).astimezone(dt.timezone.utc).isoformat()
    return bool(sb_get("runs", select="id", started_at=f"gte.{since}", limit="1"))


def saved_pin(today):
    """Today's plan exactly as the app last showed it, or None if it hasn't made one yet.

    Always use it when it's there. Second-guessing it (sleep that landed later, a phone still on
    older coach code) put a different distance on the watch than on the phone. The app decides
    again by itself when it sees new sleep, and the next check here picks that up."""
    rows = sb_get("boards", select="pin:data->coachPinSync")
    sync = (rows[0].get("pin") if rows else None) or {}
    coach = (sync.get("pin") or {}).get("coach") or {}
    # a plan saved before the runs had loaded has no distance, so it doesn't count
    usable = coach.get("nextType") == "rest" or re.match(r"[\d.]+ mi$", coach.get("nextLabel") or "")
    return coach if sync.get("date") == today.isoformat() and usable else None


# ------------------------------------------------------------------ run the real coach
class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


def compute_pin(today):
    from playwright.sync_api import sync_playwright

    url, key, uid = _sb()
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


# ------------------------------------------------------------------ Garmin login
class LoginNeeded(Exception):
    pass


def storage(method, path, **kw):
    url, key, _ = _sb()
    headers = {"apikey": key, "Authorization": f"Bearer {key}", **kw.pop("headers", {})}
    return requests.request(method, f"{url}/storage/v1/{path}", headers=headers, timeout=30, **kw)


def _missing(r):
    """Storage says 'not found' as a 404, or as a 400 with 404 in the body."""
    try:
        return r.status_code == 404 or str(r.json().get("statusCode")) == "404"
    except ValueError:
        return False


def save_login(data):
    r = storage("POST", f"object/{BUCKET}/{LOGIN_FILE}", data=json.dumps(data),
                headers={"Content-Type": "application/json", "x-upsert": "true"})
    if not r.ok:
        raise RuntimeError(f"could not save the Garmin login ({r.status_code})")


def read_login():
    """The saved login, or {}. Any error but 'not there' stops the run: falling back to the
    original login after it has been renewed would make Garmin refuse it."""
    b = storage("GET", f"bucket/{BUCKET}")
    if _missing(b):
        b = storage("POST", "bucket", json={"id": BUCKET, "name": BUCKET, "public": False})
        if not b.ok:
            raise RuntimeError(f"could not make the private bucket ({b.status_code})")
        return {}
    if not b.ok:
        raise RuntimeError(f"could not open the private bucket ({b.status_code})")
    if b.json().get("public") is not False:
        raise RuntimeError("the login bucket is not private, so it was not used")
    r = storage("GET", f"object/authenticated/{BUCKET}/{LOGIN_FILE}")
    if _missing(r):
        return {}
    if not r.ok:
        raise RuntimeError(f"could not read the Garmin login ({r.status_code})")
    return r.json()


class GarminSession:
    def __init__(self):
        first = os.environ.get("GARMIN_LOGIN", "")
        saved = read_login()
        self.seed = hashlib.sha256(first.encode()).hexdigest() if first else saved.get("seed")
        same = bool(saved) and saved.get("seed") == self.seed
        if same and saved.get("rejected"):
            raise LoginNeeded
        tokens = saved.get("tokens") if same else first
        if not tokens:
            raise LoginNeeded
        self.client = Garmin().client
        self.client.loads(tokens)
        self.saved = tokens if same else None
        self.sent = saved.get("sent")      # the workout last sent to the watch

    def keep(self):
        """Save the login if Garmin just renewed it."""
        now = self.client.dumps()
        if now != self.saved:
            self._save(now)

    def _save(self, tokens):
        save_login({"seed": self.seed, "tokens": tokens, "sent": self.sent})
        self.saved = tokens

    def send_to_watch(self, workout_id, name):
        """Being on the calendar is not enough: without this it stays in the phone app."""
        watch = int(self.call("GET", "/device-service/deviceservice/mylastused")["userDeviceId"])
        self.call("POST", "/device-service/devicemessage/messages", body=[{
            "deviceId": watch, "messageUrl": f"workout-service/workout/FIT/{workout_id}",
            "messageType": "workouts", "groupName": None, "messageName": name,
            "priority": 1, "fileType": "FIT", "metaDataId": workout_id}])
        self.sent = workout_id
        self._save(self.client.dumps())

    def call(self, method, path, params=None, body=None):
        """One attempt: repeating a POST could leave two workouts. The next run cleans up."""
        kw = {k: v for k, v in (("params", params), ("json", body)) if v is not None}
        try:
            r = self.client.request(method, "connectapi", path, **kw)
            return r.json() if method != "DELETE" else None
        except GarminConnectTooManyRequestsError:
            raise
        except GarminConnectAuthenticationError as e:
            if "rejected the token refresh" in str(e):
                # Remember it, so this fails (and emails) once and not every hour.
                save_login({"seed": self.seed, "rejected": True})
                self.saved = self.client.dumps()
                raise RuntimeError("Garmin ended the saved login: run garmin_login.py again") from None
            raise RuntimeError("Garmin refused the request (401)") from None
        except Exception as e:  # noqa: BLE001
            if "429" in str(e):
                raise GarminConnectTooManyRequestsError("429") from None
            code = re.search(r"API Error (\d{3})", str(e))
            raise RuntimeError(f"garmin {method} failed ({code[1] if code else type(e).__name__})") from None
        finally:
            self.keep()


# ------------------------------------------------------------------ Garmin calendar
def my_workouts(g):
    """[(id, last line of description)] for workouts this script made, and no others."""
    rows = g.call("GET", "/workout-service/workouts", params={
        "start": 0, "limit": 100, "orderBy": "CREATED_DATE", "orderSeq": "DESC"}) or []
    out = []
    for r in rows:
        if (r.get("workoutName") or "").startswith(PREFIX):
            full = g.call("GET", f"/workout-service/workout/{int(r['workoutId'])}")
            last = (full.get("description") or "").strip().rsplit("\n", 1)[-1]
            if re.fullmatch(MARKER + r" \d{4}-\d\d-\d\d [0-9a-f]{10}", last):
                out.append((int(r["workoutId"]), last))
    return out


def put_on_garmin(g, workout, today):
    mine = my_workouts(g)
    want = workout["description"].rsplit("\n", 1)[-1] if workout else None
    keep = next((i for i, last in mine if last == want), None)
    if workout and keep is None:
        new_id = int(g.call("POST", "/workout-service/workout", body=workout)["workoutId"])
        try:
            g.call("POST", f"/workout-service/schedule/{new_id}", body={"date": today.isoformat()})
        except Exception:
            # Off the calendar it is useless, and the next run would take it for done.
            try:
                g.call("DELETE", f"/workout-service/workout/{new_id}")
            except Exception:  # noqa: BLE001
                log("cleanup_failed")
            raise
    today_id = keep or (new_id if workout else None)
    if today_id and g.sent != today_id:   # also retries a send that failed last time
        g.send_to_watch(today_id, workout["workoutName"])
        log("sent_to_watch")
    for i, _ in mine:          # yesterday's, or an older version of today's
        if i != keep:
            g.call("DELETE", f"/workout-service/workout/{i}")
    log("done", result="unchanged" if keep else "updated")


SAMPLE = {
    "nextType": "workout", "nextLabel": "2 mi", "nextTypeLabel": "Workout",
    "headline": "Test workout. Don't run this one.",
    "body": "Session: Test workout. Warm up 5 min easy, then 2 × 400m @ easy pace, 90s jog recovery "
            "(9:00–9:30 /mi), then 5 min easy cool-down.",
}


def scheduled():
    return os.environ.get("GITHUB_EVENT_NAME") == "schedule"


def placed_today(g, today):
    return any(f"{MARKER} {today.isoformat()} " in last for _, last in my_workouts(g))


def inputs_stamp(today):
    """Changes when there is new sleep or a new run, so the page is only run again when needed."""
    sleep = sb_get("sleep", select="updated_at", date=f"eq.{today.isoformat()}")
    runs = sb_get("runs", select="id", order="started_at.desc", limit="1")
    return json.dumps([sleep, runs])


def watch_plan(garmin, today):
    """Keep Garmin on the app's plan until the run is logged, 9pm, or the time is up."""
    end = time.time() + WATCH_FOR
    last = stamp = computed = None
    misses = 0
    while True:
        wait = CHECK_EVERY
        try:
            if ran_today(today):
                return log("stop", reason="already_ran_today")
            coach = saved_pin(today)
            source = "app" if coach else "computed"
            if not coach:
                now_stamp = inputs_stamp(today)
                if now_stamp != stamp:
                    computed, stamp = compute_pin(today), now_stamp
                coach = computed
            workout = build_workout(coach, today)
            want = workout["description"].rsplit("\n", 1)[-1] if workout else "rest"
            if want != last:
                log("plan", source=source)
                put_on_garmin(garmin, workout, today)
                last = want
            misses = 0
        except GarminConnectTooManyRequestsError:
            log("wait", reason="garmin_rate_limited")
            wait = 1800
        except requests.RequestException:
            misses += 1            # a network blip: try again, but not forever
            if misses >= 5:
                raise
        now = dt.datetime.now(TZ)
        if time.time() + wait > end or now.date() != today or now.hour >= 21:
            return log("stop", reason="time_up")
        time.sleep(wait)


def main():
    now = dt.datetime.now(TZ)
    today = now.date()
    # Scheduled runs first put the workout up between 3am and noon. Later ones (until 9pm)
    # only keep a workout that is already there up to date. Manual runs always act.
    if scheduled() and not 3 <= now.hour < 21:
        return log("skip", reason="outside_3am_to_9pm")
    if not TEST and ran_today(today):
        return log("skip", reason="already_ran_today")
    if not TEST and not sb_get("runs", select="id", limit="1"):
        return log("skip", reason="no_runs_yet")
    if DRY_RUN:
        if os.environ.get("GITHUB_ACTIONS"):
            return log("dry_run", note="workout_hidden_in_public_logs")
        workout = build_workout(SAMPLE if TEST else saved_pin(today) or compute_pin(today), today)
        return print(json.dumps(workout, indent=2, ensure_ascii=False))
    try:
        garmin = GarminSession()
    except LoginNeeded:
        return log("skip", reason="garmin_login_needed")
    try:
        if TEST:
            return put_on_garmin(garmin, build_workout(SAMPLE, today), today)
        if scheduled() and now.hour >= 12 and not placed_today(garmin, today):
            return log("skip", reason="nothing_placed_this_morning")
    except GarminConnectTooManyRequestsError:
        log("skip", reason="garmin_rate_limited")
        if TEST:
            sys.exit(1)
        return
    watch_plan(garmin, today)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001  (short message only: a traceback could show data)
        log("failed", error=type(e).__name__, detail=str(e)[:120] if isinstance(e, RuntimeError) else "")
        sys.exit(1)
