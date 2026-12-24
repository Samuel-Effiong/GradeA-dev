"""Epic F1 D0: the membership-invariance differential (plan §7.2).

For B (T4, in no department), record status and body of every readable route
the resolver serves, then add B to D1 (which holds A, T5, and T1) and record
again: everything must be equal, modulo timestamps, per-request error
references and the department routes themselves. Repeated for a restricted
membership, for the flag turned editable, and for a student (A's own
student). `teacher_course_access_q` and `reachable_courses` for B are
compared too.

The M-rows are absolute and named; D0 is relative and complete: it catches a
widened rule on a route nobody wrote a row for, by route name, including
routes F2 and D add later.

Five ways the differential could pass for the wrong reason, each closed:
1. Caches: "after" could be the cached "before". The cache is cleared
   between snapshots, and each "after" is taken cold and warm; the two must
   agree.
2. Only B's own ids: every route with a path parameter is called with the ids
   of A's and T1's private objects (course, student, enrollment,
   assignment, submission, wallet, bucket, allocation, the teacher).
3. A route that answers 404 to everyone: a positive control in the same run;
   A reads their own objects with 200 on the named routes, and a minimum
   number of A's swept URLs answer 200.
4. The route list is pinned: a readable route removed or added without
   updating PINNED_READ_ROUTES fails by name (INTERFACE.md: a new readable
   route goes into the doc and this list in the same change).
5. The normalizer strips only timestamps and error references, and a test
   mutates one field of one response and proves the comparison notices.
Written against INTERFACE.md only.
"""

import json
import re
from typing import Any
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings

from departments.tests_matrix_fixture import (
    DEPARTMENT_READ_ROUTES,
    SWEEP_EXCLUDED,
    allocation_id,
    build_world,
    jwt_client,
    object_ids,
    read_routes,
    urls_with_ids,
)

flag_on = override_settings(DEPARTMENTS_ENABLED=True)
lessons_on = override_settings(LESSONS_ENABLED=True)

#: D/F2: a string in A's and T1's personal lessons and in D2's lesson; none
#: may ever reach B, before or after B joins D1 (P0 rows 2, 3, 21).
LESSON_CANARY = "CANARY-lesson-9c41"


def _doc(text):
    return {
        "type": "doc",
        "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}],
    }


def add_lessons(w):
    """Personal lessons for T5 (A) and T1, and a published lesson in D2 (A is
    a member, B never is). Returns their ids by label."""
    from lessons import service

    def make(actor, owner=None, publish=False):
        lesson = service.create_lesson(
            actor,
            title=f"{LESSON_CANARY} plan",
            content=_doc(LESSON_CANARY),
            source="UPLOAD",
            owner=owner,
        )
        if publish:
            lesson = service.update_lesson(
                lesson, actor, expected_version=1, status="PUBLISHED"
            )
        return lesson.pk

    return {
        "a": make(w.t5),
        "t1": make(w.t1),
        "d2": make(w.t5, owner=w.d2, publish=True),
    }


