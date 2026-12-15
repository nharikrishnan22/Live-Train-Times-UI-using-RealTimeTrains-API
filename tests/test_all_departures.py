"""A board with no "to" station: every departure from one station."""

import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import app

NOW = datetime(2026, 12, 15, 13, 38)


def service(n, minutes, ends_here=False, call_type="ADVERTISED_OPEN"):
    when = (NOW + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S")
    block = {"scheduleAdvertised": when, "realtimeForecast": when, "isCancelled": False}
    temporal = {"arrival": block, "scheduledCallType": call_type}
    if not ends_here:
        temporal["departure"] = block
    return {"temporalData": temporal, "destination": [],
            "scheduleMetadata": {"uniqueIdentity": f"gb-nr:T{n}:2026-12-15"}}


def point(station, time, live, status="future", current=False):
    return {"station": station, "time": time, "liveTime": live, "arrivalTime": None,
            "arrivalLiveTime": None, "arrivalCancelled": False, "status": status, "isCurrent": current}


class AllDeparturesTests(unittest.TestCase):
    def setUp(self):
        app._journey_cache.clear()
        self.addCleanup(app._journey_cache.clear)
        clock = patch.object(app, "_board_now", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)

    def fetch(self, services, to=""):
        with patch.object(app, "fetch_rtt_services", return_value=services):
            return app.fetch_and_normalize_trains({"from": "HPL", "to": to})

    def test_no_destination_filter_is_sent(self):
        self.assertNotIn("filterTo", app.build_rtt_params({"from": "HPL", "to": ""}, now=NOW))
        self.assertEqual(app.build_rtt_params({"from": "HPL", "to": "MBR"}, now=NOW)["filterTo"], "MBR")

    def test_trains_that_end_here_are_left_out(self):
        # Even if RTT doesn't mark the last stop as set down only.
        trains = self.fetch([service(1, 5), service(2, 6, ends_here=True),
                             service(3, 7, ends_here=True, call_type="ADVERTISED_SET_DOWN")])
        self.assertEqual([t["uniqueIdentity"] for t in trains], ["gb-nr:T1:2026-12-15"])

    def test_shows_ten_trains_like_a_route_and_checks_the_first_five(self):
        services = [service(n, n) for n in range(1, 31)]
        self.assertEqual(len(self.fetch(services, to="MBR")), 10)
        trains = self.fetch(services)
        self.assertEqual(len(trains), 10)
        with patch.object(app, "fetch_calling_points", return_value=[]) as fetch:
            app.with_journey_arrivals(trains, {"from": "HPL", "to": ""})
        self.assertEqual(fetch.call_count, 5)

    def test_past_cancelled_trains_dont_take_a_place(self):
        services = [service(n, n - 5) for n in range(1, 5)]  # 1 to 4 minutes ago
        services += [service(n, n) for n in range(5, 31)]
        for cancelled in (0, 2, 5):  # two past their time, and one still to come
            services[cancelled]["temporalData"]["departure"]["isCancelled"] = True
        for gone in (1, 3):
            services[gone]["temporalData"]["departure"]["realtimeActual"] = "2026-12-15T13:37:00"
        with patch.object(app, "scheduled_service_destination", return_value="Leeds"):
            trains = self.fetch(services)
        self.assertEqual([t["uniqueIdentity"].split(":")[1] for t in trains],
                         ["T1", "T3", *(f"T{n}" for n in range(5, 15))])
        self.assertEqual([t["status"] for t in trains].count("Cancelled"), 3)
        self.assertEqual([t["id"] for t in trains], list(range(1, 13)))

    def test_only_the_last_five_past_cancelled_trains(self):
        services = [service(n, n - 10) for n in range(1, 31)]  # T1 to T9 are past
        for past in services[:8]:
            past["temporalData"]["departure"]["isCancelled"] = True
        with patch.object(app, "scheduled_service_destination", return_value="Leeds") as lookup:
            trains = self.fetch(services)
        # T9 wasn't cancelled: not recorded leaving, so it's one of the ten.
        self.assertEqual([t["uniqueIdentity"].split(":")[1] for t in trains], [f"T{n}" for n in range(4, 19)])
        self.assertEqual(lookup.call_count, 5)

    def journeys(self, points, minutes=13):
        trains = self.fetch([service(1, minutes)])
        with patch.object(app, "fetch_calling_points", return_value=points):
            return app.with_journey_arrivals(trains, {"from": "HPL", "to": ""})

    def test_train_not_recorded_up_the_line_reads_delayed(self):
        [train] = self.journeys([
            point("Newcastle", "13:04", "13:05", status="departed"),
            point("Heworth", "13:11", "13:11"),
            point("Hartlepool", "13:51", "13:51", current=True),
            point("Middlesbrough", "14:22", "14:22"),
        ])
        self.assertEqual((train["status"], train["expected"]), ("Delayed", "Delayed"))
        self.assertEqual(train["notReportedAt"], "Heworth")
        self.assertIsNone(train["arrivalSort"])

    def test_train_recorded_further_on_has_left(self):
        self.assertEqual(self.journeys([
            point("Hartlepool", "13:36", "13:36", current=True),
            point("Seaton Carew", "13:41", "13:37", status="departed"),
        ], minutes=-2), [])

    def test_train_running_normally_is_untouched(self):
        [train] = self.journeys([
            point("Newcastle", "13:04", "13:05", status="departed"),
            point("Sunderland", "13:40", "13:40"),
            point("Hartlepool", "13:51", "13:51", current=True),
        ])
        self.assertEqual(train["expected"], "On time")


if __name__ == "__main__":
    unittest.main()
