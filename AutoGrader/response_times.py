"""API response time, P50 and P95 (owner 2026-12-17, 4A; SM design OK).

Write side: ResponseTimeMiddleware (AutoGrader/middleware.py) times an API
request with perf_counter and leaves the elapsed ms here (`hold`). It is
written to Redis only from the request_finished signal, which the response's
close() sends after the WSGI server has sent the body, so Redis can never
add to what a client waits for. Each write is one non-transactional
pipeline: HINCRBY of the time's bucket and of the hour's count `n` in the
UTC hour's hash (atomic across workers), and EXPIRE 366 days. The first
write also sets `since` and `kept` (SET NX, no expiry). No database writes;
nothing of the request or response is read.

Failure: writes use a dedicated client with 50 ms connect and socket
timeouts (django-redis's has none); the card's read, which may fetch 8784
hours, uses its own with 2 s a round trip. Any error is swallowed, logged at most
once a minute, and recording pauses 60 s, so a down Redis costs one short
try a minute per process.

Read side: summary(start, end) merges the hours whose start is in
[start, end), READ_CHUNK_HOURS to a round trip (60 days is one, 12 months
six; each has the 2 s to itself), and returns {p50_ms, p95_ms, count,
measured_since}; None when nothing was recorded (or Redis can't be read).
An hour that has expired, or was never written, reads as empty.
measured_since is `since` or, when later, the oldest hour still kept
(kept_from): a long window must not claim hours that have expired.
A percentile is interpolated inside its bucket; the open top bucket
(30 s and over) reports 30000.
"""

import logging
import threading
import time
from datetime import UTC, datetime, timedelta

import redis
from django.conf import settings

logger = logging.getLogger(__name__)

#: Upper bounds (ms, exclusive) of the buckets; one more bucket above the
#: last is open. Log-spaced: about 1.5-2x apart.
BUCKET_BOUNDS_MS = (
    5, 10, 20, 30, 50, 75, 100, 150, 200, 300, 500, 750, 1000, 1500,
    2000, 3000, 5000, 7500, 10000, 15000, 30000,
)  # fmt: skip
#: Owner 2026-12-30: 366 days, so the cards' longest window (12m) can fill
#: (was 60, then the longest).
KEEP = timedelta(days=366)
#: Hours written before `kept` was first set got the old 60-day expiry.
LEGACY_KEEP = timedelta(days=60)
TIMEOUT_SECONDS = 0.05
#: The read is a super admin's card, never on a user's request; 60 days is
#: 1440 hashes in one round trip, too much for 50 ms on a busy Redis.
READ_TIMEOUT_SECONDS = 2.0
#: Hours read per round trip. 12 months of full hours in one measured 0.6 s
#: (1.3 s at worst) on a local Redis, too near the 2 s; 1500 took 0.15 s.
READ_CHUNK_HOURS = 1500
PAUSE_SECONDS = 60
LOG_EVERY_SECONDS = 60

_clients: dict = {}
_client_lock = threading.Lock()
_paused_until = 0.0
_last_log = 0.0
_pending = threading.local()


# -- the client -----------------------------------------------------------


def _url():
    return (
        getattr(settings, "RESPONSE_TIME_REDIS_URL", None)
        or settings.CACHES["default"]["LOCATION"]
    )


def _client_with(timeout):
    if timeout not in _clients:
        with _client_lock:
            if timeout not in _clients:
                _clients[timeout] = redis.Redis.from_url(
                    _url(), socket_timeout=timeout, socket_connect_timeout=timeout
                )
    return _clients[timeout]


def client():
    """The write side's client: 50 ms timeouts."""
    return _client_with(TIMEOUT_SECONDS)


def reader():
    """The card's client: 2 s timeouts."""
    return _client_with(READ_TIMEOUT_SECONDS)


def reset_client():
    _clients.clear()


def reset_breaker():
    global _paused_until, _last_log
    _paused_until = 0.0
    _last_log = 0.0


def key_prefix():
    """RESPONSE_TIME_KEY_PREFIX if set (tests: one per worker process), else
    the cache's prefix + ':rt:'."""
    return getattr(settings, "RESPONSE_TIME_KEY_PREFIX", None) or (
        f"{settings.CACHES['default'].get('KEY_PREFIX', 'gaplus')}:rt:"
    )


def hour_key(when):
    return f"{key_prefix()}{when.astimezone(UTC):%Y%m%d%H}"


def _since_key():
    return f"{key_prefix()}since"


def _kept_key():
    """Set by the first write that used the 366-day KEEP."""
    return f"{key_prefix()}kept"


