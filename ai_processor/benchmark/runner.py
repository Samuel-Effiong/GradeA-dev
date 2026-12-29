"""
Executes the benchmark dataset through the real grading pipeline.

Three modes:

    live    real OpenRouter calls, real credits. Produces the accuracy
            numbers.
    record  a live run that also captures every model response to
            recordings/, so it can be replayed for free afterwards.
    replay  no network, no credits, fully deterministic. Serves recorded
            responses. This is what the nightly job runs, and it catches
            regressions in OUR code — by construction it cannot detect
            the model itself changing.

## Why it does not create StudentSubmission rows by default

classrooms/signals.py::update_student_course_final_grade fires on every
submission save and recalculates the enrolled student's course final
grade. Persisting benchmark submissions into a production database would
therefore corrupt real students' grades. The default path calls
`extract_grade_with_retry` directly and touches no submission tables at
all. `--persist` opts into the full grade_engine path for local runs
where exercising persistence is the point.

## Replay keying

Recorded responses are keyed by a hash of what actually determines a
model reply: the system prompt, the user prompt, and the model override
(the second-opinion pass reuses the same batch prompt with a different
model, so the override must be part of the key). A prompt with no
recording raises rather than silently falling through to a live call —
a replay that quietly costs money would be worse than a failing one.
"""

import gzip
import hashlib
import json
import time
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.test import override_settings

from ai_processor.benchmark import submissions as submissions_module
from ai_processor.benchmark.dataset import ASSIGNMENTS, STUDENTS

RECORDINGS_DIR = Path(__file__).resolve().parent / "recordings"

MODE_LIVE = "live"
MODE_RECORD = "record"
MODE_REPLAY = "replay"
MODES = (MODE_LIVE, MODE_RECORD, MODE_REPLAY)


class MissingRecordingError(RuntimeError):
    """Replay was asked for a prompt that was never recorded."""


class CostCeilingReached(RuntimeError):
    """A billed call was refused: the run's dollar ceiling would be passed.

    Raised from inside the model call, where the grading code's own retry
    may catch it; the tape stays stopped, so every later call is refused
    too and execute_benchmark ends the run after the current paper.
    """


def _content_part_text(item):
    """
    Flatten ONE content part to a string that distinguishes it from every
    other content part the pipeline can emit.

    Text parts contribute their own text, exactly as they always have —
    that path is deliberately byte-identical to the pre-image behaviour so
    existing recordings of text-only prompts keep their keys.

    Image parts are the reason this function exists. They carry no "text"
    key, so the previous fallback (`item.get("type")`) hashed every image
    in the codebase to the same four-letter string "image_url". For
    grading that was harmless by luck: _question_image_content_blocks
    emits a "Image for question N:" text part before each image, so the
    surrounding text still separated the prompts. For ANSWER extraction it
    is not harmless at all — a submission is a bare list of page images
    plus an assignment-context string that is IDENTICAL for every student
    sitting the same assignment. Two different students would therefore
    collapse onto one recording key, and replay would serve student A's
    answers as student B's. That is a silently wrong benchmark, which is
    worse than no benchmark.

    The image's URL is hashed rather than included verbatim: uploaded
    pages arrive as base64 `data:` URIs (see
    AssignmentProcessingService.prepare_ai_content) that run to megabytes
    each, and a 20-page submission would otherwise build a ~10MB
    intermediate string per key computation.
    """
    if not isinstance(item, dict):
        return str(item)

    text = item.get("text")
    if text:
        return text

    part_type = item.get("type") or ""
    if part_type == "image_url":
        url = item.get("image_url")
        url = url.get("url", "") if isinstance(url, dict) else str(url or "")
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
        return f"image_url:{digest}"

    return part_type


def _prompt_text(prompt):
    """
    Flatten a prompt argument to text for hashing.

    Prompts are either a plain string or the OpenAI content-part list
    ([{"type": "text", "text": ...}, {"type": "image_url", ...}]); both
    appear in the pipeline. See _content_part_text for how each part is
    reduced, and why images cannot be reduced to their type alone.
    """
    if prompt is None:
        return ""
    if isinstance(prompt, str):
        return prompt
    if isinstance(prompt, list):
        return "\n".join(_content_part_text(item) for item in prompt)
    return str(prompt)


