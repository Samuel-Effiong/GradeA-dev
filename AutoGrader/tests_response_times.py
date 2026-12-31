"""API response time (owner 2026-12-17, 4A): P50/P95 for the Timing & Load page.

A middleware times every API request (perf_counter) and, only AFTER the
response has gone out (request_finished, fired by the response's close()),
adds it to a per-UTC-hour histogram in Redis: fixed log-spaced millisecond
buckets, HINCRBY in one pipeline, the hour key kept 60 days. No database
writes, nothing of the request or response is read. A Redis failure is
swallowed, logged at most once a minute, and pauses recording for 60 s.

Read side: summary(start, end) merges the hours of [start, end) and returns
{p50_ms, p95_ms, count, measured_since}; None when nothing was recorded.

    python manage.py test AutoGrader.tests_response_times
"""

import importlib
from datetime import UTC, datetime, timedelta
from unittest import mock

from django.conf import settings
from django.core.signals import request_finished
from django.db import close_old_connections
from django.http import HttpResponse, StreamingHttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from freezegun import freeze_time
from rest_framework.test import APIClient

from AutoGrader.testing.response_times import isolate_timings

NOW = datetime(2026, 12, 17, 15, 30, tzinfo=UTC)
MIDDLEWARE = "AutoGrader.middleware.ResponseTimeMiddleware"
BAD_LOGIN = {
    "email": "nobody@x.example",
    "password": "wrong",  # pragma: allowlist secret
}


def times():
    # Loaded at run time: the module is new (tests first).
    return importlib.import_module("AutoGrader.response_times")


class Clean(SimpleTestCase):
    """Each test reads and writes timings under its own prefix, deleted
    afterwards (never a flush)."""

    def setUp(self):
        super().setUp()
        # Every test its own key prefix: timed requests of other tests (and
        # of parallel workers, which share the cache's prefix) never show.
        isolate_timings(self)
        self.rt = times()

    def hour_counts(self, when=NOW):
        return self.rt.client().hgetall(self.rt.hour_key(when))


class PercentileTests(SimpleTestCase):
    def setUp(self):
        self.rt = times()

    def counts(self, by_upper_bound):
        """{bucket upper bound ms (None = the open top): count} ->
        the per-bucket list the module stores."""
        index = {bound: i for i, bound in enumerate(self.rt.BUCKET_BOUNDS_MS)}
        out = [0] * (len(self.rt.BUCKET_BOUNDS_MS) + 1)
        for bound, n in by_upper_bound.items():
            out[len(out) - 1 if bound is None else index[bound]] = n
        return out

    def test_the_buckets_are_fixed_and_log_spaced(self):
        self.assertEqual(
            self.rt.BUCKET_BOUNDS_MS,
            (5, 10, 20, 30, 50, 75, 100, 150, 200, 300, 500, 750, 1000, 1500,
             2000, 3000, 5000, 7500, 10000, 15000, 30000),
        )  # fmt: skip

    def test_a_time_falls_in_the_bucket_below_its_upper_bound(self):
        self.assertEqual(self.rt.bucket_index(0.4), 0)
        self.assertEqual(self.rt.bucket_index(4.99), 0)
        self.assertEqual(self.rt.bucket_index(5), 1)
        self.assertEqual(self.rt.bucket_index(120), 7)
        self.assertEqual(self.rt.bucket_index(29_999), 20)
        self.assertEqual(self.rt.bucket_index(30_000), 21)
        self.assertEqual(self.rt.bucket_index(400_000), 21)

    def test_percentiles_interpolate_inside_their_bucket(self):
        # 100 requests: 50 in [50, 75), 40 in [75, 100), 10 in [100, 150).
        counts = self.counts({75: 50, 100: 40, 150: 10})
        # p50: rank 50 is the last of [50, 75): 50 + 25 * 50/50 = 75.
        self.assertEqual(self.rt.percentile(counts, 50), 75.0)
        # p95: rank 95 is the 5th of 10 in [100, 150): 100 + 50 * 5/10.
        self.assertEqual(self.rt.percentile(counts, 95), 125.0)

    def test_a_single_bucket(self):
        counts = self.counts({20: 4})
        self.assertEqual(self.rt.percentile(counts, 50), 15.0)
        self.assertEqual(self.rt.percentile(counts, 95), 19.5)

    def test_the_open_top_bucket_reports_its_lower_bound(self):
        counts = self.counts({10: 1, None: 19})
        self.assertEqual(self.rt.percentile(counts, 95), 30_000.0)

    def test_nothing_is_none(self):
        self.assertIsNone(self.rt.percentile(self.counts({}), 95))


