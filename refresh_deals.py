"""
Holiday Chasers Ireland — deal-board scanner (v3, FlightAPI edition)
====================================================================
ARCHITECTURE
  * Data source : FlightAPI.io /roundtrip — REAL bookable return fares.
                  Accuracy verified against Ryanair.com (within ~€2).
  * Pricing     : PER-PERSON (1 adult). The site multiplies by group size
                  at display time. No traveller math in the scanner —
                  the old ÷4 bug class is structurally impossible.
  * Boards      : 8 weekends (Fri→Sun) + 8 weeks (Sat→Sat, 7 nights),
                  starting the week AFTER the run date, rolling forward.
  * Airports    : Cork (ORK) + Dublin (DUB), separate boards each.
  * Fallback    : SerpApi (also 1 adult) only if FlightAPI errors mid-run.
  * Cadence     : every 5 days (workflow cron) — 9,984 credits/month,
                  fits the Basic plan (10,000).

SECRETS (GitHub → Settings → Secrets → Actions)
  FLIGHTAPI_KEY   — required (flightapi.io dashboard)
  SERPAPI_KEY..5  — optional fallback
"""

import datetime as dt
import json
import os
import sys
import time

try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

try:
    import requests
except ImportError:  # checked-fare publishes do not call FlightAPI
    requests = None

# ── Config ───────────────────────────────────────────────────────────────────
FLIGHTAPI_KEY = os.environ.get("FLIGHTAPI_KEY", "").strip()

DELAY = 1.6          # seconds between FlightAPI calls (be kind to rate limits)
RETRIES = 1          # one retry on transient errors

NUM_WEEKENDS = 8
WEEKEND_NIGHTS = 2   # Fri → Sun
NUM_WEEKS = 10       # weeks booked further ahead than weekends → longer horizon
WEEK_NIGHTS = 7      # Sat → Sat

AIRPORTS = [
    {"code": "ORK", "name": "Cork"},
    {"code": "DUB", "name": "Dublin"},
]

# Single IATA code per destination (FlightAPI takes one airport per query).
# Multi-airport cities use the code most relevant to the Irish market.
# 4th field = airports that operate the route NON-STOP (route map: flightsfrom.com,
# July 2026). Cork-only-via-connection cities are skipped for ORK — keeps the
# "direct flights" promise honest and saves ~430 credits per scan.
DESTINATIONS = [
    ("ALC", "Alicante",   "Spain", ("ORK", "DUB")),
    ("BCN", "Barcelona",  "Spain", ("ORK", "DUB")),
    ("AGP", "Malaga",     "Spain", ("ORK", "DUB")),
    ("PMI", "Palma",      "Spain (Mallorca)", ("ORK", "DUB")),
    ("MAD", "Madrid",     "Spain", ("DUB",)),
    ("TFS", "Tenerife",   "Spain", ("ORK", "DUB")),
    ("ACE", "Lanzarote",  "Spain", ("ORK", "DUB")),
    ("FAO", "Faro",       "Portugal", ("ORK", "DUB")),
    ("LIS", "Lisbon",     "Portugal", ("DUB",)),
    ("OPO", "Porto",      "Portugal", ("DUB",)),
    ("FCO", "Rome",       "Italy", ("DUB",)),
    ("BGY", "Milan",      "Italy", ("ORK", "DUB")),
    ("CDG", "Paris",      "France", ("ORK", "DUB")),
    ("NCE", "Nice",       "France", ("ORK", "DUB")),
    ("AMS", "Amsterdam",  "Netherlands", ("ORK", "DUB")),
    ("BER", "Berlin",     "Germany", ("DUB",)),
    ("MUC", "Munich",     "Germany", ("ORK", "DUB")),
    ("BUD", "Budapest",   "Hungary", ("DUB",)),
    ("KRK", "Krakow",     "Poland", ("DUB",)),
    ("WMI", "Warsaw",     "Poland", ("DUB",)),   # Modlin — Ryanair; Chopin (WAW) is Aer Lingus only, not covered by the fare API
    ("PRG", "Prague",     "Czech Republic", ("ORK", "DUB")),
    ("EDI", "Edinburgh",  "Scotland", ("ORK", "DUB")),
    ("STN", "London",     "England", ("ORK", "DUB")),
    ("MAN", "Manchester", "England", ("ORK", "DUB")),
    ("GVA", "Geneva",     "Switzerland", ("ORK", "DUB")),
    ("MLA", "Malta",      "Malta", ("DUB",)),
    ("VIE", "Vienna",     "Austria", ("DUB",)),
    ("ATH", "Athens",     "Greece", ("DUB",)),
    ("VLC", "Valencia",   "Spain", ("ORK", "DUB")),
    ("CPH", "Copenhagen", "Denmark", ("DUB",)),
    ("SVQ", "Seville",    "Spain", ("ORK", "DUB")),
    ("VCE", "Venice",     "Italy", ("ORK", "DUB")),
    ("PSA", "Pisa",       "Italy", ("ORK", "DUB")),
    ("ZAD", "Zadar",      "Croatia", ("ORK", "DUB")),
    ("RHO", "Rhodes",     "Greece", ("ORK", "DUB")),
    ("FUE", "Fuerteventura", "Spain", ("ORK", "DUB")),
    ("LPA", "Las Palmas", "Spain", ("ORK", "DUB")),
    ("ZRH", "Zurich",     "Switzerland", ("ORK", "DUB")),
    # Cork-only direct routes (Cork Airport schedule, Winter 2026/27)
    ("BHX", "Birmingham", "England", ("ORK",)),
    ("BRS", "Bristol",    "England", ("ORK",)),
    ("LPL", "Liverpool",  "England", ("ORK",)),
    ("GLA", "Glasgow",    "Scotland", ("ORK",)),
    ("CRL", "Brussels",   "Belgium", ("ORK",)),   # Charleroi
    ("LYS", "Lyon",       "France", ("ORK",)),
    ("ADB", "Izmir",      "Turkey", ("ORK",)),
]

