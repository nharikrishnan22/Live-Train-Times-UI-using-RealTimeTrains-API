"""Arrival times at the "to" station, used for the board's "Arriving first"
order."""

import unittest
from datetime import datetime
from unittest.mock import patch

import app
from app import add_journey_arrivals, journey_arrival, normalize_calling_point


def point(station, time, live=None, arrival=None, arrival_live=None, current=False,
          to=False, status="future", arrival_cancelled=False):
    return {
        "station": station, "time": time, "liveTime": live,
        "arrivalTime": arrival, "arrivalLiveTime": arrival_live,
        "arrivalCancelled": arrival_cancelled, "status": status,
        "isCurrent": current, "isToStation": to,
    }


# Ely -> Cambridge, as on the live board: two stops in between.
ELY_TO_CAMBRIDGE = [
    point("King's Lynn", "19:20"),
    point("Ely", "19:52", current=True),
    point("Waterbeach", "20:02", arrival="20:01"),
    point("Cambridge North", "20:07", arrival="20:06"),
    point("Cambridge", "20:15", arrival="20:13", to=True),
    point("London King's Cross", "21:05", arrival="21:05"),
]


def board_train(time="19:52", scheduled=datetime(2026, 12, 12, 19, 52), delay=0,
                status="On time", uid="gb-nr:A1:2026-12-12"):
    return {"time": time, "status": status, "uniqueIdentity": uid,
            "_scheduled_dt": scheduled, "_delay_minutes": delay}


class CallingPointArrivalFieldsTests(unittest.TestCase):
    def test_keeps_arrival_separate_from_departure(self):
        location = {
            "location": {"description": "Cambridge", "shortCodes": ["CBG"]},
            "temporalData": {
                "arrival": {"scheduleAdvertised": "2026-12-12T20:13:00",
                            "realtimeForecast": "2026-12-12T20:16:00", "isCancelled": False},
                "departure": {"scheduleAdvertised": "2026-12-12T20:15:00",
                              "realtimeForecast": "2026-12-12T20:18:00", "isCancelled": False},
            },
        }
        p = normalize_calling_point(location, datetime(2026, 12, 12, 19, 0))
        self.assertEqual(p["time"], "20:15")          # departure, as before
        self.assertEqual(p["arrivalTime"], "20:13")
        self.assertEqual(p["arrivalLiveTime"], "20:16")
        self.assertFalse(p["arrivalCancelled"])

    def test_origin_has_no_arrival(self):
        location = {
            "location": {"description": "Ely", "shortCodes": ["ELY"]},
            "temporalData": {"departure": {"scheduleAdvertised": "2026-12-12T19:52:00"}},
        }
        p = normalize_calling_point(location, datetime(2026, 12, 12, 19, 0))
        self.assertIsNone(p["arrivalTime"])
        self.assertIsNone(p["arrivalLiveTime"])


class JourneyArrivalTests(unittest.TestCase):
    def setUp(self):
        app._journey_cache.clear()
        self.addCleanup(app._journey_cache.clear)

    def test_uses_arrival_time_and_counts_stops_between(self):
        with patch.object(app, "fetch_calling_points", return_value=ELY_TO_CAMBRIDGE) as fetch:
            info = journey_arrival("gb-nr:A1:2026-12-12", "ELY", "CBG")
        self.assertEqual((info["arrival"], info["arrivalScheduled"], info["stopsBetween"]),
                         ("20:13", "20:13", 2))
        fetch.assert_called_once_with("gb-nr:A1:2026-12-12", current_short_codes=["ELY"],
                                      to_short_codes=["CBG"], timetable_only=False)

    def test_live_arrival_preferred(self):
        points = [point("Ely", "19:48", current=True),
                  point("Cambridge", "20:07", arrival="20:05", arrival_live="20:32", to=True)]
        with patch.object(app, "fetch_calling_points", return_value=points):
            info = journey_arrival("gb-nr:X:2026-12-12", "ELY", "CBG")
        self.assertEqual(info["arrival"], "20:32")
        self.assertEqual(info["arrivalScheduled"], "20:05")
        self.assertEqual(info["stopsBetween"], 0)

    def test_falls_back_to_time_when_no_arrival_block(self):
        points = [point("Ely", "19:48", current=True), point("Cambridge", "20:07", to=True)]
        with patch.object(app, "fetch_calling_points", return_value=points):
            info = journey_arrival("gb-nr:X:2026-12-12", "ELY", "CBG")
        self.assertEqual(info["arrival"], "20:07")

    def test_cancelled_at_destination_has_no_arrival(self):
        points = [point("Ely", "19:48", current=True),
                  point("Cambridge", "20:07", arrival="20:05", to=True, status="cancelled",
                        arrival_cancelled=True)]
        with patch.object(app, "fetch_calling_points", return_value=points):
            self.assertIsNone(journey_arrival("gb-nr:X:2026-12-12", "ELY", "CBG"))

    def test_destination_before_boarding_is_ignored(self):
        # Wrong direction: "to" station comes before the boarding station.
        points = [point("Cambridge", "19:30", to=True), point("Ely", "19:48", current=True)]
        with patch.object(app, "fetch_calling_points", return_value=points):
            self.assertIsNone(journey_arrival("gb-nr:X:2026-12-12", "ELY", "CBG"))

    def test_result_is_cached_briefly(self):
        with patch.object(app, "fetch_calling_points", return_value=ELY_TO_CAMBRIDGE) as fetch:
            journey_arrival("gb-nr:A1:2026-12-12", "ELY", "CBG")
            journey_arrival("gb-nr:A1:2026-12-12", "ELY", "CBG")
        fetch.assert_called_once()

    def test_cache_is_per_route(self):
        with patch.object(app, "fetch_calling_points", return_value=ELY_TO_CAMBRIDGE) as fetch:
            journey_arrival("gb-nr:A1:2026-12-12", "ELY", "CBG")
            journey_arrival("gb-nr:A1:2026-12-12", "ELY", "CMB")
        self.assertEqual(fetch.call_count, 2)


