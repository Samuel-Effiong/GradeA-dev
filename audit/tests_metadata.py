"""The metadata allow-list: what may enter `metadata`, `before` and `after`.

FR-A-04 / NFR-CMP-02: no student name, email or answer text in any log. The
data model says this is "enforced by the emitter's allow-list, not by
convention", so these tests feed it the things a careless call site would
send and check that none of them survive.
"""

from django.test import SimpleTestCase

from .enums import AuditAction
from .metadata import (
    ALLOWED_KEYS,
    MAX_BYTES,
    MAX_ITEM_STRING,
    MAX_KEYS,
    MAX_LIST_ITEMS,
    MAX_STRING,
    METADATA_ALLOWLIST,
    metadata_allowlist_for,
    sanitise,
    sanitise_metadata_for_action,
)

# Words that mean "this key carries a person's data or their work". No key
# containing one may ever be added to the allow-list.
FORBIDDEN_FRAGMENTS = (
    "name",
    "email",
    "answer",
    "text",
    "content",
    "body",
    "title",
    "phone",
    "address",
    "comment",
    "feedback",
    "note",
    "password",
    "token",
)


class AllowListTest(SimpleTestCase):
    def test_the_allow_list_is_not_empty_and_holds_only_lowercase_snake_case(self):
        self.assertGreater(len(ALLOWED_KEYS), 10)
        for key in ALLOWED_KEYS:
            self.assertRegex(key, r"^[a-z][a-z0-9_]{0,39}$")

    def test_no_allowed_key_names_a_person_or_their_work(self):
        for key in ALLOWED_KEYS:
            for fragment in FORBIDDEN_FRAGMENTS:
                with self.subTest(key=key, fragment=fragment):
                    self.assertNotIn(fragment, key)


