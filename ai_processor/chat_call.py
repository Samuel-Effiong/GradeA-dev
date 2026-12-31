"""One AI call of the teacher chat (Epic H slice 2).

The chat may look things up before it answers, so its calls differ from every
other call. `AIProcessor.execute_graded_task(chat=ChatCall(...))` asks for it;
without `chat` a request is exactly what it was.

* The reply is plain text or tool requests, never forced to be JSON.
* The backup is CHAT_BACKUP_MODELS only, and only suppliers that accept
  everything we send (`require_parameters`) are used.
* No hidden second try: the chat counts and pays for its own retries.
* `seconds` limits the whole call. The HTTP timeout is per read, so a reply
  that trickles in could otherwise run far past it.
"""

import contextlib
import json
from dataclasses import dataclass

TASK_TYPE = "teacher_chat"
CHAT_BACKUP_MODELS = ("deepseek/deepseek-v4-pro",)


class ChatCallTimeoutError(Exception):
    """The AI did not answer in time. An `Exception`, unlike gevent.Timeout,
    so the chat's retry sees it."""


@dataclass(frozen=True)
class ChatCall:
    seconds: float
    #: The closing answer: the tools stay in the request, because the
    #: conversation refers to them, but may not be used.
    tools_off: bool = False


@contextlib.contextmanager
def time_limit(seconds):
    """End the block after `seconds` with ChatCallTimeoutError. Only in a
    gevent process (the workers); elsewhere the HTTP timeout is all there is."""
    from gevent import Timeout, monkey

    if not monkey.is_module_patched("socket"):
        yield
        return
    late = ChatCallTimeoutError(f"no reply from the AI within {seconds:g} s")
    timer = Timeout.start_new(seconds, late)
    try:
        yield
    except Exception as exc:
        # The SDK wraps whatever stops it in an error of its own.
        cause: BaseException | None = exc
        while cause is not None and cause is not late:
            cause = cause.__cause__ or cause.__context__
        if cause is None or exc is late:
            raise
        raise ChatCallTimeoutError(str(late)) from exc
    finally:
        timer.close()


def tool_text(tool_schemas, messages):
    """The text a call sends besides its messages' content, which today's
    estimate does not see: the tool descriptions and the tool requests."""
    parts = [json.dumps(tool_schemas)] if tool_schemas else []
    parts += [
        json.dumps(message["tool_calls"])
        for message in messages or []
        if message.get("tool_calls")
    ]
    return "\n".join(parts)