class AddJourneyArrivalsTests(unittest.TestCase):
    def setUp(self):
        app._journey_cache.clear()
        self.addCleanup(app._journey_cache.clear)
        # Before any of these trains set off, so none reads as overdue.
        clock = patch.object(app, "_board_now", return_value=datetime(2026, 12, 12, 19, 0))
        clock.start()
        self.addCleanup(clock.stop)

    def test_adds_arrival_journey_time_and_sort_key(self):
        trains = [board_train()]
        with patch.object(app, "fetch_calling_points", return_value=ELY_TO_CAMBRIDGE):
            add_journey_arrivals(trains, "ELY", "CBG")
        t = trains[0]
        self.assertEqual(t["arrival"], "20:13")
        self.assertEqual(t["stopsBetween"], 2)
        self.assertEqual(t["journeyMinutes"], 21)
        self.assertEqual(t["arrivalSort"], "2026-12-12T20:13")

    def test_journey_time_counts_from_expected_departure(self):
        # 19:48 running 26 mins late, arriving 20:32: an 18 min journey.
        points = [point("Ely", "19:48", current=True),
                  point("Cambridge", "20:07", arrival="20:05", arrival_live="20:32", to=True)]
        trains = [board_train("19:48", datetime(2026, 12, 12, 19, 48), delay=26, status="Delayed")]
        with patch.object(app, "fetch_calling_points", return_value=points):
            add_journey_arrivals(trains, "ELY", "CBG")
        self.assertEqual(trains[0]["journeyMinutes"], 18)

    def test_arrival_after_midnight_sorts_on_next_day(self):
        points = [point("Ely", "23:50", current=True),
                  point("Cambridge", "00:12", arrival="00:10", to=True)]
        trains = [board_train("23:50", datetime(2026, 12, 12, 23, 50))]
        with patch.object(app, "fetch_calling_points", return_value=points):
            add_journey_arrivals(trains, "ELY", "CBG")
        self.assertEqual(trains[0]["arrivalSort"], "2026-12-13T00:10")
        self.assertEqual(trains[0]["journeyMinutes"], 20)

    def test_overtaking_train_sorts_first(self):
        slow = board_train("19:48", datetime(2026, 12, 12, 19, 48), delay=26, status="Delayed",
                           uid="gb-nr:SLOW:2026-12-12")
        fast = board_train("19:52", datetime(2026, 12, 12, 19, 52), uid="gb-nr:FAST:2026-12-12")
        slow_points = [point("Ely", "19:48", current=True),
                       point("Cambridge", "20:07", arrival="20:05", arrival_live="20:32", to=True)]

        def fake_fetch(uid, **kwargs):
            return slow_points if "SLOW" in uid else ELY_TO_CAMBRIDGE

        with patch.object(app, "fetch_calling_points", side_effect=fake_fetch):
            trains = add_journey_arrivals([slow, fast], "ELY", "CBG")
        by_arrival = sorted(trains, key=lambda t: t["arrivalSort"])
        self.assertEqual([t["time"] for t in by_arrival], ["19:52", "19:48"])

    def _held_train(self, hour, minute):
        # 20:42 Cambridge -> London Kings Cross at platform 4, due in 21:31
        # (49 min); RTT's arrival forecast hasn't moved off 21:31.
        points = [point("Cambridge", "20:42", current=True),
                  point("London Kings Cross", "21:32", arrival="21:31", arrival_live="21:31", to=True)]
        train = board_train("20:42", datetime(2026, 12, 12, 20, 42), uid="gb-nr:HELD:2026-12-12")
        train["atPlatform"] = True
        with patch.object(app, "fetch_calling_points", return_value=points), \
                patch.object(app, "_board_now", return_value=datetime(2026, 12, 12, hour, minute)):
            add_journey_arrivals([train], "CBG", "KGX")
        return train

    def test_at_platform_before_departure_keeps_rtt_arrival(self):
        self.assertEqual(self._held_train(20, 40)["arrivalSort"], "2026-12-12T21:31")

    def test_held_at_platform_arrives_no_sooner_than_now_plus_journey(self):
        # Still there at 20:50: it can't arrive before 20:50 + 49 min.
        self.assertEqual(self._held_train(20, 50)["arrivalSort"], "2026-12-12T21:39")

    def test_long_hold_sorts_behind_the_next_train(self):
        held = self._held_train(21, 25)  # earliest now 22:14
        next_train = {"time": "21:12", "arrivalSort": "2026-12-12T22:07"}
        order = sorted([held, next_train], key=lambda t: t["arrivalSort"])
        self.assertEqual([t["time"] for t in order], ["21:12", "20:42"])

    def test_unrecorded_overdue_train_arrives_no_sooner_than_now_plus_journey(self):
        # Not at the platform, but RTT never recorded it leaving: marked
        # overdue at 20:50, it can't arrive before 20:50 + 49 min either.
        points = [point("Cambridge", "20:42", current=True),
                  point("London Kings Cross", "21:32", arrival="21:31", arrival_live="21:31", to=True)]
        train = board_train("20:42", datetime(2026, 12, 12, 20, 42), uid="gb-nr:GONE:2026-12-12")
        train["_overdue"] = True
        with patch.object(app, "fetch_calling_points", return_value=points), \
                patch.object(app, "_board_now", return_value=datetime(2026, 12, 12, 20, 50)):
            add_journey_arrivals([train], "CBG", "KGX")
        self.assertEqual(train["arrivalSort"], "2026-12-12T21:39")

    def _held_up_the_line(self, hour, minute, delay=84, reached_loughborough=False):
        # Real RTT data: the 22:32 St Pancras -> Derby standing at Leicester
        # from 01:09, still forecast to leave there at 01:09 and to call at
        # Long Eaton (boarding) at 01:59 and Derby at 02:08.
        leicester = point("Leicester", "23:43", live="01:09", arrival="23:42", arrival_live="01:09")
        leicester.update(atPlatform=True, hasArrived=True)
        loughborough = point("Loughborough", "23:53", live="01:19", arrival="23:52", arrival_live="01:18")
        if reached_loughborough:
            loughborough.update(hasArrived=True)
        points = [
            point("St Pancras International", "22:32", live="23:02", status="departed"),
            point("Market Harborough", "23:29", live="00:56", status="departed"),
            leicester,
            loughborough,
            point("Long Eaton", "00:35", live="01:59", arrival="00:34", arrival_live="01:58", current=True),
            point("Derby", "00:44", arrival="00:44", arrival_live="02:08", to=True),
        ]
        train = board_train("00:35", datetime(2026, 12, 13, 0, 35), delay=delay, status="Delayed",
                            uid="gb-nr:W70918:2026-12-12")
        train["expected"] = "Exp 01:59"
        with patch.object(app, "fetch_calling_points", return_value=points), \
                patch.object(app, "_board_now", return_value=datetime(2026, 12, 13, hour, minute)):
            add_journey_arrivals([train], "LGE", "DBY")
        return train

    def test_held_at_earlier_stop_reads_delayed_and_where(self):
        # At 01:47 it's still at Leicester, 52 min from Long Eaton, so it
        # can't leave at 01:59; Leicester -> Derby is 61 min, so 02:48.
        train = self._held_up_the_line(1, 47)
        self.assertEqual(train["status"], "Delayed")
        self.assertEqual(train["expected"], "Delayed")
        self.assertEqual(train["heldAt"], "Leicester")
        self.assertEqual(train["arrivalSort"], "2026-12-13T02:48")

    def test_not_held_before_its_expected_departure_there(self):
        train = self._held_up_the_line(1, 9)
        self.assertEqual(train["expected"], "Exp 01:59")
        self.assertIsNone(train["heldAt"])
        self.assertEqual(train["arrivalSort"], "2026-12-13T02:08")

    def test_held_up_the_line_waits_out_grace_period(self):
        # Expected out of Leicester at 01:09: not held at 01:11, held at 01:12.
        self.assertIsNone(self._held_up_the_line(1, 11)["heldAt"])
        self.assertEqual(self._held_up_the_line(1, 12)["heldAt"], "Leicester")

    def test_rtt_time_still_reachable_is_kept(self):
        # Exp 02:45 at Long Eaton is still possible leaving Leicester now
        # (01:47 + 52 = 02:39), so RTT's time stands; arrival still moves.
        train = self._held_up_the_line(1, 47, delay=130)
        self.assertEqual(train["expected"], "Exp 01:59")
        self.assertIsNone(train["heldAt"])
        self.assertEqual(train["arrivalSort"], "2026-12-13T02:48")

    def test_not_held_once_recorded_further_on(self):
        train = self._held_up_the_line(1, 47, reached_loughborough=True)
        self.assertEqual(train["expected"], "Exp 01:59")
        self.assertIsNone(train["heldAt"])

    def _quiet_up_the_line(self, now_hhmm, fetched_hhmm=None, delay=24, heworth=None, timetable_only=False):
        # Real RTT data, 2026-12-15: the 12:40 Newcastle -> Middlesbrough left
        # at 13:05 and wasn't recorded again (line blocked), still forecast at
        # Heworth at 13:11 and to leave Hartlepool (boarding) at 13:51.
        points = [
            point("Newcastle", "12:40", live="13:05", status="departed"),
            point("Heworth", "12:47", live="13:12", arrival="12:46", arrival_live="13:11"),
            point("Sunderland", "13:01", live="13:25", arrival="13:00", arrival_live="13:24"),
            point("Hartlepool", "13:27", live="13:51", arrival="13:27", arrival_live="13:50", current=True),
            point("Middlesbrough", "13:59", live="14:22", arrival="13:59", arrival_live="14:22", to=True),
        ]
        points[1].update(heworth or {})

        def clock(hhmm):
            return datetime(2026, 12, 15, *map(int, hhmm.split(":")))

        if not timetable_only:
            app.push_back_held_forecasts(points, clock(fetched_hhmm or now_hhmm))
        train = board_train("13:27", datetime(2026, 12, 15, 13, 27), delay=delay, status="Delayed",
                            uid="gb-nr:W09564:2026-12-15")
        train.update(expected="Exp 13:51", timetableOnly=timetable_only)
        with patch.object(app, "fetch_calling_points", return_value=points), \
                patch.object(app, "_board_now", return_value=clock(now_hhmm)):
            add_journey_arrivals([train], "HPL", "MBR")
        return train

    def test_not_recorded_at_next_stop_reads_delayed(self):
        # At 13:38 it's still 41 min from Hartlepool and 73 from Middlesbrough.
        train = self._quiet_up_the_line("13:38")
        self.assertEqual((train["status"], train["expected"]), ("Delayed", "Delayed"))
        self.assertEqual(train["arrivalSort"], "2026-12-15T14:51")
        # Not known to be standing anywhere, so it isn't "Held at" a station.
        self.assertIsNone(train["heldAt"])
        self.assertEqual(train["notReportedAt"], "Heworth")

    def test_not_recorded_at_next_stop_waits_out_grace_period(self):
        # Expected at Heworth at 13:11, so not overdue until 13:14.
        self.assertEqual(self._quiet_up_the_line("13:13")["expected"], "Exp 13:51")
        self.assertEqual(self._quiet_up_the_line("13:14")["expected"], "Delayed")

    def test_goes_quiet_between_lookups(self):
        # Looked up at 13:13 and cached: still noticed at 13:14.
        self.assertEqual(self._quiet_up_the_line("13:14", fetched_hhmm="13:13")["expected"], "Delayed")

    def test_looked_up_again_before_being_called_late(self):
        points = [
            point("Heworth", "12:47", arrival="12:46", arrival_live="13:11"),
            point("Hartlepool", "13:27", live="13:51", current=True),
            point("Middlesbrough", "13:59", arrival="13:59", to=True),
        ]

        def lookup(*hms):
            with patch.object(app, "datetime", wraps=datetime) as clock:
                clock.now.return_value = datetime(2026, 12, 15, *hms)
                return journey_arrival("gb-nr:W09564:2026-12-15", "HPL", "MBR")

        with patch.object(app, "fetch_calling_points", return_value=points) as fetch:
            lookup(13, 13, 10)
            lookup(13, 13, 50)
            self.assertEqual(fetch.call_count, 1)
            lookup(13, 14, 5)   # overdue since the last lookup
            self.assertEqual(fetch.call_count, 2)
            lookup(13, 14, 35)  # already checked
            self.assertEqual(fetch.call_count, 2)

    def test_quiet_train_keeps_a_time_it_can_still_make(self):
        train = self._quiet_up_the_line("13:38", delay=60)  # expected 14:27
        self.assertEqual(train["expected"], "Exp 13:51")
        self.assertIsNone(train["notReportedAt"])

    def test_recorded_at_next_stop_keeps_rtt_time(self):
        train = self._quiet_up_the_line("13:20", heworth={"status": "departed"})
        self.assertEqual(train["expected"], "Exp 13:51")
        self.assertIsNone(train["notReportedAt"])

    def test_timetable_only_bus_is_never_held_up_the_line(self):
        train = self._quiet_up_the_line("13:38", timetable_only=True)
        self.assertEqual(train["expected"], "Exp 13:51")

    def test_cancelled_trains_are_looked_up_but_get_no_arrival(self):
        trains = [board_train(status="Cancelled")]
        with patch.object(app, "fetch_calling_points", return_value=ELY_TO_CAMBRIDGE) as fetch:
            add_journey_arrivals(trains, "ELY", "CBG")
        fetch.assert_called_once()
        self.assertEqual(len(trains), 1)
        self.assertIsNone(trains[0]["arrival"])
        self.assertIsNone(trains[0]["arrivalSort"])

    def test_cancelled_train_you_cant_get_off_leaves_the_board(self):
        dest = point("Cambridge", "20:15", arrival="20:13", to=True)
        dest["canAlight"] = False
        trains = [board_train(status="Cancelled")]
        with patch.object(app, "fetch_calling_points",
                          return_value=[point("Ely", "19:52", current=True), dest]):
            self.assertEqual(add_journey_arrivals(trains, "ELY", "CBG"), [])

    def test_failed_lookup_only_blanks_that_train(self):
        ok = board_train(uid="gb-nr:OK:2026-12-12")
        bad = board_train(uid="gb-nr:BAD:2026-12-12")

        def fake_fetch(uid, **kwargs):
            if "BAD" in uid:
                raise RuntimeError("RTT service error")
            return ELY_TO_CAMBRIDGE

        with patch.object(app, "fetch_calling_points", side_effect=fake_fetch):
            add_journey_arrivals([ok, bad], "ELY", "CBG")
        self.assertEqual(ok["arrival"], "20:13")
        self.assertIsNone(bad["arrival"])

    def test_no_route_means_no_lookups(self):
        trains = [board_train()]
        with patch.object(app, "fetch_calling_points") as fetch:
            add_journey_arrivals(trains, None, "CBG")
        fetch.assert_not_called()
        self.assertIsNone(trains[0]["arrival"])


