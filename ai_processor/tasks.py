"""
Scheduled grading-quality checks.

Two jobs, deliberately split by what they can and cannot detect:

nightly_grading_benchmark_replay
    Free and deterministic. Replays recorded model responses through the
    real pipeline and diffs the metrics against the committed baseline.
    Catches regressions in OUR code — a change to snapping, evidence
    enforcement, batching or arithmetic shows up immediately. By
    construction it CANNOT notice the model itself changing.

weekly_grading_benchmark_live
    Costs real credits. Grades the same fixed dataset against the live
    model, so it is the only thing that can detect the provider silently
    changing behaviour underneath us. Off unless ENABLE_AI_LIVE_QA is
    set, so a normal production worker logs the skip at INFO and no-ops.

Both create the benchmark's own teacher, plan, subscription and credits
in this database, so outside DEBUG both skip unless ENABLE_GRADING_BENCHMARK
is set (H2); the weekly one needs ENABLE_AI_LIVE_QA as well.

Both follow billing/tasks.py's live-QA conventions: max_retries=0
(a failure here is a signal to investigate, not a transient to paper
over) and ERROR-level logging naming the reproduction command.

The GitHub workflows (.github/workflows/: the tests, pre-commit, migration
safety and the dependency audit) do not run either benchmark, so Celery
Beat is where they are scheduled. The nightly replay could move to a
workflow: it needs no credentials and no database of its own.
"""

import json
import logging
from pathlib import Path

from celery import shared_task
from django.conf import settings

from AutoGrader import beat_locks
from AutoGrader.beat_locks import single_instance

logger = logging.getLogger(__name__)

BASELINE_PATH = (
    Path(__file__).resolve().parent / "benchmark" / "baselines" / ("baseline.json")
)


def live_qa_enabled():
    """Mirrors billing.stripe_live_qa.live_qa_enabled's posture."""
    return bool(getattr(settings, "ENABLE_AI_LIVE_QA", False))


def _refused(mode, exc):
    """H2: _resolve_user refused (outside DEBUG, ENABLE_GRADING_BENCHMARK
    unset). Nothing was written; the run is skipped, not failed."""
    logger.info(
        "Grading benchmark %s skipped: not enabled in this environment "
        "(set ENABLE_GRADING_BENCHMARK=True to run it here). %s",
        mode,
        exc,
    )
    return f"Grading benchmark {mode} skipped: not enabled in this environment."


def _run(mode):
    """Execute the benchmark and return (report, diff-or-None)."""
    from ai_processor.benchmark import runner, scoring
    from ai_processor.benchmark.dataset import IDENTICAL_ANSWER_PROBES, iter_all_errors
    from ai_processor.management.commands.grading_benchmark import (
        Command,
        compare_to_baseline,
    )

    problems = list(iter_all_errors())
    if problems:
        raise RuntimeError(
            "Benchmark dataset is internally inconsistent: " + "; ".join(problems)
        )

    user = Command()._resolve_user(mode, None)
    run = runner.execute_benchmark(user, mode=mode)
    report = scoring.score_run(run)
    report["consistency"] = scoring.check_consistency(run, IDENTICAL_ANSWER_PROBES)

    _record_history(run, report, mode)

    diff = None
    if BASELINE_PATH.exists():
        diff = compare_to_baseline(report, json.loads(BASELINE_PATH.read_text()))
    return report, diff


def _record_history(run, report, mode):
    """
    Persist this run to the history (and, for paid runs, the archive).

    Wrapped whole: these scheduled jobs exist to detect grading regressions,
    and the weekly one spends real credits. Failing a run because the
    bookkeeping broke would destroy the thing the job exists to produce, so
    every failure here is logged and swallowed.

    This matters more on the server than locally. Celery cannot commit to
    git, so the JSONL files it writes live only on that machine — the
    database mirror and the Cloudinary archive are what actually make a
    server-side run durable, and the archive carries its own history rows so
    the files can be rebuilt from it later.
    """
    from ai_processor.benchmark import archive, history

    try:
        run_record, question_records = history.record_run(run, report)
    except Exception:
        logger.exception("[Benchmark] Could not record run history.")
        return

    try:
        history.sync_to_database([run_record], question_records)
    except Exception:
        logger.warning(
            "[Benchmark] Could not mirror run history to the database.",
            exc_info=True,
        )

    url, error, local_path = archive.archive_run(
        run, report, run_record, question_records
    )
    if url or error:
        try:
            history.update_run_archive(
                run_record["run_id"], archive_url=url, archive_error=error
            )
            history.sync_to_database(
                [{**run_record, "archive_url": url, "archive_error": error}], []
            )
        except Exception:
            logger.warning(
                "[Benchmark] Could not record the archive result.", exc_info=True
            )
    if error:
        logger.warning(
            "[Benchmark] Run %s was not archived (%s). Local copy: %s",
            run_record["run_id"],
            error,
            local_path,
        )


