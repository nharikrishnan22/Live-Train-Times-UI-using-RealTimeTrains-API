import unittest
from unittest.mock import patch

import app


class RouteChangeTests(unittest.TestCase):
    def setUp(self):
        self.saved_route = dict(app.current_route)
        self.saved_trains = list(app.trains)
        app.set_current_route("YRK", "LDS")
        app.trains[:] = [{"id": 1, "destination": "Leeds"}]

    def tearDown(self):
        app.current_route.update(self.saved_route)
        app.trains[:] = self.saved_trains

    def test_new_route_clears_old_trains_before_loading(self):
        seen = []
        with patch.object(app, "get_stops", return_value=[]), \
             patch.object(app, "refresh_and_broadcast", side_effect=lambda: seen.append(list(app.trains))):
            client = app.socketio.test_client(app.app)
            client.emit("set_route", {"from": "NRW", "to": "LST"})
            client.disconnect()
        self.assertEqual(seen, [[]])
        self.assertEqual(app.route_codes(), {"from": "NRW", "to": "LST"})

    def test_same_route_keeps_trains(self):
        with patch.object(app, "get_stops", return_value=[]), \
             patch.object(app, "refresh_and_broadcast"):
            client = app.socketio.test_client(app.app)
            client.emit("set_route", {"from": "YRK", "to": "LDS"})
            client.disconnect()
        self.assertEqual(len(app.trains), 1)

    def test_old_route_refresh_landing_after_switch_is_dropped(self):
        def fetch_then_route_changes():
            app.set_current_route("NRW", "LST")
            return [{"id": 9, "destination": "Leeds"}]

        with patch.object(app, "fetch_and_normalize_trains", side_effect=fetch_then_route_changes), \
             patch.object(app, "with_journey_arrivals", side_effect=lambda t: t), \
             patch.object(app.socketio, "emit") as emit:
            app.refresh_and_broadcast()
        emit.assert_not_called()
        self.assertEqual(app.trains, [{"id": 1, "destination": "Leeds"}])

    def test_updates_say_which_route_they_are_for(self):
        with patch.object(app, "fetch_and_normalize_trains", return_value=[]), \
             patch.object(app, "with_journey_arrivals", side_effect=lambda t: t), \
             patch.object(app.socketio, "emit") as emit:
            app.refresh_and_broadcast()
        event, payload = emit.call_args.args
        self.assertEqual(payload["route"], {"from": "YRK", "to": "LDS"})


if __name__ == "__main__":
    unittest.main()
