"""Word (.docx) uploads: decide, check and convert (owner 2026-12-17).

docs/evidence/word-uploads/PLAN.md. A .docx is decided by its bytes,
checked before anything is unpacked (zip bomb, encryption, macros), its
external links are cut, and LibreOffice converts it to a PDF that then goes
through today's PDF pipeline unchanged
(AssignmentProcessingService.prepare_ai_content).

LibreOffice runs one file per process, inside a Landlock sandbox
(AutoGrader/word_sandbox.py) and a private network namespace where the
platform allows one, with a scrubbed environment, a few at a time per
container (flock slot files), and is killed with its whole process group
on a timeout. Without the sandbox (Landlock, and no way to the network),
Word uploads are refused (owner: fail closed). Nothing here logs a file name or any of a file's content (BE-A-04).
"""

import contextlib
import ctypes
import io
import logging
import lzma
import os
import shutil
import signal
import struct
import subprocess  # nosec B404 - a fixed argv, no shell; see _convert
import sys
import tempfile
import time
import zipfile
import zlib
from pathlib import Path

from django.conf import settings
from lxml import etree

logger = logging.getLogger(__name__)

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
WORD_MAIN = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
)
#: A .docx is a zip. Its unpacked size and entry count are checked from the
#: zip directory before anything is unpacked (zip bomb guard). Shared with
#: lesson uploads (lessons/text_extract.py).
MAX_UNZIPPED_BYTES = 100 * 1024 * 1024
MAX_ZIP_ENTRIES = 5000
#: Small parts read for a decision (content types, page count) are capped.
MAX_SMALL_PART_BYTES = 1024 * 1024
#: The page figure is only believed up to the PDF page limit.
MAX_PAGE_FIGURE = 300

ZIP_MAGIC = b"PK\x03\x04"
OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
DOCX_BODY = "word/document.xml"
CONTENT_TYPES = "[Content_Types].xml"
APP_PROPERTIES = "docProps/app.xml"
MACROS = "word/vbaProject.bin"

SANDBOX_SCRIPT = Path(__file__).with_name("word_sandbox.py")
#: word_sandbox.py's exit status when it cannot lock itself down.
SANDBOX_FAILED = 70
#: What soffice may read. Its own install is added per call.
READ_ONLY_PATHS = ("/usr", "/lib", "/lib64", "/etc", "/dev", "/proc", "/sys")
#: LibreOffice binds its single-instance IPC socket here, whatever TMPDIR says.
SOCKET_DIR = "/tmp"  # nosec B108 - only "make a socket" and "remove" (sandbox)
SLOT_POLL_SECONDS = 0.25


#: What reading an entry of a damaged zip can raise: corrupt data (zlib, lzma,
#: OSError from bz2, EOFError), an encrypted entry (RuntimeError), an unknown
#: method (NotImplementedError, a RuntimeError), a cut-off header (struct).
DAMAGED_ZIP = (
    zipfile.BadZipFile,
    zlib.error,
    lzma.LZMAError,
    struct.error,
    RuntimeError,
    EOFError,
    OSError,
    KeyError,
    ValueError,
)


class WordFileError(Exception):
    """Base of this module's errors. They carry no file name or content."""


class WordUnreadable(WordFileError):
    """Claims to be Word but isn't a clean one, or LibreOffice could not
    turn it into a PDF (FILE_UNREADABLE)."""


class WordUploadsOff(WordFileError):
    """Word uploads are switched off, or the sandbox is not available
    (owner: fail closed). The file gets today's refusal."""


class WordConversionBusy(WordFileError):
    """No conversion slot came free in time. Not the user's fault: a task
    tries again later, a request answers with today's system failure."""


def _parser():
    return etree.XMLParser(
        resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False
    )


def _local(tag) -> str:
    return etree.QName(tag).localname if isinstance(tag, str) else ""


# ---------------------------------------------------------------------------
# What counts as a Word file
# ---------------------------------------------------------------------------


def available() -> bool:
    """Word uploads work here: switched on, and the sandbox is ready. False
    means today's behavior everywhere: the type check, the quote's door, the
    page figure and the accepted list. Cheap (the probe is kept) and never
    raises."""
    return bool(settings.WORD_UPLOADS_ENABLED) and sandbox_ready()


def claims_word(name, content_type) -> bool:
    """The file says it is a .docx: by its name or its declared type."""
    return (name or "").lower().endswith(".docx") or content_type == DOCX_MIME