HERE = os.path.dirname(os.path.abspath(__file__))
OUT_FILE = os.path.join(HERE, "deals_cache.json")
HISTORY_FILE = os.path.join(HERE, "price_history.json")

# Safety check: if a run finds far fewer deals than the live cache (e.g. API
# credits ran out mid-run), keep the old cache and fail the job instead of
# publishing a near-empty site. Override once with FORCE_CACHE_WRITE=1.
MIN_KEEP_RATIO = float(os.environ.get("MIN_KEEP_RATIO", "0.5"))
FORCE_CACHE_WRITE = os.environ.get("FORCE_CACHE_WRITE") == "1"


def count_deals(airports):
    return sum(len(b.get("deals") or [])
               for a in (airports or {}).values()
               for b in (a.get("weekend_boards") or []) + (a.get("week_boards") or []))


def previous_deal_count():
    try:
        with open(OUT_FILE, "r", encoding="utf-8") as f:
            return count_deals(json.load(f).get("airports"))
    except Exception:
        return 0
MAX_HISTORY = 12
MIN_HISTORY_POINTS = 2
CHEAPER_THRESHOLD = 0.85

# Set True the moment FlightAPI says the quota is gone — stops wasting calls.
FLIGHTAPI_DOWN = False


# ── Dates: boards start the week AFTER the run date ─────────────────────────
def next_monday(today=None):
    today = today or dt.date.today()
    days = (7 - today.weekday()) % 7 or 7
    return today + dt.timedelta(days=days)


def first_weekday_on_or_after(start, weekday):
    d = start
    while d.weekday() != weekday:
        d += dt.timedelta(days=1)
    return d


def weekend_starts(count):
    first_fri = first_weekday_on_or_after(next_monday(), 4)   # Friday
    return [first_fri + dt.timedelta(weeks=i) for i in range(count)]


def week_starts(count):
    first_sat = first_weekday_on_or_after(next_monday(), 5)   # Saturday
    return [first_sat + dt.timedelta(weeks=i) for i in range(count)]


