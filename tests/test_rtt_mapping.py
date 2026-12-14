import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import app
from app import build_rtt_params, normalize_calling_point, normalize_service_to_train


class RttMappingTests(unittest.TestCase):
    def test_normalize_service_to_train_handles_delay_and_cancelled(self):
        service = {
            "temporalData": {
                "departure": {
                    "scheduleAdvertised": "2026-07-12T15:37:03.861Z",
                    "realtimeAdvertisedLateness": 5,
                    "realtimeNoReport": False,
                    "isCancelled": False,
                }
            },
            "destination": [
                {
                    "location": {
                        "description": "Birmingham New Street",
                    }
                }
            ],
            "locationMetadata": {
                "platform": {"actual": "5"},
            },
            "scheduleMetadata": {
                "uniqueIdentity": "gb-nr:ABC123:2026-07-12",
            },
        }

        train = normalize_service_to_train(service, 7)

        self.assertEqual(train["id"], 7)
        self.assertEqual(train["destination"], "Birmingham New Street")
        self.assertEqual(train["platform"], "5")
        self.assertEqual(train["status"], "Delayed")
        self.assertEqual(train["expected"], "Exp 15:42")
        self.assertEqual(train["time"], "15:37")

    def test_normalize_service_to_train_handles_cancelled(self):
        service = {
            "temporalData": {
                "arrival": {
                    "scheduleAdvertised": "2026-07-12T12:05:00.000Z",
                    "isCancelled": True,
                }
            },
            "destination": [{"location": {"description": "Reading"}}],
            "locationMetadata": {"platform": {"planned": "3"}},
            "scheduleMetadata": {"uniqueIdentity": "gb-nr:XYZ999"},
        }

        train = normalize_service_to_train(service, 11)

        self.assertEqual(train["status"], "Cancelled")
        self.assertEqual(train["expected"], "Cancelled")
        # No platform for a cancelled train, even with a planned one.
        self.assertEqual(train["platform"], "—")
        self.assertFalse(train["platformEstimated"])
        self.assertEqual(train["time"], "12:05")

    def test_normalize_service_to_train_checks_arrival_block_for_lateness(self):
        service = {
            "temporalData": {
                "departure": {
                    "scheduleAdvertised": "2026-07-12T14:20:00.000Z",
                    "realtimeNoReport": True,
                },
                "arrival": {
                    "scheduleAdvertised": "2026-07-12T14:20:00.000Z",
                    "realtimeAdvertisedLateness": 9,
                    "isCancelled": False,
                },
            },
            "destination": [{"location": {"description": "Leeds"}}],
            "locationMetadata": {"platform": {"actual": "8"}},
        }

        train = normalize_service_to_train(service, 12)

        self.assertEqual(train["status"], "Delayed")
        self.assertEqual(train["expected"], "Exp 14:29")
        self.assertEqual(train["platform"], "8")

    def test_prefers_departure_time_over_arrival_time(self):
        service = {
            "temporalData": {
                "arrival": {
                    "scheduleAdvertised": "2026-07-12T18:10:00.000Z",
                },
                "departure": {
                    "scheduleAdvertised": "2026-07-12T15:37:03.861Z",
                },
            },
            "destination": [{"location": {"description": "York"}}],
            "locationMetadata": {"platform": {"planned": "2"}},
        }

        train = normalize_service_to_train(service, 13)

        self.assertEqual(train["time"], "15:37")
        self.assertEqual(train["destination"], "York")

    def test_uses_departure_forecast_for_delay_minutes(self):
        service = {
            "temporalData": {
                "departure": {
                    "scheduleAdvertised": "2026-07-12T20:41:00",
                    "realtimeForecast": "2026-07-12T20:52:00",
                    "isCancelled": False,
                },
                "arrival": {
                    "scheduleAdvertised": "2026-07-12T20:35:00",
                    "realtimeForecast": "2026-07-12T20:34:00",
                    "isCancelled": False,
                },
            },
            "destination": [{"location": {"description": "London Paddington"}}],
            "locationMetadata": {"platform": {"planned": "10"}},
        }

        train = normalize_service_to_train(service, 14)

        self.assertEqual(train["status"], "Delayed")
        self.assertEqual(train["expected"], "Exp 20:52")
        self.assertEqual(train["time"], "20:41")
        self.assertEqual(train["_delay_minutes"], 11)

    def test_build_rtt_params_includes_lookback_and_future_window(self):
        # RTT's location endpoint takes a start (timeFrom) plus a length in
        # minutes (timeWindow) - there is no end-time parameter. The window
        # is widened by the lookback so it still reaches as far ahead.
        now = datetime(2026, 7, 12, 20, 0, 0)
        route = {"from": "SHF", "to": "BNY"}

        with patch.object(app, "RTT_TIME_FROM", None), \
                patch.object(app, "RTT_LOOKBACK_MINUTES", 30), \
                patch.object(app, "RTT_TIME_WINDOW", 180):
            params = build_rtt_params(now=now, route=route)

        self.assertEqual(params["code"], "SHF")
        self.assertEqual(params["filterTo"], "BNY")

        self.assertEqual(params["timeFrom"], "2026-07-12T19:30:00")
        self.assertEqual(params["timeWindow"], "210")
        self.assertNotIn("timeTo", params)


