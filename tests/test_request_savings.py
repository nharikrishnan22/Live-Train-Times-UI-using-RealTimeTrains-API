"""Keeping RTT requests down: only the first few trains are checked one by one,
and arrival times come in one query for the whole board."""

import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import app

NOW = datetime(2026, 12, 15, 14, 0)
ROUTE = {"from": "YRK", "to": "LDS"}


def hhmm(minutes):
    return (NOW + timedelta(minutes=minutes)).strftime("%H:%M")


def iso(minutes):
    return (NOW + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S")


def train(n, minutes, **extra):
    """A train leaving York `minutes` from now."""
    return {"id": n, "uniqueIdentity": f"gb-nr:T{n}:2026-12-15", "time": hhmm(minutes), "status": "On time",
            "expected": "On time", "_scheduled_dt": NOW + timedelta(minutes=minutes), "_delay_minutes": 0, **extra}


def arriving(n, minutes, live=None, call_type="ADVERTISED_OPEN", cancelled=False):
    """How RTT lists train n arriving at Leeds."""
    return {"scheduleMetadata": {"uniqueIdentity": f"gb-nr:T{n}:2026-12-15"},
            "temporalData": {"scheduledCallType": call_type, "arrival": {
                "scheduleAdvertised": iso(minutes), "realtimeForecast": iso(minutes if live is None else live),
                "isCancelled": cancelled}}}


class SavingsTestCase(unittest.TestCase):
    def setUp(self):
        self.clear()
        self.addCleanup(self.clear)
        clock = patch.object(app, "_board_now", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)

    def clear(self):
        app._journey_cache.clear()
        app._arrivals_cache.clear()


class TrainsToCheckTests(SavingsTestCase):
    def checked(self, *trains):
        return [t["id"] for t in app.trains_to_check(list(trains))]

    def test_only_trains_leaving_within_the_hour(self):
        self.assertEqual(self.checked(train(1, -5), train(2, 10), train(3, 60), train(4, 61), train(5, 300)),
                         [1, 2, 3])

    def test_goes_by_expected_time(self):
        self.assertEqual(self.checked(train(1, 50, _delay_minutes=15), train(2, 70, _delay_minutes=-15)), [2])

    def test_no_more_than_five(self):
        self.assertEqual(self.checked(*[train(n, n) for n in range(1, 21)]), [1, 2, 3, 4, 5])

    def test_skips_trains_with_nothing_to_find_out(self):
        self.assertEqual(self.checked(train(1, 5, status="Cancelled"), train(2, 6, status=app.ARRIVED),
                                      train(3, 7, timetableOnly=True), train(4, 8)), [4])

    def test_skips_trains_starting_here_or_at_the_platform(self):
        self.assertEqual(self.checked(train(1, 3, atPlatform=True), train(2, 5, _starts_here=True),
                                      train(3, 8)), [3])

    def test_skipped_trains_dont_free_a_place_for_a_later_one(self):
        trains = [train(n, n * 5, _starts_here=True) for n in range(1, 6)] + [train(6, 30)]
        self.assertEqual(self.checked(*trains), [])

    def test_checked_again_once_overdue(self):
        self.assertEqual(self.checked(train(1, -4, atPlatform=True, _overdue=True),
                                      train(2, -4, _starts_here=True, _overdue=True)), [1, 2])


class StartsHereTests(unittest.TestCase):
    def normalize(self, **temporal):
        return app.normalize_service_to_train({"temporalData": temporal}, 1, arriving=False)

    def test_no_arrival_means_it_starts_here(self):
        self.assertTrue(self.normalize(departure={"scheduleAdvertised": iso(5)})["_starts_here"])

    def test_calling_here_on_the_way(self):
        train = self.normalize(arrival={"scheduleAdvertised": iso(4)}, departure={"scheduleAdvertised": iso(5)})
        self.assertFalse(train["_starts_here"])

    def test_never_on_an_arrivals_board(self):
        train = app.normalize_service_to_train(
            {"temporalData": {"arrival": {"scheduleAdvertised": iso(5)}}}, 1, arriving=True)
        self.assertFalse(train["_starts_here"])


class CheckFrequencyTests(SavingsTestCase):
    def test_far_trains_are_checked_less_often(self):
        self.assertEqual(app.check_cache_seconds(train(1, 20)), app.FAR_CHECK_CACHE_SECONDS)
        self.assertEqual(app.check_cache_seconds(train(1, 25, _delay_minutes=-6)), app.JOURNEY_CACHE_SECONDS)
        self.assertEqual(app.check_cache_seconds(train(1, 19)), app.JOURNEY_CACHE_SECONDS)
        self.assertEqual(app.check_cache_seconds(train(1, -3)), app.JOURNEY_CACHE_SECONDS)

    def test_far_check_is_every_fourth_refresh(self):
        self.assertTrue(3 * app.REFRESH_SECONDS < app.FAR_CHECK_CACHE_SECONDS < 4 * app.REFRESH_SECONDS)

    def test_cached_check_reused_by_age(self):
        far, near = train(1, 30), train(2, 5)
        with patch.object(app, "fetch_calling_points", return_value=[]) as fetch:
            for seconds in (0, 200):
                when = NOW + timedelta(seconds=seconds)
                with patch.object(app, "datetime", pinned_now(when)):
                    app.add_journey_arrivals([far, near], "YRK", "LDS")
        # At 200s the far train's check (under 315s old) is reused; the near
        # one's (over 135s) is fetched again.
        self.assertEqual([c.args[0] for c in fetch.call_args_list].count(far["uniqueIdentity"]), 1)
        self.assertEqual([c.args[0] for c in fetch.call_args_list].count(near["uniqueIdentity"]), 2)


def pinned_now(when):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return when if tz is None else when.astimezone(tz)
    return FixedDatetime


class ArrivalTimesTests(SavingsTestCase):
    def fetch(self, *services):
        with patch.object(app, "rtt_get", return_value={"services": list(services)}) as rtt:
            return app.fetch_arrival_times(ROUTE), rtt

    def test_one_query_for_every_train(self):
        times, rtt = self.fetch(arriving(1, 40, live=45), arriving(2, 60))
        self.assertEqual(times["gb-nr:T1:2026-12-15"]["arrival"], "14:45")
        self.assertEqual(times["gb-nr:T1:2026-12-15"]["arrivalScheduled"], "14:40")
        self.assertEqual(times["gb-nr:T2:2026-12-15"]["arrival"], "15:00")
        rtt.assert_called_once()
        self.assertIn("code=LDS", rtt.call_args.args[0])
        self.assertIn("filterFrom=YRK", rtt.call_args.args[0])

    def test_is_cached(self):
        self.fetch(arriving(1, 40))
        _, rtt = self.fetch()
        rtt.assert_not_called()

    def test_cancelled_arrival_is_left_out(self):
        self.assertEqual(self.fetch(arriving(1, 40, cancelled=True))[0], {})

    def board(self, trains, *services, points=(), route=ROUTE, error=None):
        with patch.object(app, "rtt_get", return_value={"services": list(services)}, side_effect=error) as self.rtt, \
             patch.object(app, "fetch_calling_points", return_value=list(points)) as self.lookup:
            return app.with_journey_arrivals(trains, route)

    def test_unchecked_trains_get_an_arrival(self):
        results = self.board([train(n, 50 + n) for n in range(1, 7)], arriving(6, 90, live=95))
        self.assertEqual(results[5]["arrivalSort"], "2026-12-15T15:35")
        self.assertEqual(self.lookup.call_count, 5)

    def test_train_you_cant_get_off_comes_off_the_board(self):
        trains = self.board([train(1, 60), train(2, 70)],
                            arriving(1, 90, call_type="ADVERTISED_PICK_UP"), arriving(2, 95))
        self.assertEqual([t["uniqueIdentity"] for t in trains], ["gb-nr:T2:2026-12-15"])

    def test_no_arrivals_at_all_if_the_query_fails(self):
        # Otherwise the few that were checked would sort ahead of the rest.
        points = [{"station": "York", "time": hhmm(5), "liveTime": hhmm(5), "isCurrent": True, "status": "future"},
                  {"station": "Leeds", "time": hhmm(30), "liveTime": hhmm(30), "isToStation": True,
                   "arrivalTime": hhmm(30), "status": "future"}]
        [result] = self.board([train(1, 5)], points=points, error=RuntimeError("down"))
        self.assertIsNone(result["arrivalSort"])
        app._journey_cache.clear()
        [result] = self.board([train(1, 5)], points=points)
        self.assertEqual(result["arrivalSort"], "2026-12-15T14:30")

    def test_not_fetched_without_a_journey_or_trains(self):
        self.board([train(1, 60)], route={"from": "YRK", "to": ""})
        self.rtt.assert_not_called()
        self.board([train(1, 60)], route={**ROUTE, "arrivals": True})
        self.rtt.assert_not_called()
        self.board([])
        self.rtt.assert_not_called()


if __name__ == "__main__":
    unittest.main()


class BoardRefreshTests(SavingsTestCase):
    def seconds(self, *trains):
        return app.board_refresh_seconds(list(trains), arrivals=True)

    # On an arrivals board: a departures board's are also timed to land just
    # after a train is due to leave (see test_looks.py).
    def test_every_minute_and_a_half_while_a_train_is_close(self):
        self.assertEqual(self.seconds(train(1, 14), train(2, 90)), 90)
        self.assertEqual(self.seconds(train(1, -10)), 90)  # overdue

    def test_train_checks_every_second_refresh(self):
        # Cached past one refresh but not two, at 90s and at 120s.
        for seconds in (app.REFRESH_SECONDS, 120):
            with self.subTest(seconds=seconds):
                self.assertTrue(seconds < app.JOURNEY_CACHE_SECONDS < 2 * seconds)

    def test_every_two_minutes_from_a_quarter_of_an_hour_away(self):
        self.assertEqual(self.seconds(train(1, 15)), 120)
        self.assertEqual(self.seconds(train(1, 29)), 120)

    def test_every_three_minutes_from_half_an_hour_away(self):
        self.assertEqual(self.seconds(train(1, 30)), 180)
        self.assertEqual(self.seconds(train(1, 59)), 180)

    def test_every_four_minutes_from_an_hour_away(self):
        self.assertEqual(self.seconds(train(1, 60), train(2, 120)), 240)
        self.assertEqual(self.seconds(), 240)

    def test_goes_by_expected_time(self):
        self.assertEqual(self.seconds(train(1, 20, _delay_minutes=15)), 180)

    def test_cancelled_and_arrived_trains_dont_count(self):
        self.assertEqual(self.seconds(train(1, 5, status="Cancelled"), train(2, 6, status=app.ARRIVED),
                                      train(3, 70)), 240)

    def test_rate_limit_still_stretches_it(self):
        app._start_rate_limit(300)
        self.addCleanup(setattr, app, "_rate_limited_until", 0.0)
        self.assertGreater(app.next_refresh_delay(False, 240), 299)
        app._rate_limited_until = 0.0
        self.assertEqual(app.next_refresh_delay(False, 240), 240)