# ── Cork schedule-aware anchors (official Cork Airport table: Summer 2026,
#    Winter 2026/27 and known Summer 2027 rows; updated Sept 2026) ────────────
# code → list of (operating weekdays Mon=0..Sun=6, valid_from, valid_to).
# Multiple entries per code = multiple airlines/periods (union applies).
# A route with no entry covering a date is treated as not flying that day,
# so seasonal routes cost zero credits outside their season.
# Rows on Cork's page with an open start date use the season start (29 Mar).
# Obvious year typos on Cork's page were corrected (noted inline).
# Dublin routes use fixed anchors + a rescue probe instead.
ALL = {0, 1, 2, 3, 4, 5, 6}
CORK_SCHEDULE = {
    # --- Cork-only routes added Oct 2026 (official Cork Airport table) ---
    "BHX": [({0,1,2,3,5,6}, "2026-03-29", "2026-10-25"),
            (ALL,           "2026-10-26", "2026-11-01"),
            ({0,3,4,5,6},   "2026-11-02", "2027-03-21"),
            ({0,1,2,3,4,5}, "2027-03-22", "2027-03-27")],
    "BRS": [(ALL,           "2026-03-29", "2027-03-28")],          # Aer Lingus Regional daily (end year typo on Cork's page fixed)
    "LPL": [(ALL,           "2026-03-29", "2026-11-01"),
            ({0,4,6},       "2026-11-02", "2027-03-27")],          # start-year typo on Cork's page fixed
    "GLA": [({0,3,4,6},     "2026-10-25", "2027-03-27"),
            ({0,1,2,3,4,6}, "2027-03-28", "2027-07-31")],
    "CRL": [({2,5},         "2026-03-29", "2026-10-24"),
            ({0,4},         "2026-10-25", "2026-12-20"),
            ({1,6},         "2026-12-22", "2026-12-27"),
            ({1,4,6},       "2026-12-29", "2027-01-03"),
            ({4,6},         "2027-01-08", "2027-03-21"),           # year typos on Cork's page fixed
            ({1,4},         "2027-03-23", "2027-03-26")],
    "LYS": [({2,5},         "2026-12-19", "2027-01-26"),
            ({5},           "2027-02-04", "2027-03-24")],
    "ADB": [({2,5},         "2026-10-28", "2026-11-07"),
            ({5},           "2027-05-01", "2027-05-15"),
            ({2,5},         "2027-05-19", "2027-07-31")],
    "ALC": [({1,2,3,5,6},   "2026-03-29", "2026-10-18"),
            ({1,2,3,5},     "2026-10-20", "2026-10-24"),
            ({1,2,3,4,5},   "2026-10-26", "2026-10-31"),
            ({1,3,4,5},     "2026-11-03", "2026-12-19"),
            ({0,1,3,5,6},   "2026-12-20", "2026-12-27"),
            ({0,1,3,4,5,6}, "2026-12-28", "2027-01-03"),
            ({0,1,3,4,5},   "2027-01-04", "2027-01-09"),
            ({1,3,4,5},     "2027-01-12", "2027-01-30"),
            ({0,1,3,4,5},   "2027-02-01", "2027-03-20"),
            ({0,1,2,3,4,5}, "2027-03-22", "2027-03-27")],
    "AMS": [(ALL,           "2026-03-29", "2027-10-30")],          # KLM daily all year
    "BCN": [({0,3,6},       "2026-03-29", "2026-10-25"),
            ({0,1,3,5},     "2026-10-26", "2026-10-31"),
            ({0,1,5},       "2026-11-02", "2026-11-07"),
            ({0,5},         "2026-11-09", "2026-12-19"),
            ({0,1,3,5},     "2026-12-21", "2027-01-02"),
            ({0,5},         "2027-01-04", "2027-03-20"),
            ({0,2,5},       "2027-03-22", "2027-03-27")],
    "EDI": [({1,2,3,5,6},   "2026-03-29", "2026-10-25"),
            ({0,2,3,4,5,6}, "2026-10-25", "2026-11-01"),
            ({0,3,4,5,6},   "2026-11-02", "2026-12-20"),
            ({0,1,2,3,5,6}, "2026-12-21", "2026-12-27"),
            (ALL,           "2026-12-28", "2027-01-03"),
            ({0,3,4,5,6},   "2027-01-04", "2027-03-21"),
            (ALL,           "2027-03-22", "2027-07-31")],
    "FAO": [(ALL,           "2026-03-29", "2026-10-24"),           # Ryanair daily
            ({5},           "2026-10-25", "2026-10-31"),           # Aer Lingus
            ({1,2,3,4,5,6}, "2026-10-26", "2026-11-01"),           # Ryanair winter
            ({2,4,6},       "2026-11-02", "2026-11-08"),
            ({4,6},         "2026-11-13", "2026-12-13"),
            ({4,5,6},       "2026-12-18", "2026-12-20"),
            ({0,1,5,6},     "2026-12-21", "2026-12-27"),
            ({0,1,4,5,6},   "2026-12-28", "2027-01-03"),
            ({0,4,6},       "2027-01-04", "2027-01-10"),
            ({4,6},         "2027-01-15", "2027-03-21"),
            ({1,2,3,4,6},   "2027-03-23", "2027-03-28"),
            ({0},           "2027-03-01", "2027-03-04"),           # Aer Lingus
            ({0,4},         "2027-03-05", "2027-03-27"),
            (ALL,           "2027-03-28", "2027-07-31")],          # both, Summer 2027
    "FUE": [({3},           "2026-04-02", "2026-10-22"),
            ({2,6},         "2026-10-25", "2027-03-21"),
            ({2},           "2027-03-22", "2027-03-28"),
            ({0},           "2027-03-29", "2027-07-31")],
    "LPA": [({4},           "2026-04-03", "2026-10-23"),
            ({3,6},         "2026-10-26", "2026-12-20"),
            ({6},           "2026-12-21", "2027-01-03"),
            ({3,6},         "2027-01-04", "2027-03-25"),
            ({0},           "2027-03-29", "2027-07-31")],
    "ACE": [({1,3,5,6},     "2026-03-29", "2026-09-27"),           # Aer Lingus
            ({1,3,4,5,6},   "2026-09-29", "2026-10-25"),
            ({0,2,3,4},     "2026-03-30", "2026-10-24"),           # Ryanair
            ({0,1,2,5,6},   "2026-10-26", "2027-03-28"),           # Ryanair winter
            ({1,3,5,6},     "2026-10-25", "2026-12-13"),           # Aer Lingus winter
            ({0,1,2,3,5,6}, "2026-12-14", "2027-01-10"),
            ({1,3,5,6},     "2027-01-12", "2027-02-28"),
            ({0,1,2,3,5,6}, "2027-03-01", "2027-03-14"),
            ({1,2,3,5,6},   "2027-03-15", "2027-03-28"),
            ({1,2,4,6},     "2027-03-28", "2027-07-31"),           # Ryanair S27
            ({0,1,3,4,5,6}, "2027-03-29", "2027-04-29"),           # Aer Lingus S27
            ({1,3,5,6},     "2027-04-01", "2027-07-31")],
    "STN": [(ALL,           "2026-03-29", "2027-10-30")],          # daily all year
    "AGP": [(ALL,           "2026-03-29", "2026-11-01"),           # both airlines daily
            ({0,1,2,4,5,6}, "2026-11-02", "2026-12-20"),           # Ryanair
            ({1,2,4,6},     "2026-11-10", "2027-01-03"),           # Aer Lingus
            ({0,1,2,3,5,6}, "2026-12-21", "2026-12-27"),
            (ALL,           "2026-12-28", "2027-01-03"),
            ({0,1,4,5,6},   "2027-01-04", "2027-01-31"),
            ({0,1,3,4,5,6}, "2027-02-01", "2027-03-21"),
            ({2,4,6},       "2027-02-10", "2027-02-14"),           # Aer Lingus
            ({1,2,4,6},     "2027-02-16", "2027-03-28"),
            (ALL,           "2027-03-22", "2027-07-31")],          # S27 (Cork page typo'd year)
    "MAN": [(ALL,           "2026-03-29", "2027-08-31")],
    "BGY": [({0,4,6},       "2026-04-03", "2026-10-04"),
            ({4,6},         "2026-10-09", "2026-10-23")],
    "NCE": [({2,5},         "2026-05-01", "2026-09-30")],
    "PMI": [(ALL,           "2026-03-29", "2026-10-18"),           # Ryanair (earlier table)
            ({0,1,3,4,5,6}, "2026-03-29", "2026-10-18"),           # Aer Lingus
            ({0,1,3,4,5},   "2026-10-19", "2026-10-24"),           # Ryanair, last week
            ({1},           "2027-05-18", "2027-08-31")],          # TUI Tue, both ways (Cork Airport, Jun 2026)
    "CDG": [(ALL,           "2026-03-29", "2026-10-26"),
            ({0,4,6},       "2026-10-25", "2026-12-21"),
            ({0,4,5,6},     "2026-12-26", "2027-01-10"),
            ({0,4,6},       "2027-01-11", "2027-02-07"),
            ({0,4,5,6},     "2027-02-08", "2027-03-28"),
            (ALL,           "2027-03-29", "2027-07-31")],
    "PSA": [({0,4},         "2026-04-03", "2026-10-23")],
    "PRG": [({0,3},         "2026-05-01", "2026-09-30"),
            ({3,6},         "2026-10-01", "2027-03-27")],          # Oct + winter Thu/Sun
    "RHO": [({0,3},         "2026-06-01", "2026-10-22")],
    "SVQ": [({2,6},         "2026-04-01", "2026-09-27"),
            ({2,5},         "2026-09-30", "2026-10-24"),
            ({0,2,5},       "2026-10-26", "2026-10-31"),           # Cork page typo'd years
            ({0,5},         "2026-11-02", "2026-12-19"),
            ({0,2,5},       "2026-12-21", "2027-01-02"),
            ({0,5},         "2027-01-04", "2027-03-20"),
            ({0,2,5},       "2027-03-22", "2027-03-27")],
    "TFS": [({0,2,4},       "2026-03-29", "2026-10-23"),           # both airlines
            ({0,3,4,5,6},   "2026-10-26", "2026-12-20"),           # Ryanair winter
            ({0,2,3,5,6},   "2026-12-21", "2026-12-27"),
            ({0,2,3,4,5,6}, "2026-12-28", "2027-01-03"),
            ({0,3,4,5,6},   "2027-01-04", "2027-03-27"),
            ({0,4},         "2026-10-29", "2026-12-21"),           # Aer Lingus winter
            ({0,4},         "2026-12-28", "2027-03-27"),
            ({0,2,4},       "2027-03-28", "2027-07-31")],
    "VLC": [({0,4,6},       "2026-03-30", "2026-10-27")],
    "VCE": [({0,3},         "2026-04-02", "2026-09-28")],
    "ZAD": [({1,5},         "2026-06-02", "2026-09-29"),
            ({0,4},         "2027-06-04", "2027-09-27")],          # Ryanair Mon/Fri, summer 2027
    "ZRH": [({1,4},         "2026-04-03", "2026-09-15")],
    # Winter-only Aer Lingus routes (ski season) — previously unscheduled,
    # so they were probed every run and found nothing.
    "GVA": [({5},           "2026-12-19", "2027-03-27")],
    "MUC": [({5},           "2026-11-28", "2027-03-27"),
            ({1,5},         "2026-12-01", "2026-12-22")],
}