class CancelledDestinationTests(unittest.TestCase):
    def setUp(self):
        app.scheduled_service_destination.cache_clear()
        self.addCleanup(app.scheduled_service_destination.cache_clear)
        # Pin the board clock before the 19:50 service, so it's still due.
        clock = patch.object(app, "_board_now", return_value=datetime(2026, 10, 6, 19, 30))
        clock.start()
        self.addCleanup(clock.stop)
        self.service = {
            "temporalData": {"departure": {
                "scheduleAdvertised": "2026-10-06T19:50:00",
                "isCancelled": True,
            }},
            "destination": [{"location": {"description": "Banbury"}}],
            "scheduleMetadata": {"uniqueIdentity": "gb-nr:TEST:2026-10-06"},
        }

    def test_cancelled_card_keeps_scheduled_final_destination(self):
        points = [
            {"station": "Banbury", "status": "cancelled", "isDestination": False},
            {"station": "Bournemouth", "status": "cancelled", "isDestination": True},
        ]
        with patch.object(app, "fetch_rtt_services", return_value=[self.service]), \
             patch.object(app, "fetch_calling_points", return_value=points) as details:
            first = app.fetch_and_normalize_trains()[0]
            second = app.fetch_and_normalize_trains()[0]
        self.assertEqual(first["destination"], "Bournemouth")
        self.assertEqual(second["destination"], "Bournemouth")
        self.assertEqual(first["status"], "Cancelled")
        self.assertEqual(first["time"], "19:50")
        details.assert_called_once_with("gb-nr:TEST:2026-10-06")

    def test_active_train_keeps_listing_destination_without_detail_request(self):
        self.service["temporalData"]["departure"]["isCancelled"] = False
        with patch.object(app, "fetch_rtt_services", return_value=[self.service]), \
             patch.object(app, "fetch_calling_points") as details:
            train = app.fetch_and_normalize_trains()[0]
        self.assertEqual(train["destination"], "Banbury")
        details.assert_not_called()

    def test_detail_failure_keeps_board_available_and_retries(self):
        with patch.object(app, "fetch_rtt_services", return_value=[self.service]), \
             patch.object(app, "fetch_calling_points", side_effect=[
                 RuntimeError("Detail unavailable"),
                 [{"station": "Bournemouth", "isDestination": True}],
             ]) as details:
            first = app.fetch_and_normalize_trains()[0]
            second = app.fetch_and_normalize_trains()[0]
        self.assertEqual(first["destination"], "Banbury")
        self.assertEqual(second["destination"], "Bournemouth")
        self.assertEqual(details.call_count, 2)

    def test_empty_detail_is_retried_instead_of_cached(self):
        with patch.object(app, "fetch_rtt_services", return_value=[self.service]), \
             patch.object(app, "fetch_calling_points", side_effect=[
                 [], [{"station": "Bournemouth", "isDestination": True}],
             ]):
            first = app.fetch_and_normalize_trains()[0]
            second = app.fetch_and_normalize_trains()[0]
        self.assertEqual(first["destination"], "Banbury")
        self.assertEqual(second["destination"], "Bournemouth")


