"""Running ffmpeg, whisper-cli and llama-server without surprises.

Three things go wrong when a desktop app starts console programs on Windows,
and all three are handled here so no other module has to remember them:

* a windowed build flashes a console window for every child process;
* output is decoded with the ANSI code page, so a file called ``ひらがな.mp4``
  turns an ffmpeg error message into a ``UnicodeDecodeError``;
* ``terminate()`` ends the child but not the processes it started.
"""
from __future__ import annotations

import os
import queue
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path

IS_WINDOWS = sys.platform.startswith("win")


class Cancelled(RuntimeError):
    """The user stopped the job. Every stage raises this one, so one place can catch it."""

    def __init__(self, message: str = "Job cancelled"):
        super().__init__(message)


def creation_flags() -> int:
    """Windows flags that keep a console program invisible and killable as a group."""

    if not IS_WINDOWS:
        return 0
    return subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP


def popen(cmd: Sequence[str | Path], **kwargs) -> subprocess.Popen:
    """``Popen`` with hidden console, UTF-8 text pipes and its own process group."""

    options: dict = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "creationflags": creation_flags(),
    }
    if kwargs.get("text", True) and "encoding" not in kwargs:
        options.update(text=True, encoding="utf-8", errors="replace")
    if not IS_WINDOWS:
        options["start_new_session"] = True
    options.update(kwargs)
    return subprocess.Popen([str(part) for part in cmd], **options)


def run(
    cmd: Sequence[str | Path], *, timeout: float | None = None, check: bool = False
) -> subprocess.CompletedProcess[str]:
    """Run a short command to completion and return its decoded output."""

    result = subprocess.run(
        [str(part) for part in cmd],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=creation_flags(),
    )
    if check:
        result.check_returncode()
    return result


def kill_tree(proc: subprocess.Popen) -> None:
    """Stop *proc* and everything it started. Never raises into the caller."""

    if proc.poll() is not None:
        return
    try:
        if IS_WINDOWS:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=15,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:  # pragma: no cover - already gone
            pass


#: Held open for as long as the app runs; Windows ends the job when it closes.
_job_handle = None


def tie_to_this_process(proc: subprocess.Popen) -> None:
    """Make *proc* end when this process does, even if it crashes. Windows only."""

    global _job_handle
    if not IS_WINDOWS:
        return
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BasicLimits),
            ("IoInfo", ctypes.c_uint64 * 6),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kill_on_close = 0x2000
    extended_limit_information = 9
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    ]
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    if _job_handle is None:
        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            return
        limits = ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = kill_on_close
        if not kernel32.SetInformationJobObject(
            handle, extended_limit_information, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            return
        _job_handle = handle
    kernel32.AssignProcessToJobObject(_job_handle, int(proc._handle))  # type: ignore[attr-defined]


def stream(
    cmd: Sequence[str | Path],
    *,
    on_line: Callable[[str], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    env: dict[str, str] | None = None,
    cwd: str | Path | None = None,
    keep_lines: int = 400,
) -> tuple[int, str]:
    """Run *cmd*, handing over each output line as it arrives.

    stdout and stderr are merged. Returns the exit code and the last
    ``keep_lines`` lines, which is where a failing tool explains itself.
    Carriage returns count as line ends, because progress meters use them.
    """

    proc = popen(cmd, stderr=subprocess.STDOUT, env=env, cwd=str(cwd) if cwd else None, bufsize=1)

    lines: queue.Queue[str | None] = queue.Queue()

    def pump() -> None:
        assert proc.stdout is not None
        try:
            for raw in proc.stdout:
                lines.put(raw)
        except ValueError:  # pragma: no cover - pipe closed while killing the tree
            pass
        finally:
            lines.put(None)

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()

    tail: list[str] = []
    try:
        while True:
            if is_cancelled and is_cancelled():
                raise Cancelled
            try:
                raw = lines.get(timeout=0.1)
            except queue.Empty:
                continue
            if raw is None:
                break
            text = raw.rstrip("\r\n")
            tail.append(text)
            del tail[:-keep_lines]
            if on_line and text:
                on_line(text)
        # The pipe can close a moment before the process exits.
        while proc.poll() is None:
            if is_cancelled and is_cancelled():
                raise Cancelled
            time.sleep(0.02)
        code = proc.returncode
    except BaseException:
        kill_tree(proc)
        raise
    finally:
        reader.join(timeout=5)
        if proc.stdout:
            proc.stdout.close()
    return code, "\n".join(tail)


def tail_of(*chunks: str | None, lines: int = 8) -> str:
    """The last few meaningful lines of some program output, for an error message."""

    combined = "\n".join(chunk.strip() for chunk in chunks if chunk and chunk.strip())
    return "\n".join(combined.splitlines()[-lines:])
