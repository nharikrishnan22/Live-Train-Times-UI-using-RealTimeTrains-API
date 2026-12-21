"""Rail replacement buses with no live data: shown as "Timetabled", never
"Delayed", off the board at their time, and their stops not treated as held."""
import unittest
from datetime import datetime
from unittest.mock import patch

import app

NOW = datetime(2026, 12, 15, 18, 12)


class FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW if tz is None else NOW.astimezone(tz)


def service(mode="BUS", departs="18:20", **live):
    """An RTT location service; live adds fields to its departure block."""
    departure = {"scheduleAdvertised": f"2026-12-15T{departs}:00", **live}
    return {
        "temporalData": {"departure": departure},
        "destination": [{"location": {"description": "Ely"}}],
        "locationMetadata": {"platform": {}},
        "scheduleMetadata": {"modeType": mode, "uniqueIdentity": "gb-nr:B1:2026-12-15",
                             "operator": {"code": "LE", "name": "Greater Anglia"}},
    }


def stop(name, code, arrive=None, depart=None):
    temporal = {"scheduledCallType": "ADVERTISED_OPEN"}
    if arrive:
        temporal["arrival"] = {"scheduleAdvertised": f"2026-12-15T{arrive}:00"}
    if depart:
        temporal["departure"] = {"scheduleAdvertised": f"2026-12-15T{depart}:00"}
    return {"temporalData": temporal, "location": {"description": name, "shortCodes": [code]}}


# A bus that left Cambridge at 18:05 (never recorded), boarded at Waterbeach.
BUS_STOPS = [
    stop("Cambridge", "CBG", depart="18:05"),
    stop("Waterbeach", "WBC", arrive="18:19", depart="18:20"),
    stop("Ely", "ELY", arrive="18:40", depart="18:42"),
]


class BoardTests(unittest.TestCase):
    def test_bus_with_no_live_data_is_timetabled(self):
        train = app.normalize_service_to_train(service(), 1)
        self.assertTrue(train["timetableOnly"])
        self.assertEqual((train["status"], train["expected"]), ("Timetabled", "Timetabled"))

    def test_bus_with_live_data_is_treated_like_a_train(self):
        train = app.normalize_service_to_train(
            service(realtimeForecast="2026-12-15T18:25:00"), 1)
        self.assertFalse(train["timetableOnly"])
        self.assertEqual((train["status"], train["expected"]), ("Delayed", "Exp 18:25"))

    def test_train_with_no_live_data_is_not_timetabled(self):
        train = app.normalize_service_to_train(service(mode="TRAIN"), 1)
        self.assertFalse(train["timetableOnly"])
        self.assertEqual(train["status"], "On time")

    def test_cancelled_bus_still_shows_cancelled(self):
        train = app.normalize_service_to_train(service(isCancelled=True), 1)
        self.assertEqual(train["status"], "Cancelled")

    def test_bus_is_never_marked_delayed(self):
        train = app.normalize_service_to_train(service(departs="18:00"), 1)
        app.mark_overdue(train, datetime(2026, 12, 15, 18, 0, 50))
        self.assertEqual(train["status"], "Timetabled")
        self.assertNotIn("_overdue", train)

    def test_bus_leaves_the_board_once_its_minute_is_over(self):
        train = app.normalize_service_to_train(service(departs="18:20"), 1)
        self.assertTrue(app.is_still_on_board(train, datetime(2026, 12, 15, 18, 20, 59)))
        self.assertFalse(app.is_still_on_board(train, datetime(2026, 12, 15, 18, 21, 0)))

    def test_train_with_no_live_data_still_stays_and_reads_delayed(self):
        train = app.normalize_service_to_train(service(mode="TRAIN", departs="18:00"), 1)
        now = datetime(2026, 12, 15, 18, 10)
        self.assertTrue(app.is_still_on_board(train, now))
        self.assertEqual(app.mark_overdue(train, now)["status"], "Delayed")


class CallingPointTests(unittest.TestCase):
    def setUp(self):
        app._service_cache.clear()
        self.addCleanup(app._service_cache.clear)

    def fetch(self, timetable_only):
        with patch.object(app, "datetime", FixedDatetime), \
                patch.object(app, "rtt_get", return_value={"service": {"locations": BUS_STOPS}}):
            return app.fetch_calling_points("gb-nr:B1:2026-12-15", current_short_codes=["WBC"],
                                            to_short_codes=["ELY"], timetable_only=timetable_only)

    def test_timetable_only_stops_keep_their_times(self):
        points = self.fetch(timetable_only=True)
        self.assertTrue(all(p["timetableOnly"] for p in points))
        self.assertFalse(any(p.get("heldDelayed") for p in points))
        self.assertEqual([p["liveTime"] for p in points], [None, None, None])
        self.assertEqual([p.get("arrivalLiveTime") for p in points], [None, None, None])

    def test_without_the_flag_the_same_stops_read_as_held(self):
        points = self.fetch(timetable_only=False)
        self.assertTrue(all(p.get("heldDelayed") for p in points))
        self.assertNotIn("timetableOnly", points[0])

    def test_arrival_is_the_timetabled_one(self):
        app._journey_cache.clear()
        self.addCleanup(app._journey_cache.clear)
        with patch.object(app, "datetime", FixedDatetime), \
                patch.object(app, "rtt_get", return_value={"service": {"locations": BUS_STOPS}}):
            info = app.journey_arrival("gb-nr:B1:2026-12-15", "WBC", "ELY", timetable_only=True)
        self.assertEqual((info["arrival"], info["arrivalScheduled"]), ("18:40", "18:40"))

    def test_board_lookups_pass_the_flag_on(self):
        train = app.normalize_service_to_train(service(), 1)
        with patch.object(app, "journey_arrival", return_value=None) as lookup:
            app.add_journey_arrivals([train], "WBC", "ELY")
        lookup.assert_called_once()
        self.assertEqual(lookup.call_args.args, ("gb-nr:B1:2026-12-15", "WBC", "ELY"))
        self.assertTrue(lookup.call_args.kwargs["timetable_only"])
        self.assertFalse(lookup.call_args.kwargs["arriving"])


class BoardLookupTests(unittest.TestCase):
    def setUp(self):
        app.boards.clear()
        self.addCleanup(app.boards.clear)

    def test_flag_comes_from_the_route_board(self):
        board = app.get_board({"from": "WBC", "to": "ELY"})
        board.trains = [app.normalize_service_to_train(service(), 1)]
        self.assertTrue(app.is_timetable_only_on_board("gb-nr:B1:2026-12-15", "WBC", "ELY"))
        self.assertFalse(app.is_timetable_only_on_board("gb-nr:OTHER:2026-12-15", "WBC", "ELY"))

    def test_no_live_board_means_not_timetable_only(self):
        self.assertFalse(app.is_timetable_only_on_board("gb-nr:B1:2026-12-15", "WBC", "ELY"))
        self.assertFalse(app.is_timetable_only_on_board("gb-nr:B1:2026-12-15", None, "ELY"))


if __name__ == "__main__":
    unittest.main()
