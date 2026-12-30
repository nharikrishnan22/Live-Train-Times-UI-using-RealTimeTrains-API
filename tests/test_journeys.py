"""Journeys with changes: picking the trains, saying whether each change still
works, and how many RTT requests that takes."""

import unittest
from datetime import datetime, timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import app
import journeys

DAY = "2026-12-15"
NAMES = {"KGX": "London Kings Cross", "PAD": "London Paddington", "YRK": "York", "SCA": "Scarborough",
         "LDS": "Leeds", "HGT": "Harrogate", "BRI": "Bristol Temple Meads"}


def at(hhmm):
    return datetime.fromisoformat(f"{DAY}T{hhmm}:00")


class FakeRtt:
    """RTT's location and service answers for a small made-up timetable, with
    a clock, delays and cancellations to set. Keeps every request made."""

    def __init__(self, now):
        self.now = at(now)
        self.trains, self.late, self.cancelled = {}, {}, set()
        self.requests = []
        self.error = None

    def add(self, uid, *calls, operator="GR", mode="TRAIN"):
        self.trains[f"gb-nr:{uid}:{DAY}"] = {"calls": [(code, at(t)) for code, t in calls], "operator": operator, "mode": mode}

    def location(self, uid, i):
        train = self.trains[uid]
        code, due = train["calls"][i]
        live = due + timedelta(minutes=self.late.get(uid.split(":")[1], 0))
        block = {"scheduleAdvertised": due.isoformat(), "isCancelled": uid.split(":")[1] in self.cancelled}
        if train["mode"] == "TRAIN":
            block["realtimeForecast"] = live.isoformat()
            if live <= self.now and not block["isCancelled"]:
                block["realtimeActual"] = live.isoformat()
        temporal = {}
        if i:
            temporal["arrival"] = dict(block)
        if i < len(train["calls"]) - 1:
            temporal["departure"] = dict(block)
        return {"temporalData": temporal, "locationMetadata": {"platform": {"planned": str(i + 1)}},
                "location": {"description": NAMES.get(code, code), "shortCodes": [code]}}

    def get(self, url, what):
        self.requests.append(what)
        if self.error:
            raise self.error
        query = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        if what == "service":
            uid = query["uniqueIdentity"]
            return {"service": {"locations": [self.location(uid, i) for i in range(len(self.trains[uid]["calls"]))]}}
        start = datetime.fromisoformat(query["timeFrom"])
        end = start + timedelta(minutes=int(query["timeWindow"]))
        found = []
        for uid, train in self.trains.items():
            codes = [code for code, _ in train["calls"]]
            a, b = query.get("filterFrom", query["code"]), query.get("filterTo", query["code"])
            if a not in codes or b not in codes or codes.index(a) >= codes.index(b):
                continue
            here = codes.index(query["code"])
            if start <= train["calls"][here][1] <= end:
                found.append({**self.location(uid, here),
                              "scheduleMetadata": {"uniqueIdentity": uid, "modeType": train["mode"],
                                                   "operator": {"code": train["operator"], "name": train["operator"]}},
                              "destination": [{"location": {"description": NAMES.get(codes[-1], codes[-1])}}]})
        return {"services": found}