def _escalate(mode, report, diff):
    """Log the outcome at a level matching how bad it is."""
    overall = report["overall"]
    summary = (
        f"{overall['questions']} questions, "
        f"exact={overall['exact_rate']}, "
        f"within-one-level={overall['within_one_level_rate']}, "
        f"bias={overall['mean_level_error']}"
    )

    if diff and diff["regressed"]:
        logger.error(
            "Grading benchmark (%s) REGRESSED against baseline: %s. Details: %s. "
            "Reproduce with: manage.py grading_benchmark --mode %s --baseline %s",
            mode,
            "; ".join(diff["lines"]),
            summary,
            mode,
            BASELINE_PATH,
        )
        return f"Grading benchmark {mode}: REGRESSION — {summary}"

    if report["errors"]:
        logger.error(
            "Grading benchmark (%s) had %d submission(s) fail outright: %s",
            mode,
            len(report["errors"]),
            report["errors"],
        )
        return f"Grading benchmark {mode}: {len(report['errors'])} run error(s)"

    logger.info("Grading benchmark (%s) OK: %s", mode, summary)
    return f"Grading benchmark {mode}: {summary}"


@shared_task(bind=True, max_retries=0)
@single_instance(max_hold=beat_locks.DAILY)
def nightly_grading_benchmark_replay(self):
    """
    Replay the benchmark against recorded responses. Free and
    deterministic — makes no model calls and writes no submission rows.
    But it does create the benchmark teacher, plan, subscription and
    credits (Command._resolve_user), so outside DEBUG it is skipped unless
    ENABLE_GRADING_BENCHMARK is set (H2).
    """
    from ai_processor.benchmark.runner import MODE_REPLAY, MissingRecordingError
    from ai_processor.management.commands.grading_benchmark import BenchmarkRefused

    try:
        report, diff = _run(MODE_REPLAY)
    except BenchmarkRefused as exc:
        return _refused(MODE_REPLAY, exc)
    except MissingRecordingError as exc:
        # Recordings go stale whenever the dataset or a prompt file
        # changes. That is a maintenance task, not a grading defect, so
        # it must not read as a quality regression.
        logger.warning(
            "Grading benchmark replay skipped — recordings are stale or "
            "missing (%s). Re-record with: manage.py grading_benchmark "
            "--mode record  (this makes real, billed calls).",
            exc,
        )
        return "Grading benchmark replay skipped: recordings stale."

    return _escalate(MODE_REPLAY, report, diff)


@shared_task(bind=True, max_retries=0)
@single_instance(max_hold=beat_locks.WEEKLY)
def weekly_grading_benchmark_live(self):
    """
    Grade the benchmark against the LIVE model and diff against baseline.

    This is the only check that can see the provider changing behaviour.
    It bills a real wallet, so it stays off unless explicitly enabled.
    """
    from ai_processor.benchmark.runner import MODE_LIVE

    if not live_qa_enabled():
        logger.info(
            "AI live QA is not enabled in this environment; skipping the "
            "weekly grading benchmark. (Set ENABLE_AI_LIVE_QA=True on a "
            "QA/staging worker.)"
        )
        return "Grading benchmark live skipped: not enabled in this environment."

    from ai_processor.management.commands.grading_benchmark import BenchmarkRefused

    try:
        report, diff = _run(MODE_LIVE)
    except BenchmarkRefused as exc:
        return _refused(MODE_LIVE, exc)
    return _escalate(MODE_LIVE, report, diff)


@shared_task(bind=True, max_retries=0)
@single_instance(max_hold=beat_locks.DAILY)
def delete_old_teacher_chat_messages(self):
    """Teacher chats are kept 12 months (ai_processor.chat_privacy)."""
    from ai_processor.chat_privacy import delete_old_teacher_chats

    return f"Teacher chat messages past 12 months: deleted {delete_old_teacher_chats()}"
