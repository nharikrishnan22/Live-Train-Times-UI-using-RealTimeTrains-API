"""Refreshes timed around departures: quicker when a train is due to leave,
without asking RTT for more overall."""

import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import app
import journeys
import looks

NOW = datetime(2026, 12, 15, 14, 0)
AFTER = looks.AFTER_SECONDS


def train(due_seconds, **extra):
    """A train due to leave this many seconds from now."""
    return {"status": "On time", "_scheduled_dt": NOW + timedelta(seconds=due_seconds), "_delay_minutes": 0, **extra}


class LooksTests(unittest.TestCase):
    def test_after_it_is_due_then_every_minute_and_a_half(self):
        at, found = -600, []
        while len(found) < 4:
            at += looks.seconds_to_next(at)
            found.append(at)
        self.assertEqual(found, [AFTER, AFTER + 90, AFTER + 180, AFTER + 270])

    def test_since_last_agrees_with_next(self):
        self.assertIsNone(looks.seconds_since_last(AFTER - 1))
        for look in (AFTER, AFTER + 90, AFTER + 180):
            self.assertEqual((looks.seconds_since_last(look), looks.seconds_since_last(look + 7)), (0, 7))

    def test_refreshes_are_spaced_to_land_on_the_look(self):
        for usual in (90, 120, 180, 240):
            for look in (1, 60, 91, 135, 200, 1000):
                spacing = looks.next_refresh(usual, look)
                self.assertLessEqual(spacing, usual)
                self.assertAlmostEqual(look / spacing, round(look / spacing))


class BoardTests(unittest.TestCase):
    def seconds(self, *trains, arrivals=False):
        with patch.object(app, "_board_now", return_value=NOW):
            return app.board_refresh_seconds(list(trains), arrivals)

    def test_lands_just_after_a_departure(self):
        self.assertEqual(self.seconds(train(0)), AFTER)
        self.assertEqual(self.seconds(train(90 - AFTER)), 90)
        self.assertEqual(self.seconds(train(150 - AFTER)), 75)

    def test_goes_by_the_live_time(self):
        self.assertEqual(self.seconds(train(-480, _delay_minutes=8)), AFTER)

    def test_never_longer_than_usual(self):
        # So a new cancellation or platform change shows as soon as before.
        for minutes, usual in ((0, 90), (14, 90), (15, 120), (29, 120), (30, 180), (59, 180), (60, 240), (300, 240)):
            self.assertLessEqual(self.seconds(train(minutes * 60)), usual)
            self.assertGreater(self.seconds(train(minutes * 60)), usual * 0.5)

    def test_soonest_of_several(self):
        self.assertEqual(self.seconds(train(1200), train(0), train(400)), AFTER)

    def test_gone_and_cancelled_trains_are_ignored(self):
        self.assertEqual(self.seconds(train(0, status="Cancelled"), train(0, status=app.ARRIVED)), 240)

    def test_bus_is_taken_off_after_its_minute(self):
        self.assertEqual(self.seconds(train(-10, timetableOnly=True)), 51)

    def test_arrivals_boards_arent_timed(self):
        self.assertEqual([self.seconds(train(s), arrivals=True) for s in (0, 150, 1200, 2400, 3600)],
                         [90, 90, 120, 180, 240])


class AffordableTests(unittest.TestCase):
    def refreshes(self, every_minutes, hours=2):
        """How a board refreshes with a train every so often, each leaving on
        time and recorded by the look after it: the times, in seconds."""
        clock = [0.0]
        with patch.object(app.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(app, "_board_now", side_effect=lambda: NOW + timedelta(seconds=clock[0])):
            board, times = app.Board({"from": "YRK", "to": ""}), []
            while clock[0] < hours * 3600:
                times.append(clock[0])
                due = [m * 60 for m in range(every_minutes, 600, every_minutes)]
                coming = [train(d) for d in due if clock[0] < d + AFTER][:10]
                clock[0] += board.affordable_delay(app.board_refresh_seconds(coming))
        return times

    def test_busy_station_is_capped(self):
        for every in (1, 2, 3, 5):
            with self.subTest(every=every):
                self.assertLessEqual(len(self.refreshes(every)), 2 * 3600 / app.EARN_REFRESH_SECONDS + app.MAX_SAVED_REFRESHES)

    def test_quiet_route_lands_on_departures_without_asking_for_more(self):
        times = self.refreshes(15)
        self.assertLessEqual(len(times), 2 * 3600 / app.REFRESH_SECONDS + 1)
        for due in range(900, 6300, 900):
            self.assertAlmostEqual(min(t for t in times if t >= due + AFTER - 0.01), due + AFTER, delta=1)

    def test_new_board_can_be_quick_straight_away(self):
        with patch.object(app.time, "monotonic", return_value=0.0):
            board = app.Board({"from": "YRK", "to": ""})
            self.assertEqual([board.affordable_delay(35) for _ in range(4)], [35, 35, 35, app.EARN_REFRESH_SECONDS])

    def test_never_too_close_together(self):
        times = self.refreshes(4)
        self.assertGreaterEqual(min(b - a for a, b in zip(times, times[1:])), app.MIN_REFRESH_SECONDS)


class JourneyTests(unittest.TestCase):
    def leg(self, leaves=0, arrives=7200, **extra):
        return {"arrived": False, "cancelled": False, "departed": False, "expected": "On time",
                "depLive": NOW + timedelta(seconds=leaves), "arrLive": NOW + timedelta(seconds=arrives), **extra}

    def test_lands_just_after_the_departure(self):
        self.assertEqual(journeys.leg_refresh_seconds(self.leg(0), NOW), AFTER)
        self.assertEqual(journeys.leg_refresh_seconds(self.leg(150 - AFTER), NOW), 75)

    def test_looked_up_again_at_each_refresh(self):
        # Each one is due when its refresh comes round, and not much before.
        for leaves in (5000, 1500, 600, 100, 0, -40, -AFTER - 200):
            leg, wait = self.leg(leaves), journeys.leg_refresh_seconds(self.leg(leaves), NOW)
            self.assertLessEqual(journeys.leg_max_age(leg, NOW + timedelta(seconds=wait)), wait)

    def test_answer_from_before_it_was_due_is_too_old(self):
        self.assertEqual(journeys.leg_max_age(self.leg(-AFTER), NOW), 0)
        self.assertEqual(journeys.leg_max_age(self.leg(-AFTER - 10), NOW), 10)

    def test_not_timed_once_it_has_left(self):
        for arrives, seconds in ((7200, 300), (1200, 150), (60, 90), (-60, 90)):
            leg = self.leg(-3600, arrives, departed=True)
            self.assertEqual(journeys.leg_refresh_seconds(leg, NOW), seconds)
            self.assertEqual(journeys.leg_max_age(leg, NOW), seconds - 5)

    def test_held_train_isnt_chased(self):
        # Its times move along with the clock, so it's always "just due".
        self.assertEqual(journeys.leg_refresh_seconds(self.leg(0, expected="Delayed"), NOW), 90)


if __name__ == "__main__":
    unittest.main()
