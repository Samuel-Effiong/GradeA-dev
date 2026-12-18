"""Our processes' /proc entries closed to other same-user processes.

PLAN §4.1 layer 4 (owner 2026-12-17). prctl(PR_SET_DUMPABLE, 0) makes
/proc/<pid>/environ, mem and fd belong to root, so another process running
as the same user (say, LibreOffice exploited by a crafted Word file, if its
sandbox were missing) can't read the secrets in our environment.

Set in-process, from code every process imports, never from start scripts:
Railway's services run their own custom start commands. Called by
AutoGrader/celery.py (worker, beat), celery_signals (prefork children),
AutoGrader/wsgi.py (gunicorn workers) and gunicorn.conf.py (the master).
Fork keeps the flag; exec resets it, so soffice itself is dumpable (it holds
no secrets: its environment is scrubbed). Trade-off: no core dumps, and no
same-user debugger (py-spy, gdb) can attach.
"""

import ctypes
import sys

PR_GET_DUMPABLE = 3
PR_SET_DUMPABLE = 4


def _prctl(option, value=0):
    libc = ctypes.CDLL(None, use_errno=True)
    return libc.prctl(option, value, 0, 0, 0)


def make_non_dumpable() -> bool:
    """True when this process is now not dumpable (Linux); a no-op
    elsewhere. Safe to call more than once."""
    if sys.platform != "linux":
        return False
    _prctl(PR_SET_DUMPABLE, 0)
    return dumpable() == 0


def dumpable():
    """This process's dumpable flag (0 or 1), None off Linux."""
    if sys.platform != "linux":
        return None
    return _prctl(PR_GET_DUMPABLE)


def pid_one_name() -> str:
    """The name of the container's PID 1 (no arguments, no secrets): it
    should be gunicorn or celery, not a shell holding the environment."""
    try:
        with open("/proc/1/comm") as handle:
            return handle.read().strip()
    except OSError:
        return "unknown"
