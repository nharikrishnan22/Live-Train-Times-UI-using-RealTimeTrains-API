"""
Train Tracker - Flask + Flask-SocketIO backend
Simulates live train departure data and pushes updates to connected
clients in real time. Swap `generate_trains()` / `tick()` out for a
real rail API (e.g. National Rail, Amtrak, GTFS-RT) whenever you're ready.
"""

import json
import math
import os
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache
from urllib.parse import urlencode

print("[1/5] Python starting, imports beginning...", flush=True)

from flask import Flask, jsonify, render_template, request
from flask_socketio import SocketIO

print("[2/5] Flask + Flask-SocketIO imported OK", flush=True)

# RTT_TOKEN is the only secret we load from a .env file (via python-dotenv).
# Everything else stays a regular env var / default, set directly in the
# shell or deployment environment rather than in .env.
from dotenv import load_dotenv

load_dotenv()

app = Flask(__name__)
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", "train-tracker-dev-secret")
socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading")

print("[3/5] Flask app + SocketIO object created OK", flush=True)

RTT_BASE_URL = os.getenv("RTT_BASE_URL", "https://data.rtt.io").rstrip("/")
RTT_NAMESPACE = os.getenv("RTT_NAMESPACE", "gb-nr")
# Plain short code, e.g. "RDG" - the namespace is already part of the URL
# path (/{RTT_NAMESPACE}/location), so it must NOT be repeated here.
RTT_LOCATION_CODE = os.getenv("RTT_LOCATION_CODE", "NRW")
# Credential used to obtain a short-lived access token from
# /api/get_access_token. This is NOT the token sent to the location
# endpoint directly - see fetch_access_token() below.
# Loaded from a local .env file (via load_dotenv() above) - keep RTT_TOKEN
# out of shell history / process env and out of source control.
RTT_TOKEN = os.getenv("RTT_TOKEN")
RTT_ACCESS_TOKEN_URL = os.getenv(
    "RTT_ACCESS_TOKEN_URL", f"{RTT_BASE_URL}/api/get_access_token"
)
RTT_TIME_WINDOW = int(os.getenv("RTT_TIME_WINDOW", "360"))
RTT_FILTER_DESTINATION = os.getenv("RTT_FILTER_DESTINATION", "LST")
RTT_TIME_FROM = os.getenv("RTT_TIME_FROM")
# How far back each board request starts. Without it RTT only returns
# services timed from "now", so a train that's late leaving - still sitting
# at the platform after its booked time - silently dropped off the board
# even though realtimetrains.co.uk still listed it as "At platform".
# Services that have actually departed are filtered out afterwards (see
# has_departed), so the lookback never brings back trains you can't catch.
RTT_LOOKBACK_MINUTES = int(os.getenv("RTT_LOOKBACK_MINUTES", "30"))
RTT_DETAILED = os.getenv("RTT_DETAILED", "true").lower() == "true"
# How long a train can still show as at the platform after its expected
# departure minute before it counts as held. RTT hears about a departure a
# little after the train moves (and the board polls every 30s), so a train
# that left on time can show "at platform" for a minute or two - without
# this it would flash "Delayed" and send a false held alert.
HELD_GRACE_MINUTES = 2
RTT_STOPS_URL = os.getenv("RTT_STOPS_URL", f"{RTT_BASE_URL}/data/stops")

state_lock = threading.RLock()
trains = []

# Tracks the most recent refresh failure message (or None if the last
# refresh succeeded). Lets new connections know the board may be showing
# stale data, without ever having to clear `trains` just because a fetch
# failed.
refresh_error_lock = threading.RLock()
last_refresh_error = None
# Total length of the current rate-limit wait, from RTT's Retry-After, so
# clients that connect part-way through can draw how much of it has passed.
last_retry_total = None

# RTT answers HTTP 429 when we've asked too often, with a Retry-After header
# saying how long to back off. Until this monotonic deadline passes, every
# RTT request fails straight away without touching the network, so the
# per-train journey lookups don't keep hammering the API in the meantime.
rate_limit_lock = threading.Lock()
_rate_limited_until = 0.0
_rate_limit_total = 0
DEFAULT_RETRY_AFTER = 60

# Cached access token for the location endpoint. Populated lazily by
# get_access_token() and refreshed whenever the location endpoint reports
# it's invalid/expired.
access_token_lock = threading.RLock()
_access_token = None

# Cached station list from /data/stops, used to populate the from/to
# autocomplete and to validate routes a client asks us to switch to.
stops_lock = threading.RLock()
_stops_cache = None

# The route currently shown on the board. Starts from the RTT_LOCATION_CODE /
# RTT_FILTER_DESTINATION env defaults, and can be changed live by any
# connected client via the "set_route" socket event - the whole board is
# shared, so this updates what everyone sees.
def _initial_route_code(value):
    """Strip a leading "<namespace>:" prefix and uppercase, for seeding
    current_route from env defaults before strip_namespace_prefix exists."""
    if not value:
        return value
    prefix = f"{RTT_NAMESPACE}:"
    if value.startswith(prefix):
        value = value[len(prefix):]
    return value.upper()


route_lock = threading.RLock()
current_route = {
    "from": _initial_route_code(RTT_LOCATION_CODE),
    "to": _initial_route_code(RTT_FILTER_DESTINATION),
    "from_description": None,
    "to_description": None,
}


def expected_text(status, scheduled_dt, delay_minutes):
    """Mirrors the wording used on real UK departure boards."""
    if status == "Cancelled":
        return "Cancelled"
    if status == "Delayed":
        expected_dt = scheduled_dt + timedelta(minutes=delay_minutes)
        return f"Exp {expected_dt.strftime('%H:%M')}"
    return "On time"


def parse_datetime(value):
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _lateness_minutes(block):
    """Minutes late from an RTT timing block's lateness figure (the
    passenger-facing "advertised" one, falling back to the internal one),
    or None if the block carries neither."""
    if not isinstance(block, dict):
        return None
    for field in ("realtimeAdvertisedLateness", "realtimeInternalLateness"):
        value = block.get(field)
        if value is None:
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return None


