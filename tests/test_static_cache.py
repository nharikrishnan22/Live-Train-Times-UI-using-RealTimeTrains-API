import unittest

import app


class StaticCacheTests(unittest.TestCase):
    def setUp(self):
        self.client = app.app.test_client()

    def get(self, path):
        response = self.client.get(path)
        self.addCleanup(response.close)
        return response

    def test_operator_logos_are_cached_for_a_day(self):
        response = self.get("/static/operators/GR.svg")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.cache_control.max_age, app.LOGO_MAX_AGE_SECONDS)

    def test_scripts_and_styles_are_checked_with_the_server_each_time(self):
        for path in ("/static/app.js", "/static/pip.js", "/static/style.css"):
            with self.subTest(path=path):
                response = self.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIsNone(response.cache_control.max_age)


if __name__ == "__main__":
    unittest.main()
