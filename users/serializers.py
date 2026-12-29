import logging

from django.contrib.auth.password_validation import validate_password
from django.core.validators import MinLengthValidator
from django.db import models, transaction
from rest_framework import serializers
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.utils import html
from rest_framework_simplejwt.exceptions import InvalidToken
from rest_framework_simplejwt.serializers import (
    TokenObtainPairSerializer,
    TokenRefreshSerializer,
)

from audit.emitter import emit
from audit.enums import AuditAction, AuditOutcome, ErrorClass
from AutoGrader.error_messages import describe_user_error
from AutoGrader.image_formats import ProfileImageField, validate_image_format
from billing.serializers import CreditWalletSerializer
from billing.services import AnalyticsService
from classrooms.models import School
from students.strictness import StrictnessField
from users.auth_audit import failure_actor
from users.exceptions import EnvelopedAuthenticationFailed
from users.models import (
    BetaWhitelist,
    CustomUser,
    RegistrationMethod,
    Settings,
    UserTypes,
    Waitlist,
)
from users.services import send_user_activation_email, stamp_last_login
from users.sign_in_lock import lock_message
from users.tokens import EpochRefreshToken, assert_epoch_current, assert_session_live

logger = logging.getLogger(__name__)


class SettingsSerializer(serializers.ModelSerializer):
    # Epic I-2 push 2 (BE-I-03): the teacher's own default strictness.
    default_strictness = StrictnessField()

    class Meta:
        model = Settings
        fields = [
            "id",
            "user",
            "theme",
            "notify_student_submission",
            "notify_weekly_summary",
            "notify_assignment_due_reminder",
            "notify_grading_complete",
            "notify_new_assignment_posted",
            "notify_teacher_activity_alerts",
            "notify_at_risk_student_alerts",
            "default_grade_level",
            "default_strictness",
        ]
        read_only_fields = ["id", "user"]