def normalize_service_to_train(service, train_id):
    """Convert an RTT location service into the existing train payload shape."""
    temporal_data = service.get("temporalData", {}) or {}

    # RTT calls a service at a station via a "departure" block (and/or an
    # "arrival" block if it's not originating here). Prefer departure since
    # that's what a departure board cares about; fall back to arrival for
    # services that terminate at this location.
    departure_block = temporal_data.get("departure")
    arrival_block = temporal_data.get("arrival")
    primary_block = departure_block if isinstance(departure_block, dict) else arrival_block

    scheduled_dt = None
    forecast_dt = None
    is_cancelled = False

    if isinstance(primary_block, dict):
        is_cancelled = bool(primary_block.get("isCancelled"))

        for field in ["scheduleAdvertised", "scheduleInternal"]:
            value = primary_block.get(field)
            if not value:
                continue
            parsed_dt = parse_datetime(value)
            if parsed_dt:
                scheduled_dt = parsed_dt
                break

        forecast_value = primary_block.get("realtimeForecast")
        if forecast_value:
            forecast_dt = parse_datetime(forecast_value)

    if scheduled_dt is None:
        scheduled_dt = datetime.now()

    delay_minutes = 0
    if scheduled_dt and forecast_dt and forecast_dt > scheduled_dt:
        delay_minutes = int((forecast_dt - scheduled_dt).total_seconds() // 60)
    elif forecast_dt is None:
        # Some RTT entries report lateness only as a minutes figure, with no
        # forecast clock time - without this they always read "On time".
        # Prefer the departure's figure; if the departure has no live data
        # at all, a late arrival here means a late departure too.
        lateness_blocks = [primary_block]
        if primary_block is departure_block:
            lateness_blocks.append(arrival_block)
        for block in lateness_blocks:
            lateness = _lateness_minutes(block)
            if lateness is not None:
                delay_minutes = max(lateness, 0)
                break

    if is_cancelled:
        status = "Cancelled"
        expected = "Cancelled"
    elif delay_minutes > 0:
        status = "Delayed"
        expected = expected_text("Delayed", scheduled_dt, delay_minutes)
    else:
        status = "On time"
        expected = "On time"

    destination = ""
    for segment in service.get("destination", []) or []:
        location = segment.get("location", {}) or {}
        description = location.get("description")
        if description:
            destination = description
            break

    location_metadata = service.get("locationMetadata", {}) or {}
    platform_metadata = location_metadata.get("platform", {}) or {}
    platform_actual = platform_metadata.get("actual")
    platform_planned = platform_metadata.get("planned")

    # Only "actual" is a confirmed platform. If it's missing, fall back to
    # "planned" but flag it as an estimate (ignore "forecast" entirely -
    # it's not reliable enough to present as a platform number).
    # A train that's cancelled here won't use any platform, so show none
    # (as realtimetrains.co.uk does) rather than its old planned one.
    platform_estimated = False
    if is_cancelled:
        platform = "—"
    elif platform_actual:
        platform = platform_actual
    elif platform_planned:
        platform = platform_planned
        platform_estimated = True
    else:
        platform = "—"
    platform = str(platform)

    schedule_metadata = service.get("scheduleMetadata", {}) or {}
    mode = (schedule_metadata.get("modeType") or "TRAIN").upper()
    operator = schedule_metadata.get("operator", {}) or {}
    operator_code = operator.get("code")
    operator_name = operator.get("name")

    # uniqueIdentity (e.g. "gb-nr:C82320:2026-07-26") is what RTT's
    # /rtt/service lookup needs to fetch this service's full calling points
    # - see fetch_calling_points() below. It's deliberately NOT
    # underscore-prefixed so public_payload() keeps it and the client can
    # request the calling points for a given card.
    unique_identity = schedule_metadata.get("uniqueIdentity")

    return {
        "id": train_id,
        "destination": destination,
        "platform": platform,
        "platformEstimated": platform_estimated,
        "time": scheduled_dt.strftime("%H:%M"),
        "status": status,
        "expected": expected,
        "mode": mode,
        "operatorCode": operator_code,
        "operatorName": operator_name,
        "uniqueIdentity": unique_identity,
        "_scheduled_dt": scheduled_dt,
        "_delay_minutes": delay_minutes,
        # RTT's live "the train is physically at the platform" flag, at the
        # boarding station. Public (no underscore) because the calling-points
        # panel uses it to show the train's position before it departs; also
        # keeps late trains on the board - see is_still_on_board().
        "atPlatform": temporal_data.get("status") == "AT_PLATFORM",
    }


def public_payload(train_list):
    """Strip internal-only fields before sending to clients."""
    return [
        {k: v for k, v in t.items() if not k.startswith("_")}
        for t in train_list
    ]


def strip_namespace_prefix(code):
    """Location/filter codes must be plain short codes (e.g. "RDG"), not
    namespaced ones (e.g. "gb-nr:RDG") - the namespace already lives in the
    URL path. Strip it defensively in case it's set that way in the env."""
    if not code:
        return code
    prefix = f"{RTT_NAMESPACE}:"
    if code.startswith(prefix):
        return code[len(prefix):]
    return code


def get_current_route():
    with route_lock:
        return dict(current_route)


def set_current_route(from_code, to_code, from_description=None, to_description=None):
    with route_lock:
        current_route["from"] = from_code
        current_route["to"] = to_code
        current_route["from_description"] = from_description
        current_route["to_description"] = to_description


def build_rtt_params(now=None):
    """Build RTT query params for the currently selected from/to route."""
    if now is None:
        now = datetime.now()

    route = get_current_route()
    params = {
        "code": strip_namespace_prefix(route["from"]),
        "filterTo": strip_namespace_prefix(route["to"]),
        "timeWindow": str(RTT_TIME_WINDOW),
    }

    if RTT_TIME_FROM:
        params["timeFrom"] = RTT_TIME_FROM
    elif RTT_LOOKBACK_MINUTES > 0:
        params["timeFrom"] = (now - timedelta(minutes=RTT_LOOKBACK_MINUTES)).strftime("%Y-%m-%dT%H:%M:%S")
        # Widen the window by the lookback so it still reaches the same
        # distance into the future as before.
        params["timeWindow"] = str(RTT_TIME_WINDOW + RTT_LOOKBACK_MINUTES)
    if RTT_DETAILED:
        params["detailed"] = "true"
    return params


class RttTokenExpiredError(RuntimeError):
    """Raised when RTT responds with HTTP 401, meaning the bearer token is invalid/expired."""


class RttRateLimitedError(RuntimeError):
    """Raised when RTT responds with HTTP 429, or while we're still waiting out
    an earlier one. retry_after is the whole wait RTT asked for, in seconds."""

    def __init__(self, message, retry_after):
        super().__init__(message)
        self.retry_after = retry_after


def parse_retry_after(value, now=None):
    """Seconds to wait from a Retry-After header, which is either a number
    of seconds or an HTTP date. Falls back to DEFAULT_RETRY_AFTER when the
    header is missing or unreadable."""
    if value:
        value = value.strip()
        try:
            return max(1, int(float(value)))
        except ValueError:
            pass
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            when = None
        if when is not None:
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            now = now or datetime.now(timezone.utc)
            return max(1, int((when - now).total_seconds() + 0.999))
    return DEFAULT_RETRY_AFTER


def rate_limit_remaining():
    """Seconds left before RTT may be asked again (0 when not rate limited)."""
    with rate_limit_lock:
        return max(0.0, _rate_limited_until - time.monotonic())


def _start_rate_limit(retry_after):
    global _rate_limited_until, _rate_limit_total
    with rate_limit_lock:
        until = time.monotonic() + retry_after
        if until > _rate_limited_until:
            _rate_limited_until = until
            _rate_limit_total = retry_after


def _rtt_request(url, bearer_token, method="GET"):
    """Issue a bearer-authenticated request against the RTT API and return the parsed JSON body."""
    remaining = rate_limit_remaining()
    if remaining > 0:
        raise RttRateLimitedError(
            f"RTT rate limited - waiting {remaining:.0f}s before retrying",
            _rate_limit_total or remaining,
        )
    request = urllib.request.Request(
        url,
        method=method,
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {bearer_token}",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            body = response.read().decode("utf-8")
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        error_text = exc.read().decode("utf-8", "ignore")
        # RTT signals an expired/invalid token two different ways: some
        # endpoints return HTTP 200 with {"error": "Invalid or expired
        # token"} in the body (handled by callers below), others return a
        # genuine HTTP 401. That second case used to surface here as a plain
        # RuntimeError, which callers had no way to distinguish from any
        # other RTT API failure - so the token never got refreshed and every
        # subsequent request kept failing with 401 until the process
        # restarted. Raise a distinct type so callers can catch it and retry
        # with a freshly fetched token.
        if exc.code == 401:
            raise RttTokenExpiredError(f"RTT API error {exc.code}: {error_text}") from exc
        if exc.code == 429:
            retry_after = parse_retry_after(exc.headers.get("Retry-After"))
            _start_rate_limit(retry_after)
            raise RttRateLimitedError(
                f"RTT API error 429: {error_text} (Retry-After {retry_after}s)", retry_after
            ) from exc
        raise RuntimeError(f"RTT API error {exc.code}: {error_text}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Unable to reach RTT API: {exc.reason}") from exc


def fetch_access_token():
    """Exchange RTT_TOKEN for a short-lived access token via /api/get_access_token."""
    if not RTT_TOKEN:
        raise RuntimeError("RTT_TOKEN is not set. Configure it before using the RTT API.")

    payload = _rtt_request(RTT_ACCESS_TOKEN_URL, RTT_TOKEN, method="POST")

    token = payload.get("token") or payload.get("access_token")
    if not token:
        raise RuntimeError(f"RTT access token response did not include a token: {payload}")
    return token


def get_access_token(force_refresh=False):
    """Return a cached access token, fetching (or refetching) one if needed."""
    global _access_token
    with access_token_lock:
        if _access_token is None or force_refresh:
            _access_token = fetch_access_token()
        return _access_token


def fetch_rtt_services():
    """Fetch services from the RTT location endpoint, refreshing the access token once if it's stale."""
    params = build_rtt_params()
    url = f"{RTT_BASE_URL}/{RTT_NAMESPACE}/location?{urlencode(params)}"

    token = get_access_token()
    try:
        payload = _rtt_request(url, token)
    except RttTokenExpiredError:
        token = get_access_token(force_refresh=True)
        payload = _rtt_request(url, token)

    if isinstance(payload, dict) and payload.get("error") == "Invalid or expired token":
        token = get_access_token(force_refresh=True)
        payload = _rtt_request(url, token)

    # If RTT is still reporting an error after the retry (expired token even
    # after a refresh, or some other API error), don't silently fall through
    # to an empty services list - that reads to refresh_and_broadcast() as
    # "zero departures" and wipes a board that may already have good data on
    # it. Raise instead so the caller can keep the existing board as-is.
    if isinstance(payload, dict) and payload.get("error"):
        raise RuntimeError(f"RTT location error: {payload['error']}")

    return payload.get("services", [])


def _calling_point_status(actual_dt, is_cancelled, now):
    """Classifies a single calling point for display, mirroring the
    departed / current / future states used on real UK calling-point lists."""
    if is_cancelled:
        return "cancelled"
    if actual_dt:
        comparison_now = now
        if actual_dt.tzinfo is not None and now.tzinfo is None:
            comparison_now = now.astimezone(actual_dt.tzinfo)
        elif actual_dt.tzinfo is None and now.tzinfo is not None:
            comparison_now = now.astimezone().replace(tzinfo=None)
        if actual_dt <= comparison_now:
            return "departed"
    return "future"


def normalize_calling_point(location, now, current_short_codes=None, to_short_codes=None):
    """Convert one entry from RTT's /rtt/service "locations" array into the
    shape the calling-points UI needs. Each entry nests its timing under
    "temporalData" (departure/arrival blocks using the same
    scheduleAdvertised/scheduleInternal/realtimeForecast/isCancelled fields
    as the main location-listing endpoint), and identifies the station via
    "location.shortCodes" (a list, since a station can have more than one
    code) rather than a single "crs"."""
    temporal_data = location.get("temporalData", {}) or {}
    departure_block = temporal_data.get("departure") if isinstance(temporal_data.get("departure"), dict) else None
    arrival_block = temporal_data.get("arrival") if isinstance(temporal_data.get("arrival"), dict) else None
    # Prefer departure (what a departure board cares about) but fall back to
    # arrival for the terminating stop, which typically has no departure block.
    primary_block = departure_block or arrival_block or {}

    # A curtailed train can arrive here even though its onward departure
    # is cancelled. Keep that recorded arrival as the last reached stop.
    terminates_here = bool(
        departure_block and departure_block.get("isCancelled") and arrival_block
        and _calling_point_status(parse_datetime(arrival_block.get("realtimeActual")), False, now) == "departed"
    )
    if terminates_here:
        primary_block = arrival_block

    is_cancelled = bool(primary_block.get("isCancelled")) and not terminates_here
    scheduled_dt = None
    for field in ["scheduleAdvertised", "scheduleInternal"]:
        value = primary_block.get(field)
        if value:
            scheduled_dt = parse_datetime(value)
            if scheduled_dt:
                break

    actual_dt = parse_datetime(primary_block.get("realtimeActual"))
    forecast_dt = parse_datetime(primary_block.get("realtimeForecast"))
    live_dt = actual_dt or forecast_dt

    # The arrival side, kept separately: "time" above is the departure at
    # intermediate stops, but "when do I get there" needs the arrival.
    arrival_scheduled_dt = None
    arrival_live_dt = None
    if arrival_block:
        for field in ["scheduleAdvertised", "scheduleInternal"]:
            arrival_scheduled_dt = parse_datetime(arrival_block.get(field))
            if arrival_scheduled_dt:
                break
        arrival_live_dt = (parse_datetime(arrival_block.get("realtimeActual"))
                           or parse_datetime(arrival_block.get("realtimeForecast")))
    arrival_cancelled = bool(arrival_block and arrival_block.get("isCancelled"))

    if is_cancelled:
        expected_label = "Cancelled"
    elif live_dt:
        expected_label = live_dt.strftime("%H:%M")
    else:
        expected_label = "On time"

    loc_info = location.get("location", {}) or {}
    short_codes = loc_info.get("shortCodes") or []
    is_current = bool(current_short_codes) and bool(set(short_codes) & set(current_short_codes))
    is_to_station = bool(to_short_codes) and bool(set(short_codes) & set(to_short_codes))

    return {
        "station": loc_info.get("description") or "Unknown",
        "time": scheduled_dt.strftime("%H:%M") if scheduled_dt else "—",
        "liveTime": live_dt.strftime("%H:%M") if live_dt and not is_cancelled else None,
        "actual": actual_dt.strftime("%H:%M") if actual_dt else None,
        "expected": expected_label,
        "status": "arrived" if terminates_here else _calling_point_status(actual_dt, is_cancelled, now),
        "isTerminated": terminates_here,
        "isCurrent": is_current,
        "isToStation": is_to_station,
        "arrivalTime": arrival_scheduled_dt.strftime("%H:%M") if arrival_scheduled_dt else None,
        "arrivalLiveTime": (arrival_live_dt.strftime("%H:%M")
                            if arrival_live_dt and not arrival_cancelled else None),
        "arrivalCancelled": arrival_cancelled,
        # Where the train really is, independent of the clock: RTT's forecasts
        # go stale while a train is held, so the panel places the train by
        # these rather than letting it run on by its forecast times.
        "atPlatform": temporal_data.get("status") == "AT_PLATFORM",
        "hasArrived": bool(arrival_block and arrival_block.get("realtimeActual")),
        "_scheduled_dt": scheduled_dt,
    }


def fetch_calling_points(unique_identity, current_short_codes=None, to_short_codes=None):
    """Fetch the full stop-by-stop calling points for one service from
    RTT's /rtt/service lookup, keyed by its uniqueIdentity (e.g.
    "gb-nr:C82320:2026-07-26" - namespace:identity:departureDate, taken
    straight from that service's scheduleMetadata.uniqueIdentity)."""
    url = f"{RTT_BASE_URL}/rtt/service?uniqueIdentity={unique_identity}"

    token = get_access_token()
    try:
        payload = _rtt_request(url, token)
    except RttTokenExpiredError:
        token = get_access_token(force_refresh=True)
        payload = _rtt_request(url, token)

    if isinstance(payload, dict) and payload.get("error") == "Invalid or expired token":
        token = get_access_token(force_refresh=True)
        payload = _rtt_request(url, token)

    if isinstance(payload, dict) and payload.get("error"):
        raise RuntimeError(f"RTT service error: {payload['error']}")

    service_block = payload.get("service", {}) if isinstance(payload, dict) else {}
    raw_locations = service_block.get("locations", []) if isinstance(service_block, dict) else []

    now = datetime.now()
    points = [
        normalize_calling_point(loc, now, current_short_codes, to_short_codes)
        for loc in raw_locations
    ]
    points.sort(key=lambda p: (p["_scheduled_dt"] is None, p["_scheduled_dt"]))

    for point in points:
        del point["_scheduled_dt"]
    push_back_held_forecasts(points, now)
    if points:
        points[0]["isOrigin"] = True
        points[-1]["isDestination"] = True
    for point in points:
        point.setdefault("isOrigin", False)
        point.setdefault("isDestination", False)

    return points


@lru_cache(maxsize=256)
def scheduled_service_destination(unique_identity):
    """Keep the scheduled terminus even when RTT shortens a cancelled service."""
    points = fetch_calling_points(unique_identity)
    destination = next((p.get("station") for p in reversed(points) if p.get("isDestination")), None)
    if not destination or destination == "Unknown":
        # Failed lookups must be retried on the next refresh, not cached.
        raise ValueError("Scheduled destination unavailable")
    return destination


# --- Arrival at the destination, for "Arriving first" ---
# The board query only knows when trains leave the boarding station, so each
# train's calling points are looked up for its arrival at the "to" station.
# Cached briefly so a 30s refresh doesn't re-fetch all 10 trains every time;
# arrival forecasts still update within a minute.
JOURNEY_CACHE_SECONDS = int(os.getenv("JOURNEY_CACHE_SECONDS", "60"))
JOURNEY_LOOKUP_WORKERS = 4
_journey_cache = {}
_journey_cache_lock = threading.Lock()


def _clock_time_after(base_dt, hhmm):
    """The datetime showing clock time hhmm on or after base_dt (allowing a
    little slack), so an arrival past midnight lands on the next day."""
    hour, minute = (int(part) for part in hhmm.split(":"))
    candidate = base_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate < base_dt - timedelta(hours=1):
        candidate += timedelta(days=1)
    return candidate


def _minutes_between(start_hhmm, end_hhmm):
    """Minutes from one clock time to the next time the clock shows another
    (so 23:43 -> 00:35 is 52, across midnight)."""
    def to_minutes(hhmm):
        hour, minute = (int(part) for part in hhmm.split(":"))
        return hour * 60 + minute
    return (to_minutes(end_hhmm) - to_minutes(start_hhmm)) % (24 * 60)


def _later_clock_time(a, b):
    """Whichever of two clock times comes later, reading a gap of under 12
    hours across midnight as the same night (23:58 then 00:04)."""
    return b if 0 < _minutes_between(a, b) < 12 * 60 else a


def push_back_held_forecasts(points, now):
    """While a train stands at a stop after it was expected to leave (past
    HELD_GRACE_MINUTES), RTT's forecasts stop moving, so they show times it
    can no longer make. The stop it's standing at and every stop ahead are
    flagged heldDelayed - the panel shows them all as "Delayed" - and each
    stop ahead's times move back to the earliest the train can get there:
    now plus the scheduled run from where it's standing. Those times aren't
    shown, but the board sorts and alerts by the arrival they give. RTT's own
    forecast is kept whenever it's already later, and once the train moves
    on RTT's times take over again. Updates points in place."""
    reached = [i for i, p in enumerate(points)
               if p.get("status") in ("departed", "arrived") or p.get("atPlatform") or p.get("hasArrived")]
    if not reached:
        return points
    held = points[reached[-1]]
    if not held.get("atPlatform") or held.get("time") in (None, "—"):
        return points
    now_hhmm = now.strftime("%H:%M")
    # Overdue once its expected departure minute there, plus the grace
    # period, is over (and within 12 hours, so a time later today isn't read
    # as one long past).
    if not 1 + HELD_GRACE_MINUTES <= _minutes_between(held.get("liveTime") or held["time"], now_hhmm) < 12 * 60:
        return points

    def earliest(scheduled_hhmm):
        run = _minutes_between(held["time"], scheduled_hhmm)
        return (now.replace(second=0, microsecond=0) + timedelta(minutes=run)).strftime("%H:%M")

    held["heldDelayed"] = True
    for point in points[reached[-1] + 1:]:
        if point.get("status") != "cancelled":
            point["heldDelayed"] = True
        if point.get("status") != "cancelled" and point.get("time") not in (None, "—"):
            pushed = _later_clock_time(point.get("liveTime") or point["time"], earliest(point["time"]))
            if pushed != (point.get("liveTime") or point["time"]):
                point["liveTime"] = pushed
                point["expected"] = pushed
        if point.get("arrivalTime") and not point.get("arrivalCancelled"):
            current = point.get("arrivalLiveTime") or point["arrivalTime"]
            pushed = _later_clock_time(current, earliest(point["arrivalTime"]))
            if pushed != current:
                point["arrivalLiveTime"] = pushed
    return points


def _held_up_the_line(points, boarding_idx):
    """The stop before boarding_idx where RTT has the train standing, if
    that's the furthest it has got: {"station", "time" (scheduled departure),
    "liveTime" (RTT's expected departure)}. Otherwise None."""
    if boarding_idx is None:
        return None
    reached = [i for i, p in enumerate(points)
               if p.get("status") in ("departed", "arrived") or p.get("atPlatform") or p.get("hasArrived")]
    if not reached or reached[-1] >= boarding_idx:
        return None
    stop = points[reached[-1]]
    if not stop.get("atPlatform") or not stop.get("time") or stop["time"] == "—":
        return None
    return {"station": stop["station"], "time": stop["time"], "liveTime": stop.get("liveTime")}


def journey_arrival(unique_identity, from_code, to_code):
    """Arrival details at to_code for one service boarded at from_code:
    {"arrival", "arrivalScheduled", "stopsBetween"}, or None if the service
    doesn't reach to_code after boarding (or is cancelled there)."""
    key = (unique_identity, from_code, to_code)
    now = datetime.now()
    with _journey_cache_lock:
        cached = _journey_cache.get(key)
    if cached and (now - cached[0]).total_seconds() < JOURNEY_CACHE_SECONDS:
        return cached[1]

    points = fetch_calling_points(unique_identity, current_short_codes=[from_code],
                                  to_short_codes=[to_code])
    boarding_idx = next((i for i, p in enumerate(points) if p.get("isCurrent")), None)
    dest_idx = next((i for i, p in enumerate(points)
                     if p.get("isToStation") and (boarding_idx is None or i > boarding_idx)), None)

    result = None
    if dest_idx is not None:
        dest = points[dest_idx]
        scheduled = dest.get("arrivalTime") or (dest.get("time") if dest.get("time") != "—" else None)
        live = dest.get("arrivalLiveTime") or dest.get("liveTime")
        if scheduled and not dest.get("arrivalCancelled") and dest.get("status") != "cancelled":
            result = {
                "arrival": live or scheduled,
                "arrivalScheduled": scheduled,
                "stopsBetween": dest_idx - boarding_idx - 1 if boarding_idx is not None else None,
            }
            held = _held_up_the_line(points, boarding_idx)
            if held:
                result["heldAt"] = held
                result["heldRunToBoarding"] = _minutes_between(held["time"], points[boarding_idx]["time"])
                result["heldRunToArrival"] = _minutes_between(held["time"], scheduled)

    with _journey_cache_lock:
        _journey_cache[key] = (now, result)
        # Drop entries for trains that have long gone.
        for stale in [k for k, (at, _) in _journey_cache.items()
                      if (now - at).total_seconds() > 30 * 60]:
            del _journey_cache[stale]
    return result


def _earliest_arrival_if_left_now(train, arrival_scheduled):
    """For a train still at the platform: now plus its scheduled journey time.
    RTT's arrival forecast can lag a train being held, so this stops one that
    is going nowhere from sorting ahead of trains that will beat it there."""
    scheduled_departs = train["_scheduled_dt"]
    run_time = _clock_time_after(scheduled_departs, arrival_scheduled) - scheduled_departs
    now = _comparable_now(scheduled_departs, _board_now()).replace(second=0, microsecond=0)
    return now + run_time


def apply_held_up_the_line(train, info, departs, arrives):
    """For a train standing at an earlier stop after RTT expected it to
    leave: RTT's later times stop moving while it's held, so its board time
    and arrival can be ones it can no longer make. Like a train held at the
    boarding station (mark_overdue_at_platform), it then reads "Delayed"
    with no time, and its arrival is no sooner than now plus its scheduled
    run from where it's held. Returns the corrected arrival."""
    held = info["heldAt"]
    now = _comparable_now(departs, _board_now()).replace(second=0, microsecond=0)
    expected_there = held.get("liveTime") or held["time"]
    # Overdue once its expected departure minute there, plus the grace
    # period, is over (and within 12 hours, so a time later today isn't read
    # as one long past).
    if not 1 + HELD_GRACE_MINUTES <= _minutes_between(expected_there, now.strftime("%H:%M")) < 12 * 60:
        return arrives
    if now + timedelta(minutes=info["heldRunToBoarding"]) > departs and train["status"] != "Cancelled":
        train["status"] = "Delayed"
        train["expected"] = "Delayed"
        train["heldAt"] = held["station"]
    return max(arrives, now + timedelta(minutes=info["heldRunToArrival"]))


def add_journey_arrivals(train_list, from_code, to_code):
    """Adds arrival, arrivalScheduled, stopsBetween, journeyMinutes and
    arrivalSort (a sortable "YYYY-MM-DDTHH:MM" string) to each train, or
    None for each if unknown, plus heldAt (see apply_held_up_the_line).
    A failed lookup only blanks that one train."""
    def lookup(train):
        if train.get("status") == "Cancelled" or not train.get("uniqueIdentity"):
            return None
        try:
            return journey_arrival(train["uniqueIdentity"], from_code, to_code)
        except Exception as exc:
            print(f"[journey] {train.get('uniqueIdentity')} arrival lookup failed: {exc}", flush=True)
            return None

    if not train_list or not from_code or not to_code:
        results = [None] * len(train_list or [])
    else:
        with ThreadPoolExecutor(max_workers=JOURNEY_LOOKUP_WORKERS) as pool:
            results = list(pool.map(lookup, train_list))

    for train, info in zip(train_list or [], results):
        train.update({"arrival": None, "arrivalScheduled": None, "stopsBetween": None,
                      "journeyMinutes": None, "arrivalSort": None, "heldAt": None})
        if not info:
            continue
        departs = train["_scheduled_dt"] + timedelta(minutes=train.get("_delay_minutes") or 0)
        try:
            arrives = _clock_time_after(departs, info["arrival"])
            if train.get("atPlatform"):
                arrives = max(arrives, _earliest_arrival_if_left_now(train, info["arrivalScheduled"]))
            elif info.get("heldAt"):
                arrives = apply_held_up_the_line(train, info, departs, arrives)
        except (ValueError, AttributeError):
            continue
        train.update({
            "arrival": info["arrival"],
            "arrivalScheduled": info["arrivalScheduled"],
            "stopsBetween": info["stopsBetween"],
            "journeyMinutes": max(0, int((arrives - departs).total_seconds() // 60)),
            "arrivalSort": arrives.strftime("%Y-%m-%dT%H:%M"),
        })
    return train_list


def with_journey_arrivals(train_list):
    """add_journey_arrivals() for the route currently on the board. Kept
    out of fetch_and_normalize_trains() so the board itself never waits on,
    or fails because of, the extra per-train lookups."""
    route = get_current_route()
    return add_journey_arrivals(train_list, route.get("from"), route.get("to"))


def fetch_stops_from_api():
    """Fetch the full station list from /data/stops, refreshing the access token once if it's stale."""
    token = get_access_token()
    try:
        payload = _rtt_request(RTT_STOPS_URL, token)
    except RttTokenExpiredError:
        token = get_access_token(force_refresh=True)
        payload = _rtt_request(RTT_STOPS_URL, token)

    if isinstance(payload, dict) and payload.get("error") == "Invalid or expired token":
        token = get_access_token(force_refresh=True)
        payload = _rtt_request(RTT_STOPS_URL, token)

    raw_stops = payload.get("stops", []) if isinstance(payload, dict) else []

    stops = [
        {
            "description": s.get("description"),
            "shortCode": s.get("shortCode"),
            "uniqueIdentity": s.get("uniqueIdentity"),
        }
        for s in raw_stops
        if s.get("namespace") == RTT_NAMESPACE and s.get("description") and s.get("shortCode")
    ]
    stops.sort(key=lambda s: s["description"])
    return stops


def get_stops(force_refresh=False):
    """Return the cached station list, fetching it on first use (or on demand)."""
    global _stops_cache
    with stops_lock:
        if _stops_cache is None or force_refresh:
            try:
                _stops_cache = fetch_stops_from_api()
            except Exception as exc:
                print(f"[stops] Unable to fetch station list: {exc}", flush=True)
                if _stops_cache is None:
                    _stops_cache = []
        return _stops_cache


def initialize_route_descriptions():
    """Backfill from/to_description for the default route once the station list is available."""
    stops = get_stops()
    if not stops:
        return
    by_code = {s["shortCode"].upper(): s["description"] for s in stops}
    with route_lock:
        if not current_route["from_description"]:
            current_route["from_description"] = by_code.get(current_route["from"])
        if not current_route["to_description"]:
            current_route["to_description"] = by_code.get(current_route["to"])


def has_departed(service):
    """True once RTT has recorded this service actually leaving the board's
    station. Used to drop trains brought back by the lookback window that
    have already gone, matching realtimetrains.co.uk's departure board."""
    temporal_data = service.get("temporalData", {}) or {}
    departure_block = temporal_data.get("departure")
    return isinstance(departure_block, dict) and bool(departure_block.get("realtimeActual"))


def _board_now():
    """The board's notion of "now" - a seam so tests can pin the clock."""
    return datetime.now()


def _comparable_now(expected_dt, now):
    """`now` in the same naive/aware form as `expected_dt`."""
    if expected_dt.tzinfo is not None and now.tzinfo is None:
        return now.astimezone(expected_dt.tzinfo)
    if expected_dt.tzinfo is None and now.tzinfo is not None:
        return now.astimezone().replace(tzinfo=None)
    return now


def _expected_departure_passed(train, now, grace_minutes=0):
    """True once the train's expected departure minute (plus any grace
    minutes) is over. Board times are to the minute, so a train counts as due
    for the whole of that minute."""
    expected_dt = train["_scheduled_dt"] + timedelta(minutes=train.get("_delay_minutes") or 0)
    return expected_dt + timedelta(minutes=1 + grace_minutes) <= _comparable_now(expected_dt, now)


def mark_overdue_at_platform(train, now):
    """A train still at the platform after the time RTT expected it to leave
    is late, even if RTT hasn't moved its expected time yet. Show "Delayed"
    with no time rather than a stale "On time" or "Exp 20:47"."""
    if (train.get("atPlatform") and train["status"] != "Cancelled"
            and _expected_departure_passed(train, now, HELD_GRACE_MINUTES)):
        train["status"] = "Delayed"
        train["expected"] = "Delayed"
    return train


def is_still_on_board(train, now):
    """Whether a (not recorded as departed) train belongs on the board,
    matching realtimetrains.co.uk: anything RTT reports as at the platform
    stays, however late; otherwise a train drops off once its expected
    departure minute has passed. The lookback window otherwise brings back
    trains that left without RTT recording it (their forecast stuck in the
    past) and cancelled trains whose time has gone."""
    if train.get("atPlatform"):
        return True
    return not _expected_departure_passed(train, now)


def fetch_and_normalize_trains():
    now = _board_now()
    services = [s for s in fetch_rtt_services() if not has_departed(s)]
    candidates = [normalize_service_to_train(service, 0) for service in services]
    # Filter before taking the first 10, so gone trains don't use up slots.
    candidates = [mark_overdue_at_platform(t, now) for t in candidates if is_still_on_board(t, now)]
    candidates.sort(key=lambda t: t["_scheduled_dt"])
    normalized = candidates[:10]
    for idx, train in enumerate(normalized):
        train["id"] = idx + 1
    for train in normalized:
        if train["status"] == "Cancelled" and train.get("uniqueIdentity"):
            try:
                train["destination"] = scheduled_service_destination(train["uniqueIdentity"])
            except Exception:
                # A detail outage should not prevent the departure board
                # from updating. Keep the listing destination and retry.
                pass
    return normalized


RATE_LIMIT_MESSAGE = "Too many requests"
REFRESH_ERROR_MESSAGE = "Live departures temporarily unavailable - retrying..."
REFRESH_SECONDS = 30


def _set_refresh_error(message, retry_total=None):
    global last_refresh_error, last_retry_total
    with refresh_error_lock:
        last_refresh_error = message
        last_retry_total = retry_total


def _record_refresh_failure(exc):
    if isinstance(exc, RttRateLimitedError):
        _set_refresh_error(RATE_LIMIT_MESSAGE, exc.retry_after)
    else:
        _set_refresh_error(REFRESH_ERROR_MESSAGE)


def feed_status():
    """The error fields sent with every train_update. While RTT has us rate
    limited, retryAfter is the seconds left (worked out at send time, so a
    client's own clock doesn't matter) and retryTotal the whole wait."""
    with refresh_error_lock:
        error, total = last_refresh_error, last_retry_total
    status = {"error": error, "retryAfter": None, "retryTotal": None}
    if total is not None:
        status["retryAfter"] = round(rate_limit_remaining(), 1)
        status["retryTotal"] = total
    return status


def route_codes(route=None):
    """The from/to codes a board of trains belongs to, sent with every
    train_update so the page can tell a new route's departures from a slower
    refresh of the old one that lands after the switch."""
    route = route or get_current_route()
    return {"from": route.get("from"), "to": route.get("to")}


def refresh_and_broadcast():
    """Fetch the latest trains for the current route and push them to every client.

    On failure, the existing `trains` cache is left untouched - a transient
    RTT/token error should not wipe a board that already has good data on
    it. tick() retries on its own, so that doubles as a silent retry.
    Clients are told about the error via the "error" field so they can show
    a subtle notice, but they keep rendering whatever `trains` already
    contains. Only when there's no cached data at all (e.g. a fresh page
    load during an outage) does the error actually read as "no data".

    Returns True when RTT has rate limited us, so tick() knows to wait out
    the Retry-After instead of its usual interval.
    """
    route = route_codes()
    try:
        normalized = with_journey_arrivals(fetch_and_normalize_trains())
        with state_lock:
            # The route changed while this was fetching: these trains are for
            # the old one, and the change's own refresh is already on its way.
            if route_codes() != route:
                return False
            trains[:] = normalized
            payload = public_payload(trains)
        _set_refresh_error(None)
        socketio.emit("train_update", {"trains": payload, "route": route, **feed_status()})
        return False
    except Exception as exc:
        print(f"[route] RTT refresh error: {exc}", flush=True)
        _record_refresh_failure(exc)
        with state_lock:
            payload = public_payload(trains)
        socketio.emit("train_update", {"trains": payload, "route": route, **feed_status()})
        return isinstance(exc, RttRateLimitedError)


def seed_trains():
    global trains
    with state_lock:
        if not RTT_TOKEN:
            print("[4/5] RTT_TOKEN is not set. Waiting for live data...", flush=True)
            trains = []
            return

        try:
            trains = with_journey_arrivals(fetch_and_normalize_trains())
        except Exception as exc:
            print(f"[4/5] RTT API unavailable: {exc}", flush=True)
            trains = []
            _record_refresh_failure(exc)


def next_refresh_delay(rate_limited):
    """Seconds until tick() should refresh again. After a 429 that's exactly
    when Retry-After runs out (plus a moment), so the board comes back when
    the countdown says it will; otherwise the usual interval, stretched if a
    per-train lookup tripped the limit."""
    remaining = rate_limit_remaining()
    if rate_limited:
        return remaining + 0.5
    if remaining > 0:
        return max(REFRESH_SECONDS, remaining + 0.5)
    return REFRESH_SECONDS


def tick():
    """Background loop: refreshes the board from RTT live data."""
    while True:
        rate_limited = False
        if not RTT_TOKEN:
            print("[tick] RTT_TOKEN is not set. Waiting for live data...", flush=True)
            socketio.emit("train_update", {"trains": [], "error": "RTT_TOKEN is not configured."})
        else:
            rate_limited = refresh_and_broadcast()

        socketio.sleep(next_refresh_delay(rate_limited))


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/stops")
def api_stops():
    return jsonify({"stops": get_stops()})


@app.route("/api/calling-points/<path:unique_identity>")
def api_calling_points(unique_identity):
    """Stop-by-stop calling points for one train, fetched on demand when a
    card is expanded on the board (rather than upfront for every train, to
    avoid a burst of extra RTT requests on every 30s refresh)."""
    with route_lock:
        current_short_codes = [current_route["from"]] if current_route.get("from") else None
        to_short_codes = [current_route["to"]] if current_route.get("to") else None
    try:
        points = fetch_calling_points(
            unique_identity,
            current_short_codes=current_short_codes,
            to_short_codes=to_short_codes,
        )
    except RttRateLimitedError as exc:
        print(f"[calling-points] {unique_identity} failed: {exc}", flush=True)
        # Rounded up so the page never counts down to zero before RTT will
        # take requests again; the page does the counting from here.
        wait = max(1, math.ceil(rate_limit_remaining() or exc.retry_after))
        response = jsonify({"error": "Too many requests", "retryAfter": wait})
        response.headers["Retry-After"] = str(wait)
        return response, 429
    except Exception as exc:
        print(f"[calling-points] {unique_identity} failed: {exc}", flush=True)
        return jsonify({"error": "Couldn't load calling points for this train."}), 502
    return jsonify({"points": points})


@socketio.on("connect")
def on_connect():
    with state_lock:
        payload = public_payload(trains)
        route = route_codes()
    status = feed_status()
    # Send the current state to the client that just connected only - a bare
    # socketio.emit broadcasts, which made every open board re-render (and
    # collapse/reload any open calling points) whenever anyone connected.
    socketio.emit("train_update", {"trains": payload, "route": route, **status}, room=request.sid)
    socketio.emit("route_updated", get_current_route(), room=request.sid)


@socketio.on("set_route")
def on_set_route(data):
    """A client is asking to point the (shared) board at a different from/to route."""
    data = data or {}
    from_code = strip_namespace_prefix(str(data.get("from") or "").strip()).upper()
    to_code = strip_namespace_prefix(str(data.get("to") or "").strip()).upper()
    from_description = data.get("fromDescription")
    to_description = data.get("toDescription")

    if not from_code or not to_code:
        socketio.emit(
            "route_error",
            {"message": "Both a from and to station are required."},
            room=request.sid,
        )
        return

    if from_code == to_code:
        socketio.emit(
            "route_error",
            {"message": "From and to can't be the same station."},
            room=request.sid,
        )
        return

    # Validate against the known station list when we have one; if the list
    # is temporarily unavailable, fail open rather than blocking every route
    # change on it.
    stops = get_stops()
    if stops:
        valid_codes = {s["shortCode"].upper() for s in stops}
        by_code = {s["shortCode"].upper(): s["description"] for s in stops}
        if from_code not in valid_codes or to_code not in valid_codes:
            socketio.emit(
                "route_error",
                {"message": "Unrecognised station - please pick one from the suggestions."},
                room=request.sid,
            )
            return
        from_description = from_description or by_code.get(from_code)
        to_description = to_description or by_code.get(to_code)

    with state_lock:
        if route_codes() != {"from": from_code, "to": to_code}:
            # The old route's trains no longer apply. If the new route's
            # fetch fails, the board should say so, not keep showing them.
            trains.clear()
        set_current_route(from_code, to_code, from_description, to_description)
    socketio.emit("route_updated", get_current_route())
    refresh_and_broadcast()


background_started = False


def start_background_thread():
    global background_started
    if not background_started:
        background_started = True
        seed_trains()
        initialize_route_descriptions()
        print("[4/5] Trains seeded, starting background ticker thread...", flush=True)
        # Explicit daemon=True so this thread can never block the process
        # from exiting or interfere with the reloader.
        t = threading.Thread(target=tick, daemon=True)
        t.start()


if __name__ == "__main__":
    start_background_thread()
    print("[5/5] Starting web server on http://127.0.0.1:5000 ...", flush=True)
    try:
        # use_reloader=False: the auto-reloader re-executes this whole file
        # in a subprocess, which is unnecessary here and can cause issues
        # on some Windows terminal setups.
        socketio.run(
            app,
            host="127.0.0.1",
            port=5000,
            debug=True,
            use_reloader=False,
            allow_unsafe_werkzeug=True,
        )
    except Exception:
        import traceback
        traceback.print_exc()
        input("\nServer crashed - press Enter to close this window...")
else:
    # In case this is imported under a WSGI runner
    start_background_thread()
