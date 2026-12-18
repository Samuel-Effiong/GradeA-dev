"""Run one command (LibreOffice) locked down, without root (PLAN §4.1).

    python -I word_sandbox.py --work DIR --read-only A:B:C --socket-dir /tmp -- CMD...
    python -I word_sandbox.py --probe

Before it execs CMD it:
  1. tries a private user + network namespace (no network at all: no TCP,
     no UDP or DNS); skipped where the platform forbids it;
  2. sets no_new_privs and a Landlock ruleset: read-only for the given
     paths, read-write for DIR only, "make a socket" and "remove a file" in
     the socket dir (LibreOffice's IPC pipe), no TCP connect or bind (ABI 4+),
     no abstract-socket or signal reach outside (ABI 6+). A Landlock-restricted
     process can't ptrace-read processes outside its domain, so
     /proc/<pid>/environ of our processes is closed to it.
Exit status 70 when Landlock can't be applied (the caller fails closed).

Standard library only, run with -I: it must not import the app.
"""

import ctypes
import os
import sys

SANDBOX_FAILED = 70

SYS_CREATE_RULESET = 444
SYS_ADD_RULE = 445
SYS_RESTRICT_SELF = 446
PR_SET_NO_NEW_PRIVS = 38
RULE_PATH_BENEATH = 1
CREATE_RULESET_VERSION = 1

EXECUTE = 1 << 0
WRITE_FILE = 1 << 1
READ_FILE = 1 << 2
READ_DIR = 1 << 3
REMOVE_FILE = 1 << 5
MAKE_SOCK = 1 << 9
TRUNCATE = 1 << 14
IOCTL_DEV = 1 << 15
FILE_ONLY = EXECUTE | WRITE_FILE | READ_FILE | TRUNCATE | IOCTL_DEV
READ_ONLY = EXECUTE | READ_FILE | READ_DIR
TCP_BIND_AND_CONNECT = 0b11
SCOPE_ABSTRACT_SOCKET_AND_SIGNAL = 0b11

libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long


class RulesetAttr(ctypes.Structure):
    _fields_ = [
        ("handled_access_fs", ctypes.c_uint64),
        ("handled_access_net", ctypes.c_uint64),
        ("scoped", ctypes.c_uint64),
    ]


class PathBeneathAttr(ctypes.Structure):
    _pack_ = 1
    _layout_ = "ms"
    _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]


def abi_version():
    return max(
        0, int(libc.syscall(SYS_CREATE_RULESET, None, 0, CREATE_RULESET_VERSION))
    )


def fs_rights(abi):
    rights = (1 << 13) - 1  # ABI 1: execute .. make_sym
    if abi >= 2:
        rights |= 1 << 13  # refer
    if abi >= 3:
        rights |= TRUNCATE
    if abi >= 5:
        rights |= IOCTL_DEV
    return rights


def private_network():
    """A user + network namespace with a one-to-one uid map; False when the
    platform forbids unprivileged namespaces."""
    uid, gid = os.getuid(), os.getgid()
    try:
        os.unshare(os.CLONE_NEWUSER | os.CLONE_NEWNET)
    except (OSError, AttributeError):
        return False
    with open("/proc/self/setgroups", "w") as handle:
        handle.write("deny")
    with open("/proc/self/uid_map", "w") as handle:
        handle.write(f"{uid} {uid} 1")
    with open("/proc/self/gid_map", "w") as handle:
        handle.write(f"{gid} {gid} 1")
    return True


def lock_down(work, read_only, socket_dir):
    abi = abi_version()
    if abi < 1:
        return False
    handled = fs_rights(abi)
    attr = RulesetAttr(
        handled,
        TCP_BIND_AND_CONNECT if abi >= 4 else 0,
        SCOPE_ABSTRACT_SOCKET_AND_SIGNAL if abi >= 6 else 0,
    )
    size = 24 if abi >= 6 else (16 if abi >= 4 else 8)
    ruleset = libc.syscall(SYS_CREATE_RULESET, ctypes.byref(attr), size, 0)
    if ruleset < 0:
        return False

    def allow(path, rights):
        if not os.path.exists(path):
            return True
        fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
        try:
            if not os.path.isdir(path):
                rights &= FILE_ONLY
            rule = PathBeneathAttr(rights & handled, fd)
            return (
                libc.syscall(
                    SYS_ADD_RULE, ruleset, RULE_PATH_BENEATH, ctypes.byref(rule), 0
                )
                == 0
            )
        finally:
            os.close(fd)

    granted = all(allow(path, READ_ONLY) for path in read_only)
    granted = granted and allow(work, handled)
    granted = granted and allow("/dev/null", READ_FILE | WRITE_FILE)
    if socket_dir:
        granted = granted and allow(socket_dir, MAKE_SOCK | REMOVE_FILE)
    if not granted:
        return False
    if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        return False
    return libc.syscall(SYS_RESTRICT_SELF, ruleset, 0) == 0


def probe():
    """Prints the Landlock ABI and whether a private network is allowed."""
    pid = os.fork()
    if pid == 0:
        os._exit(0 if private_network() else 1)
    _, status = os.waitpid(pid, 0)
    netns = "yes" if os.waitstatus_to_exitcode(status) == 0 else "no"
    print(f"abi={abi_version()} netns={netns}")
    return 0


def main(argv):
    if argv[:1] == ["--probe"]:
        return probe()
    try:
        split = argv.index("--")
    except ValueError:
        return SANDBOX_FAILED
    options = dict(zip(argv[:split:2], argv[1:split:2], strict=False))
    command = argv[split + 1 :]
    work = options.get("--work")
    if not work or not command:
        return SANDBOX_FAILED
    read_only = [
        path for path in options.get("--read-only", "").split(os.pathsep) if path
    ]
    private_network()
    if not lock_down(work, read_only, options.get("--socket-dir")):
        return SANDBOX_FAILED
    os.execv(command[0], command)  # nosec B606 - the caller's fixed argv
    return SANDBOX_FAILED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
