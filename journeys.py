"""Working out a journey with changes: which trains to take, and whether each
change still works. Nothing here talks to RTT - app.py fetches the trains
(see the Journey class there) and passes them in.

Times are naive datetimes in UK time (see local_time)."""

import re
from datetime import datetime, timedelta

# The most changes a journey can have. Everything below works with any
# number, but each one costs more RTT requests.
MAX_CHANGES = 3
# A leaving time further back than this means tomorrow's; anything closer is
# a train they may already be on.
EARLIER_TODAY_HOURS = 4
CODE_RE = re.compile(r"[A-Z0-9]{2,8}")


def local_time(dt):
    """dt without its timezone, as UK time."""
    return dt.astimezone().replace(tzinfo=None) if dt and dt.tzinfo else dt


def floor_hour(dt):
    return dt.replace(minute=0, second=0, microsecond=0)


def resolve_leaving(hhmm, now):
    """The date and time meant by a clock time typed into the form: today's,
    or tomorrow's once today's is more than EARLIER_TODAY_HOURS ago."""
    hour, minute = (int(part) for part in hhmm.split(":"))
    leaving = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if now - leaving > timedelta(hours=EARLIER_TODAY_HOURS):
        leaving += timedelta(days=1)
    elif leaving - now > timedelta(hours=24 - EARLIER_TODAY_HOURS):
        leaving -= timedelta(days=1)  # just after midnight, for a train just before it
    return leaving


def clean_request(data, names, now):
    """(request, None) from what the browser sent, or (None, error message).

    A request is {"stations": [codes], "out": [code or None], "min": [minutes],
    "leaving": datetime}: "out" and "min" have an entry per change, with "out"
    the station the next train leaves from if it's not the one arrived at.
    names maps known station codes to names; empty if the list isn't loaded,
    when anything shaped like a code will do."""
    data = data if isinstance(data, dict) else {}

    def code(value):
        text = str(value or "").strip().upper()
        return text if CODE_RE.fullmatch(text) and (not names or text in names) else None

    raw = data.get("stations")
    raw = raw if isinstance(raw, list) else []
    changes = len(raw) - 2
    if changes < 0 or changes > MAX_CHANGES:
        return None, "Pick where you're travelling from and to."
    stations = [code(value) for value in raw]
    raw_out, raw_min = (value if isinstance(value, list) else [] for value in (data.get("out"), data.get("min")))
    if None in stations or len(raw_out) != changes or len(raw_min) != changes:
        return None, "Pick every station from the suggestions."
    out = [code(value) if value else None for value in raw_out]
    if any(value and not picked for value, picked in zip(raw_out, out)):
        return None, "Pick every station from the suggestions."
    out = [None if picked == stations[i + 1] else picked for i, picked in enumerate(out)]
    try:
        minutes = [int(value) for value in raw_min]
    except (TypeError, ValueError):
        return None, "Enter how many minutes you need for each change."
    if any(not 1 <= value <= 240 for value in minutes):
        return None, "The minutes for a change need to be between 1 and 240."

    leaving = None
    try:
        # Sent back on a reconnect, so the journey stays on the same day.
        leaving = datetime.fromisoformat(str(data.get("leavingAt") or "")).replace(tzinfo=None)
        if abs(leaving - now) > timedelta(days=2):
            leaving = None
    except ValueError:
        pass
    if leaving is None:
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(data.get("leaving") or "")):
            return None, "Enter a leaving time."
        leaving = resolve_leaving(data["leaving"], now)

    request = {"stations": stations, "out": out, "min": minutes, "leaving": leaving}
    if any(a == b for a, b in legs_of(request)):
        return None, "Those are the same station - please pick two different ones."
    return request, None


def legs_of(request):
    """The (from, to) codes of each train in a journey."""
    stations, out = request["stations"], request["out"]
    return [(out[i - 1] if i and out[i - 1] else stations[i], stations[i + 1]) for i in range(len(stations) - 1)]


def pick_train(options, ready, first):
    """The train to take from options, leaving no earlier than ready: the next
    one to leave for the first leg (that's the train asked for), and after a
    change whichever gets there soonest, or the later to leave of two that
    arrive together. None if there isn't one."""
    fits = [o for o in options if o["dep"] >= ready and not o["cancelled"]]
    if first:
        return min(fits, key=lambda o: o["dep"], default=None)
    return min(fits, key=lambda o: (o["arrLive"], -o["dep"].timestamp()), default=None)


def neighbour(options, uid, by, earliest):
    """The next train after (by=1) or before (by=-1) uid that isn't cancelled
    and leaves no earlier than `earliest`. None if there isn't one."""
    ordered = sorted(options, key=lambda o: (o["dep"], o["arr"]))
    at = next((i for i, o in enumerate(ordered) if o["uid"] == uid), None)
    if at is None:
        return None
    rest = ordered[at + 1:] if by > 0 else reversed(ordered[:at])
    return next((o for o in rest if not o["cancelled"] and o["dep"] >= earliest), None)


def minutes_between(a, b):
    return int((b - a).total_seconds() // 60)


def assess(legs, request):
    """How each train's connection stands: a list as long as legs, of None or
    {"state", "gap", "cancelled"}. The first is only there if the first train
    is cancelled. States:
    ok      enough time to change
    short   less than they asked for, but the next train leaves after they
            arrive
    missed  the train is cancelled, or leaves before they can get to it.
            Between two stations that's anything under the time they said they
            need, as it can't be made up on the way
    waits   comes after a missed one, so there's no saying yet"""
    result, broken = [], False
    for i, leg in enumerate(legs):
        if broken:
            result.append({"state": "waits", "gap": None, "cancelled": leg["cancelled"]})
            continue
        gap = minutes_between(legs[i - 1]["arrLive"], leg["depLive"]) if i else None
        if leg["cancelled"]:
            state = "missed"
        elif not i:
            result.append(None)
            continue
        elif gap <= 0 or (request["out"][i - 1] and gap < request["min"][i - 1]):
            state = "missed"
        else:
            state = "ok" if gap >= request["min"][i - 1] else "short"
        broken = state == "missed"
        result.append({"state": state, "gap": gap, "cancelled": leg["cancelled"]})
    return result


# How often each train is looked up again, by how many minutes away the next
# thing that matters is: leaving, or once it has left, arriving. (minutes
# away, seconds), furthest first. One RTT request each time.
LEG_REFRESHES = ((60, 300), (30, 240), (15, 150), (0, 90))
# A train RTT never records arriving is given up on this long after it should
# have. One that's only late isn't: its arrival moves back with it.
GIVE_UP_MINUTES = 60


def leg_refresh_seconds(leg, now):
    """Seconds between look-ups for one train, or None once there's nothing
    more to find out."""
    if leg["arrived"] or minutes_between(leg["arrLive"], now) >= GIVE_UP_MINUTES:
        return None
    if leg["cancelled"]:
        return LEG_REFRESHES[0][1]
    away = minutes_between(now, leg["arrLive"] if leg["departed"] else leg["depLive"])
    return next((seconds for minutes, seconds in LEG_REFRESHES if away >= minutes), LEG_REFRESHES[-1][1])
