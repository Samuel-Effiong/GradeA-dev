"""Daily AI credit usage of all teachers (owner 2026-12-17; rulings 3A, 4A).

One chart on the super admin's page replaces Week over Week Usage and Daily
Credit Burn. Their feeds (weekly-credit-trends, daily-credit-consumption)
stay as they are: the custom AI prompt reads the weekly one.

- Who (3A): ALL teachers on the platform, not only the beta cohort. A usage
  row counts when it is not refunded and its billed user (user_id; for old
  rows without it, the wallet's user) is a TEACHER. Left out: school admins
  (their school analytics charges are not a teacher's), students and super
  admins, and rows whose user no longer exists.
- Days: every UTC day of the period (acquisition_growth's ranges and date
  rules), oldest first; a day with no usage is 0. Grouped by day in SQL,
  the empty days filled here, so the query count is the same for any range.
- Credits: AI credits (credit_units.display_credits). Each day is converted
  from its raw sum; each total from the raw sum of its days, so a total can
  differ by rounding from the sum of the rounded days.
- percent_change (4A): raw over raw, 2 places; None when the previous total
  is 0 (usage logs begin 2026-03-26, so a previous period before that is 0).
"""

from datetime import timedelta
from datetime import timezone as dt_timezone

from django.db.models import OuterRef, Subquery, Sum, UUIDField
from django.db.models.functions import Coalesce, TruncDate

from users.models import CustomUser, UserTypes

from .acquisition_growth import midnight, percent_change, period_for
from .credit_units import display_credits
from .models import CreditUsageLog, CreditWallet


def teacher_usage():
    """Non-refunded usage rows billed to a teacher (3A)."""
    billed = Coalesce(
        "user_id",
        Subquery(
            CreditWallet.objects.filter(pk=OuterRef("wallet_id")).values("user_id")[:1]
        ),
        output_field=UUIDField(),
    )
    teachers = CustomUser.objects.filter(user_type=UserTypes.TEACHER).values("pk")
    return (
        CreditUsageLog.objects.filter(is_refunded=False)
        .annotate(billed_user=billed)
        .filter(billed_user__in=teachers)
    )


def raw_by_day(since, until):
    """{UTC day: raw units} of teacher usage in the days since..until."""
    rows = (
        teacher_usage()
        .filter(
            created_at__gte=midnight(since),
            created_at__lt=midnight(until + timedelta(days=1)),
        )
        .annotate(day=TruncDate("created_at", tzinfo=dt_timezone.utc))
        .order_by()
        .values("day")
        .annotate(raw=Sum("amount"))
        .values_list("day", "raw")
    )
    return dict(rows)


def usage(range_key):
    period = period_for(range_key)
    previous = period.previous()
    raw = raw_by_day(previous.start, period.end)

    current_raw = sum(raw.get(day, 0) for day in period.dates())
    previous_raw = sum(raw.get(day, 0) for day in previous.dates())
    return {
        "range": range_key,
        "start_date": period.start,
        "end_date": period.end,
        "days": period.days,
        "previous_start_date": previous.start,
        "previous_end_date": previous.end,
        "series": [
            {"date": day, "credits": display_credits(raw.get(day, 0))}
            for day in period.dates()
        ],
        "totals": {
            "current": display_credits(current_raw),
            "previous": display_credits(previous_raw),
            "percent_change": percent_change(current_raw, previous_raw),
        },
    }
