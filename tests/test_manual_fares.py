"""Converter tests for the fare-scout CSV. No network. No live prices.

The EXAMPLE fixture is the only price file, and these tests refuse to leave it
in deals_cache.json.
"""

import csv
import datetime as dt
import json
import os
import pathlib
import re
import sys
import tempfile
import types
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.modules.setdefault("requests", types.ModuleType("requests"))

import generate_pages
import manual_fares
import refresh_deals

NOW = dt.datetime(2026, 11, 14, 12, 0, tzinfo=dt.timezone.utc)


def _without_relative_age(html):
    """The '3 hours ago' phrase moves while a test runs. The Dublin stamp does not."""
    return re.sub(
        r"(Checked on [^<]*? )\d+ (?:minute|minutes|hour|hours|day|days) ago",
        r"\1recently",
        html,
    )
EXAMPLE = ROOT / "data" / "manual_fares.example.csv"
LIVE = pathlib.Path(manual_fares.LIVE_CACHE)

BASE = {
    "origin": "ORK",
    "destination": "FAO",
    "out_date": "2026-12-04",
    "ret_date": "2026-12-06",
    "nights": "2",
    "trip_type": "weekend",
    "airline": "Ryanair",
    "out_flight": "FR9991",
    "out_time": "06:40",
    "ret_flight": "FR9992",
    "ret_time": "21:15",
    "out_fare_eur": "100.01",
    "ret_fare_eur": "11.10",
    "total_pp_eur": "111.11",
    "source_url": "https://www.ryanair.com/ie/en/trip/flights/select?fixture=1",
    "checked_at_utc": "2026-11-13T18:05:00Z",
    "matched_shortlist": "true",
    "seats_note": "",
    "screenshot_ref": "checks/2026-11-13/ork-fao.png",
}


def write_csv(rows, directory):
    path = pathlib.Path(directory) / "fares.csv"
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=manual_fares.COLUMNS)
        writer.writeheader()
        for row in rows:
            full = dict(BASE)
            full.update(row)
            writer.writerow(full)
    return path


