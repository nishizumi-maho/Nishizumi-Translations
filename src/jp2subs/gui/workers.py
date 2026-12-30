"""Background jobs for the GUI.

Everything here runs on the shared :class:`QThreadPool` and talks back to the
UI through signals, so no worker ever touches a widget directly.
"""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6 import QtCore

from .. import video
from ..pipeline import PipelineCallbacks, PipelineRunner
from ..process import Cancelled
from ..runtime.download import DownloadCancelled, Progress
from ..runtime.manager import manager
from ..runtime.store import human_size
from ..runtime.updater import ReleaseInfo, download_update
from .state import FinalizeJob, PipelineJob


class Signals(QtCore.QObject):
    """Everything a worker can report. Each worker uses the ones it needs."""

    #: 0-100, or -1 while the end is not known.
    progress = QtCore.Signal(int)
    #: What is happening, and the finer print below it.
    stage = QtCore.Signal(str)
    detail = QtCore.Signal(str)
    log = QtCore.Signal(str)
    stage_started = QtCore.Signal(str)
    stage_done = QtCore.Signal(str)
    #: Exactly one of these three ends every worker.
    done = QtCore.Signal(object)
    failed = QtCore.Signal(str)
    cancelled = QtCore.Signal()


#: Python has to hold on to a worker for as long as Qt runs it. Finished ones
#: are dropped from the GUI thread, never from their own.
_started: list[Worker] = []


class Worker(QtCore.QRunnable):
    """One job on the thread pool. Subclasses implement :meth:`work`."""

    def __init__(self) -> None:
        super().__init__()
        self.setAutoDelete(False)
        self.signals = Signals()
        self._cancelled = False
        self._over = False

    def start(self) -> None:
        finished = [worker for worker in _started if worker._over]
        for worker in finished[:-4]:
            _started.remove(worker)
        _started.append(self)
        QtCore.QThreadPool.globalInstance().start(self)

    def cancel(self) -> None:
        """Ask the job to stop. It reports ``cancelled`` once it has."""

        self._cancelled = True

    def is_cancelled(self) -> bool:
        return self._cancelled

    def work(self) -> object:
        raise NotImplementedError

    def run(self) -> None:
        try:
            result = self.work()
        except (Cancelled, DownloadCancelled):
            self.signals.cancelled.emit()
        except Exception as exc:  # noqa: BLE001 - shown to the user
            if self._cancelled:
                self.signals.cancelled.emit()
            else:
                self.signals.failed.emit(str(exc) or type(exc).__name__)
        else:
            self.signals.done.emit(result)
        finally:
            self._over = True

    def on_download(self, progress: Progress) -> None:
        self.signals.progress.emit(progress.percent)
        self.signals.detail.emit(format_progress(progress))


def busy() -> bool:
    """Whether a job is running that reads or writes models and tools."""

    kinds = (PipelineWorker, FinalizeWorker, ComponentInstallWorker, RelocateWorker, UpdateDownloadWorker)
    return any(isinstance(worker, kinds) and not worker._over for worker in _started)


def cancel_all() -> bool:
    """Stop every running job. True when they have all ended within a few seconds."""

    for worker in _started:
        worker.cancel()
    return QtCore.QThreadPool.globalInstance().waitForDone(8000)


class Task(Worker):
    """Runs one function and hands back what it returns."""

    def __init__(self, function: Callable[..., object], *arguments, **options):
        super().__init__()
        self._call = lambda: function(*arguments, **options)

    def work(self) -> object:
        return self._call()


class PipelineWorker(Worker):
    """Processes one file. ``done`` carries a :class:`~jp2subs.pipeline.JobResult`."""

    def __init__(self, job: PipelineJob):
        super().__init__()
        self.job = job
        self._runner = PipelineRunner(
            PipelineCallbacks(
                on_stage_start=self.signals.stage_started.emit,
                on_stage_done=self.signals.stage_done.emit,
                on_stage_progress=self._on_progress,
                on_log=self.signals.log.emit,
            )
        )

    def cancel(self) -> None:
        super().cancel()
        self._runner.cancel()

    def work(self) -> object:
        return self._runner.run(self.job)

    def _on_progress(self, event) -> None:
        self.signals.progress.emit(event.percent)
        self.signals.stage.emit(event.message)
        self.signals.detail.emit(event.detail or "")


