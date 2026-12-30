"""
Train Tracker - Flask + Flask-SocketIO backend.

Shows live departures between two stations from the Realtime Trains (RTT)
API. Each visitor picks their own route; everyone watching the same route
shares one board (one set of RTT requests), refreshed in the background and
pushed to them over Socket.IO.

Run locally with `python app.py`; in production use wsgi.py under gunicorn
(see the README's Deploying section).
"""

import json
import logging
import math
import os
import re
import threading
import time
from collections import deque
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache
from urllib.parse import urlencode

from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request
from flask_socketio import SocketIO, join_room, leave_room
from werkzeug.middleware.proxy_fix import ProxyFix

import journeys
import looks

# Settings come from environment variables; a local .env file (gitignored)
# fills in any that aren't set, which is how RTT_TOKEN is kept out of git.
load_dotenv()

# RTT gives UK clock times and the app compares them with the server's own
# clock. Hosts such as Render run on UTC, an hour out during British Summer
# Time, so keep UK time whatever the server is set to (TZ can override).
os.environ.setdefault("TZ", "Europe/London")
if hasattr(time, "tzset"):  # not on Windows, which runs on local time anyway
    time.tzset()


def _env_flag(name, default="false"):
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("train_tracker")

# "production" turns on the checks a public deployment needs (see
# check_production_config); anything else is local development.
APP_ENV = os.getenv("APP_ENV", "development").strip().lower()
IS_PRODUCTION = APP_ENV == "production"
DEV_SECRET_KEY = "train-tracker-dev-secret"

# How long browsers may reuse an operator logo without asking the server
# again. Logos hardly ever change. app.js and style.css keep Flask's default
# (check with the server each time) because they change with every deploy
# under the same URL, and a long cache would leave visitors on old code.
LOGO_MAX_AGE_SECONDS = 24 * 60 * 60


class TrainTrackerFlask(Flask):
    def get_send_file_max_age(self, filename):
        if filename and filename.replace("\\", "/").startswith("operators/"):
            return LOGO_MAX_AGE_SECONDS
        return super().get_send_file_max_age(filename)


app = TrainTrackerFlask(__name__)
app.config["SECRET_KEY"] = os.getenv("SECRET_KEY", DEV_SECRET_KEY)
# Behind a hosting platform's HTTPS proxy, take the visitor's address and
# scheme from its X-Forwarded-* headers - for the per-visitor request limits
# and Socket.IO's same-origin check. Only set this when a proxy is in front:
# otherwise anyone could fake those headers.
if _env_flag("TRUST_PROXY"):
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

# Browsers may only open a Socket.IO connection from this site itself unless
# CORS_ALLOWED_ORIGINS lists other origins (comma separated).
_cors_origins = [o.strip() for o in os.getenv("CORS_ALLOWED_ORIGINS", "").split(",") if o.strip()]
socketio = SocketIO(app, cors_allowed_origins=_cors_origins or None, async_mode="threading")


def check_production_config():
    """Refuse to start a production server with settings that are only safe
    on your own computer."""
    if IS_PRODUCTION and app.config["SECRET_KEY"] == DEV_SECRET_KEY:
        raise RuntimeError("APP_ENV=production needs SECRET_KEY set to a long random value.")
    if not os.getenv("RTT_TOKEN"):
        log.warning("RTT_TOKEN is not set - boards will show no departures.")

RTT_BASE_URL = os.getenv("RTT_BASE_URL", "https://data.rtt.io").rstrip("/")
RTT_NAMESPACE = os.getenv("RTT_NAMESPACE", "gb-nr")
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
# little after the train moves (and the board polls every 90s), so a train
# that left on time can show "at platform" for a minute or two - without
# this it would flash "Delayed" and send a false held alert.
HELD_GRACE_MINUTES = 2
# The same for every stop but the board's own station. Longer, because RTT
# sometimes misses a train leaving a stop altogether: it's usually recorded at
# the next one before this is up, rather than reading "Delayed" as it pulls in.
OTHER_STOP_GRACE_MINUTES = 5
# How long a cancelled train stays on the board after its time, so someone
# turning up late for it can see what happened. RTT_LOOKBACK_MINUTES has to
# reach back this far for RTT to still list it.
CANCELLED_KEEP_MINUTES = 30
# Only this many of them are shown, the latest ones.
MAX_PAST_CANCELLED = 5
# How long a train stays on an arrivals board after arriving, so someone
# meeting it can see that it's in and where.
ARRIVED_KEEP_MINUTES = 3
RTT_STOPS_URL = os.getenv("RTT_STOPS_URL", f"{RTT_BASE_URL}/data/stops")

# RTT answers HTTP 429 when we've asked too often, with a Retry-After header
# saying how long to back off. Until this monotonic deadline passes, every
# RTT request fails straight away without touching the network, so the
# per-train journey lookups don't keep hammering the API in the meantime.
rate_limit_lock = threading.Lock()
_rate_limited_until = 0.0
_rate_limit_total = 0
DEFAULT_RETRY_AFTER = 60

# Cached access token for the data endpoints. Fetched on first use, then
# again shortly before the validUntil time RTT gives with it, so requests
# don't fail on an expired token first. A 401 still gets a new one, in case
# RTT ends a token early.
access_token_lock = threading.RLock()
_access_token = None
# When the cached token should be replaced (monotonic), or None if RTT gave
# no usable validUntil - then it's kept until RTT rejects it.
_access_token_renew_at = None
# How long before validUntil a token is replaced, so a request made just
# before it runs out (or a server clock a little behind RTT's) doesn't fail.
TOKEN_RENEW_SECONDS = 60

# Cached station list from /data/stops, used to populate the from/to
# autocomplete and to validate routes a client asks us to switch to.
stops_lock = threading.RLock()
_stops_cache = None
# When the station list is next fetched (monotonic): a day after a good
# fetch, or a minute after a failed one - so an RTT outage doesn't mean a
# request per route change, but also doesn't leave the list empty for the
# rest of the process's life.
_stops_retry_at = 0.0
STOPS_RETRY_SECONDS = 60
# A good list is fetched again after this long, so a server that runs for
# weeks still picks up new stations.
STOPS_MAX_AGE_SECONDS = 24 * 60 * 60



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


TIMETABLED = "Timetabled"
ARRIVED = "Arrived"
LIVE_TIME_FIELDS = ("realtimeForecast", "realtimeActual",
                    "realtimeAdvertisedLateness", "realtimeInternalLateness")


def has_live_data(temporal_data):
    """Whether RTT has any live information for a service at a stop: a
    forecast, recorded or lateness time on its arrival or departure, or a
    report of it standing at the platform."""
    temporal_data = temporal_data or {}
    if temporal_data.get("status") == "AT_PLATFORM":
        return True
    for block in (temporal_data.get("departure"), temporal_data.get("arrival")):
        if isinstance(block, dict) and any(block.get(f) is not None for f in LIVE_TIME_FIELDS):
            return True
    return False




def platform_of(location_metadata, is_cancelled):
    """(platform, whether it's only planned) for a train at one stop, with
    "—" if there's none to show.

    Only "actual" is a confirmed platform. If it's missing, fall back to
    "planned" but flag it as an estimate (ignore "forecast" entirely - it's
    not reliable enough to present as a platform number). A train that's
    cancelled here won't use any platform, so show none (as
    realtimetrains.co.uk does) rather than its old planned one."""
    platform = (location_metadata or {}).get("platform") or {}
    if is_cancelled:
        return "—", False
    if platform.get("actual"):
        return str(platform["actual"]), False
    if platform.get("planned"):
        return str(platform["planned"]), True
    return "—", False


def normalize_service_to_train(service, train_id, arriving=False):
    """Convert an RTT location service into the existing train payload shape.

    For an arrivals board (arriving) the times are its arrival here and
    "destination" holds where it has come from. One that's here reads
    "Arrived".

    A rail replacement bus with no live data here is "timetableOnly": RTT
    has nothing on where it is, so it shows "Timetabled" rather than being
    called on time or (once its time passes) "Delayed"."""
    temporal_data = service.get("temporalData", {}) or {}

    # RTT calls a service at a station via a "departure" block (and/or an
    # "arrival" block if it's not originating here). Prefer departure since
    # that's what a departure board cares about; fall back to arrival for
    # services that terminate at this location.
    departure_block = temporal_data.get("departure")
    arrival_block = temporal_data.get("arrival")
    primary_block = departure_block if isinstance(departure_block, dict) and not arriving else arrival_block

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
        if primary_block is departure_block and not arriving:
            lateness_blocks.append(arrival_block)
        for block in lateness_blocks:
            lateness = _lateness_minutes(block)
            if lateness is not None:
                delay_minutes = max(lateness, 0)
                break

    schedule_metadata = service.get("scheduleMetadata", {}) or {}
    mode = (schedule_metadata.get("modeType") or "TRAIN").upper()
    timetable_only = mode == "BUS" and not has_live_data(temporal_data)

    at_platform = temporal_data.get("status") == "AT_PLATFORM"
    arrived_dt = parse_datetime((primary_block or {}).get("realtimeActual")) if arriving else None

    if is_cancelled:
        status = "Cancelled"
        expected = "Cancelled"
    elif arriving and (arrived_dt or at_platform):
        status = ARRIVED
        expected = f"{ARRIVED} {arrived_dt.strftime('%H:%M')}" if arrived_dt else ARRIVED
    elif timetable_only:
        status = TIMETABLED
        expected = TIMETABLED
    elif delay_minutes > 0:
        status = "Delayed"
        expected = expected_text("Delayed", scheduled_dt, delay_minutes)
    else:
        status = "On time"
        expected = "On time"

    ends = [(segment.get("location") or {}).get("description")
            for segment in service.get("origin" if arriving else "destination") or []]
    ends = [name for name in ends if name]
    # A train that joined up on the way has come from more than one place.
    destination = " & ".join(ends) if arriving else (ends[0] if ends else "")

    platform, platform_estimated = platform_of(service.get("locationMetadata"), is_cancelled)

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
        "timetableOnly": timetable_only,
        "arriving": arriving,
        "operatorCode": operator_code,
        "operatorName": operator_name,
        "uniqueIdentity": unique_identity,
        "_scheduled_dt": scheduled_dt,
        "_delay_minutes": delay_minutes,
        # Whether the board query had anything live for it here; if not,
        # its stops can give it a delay (apply_carried_delay).
        "_has_live_data": has_live_data(temporal_data),
        # Starts its journey here (no arrival), so there's nowhere up the
        # line for it to be held - see trains_to_check().
        "_starts_here": (not arriving and isinstance(departure_block, dict)
                         and not isinstance(arrival_block, dict)),
        # RTT's live "the train is physically at the platform" flag, at the
        # boarding station. Public (no underscore) because the calling-points
        # panel uses it to show the train's position before it departs; also
        # keeps late trains on the board - see is_still_on_board().
        "atPlatform": at_platform,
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




def build_rtt_params(route, now=None):
    """Build RTT query params for a from/to route, or for every departure
    from a station if "to" is blank. An arrivals board asks about the "to"
    station instead, for trains from anywhere if "from" is blank."""
    if now is None:
        now = datetime.now()

    arrivals = bool(route.get("arrivals"))
    station, other = (route["to"], route.get("from")) if arrivals else (route["from"], route.get("to"))
    params = {
        "code": strip_namespace_prefix(station),
        "timeWindow": str(RTT_TIME_WINDOW),
    }
    if other:
        params["filterFrom" if arrivals else "filterTo"] = strip_namespace_prefix(other)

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


