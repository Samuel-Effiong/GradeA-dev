"""D/F2 S7: who may reach the shared library, decided here alone (plan §9).

Membership and liveness come from `departments.access` (this module never
reads the departments models). A caller who cannot see the department, an
entry of another department, a malformed id and a missing entry all get the
same 404, so an answer never says that something exists.

Rights (owner Q7 A, Q11 B, Q12 A):
- live members read and copy out (a restricted member too, FR-F-07);
- members who may edit (`can_member_edit(..., "library")`) add by copy-in
  (their own course assignments; owner 2026-12-18), edit, and remove the
  entries they added;
- the school admin of the school reads and removes; adds only while the
  department's `library_admin_may_author` is on (data, BE-F-08, D-09);
  never edits, never copies out (an admin has no courses).
"""

import uuid

from django.http import Http404

from departments import access as dept_access

from .models import LibraryEntry

#: Django's wording; H-296 rewords it for the client.
DEPARTMENT_NOT_FOUND = "No Department matches the given query."
NOT_FOUND = "No LibraryEntry matches the given query."


def _uuid(value):
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def member_department(user, department_id):
    """The department, if `user` is a live member of it; else the 404."""
    pk = _uuid(department_id)
    department = None
    if pk is not None and dept_access.admin_school_id(user) is None:
        department = dept_access.visible_departments(user).filter(pk=pk).first()
    if department is None:
        raise Http404(DEPARTMENT_NOT_FOUND)
    return department


def admin_department(user, department_id):
    """The department, if `user` is the admin of its school; else the 404."""
    pk = _uuid(department_id)
    department = dept_access.admin_department(user, pk) if pk else None
    if department is None:
        raise Http404(DEPARTMENT_NOT_FOUND)
    return department


def entry_in(department, entry_id):
    """The entry of `department`, or the 404."""
    pk = _uuid(entry_id)
    entry = (
        LibraryEntry.objects.filter(department_id=department.pk, pk=pk).first()
        if pk
        else None
    )
    if entry is None:
        raise Http404(NOT_FOUND)
    return entry


def copyable_entries(user):
    """Every entry `user` may copy out: those of their live departments."""
    return LibraryEntry.objects.filter(
        department_id__in=dept_access.member_department_ids(user)
    )


def member_may_edit(user, department, *, lock=False):
    return dept_access.can_member_edit(user, department, "library", lock=lock)


def is_live_member(user, department):
    """Still a live member (for a write that lost the edit check)."""
    live = dept_access.live_memberships(user)
    return live.filter(department_id=department.pk).exists()


def can_author_library(user, department):
    """May the school admin add to this department's library? Data on the
    department, off by default; never a code change to turn on."""
    return (
        dept_access.admin_school_id(user) == department.school_id
        and department.library_admin_may_author
    )
