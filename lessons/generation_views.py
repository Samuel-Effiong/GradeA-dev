"""D/F2 S4: create a lesson with AI (lessons.generation).

POST lessons/generate/estimate   the price, a verdict and the projected
                                 balance; spends nothing. The house 404 for
                                 a department the caller cannot reach.
POST lessons/generate            starts the task (202) or refuses: 402 with
                                 the existing credit message (W10), 403 W10
                                 of F1 for a member with editing off, the
                                 house 404 for a department or a reference
                                 lesson the caller cannot reach.
POST school-admin/departments/{id}/lessons/generate
                                 the same for the school's admin, into that
                                 department, on the admin's own credits
                                 (owner Q13 A3).

Poll GET tasks/status/{task_id}: on success its resource is the lesson.
"""

from rest_framework import status
from rest_framework.generics import GenericAPIView
from rest_framework.response import Response

from billing.errors import InsufficientCreditsError
from billing.refusals import refusal_response
from classrooms.permissions import IsTeacher
from departments.views import DepartmentAdminPermission
from students.task_tracking import launch_processing_task

from . import access, docs, generation
from .department_views import DepartmentLessonsDark
from .serializers import LessonGenerateSerializer
from .tasks import generate_lesson_async
from .views import DarkUntilEnabled


def _started(request, department=None):
    try:
        row = generation.start(request.user, request.data, department)
    except InsufficientCreditsError as error:
        return refusal_response(error)
    task = launch_processing_task(generate_lesson_async, row)
    return Response(
        {**row.meta["advice"], "task_id": str(task.id)},
        status=status.HTTP_202_ACCEPTED,
    )


class LessonGenerateEstimateView(DarkUntilEnabled, GenericAPIView):
    permission_classes = (IsTeacher,)
    serializer_class = LessonGenerateSerializer

    @docs.GENERATE_ESTIMATE
    def post(self, request):
        return Response(generation.price(request.user, request.data))


class LessonGenerateView(DarkUntilEnabled, GenericAPIView):
    permission_classes = (IsTeacher,)
    serializer_class = LessonGenerateSerializer

    @docs.GENERATE
    def post(self, request):
        return _started(request)


class AdminDepartmentLessonGenerateView(DepartmentLessonsDark, GenericAPIView):
    permission_classes = (DepartmentAdminPermission,)
    serializer_class = LessonGenerateSerializer

    @docs.ADMIN_GENERATE
    def post(self, request, department_id):
        department = access.admin_lesson_department(request.user, department_id)
        return _started(request, department)