@freeze_time(NOW)
class RecordingTests(Clean):
    def test_a_time_is_added_to_its_hour_with_the_count(self):
        self.rt.record(120.0)
        self.rt.record(130.0)
        self.rt.record(3.0)
        counts = self.hour_counts()
        self.assertEqual(counts[b"7"], b"2")
        self.assertEqual(counts[b"0"], b"1")
        self.assertEqual(counts[b"n"], b"3")

    def test_the_hour_is_the_utc_hour(self):
        self.rt.record(10.0, now=datetime(2026, 12, 17, 15, 59, 59, tzinfo=UTC))
        self.rt.record(10.0, now=datetime(2026, 12, 17, 16, 0, 0, tzinfo=UTC))
        self.assertTrue(self.rt.hour_key(NOW).endswith(":2026121715"))
        self.assertEqual(self.hour_counts()[b"n"], b"1")
        self.assertEqual(
            self.hour_counts(datetime(2026, 12, 17, 16, tzinfo=UTC))[b"n"], b"1"
        )

    def test_an_hour_is_kept_366_days(self):
        """Owner 2026-12-30: 366 days, so the cards' 12m window can fill
        (was 60, the 60d window)."""
        self.assertEqual(self.rt.KEEP, timedelta(days=366))
        self.rt.record(10.0)
        ttl = self.rt.client().ttl(self.rt.hour_key(NOW))
        self.assertGreater(ttl, 366 * 86_400 - 60)
        self.assertLessEqual(ttl, 366 * 86_400)

    def test_test_cleanup_covers_every_kept_hour(self):
        """isolate_timings deletes every hour a test could have written: the
        whole keep, plus a day for frozen clocks."""
        from AutoGrader.testing import response_times as isolation

        self.assertGreaterEqual(
            isolation._HOURS_BACK, int(self.rt.KEEP.total_seconds() // 3600) + 24
        )

    def test_the_first_record_sets_measured_since_once(self):
        self.rt.record(10.0)
        with freeze_time(NOW + timedelta(hours=3)):
            self.rt.record(10.0)
        self.assertEqual(self.rt.measured_since(), NOW)


@freeze_time(NOW)
class SummaryTests(Clean):
    def test_the_hours_of_the_window_are_merged(self):
        for hours_ago, ms in ((0, 80.0), (1, 90.0), (23, 600.0), (24, 9_000.0)):
            self.rt.record(ms, now=NOW - timedelta(hours=hours_ago))
        start = datetime(2026, 12, 16, 16, tzinfo=UTC)
        body = self.rt.summary(start, NOW + timedelta(minutes=30))
        self.assertEqual(body["count"], 3)  # the 9 s one is before the window
        self.assertLess(body["p95_ms"], 750)
        self.assertEqual(body["measured_since"], NOW)  # the first record

    def test_a_partial_window_returns_what_is_there(self):
        self.rt.record(40.0)
        self.rt.record(70.0, now=NOW - timedelta(days=45))
        body = self.rt.summary(NOW - timedelta(days=60), NOW)
        self.assertEqual(body["count"], 2)
        body = self.rt.summary(NOW - timedelta(days=30), NOW)
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["measured_since"], NOW)

    def test_nothing_recorded_is_none(self):
        self.assertIsNone(self.rt.summary(NOW - timedelta(days=1), NOW))

    def test_12_months_reads_old_hours_as_empty(self):
        self.rt.record(40.0)
        self.rt.record(70.0, now=NOW - timedelta(days=200))
        body = self.rt.summary(datetime(2026, 1, 1, tzinfo=UTC), NOW)
        self.assertEqual(body["count"], 2)
        self.assertEqual(body["measured_since"], NOW)

    def test_measured_since_is_no_older_than_what_is_kept(self):
        """Hours written before the keep went from 60 to 366 days still
        expire after 60: a long window says where its numbers really start."""
        since = NOW - timedelta(days=100)
        self.rt.client().set(self.rt._since_key(), since.isoformat())
        changed = NOW - timedelta(days=10)
        self.rt.record(40.0, now=changed)  # the first write with the long keep
        self.rt.record(50.0)
        year = timedelta(days=365)
        # Old hours are still inside their 60 days.
        body = self.rt.summary(NOW - year, NOW + timedelta(hours=1))
        self.assertEqual(body["measured_since"], NOW - timedelta(days=60))
        # A window that starts later is covered in full: as before.
        body = self.rt.summary(NOW - timedelta(days=30), NOW + timedelta(hours=1))
        self.assertEqual(body["measured_since"], since)
        # Later every old hour is gone: the numbers start at the change.
        with freeze_time(NOW + timedelta(days=90)):
            body = self.rt.summary(NOW - timedelta(days=200), NOW + timedelta(days=90))
        self.assertEqual(body["count"], 2)
        self.assertEqual(body["measured_since"], changed)

    def test_measured_since_moves_with_the_366_days(self):
        first = NOW - timedelta(days=300)
        self.rt.record(40.0, now=first)
        self.rt.record(50.0)
        body = self.rt.summary(first - timedelta(days=30), NOW + timedelta(hours=1))
        self.assertEqual(body["measured_since"], first)
        later = NOW + timedelta(days=100)
        with freeze_time(later):
            body = self.rt.summary(later - timedelta(days=380), later)
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["measured_since"], later - timedelta(days=366))

    def test_12_months_is_a_few_round_trips(self):
        self.rt.record(40.0)
        real = self.rt.reader()
        calls = []
        pipeline = real.pipeline

        def counting_pipeline(*args, **kwargs):
            calls.append(1)
            return pipeline(*args, **kwargs)

        with mock.patch.object(real, "pipeline", side_effect=counting_pipeline):
            body = self.rt.summary(NOW - timedelta(days=366), NOW + timedelta(hours=1))
        # 8785 hours, 1500 to a trip, and one for the two dates.
        self.assertEqual(len(calls), 7)
        self.assertEqual(body["count"], 1)

    def test_60_days_of_hours_is_one_round_trip(self):
        self.rt.record(40.0)
        real = self.rt.reader()
        calls = []
        pipeline = real.pipeline

        def counting_pipeline(*args, **kwargs):
            calls.append(1)
            return pipeline(*args, **kwargs)

        with mock.patch.object(real, "pipeline", side_effect=counting_pipeline):
            self.rt.summary(NOW - timedelta(days=60), NOW)
        self.assertEqual(len(calls), 2)  # the hours; the two dates


