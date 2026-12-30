"""Running a translation model on this computer, privately.

``llama-server`` is started as a child process that only this app can reach: it
listens on the loopback address, on a port the system picks, and wants a key
that is made up for each run. It is tied to the app, so closing the app, or the
app crashing, never leaves a model sitting in video memory.
"""
from __future__ import annotations

import os
import re
import secrets
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path

from .. import hardware, process
from .base import CancelCheck, TranslationError, check

#: Room for a batch of lines, their context and the answer.
CONTEXT_SIZE = 8192

_LISTENING = re.compile(r"listening on https?://[^\s:]+:(\d+)")
#: Loading several gigabytes from a slow disk takes a while.
_START_TIMEOUT = 600.0

#: What to try, in order, when the server dies while starting.
_ATTEMPTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("GPU", ()),
    ("GPU without context checkpoints", ("--ctx-checkpoints", "0")),
    ("CPU", ("-dev", "none", "-ngl", "0")),
)


class LlamaServer:
    """A model loaded in a private llama-server. Use as a context manager."""

    def __init__(
        self,
        binary: Path,
        model: Path,
        *,
        slots: int = 1,
        cpu_only: bool = False,
        on_log: Callable[[str], None] | None = None,
    ):
        self.binary, self.model = Path(binary), Path(model)
        self.slots = slots
        self.cpu_only = cpu_only
        self.log = on_log or (lambda _line: None)
        self.key = secrets.token_urlsafe(32)
        self.device = ""
        #: Which way of starting is in use. One that led to a crash is not used again.
        self.attempt = 0
        self._process: subprocess.Popen | None = None
        self._environment: dict[str, str] = {}
        self._port = 0
        self._tail: deque[str] = deque(maxlen=60)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._port}/v1"

    @property
    def running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def __enter__(self) -> LlamaServer:
        self.start()
        return self

    def __exit__(self, *_exc) -> None:
        self.stop()

    def start(self, is_cancelled: CancelCheck | None = None) -> None:
        """Load the model. Returns once it can answer."""

        card, self._environment = ("", {}) if self.cpu_only else hardware.engine_choice(self.binary)
        if not card:
            self.attempt = max(self.attempt, len(_ATTEMPTS) - 1)
        first = self.attempt
        while self.attempt < len(_ATTEMPTS):
            label, extra = _ATTEMPTS[self.attempt]
            if self.attempt > first:
                self.log(f"Trying again: {label}.")
            if self._launch(extra, is_cancelled):
                self.device = "the CPU" if "-dev" in extra else card
                return
            self.stop()
            self.attempt += 1
        raise TranslationError(f"The translation model could not be started. {self._reason()}")

    def restart(self, is_cancelled: CancelCheck | None = None) -> bool:
        """After a crash, start in the next, more careful way. False when none is left."""

        self.stop()
        self.attempt += 1
        if self.attempt >= len(_ATTEMPTS):
            return False
        self.log(f"The translation engine stopped. Starting it again: {_ATTEMPTS[self.attempt][0]}.")
        self.start(is_cancelled)
        return True

    def stop(self) -> None:
        if self._process is not None:
            process.kill_tree(self._process)
            self._process = None

    # -- internals ---------------------------------------------------------

    def _command(self, extra: tuple[str, ...]) -> list[str]:
        command = [
            str(self.binary),
            *("-m", str(self.model)),
            *("--host", "127.0.0.1", "--port", "0"),
            *("--no-ui", "--no-slots", "--offline"),
            *("--cors-origins", "localhost"),
            *("--alias", "local"),
            *("-np", str(self.slots), "-c", str(CONTEXT_SIZE * self.slots)),
            *("-t", str(hardware.cpu_threads())),
            # Answers must not start with a page of thinking.
            *("--reasoning", "off"),
            *("--cache-ram", "0"),
            # Below this level the line that tells us the port is not printed.
            *("--log-colors", "off", "-lv", "3"),
        ]
        return command + list(extra)

    def _launch(self, extra: tuple[str, ...], is_cancelled: CancelCheck | None) -> bool:
        environment = {
            # Settings meant for the user's own llama-server would change ours.
            name: value
            for name, value in os.environ.items()
            if not name.startswith("LLAMA_")
        }
        # Passed this way the key does not show up in the process list.
        environment["LLAMA_API_KEY"] = self.key
        environment.update(self._environment)
        self._port = 0
        self._tail.clear()
        try:
            child = process.popen(self._command(extra), stderr=subprocess.STDOUT, env=environment, bufsize=1)
        except OSError as exc:
            raise TranslationError(f"The translation engine could not be started: {exc}") from exc
        process.tie_to_this_process(child)
        self._process = child
        ready = threading.Event()

        def read() -> None:
            assert child.stdout is not None
            for raw in child.stdout:
                line = raw.rstrip()
                self._tail.append(line)
                found = _LISTENING.search(line)
                if found:
                    self._port = int(found.group(1))
                    ready.set()

        threading.Thread(target=read, daemon=True).start()
        deadline = time.monotonic() + _START_TIMEOUT
        while not ready.wait(0.2):
            if child.poll() is not None:
                return False
            try:
                check(is_cancelled)
            except BaseException:
                self.stop()
                raise
            if time.monotonic() > deadline:
                return False
        return True

    def _reason(self) -> str:
        text = "\n".join(self._tail)
        lowered = text.lower()
        if "out of memory" in lowered or "failed to allocate" in lowered or "erroroutofdevicememory" in lowered:
            return "There is not enough memory for it. Close other programs, or use the light translator."
        for line in reversed(self._tail):
            if "error" in line.lower():
                return line[-200:]
        return self._tail[-1][-200:] if self._tail else "It ended without saying why."
