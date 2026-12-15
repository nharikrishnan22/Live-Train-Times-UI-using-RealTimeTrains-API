"""An arrivals board: trains due at a station, from anywhere or one station."""

import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import app

NOW = datetime(2026, 12, 15, 14, 18)
ROUTE = {"from": "", "to": "YRK", "arrivals": True}


def iso(minutes):
    return (NOW + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S")


def service(n, due, forecast=None, arrived=None, left=None, starts_here=False, ends_here=False,
            call_type="ADVERTISED_OPEN", status=None, origins=("Edinburgh",)):
    arrival = {"scheduleAdvertised": iso(due), "isCancelled": False}
    departure = {"scheduleAdvertised": iso(due + 3), "isCancelled": False}
    if arrived is not None:
        arrival["realtimeActual"] = iso(arrived)
    else:
        arrival["realtimeForecast"] = iso(due if forecast is None else forecast)
    if left is not None:
        departure["realtimeActual"] = iso(left)
    temporal = {"scheduledCallType": call_type, "status": status}
    if not starts_here:
        temporal["arrival"] = arrival
    if not ends_here:
        temporal["departure"] = departure
    return {"temporalData": temporal,
            "origin": [{"location": {"description": o}} for o in origins],
            "destination": [{"location": {"description": "Plymouth"}}],
            "scheduleMetadata": {"uniqueIdentity": f"gb-nr:T{n}:2026-12-15"}}


def point(station, time, live=None, arrival=None, status="future", current=False):
    return {"station": station, "time": time, "liveTime": live or time, "arrivalTime": arrival,
            "arrivalLiveTime": None, "arrivalCancelled": False, "status": status, "isCurrent": current}


class ArrivalsTests(unittest.TestCase):
    def setUp(self):
        app._journey_cache.clear()
        self.addCleanup(app._journey_cache.clear)
        clock = patch.object(app, "_board_now", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)

    def fetch(self, *services):
        with patch.object(app, "fetch_rtt_services", return_value=list(services)):
            return app.fetch_and_normalize_trains(ROUTE)

    def test_asks_rtt_about_the_station_they_arrive_at(self):
        params = app.build_rtt_params(ROUTE, now=NOW)
        self.assertEqual(params["code"], "YRK")
        self.assertNotIn("filterFrom", params)
        params = app.build_rtt_params({**ROUTE, "from": "LDS"}, now=NOW)
        self.assertEqual((params["code"], params["filterFrom"]), ("YRK", "LDS"))
        self.assertNotIn("filterTo", params)

    def test_shows_arrival_time_and_where_it_has_come_from(self):
        [train] = self.fetch(service(1, 8, forecast=11, origins=("Cardiff Central", "Plymouth")))
        self.assertEqual((train["time"], train["expected"]), ("14:26", "Exp 14:29"))
        self.assertEqual(train["destination"], "Cardiff Central & Plymouth")
        self.assertTrue(train["arriving"])

    def test_only_trains_you_can_get_off_here(self):
        trains = self.fetch(service(1, 5, ends_here=True, call_type="ADVERTISED_SET_DOWN"),
                            service(2, 6, starts_here=True),
                            service(3, 7, call_type="ADVERTISED_PICK_UP"))
        self.assertEqual([t["uniqueIdentity"] for t in trains], ["gb-nr:T1:2026-12-15"])

    def test_arrived_train_stays_three_minutes(self):
        trains = self.fetch(service(1, -3, arrived=-3), service(2, -2, arrived=-2))
        self.assertEqual([(t["status"], t["expected"]) for t in trains], [("Arrived", "Arrived 14:16")])

    def test_arrived_train_stays_even_once_it_has_left(self):
        [train] = self.fetch(service(1, -2, arrived=-2, left=-1))
        self.assertEqual(train["status"], "Arrived")

    def test_at_the_platform_with_no_time_recorded_has_arrived(self):
        [train] = self.fetch(service(1, -10, status="AT_PLATFORM"))
        self.assertEqual((train["status"], train["expected"]), ("Arrived", "Arrived"))

    def test_left_with_no_arrival_recorded_is_gone(self):
        self.assertEqual(self.fetch(service(1, -5, left=-2)), [])

    def test_unrecorded_train_reads_delayed(self):
        [train] = self.fetch(service(1, -5))
        self.assertEqual(train["expected"], "Delayed")

    def journeys(self, points, *services):
        trains = self.fetch(*services)
        with patch.object(app, "fetch_calling_points", return_value=points) as lookup:
            return app.with_journey_arrivals(trains, ROUTE), lookup

    def test_train_gone_quiet_up_the_line_reads_delayed(self):
        # Due at York at 14:23, 20 minutes on from Darlington, where it was due at 14:05.
        [train], lookup = self.journeys([
            point("Newcastle", "13:30", status="departed"),
            point("Darlington", "14:05", arrival="14:03"),
            point("York", "14:26", arrival="14:23", current=True),
        ], service(1, 5))
        self.assertEqual((train["expected"], train["notReportedAt"]), ("Delayed", "Darlington"))
        self.assertEqual(lookup.call_args.kwargs["current_short_codes"], ["YRK"])

    def test_run_to_here_is_judged_by_arrival_not_departure(self):
        # Waits 20 minutes at York: it can still arrive on time, though not
        # if its 14:50 departure were what counted.
        [train], _ = self.journeys([
            point("Newcastle", "13:30", status="departed"),
            point("Darlington", "14:12", arrival="14:10"),
            point("York", "14:50", arrival="14:30", current=True),
        ], service(1, 22))
        self.assertEqual(train["expected"], "On time")

    def test_arrived_trains_are_not_looked_up(self):
        _, lookup = self.journeys([], service(1, -1, arrived=-1))
        lookup.assert_not_called()

    def test_panel_shows_the_arrival_time_at_the_board_station(self):
        york = {"isToStation": True, "time": "14:30", "liveTime": "14:32", "expected": "14:32", "actual": None,
                "arrivalTime": "14:26", "arrivalLiveTime": "14:29", "hasArrived": False, "status": "future"}
        leeds = {**york, "isToStation": False}
        with patch.object(app, "fetch_calling_points", side_effect=lambda *a, **k: [dict(leeds), dict(york)]):
            app.calling_points_limiter.hits.clear()
            url = "/api/calling-points/gb-nr:T1:2026-12-15?to=YRK"
            client = app.app.test_client()
            arriving = client.get(url + "&arrivals=1").get_json()["points"]
            leaving = client.get(url).get_json()["points"]
        self.assertEqual([p["time"] for p in arriving], ["14:30", "14:26"])
        self.assertEqual((arriving[1]["liveTime"], arriving[1]["expected"]), ("14:29", "14:29"))
        self.assertEqual(leaving[1]["time"], "14:30")

    def test_approaching_is_passed_to_the_panel(self):
        for status, expected in (("APPROACHING", True), ("ARRIVING", True), ("AT_PLATFORM", False), (None, False)):
            location = {"location": {}, "temporalData": {"status": status}}
            self.assertEqual(app.normalize_calling_point(location, NOW)["approaching"], expected)


if __name__ == "__main__":
    unittest.main()
