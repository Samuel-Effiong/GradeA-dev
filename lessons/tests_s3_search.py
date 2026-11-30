"""D/F2 S3: lesson search and the retrieval interface (plan STEP0 §7).

Search (FR-D-10, Q8 B): GET /lessons/search filters by title or lesson text,
tags, status, last-edited dates and scope (mine, or one department), over
the lessons the caller may read: the tenant filter is applied before any
text or tag filter, so a search never ranks a row the caller may not read
(P0 row 12). Text search is Postgres full text over the stored
`search_vector` (title weighted above the text, `websearch` syntax, the
`simple` config), plus a title substring match; excerpts are plain text.

Retrieval (BE-D-05, FR-D-05, D-02): `lessons.retrieval.retrieve(scope, ...)`
returns bounded snippets, never whole lessons, for an explicit scope built
by the caller (TeacherScope, DepartmentScope); membership is re-checked at
call time. A `Corpus` protocol lets a second corpus plug in. An AST guard
fails if any module joins `content_text` across rows (QA-CMP-05).
"""

import ast
import datetime
import importlib
from pathlib import Path

from django.conf import settings
from django.contrib.postgres.search import SearchQuery
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from departments.tests_factories import (
    add_member,
    make_department,
    make_school_with_license,
)
from tags._c1_test_fixtures import World, data
from tags.models import TagType

models = importlib.import_module("lessons.models")
service = importlib.import_module("lessons.service")
tag_services = importlib.import_module("tags.services")
retrieval = importlib.import_module("lessons.retrieval")

NOT_FOUND = "We couldn't find that item. It may have been deleted."
all_on = override_settings(
    LESSONS_ENABLED=True, DEPARTMENTS_ENABLED=True, TAGS_ENABLED=True
)


def doc(*paragraphs):
    return {
        "type": "doc",
        "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": text}]}
            for text in paragraphs
        ],
    }


def words(text):
    """A query in the stored vector's config (`simple`, no stemming)."""
    return SearchQuery(text, config="simple")


class _SearchWorld(TestCase):
    def setUp(self):
        self.school, self.admin, _, staff = make_school_with_license(teachers=3)
        self.teacher, self.colleague, self.outsider = staff
        self.dept = make_department(self.school, "Maths")
        self.other_dept = make_department(self.school, "Science")
        add_member(self.dept, self.teacher)
        add_member(self.dept, self.colleague)
        add_member(self.other_dept, self.outsider)
        self.individual = World().build().teacher

    def lesson(self, title, *text, owner=None, actor=None, publish=True, tags=()):
        actor = actor or self.teacher
        lesson = service.create_lesson(
            actor,
            title=title,
            content=doc(*(text or ("Plain text.",))),
            source="UPLOAD",
            owner=owner,
            tag_ids=[t.pk for t in tags],
        )
        if publish:
            lesson = service.update_lesson(
                lesson, actor, expected_version=1, status="PUBLISHED"
            )
        return lesson

    def search(self, user=None, **params):
        client = APIClient(raise_request_exception=False)
        client.force_authenticate(user or self.teacher)
        return client.get(reverse("lesson-search"), params)

    def ids(self, response):
        self.assertEqual(response.status_code, 200, response.content[:400])
        body = data(response)
        rows = body["results"] if isinstance(body, dict) else body
        return [row["id"] for row in rows]

    def rows(self, response):
        body = data(response)
        return body["results"] if isinstance(body, dict) else body


@all_on
class SearchVectorTests(_SearchWorld):
    def test_create_save_and_copy_keep_the_search_vector(self):
        lesson = self.lesson("Fractions", "Halves and quarters.")
        self.assertIsNotNone(models.Lesson.objects.get(pk=lesson.pk).search_vector)
        found = models.Lesson.objects.filter(search_vector=words("quarters"))
        self.assertEqual([r.pk for r in found], [lesson.pk])
        service.update_lesson(
            lesson, self.teacher, expected_version=2, content=doc("Thirds")
        )
        self.assertFalse(
            models.Lesson.objects.filter(search_vector=words("quarters")).exists()
        )
        self.assertTrue(
            models.Lesson.objects.filter(search_vector=words("thirds")).exists()
        )
        copy = service.copy_lesson(lesson, self.teacher)
        self.assertTrue(
            models.Lesson.objects.filter(
                pk=copy.pk, search_vector=words("thirds")
            ).exists()
        )


