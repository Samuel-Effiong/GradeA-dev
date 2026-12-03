# CI split: notes

- Known quirk, not caused by the split: `AutoGrader.tests_reason_codes` and `AutoGrader.tests_codederror_serialization` run on their own together give 2 failures and 4 errors (Ran 73), the same on beta 14b563a8e without this change; both pass inside part 2 and in the full run, so the split does not hit it.
