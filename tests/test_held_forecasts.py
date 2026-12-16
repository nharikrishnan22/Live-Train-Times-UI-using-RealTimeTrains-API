import unittest
from datetime import datetime

from app import (_held_up_the_line, is_still_on_board, mark_overdue, mark_passed_without_report,
                 push_back_held_forecasts)


def stop(station, time, live=None, status="future", at_platform=False,
         arrival=None, arrival_live=None, **extra):
    return {"station": station, "time": time, "liveTime": live, "expected": live or "On time",
            "status": status, "atPlatform": at_platform, "hasArrived": False,
            "arrivalTime": arrival, "arrivalLiveTime": arrival_live, "arrivalCancelled": False,
            **extra}


def at(hhmm, day=13):
    hour, minute = map(int, hhmm.split(":"))
    return datetime(2026, 12, day, hour, minute, 30)


class HeldForecastTests(unittest.TestCase):
    def held_at_york(self):
        return [
            stop("Newcastle", "14:00", "14:00", status="departed"),
            stop("York", "15:00", "15:00", at_platform=True),
            stop("Leeds", "15:25", "15:27", arrival="15:23", arrival_live="15:25"),
            stop("Manchester Piccadilly", "16:20", arrival="16:15"),
        ]

    def test_stops_ahead_move_back_to_earliest_possible(self):
        points = push_back_held_forecasts(self.held_at_york(), at("15:10"))
        leeds, manchester = points[2], points[3]
        # 10 minutes late leaving York, so Leeds is 15:25 + 10 at the earliest.
        self.assertEqual((leeds["liveTime"], leeds["expected"], leeds["arrivalLiveTime"]),
                         ("15:35", "15:35", "15:33"))
        self.assertEqual((manchester["liveTime"], manchester["arrivalLiveTime"]), ("16:30", "16:25"))

    def test_keeps_moving_while_train_stays(self):
        points = push_back_held_forecasts(self.held_at_york(), at("15:40"))
        self.assertEqual(points[2]["liveTime"], "16:05")

    def test_nothing_changes_before_train_is_overdue(self):
        points = push_back_held_forecasts(self.held_at_york(), at("15:00"))
        self.assertEqual(points, self.held_at_york())

    def test_later_rtt_forecast_is_kept(self):
        points = self.held_at_york()
        points[2]["liveTime"] = "15:50"
        push_back_held_forecasts(points, at("15:10"))
        self.assertEqual(points[2]["liveTime"], "15:50")

    def test_standing_stop_and_every_stop_ahead_read_delayed(self):
        points = push_back_held_forecasts(self.held_at_york(), at("15:10"))
        self.assertEqual([p.get("heldDelayed", False) for p in points], [False, True, True, True])
        # Where it's standing keeps RTT's time; the panel shows "Delayed".
        self.assertEqual(points[1]["liveTime"], "15:00")

    def test_grace_period_before_counting_as_held(self):
        # Due 15:00: at 15:05 RTT may just not have heard it left yet.
        points = push_back_held_forecasts(self.held_at_york(), at("15:05"))
        self.assertEqual(points, self.held_at_york())
        points = push_back_held_forecasts(self.held_at_york(), at("15:06"))
        self.assertTrue(points[1]["heldDelayed"])
        self.assertEqual(points[2]["liveTime"], "15:31")

    def test_shorter_grace_period_at_the_board_station(self):
        def at_board_station(hhmm):
            points = self.held_at_york()
            points[1]["isCurrent"] = True
            return push_back_held_forecasts(points, at(hhmm))[1].get("heldDelayed", False)
        self.assertFalse(at_board_station("15:02"))
        self.assertTrue(at_board_station("15:03"))

    def test_held_up_the_line_still_judged_on_rtt_forecast(self):
        # Boarding at Leeds; held at York. The board's own held check must
        # still see York's RTT time (15:00), not the moved-up 15:10.
        points = push_back_held_forecasts(self.held_at_york(), at("15:10"))
        self.assertEqual(_held_up_the_line(points, 2),
                         {"index": 1, "station": "York", "standing": True, "time": "15:00", "liveTime": "15:00",
                          "atBoardStation": False, "boardStationDue": None})

    def test_moving_train_keeps_rtt_times(self):
        points = self.held_at_york()
        points[1].update(status="departed", atPlatform=False)
        push_back_held_forecasts(points, at("15:10"))
        self.assertEqual(points[2]["liveTime"], "15:27")

    def test_cancelled_stops_are_skipped(self):
        points = self.held_at_york()
        points[2].update(status="cancelled", liveTime=None, arrivalCancelled=True)
        push_back_held_forecasts(points, at("15:10"))
        self.assertIsNone(points[2]["liveTime"])
        self.assertEqual(points[2]["arrivalLiveTime"], "15:25")
        self.assertNotIn("heldDelayed", points[2])

    def test_across_midnight(self):
        points = [
            stop("Peterborough", "23:55", "23:55", at_platform=True),
            stop("Stevenage", "00:10", arrival="00:08"),
        ]
        push_back_held_forecasts(points, at("00:05", day=14))
        self.assertTrue(points[1]["heldDelayed"])
        self.assertEqual((points[1]["liveTime"], points[1]["arrivalLiveTime"]), ("00:20", "00:18"))


