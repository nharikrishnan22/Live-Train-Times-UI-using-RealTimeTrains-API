"""Calling points use RTT's minutes-late figure like the card does, and a
stop RTT gives nothing for takes the last delay it gave before it - with the
card taking that delay too, so the two show the same."""
import unittest
from datetime import datetime
from unittest.mock import patch

import app

UID = "gb-nr:C1:2026-12-21"
DAY = "2026-12-21"


def block(hhmm, actual=None, forecast=None, late=None, cancelled=False):
    b = {"scheduleAdvertised": f"{DAY}T{hhmm}:00", "isCancelled": cancelled}
    if actual:
        b["realtimeActual"] = f"{DAY}T{actual}:00"
    if forecast:
        b["realtimeForecast"] = f"{DAY}T{forecast}:00"
    if late is not None:
        b["realtimeAdvertisedLateness"] = late
    return b


def stop(name, code, arrive=None, depart=None):
    temporal = {"scheduledCallType": "ADVERTISED_OPEN"}
    if arrive:
        temporal["arrival"] = arrive
    if depart:
        temporal["departure"] = depart
    return {"temporalData": temporal, "location": {"description": name, "shortCodes": [code]}}


def pinned_now(when):
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return when if tz is None else when.astimezone(tz)
    return FixedDatetime


def calling_points(locations, now, current="BRD", to=None):
    payload = {"service": {"locations": locations}}
    with patch.object(app, "fetch_service", return_value=payload), \
            patch.object(app, "datetime", pinned_now(now)):
        return app.fetch_calling_points(UID, current_short_codes=[current],
                                        to_short_codes=[to] if to else None)


def at(hhmm):
    hour, minute = map(int, hhmm.split(":"))
    return datetime(2026, 12, 21, hour, minute)


class LatenessFigureTests(unittest.TestCase):
    def test_figure_gives_a_live_time(self):
        points = calling_points([
            stop("Board", "BRD", depart=block("10:04", late=5)),
            stop("End", "END", arrive=block("10:30", late=5)),
        ], at("09:50"))
        self.assertEqual((points[0]["liveTime"], points[0]["expected"]), ("10:09", "10:09"))
        self.assertEqual(points[1]["arrivalLiveTime"], "10:35")
        self.assertFalse(points[0].get("delayCarried"))

    def test_zero_or_early_figure_is_on_time(self):
        for late in (0, -2):
            with self.subTest(late=late):
                points = calling_points([stop("Board", "BRD", depart=block("10:04", late=late))], at("09:50"))
                self.assertIsNone(points[0]["liveTime"])
                self.assertEqual(points[0]["expected"], "On time")

    def test_forecast_wins_over_figure(self):
        points = calling_points([stop("Board", "BRD", depart=block("10:04", forecast="10:04", late=5))],
                                at("09:50"))
        self.assertEqual(points[0]["liveTime"], "10:04")

    def test_no_internal_fields_left(self):
        points = calling_points([stop("Board", "BRD", depart=block("10:04", late=5))], at("09:50"))
        self.assertFalse([key for key in points[0] if key.startswith("_")])


class CarryForwardTests(unittest.TestCase):
    def test_last_delay_carries_to_stops_with_nothing(self):
        points = calling_points([
            stop("Origin", "ORG", depart=block("09:50", actual="09:56")),
            stop("Board", "BRD", arrive=block("10:00"), depart=block("10:04")),
            stop("End", "END", arrive=block("10:30")),
        ], at("09:58"))
        board, end = points[1], points[2]
        self.assertEqual((board["arrivalLiveTime"], board["liveTime"], board["expected"]),
                         ("10:06", "10:10", "10:10"))
        self.assertTrue(board["delayCarried"] and board["arrivalDelayCarried"])
        self.assertEqual(end["arrivalLiveTime"], "10:36")
        self.assertEqual(end["liveTime"], "10:36")  # its "time" is the arrival
        self.assertTrue(end["delayCarried"])

    def test_departure_takes_the_arrival_delay_at_the_same_stop(self):
        points = calling_points([
            stop("Board", "BRD", arrive=block("10:01", late=6), depart=block("10:04")),
        ], at("09:50"))
        self.assertEqual(points[0]["arrivalLiveTime"], "10:07")
        self.assertEqual(points[0]["liveTime"], "10:10")

    def test_a_later_figure_replaces_the_carried_delay(self):
        points = calling_points([
            stop("Origin", "ORG", depart=block("09:50", actual="09:56")),
            stop("Mid", "MID", arrive=block("10:00", forecast="10:02"), depart=block("10:01")),
            stop("Board", "BRD", depart=block("10:10")),
        ], at("09:58"))
        # 2 late into Mid now, so Mid's departure and Board carry 2, not 6.
        self.assertEqual(points[1]["liveTime"], "10:03")
        self.assertEqual(points[2]["liveTime"], "10:12")

    def test_on_time_or_early_carries_nothing(self):
        for actual in ("09:50", "09:49"):
            with self.subTest(actual=actual):
                points = calling_points([
                    stop("Origin", "ORG", depart=block("09:50", actual=actual)),
                    stop("Board", "BRD", depart=block("10:04")),
                ], at("09:55"))
                self.assertIsNone(points[1]["liveTime"])
                self.assertFalse(points[1].get("delayCarried"))

    def test_nothing_to_carry_without_live_data(self):
        points = calling_points([
            stop("Origin", "ORG", depart=block("09:50")),
            stop("Board", "BRD", depart=block("10:04")),
        ], at("09:40"))
        self.assertEqual([p["liveTime"] for p in points], [None, None])

    def test_cancelled_stops_neither_give_nor_take(self):
        points = calling_points([
            stop("Origin", "ORG", depart=block("09:50", actual="09:54")),
            stop("Skipped", "SKP", arrive=block("10:00", late=20, cancelled=True),
                 depart=block("10:01", late=20, cancelled=True)),
            stop("Board", "BRD", depart=block("10:10")),
        ], at("09:55"))
        self.assertEqual(points[1]["expected"], "Cancelled")
        self.assertEqual(points[2]["liveTime"], "10:14")

    def test_passed_stops_are_not_given_a_time(self):
        points = calling_points([
            stop("Origin", "ORG", depart=block("09:50", actual="09:56")),
            stop("Passed", "PSD", depart=block("10:00")),
            stop("Board", "BRD", depart=block("10:10", actual="10:15")),
        ], at("10:16"))
        self.assertTrue(points[1]["noReport"])
        self.assertIsNone(points[1]["liveTime"])

    def test_timetable_only_buses_carry_nothing(self):
        payload = {"service": {"locations": [
            stop("Origin", "ORG", depart=block("09:50", late=6)),
            stop("Board", "BRD", depart=block("10:04")),
        ]}}
        with patch.object(app, "fetch_service", return_value=payload), \
                patch.object(app, "datetime", pinned_now(at("09:40"))):
            points = app.fetch_calling_points(UID, current_short_codes=["BRD"], timetable_only=True)
        self.assertIsNone(points[1]["liveTime"])


