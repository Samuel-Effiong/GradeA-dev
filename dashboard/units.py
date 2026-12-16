"""The Unit dimension of the teacher dashboards (remove course Topics, owner
2026-12-16, rulings 2A and 1A; FR-C-07).

A course topic used to file an assignment under one unit. Units are now the
assignment's Unit tags (`tags.TagType.UNIT`), and an assignment may carry
several: its work counts once toward each. Unit tags have no per-viewer
hiding (`tags.services.visible_to` hides department LESSON tags only), so
these figures show nothing the course's assignment list does not. While tags
are off, assignment lists show no tags, and neither do these figures.
"""

from django.db.models import Count, Prefetch

from tags.assignment_field import tags_enabled
from tags.models import AssignmentTag, TagType

UNIT_LINK = "assignment__tag_links__tag"

#: Where `unit_links_prefetch` puts an assignment's Unit links.
UNIT_LINKS = "unit_links"


def grade_by_unit(graded_submissions, average):
    """`average` of `graded_submissions` per Unit tag, by tag name, then one
    row for the work in no unit (a null id and name), when there is any.

    Two queries, whatever the number of tags. The filter and the grouping
    share one join, so a submission counts once in each of its assignment's
    Unit tags, and never twice in one (one link per assignment and tag).
    """
    rows = []
    untagged = graded_submissions
    if tags_enabled():
        unit = {f"{UNIT_LINK}__tag_type": TagType.UNIT}
        grouped = (
            graded_submissions.filter(**unit)
            .values(f"{UNIT_LINK}__id", f"{UNIT_LINK}__name")
            .annotate(avg_score=average)
            .order_by(f"{UNIT_LINK}__normalized_name", f"{UNIT_LINK}__id")
        )
        rows = [
            {
                "unit_tag_id": row[f"{UNIT_LINK}__id"],
                "unit_tag_name": row[f"{UNIT_LINK}__name"],
                "avg_score": row["avg_score"],
            }
            for row in grouped
        ]
        untagged = graded_submissions.exclude(**unit)
    rest = untagged.order_by().aggregate(avg_score=average, rows=Count("pk"))
    if rest["rows"]:
        rows.append(
            {"unit_tag_id": None, "unit_tag_name": None, "avg_score": rest["avg_score"]}
        )
    return rows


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


def unit_links_prefetch():
    """For a submission queryset that select_related its assignment: each
    assignment's Unit links (with their tags) in `UNIT_LINKS`, one query for
    the lot. None while tags are off (`unit_names` then finds none)."""
    if not tags_enabled():
        return None
    return Prefetch(
        "assignment__tag_links",
        queryset=AssignmentTag.objects.filter(tag__tag_type=TagType.UNIT)
        .select_related("tag")
        .order_by("tag__normalized_name", "tag_id"),
        to_attr=UNIT_LINKS,
    )


def unit_names(assignment):
    """The names `unit_links_prefetch` loaded for this assignment."""
    return [link.tag.name for link in getattr(assignment, UNIT_LINKS, ())]