def _main_part_type(archive) -> str:
    info = archive.getinfo(CONTENT_TYPES)
    if info.file_size > MAX_SMALL_PART_BYTES:
        raise WordUnreadable()
    root = etree.fromstring(archive.read(CONTENT_TYPES), _parser())
    for item in root:
        if _local(item.tag) == "Override" and item.get("PartName") == "/" + DOCX_BODY:
            return item.get("ContentType") or ""
    return ""


def classify(name, content_type, data: bytes):
    """True when `data` is a clean .docx. None when it is not Word and does
    not claim to be (today's refusal applies). WordUnreadable when it claims
    Word (name or type) but is not a clean one: broken, password-protected,
    a macro or template file, a zip bomb.

    Decided by the bytes (PLAN §5.1): LibreOffice, left to guess, turns any
    junk into a 1-page PDF."""
    claims = claims_word(name, content_type)
    if data.startswith(ZIP_MAGIC):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                return _classify_zip(archive, claims)
        except (*DAMAGED_ZIP, etree.XMLSyntaxError):
            if claims:
                raise WordUnreadable() from None
            return None
    if claims:
        # OLE: a password-protected .docx (or an old .doc renamed);
        # anything else: not a Word file at all.
        raise WordUnreadable()
    return None


def _classify_zip(archive, claims):
    entries = archive.infolist()
    names = {entry.filename for entry in entries}
    if DOCX_BODY not in names:
        if claims:
            raise WordUnreadable()
        return None
    if len(entries) > MAX_ZIP_ENTRIES or (
        sum(entry.file_size for entry in entries) > MAX_UNZIPPED_BYTES
    ):
        raise WordUnreadable()
    if MACROS in names or _main_part_type(archive) != WORD_MAIN:
        # .docm, .dotx, .dotm: other Word formats keep today's refusal (3A);
        # under a .docx name they are not a clean Word file.
        if claims:
            raise WordUnreadable()
        return None
    return True


_CONTENT_TAGS = {"drawing", "pict", "object", "oMath", "oMathPara"}


def has_content(data: bytes) -> bool:
    """False for a document with no text and no picture, object or
    equation: a blank page, refused as an empty file without converting.
    WordUnreadable when the zip is damaged."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            root = etree.fromstring(archive.read(DOCX_BODY), _parser())
    except etree.XMLSyntaxError:
        return True  # LibreOffice decides
    except DAMAGED_ZIP:
        raise WordUnreadable() from None
    for element in root.iter():
        name = _local(element.tag)
        if name in _CONTENT_TAGS:
            return True
        if name == "t" and (element.text or "").strip():
            return True
    return False


def page_figure(data: bytes):
    """The page count Word saved in docProps/app.xml, 1..300, else None.
    Advisory (owner 5A, assumption A8): the charge uses the converted PDF."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if archive.getinfo(APP_PROPERTIES).file_size > MAX_SMALL_PART_BYTES:
                return None
            root = etree.fromstring(archive.read(APP_PROPERTIES), _parser())
    except (*DAMAGED_ZIP, etree.XMLSyntaxError):
        return None
    for element in root.iter():
        if _local(element.tag) == "Pages":
            text = "".join(element.itertext()).strip()
            if text.isdigit() and 1 <= int(text) <= MAX_PAGE_FIGURE:
                return int(text)
            return None
    return None


def without_external_links(data: bytes) -> bytes:
    """`data` with every external relationship's target emptied (linked
    pictures, templates, sub-documents, altChunks, OLE links, hyperlinks), so
    LibreOffice has nothing outside the file to fetch (PLAN §5.5). The ids
    stay, so the document still parses. Unchanged when there are none, or
    when the bytes are not a zip (LibreOffice's Word filter refuses them).
    WordUnreadable when an entry is damaged."""
    try:
        return _cut_links(data)
    except DAMAGED_ZIP:
        raise WordUnreadable() from None


def _cut_links(data: bytes) -> bytes:
    try:
        source = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return data
    with source:
        changed = {}
        for entry in source.infolist():
            if not entry.filename.endswith(".rels"):
                continue
            try:
                root = etree.fromstring(source.read(entry), _parser())
            except etree.XMLSyntaxError:
                continue
            touched = False
            for relationship in root:
                if relationship.get("TargetMode") == "External":
                    relationship.set("Target", "")
                    touched = True
            if touched:
                changed[entry.filename] = etree.tostring(
                    root, xml_declaration=True, encoding="UTF-8", standalone=True
                )
        if not changed:
            return data
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as target:
            for entry in source.infolist():
                target.writestr(
                    entry, changed.get(entry.filename) or source.read(entry)
                )
        return out.getvalue()