class FinalizeWorker(Worker):
    """Copies, embeds or burns subtitles. ``done`` carries the finished path."""

    def __init__(self, job: FinalizeJob):
        super().__init__()
        self.job = job

    def work(self) -> object:
        job = self.job
        targets = job.targets()
        out = targets[0]
        assert job.video is not None
        if job.mode == "sidecar":
            for subtitle, target in zip(job.subtitles, targets, strict=True):
                video.copy_sidecar(job.video, subtitle, target)
            return out
        report = {
            "on_progress": lambda share: self.signals.progress.emit(round(share * 100)),
            "on_log": self.signals.log.emit,
            "is_cancelled": self.is_cancelled,
        }
        if job.mode == "softcode":
            tracks = [video.SubtitleTrack.from_file(path) for path in job.subtitles]
            return video.mux(job.video, tracks, out, job.container, **report)
        return video.run_ffmpeg_burn(
            job.video, job.subtitles[0], out, job.codec, job.quality, job.preset, style=job.style, **report
        )


class ComponentInstallWorker(Worker):
    """Downloads a component, together with the engine it needs when that is missing."""

    def __init__(self, key: str, component=None):
        super().__init__()
        self.key = key
        self.component = component

    def work(self) -> object:
        for item in manager.needed_for(self.key, component=self.component):
            self.signals.stage.emit(item.name)
            manager.install(
                item.key, component=item, on_progress=self.on_download, is_cancelled=self.is_cancelled
            )
        return self.key


class RelocateWorker(Worker):
    """Points the app at another folder, carrying the downloads across."""

    #: Bytes moved, bytes in total, current file.
    def __init__(self, target: Path | None, move_existing: bool = True):
        super().__init__()
        self.target = target
        self.move_existing = move_existing

    def cancel(self) -> None:
        """Ignored: a folder that was moved halfway is worse than waiting."""

    def work(self) -> object:
        from ..runtime import store

        location = store.set_data_dir(self.target, move_existing=self.move_existing, on_progress=self._on_moved)
        manager.rebase()
        return location

    def _on_moved(self, moved: int, total: int, detail: str) -> None:
        self.signals.progress.emit(int(moved * 100 / total) if total else -1)
        self.signals.detail.emit(detail)


class ModelSearchWorker(Worker):
    """Looks for Whisper models on Hugging Face. ``done`` carries the results."""

    def __init__(self, query: str, limit: int = 20):
        super().__init__()
        self.query = query
        self.limit = limit

    def work(self) -> object:
        from ..runtime import search

        direct = search.inspect_repo(self.query) if "/" in self.query else None
        if not direct or not direct.is_loadable:
            return search.search_models(self.query, limit=self.limit)
        others = search.search_models(direct.name, limit=self.limit)
        return [direct, *(item for item in others if item.repo_id != direct.repo_id)]


class UpdateDownloadWorker(Worker):
    """Downloads and verifies an installer. ``done`` carries its path."""

    def __init__(self, release: ReleaseInfo):
        super().__init__()
        self.release = release

    def work(self) -> object:
        return download_update(self.release, on_progress=self.on_download, is_cancelled=self.is_cancelled)


def format_progress(progress: Progress) -> str:
    """Turn a raw progress tick into the one-line status a user reads."""

    if not (progress.total and progress.downloaded):
        return progress.detail or progress.label
    parts = [f"{human_size(progress.downloaded)} of {human_size(progress.total)}"]
    if progress.speed_bps:
        parts.append(f"{human_size(progress.speed_bps)}/s")
    if progress.eta_seconds and progress.eta_seconds > 1:
        parts.append(f"{_format_eta(progress.eta_seconds)} left")
    return " · ".join(parts)


def _format_eta(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    minutes, secs = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"