# Dublin routes whose weekday pattern is NOT daily. Fixed Fri/Sat anchors
# miss these, and a schedule that stops in Oct 2026 would hide the next
# season forever (snap_pair treats any uncovered date as not flying).
# Other Dublin routes stay unscheduled: daily-or-aggregated, so the anchors
# plus one rescue probe are enough.
DUB_SCHEDULE = {
    # Winter 2026/27, both directions (flightsfrom, week of 23 Nov 2026):
    # Ryanair Mon+Thu, Aegean Mon+Fri. No Cork route. Aer Lingus resumes
    # 14 Mar 2027; Mon/Thu/Fri still operate, so a direct return stays findable.
    "ATH": [({0, 3, 4}, "2026-10-26", "2027-10-30")],
    "RHO": [({1, 2, 5}, "2026-03-29", "2026-10-24"),       # Tue Wed Sat, summer 2026
            ({1, 3, 5}, "2027-03-30", "2027-10-30")],      # Tue Thu Sat, summer 2027
    "ZAD": [({1, 5}, "2026-03-29", "2026-10-24"),          # Tue Sat, summer 2026
            ({0, 4}, "2027-03-29", "2027-09-27")],         # Mon Fri, Ryanair summer 2027
    # Nothing direct through the winter. Aer Lingus EI736 restarts Tue/Thu
    # on 11 Mar 2027 (still those days in June). Ryanair restarts 28 Mar 2027.
    "PMI": [({1, 3}, "2027-03-11", "2027-10-24")],
}

SCHEDULES = {"ORK": CORK_SCHEDULE, "DUB": DUB_SCHEDULE}

