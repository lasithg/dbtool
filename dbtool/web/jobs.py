"""In-memory background-job manager for long-running operations (clone).

A normal HTTP request can't stay open for a multi-GB copy, so clones run on a
worker thread. Progress lines produced by clone_database's `reporter` callback
are appended to the job's log; the browser polls the job endpoint to display
them live. Jobs live for the lifetime of the process, which is fine for a
local, single-user tool.
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional


@dataclass
class Job:
    id: str
    kind: str
    title: str
    status: str = "running"          # running | success | failed
    log: List[str] = field(default_factory=list)
    detail: str = ""
    started: float = field(default_factory=time.time)
    finished: Optional[float] = None
    # Table progress (0/0 until the worker reports a total).
    done: int = 0
    total: int = 0
    current: str = ""
    cancelled: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def append(self, line: str) -> None:
        with self._lock:
            self.log.append(f"[{time.strftime('%H:%M:%S')}] {line}")

    def set_progress(self, done: int, total: int, current: str) -> None:
        with self._lock:
            self.done = done
            self.total = total
            self.current = current

    def cancel(self) -> None:
        with self._lock:
            self.cancelled = True

    def is_cancelled(self) -> bool:
        with self._lock:
            return self.cancelled

    def to_dict(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "id": self.id,
                "kind": self.kind,
                "title": self.title,
                "status": self.status,
                "log": list(self.log),
                "detail": self.detail,
                "started": self.started,
                "finished": self.finished,
                "elapsed": round((self.finished or time.time()) - self.started, 1),
                "done": self.done,
                "total": self.total,
                "current": self.current,
                "cancelled": self.cancelled,
            }


class JobManager:
    """Thread-safe registry of background jobs."""

    def __init__(self) -> None:
        self._jobs: Dict[str, Job] = {}
        self._lock = threading.Lock()

    def _add(self, job: Job) -> None:
        with self._lock:
            self._jobs[job.id] = job

    def get(self, job_id: str) -> Optional[Job]:
        with self._lock:
            return self._jobs.get(job_id)

    def list(self) -> List[Dict[str, Any]]:
        with self._lock:
            jobs = list(self._jobs.values())
        # Newest first.
        return [j.to_dict() for j in sorted(jobs, key=lambda j: j.started, reverse=True)]

    def start(self, kind: str, title: str, target: Callable[[Job], Any]) -> Job:
        """
        Register a job and run `target(job)` on a worker thread. `target` should
        do the work and return a (ok: bool, detail: str) tuple, or raise.
        """
        job = Job(id=uuid.uuid4().hex[:12], kind=kind, title=title)
        self._add(job)

        def runner() -> None:
            try:
                result = target(job)
                ok, detail = (result if isinstance(result, tuple) else (True, ""))
                if job.is_cancelled():
                    job.status = "cancelled"
                    job.detail = detail or "Cancelled."
                else:
                    job.status = "success" if ok else "failed"
                    job.detail = detail or job.detail
            except Exception as exc:  # noqa: BLE001
                job.status = "cancelled" if job.is_cancelled() else "failed"
                job.detail = f"{type(exc).__name__}: {exc}"
                job.append(f"ERROR: {job.detail}")
            finally:
                job.finished = time.time()

        threading.Thread(target=runner, name=f"job-{job.id}", daemon=True).start()
        return job
