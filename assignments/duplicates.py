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

from contextlib import contextmanager

from django.db import IntegrityError, transaction

from .exceptions import AssignmentAlreadyExistsError
from .models import Assignment

CONSTRAINT = "unique_assignment_per_course"


def clean_title(title):
    """The title as Assignment's pre_save hook stores it."""
    from .services import _strip_html_from_title

    return _strip_html_from_title(title) if title else title


def already_exists(assignment) -> bool:
    if assignment.title is None:
        return False
    return Assignment.objects.filter(
        course=assignment.course,
        title=clean_title(assignment.title),
        raw_input_hash=assignment.raw_input_hash,
    ).exists()


def constraint_of(error: IntegrityError):
    """The name of the database constraint `error` broke, or None."""
    diag = getattr(error.__cause__, "diag", None)
    return getattr(diag, "constraint_name", None)


@contextmanager
def duplicate_refused(*, when=True):
    """Around a new assignment's save: breaking CONSTRAINT is the coded
    refusal. `when` False leaves the error as it is."""
    try:
        yield
    except IntegrityError as error:
        if when and constraint_of(error) == CONSTRAINT:
            raise AssignmentAlreadyExistsError() from error
        raise


def save_new_assignment(assignment) -> None:
    """Save a new typed assignment, or raise AssignmentAlreadyExistsError."""
    if already_exists(assignment):
        raise AssignmentAlreadyExistsError()
    with duplicate_refused(), transaction.atomic():
        assignment.save()