# ---------------------------------------------------------------------------
# Slots: a few conversions at a time per container
# ---------------------------------------------------------------------------


def running_in_worker() -> bool:
    """Inside a Celery task (the worker), not a web request."""
    from celery import current_task

    return bool(current_task and getattr(current_task.request, "id", None))


def slot_count(*, in_worker: bool) -> int:
    if in_worker:
        return max(1, int(settings.WORD_CONVERT_SLOTS_WORKER))
    return max(1, int(settings.WORD_CONVERT_SLOTS_WEB))


def slot_wait_seconds(*, in_worker: bool) -> float:
    if in_worker:
        return float(settings.WORD_CONVERT_SLOT_WAIT_WORKER_SECONDS)
    return float(settings.WORD_CONVERT_SLOT_WAIT_WEB_SECONDS)


def slot_root() -> Path:
    return Path(tempfile.gettempdir()) / "word-convert-slots"


@contextlib.contextmanager
def conversion_slot(*, in_worker: bool, wait_seconds: float):
    """Hold one of the container's slots for the block (an flock on a slot
    file: it works across gunicorn's processes, and the kernel frees a slot
    whose holder dies). Waits by polling with time.sleep, which gevent
    patches, so a waiting task never blocks the worker's other greenlets.
    WordConversionBusy after `wait_seconds`."""
    import fcntl

    folder = slot_root() / ("worker" if in_worker else "web")
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    deadline = time.monotonic() + wait_seconds
    while True:
        for index in range(slot_count(in_worker=in_worker)):
            fd = os.open(folder / f"slot-{index}", os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                continue
            try:
                yield
                return
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)
        if time.monotonic() >= deadline:
            raise WordConversionBusy()
        time.sleep(SLOT_POLL_SECONDS)


# ---------------------------------------------------------------------------
# The sandbox
# ---------------------------------------------------------------------------


def landlock_abi() -> int:
    """The kernel's Landlock ABI version, 0 when there is none."""
    if sys.platform != "linux":
        return 0
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    abi = libc.syscall(444, None, 0, 1)  # landlock_create_ruleset, VERSION
    return max(0, int(abi))


def sandbox_command(workdir, command, *, extra_read_only=()):
    """The argv that runs `command` inside word_sandbox.py: read-only system
    paths (plus `extra_read_only`), read-write `workdir` only, sockets in
    SOCKET_DIR, no TCP, a private network where allowed."""
    read_only = [*READ_ONLY_PATHS, *(str(path) for path in extra_read_only)]
    return [
        sys.executable,
        "-I",
        str(SANDBOX_SCRIPT),
        "--work",
        str(workdir),
        "--read-only",
        os.pathsep.join(read_only),
        "--socket-dir",
        SOCKET_DIR,
        "--",
        *command,
    ]


#: This process's answer from the probe: {"ready": bool, "until": monotonic}.
_sandbox: dict = {}
PROBE_TIMEOUT_SECONDS = 10
#: A probe that could not run (a busy machine) is asked again after this.
PROBE_AGAIN_SECONDS = 60


def sandbox_ready() -> bool:
    """The sandbox can be applied here in full, and the converter can't reach
    the network (word_sandbox.contained). Asked once per process, with one log
    line. Without it Word uploads are refused (owner 2026-12-17: fail
    closed). Never raises: a probe that can't run is "not ready", and is tried
    again a minute later."""
    if time.monotonic() < _sandbox.get("until", 0):
        return _sandbox["ready"]
    from AutoGrader.process_hardening import dumpable, pid_one_name

    keep = float("inf")
    try:
        answer = subprocess.run(  # nosec B603 - fixed argv
            [sys.executable, "-I", str(SANDBOX_SCRIPT), "--probe"],
            env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
        ).stdout.strip()
    except (subprocess.SubprocessError, OSError) as exc:
        answer = f"probe failed ({type(exc).__name__})"
        keep = time.monotonic() + PROBE_AGAIN_SECONDS
    ready = "ready=yes" in answer.split()
    logger.log(
        logging.INFO if ready else logging.ERROR,
        "word sandbox: %s dumpable=%s pid1=%s%s",
        answer or "no answer",
        dumpable(),
        pid_one_name(),
        "" if ready else " - Word uploads refused (fail closed)",
    )
    _sandbox.update(ready=ready, until=keep)
    return ready


# ---------------------------------------------------------------------------
# Converting
# ---------------------------------------------------------------------------