class CardTakesCarriedDelayTests(unittest.TestCase):
    LOCATIONS = [
        stop("Origin", "ORG", depart=block("09:50", actual="09:56")),
        stop("Board", "BRD", arrive=block("10:00"), depart=block("10:04")),
        stop("End", "END", arrive=block("10:30")),
    ]

    def setUp(self):
        app._journey_cache.clear()
        self.addCleanup(app._journey_cache.clear)

    def train(self, has_live_data=False, **extra):
        return {"time": "10:04", "status": "On time", "expected": "On time", "uniqueIdentity": UID,
                "_scheduled_dt": at("10:04"), "_delay_minutes": 0,
                "_has_live_data": has_live_data, **extra}

    def add_arrivals(self, trains, now, to="END"):
        payload = {"service": {"locations": self.LOCATIONS}}
        with patch.object(app, "fetch_service", return_value=payload), \
                patch.object(app, "datetime", pinned_now(now)), \
                patch.object(app, "_board_now", return_value=now):
            return app.add_journey_arrivals(trains, "BRD", to)

    def test_card_shows_the_delay_its_stops_carry(self):
        train, = self.add_arrivals([self.train()], at("09:58"))
        self.assertEqual((train["status"], train["expected"]), ("Delayed", "Exp 10:10"))
        self.assertEqual(train["_delay_minutes"], 6)
        self.assertEqual((train["arrival"], train["journeyMinutes"]), ("10:36", 26))

    def test_card_with_its_own_live_data_keeps_it(self):
        train, = self.add_arrivals([self.train(has_live_data=True)], at("09:58"))
        self.assertEqual((train["status"], train["expected"]), ("On time", "On time"))

    def test_overdue_even_with_the_carried_delay_reads_delayed(self):
        train = self.train(status="Delayed", expected="Delayed", _overdue=True)
        train, = self.add_arrivals([train], at("10:14"))
        self.assertEqual((train["status"], train["expected"]), ("Delayed", "Delayed"))

    def test_not_overdue_once_the_carried_delay_counts(self):
        # Overdue by its own 10:04 at 10:08, but carried to 10:10 it isn't yet.
        train = self.train(status="Delayed", expected="Delayed", _overdue=True)
        train, = self.add_arrivals([train], at("10:08"))
        self.assertEqual(train["expected"], "Exp 10:10")
        self.assertNotIn("_overdue", train)

    def test_every_departure_board_too(self):
        train, = self.add_arrivals([self.train()], at("09:58"), to="")
        self.assertEqual(train["expected"], "Exp 10:10")

    def test_arrivals_board_uses_the_arrival(self):
        train = self.train()
        train.update(time="10:00", _scheduled_dt=at("10:00"), arriving=True)
        payload = {"service": {"locations": self.LOCATIONS}}
        with patch.object(app, "fetch_service", return_value=payload), \
                patch.object(app, "datetime", pinned_now(at("09:58"))), \
                patch.object(app, "_board_now", return_value=at("09:58")):
            train, = app.add_journey_arrivals([train], "BRD", "", arriving=True)
        self.assertEqual(train["expected"], "Exp 10:06")


class ArrivalQueryFigureTests(unittest.TestCase):
    def setUp(self):
        app._arrivals_cache.clear()
        self.addCleanup(app._arrivals_cache.clear)

    def test_arrival_times_use_the_figure(self):
        services = {"services": [{
            "scheduleMetadata": {"uniqueIdentity": UID},
            "temporalData": {"scheduledCallType": "ADVERTISED_OPEN",
                             "arrival": block("10:30", late=4)},
        }]}
        with patch.object(app, "rtt_get", return_value=services):
            times = app.fetch_arrival_times({"from": "BRD", "to": "END"})
        self.assertEqual(times[UID]["arrival"], "10:34")


if __name__ == "__main__":
    unittest.main()
