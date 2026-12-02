"""Background worker that drains SQLite-backed recognition jobs outside HTTP request handlers."""

import threading
import logging
from contextlib import nullcontext
from typing import Protocol


class WritebackError(Exception):
    def __init__(self, job_id, attempt, companion, cause):
        super().__init__(f"识别结果写回失败：{cause}")
        self.job_id = job_id
        self.attempt = attempt
        self.companion = companion


class JobRunner(Protocol):
    def process_next_job(self) -> bool: ...
    def fail_writeback(self, failure: WritebackError) -> None: ...


class RecognitionWorker:
    def __init__(self, service: JobRunner, poll_interval: float = 0.5, *, lease=nullcontext):
        self._service = service
        self._lease = lease
        self._poll_interval = poll_interval
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._wake.set()
        self._thread = threading.Thread(target=self._loop, name="reimburse-recognition-worker", daemon=True)
        self._thread.start()

    def wake(self) -> None:
        self._wake.set()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout)
            if not self._thread.is_alive():
                self._thread = None

    def _loop(self) -> None:
        # An outstanding timed-out shutdown must not release the storage lease
        # while this thread can still commit a recognition result.
        with self._lease():
            self._drain()

    def _drain(self) -> None:
        pending_failure = None
        while not self._stop.is_set():
            self._wake.clear()
            while not self._stop.is_set():
                try:
                    if pending_failure is not None:
                        self._service.fail_writeback(pending_failure)
                        pending_failure = None
                    worked = self._service.process_next_job()
                except WritebackError as exc:
                    # Keep the exact claim until SQLite accepts the recovery write.
                    pending_failure = exc
                    continue
                except Exception:
                    logging.getLogger(__name__).exception("Recognition worker could not finish a job")
                    break
                if not worked:
                    break
            if not self._stop.is_set():
                self._wake.wait(self._poll_interval)
