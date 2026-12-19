import json
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import requests
from click.testing import CliRunner

from friskis_booker import booker, cli
from friskis_booker.api import BRPClient


NOW = datetime.fromisoformat("2026-11-30T20:10:50+01:00")
ENTRY = {"name": "HYROX HIT", "weekday": 1, "time": "18:45"}
ACTIVITY = {
    "id": 42,
    "name": "HYROX HIT",
    "duration": {"start": "2026-12-07T17:45:00Z"},
    "bookableEarliest": "2026-11-30T19:10:00Z",
}
CREDS = {"FRISKIS_USERNAME": "test", "FRISKIS_PASSWORD": "test"}


class BookingTests(unittest.TestCase):
    def setUp(self):
        # Each invocation uses the real logic and a fake HTTP session.
        self.clock = self.enterContext(patch.object(booker, "datetime", wraps=datetime))
        self.clock.now.side_effect = lambda zone: NOW.astimezone(zone)
        self.session = self.enterContext(patch("friskis_booker.api.requests.Session"))
        self.http = self.session.return_value
        self.http.get.side_effect = self.get
        self.http.post.side_effect = self.post
        self.units_calls = 0
        self.activity_ranges = []
        self.attempts = []
        self.bookings = []
        self.bookings_error = None
        self.post_response = {}

    def response(self, status, payload):
        response = requests.Response()
        response.status_code = status
        response._content = json.dumps(payload).encode()
        response.url = "https://example.invalid"
        return response

    def get(self, url, **kwargs):
        if url.endswith("/businessunits"):
            self.units_calls += 1
            return self.response(
                200, [{"id": i, "name": name} for i, name in enumerate(booker.LOCATIONS, 1)]
            )
        if "/businessunits/" in url and url.endswith("/groupactivities"):
            params = kwargs["params"]
            self.activity_ranges.append(params)
            return self.response(200, [ACTIVITY] if "/1/" in url else [])
        if url.endswith("/bookings/groupactivities"):
            if self.bookings_error:
                return self.response(self.bookings_error, {})
            return self.response(200, self.bookings)
        raise AssertionError(f"Unexpected GET {url}")

    def post(self, url, **kwargs):
        if url.endswith("/auth/login"):
            return self.response(
                200, {"token_type": "Bearer", "access_token": "test", "username": "test"}
            )
        if url.endswith("/bookings/groupactivities"):
            self.attempts.append(kwargs["json"])
            if isinstance(self.post_response, Exception):
                raise self.post_response
            if isinstance(self.post_response, tuple):
                return self.response(*self.post_response)
            self.bookings.append({"groupActivity": {"id": "42"}})
            return self.response(200, self.post_response)
        raise AssertionError(f"Unexpected POST {url}")

    def book(self, *, dry_run=False):
        client = BRPClient()
        client.login("test", "test")
        return [r["status"] for r in booker.run_booking(client, [ENTRY, ENTRY], dry_run)]

    def test_overlapping_schedule_rules_and_followup_run_use_one_post(self):
        self.assertEqual(self.book(), ["bokad"])
        self.assertEqual(self.units_calls, 1)
        self.assertEqual(self.book(), ["redan bokad"])
        self.assertEqual(self.attempts, [{"groupActivity": 42, "allowWaitingList": True}])

    def test_ambiguous_post_timeout_with_committed_booking(self):
        self.post_response = requests.Timeout("lost response")
        self.assertTrue(self.book()[0].startswith("fel: "))
        self.assertEqual(len(self.attempts), 1)
        self.bookings = [{"groupActivity": 42}]
        self.assertEqual(self.book(), ["redan bokad"])
        self.assertEqual(len(self.attempts), 1)

    def test_failed_post_without_booking_retries_only_on_next_run(self):
        self.post_response = (503, {"error": "temporarily unavailable"})
        self.assertTrue(self.book()[0].startswith("fel: 503"))
        self.assertEqual(len(self.attempts), 1)
        self.post_response = {}
        self.assertEqual(self.book(), ["bokad"])
        self.assertEqual(len(self.attempts), 2)

    def test_already_waitlisted_is_success(self):
        self.post_response = (409, {"code": "ALREADY_ON_WAITING_LIST"})
        self.assertEqual(self.book(), ["redan i kö"])
        self.assertEqual(len(self.attempts), 1)

    def test_read_failure_blocks_all_booking_posts(self):
        self.bookings_error = 403
        with self.assertRaises(requests.HTTPError):
            self.book()
        self.assertEqual(self.attempts, [])

    def test_dry_run_never_posts_booking(self):
        self.assertEqual(self.book(dry_run=True), ["dry run"])
        self.assertEqual(self.attempts, [])

    def test_booking_never_posts_before_opening(self):
        before = datetime.fromisoformat("2026-11-30T20:09:59+01:00")
        self.clock.now.side_effect = lambda zone: before.astimezone(zone)
        self.assertTrue(self.book()[0].startswith("öppnar "))
        self.assertEqual(self.attempts, [])

    def test_upcoming_windows_fetch_at_most_seven_days_per_request(self):
        client = BRPClient()
        client.login("test", "test")
        self.assertTrue(booker.get_upcoming_open_times(client, [ENTRY]))
        self.assertEqual(len(self.activity_ranges), 2 * len(booker.LOCATIONS))
        self.assertEqual(self.units_calls, 1)
        for period in self.activity_ranges:
            delta = booker.parse_dt(period["period.end"]) - booker.parse_dt(period["period.start"])
            self.assertLess(delta.total_seconds(), 7 * 86400)

    def test_cli_fails_on_booking_error(self):
        self.post_response = (503, {})
        with patch.object(cli, "worker_get", return_value={"schedule": [ENTRY]}):
            result = CliRunner().invoke(cli.cli, ["book"], env=CREDS)
        self.assertEqual(result.exit_code, 1)
        self.assertIn("1 bokningsförsök misslyckades", result.output)

    def test_worker_read_failure_does_not_replace_published_windows(self):
        with TemporaryDirectory() as directory:
            with (
                patch.object(cli, "CONFIG_DIR", Path(directory)),
                patch.object(cli, "worker_get", return_value=None),
                patch.object(cli, "worker_put") as put,
            ):
                result = CliRunner().invoke(cli.cli, ["booking-windows"], env=CREDS)
        self.assertEqual(result.exit_code, 1)
        self.assertIn("Kunde inte hämta schemat", result.output)
        put.assert_not_called()

    def test_worker_write_failure_fails_sync_with_valid_empty_schedule(self):
        with (
            patch.object(cli, "worker_get", return_value={"schedule": []}),
            patch.object(cli, "worker_put", return_value=None) as put,
        ):
            result = CliRunner().invoke(cli.cli, ["booking-windows"], env=CREDS)
        self.assertEqual(result.exit_code, 1)
        self.assertIn("Kunde inte synka öppningstider", result.output)
        put.assert_called_once_with("/windows", {"windows": []})