@all_on
class SearchTests(_SearchWorld):
    def test_text_search_covers_title_and_lesson_text_title_first(self):  # Q8 B
        in_text = self.lesson("Shapes", "Volcanoes erupt when pressure builds.")
        in_title = self.lesson("Volcanoes", "Mountains.")
        self.lesson("Rivers", "Water flows.")
        self.assertEqual(
            self.ids(self.search(q="volcanoes")), [str(in_title.pk), str(in_text.pk)]
        )

    def test_partial_title_and_odd_syntax_are_fine(self):
        lesson = self.lesson("Fractions", "Halves.")
        self.assertEqual(self.ids(self.search(q="frac")), [str(lesson.pk)])
        for q in ('"unclosed', "a & | !", "-", "or or"):
            with self.subTest(q=q):
                self.assertEqual(self.search(q=q).status_code, 200)

    def test_a_search_never_returns_a_row_the_caller_cannot_read(self):  # P0 12
        # The plan's plant 1 (department filter dropped) replaced by this
        # named test (SM, 2026-11-30): every kind of unreadable row matches.
        mine = self.lesson("Volcano mine")
        shared = self.lesson("Volcano shared", owner=self.dept)
        self.lesson("Volcano theirs", actor=self.colleague)
        self.lesson(
            "Volcano draft", owner=self.dept, actor=self.colleague, publish=False
        )
        self.lesson("Volcano science", owner=self.other_dept, actor=self.outsider)
        self.lesson("Volcano lone", actor=self.individual)
        found = set(self.ids(self.search(q="volcano")))
        self.assertEqual(found, {str(mine.pk), str(shared.pk)})
        self.assertEqual(
            set(self.ids(self.search(self.outsider, q="volcano"))),
            {str(r.pk) for r in models.Lesson.objects.filter(title="Volcano science")},
        )

    def test_scope_mine_and_one_department(self):
        mine = self.lesson("Mine")
        shared = self.lesson("Shared", owner=self.dept)
        self.assertEqual(self.ids(self.search(scope="mine")), [str(mine.pk)])
        self.assertEqual(
            self.ids(self.search(department_id=str(self.dept.pk))), [str(shared.pk)]
        )
        rows = {r["id"]: r for r in self.rows(self.search())}
        self.assertEqual(rows[str(shared.pk)]["department_id"], str(self.dept.pk))
        self.assertEqual(rows[str(shared.pk)]["department_name"], "Maths")
        self.assertIsNone(rows[str(mine.pk)]["department_id"])

    def test_another_department_is_404(self):
        for department in (self.other_dept,):
            response = self.search(department_id=str(department.pk))
            self.assertEqual(response.status_code, 404, response.content[:300])
            self.assertIn(NOT_FOUND, response.content.decode())
        self.assertEqual(self.search(department_id="not-a-uuid").status_code, 404)

    def test_tag_status_and_date_filters(self):
        algebra = tag_services.get_or_create_tag(
            self.teacher, TagType.SUBJECT, "Algebra"
        )[0]
        unit = tag_services.get_or_create_tag(self.teacher, TagType.UNIT, "Unit 1")[0]
        both = self.lesson("Both", tags=(algebra, unit))
        self.lesson("Subject only", tags=(algebra,))
        draft = self.lesson("Draft", publish=False)
        self.assertEqual(
            self.ids(self.search(tag_ids=[str(algebra.pk), str(unit.pk)])),
            [str(both.pk)],
        )
        self.assertEqual(self.ids(self.search(status="DRAFT")), [str(draft.pk)])
        old = timezone.now() - datetime.timedelta(days=40)
        models.Lesson.objects.filter(pk=draft.pk).update(last_edited_at=old)
        since = (timezone.now() - datetime.timedelta(days=7)).date().isoformat()
        self.assertNotIn(str(draft.pk), self.ids(self.search(edited_from=since)))
        until = (old + datetime.timedelta(days=1)).date().isoformat()
        self.assertEqual(self.ids(self.search(edited_to=until)), [str(draft.pk)])

    def test_bad_filters_are_400(self):
        for params in (
            {"status": "ARCHIVED"},
            {"edited_from": "yesterday"},
            {"q": "x" * 201},
            {"scope": "everyone"},
            {"tag_ids": [str(i) for i in range(11)]},
        ):
            with self.subTest(params=list(params)):
                self.assertEqual(self.search(**params).status_code, 400)

    def test_excerpts_are_plain_text_and_bounded(self):
        long_text = ("Intro. " * 100) + "<b>magma</b> chamber " + ("Outro. " * 100)
        self.lesson("Volcanoes", long_text)
        (row,) = self.rows(self.search(q="magma"))
        self.assertIn("magma", row["excerpt"])
        self.assertLessEqual(len(row["excerpt"]), retrieval.EXCERPT_CHARS + 2)
        self.assertNotIn("content", row)
        self.assertNotIn("content_text", row)

    def test_students_and_admins_are_refused(self):
        student = World().build().student
        self.assertEqual(self.search(student).status_code, 403)
        self.assertEqual(self.search(self.admin).status_code, 403)

    def test_usable_at_four_hundred_lessons(self):  # FR-D-10
        now = timezone.now()
        models.Lesson.objects.bulk_create(
            models.Lesson(
                owner_type="TEACHER",
                teacher=self.teacher,
                title=f"Lesson {n}",
                content=doc(f"Text {n} volcano"),
                content_text=f"Text {n} volcano",
                source="UPLOAD",
                status="PUBLISHED",
                last_edited_at=now,
            )
            for n in range(400)
        )
        service.refresh_search_vectors(models.Lesson.objects.all())
        with CaptureQueriesContext(connection) as queries:
            response = self.search(q="volcano")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(data(response)["count"], 400)
        self.assertLessEqual(len(queries), 12)

    @override_settings(DEPARTMENTS_ENABLED=False)
    def test_without_departments_only_own_lessons(self):
        mine = self.lesson("Volcano mine")
        models.Lesson.objects.create(
            owner_type="DEPARTMENT",
            department=self.dept,
            title="Volcano shared",
            source="UPLOAD",
            status="PUBLISHED",
            created_by_id=self.colleague.pk,
            last_edited_at=timezone.now(),
        )
        self.assertEqual(self.ids(self.search(q="volcano")), [str(mine.pk)])
        self.assertEqual(self.search(department_id=str(self.dept.pk)).status_code, 404)


