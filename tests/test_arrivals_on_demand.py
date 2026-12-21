"""Arrival times at the "to" station are only fetched while a tab watching
the board uses them: sorting by "Arriving first", or watching a train (for
the alert about a faster one)."""
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import app

STOPS = [{"shortCode": "YRK", "description": "York"}, {"shortCode": "LDS", "description": "Leeds"},
         {"shortCode": "NRW", "description": "Norwich"}]
NOW = datetime(2026, 12, 21, 14, 0)


def train(n, minutes, **extra):
    return {"id": n, "uniqueIdentity": f"gb-nr:T{n}:2026-12-21", "status": "On time", "expected": "On time",
            "_scheduled_dt": NOW + timedelta(minutes=minutes), "_delay_minutes": 0, **extra}


class WithJourneyArrivalsTests(unittest.TestCase):
    def setUp(self):
        app._journey_cache.clear()
        app._arrivals_cache.clear()
        clock = patch.object(app, "_board_now", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)

    def run_board(self, want, times=None):
        info = {"arrival": "14:30", "arrivalScheduled": "14:30", "stopsBetween": 0}
        trains = [train(1, 5), train(2, 15), train(3, 90), train(4, 100)]
        with patch.object(app, "fetch_arrival_times", return_value=times or {}) as arrivals, \
                patch.object(app, "journey_arrival", return_value=info) as check:
            trains = app.with_journey_arrivals(trains, {"from": "YRK", "to": "LDS"}, want_arrivals=want)
        return trains, arrivals, check

    def test_only_for_trains_you_cant_get_off_when_nothing_uses_them(self):
        times = {"gb-nr:T3:2026-12-21": {"cantAlight": True},
                 "gb-nr:T4:2026-12-21": {"arrival": "15:45", "arrivalScheduled": "15:45", "stopsBetween": None}}
        trains, arrivals, check = self.run_board(False, times)
        # Asked for far less often, as that hardly changes on the day.
        self.assertEqual(arrivals.call_args.args[1], app.CANT_ALIGHT_SECONDS)
        self.assertEqual([t["id"] for t in trains], [1, 2, 3])  # train 3 comes off
        self.assertEqual([t["arrivalSort"] for t in trains], [None, None, None])
        # The checks still run, for trains held up the line or already gone.
        self.assertEqual(check.call_count, 2)

    def test_fetched_as_usual_when_used(self):
        trains, arrivals, _ = self.run_board(True)
        self.assertIsNone(arrivals.call_args.args[1])
        self.assertTrue(all(t["arrivalSort"] for t in trains[:2]))

    def test_slow_query_reuses_a_recent_full_one(self):
        services = {"services": [{"scheduleMetadata": {"uniqueIdentity": "gb-nr:T1:2026-12-21"},
                                  "temporalData": {"arrival": {"scheduleAdvertised": "2026-12-21T14:30:00"}}}]}
        route = {"from": "YRK", "to": "LDS"}
        with patch.object(app, "rtt_get", return_value=services) as rtt:
            with patch.object(app.time, "monotonic", return_value=1000.0):
                app.fetch_arrival_times(route)
            with patch.object(app.time, "monotonic", return_value=1000.0 + app.JOURNEY_CACHE_SECONDS + 1):
                app.fetch_arrival_times(route, app.CANT_ALIGHT_SECONDS)
            self.assertEqual(rtt.call_count, 1)
            with patch.object(app.time, "monotonic", return_value=1000.0 + app.CANT_ALIGHT_SECONDS):
                app.fetch_arrival_times(route, app.CANT_ALIGHT_SECONDS)
            self.assertEqual(rtt.call_count, 2)


