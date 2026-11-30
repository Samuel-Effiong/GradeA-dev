from django.apps import apps
from rest_framework import permissions

from billing.errors import (
    EmptyWalletError,
    StudentEmptyWalletError,
    is_individual_teacher,
)
from users.models import UserTypes


class HasCreditBalance(permissions.BasePermission):
    """
    Custom permission to check if the user (or their teacher) has enough credits.
    """

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False

        # Super admins have unlimited credits for now. Both flags, as
        # IsSuperAdmin requires (H-19): user_type alone let an account with
        # is_superuser unticked skip the balance check. Such an account
        # falls through to the ordinary wallet check below.
        if (
            request.user.user_type == UserTypes.SUPER_ADMIN
            and request.user.is_superuser
        ):
            return True

        # Determine the user whose wallet we should check
        target_user = request.user
        is_student = request.user.user_type == UserTypes.STUDENT

        if is_student:
            # For students, we check their teacher's wallet
            teacher = self._get_teacher_for_request(request, view)
            if teacher:
                target_user = teacher
            else:
                # If we cannot find a teacher, we default to the student (who likely has 0 credits)
                # or we could allow it. But the requirement is to check "your teacher".
                pass

        # Check credits. An empty wallet is a refusal like any other credit
        # refusal: users.exceptions answers it 402 "insufficient_credits"
        # with the generic message (billing/refusals.py) - never a 400, and
        # never markup in an API error body.
        #
        # D7 (owner 2026-11-30): the SPENDABLE balance - what running work
        # has not already reserved - not the total. Credits all held by
        # running work cannot pay for a new call.
        # Read fresh, not through the cached user.credit_wallet relation:
        # holds are reserved by other requests and workers.
        from billing.holds import spendable_credits
        from billing.models import CreditWallet

        wallet = CreditWallet.objects.filter(user_id=target_user.pk).first()
        if wallet is None or spendable_credits(wallet) <= 0:
            if is_student:
                # H-225: told as the student sentence (users.exceptions).
                raise StudentEmptyWalletError("Credit wallet is empty")
            raise EmptyWalletError(
                "Credit wallet is empty",
                individual=is_individual_teacher(target_user),
            )

        return True

    def _get_teacher_for_request(self, request, view):
        """
        Attempt to find the teacher associated with the current request.
        """
        assignment_id = view.kwargs.get("assignment_id")
        course_id = view.kwargs.get("course_id") or view.kwargs.get(
            "id"
        )  # Some views use 'id' for course
        submission_id = view.kwargs.get("submission_id") or view.kwargs.get("pk")

        if assignment_id:
            Assignment = apps.get_model("assignments", "Assignment")
            try:
                assignment = Assignment.objects.select_related("course__teacher").get(
                    id=assignment_id
                )
                return assignment.course.teacher
            except Assignment.DoesNotExist:
                return None

        if course_id:
            Course = apps.get_model("classrooms", "Course")
            try:
                course = Course.objects.select_related("teacher").get(id=course_id)
                return course.teacher
            except Course.DoesNotExist:
                return None

        if submission_id:
            StudentSubmission = apps.get_model("students", "StudentSubmission")
            try:
                submission = StudentSubmission.objects.select_related(
                    "assignment__course__teacher"
                ).get(id=submission_id)
                return submission.assignment.course.teacher
            except StudentSubmission.DoesNotExist:
                return None

        return None