@all_on
class RetrievalTests(_SearchWorld):
    def test_teacher_scope_returns_own_snippets_only(self):  # BE-D-05
        mine = self.lesson("Volcanoes", "Magma rises.")
        self.lesson("Volcanoes", "Theirs.", actor=self.colleague)
        self.lesson("Volcanoes", "Shared.", owner=self.dept)
        snippets = retrieval.retrieve(retrieval.TeacherScope(self.teacher), "volcanoes")
        self.assertEqual([s.lesson_id for s in snippets], [mine.pk])
        (snippet,) = snippets
        self.assertEqual(snippet.title, "Volcanoes")
        self.assertIn("Magma", snippet.excerpt)
        self.assertFalse(hasattr(snippet, "content"))

    def test_department_scope_needs_live_membership_at_call_time(self):
        shared = self.lesson("Volcanoes", "Shared.", owner=self.dept)
        scope = retrieval.DepartmentScope(self.colleague, self.dept)
        self.assertEqual([s.lesson_id for s in retrieval.retrieve(scope)], [shared.pk])
        self.dept.memberships.filter(teacher=self.colleague).delete()
        self.assertEqual(retrieval.retrieve(scope), [])
        stranger = retrieval.DepartmentScope(self.outsider, self.dept)
        self.assertEqual(retrieval.retrieve(stranger), [])

    def test_department_scope_respects_draft_visibility(self):  # Q16 B
        self.lesson("Draft", owner=self.dept, publish=False)
        scope = retrieval.DepartmentScope(self.colleague, self.dept)
        self.assertEqual(retrieval.retrieve(scope), [])

    def test_the_caps_hold(self):
        for n in range(retrieval.MAX_LIMIT + 3):
            self.lesson(f"Lesson {n}", "volcano " * 400)
        snippets = retrieval.retrieve(
            retrieval.TeacherScope(self.teacher), "volcano", limit=1000
        )
        self.assertEqual(len(snippets), retrieval.MAX_LIMIT)
        self.assertTrue(
            all(len(s.excerpt) <= retrieval.EXCERPT_CHARS for s in snippets)
        )
        self.assertLessEqual(
            sum(len(s.excerpt) for s in snippets), retrieval.TOTAL_EXCERPT_CHARS
        )

    def test_tags_filter_and_names(self):
        unit = tag_services.get_or_create_tag(self.teacher, TagType.UNIT, "Earth")[0]
        tagged = self.lesson("Tagged", tags=(unit,))
        self.lesson("Untagged")
        snippets = retrieval.retrieve(
            retrieval.TeacherScope(self.teacher), tags=[unit.pk]
        )
        self.assertEqual([s.lesson_id for s in snippets], [tagged.pk])
        self.assertEqual(snippets[0].tags, ("Earth",))

    def test_scopes_are_not_built_from_raw_input(self):
        with self.assertRaises(TypeError):
            retrieval.retrieve({"user": self.teacher.pk})
        with self.assertRaises(TypeError):
            retrieval.DepartmentScope(self.teacher, str(self.dept.pk))

    def test_a_second_corpus_plugs_in(self):  # D-02
        class Standards:
            def search(self, scope, query, tags, limit):
                return [retrieval.Snippet("s-1", "Standard", (), "Text " * 500)]

        (snippet,) = retrieval.retrieve(
            retrieval.TeacherScope(self.teacher), "x", corpus=Standards()
        )
        self.assertLessEqual(len(snippet.excerpt), retrieval.EXCERPT_CHARS)


