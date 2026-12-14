import unittest
from unittest.mock import patch

import app

STOPS = [{"description": "Cambridge", "shortCode": "CBG", "uniqueIdentity": "gb-nr:CBG"}]


class GetStopsTests(unittest.TestCase):
    def setUp(self):
        app._stops_cache = None
        app._stops_retry_at = 0.0

    tearDown = setUp

    def test_first_failure_is_retried_after_backoff(self):
        with patch.object(app, "fetch_stops_from_api", side_effect=RuntimeError("down")) as fetch, \
                patch.object(app.time, "monotonic", return_value=1000.0):
            self.assertEqual(app.get_stops(), [])
            # Within the backoff: no new request.
            self.assertEqual(app.get_stops(), [])
            self.assertEqual(fetch.call_count, 1)

        with patch.object(app, "fetch_stops_from_api", return_value=STOPS), \
                patch.object(app.time, "monotonic", return_value=1000.0 + app.STOPS_RETRY_SECONDS):
            self.assertEqual(app.get_stops(), STOPS)

    def test_empty_list_is_not_cached(self):
        with patch.object(app, "fetch_stops_from_api", return_value=[]), \
                patch.object(app.time, "monotonic", return_value=1000.0):
            self.assertEqual(app.get_stops(), [])
        self.assertIsNone(app._stops_cache)

    def test_good_list_is_kept_for_a_day_then_refetched(self):
        newer = STOPS + [{"description": "Ely", "shortCode": "ELY", "uniqueIdentity": "gb-nr:ELY"}]
        with patch.object(app, "fetch_stops_from_api", return_value=STOPS), \
                patch.object(app.time, "monotonic", return_value=1000.0):
            app.get_stops()

        with patch.object(app, "fetch_stops_from_api", return_value=newer) as fetch:
            with patch.object(app.time, "monotonic", return_value=1000.0 + app.STOPS_MAX_AGE_SECONDS - 1):
                self.assertEqual(app.get_stops(), STOPS)
            fetch.assert_not_called()
            with patch.object(app.time, "monotonic", return_value=1000.0 + app.STOPS_MAX_AGE_SECONDS):
                self.assertEqual(app.get_stops(), newer)

    def test_failed_daily_refetch_keeps_old_list_and_retries_soon(self):
        app._stops_cache = STOPS
        with patch.object(app, "fetch_stops_from_api", side_effect=RuntimeError("down")), \
                patch.object(app.time, "monotonic", return_value=5000.0):
            self.assertEqual(app.get_stops(), STOPS)
        self.assertEqual(app._stops_retry_at, 5000.0 + app.STOPS_RETRY_SECONDS)

    def test_failed_refresh_keeps_last_good_list(self):
        app._stops_cache = STOPS
        with patch.object(app, "fetch_stops_from_api", side_effect=RuntimeError("down")):
            self.assertEqual(app.get_stops(force_refresh=True), STOPS)

    def test_rtt_error_body_raises(self):
        with patch.object(app, "get_access_token", return_value="t"), \
                patch.object(app, "_rtt_request", return_value={"error": "Something broke"}):
            with self.assertRaises(RuntimeError):
                app.fetch_stops_from_api()


if __name__ == "__main__":
    unittest.main()