#: Every readable route at staging e8fc8cc99 plus the four F1 routes and the
#: two readable upload quote routes.
PINNED_READ_ROUTES = (
    frozenset(
        {
            "admin-credits-all-grants",
            "admin-credits-grant-detail",
            "admin-credits-grants-summary",
            "admin-credits-user-grant-history",
            "analytics-credit-usage-stats",
            "analytics-custom-ai-prompt-history",
            "analytics-detail",
            "analytics-intent-signal-detail",
            "analytics-intent-signals",
            "analytics-list",
            "analytics-log-view",
            "analytics-summary",
            "api-root",
            "assignment-detail",
            "assignment-download-pdf",
            # Excused flag (owner, 2026-12-23): GET lists who is excused.
            "assignment-excused",
            "assignment-generation-session-detail",
            "assignment-generation-session-list",
            "assignment-list",
            "beat-health",
            "beta-chart-churn-monthly",
            "beta-chart-credit-usage-distribution",
            "beta-chart-acquisition-growth",
            "beta-chart-credit-usage",
            "beta-chart-daily-credit-consumption",
            "beta-chart-daily-credit-consumption-grouping",
            "beta-chart-detail",
            "beta-chart-feature-adoption",
            "beta-chart-feature-mix-across-groups",
            "beta-chart-feature-usage-mix",
            "beta-chart-intent-signal-distribution",
            "beta-chart-list",
            "beta-chart-peak-usage",
            "beta-chart-peak-usage-hours",
            "beta-chart-queue-pressure",
            "beta-chart-timing-cards",
            "beta-chart-weekly-credit-trends",
            "beta-profile-detail",
            "beta-profile-list",
            "billing-invoice-detail",
            "billing-invoice-list",
            "billing-job-detail",
            "category-template-detail",
            "category-template-list",
            "client-identity",
            "course-categories",
            "course-detail",
            "course-grade-breakdown",
            "course-grading-policy",
            "course-list",
            "course-my-courses",
            "course-student-summary",
            "credit-bucket-detail",
            "credit-bucket-list",
            "credit-ledger-detail",
            "credit-ledger-list",
            "credit-request-counts",
            "credit-request-list",
            "credit-usage-log-detail",
            "credit-usage-log-list",
            "credit-wallet-detail",
            "credit-wallet-list",
            "dashboard-concurrency",
            "dashboard-custom-ai-prompt-history",
            "dashboard-platform-adoption",
            "dashboard-platform-ai-performance",
            "dashboard-platform-usage",
            "dashboard-scaling-signals",
            "dashboard-schools",
            "dashboard-students",
            "dashboard-teachers",
            "health",
            "lesson-detail",
            "lesson-download",
            "lesson-list",
            "lesson-search",
            "lesson-version-detail",
            "lesson-version-list",
            "license-overage-offline-request-detail",
            "license-overage-offline-request-list",
            "license-subscription-active",
            "license-subscription-billing-history",
            "license-subscription-detail",
            "license-subscription-list",
            "license-subscription-renewal-info",
            "payment-method-list",
            "qa-console",
            "qa-console-action",
            "qa-console-new-subscriber",
            "qa-console-reset",
            "qa-console-runs-create",
            "qa-console-runs-detail",
            "qa-console-runs-list",
            "qa-console-state",
            "schema",
            "school-admin-assignment-activity-over-time-chart",
            "school-admin-at-risk-trend",
            "school-admin-audit-events",
            "school-admin-course-overview-chart",
            "school-admin-course-peformance",
            "school-admin-custom-ai-prompt-history",
            "school-admin-students",
            "school-admin-summary",
            # Tag reports (2026-12-22): admin only, no department in it.
            "school-admin-tag-performance",
            "school-admin-teacher-detail",
            "school-admin-teacher-performance",
            "school-admin-unit-performance",
            "school-admins-summary",
            "school-credit-allocation-detail",
            "school-credit-allocation-list",
            "school-detail",
            "school-list",
            "school-monthly-token-usage",
            "school-teacher-summary",
            "session-detail",
            "session-list",
            "settings-detail",
            "settings-list",
            "settings-my-settings",
            "stripe-webhook",
            "stripe-webhook-thin",
            "student-assignments",
            "student-course-detail",
            "student-course-list",
            "student-course-my-students",
            "student-data-export",
            "student-overview",
            "student-status-summary",
            "student-submission-detail",
            # Epic E3: the AI feedback and the teacher's edits (course teacher).
            "student-submission-feedback-edits",
            # Epic I-2: grade history, course teacher or super admin.
            "student-submission-grade-history",
            "student-submission-list",
            "student-submission-teacher-feedback",
            "student-summary",
            "subscription-credit-buckets",
            "subscription-credit-carry-over-history",
            "subscription-credit-ledger",
            "subscription-credit-overage-status",
            "subscription-credit-summary",
            "subscription-credit-usage-logs",
            "subscription-credit-wallet",
            "subscription-get-my-subscription",
            "subscription-history",
            "subscription-plan",
            "subscription-plan-detail",
            "subscription-plan-list",
            "subscription-status",
            "super-admin-audit-events",
            "swagger-ui",
            "tag-impact",
            "tag-list",
            "task-session-results",
            "task-sessions",
            "task-task-status",
            "teacher-admin-all-students",
            "teacher-admin-assignments",
            "teacher-admin-courses",
            "teacher-admin-custom-ai-prompt-history",
            "teacher-admin-overview",
            "teacher-admin-students",
            # Tag reports (2026-12-22): the teacher's reachable courses only.
            "teacher-admin-tag-performance",
            # Upload quote (owner-only reads; a department changes nothing).
            "upload-quote-detail",
            "upload-quotes-collection",
            # The slashed alias of upload-quotes-collection (owner 404 fix 2026-12-11).
            "upload-quotes-collection-slash",
            "user-detail",
            "user-list",
            "user-me",
            "user-subscription-detail",
            "user-subscription-list",
            "waitlist-detail",
            "waitlist-list",
            "whitelist-detail",
            "whitelist-list",
        }
    )
    | DEPARTMENT_READ_ROUTES
)

