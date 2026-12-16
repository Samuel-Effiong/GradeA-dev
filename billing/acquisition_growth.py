"""User Acquisition & Paid Growth (owner GO 2026-12-16; rulings 1B 2B 3A 4A).

One row per UTC day of a period ending today, oldest first, every day
present (a day with none is 0), and the totals of the period and of the
same-length period just before it, with the percent change.

- new_registered_users (1B, 2B): self-signed teachers (self_signed_teachers),
  counted on the UTC day of email_verified_at. A Google sign-up is verified
  when it activates. Complete for every day.
- new_paying_users (3A): users counted on the UTC day of their EARLIEST
  paid_since across their Stripe-billed individual plan rows (the paying
  rows of conversion_numbers), so each user once, ever. paid_since is exact
  only from BillingSettings.subscription_history_from: a day that begins
  before it has no figure (None), and a period total that touches such a
  day has none either.
- percent_change (4A): (current - previous) / previous * 100, 2 places;
  None when the previous total is 0 or has no figure.

Counts are grouped by day in SQL; the empty days are filled here.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from datetime import timezone as dt_timezone

from dateutil.relativedelta import relativedelta
from django.db.models import (
    Count,
    DateTimeField,
    ExpressionWrapper,
    F,
    Min,
    OuterRef,
    Subquery,
)
from django.db.models.functions import TruncDate
from django.utils import timezone

from users.models import CustomUser, UserTypes

from .conversion_numbers import paid_subscriptions
from .models import BillingSettings, PlanCategory, UserSubscription

#: range value -> days ending today.
DAY_RANGES = {"7d": 7, "30d": 30, "60d": 60, "90d": 90}
#: range value -> calendar months back from today.
MONTH_RANGES = {"6m": 6, "12m": 12}
RANGES = (*DAY_RANGES, *MONTH_RANGES)
DEFAULT_RANGE = "60d"
#: How soon after sign-up the sign-up plan is made (it is made with the
#: account; a later purchase is not one).
SIGN_UP_PLAN_WITHIN = timedelta(days=1)


def today():
    return timezone.now().astimezone(dt_timezone.utc).date()


@dataclass(frozen=True)
class Period:
    start: date
    end: date

    @property
    def days(self):
        return (self.end - self.start).days + 1

    def previous(self):
        end = self.start - timedelta(days=1)
        return Period(end - timedelta(days=self.days - 1), end)

    def dates(self):
        return [self.start + timedelta(days=i) for i in range(self.days)]


def period_for(range_key, end=None):
    """The days of `range_key` ending `end` (today, UTC). Nd: the N days
    ending today. Nm: from the day after the same date N calendar months
    ago, through today (6m on 16 Dec: 17 Jun - 16 Dec)."""
    end = end or today()
    if range_key in MONTH_RANGES:
        months = MONTH_RANGES[range_key]
        return Period(end - relativedelta(months=months) + timedelta(days=1), end)
    return Period(end - timedelta(days=DAY_RANGES[range_key] - 1), end)


def midnight(day):
    return datetime.combine(day, time.min, tzinfo=dt_timezone.utc)


def self_signed_teachers():
    """Teachers who signed up themselves (ruling 1B; SM 2026-12-16, A).

    Nothing stored says "invited by a school license": the invite skips the
    sign-up plan, so a self-signed teacher is a TEACHER whose EARLIEST
    subscription is on an INDIVIDUAL-category plan and was created within a
    day of date_joined (the sign-up trial, or the beta plan, is made with
    the account). An invited teacher who later buys a plan of their own is
    not counted. Known miss: a sign-up whose trial could not be started has
    no subscription and is not counted. A stored field set by the invite
    roads could replace this function later."""
    earliest = UserSubscription.objects.filter(user_id=OuterRef("pk")).order_by(
        "created_at", "pk"
    )
    users = CustomUser.objects.filter(user_type=UserTypes.TEACHER).annotate(
        first_plan_category=Subquery(earliest.values("plan__category")[:1]),
        first_plan_created=Subquery(earliest.values("created_at")[:1]),
    )
    within = ExpressionWrapper(
        F("date_joined") + SIGN_UP_PLAN_WITHIN, output_field=DateTimeField()
    )
    return users.filter(
        first_plan_category=PlanCategory.INDIVIDUAL, first_plan_created__lte=within
    )


def _by_day(queryset, field, since, until):
    """{UTC day: count} of `queryset` rows whose `field` falls in the days
    since..until, grouped in SQL."""
    rows = (
        queryset.filter(
            **{
                f"{field}__gte": midnight(since),
                f"{field}__lt": midnight(until + timedelta(days=1)),
            }
        )
        .annotate(day=TruncDate(field, tzinfo=dt_timezone.utc))
        .values("day")
        .annotate(n=Count("pk"))
        .values_list("day", "n")
    )
    return dict(rows)


def registered_by_day(since, until):
    return _by_day(self_signed_teachers(), "email_verified_at", since, until)


def first_paid_by_day(since, until):
    first = (
        paid_subscriptions()
        .filter(user_id=OuterRef("pk"))
        .values("user_id")
        .annotate(first=Min("paid_since"))
        .values("first")
    )
    users = CustomUser.objects.annotate(first_paid=Subquery(first[:1]))
    return _by_day(users, "first_paid", since, until)


def history_from():
    return (
        BillingSettings.objects.filter(pk=1)
        .values_list("subscription_history_from", flat=True)
        .first()
    )


def percent_change(current, previous):
    if current is None or not previous:
        return None
    return round((current - previous) * 100 / previous, 2)


def _total(counts, days, known):
    if not all(known(day) for day in days):
        return None
    return sum(counts.get(day, 0) for day in days)


def growth(range_key):
    period = period_for(range_key)
    previous = period.previous()
    history = history_from()

    def known(day):
        """Whether the paying figure of `day` is whole."""
        return history is None or midnight(day) >= history

    registered = registered_by_day(previous.start, period.end)
    paying = first_paid_by_day(previous.start, period.end)

    series = [
        {
            "date": day,
            "new_registered_users": registered.get(day, 0),
            "new_paying_users": paying.get(day, 0) if known(day) else None,
        }
        for day in period.dates()
    ]

    def totals(counts, known_day):
        current = _total(counts, period.dates(), known_day)
        before = _total(counts, previous.dates(), known_day)
        return {
            "current": current,
            "previous": before,
            "percent_change": percent_change(current, before),
        }

    return {
        "range": range_key,
        "start_date": period.start,
        "end_date": period.end,
        "days": period.days,
        "previous_start_date": previous.start,
        "previous_end_date": previous.end,
        "paying_history_from": history,
        "series": series,
        "totals": {
            "new_registered_users": totals(registered, lambda day: True),
            "new_paying_users": totals(paying, known),
        },
    }
