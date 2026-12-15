import email.message
import io
import unittest
import urllib.error
from datetime import datetime, timezone
from unittest.mock import patch

import app


def http_429(retry_after=None):
    headers = email.message.Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError(
        "https://example.test", 429, "Too Many Requests", headers,
        io.BytesIO(b'{"error":"Rate limit exceeded"}'),
    )


class RateLimitTests(unittest.TestCase):
    def setUp(self):
        app._rate_limited_until = 0.0
        app._rate_limit_total = 0
        app._service_cache.clear()

    tearDown = setUp

    def test_parse_retry_after_seconds(self):
        self.assertEqual(app.parse_retry_after("42"), 42)
        self.assertEqual(app.parse_retry_after(" 0 "), 1)

    def test_parse_retry_after_http_date(self):
        now = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(
            app.parse_retry_after("Sun, 13 Dec 2026 12:01:30 GMT", now=now), 90
        )

    def test_parse_retry_after_missing_or_bad_uses_default(self):
        self.assertEqual(app.parse_retry_after(None), app.DEFAULT_RETRY_AFTER)
        self.assertEqual(app.parse_retry_after("soon"), app.DEFAULT_RETRY_AFTER)

    def test_429_starts_wait_and_blocks_further_requests(self):
        with patch("urllib.request.urlopen", side_effect=http_429("42")) as urlopen:
            with self.assertRaises(app.RttRateLimitedError) as first:
                app._rtt_request("https://example.test", "token")
            self.assertEqual(first.exception.retry_after, 42)

            with self.assertRaises(app.RttRateLimitedError) as second:
                app._rtt_request("https://example.test", "token")
            # The second call never reaches the network and reports the same wait.
            self.assertEqual(urlopen.call_count, 1)
            self.assertEqual(second.exception.retry_after, 42)
        self.assertGreater(app.rate_limit_remaining(), 40)

    def test_refresh_reports_countdown_to_clients(self):
        board = app.Board({"from": "YRK", "to": "LDS"})
        with patch("urllib.request.urlopen", side_effect=http_429("42")), \
             patch.object(app, "RTT_TOKEN", "token"), \
             patch.object(app, "get_access_token", return_value="token"), \
             patch.object(app.socketio, "emit") as emit:
            self.assertTrue(board.refresh())
        event, payload = emit.call_args.args
        self.assertEqual(emit.call_args.kwargs["to"], "route:YRK>LDS")
        self.assertEqual(event, "train_update")
        self.assertEqual(payload["error"], app.RATE_LIMIT_MESSAGE)
        self.assertEqual(payload["retryTotal"], 42)
        self.assertGreater(payload["retryAfter"], 40)

    def test_next_refresh_waits_out_retry_after(self):
        app._start_rate_limit(90)
        self.assertGreater(app.next_refresh_delay(True), 89)
        app._rate_limited_until = 0.0
        self.assertEqual(app.next_refresh_delay(False), app.REFRESH_SECONDS)
        app._start_rate_limit(5)
        # A limit tripped by a per-train lookup never shortens the usual interval.
        self.assertEqual(app.next_refresh_delay(False), app.REFRESH_SECONDS)

    def test_calling_points_429_tells_page_how_long_to_wait(self):
        app._start_rate_limit(2.2)
        # Already holding a token, so the test doesn't depend on RTT_TOKEN being set.
        with patch.object(app, "get_access_token", return_value="token"):
            response = app.app.test_client().get("/api/calling-points/gb-nr:A1:2026-12-13")
        self.assertEqual(response.status_code, 429)
        # Rounded up, so the page never reaches zero before RTT is ready.
        self.assertEqual(response.headers["Retry-After"], "3")
        self.assertEqual(response.get_json(), {"error": "Too many requests", "retryAfter": 3})

    def test_calling_points_rejects_malformed_ids(self):
        # Never pasted into the RTT URL, so it can't add its own parameters.
        response = app.app.test_client().get("/api/calling-points/gb-nr:A1:2026-12-13&x=1")
        self.assertEqual(response.status_code, 400)

    def test_one_visitor_cant_flood_calling_points(self):
        limiter = app.RateLimiter(2, 60)
        with patch.object(app, "calling_points_limiter", limiter), \
             patch.object(app, "fetch_calling_points", return_value=[]):
            client = app.app.test_client()
            codes = [client.get("/api/calling-points/gb-nr:A1:2026-12-13").status_code for _ in range(3)]
        self.assertEqual(codes, [200, 200, 429])


if __name__ == "__main__":
    unittest.main()