class CallingPointTests(unittest.TestCase):
    def point(self, timing, now=None, block="departure"):
        return normalize_calling_point(
            {"temporalData": {block: timing}, "location": {"description": "Reading"}},
            now or datetime(2026, 10, 6, 12, 0),
        )

    def test_passed_stop_uses_actual_even_when_early_or_on_time(self):
        for actual in ["11:28", "11:30", "11:35"]:
            with self.subTest(actual=actual):
                point = self.point({
                    "scheduleAdvertised": "2026-10-06T11:30:00",
                    "realtimeActual": f"2026-10-06T{actual}:00",
                    "realtimeForecast": "2026-10-06T11:40:00",
                })
                self.assertEqual(point["liveTime"], actual)
                self.assertEqual(point["expected"], actual)
                self.assertEqual(point["status"], "departed")
                self.assertEqual(point["time"], "11:30")

    def test_delayed_upcoming_stop_is_not_passed_when_schedule_elapses(self):
        point = self.point({
            "scheduleAdvertised": "2026-10-06T11:55:00",
            "realtimeForecast": "2026-10-06T12:10:00",
        })
        self.assertEqual(point["liveTime"], "12:10")
        self.assertEqual(point["status"], "future")

    def test_elapsed_forecast_is_not_confirmation_of_departure(self):
        point = self.point({"realtimeForecast": "2026-10-06T11:55:00"})
        self.assertEqual(point["status"], "future")

    def test_missing_live_time_does_not_substitute_schedule(self):
        point = self.point({"scheduleAdvertised": "2026-10-06T12:10:00"})
        self.assertIsNone(point["liveTime"])

    def test_actual_without_schedule_and_timezone_aware_times(self):
        point = self.point(
            {"realtimeActual": "2026-10-06T11:55:00Z"},
            now=datetime(2026, 10, 6, 12, 0, tzinfo=timezone.utc),
            block="arrival",
        )
        self.assertEqual(point["liveTime"], "11:55")
        self.assertEqual(point["status"], "departed")

    def test_cancelled_stop_does_not_show_a_live_time(self):
        point = self.point({
            "isCancelled": True,
            "realtimeForecast": "2026-10-06T12:10:00",
        })
        self.assertIsNone(point["liveTime"])
        self.assertEqual(point["status"], "cancelled")
        self.assertEqual(point["expected"], "Cancelled")

    def test_arrival_at_curtailment_stop_is_kept_despite_cancelled_departure(self):
        point = normalize_calling_point({
            "location": {"description": "Banbury"},
            "temporalData": {
                "arrival": {
                    "scheduleAdvertised": "2026-10-06T18:55:00",
                    "realtimeActual": "2026-10-06T19:01:00",
                },
                "departure": {
                    "scheduleAdvertised": "2026-10-06T18:56:00",
                    "isCancelled": True,
                },
            },
        }, datetime(2026, 10, 6, 20, 0))
        self.assertEqual(point["station"], "Banbury")
        self.assertEqual(point["status"], "arrived")
        self.assertTrue(point["isTerminated"])
        self.assertEqual(point["time"], "18:55")
        self.assertEqual(point["liveTime"], "19:01")
        self.assertEqual(point["actual"], "19:01")
        self.assertEqual(point["expected"], "19:01")

    def test_train_held_at_an_earlier_stop_is_flagged_there(self):
        # Real RTT data: held at Leicester well past its (stale) forecast.
        point = normalize_calling_point({
            "location": {"description": "Leicester"},
            "temporalData": {
                "arrival": {
                    "scheduleAdvertised": "2026-12-12T23:42:00",
                    "realtimeActual": "2026-12-13T01:09:00",
                },
                "departure": {
                    "scheduleAdvertised": "2026-12-12T23:43:00",
                    "realtimeForecast": "2026-12-13T01:09:00",
                },
                "status": "AT_PLATFORM",
            },
        }, datetime(2026, 12, 13, 1, 47))
        self.assertTrue(point["atPlatform"])
        self.assertTrue(point["hasArrived"])
        self.assertEqual(point["status"], "future")

    def test_stop_not_yet_reached_is_not_flagged(self):
        point = self.point({"realtimeForecast": "2026-10-06T11:55:00"}, block="arrival")
        self.assertFalse(point["atPlatform"])
        self.assertFalse(point["hasArrived"])

    def test_cancelled_departure_without_recorded_arrival_is_not_reached(self):
        point = normalize_calling_point({
            "location": {"description": "Banbury"},
            "temporalData": {
                "arrival": {"realtimeForecast": "2026-10-06T19:01:00"},
                "departure": {"isCancelled": True},
            },
        }, datetime(2026, 10, 6, 20, 0))
        self.assertEqual(point["status"], "cancelled")
        self.assertFalse(point["isTerminated"])
        self.assertIsNone(point["liveTime"])


