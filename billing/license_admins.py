"""Who may act as a license's school admin (D8, owner 2026-11-30, option A).

Every active SCHOOL_ADMIN of the license's school, plus the license's named
admin_user. Before this, the overage purchase and the credit request answer
and lists keyed on `license.admin_user_id == user.id`, so a second admin of
the same school could see the license (LicensePermission already scopes by
school) but was refused when buying overage and saw no credit requests.

Unchanged on purpose: only the named admin_user gets the analytics
allocation. The new-request email (W1) goes to every active school admin of
the school as well as the named admin_user, once each (owner 2026-11-30).
"""

from django.db.models import Q

from users.models import UserTypes


def _is_school_admin(user) -> bool:
    return bool(
        user is not None
        and getattr(user, "is_authenticated", False)
        and user.is_active
        and user.user_type == UserTypes.SCHOOL_ADMIN
        and user.school_id
    )


def is_license_admin(license_sub, user) -> bool:
    """May `user` buy overage and answer credit requests for `license_sub`?"""
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if license_sub.admin_user_id == user.id:
        return True
    return _is_school_admin(user) and license_sub.school_id == user.school_id


def licenses_managed_by_q(user, prefix="") -> Q:
    """A Q over LicenseSubscription (or, with `prefix`, a relation to one)
    selecting the licenses `user` may act on as school admin."""
    q = Q(**{f"{prefix}admin_user": user})
    if _is_school_admin(user):
        q |= Q(**{f"{prefix}school_id": user.school_id})
    return q


def license_admin_emails(license_sub) -> list:
    """Who is told about a new credit request (W1, owner 2026-11-30): the
    named admin_user, then every active SCHOOL_ADMIN of the license's school,
    one address each (case-insensitive), in a stable order."""
    from users.models import CustomUser

    candidates = []
    if license_sub.admin_user_id and license_sub.admin_user.email:
        candidates.append(license_sub.admin_user.email)
    candidates.extend(
        CustomUser.objects.filter(
            school_id=license_sub.school_id,
            user_type=UserTypes.SCHOOL_ADMIN,
            is_active=True,
        )
        .exclude(email="")
        .order_by("date_joined", "pk")
        .values_list("email", flat=True)
    )
    seen, emails = set(), []
    for email in candidates:
        if email.lower() not in seen:
            seen.add(email.lower())
            emails.append(email)
    return emails
