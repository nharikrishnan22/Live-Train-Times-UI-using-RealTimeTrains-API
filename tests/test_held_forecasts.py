import unittest
from datetime import datetime

from app import push_back_held_forecasts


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

    def test_held_stop_itself_is_left_alone(self):
        points = push_back_held_forecasts(self.held_at_york(), at("15:10"))
        self.assertEqual(points[1]["liveTime"], "15:00")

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

    def test_across_midnight(self):
        points = [
            stop("Peterborough", "23:55", "23:55", at_platform=True),
            stop("Stevenage", "00:10", arrival="00:08"),
        ]
        push_back_held_forecasts(points, at("00:05", day=14))
        self.assertEqual((points[1]["liveTime"], points[1]["arrivalLiveTime"]), ("00:20", "00:18"))


if __name__ == "__main__":
    unittest.main()
