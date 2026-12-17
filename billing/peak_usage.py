"""Peak usage v2 for the super admin (owner 2026-12-17, rulings 1A and B).

GET beta-chart/peak-usage (billing.views): for each UTC hour of the day,
0 to 23, over a window of UTC days ending today (the acquisition-growth
ranges, default 60d), every teacher on the platform:

- total_credits: AI credits used in that hour, refunded rows left out.
- unique_active_users: distinct teachers with any use of the app
  (users.UserActivity, about one row per 5 minutes) in that hour on any day.
- ai_jobs: AI jobs started in that hour: non-refunded charges of an AI
  feature, one per charge, not per row (feature_adoption.charge_key: a
  charge over two credit buckets writes two rows).

and each as a per-day average over the window's days: the total divided by
the days, except active users, where each day's distinct teachers in that
hour are summed first (a teacher active in that hour on 3 days counts 3).

Usage up to now only (a future-dated row does not count). The window
includes today, so today's later hours have had less time.

Two queries, whatever the number of teachers or rows: usage grouped by
(UTC day, hour) in SQL, and activity reduced to one row per teacher-hour in
SQL before it is counted (ACTIVITY_SQL).

beta-chart/peak-usage-hours (beta cohort, all time) is a different feed,
read by the super admin's AI prompt, and is left as it was.
"""

from collections import defaultdict
from datetime import timezone as dt_timezone
from decimal import ROUND_HALF_UP, Decimal

from django.db import connection
from django.db.models import Count, Q, Sum
from django.db.models.functions import ExtractHour, TruncDate
from django.utils import timezone

from users.models import CustomUser, UserActivity, UserTypes

from .acquisition_growth import midnight, period_for
from .credit_units import AVERAGE_PLACES, display_credits
from .feature_adoption import AI_FEATURES, billed_user, charge_key
from .models import CreditUsageLog

HOURS = range(24)
UTC = dt_timezone.utc


def per_day(total, days):
    """`total` / `days`, rounded half up to AVERAGE_PLACES decimals."""
    value = Decimal(total) / days
    return float(
        value.quantize(Decimal(1).scaleb(-AVERAGE_PLACES), rounding=ROUND_HALF_UP)
    )


def _teachers():
    return CustomUser.objects.filter(user_type=UserTypes.TEACHER).values("pk")


def _usage(since, now):
    """{hour: (raw credits, charges)}: teachers' non-refunded usage, charges
    of AI features only, grouped by (day, hour)."""
    rows = (
        CreditUsageLog.objects.filter(
            is_refunded=False, created_at__gte=since, created_at__lte=now
        )
        .annotate(billed=billed_user())
        .filter(billed__in=_teachers())
        .annotate(
            day=TruncDate("created_at", tzinfo=UTC),
            hour=ExtractHour("created_at", tzinfo=UTC),
        )
        .values("day", "hour")
        .annotate(
            credits=Sum("amount"),
            # A charge's rows share its second, so a charge is in one
            # (day, hour): the day-hour counts add up.
            charges=Count(
                charge_key(),
                distinct=True,
                filter=Q(feature__in=list(AI_FEATURES)),
            ),
        )
        .order_by()
    )
    totals = defaultdict(lambda: [0, 0])
    for row in rows:
        totals[row["hour"]][0] += row["credits"] or 0
        totals[row["hour"]][1] += row["charges"]
    return totals


#: One row per hour: the teacher-hours (a teacher active in that hour on
#: one day) and the distinct teachers. UserActivity has about one row per 5
#: minutes of use (on beta, ~59 rows per teacher-hour), so the duplicates
#: go first, in memory, and only then are teachers joined and counted:
#: on 10x beta's rows a 12-month window takes ~1.4 s this way, ~8 s as a
#: COUNT(DISTINCT) over the raw rows.
ACTIVITY_SQL = """
SELECT EXTRACT(HOUR FROM t.hour_start)::int AS hour,
       COUNT(*) AS teacher_days,
       COUNT(DISTINCT t.user_id) AS teachers
FROM (
    SELECT DISTINCT user_id,
           date_trunc('hour', "timestamp" AT TIME ZONE 'UTC') AS hour_start
    FROM {activity}
    WHERE "timestamp" >= %s AND "timestamp" <= %s
) t
JOIN {users} u ON u.id = t.user_id AND u.user_type = %s
GROUP BY 1
"""


def _activity(since, now):
    """({hour: teacher-days}, {hour: distinct teachers}): teachers' app use
    (one query). A teacher-day is one teacher active in that hour on one
    UTC day."""
    sql = ACTIVITY_SQL.format(
        activity=UserActivity._meta.db_table, users=CustomUser._meta.db_table
    )
    with connection.cursor() as cursor:
        cursor.execute(sql, [since, now, UserTypes.TEACHER])  # nosec B608
        rows = cursor.fetchall()
    return (
        {hour: teacher_days for hour, teacher_days, _ in rows},
        {hour: teachers for hour, _, teachers in rows},
    )


def peak_usage(range_key):
    period = period_for(range_key)
    since, now = midnight(period.start), timezone.now()
    usage = _usage(since, now)
    teacher_days, unique = _activity(since, now)
    days = period.days
    hours = []
    for hour in HOURS:
        credits, charges = usage.get(hour, (0, 0))
        hours.append(
            {
                "hour_24h": hour,
                "total_credits": display_credits(credits),
                "avg_credits_per_day": display_credits(
                    Decimal(credits) / days, places=AVERAGE_PLACES
                ),
                "unique_active_users": unique.get(hour, 0),
                "avg_active_users_per_day": per_day(teacher_days.get(hour, 0), days),
                "ai_jobs": charges,
                "avg_ai_jobs_per_day": per_day(charges, days),
            }
        )
    return {
        "range": range_key,
        "start_date": period.start,
        "end_date": period.end,
        "days": days,
        "hours": hours,
    }
