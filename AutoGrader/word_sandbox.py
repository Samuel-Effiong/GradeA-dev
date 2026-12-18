"""Run one command (LibreOffice) locked down, without root (PLAN §4.1).

    python -I word_sandbox.py --work DIR --read-only A:B:C --socket-dir /tmp -- CMD...
    python -I word_sandbox.py --probe

Before it execs CMD it:
  1. tries a private user + network namespace (no network at all: no TCP,
     no UDP or DNS); tried in a child first and skipped where the platform
     forbids it (Ubuntu's AppArmor userns rule); a half-made one is a failure;
  2. sets no_new_privs and a Landlock ruleset: read-only for the given
     paths, read-write for DIR only, "make a socket" and "remove a file" in
     the socket dir (LibreOffice's IPC pipe), no TCP connect or bind (ABI 4+),
     no abstract-socket or signal reach outside (ABI 6+). A Landlock-restricted
     process can't ptrace-read processes outside its domain, so
     /proc/<pid>/environ of our processes is closed to it;
  3. sets a seccomp filter: no socket but a local (AF_UNIX) one, so no TCP,
     UDP or DNS even where a private network is not allowed.
The converter must not reach the network (owner): without a private network,
Landlock must be ABI 4+ (`contained`). Exit status 70 when any of this can't
be applied, or CMD can't be started (the caller fails closed).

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

PR_SET_SECCOMP = 22
SECCOMP_MODE_FILTER = 2
SECCOMP_RET_ALLOW = 0x7FFF0000
SECCOMP_RET_EACCES = 0x00050000 | 13
SYS_IO_URING_SETUP = 425
AF_UNIX = 1
#: machine -> (audit architecture, the socket() call's number)
ARCHITECTURES = {"x86_64": (0xC000003E, 41), "aarch64": (0xC00000B7, 198)}
#: classic BPF: load a word, jump if equal, jump if greater or equal, return
LOAD, JUMP_EQUAL, JUMP_AT_LEAST, RETURN = 0x20, 0x15, 0x35, 0x06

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


class BpfInstruction(ctypes.Structure):
    _fields_ = [
        ("code", ctypes.c_uint16),
        ("jump_true", ctypes.c_uint8),
        ("jump_false", ctypes.c_uint8),
        ("k", ctypes.c_uint32),
    ]


class BpfProgram(ctypes.Structure):
    _fields_ = [
        ("length", ctypes.c_uint16),
        ("filter", ctypes.POINTER(BpfInstruction)),
    ]


def contained(netns, abi):
    """The network is closed: Landlock is there, and either the network is
    private or Landlock blocks TCP (ABI 4+)."""
    return abi >= 1 and (bool(netns) or abi >= 4)


def only_unix_sockets():
    """A seccomp filter (kept across exec; needs no_new_privs): socket() makes
    AF_UNIX sockets only. io_uring (it can open sockets) and other system call
    tables (32-bit, x32) are refused, so they are no way round."""
    architecture = ARCHITECTURES.get(os.uname().machine)
    if architecture is None:
        return False
    audit_arch, sys_socket = architecture
    code = [
        (LOAD, 0, 0, 4),  # 0: the architecture
        (JUMP_EQUAL, 0, 6, audit_arch),  # 1: another one: refuse
        (LOAD, 0, 0, 0),  # 2: the system call number
        (JUMP_AT_LEAST, 4, 0, 0x40000000),  # 3: x32: refuse
        (JUMP_EQUAL, 3, 0, SYS_IO_URING_SETUP),  # 4: refuse
        (JUMP_EQUAL, 0, 3, sys_socket),  # 5: not socket(): allow
        (LOAD, 0, 0, 16),  # 6: its first argument, the family
        (JUMP_EQUAL, 1, 0, AF_UNIX),  # 7: allow
        (RETURN, 0, 0, SECCOMP_RET_EACCES),  # 8
        (RETURN, 0, 0, SECCOMP_RET_ALLOW),  # 9
    ]
    instructions = (BpfInstruction * len(code))(*(BpfInstruction(*row) for row in code))
    program = BpfProgram(len(code), instructions)
    return (
        libc.prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, ctypes.byref(program), 0, 0)
        == 0
    )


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


class HalfMadeNamespace(OSError):
    """The namespace was entered but its uid map could not be written."""


def enter_namespace(uid, gid):
    os.unshare(os.CLONE_NEWUSER | os.CLONE_NEWNET)
    enter_namespace_maps(uid, gid)


def enter_namespace_maps(uid, gid):
    with open("/proc/self/setgroups", "w") as handle:
        handle.write("deny")
    with open("/proc/self/uid_map", "w") as handle:
        handle.write(f"{uid} {uid} 1")
    with open("/proc/self/gid_map", "w") as handle:
        handle.write(f"{gid} {gid} 1")


def namespace_works(uid, gid):
    """Tried in a throwaway child first: Ubuntu's AppArmor lets unshare()
    succeed and then refuses the setgroups/uid_map write (CI, 2026-12-18)."""
    try:
        child = os.fork()
    except OSError:
        return False
    if child == 0:
        try:
            enter_namespace(uid, gid)
        except BaseException:  # noqa: B036 - the child only reports
            os._exit(1)
        os._exit(0)
    try:
        _, status = os.waitpid(child, 0)
    except OSError:
        return False
    return os.waitstatus_to_exitcode(status) == 0


def private_network():
    """A user + network namespace with a one-to-one uid map; False when the
    platform forbids it (then Landlock 4+ and seccomp keep the network out).
    Raises HalfMadeNamespace if it fails here after working in the trial:
    this process is then never used."""
    if not (hasattr(os, "unshare") and hasattr(os, "fork")):
        return False
    uid, gid = os.getuid(), os.getgid()
    if not namespace_works(uid, gid):
        return False
    try:
        os.unshare(os.CLONE_NEWUSER | os.CLONE_NEWNET)
    except OSError:
        return False
    try:
        enter_namespace_maps(uid, gid)
    except OSError as exc:
        raise HalfMadeNamespace(*exc.args) from exc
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


def confine(work, read_only, socket_dir):
    """Lock this process down; (private network, all of it applied)."""
    try:
        netns = private_network()
    except HalfMadeNamespace:
        return False, False
    locked = (
        contained(netns, abi_version())
        and lock_down(work, read_only, socket_dir)
        and only_unix_sockets()
    )
    return netns, locked


def probe():
    """Really locks itself down (this process ends right after) and prints
    the Landlock ABI, whether the network is private, and whether a command
    would be run."""
    abi = abi_version()
    netns, ready = confine("/tmp", [], None)  # nosec B108 - nothing is written
    print(
        f"abi={abi} netns={'yes' if netns else 'no'} ready={'yes' if ready else 'no'}"
    )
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
    try:
        _, locked = confine(work, read_only, options.get("--socket-dir"))
        if locked:
            os.execv(command[0], command)  # nosec B606 - the caller's fixed argv
    except OSError:
        pass  # not locked down, or LibreOffice isn't there: never the file's fault
    return SANDBOX_FAILED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