class LookbackTests(unittest.TestCase):
    """RTT_TIME_FROM (a fixed start time) replaces the rolling lookback.
    Which looked-back trains stay on the board is covered by the
    Sheffield/Barnsley board tests below."""

    def test_explicit_time_from_overrides_lookback(self):
        route = {"from": "SHF", "to": "BNY"}
        with patch.object(app, "RTT_TIME_FROM", "2026-12-11T06:00:00"), \
                patch.object(app, "RTT_TIME_WINDOW", 360):
            params = build_rtt_params(now=datetime(2026, 12, 11, 21, 46, 0), route=route)

        self.assertEqual(params["timeFrom"], "2026-12-11T06:00:00")
        self.assertEqual(params["timeWindow"], "360")


def _board_at(hour, minute):
    """Pins the board clock to a time on 2026-12-11."""
    return patch.object(app, "_board_now", return_value=datetime(2026, 12, 11, hour, minute))


_UNSET = object()


def _rtt_service(identity, destination, departure=None, arrival=None, platform=None, status=None,
                 call_type=_UNSET, scheduled_call_type=_UNSET):
    """An RTT location-board entry shaped like the live data returned for
    the Sheffield <-> Barnsley boards on 2026-12-11."""
    temporal = {}
    if call_type is not _UNSET:
        temporal["realtimeCallType"] = call_type
    if scheduled_call_type is not _UNSET:
        temporal["scheduledCallType"] = scheduled_call_type
    if departure is not None:
        temporal["departure"] = departure
    if arrival is not None:
        temporal["arrival"] = arrival
    if status is not None:
        temporal["status"] = status
    return {
        "temporalData": temporal,
        "destination": [{"location": {"description": destination}}],
        "locationMetadata": {"platform": platform or {}},
        "scheduleMetadata": {
            "uniqueIdentity": f"gb-nr:{identity}:2026-12-11",
            "operator": {"code": "NT", "name": "Northern"},
        },
    }


