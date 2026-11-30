"""D/F2 S3: lesson search (FR-D-10, Q8 B; plan §7.1).

`search_lessons` starts from `lessons.access` (the tenant filter) and only
then applies the text, tag, status and date filters, so a search can never
rank a row the caller may not read (P0 row 12). Text search is Postgres
full text over the stored `search_vector` (`websearch` syntax, which takes
any user input without a syntax error; the `simple` config), plus a title
substring match for partial words. No extension is needed (Q8 B, not C).
"""

from django.contrib.postgres.search import SearchQuery, SearchRank
from django.db.models import F, FloatField, Q, Value
from django.db.models.functions import Coalesce, Substr

from . import access

#: How much of a lesson's text is read to cut an excerpt (bounded reads).
TEXT_HEAD_CHARS = 20_000


def text_filter(lessons, query):
    """(lessons matching `query`, True) with a `rank`, or (lessons, False)
    when there is no query."""
    query = (query or "").strip()
    if not query:
        return lessons, False
    terms = SearchQuery(query, search_type="websearch", config="simple")
    matched = lessons.filter(Q(search_vector=terms) | Q(title__icontains=query))
    return (
        matched.annotate(
            rank=Coalesce(
                SearchRank(F("search_vector"), terms),
                Value(0.0),
                output_field=FloatField(),
            )
        ),
        True,
    )


def search_lessons(
    user,
    *,
    q=None,
    tag_ids=(),
    status=None,
    edited_from=None,
    edited_to=None,
    scope="all",
    department_id=None,
):
    """The lessons `user` may read that match every given filter, best
    first (or most recently edited first without `q`)."""
    if department_id:
        department = access.member_department(user, department_id)
        lessons = access.department_lessons(user, department)
    elif scope == "mine":
        lessons = access.own_lessons(user)
    else:
        lessons = access.readable_lessons(user)
    for tag_id in tag_ids:
        lessons = lessons.filter(tag_links__tag_id=tag_id)
    if status:
        lessons = lessons.filter(status=status)
    if edited_from:
        lessons = lessons.filter(last_edited_at__date__gte=edited_from)
    if edited_to:
        lessons = lessons.filter(last_edited_at__date__lte=edited_to)
    lessons, ranked = text_filter(lessons, q)
    order = ("-rank", "-last_edited_at", "id") if ranked else ("-last_edited_at", "id")
    return (
        lessons.select_related("department")
        .defer("content", "content_text", "search_vector")
        .annotate(text_head=Substr("content_text", 1, TEXT_HEAD_CHARS))
        .order_by(*order)
    )
