"""Feature adoption analytics for the super admin (owner GO 2026-12-16; plan
docs/evidence/feature-adoption/PLAN.md, rulings 1A 2B 3B 4B 5B 6B 7A, Q8 A).

GET beta-chart/feature-adoption/ (billing.views). Over a window of UTC
days, all teachers (school admins, super admins and students left out),
optionally narrowed to a CURRENT plan:

- Card 1: of the active teachers, the share who used an AI feature.
- Card 2: AI actions (charges), every teacher's, automatic ones included.
- Card 3: the feature used by the most active teachers.
- Card 4: distinct AI features per active teacher who used one.
- The donut: credit shares by group in the window, every teacher's.
- One bar per AI feature: active eligible teachers who used it.

Active (2C, 3B): access at the end of the window AND, in the window, a
sign-in (last_login, users.SignInDay) or any use of the app
(users.UserActivity). A window that starts before the first UserActivity
row falls back to access alone. Access and plan at the end of the window
(4B, 5B): the current state for a window ending today; for a past end date,
individual plans and trials rebuilt from paid_since / ended_at and trial
dates, school licenses from the current allocation. A BETA plan is never
access. Plan-gated features (access_control.AI_FEATURE_GATING_MAP) count
only teachers whose plan includes the gate.

Every number is a database aggregate or a set built from a fixed number of
queries, whatever the number of teachers.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from datetime import timezone as dt_timezone

from django.db.models import (
    Case,
    Count,
    Min,
    OuterRef,
    Q,
    Subquery,
    Sum,
    TextField,
    UUIDField,
    Value,
    When,
)
from django.db.models.functions import Cast, Coalesce, Concat, Trunc
from django.utils import timezone

from users import user_list
from users.models import CustomUser, SignInDay, UserActivity, UserTypes

from .access_control import AI_FEATURE_GATING_MAP
from .credit_units import AVERAGE_PLACES, display_credits
from .models import (
    BillingSettings,
    CreditUsageLog,
    CreditWallet,
    PlanCategory,
    PlanFeature,
    PlanFeatureInclusion,
    PlanTier,
    UserSubscription,
)

#: The teacher-billed AI features and their display names, approved by the
#: owner verbatim (2026-12-16, 1A). The key is the stored
#: CreditUsageLog.feature value. Order: the plan's.
AI_FEATURES = {
    "Grading Assignment": "Grading",
    "Answer Extraction": "Reading student answers",
    "Assignment Extraction": "Assignment upload",
    "Assignment Generation": "AI assignment creation",
    "Lesson Generation": "AI lesson creation",
    "Formatted Grade": "Student feedback",
    "Student Summary": "Student summaries",
    "Teacher Custom AI Prompt": "Ask AI",
    "Weekly Course Summary": "Weekly course summary",
}
#: feature= values in application code that are not a teacher's AI feature
#: (billed to an admin or a student). The feature list guard
#: (billing.tests.test_feature_adoption) fails on a value in neither list.
NOT_AI_FEATURES = (
    "Superadmin Custom AI Prompt",
    "Schooladmin Custom AI Prompt",
    "Weekly School Admin Summary",
    "Student Custom AI Prompt",
)

#: The donut's groups, as feature-usage-mix has them. "Other" is every AI
#: feature in none.
GROUPS = {
    "grading": ("Grading Assignment",),
    "creation": ("Assignment Extraction", "Assignment Generation", "Lesson Generation"),
    "feedback": ("Formatted Grade", "Student Summary"),
}

#: The plan filter's values (6A): the teacher's current plan.
PLAN_VALUES = ("trial", "standard", "pro", "power", "custom", "license")
PAID_TIERS = {
    PlanTier.STANDARD: "standard",
    PlanTier.PRO: "pro",
    PlanTier.POWER: "power",
    PlanTier.CUSTOM: "custom",
}
DEFAULT_DAYS = 60

ACTIVE_EXACT = "sign_in_or_activity"
ACTIVE_ACCESS_ONLY = "access_only"
PLAN_CURRENT = "current"
PLAN_REBUILT = "rebuilt"
PLAN_BEFORE_HISTORY = "rebuilt_before_history"


def today():
    return timezone.now().astimezone(dt_timezone.utc).date()


@dataclass(frozen=True)
class Window:
    start: date
    end: date

    @property
    def since(self) -> datetime:
        return datetime.combine(self.start, time.min, tzinfo=dt_timezone.utc)

    @property
    def until(self) -> datetime:
        """The end of the window: the start of the day after it."""
        return datetime.combine(
            self.end + timedelta(days=1), time.min, tzinfo=dt_timezone.utc
        )

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1


def window_for(start=None, end=None, now_day=None) -> Window:
    """The window the query asks for. Neither date: the 60 days ending
    today. One date: the other 60 days away from it (not past today)."""
    now_day = now_day or today()
    span = timedelta(days=DEFAULT_DAYS - 1)
    if start is None and end is None:
        end = now_day
    if start is None:
        start = end - span
    if end is None:
        end = min(start + span, now_day)
    return Window(start, end)


def percent(part, whole):
    """part / whole as a percentage to 2 places; None with nothing to divide
    by ("no teachers" is not "0%")."""
    return round(part * 100 / whole, 2) if whole else None


# ---------------------------------------------------------------------------
# Teachers: current plan, access at the end of the window
# ---------------------------------------------------------------------------


def _current_teachers():
    """One row per teacher: the current plan (the user list's own lookup,
    users.user_list: license > individual), whether the active individual
    subscription is a trial and when it ends, and last_login."""
    active = UserSubscription.objects.filter(
        user=OuterRef("pk"), is_active=True
    ).order_by("pk")
    teachers = user_list.ensure(
        CustomUser.objects.filter(user_type=UserTypes.TEACHER),
        "current_plan_id",
        "plan_tier",
        "plan_category",
        annotate=True,
    ).annotate(
        on_trial=Subquery(active.values("is_trial")[:1]),
        trial_end=Subquery(active.values("trial_end")[:1]),
    )
    return list(
        teachers.values(
            "pk",
            "last_login",
            "current_plan_id",
            "plan_tier",
            "plan_category",
            "on_trial",
            "trial_end",
        )
    )


def current_plan_value(row):
    """The plan filter's value for a teacher's current plan, or None."""
    if row["current_plan_id"] is None:
        return None
    if row["plan_category"] == PlanCategory.LICENSE:
        return "license"
    if row["on_trial"] or row["plan_tier"] == PlanTier.TRIAL:
        return "trial"
    return PAID_TIERS.get(row["plan_tier"])


def _current_access(row, now):
    """The plan id that gives the teacher access now, or None."""
    plan = current_plan_value(row)
    if plan is None:
        return None  # no plan, or BETA (5B)
    if plan == "trial" and row["trial_end"] is not None and row["trial_end"] < now:
        return None
    return row["current_plan_id"]


def _rebuilt_access(rows, moment):
    """{teacher id: plan id} at `moment` for a past end date (4B): a paid
    individual plan running then (paid_since / ended_at), else a trial
    running then; a school license from the current allocation."""
    ended_after = Q(ended_at__isnull=True) | Q(ended_at__gte=moment)
    paid = Q(paid_since__isnull=False, paid_since__lt=moment)
    trial = Q(
        is_trial=True,
        billing_cycle_start__lt=moment,
        trial_end__gte=moment,
    )
    spans = (
        UserSubscription.objects.filter(
            user__user_type=UserTypes.TEACHER,
            plan__category=PlanCategory.INDIVIDUAL,
        )
        .exclude(plan__tier=PlanTier.BETA)
        .filter(ended_after & (paid | trial))
        .order_by("user_id", "-paid_since")
        .values("user_id", "plan_id", "paid_since")
    )
    found = {}
    for span in spans:
        held = found.get(span["user_id"])
        if held is None or (held[1] is None and span["paid_since"] is not None):
            found[span["user_id"]] = (span["plan_id"], span["paid_since"])
    access = {user_id: plan_id for user_id, (plan_id, _) in found.items()}
    for row in rows:
        if row["plan_category"] == PlanCategory.LICENSE:
            access[row["pk"]] = row["current_plan_id"]
    return access


# ---------------------------------------------------------------------------
# Who was active
# ---------------------------------------------------------------------------


def _first_day(queryset, field):
    first = queryset.aggregate(first=Min(field))["first"]
    if isinstance(first, datetime):
        return first.astimezone(dt_timezone.utc).date()
    return first


def _signed_in_or_used(window, teacher_ids):
    """Teachers with a sign-in or any use of the app in the window."""
    used = set(
        UserActivity.objects.filter(
            user__user_type=UserTypes.TEACHER,
            timestamp__gte=window.since,
            timestamp__lt=window.until,
        )
        .values_list("user_id", flat=True)
        .distinct()
    )
    days = set(
        SignInDay.objects.filter(day__gte=window.start, day__lte=window.end)
        .values_list("user_id", flat=True)
        .distinct()
    )
    return (used | days) & teacher_ids


# ---------------------------------------------------------------------------
# Usage
# ---------------------------------------------------------------------------


def billed_user():
    """The user a usage row billed: its user_id, or its wallet's owner for
    rows written before that column existed."""
    return Coalesce(
        "user_id",
        Subquery(
            CreditWallet.objects.filter(pk=OuterRef("wallet_id")).values("user_id")[:1]
        ),
        output_field=UUIDField(),
    )


def charge_key():
    """One key per charge (an AI action). A charge that drained two credit
    buckets wrote two rows with the same wallet, task and moment: one key.
    A row with no task is a charge of its own."""
    return Case(
        When(task_id__isnull=True, then=Cast("id", TextField())),
        default=Concat(
            Cast("wallet_id", TextField()),
            Value("|"),
            "task_id",
            Value("|"),
            Cast(Trunc("created_at", "second"), TextField()),
            output_field=TextField(),
        ),
        output_field=TextField(),
    )


def _usage(window):
    """{(teacher id, feature): (charges, credits)} in the window: AI
    features only, refunded rows left out, one action per `charge_key`."""
    billed = billed_user()
    charge = charge_key()
    rows = (
        CreditUsageLog.objects.filter(
            is_refunded=False,
            feature__in=list(AI_FEATURES),
            created_at__gte=window.since,
            created_at__lt=window.until,
        )
        .annotate(billed=billed)
        .filter(
            billed__in=CustomUser.objects.filter(user_type=UserTypes.TEACHER).values(
                "pk"
            )
        )
        .values("billed", "feature")
        .annotate(charges=Count(charge, distinct=True), credits=Sum("amount"))
        .order_by()
    )
    return {
        (row["billed"], row["feature"]): (row["charges"], row["credits"] or 0)
        for row in rows
    }


def _plans_with_gate():
    """{gated feature: set of plan ids that include it, or None for every
    plan}: access_control._plan_includes_gating_feature's rule, read once."""
    keys = {feature: str(key) for feature, key in AI_FEATURE_GATING_MAP.items()}
    gates = dict(
        PlanFeature.objects.filter(pk__in=keys.values()).values_list(
            "pk", "is_gating_feature"
        )
    )
    included: dict = {}
    for feature_id, plan_id in PlanFeatureInclusion.objects.filter(
        feature_id__in=keys.values(), included=True
    ).values_list("feature_id", "plan_id"):
        included.setdefault(feature_id, set()).add(plan_id)
    plans = {}
    for feature, key in keys.items():
        if key not in gates:
            plans[feature] = set()  # no catalogue row: denied (as the gate)
        elif not gates[key]:
            plans[feature] = None  # display only: never a gate
        else:
            plans[feature] = included.get(key, set())
    return plans