class BoardingCallTypeTests(unittest.TestCase):
    """Only trains a passenger can get on at the board's station are shown:
    RTT's realtimeCallType there is ADVERTISED_OPEN or ADVERTISED_PICK_UP."""

    def _board(self, *services):
        with patch.object(app, "fetch_rtt_services", return_value=list(services)), _board_at(21, 0):
            return [t["destination"] for t in app.fetch_and_normalize_trains()]

    def _service(self, name, **kwargs):
        return _rtt_service(name, name, departure={"scheduleAdvertised": "2026-12-11T21:30:00",
                                                   "isCancelled": False}, **kwargs)

    def test_open_and_pick_up_stops_are_shown(self):
        self.assertEqual(self._board(self._service("Open", call_type="ADVERTISED_OPEN"),
                                     self._service("PickUp", call_type="ADVERTISED_PICK_UP")),
                         ["Open", "PickUp"])

    def test_trains_you_cant_get_on_are_left_out(self):
        self.assertEqual(self._board(self._service("SetDown", call_type="ADVERTISED_SET_DOWN"),
                                     self._service("Staff", call_type="OPERATIONAL_ONLY"),
                                     self._service("NoStop", call_type=None),
                                     self._service("Open", call_type="ADVERTISED_OPEN")),
                         ["Open"])

    def test_realtime_call_type_wins_over_scheduled(self):
        # Changed on the day: booked to stop, now set down only.
        self.assertEqual(self._board(self._service("Changed", call_type="ADVERTISED_SET_DOWN",
                                                   scheduled_call_type="ADVERTISED_OPEN")), [])

    def test_falls_back_to_scheduled_call_type(self):
        self.assertEqual(self._board(self._service("SetDown", scheduled_call_type="ADVERTISED_SET_DOWN"),
                                     self._service("Open", scheduled_call_type="ADVERTISED_OPEN")),
                         ["Open"])

    def test_kept_when_rtt_sends_no_call_type(self):
        self.assertEqual(self._board(self._service("Unknown")), ["Unknown"])

    def cancelled(self, name, call_type):
        return _rtt_service(name, name, call_type=call_type,
                            departure={"scheduleAdvertised": "2026-12-11T21:30:00", "isCancelled": True})

    def test_cancelled_train_you_could_have_boarded_shows_as_cancelled(self):
        # RTT keeps the call type when it cancels a train (seen live on the
        # Merseyrail 2K35, 2026-12-14), so this one was boardable.
        with patch.object(app, "fetch_rtt_services",
                          return_value=[self.cancelled("PickUp", "ADVERTISED_PICK_UP")]), \
                patch.object(app, "scheduled_service_destination", return_value="PickUp"), \
                _board_at(21, 0):
            [train] = app.fetch_and_normalize_trains()
        self.assertEqual((train["destination"], train["status"]), ("PickUp", "Cancelled"))

    def test_cancelled_train_you_could_never_board_is_left_out(self):
        self.assertEqual(self._board(self.cancelled("SetDown", "ADVERTISED_SET_DOWN"),
                                     self.cancelled("Staff", "OPERATIONAL_ONLY"),
                                     self.cancelled("NoStop", None)), [])