class NeedsArrivalsTests(unittest.TestCase):
    def setUp(self):
        app.boards.clear()
        app.viewer_routes.clear()
        app.arrivals_wanted.clear()
        app.route_change_limiter.hits.clear()
        app.arrivals_limiter.hits.clear()
        self.trains = [{"id": 1, "destination": "Leeds", "arrivalSort": None}]
        self.wants = []
        patches = [
            patch.object(app, "get_stops", return_value=STOPS),
            patch.object(app, "RTT_TOKEN", "token"),
            patch.object(app, "start_background_thread"),
            patch.object(app.socketio, "start_background_task", side_effect=lambda fn, *a: fn(*a)),
            patch.object(app, "fetch_and_normalize_trains", side_effect=lambda route: [dict(t) for t in self.trains]),
            patch.object(app, "with_journey_arrivals", side_effect=self.fake_arrivals),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(app.boards.clear)
        self.addCleanup(app.viewer_routes.clear)
        self.addCleanup(app.arrivals_wanted.clear)

    def fake_arrivals(self, trains, route, want_arrivals=True):
        self.wants.append(want_arrivals)
        return trains

    def connect(self, route={"from": "YRK", "to": "LDS"}):
        return app.socketio.test_client(app.app, auth={"route": route})

    def board(self, key=("YRK", "LDS")):
        return app.boards[key]

    def test_first_refresh_skips_them_when_nothing_uses_them(self):
        client = self.connect()
        self.assertEqual(self.wants, [False])
        self.assertFalse(self.board().needs_arrivals())
        client.disconnect()

    def test_asking_refreshes_at_once_when_the_board_has_none(self):
        client = self.connect()
        self.board().next_refresh = 10 ** 9
        client.emit("needs_arrivals", {"on": True})
        self.assertTrue(self.board().needs_arrivals())
        self.assertEqual(self.board().next_refresh, 0.0)
        self.board().refresh()
        self.assertEqual(self.wants, [False, True])
        # Asked for once, so the refresh after that goes at the usual time.
        self.assertGreater(self.board().next_refresh, 0.0)
        client.disconnect()

    def test_no_extra_refresh_when_the_board_has_them(self):
        self.trains[0]["arrivalSort"] = "2026-12-21T14:30"
        client = self.connect()
        self.board().next_refresh = 10 ** 9
        client.emit("needs_arrivals", {"on": True})
        self.assertEqual(self.board().next_refresh, 10 ** 9)
        self.assertTrue(self.board().needs_arrivals())
        client.disconnect()

    def test_asked_during_a_refresh_refreshes_again_after_it(self):
        client = self.connect()
        board = self.board()
        board.refresh_started = app.time.monotonic()  # a refresh is running
        client.emit("needs_arrivals", {"on": True})
        self.assertTrue(board.arrivals_asked)
        board.refresh_started = None
        board.arrivals_asked = True  # it was asked after this refresh decided

        def ask_mid_refresh(trains, route, want_arrivals=True):
            board.arrivals_asked = True
            return trains
        with patch.object(app, "with_journey_arrivals", side_effect=ask_mid_refresh):
            board.refresh()
        self.assertEqual(board.next_refresh, 0.0)
        self.assertFalse(board.arrivals_asked)
        client.disconnect()

    def test_failed_refresh_is_retried_at_once_only_once(self):
        client = self.connect()
        board = self.board()
        board.arrivals_asked = True
        with patch.object(app, "fetch_and_normalize_trains", side_effect=RuntimeError("down")):
            board.refresh()
            self.assertEqual(board.next_refresh, 0.0)
            board.refresh()
            self.assertGreater(board.next_refresh, 0.0)
        client.disconnect()

    def test_turning_off_disconnecting_or_changing_route_forgets_it(self):
        client = self.connect()
        client.emit("needs_arrivals", {"on": True})
        client.emit("needs_arrivals", {"on": False})
        self.assertFalse(self.board().needs_arrivals())

        client.emit("needs_arrivals", {"on": True})
        client.emit("set_route", {"from": "YRK", "to": "NRW"})
        self.assertFalse(self.board(("YRK", "NRW")).needs_arrivals())

        client.emit("needs_arrivals", {"on": True})
        client.disconnect()
        self.assertEqual(app.arrivals_wanted, set())

    def test_one_tab_needing_them_is_enough(self):
        me, other = self.connect(), self.connect()
        other.emit("needs_arrivals", {"on": True})
        self.assertTrue(self.board().needs_arrivals())
        me.disconnect(), other.disconnect()

    def test_ignored_without_a_to_station_or_on_an_arrivals_board(self):
        for route in ({"from": "YRK", "to": ""}, {"from": "", "to": "LDS", "arrivals": True}):
            with self.subTest(route=route):
                client = self.connect(route)
                board = next(iter(app.boards.values()))
                board.next_refresh = 10 ** 9
                client.emit("needs_arrivals", {"on": True})
                self.assertEqual(board.next_refresh, 10 ** 9)
                client.disconnect()
                app.boards.clear()

    def test_forced_refreshes_are_limited(self):
        client = self.connect()
        forced = 0
        for _ in range(20):
            self.board().next_refresh = 10 ** 9
            client.emit("needs_arrivals", {"on": True})
            forced += self.board().next_refresh == 0.0
        self.assertEqual(forced, 6)
        client.disconnect()


if __name__ == "__main__":
    unittest.main()