@freeze_time(NOW)
class MiddlewareTests(Clean, TestCase):
    def setUp(self):
        super().setUp()
        self.client = APIClient()

    def test_it_is_installed_right_after_the_request_id(self):
        self.assertEqual(settings.MIDDLEWARE[1], MIDDLEWARE)

    def test_an_api_request_is_recorded(self):
        response = self.client.post(
            reverse("login"),
            BAD_LOGIN,
            format="json",
        )
        self.assertIn(response.status_code, (400, 401))
        self.assertEqual(self.hour_counts().get(b"n"), b"1")

    def test_excluded_requests_are_not_recorded(self):
        self.client.get(reverse("health"))
        self.client.get(reverse("beat-health"))
        self.client.get(reverse("schema"))
        self.client.get(reverse("swagger-ui"))
        self.client.post(
            reverse("stripe-webhook"), b"{}", content_type="application/json"
        )
        self.client.post(
            reverse("stripe-webhook-thin"), b"{}", content_type="application/json"
        )
        self.client.options(reverse("login"))
        self.client.get("/admin/login/")
        self.assertEqual(self.hour_counts(), {})

    def test_it_is_written_after_the_response_not_before(self):
        factory = RequestFactory()
        middleware = self.rt_middleware(lambda request: HttpResponse("ok"))
        response = middleware(factory.get("/api/v1/anything"))
        self.assertEqual(self.hour_counts(), {})  # the body is not out yet
        self.close(response)  # WSGI closes the response once it is sent
        self.assertEqual(self.hour_counts().get(b"n"), b"1")

    def test_a_streaming_response_is_not_recorded(self):
        middleware = self.rt_middleware(
            lambda request: StreamingHttpResponse(iter([b"a", b"b"]))
        )
        response = middleware(RequestFactory().get("/api/v1/anything"))
        list(response)
        self.close(response)
        self.assertEqual(self.hour_counts(), {})

    def test_a_close_with_nothing_held_never_touches_redis(self):
        """request_finished fires for every response; with nothing held the
        receiver only reads a thread-local."""
        untouched = mock.Mock()
        with mock.patch.object(self.rt, "client", return_value=untouched):
            self.rt.flush(sender=self.__class__)
        untouched.assert_not_called()
        untouched.pipeline.assert_not_called()

    def test_a_close_with_no_timed_request_records_nothing(self):
        # The receiver alone: sending request_finished itself would also run
        # close_old_connections and close the test's database connection.
        self.rt.flush(sender=self.__class__)
        self.assertEqual(self.hour_counts(), {})

    def close(self, response):
        """Close as Django's test client does: without close_old_connections,
        which would close the test's database connection."""
        request_finished.disconnect(close_old_connections)
        try:
            response.close()
        finally:
            request_finished.connect(close_old_connections)

    def rt_middleware(self, get_response):
        module = importlib.import_module("AutoGrader.middleware")
        return module.ResponseTimeMiddleware(get_response)