class JourneyTestCase(unittest.TestCase):
    def setUp(self):
        self.rtt = rtt = FakeRtt("15:12")
        rtt.add("E1500", ("KGX", "15:00"), ("DON", "16:36"), ("YRK", "16:58"), ("EDB", "19:28"))
        rtt.add("E1530", ("KGX", "15:30"), ("DON", "17:06"), ("YRK", "17:28"), ("EDB", "19:58"))
        rtt.add("E1600", ("KGX", "16:00"), ("DON", "17:36"), ("YRK", "17:58"), ("EDB", "20:28"))
        rtt.add("T1742", ("LDS", "17:18"), ("YRK", "17:42"), ("SCA", "18:31"), operator="TP")
        rtt.add("T1842", ("LDS", "18:18"), ("YRK", "18:42"), ("SCA", "19:31"), operator="TP")
        rtt.add("N1759", ("YRK", "17:59"), ("HGT", "18:37"), ("LDS", "19:14"), operator="NT")
        rtt.add("T1807", ("SCA", "17:15"), ("YRK", "18:07"), ("LDS", "18:31"), operator="TP")
        rtt.add("W1530", ("BRI", "15:30"), ("PAD", "17:07"), operator="GW")
        rtt.add("E1800", ("KGX", "18:00"), ("YRK", "19:58"))
        rtt.add("E1830", ("KGX", "18:30"), ("YRK", "20:28"))

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return rtt.now

        self.sent = []
        self.clear()
        self.addCleanup(self.clear)
        for target, name, value in ((app, "rtt_get", rtt.get), (app, "datetime", Clock), (app, "RTT_TOKEN", "x"),
                                    (app.socketio, "emit", lambda event, data=None, to=None: self.sent.append((event, data)))):
            patcher = patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def clear(self):
        app._service_cache.clear()
        app._options_cache.clear()
        app.active_journeys.clear()

    def track(self, *stations, out=None, minutes=None, leaving="15:30", day="today", picks=()):
        changes = len(stations) - 2
        with patch.object(journeys, "MAX_CHANGES", 4):
            wanted, error = journeys.clean_request(
                {"stations": list(stations), "out": out or [None] * changes, "min": minutes or [10] * changes,
                 "leaving": leaving, "day": day}, NAMES, self.rtt.now)
        self.assertIsNone(error)
        journey = app.active_journeys["tab"] = app.Journey("tab", wanted, NAMES, picks)
        journey.refresh()
        return journey

    def refresh(self, journey):
        app._service_cache.clear()
        journey.refresh()
        return self.update()

    def update(self):
        return next(data for event, data in reversed(self.sent) if event == "journey_update")

    def error(self):
        return next((data["message"] for event, data in reversed(self.sent) if event == "journey_error"), None)

    def times(self):
        return [leg["time"] for leg in self.update()["legs"]]


