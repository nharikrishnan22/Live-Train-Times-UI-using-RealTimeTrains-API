import unittest
from unittest.mock import patch

import app

STOPS = [
    {"shortCode": "YRK", "description": "York"},
    {"shortCode": "LDS", "description": "Leeds"},
    {"shortCode": "NRW", "description": "Norwich"},
    {"shortCode": "LST", "description": "London Liverpool Street"},
    {"shortCode": "SHF", "description": "Sheffield"},
]


def events(client, name):
    return [msg["args"][0] for msg in client.get_received() if msg["name"] == name]


class RouteBoardTests(unittest.TestCase):
    """Each tab follows its own route; tabs on the same route share a board."""

    def setUp(self):
        app.boards.clear()
        app.viewer_routes.clear()
        app.route_change_limiter.hits.clear()
        self.patches = [
            patch.object(app, "get_stops", return_value=STOPS),
            patch.object(app, "RTT_TOKEN", "token"),
            # Run the first fetch for a new route inline, not on a thread.
            patch.object(app.socketio, "start_background_task", side_effect=lambda fn, *a: fn(*a)),
            patch.object(app, "fetch_and_normalize_trains", side_effect=self.fake_fetch),
            patch.object(app, "with_journey_arrivals", side_effect=lambda trains, route=None: trains),
        ]
        for p in self.patches:
            p.start()
        self.fetches = []

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        app.boards.clear()
        app.viewer_routes.clear()

    def fake_fetch(self, route):
        self.fetches.append((route["from"], route["to"]))
        return [{"id": 1, "destination": f"to {route['to']}"}]

    def connect(self, route=None):
        auth = {"route": route} if route else None
        return app.socketio.test_client(app.app, auth=auth)

    def test_first_visit_has_no_route_and_fetches_nothing(self):
        for auth_route in (None, {"from": "YRK", "to": "ZZZ"}):
            client = self.connect(auth_route)
            received = [m["name"] for m in client.get_received()]
            self.assertEqual(received, ["no_route"], auth_route)
            client.disconnect()
        self.assertEqual(self.fetches, [])
        self.assertEqual(app.boards, {})

    def test_tab_comes_back_to_its_remembered_route(self):
        client = self.connect({"from": "YRK", "to": "LDS"})
        received = client.get_received()
        [route] = [m["args"][0] for m in received if m["name"] == "route_updated"]
        self.assertEqual(route, {"from": "YRK", "to": "LDS", "from_description": "York", "to_description": "Leeds"})
        [update] = [m["args"][0] for m in received if m["name"] == "train_update"]
        self.assertEqual(update["route"], {"from": "YRK", "to": "LDS"})
        self.assertEqual(update["trains"][0]["destination"], "to LDS")
        client.disconnect()

    def test_changing_route_only_changes_that_tab(self):
        me = self.connect({"from": "YRK", "to": "LDS"})
        other = self.connect({"from": "YRK", "to": "LDS"})
        me.get_received(), other.get_received()

        me.emit("set_route", {"from": "NRW", "to": "LST"})
        self.assertEqual(events(me, "route_updated")[0]["from"], "NRW")
        self.assertEqual(events(other, "route_updated"), [])

        # The next refresh of each route reaches only its own viewers.
        app.boards[("YRK", "LDS")].refresh()
        self.assertEqual([u["route"]["to"] for u in events(other, "train_update")], ["LDS"])
        self.assertEqual(events(me, "train_update"), [])
        me.disconnect(), other.disconnect()

    def test_tabs_on_the_same_route_share_one_fetch(self):
        first = self.connect({"from": "YRK", "to": "LDS"})
        second = self.connect({"from": "YRK", "to": "LDS"})
        self.assertEqual(self.fetches, [("YRK", "LDS")])
        # The second tab is sent the departures already loaded.
        self.assertEqual(len(events(second, "train_update")), 1)
        first.disconnect(), second.disconnect()

    def test_unwatched_routes_are_not_refreshed(self):
        client = self.connect({"from": "YRK", "to": "LDS"})
        client.emit("set_route", {"from": "NRW", "to": "LST"})
        due = {b.route["to"] for b in app.boards_due(now=float("inf"))}
        self.assertEqual(due, {"LST"})
        client.disconnect()
        self.assertEqual(app.boards_due(now=float("inf")), [])

    def test_bad_routes_are_refused(self):
        client = self.connect({"from": "YRK", "to": "LDS"})
        client.get_received()
        for bad in ({"from": "YRK"}, {"from": "YRK", "to": "YRK"}, {"from": "YRK", "to": "ZZZ"}, "nonsense"):
            client.emit("set_route", bad)
            self.assertEqual(len(events(client, "route_error")), 1, bad)
        client.disconnect()

    def test_number_of_live_routes_is_capped(self):
        with patch.object(app, "MAX_ACTIVE_ROUTES", 1):
            me = self.connect({"from": "YRK", "to": "LDS"})
            other = self.connect({"from": "YRK", "to": "LDS"})
            other.get_received()
            other.emit("set_route", {"from": "NRW", "to": "LST"})
            [error] = events(other, "route_error")
            self.assertIn("Too many routes", error["message"])
            # Once nobody is left on a route, its slot is free again.
            me.disconnect()
            other.disconnect()
            third = self.connect({"from": "NRW", "to": "LST"})
            self.assertEqual(events(third, "route_updated")[0]["from"], "NRW")
            third.disconnect()

    def test_route_changes_are_rate_limited(self):
        client = self.connect({"from": "YRK", "to": "LDS"})
        with patch.object(app, "route_change_limiter", app.RateLimiter(2, 60)):
            for _ in range(3):
                client.emit("set_route", {"from": "NRW", "to": "LST"})
        errors = events(client, "route_error")
        self.assertEqual(len(errors), 1)
        self.assertIn("Too many route changes", errors[0]["message"])
        client.disconnect()

    def test_failed_refresh_keeps_last_departures(self):
        client = self.connect({"from": "YRK", "to": "LDS"})
        client.get_received()
        board = app.boards[("YRK", "LDS")]
        with patch.object(app, "fetch_and_normalize_trains", side_effect=RuntimeError("down")):
            board.refresh()
        [update] = events(client, "train_update")
        self.assertEqual(update["error"], app.REFRESH_ERROR_MESSAGE)
        self.assertEqual(update["trains"][0]["destination"], "to LDS")
        client.disconnect()


class ProductionConfigTests(unittest.TestCase):
    def test_production_needs_a_real_secret_key(self):
        with patch.object(app, "IS_PRODUCTION", True), \
             patch.dict(app.app.config, {"SECRET_KEY": app.DEV_SECRET_KEY}):
            with self.assertRaises(RuntimeError):
                app.check_production_config()

    def test_health_check_and_security_headers(self):
        response = app.app.test_client().get("/healthz")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")


if __name__ == "__main__":
    unittest.main()