def _failed(action, error, pause=True):
    """Pause recording (a write) and log, at most once a minute."""
    global _paused_until, _last_log
    now = time.monotonic()
    if pause:
        _paused_until = now + PAUSE_SECONDS
    if now - _last_log >= LOG_EVERY_SECONDS:
        _last_log = now
        logger.warning(
            "API response time: %s failed (%s)%s",
            action,
            type(error).__name__,
            f"; recording paused {PAUSE_SECONDS}s" if pause else "",
        )


# -- write ----------------------------------------------------------------


def bucket_index(ms):
    for index, bound in enumerate(BUCKET_BOUNDS_MS):
        if ms < bound:
            return index
    return len(BUCKET_BOUNDS_MS)


def record(ms, now=None):
    """Add one request time. Never raises."""
    if time.monotonic() < _paused_until:
        return
    now = now or datetime.now(UTC)
    key = hour_key(now)
    try:
        pipe = client().pipeline(transaction=False)
        pipe.hincrby(key, str(bucket_index(ms)), 1)
        pipe.hincrby(key, "n", 1)
        pipe.expire(key, int(KEEP.total_seconds()))
        stamp = now.astimezone(UTC).isoformat()
        pipe.set(_since_key(), stamp, nx=True)
        pipe.set(_kept_key(), stamp, nx=True)
        pipe.execute()
    except Exception as error:  # noqa: BLE001 - must never break a request
        _failed("record", error)


def hold(ms):
    """Keep a timed request's ms until its response is closed."""
    _pending.ms = ms


def drop():
    _pending.ms = None


def flush(**kwargs):
    """request_finished receiver: write the held time, if any."""
    ms = getattr(_pending, "ms", None)
    if ms is None:
        return
    _pending.ms = None
    record(ms)


# -- read -----------------------------------------------------------------


def percentile(counts, q):
    """The q-th percentile (ms) of per-bucket `counts`, interpolated inside
    its bucket; None when there are none."""
    total = sum(counts)
    if not total:
        return None
    rank = total * q / 100
    seen = 0
    for index, n in enumerate(counts):
        if n and seen + n >= rank:
            if index == len(BUCKET_BOUNDS_MS):
                return float(BUCKET_BOUNDS_MS[-1])
            low = BUCKET_BOUNDS_MS[index - 1] if index else 0
            high = BUCKET_BOUNDS_MS[index]
            return round(low + (high - low) * (rank - seen) / n, 1)
        seen += n
    return float(BUCKET_BOUNDS_MS[-1])  # pragma: no cover - rank <= total


def _hours(start, end):
    hour = start.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    if hour < start:
        hour += timedelta(hours=1)
    while hour < end:
        yield hour
        hour += timedelta(hours=1)


def measured_since():
    value = reader().get(_since_key())
    return datetime.fromisoformat(value.decode()) if value else None


def kept_from(since, kept, now):
    """The oldest moment whose hour is surely still in Redis. Hours expire
    KEEP after their last write; those written before `kept` (the first
    write with the 366-day KEEP) expire after LEGACY_KEEP, and once they
    are all gone the numbers start at `kept`."""
    if kept is None or since < kept:
        legacy = now - LEGACY_KEEP
        if kept is None or legacy <= kept:
            return max(since, legacy)
        return max(kept, now - KEEP)
    return max(since, now - KEEP)


def _stamp(value):
    return datetime.fromisoformat(value.decode()) if value else None


def summary(start, end):
    """{p50_ms, p95_ms, count, measured_since} of the hours starting in
    [start, end); None when nothing was recorded or Redis can't be read."""
    try:
        keys = [hour_key(hour) for hour in _hours(start, end)]
        hours = []
        for first in range(0, len(keys), READ_CHUNK_HOURS):
            pipe = reader().pipeline(transaction=False)
            for key in keys[first : first + READ_CHUNK_HOURS]:
                pipe.hgetall(key)
            hours += pipe.execute()
        pipe = reader().pipeline(transaction=False)
        pipe.get(_since_key())
        pipe.get(_kept_key())
        since, kept = pipe.execute()
    except Exception as error:  # noqa: BLE001 - a card, not an outage
        _failed("summary", error, pause=False)
        return None
    counts = [0] * (len(BUCKET_BOUNDS_MS) + 1)
    for row in hours:
        for field, value in row.items():
            if field != b"n":
                counts[int(field)] += int(value)
    count = sum(counts)
    if not count:
        return None
    since, kept = _stamp(since), _stamp(kept)
    if since:
        # Only when it falls inside the window: a window that is covered in
        # full keeps saying when timing began.
        oldest = kept_from(since, kept, datetime.now(UTC))
        if oldest > start:
            since = max(since, oldest)
    return {
        "p50_ms": percentile(counts, 50),
        "p95_ms": percentile(counts, 95),
        "count": count,
        "measured_since": since,
    }
