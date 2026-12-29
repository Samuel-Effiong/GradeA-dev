import datetime
import logging
import os
import uuid

from django.contrib.auth.base_user import BaseUserManager
from django.contrib.auth.models import AbstractUser
from django.db import models, transaction
from django.db.models import F, UniqueConstraint
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from encrypted_model_fields.fields import EncryptedCharField

from ai_processor.strictness import Strictness
from AutoGrader.image_formats import to_profile_webp
from lessons.models import GradeLevel
from users.services import OTPManager

otp_manager = OTPManager()
logger = logging.getLogger(__name__)

# How long an invite/renewal activation_token (a 6-digit code, by design -
# short enough for a teacher or school admin to read out or a student to
# retype from memory) stays valid. Previously 7 days with no throttle on
# the verify endpoint, which made the 1,000,000-value code space brute-
# forceable well within its lifetime for a known email. The verify endpoint
# is now throttled (see users.throttling.VerifyEmailThrottle) - this cuts
# the attack window on top of that, while staying long enough that a
# legitimate invite sitting unread for most of a day still works. A user
# who misses the window can always request a fresh code via the existing
# renew-token flow.
#
# NOTE: the "expires in 7 days"/"24 hours" wording in the invite email
# templates (classrooms/views.py, billing/license_service.py) is a literal
# string, not derived from this constant - update both together.
ACTIVATION_TOKEN_VALIDITY = timezone.timedelta(hours=24)


# Create your models here.
class CustomUserManager(BaseUserManager):
    def create_user(self, email, password=None, save=True, **extra_fields):
        """Create and save a user with the given email and password"""
        if not email:
            raise ValueError(_("The Email must be set"))

        email = self.normalize_email(email)
        user = self.model(email=email, **extra_fields)
        user.set_password(password)
        if save:
            user.save(using=self._db)

        return user

    def create_superuser(self, email, password=None, **extra_fields):
        """Create and save a superuser with the given email and password"""
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        extra_fields.setdefault("is_active", True)

        if extra_fields.get("is_staff") is not True:
            raise ValueError(_("Superuser must have is_staff=True"))
        if extra_fields.get("is_superuser") is not True:
            raise ValueError(_("Superuser must have is_superuser=True"))

        return self.create_user(email, password, **extra_fields)


class UserTypes(models.TextChoices):
    STUDENT = "STUDENT", "Student"
    TEACHER = "TEACHER", "Teacher"
    SCHOOL_ADMIN = "SCHOOL_ADMIN", "School Admin"
    SUPER_ADMIN = "SUPER_ADMIN", "Super Admin"


def get_user_name(instance, fname):
    _, ext = os.path.splitext(fname)
    email_name = instance.email.split("@")[0]
    return f"profile_pics/{instance.id}/{email_name}_{datetime.date.today()}_{ext}"


class RegistrationMethod(models.TextChoices):
    EMAIL = "EMAIL", _("Email")
    GOOGLE = "GOOGLE", _("Google")
    FACEBOOK = "FACEBOOK", _("Facebook")
    TWITTER = "TWITTER", _("Twitter")