class PlanningTests(JourneyTestCase):
    def test_next_train_from_the_time_and_a_connection(self):
        self.track("KGX", "YRK", "SCA")
        update = self.update()
        self.assertEqual(self.times(), ["15:30", "17:42"])
        self.assertEqual([c and (c["state"], c["gap"]) for c in update["changes"]], [None, ("ok", 14)])
        self.assertEqual((update["minutes"], update["date"]), (181, DAY))
        self.assertEqual([p["station"] for p in update["legs"][0]["points"]], ["London Kings Cross", "DON", "York"])
        self.assertEqual((update["legs"][0]["destination"], update["legs"][0]["arrival"]), ("EDB", "17:28"))

    def test_stops_before_and_after_their_part_of_the_trip(self):
        self.track("KGX", "YRK", "SCA")
        self.assertEqual([[[p["station"] for p in leg[part]] for part in ("before", "after")] for leg in self.update()["legs"]],
                         [[[], ["EDB"]], [["Leeds"], []]])

    def test_time_between_trains_takes_the_next(self):
        self.track("KGX", "YRK", "SCA", leaving="15:29")
        self.assertEqual(self.times()[0], "15:30")

    def test_minimum_change_time(self):
        self.track("KGX", "YRK", "SCA", minutes=[15])
        self.assertEqual(self.times(), ["15:30", "18:42"])

    def test_direct(self):
        self.track("KGX", "YRK")
        self.assertEqual((self.times(), self.update()["changes"]), (["15:30"], [None]))

    def test_journey_time_is_the_timetabled_one_when_late(self):
        self.rtt.late = {"E1530": 19}
        self.track("KGX", "YRK")
        update = self.update()
        self.assertEqual((update["legs"][0]["arrival"], update["minutes"], update["legs"][0]["minutes"]), ("17:47", 118, 118))

    def test_connection_that_arrives_first_not_leaves_first(self):
        self.track("KGX", "YRK", "LDS")
        self.assertEqual(self.times()[1], "18:07")

    def test_more_than_one_change(self):
        self.track("BRI", "PAD", "YRK", "LDS", out=["KGX", None], minutes=[50, 10], leaving="15:30")
        self.assertIn("No direct trains from York to Leeds", self.error())
        self.rtt.add("T2015", ("YRK", "20:15"), ("LDS", "20:40"))
        app._options_cache.clear()
        self.track("BRI", "PAD", "YRK", "LDS", out=["KGX", None], minutes=[50, 10])
        self.assertEqual(self.times(), ["15:30", "18:00", "20:15"])

    def test_skips_cancelled_trains(self):
        self.rtt.cancelled = {"E1530"}
        self.track("KGX", "YRK", "SCA")
        self.assertEqual(self.times(), ["16:00", "18:42"])

    def test_tomorrows_train_isnt_overdue(self):
        # Asked the evening before: by the clock alone 15:30 looks long gone.
        self.rtt.now = at("22:18") - timedelta(days=1)
        self.track("KGX", "YRK", "SCA", day="tomorrow")
        update = self.update()
        self.assertEqual([(l["time"], l["status"], l["arrival"]) for l in update["legs"]],
                         [("15:30", "On time", "17:28"), ("17:42", "On time", "18:31")])
        self.assertTrue(all(l["upcoming"] for l in update["legs"]))

    def test_passes_over_one_cancelled_since_the_list(self):
        self.track("KGX", "YRK", "SCA")
        self.rtt.cancelled = {"T1742"}
        app._service_cache.clear()
        self.track("KGX", "YRK", "SCA")
        self.assertEqual(self.times(), ["15:30", "18:42"])

    def test_no_direct_trains(self):
        self.track("KGX", "SCA")
        self.assertEqual(self.error(), "No direct trains from London Kings Cross to Scarborough in the 6 hours after 15:30.")
        self.assertEqual(app.active_journeys, {})

    def test_keeps_picked_trains_after_a_reconnect(self):
        self.track("KGX", "YRK", "SCA", picks=[f"gb-nr:E1600:{DAY}", f"gb-nr:T1842:{DAY}"])
        self.assertEqual(self.times(), ["16:00", "18:42"])


class ChangeTests(JourneyTestCase):
    def after(self, late=None, cancelled=(), **track):
        journey = self.track(*track.pop("stations", ("KGX", "YRK", "SCA")), **track)
        self.rtt.late, self.rtt.cancelled = late or {}, set(cancelled)
        app._options_cache.clear()
        return journey, self.refresh(journey)

    def test_short(self):
        _, update = self.after({"E1530": 8})
        self.assertEqual((update["changes"][1]["state"], update["changes"][1]["gap"]), ("short", 6))
        self.assertNotIn("next", update["changes"][1])
        self.assertEqual((update["legs"][0]["expected"], update["legs"][0]["arrival"]), ("Exp 15:38", "17:36"))

    def test_missed_suggests_the_next(self):
        journey, update = self.after({"E1530": 25})
        self.assertEqual(update["changes"][1]["state"], "missed")
        self.assertEqual(update["changes"][1]["next"], {"time": "18:42", "to": "Scarborough", "arrival": "19:31"})
        self.assertIsNone(update["minutes"])
        journey.change(1, 0)
        self.assertEqual((self.times(), self.update()["changes"][1]["state"]), (["15:30", "18:42"], "ok"))

    def test_arriving_as_it_leaves_is_missed(self):
        self.assertEqual(self.after({"E1530": 14})[1]["changes"][1]["state"], "missed")

    def test_late_connection_can_still_be_caught(self):
        self.assertEqual(self.after({"E1530": 25, "T1742": 30})[1]["changes"][1]["gap"], 19)

    def test_cancelled_connection(self):
        update = self.after(cancelled=["T1742"])[1]
        self.assertTrue(update["changes"][1]["cancelled"])
        self.assertEqual((update["legs"][1]["status"], update["changes"][1]["next"]["time"]), ("Cancelled", "18:42"))
        self.assertEqual(update["legs"][1]["platform"], "—")

    def test_cancelled_first_train(self):
        journey, update = self.after(cancelled=["E1530"])
        self.assertEqual([c["state"] for c in update["changes"]], ["missed", "waits"])
        self.assertEqual(update["changes"][0]["next"]["time"], "16:00")
        journey.change(0, 0)
        self.assertEqual(self.times(), ["16:00", "18:42"])

    def test_nothing_later(self):
        update = self.after({"E1530": 90})[1]
        self.assertEqual(update["changes"][1]["state"], "missed")
        self.assertNotIn("next", update["changes"][1])

    def test_across_london_short_is_missed(self):
        across = {"stations": ("BRI", "PAD", "YRK"), "out": ["KGX"], "minutes": [50]}
        self.assertEqual(self.after(**across)[1]["changes"][1]["gap"], 53)
        self.clear()
        update = self.after({"W1530": 8}, **across)[1]
        self.assertEqual((update["changes"][1]["state"], update["changes"][1]["gap"]), ("missed", 45))
        self.assertEqual(update["changes"][1]["next"]["time"], "18:30")
        self.assertEqual((update["legs"][0]["to"], update["legs"][1]["from"]), ("London Paddington", "London Kings Cross"))