def route_operating(origin, code, date):
    """True/False if this airport's schedule covers the route; None if unknown."""
    entries = SCHEDULES.get(origin, {}).get(code)
    if entries is None:
        return None
    iso = date.isoformat()
    return any(date.weekday() in days and f <= iso <= t for days, f, t in entries)


_DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_ORIGIN_NAME = {"ORK": "Cork", "DUB": "Dublin"}


def _schedule_days(origin, code, on_date):
    """Weekdays the schedule says this route flies on `on_date`'s season window."""
    entries = SCHEDULES.get(origin, {}).get(code) or []
    iso = on_date.isoformat()
    days = set()
    for weekday, start, end in entries:
        if start <= iso <= end:
            days |= set(weekday)
    return tuple(sorted(days))


def _day_phrase(days):
    if not days:
        return ""
    if set(days) == set(range(7)):
        return "every day"
    names = [_DAY_NAMES[d] + "s" for d in days]
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " and " + names[-1]


def next_operating(origin, code, start, horizon=450):
    """First date on or after `start` that the schedule says is operating."""
    if code not in SCHEDULES.get(origin, {}):
        return None
    entries = SCHEDULES[origin][code]
    last = max(dt.date.fromisoformat(end) for _, _, end in entries)
    day = start
    limit = min(start + dt.timedelta(days=horizon), last)
    while day <= limit:
        if route_operating(origin, code, day) is True:
            return day
        day += dt.timedelta(days=1)
    return None


def served_origins(code):
    for dest_code, _city, _country, airports in DESTINATIONS:
        if dest_code == code:
            return tuple(airports)
    return ()


def coverage(code, today=None):
    """Whether the current scan window can query this destination, and when
    each origin next has a scheduled direct flight. Used by the page generator
    so an empty table can say why, without inventing a fare."""
    today = today or dt.date.today()
    window_end = max(
        week_starts(NUM_WEEKS)[-1] + dt.timedelta(days=WEEK_NIGHTS),
        weekend_starts(NUM_WEEKENDS)[-1] + dt.timedelta(days=WEEKEND_NIGHTS),
    )
    origins = []
    for origin in served_origins(code):
        scheduled = code in SCHEDULES.get(origin, {})
        queryable = not scheduled
        if scheduled:
            for kind, starts in (("week", week_starts(NUM_WEEKS)),
                                 ("weekend", weekend_starts(NUM_WEEKENDS))):
                if any(snap_pair(origin, code, start, kind) for start in starts):
                    queryable = True
                    break
        nxt = next_operating(origin, code, today)
        days = _schedule_days(origin, code, nxt) if nxt else ()
        origins.append({
            "code": origin,
            "name": _ORIGIN_NAME.get(origin, origin),
            "queryable": queryable,
            "next": nxt,
            "days": _day_phrase(days),
        })
    return {"window_end": window_end, "origins": origins}

# Trip-shape rules (agreed): weeks 6–8n prefer 7, any dep day nearest Saturday;
# weekends 2–3n, departures Thu–Sat only.
WEEK_DEP_PREF = [5, 4, 6, 3, 0, 2, 1]   # Sat, Fri, Sun, Thu, Mon, Wed, Tue
WEEK_NIGHTS_PREF = [7, 6, 8]
WKND_DEP_PREF = [4, 5, 3]               # Fri, Sat, Thu
WKND_NIGHTS_PREF = [2, 3]

def snap_pair(origin, code, target_dep, kind):
    """Best operating (dep, ret, nights) near the target for a scheduled route,
    honouring the trip-shape rules. None = route can't make this shape
    around these dates (honest absence — costs zero credits)."""
    if kind == "week":
        dep_pref, nights_pref, window = WEEK_DEP_PREF, WEEK_NIGHTS_PREF, 3
    else:
        dep_pref, nights_pref, window = WKND_DEP_PREF, WKND_NIGHTS_PREF, 2
    today = dt.date.today()
    cands = []
    for off in range(-window, window + 1):
        day = target_dep + dt.timedelta(days=off)
        if day <= today:
            continue
        if kind == "weekend" and day.weekday() not in WKND_DEP_PREF:
            continue
        if route_operating(origin, code, day):
            cands.append((dep_pref.index(day.weekday()) if day.weekday() in dep_pref else 9,
                          abs(off), day))
    cands.sort()
    for _, _, dep in cands:
        for n in nights_pref:
            ret = dep + dt.timedelta(days=n)
            if route_operating(origin, code, ret):
                return dep, ret, n
    return None


