"""D/F2: library search (FR-F-13, plan §7.2).

The lesson search (`lessons.search.text_filter`) on the entry's own fields.
The caller passes a department `library.access` already let them see, so the
tenant filter comes before any other. An entry has no stored vector: a
department holds a limited number of entries (Q18), so the vector is built
per query from the title, the instructions, the source text and the question
texts. Each is cut first, since Postgres refuses a vector over 1 MB.
"""

from django.contrib.postgres.search import SearchVector
from django.db.models import F, Func, TextField, Value
from django.db.models.functions import Cast, Left

from lessons.search import text_filter
from tags import services as tag_services
from tags.models import Tag

from .models import LibraryEntry

#: How much of each text field is searched.
SEARCHED_CHARS = 50_000


def _vector():
    question_texts = Cast(
        Func(
            F("questions"),
            Cast(Value("$[*].question_text"), _JsonPath()),
            function="jsonb_path_query_array",
            output_field=TextField(),
        ),
        TextField(),
    )
    return SearchVector("title", weight="A", config="simple") + SearchVector(
        Left("instructions", SEARCHED_CHARS),
        Left("raw_input", SEARCHED_CHARS),
        Left(question_texts, SEARCHED_CHARS),
        weight="B",
        config="simple",
    )


class _JsonPath(TextField):
    def db_type(self, connection):
        return "jsonpath"

    def cast_db_type(self, connection):
        return "jsonpath"


def search_entries(
    department, *, viewer=None, q=None, tag_ids=(), edited_from=None, edited_to=None
):
    """The department's entries that match every given filter, best first
    (or most recently edited first without `q`). Only the department's own
    tags match, and (C3 §3.1) only tags `viewer` may see: a hidden LESSON tag
    matches nothing, so its count is never revealed."""
    entries = LibraryEntry.objects.filter(department_id=department.pk)
    if tag_ids:
        visible = set(
            tag_services.visible_to(
                Tag.objects.filter(pk__in=list(tag_ids)), viewer
            ).values_list("pk", flat=True)
        )
        if set(tag_ids) - visible:
            return entries.none()
    for tag_id in tag_ids:
        entries = entries.filter(
            tag_links__tag_id=tag_id, tag_links__tag__department_id=department.pk
        )
    if edited_from:
        entries = entries.filter(last_edited_at__date__gte=edited_from)
    if edited_to:
        entries = entries.filter(last_edited_at__date__lte=edited_to)
    entries, ranked = text_filter(entries, q, vector=_vector())
    order = ("-rank", "-last_edited_at", "id") if ranked else ("-last_edited_at", "id")
    return entries.order_by(*order)