class SanitiseTest(SimpleTestCase):
    def sample_key(self):
        return sorted(ALLOWED_KEYS)[0]

    def test_allowed_scalars_pass_through_unchanged(self):
        keys = sorted(ALLOWED_KEYS)[:5]
        given = dict(zip(keys, [3, "ok", True, None, 1.5], strict=True))
        clean, problems = sanitise(given)
        self.assertEqual(clean, given)
        self.assertEqual(problems, [])

    def test_none_and_empty_mean_no_metadata_and_no_problem(self):
        self.assertEqual(sanitise(None), ({}, []))
        self.assertEqual(sanitise({}), ({}, []))

    def test_an_unknown_key_is_dropped_and_named_in_the_problems(self):
        clean, problems = sanitise({self.sample_key(): 1, "verbosity": 9})
        self.assertEqual(clean, {self.sample_key(): 1})
        self.assertEqual(problems, [("verbosity", "not on the allow-list")])

    def test_a_key_that_looks_like_personal_data_is_dropped_before_it_is_reported(self):
        """A careless call site can pass a name as the KEY. It is never echoed
        into the problem list, which ends up in an operational log."""
        clean, problems = sanitise({"Jane O'Brien": 1, "kid@example.com": 2})
        self.assertEqual(clean, {})
        self.assertEqual(
            problems,
            [("<invalid-key>", "not on the allow-list")] * 2,
        )

    def test_a_non_string_key_is_dropped(self):
        clean, problems = sanitise({42: 1})
        self.assertEqual(clean, {})
        self.assertEqual(len(problems), 1)

    def test_a_nested_object_is_dropped(self):
        key = self.sample_key()
        clean, problems = sanitise({key: {"inner": 1}})
        self.assertEqual(clean, {})
        self.assertEqual(problems, [(key, "value is not a scalar or short list")])

    def test_a_list_of_scalars_up_to_the_limit_is_kept(self):
        key = self.sample_key()
        given = {key: list(range(MAX_LIST_ITEMS))}
        self.assertEqual(sanitise(given), (given, []))

    def test_a_longer_list_is_dropped(self):
        key = self.sample_key()
        clean, problems = sanitise({key: list(range(MAX_LIST_ITEMS + 1))})
        self.assertEqual(clean, {})
        self.assertEqual(problems, [(key, "list too long")])

    def test_a_list_holding_an_object_is_dropped(self):
        key = self.sample_key()
        clean, _ = sanitise({key: [{"a": 1}]})
        self.assertEqual(clean, {})

    def test_a_string_over_the_limit_is_dropped_so_answer_text_cannot_ride_along(self):
        key = self.sample_key()
        clean, problems = sanitise({key: "x" * (MAX_STRING + 1)})
        self.assertEqual(clean, {})
        self.assertEqual(problems, [(key, "string too long")])
        self.assertEqual(sanitise({key: "x" * MAX_STRING})[0], {key: "x" * MAX_STRING})

    def test_a_string_with_a_nul_byte_is_dropped(self):
        key = self.sample_key()
        self.assertEqual(
            sanitise({key: "a\x00b"}), ({}, [(key, "string contains a NUL byte")])
        )

    def test_a_list_item_over_its_limit_is_dropped(self):
        key = self.sample_key()
        clean, _ = sanitise({key: ["x" * (MAX_ITEM_STRING + 1)]})
        self.assertEqual(clean, {})

    def test_a_value_shaped_like_an_email_address_is_dropped_wherever_it_hides(self):
        key = self.sample_key()
        for value in ("kid@example.com", "contact: kid@example.com now"):
            with self.subTest(value=value):
                clean, problems = sanitise({key: value})
                self.assertEqual(clean, {})
                self.assertEqual(problems, [(key, "looks like an email address")])
        self.assertEqual(sanitise({key: ["fine", "kid@example.com"]})[0], {})

    def test_non_finite_numbers_are_dropped(self):
        key = self.sample_key()
        for value in (float("nan"), float("inf")):
            with self.subTest(value=value):
                self.assertEqual(sanitise({key: value})[0], {})

    def test_more_than_the_maximum_number_of_keys_is_dropped(self):
        keys = sorted(ALLOWED_KEYS)
        if len(keys) <= MAX_KEYS:
            self.skipTest("allow-list smaller than the key limit")
        clean, problems = sanitise({k: 1 for k in keys[: MAX_KEYS + 1]})
        self.assertEqual(clean, {})
        self.assertEqual(problems, [("*", "too many keys")])

    def test_a_value_that_is_not_an_object_is_dropped_whole(self):
        for value in ([("a", 1)], "text", 5):
            with self.subTest(value=value):
                clean, problems = sanitise(value)
                self.assertEqual(clean, {})
                self.assertEqual(problems, [("*", "not an object")])

    def test_the_serialised_size_is_bounded(self):
        keys = sorted(ALLOWED_KEYS)[:MAX_KEYS]
        big = {k: ["y" * MAX_ITEM_STRING] * MAX_LIST_ITEMS for k in keys}
        clean, problems = sanitise(big)
        self.assertEqual(clean, {})
        self.assertEqual(problems, [("*", "too large")])
        self.assertGreater(MAX_BYTES, 0)

    def test_the_input_is_never_modified(self):
        given = {self.sample_key(): 1, "verbosity": 2}
        copy = dict(given)
        sanitise(given)
        self.assertEqual(given, copy)