class SheffieldToBarnsleyTests(unittest.TestCase):
    """Board from Sheffield (SHF) to Barnsley (BNY), checked against
    realtimetrains.co.uk at ~21:46 on 2026-12-11."""

    def test_through_train_uses_departure_forecast_not_arrival(self):
        # RTT site showed "Expected at 2228" (its arrival forecast); the
        # board shows when it leaves, which is what a passenger needs.
        train = normalize_service_to_train(_rtt_service(
            "G89804", "Leeds",
            departure={"scheduleAdvertised": "2026-12-11T22:18:00",
                       "realtimeForecast": "2026-12-11T22:30:00", "isCancelled": False},
            arrival={"scheduleAdvertised": "2026-12-11T22:15:00",
                     "realtimeForecast": "2026-12-11T22:28:00", "isCancelled": False},
            platform={"planned": "1B", "forecast": "1B"},
        ), 1)

        self.assertEqual(train["time"], "22:18")
        self.assertEqual(train["status"], "Delayed")
        self.assertEqual(train["expected"], "Exp 22:30")
        self.assertEqual(train["platform"], "1B")
        self.assertTrue(train["platformEstimated"])

    def test_confirmed_platform_change_is_not_marked_estimated(self):
        # Planned 4A, actually platform 6 - RTT site showed 6 as confirmed.
        train = normalize_service_to_train(_rtt_service(
            "L89771", "Leeds",
            departure={"scheduleAdvertised": "2026-12-11T22:30:00",
                       "realtimeForecast": "2026-12-11T22:30:00", "isCancelled": False},
            platform={"planned": "4A", "actual": "6"},
        ), 2)

        self.assertEqual(train["platform"], "6")
        self.assertFalse(train["platformEstimated"])
        self.assertEqual(train["expected"], "On time")

    def test_board_keeps_late_train_at_platform_and_drops_departed_one(self):
        services = [
            _rtt_service("G89798", "Leeds",
                         departure={"scheduleAdvertised": "2026-12-11T21:18:00",
                                    "realtimeActual": "2026-12-11T21:42:00",
                                    "realtimeAdvertisedLateness": 24, "isCancelled": False}),
            # 11 minutes past its forecast but RTT says it's still there -
            # realtimetrains.co.uk showed it as "At platform".
            _rtt_service("C32196", "Huddersfield",
                         departure={"scheduleAdvertised": "2026-12-11T21:35:00",
                                    "realtimeForecast": "2026-12-11T21:35:00", "isCancelled": False},
                         platform={"planned": "1A", "forecast": "1A"}, status="AT_PLATFORM"),
            _rtt_service("C32201", "Huddersfield",
                         departure={"scheduleAdvertised": "2026-12-11T22:38:00",
                                    "realtimeForecast": "2026-12-11T22:38:00", "isCancelled": False},
                         platform={"planned": "2B", "forecast": "2B"}),
        ]

        with patch.object(app, "fetch_rtt_services", return_value=services), _board_at(21, 46):
            board = app.fetch_and_normalize_trains()

        self.assertEqual(
            [(t["time"], t["destination"], t["expected"]) for t in board],
            [("21:35", "Huddersfield", "Delayed"), ("22:38", "Huddersfield", "On time")],
        )


class LateAtPlatformTests(unittest.TestCase):
    """A train still at the platform after its expected departure reads
    "Delayed", even when RTT hasn't updated its expected time."""

    def _board(self, hour, minute, forecast="2026-12-11T20:42:00"):
        service = _rtt_service("W12345", "London Kings Cross",
                               departure={"scheduleAdvertised": "2026-12-11T20:42:00",
                                          "realtimeForecast": forecast, "isCancelled": False},
                               platform={"actual": "4"}, status="AT_PLATFORM")
        with patch.object(app, "fetch_rtt_services", return_value=[service]), _board_at(hour, minute):
            [train] = app.fetch_and_normalize_trains()
        return train["status"], train["expected"]

    def test_not_due_yet_is_unchanged(self):
        self.assertEqual(self._board(20, 40), ("On time", "On time"))

    def test_still_due_during_its_departure_minute(self):
        self.assertEqual(self._board(20, 42), ("On time", "On time"))

    def test_past_time_with_no_rtt_update_reads_delayed(self):
        self.assertEqual(self._board(20, 50), ("Delayed", "Delayed"))

    def test_past_rtt_expected_time_drops_the_stale_time(self):
        self.assertEqual(self._board(20, 50, forecast="2026-12-11T20:47:00"), ("Delayed", "Delayed"))

    def test_rtt_expected_time_still_ahead_is_kept(self):
        self.assertEqual(self._board(20, 50, forecast="2026-12-11T20:55:00"), ("Delayed", "Exp 20:55"))

    def test_rtt_expected_time_still_ahead_is_kept_away_from_platform(self):
        service = _rtt_service("W12346", "London Kings Cross",
                               departure={"scheduleAdvertised": "2026-12-11T20:42:00",
                                          "realtimeForecast": "2026-12-11T20:55:00", "isCancelled": False})
        with patch.object(app, "fetch_rtt_services", return_value=[service]), _board_at(20, 50):
            [train] = app.fetch_and_normalize_trains()
        self.assertEqual((train["status"], train["expected"]), ("Delayed", "Exp 20:55"))
        self.assertFalse(train["atPlatform"])