#: The profile LibreOffice starts with: macros off, links never updated, a
#: dead proxy (PLAN §5.4-5.5). Unknown keys are ignored by LibreOffice.
_PROFILE = """<?xml version="1.0" encoding="UTF-8"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry"
 xmlns:xs="http://www.w3.org/2001/XMLSchema"
 xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
{items}
</oor:items>
"""
_PROFILE_ITEMS = (
    ("/org.openoffice.Office.Common/Security/Scripting", "MacroSecurityLevel", "3"),
    (
        "/org.openoffice.Office.Common/Security/Scripting",
        "DisableMacrosExecution",
        "true",
    ),
    ("/org.openoffice.Office.Common/Security", "BlockUntrustedRefererLinks", "true"),
    ("/org.openoffice.Office.Writer/Content/Update", "Link", "2"),
    ("/org.openoffice.Office.Calc/Content/Update", "Link", "2"),
    ("/org.openoffice.Inet/Settings", "ooInetProxyType", "1"),
    ("/org.openoffice.Inet/Settings", "ooInetHTTPProxyName", "127.0.0.1"),
    ("/org.openoffice.Inet/Settings", "ooInetHTTPProxyPort", "9"),
    ("/org.openoffice.Inet/Settings", "ooInetHTTPSProxyName", "127.0.0.1"),
    ("/org.openoffice.Inet/Settings", "ooInetHTTPSProxyPort", "9"),
    ("/org.openoffice.Inet/Settings", "ooInetNoProxy", ""),
)


def _write_profile(profile: Path) -> None:
    user = profile / "user"
    user.mkdir(parents=True)
    items = "\n".join(
        f'<item oor:path="{path}"><prop oor:name="{name}" oor:op="fuse">'  # noqa: B907 XML quotes
        f"<value>{value}</value></prop></item>"
        for path, name, value in _PROFILE_ITEMS
    )
    (user / "registrymodifications.xcu").write_text(_PROFILE.format(items=items))


def convert_to_pdf(data: bytes) -> bytes:
    """The PDF LibreOffice makes of the .docx `data` (already classified).
    WordUploadsOff when switched off or without the sandbox;
    WordConversionBusy when no slot comes free in time; WordUnreadable when
    LibreOffice can't make a PDF of it in time."""
    if not settings.WORD_UPLOADS_ENABLED:
        raise WordUploadsOff()
    if not sandbox_ready():
        logger.error("word sandbox unavailable: Word uploads refused (fail closed)")
        raise WordUploadsOff()
    data = without_external_links(data)
    in_worker = running_in_worker()
    with conversion_slot(
        in_worker=in_worker, wait_seconds=slot_wait_seconds(in_worker=in_worker)
    ):
        started = time.monotonic()
        try:
            pdf = _convert(data)
        except WordUnreadable:
            logger.info(
                "word conversion: refused after %.1f s (%d bytes in)",
                time.monotonic() - started,
                len(data),
            )
            raise
    logger.info(
        "word conversion: %d bytes in, %d bytes out, %.1f s",
        len(data),
        len(pdf),
        time.monotonic() - started,
    )
    return pdf


def _convert(data: bytes) -> bytes:
    work = Path(tempfile.mkdtemp(prefix="word-convert-"))
    try:
        source = work / "in.docx"
        source.write_bytes(data)
        (work / "out").mkdir()
        _write_profile(work / "profile")
        soffice = str(settings.WORD_SOFFICE_PATH)
        install = Path(soffice).resolve().parent.parent
        command = sandbox_command(
            work,
            [
                soffice,
                "--headless",
                "--norestore",
                "--nolockcheck",
                "--nodefault",
                "--nologo",
                f"-env:UserInstallation={(work / 'profile').as_uri()}",
                "--infilter=MS Word 2007 XML",
                "--convert-to",
                "pdf:writer_pdf_Export",
                "--outdir",
                str(work / "out"),
                str(source),
            ],
            extra_read_only=[install],
        )
        environment = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(work),
            "TMPDIR": str(work),
            "LANG": "C.UTF-8",
        }
        process = subprocess.Popen(  # nosec B603 - fixed argv, no shell
            command,
            cwd=str(work),
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            code = process.wait(timeout=settings.WORD_CONVERT_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            _kill_group(process)
            raise WordUnreadable() from None
        if code == SANDBOX_FAILED:
            logger.error("word sandbox could not start: Word upload refused")
            raise WordUploadsOff()
        output = work / "out" / "in.pdf"
        if code != 0 or not output.is_file():
            raise WordUnreadable()
        pdf = output.read_bytes()
        if not pdf.startswith(b"%PDF-"):
            raise WordUnreadable()
        return pdf
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _kill_group(process) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(timeout=5)