# ── FlightAPI.io — primary source ────────────────────────────────────────────
def flightapi_cheapest(origin, dest_code, out_date, ret_date):
    """Disabled. Checked fares are the only source. This never calls FlightAPI."""
    raise RuntimeError(
        "FlightAPI is disabled. Checked fares are the only source. "
        "Publish data/manual_fares.csv with FARE_SOURCE=manual."
    )
    global FLIGHTAPI_DOWN  # pragma: no cover
    if FLIGHTAPI_DOWN or not FLIGHTAPI_KEY:
        return None
    url = (f"https://api.flightapi.io/roundtrip/{FLIGHTAPI_KEY}/{origin}/"
           f"{dest_code}/{out_date}/{ret_date}/1/0/0/Economy/EUR")
    for attempt in range(RETRIES + 1):
        try:
            r = requests.get(url, timeout=90)
        except Exception as e:
            if attempt < RETRIES:
                time.sleep(3); continue
            print(f"    (network error: {e})")
            return None
        if r.status_code == 200:
            break
        if r.status_code == 403:
            print("    ⚠ FlightAPI quota exhausted — switching to fallback for the rest of this run")
            FLIGHTAPI_DOWN = True
            return None
        if r.status_code == 404:
            return None                      # no fares for this route/date
        if r.status_code == 429 and attempt < RETRIES:
            time.sleep(8); continue          # rate limited — brief pause, retry
        if attempt < RETRIES and r.status_code >= 500:
            time.sleep(3); continue
        print(f"    (HTTP {r.status_code})")
        return None
    try:
        data = r.json()
    except Exception:
        return None

    itineraries = data.get("itineraries") or []
    legs = {l.get("id"): l for l in (data.get("legs") or [])}
    carriers = {}
    for c in (data.get("carriers") or []):
        carriers[c.get("id", c.get("code"))] = c.get("name", "")

    best = None
    for it in itineraries:
        # price: pricing_options[0].price.amount | cheapest_price | price
        amt = None
        po = it.get("pricing_options") or []
        if po:
            amt = (po[0].get("price") or {}).get("amount")
        if amt is None:
            cp = it.get("cheapest_price")
            if isinstance(cp, dict):
                amt = cp.get("amount")
            elif isinstance(cp, (int, float)):
                amt = cp
        if amt is None:
            continue
        amt = float(amt)
        if best is not None and amt >= best["price"]:
            continue
        # DIRECT ONLY — and BOTH legs must be non-stop. A cheap 26h connection
        # is not a deal; if no direct flies these dates, show nothing instead.
        lids = it.get("leg_ids") or []
        it_legs = [legs[l] for l in lids if l in legs]
        if not it_legs or any((lg.get("stop_count") or 0) != 0 for lg in it_legs):
            continue
        out_leg = it_legs[0]
        mc = out_leg.get("marketing_carrier_ids") or []
        airline = carriers.get(mc[0], "") if mc else ""
        dur = out_leg.get("duration")
        best = {
            "price": round(amt),             # PER PERSON, return, EUR
            "stops": 0,
            "total_time": f"{dur//60}h {dur%60:02d}m" if dur else "—",
            "airlines": airline or "—",
            "source": "flightapi",
        }
    return best


# ── SerpApi — emergency fallback (also per-person: 1 adult) ─────────────────
SERP_KEYS = [v for v in (os.environ.get(k, "").strip() for k in
             ["SERPAPI_KEY", "SERPAPI_KEY2", "SERPAPI_KEY3",
              "SERPAPI_KEY4", "SERPAPI_KEY5"]) if v]
EXHAUSTED = set()


def serpapi_cheapest(origin, dest_code, out_date, ret_date):
    for key in SERP_KEYS:
        if key in EXHAUSTED:
            continue
        params = {"engine": "google_flights", "departure_id": origin,
                  "arrival_id": dest_code, "outbound_date": out_date,
                  "return_date": ret_date, "type": "1", "adults": "1",
                  "stops": "1",   # nonstop only — boards never show connections
                  "currency": "EUR", "hl": "en", "gl": "ie", "api_key": key}
        try:
            r = requests.get("https://serpapi.com/search.json",
                             params=params, timeout=40)
        except Exception:
            continue
        if r.status_code != 200:
            try:
                err = r.json().get("error", "")
            except Exception:
                err = ""
            if "run out" in err.lower() or "limit" in err.lower():
                EXHAUSTED.add(key)
                continue
            return None
        data = r.json()
        its = (data.get("best_flights") or []) + (data.get("other_flights") or [])
        best = None
        for it in its:
            p = it.get("price")
            if not p:
                continue
            if best is None or p < best["price"]:
                fl = it.get("flights", [{}])
                best = {
                    "price": round(p),
                    "stops": max(len(fl) - 1, 0),
                    "total_time": "—",
                    "airlines": fl[0].get("airline", "—") if fl else "—",
                    "source": "serpapi",
                }
        return best
    return None


def cheapest_return(origin, dest_code, out_date, ret_date):
    res = flightapi_cheapest(origin, dest_code, out_date, ret_date)
    if res:
        return res
    if FLIGHTAPI_DOWN and SERP_KEYS:
        return serpapi_cheapest(origin, dest_code, out_date, ret_date)
    return None


# ── Price history (per airport + board type) ─────────────────────────────────
def load_history():
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_history(hist):
    try:
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(hist, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"  (could not write price history: {e})")


def _median(vals):
    s = sorted(vals); n = len(s)
    if n == 0:
        return None
    m = n // 2
    return s[m] if n % 2 else (s[m-1] + s[m]) / 2


def annotate_with_history(boards, hkey, hist):
    for board in boards:
        for d in board["deals"]:
            prior = hist.get(d["code"], {}).get(hkey, [])
            typical = _median(prior) if len(prior) >= MIN_HISTORY_POINTS else None
            d["hist_typical"] = round(typical) if typical else None
            d["is_new"] = len(prior) == 0
            d["is_cheaper"] = bool(typical and d["price"] <= typical * CHEAPER_THRESHOLD)