class PerActionAllowListTest(SimpleTestCase):
    """03a_data_model.md 2.1: metadata is "enforced by the emitter's
    allow-list" PER ACTION, not just by the shared key pool above."""

    def test_every_action_has_an_entry(self):
        """No action silently falls through to an unbounded default - an
        action with no call site yet gets an explicit empty set, not a
        missing dict key that `metadata_allowlist_for` happens to paper over."""
        for action in AuditAction.values:
            with self.subTest(action=action):
                self.assertIn(action, METADATA_ALLOWLIST)

    def test_every_per_action_key_is_also_in_the_shared_pool(self):
        """The per-action list can only narrow ALLOWED_KEYS, never widen it -
        a key cannot be opened up for one action while skipping the generic
        shape/PII rules `sanitise` enforces on every key."""
        for action, keys in METADATA_ALLOWLIST.items():
            for key in keys:
                with self.subTest(action=action, key=key):
                    self.assertIn(key, ALLOWED_KEYS)

    def test_metadata_allowlist_for_an_unmapped_action_is_empty(self):
        self.assertEqual(metadata_allowlist_for("NOT_A_REAL_ACTION"), frozenset())

    def test_a_key_valid_globally_but_not_for_this_action_is_dropped(self):
        """`credits` is a real, PII-safe key (CREDIT_TRANSACTION carries it) -
        but it says nothing meaningful about a login, so AUTH_LOGIN must not
        accept it even though `sanitise` alone would let it through."""
        self.assertIn("credits", ALLOWED_KEYS)
        self.assertNotIn("credits", METADATA_ALLOWLIST[AuditAction.AUTH_LOGIN])
        clean, problems = sanitise_metadata_for_action(
            AuditAction.AUTH_LOGIN, {"credits": 5}
        )
        self.assertEqual(clean, {})
        self.assertEqual(problems, [("credits", "not allowed for this action")])

    def test_a_key_valid_for_this_action_passes_through(self):
        clean, problems = sanitise_metadata_for_action(
            AuditAction.CREDIT_TRANSACTION, {"credits": 5, "ledger_type": "DEBIT"}
        )
        self.assertEqual(clean, {"credits": 5, "ledger_type": "DEBIT"})
        self.assertEqual(problems, [])

    def test_an_action_with_an_empty_allow_list_accepts_no_metadata(self):
        # Was LIBRARY_ADD before D/F2 S7 gave it a call site and keys.
        self.assertEqual(METADATA_ALLOWLIST[AuditAction.DEPARTMENT_CREATE], frozenset())
        clean, problems = sanitise_metadata_for_action(
            AuditAction.DEPARTMENT_CREATE, {"course_id": "x"}
        )
        self.assertEqual(clean, {})
        self.assertEqual(problems, [("course_id", "not allowed for this action")])

    def test_a_key_that_fails_the_generic_rules_is_dropped_before_the_per_action_check(
        self,
    ):
        """A malformed value never gets a free pass just because its key is on
        an action's allow-list."""
        self.assertIn("credits", METADATA_ALLOWLIST[AuditAction.CREDIT_TRANSACTION])
        clean, problems = sanitise_metadata_for_action(
            AuditAction.CREDIT_TRANSACTION, {"credits": "x" * (MAX_STRING + 1)}
        )
        self.assertEqual(clean, {})
        self.assertEqual(problems, [("credits", "string too long")])

    def test_none_and_empty_mean_no_metadata_and_no_problem(self):
        self.assertEqual(
            sanitise_metadata_for_action(AuditAction.AUTH_LOGIN, None), ({}, [])
        )
        self.assertEqual(
            sanitise_metadata_for_action(AuditAction.AUTH_LOGIN, {}), ({}, [])
        )


class QuestionScoresShapeTest(SimpleTestCase):
    """Owner 2026-12-02 (Q4 = B): `question_scores` is the one key that may
    hold an object: question number -> a number, flat, nothing else."""

    KEY = "question_scores"

    def test_a_flat_map_of_numbers_is_kept(self):
        given = {self.KEY: {"1": 6, "2a": 4.5, "3": 0}}
        self.assertEqual(sanitise(given), (given, []))

    def test_any_other_key_still_refuses_an_object(self):
        key = sorted(ALLOWED_KEYS)[0]
        self.assertEqual(sanitise({key: {"1": 6}})[0], {})

    def test_anything_but_a_number_is_refused(self):
        for value in ("six", True, None, [6], {"a": 1}, float("nan")):
            with self.subTest(value=value):
                clean, problems = sanitise({self.KEY: {"1": value}})
                self.assertEqual(clean, {})
                self.assertEqual(problems[0][0], self.KEY)

    def test_a_long_or_email_shaped_question_number_is_refused(self):
        for label in ("q" * 33, "kid@example.com", "a\x00b", ""):
            with self.subTest(label=label):
                self.assertEqual(sanitise({self.KEY: {label: 1}})[0], {})

    def test_more_questions_than_a_list_may_hold_are_refused(self):
        many = {str(n): 1 for n in range(MAX_LIST_ITEMS + 1)}
        self.assertEqual(sanitise({self.KEY: many})[0], {})