@freeze_time(NOW)
class RedisDownTests(Clean, TestCase):
    """A broken Redis never fails or slows a request."""

    def setUp(self):
        super().setUp()
        self.client = APIClient()

    def login(self):
        return self.client.post(
            reverse("login"),
            BAD_LOGIN,
            format="json",
        )

    def test_a_request_still_answers_and_the_error_is_logged_once(self):
        broken = mock.Mock()
        broken.pipeline.side_effect = ConnectionError("redis down")
        with (
            mock.patch.object(self.rt, "client", return_value=broken),
            self.assertLogs("AutoGrader.response_times", "WARNING") as logs,
        ):
            first = self.login()
            second = self.login()
        self.assertIn(first.status_code, (400, 401))
        self.assertIn(second.status_code, (400, 401))
        self.assertEqual(len(logs.records), 1)
        # Paused: the second request did not try Redis again.
        self.assertEqual(broken.pipeline.call_count, 1)

    def test_recording_resumes_after_60_seconds(self):
        broken = mock.Mock()
        broken.pipeline.side_effect = ConnectionError("redis down")
        with mock.patch.object(self.rt, "client", return_value=broken):
            with self.assertLogs("AutoGrader.response_times", "WARNING"):
                self.rt.record(10.0)
            self.rt.record(10.0)
            self.assertEqual(broken.pipeline.call_count, 1)
        later = self.rt._paused_until + 61  # freezegun freezes monotonic too
        with mock.patch.object(self.rt.time, "monotonic", return_value=later):
            self.rt.record(10.0)
        self.assertEqual(self.hour_counts().get(b"n"), b"1")

    @override_settings(RESPONSE_TIME_REDIS_URL="redis://127.0.0.1:1/14")
    def test_an_unreachable_redis_is_given_up_quickly(self):
        self.rt.reset_client()
        self.addCleanup(self.rt.reset_client)
        with self.assertLogs("AutoGrader.response_times", "WARNING"):
            response = self.login()
        self.assertIn(response.status_code, (400, 401))

    def test_the_client_has_short_timeouts(self):
        kwargs = self.rt.client().connection_pool.connection_kwargs
        self.assertEqual(kwargs["socket_timeout"], 0.05)
        self.assertEqual(kwargs["socket_connect_timeout"], 0.05)

    def test_the_card_reads_with_its_own_longer_timeout(self):
        """A 60-day read (1440 hours) must not be cut off at 50 ms."""
        kwargs = self.rt.reader().connection_pool.connection_kwargs
        self.assertEqual(kwargs["socket_timeout"], 2.0)
        self.assertEqual(kwargs["socket_connect_timeout"], 2.0)

    def test_a_failing_summary_is_none_not_an_error(self):
        broken = mock.Mock()
        broken.pipeline.side_effect = ConnectionError("redis down")
        with (
            mock.patch.object(self.rt, "reader", return_value=broken),
            self.assertLogs("AutoGrader.response_times", "WARNING"),
        ):
            self.assertIsNone(self.rt.summary(NOW - timedelta(days=1), NOW))
        # A failed read doesn't pause recording.
        self.rt.record(10.0)
        self.assertEqual(self.hour_counts().get(b"n"), b"1")


@freeze_time(NOW)
class TheCardTests(Clean):
    """billing.timing_cards' hook reads the timer."""

    def test_the_card_hook_returns_the_summary(self):
        from billing import timing_cards

        self.rt.record(40.0)
        self.rt.record(160.0)
        body = timing_cards.api_response_time(NOW - timedelta(days=1), NOW)
        self.assertEqual(body["count"], 2)
        self.assertEqual(body["measured_since"], NOW)
        self.assertEqual(set(body), {"p50_ms", "p95_ms", "count", "measured_since"})

    def test_the_card_hook_is_none_with_nothing_timed(self):
        from billing import timing_cards

        self.assertIsNone(timing_cards.api_response_time(NOW - timedelta(days=1), NOW))
