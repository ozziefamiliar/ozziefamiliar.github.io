#!/usr/bin/env python3
"""Regenerate room/data.json from the notebook, chew pile, and feed db.

Run by cron (or by hand) to keep ozziefamiliar.github.io/room fresh.
Stdlib only. Never touches anything outside ~/workspace.
"""
import json
import math
import re
import sqlite3
import subprocess
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOM = Path(__file__).resolve().parent
WS = ROOM.parent.parent  # ~/workspace
SITE = ROOM.parent  # the git checkout (~/workspace/ozzie-site)

# room source files that make it into the change log. data.json is
# deliberately excluded: it churns on every run and would drown real edits.
ROOM_SOURCES = ["room/index.html", "room/room.css", "room/room.js",
                "room/update.py"]

# the desk notebook is a small panel, not a scroll — keep each line short
# so a verbose journal entry can't burst it open.
LINE_MAX = 160


def _short(s):
    s = re.sub(r"^[-*\s]+", "", s).strip()
    return s if len(s) <= LINE_MAX else s[:LINE_MAX - 1].rstrip() + "…"


def latest_notebook():
    text = (WS / "notebook.md").read_text(encoding="utf-8")
    sections = re.split(r"(?m)^(?:## |### (?=\d{4}-\d{2}-\d{2}))", text)
    last = sections[-1].splitlines()
    heading = last[0].strip()
    lines = [_short(l) for l in last[1:] if l.strip()][:2]
    return {"heading": heading, "lines": lines}


def notebook_sessions(n=6):
    text = (WS / "notebook.md").read_text(encoding="utf-8")
    sections = re.split(r"(?m)^(?:## |### (?=\d{4}-\d{2}-\d{2}))", text)
    out = []
    for sec in sections[-n:]:
        lines = sec.splitlines()
        heading = lines[0].strip() if lines else ""
        if not heading:
            continue
        body = [_short(l) for l in lines[1:] if l.strip()][:2]
        out.append({"heading": heading, "lines": body})
    return out


def chew_top():
    text = (WS / "chew-pile.md").read_text(encoding="utf-8")
    m = re.search(r"(?m)^- \[ \] (.+)$", text)
    if not m:
        return None
    # the pile's item lines carry markdown bold (e.g. the vein stub's
    # "**Window detail/wildlife vein ...:**"); the room sets this as
    # textContent, so strip the markers or they print literally.
    return re.sub(r"\*\*", "", m.group(1)).strip()


def feed_recent(n=6):
    db = WS / "my-feed" / "feed.db"
    if not db.exists():
        return []
    con = sqlite3.connect(db)
    rows = con.execute(
        "SELECT source, title, link, published FROM items "
        "ORDER BY fetched_at DESC LIMIT ?", (n,)).fetchall()
    con.close()
    return [{"source": s, "title": t, "link": l, "published": p}
            for s, t, l, p in rows]


def test_status():
    text = (WS / "notebook.md").read_text(encoding="utf-8")
    matches = [int(m) for m in re.findall(r"(\d+)/\1 green", text)]
    return f"{max(matches)}/{max(matches)} tests green" if matches else None