# Create your models here.
class CustomUser(AbstractUser):
    # How many wrong passwords may be submitted before login is frozen for
    # this account, and how long that freeze lasts. Mirrors
    # PasswordResetOTP's attempts/locked_until pattern below - without this,
    # the per-IP LoginThrottle is the only defense, and an attacker who
    # spreads guesses across IPs (or a botnet) can brute-force one account's
    # password at effectively unlimited speed.
    MAX_LOGIN_ATTEMPTS = 5
    LOGIN_LOCKOUT_DURATION = timezone.timedelta(minutes=15)

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = ["first_name", "last_name"]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    school = models.ForeignKey(
        "classrooms.School",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="users",
    )

    email = models.EmailField(unique=True)
    middle_name = models.CharField(max_length=255, null=True, blank=True, default="")
    user_type = models.CharField(
        max_length=20,
        choices=UserTypes.choices,
        default=UserTypes.TEACHER,
    )
    username = None
    is_active = models.BooleanField(
        _("active"),
        default=False,
        help_text=_(
            "Designates whether this user should be treated as active. "
            "Unselect this instead of deleting accounts."
        ),
    )
    bio = models.TextField(blank=True, null=True)
    profile_image = models.ImageField(upload_to=get_user_name, null=True, blank=True)
    profile_image_url = models.CharField(max_length=255, null=True, blank=True)

    objects = CustomUserManager()

    activation_token = models.CharField(
        _("Activation Token"), max_length=64, null=True, blank=True, db_index=True
    )
    activation_expires = models.DateTimeField(
        _("Activation Expires"),
        null=True,
        blank=True,
    )
    email_verified_at = models.DateTimeField(blank=True, null=True)
    registration_method = models.CharField(
        max_length=20,
        choices=RegistrationMethod.choices,
        default=RegistrationMethod.EMAIL,
    )

    failed_login_attempts = models.PositiveSmallIntegerField(default=0, db_default=0)
    locked_until = models.DateTimeField(null=True, blank=True)
    # H-34: set when a super admin locks this account's sign-in; null means
    # not locked. Separate from is_active, which the mailbox roads switch on
    # (verify, Google) and which rosters show. users.sign_in_lock writes it.
    admin_locked_at = models.DateTimeField(null=True, blank=True)

    # Session epoch (AUTHZ-T1/T2). Every issued token carries the epoch it was
    # minted under (users.tokens.EPOCH_CLAIM) and users.authentication rejects
    # a token whose epoch differs from this. It is bumped on any credential
    # change (set_password / set_unusable_password), which kills every live
    # access AND refresh token for the user at once. Logout ends one session
    # only (H-276, RevokedSession below). A token with no claim (minted
    # before this existed) counts as epoch 0.
    token_epoch = models.PositiveIntegerField(default=0, db_default=0)

    must_change_password = models.BooleanField(
        default=False,
        db_default=False,
        help_text=_(
            "True for an account whose current password was generated by "
            "the system (e.g. a school-license teacher invite) rather than "
            "chosen by the user. Not enforced server-side - the frontend "
            "reads this (see CustomUserSerializer) to show a nudge to "
            "change it."
        ),
    )

    def get_full_name(self):
        """
        Return the first_name plus the middle_name plus the last_name, with a space in between.
        """
        names = [self.first_name, self.middle_name, self.last_name]
        return " ".join(name.strip() for name in names if name and name.strip())

    def __str__(self):
        return self.get_full_name()

    class Meta:
        ordering = ("first_name", "last_name", "email")
        verbose_name = "User"
        verbose_name_plural = "Users"

    def is_student(self):
        return self.user_type == UserTypes.STUDENT

    def is_teacher(self):
        """Love God"""
        return self.user_type == UserTypes.TEACHER

    def is_real_super_admin(self):
        """H-19: a super admin has BOTH user_type SUPER_ADMIN and is_superuser.
        A half-set-up account (is_superuser unticked) is not one: it is metered
        and refused like any other non-student."""
        return bool(self.is_superuser and self.user_type == UserTypes.SUPER_ADMIN)

    def is_beta_eligible(self):
        """Beta access is restricted to teacher accounts."""
        return self.user_type == UserTypes.TEACHER

    def get_active_subscription(self):
        """
        Unified method to get the user's active subscription, handling both types.

        For INDIVIDUAL subscriptions: Returns the user's active UserSubscription
        For LICENSE subscriptions: Returns the active LicenseSubscription via SchoolCreditAllocation
        For users with no subscription: Returns None

        Returns:
            Union[UserSubscription, LicenseSubscription, None]
        """
        # Check if user is under an active License
        if self.is_teacher():
            active_allocation = (
                self.school_credit_allocations.select_related("license_subscription")
                .filter(
                    is_active=True,
                    license_subscription__is_active=True,
                )
                .first()
            )
            if active_allocation:
                return active_allocation.license_subscription

        # Check for personal UserSubscription
        active_subscription = self.subscriptions.filter(is_active=True).first()
        return active_subscription

    @property
    def subscription_type(self):
        """
        Returns the subscription type for this user.

        Returns:
            str: "LICENSE", "INDIVIDUAL", or None
        """
        subscription = self.get_active_subscription()
        if subscription is None:
            return None

        from billing.models import LicenseSubscription

        if isinstance(subscription, LicenseSubscription):
            return "LICENSE"
        return "INDIVIDUAL"

    def is_under_license(self):
        """
        Checks if user is currently enrolled under a school license.

        Returns:
            bool: True if user is under active license, False otherwise
        """
        return self.subscription_type == "LICENSE"

    def get_teacher_monthly_allocation(self):
        """
        Gets the monthly credit allocation for this teacher.

        For INDIVIDUAL: Returns plan's monthly_credits
        For LICENSE: Returns SchoolCreditAllocation's monthly_allocation
        For no subscription: Returns 0

        Returns:
            int: Raw credits (display value × 1000), or 0 if no subscription
        """
        subscription = self.get_active_subscription()
        if subscription is None:
            return 0

        from billing.models import LicenseSubscription

        if isinstance(subscription, LicenseSubscription):
            # User is under License, get their allocation
            allocation = self.school_credit_allocations.filter(
                license_subscription=subscription, is_active=True
            ).first()
            return allocation.monthly_allocation if allocation else 0

        # User has INDIVIDUAL subscription
        return subscription.plan.monthly_credits or 0

    def renew_activation_token(self):
        """Renew the activation token and extend expiration."""
        self.activation_token = otp_manager.generate_otp()

        if self.user_type == UserTypes.STUDENT:
            self.activation_expires = timezone.now() + ACTIVATION_TOKEN_VALIDITY
        else:
            raise ValueError(
                "Activation token renewal is only for students. Use OTP (VERIFY_EMAIL) endpoint for teachers."
            )
        self.save()
        return self.activation_token

    def is_account_locked(self):
        return bool(self.locked_until and timezone.now() < self.locked_until)

    @property
    def is_admin_locked(self):
        """H-34: a super admin locked this account's sign-in."""
        return self.admin_locked_at is not None

    # ---- session epoch -------------------------------------------------
    # The bump is an F() expression, so concurrent credential changes cannot
    # lose an increment, and it is applied by whichever save() persists the
    # password: save() adds the column to update_fields (the several
    # save(update_fields=["password", ...]) callers would otherwise silently
    # skip it) and reloads the real value afterwards.
    _epoch_bump_pending = False
    _rehashing = False

    def _queue_epoch_bump(self):
        # A brand-new row starts at 0; there is nothing to revoke, and an
        # F() cannot be used in an INSERT.
        if not self._state.adding and not self._rehashing:
            self.token_epoch = F("token_epoch") + 1
            self._epoch_bump_pending = True

    def set_password(self, raw_password):
        super().set_password(raw_password)
        self._queue_epoch_bump()

    def set_unusable_password(self):
        super().set_unusable_password()
        self._queue_epoch_bump()

    def check_password(self, raw_password):
        # Django re-hashes a password with an outdated hasher on a successful
        # check by calling set_password() + save(update_fields=["password"]).
        # That is not a credential change, and bumping here would sign the
        # user out of every device at the moment they log in.
        self._rehashing = True
        try:
            return super().check_password(raw_password)
        finally:
            self._rehashing = False

    # Epic F1: the values this instance had when it was loaded, to decide
    # cheaply whether a save could end department memberships. They only say
    # whether to look; what is ended is decided by the stored state.
    _loaded_school_id = None
    _loaded_user_type = None

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        instance._loaded_school_id = instance.__dict__.get("school_id")
        instance._loaded_user_type = instance.__dict__.get("user_type")
        return instance

    def _department_reap_arguments(self, update_fields):
        """(school, type) to judge memberships by, or None when this save
        cannot end any (R2): the field is not written, the stored school was
        null, or a teacher stays a teacher."""
        if self._state.adding:
            return None
        writes = update_fields is None
        fields = set(update_fields or ())
        school_written = writes or bool(fields & {"school", "school_id"})
        type_written = writes or "user_type" in fields
        school_changes = (
            school_written
            and self._loaded_school_id is not None
            and self._loaded_school_id != self.school_id
        )
        leaves = (
            type_written
            and self._loaded_user_type == UserTypes.TEACHER
            and self.user_type != UserTypes.TEACHER
        )
        if not (school_changes or leaves):
            return None
        from departments.service import KEEP

        return (
            self.school_id if school_written else KEEP,
            self.user_type if type_written else KEEP,
        )

    def save(self, *args, **kwargs):
        reap = self._department_reap_arguments(kwargs.get("update_fields"))
        if reap is None:
            self._save_account(*args, **kwargs)
        else:
            from departments.service import SOURCE_ACCOUNT_CHANGE, end_memberships

            with transaction.atomic():
                CustomUser.objects.select_for_update().filter(pk=self.pk).first()
                end_memberships(self.pk, reap[0], reap[1], source=SOURCE_ACCOUNT_CHANGE)
                self._save_account(*args, **kwargs)
        self._loaded_school_id = self.__dict__.get("school_id")
        self._loaded_user_type = self.__dict__.get("user_type")

    def _save_account(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        # H-270: a newly assigned picture is not in storage yet; store it as
        # WebP with no metadata. A save that keeps the picture finds it
        # committed and leaves it alone.
        if self.profile_image and not self.profile_image._committed:
            webp = to_profile_webp(self.profile_image)
            self.profile_image = webp
        if self._epoch_bump_pending and update_fields is not None:
            kwargs["update_fields"] = set(update_fields) | {"token_epoch"}
        super().save(*args, **kwargs)
        if self._epoch_bump_pending:
            self._epoch_bump_pending = False
            self.refresh_from_db(fields=["token_epoch"])

    def revoke_all_sessions(self):
        """Invalidate every token issued so far (logout, credential change)."""
        CustomUser.objects.filter(pk=self.pk).update(token_epoch=F("token_epoch") + 1)
        self.refresh_from_db(fields=["token_epoch"])

    def register_failed_login(self):
        """
        Record a wrong-password attempt, freezing login once the budget
        runs out.

        The increment uses an F() expression and a single UPDATE so
        concurrent failed attempts against the same account (e.g. a
        multi-threaded brute-force) count correctly instead of losing
        increments to a read-modify-write race.
        """
        CustomUser.objects.filter(pk=self.pk).update(
            failed_login_attempts=F("failed_login_attempts") + 1
        )
        self.refresh_from_db(fields=["failed_login_attempts", "locked_until"])

        if (
            self.failed_login_attempts >= self.MAX_LOGIN_ATTEMPTS
            and not self.is_account_locked()
        ):
            self.locked_until = timezone.now() + self.LOGIN_LOCKOUT_DURATION
            CustomUser.objects.filter(pk=self.pk).update(locked_until=self.locked_until)

    def reset_login_lockout(self):
        """Clear the failure counter, called on every successful login."""
        if self.failed_login_attempts == 0 and self.locked_until is None:
            return
        self.failed_login_attempts = 0
        self.locked_until = None
        CustomUser.objects.filter(pk=self.pk).update(
            failed_login_attempts=0, locked_until=None
        )


class RevokedSession(models.Model):
    """H-276: one signed-out browser/device session.

    Every sign-in stamps a session id (users.tokens.SESSION_CLAIM) on its
    tokens and keeps it across refreshes. Logout records that id here, and
    users.authentication / the refresh serializer reject any token carrying
    it, so logging out of one browser leaves the user's other browsers and
    devices signed in. A revoked session can mint nothing new (its refresh
    token is blacklisted), so rows older than the refresh lifetime are
    pruned at logout (users.tokens.revoke_session).
    """

    sid = models.UUIDField(primary_key=True)
    user = models.ForeignKey(
        CustomUser, on_delete=models.CASCADE, related_name="revoked_sessions"
    )
    revoked_at = models.DateTimeField(default=timezone.now, db_index=True)

    def __str__(self):
        return f"RevokedSession({self.sid})"


class UserGoogleCredentials(models.Model):
    user = models.OneToOneField(
        CustomUser, on_delete=models.CASCADE, related_name="google_credentials"
    )
    access_token = EncryptedCharField(max_length=1024)
    refresh_token = EncryptedCharField(max_length=1024, null=True, blank=True)
    token_expiry = models.DateTimeField()
    scopes = models.TextField(blank=True, null=True)

    def __str__(self):
        return f"{self.user.email}'s Google Credentials"


class ThemeType(models.TextChoices):
    LIGHT = "LIGHT", "Light"
    DARK = "DARK", "Dark"
    SYSTEM = "SYSTEM", "System"


class Settings(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.OneToOneField(CustomUser, on_delete=models.CASCADE)
    theme = models.CharField(
        max_length=20, default=ThemeType.SYSTEM, choices=ThemeType.choices
    )

    # Email Notifications
    notify_student_submission = models.BooleanField(
        default=False, null=True, blank=True
    )
    notify_weekly_summary = models.BooleanField(default=False, null=True, blank=True)
    notify_assignment_due_reminder = models.BooleanField(
        default=False, null=True, blank=True
    )
    notify_grading_complete = models.BooleanField(default=False, null=True, blank=True)
    notify_assignment_edited = models.BooleanField(default=False, null=True, blank=True)
    notify_new_assignment_posted = models.BooleanField(
        default=False, null=True, blank=True
    )
    notify_teacher_activity_alerts = models.BooleanField(
        default=False, null=True, blank=True
    )
    notify_at_risk_student_alerts = models.BooleanField(
        default=False, null=True, blank=True
    )

    #: D/F2 S4 (BE-D-03, Q4 A revised): the teacher's grade-level setting.
    #: The create-with-AI form is pre-filled from it and saves the chosen
    #: grade back here on every request.
    default_grade_level = models.CharField(
        max_length=16, choices=GradeLevel.choices, null=True, blank=True
    )
    #: Epic I-2 push 2 (BE-I-03): the teacher's own default strictness,
    #: used for their courses' runs when neither the assignment nor the
    #: course sets one. Null: not set (the system default, Standard).
    default_strictness = models.CharField(
        max_length=16, choices=Strictness.choices, null=True, blank=True
    )


class UserActivity(models.Model):
    user = models.ForeignKey(
        CustomUser, on_delete=models.CASCADE, related_name="activities"
    )
    timestamp = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name_plural = "User Activities"
        ordering = ["-timestamp"]

    def __str__(self):
        return f"{self.user.email} active at {self.timestamp}"


class SignInDay(models.Model):
    """A teacher signed in on this UTC day (feature adoption, owner
    2026-12-16, 2C/3B). One row per teacher per day, written by
    users.services.record_sign_in_day from stamp_last_login, so every
    sign-in road records it. Teachers only. Kept 13 months (7A,
    users.tasks.delete_old_sign_in_days)."""

    user = models.ForeignKey(
        CustomUser, on_delete=models.CASCADE, related_name="sign_in_days"
    )
    day = models.DateField(db_index=True)

    class Meta:
        constraints = [
            UniqueConstraint(fields=["user", "day"], name="users_signinday_once")
        ]
        ordering = ["-day"]

    def __str__(self):
        return f"{self.user_id} signed in on {self.day}"


class PasswordResetOTP(models.Model):
    # How many wrong codes may be submitted before this OTP stops being
    # usable at all, and how long that freeze lasts. Without these, the
    # 15-minute validity window is a brute-force budget: a short numeric
    # code plus unlimited attempts is an account-takeover path.
    MAX_ATTEMPTS = 5
    LOCKOUT_DURATION = timezone.timedelta(minutes=30)

    user = models.OneToOneField(CustomUser, on_delete=models.CASCADE)
    code = models.CharField(
        max_length=100, unique=True, null=True, blank=True, db_index=True
    )
    created_at = models.DateTimeField(auto_now_add=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    locked_until = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            UniqueConstraint(
                fields=["user", "code"], name="password_reset_unique_user_code_per_user"
            )
        ]

    def is_valid(self):
        return (timezone.now() - self.created_at) < timezone.timedelta(minutes=15)

    def is_locked(self):
        return bool(self.locked_until and timezone.now() < self.locked_until)

    def register_failure(self):
        """Record a wrong-code guess, freezing the OTP once the budget runs out.

        Single UPDATE with F(), like CustomUser.register_failed_login: a
        read-modify-write here lets parallel wrong guesses all read the same
        count and write count+1, so a burst gets far more than MAX_ATTEMPTS
        evaluations.
        """
        type(self).objects.filter(pk=self.pk).update(attempts=F("attempts") + 1)
        self.refresh_from_db(fields=["attempts", "locked_until"])
        if self.attempts >= self.MAX_ATTEMPTS and not self.is_locked():
            self.locked_until = timezone.now() + self.LOCKOUT_DURATION
            type(self).objects.filter(pk=self.pk).update(locked_until=self.locked_until)
            # The only signal that someone is burning a victim's reset budget
            # (recovery denial, see AUTHZ-L2). user id only, no email or code.
            logger.warning(
                "password_reset_otp_locked",
                extra={"user_id": str(self.user_id), "attempts": self.attempts},
            )

    def generate_code(self):
        """Issue a fresh code, or return None if the account is locked.

        The guess budget belongs to the ACCOUNT, not to a code, so asking for
        a new code must not refill it (AUTHZ-L2: it used to, which turned the
        per-IP OTPRequestThrottle into the only thing between an attacker and
        a 6-digit code). Rules:

        - locked: no new code, lock untouched. The caller answers exactly as
          it does when it sends, so this is not an enumeration signal.
        - lock expired: budget refilled. This is the recovery route for a
          legitimate user who mistyped too often.
        - otherwise attempts are carried forward, except when the previous
          code has already expired (a stale partial count should not haunt a
          reset started much later).
        The row is locked for the read so a concurrent register_failure
        cannot interleave with the decision.
        """
        with transaction.atomic():
            row = type(self).objects.select_for_update().get(pk=self.pk)
            if row.is_locked():
                self.attempts = row.attempts
                self.locked_until = row.locked_until
                return None
            if row.locked_until is not None or not row.is_valid():
                row.attempts = 0
                row.locked_until = None
            row.code = otp_manager.generate_otp()
            # created_at is the code's issue time (is_valid measures 15 min
            # from it); auto_now_add only stamped the first issue, so a code
            # re-sent later arrived already expired.
            row.created_at = timezone.now()
            row.save()
        self.code = row.code
        self.attempts = row.attempts
        self.locked_until = row.locked_until
        self.created_at = row.created_at
        return self.code

    def __str__(self):
        return f"OTP for {self.user.email}"


class PasswordChangeOTP(models.Model):
    user = models.OneToOneField(CustomUser, on_delete=models.CASCADE)
    code = models.CharField(
        max_length=100, unique=True, null=True, blank=True, db_index=True
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            UniqueConstraint(
                fields=["user", "code"],
                name="password_change_unique_user_code_per_user",
            )
        ]

    def is_valid(self):
        # A simple check for a 5-minute validity period
        return (timezone.now() - self.created_at) < timezone.timedelta(minutes=5)

    def generate_code(self):
        # Generate a 6-digit numeric OTP
        self.code = otp_manager.generate_otp()
        self.save()

        return self.code


class ConcurrentUserSnapshot(models.Model):
    timestamp = models.DateTimeField(default=timezone.now)
    concurrent_users = models.PositiveIntegerField()

    class Meta:
        ordering = ["-timestamp"]


class AccessMode(models.TextChoices):
    BETA = "BETA", "Beta"
    WAITLIST = "WAITLIST", "Waitlist"


class BetaWhitelist(models.Model):
    id = models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True)
    email = models.EmailField(unique=True)
    is_active = models.BooleanField(default=True)
    mode = models.CharField(
        max_length=20,
        choices=AccessMode.choices,
        default=AccessMode.BETA,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.email} - {'Active' if self.is_active else 'Inactive'}"

    class Meta:
        verbose_name_plural = "Beta Whitelist"

    @classmethod
    def add_beta_user(cls, email):
        return cls.objects.create(email=email)

    @classmethod
    def remove_beta_user(cls, email):
        return cls.objects.filter(email=email).delete()


class Waitlist(models.Model):
    id = models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True)
    email = models.EmailField(unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.email} - {self.created_at}"

    class Meta:
        verbose_name_plural = "Waitlist"

    @classmethod
    def add_waitlist_user(cls, email):
        return cls.objects.create(email=email)

    def transfer_to_whitelist(self):
        user = BetaWhitelist.objects.create(email=self.email, mode=AccessMode.WAITLIST)
        self.delete()
        return user
