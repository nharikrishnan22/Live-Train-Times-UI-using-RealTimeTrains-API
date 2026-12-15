import unittest
from unittest.mock import call, patch

import app

URL = "https://example.test/data"


class RttGetTests(unittest.TestCase):
    def run_get(self, responses):
        """rtt_get(URL) with _rtt_request returning (or raising) each of
        responses in turn. Returns (result or exception, token calls, request calls)."""
        with patch.object(app, "get_access_token", side_effect=lambda force_refresh=False:
                          "new" if force_refresh else "old") as token, \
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
        self.assertEqual(tokens, [call(), call(force_refresh=True)])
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


if __name__ == "__main__":
    unittest.main()