def request_key(system_prompt, user_prompt, override_model=None):
    digest = hashlib.sha256()
    digest.update(_prompt_text(system_prompt).encode("utf-8"))
    digest.update(b"\x00")
    digest.update(_prompt_text(user_prompt).encode("utf-8"))
    digest.update(b"\x00")
    digest.update((override_model or "").encode("utf-8"))
    return digest.hexdigest()[:32]


def _fake_response(payload):
    """Rebuild the minimal response object the pipeline actually reads."""
    response = MagicMock()
    response.choices = [MagicMock()]
    response.choices[0].message.content = payload["content"]
    response.choices[0].message.tool_calls = None
    response.usage.total_tokens = payload.get("total_tokens", 0)
    response.model = payload.get("model") or "replay"
    return response


class _Tape:
    """Records and/or replays __ai_model responses."""

    def __init__(self, mode, directory=RECORDINGS_DIR, cost_ceiling_usd=None):
        self.mode = mode
        self.directory = Path(directory)
        self.entries = {}
        self.tokens = 0
        self.calls = 0
        # Epic I-2 push 2 (owner, 2026-12-27): a hard dollar stop for a
        # billed run. The provider's own usage.cost is summed as the run
        # goes; a call is refused when the total plus the dearest call so
        # far would pass the ceiling, so the ceiling is never crossed by
        # more than nothing. A billed reply with no readable cost stops
        # the run: spend that cannot be counted cannot be capped.
        self.cost_ceiling_usd = (
            None if cost_ceiling_usd is None else Decimal(str(cost_ceiling_usd))
        )
        self.cost_usd = Decimal("0")
        self.dearest_call_usd = Decimal("0")
        self.stopped = None
        # Keys this run actually touched. The entries dict deliberately
        # accumulates across prompt versions (see the merge note below), so
        # by now it holds far more than any single run uses — 223 stored
        # entries against ~133 questions at the time of writing. The run
        # archive must contain only what THIS run did, or every archive
        # would carry a growing tail of responses from retired prompts.
        self.used_keys = set()
        if mode == MODE_REPLAY:
            self.entries = self._load()
        elif mode == MODE_RECORD and self._path().exists():
            # MERGE, don't overwrite. A run that aborts partway (e.g. one
            # submission failing after its retries) leaves gaps, and
            # re-recording the whole dataset to fill one gap costs a full
            # billed pass. Loading first makes
            # `--mode record --assignment X --student Y` a cheap top-up.
            self.entries = self._load()

    def _path(self):
        # Gzipped: the raw JSON is ~770KB of model prose, which trips the
        # repo's 500KB large-file guard. Compressed it is an order of
        # magnitude smaller, and `gzip -dc` still makes it readable by hand.
        return self.directory / "responses.json.gz"

    def _load(self):
        path = self._path()
        if not path.exists():
            # The command is derived from the directory rather than
            # hard-coded: this tape is shared by the grading and
            # extraction benchmarks, and naming the wrong one sends
            # whoever hits this to re-record the wrong (and, for grading,
            # far more expensive) dataset.
            command = (
                "extraction_benchmark"
                if "extraction" in path.parent.name
                else "grading_benchmark"
            )
            raise MissingRecordingError(
                f"No recordings at {path}. Run "
                f"`manage.py {command} --mode record` first (this makes "
                "real, billed model calls)."
            )
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            return json.load(handle)

    def save(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.entries, indent=2, sort_keys=True)
        # mtime=0 so an unchanged recording set produces a byte-identical
        # file and does not show up as a spurious diff.
        with gzip.GzipFile(self._path(), "wb", mtime=0) as raw:
            raw.write(payload.encode("utf-8"))

    def wrap(self, original):
        """Return a replacement for AIProcessor.__ai_model."""

        def replacement(inner_self, *args, **kwargs):
            # execute_graded_task calls __ai_model with system_prompt and
            # user_prompt POSITIONAL (services.py:3277, :3357) and only
            # sub_models/override_model as keywords. Reading them from
            # kwargs alone would hash None for every call and collapse the
            # whole run onto a single recording key.
            system_prompt = args[0] if len(args) > 0 else kwargs.get("system_prompt")
            user_prompt = args[1] if len(args) > 1 else kwargs.get("user_prompt")
            override_model = args[7] if len(args) > 7 else kwargs.get("override_model")
            key = request_key(system_prompt, user_prompt, override_model)
            self.calls += 1
            self.used_keys.add(key)

            if self.mode == MODE_REPLAY:
                payload = self.entries.get(key)
                if payload is None:
                    raise MissingRecordingError(
                        f"No recorded response for prompt {key}. The dataset or "
                        "a prompt file changed since the last recording — "
                        "re-record with `--mode record`. Refusing to fall "
                        "through to a live (billed) call."
                    )
                self.tokens += payload.get("total_tokens", 0)
                return _fake_response(payload)

            self._refuse_past_the_ceiling()
            response = original(inner_self, *args, **kwargs)
            usage = getattr(response, "usage", None)
            tokens = getattr(usage, "total_tokens", 0) or 0
            self.tokens += tokens
            cost = self._count_cost(usage)
            # Held in memory for BOTH live and record. Only `record` writes
            # them to disk (see execute_benchmark) — a live run must not
            # silently redefine what replay will serve — but keeping them
            # means a live run's responses can still be archived, which is
            # the only way an expensive live run is recoverable afterwards.
            if self.mode in (MODE_RECORD, MODE_LIVE):
                self.entries[key] = {
                    "content": response.choices[0].message.content,
                    "total_tokens": tokens,
                    "cost_usd": None if cost is None else str(cost),
                    "model": getattr(response, "model", None),
                    # Kept for humans debugging a stale recording; never
                    # read back.
                    "_override_model": override_model,
                }
            return response

        return replacement

    def _refuse_past_the_ceiling(self):
        if self.cost_ceiling_usd is None:
            return
        if self.stopped is None and (
            self.cost_usd + self.dearest_call_usd > self.cost_ceiling_usd
        ):
            self.stopped = (
                f"ceiling: spent ${self.cost_usd}, the next call could pass "
                f"${self.cost_ceiling_usd}"
            )
        if self.stopped is not None:
            raise CostCeilingReached(self.stopped)

    def _count_cost(self, usage):
        from ai_processor.call_record import _cost

        cost = _cost(getattr(usage, "cost", None))
        if cost is None:
            if self.cost_ceiling_usd is not None and self.stopped is None:
                self.stopped = "a billed reply carried no readable cost"
            return None
        self.cost_usd += cost
        self.dearest_call_usd = max(self.dearest_call_usd, cost)
        return cost