class ManualFareTests(unittest.TestCase):
    def setUp(self):
        self.cache_before = LIVE.read_bytes()

    def tearDown(self):
        if LIVE.exists() and LIVE.read_bytes() != self.cache_before:
            LIVE.write_bytes(self.cache_before)
            raise AssertionError("deals_cache.json was modified by a test")

    def convert(self, rows, now=NOW, allow_example=False):
        with tempfile.TemporaryDirectory() as directory:
            path = write_csv(rows, directory)
            return manual_fares.convert_file(path, now=now, allow_example=allow_example)

    def errors(self, rows, now=NOW):
        try:
            self.convert(rows, now=now)
        except manual_fares.ValidationError as exc:
            return exc.errors
        self.fail("expected a validation error")

    def test_schema_columns_match_the_scout_file(self):
        schema = json.loads((ROOT / "data" / "manual_fares.schema.json").read_text())
        self.assertEqual(schema["required"], manual_fares.COLUMNS)
        self.assertEqual(list(schema["properties"]), manual_fares.COLUMNS)
        self.assertFalse(schema["additionalProperties"])
        header = (ROOT / "data" / "manual_fares.csv").read_text(encoding="utf-8").splitlines()[0]
        self.assertEqual(header, ",".join(manual_fares.COLUMNS))

    def test_example_fixture_converts_only_when_asked(self):
        with self.assertRaises(manual_fares.ValidationError) as caught:
            manual_fares.convert_file(EXAMPLE, now=NOW, allow_example=False)
        self.assertIn("EXAMPLE", str(caught.exception))

        payload, report = manual_fares.convert_file(EXAMPLE, now=NOW, allow_example=True)
        self.assertEqual(report["published"], 5)
        self.assertEqual(report["examples"], 5)
        self.assertEqual(payload["fare_source"], "manual")
        self.assertEqual(payload["fare_label"], "from, no bags")
        self.assertEqual(payload["travellers"], 1)
        encoded = json.dumps(payload)
        self.assertNotIn("screenshot_ref", encoded)
        self.assertNotIn("EXAMPLE/", encoded)
        self.assertNotIn("not a real fare", encoded)

        ork_weekend = payload["airports"]["ORK"]["weekend_boards"]
        codes = {deal["code"] for board in ork_weekend for deal in board["deals"]}
        self.assertEqual(codes, {"FAO", "BVA"})
        faro = next(deal for board in ork_weekend for deal in board["deals"] if deal["code"] == "FAO")
        self.assertEqual(faro["price"], 111.11)
        self.assertEqual(faro["out_fare_eur"], 100.01)
        self.assertEqual(faro["stops"], 0)
        self.assertEqual(faro["source"], "manual")
        self.assertEqual(faro["fare_label"], "from, no bags")
        self.assertEqual(faro["checked_at"], "2026-11-13T18:05:00Z")
        self.assertEqual(faro["checked_at_dublin"], "Fri 13 Nov, 18:05")
        self.assertEqual(len(ork_weekend), refresh_deals.NUM_WEEKENDS)
        self.assertEqual(len(payload["airports"]["ORK"]["week_boards"]), refresh_deals.NUM_WEEKS)
        self.assertEqual(len(payload["airports"]["DUB"]["weekend_boards"]), 8)
        self.assertEqual(len(payload["airports"]["DUB"]["week_boards"]), 10)
        self.assertEqual(payload["stale_hours"], manual_fares.STALE_HOURS)
        self.assertEqual(payload["hide_hours"], manual_fares.HIDE_HOURS)
        self.assertFalse(faro["stale"])
        self.assertEqual(faro["out_flight"], "FR9991")
        self.assertTrue(faro["matched_shortlist"])

        beauvais = next(deal for board in ork_weekend for deal in board["deals"] if deal["code"] == "BVA")
        self.assertEqual(beauvais["city"], "Paris")
        self.assertEqual(beauvais["airport_label"], "Beauvais")

        week_codes = [deal["code"] for board in payload["airports"]["DUB"]["week_boards"] for deal in board["deals"]]
        self.assertEqual(week_codes, ["BCN"])
        special = payload["airports"]["DUB"]["special_boards"]
        self.assertEqual(special[0]["trip_type"], "christmas")
        self.assertEqual(special[0]["deals"][0]["code"], "MAD")
        self.assertFalse(special[0]["deals"][0]["matched_shortlist"])
        aer = next(deal for board in payload["airports"]["DUB"]["weekend_boards"]
                   for deal in board["deals"] if deal["code"] == "AGP")
        self.assertEqual(aer["airlines"], "Aer Lingus")
        self.assertIn("aerlingus.com", aer["source_url"])

    def test_example_cannot_be_written_to_the_live_cache(self):
        code = manual_fares.main([
            "--csv", str(EXAMPLE),
            "--allow-example",
            "--publish",
            "--force",
            "--out", str(LIVE),
        ])
        self.assertEqual(code, 1)
        self.assertEqual(LIVE.read_bytes(), self.cache_before)

    def test_cork_and_dublin_only_and_marrakesh_is_skipped(self):
        for origin, needle in (("KIR", "Kerry"), ("SNN", "Shannon"), ("ORKK", "ORK or DUB")):
            text = " ".join(self.errors([{"origin": origin}]))
            self.assertIn(needle, text)
        self.assertEqual(manual_fares.EXCLUDED_DESTINATIONS["RAK"], "Marrakesh")
        text = " ".join(self.errors([{"destination": "RAK"}]))
        self.assertIn("Marrakesh", text)
        self.assertIn("excluded until a destination page is approved", text)
        self.assertNotIn("policy", text.lower())
        self.assertTrue(self.errors([{"destination": "ZZZ"}]))

        payload, report = self.convert([
            {"destination": "RAK", "screenshot_ref": "checks/2026-11-13/rak.png"},
            {"destination": "AGP", "screenshot_ref": "checks/2026-11-13/agp.png"},
        ])
        self.assertEqual(report["excluded"], 1)
        self.assertIn("excluded until a destination page is approved", report["excluded_messages"][0])
        codes = [deal["code"] for board in payload["airports"]["ORK"]["weekend_boards"]
                 for deal in board["deals"]]
        self.assertEqual(codes, ["AGP"])
        self.assertNotIn("RAK", json.dumps(payload))

        kerry = self.errors([{"origin": "KIR", "destination": "RAK"}])
        self.assertTrue(any("Kerry" in item for item in kerry))

    def test_date_price_and_checked_at_rules(self):
        self.assertTrue(self.errors([{"ret_date": "2026-12-01", "nights": "1"}]))
        self.assertTrue(any("span" in item for item in self.errors([{"nights": "3"}])))
        self.assertTrue(self.errors([{"total_pp_eur": "0"}]))
        self.assertTrue(self.errors([{"out_fare_eur": "-5", "total_pp_eur": "6.10"}]))
        self.assertTrue(any("differs" in item for item in self.errors([{"total_pp_eur": "200"}])))
        future = (NOW + dt.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertTrue(any("future" in item for item in self.errors([{"checked_at_utc": future}])))
        self.assertTrue(any("timezone" in item for item in self.errors(
            [{"checked_at_utc": "2026-11-13T18:05:00"}])))
        self.assertTrue(self.errors([{
            "source_url": "https://www.skyscanner.ie/transport/flights/ork/fao/",
        }]))
        self.assertTrue(self.errors([{"airline": "Lufthansa"}]))

    def test_stale_flag_and_hide(self):
        with self.assertRaises(manual_fares.ValidationError) as fresh:
            self.convert([{}], now=NOW + dt.timedelta(hours=49))
        self.assertIn("STALE_HOURS", str(fresh.exception))

        payload, report = self.convert([
            {},
            {"destination": "AGP", "screenshot_ref": "checks/2026-11-13/agp.png",
             "checked_at_utc": "2026-11-12T10:00:00Z"},
        ], now=NOW + dt.timedelta(hours=20))
        # 20h after NOW, the default check is about 38h old (still shown) and
        # the AGP check from 12 Nov is older than 48h (hidden).
        codes = [
            deal["code"]
            for board in payload["airports"]["ORK"]["weekend_boards"]
            for deal in board["deals"]
        ]
        self.assertIn("FAO", codes)
        self.assertNotIn("AGP", codes)
        self.assertEqual(report["hidden_fresh"], 1)
        self.assertEqual(manual_fares.STALE_HOURS, 48)

        with self.assertRaises(manual_fares.ValidationError) as caught:
            self.convert([{}], now=NOW + dt.timedelta(hours=169))
        self.assertIn("expired", str(caught.exception))

    def test_departed_row_is_dropped(self):
        payload, report = self.convert([
            {"out_date": "2026-11-10", "ret_date": "2026-11-12", "nights": "2",
             "screenshot_ref": "checks/2026-11-13/old.png"},
            {"destination": "AGP", "screenshot_ref": "checks/2026-11-13/agp.png"},
        ])
        self.assertEqual(report["departed"], 1)
        codes = [deal["code"] for board in payload["airports"]["ORK"]["weekend_boards"]
                 for deal in board["deals"]]
        self.assertEqual(codes, ["AGP"])

    def test_duplicate_keeps_the_newer_check(self):
        payload, report = self.convert([
            {"checked_at_utc": "2026-11-13T18:05:00Z", "total_pp_eur": "111.11"},
            {"checked_at_utc": "2026-11-14T09:00:00Z", "total_pp_eur": "111.11",
             "out_fare_eur": "50.00", "ret_fare_eur": "61.11",
             "screenshot_ref": "checks/2026-11-14/ork-fao.png"},
        ])
        self.assertEqual(report["duplicates"], 1)
        deal = next(
            item for board in payload["airports"]["ORK"]["weekend_boards"]
            for item in board["deals"]
        )
        self.assertEqual(deal["checked_at"], "2026-11-14T09:00:00Z")
        self.assertEqual(deal["out_fare_eur"], 50)

    def test_cities_cover_the_destination_pages(self):
        missing = set(generate_pages.CITIES) - set(manual_fares.DESTINATIONS)
        self.assertEqual(missing, set())

    def test_flightapi_page_is_unchanged_and_manual_row_is_labelled(self):
        cache = json.loads((ROOT / "deals_cache.json").read_text())
        hand = cache.get("fare_source") == "manual"
        deals, _manual_report = manual_fares.supplement_deals()
        counts = {}
        for code in generate_pages.CITIES:
            flight = generate_pages.collect_fares(cache, code)
            counts[code] = len(generate_pages.supplement_rows(code, flight, deals))
        flight = generate_pages.collect_fares(cache, "FAO")
        rows = generate_pages.supplement_rows("FAO", flight, deals)
        disk = (ROOT / "destinations" / "faro.html").read_text()
        body = re.search(r"<tbody>\n(.*)\n</tbody>", disk, re.S).group(1)
        self.assertEqual(_without_relative_age(generate_pages.fare_tbody(rows)), _without_relative_age(body))
        slug, city, country, blurb = generate_pages.CITIES["FAO"]
        updated = generate_pages.fmt_date(cache["updated_utc"][:10])
        page = generate_pages.page_html(
            "FAO", slug, city, country, blurb, rows, updated, counts, hand_checked=hand)
        self.assertEqual(_without_relative_age(page), _without_relative_age(disk))
        if hand:
            self.assertIn("from, no bags", page)
            self.assertIn("No checked fare for Faro right now", page)
            self.assertNotIn("The homepage board is the FlightAPI scan", page)
        else:
            self.assertNotIn("from, no bags", page)
            self.assertNotIn("data-checked-at", page)

        payload, _report = manual_fares.convert_file(EXAMPLE, now=NOW, allow_example=True)
        manual_rows = generate_pages.collect_fares(payload, "FAO")
        manual_body = generate_pages.fare_tbody(manual_rows)
        self.assertIn("from €111.11 return, no bags", manual_body)
        self.assertIn("Checked Fri 13 Nov, 18:05 on ryanair.com", manual_body)
        self.assertIn('data-checked-at="2026-11-13T18:05:00Z"', manual_body)
        self.assertIn("https://www.ryanair.com/ie/en/trip/flights/select?example=1", manual_body)
        paris = generate_pages.collect_fares(payload, "CDG")
        paris_body = generate_pages.fare_tbody(paris)
        self.assertIn("Beauvais", paris_body)
        manual_counts = dict(counts)
        manual_counts["FAO"] = len(manual_rows)
        manual_page = generate_pages.page_html(
            "FAO", slug, city, country, blurb, manual_rows, updated, manual_counts)
        self.assertIn("Checked Fri 13 Nov, 18:05 on ryanair.com", manual_page)
        self.assertIn("data-checked-at", manual_page)
        self.assertIn("from €111.11 return, no bags", manual_page)
        self.assertIn("STALE_HOURS = 48", manual_page)
        self.assertIn("HIDE_HOURS = 168", manual_page)
        self.assertIn("No fare in the current scan", manual_page)
        self.assertNotIn("gtag", generate_pages.CHECKED_ASSETS)
        self.assertNotIn("googletagmanager", generate_pages.CHECKED_ASSETS)

    def test_refresh_switch_does_not_call_flightapi_or_touch_the_live_cache(self):
        self.assertTrue(refresh_deals.use_manual_fares())
        with tempfile.TemporaryDirectory() as directory:
            today = dt.datetime.now(dt.timezone.utc).astimezone(manual_fares.DUBLIN).date()
            days = (7 - today.weekday()) % 7 or 7
            monday = today + dt.timedelta(days=days)
            fri = monday
            while fri.weekday() != 4:
                fri += dt.timedelta(days=1)
            sun = fri + dt.timedelta(days=2)
            fresh = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)).strftime(
                "%Y-%m-%dT%H:%M:%SZ")
            path = write_csv([{
                "out_date": fri.isoformat(),
                "ret_date": sun.isoformat(),
                "nights": "2",
                "checked_at_utc": fresh,
                "screenshot_ref": "checks/2026-12-07/ork-fao.png",
            }], directory)
            out = pathlib.Path(directory) / "out.json"
            env = os.environ.copy()
            previous = {key: os.environ.get(key) for key in
                        ("FARE_SOURCE", "MANUAL_FARES_CSV", "MANUAL_FARES_OUT", "FLIGHTAPI_KEY")}
            os.environ["FARE_SOURCE"] = "manual"
            os.environ["MANUAL_FARES_CSV"] = str(path)
            os.environ["MANUAL_FARES_OUT"] = str(out)
            os.environ.pop("FLIGHTAPI_KEY", None)
            try:
                with self.assertRaises(SystemExit) as caught:
                    refresh_deals.main()
                self.assertEqual(caught.exception.code, 0)
            finally:
                for key, value in previous.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
            written = json.loads(out.read_text())
            self.assertEqual(written["fare_source"], "manual")
            prices = [
                deal["price"]
                for board in written["airports"]["ORK"]["weekend_boards"]
                for deal in board["deals"]
            ]
            self.assertEqual(prices, [111.11])
        self.assertEqual(LIVE.read_bytes(), self.cache_before)

    def test_live_csv_skips_unknown_airports_and_keeps_the_newest_duplicate(self):
        path = ROOT / "data" / "manual_fares.csv"
        with path.open(encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))
        keys = [
            (row["origin"], row["destination"], row["out_date"], row["ret_date"], row["airline"])
            for row in rows
        ]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertGreater(len(rows), 100)
        self.assertEqual(len(keys), len(set(keys)))
        edi = next(row for row in rows if row["origin"] == "ORK" and row["destination"] == "EDI"
                   and row["out_date"] == "2026-12-06" and row["airline"] == "Ryanair")
        self.assertEqual(edi["checked_at_utc"], "2026-11-14T00:28:20Z")
        self.assertEqual(edi["screenshot_ref"], "ba5e7516")

        latest = max(
            manual_fares.parse_checked(row["checked_at_utc"]) for row in rows
        )
        file_now = latest + dt.timedelta(hours=1)
        payload, report = manual_fares.convert_file(path, now=file_now)
        published_codes = {
            deal["code"]
            for airport in payload["airports"].values()
            for slot in ("weekend_boards", "week_boards", "special_boards")
            for board in airport.get(slot) or []
            for deal in board.get("deals") or []
        }
        text = " ".join(report["excluded_messages"])
        for code in ("ARN", "BTS", "CGN", "DBV", "GDN", "HAM", "POZ", "RBA"):
            self.assertIn(code, text)
            self.assertNotIn(code, published_codes)
        self.assertNotIn("Kerry", text)
        self.assertNotIn("Shannon", text)
        self.assertGreater(report["published"], 0)
        self.assertEqual(payload["fare_source"], "manual")

        deals, report = manual_fares.supplement_deals(path, now=file_now)
        rejected = {item["destination"] for item in report["rejected"]}
        for code in ("ARN", "BTS", "CGN", "DBV", "GDN", "HAM", "POZ", "RBA"):
            self.assertIn(code, rejected)
        self.assertGreater(len(report["rejected"]), 9)
        self.assertNotIn("RAK", {deal["code"] for deal in deals})
        self.assertTrue(all(deal.get("checked_at") for deal in deals))
        self.assertEqual(LIVE.read_bytes(), self.cache_before)

    def test_supplement_fills_empty_origins_and_leaves_flightapi_fares(self):
        deals, _report = manual_fares.supplement_deals(now=NOW)

        def shown(code, flight_rows):
            return generate_pages.supplement_rows(code, flight_rows, deals)

        beauvais = shown("BVA", [])
        self.assertTrue(all(row.get("checked_at") for row in beauvais))
        for row in beauvais:
            self.assertIn(row["from"], {"Cork", "Dublin"})
            self.assertTrue(row.get("source_url"))

        faro = shown("FAO", [{"from": "Cork"}, {"from": "Dublin"}])
        self.assertEqual([row["from"] for row in faro], ["Cork", "Dublin"])
        self.assertFalse(any(row.get("checked_at") for row in faro))

        alicante = shown("ALC", [{"from": "Cork"}, {"from": "Dublin"}])
        self.assertFalse(any(row.get("source_url") for row in alicante))

        for code in ("GVA", "LYS", "MUC", "PRG"):
            rows = shown(code, [])
            self.assertFalse(any(row.get("checked_at") for row in rows))

        athens = shown("ATH", [])
        self.assertTrue(all(row.get("checked_at") for row in athens))
        self.assertNotIn("Cork", [row["from"] for row in athens])

        malpensa = shown("MXP", [])
        self.assertTrue(all(row.get("checked_at") for row in malpensa))
        self.assertTrue(all(row["from"] == "Dublin" for row in malpensa))

        aer = {
            "from": "Cork",
            "kind": "Week",
            "dep": "2026-12-16",
            "ret": "2026-12-23",
            "nights": 7,
            "price": 147.85,
            "airline": "Aer Lingus",
            "saver": False,
            "code": "ACE",
            "checked_at": "2026-11-14T01:02:43Z",
            "checked_at_dublin": "14 Nov 2026, 01:02",
            "source_url": "https://www.aerlingus.com/html/flightSearchResult.html#/fare",
            "fare_label": "from, no bags",
            "stale": False,
            "airport_label": "",
        }
        body = generate_pages.fare_tbody([aer])
        self.assertIn("Checked Sat 14 Nov, 01:02 on aerlingus.com", body)
        self.assertIn("aerlingus.com", body)
        self.assertIn("from €147.85 return, no bags", body)
        self.assertNotIn("ryanair.com", body)

        slug, city, country, blurb = generate_pages.CITIES["MAD"]
        kept = shown("MAD", [{"from": "Dublin", "price": 80}])
        self.assertTrue(any(not row.get("checked_at") for row in kept))
        madrid_rows = shown("MAD", [])
        self.assertTrue(madrid_rows)
        self.assertTrue(all(row.get("checked_at") for row in madrid_rows))
        self.assertEqual({row["from"] for row in madrid_rows}, {"Dublin"})
        counts = {code: len(shown(code, [])) for code in generate_pages.CITIES}
        html = generate_pages.page_html(
            "MAD", slug, city, country, blurb, madrid_rows,
            "14 Nov", counts)
        title = re.search(r"<title>([^<]+)</title>", html).group(1)
        self.assertEqual(title, "Dublin to Madrid flights | Holiday Chasers")
        self.assertLessEqual(len(title), 60)
        self.assertIn("<h1>Dublin to Madrid flights</h1>", html)
        description = re.search(r'<meta name="description" content="([^"]*)">', html).group(1)
        self.assertIn("Dublin", description)
        routes = re.search(r'<div class="routes">(.*?)</div>', html, re.S).group(1)
        self.assertNotIn("Cork", routes)
        self.assertIn('src="/consent.js"', html)
        self.assertEqual(LIVE.read_bytes(), self.cache_before)

    def test_view_time_script_drops_a_week_old_fare_and_build_time_does_too(self):
        deals, report = manual_fares.supplement_deals(now=NOW + dt.timedelta(hours=169))
        self.assertEqual(deals, [])
        self.assertTrue(report["expired"])
        script = generate_pages.checked_assets([{
            "checked_at": "2026-11-13T18:05:00Z",
        }])
        self.assertIn("data-checked-at", script)
        self.assertIn("HIDE_HOURS = 168", script)
        self.assertIn("STALE_HOURS = 48", script)
        self.assertIn("data-manual-fallback", script)
        self.assertIn("removeChild", script)
        consent = (ROOT / "consent.js").read_text(encoding="utf-8")
        self.assertIn("hc_consent", consent)
        self.assertIn('location.hostname !== "holidaychasers.ie"', consent)
        for name in ("hero_dub_classic.html", "sun_dub_classic.html", "sun_ork_classic.html"):
            text = (ROOT / "social" / "p" / name).read_text(encoding="utf-8")
            self.assertNotIn("data-manual", text)
            self.assertNotIn("manual_fares", text)

    def test_merge_keeps_the_newest_check_and_the_incoming_tie(self):
        older = dict(BASE)
        newer = dict(BASE)
        newer["checked_at_utc"] = "2026-11-14T09:00:00Z"
        newer["total_pp_eur"] = "111.11"
        newer["seats_note"] = "newer"
        merged, stats = manual_fares.merge_fare_rows([older], [newer])
        self.assertEqual(stats["replaced"], 1)
        self.assertEqual(stats["total"], 1)
        self.assertEqual(merged[0]["seats_note"], "newer")
        same = dict(newer)
        same["seats_note"] = "tie"
        merged, stats = manual_fares.merge_fare_rows([newer], [same])
        self.assertEqual(merged[0]["seats_note"], "tie")
        kept, stats = manual_fares.merge_fare_rows([newer], [older])
        self.assertEqual(stats["kept_existing"], 1)
        self.assertEqual(kept[0]["seats_note"], "newer")

    def test_unknown_airport_does_not_block_a_real_fare(self):
        payload, report = self.convert([
            {"destination": "ARN", "screenshot_ref": "checks/2026-11-13/arn.png"},
            {"destination": "AGP", "screenshot_ref": "checks/2026-11-13/agp.png"},
        ])
        self.assertEqual(report["published"], 1)
        self.assertIn("ARN", " ".join(report["excluded_messages"]))
        codes = [
            deal["code"]
            for board in payload["airports"]["ORK"]["weekend_boards"]
            for deal in board["deals"]
        ]
        self.assertEqual(codes, ["AGP"])

    def test_klm_irish_site_is_the_airlines_own_site(self):
        payload, report = self.convert([{
            "origin": "DUB",
            "destination": "AMS",
            "airline": "KLM",
            "out_flight": "KL1134",
            "ret_flight": "KL1135",
            "source_url": "https://www.klm.ie/search/flights/1",
            "screenshot_ref": "checks/2026-11-13/klm-ie.png",
        }])
        self.assertEqual(report["published"], 1)
        airlines = {
            deal["airlines"]
            for slot in ("weekend_boards", "week_boards", "special_boards")
            for board in payload["airports"]["DUB"][slot]
            for deal in board["deals"]
        }
        self.assertEqual(airlines, {"KLM"})

    def test_merge_is_idempotent_as_the_file_grows(self):
        klm = dict(BASE)
        klm.update({
            "airline": "KLM",
            "out_flight": "KL1001",
            "ret_flight": "KL1002",
            "source_url": "https://www.klm.com/search/offers?example=1",
            "screenshot_ref": "checks/2026-11-13/klm.png",
        })
        first, stats = manual_fares.merge_fare_rows([], [dict(BASE), klm])
        self.assertEqual(stats["added"], 2)
        self.assertEqual(len(first), 2)
        again, stats2 = manual_fares.merge_fare_rows(first, [dict(BASE), klm])
        self.assertEqual(stats2["added"], 0)
        self.assertEqual(stats2["replaced"], 0)
        self.assertEqual(len(again), 2)
        newer = dict(BASE)
        newer["checked_at_utc"] = "2026-11-14T09:00:00Z"
        newer["seats_note"] = "rechecked"
        grown, stats3 = manual_fares.merge_fare_rows(again, [newer])
        self.assertEqual(len(grown), 2)
        self.assertEqual(stats3["replaced"], 1)
        ryan = next(row for row in grown if row["airline"] == "Ryanair")
        self.assertEqual(ryan["seats_note"], "rechecked")
        self.assertEqual(ryan["checked_at_utc"], "2026-11-14T09:00:00Z")
        self.assertTrue(any(row["airline"] == "KLM" for row in grown))

    def test_workflow_file_does_not_call_flightapi(self):
        text = (ROOT / ".github" / "workflows" / "refresh_deals.yml").read_text()
        self.assertIn("workflow_dispatch", text)
        self.assertNotIn("cron:", text)
        self.assertNotIn("api.flightapi.io", text)
        self.assertNotIn("git push", text)
        self.assertIn("refs/heads/staging-manual", text)
        self.assertIn("does not call FlightAPI", text)
        for name in ("build_social.yml", "test_flightapi.yml", "test_dataforseo.yml"):
            other = (ROOT / ".github" / "workflows" / name).read_text()
            self.assertIn("refs/heads/staging-manual", other)
            self.assertNotIn("git push origin HEAD:staging-manual", other)


if __name__ == "__main__":
    unittest.main()
