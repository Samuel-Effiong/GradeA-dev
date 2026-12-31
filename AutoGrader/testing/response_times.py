"""Test isolation for the API response timer (test-only, never imported by
production code).

Every timed request in a test run writes to the timer's Redis hashes, under
the cache's prefix, which all tests of a run share. A test that READS the
timings (the timing cards, summary()) would then see the requests of
earlier tests. `isolate_timings(test)` gives one test its own key prefix,
so it reads only what it wrote itself, and deletes that prefix's keys when
the test ends.

The prefix sits under this process's test cache prefix (gaplus-t<pid>:), so
the dead-prefix sweep (AutoGrader/redis_test_hygiene.py) also covers a run
cut short. The keys are deleted by exact name, never by walking the
keyspace (AutoGrader/tests_no_wildcard_invalidation.py): the `since` and
`kept` keys and every hour of the 367 days up to the end of the test (tests
write at their frozen or real "now", or earlier).
"""

import uuid
from datetime import UTC, datetime, timedelta

from django.conf import settings
from django.test import override_settings

from AutoGrader import response_times

#: Hours deleted after a test: the 366-day keep, plus a day and an hour.
_HOURS_BACK = 367 * 24
_HOURS_AHEAD = 1


def isolate_timings(test):
    """Call from setUp: this test's own RESPONSE_TIME_KEY_PREFIX."""
    cache_prefix = settings.CACHES["default"].get("KEY_PREFIX", "gaplus")
    prefix = f"{cache_prefix}:rt-test-{uuid.uuid4().hex}:"
    test.enterContext(override_settings(RESPONSE_TIME_KEY_PREFIX=prefix))
    response_times.reset_breaker()
    test.addCleanup(_delete_keys, prefix)
    return prefix


def _delete_keys(prefix):
    now = datetime.now(UTC)
    keys = [f"{prefix}since", f"{prefix}kept"] + [
        f"{prefix}{now - timedelta(hours=h):%Y%m%d%H}"
        for h in range(-_HOURS_AHEAD, _HOURS_BACK + 1)
    ]
    response_times.client().delete(*keys)