class RecordedBeyondBoardingTests(unittest.TestCase):
    """Y42626 on 2026-12-14: no report at Bolton, but recorded at Salford
    Crescent at 16:22 - the Bolton board still had it as "Delayed"."""

    def setUp(self):
        app._journey_cache.clear()
        self.addCleanup(app._journey_cache.clear)

    def points(self, salford_recorded=True):
        return [
            point("Bromley Cross", "15:50", "16:02", status="departed"),
            point("Bolton", "15:58", "15:58", current=True),
            point("Salford Crescent", "16:09", "16:22", arrival="16:09", arrival_live="16:22",
                  status="departed" if salford_recorded else "future"),
            point("Manchester Oxford Road", "16:17", arrival="16:17", arrival_live="16:30", to=True),
        ]

    def test_recorded_after_boarding_means_it_has_left(self):
        with patch.object(app, "fetch_calling_points", return_value=self.points()):
            self.assertEqual(journey_arrival("gb-nr:Y42626:2026-12-14", "BON", "MCO"),
                             {"leftBoarding": True})

    def test_recorded_only_before_boarding_has_not_left(self):
        with patch.object(app, "fetch_calling_points", return_value=self.points(salford_recorded=False)):
            info = journey_arrival("gb-nr:Y42626:2026-12-14", "BON", "MCO")
        self.assertNotIn("leftBoarding", info)
        self.assertEqual(info["arrival"], "16:30")

    def test_board_drops_it_and_renumbers(self):
        gone = board_train("15:58", datetime(2026, 12, 14, 15, 58), status="Delayed",
                           uid="gb-nr:Y42626:2026-12-14")
        later = board_train("16:28", datetime(2026, 12, 14, 16, 28), uid="gb-nr:Y42630:2026-12-14")
        gone["id"], later["id"] = 1, 2
        later_points = [point("Bolton", "16:28", current=True),
                        point("Manchester Oxford Road", "16:47", arrival="16:47", to=True)]

        def fake_fetch(uid, **kwargs):
            return self.points() if "Y42626" in uid else later_points

        trains = [gone, later]
        with patch.object(app, "fetch_calling_points", side_effect=fake_fetch):
            result = add_journey_arrivals(trains, "BON", "MCO")
        self.assertEqual([(t["time"], t["id"]) for t in result], [("16:28", 1)])
        self.assertIs(result, trains)
        self.assertEqual(trains[0]["arrival"], "16:47")