def _benchmark_settings():
    """
    Settings pinned for every benchmark run.

    The QA sample draws one RNG value per submission, which would make
    both the cost and the replay key set non-deterministic. Pinning it to
    0 leaves the deterministic triggers (low confidence, model
    self-flag, points >= 15) firing normally — and several benchmark
    essays are >= 15 points, so second-opinion coverage stays meaningful
    without doubling the bill.

    The answer cache (ai_processor/grading_cache.py) is deliberately
    turned OFF here, even though it's on by default in production. The
    'twin' student exists specifically to measure whether the MODEL
    grades an identical answer identically — with the cache on, 'twin'
    would just be served 'strong's cached evaluation, and the consistency
    check would trivially pass by cache mechanics rather than by anything
    the model actually did. That would hide exactly the signal this
    benchmark exists to surface.

    The second grader's candidates are pinned to the order the recordings
    were made under (deepseek, then haiku; H-254 later put haiku first in
    production). The second grader's model is part of the replay key
    (request_key's override_model), so with any other order every second
    opinion misses its recording. The replay grades in the recorded order;
    re-recording is the way to change it.
    """
    return {
        "GRADING_SECOND_OPINION_MODELS": [
            "deepseek/deepseek-v4-pro",
            "anthropic/claude-haiku-5.5",
        ],
        "GRADING_SECOND_OPINION_SAMPLE_RATE": 0,
        "GRADING_DETERMINISTIC_OBJECTIVE": True,
        "GRADING_RESPONSE_SCHEMA_ENABLED": True,
        "GRADING_EVIDENCE_ENFORCEMENT": "strict",
        "GRADING_ANSWER_CACHE_ENABLED": False,
    }