class BoardGraceTests(unittest.TestCase):
    def train(self, at_platform=True):
        return {"atPlatform": at_platform, "status": "On time", "expected": "On time",
                "_scheduled_dt": datetime(2026, 12, 13, 15, 0), "_delay_minutes": 0}

    def test_card_waits_out_grace_period_before_delayed(self):
        self.assertEqual(mark_overdue(self.train(), datetime(2026, 12, 13, 15, 2, 59))["status"], "On time")
        self.assertEqual(mark_overdue(self.train(), datetime(2026, 12, 13, 15, 3))["status"], "Delayed")

    def test_unrecorded_train_stays_on_the_board(self):
        # Not recorded leaving, at the platform or not: it stays however late
        # (until RTT records it leaving or it drops out of the lookback).
        self.assertTrue(is_still_on_board(self.train(), datetime(2026, 12, 13, 15, 30)))
        self.assertTrue(is_still_on_board(self.train(at_platform=False), datetime(2026, 12, 13, 15, 30)))

    def test_cancelled_train_stays_thirty_minutes_after_its_time(self):
        train = {**self.train(at_platform=False), "status": "Cancelled", "expected": "Cancelled"}
        for timetable_only in (False, True):  # a cancelled bus is no different
            train["timetableOnly"] = timetable_only
            self.assertTrue(is_still_on_board(train, datetime(2026, 12, 13, 15, 30, 59)))
            self.assertFalse(is_still_on_board(train, datetime(2026, 12, 13, 15, 31)))

    def test_unrecorded_train_reads_delayed_after_the_same_grace_period(self):
        train = self.train(at_platform=False)
        self.assertEqual(mark_overdue(dict(train), datetime(2026, 12, 13, 15, 2, 59))["status"], "On time")
        marked = mark_overdue(dict(train), datetime(2026, 12, 13, 15, 3))
        self.assertEqual((marked["status"], marked["expected"]), ("Delayed", "Delayed"))

    def test_cancelled_train_is_not_marked_delayed(self):
        train = {**self.train(at_platform=False), "status": "Cancelled", "expected": "Cancelled"}
        self.assertEqual(mark_overdue(train, datetime(2026, 12, 13, 15, 30))["status"], "Cancelled")


class UnrecordedTrainTests(unittest.TestCase):
    """GW W79342 on 2026-12-14, Newbury 14:12 -> Reading 14:40: RTT had no
    recorded time anywhere and forecasts equal to the timetable."""

    def no_reports(self):
        return [
            stop("Newbury", "14:12", "14:12"),
            stop("Theale", "14:30", "14:30", arrival="14:29", arrival_live="14:29"),
            stop("Reading West", "14:37", "14:37", arrival="14:37", arrival_live="14:37"),
            stop("Reading", "—", "14:40", arrival="14:40", arrival_live="14:40"),
        ]

    def test_no_reports_at_all_reads_delayed_from_the_first_stop(self):
        points = push_back_held_forecasts(self.no_reports(), at("14:40"))
        self.assertEqual([p.get("heldDelayed", False) for p in points], [True, True, True, True])
        # Still at Newbury as far as anyone knows: Reading is 28 minutes away.
        self.assertEqual(points[3]["arrivalLiveTime"], "15:08")

    def test_last_recorded_stop_then_nothing(self):
        points = self.no_reports()
        points[0].update(status="departed", actual="14:12")
        points[1].update(status="departed", actual="14:30", hasArrived=True)
        push_back_held_forecasts(points, at("14:43"))
        self.assertEqual([p.get("heldDelayed", False) for p in points], [False, False, True, True])
        # Due at Reading West 14:37, so Reading's 3 minutes on from now.
        self.assertEqual(points[2]["arrivalLiveTime"], "14:43")
        self.assertEqual(points[3]["arrivalLiveTime"], "14:46")

    def test_grace_period_before_next_stop_counts_as_overdue(self):
        points = self.no_reports()
        points[0].update(status="departed", actual="14:12")
        points[1].update(status="departed", actual="14:30", hasArrived=True)
        # Due at Reading West 14:37: not overdue until 14:43.
        self.assertEqual(push_back_held_forecasts([dict(p) for p in points], at("14:42")), points)
        self.assertTrue(push_back_held_forecasts([dict(p) for p in points], at("14:43"))[2]["heldDelayed"])

    def test_on_its_way_and_not_yet_due_keeps_rtt_times(self):
        points = self.no_reports()
        points[0].update(status="departed", actual="14:12")
        self.assertEqual(push_back_held_forecasts([dict(p) for p in points], at("14:20")), points)

    def test_fully_recorded_journey_is_untouched(self):
        points = self.no_reports()
        for p in points:
            p.update(status="departed", hasArrived=True)
        self.assertEqual(push_back_held_forecasts([dict(p) for p in points], at("14:50")), points)


