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
        # Kept as long as any panel could still use them (FAR_STOPS_CACHE_SECONDS).
        with patch.object(app, "rtt_get", return_value=PAYLOAD):
            with patch.object(app.time, "monotonic", return_value=1000.0):
                app.fetch_service("gb-nr:OLD:2026-12-15")
            with patch.object(app.time, "monotonic", return_value=1000.0 + app.SERVICE_CACHE_SECONDS):
                app.fetch_service(UID)
            self.assertEqual(sorted(app._service_cache), sorted(["gb-nr:OLD:2026-12-15", UID]))
            with patch.object(app.time, "monotonic", return_value=1000.0 + app.FAR_STOPS_CACHE_SECONDS):
                app.fetch_service("gb-nr:NEW:2026-12-15")
        self.assertNotIn("gb-nr:OLD:2026-12-15", app._service_cache)

    def test_older_answer_allowed_when_asked(self):
        with patch.object(app, "rtt_get", return_value=PAYLOAD) as rtt:
            with patch.object(app.time, "monotonic", return_value=1000.0):
                app.fetch_service(UID)
            with patch.object(app.time, "monotonic", return_value=1000.0 + 200):
                app.fetch_service(UID, app.FAR_STOPS_CACHE_SECONDS)
                self.assertEqual(rtt.call_count, 1)
                app.fetch_service(UID)  # the usual age, as the board's checks use
                self.assertEqual(rtt.call_count, 2)


class FarStopsTests(unittest.TestCase):
    NOW = datetime(2026, 12, 15, 18, 0)

    def seconds(self, minutes, delay=0):
        train = {"_scheduled_dt": self.NOW + app.timedelta(minutes=minutes), "_delay_minutes": delay}
        with patch.object(app, "_board_now", return_value=self.NOW):
            return app.stops_cache_seconds(train)

    def test_far_off_trains_keep_their_stops_longer(self):
        self.assertEqual(self.seconds(30), app.FAR_STOPS_CACHE_SECONDS)
        self.assertEqual(self.seconds(29), app.SERVICE_CACHE_SECONDS)
        self.assertEqual(self.seconds(35, delay=-6), app.SERVICE_CACHE_SECONDS)
        self.assertEqual(self.seconds(-5), app.SERVICE_CACHE_SECONDS)

    def test_train_not_on_a_live_board_uses_the_usual_age(self):
        self.assertEqual(app.stops_cache_seconds(None), app.SERVICE_CACHE_SECONDS)

    def test_panel_asks_with_the_trains_age(self):
        app.boards.clear()
        self.addCleanup(app.boards.clear)
        board = app.get_board({"from": "CBG", "to": "ELY"})
        board.trains = [{"uniqueIdentity": UID, "_scheduled_dt": self.NOW + app.timedelta(minutes=45),
                         "_delay_minutes": 0, "timetableOnly": False}]
        app.calling_points_limiter.hits.clear()
        with patch.object(app, "fetch_calling_points", return_value=[]) as fetch, \
                patch.object(app, "_board_now", return_value=self.NOW):
            response = app.app.test_client().get(f"/api/calling-points/{UID}?from=CBG&to=ELY")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(fetch.call_args.kwargs["max_age"], app.FAR_STOPS_CACHE_SECONDS)


if __name__ == "__main__":
    unittest.main()