def record_history(boards, hkey, hist):
    cheapest = {}
    for board in boards:
        for d in board["deals"]:
            c = cheapest.get(d["code"])
            if c is None or d["price"] < c:
                cheapest[d["code"]] = d["price"]
    for code, price in cheapest.items():
        hist.setdefault(code, {}).setdefault(hkey, [])
        hist[code][hkey].append(price)
        hist[code][hkey] = hist[code][hkey][-MAX_HISTORY:]


# ── Board building ───────────────────────────────────────────────────────────
RESCUE_MAX_PER_SCAN = 40      # extra probes when fixed anchors find no direct
_rescues_used = 0

def build_board(origin, label, out_date, ret_date, nights, kind):
    """kind: "weekend" | "week". Cork routes with a known schedule get their
    anchors SNAPPED to real flying days (per-deal dates). Everything else uses
    the fixed anchors, with one shifted rescue probe if nothing direct exists."""
    global _rescues_used
    print(f"\n=== [{origin}] {label} · target out {out_date} · back {ret_date} ({nights}n) ===")
    target_dep = dt.date.fromisoformat(out_date)
    deals = []
    for i, (code, city, country, airports) in enumerate(DESTINATIONS, 1):
        if origin not in airports:
            print(f"  [{i:>2}/{len(DESTINATIONS)}] {city:<12} (no direct route from {origin} — skipped)")
            continue

        d_out, d_ret, d_n = out_date, ret_date, nights
        scheduled = code in SCHEDULES.get(origin, {})
        if scheduled:
            pair = snap_pair(origin, code, target_dep, kind)
            if pair is None:
                print(f"  [{i:>2}/{len(DESTINATIONS)}] {city:<12} (no {kind}-shaped direct these dates — schedule)")
                continue                       # honest absence, zero credits
            d_out, d_ret, d_n = pair[0].isoformat(), pair[1].isoformat(), pair[2]

        res = cheapest_return(origin, code, d_out, d_ret)

        # Rescue probe: unscheduled routes only — shift the window once.
        if not res and not scheduled and _rescues_used < RESCUE_MAX_PER_SCAN:
            if kind == "week":
                alt_dep = target_dep + dt.timedelta(days=(7 - target_dep.weekday()) % 7 or 7)  # next Monday
                alt_n = 7
            else:
                alt_dep = target_dep + dt.timedelta(days=1)   # Sat→Mon short break
                alt_n = 2
            alt_ret = alt_dep + dt.timedelta(days=alt_n)
            _rescues_used += 1
            res = cheapest_return(origin, code, alt_dep.isoformat(), alt_ret.isoformat())
            if res:
                d_out, d_ret, d_n = alt_dep.isoformat(), alt_ret.isoformat(), alt_n
            time.sleep(DELAY)

        # ── Midweek saver probe (Phase 2) ────────────────────────────────
        # Near-term week boards only: also price Tue→Tue and keep the cheaper.
        # Airlines price Tue/Wed in the demand trough — often 20-40% under Sat.
        # Each probe result also feeds Phase 3 (learning each route's cheapest
        # day), logged via price_history as usual.
        if (kind == "week" and res
                and (target_dep - dt.date.today()).days <= 35):
            tue = target_dep + dt.timedelta(days=(1 - target_dep.weekday()) % 7)
            tue_ret = tue + dt.timedelta(days=7)
            probe_ok = True
            if code in SCHEDULES.get(origin, {}):
                probe_ok = (route_operating(origin, code, tue)
                            and route_operating(origin, code, tue_ret))
            if probe_ok and tue.isoformat() != d_out:
                alt = cheapest_return(origin, code, tue.isoformat(), tue_ret.isoformat())
                time.sleep(DELAY)
                if alt and alt["price"] < res["price"]:
                    alt["midweek_saver"] = True
                    alt["weekend_price"] = res["price"]   # for the €-less chip
                    res = alt
                    d_out, d_ret, d_n = tue.isoformat(), tue_ret.isoformat(), 7
                    print(f"        💡 midweek saver: €{res['price']} on {d_out} "
                          f"(vs €{res['weekend_price']} weekend)")

        if res:
            deals.append({"city": city, "country": country, "code": code,
                          "depart_date": d_out, "return_date": d_ret, "nights": d_n,
                          **res})
            src = "" if res["source"] == "flightapi" else f" [{res['source']}]"
            snapped = "" if (d_out == out_date and d_ret == ret_date) else f"  ({d_out}→{d_ret})"
            print(f"  [{i:>2}/{len(DESTINATIONS)}] {city:<12} €{res['price']:<5} "
                  f"{res['airlines']:<16}{src}{snapped}")
        else:
            print(f"  [{i:>2}/{len(DESTINATIONS)}] {city:<12} —")
        time.sleep(DELAY)
    deals.sort(key=lambda d: d["price"])
    return {"depart_date": out_date, "return_date": ret_date,
            "nights": nights, "deals": deals}


def use_manual_fares():
    """Checked fares are the only source. FARE_SOURCE defaults to manual.

    Any other value, including flightapi, still publishes the scout CSV.
    The paid scan is not called.
    """
    return True


