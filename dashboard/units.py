"""The Unit dimension of the teacher dashboards (remove course Topics, owner
2026-12-16, rulings 2A and 1A; FR-C-07).

A course topic used to file an assignment under one unit. Units are now the
assignment's Unit tags (`tags.TagType.UNIT`), and an assignment may carry
several: its work counts once toward each. Unit tags have no per-viewer
hiding (`tags.services.visible_to` hides department LESSON tags only), so
these figures show nothing the course's assignment list does not. While tags
are off, assignment lists show no tags, and neither do these figures.
"""

from django.contrib.postgres.expressions import ArraySubquery
from django.db.models import CharField, Count, F, OuterRef, UUIDField, Value

from tags.assignment_field import tags_enabled
from tags.models import AssignmentTag, TagType

UNIT_LINK = "assignment__tag_links__tag"

#: Where `unit_names_annotation` puts a submission's assignment's Unit names.
UNIT_NAMES = "assignment_unit_names"


def grade_by_unit(graded_submissions, average):
    """`average` of `graded_submissions` per Unit tag, by tag name, then one
    row for the work in no unit (a null id and name), when there is any.

    One query, as the topic grouping it replaces was: the per-tag grouping
    UNION ALL the rest. The filter and the grouping share one join, so a
    submission counts once in each of its assignment's Unit tags, and never
    twice in one (one link per assignment and tag). While tags are off, all
    the work is in the null row.
    """
    no_unit = {
        "uid": Value(None, output_field=UUIDField()),
        "uname": Value(None, output_field=CharField()),
        "uorder": Value(None, output_field=CharField()),
    }
    rest = graded_submissions
    query = None
    if tags_enabled():
        unit = {f"{UNIT_LINK}__tag_type": TagType.UNIT}
        query = (
            graded_submissions.filter(**unit)
            .values(
                uid=F(f"{UNIT_LINK}__id"),
                uname=F(f"{UNIT_LINK}__name"),
                uorder=F(f"{UNIT_LINK}__normalized_name"),
            )
            .annotate(avg_score=average, rows=Count("pk"))
            .order_by()
        )
        rest = graded_submissions.exclude(**unit)
    rest = (
        rest.annotate(**no_unit)
        .values(*no_unit)
        .annotate(avg_score=average, rows=Count("pk"))
        .order_by()
    )
    query = rest if query is None else query.union(rest, all=True)
    rows = [row for row in query if row["rows"]]
    rows.sort(
        key=lambda row: (row["uid"] is None, row["uorder"] or "", str(row["uid"]))
    )
    return [
        {
            "unit_tag_id": row["uid"],
            "unit_tag_name": row["uname"],
            "avg_score": row["avg_score"],
        }
        for row in rows
    ]


def unit_tags_of(assignment):
    """The assignment's Unit tags by name, as `[{id, name}]` (one query)."""
    if not tags_enabled():
        return []
    links = (
        AssignmentTag.objects.filter(assignment=assignment, tag__tag_type=TagType.UNIT)
        .order_by("tag__normalized_name", "tag_id")
        .values_list("tag_id", "tag__name")
    )
    return [{"id": tag_id, "name": name} for tag_id, name in links]


def unit_names_annotation():
    """For a submission queryset: its assignment's Unit tag names, by name,
    as `UNIT_NAMES` (a subquery in the same query, no extra round trip).
    None while tags are off (`unit_names` then finds none)."""
    if not tags_enabled():
        return None
    return {
        UNIT_NAMES: ArraySubquery(
            AssignmentTag.objects.filter(
                assignment_id=OuterRef("assignment_id"), tag__tag_type=TagType.UNIT
            )
            .order_by("tag__normalized_name", "tag_id")
            .values("tag__name")
        )
    }


def unit_names(submission):
    """The names `unit_names_annotation` loaded for this submission."""
    return list(getattr(submission, UNIT_NAMES, None) or ())