class BarnsleyToSheffieldTests(unittest.TestCase):
    """Return trip: board from Barnsley (BNY) to Sheffield (SHF). The app
    showed 21:39 Nottingham "Exp 21:42" and 22:23 Sheffield "Exp 22:27" at
    ~21:38 on 2026-12-11; these check the same trains come out the same
    when RTT reports the delay as a minutes figure instead of a clock time."""

    def test_departure_lateness_figure_without_forecast(self):
        train = normalize_service_to_train(_rtt_service(
            "G89806", "Nottingham",
            departure={"scheduleAdvertised": "2026-12-11T21:39:00",
                       "realtimeAdvertisedLateness": 3, "isCancelled": False},
        ), 1)

        self.assertEqual(train["status"], "Delayed")
        self.assertEqual(train["expected"], "Exp 21:42")

    def test_arrival_lateness_used_when_departure_has_no_live_data(self):
        train = normalize_service_to_train(_rtt_service(
            "P23852", "Sheffield",
            departure={"scheduleAdvertised": "2026-12-11T22:23:00", "isCancelled": False},
            arrival={"scheduleAdvertised": "2026-12-11T22:22:00",
                     "realtimeAdvertisedLateness": 4, "isCancelled": False},
        ), 2)

        self.assertEqual(train["status"], "Delayed")
        self.assertEqual(train["expected"], "Exp 22:27")

    def test_departure_figure_wins_over_arrival_figure(self):
        # Made up 2 of 4 minutes while dwelling - the departure is what counts.
        train = normalize_service_to_train(_rtt_service(
            "P23852", "Sheffield",
            departure={"scheduleAdvertised": "2026-12-11T22:23:00",
                       "realtimeAdvertisedLateness": 2, "isCancelled": False},
            arrival={"scheduleAdvertised": "2026-12-11T22:22:00",
                     "realtimeAdvertisedLateness": 4, "isCancelled": False},
        ), 3)

        self.assertEqual(train["expected"], "Exp 22:25")

    def test_early_or_zero_lateness_is_on_time(self):
        for lateness in (0, -1):
            with self.subTest(lateness=lateness):
                train = normalize_service_to_train(_rtt_service(
                    "C32098", "Sheffield",
                    departure={"scheduleAdvertised": "2026-12-11T22:00:00",
                               "realtimeAdvertisedLateness": lateness, "isCancelled": False},
                ), 4)

                self.assertEqual(train["status"], "On time")
                self.assertEqual(train["expected"], "On time")

    def test_forecast_clock_time_still_takes_priority_over_figure(self):
        # Forecast says on time; a stale lateness figure must not override it.
        train = normalize_service_to_train(_rtt_service(
            "C32098", "Sheffield",
            departure={"scheduleAdvertised": "2026-12-11T22:00:00",
                       "realtimeForecast": "2026-12-11T22:00:00",
                       "realtimeAdvertisedLateness": 5, "isCancelled": False},
        ), 5)

        self.assertEqual(train["expected"], "On time")

    def test_cancelled_is_not_turned_into_a_delay(self):
        services = [_rtt_service(
            "P23854", "Sheffield",
            departure={"scheduleAdvertised": "2026-12-11T23:22:00",
                       "realtimeAdvertisedLateness": 10, "isCancelled": True},
        )]

        with patch.object(app, "fetch_rtt_services", return_value=services), \
                patch.object(app, "scheduled_service_destination", return_value="Sheffield"), \
                _board_at(21, 56):
            board = app.fetch_and_normalize_trains()

        self.assertEqual(board[0]["status"], "Cancelled")
        self.assertEqual(board[0]["expected"], "Cancelled")

    def test_board_at_2156_matches_realtimetrains(self):
        # The live RTT data at 21:56, which realtimetrains.co.uk showed as
        # 22:00, 22:11, 22:23, ... The past cancellation must not appear.
        # The Nottingham train had no departure recorded, so it stays as
        # "Delayed" - realtimetrains.co.uk had dropped it, but with no data
        # the board doesn't assume it has gone.
        services = [
            # Cancelled, and its time has passed.
            _rtt_service("P23849", "Wakefield Kirkgate",
                         departure={"scheduleAdvertised": "2026-12-11T21:22:00",
                                    "isCancelled": True, "cancellationReasonCode": "XR"}),
            # Forecast stuck at 21:42 with no departure report.
            _rtt_service("G89806", "Nottingham",
                         departure={"scheduleAdvertised": "2026-12-11T21:39:00",
                                    "realtimeForecast": "2026-12-11T21:42:00", "isCancelled": False}),
            _rtt_service("C32098", "Sheffield",
                         departure={"scheduleAdvertised": "2026-12-11T22:00:00",
                                    "realtimeForecast": "2026-12-11T22:00:00", "isCancelled": False}),
            _rtt_service("P23852", "Sheffield",
                         departure={"scheduleAdvertised": "2026-12-11T22:23:00", "isCancelled": False},
                         arrival={"scheduleAdvertised": "2026-12-11T22:22:00",
                                  "realtimeAdvertisedLateness": 4, "isCancelled": False}),
        ]

        with patch.object(app, "fetch_rtt_services", return_value=services), _board_at(21, 56):
            board = app.fetch_and_normalize_trains()

        self.assertEqual(
            [(t["time"], t["expected"]) for t in board],
            [("21:39", "Delayed"), ("22:00", "On time"), ("22:23", "Exp 22:27")],
        )
        self.assertEqual([t["id"] for t in board], [1, 2, 3])

    def test_unrecorded_late_train_reads_delayed_after_grace_period(self):
        service = _rtt_service("G89806", "Nottingham",
                               departure={"scheduleAdvertised": "2026-12-11T21:39:00",
                                          "realtimeForecast": "2026-12-11T21:42:00",
                                          "isCancelled": False})

        for (hour, minute), expected in (((21, 42), "Exp 21:42"), ((21, 44), "Exp 21:42"),
                                         ((21, 45), "Delayed"), ((22, 5), "Delayed")):
            with self.subTest(now=f"{hour}:{minute}"), \
                    patch.object(app, "fetch_rtt_services", return_value=[service]), \
                    _board_at(hour, minute):
                [train] = app.fetch_and_normalize_trains()
                self.assertEqual(train["expected"], expected)


