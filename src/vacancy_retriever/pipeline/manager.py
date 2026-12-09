from __future__ import annotations

import json
import logging
import os
import threading
from collections.abc import Callable
from typing import Any

from ..collectors.base import RunCancelled
from ..config import AppConfig
from ..llm.factory import create_provider
from ..storage import Storage
from ..timeutil import to_iso, utcnow
from .availability import check_feed_availability
from .notify import notify
from .progress import ProgressTracker, read_progress_file
from .recalculate import recalculate
from .run_lock import RunLock
from .runner import Pipeline, RunOptions, RunSummary

log = logging.getLogger(__name__)


class AlreadyRunning(Exception):
    pass


class RunManager:
    """Starts / cancels runs; one at a time across all processes (OS file lock)."""

    def __init__(self, config: AppConfig, storage: Storage):
        self.config = config
        self.storage = storage
        self._lock = RunLock(config.paths.run_lock)
        self._progress_path = config.paths.data / "progress.json"
        self.progress = ProgressTracker(self._progress_path)
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self._guard = threading.Lock()
        self.last_error: str | None = None
        self._recalculate = threading.Event()

    def recover(self) -> list[int]:
        """Runs left 'running' by a crash or sleep are rolled back — unless another process is running one."""
        if self._lock.acquire():
            try:
                return self.storage.runs.recover_interrupted()
            finally:
                self._lock.release()
        return []

    def is_running(self) -> bool:
        return (self._thread is not None and self._thread.is_alive()) or self._lock.is_held_elsewhere()

    def start(self, options: RunOptions) -> None:
        self._start(lambda: self._execute(options), "run")

    def start_availability_check(self, vacancy_ids: set[int]) -> None:
        self._start(lambda: self._execute_availability_check(vacancy_ids), "feed_availability")

    def _start(self, target: Callable[[], None], name: str) -> None:
        with self._guard:
            if self._thread is not None and self._thread.is_alive():
                raise AlreadyRunning("A run is already in progress")
            if not self._lock.acquire():
                raise AlreadyRunning("A run is already in progress (started from another window or the terminal)")
            try:
                self.storage.runs.recover_interrupted()
                self._cancel = threading.Event()
                self.last_error = None
                self._thread = threading.Thread(target=target, name=name, daemon=True)
                self._thread.start()
            except BaseException:
                self._lock.release()
                raise

    def run_foreground(self, options: RunOptions) -> RunSummary:
        if not self._lock.acquire():
            raise AlreadyRunning("A run is already in progress (in the app or another terminal)")
        try:
            self.storage.runs.recover_interrupted()
            self._cancel = threading.Event()
            return self._pipeline().run(options)
        finally:
            self._lock.release()

    def recalculate_after_run(self) -> None:
        """Rules changed while a run was going: the feed follows them once it ends (settings screen)."""
        self._recalculate.set()

    def cancel(self) -> bool:
        if self._thread is not None and self._thread.is_alive():
            self._cancel.set()
            return True
        return False

    def cancel_event(self) -> threading.Event:
        return self._cancel

    def status(self) -> dict[str, Any]:
        if self._thread is not None and self._thread.is_alive():
            state = self.progress.snapshot()
            state["owned"] = True
        elif self._lock.is_held_elsewhere():
            state = read_progress_file(self._progress_path) or {"running": True, "phase": "collecting", "percent": 0}
            state["running"] = True
            state["owned"] = False
        else:
            state = self.progress.snapshot()
            state["running"] = False
            state["owned"] = False
        state["last_run"] = self._last_run()
        state["pending_llm"] = self.storage.items.count_pending()
        state["waiting_pages"] = self.storage.items.count_waiting_pages()
        state["last_error"] = self.last_error
        return state

    def _last_run(self) -> dict[str, Any] | None:
        run = self.storage.runs.last_finished()
        if not run:
            return None
        return {
            "id": run["id"],
            "started_at": run["started_at"],
            "finished_at": run["finished_at"],
            "status": run["status"],
            "summary": json.loads(run["summary_json"] or "{}"),
        }

    def _pipeline(self) -> Pipeline:
        return Pipeline(self.config, self.storage, lambda: create_provider(self.config), self.progress,
                        self._cancel, notifier=notify)

    def _execute(self, options: RunOptions) -> None:
        try:
            self._pipeline().run(options)
        except Exception as exc:  # noqa: BLE001 - surfaced in the UI
            self.last_error = f"{type(exc).__name__}: {exc}"
        finally:
            self._recalculate_if_asked()
            self._lock.release()

    def _execute_availability_check(self, vacancy_ids: set[int]) -> None:
        operation = "feed_availability"
        total = 0

        def update(checked: int, count: int) -> None:
            nonlocal total
            total = count
            self.progress.phase(operation, f"Checked {checked}/{total} vacancies", checked / max(total, 1))

        try:
            self.progress.start(None, to_iso(utcnow()) or "", os.getpid(), {}, operation=operation)
            hidden = check_feed_availability(self.config, self.storage, self._cancel, update, vacancy_ids=vacancy_ids)
            self.progress.finish("done", f"Checked {total}/{total} vacancies · {hidden} removed from Feed")
        except RunCancelled:
            self.progress.finish("cancelled", "Feed availability check cancelled")
        except Exception as exc:
            log.exception("Feed availability check failed")
            self.last_error = f"Feed availability check failed: {exc}"
            self.progress.finish("failed", self.last_error)
        finally:
            self._recalculate_if_asked()
            self._lock.release()

    def _recalculate_if_asked(self) -> None:
        if not self._recalculate.is_set():
            return
        self._recalculate.clear()
        try:
            recalculate(self.config, self.storage)
        except Exception:  # noqa: BLE001 - the next save or `vacancy-retriever recalculate` repeats it
            log.exception("Recalculation after the run failed")
