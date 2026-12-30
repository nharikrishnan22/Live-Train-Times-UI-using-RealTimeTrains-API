"""When to look a train up again. RTT can't tell us when something changes and
every look costs a request, so rather than adding looks, the usual ones are
spaced so that one lands just after a train is due to leave. Shared by the
departures boards (app.py) and journeys (journeys.py)."""

import math

# How long after a train is due to leave to look whether it has gone. RTT
# takes a while to show that: of 7 departures timed at Clapham Junction on
# 2026-12-30, 3 were there 39 seconds after the minute they left and all by 69.
AFTER_SECONDS = 75
# If it isn't recorded leaving, this often until it is.
LATE_SECONDS = 90


def seconds_to_next(past_due):
    """Seconds until the next timed look at a train, by how many seconds past
    due it is (negative if it's still to come)."""
    if past_due < AFTER_SECONDS:
        return AFTER_SECONDS - past_due
    return LATE_SECONDS - (past_due - AFTER_SECONDS) % LATE_SECONDS


def seconds_since_last(past_due):
    """Seconds since the last timed look at a train was due, or None if the
    first is still to come."""
    return None if past_due < AFTER_SECONDS else (past_due - AFTER_SECONDS) % LATE_SECONDS


def next_refresh(usual, look):
    """Seconds until the next refresh: no longer than usual, and evenly spaced
    so that one lands on the next timed look, `look` seconds away."""
    return usual if look == math.inf else look / max(1, math.ceil(look / usual))