class CustomUserSerializer(serializers.ModelSerializer):
    password = serializers.CharField(
        write_only=True, required=True, validators=[validate_password]
    )
    school = serializers.PrimaryKeyRelatedField(
        queryset=School.objects.all(),
        required=False,
        # The model column is nullable (users/models.py) and detaching a user
        # from a school is a real operation - it's also the documented remedy
        # for promoting a school member to SUPER_ADMIN, which validate()
        # refuses while a school is still attached.
        allow_null=True,
    )
    settings = SettingsSerializer(read_only=True)
    credit_wallet = CreditWalletSerializer(read_only=True)
    is_system_generated_email = serializers.SerializerMethodField()
    # H-34 (SM Q3): read-only, and shown to a super admin only (removed in
    # __init__ for everyone else, and absent where there is no request).
    sign_in_locked = serializers.BooleanField(source="is_admin_locked", read_only=True)
    login_locked_until = serializers.DateTimeField(
        source="locked_until", read_only=True
    )
    SUPER_ADMIN_ONLY_FIELDS = ("sign_in_locked", "login_locked_until")

    # Fields that decide what a user is allowed to do. They must never be
    # settable by the account holder: this serializer backs PATCH
    # /users/<id>, so a writable user_type is a self-service promotion to
    # SUPER_ADMIN, and a writable school is a jump into another tenant.
    # Read-only by default; re-opened in __init__ for a genuine super admin
    # so that POST /users (SuperAdmin-only) can still mint non-teacher
    # accounts. Server-side callers that legitimately set these -
    # register_student, register_school_admin, license_service - assign
    # them on the model directly and never go through this serializer.
    PRIVILEGED_FIELDS = ("user_type", "school")

    # H-274 (e.2b): profile_image refuses a 0-byte file with the FILE_EMPTY text.
    serializer_field_mapping = {
        **serializers.ModelSerializer.serializer_field_mapping,
        models.ImageField: ProfileImageField,
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        request = self.context.get("request")
        user = getattr(request, "user", None)
        is_super_admin = bool(
            user
            and user.is_authenticated
            and user.user_type == UserTypes.SUPER_ADMIN
            and user.is_superuser
        )

        # Set both directions explicitly rather than relying on
        # Meta.read_only_fields: DRF ignores read_only_fields for fields
        # declared on the class, and `school` is declared above, so listing
        # it in Meta alone would leave it writable.
        for field_name in self.PRIVILEGED_FIELDS:
            if field_name in self.fields:
                self.fields[field_name].read_only = not is_super_admin

        if not is_super_admin:
            for field_name in self.SUPER_ADMIN_ONLY_FIELDS:
                self.fields.pop(field_name, None)

    class Meta:
        model = CustomUser
        fields = [
            "id",
            "school",
            "email",
            "first_name",
            "middle_name",
            "last_name",
            "bio",
            "profile_image",
            "profile_image_url",
            "user_type",
            "password",
            "is_active",
            "must_change_password",
            "date_joined",
            "settings",
            "credit_wallet",
            "is_system_generated_email",
            "sign_in_locked",
            "login_locked_until",
        ]
        read_only_fields = ["id", "user_type", "school", "date_joined"]

        extra_kwargs = {
            "email": {"required": True},
            "password": {"write_only": True},
            "is_active": {"read_only": True},
            "must_change_password": {"read_only": True},
            "date_joined": {"read_only": True},
            "profile_image_url": {"read_only": True},
            "profile_image": {"validators": [validate_image_format]},
        }

    def validate_email(self, value):
        """
        Normalise the email.

        Signup is open: this used to reject any address missing from
        `BetaWhitelist`, park it on `Waitlist` and raise NotInBetaException,
        which gated BOTH email and Google registration (GoogleUserSerializer
        subclasses this) plus any superadmin-created account. That gate is
        gone. `BetaWhitelist`/`Waitlist` and their superadmin endpoints are
        kept as records - nothing reads them to allow or deny access.

        Case-folding stays: the rest of the stack (login, uniqueness,
        invitation lookups) assumes stored emails are lowercase.
        """
        return value.lower().strip()

    def to_internal_value(self, data):
        # H-274 (e.2a), owner decision 2026-11-02: a form that sends an
        # empty profile_image value keeps the stored photo. DRF would map
        # "" to None (the model field is null=True) and so remove it. JSON
        # {"profile_image": null} stays the way to remove the photo, and a
        # 0-byte file is still refused (code "empty").
        blank_photo = html.is_html_input(data) and data.getlist("profile_image") == [""]
        attrs = super().to_internal_value(data)
        if blank_photo:
            attrs.pop("profile_image", None)
        return attrs

    def get_is_system_generated_email(self, obj) -> bool:
        return bool(obj.email and str(obj.email).endswith("@student.local"))

    def _is_acting_on_self(self):
        request = self.context.get("request")
        acting = getattr(request, "user", None)
        return bool(
            self.instance is not None
            and acting is not None
            and getattr(acting, "pk", None) == self.instance.pk
        )

    def validate(self, attrs):
        from users.utils import (
            is_business_email,
            is_exempt_email_domain,
            is_personal_email,
        )

        # AUTHZ-PATCHPW: a user must not set their own password through this
        # serializer (PATCH /users/<id>). That route needs only a bearer
        # token, so a stolen access token could set a password the attacker
        # knows and keep the account for good; /auth/change-password
        # requires current_password (and the OTP when supplied). Rejected
        # loudly rather than dropped so a client that relied on it fails
        # visibly. A super admin acting on ANOTHER account, and account
        # creation (self.instance is None), are unchanged.
        if "password" in attrs and self._is_acting_on_self():
            raise serializers.ValidationError(
                {
                    "password": (
                        "The password cannot be changed through this endpoint. "
                        "Use POST /auth/change-password instead."
                    )
                }
            )

        # AUTHZ-PATCHPW part 2 (founder decision 2026-09-28): the email is
        # the recovery identity - reset codes go there - so changing it on a
        # bearer token alone hands a stolen access token the account. It is
        # refused for EVERY caller on an existing account, super admins
        # acting on someone else included. Frontends send the whole object,
        # so an unchanged address (compared after validate_email's
        # lower/strip) still passes.
        if (
            self.instance is not None
            and "email" in attrs
            and attrs["email"] != (self.instance.email or "").lower().strip()
        ):
            raise serializers.ValidationError(
                {"email": "Email address can't be changed."}
            )

        # Determine user_type and email for this operation
        user_type = attrs.get("user_type")
        if not user_type and self.instance:
            user_type = self.instance.user_type
        elif not user_type:
            user_type = UserTypes.TEACHER

        # --- Platform staff are not tenant members ---
        # A superadmin belongs to no school, and nothing should be able to
        # give them one. Without this, a superadmin could PATCH themselves
        # (or be PATCHed) to user_type=SCHOOL_ADMIN with a school attached,
        # after which they show up as that school's admin on every school
        # screen -- all of which select on user_type=SCHOOL_ADMIN
        # (classrooms/views.py) -- while STILL holding is_superuser. It also
        # silently revokes their own access, since IsSuperAdmin checks
        # user_type: the account ends up able to administer neither the
        # platform nor, legitimately, the school. The same invariant is
        # enforced on the billing side by
        # LicenseSubscriptionService.validate_admin_user().
        tenant_user_types = {
            UserTypes.SCHOOL_ADMIN,
            UserTypes.TEACHER,
            UserTypes.STUDENT,
        }
        target_is_platform_staff = bool(
            self.instance
            and (
                self.instance.is_superuser
                or self.instance.user_type == UserTypes.SUPER_ADMIN
            )
        )
        requested_user_type = attrs.get("user_type")

        if target_is_platform_staff:
            if attrs.get("school") is not None:
                raise serializers.ValidationError(
                    {
                        "school": (
                            "A super admin cannot be assigned to a school. "
                            "Super admins administer the platform across all "
                            "schools; to make someone a school's admin, use a "
                            "separate non-superuser account."
                        )
                    }
                )
            if requested_user_type in tenant_user_types:
                raise serializers.ValidationError(
                    {
                        "user_type": (
                            f"A super admin cannot be changed into a "
                            f"{requested_user_type}. Demote the account's "
                            "superuser status first, or use a separate "
                            "account for that role."
                        )
                    }
                )

        # ...and the mirror image: promoting an account to SUPER_ADMIN must
        # not leave a stale school attached to it.
        if requested_user_type == UserTypes.SUPER_ADMIN:
            effective_school = attrs.get(
                "school", getattr(self.instance, "school", None)
            )
            if effective_school is not None:
                raise serializers.ValidationError(
                    {
                        "user_type": (
                            "This account belongs to a school and so cannot be "
                            "made a super admin. Clear its school first "
                            '(set "school": null in the same request).'
                        )
                    }
                )

        email = attrs.get("email")
        if not email and self.instance:
            email = self.instance.email

        is_creating = self.instance is None
        email_changed = self.instance and self.instance.email != email

        # Students are not allowed to change their names after registration
        if not is_creating and user_type == UserTypes.STUDENT:
            for field in ["first_name", "middle_name", "last_name"]:
                if field in attrs and attrs.get(field) != getattr(self.instance, field):
                    raise serializers.ValidationError(
                        {field: "Students are not allowed to edit their name."}
                    )

        # A user_type change re-decides which rule applies to an email that was
        # already accepted under the other one. Without this, PATCHing an
        # existing teacher on jane@gmail.com to SCHOOL_ADMIN sailed through --
        # the guard below only fired on creation or on an email change -- and
        # left a school admin sitting on a personal address, exactly the state
        # these rules exist to prevent. (PRIVILEGED_FIELDS means only a super
        # admin can make that request, but "only a super admin can do it" is
        # not the same as "it is allowed".)
        user_type_changed = bool(
            self.instance
            and requested_user_type
            and requested_user_type != self.instance.user_type
        )

        # System-generated student addresses (@student.local) are placeholders,
        # not mailboxes anyone owns, and they are never personal OR business.
        # They must not be dragged into this check by a user_type change.
        is_system_generated = bool(email and email.endswith("@student.local"))

        # Enforce email domain rules on account creation, on an email change,
        # or when the account is being moved between tracks.
        if (
            email
            and (is_creating or email_changed or user_type_changed)
            and not is_system_generated
            and not is_exempt_email_domain(email)
        ):
            if user_type == UserTypes.TEACHER:
                # Teachers (individual track) MUST use a personal email. This
                # is a positive test now: an unrecognised domain is not
                # personal, so it is refused here rather than treated as
                # "well, it isn't on the consumer list".
                if not is_personal_email(email):
                    raise serializers.ValidationError(
                        {
                            "email": (
                                "Business emails are not allowed for individual teacher accounts. "
                                "Please use a personal email address or use the License subscription track."
                            )
                        }
                    )
            elif user_type == UserTypes.SCHOOL_ADMIN:
                # School admins MUST use business email
                if not is_business_email(email):
                    raise serializers.ValidationError(
                        {
                            "email": (
                                "Personal emails are not allowed for school admin accounts. "
                                "Please use a business email address."
                            )
                        }
                    )

        # Attaching a school is the other half of the crossing. The rules
        # above police the email against the user_type, but `school` was
        # never checked against either: a super admin (the only actor for
        # whom `school` is writable - see PRIVILEGED_FIELDS) could attach a
        # school to a teacher sitting on a personal address, making an
        # individual-track account a member of a school tenant. It does not
        # by itself hand over a license seat - enrollment re-checks the
        # email in LicenseSubscriptionService._get_or_invite_teacher - but it
        # satisfies the school-membership half of that check and leaves the
        # account half-way across a line that is supposed to be absolute.
        incoming_school = attrs.get("school")
        if (
            incoming_school is not None
            and "school" in attrs
            and email
            and not is_system_generated
            and not is_exempt_email_domain(email)
            and user_type == UserTypes.TEACHER
            and not is_business_email(email)
        ):
            raise serializers.ValidationError(
                {
                    "school": (
                        "This account uses a personal email address and so "
                        "belongs to the individual track. A teacher can only "
                        "be attached to a school on a business email address "
                        "- invite them through the school's license instead."
                    )
                }
            )

        return attrs

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if data.get("is_system_generated_email"):
            data["email"] = None
        return data

    def create(self, validated_data):
        try:
            with transaction.atomic():
                user = CustomUser.objects.create_user(**validated_data)

                if user.registration_method == RegistrationMethod.EMAIL:
                    try:
                        send_user_activation_email(user)
                    except Exception:
                        logger.exception(
                            "Registration email dispatch failed for user %s",
                            user.id,
                        )

                return user

        except Exception as e:
            logger.error("User creation failed", exc_info=e)
            raise serializers.ValidationError(
                describe_user_error(
                    e,
                    fallback_message=(
                        "We couldn't create your account. Please try again."
                    ),
                ),
                code="user_creation_error",
            ) from e

    def update(self, instance, validated_data):
        try:
            with transaction.atomic():
                password = validated_data.pop("password", None)

                for attr, value in validated_data.items():
                    setattr(instance, attr, value)

                if password:
                    instance.set_password(password)

                instance.save()
                return instance
        except Exception as e:
            logger.error("User update failed", exc_info=e)
            raise serializers.ValidationError(
                describe_user_error(
                    e,
                    fallback_message=(
                        "We couldn't update your account. Please try again."
                    ),
                ),
                code="user_update_error",
            ) from e


class StudentNameSerializer(serializers.Serializer):
    """H-153: the body of a teacher's rename of a student. The names follow
    the rule of the forms that add a student (at least two letters; the
    middle name optional). Nothing else can be sent through it."""

    first_name = serializers.CharField(
        max_length=150, validators=[MinLengthValidator(2)], required=True
    )
    middle_name = serializers.CharField(max_length=150, default="", allow_blank=True)
    last_name = serializers.CharField(
        max_length=150, validators=[MinLengthValidator(2)], required=True
    )


class GoogleUserSerializer(CustomUserSerializer):
    password = serializers.CharField(write_only=True, required=False)

    class Meta(CustomUserSerializer.Meta):
        # Override the extra_kwargs to make password NOT required
        extra_kwargs = {
            **CustomUserSerializer.Meta.extra_kwargs,
            "password": {"required": False, "write_only": True},
        }


class CustomTokenObtainPairSerializer(TokenObtainPairSerializer):
    token_class = EpochRefreshToken

    # Login-specific: kept separate from the generic simplejwt failure
    # message so a locked account gets an explanation instead of looking
    # like a wrong password forever.
    LOCKED_MESSAGE = "Too many failed sign-in attempts. Please try again later."
    INVALID_CREDENTIALS_MESSAGE = (
        "That email and password don't match. "
        "Check them and try again, or reset your password."
    )

    def validate(self, attrs):
        if "email" in attrs:
            attrs["email"] = attrs["email"].lower().strip()

        email = attrs.get("email")
        password = attrs.get("password")

        # Looked up independently of simplejwt's own authenticate() call
        # below, because that call cannot tell us afterwards *why* it
        # failed (wrong password vs. inactive account) - we need that
        # distinction so an unverified account trying its correct password
        # doesn't get penalized as a brute-force guess.
        user = CustomUser.objects.filter(email=email).first() if email else None
        request = self.context.get("request")

        # H-34: a super admin locked this account. Answered before the
        # password is checked (as the 5-try lock is), and nothing is counted.
        if user and user.is_admin_locked:
            emit(
                AuditAction.AUTH_LOGIN,
                actor=failure_actor(request),
                request=request,
                target_type="CustomUser",
                target_id=user.id,
                school_id=user.school_id,
                outcome=AuditOutcome.DENIED,
                error_class=ErrorClass.USER,
                reason_code="ACCOUNT_LOCKED_BY_ADMIN",
            )
            raise EnvelopedAuthenticationFailed(
                lock_message(user),
                "ACCOUNT_LOCKED_BY_ADMIN",
                reason_code="ACCOUNT_LOCKED_BY_ADMIN",
                code_value="ACCOUNT_LOCKED_BY_ADMIN",
            )

        if user and user.is_account_locked():
            emit(
                AuditAction.AUTH_LOGIN,
                # SM ruling: a failed attempt never names the account holder as
                # its actor; the account is the target.
                actor=failure_actor(request),
                request=request,
                target_type="CustomUser",
                target_id=user.id,
                school_id=user.school_id,
                outcome=AuditOutcome.DENIED,
                error_class=ErrorClass.USER,
                reason_code="ACCOUNT_LOCKED",
            )
            # v2's S6a N3 (SM ruling): the same 401, message and
            # "account_locked" code, with the coded envelope added.
            raise EnvelopedAuthenticationFailed(
                self.LOCKED_MESSAGE,
                "account_locked",
                reason_code="ACCOUNT_LOCKED",
                code_value="account_locked",
            )

        try:
            data = super().validate(attrs)
        except AuthenticationFailed:
            wrong_password = False
            if user is not None and password and not user.check_password(password):
                wrong_password = True
                user.register_failed_login()
            emit(
                AuditAction.AUTH_LOGIN,
                actor=failure_actor(request),
                request=request,
                target_type="CustomUser",
                target_id=user.id if user else None,
                school_id=user.school_id if user else None,
                outcome=AuditOutcome.FAILURE,
                error_class=ErrorClass.USER,
                reason_code=(
                    "WRONG_PASSWORD" if wrong_password else "INVALID_CREDENTIALS"
                ),
            )
            raise EnvelopedAuthenticationFailed(
                self.INVALID_CREDENTIALS_MESSAGE,
                "invalid_credentials",
                reason_code="INVALID_CREDENTIALS",
                code_value="invalid_credentials",
            ) from None

        if user:
            user.reset_login_lockout()

        stamp_last_login(self.user)

        if self.user.user_type == UserTypes.STUDENT:
            # Local import: classrooms.services (via roster_import ->
            # classrooms.serializers) imports users.serializers, so a
            # module-level import here would be circular.
            from classrooms.services.enrollment import (
                activate_pending_enrollments_on_login,
            )

            activate_pending_enrollments_on_login(self.user)

        user_data = CustomUserSerializer(self.user).data

        data.update({"user": user_data})

        # Track user activity (distinct login days)
        AnalyticsService.track_activity(self.user)

        emit(
            AuditAction.AUTH_LOGIN,
            actor=self.user,
            request=request,
            target_type="CustomUser",
            target_id=self.user.id,
            outcome=AuditOutcome.SUCCESS,
        )

        return data


class EpochTokenRefreshSerializer(TokenRefreshSerializer):
    """Refuse to refresh a token minted under a revoked epoch, so a device
    that was signed out by a logout / password change elsewhere gets a clean
    401 instead of new tokens that would be rejected on first use."""

    token_class = EpochRefreshToken

    def validate(self, attrs):
        refresh = self.token_class(attrs["refresh"])
        user = CustomUser.objects.filter(pk=refresh.get("user_id")).first()
        if user is None:
            raise InvalidToken("Token contained no recognizable user identification")
        assert_epoch_current(refresh, user)
        assert_session_live(refresh)
        return super().validate(attrs)


class OTPSerializer(serializers.Serializer):
    email = serializers.EmailField(required=True)
    otp_type = serializers.CharField(required=True)

    def validate_otp_type(self, value):
        if value not in ("VERIFY_EMAIL", "RESET_PASSWORD"):
            raise serializers.ValidationError("Invalid OTP type")
        return value


class VerifyCustomUserSerializer(serializers.Serializer):
    token = serializers.CharField(required=True)
    email = serializers.EmailField(required=True)
    user = CustomUserSerializer(read_only=True)


class ResetPasswordSerializer(serializers.Serializer):
    email = serializers.EmailField(required=True)
    otp = serializers.CharField(required=True)
    new_password = serializers.CharField(
        required=True, write_only=True, validators=[validate_password]
    )


class ChangePasswordSerializer(serializers.Serializer):
    # Optional by design. The authenticated change-password flow is gated on
    # `current_password`; the OTP emailed by AuthViewSet.request_change_password
    # is a second factor the frontend does not send yet. Accepting it when
    # present means the backend is already wired for that rollout, while a
    # client that omits it keeps working exactly as before.
    #
    # Note this is NOT an enforcement point on its own: until the field is
    # made mandatory, any caller can simply leave it out. It is forward
    # compatibility, not a security control - see AuthViewSet.change_password.
    otp = serializers.CharField(
        required=False, allow_blank=True, write_only=True, trim_whitespace=True
    )
    current_password = serializers.CharField(required=True, write_only=True)
    new_password = serializers.CharField(
        required=True, write_only=True, validators=[validate_password]
    )

    def validate(self, data):
        if data["current_password"] == data["new_password"]:
            raise serializers.ValidationError(
                "Your new password must be different from your current password. "
                "Please choose a different one."
            )
        return data


class TaskContextSerializer(serializers.Serializer):
    """Serializer for the context of a background task."""

    resource_type = serializers.CharField(allow_null=True)
    resource_id = serializers.CharField(allow_null=True)
    action = serializers.CharField(allow_null=True)
    additional_ids = serializers.DictField(
        child=serializers.CharField(), allow_null=True
    )


class CancelChargeFields(serializers.Serializer):
    """What a cancelled task cost its teacher (billing.cancel_charge). Never in
    a student's reply: the views drop these keys (staff_only_keys)."""

    charge_pending = serializers.BooleanField(
        required=False,
        help_text="Cancelled, and the AI is still finishing the call it was "
        "on, so the cost isn't known yet. Poll until it is false.",
    )
    credits_charged = serializers.FloatField(
        required=False,
        allow_null=True,
        help_text="AI credits charged for a cancelled task (0 if none); null "
        "while charge_pending, or if it wasn't cancelled.",
    )
    charge_message = serializers.CharField(
        required=False,
        allow_null=True,
        help_text="The sentence to show for a cancelled task; null otherwise.",
    )


class TaskStatusSerializer(CancelChargeFields):
    """
    Serializer for reflecting the status of a Celery task.
    """

    task_id = serializers.UUIDField()
    status = serializers.CharField()
    meta = serializers.CharField(allow_null=True)

    # Add context fields
    resource_type = serializers.CharField(allow_null=True)
    resource_id = serializers.CharField(allow_null=True)
    action = serializers.CharField(allow_null=True)
    additional_ids = serializers.DictField(
        child=serializers.CharField(), allow_null=True
    )
    # Error reference (owner OK, 2026-12-26): the task's stored trace id, the
    # same `reference` session-results gives the item. A super admin finds
    # its audit events by it (activity log, trace_id). Null on old rows.
    reference = serializers.CharField(
        allow_null=True,
        help_text="Quote this to support: the task's reference (its audit "
        "trace id). Null for a task made before references were kept.",
    )
    # B1b-8 (SM Q8-2): until when an upload's file is kept for a retry
    # (approved hint #16); null when none is kept.
    kept_until = serializers.DateTimeField(
        allow_null=True,
        read_only=True,
        help_text="Until when the upload's file is kept for a retry (null if "
        "none). Left out when a student makes the request.",
    )


class BatchSessionResultTaskEntrySerializer(CancelChargeFields):
    """Per-task entry in a batch session results list."""

    status = serializers.CharField()
    file_name = serializers.CharField(allow_null=True)
    task_id = serializers.CharField(allow_null=True)
    error = serializers.CharField(allow_null=True)
    # Add context for each task
    context = TaskContextSerializer(allow_null=True)
    # FR-A-07 (S7a, 08a §4.3): the item's own result. Not required, so a
    # legacy session (results JSON, no tracked items) still serializes.
    item_id = serializers.CharField(required=False, allow_null=True)
    item_index = serializers.IntegerField(required=False, allow_null=True)
    submission_id = serializers.CharField(required=False, allow_null=True)
    reason_code = serializers.CharField(required=False, allow_null=True)
    error_class = serializers.CharField(required=False, allow_null=True)
    message = serializers.CharField(required=False, allow_null=True)
    remediation = serializers.CharField(required=False, allow_null=True)
    # N3: "replace_file" when the item can only be uploaded again.
    resolution = serializers.CharField(required=False, allow_null=True)
    retryable = serializers.BooleanField(required=False)
    # Owner 2026-11-18: the teacher dismissed the item ("don't retry").
    dismissed = serializers.BooleanField(required=False)
    retry_count = serializers.IntegerField(required=False)
    reference = serializers.CharField(required=False, allow_null=True)
    replaced_existing = serializers.BooleanField(required=False, allow_null=True)


class BatchSessionResultSerializer(serializers.Serializer):
    """Aggregated results for a batch session, now with context."""

    progress = serializers.CharField()
    percent = serializers.IntegerField()
    is_complete = serializers.BooleanField()
    success_count = serializers.IntegerField()
    failure_count = serializers.IntegerField()
    cancelled_count = serializers.IntegerField()
    pending_count = serializers.IntegerField()
    # Session-level context
    resource_type = serializers.CharField(allow_null=True)
    resource_id = serializers.CharField(allow_null=True)
    action = serializers.CharField(allow_null=True)
    additional_ids = serializers.DictField(
        child=serializers.CharField(), allow_null=True
    )
    # Lists of entries
    success_list = BatchSessionResultTaskEntrySerializer(many=True, allow_null=True)
    failure_list = BatchSessionResultTaskEntrySerializer(many=True, allow_null=True)
    cancelled_list = BatchSessionResultTaskEntrySerializer(many=True, allow_null=True)
    pending_list = BatchSessionResultTaskEntrySerializer(many=True, allow_null=True)
    # FR-A-07 (S7a): per-code failure counts ("UNCLASSIFIED" for a failure
    # with no code), the first item a mid-batch credit stop failed at, and
    # whether any failed item can be retried as it is.
    failure_codes = serializers.DictField(child=serializers.IntegerField())
    stopped_at_item = serializers.IntegerField(allow_null=True)
    resumable = serializers.BooleanField()


class TaskCancelSerializer(CancelChargeFields):
    task_id = serializers.UUIDField()
    status = serializers.CharField()
    message = serializers.CharField()


class BatchSessionCancelSerializer(CancelChargeFields):
    session_id = serializers.UUIDField()
    cancelled_count = serializers.IntegerField()
    message = serializers.CharField()


class BatchSessionListItemSerializer(serializers.Serializer):
    """One row of GET tasks/sessions (owner, 2026-11-18;
    students.session_list.session_row). Data only."""

    session_id = serializers.UUIDField()
    task_type = serializers.CharField()
    assignment_id = serializers.UUIDField(allow_null=True)
    assignment_title = serializers.CharField(allow_null=True)
    course_id = serializers.UUIDField(allow_null=True)
    course_name = serializers.CharField(allow_null=True)
    created_at = serializers.DateTimeField()
    success_count = serializers.IntegerField()
    failure_count = serializers.IntegerField()
    cancelled_count = serializers.IntegerField()
    pending_count = serializers.IntegerField()
    dismissed_count = serializers.IntegerField()
    resumable = serializers.BooleanField()
    retryable_count = serializers.IntegerField()


class BetaWhitelistSerializer(serializers.ModelSerializer):
    class Meta:
        model = BetaWhitelist
        fields = ["id", "email", "mode", "is_active", "created_at"]
        read_only_fields = ["id", "created_at"]


class WaitlistSerializer(serializers.ModelSerializer):
    class Meta:
        model = Waitlist
        fields = ["id", "email", "created_at"]
        read_only_fields = ["id", "created_at"]
