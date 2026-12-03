"""A typed create that repeats an existing assignment is refused (owner
ruling 2026-12-03, bug 2).

The database's unique_assignment_per_course constraint (course, title,
raw_input_hash) already forbids the row; a second create-async or create
with the same course, title and text used to reach it as an IntegrityError
and answer the generic 500. Now the views check first, before anything is
saved, processed or charged, and a request that races past the check meets
the constraint inside a savepoint and gets the same coded 409. A missing
title is never a duplicate: the constraint treats NULLs as distinct.
"""

from django.db import IntegrityError, transaction

from .exceptions import AssignmentAlreadyExistsError
from .models import Assignment

CONSTRAINT = "unique_assignment_per_course"


def already_exists(assignment) -> bool:
    if assignment.title is None:
        return False
    return Assignment.objects.filter(
        course=assignment.course,
        title=assignment.title,
        raw_input_hash=assignment.raw_input_hash,
    ).exists()


def _is_this_constraint(error: IntegrityError) -> bool:
    diag = getattr(error.__cause__, "diag", None)
    return getattr(diag, "constraint_name", None) == CONSTRAINT


def save_new_assignment(assignment) -> None:
    """Save a new typed assignment, or raise AssignmentAlreadyExistsError."""
    if already_exists(assignment):
        raise AssignmentAlreadyExistsError()
    try:
        with transaction.atomic():
            assignment.save()
    except IntegrityError as error:
        if _is_this_constraint(error):
            raise AssignmentAlreadyExistsError() from error
        raise