# --- QA-CMP-05: no prompt joins content_text across rows -----------------------

ROOT = Path(settings.BASE_DIR)
SKIP_DIRS = {"migrations", "node_modules", ".git", "venv", "env", "static"}


def _mentions_content_text(node):
    for sub in ast.walk(node):
        if isinstance(sub, ast.Attribute) and sub.attr == "content_text":
            return True
        if isinstance(sub, ast.Constant) and sub.value == "content_text":
            return True
    return False


def joined_content_text(source):
    """Line numbers where `content_text` of many rows is put together:
    a join or sum over a comprehension, or `+=` inside a loop."""
    tree = ast.parse(source)
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            joining = (isinstance(func, ast.Attribute) and func.attr == "join") or (
                isinstance(func, ast.Name) and func.id == "sum"
            )
            if joining and any(_mentions_content_text(arg) for arg in node.args):
                hits.append(node.lineno)
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
            for sub in ast.walk(node):
                if (
                    isinstance(sub, ast.AugAssign)
                    and isinstance(sub.op, ast.Add)
                    and _mentions_content_text(sub.value)
                ):
                    hits.append(sub.lineno)
    return hits


class PromptGuardTests(TestCase):
    def test_the_guard_finds_each_shape(self):
        for source in (
            "prompt = '\\n'.join(l.content_text for l in lessons)",
            "prompt = ''.join([l.content_text for l in rows])",
            "text = sum((r.content_text for r in rows), '')",
            "for l in rows:\n    prompt += l.content_text",
            "p = ' '.join(qs.values_list('content_text', flat=True))",
        ):
            with self.subTest(source=source):
                self.assertTrue(joined_content_text(source))
        self.assertFalse(joined_content_text("text = lesson.content_text[:600]"))

    def test_no_module_joins_content_text_across_rows(self):
        offenders = []
        for path in ROOT.rglob("*.py"):
            if SKIP_DIRS & set(path.relative_to(ROOT).parts):
                continue
            if path.name.startswith("tests") or path.name.startswith("test_"):
                continue
            source = path.read_text(encoding="utf-8")
            if "content_text" not in source:
                continue
            offenders += [
                f"{path.relative_to(ROOT)}:{line}"
                for line in joined_content_text(source)
            ]
        self.assertEqual(offenders, [])
