import unittest
from unittest.mock import call, patch

import app

URL = "https://example.test/data"


class RttGetTests(unittest.TestCase):
    def run_get(self, responses):
        """rtt_get(URL) with _rtt_request returning (or raising) each of
        responses in turn. Returns (result or exception, token calls, request calls)."""
        with patch.object(app, "get_access_token", side_effect=lambda expired=None:
                          "new" if expired else "old") as token, \
                patch.object(app, "_rtt_request", side_effect=responses) as request:
            try:
                result = app.rtt_get(URL, "test")
            except Exception as exc:  # returned so each test can check it
                result = exc
        return result, token.call_args_list, request.call_args_list

    def test_good_response_uses_cached_token_once(self):
        result, tokens, requests = self.run_get([{"ok": True}])
        self.assertEqual(result, {"ok": True})
        self.assertEqual(tokens, [call()])
        self.assertEqual(requests, [call(URL, "old")])

    def test_http_401_refreshes_token_and_retries(self):
        result, tokens, requests = self.run_get([app.RttTokenExpiredError("401"), {"ok": True}])
        self.assertEqual(result, {"ok": True})
        self.assertEqual(tokens, [call(), call(expired="old")])
        self.assertEqual(requests, [call(URL, "old"), call(URL, "new")])

    def test_second_401_is_not_retried_again(self):
        second = app.RttTokenExpiredError("401 again")
        result, _, requests = self.run_get([app.RttTokenExpiredError("401"), second])
        self.assertIs(result, second)
        self.assertEqual(len(requests), 2)

    def test_error_body_raises_without_refreshing(self):
        result, tokens, requests = self.run_get([{"error": "Something broke"}])
        self.assertEqual(str(result), "RTT test error: Something broke")
        self.assertEqual(tokens, [call()])
        self.assertEqual(len(requests), 1)

    def test_rate_limit_is_not_retried(self):
        limited = app.RttRateLimitedError("429", 30)
        result, _, requests = self.run_get([limited])
        self.assertIs(result, limited)
        self.assertEqual(len(requests), 1)


class AccessTokenTests(unittest.TestCase):
    """get_access_token(): when a new token is fetched."""

    def setUp(self):
        app._access_token = None
        app._access_token_renew_at = None
        self.fetched = 0
        self.lifetime = 30 * 60
        self.now = 1000.0

    tearDown = setUp

    def fetch(self):
        self.fetched += 1
        return f"token{self.fetched}", self.lifetime

    def get(self, **kwargs):
        with patch.object(app, "fetch_access_token", side_effect=self.fetch), \
                patch.object(app.time, "monotonic", return_value=self.now):
            return app.get_access_token(**kwargs)

    def test_token_is_reused_until_shortly_before_valid_until(self):
        self.assertEqual(self.get(), "token1")
        self.now += self.lifetime - app.TOKEN_RENEW_SECONDS - 1
        self.assertEqual(self.get(), "token1")
        self.now += 1
        self.assertEqual(self.get(), "token2")

    def test_short_lived_token_is_kept_for_half_its_life(self):
        self.lifetime = 40
        self.get()
        self.now += 19
        self.assertEqual(self.get(), "token1")
        self.now += 1
        self.assertEqual(self.get(), "token2")

    def test_no_valid_until_keeps_token_until_rejected(self):
        self.lifetime = None
        self.get()
        self.now += 24 * 60 * 60
        self.assertEqual(self.get(), "token1")
        self.assertEqual(self.get(expired="token1"), "token2")

    def test_rejected_token_is_replaced_only_once(self):
        # Several requests were rejected with token1 at once: the first one
        # to ask gets a new token, the rest are given that same one.
        self.get()
        self.assertEqual(self.get(expired="token1"), "token2")
        self.assertEqual(self.get(expired="token1"), "token2")
        self.assertEqual(self.fetched, 2)


class TokenSecondsLeftTests(unittest.TestCase):
    NOW = app.datetime(2026, 12, 20, 21, 16, 2, tzinfo=app.timezone.utc)

    def test_utc_valid_until(self):
        self.assertEqual(app.token_seconds_left("2026-12-20T21:46:02+00:00", now=self.NOW), 1800)
        self.assertEqual(app.token_seconds_left("2026-12-20T21:46:02Z", now=self.NOW), 1800)

    def test_missing_bad_or_past_is_none(self):
        for value in (None, "", "soon", "2026-12-20T21:00:00+00:00"):
            self.assertIsNone(app.token_seconds_left(value, now=self.NOW), value)


class FetchAccessTokenTests(unittest.TestCase):
    def test_gets_token_and_valid_until(self):
        payload = {"token": "abc", "entitlements": [], "validUntil": "2099-01-01T00:00:00+00:00"}
        with patch.object(app, "RTT_TOKEN", "refresh"), \
                patch.object(app, "_rtt_request", return_value=payload) as request:
            token, seconds_left = app.fetch_access_token()
        self.assertEqual(token, "abc")
        self.assertGreater(seconds_left, 0)
        request.assert_called_once_with(app.RTT_ACCESS_TOKEN_URL, "refresh")


if __name__ == "__main__":
    unittest.main()
