"""One schema restore per class for migration tests (owner 1B, 2026-12-03,
test speed).

A migration test migrates the test database back, runs a migration, and
must leave every app at its current leaf for the tests that follow. Each
test used to restore in its own tearDown: a full forward migration of every
rewound app, then a flush. When a class's tests use only rows they create
themselves and never read another test's rows, one restore and one flush at
the end of the class is enough: each test still starts by migrating back to
the state it needs (cheap when the class is already there).

Use it only for such tests. A test that proves the restore itself keeps its
own per-test restore.
"""

from django.core.management import call_command


class OneRestorePerClass:
    """Mixin for a TransactionTestCase. The class defines `restore_schema()`
    (a classmethod that migrates every app back to its current leaf)."""

    @classmethod
    def restore_schema(cls):
        raise NotImplementedError

    def _fixture_teardown(self):
        # No per-test flush: the schema may be behind the current models
        # here, and the class flushes once, after its restore.
        pass

    @classmethod
    def tearDownClass(cls):
        try:
            cls.restore_schema()
            for alias in cls._databases_names(  # type: ignore[attr-defined]
                include_mirrors=False
            ):
                # What TransactionTestCase._fixture_teardown does per test
                # (available_apps is None for these classes).
                call_command(
                    "flush",
                    verbosity=0,
                    interactive=False,
                    database=alias,
                    reset_sequences=False,
                    allow_cascade=False,
                    inhibit_post_migrate=False,
                )
        finally:
            super().tearDownClass()  # type: ignore[misc]