class EarlierLaterTests(JourneyTestCase):
    def can(self):
        return [(leg["canEarlier"], leg["canLater"]) for leg in self.update()["legs"]]

    def test_earlier_connection_only_if_it_can_be_caught(self):
        journey = self.track("KGX", "YRK", "SCA")
        self.assertEqual(self.can(), [(False, True), (False, True)])  # the 15:00 has gone
        journey.change(1, 1)
        self.assertEqual((self.times()[1], self.can()[1]), ("18:42", (True, False)))
        journey.change(1, -1)
        self.assertEqual(self.times()[1], "17:42")

    def test_impossible_earlier_is_refused(self):
        journey = self.track("KGX", "YRK", "SCA")
        journey.change(1, 1)
        self.rtt.late = {"E1530": 8}
        self.assertEqual(self.refresh(journey)["legs"][1]["canEarlier"], False)
        journey.change(1, -1)
        self.assertEqual(self.times()[1], "18:42")
        self.assertIsNotNone(self.error())

    def test_later_first_train_moves_the_connection(self):
        journey = self.track("KGX", "YRK", "SCA")
        journey.change(0, 1)
        self.assertEqual(self.times(), ["16:00", "18:42"])

    def test_no_connection_keeps_the_journey(self):
        journey = self.track("BRI", "PAD", "YRK", out=["KGX"], minutes=[50])
        self.rtt.add("W1900", ("BRI", "19:00"), ("PAD", "20:37"))
        app._options_cache.clear()
        journey = self.track("BRI", "PAD", "YRK", out=["KGX"], minutes=[50])
        journey.change(0, 1)
        self.assertEqual(self.times(), ["15:30", "18:00"])
        self.assertIn("No direct trains", self.error())

    def test_not_once_it_has_left(self):
        journey = self.track("KGX", "YRK", "SCA")
        self.rtt.now = at("15:40")
        update = self.refresh(journey)
        self.assertTrue(update["legs"][0]["departed"])
        self.assertEqual(self.can()[0], (False, False))