class MissedAtTheStopBeforeTests(unittest.TestCase):
    """Boarding at Wroxham, with nothing recorded at Salhouse just before."""

    def points(self, wroxham="10:05"):
        return [
            stop("Norwich", "09:50", "09:50", status="departed"),
            stop("Salhouse", "10:00", "10:00", arrival="10:00", arrival_live="10:00"),
            stop("Wroxham", wroxham, wroxham, arrival=wroxham, arrival_live=wroxham, isCurrent=True),
            stop("Worstead", "10:12", "10:12", arrival="10:12", arrival_live="10:12"),
        ]

    def delayed(self, points, hhmm):
        return [p.get("heldDelayed", False) for p in push_back_held_forecasts(points, at(hhmm))]

    def test_waits_five_minutes_at_the_earlier_stop(self):
        self.assertEqual(self.delayed(self.points(), "10:05"), [False] * 4)
        self.assertEqual(self.delayed(self.points(), "10:06"), [False, True, True, True])

    def test_recorded_at_the_board_station_in_time_is_never_delayed(self):
        points = self.points()
        points[2].update(atPlatform=True, hasArrived=True)
        self.assertEqual(self.delayed(points, "10:06"), [False] * 4)

    def test_board_station_time_running_out_first_counts(self):
        # Only a minute apart: the card reads "Delayed" from 10:04.
        self.assertEqual(self.delayed(self.points("10:01"), "10:03"), [False] * 4)
        points = self.points("10:01")
        self.assertEqual(self.delayed(points, "10:04"), [False, True, True, True])
        # Still judged on RTT's time there, not the moved-back one.
        self.assertEqual(_held_up_the_line(points, 2)["boardStationDue"], "10:01")


class PassedWithoutReportTests(unittest.TestCase):
    """Y42626 on 2026-12-14: no report at Bolton, recorded at Salford Crescent."""

    def points(self):
        return [
            stop("Bromley Cross", "15:50", "16:02", status="departed", actual="16:02"),
            stop("Bolton", "15:58", "15:58"),
            stop("Salford Crescent", "16:09", "16:22", status="departed", actual="16:22"),
            stop("Manchester Oxford Road", "16:17", "16:30", arrival="16:17", arrival_live="16:30"),
        ]

    def test_stop_before_a_recorded_one_is_passed(self):
        points = mark_passed_without_report(self.points())
        self.assertEqual((points[1]["status"], points[1].get("noReport")), ("departed", True))

    def test_recorded_stops_and_stops_ahead_are_untouched(self):
        points = mark_passed_without_report(self.points())
        self.assertEqual([p.get("noReport", False) for p in points], [False, True, False, False])
        self.assertEqual(points[3]["status"], "future")

    def test_nothing_recorded_changes_nothing(self):
        points = [stop("Bolton", "15:58", "15:58"), stop("Salford Crescent", "16:09", "16:09")]
        self.assertEqual(mark_passed_without_report([dict(p) for p in points]), points)

    def test_cancelled_stop_stays_cancelled(self):
        points = self.points()
        points[1]["status"] = "cancelled"
        self.assertEqual(mark_passed_without_report(points)[1]["status"], "cancelled")

    def test_no_report_stop_is_not_where_a_held_train_is_placed(self):
        # Passed Bolton unreported, then nothing more: held logic looks
        # past Bolton, to the next stop after the last recorded one.
        points = self.points()
        points[2].update(status="future", actual=None)
        points[0]["hasArrived"] = True
        mark_passed_without_report(points)
        self.assertNotIn("noReport", points[1])


if __name__ == "__main__":
    unittest.main()