def _rtt_request(url, bearer_token):
    """Issue a bearer-authenticated request against the RTT API and return the parsed JSON body."""
    remaining = rate_limit_remaining()
    if remaining > 0:
        raise RttRateLimitedError(
            f"RTT rate limited - waiting {remaining:.0f}s before retrying",
            _rate_limit_total or remaining,
        )
    request = urllib.request.Request(
        url,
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
        # RTT answers an expired/invalid token with HTTP 401 (and {"error":
        # "Invalid or expired token"} in the body). Raise a distinct type so
        # rtt_get() can tell it from any other failure and retry with a
        # freshly fetched token - otherwise every request would keep failing
        # with 401 until the process restarted.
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
    """Exchange RTT_TOKEN for a short-lived access token via GET
    /api/get_access_token. Returns (token, seconds until RTT's validUntil),
    the seconds None if it didn't give a usable one."""
    if not RTT_TOKEN:
        raise RuntimeError("RTT_TOKEN is not set. Configure it before using the RTT API.")

    payload = _rtt_request(RTT_ACCESS_TOKEN_URL, RTT_TOKEN)

    token = payload.get("token") or payload.get("access_token")
    if not token:
        raise RuntimeError(f"RTT access token response did not include a token: {payload}")
    return token, token_seconds_left(payload.get("validUntil"))


def token_seconds_left(valid_until, now=None):
    """Seconds from now until a token's validUntil, or None if it's missing,
    unreadable or already past. A time with no offset is taken as UK time,
    like RTT's other times."""
    when = parse_datetime(valid_until)
    if when is None:
        return None
    now = now or datetime.now(timezone.utc)
    if when.tzinfo is None:
        when = when.astimezone()
    seconds = (when - now).total_seconds()
    return seconds if seconds > 0 else None


def token_renew_delay(seconds_left):
    """Seconds until a token with seconds_left to run should be replaced:
    TOKEN_RENEW_SECONDS before it expires, but never before half its life
    has gone, so a very short-lived token isn't fetched on every request."""
    return max(seconds_left - TOKEN_RENEW_SECONDS, seconds_left / 2)


def get_access_token(expired=None):
    """Return the cached access token, fetching a new one first if there
    isn't one yet or it's due to be replaced. expired is a token RTT has just
    rejected: a new one is fetched only if that's still the cached one, so
    when several requests are rejected together just the first fetches a
    new token and the rest use it."""
    global _access_token, _access_token_renew_at
    with access_token_lock:
        due = _access_token_renew_at is not None and time.monotonic() >= _access_token_renew_at
        if _access_token is None or due or (expired is not None and expired == _access_token):
            token, seconds_left = fetch_access_token()
            _access_token = token
            _access_token_renew_at = (None if seconds_left is None
                                      else time.monotonic() + token_renew_delay(seconds_left))
        return _access_token


def rtt_get(url, what):
    """GET an RTT data endpoint with the cached access token, retrying once
    with a new token if RTT says it has expired (HTTP 401).

    An error RTT reports in a successful response raises RuntimeError ("RTT
    <what> error: ...") rather than coming back as a payload. Otherwise
    callers would read it as an empty result - "zero departures", say - and
    wipe a board that already has good data on it; raising lets them keep it."""
    token = get_access_token()
    try:
        payload = _rtt_request(url, token)
    except RttTokenExpiredError:
        payload = _rtt_request(url, get_access_token(expired=token))

    if isinstance(payload, dict) and payload.get("error"):
        raise RuntimeError(f"RTT {what} error: {payload['error']}")
    return payload


def fetch_rtt_services(route):
    """Fetch services from the RTT location endpoint."""
    params = build_rtt_params(route=route)
    url = f"{RTT_BASE_URL}/{RTT_NAMESPACE}/location?{urlencode(params)}"
    return rtt_get(url, "location").get("services", [])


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
    live_dt, delay = _block_live_time(primary_block, scheduled_dt)

    # The arrival side, kept separately: "time" above is the departure at
    # intermediate stops, but "when do I get there" needs the arrival.
    arrival_scheduled_dt = None
    arrival_live_dt = None
    arrival_delay = None
    if arrival_block:
        for field in ["scheduleAdvertised", "scheduleInternal"]:
            arrival_scheduled_dt = parse_datetime(arrival_block.get(field))
            if arrival_scheduled_dt:
                break
        arrival_live_dt, arrival_delay = _block_live_time(arrival_block, arrival_scheduled_dt)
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

    platform, platform_estimated = platform_of(location.get("locationMetadata"), is_cancelled)

    return {
        "platform": platform,
        "platformEstimated": platform_estimated,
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
        # RTT has seen it close to this stop, so the panel can show it nearly
        # there rather than just somewhere on the way.
        "approaching": temporal_data.get("status") in ("APPROACHING", "ARRIVING"),
        "hasArrived": bool(arrival_block and arrival_block.get("realtimeActual")),
        "canAlight": call_allows(temporal_data, ALIGHTING_CALL_TYPES),
        "_scheduled_dt": scheduled_dt,
        # For carry_delay_forward(): the minutes late RTT gives each side
        # (None if it gives nothing), and whether "time" is the arrival.
        "_delay": delay,
        "_arrival_scheduled_dt": arrival_scheduled_dt,
        "_arrival_delay": arrival_delay,
        "_time_is_arrival": primary_block is arrival_block,
    }


def _block_live_time(block, scheduled_dt):
    """(live time, minutes late) for one of a stop's timing blocks: its
    recorded or forecast time, or else - as the card does - its scheduled
    time plus RTT's minutes-late figure. The live time is None when RTT
    gives none, or only a figure of 0 or less (on time); the minutes are
    None only when RTT says nothing at all."""
    live_dt = parse_datetime(block.get("realtimeActual")) or parse_datetime(block.get("realtimeForecast"))
    if live_dt:
        try:
            delay = int((live_dt - scheduled_dt).total_seconds() // 60) if scheduled_dt else None
        except TypeError:  # one has a timezone and the other doesn't
            delay = None
        return live_dt, delay
    lateness = _lateness_minutes(block)
    if lateness is not None and lateness > 0 and scheduled_dt:
        return scheduled_dt + timedelta(minutes=lateness), lateness
    return None, lateness


def carry_delay_forward(points):
    """A stop still to come that RTT gives no time or figure for takes the
    last delay RTT gave before it, at an earlier stop or on its way into
    this one: 6 minutes late there makes it scheduled + 6 here. Those times
    are marked delayCarried (departure, or "time") and arrivalDelayCarried.
    Being early or on time carries nothing. Cancelled stops neither give
    nor take a delay. Updates points in place."""
    last = None
    for point in points:
        if point.get("status") == "cancelled":
            continue
        upcoming = point.get("status") == "future" and not point.get("noReport")
        sides = ["time"] if point["_time_is_arrival"] else ["arrival", "time"]
        for side in sides:
            known = point["_arrival_delay"] if side == "arrival" else point["_delay"]
            if known is not None:
                last = known
                continue
            if not upcoming or last is None or last <= 0:
                continue
            carried = lambda scheduled: (scheduled + timedelta(minutes=last)).strftime("%H:%M")
            if side == "arrival" or point["_time_is_arrival"]:
                if point["_arrival_scheduled_dt"] and not point.get("arrivalCancelled"):
                    point["arrivalLiveTime"] = carried(point["_arrival_scheduled_dt"])
                    point["arrivalDelayCarried"] = True
            if side == "time" and point["_scheduled_dt"]:
                point["liveTime"] = point["expected"] = carried(point["_scheduled_dt"])
                point["delayCarried"] = True
    return points


def _reached(point):
    """RTT has recorded the train at this stop (or standing there)."""
    return (point.get("status") in ("departed", "arrived")
            or bool(point.get("atPlatform")) or bool(point.get("hasArrived")))


# RTT's call types a passenger can get on at (a normal stop, or pick up
# only) and get off at (a normal stop, or set down only). OPERATIONAL_ONLY
# and null (no stop planned) allow neither.
BOARDING_CALL_TYPES = {"ADVERTISED_OPEN", "ADVERTISED_PICK_UP"}
ALIGHTING_CALL_TYPES = {"ADVERTISED_OPEN", "ADVERTISED_SET_DOWN"}


def call_allows(temporal_data, allowed):
    """Whether a stop's call type is one of `allowed`, by RTT's
    realtimeCallType (which reflects changes on the day), falling back to
    scheduledCallType. True if RTT sends neither field."""
    temporal_data = temporal_data or {}
    for field in ("realtimeCallType", "scheduledCallType"):
        if field in temporal_data:
            return temporal_data[field] in allowed
    return True


def mark_passed_without_report(points):
    """A stop with no recorded time that comes before one RTT has recorded
    the train at was passed without a report (as realtimetrains.co.uk puts
    it): it's shown as passed, with no time under it, not as still to come.
    Updates points in place."""
    last = max((i for i, p in enumerate(points) if _reached(p)), default=0)
    for point in points[:last]:
        if point.get("status") == "future" and not _reached(point):
            point["status"] = "departed"
            point["noReport"] = True
    return points


# RTT's /rtt/service answer for each train, kept briefly so the board's
# arrival lookups and every viewer's calling-points panel share one request
# instead of each asking RTT again. The raw answer is kept, not the worked-out
# stops: those depend on the time now (passed, held), so they're worked out
# afresh from it on every use.
SERVICE_CACHE_SECONDS = int(os.getenv("SERVICE_CACHE_SECONDS", "30"))
# A calling-points panel for a train still FAR_STOPS_MINUTES or more away
# takes an answer up to this old: its stops hardly change that far out, and
# an open panel otherwise asks again on every board update.
FAR_STOPS_MINUTES = 30
FAR_STOPS_CACHE_SECONDS = int(os.getenv("FAR_STOPS_CACHE_SECONDS", "300"))
_service_cache = {}
_service_cache_lock = threading.Lock()


def fetch_service(unique_identity, max_age=None):
    """RTT's /rtt/service answer for one service, from the cache when it's
    under max_age seconds old (SERVICE_CACHE_SECONDS if not given).
    Failures aren't cached."""
    max_age = SERVICE_CACHE_SECONDS if max_age is None else max_age
    now = time.monotonic()
    with _service_cache_lock:
        cached = _service_cache.get(unique_identity)
    if cached and now - cached[0] < max_age:
        return cached[1]

    url = f"{RTT_BASE_URL}/rtt/service?{urlencode({'uniqueIdentity': unique_identity}, safe=':')}"
    payload = rtt_get(url, "service")
    fetched = time.monotonic()
    with _service_cache_lock:
        _service_cache[unique_identity] = (fetched, payload)
        # Drop the ones too old to use, so the cache doesn't grow.
        keep = max(SERVICE_CACHE_SECONDS, FAR_STOPS_CACHE_SECONDS)
        for stale in [k for k, (at, _) in _service_cache.items()
                      if fetched - at >= keep]:
            del _service_cache[stale]
    return payload


def fetch_calling_points(unique_identity, current_short_codes=None, to_short_codes=None,
                         timetable_only=False, max_age=None):
    """Fetch the full stop-by-stop calling points for one service from
    RTT's /rtt/service lookup, keyed by its uniqueIdentity (e.g.
    "gb-nr:C82320:2026-07-26" - namespace:identity:departureDate, taken
    straight from that service's scheduleMetadata.uniqueIdentity).

    timetable_only is for a bus with no live data (see
    normalize_service_to_train): RTT never records it anywhere, so it
    isn't treated as held - its stops keep their timetabled times and each
    is marked timetableOnly for the panel to draw plainly."""
    payload = fetch_service(unique_identity, max_age)

    service_block = payload.get("service", {}) if isinstance(payload, dict) else {}
    raw_locations = service_block.get("locations", []) if isinstance(service_block, dict) else []

    now = datetime.now()
    points = [
        normalize_calling_point(loc, now, current_short_codes, to_short_codes)
        for loc in raw_locations
    ]
    points.sort(key=lambda p: (p["_scheduled_dt"] is None, p["_scheduled_dt"]))

    mark_passed_without_report(points)
    # Before push_back_held_forecasts(), which goes by when RTT expected it.
    if not timetable_only:
        carry_delay_forward(points)
    # The held checks below go by clock times alone, so one that isn't due to
    # start until tomorrow would look like it's hours overdue. Nothing that
    # hasn't started yet can be held.
    starts = points[0]["_scheduled_dt"] if points else None
    started = starts is None or starts <= _comparable_now(starts, now) or any(_reached(p) for p in points)
    for point in points:
        for internal in [key for key in point if key.startswith("_")]:
            del point[internal]
    if timetable_only:
        for point in points:
            point["timetableOnly"] = True
    elif started:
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


# --- Checking trains one by one, and their arrivals ---
# The board query doesn't say where a train has got to, so the next few to
# leave have their calling points looked up, to catch any held up the line or
# already gone. Cached so refreshes close together don't re-fetch them every
# time: 170s means about every 3 minutes, however the refreshes between are
# spaced. These lookups are most of what a board costs from RTT's request
# limits (see REFRESH_SECONDS).
JOURNEY_CACHE_SECONDS = int(os.getenv("JOURNEY_CACHE_SECONDS", "170"))
# Trains still FAR_CHECK_MINUTES or more away are checked less often: about
# every 6 minutes. Nothing up the line matters much yet, and a train that becomes
# overdue is checked again straight away (see journey_arrival).
FAR_CHECK_MINUTES = 20
FAR_CHECK_CACHE_SECONDS = int(os.getenv("FAR_CHECK_CACHE_SECONDS", "315"))
JOURNEY_LOOKUP_WORKERS = 4
# How many of a board's trains are checked, and how far ahead: a train
# leaving later than this moves up into it well before it matters, so it
# isn't worth RTT requests yet.
MAX_CHECKED_TRAINS = 5
CHECK_AHEAD_MINUTES = 60
# How many trains a board shows, plus the latest cancelled ones past their
# time (see MAX_PAST_CANCELLED).
# They all come in the one board query.
BOARD_TRAINS = 10
# Trains on the board can reach the "to" station well after the last of them
# leaves, so the arrivals query (fetch_arrival_times) looks this much further.
ARRIVALS_EXTRA_MINUTES = 360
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


def _overdue_since(due_hhmm, now, grace_minutes):
    """Whether clock time due_hhmm, plus the grace period, is over (and within
    12 hours, so a time later today isn't read as one long past)."""
    return 1 + grace_minutes <= _minutes_between(due_hhmm, now.strftime("%H:%M")) < 12 * 60


def _waiting_overdue(waiting, now):
    """Whether a train has been waiting on a stop (see _waiting_at) for too
    long: HELD_GRACE_MINUTES at the board's own station, or
    OTHER_STOP_GRACE_MINUTES anywhere else. If the board's station is so close
    that its own time runs out first, that counts too: the card reads
    "Delayed" by then (mark_overdue)."""
    grace = HELD_GRACE_MINUTES if waiting["atBoardStation"] else OTHER_STOP_GRACE_MINUTES
    board_due = waiting["boardStationDue"]
    return (_overdue_since(waiting["liveTime"], now, grace)
            or bool(board_due) and _overdue_since(board_due, now, HELD_GRACE_MINUTES))


def _waiting_at(points):
    """The stop RTT's reports say a train is waiting on: where it's standing,
    or else the next stop it hasn't been recorded at. Shared by the panel
    (push_back_held_forecasts) and the card (_held_up_the_line) so they agree.

    {"index", "station", "standing", "time" (scheduled), "liveTime" (when RTT
    expected it), "atBoardStation", "boardStationDue"}, with both times its
    departure if it's standing there, otherwise its arrival (or departure,
    where it starts). boardStationDue is when RTT expected it to leave the
    board's station, if that's still ahead of this stop. None if there's no
    such stop, or no time for it."""
    last = max((i for i, p in enumerate(points) if _reached(p)), default=-1)
    standing = last >= 0 and bool(points[last].get("atPlatform"))
    if standing:
        idx = last
    else:
        idx = next((i for i in range(last + 1, len(points)) if points[i].get("status") != "cancelled"), None)
        if idx is None:
            return None
    stop = points[idx]
    base = stop["time"] if stop.get("time") not in (None, "—") else None
    due = stop.get("liveTime")
    if not standing:
        base = stop.get("arrivalTime") or base
        # heldDue: its time before push_back_held_forecasts() moved it.
        due = stop.get("heldDue") or stop.get("arrivalLiveTime") or due
    if not base:
        return None
    board_stop = next((p for p in points[idx + 1:] if p.get("isCurrent")), None)
    board_due = None
    if board_stop and not stop.get("isCurrent") and board_stop.get("status") != "cancelled":
        board_due = board_stop.get("heldDue") or board_stop.get("liveTime") or board_stop.get("time")
    return {"index": idx, "station": stop["station"], "standing": standing,
            "time": base, "liveTime": due or base,
            "atBoardStation": bool(stop.get("isCurrent")),
            "boardStationDue": None if board_due == "—" else board_due}


def push_back_held_forecasts(points, now):
    """While a train stands at a stop after it was expected to leave, or
    hasn't been recorded at the next stop after it was expected there (past
    the grace period either way, see _waiting_overdue), RTT's forecasts stop
    moving, so they show times it can no longer make. That stop and every
    stop ahead are flagged heldDelayed - the panel shows them all as
    "Delayed" - and each stop ahead's times move back to the earliest the train can get there: now plus
    the scheduled run from that stop. Those times aren't shown, but the board
    sorts and alerts by the arrival they give. RTT's own forecast is kept
    whenever it's already later, and once the train is recorded moving on
    RTT's times take over again. Updates points in place."""
    waiting = _waiting_at(points)
    if not waiting or not _waiting_overdue(waiting, now):
        return points
    held, base = points[waiting["index"]], waiting["time"]
    first_ahead = waiting["index"]
    if waiting["standing"]:
        first_ahead += 1  # where it's standing keeps RTT's time
    else:
        held["heldDue"] = waiting["liveTime"]

    def earliest(scheduled_hhmm):
        run = _minutes_between(base, scheduled_hhmm)
        return (now.replace(second=0, microsecond=0) + timedelta(minutes=run)).strftime("%H:%M")

    held["heldDelayed"] = True
    for point in points[first_ahead:]:
        if point.get("isCurrent") and point is not held:
            point["heldDue"] = waiting["boardStationDue"]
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
    """The stop a train still to reach boarding_idx is waiting on (see
    _waiting_at): one before it where it's standing, or the next one it
    hasn't been recorded at, up to boarding_idx itself. Otherwise None."""
    waiting = _waiting_at(points)
    if boarding_idx is None or not waiting:
        return None
    last_useful = boarding_idx - 1 if waiting["standing"] else boarding_idx
    return waiting if waiting["index"] <= last_useful else None


def journey_arrival(unique_identity, from_code, to_code, timetable_only=False, arriving=False,
                    max_age=None):
    """Arrival details at to_code for one service boarded at from_code:
    {"arrival", "arrivalScheduled", "stopsBetween"}, or None if the service
    doesn't reach to_code after boarding (or is cancelled there). Has
    "leftBoarding": True instead if RTT has recorded it at a stop after
    from_code - it's gone, even with no departure recorded there - or
    "cantAlight": True if passengers can't get off at to_code (pick up
    only, or not a passenger stop). timetable_only as for
    fetch_calling_points.

    With no to_code (every departure from from_code) there's no arrival,
    just "leftBoarding", or "waitingAt" if it's still to get here. arriving
    is the same for an arrivals board, where from_code is the station it's
    arriving at and its time there is its arrival.
    max_age is how old a cached answer can be, in seconds
    (JOURNEY_CACHE_SECONDS if not given; see check_cache_seconds)."""
    key = (unique_identity, from_code, to_code, timetable_only, arriving)
    now = datetime.now()
    max_age = JOURNEY_CACHE_SECONDS if max_age is None else max_age
    with _journey_cache_lock:
        cached = _journey_cache.get(key)
    if cached and (now - cached[0]).total_seconds() < max_age:
        # A train that has become overdue since it was looked up may have been
        # recorded since too, so check before calling it late.
        waiting = (cached[1] or {}).get("waitingAt")
        if not (waiting and _waiting_overdue(waiting, now)
                and not _waiting_overdue(waiting, cached[0])):
            return cached[1]

    points = fetch_calling_points(unique_identity, current_short_codes=[from_code],
                                  to_short_codes=[to_code] if to_code else None,
                                  timetable_only=timetable_only)
    boarding_idx = next((i for i, p in enumerate(points) if p.get("isCurrent")), None)
    dest_idx = next((i for i, p in enumerate(points)
                     if p.get("isToStation") and (boarding_idx is None or i > boarding_idx)), None)

    # RTT never records a timetable-only bus, so it isn't held.
    held = None if timetable_only else _held_up_the_line(points, boarding_idx)
    waiting = {}
    if held:
        here = points[boarding_idx]
        here_time = (here.get("arrivalTime") if arriving else None) or here["time"]
        waiting = {"waitingAt": held, "heldRunToBoarding": _minutes_between(held["time"], here_time)}

    # The board query gives the card nothing RTT doesn't give at this stop,
    # so a delay the stops carry here (carry_delay_forward) goes to the card
    # too, to keep the two the same. Not once the stops read "Delayed" for
    # being held (their times are then pushed back, not RTT's): the card
    # reads "Delayed" then too (mark_overdue, apply_held_up_the_line).
    carried = {}
    if boarding_idx is not None and not points[boarding_idx].get("heldDelayed"):
        here = points[boarding_idx]
        if arriving and here.get("arrivalDelayCarried"):
            carried = {"boardCarriedDelay": _minutes_between(here["arrivalTime"], here["arrivalLiveTime"])}
        elif not arriving and here.get("delayCarried"):
            carried = {"boardCarriedDelay": _minutes_between(here["time"], here["liveTime"])}
    waiting.update(carried)

    result = None
    if boarding_idx is not None and any(_reached(p) for p in points[boarding_idx + 1:]):
        result = {"leftBoarding": True}
    elif not to_code:
        result = waiting or None
    elif dest_idx is not None and not points[dest_idx].get("canAlight", True):
        result = {"cantAlight": True}
    elif dest_idx is not None:
        dest = points[dest_idx]
        scheduled = dest.get("arrivalTime") or (dest.get("time") if dest.get("time") != "—" else None)
        live = dest.get("arrivalLiveTime") or dest.get("liveTime")
        if scheduled and not dest.get("arrivalCancelled") and dest.get("status") != "cancelled":
            result = {
                "arrival": live or scheduled,
                "arrivalScheduled": scheduled,
                "stopsBetween": dest_idx - boarding_idx - 1 if boarding_idx is not None else None,
                **waiting,
            }
            if held:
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
    leave, or not recorded at its next stop after RTT expected it there:
    RTT's later times stop moving meanwhile, so its board time and arrival
    can be ones it can no longer make. Like a train held at the boarding
    station (mark_overdue), it then reads "Delayed" with no time, and its
    arrival is no sooner than now plus its scheduled run from that stop.
    heldAt names the stop only if it's standing there; otherwise where it is
    isn't known, and notReportedAt names the stop it's yet to be recorded at.
    Returns the corrected arrival (None if there's none to correct, on a
    board of every departure)."""
    held = info["waitingAt"]
    now = _comparable_now(departs, _board_now()).replace(second=0, microsecond=0)
    if not _waiting_overdue(held, now):
        return arrives
    if now + timedelta(minutes=info["heldRunToBoarding"]) > departs and train["status"] != "Cancelled":
        train["status"] = "Delayed"
        train["expected"] = "Delayed"
        train["heldAt" if held["standing"] else "notReportedAt"] = held["station"]
    if arrives is None:
        return None
    return max(arrives, now + timedelta(minutes=info["heldRunToArrival"]))


def apply_carried_delay(train, minutes):
    """Give a card the delay its stops carry to the board's station (see
    carry_delay_forward) when the board query had no live data for it
    there: "Exp" that time, or "Delayed" if even that has passed
    (mark_overdue, worked out again with the new delay)."""
    if train.get("_has_live_data") or train.get("timetableOnly") or train["status"] in ("Cancelled", ARRIVED):
        return
    train["_delay_minutes"] = minutes
    train.pop("_overdue", None)
    train["status"] = "Delayed"
    train["expected"] = expected_text("Delayed", train["_scheduled_dt"], minutes)
    mark_overdue(train, _board_now())


_arrivals_cache = {}
# How old the arrivals query can be when it's only wanted for the trains you
# can't get off at the "to" station (see with_journey_arrivals).
CANT_ALIGHT_SECONDS = int(os.getenv("CANT_ALIGHT_SECONDS", "900"))


def fetch_arrival_times(route, max_age=None):
    """When each train on a from/to route gets to the "to" station, by
    uniqueIdentity, from a single RTT query: {"arrival", "arrivalScheduled",
    "stopsBetween"} as from journey_arrival(), or {"cantAlight": True}. Cached
    like the per-train lookups, or for max_age seconds if given."""
    key = (route["from"], route["to"])
    now = time.monotonic()
    max_age = JOURNEY_CACHE_SECONDS if max_age is None else max_age
    with _journey_cache_lock:
        cached = _arrivals_cache.get(key)
    if cached and now - cached[0] < max_age:
        return cached[1]

    params = build_rtt_params({"from": route["from"], "to": route["to"], "arrivals": True})
    params["timeWindow"] = str(int(params["timeWindow"]) + ARRIVALS_EXTRA_MINUTES)
    services = rtt_get(f"{RTT_BASE_URL}/{RTT_NAMESPACE}/location?{urlencode(params)}", "location").get("services") or []

    times = {}
    for service in services:
        identity = (service.get("scheduleMetadata") or {}).get("uniqueIdentity")
        temporal_data = service.get("temporalData") or {}
        arrival = temporal_data.get("arrival")
        if not identity or not isinstance(arrival, dict) or arrival.get("isCancelled"):
            continue
        if not call_allows(temporal_data, ALIGHTING_CALL_TYPES):
            times[identity] = {"cantAlight": True}
            continue
        scheduled = parse_datetime(arrival.get("scheduleAdvertised")) or parse_datetime(arrival.get("scheduleInternal"))
        live, _ = _block_live_time(arrival, scheduled)
        if scheduled:
            times[identity] = {
                "arrival": (live or scheduled).strftime("%H:%M"),
                "arrivalScheduled": scheduled.strftime("%H:%M"),
                "stopsBetween": None,
            }

    with _journey_cache_lock:
        _arrivals_cache[key] = (now, times)
        for stale in [k for k, (at, _) in _arrivals_cache.items() if now - at >= 30 * 60]:
            del _arrivals_cache[stale]
    return times


def trains_to_check(train_list):
    """The trains to look up one by one: of the first MAX_CHECKED_TRAINS
    expected to leave within CHECK_AHEAD_MINUTES (or already overdue), not
    counting ones that are cancelled or have arrived, or buses RTT never
    records, the ones there's something to find out about. A train that
    starts here can't be held up the line, and one at the platform is
    already where it should be, so neither is checked - until it's overdue
    (see mark_overdue), when RTT may have missed it leaving and the check
    is what notices it's gone."""
    now = _board_now()

    def soon(train):
        expected = train["_scheduled_dt"] + timedelta(minutes=train.get("_delay_minutes") or 0)
        return expected <= _comparable_now(expected, now) + timedelta(minutes=CHECK_AHEAD_MINUTES)

    first = [train for train in train_list
             if train.get("status") not in ("Cancelled", ARRIVED)
             and not train.get("timetableOnly") and soon(train)][:MAX_CHECKED_TRAINS]
    return [train for train in first
            if train.get("_overdue") or not (train.get("_starts_here") or train.get("atPlatform"))]


def check_cache_seconds(train):
    """How old a train's cached check can be: FAR_CHECK_CACHE_SECONDS while
    it's still FAR_CHECK_MINUTES or more from leaving (or arriving, on an
    arrivals board), JOURNEY_CACHE_SECONDS once it's closer."""
    expected = train["_scheduled_dt"] + timedelta(minutes=train.get("_delay_minutes") or 0)
    minutes_away = (expected - _comparable_now(expected, _board_now())).total_seconds() / 60
    return FAR_CHECK_CACHE_SECONDS if minutes_away >= FAR_CHECK_MINUTES else JOURNEY_CACHE_SECONDS


def add_journey_arrivals(train_list, from_code, to_code, arriving=False, check=None, arrival_times=None):
    """Adds arrival, arrivalScheduled, stopsBetween, journeyMinutes and
    arrivalSort (a sortable "YYYY-MM-DDTHH:MM" string) to each train, or
    None for each if unknown, plus heldAt and notReportedAt (see
    apply_held_up_the_line).
    A failed lookup only blanks that one train. Trains RTT has recorded
    beyond from_code have left, and trains you can't get off at to_code are
    no use, so both come off the list (in place).
    With no to_code there are no arrivals, but trains that have left or are
    held up are still caught. arriving is for an arrivals board, with
    from_code the station they're arriving at (see journey_arrival).
    check is the trains to look up, if not all of them; the rest go by
    arrival_times (see fetch_arrival_times), if given."""
    checked = None if check is None else {id(train) for train in check}

    def lookup(train):
        info = look_up(train) if checked is None or id(train) in checked else None
        if arrival_times and not (info or {}).get("arrival"):
            info = {**arrival_times.get(train.get("uniqueIdentity"), {}), **(info or {})}
        return info

    def look_up(train):
        # Cancelled trains are looked up too, so they leave the board when
        # they can't be boarded or got off at, like any other train.
        # One that has arrived has nothing left to find out.
        if not train.get("uniqueIdentity") or train.get("status") == ARRIVED:
            return None
        try:
            return journey_arrival(train["uniqueIdentity"], from_code, to_code,
                                   timetable_only=bool(train.get("timetableOnly")), arriving=arriving,
                                   max_age=check_cache_seconds(train))
        except Exception as exc:
            log.warning("[journey] %s arrival lookup failed: %s", train.get("uniqueIdentity"), exc)
            return None

    if not train_list or not from_code:
        results = [None] * len(train_list or [])
    else:
        with ThreadPoolExecutor(max_workers=JOURNEY_LOOKUP_WORKERS) as pool:
            results = list(pool.map(lookup, train_list))

    gone = {id(train) for train, info in zip(train_list or [], results)
            if info and (info.get("leftBoarding") or info.get("cantAlight"))}
    if gone:
        pairs = [(t, i) for t, i in zip(train_list, results) if id(t) not in gone]
        train_list[:] = [t for t, _ in pairs]
        results = [i for _, i in pairs]
        for idx, train in enumerate(train_list):
            train["id"] = idx + 1

    for train, info in zip(train_list or [], results):
        train.update({"arrival": None, "arrivalScheduled": None, "stopsBetween": None,
                      "journeyMinutes": None, "arrivalSort": None, "heldAt": None,
                      "notReportedAt": None})
        # A cancelled train won't get you there, so it has no arrival to
        # sort by (with "Arriving first" it goes to the bottom).
        if not info or train.get("status") == "Cancelled":
            continue
        if info.get("boardCarriedDelay"):
            apply_carried_delay(train, info["boardCarriedDelay"])
        departs = train["_scheduled_dt"] + timedelta(minutes=train.get("_delay_minutes") or 0)
        if not to_code:
            if info.get("waitingAt") and not train.get("atPlatform"):
                apply_held_up_the_line(train, info, departs, None)
            continue
        try:
            arrives = _clock_time_after(departs, info["arrival"])
            if train.get("atPlatform"):
                arrives = max(arrives, _earliest_arrival_if_left_now(train, info["arrivalScheduled"]))
            else:
                if info.get("waitingAt"):
                    arrives = apply_held_up_the_line(train, info, departs, arrives)
                if train.get("_overdue"):
                    # Not recorded leaving: it can't arrive sooner than if it left now.
                    arrives = max(arrives, _earliest_arrival_if_left_now(train, info["arrivalScheduled"]))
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


def with_journey_arrivals(train_list, route, want_arrivals=True):
    """add_journey_arrivals() for a route's board, checking only the first
    few trains. If the arrival times can't be fetched, no train has one,
    rather than just the few that were checked.
    want_arrivals is whether anything uses the arrival times (see
    Board.needs_arrivals). If not, no train has one, and the query is made
    only every CANT_ALIGHT_SECONDS, for the trains you can't get off at the
    "to" station (which come off the board): that hardly ever changes on the
    day. The checks still run, to catch trains held up the line or already
    gone.
    Kept out of fetch_and_normalize_trains() so the board itself never waits
    on, or fails because of, the extra per-train lookups."""
    check = trains_to_check(train_list)
    if route.get("arrivals"):
        return add_journey_arrivals(train_list, route.get("to"), "", arriving=True, check=check)
    arrival_times = None
    if train_list and route.get("to"):
        try:
            arrival_times = fetch_arrival_times(route, None if want_arrivals else CANT_ALIGHT_SECONDS)
        except Exception as exc:
            log.warning("[route %s] arrival times failed: %s", ">".join(board_key(route)), exc)
    if arrival_times is not None and not want_arrivals:
        arrival_times = {uid: info for uid, info in arrival_times.items() if info.get("cantAlight")}
    train_list = add_journey_arrivals(train_list, route.get("from"), route.get("to"),
                                      check=check, arrival_times=arrival_times)
    if arrival_times is None or not want_arrivals:
        for train in train_list:
            train.update({"arrival": None, "arrivalScheduled": None, "stopsBetween": None,
                          "journeyMinutes": None, "arrivalSort": None})
    return train_list


def fetch_stops_from_api():
    """Fetch the full station list from /data/stops."""
    payload = rtt_get(RTT_STOPS_URL, "stops")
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
    """Return the cached station list, fetching it on first use, once it's
    STOPS_MAX_AGE_SECONDS old, or on demand.

    A failed or empty fetch is never cached: this keeps returning the last
    good list (or [] if there's never been one) and tries again once
    STOPS_RETRY_SECONDS have passed."""
    global _stops_cache, _stops_retry_at
    with stops_lock:
        due = time.monotonic() >= _stops_retry_at
        if due or force_refresh:
            try:
                stops = fetch_stops_from_api()
                if not stops:
                    raise RuntimeError("RTT returned no stations")
                _stops_cache = stops
                _stops_retry_at = time.monotonic() + STOPS_MAX_AGE_SECONDS
            except Exception as exc:
                log.warning("[stops] Unable to fetch station list: %s", exc)
                _stops_retry_at = time.monotonic() + STOPS_RETRY_SECONDS
        return _stops_cache or []




def has_departed(service):
    """True once RTT has recorded this service actually leaving the board's
    station. Used to drop trains brought back by the lookback window that
    have already gone, matching realtimetrains.co.uk's departure board."""
    temporal_data = service.get("temporalData", {}) or {}
    departure_block = temporal_data.get("departure")
    return isinstance(departure_block, dict) and bool(departure_block.get("realtimeActual"))


def can_board(service):
    """Whether passengers can get on this service at the board's station.
    One that only arrives ends there (RTT lists those too when the board has
    no "to" station)."""
    temporal_data = service.get("temporalData") or {}
    if isinstance(temporal_data.get("arrival"), dict) and not isinstance(temporal_data.get("departure"), dict):
        return False
    return call_allows(temporal_data, BOARDING_CALL_TYPES)


def can_alight(service):
    """Whether this service arrives at the board's station and passengers can
    get off there (for an arrivals board, so not one that starts there)."""
    temporal_data = service.get("temporalData") or {}
    return isinstance(temporal_data.get("arrival"), dict) and call_allows(temporal_data, ALIGHTING_CALL_TYPES)


def arrived_and_gone(service, now):
    """Whether a train is done with on an arrivals board: ARRIVED_KEEP_MINUTES
    after arriving, or recorded leaving with no arrival recorded."""
    temporal_data = service.get("temporalData") or {}
    arrived = parse_datetime((temporal_data.get("arrival") or {}).get("realtimeActual"))
    if arrived:
        return arrived + timedelta(minutes=ARRIVED_KEEP_MINUTES) <= _comparable_now(arrived, now)
    return has_departed(service)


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


def mark_overdue(train, now):
    """A train RTT hasn't recorded leaving (whether it's reported at the
    platform or not) is late once the time RTT expected it to leave, plus
    HELD_GRACE_MINUTES, is over - even if RTT hasn't moved its expected time.
    Show "Delayed" with no time rather than a stale "On time" or "Exp 20:47".
    The grace period covers RTT recording a departure a minute or two late.
    A timetable-only bus is never marked: RTT can't record it leaving, and
    it comes off the board at its time instead (see is_still_on_board)."""
    if train.get("timetableOnly"):
        return train
    if train["status"] not in ("Cancelled", ARRIVED) and _expected_departure_passed(train, now, HELD_GRACE_MINUTES):
        train["status"] = "Delayed"
        train["expected"] = "Delayed"
        train["_overdue"] = True
    return train


def is_still_on_board(train, now):
    """Whether a (not recorded as departed) train belongs on the board. With
    no departure recorded it may not have left, so it stays - shown as
    "Delayed" by mark_overdue() - until RTT records it leaving or it drops
    out of the RTT_LOOKBACK_MINUTES window. A cancelled train leaves
    CANCELLED_KEEP_MINUTES after its time, and a timetable-only bus (which
    RTT can't record leaving) once its scheduled minute is over."""
    if train["status"] == "Cancelled" and not train.get("atPlatform"):
        return not _expected_departure_passed(train, now, CANCELLED_KEEP_MINUTES)
    if train.get("timetableOnly"):
        return not _expected_departure_passed(train, now)
    return True


def fetch_and_normalize_trains(route=None):
    now = _board_now()
    arriving = bool(route and route.get("arrivals"))
    if arriving:
        services = [s for s in fetch_rtt_services(route) if can_alight(s) and not arrived_and_gone(s, now)]
    else:
        services = [s for s in fetch_rtt_services(route) if not has_departed(s) and can_board(s)]
    candidates = [normalize_service_to_train(service, 0, arriving) for service in services]
    # Filter before taking the first ones, so gone trains don't use up slots.
    candidates = [mark_overdue(t, now) for t in candidates if is_still_on_board(t, now)]
    candidates.sort(key=lambda t: t["_scheduled_dt"])
    # Cancelled trains past their time are extra, so they don't take a place
    # from a train that can still be caught.
    past_cancelled, others = [], []
    for train in candidates:
        past = train["status"] == "Cancelled" and _expected_departure_passed(train, now)
        (past_cancelled if past else others).append(train)
    normalized = past_cancelled[-MAX_PAST_CANCELLED:] + others[:BOARD_TRAINS]
    normalized.sort(key=lambda t: t["_scheduled_dt"])
    for idx, train in enumerate(normalized):
        train["id"] = idx + 1
    for train in normalized:
        if train["status"] == "Cancelled" and train.get("uniqueIdentity") and not arriving:
            try:
                train["destination"] = scheduled_service_destination(train["uniqueIdentity"])
            except Exception:
                # A detail outage should not prevent the departure board
                # from updating. Keep the listing destination and retry.
                pass
    return normalized


RATE_LIMIT_MESSAGE = "Too many requests"
REFRESH_ERROR_MESSAGE = "Live departures temporarily unavailable - retrying..."
NO_TOKEN_MESSAGE = "RTT_TOKEN is not configured."
# How often each board is fetched again. RTT allows 100 requests an hour in
# all; at this rate a board can ask for up to about 130 (40 for the board, a
# few more to land just after departures, 20 for its arrival times, about 70
# for checking the first few trains - 20 each for ones under FAR_CHECK_MINUTES
# away, 10 for ones further off, none for ones that start here or are at the
# platform), plus one for each open calling-points panel on the refreshes
# without a check of that train.
REFRESH_SECONDS = 90
# Landing just after departures (see board_refresh_seconds) can mean going a
# little quicker than that. A board saves up a refresh this often to spend, so
# at a busy station it never asks for more than about 42 an hour.
EARN_REFRESH_SECONDS = 85
MAX_SAVED_REFRESHES = 4
# However many are saved up, never closer together than this.
MIN_REFRESH_SECONDS = 30
# Less often while the next train is a long way off (see
# board_refresh_seconds): (minutes away, seconds between refreshes), furthest
# first.
BOARD_REFRESHES = ((60, 240), (30, 180), (15, 120), (0, REFRESH_SECONDS))
# How many different routes can be live at once. Every live route costs RTT
# requests from the one shared token, so this caps the total however many
# people are using the site.
MAX_ACTIVE_ROUTES = int(os.getenv("MAX_ACTIVE_ROUTES", "10"))
# A route nobody is watching any more is kept this long (so a quick reload
# comes back to its departures straight away), then dropped.
IDLE_ROUTE_SECONDS = 300
# A refresh normally takes a few seconds. One still running after this long
# is treated as stuck, and a new one starts in its place.
REFRESH_HUNG_SECONDS = 120
# Refreshes slower than this are logged, to show up in the host's logs.
SLOW_REFRESH_SECONDS = 20


def route_codes(route):
    """The from/to codes a board of trains belongs to ("to" is "" for every
    departure from a station; "arrivals" is only there for an arrivals board,
    where "from" may be "" instead), sent with every
    train_update so the page can tell a new route's departures from a slower
    refresh of the old one that lands after the switch."""
    codes = {"from": route.get("from") or "", "to": route.get("to") or ""}
    if route.get("arrivals"):
        codes["arrivals"] = True
    return codes


def route_room(route):
    """The Socket.IO room for everyone watching one route."""
    return _key_room(board_key(route))


def _key_room(key):
    return f"route:{'>'.join(key)}"


class Board:
    """The departures for one from/to route, shared by everyone watching it.

    A failed refresh leaves `trains` as it was - a transient RTT/token error
    should not wipe a board that already has good data on it; the next
    refresh retries. Viewers are told about the error through feed_status()
    so they can show a notice while still seeing the last good departures.
    """

    def __init__(self, route):
        self.route = route_codes(route)
        self.lock = threading.RLock()
        # When the refresh in progress started (None when idle), so the
        # ticker and a new viewer don't both refresh the same route at once
        # - unless that refresh has been stuck for REFRESH_HUNG_SECONDS.
        self.refresh_started = None
        self.refresh_generation = 0
        self.last_refreshed = None
        self.trains = []
        self.loaded = False
        self.error = None
        # Total length of the current rate-limit wait, from RTT's
        # Retry-After, so viewers who arrive part-way through can draw how
        # much of it has passed.
        self.retry_total = None
        self.viewers = set()
        self.idle_since = None
        self.next_refresh = 0.0
        # Refreshes saved up to spend when trains are due, and when that was
        # last worked out (see affordable_delay). Starts with some, as a train
        # may be about to leave when the board is opened.
        self.saved = float(MAX_SAVED_REFRESHES)
        self.saved_at = time.monotonic()
        # A viewer started needing arrival times after this refresh decided
        # it didn't need them (see on_needs_arrivals): refresh again at once.
        self.arrivals_asked = False

    def needs_arrivals(self):
        """Whether anyone watching uses this board's arrival times: for
        sorting by "Arriving first", or for the alert about a faster train
        to a train they're watching (see on_needs_arrivals)."""
        with boards_lock:
            return bool(self.viewers & arrivals_wanted)

    def set_error(self, message, retry_total=None):
        with self.lock:
            self.error = message
            self.retry_total = retry_total

    def record_failure(self, exc):
        if isinstance(exc, RttRateLimitedError):
            self.set_error(RATE_LIMIT_MESSAGE, exc.retry_after)
        else:
            self.set_error(REFRESH_ERROR_MESSAGE)

    def feed_status(self):
        """The error fields sent with every train_update. While RTT has us
        rate limited, retryAfter is the seconds left (worked out at send
        time, so a viewer's own clock doesn't matter) and retryTotal the
        whole wait."""
        with self.lock:
            error, total = self.error, self.retry_total
        status = {"error": error, "retryAfter": None, "retryTotal": None}
        if total is not None:
            status["retryAfter"] = round(rate_limit_remaining(), 1)
            status["retryTotal"] = total
        return status

    def update_payload(self):
        with self.lock:
            payload = public_payload(self.trains)
        return {"trains": payload, "route": dict(self.route), **self.feed_status()}

    def refresh(self):
        """Fetch this route's latest departures and push them to its viewers.

        Returns True when RTT has rate limited us, so the ticker waits out
        the Retry-After instead of the usual interval. Returns None when a
        refresh of this route was already running.
        """
        name = ">".join(board_key(self.route))
        with self.lock:
            started = time.monotonic()
            if self.refreshing(started):
                return None
            if self.refresh_started is not None:
                log.warning("[route %s] refresh stuck for %.0fs - starting another", name, started - self.refresh_started)
            self.refresh_started = started
            self.refresh_generation += 1
            generation = self.refresh_generation
        try:
            rate_limited = False
            # A failed refresh is retried at the usual rate.
            usual = REFRESH_SECONDS
            if not RTT_TOKEN:
                self.set_error(NO_TOKEN_MESSAGE)
            else:
                try:
                    trains = fetch_and_normalize_trains(self.route)
                    # Decided after the board query, so a viewer who said
                    # they need arrival times while it ran is counted.
                    want_arrivals = self.needs_arrivals()
                    with self.lock:
                        self.arrivals_asked = False
                    normalized = with_journey_arrivals(trains, self.route,
                                                       want_arrivals=want_arrivals)
                    with self.lock:
                        if generation != self.refresh_generation:
                            return None  # gave up on as stuck; a newer one took over
                        self.trains = normalized
                        self.loaded = True
                    self.set_error(None)
                    usual = board_refresh_seconds(normalized, bool(self.route.get("arrivals")))
                except Exception as exc:
                    log.warning("[route %s] RTT refresh error: %s", name, exc)
                    with self.lock:
                        if generation != self.refresh_generation:
                            return None
                    self.record_failure(exc)
                    rate_limited = isinstance(exc, RttRateLimitedError)
            took = time.monotonic() - started
            if took > SLOW_REFRESH_SECONDS:
                log.warning("[route %s] refresh took %.0fs", name, took)
            with self.lock:
                self.next_refresh = time.monotonic() + next_refresh_delay(rate_limited, self.affordable_delay(usual))
                # Once only, so a refresh that keeps failing isn't retried
                # straight away again and again.
                if self.arrivals_asked and not rate_limited:
                    self.arrivals_asked = False
                    self.next_refresh = 0.0
            socketio.emit("train_update", self.update_payload(), to=route_room(self.route))
            return rate_limited
        finally:
            with self.lock:
                if generation == self.refresh_generation:
                    self.refresh_started = None
                    self.last_refreshed = time.monotonic()

    def affordable_delay(self, wanted):
        """Counts the refresh just made, and returns the seconds until the
        next: wanted, or longer if that would be more often than every
        EARN_REFRESH_SECONDS on average."""
        now = time.monotonic()
        with self.lock:
            earned = (now - self.saved_at) / EARN_REFRESH_SECONDS
            self.saved = max(0.0, min(MAX_SAVED_REFRESHES, self.saved + earned) - 1)
            self.saved_at = now
            return max(wanted, MIN_REFRESH_SECONDS, (1 - self.saved) * EARN_REFRESH_SECONDS)

    def refreshing(self, now=None):
        """A refresh is in progress and not yet considered stuck."""
        now = time.monotonic() if now is None else now
        with self.lock:
            return self.refresh_started is not None and now - self.refresh_started < REFRESH_HUNG_SECONDS


boards_lock = threading.RLock()
boards = {}
# Which route each connected browser tab is watching, by Socket.IO sid.
viewer_routes = {}
# The tabs (by sid) that use their board's arrival times. Only boards with
# one of them watching fetch arrival times (see Board.needs_arrivals).
arrivals_wanted = set()


def board_key(route):
    key = (route["from"], route["to"])
    return key + ("arrivals",) if route.get("arrivals") else key


def get_board(route, create=True):
    """The board for a route, made if needed. Returns None when it would be
    a new route past MAX_ACTIVE_ROUTES."""
    key = board_key(route)
    with boards_lock:
        board = boards.get(key)
        if board is None and create:
            if len(boards) >= MAX_ACTIVE_ROUTES:
                _drop_idle_boards(force=True)
            if len(boards) >= MAX_ACTIVE_ROUTES:
                return None
            board = boards[key] = Board(route)
        return board


def _drop_idle_boards(force=False):
    """Forget routes nobody has watched for a while (or, with force, any
    route nobody is watching right now) so they stop costing requests."""
    now = time.monotonic()
    with boards_lock:
        for key, board in list(boards.items()):
            if board.viewers:
                continue
            if force or (board.idle_since is not None and now - board.idle_since >= IDLE_ROUTE_SECONDS):
                del boards[key]


def watch_route(sid, route):
    """Move one browser tab onto a route's board. Returns the board, or None
    if too many routes are live already (the tab stays where it was)."""
    board = get_board(route)
    if board is None:
        return None
    with boards_lock:
        old_key = viewer_routes.get(sid)
        if old_key and old_key != board_key(route):
            # The page says again for the new route (see on_needs_arrivals).
            arrivals_wanted.discard(sid)
            old = boards.get(old_key)
            if old is not None:
                old.viewers.discard(sid)
                if not old.viewers:
                    old.idle_since = time.monotonic()
                leave_room(_key_room(old_key), sid=sid)
        viewer_routes[sid] = board_key(route)
        board.viewers.add(sid)
        board.idle_since = None
    join_room(route_room(route), sid=sid)
    return board


def unwatch(sid):
    with boards_lock:
        arrivals_wanted.discard(sid)
        key = viewer_routes.pop(sid, None)
        board = boards.get(key) if key else None
        if board is not None:
            board.viewers.discard(sid)
            if not board.viewers:
                board.idle_since = time.monotonic()


def board_refresh_seconds(train_list, arrivals=False):
    """The seconds until a board showing train_list should next refresh,
    going by how far off the next train is (BOARD_REFRESHES). On a departures
    board they're spaced so one lands just after the next train is due to
    leave (see looks.py). Cancelled trains and ones that have arrived don't
    count. A timetable-only bus is never recorded leaving, so it only needs
    taking off once its minute is over."""
    usual, look = BOARD_REFRESHES[0][1], math.inf
    for train in train_list or []:
        if train.get("status") in ("Cancelled", ARRIVED) or not train.get("_scheduled_dt"):
            continue
        due = train["_scheduled_dt"] + timedelta(minutes=train.get("_delay_minutes") or 0)
        past_due = (_comparable_now(due, _board_now()) - due).total_seconds()
        usual = min(usual, next((s for m, s in BOARD_REFRESHES if -past_due >= m * 60), REFRESH_SECONDS))
        if not arrivals:
            look = min(look, max(1, 61 - past_due) if train.get("timetableOnly") else looks.seconds_to_next(past_due))
    return looks.next_refresh(usual, look)


def next_refresh_delay(rate_limited, usual=REFRESH_SECONDS):
    """Seconds until a board should refresh again. After a 429 that's exactly
    when Retry-After runs out (plus a moment), so the board comes back when
    the countdown says it will; otherwise the usual interval (see
    board_refresh_seconds), stretched if a per-train lookup tripped the
    limit."""
    remaining = rate_limit_remaining()
    if rate_limited:
        return remaining + 0.5
    if remaining > 0:
        return max(usual, remaining + 0.5)
    return usual


def boards_due(now=None):
    """Watched boards whose next refresh time has come and that aren't
    already being refreshed."""
    now = time.monotonic() if now is None else now
    with boards_lock:
        return [
            b for b in boards.values()
            if b.viewers and b.next_refresh <= now and not b.refreshing(now)
        ]


# --- Journeys with changes ---------------------------------------------------
# Planning asks RTT for the trains between each pair of stations: two requests
# a pair (when they leave, and when they arrive). After that only the trains
# picked are looked up, one request each, on the timings in
# journeys.LEG_REFRESHES.
JOURNEY_WINDOW_MINUTES = 480
# How long the list of trains between two stations is kept. It's only used to
# pick from, so it needn't be fresh: the trains picked are looked up properly,
# and passed over if they've been cancelled since.
OPTIONS_CACHE_SECONDS = int(os.getenv("OPTIONS_CACHE_SECONDS", "900"))
# How old a look-up can be when a train is picked.
PICKED_CACHE_SECONDS = 300
# Each journey is tracked for one browser tab, all from the one RTT allowance.
MAX_ACTIVE_JOURNEYS = int(os.getenv("MAX_ACTIVE_JOURNEYS", "5"))
_options_cache = {}
_options_lock = threading.Lock()


def fetch_options(from_code, to_code, start):
    """The direct trains (and buses) leaving from_code for to_code in the
    JOURNEY_WINDOW_MINUTES from start that you can get on and off, including
    ones that are cancelled or have left. Two RTT requests, then cached."""
    key = (from_code, to_code, start)
    with _options_lock:
        cached = _options_cache.get(key)
    if cached and time.monotonic() - cached[0] < OPTIONS_CACHE_SECONDS:
        return cached[1]

    def query(window, **params):
        params.update(timeFrom=start.strftime("%Y-%m-%dT%H:%M:%S"), timeWindow=str(window), detailed="true")
        return rtt_get(f"{RTT_BASE_URL}/{RTT_NAMESPACE}/location?{urlencode(params)}", "location").get("services") or []

    options = []
    leaving = [s for s in query(JOURNEY_WINDOW_MINUTES, code=from_code, filterTo=to_code) if can_board(s)]
    if leaving:
        arrivals = {}
        for service in query(JOURNEY_WINDOW_MINUTES + ARRIVALS_EXTRA_MINUTES, code=to_code, filterFrom=from_code):
            if can_alight(service):
                arrivals[(service.get("scheduleMetadata") or {}).get("uniqueIdentity")] = service["temporalData"]["arrival"]
        for service in leaving:
            train = normalize_service_to_train(service, 0)
            arrival = arrivals.get(train["uniqueIdentity"])
            if not train["uniqueIdentity"] or not arrival:
                continue
            due = parse_datetime(arrival.get("scheduleAdvertised")) or parse_datetime(arrival.get("scheduleInternal"))
            if not due or not isinstance(service["temporalData"].get("departure"), dict):
                continue
            live, _ = _block_live_time(arrival, due)
            options.append({
                "uid": train["uniqueIdentity"], "from": from_code, "to": to_code,
                "dep": journeys.local_time(train["_scheduled_dt"]), "arr": journeys.local_time(due),
                "arrLive": journeys.local_time(live or due),
                "cancelled": train["status"] == "Cancelled" or bool(arrival.get("isCancelled")),
                "timetableOnly": train["timetableOnly"],
                **{k: train[k] for k in ("destination", "operatorCode", "operatorName", "mode")},
            })
    with _options_lock:
        now = time.monotonic()
        _options_cache[key] = (now, options)
        for stale in [k for k, (at, _) in _options_cache.items() if now - at >= OPTIONS_CACHE_SECONDS]:
            del _options_cache[stale]
    return options


def look_up_leg(option, max_age):
    """The latest on one picked train between its two stations: option (from
    fetch_options) plus live times, status and stops."""
    points = show_arrival_here(fetch_calling_points(
        option["uid"], current_short_codes=[option["from"]], to_short_codes=[option["to"]],
        timetable_only=option["timetableOnly"], max_age=max_age))
    start = next((i for i, p in enumerate(points) if p.get("isCurrent")), None)
    end = next((i for i, p in enumerate(points) if start is not None and i > start and p.get("isToStation")), None)
    if end is None:
        # It no longer goes between them at all, so it's as good as cancelled.
        return {**option, "cancelled": True, "status": "Cancelled", "expected": "Cancelled", "depLive": option["dep"],
                "arrLive": option["arr"], "departed": False, "arrived": False, "atPlatform": False,
                "heldAt": None, "notReportedAt": None, "platform": "—", "platformEstimated": False,
                "points": [], "before": [], "after": []}
    here, there = points[start], points[end]
    dep = _clock_time_after(option["dep"], here["time"])
    dep_live = _clock_time_after(dep, here.get("actual") or here.get("liveTime") or here["time"])
    arr = _clock_time_after(dep, there.get("arrivalTime") or there["time"])
    arr_live = _clock_time_after(arr, there.get("arrivalLiveTime") or arr.strftime("%H:%M"))
    cancelled = "cancelled" in (here["status"], there["status"]) or bool(there.get("arrivalCancelled"))
    departed = here["status"] == "departed" or any(_reached(p) for p in points[start + 1:])
    held = _held_up_the_line(points, start) if here.get("heldDelayed") and not departed else None
    up_the_line = held if held and held["index"] < start else None
    if cancelled:
        status = expected = "Cancelled"
    elif option["timetableOnly"]:
        status = expected = TIMETABLED
    elif here.get("heldDelayed") and not departed:
        status = expected = "Delayed"
    else:
        late = journeys.minutes_between(dep, dep_live)
        status = "Delayed" if late > 0 else "On time"
        expected = expected_text(status, dep, max(late, 0))
    return {**option, "dep": dep, "depLive": dep_live, "arr": arr, "arrLive": arr_live,
            "cancelled": cancelled, "departed": departed, "arrived": _reached(there),
            "status": status, "expected": expected,
            "atPlatform": bool(here.get("atPlatform")) and not departed,
            "heldAt": up_the_line["station"] if up_the_line and up_the_line["standing"] else None,
            "notReportedAt": up_the_line["station"] if up_the_line and not up_the_line["standing"] else None,
            "platform": here["platform"], "platformEstimated": here["platformEstimated"],
            "points": points[start:end + 1],
            # Its stops before they get on and after they get off.
            "before": points[:start], "after": points[end + 1:]}


class NoTrainsError(RuntimeError):
    """There's no way to make a journey as asked; the message says why."""


class Journey:
    """One browser tab's journey: the train picked for each leg and the latest
    on each. As with a Board, a failed refresh leaves the last good times up
    and the tab is told about the error."""

    def __init__(self, sid, wanted, names, picks=()):
        self.sid = sid
        self.request = wanted
        self.names = names
        self.picks = list(picks)
        self.codes = journeys.legs_of(wanted)
        # Held through a refresh or change, so they happen one at a time.
        self.lock = threading.RLock()
        self.options = [None] * len(self.codes)
        self.legs = []
        self.changes = []
        self.next_trains = None
        # Set by the first refresh, which on_track_journey starts.
        self.next_refresh = math.inf
        self.refreshing = False

    def name(self, code):
        return self.names.get(code) or code

    def ready(self, i, legs):
        """When they could be on a train for leg i, given the ones before."""
        if not i:
            return self.request["leaving"]
        return legs[i - 1]["arrLive"] + timedelta(minutes=self.request["min"][i - 1])

    def plan(self, i, legs, after=None):
        """legs up to i, plus a train for each leg from there on. after is for
        a first train that has to leave later than that."""
        legs = list(legs[:i])
        for n in range(i, len(self.codes)):
            ready = max(self.ready(n, legs), after) if after and n == i else self.ready(n, legs)
            # From an hour or two before for the first train, to offer the
            # ones before it. On the hour, so going back and forth between
            # trains doesn't keep asking RTT.
            start = journeys.floor_hour(ready if n else self.request["leaving"] - timedelta(hours=1))
            options = fetch_options(*self.codes[n], start)
            wanted = self.picks[n] if n < len(self.picks) else None
            leg = next((look_up_leg(o, PICKED_CACHE_SECONDS) for o in options if o["uid"] == wanted), None)
            while leg is None:
                option = journeys.pick_train(options, ready, first=not n)
                if option is None:
                    break
                leg = look_up_leg(option, PICKED_CACHE_SECONDS)
                if leg["cancelled"]:
                    options = [{**o, "cancelled": True} if o is option else o for o in options]
                    leg = None
            if leg is None:
                a, b = (self.name(code) for code in self.codes[n])
                raise NoTrainsError(f"No direct trains from {a} to {b} in the 6 hours after {ready.strftime('%H:%M')}.")
            self.options[n] = options
            legs.append(leg)
        return legs

    def refresh(self):
        self._run(self._update)

    def change(self, i, by):
        self._run(lambda: self._change(i, by))

    def _run(self, work):
        """Do some work on the journey, then send the tab the result."""
        with self.lock:
            self.refreshing = True
            try:
                feed = {"error": None, "retryAfter": None, "retryTotal": None}
                try:
                    if not RTT_TOKEN:
                        raise NoTrainsError(NO_TOKEN_MESSAGE)
                    work()
                    self._assess()
                    self.next_refresh = time.monotonic() + self._wait()
                except NoTrainsError as exc:
                    self._emit("journey_error", {"message": str(exc)})
                    if not self.legs:
                        drop_journey(self.sid, self)
                        return
                except Exception as exc:
                    log.warning("[journey] refresh failed: %s", exc)
                    limited = isinstance(exc, RttRateLimitedError)
                    feed["error"] = RATE_LIMIT_MESSAGE if limited else REFRESH_ERROR_MESSAGE
                    if limited:
                        feed.update(retryAfter=round(rate_limit_remaining(), 1), retryTotal=exc.retry_after)
                    self.next_refresh = time.monotonic() + next_refresh_delay(limited)
                self._emit("journey_update", {**self.payload(), **feed})
            finally:
                self.refreshing = False

    def _emit(self, event, data):
        # Not if the tab has moved on to something else meanwhile.
        with journeys_lock:
            current = active_journeys.get(self.sid) is self
        if current:
            socketio.emit(event, data, to=self.sid)

    def _update(self):
        if not self.legs:
            self.legs = self.plan(0, [])
            self.picks = []
            return
        now = datetime.now()
        self.legs = [leg if journeys.leg_refresh_seconds(leg, now) is None
                     else look_up_leg(leg, journeys.leg_max_age(leg, now)) for leg in self.legs]

    def _change(self, i, by):
        if not self.legs:
            return
        if by == 0:
            if self.next_trains and self.next_trains[0] == i:
                self.legs = self.next_trains[1]
            return
        option = self._neighbour(i, by)
        if option is None:
            raise NoTrainsError("There isn't one that fits the rest of your journey.")
        options = list(self.options)
        try:
            self.legs = self.plan(i + 1, self.legs[:i] + [look_up_leg(option, PICKED_CACHE_SECONDS)])
        except Exception:
            self.options = options
            raise

    def _neighbour(self, i, by):
        """The train before or after leg i's, if they could still catch it."""
        if self.legs[i]["departed"] or not self.options[i]:
            return None
        now = datetime.now()
        earliest = max(now, self.ready(i, self.legs)) if i else now
        return journeys.neighbour(self.options[i], self.legs[i]["uid"], by, earliest.replace(second=0, microsecond=0))

    def _assess(self):
        """Work out each change, and what to take instead of a missed train."""
        self.changes = journeys.assess(self.legs, self.request)
        self.next_trains = None
        i = next((n for n, c in enumerate(self.changes) if c and c["state"] == "missed"), None)
        if i is None:
            return
        options = list(self.options)
        try:
            now = datetime.now().replace(second=0, microsecond=0)
            after = now if i else max(now, self.legs[0]["dep"] + timedelta(minutes=1))
            self.next_trains = (i, self.plan(i, self.legs, after))
        except NoTrainsError:
            pass
        finally:
            # Still showing the missed train, so keep its list: Earlier and
            # Later go by that.
            self.options = options

    def _wait(self):
        now = datetime.now()
        waits = [w for w in (journeys.leg_refresh_seconds(leg, now) for leg in self.legs) if w is not None]
        # All there: nothing left to look up.
        return next_refresh_delay(False, max(1, min(waits))) if waits else math.inf

    def payload(self):
        def clock(dt):
            return dt.strftime("%H:%M")

        def leg_payload(i, leg):
            return {
                **{k: leg[k] for k in ("destination", "operatorCode", "operatorName", "mode", "status", "expected",
                                       "atPlatform", "heldAt", "notReportedAt", "departed", "arrived", "cancelled",
                                       "timetableOnly", "platform", "platformEstimated", "points", "before", "after")},
                # Its times are still to come, today or another day.
                "upcoming": leg["depLive"] > datetime.now(),
                "uniqueIdentity": leg["uid"], "time": clock(leg["dep"]),
                "from": self.name(leg["from"]), "to": self.name(leg["to"]),
                "arrival": clock(leg["arrLive"]), "leaves": clock(leg["depLive"]),
                "minutes": journeys.minutes_between(leg["dep"], leg["arr"]),
                "canEarlier": self._neighbour(i, -1) is not None, "canLater": self._neighbour(i, 1) is not None,
            }

        changes = [dict(c) if c else None for c in self.changes]
        if self.next_trains:
            i, legs = self.next_trains
            changes[i]["next"] = {"time": clock(legs[i]["dep"]), "to": self.name(legs[-1]["to"]),
                                  "arrival": clock(legs[-1]["arrLive"])}
        stations, out = self.request["stations"], self.request["out"]
        return {
            "request": {"stations": [{"code": c, "name": self.name(c)} for c in stations],
                        "out": [{"code": c, "name": self.name(c)} if c else None for c in out],
                        "min": self.request["min"], "leaving": clock(self.request["leaving"]),
                        "leavingAt": self.request["leaving"].isoformat()},
            "legs": [leg_payload(i, leg) for i, leg in enumerate(self.legs)],
            "changes": changes,
            # The day the first train leaves.
            "date": self.legs[0]["dep"].date().isoformat() if self.legs else None,
            "minutes": (journeys.minutes_between(self.legs[0]["dep"], self.legs[-1]["arr"])
                        if self.legs and not any(c and c["state"] == "missed" for c in self.changes) else None),
        }


journeys_lock = threading.RLock()
# Each tab's journey, by Socket.IO sid.
active_journeys = {}


def drop_journey(sid, journey=None):
    """Stop tracking a tab's journey (only if it's still this one, if given)."""
    with journeys_lock:
        if journey is None or active_journeys.get(sid) is journey:
            active_journeys.pop(sid, None)


def journeys_due():
    now = time.monotonic()
    with journeys_lock:
        return [j for j in active_journeys.values() if j.next_refresh <= now and not j.refreshing]


# The refresh loop's heartbeat. If it hasn't ticked for LOOP_STALE_SECONDS
# (it died, got stuck, or was never started in this process - e.g. started
# in a parent process that then forked), ensure_refresh_loop() starts a new
# one, and the old one stops if it ever wakes up.
LOOP_STALE_SECONDS = 90
loop_lock = threading.Lock()
_loop_pid = None
_loop_generation = 0
_last_tick = 0.0


def refresh_loop_status():
    with loop_lock:
        running = _loop_pid == os.getpid()
        age = time.monotonic() - _last_tick if running else None
    return {"running": running and age < LOOP_STALE_SECONDS, "lastTickSecondsAgo": None if age is None else round(age, 1)}


def tick(generation):
    """Background loop: refreshes every route someone is watching, each on
    its own cycle (see board_refresh_seconds). Routes nobody is watching
    aren't fetched at all.
    Each refresh runs on its own thread, so a slow route never holds up the
    others or the loop itself."""
    global _last_tick
    while True:
        with loop_lock:
            if generation != _loop_generation:
                return
            _last_tick = time.monotonic()
        try:
            for board in boards_due():
                socketio.start_background_task(board.refresh)
            for journey in journeys_due():
                socketio.start_background_task(journey.refresh)
            _drop_idle_boards()
        except Exception:
            log.exception("[tick] refresh pass failed")
        socketio.sleep(1)


# --- Request limits per visitor ----------------------------------------------
# Simple in-memory sliding windows. They only need to stop one visitor (or a
# script) from burning through the shared RTT allowance; the app runs as a
# single process, so memory is the right place for them.
class RateLimiter:
    def __init__(self, limit, window_seconds):
        self.limit = limit
        self.window = window_seconds
        self.lock = threading.Lock()
        self.hits = {}

    def allow(self, key):
        now = time.monotonic()
        with self.lock:
            hits = self.hits.setdefault(key, deque())
            while hits and now - hits[0] >= self.window:
                hits.popleft()
            if len(hits) >= self.limit:
                return False
            hits.append(now)
            # Keep the table from growing without bound.
            if len(self.hits) > 10000:
                for k in [k for k, v in self.hits.items() if not v or now - v[-1] >= self.window]:
                    del self.hits[k]
            return True


calling_points_limiter = RateLimiter(int(os.getenv("CALLING_POINTS_PER_MINUTE", "30")), 60)
route_change_limiter = RateLimiter(int(os.getenv("ROUTE_CHANGES_PER_MINUTE", "10")), 60)
journey_limiter = RateLimiter(int(os.getenv("JOURNEY_CHANGES_PER_MINUTE", "20")), 60)
arrivals_limiter = RateLimiter(int(os.getenv("ARRIVALS_REQUESTS_PER_MINUTE", "6")), 60)


def client_ip():
    return request.remote_addr or "unknown"


@app.after_request
def security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault("X-Frame-Options", "DENY")
    return response


@app.route("/")
def index():
    return render_template("index.html", max_changes=journeys.MAX_CHANGES)


@app.route("/healthz")
def healthz():
    """For the host's health check: the web process is up and answering.
    Also restarts the refresh loop if it has stopped, and says how long ago
    it last ticked."""
    start_background_thread()
    now = time.monotonic()
    with boards_lock:
        watched = [b for b in boards.values() if b.viewers]
    # Counts and ages only - never which routes people are watching.
    ages = [now - b.last_refreshed for b in watched if b.last_refreshed is not None]
    return jsonify({
        "status": "ok",
        "refreshLoop": refresh_loop_status(),
        "watchedRoutes": len(watched),
        "refreshesRunning": sum(1 for b in watched if b.refresh_started is not None),
        "oldestRefreshSecondsAgo": round(max(ages), 1) if ages else None,
    })


@app.route("/api/stops")
def api_stops():
    return jsonify({"stops": get_stops()})


# RTT's service ids look like "gb-nr:C82320:2026-07-26".
UNIQUE_IDENTITY_RE = re.compile(r"^[A-Za-z0-9-]+:[A-Za-z0-9]+:\d{4}-\d{2}-\d{2}$")


def _route_from_args():
    """The from/to the page says it's showing, for labelling calling points."""
    codes = [strip_namespace_prefix(request.args.get(k, "")).strip().upper() for k in ("from", "to")]
    return [c if re.fullmatch(r"[A-Z0-9]{2,8}", c) else None for c in codes]


def train_on_board(unique_identity, from_code, to_code, arrivals=False):
    """This service as the board for from_code > to_code has it, from the
    server's own board rather than anything the page sends; None if that
    route isn't live or the train isn't on it."""
    if not (to_code if arrivals else from_code):
        return None
    board = get_board({"from": from_code or "", "to": to_code or "", "arrivals": arrivals}, create=False)
    if board is None:
        return None
    with board.lock:
        return next((dict(t) for t in board.trains if t.get("uniqueIdentity") == unique_identity), None)


def is_timetable_only_on_board(unique_identity, from_code, to_code, arrivals=False):
    """Whether the board for from_code > to_code has this service as a
    timetable-only bus; False if that route isn't live."""
    train = train_on_board(unique_identity, from_code, to_code, arrivals)
    return bool(train and train.get("timetableOnly"))


def stops_cache_seconds(train):
    """How old an RTT answer a calling-points panel can use for this train
    (from train_on_board): FAR_STOPS_CACHE_SECONDS while it's still
    FAR_STOPS_MINUTES or more from leaving (or arriving), otherwise the
    usual SERVICE_CACHE_SECONDS."""
    if not train or not train.get("_scheduled_dt"):
        return SERVICE_CACHE_SECONDS
    expected = train["_scheduled_dt"] + timedelta(minutes=train.get("_delay_minutes") or 0)
    minutes_away = (expected - _comparable_now(expected, _board_now())).total_seconds() / 60
    return FAR_STOPS_CACHE_SECONDS if minutes_away >= FAR_STOPS_MINUTES else SERVICE_CACHE_SECONDS


def show_arrival_here(points):
    """For an arrivals board: the board's own station shows when the train
    arrives, as its card does, rather than when it leaves again. Updates
    points in place."""
    for point in points:
        if point.get("isToStation") and point.get("arrivalTime"):
            live = point.get("arrivalLiveTime")
            point["time"] = point["arrivalTime"]
            if point.get("status") != "cancelled":
                point["liveTime"] = live
                point["expected"] = live or "On time"
                point["actual"] = live if point.get("hasArrived") else None
    return points


@app.route("/api/calling-points/<path:unique_identity>")
def api_calling_points(unique_identity):
    """Stop-by-stop calling points for one train, fetched on demand when a
    card is expanded on the board (rather than upfront for every train, to
    avoid a burst of extra RTT requests on every refresh)."""
    if not UNIQUE_IDENTITY_RE.match(unique_identity):
        return jsonify({"error": "Unknown train."}), 400
    if not calling_points_limiter.allow(client_ip()):
        response = jsonify({"error": "Too many requests", "retryAfter": 10})
        response.headers["Retry-After"] = "10"
        return response, 429
    from_code, to_code = _route_from_args()
    arrivals = request.args.get("arrivals") == "1"
    try:
        train = train_on_board(unique_identity, from_code, to_code, arrivals=arrivals)
        points = fetch_calling_points(
            unique_identity,
            current_short_codes=[from_code] if from_code else None,
            to_short_codes=[to_code] if to_code else None,
            timetable_only=bool(train and train.get("timetableOnly")),
            max_age=stops_cache_seconds(train),
        )
        if arrivals:
            show_arrival_here(points)
    except RttRateLimitedError as exc:
        log.warning("[calling-points] %s failed: %s", unique_identity, exc)
        # Rounded up so the page never counts down to zero before RTT will
        # take requests again; the page does the counting from here.
        wait = max(1, math.ceil(rate_limit_remaining() or exc.retry_after))
        response = jsonify({"error": "Too many requests", "retryAfter": wait})
        response.headers["Retry-After"] = str(wait)
        return response, 429
    except Exception as exc:
        log.warning("[calling-points] %s failed: %s", unique_identity, exc)
        return jsonify({"error": "Couldn't load this train's stops."}), 502
    return jsonify({"points": points})


def _clean_route(data):
    """Validated from/to codes and descriptions from a browser, or an error
    message to show it. "to" may be blank, for every departure from "from" -
    or, for an arrivals board, "from", for every arrival at "to"."""
    data = data if isinstance(data, dict) else {}
    from_code = strip_namespace_prefix(str(data.get("from") or "").strip()).upper()
    to_code = strip_namespace_prefix(str(data.get("to") or "").strip()).upper()

    arrivals = data.get("arrivals") is True
    if not (to_code if arrivals else from_code):
        return None, "A station is required."
    if from_code == to_code:
        return None, "Those are the same station - please pick two different ones."

    route = {"from": from_code, "to": to_code}
    if arrivals:
        route["arrivals"] = True
    # Validate against the known station list when we have one; if the list
    # is temporarily unavailable, fail open (to anything shaped like a
    # station code) rather than blocking every route change on it.
    stops = get_stops()
    if stops:
        by_code = {s["shortCode"].upper(): s["description"] for s in stops}
        if any(code and code not in by_code for code in (from_code, to_code)):
            return None, "Unrecognised station - please pick one from the suggestions."
        route["from_description"] = by_code[from_code] if from_code else None
        route["to_description"] = by_code[to_code] if to_code else None
    elif not all(re.fullmatch(r"[A-Z0-9]{2,8}", c) for c in (from_code, to_code) if c):
        return None, "Unrecognised station - please pick one from the suggestions."
    else:
        route["from_description"] = (str(data.get("fromDescription") or "")[:100] or None) if from_code else None
        route["to_description"] = (str(data.get("toDescription") or "")[:100] or None) if to_code else None
    return route, None


def _show_route(sid, route):
    """Put a tab on a route and send it that route's departures: straight
    away if they're already loaded, otherwise once the first fetch lands
    (the page shows loading cards meanwhile)."""
    board = watch_route(sid, route)
    if board is None:
        return False
    socketio.emit("route_updated", route, to=sid)
    with board.lock:
        loaded = board.loaded or board.error is not None
    if loaded:
        socketio.emit("train_update", board.update_payload(), to=sid)
    else:
        socketio.start_background_task(board.refresh)
    return True


BUSY_MESSAGE = "Too many routes are being tracked right now - please try again in a few minutes."


@socketio.on("connect")
def on_connect(auth=None):
    """A tab connects with the route it last showed, remembered in the
    browser. A first visit (or a remembered route that's no longer valid)
    has no route: the page asks where they're travelling, and nothing is
    fetched until they pick one."""
    # Started here as well as in wsgi.py, so the refreshes run however
    # the server was started (e.g. `gunicorn app:app`). Only starts once.
    start_background_thread()
    # On the Journey tab, the page asks for its journey itself.
    if isinstance(auth, dict) and auth.get("journey") is True:
        return
    route = None
    if isinstance(auth, dict) and auth.get("route"):
        route, _ = _clean_route(auth["route"])
    if route is None:
        socketio.emit("no_route", to=request.sid)
    elif not _show_route(request.sid, route):
        socketio.emit("no_route", to=request.sid)
        socketio.emit("route_error", {"message": BUSY_MESSAGE}, to=request.sid)


@socketio.on("disconnect")
def on_disconnect(*_args):
    unwatch(request.sid)
    drop_journey(request.sid)


@socketio.on("needs_arrivals")
def on_needs_arrivals(data):
    """This tab does or doesn't use its board's arrival times ({"on": bool}):
    it's sorting by "Arriving first", or watching a train (whose alert
    about a faster train needs them). If it does and the board has none yet,
    the board refreshes straight away - limited by arrivals_limiter, past
    which they come with the next refresh."""
    on = isinstance(data, dict) and data.get("on") is True
    sid = request.sid
    with boards_lock:
        (arrivals_wanted.add if on else arrivals_wanted.discard)(sid)
        key = viewer_routes.get(sid)
        board = boards.get(key) if key else None
    if not on or board is None or board.route.get("arrivals") or not board.route.get("to"):
        return
    with board.lock:
        if any(t.get("arrivalSort") for t in board.trains):
            return
    if not arrivals_limiter.allow(sid):
        return
    with board.lock:
        board.arrivals_asked = True
        if not board.refreshing():
            board.next_refresh = 0.0


@socketio.on("set_route")
def on_set_route(data):
    """This tab wants a different from/to route. Only this tab changes:
    everyone else keeps their own route."""
    if not route_change_limiter.allow(request.sid):
        socketio.emit(
            "route_error",
            {"message": "Too many route changes - wait a moment and try again."},
            to=request.sid,
        )
        return
    route, error = _clean_route(data)
    if error:
        socketio.emit("route_error", {"message": error}, to=request.sid)
        return
    drop_journey(request.sid)
    if not _show_route(request.sid, route):
        socketio.emit("route_error", {"message": BUSY_MESSAGE}, to=request.sid)


def leave_board(sid):
    """Take a tab off its board, which stops refreshing once nobody's on it."""
    with boards_lock:
        key = viewer_routes.get(sid)
    unwatch(sid)
    if key:
        leave_room(_key_room(key), sid=sid)


@socketio.on("leave_board")
def on_leave_board(*_args):
    """This tab isn't showing a board or a journey any more, so stop asking
    RTT about them for it."""
    leave_board(request.sid)
    drop_journey(request.sid)


@socketio.on("track_journey")
def on_track_journey(data):
    """This tab wants a journey tracked (see journeys.clean_request). "picks"
    are the trains it had, when it's coming back after a reconnect."""
    sid = request.sid
    if not route_change_limiter.allow(sid):
        socketio.emit("journey_error", {"message": "Too many changes - wait a moment and try again."}, to=sid)
        return
    names = {s["shortCode"].upper(): s["description"] for s in get_stops()}
    wanted, error = journeys.clean_request(data, names, datetime.now())
    if error:
        socketio.emit("journey_error", {"message": error}, to=sid)
        return
    picks = data.get("picks")
    picks = [p for p in picks if isinstance(p, str) and UNIQUE_IDENTITY_RE.match(p)] if isinstance(picks, list) else []
    leave_board(sid)
    with journeys_lock:
        active_journeys.pop(sid, None)
        if len(active_journeys) >= MAX_ACTIVE_JOURNEYS:
            socketio.emit("journey_error", {"message": BUSY_MESSAGE}, to=sid)
            return
        journey = active_journeys[sid] = Journey(sid, wanted, names, picks)
    socketio.start_background_task(journey.refresh)


@socketio.on("change_journey")
def on_change_journey(data):
    """Swap one train of this tab's journey: {"leg": n, "by": -1 or 1} for the
    one before or after it, or {"leg": n, "by": 0} for the one suggested when
    it can't be caught."""
    data = data if isinstance(data, dict) else {}
    leg, by = data.get("leg"), data.get("by")
    with journeys_lock:
        journey = active_journeys.get(request.sid)
    if journey is None or type(leg) is not int or type(by) is not int or by not in (-1, 0, 1):
        return
    if not 0 <= leg < len(journey.codes):
        return
    if not journey_limiter.allow(request.sid):
        socketio.emit("journey_error", {"message": "Too many changes - wait a moment and try again."}, to=request.sid)
        return
    socketio.start_background_task(journey.change, leg, by)


def start_background_thread():
    """Make sure this process's refresh loop is running, starting a new one
    if it was never started here or has stopped ticking. Called from
    wsgi.py, `python app.py`, every browser connection and every health
    check. Importing app (e.g. in tests) doesn't start it."""
    global _loop_pid, _loop_generation, _last_tick
    with loop_lock:
        here = _loop_pid == os.getpid()
        if here and time.monotonic() - _last_tick < LOOP_STALE_SECONDS:
            return
        first = _loop_pid is None
        _loop_pid = os.getpid()
        _loop_generation += 1
        generation = _loop_generation
        # Counts as a tick, so callers arriving while it starts don't start
        # another one.
        _last_tick = time.monotonic()
    if first:
        check_production_config()
        log.info("Background refresh loop started (pid %s)", os.getpid())
    else:
        log.warning("Refresh loop wasn't running in pid %s - restarted it", os.getpid())
    socketio.start_background_task(tick, generation)


if __name__ == "__main__":
    # Local development server. In production run gunicorn on wsgi.py
    # instead (see the README) - Werkzeug's server isn't built for that.
    start_background_thread()
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "5000"))
    log.info("Starting development server on http://%s:%s", host, port)
    socketio.run(
        app,
        host=host,
        port=port,
        debug=_env_flag("FLASK_DEBUG"),
        use_reloader=False,
        allow_unsafe_werkzeug=True,
    )