#: Routes whose answer changes between two identical requests for reasons
#: unrelated to who may see what. Each needs a reason.
NONDETERMINISTIC: dict[str, str] = {}

_TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?"
)
_REFERENCE = re.compile(r'"reference"\s*:\s*"[^"]*"')


def normalize(text):
    """Only timestamps and per-request error references go."""
    text = _TIMESTAMP.sub("<ts>", text)
    return _REFERENCE.sub('"reference":"<ref>"', text)


def content(response):
    if getattr(response, "streaming", False):
        raw = b"".join(response.streaming_content)
    else:
        raw = response.content or b""
    return raw.decode("utf-8", "replace")


def differences(before, after):
    """The URLs whose (status, body) differ, or that one side lacks."""
    return sorted(
        url for url in set(before) | set(after) if before.get(url) != after.get(url)
    )


class D0Differential(TestCase):
    w: Any
    world = staticmethod(build_world)

    lessons: dict

    @classmethod
    def setUpTestData(cls):
        with override_settings(DEPARTMENTS_ENABLED=True, LESSONS_ENABLED=True):
            cls.w = cls.world()
            cls.lessons = add_lessons(cls.w)

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        patcher = patch("celery.app.task.Task.apply_async")
        patcher.start()
        self.addCleanup(patcher.stop)
        # D/F2: with departments off (the test default) joining D1 could not
        # change anything, and the comparison would prove nothing.
        self.enterContext(flag_on)
        self.enterContext(lessons_on)
        self.a = self.w.data["t5"]
        self.colleague = self.w.data["t1"]
        self.b = self.w.t4

    def id_pools(self):
        a = object_ids(self.a, allocation_id(self.a.teacher))
        colleague = object_ids(self.colleague, allocation_id(self.colleague.teacher))
        # D/F2: personal lessons, and a lesson of D2 (B joins D1 only).
        a.update(lesson=self.lessons["a"], department_lesson=self.lessons["d2"])
        colleague["lesson"] = self.lessons["t1"]
        # S9: version 1 of every lesson (it holds the canary too).
        a["version"] = colleague["version"] = 1
        return [a, colleague]

    def assertNoCanary(self, snapshot, what):
        leaked = [url for url, (_, body) in snapshot.items() if LESSON_CANARY in body]
        self.assertEqual(leaked, [], f"{what}: lesson text reached {leaked[:10]}")

    def urls(self):
        urls = []
        for name, kwargs in sorted(read_routes().items()):
            if (
                name in SWEEP_EXCLUDED
                or name in NONDETERMINISTIC
                or name in DEPARTMENT_READ_ROUTES
            ):
                continue
            for pool in self.id_pools():
                found = urls_with_ids(name, kwargs, pool)
                urls.extend((name, url) for url in found)
                if name == "lesson-download":  # both file types, not only PDF
                    urls.extend(
                        (name, f"{url}?file_type={file_type}")
                        for url in found
                        for file_type in ("pdf", "docx")
                    )
        return sorted(set(urls))

    def snapshot(self, user, urls):
        client = jwt_client(user)
        result = {}
        for _, url in urls:
            response = client.get(url)
            result[url] = (response.status_code, normalize(content(response)))
        return result

    def access_helpers(self, user):
        from classrooms.models import Course, reachable_courses, teacher_course_access_q

        return (
            sorted(
                Course.objects.filter(teacher_course_access_q(user)).values_list(
                    "id", flat=True
                )
            ),
            sorted(reachable_courses(user).values_list("id", flat=True)),
        )

    def assertSame(self, before, after, what):
        changed = differences(before, after)
        self.assertEqual(
            changed, [], f"{what}: {len(changed)} URLs changed: {changed[:20]}"
        )

    def cold_and_warm(self, user, urls):
        cache.clear()
        cold = self.snapshot(user, urls)
        warm = self.snapshot(user, urls)
        self.assertSame(cold, warm, "cold vs warm")
        return cold

    def test_joining_a_department_changes_nothing_a_teacher_or_student_can_read(self):
        from departments.models import DepartmentMembership
        from departments.tests_factories import add_member

        urls = self.urls()
        self.assertGreater(len(urls), 300)
        before = self.cold_and_warm(self.b, urls)
        student_before = self.cold_and_warm(self.w.st, urls)
        helpers_before = self.access_helpers(self.b)

        self.assertGreater(sum("/lessons/" in url for _, url in urls), 10)
        self.assertNoCanary(before, "B before")
        self.assertNoCanary(student_before, "student")
        membership = add_member(self.w.d1, self.b, can_edit=False)
        self.assertSame(before, self.cold_and_warm(self.b, urls), "restricted member")
        self.assertEqual(self.access_helpers(self.b), helpers_before)

        DepartmentMembership.objects.filter(pk=membership.pk).update(can_edit=True)
        self.assertSame(before, self.cold_and_warm(self.b, urls), "editable member")
        self.assertEqual(self.access_helpers(self.b), helpers_before)
        self.assertSame(student_before, self.cold_and_warm(self.w.st, urls), "student")

    def test_positive_control_a_reads_their_own_objects(self):
        from django.urls import reverse

        client = jwt_client(self.a.teacher)
        for name, kind in (
            ("course-detail", "course"),
            ("assignment-detail", "assignment"),
            ("student-submission-detail", "submission"),
            ("student-course-detail", "enrollment"),
            ("lesson-detail", "lesson"),
            ("lesson-detail", "department_lesson"),
        ):
            with self.subTest(route=name):
                pk = self.id_pools()[0][kind]
                response = client.get(reverse(name, kwargs={"pk": pk}))
                self.assertEqual(response.status_code, 200, content(response))
        for kind in ("lesson", "department_lesson"):  # S9
            with self.subTest(route="lesson-version-detail", kind=kind):
                pk = self.id_pools()[0][kind]
                url = reverse("lesson-version-detail", kwargs={"pk": pk, "number": 1})
                response = client.get(url)
                self.assertEqual(response.status_code, 200, content(response))
                self.assertIn(LESSON_CANARY, content(response))
        own = self.snapshot(
            self.a.teacher, [u for u in self.urls() if str(self.a.course.id) in u[1]]
        )
        self.assertGreaterEqual(
            sum(1 for status, _ in own.values() if status == 200), 3
        )

    def test_the_readable_route_list_is_pinned(self):
        live = set(read_routes())
        self.assertEqual(sorted(live - PINNED_READ_ROUTES), [], "new readable routes")
        self.assertEqual(sorted(PINNED_READ_ROUTES - live), [], "routes gone")