# ---------------------------------------------------------------------------
# The response
# ---------------------------------------------------------------------------


def _label(feature):
    return {"feature": feature, "label": AI_FEATURES[feature]}


def adoption(window, plan=None, now=None):
    """The whole response body (billing.serializers
    FeatureAdoptionResponseSerializer)."""
    now = now or timezone.now()
    rows = _current_teachers()
    if plan is not None:
        rows = [row for row in rows if current_plan_value(row) == plan]
    teacher_ids = {row["pk"] for row in rows}

    # Access and plan at the end of the window (4B).
    if window.end >= now.astimezone(dt_timezone.utc).date():
        basis_plan = PLAN_CURRENT
        access = {
            row["pk"]: plan_id
            for row in rows
            if (plan_id := _current_access(row, now)) is not None
        }
    else:
        history = (
            BillingSettings.objects.filter(pk=1)
            .values_list("subscription_history_from", flat=True)
            .first()
        )
        basis_plan = (
            PLAN_REBUILT
            if history is not None and window.until >= history
            else PLAN_BEFORE_HISTORY
        )
        access = {
            teacher: plan_id
            for teacher, plan_id in _rebuilt_access(rows, window.until).items()
            if teacher in teacher_ids
        }

    # Active (2C, 3B).
    activity_from = _first_day(UserActivity.objects.all(), "timestamp")
    sign_in_days_from = _first_day(SignInDay.objects.all(), "day")
    if activity_from is not None and window.start >= activity_from:
        basis_active = ACTIVE_EXACT
        seen = _signed_in_or_used(window, teacher_ids)
        seen |= {
            row["pk"]
            for row in rows
            if row["last_login"] is not None
            and window.since <= row["last_login"] < window.until
        }
        active = {teacher for teacher in access if teacher in seen}
    else:
        basis_active = ACTIVE_ACCESS_ONLY
        active = set(access)

    # Usage by every teacher in the set (Card 2, the donut, bar actions).
    usage = {
        key: value for key, value in _usage(window).items() if key[0] in teacher_ids
    }
    users_of = {feature: set() for feature in AI_FEATURES}
    features_of: dict = {}
    for (teacher, feature), _ in usage.items():
        users_of[feature].add(teacher)
        features_of.setdefault(teacher, set()).add(feature)

    # Cards (2B: 1, 3 and 4 over active teachers).
    active_users = {teacher for teacher in active if teacher in features_of}
    by_active = {feature: len(users & active) for feature, users in users_of.items()}
    ranked = sorted(
        (feature for feature in AI_FEATURES if by_active[feature]),
        key=lambda feature: (-by_active[feature], feature),
    )
    top = ranked[0] if ranked else None
    cards = {
        "ai_usage_rate": {
            "percent": percent(len(active_users), len(active)),
            "teachers_using_ai": len(active_users),
            "active_teachers": len(active),
        },
        "ai_actions": {"total": sum(charges for charges, _ in usage.values())},
        "top_feature": {
            "feature": top,
            "label": AI_FEATURES[top] if top else None,
            "teachers": by_active[top] if top else 0,
            "tied_with": (
                [
                    _label(feature)
                    for feature in ranked[1:]
                    if by_active[feature] == by_active[top]
                ]
                if top
                else []
            ),
        },
        "avg_features_per_teacher": {
            "average": (
                round(
                    sum(len(features_of[t]) for t in active_users) / len(active_users),
                    2,
                )
                if active_users
                else None
            ),
            "teachers_using_ai": len(active_users),
        },
    }

    # The donut: credit shares and per-action averages by group.
    totals = {group: [0, 0] for group in (*GROUPS, "other")}
    grouped = {feature: g for g, features in GROUPS.items() for feature in features}
    for (_, feature), (charges, credits) in usage.items():
        group = grouped.get(feature, "other")
        totals[group][0] += credits
        totals[group][1] += charges
    spent = sum(credits for credits, _ in totals.values())
    feature_mix: dict[str, float | str] = {}
    for group, (credits, _charges) in totals.items():
        feature_mix[f"{group}_percent"] = (
            round(credits * 100 / spent, 2) if spent else 0.0
        )
    for group, (credits, charges) in totals.items():
        feature_mix[f"avg_credits_{group}"] = display_credits(
            credits / (charges or 1), AVERAGE_PLACES
        )
    feature_mix["primary_driver"] = (
        "GRADING" if totals["grading"][0] > totals["creation"][0] else "CREATION"
    )

    # One bar per AI feature (5A: the plan at the end of the window).
    gated = _plans_with_gate()
    bars = []
    for feature, label in AI_FEATURES.items():
        plans = gated.get(feature)
        eligible = (
            active
            if plans is None
            else {teacher for teacher in active if access[teacher] in plans}
        )
        used = users_of[feature] & eligible
        bars.append(
            {
                "feature": feature,
                "label": label,
                "plan_gated": feature in AI_FEATURE_GATING_MAP,
                "teachers_used": len(used),
                "eligible_teachers": len(eligible),
                "percent": percent(len(used), len(eligible)),
                "actions": sum(
                    charges for (_, f), (charges, _) in usage.items() if f == feature
                ),
            }
        )
    bars.sort(
        key=lambda bar: (
            bar["percent"] is None,
            -(bar["percent"] or 0),
            bar["feature"],
        )
    )

    return {
        "window": {
            "start_date": window.start,
            "end_date": window.end,
            "days": window.days,
        },
        "filters": {"plan": plan},
        "basis": {
            "active": basis_active,
            "plan": basis_plan,
            "activity_from": activity_from,
            "sign_in_days_from": sign_in_days_from,
        },
        "active_teachers": len(active),
        "cards": cards,
        "feature_mix": feature_mix,
        "feature_adoption": bars,
    }