def iter_cases(assignment_keys=None, student_keys=None):
    """(assignment, student) pairs to run, in a stable order."""
    for assignment in ASSIGNMENTS:
        if assignment_keys and assignment.key not in assignment_keys:
            continue
        for student in STUDENTS:
            if student_keys and student.key not in student_keys:
                continue
            yield assignment, student


def execute_benchmark(
    user,
    mode=MODE_REPLAY,
    assignment_keys=None,
    student_keys=None,
    recordings_dir=RECORDINGS_DIR,
    progress=None,
    strictness=None,
    cost_ceiling_usd=None,
):
    """
    Grade every (assignment, student) pair and return the raw run.

    `strictness` (Epic I-2 push 2, plan §4.6): grade every paper at that
    level, as a request would, with the second opinion off. The second
    grader only flags, it never changes a score, so it adds cost and nothing
    to the levels' comparison. None: today's run, unchanged.

    `cost_ceiling_usd`: a hard stop for a billed run, in the provider's
    dollars (usage.cost). Once a call is refused no paper after the
    current one is graded, and the result's "stopped" says why.

    `user` must be a TEACHER with an active subscription and a credit
    wallet — see billing/tests/test_execute_graded_task.py's fixture, and
    note the flat +20,000 credit baseline in estimate_total_token.
    """
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}, got {mode!r}")

    from ai_processor.grading_run import GradingRun
    from ai_processor.services import AIProcessor, ai_processor
    from ai_processor.strictness import Resolved, Strictness, StrictnessSource

    benchmark_settings = _benchmark_settings()
    if strictness is not None:
        Strictness(strictness)  # a ValueError for anything else
        benchmark_settings["GRADING_SECOND_OPINION_ENABLED"] = False

    tape = _Tape(mode, recordings_dir, cost_ceiling_usd=cost_ceiling_usd)
    # Name-mangled private method: mypy can't see it, but this is the
    # transport seam the whole record/replay design hangs off.
    original = AIProcessor._AIProcessor__ai_model  # type: ignore[attr-defined]
    results = []

    with override_settings(**benchmark_settings):
        with patch.object(AIProcessor, "_AIProcessor__ai_model", tape.wrap(original)):
            for assignment, student in iter_cases(assignment_keys, student_keys):
                if tape.stopped is not None:
                    break
                specs = submissions_module.answers_for(assignment.key, student.key)
                answers = submissions_module.submission_answers_json(
                    assignment.key, student.key
                )
                if progress:
                    progress(assignment, student)

                started = time.monotonic()
                before = tape.tokens
                record = {
                    "assignment_key": assignment.key,
                    "student_key": student.key,
                    "assignment": assignment,
                    "specs": specs,
                    "grading": None,
                    "error": None,
                }
                try:
                    record["grading"] = ai_processor.extract_grade_with_retry(
                        user,
                        assignment.as_assignment_questions(),
                        answers,
                        **(
                            {
                                "run": GradingRun.start(
                                    strictness=Resolved(
                                        strictness, StrictnessSource.REQUEST.value
                                    )
                                )
                            }
                            if strictness is not None
                            else {}
                        ),
                    )
                except Exception as exc:  # surfaced per-case, never fatal
                    record["error"] = f"{type(exc).__name__}: {exc}"
                record["elapsed_seconds"] = round(time.monotonic() - started, 2)
                record["tokens"] = tape.tokens - before
                results.append(record)

    if mode == MODE_RECORD:
        tape.save()

    return {
        "mode": mode,
        "results": results,
        "model_calls": tape.calls,
        "total_tokens": tape.tokens,
        "cost_usd": str(tape.cost_usd),
        "cost_ceiling_usd": (
            None if tape.cost_ceiling_usd is None else str(tape.cost_ceiling_usd)
        ),
        "stopped": tape.stopped,
        "strictness": strictness,
        "recordings": str(Path(recordings_dir)),
        # Exactly the model calls THIS run made, for the run archive.
        # Filtered by used_keys because in record mode tape.entries also
        # holds every response merged in from previous runs and retired
        # prompt versions.
        "responses": {
            key: tape.entries[key] for key in tape.used_keys if key in tape.entries
        },
    }