@flag_on
class D0DepartmentRoutesColdWarm(TestCase):
    """SM after slice 6: the cached department routes, cold against warm.

    Every actor's department views are read once to warm the cache, then a
    department, membership or license change is made; each actor's next read
    (served warm where the cache still holds an entry) must equal a cold read
    of the same URL taken alone after clearing the cache. Cold reads are taken
    one actor at a time, so a key shared between viewers cannot poison the
    reference. Covers add, flag change, rename, member removal, department
    delete, and the reap (a teacher taken off the license, then live at
    another school)."""

    w: Any

    @classmethod
    def setUpTestData(cls):
        with override_settings(DEPARTMENTS_ENABLED=True, LESSONS_ENABLED=True):
            cls.w = build_world()
            # D/F2 row 22: something to show in D1's lesson and library lists.
            from lessons import service as lessons_service
            from library.testing import make_entry

            lesson = lessons_service.create_lesson(
                cls.w.t1,
                title="Matrix lesson",
                content=_doc("x"),
                source="UPLOAD",
                owner=cls.w.d1,
            )
            lessons_service.update_lesson(
                lesson, cls.w.t1, expected_version=1, status="PUBLISHED"
            )
            make_entry(cls.w.d1, cls.w.t1, title="Matrix entry")

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        patcher = patch("celery.app.task.Task.apply_async")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.enterContext(lessons_on)

    def actors(self):
        w = self.w
        return [w.t1, w.t2, w.t3, w.t4, w.t5, w.t8, w.i1]

    def urls(self):
        from django.urls import reverse

        urls = [reverse("departments-mine")]
        for department in (self.w.d1, self.w.d2, self.w.d3):
            for name in (
                "departments-roster",
                "department-lesson-list",
                "department-library-list",
            ):
                urls.append(reverse(name, kwargs={"department_id": department.id}))
        return urls

    def read(self, user):
        client = jwt_client(user)
        out = {}
        for url in self.urls():
            response = client.get(url)
            out[url] = (response.status_code, content(response))
        return out

    def warm_all(self):
        cache.clear()
        for user in self.actors():
            self.read(user)
            self.read(user)

    def assert_fresh(self, what):
        served = {user.email: self.read(user) for user in self.actors()}
        for user in self.actors():
            cache.clear()
            cold = self.read(user)
            changed = differences(cold, served[user.email])
            with self.subTest(change=what, user=user.email):
                self.assertEqual(changed, [], f"{what}: stale for {user.email}")

    def admin(self, method, name, body=None, **kwargs):
        from django.urls import reverse

        response = getattr(jwt_client(self.w.a1), method)(
            reverse(name, kwargs=kwargs), body, format="json"
        )
        self.assertLess(response.status_code, 300, content(response))
        return response

    def membership(self, department, teacher):
        from departments.models import DepartmentMembership

        return DepartmentMembership.objects.get(department=department, teacher=teacher)

    def test_every_change_leaves_no_stale_department_view(self):
        from departments.tests_matrix_fixture import add_to_license, remove_from_license

        w = self.w
        self.assert_fresh("baseline")
        steps = [
            (
                "add T4 to D1",
                lambda: self.admin(
                    "post",
                    "departments-admin-members",
                    {"teacher_ids": [str(w.t4.id)]},
                    department_id=w.d1.id,
                ),
            ),
            (
                "T2 made editable",
                lambda: self.admin(
                    "patch",
                    "departments-admin-member-detail",
                    {"can_edit": True},
                    department_id=w.d1.id,
                    membership_id=self.membership(w.d1, w.t2).id,
                ),
            ),
            (
                "rename D2",
                lambda: self.admin(
                    "patch",
                    "departments-admin-detail",
                    {"name": "Renamed Humanities"},
                    department_id=w.d2.id,
                ),
            ),
            (
                "remove T5 from D2",
                lambda: self.admin(
                    "delete",
                    "departments-admin-member-detail",
                    department_id=w.d2.id,
                    membership_id=self.membership(w.d2, w.t5).id,
                ),
            ),
            (
                "delete D2",
                lambda: self.admin(
                    "delete", "departments-admin-detail", department_id=w.d2.id
                ),
            ),
            ("reap: T1 off L1", lambda: remove_from_license(w.a1, w.l1, w.t1)),
            (
                "reap: T5 off L1, then live at S2 in no department",
                lambda: (
                    remove_from_license(w.a1, w.l1, w.t5),
                    add_to_license(w.a2, w.l2, [w.t5]),
                ),
            ),
        ]
        for what, change in steps:
            self.warm_all()
            change()
            self.assert_fresh(what)
        # The changes really happened (the comparison is not vacuous).
        from django.urls import reverse

        mine = reverse("departments-mine")
        cache.clear()
        self.assertEqual(
            [r["id"] for r in jwt_client(w.t4).get(mine).json()], [str(w.d1.id)]
        )
        self.assertEqual(jwt_client(w.t3).get(mine).json(), [])
        self.assertEqual(jwt_client(w.t5).get(mine).json(), [])
        self.assertEqual(jwt_client(w.t1).get(mine).json(), [])


class D0ComparisonNotices(TestCase):
    def test_one_changed_field_is_noticed(self):
        before = {"/x": (200, json.dumps({"id": 1, "name": "a"}))}
        after = {"/x": (200, json.dumps({"id": 1, "name": "b"}))}
        self.assertEqual(differences(before, after), ["/x"])
        self.assertEqual(differences(before, dict(before)), [])
        self.assertEqual(differences(before, {}), ["/x"])
        self.assertEqual(differences(before, {"/x": (404, before["/x"][1])}), ["/x"])

    def test_the_normalizer_strips_only_timestamps_and_references(self):
        self.assertEqual(
            normalize(
                '{"at":"2026-11-19T10:00:00.123Z","reference":"abc","n":7319447}'
            ),
            '{"at":"<ts>","reference":"<ref>","n":7319447}',
        )
        text = json.dumps(
            {"balance": "7,319,447", "id": "0b1c", "name": "Qxvorpalzesta"}
        )
        self.assertEqual(normalize(text), text)