class FailureTests(JourneyTestCase):
    def test_keeps_the_last_times(self):
        journey = self.track("KGX", "YRK", "SCA")
        self.rtt.error = RuntimeError("down")
        update = self.refresh(journey)
        self.assertEqual((len(update["legs"]), update["error"]), (2, app.REFRESH_ERROR_MESSAGE))
        self.assertLess(journey.next_refresh, float("inf"))

    def test_first_load_is_tried_again(self):
        self.rtt.error = app.RttRateLimitedError("429", 30)
        journey = self.track("KGX", "YRK", "SCA")
        self.assertEqual((self.update()["legs"], self.update()["retryTotal"]), ([], 30))
        self.rtt.error = None
        journey.next_refresh = 0
        self.assertEqual(app.journeys_due(), [journey])
        journey.refresh()
        self.assertEqual(self.times(), ["15:30", "17:42"])

    def test_nothing_sent_once_dropped(self):
        journey = self.track("KGX", "YRK", "SCA")
        app.drop_journey("tab")
        self.sent.clear()
        journey.refresh()
        self.assertEqual(self.sent, [])


class RequestCountTests(JourneyTestCase):
    def test_planning(self):
        self.track("KGX", "YRK", "SCA")
        self.assertEqual((self.rtt.requests.count("location"), self.rtt.requests.count("service")), (4, 2))

    def test_refreshing_is_one_a_train(self):
        journey = self.track("KGX", "YRK", "SCA")
        self.rtt.requests.clear()
        self.refresh(journey)
        self.assertEqual(self.rtt.requests, ["service", "service"])

    def test_changing_a_train_reuses_the_lists(self):
        journey = self.track("KGX", "YRK", "SCA")
        self.rtt.requests.clear()
        journey.change(1, 1)
        self.assertEqual(self.rtt.requests, ["service"])

    def test_stops_when_all_have_arrived(self):
        journey = self.track("KGX", "YRK", "SCA")
        self.rtt.now = at("18:40")
        self.refresh(journey)
        self.assertEqual((journey.next_refresh, app.journeys_due()), (float("inf"), []))

    def test_missed_change_doesnt_keep_asking_for_lists(self):
        journey = self.track("KGX", "YRK", "SCA")
        self.rtt.late = {"E1530": 25}
        self.rtt.requests.clear()
        for _ in range(5):
            self.refresh(journey)
        # One new pair, as they now need trains from an hour later.
        self.assertEqual(self.rtt.requests.count("location"), 2)

    def test_gives_up_on_cancelled_and_unrecorded_trains(self):
        leg = {"arrived": False, "cancelled": True, "departed": False, "depLive": at("15:30"), "arrLive": at("17:28")}
        self.assertEqual(journeys.leg_refresh_seconds(leg, at("15:40")), 300)
        for cancelled in (True, False):
            leg["cancelled"] = cancelled
            self.assertIsNone(journeys.leg_refresh_seconds(leg, at("18:28")))
        self.assertLessEqual(journeys.leg_refresh_seconds(leg, at("18:27")), 90)

    def test_less_often_the_further_away(self):
        def every(now, departed=False):
            return journeys.leg_refresh_seconds({"arrived": False, "cancelled": False, "departed": departed, "depLive": at("15:30"),
                                                 "arrLive": at("17:28")}, at(now))
        for t, most in (("14:00", 300), ("14:45", 240), ("15:10", 150), ("15:20", 90), ("15:35", 90)):
            # No longer than that, but timed to land just after it leaves.
            self.assertTrue(most / 2 <= every(t) <= most, t)
        self.assertEqual([every(t, True) for t in ("15:35", "17:20")], [300, 90])


