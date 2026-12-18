"""gunicorn reads ./gunicorn.conf.py from the working directory (/app) by
default, whatever the start command, unless one passes -c elsewhere. Only
server hooks live here; the command line keeps every setting.

Word uploads (PLAN §4.1 layer 4): the master doesn't import AutoGrader/wsgi.py
(no --preload), so it is made not dumpable here; workers inherit it on fork,
and wsgi.py sets it again.
"""

from AutoGrader.process_hardening import make_non_dumpable


def on_starting(server):
    make_non_dumpable()


def post_fork(server, worker):
    make_non_dumpable()