class LeedsToSheffieldTests(unittest.TestCase):
    """P23854 on 2026-12-11 was cancelled Leeds -> Normanton and ran from
    Wakefield Kirkgate. realtimetrains.co.uk showed no platform on the
    Leeds board, and platform 2 on the Wakefield Kirkgate board."""

    def test_cancelled_at_boarding_station_shows_no_platform(self):
        train = normalize_service_to_train(_rtt_service(
            "P23854", "Sheffield",
            departure={"scheduleAdvertised": "2026-12-11T22:32:00", "isCancelled": True},
            platform={"planned": "13B"},
        ), 1)

        self.assertEqual(train["status"], "Cancelled")
        self.assertEqual(train["platform"], "—")
        self.assertFalse(train["platformEstimated"])

    def test_same_train_keeps_platform_where_it_runs(self):
        train = normalize_service_to_train(_rtt_service(
            "P23854", "Sheffield",
            departure={"scheduleAdvertised": "2026-12-11T23:03:00",
                       "realtimeForecast": "2026-12-11T23:03:00", "isCancelled": False},
            platform={"planned": "2", "forecast": "2"},
        ), 1)

        self.assertEqual(train["status"], "On time")
        self.assertEqual(train["platform"], "2")
        self.assertTrue(train["platformEstimated"])


if __name__ == "__main__":
    unittest.main()