class RequestCleaningTests(unittest.TestCase):
    NOW = at("15:12")

    def clean(self, **changes):
        data = {"stations": ["KGX", "YRK", "SCA"], "out": [None], "min": [10], "leaving": "15:30", **changes}
        return journeys.clean_request(data, NAMES, self.NOW)

    def test_good(self):
        wanted, error = self.clean(out=["yrk"])
        self.assertIsNone(error)
        self.assertEqual((wanted["out"], wanted["leaving"]), ([None], at("15:30")))

    def test_up_to_three_changes(self):
        stations = ["KGX", "YRK", "LDS", "HGT", "SCA"]
        for n in range(4):
            wanted, error = self.clean(stations=stations[:n + 2], out=[None] * n, min=[5] * n)
            self.assertIsNone(error)
            self.assertEqual(len(wanted["min"]), n)

    def test_bad(self):
        for changes in ({"stations": ["KGX"]}, {"stations": ["KGX", "YRK", "LDS", "HGT", "BRI", "SCA"], "out": [None] * 4, "min": [5] * 4},
                        {"stations": ["KGX", "", "SCA"]}, {"stations": ["KGX", "ZZZ", "SCA"]}, {"out": ["ZZZ"]}, {"out": []},
                        {"min": [""]}, {"min": [0]}, {"min": [999]}, {"leaving": ""}, {"leaving": "25:00"},
                        {"stations": ["KGX", "KGX", "SCA"]}, {"stations": "KGX"}, {"stations": [["KGX"], {}, 3]}):
            wanted, error = self.clean(**changes)
            self.assertIsNone(wanted, changes)
            self.assertTrue(error, changes)
        self.assertIsNotNone(journeys.clean_request(None, NAMES, self.NOW)[1])

    def test_which_day(self):
        for day, days in (("today", 0), ("tomorrow", 1), (None, 0)):
            for leaving in ("08:00", "23:50"):
                self.assertEqual(self.clean(day=day, leaving=leaving)[0]["leaving"], at(leaving) + timedelta(days=days))
        # The last day of a month.
        self.assertEqual(journeys.resolve_leaving("08:00", "tomorrow", datetime(2026, 12, 31, 15)), datetime(2027, 1, 1, 8))
        self.assertEqual(self.clean(leavingAt=f"{DAY}T09:00:00")[0]["leaving"], at("09:00"))


class SocketTests(JourneyTestCase):
    def setUp(self):
        super().setUp()
        stops = [{"shortCode": code, "description": name} for code, name in NAMES.items()]
        for name, value in (("get_stops", lambda: stops), ("start_background_thread", lambda: None),
                            ("route_change_limiter", app.RateLimiter(100, 60)), ("journey_limiter", app.RateLimiter(100, 60))):
            patcher = patch.object(app, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(app.socketio, "start_background_task", lambda work, *args: work(*args))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.tab = app.socketio.test_client(app.app, auth={"journey": True})
        self.addCleanup(lambda: self.tab.is_connected() and self.tab.disconnect())

    def ask(self, **changes):
        self.tab.emit("track_journey", {"stations": ["KGX", "YRK", "SCA"], "out": [None], "min": [10],
                                        "leaving": "15:30", **changes})

    def test_track_change_and_leave(self):
        self.assertEqual(self.sent, [])  # no "no_route" on the Journey tab
        self.ask()
        self.assertEqual(self.times(), ["15:30", "17:42"])
        self.tab.emit("change_journey", {"leg": 0, "by": 1})
        self.assertEqual(self.times(), ["16:00", "18:42"])
        for bad in (None, {}, {"leg": 9, "by": 1}, {"leg": 0, "by": 5}, {"leg": "0", "by": 1}, {"leg": True, "by": 1}):
            self.tab.emit("change_journey", bad)
        self.assertEqual(self.times(), ["16:00", "18:42"])
        self.tab.disconnect()
        self.assertEqual(app.active_journeys, {})

    def test_bad_request(self):
        self.ask(stations=["KGX", "", "SCA"])
        self.assertEqual((self.error(), app.active_journeys), ("Pick every station from the suggestions.", {}))

    def test_too_many_journeys(self):
        with patch.object(app, "MAX_ACTIVE_JOURNEYS", 0):
            self.ask()
        self.assertEqual(self.error(), app.BUSY_MESSAGE)

    def test_board_and_journey_replace_each_other(self):
        self.ask()
        self.tab.emit("set_route", {"from": "KGX", "to": "YRK"})
        self.assertEqual((app.active_journeys, len(app.viewer_routes)), ({}, 1))
        self.tab.emit("leave_board")
        self.assertEqual(app.viewer_routes, {})
        app.boards.clear()


if __name__ == "__main__":
    unittest.main()
