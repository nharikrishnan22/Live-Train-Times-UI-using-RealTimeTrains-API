"""RTT's /rtt/service answers are shared for SERVICE_CACHE_SECONDS between
the board's arrival lookups and the calling-points panel."""
import unittest
from datetime import datetime
from unittest.mock import patch

import app

UID = "gb-nr:C1:2026-12-15"


def stop(name, code, arrive=None, depart=None):
    temporal = {"scheduledCallType": "ADVERTISED_OPEN"}
    if arrive:
        temporal["arrival"] = {"scheduleAdvertised": f"2026-12-15T{arrive}:00"}
    if depart:
        temporal["departure"] = {"scheduleAdvertised": f"2026-12-15T{depart}:00",
                                 "realtimeForecast": f"2026-12-15T{depart}:00"}
    return {"temporalData": temporal, "location": {"description": name, "shortCodes": [code]}}


PAYLOAD = {"service": {"locations": [
    stop("Cambridge", "CBG", depart="18:05"),
    stop("Ely", "ELY", arrive="18:20", depart="18:22"),
]}}


def pinned_now(when):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return when if tz is None else when.astimezone(tz)
    return FixedDatetime


class ServiceCacheTests(unittest.TestCase):
    def setUp(self):
        app._service_cache.clear()
        app._journey_cache.clear()
        self.addCleanup(app._service_cache.clear)
        self.addCleanup(app._journey_cache.clear)

    def test_arrival_lookup_and_panel_share_one_request(self):
        with patch.object(app, "rtt_get", return_value=PAYLOAD) as rtt:
            app.journey_arrival(UID, "CBG", "ELY")
            points = app.fetch_calling_points(UID, current_short_codes=["CBG"], to_short_codes=["ELY"])
        self.assertEqual(rtt.call_count, 1)
        self.assertEqual([p["station"] for p in points], ["Cambridge", "Ely"])

    def test_fetched_again_once_too_old(self):
        with patch.object(app, "rtt_get", return_value=PAYLOAD) as rtt:
            with patch.object(app.time, "monotonic", return_value=1000.0):
                app.fetch_service(UID)
            with patch.object(app.time, "monotonic", return_value=1000.0 + app.SERVICE_CACHE_SECONDS - 1):
                app.fetch_service(UID)
            self.assertEqual(rtt.call_count, 1)
            with patch.object(app.time, "monotonic", return_value=1000.0 + app.SERVICE_CACHE_SECONDS):
                app.fetch_service(UID)
            self.assertEqual(rtt.call_count, 2)

    def test_failures_are_not_cached(self):
        with patch.object(app, "rtt_get", side_effect=[RuntimeError("down"), PAYLOAD]) as rtt:
            with self.assertRaises(RuntimeError):
                app.fetch_service(UID)
            self.assertEqual(app.fetch_service(UID), PAYLOAD)
        self.assertEqual(rtt.call_count, 2)

    def test_stops_are_worked_out_afresh_from_a_cached_answer(self):
        with patch.object(app, "rtt_get", return_value=PAYLOAD) as rtt:
            with patch.object(app, "datetime", pinned_now(datetime(2026, 12, 15, 18, 0))):
                before = app.fetch_calling_points(UID)
            # Same cached answer, later clock: not recorded leaving, so now held.
            with patch.object(app, "datetime", pinned_now(datetime(2026, 12, 15, 18, 15))):
                after = app.fetch_calling_points(UID)
        self.assertEqual(rtt.call_count, 1)
        self.assertFalse(before[0].get("heldDelayed"))
        self.assertTrue(after[0].get("heldDelayed"))

    def test_old_entries_are_dropped(self):
        with patch.object(app, "rtt_get", return_value=PAYLOAD):
            with patch.object(app.time, "monotonic", return_value=1000.0):
                app.fetch_service("gb-nr:OLD:2026-12-15")
            with patch.object(app.time, "monotonic", return_value=1000.0 + app.SERVICE_CACHE_SECONDS):
                app.fetch_service(UID)
        self.assertEqual(list(app._service_cache), [UID])


if __name__ == "__main__":
    unittest.main()