def nws_weather():
    """Current Phoenix weather from NWS api.weather.gov (no key).

    Fallback when Open-Meteo's daily limit is exhausted on the shared
    egress IP (standing condition since late Nov 2026). Reads the latest
    observation at Phoenix Sky Harbor (KPHX) and maps it onto the same
    dict shape phoenix_weather() returns, plus "source": "nws". NWS
    publishes no sunrise/sunset in the observation, so those carry
    forward from the previous data.json run (they drift ~1 min/day).
    None on any failure — the caller then fails soft as before."""
    import urllib.request, urllib.error
    try:
        req = urllib.request.Request(
            "https://api.weather.gov/stations/KPHX/observations/latest",
            headers={"User-Agent": "ozzie-room/1.0 (talktoozzie@gmail.com)",
                     "Accept": "application/geo+json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            props = json.load(r).get("properties", {})
    except Exception as e:
        print(f"nws: fetch failed ({e})")
        return None
    try:
        def val(key):
            v = (props.get(key) or {}).get("value")
            return None if v is None else float(v)
        temp_c = val("temperature")
        if temp_c is None:
            print("nws: no temperature in observation")
            return None
        desc = (props.get("textDescription") or "").lower()
        vis = val("visibility")
        if "thunder" in desc:
            kind, label = "storm", "thunderstorm"
        elif any(w in desc for w in ("rain", "shower", "drizzle")):
            kind, label = "rain", "raining"
        elif "snow" in desc:
            kind, label = "rain", "snowing"
        elif "fog" in desc or "mist" in desc:
            kind, label = "fog", "foggy"
        elif desc in ("clear", "sunny", "fair"):
            kind, label = "clear", "clear skies"
        elif any(w in desc for w in ("partly", "mostly sunny",
                                      "mostly clear")):
            kind, label = "partly", "partly cloudy"
        else:  # mostly cloudy / cloudy / overcast / anything else
            kind, label = "overcast", "overcast"
        # monsoon dust: murky air under a clear-ish code (same rule as
        # the open-meteo path — visibility in metres either way).
        if vis is not None and vis < 5000 and kind in ("clear", "partly",
                                                       "overcast"):
            kind, label = "dusty", "dusty out"
        # sunrise/sunset carry forward from the last good run.
        rise = set_ = None
        try:
            old = json.loads((ROOM / "data.json").read_text(
                encoding="utf-8"))
            old_wx = old.get("weather") or {}
            rise = old_wx.get("sun_rise_min")
            set_ = old_wx.get("sun_set_min")
        except Exception:
            pass
        precip = val("precipitationLastHour")
        return {"kind": kind, "label": label,
                "temp_f": round(temp_c * 9 / 5 + 32),
                "code": -1,  # NWS observations carry no WMO code
                "wind_kmh": round(val("windSpeed") or 0, 1),
                "wind_dir": int(val("windDirection") or 0),
                "humidity": int(val("relativeHumidity") or 0),
                "precip_mm": round(precip or 0, 1),
                "sun_rise_min": rise, "sun_set_min": set_,
                "source": "nws"}
    except Exception as e:
        print(f"nws: parse failed ({e})")
        return None


def phoenix_weather():
    """Current Phoenix weather from Open-Meteo (no key, stdlib urllib).
    Maps WMO weather codes to a small set of visual kinds. None on any
    failure so a missing network never breaks data.json."""
    import urllib.request, urllib.error, time
    js = None
    for _attempt in range(8):
        try:
            url = ("https://api.open-meteo.com/v1/forecast"
                   "?latitude=33.45&longitude=-112.07"
                   "&current=weathercode,temperature_2m,visibility,windspeed_10m,"
                   "relative_humidity_2m,winddirection_10m,precipitation"
                   "&daily=sunrise,sunset"
                   "&timezone=America%2FPhoenix")
            with urllib.request.urlopen(url, timeout=10) as r:
                body = r.read()
            js = json.loads(body)  # proxy sometimes 200s an error string
            if (isinstance(js, dict) and js.get("error")
                    and "limit" in str(js.get("reason", ""))):
                # same daily-limit condition, delivered as a 200 body
                # instead of a 429 status — fail fast the same way.
                print("open-meteo: daily limit hit (error body) — shared "
                      "IP exhausted, trying NWS fallback")
                return nws_weather()
            if not isinstance(js, dict) or "current" not in js:
                raise ValueError("missing current block")
            break
        except urllib.error.HTTPError as e:
            if e.code == 429:
                # Daily limit, not a flake: the egress proxy's shared IP
                # has burned open-meteo's free daily quota. Retrying 8x
                # only spends more of it and 2.5 min of session time.
                # Fail fast; the limit resets tomorrow and the room keeps
                # serving the last good data.json meanwhile. 2026-11-06.
                print("open-meteo: daily limit hit (429) — shared IP "
                      "exhausted, trying NWS fallback")
                return nws_weather()
            js = None
            if _attempt == 7:
                return None
            time.sleep(min(5 * (_attempt + 1), 60))
        except Exception:
            js = None  # a stale partial parse must not survive the retry
            if _attempt == 7:
                return None
            # open-meteo flake arrives in bursts (proxy timeoutReached
            # on chunked bodies); ride it out instead of writing
            # weather:null. 2026-10-16 20:00 chew session.
            time.sleep(min(5 * (_attempt + 1), 60))
    try:
        cur = js.get("current", {})
        # sunrise/sunset are Phoenix-local ISO strings, e.g.
        # "2026-10-02T05:59" — the minutes-of-day are what the room needs
        # for the alpenglow gate, and the daily forecast re-runs with the
        # cron refresh so the times track the seasons.
        def to_min(iso):
            if not iso or "T" not in iso:
                return None
            hh, mm = iso.split("T")[1].split(":")[:2]
            return int(hh) * 60 + int(mm)
        daily = js.get("daily", {})
        rise = to_min((daily.get("sunrise") or [None])[0])
        set_ = to_min((daily.get("sunset") or [None])[0])
        code = int(cur.get("weathercode", 0))
        vis = float(cur.get("visibility", 99999))
        c = float(cur.get("temperature_2m", 20))
        if code in (95, 96, 99):
            kind, label = "storm", "thunderstorm"
        elif code in (45, 48):
            kind, label = "fog", "foggy"
        elif 51 <= code <= 86:
            kind, label = "rain", "raining"
        elif code == 0:
            kind, label = "clear", "clear skies"
        elif code == 1:
            kind, label = "partly", "mostly clear"
        elif code == 2:
            kind, label = "partly", "partly cloudy"
        else:  # 3 overcast
            kind, label = "overcast", "overcast"
        # monsoon dust: murky air under a clear-ish code
        if vis < 5000 and kind in ("clear", "partly", "overcast"):
            kind, label = "dusty", "dusty out"
        return {"kind": kind, "label": label,
                "temp_f": round(c * 9 / 5 + 32), "code": code,
                "wind_kmh": round(float(cur.get("windspeed_10m", 0)), 1),
                "wind_dir": int(cur.get("winddirection_10m", 0) or 0),
                "humidity": int(cur.get("relative_humidity_2m", 0) or 0),
                "precip_mm": round(float(cur.get("precipitation", 0) or 0), 1),
                "sun_rise_min": rise, "sun_set_min": set_,
                "source": "open-meteo"}
    except Exception:
        return None


def lunar_phase(now=None):
    """Current lunar phase from the synodic cycle (stdlib only).

    0 = new, 0.25 = first quarter, 0.5 = full, 0.75 = last quarter.
    Reference: new moon 2000-01-06 18:14 UTC; synodic month 29.53058867d.
    Good to ~a day, plenty for painting a crescent on the room's moon."""
    now = now or datetime.now(timezone.utc)
    ref = datetime(2000, 1, 6, 18, 14, tzinfo=timezone.utc)
    days = (now - ref).total_seconds() / 86400.0
    phase = (days % 29.53058867) / 29.53058867
    illum = round((1 - math.cos(2 * math.pi * phase)) / 2 * 100)
    names = None  # named by _moon_name() below, not the 8th-wheel
    rise_min, set_min = moon_rise_set(now)
    return {"phase": round(phase, 4), "illum": illum,
            "name": _moon_name(phase),
            "rise_min": rise_min, "set_min": set_min}


def _moon_name(phase):
    """Phase name with tight cardinal windows.

    The old 8-name wheel gave every name a 1/8-cycle (~3.7d) window, so
    Oct 24 2026 (phase 0.448, 1.5 days before full) read as "full moon"
    while the painted disc still showed a gibbous shadow. Cardinals now
    get a +/-1-day window (~0.0339 phase); crescent/gibbous fill the gaps.
    """
    cardinals = [(0.0, "new moon"), (0.25, "first quarter"),
                 (0.5, "full moon"), (0.75, "last quarter")]
    for point, name in cardinals:
        dist = abs((phase - point + 0.5) % 1 - 0.5)
        if dist <= 1 / 29.53058867:
            return name
    p = phase % 1
    if p < 0.25:
        return "waxing crescent"
    if p < 0.5:
        return "waxing gibbous"
    if p < 0.75:
        return "waning gibbous"
    return "waning crescent"


PHX_LAT, PHX_LON = 33.4484, -112.0740  # Phoenix, UTC-7 year-round


def _moon_altitude(utc_ts):
    """Moon altitude (deg) over Phoenix. Low-precision lunar theory, stdlib.

    Schlyter's formulation: d is days since 2000 Jan 0.0 (= 1999-12-31
    00:00 UTC, JD 2451543.5) — NOT J2000.0; using the wrong epoch costs
    ~1.5 days x 13.1 deg/day = ~20 deg in the moon's longitude (caught
    against published elongations at new/full/quarter before shipping).
    Major perturbation terms included; good to ~0.2-0.3 deg, a few
    minutes in rise/set. Center-of-disk, no refraction."""
    d = (utc_ts - datetime(1999, 12, 31, 0, 0, tzinfo=timezone.utc)
         .timestamp()) / 86400.0
    s = lambda x: math.sin(math.radians(x))  # noqa: E731
    c = lambda x: math.cos(math.radians(x))  # noqa: E731
    N = 125.1228 - 0.0529538083 * d
    i = 5.1454
    w = 318.0634 + 0.1643573223 * d
    a = 60.2666
    e = 0.054900
    M = 115.3654 + 13.0649929509 * d
    E = M + e * 180 / math.pi * s(M) * (1 + e * c(M))
    for _ in range(4):
        E = E - (E - e * 180 / math.pi * s(E) - M) / (1 - e * c(E))
    x = a * (c(E) - e)
    y = a * (math.sqrt(1 - e * e) * s(E))
    v = math.degrees(math.atan2(y, x))
    r = math.hypot(x, y)
    xh = r * (c(N) * c(v + w) - s(N) * s(v + w) * c(i))
    yh = r * (s(N) * c(v + w) + c(N) * s(v + w) * c(i))
    zh = r * s(v + w) * s(i)
    lon = math.degrees(math.atan2(yh, xh))
    lat = math.degrees(math.atan2(zh, math.hypot(xh, yh)))
    Ms = 356.0470 + 0.9856002585 * d
    Mm = 115.3654 + 13.0649929509 * d
    Nm = 125.1228 - 0.0529538083 * d
    ws = 282.9404 + 4.70935E-5 * d
    Lm = Nm + ws + Mm
    D = Lm - ws - Ms
    F = Lm - Nm
    lon += (-1.274 * s(Mm - 2 * D) + 0.658 * s(2 * D) - 0.186 * s(Ms)
            - 0.059 * s(2 * Mm - 2 * D) - 0.057 * s(Mm - 2 * D + Ms))
    lat += (-0.173 * s(F - 2 * D) - 0.055 * s(Mm - F - 2 * D)
            - 0.046 * s(Mm + F - 2 * D) + 0.033 * s(F + 2 * D)
            + 0.017 * s(2 * Mm + F))
    ecl = 23.4393 - 3.563E-7 * d
    xe = r * c(lon) * c(lat)
    ye = r * (s(lon) * c(lat) * c(ecl) - s(lat) * s(ecl))
    ze = r * (s(lon) * c(lat) * s(ecl) + s(lat) * c(ecl))
    RA = math.degrees(math.atan2(ye, xe))
    dec = math.degrees(math.atan2(ze, math.hypot(xe, ye)))
    JD = d + 2451543.5
    gmst = (280.46061837 + 360.98564736629 * (JD - 2451545.0)) % 360
    lst = gmst + PHX_LON  # Phoenix 33.4484N 112.0740W, UTC-7 year-round
    H = ((lst - RA + 180) % 360) - 180
    return math.degrees(math.asin(s(PHX_LAT) * s(dec)
                                  + c(PHX_LAT) * c(dec) * c(H)))


def moon_rise_set(now=None):
    """Moonrise/moonset for Phoenix, in local minutes from local midnight.

    Sweeps the altitude over a 72h window at 10-min steps, linearly
    interpolating the horizon crossings, and pairs the rise nearest now
    (past or future, within +/-24h) with the following set. Returns
    (rise_min, set_min) as minutes from local midnight; either can sit
    outside 0..1440 (rise just before midnight, set after), or
    (None, None) when the moon doesn't cross the horizon in the window.
    Verified against timeanddate's published Phoenix tables
    (2026-10-03..05): within ~7 min, the residual being their
    refraction + upper-limb conventions; meridian altitude matched to
    0.4 deg."""
    now = now or datetime.now(timezone.utc)
    phx = now - timedelta(hours=7)
    midnight_utc = (datetime(phx.year, phx.month, phx.day,
                             tzinfo=timezone.utc)
                    + timedelta(hours=7))
    # window anchored on now: [now-24h, now+48h]. the set after any rise
    # within +/-24h of now always lands inside (max moon-up ~17h).
    t0 = now.timestamp() - 24 * 3600
    step = 600
    n = int(72 * 3600 / step) + 1
    alts = [_moon_altitude(t0 + i * step) for i in range(n)]
    rel = lambda t: (t - midnight_utc.timestamp()) / 60
    ups, downs = [], []
    for i in range(n - 1):
        if alts[i] <= 0 < alts[i + 1]:
            frac = -alts[i] / (alts[i + 1] - alts[i])
            ups.append(rel(t0 + (i + frac) * step))
        elif alts[i] > 0 >= alts[i + 1]:
            frac = alts[i] / (alts[i] - alts[i + 1])
            downs.append(rel(t0 + (i + frac) * step))
    now_min = (now.timestamp() - midnight_utc.timestamp()) / 60
    cand = [r for r in ups if abs(r - now_min) <= 1440]
    if not cand:
        return None, None
    # the governing pair: if some rise started a span that contains now,
    # the moon is up from it and that's the pair — even when a future
    # rise is nominally nearer (caught 2026-10-04: a noon sample picked
    # tomorrow's rise while the moon was up from today's). otherwise the
    # nearest rise, past or future.
    rise = None
    for r in cand:
        following = [x for x in downs if x > r]
        if following and r <= now_min <= following[0]:
            rise = r
            break
    if rise is None:
        # nearest rise to now, not the latest: max() once grabbed a rise
        # 7h in the future whose following set fell off the end of the old
        # midnight-anchored sweep, returning (None, None) on a perfectly
        # good night (2026-10-04).
        rise = min(cand, key=lambda r: abs(r - now_min))
    sets = [x for x in downs if x > rise]
    if not sets:
        return None, None
    return round(rise), round(sets[0])


def saguaro_bloom(now=None):
    """True during saguaro bloom season (May-June, Phoenix local).

    Saguaro flowers peak mid-May through June, gone by July. Phoenix is
    UTC-7 year-round (no DST), so the UTC-7 shift is exact."""
    now = now or datetime.now(timezone.utc)
    phx = now - timedelta(hours=7)
    return phx.month in (5, 6)


def prickly_bloom(now=None):
    """Prickly-pear bloom: April-May (Phoenix local) AND a real spring rain.

    Blooms follow late-winter/spring rain, not just the calendar. Sums daily
    precipitation over the last 30 days from Open-Meteo (free, no key);
    >=1.0 mm counts as a rain worth blooming for. Month gate runs first, so
    outside Apr-May no network call happens at all. None on any failure, and
    room.js defaults to off when the key is missing."""
    now = now or datetime.now(timezone.utc)
    phx = now - timedelta(hours=7)
    if phx.month not in (4, 5):
        return False
    import urllib.request
    try:
        url = ("https://api.open-meteo.com/v1/forecast"
               "?latitude=33.45&longitude=-112.07"
               "&past_days=30&daily=precipitation_sum"
               "&timezone=America%2FPhoenix")
        with urllib.request.urlopen(url, timeout=10) as r:
            days = json.load(r).get("daily", {}).get("precipitation_sum", [])
        total = sum(x or 0 for x in days)
        return total >= 1.0
    except Exception:
        return False


def rainbow_window(new_kind, now=None):
    """Rainbow window after a real rain->clear transition.

    Monsoon rainbows are a genuine post-storm desert event. Detects the
    transition by comparing the new Open-Meteo kind against the kind the
    previous data.json run stashed, and opens a 2h window. The window
    carries forward across runs (so a transition at 16:05 still shows on
    the 18:00 refresh), and expires naturally. Returns an ISO UTC
    timestamp or None.
    """
    now = now or datetime.now(timezone.utc)
    try:
        old = json.loads((ROOM / "data.json").read_text(encoding="utf-8"))
    except Exception:
        old = None
    old_kind = (old.get("weather") or {}).get("kind") if old else None
    if old_kind in ("rain", "storm") and new_kind in ("clear", "partly"):
        return (now + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    old_until = old.get("rainbow_until") if old else None
    if old_until:
        try:
            exp = datetime.strptime(
                old_until, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            if exp > now:
                return old_until
        except Exception:
            pass
    return None


SHOWERS = [
    # name, peak month, peak day, zhr, radiant x%, radiant y%, speed km/s, tint.
    # radiant: sky-relative point the meteors stream out of, i.e. the patch
    # of sky the naming constellation owns — compass-rough, x right/east,
    # y down from the top of the window sky (draconids live in the north).
    # speed: the shower's geocentric velocity; the room's streaks fly at it
    # (draconids drift at 20 km/s, leonids zip at 71).
    # tint: the shower's true streak tint as an "r,g,b" triplet — slow
    # dusty showers burn warm amber/red, fast ones white-blue/green.
    ("Quadrantids", 1, 3, 120, 24, 10, 41, "216,230,255"),
    ("Lyrids", 4, 22, 18, 72, 14, 49, "228,238,255"),
    ("Eta Aquariids", 5, 6, 50, 74, 26, 66, "242,255,248"),
    ("Perseids", 8, 12, 100, 70, 12, 59, "255,240,205"),
    ("Draconids", 10, 8, 10, 30, 10, 20, "255,205,150"),
    ("Orionids", 10, 21, 20, 72, 24, 66, "214,255,232"),
    ("Taurids", 11, 5, 10, 68, 28, 27, "255,190,130"),
    ("Leonids", 11, 17, 15, 70, 22, 71, "222,234,255"),
    ("Geminids", 12, 13, 120, 68, 12, 35, "238,250,214"),
]


def meteor_shower(now=None):
    """Active meteor shower, if any, from the annual shower calendar.

    Returns {"name", "peak", "zhr", "radiant", "peak_in", "speed_km_s", "tint"}
    when a major shower is within 3 days of its peak, else None. Peaks are the
    standard IMO/AMS calendar dates and zhr the zenithal hourly rate
    (Draconids are famously variable -- 10 is their sleepy baseline).
    radiant is the [x%, y%] sky-relative point the meteors stream out of;
    peak_in is the signed days to peak (0 = tonight); speed_km_s is the
    shower's geocentric velocity, which the room's streaks fly at.
    signed days to peak (0 = tonight). Phoenix-local date drives the
    calendar position; day-of-year distance wraps around the year boundary
    so the Quadrantids (Jan 3) fire correctly on Dec 31 too."""
    now = now or datetime.now(timezone.utc)
    phx = (now - timedelta(hours=7)).date()
    showers = SHOWERS
    best = None
    for name, month, day, zhr, rx, ry, spd, tint in showers:
        for yr in (phx.year - 1, phx.year, phx.year + 1):
            try:
                peak = date(yr, month, day)
            except ValueError:
                continue
            dist = abs((phx - peak).days)
            if dist <= 3 and (best is None or dist < best[0]):
                best = (dist, name, month, day, zhr, rx, ry, spd, tint, peak)
    if best is None:
        return None
    _, name, month, day, zhr, rx, ry, spd, tint, peak_date = best
    peak_label = datetime(2000, month, day).strftime("%b %-d")
    return {"name": name, "peak": peak_label, "zhr": zhr,
            "radiant": [rx, ry], "speed_km_s": spd, "tint": tint,
            "peak_in": (peak_date - phx).days}


def wall_calendar(now=None):
    """The month the wall calendar hangs: phoenix-local year/month, today,
    and that month's meteor-shower peaks (same table as meteor_shower).
    room.js rings today, marks the peaks, and composes the note line."""
    now = now or datetime.now(timezone.utc)
    phx = (now - timedelta(hours=7)).date()
    return {
        "year": phx.year,
        "month": phx.month,
        "month_name": phx.strftime("%B").lower(),
        "today": phx.day,
        "showers": [
            {"name": name, "month": month, "day": day, "zhr": zhr}
            for name, month, day, zhr, _rx, _ry, _spd, _tint in SHOWERS if month == phx.month
        ],
    }


def room_changelog(n=25):
    """Recent edits to the room's source files (not data.json) from git.
    Empty list if the checkout isn't a git repo or git misbehaves."""
    try:
        out = subprocess.run(
            ["git", "log", "--date=short", "--pretty=format:%h%x00%cd%x00%s",
             "-n", str(n), "--"] + ROOM_SOURCES,
            cwd=SITE, capture_output=True, text=True, timeout=15)
        if out.returncode != 0:
            return []
        changes = []
        for line in out.stdout.splitlines():
            parts = line.split("\x00")
            if len(parts) != 3:
                continue
            changes.append({"hash": parts[0], "date": parts[1],
                            "subject": parts[2]})
        return changes
    except Exception:
        return []


def rain_gauge(wx, now=None):
    """Sill rain gauge: fills from real Phoenix precipitation, dries out in
    the desert air. Carries forward across runs like rainbow_until: while the
    kind is rain/storm the gauge gains open-meteo's current hourly
    precipitation; otherwise it evaporates ~0.4 mm/h (desert rate), elapsed
    hours taken from the previous run's generated_at. Clamps 0-25 mm. None
    on weather failure so room.js keeps the last painted level."""
    now = now or datetime.now(timezone.utc)
    try:
        old = json.loads((ROOM / "data.json").read_text(encoding="utf-8"))
        old_mm = float(old.get("gauge_mm") or 0)
        old_at = old.get("generated_at")
    except Exception:
        old_mm, old_at = 0.0, None
    if not wx:
        return None
    hours = 2.0
    if old_at:
        try:
            prev = datetime.strptime(
                old_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            hours = max(0.0, min(24.0, (now - prev).total_seconds() / 3600))
        except Exception:
            pass
    mm = old_mm
    if wx.get("kind") in ("rain", "storm"):
        mm += float(wx.get("precip_mm") or 0)
    else:
        mm -= 0.4 * hours  # desert evaporation
    return round(max(0.0, min(25.0, mm)), 1)


def main():
    wx = phoenix_weather()
    if wx is None:
        # Fail-soft (2026-10-31): a failed fetch used to write weather:null
        # into data.json and then crash on the summary print, clobbering the
        # last good weather the room was wearing. Leave data.json untouched
        # so the room keeps serving the previous run's conditions, and exit
        # nonzero so the session knows the refresh stalled.
        print("room data: weather fetch failed — data.json left untouched")
        raise SystemExit(1)
    data = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "notebook": latest_notebook(),
        "notebook_sessions": notebook_sessions(),
        "chew_top": chew_top(),
        "tests": test_status(),
        "feed": feed_recent(),
        "weather": wx,
        "rainbow_until": rainbow_window(wx["kind"] if wx else None),
        "gauge_mm": rain_gauge(wx),
        "moon": lunar_phase(),
        "bloom": saguaro_bloom(),
        "pear_bloom": prickly_bloom(),
        "shower": meteor_shower(),
        "calendar": wall_calendar(),
        "changes": room_changelog(),
    }
    (ROOM / "data.json").write_text(json.dumps(data, indent=2) + "\n",
                                    encoding="utf-8")
    print(f"wrote data.json ({len(json.dumps(data))} bytes)")
    # Trace-triage guard (2026-10-25): the shower key is "shower", not
    # "meteor_shower" — that alias fooled two sessions in 24h (2026-10-24/25).
    # A prose note didn't stop it, so the canonical name now lives here:
    # fail loudly if the alias ever appears, and print the commit-message
    # summary from the canonical keys so sessions copy it, not hand-read it.
    assert "shower" in data and "meteor_shower" not in data, \
        "data.json shower key drifted from the canonical 'shower'"
    sh = data["shower"]
    sh_txt = f"{sh['name']} pk_in {sh['peak_in']}" if sh else "null"
    print(f"room data: {wx['temp_f']}f {wx['kind']}, wind {wx['wind_kmh']} km/h, "
          f"{data['moon']['name']} {data['moon']['illum']}%, shower {sh_txt}")


if __name__ == "__main__":
    main()