def main():
    import manual_fares
    chosen = os.environ.get("FARE_SOURCE", "manual").strip().lower() or "manual"
    if chosen != "manual":
        print(f"FARE_SOURCE={chosen} is disabled. Publishing checked fares only. FlightAPI is not called.")
    else:
        print("FARE_SOURCE=manual — reading the scout CSV. FlightAPI is not called.")
    sys.exit(manual_fares.publish_from_env())
    if not FLIGHTAPI_KEY:  # pragma: no cover
        print("ERROR: FLIGHTAPI_KEY secret not set.")
        sys.exit(1)
    print("Holiday Chasers scanner — FlightAPI edition")
    print(f"Prices: PER PERSON (1 adult), real return fares, EUR")
    print(f"Boards: {NUM_WEEKENDS} weekends + {NUM_WEEKS} weeks, "
          f"starting week of {next_monday()}")
    print(f"Fallback SerpApi keys available: {len(SERP_KEYS)}")

    hist = load_history()
    airport_data = {}

    # Parallel/staged mode: SCAN_AIRPORTS=ORK scans only Cork; PART_OUT=<file> writes a
    # part file instead of touching deals_cache.json (merge_parts.py combines the parts).
    only = [a.strip().upper() for a in os.environ.get("SCAN_AIRPORTS", "").split(",") if a.strip()]
    part_out = os.environ.get("PART_OUT")
    airports_to_scan = [a for a in AIRPORTS if not only or a["code"] in only]

    for ap in airports_to_scan:
        origin, name = ap["code"], ap["name"]
        print(f"\n{'='*60}\nSCANNING {name} ({origin})\n{'='*60}")

        weekend_boards = []
        for fri in weekend_starts(NUM_WEEKENDS):
            sun = fri + dt.timedelta(days=WEEKEND_NIGHTS)
            b = build_board(origin, f"Weekend {fri.strftime('%d %b')}",
                            fri.isoformat(), sun.isoformat(), WEEKEND_NIGHTS, "weekend")
            b["label"] = f"{fri.strftime('%a %d %b')} – {sun.strftime('%a %d %b')}"
            weekend_boards.append(b)

        week_boards = []
        for sat in week_starts(NUM_WEEKS):
            ret = sat + dt.timedelta(days=WEEK_NIGHTS)
            b = build_board(origin, f"Week {sat.strftime('%d %b')}",
                            sat.isoformat(), ret.isoformat(), WEEK_NIGHTS, "week")
            b["label"] = f"{sat.strftime('%a %d %b')} – {ret.strftime('%a %d %b')}"
            week_boards.append(b)

        annotate_with_history(weekend_boards, f"{origin}_weekend", hist)
        annotate_with_history(week_boards, f"{origin}_week", hist)
        record_history(weekend_boards, f"{origin}_weekend", hist)
        record_history(week_boards, f"{origin}_week", hist)

        airport_data[origin] = {"name": name,
                                "weekend_boards": weekend_boards,
                                "week_boards": week_boards}

    if part_out:
        origins = tuple(o + "_" for o in airport_data)
        part = {
            "scanned_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "airports": airport_data,
            "history": {code: {k: v for k, v in h.items() if k.startswith(origins)}
                        for code, h in hist.items()},
        }
        with open(part_out, "w", encoding="utf-8") as f:
            json.dump(part, f, ensure_ascii=False)
        print(f"\nPart written: {part_out} ({count_deals(airport_data)} deals, "
              f"{', '.join(airport_data)})")
        if FLIGHTAPI_DOWN:
            print("\n⚠ FlightAPI quota ran out during this run — check plan credits.")
        return

    new_count = count_deals(airport_data)
    prev_count = previous_deal_count()
    if prev_count and new_count < prev_count * MIN_KEEP_RATIO and not FORCE_CACHE_WRITE:
        print(f"\n✋ SAFETY CHECK: this run found {new_count} deals, the live cache has "
              f"{prev_count} (minimum to publish: {int(prev_count * MIN_KEEP_RATIO)}).")
        print("   Keeping the existing deals_cache.json and price_history.json unchanged.")
        if FLIGHTAPI_DOWN:
            print("   Cause: FlightAPI quota ran out during this run — top up credits and re-run.")
        print("   If the drop is intentional, re-run with FORCE_CACHE_WRITE=1.")
        sys.exit(1)

    save_history(hist)

    ork = airport_data.get("ORK", {})
    payload = {
        "updated_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "travellers": 1,                      # per-person storage
        "passenger_label": "per person (1 adult, return)",
        "airports": airport_data,
        # Legacy keys so any old client keeps working
        "weekend_boards": ork.get("weekend_boards", []),
        "week_boards": ork.get("week_boards", []),
        "week_board": (ork.get("week_boards") or [None])[0],
    }
    with open(OUT_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)

    total = sum(len(a["weekend_boards"]) + len(a["week_boards"])
                for a in airport_data.values())
    all_deals = [d for a in airport_data.values()
                 for b in a["weekend_boards"] + a["week_boards"]
                 for d in b["deals"]]
    n_fa = sum(1 for d in all_deals if d["source"] == "flightapi")
    n_sp = len(all_deals) - n_fa
    print(f"\nDone. {total} boards, {len(all_deals)} deals "
          f"({n_fa} FlightAPI, {n_sp} SerpApi fallback).")
    for code, a in airport_data.items():
        b = (a["weekend_boards"] or [{}])[0]
        if b.get("deals"):
            d = b["deals"][0]
            print(f"  [{code}] first weekend cheapest: €{d['price']}/pp "
                  f"{d['city']} ({d['airlines']})")
    if FLIGHTAPI_DOWN:
        print("\n⚠ FlightAPI quota ran out during this run — check plan credits.")


if __name__ == "__main__":
    main()