def activity(activity_id, name, start_utc):
    return {"id": activity_id, "name": name, "duration": {"start": start_utc}}


class MatchingTests(unittest.TestCase):
    # Måndag 2026-12-07, 17:00 svensk tid = 16:00 UTC
    ENTRY = {"weekday": 1, "name": "Skivstång", "time": "17:00", "location": "Jönköping - City"}
    CITY = "Jönköping - City"

    def test_similar_names_do_not_match(self):
        self.assertTrue(booker.matches_entry(
            activity(1, "SKIVSTÅNG", "2026-12-07T16:00:00Z"), self.ENTRY, self.CITY))
        for name in ["Skivstångintervall", "Multifys Skivstång"]:
            self.assertFalse(booker.matches_entry(
                activity(2, name, "2026-12-07T16:00:00Z"), self.ENTRY, self.CITY), name)

    def test_time_must_be_within_15_minutes(self):
        self.assertTrue(booker.matches_entry(
            activity(1, "Skivstång", "2026-12-07T16:15:00Z"), self.ENTRY, self.CITY))
        self.assertFalse(booker.matches_entry(
            activity(1, "Skivstång", "2026-12-07T16:30:00Z"), self.ENTRY, self.CITY))

    def test_other_location_does_not_match(self):
        self.assertFalse(booker.matches_entry(
            activity(1, "Skivstång", "2026-12-07T16:00:00Z"), self.ENTRY, "Jönköping - Skeppsbron"))

    def test_one_entry_picks_only_the_closest_class(self):
        activities = [
            (activity(1, "Skivstång", "2026-12-07T16:10:00Z"), self.CITY),
            (activity(2, "Skivstång", "2026-12-07T16:00:00Z"), self.CITY),
            (activity(3, "Skivstångintervall", "2026-12-07T16:00:00Z"), self.CITY),
        ]
        best, _ = booker.best_match(self.ENTRY, activities)
        self.assertEqual(best["id"], 2)
        self.assertIsNone(booker.best_match({**self.ENTRY, "weekday": 2}, activities))