class DestinationCallTypeTests(unittest.TestCase):
    """Only trains you can get off at the "to" station: realtimeCallType
    there is ADVERTISED_OPEN or ADVERTISED_SET_DOWN."""

    def setUp(self):
        app._journey_cache.clear()
        self.addCleanup(app._journey_cache.clear)

    def stop_with(self, **call_types):
        return normalize_calling_point({
            "location": {"description": "Cambridge", "shortCodes": ["CBG"]},
            "temporalData": {"arrival": {"scheduleAdvertised": "2026-12-12T20:13:00", "isCancelled": False},
                             **call_types},
        }, datetime(2026, 12, 12, 19, 0))

    def test_calling_point_says_whether_you_can_get_off(self):
        for call_type, can in (("ADVERTISED_OPEN", True), ("ADVERTISED_SET_DOWN", True),
                               ("ADVERTISED_PICK_UP", False), ("OPERATIONAL_ONLY", False), (None, False)):
            with self.subTest(call_type=call_type):
                self.assertIs(self.stop_with(realtimeCallType=call_type)["canAlight"], can)

    def test_realtime_wins_then_scheduled_then_assumed_yes(self):
        self.assertFalse(self.stop_with(realtimeCallType="ADVERTISED_PICK_UP",
                                        scheduledCallType="ADVERTISED_OPEN")["canAlight"])
        self.assertFalse(self.stop_with(scheduledCallType="ADVERTISED_PICK_UP")["canAlight"])
        self.assertTrue(self.stop_with()["canAlight"])

    def points(self, can_alight):
        dest = point("Cambridge", "20:15", arrival="20:13", to=True)
        dest["canAlight"] = can_alight
        return [point("Ely", "19:52", current=True), dest]

    def test_pick_up_only_at_destination_is_no_use(self):
        with patch.object(app, "fetch_calling_points", return_value=self.points(False)):
            self.assertEqual(journey_arrival("gb-nr:A1:2026-12-12", "ELY", "CBG"), {"cantAlight": True})

    def test_set_down_at_destination_gets_an_arrival(self):
        with patch.object(app, "fetch_calling_points", return_value=self.points(True)):
            self.assertEqual(journey_arrival("gb-nr:A1:2026-12-12", "ELY", "CBG")["arrival"], "20:13")

    def test_board_drops_trains_you_cant_get_off(self):
        no_use = board_train(uid="gb-nr:NOPE:2026-12-12")
        fine = board_train("20:00", datetime(2026, 12, 12, 20, 0), uid="gb-nr:FINE:2026-12-12")
        no_use["id"], fine["id"] = 1, 2

        def fake_fetch(uid, **kwargs):
            return self.points("NOPE" not in uid)

        with patch.object(app, "fetch_calling_points", side_effect=fake_fetch):
            trains = add_journey_arrivals([no_use, fine], "ELY", "CBG")
        self.assertEqual([(t["uniqueIdentity"], t["id"]) for t in trains], [("gb-nr:FINE:2026-12-12", 1)])


if __name__ == "__main__":
    unittest.main()
