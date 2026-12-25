"""Process-local Bash workers. Only the runtime delivers notifications."""
from __future__ import annotations

import locale
import os
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from xml.sax.saxutils import escape


class BackgroundError(RuntimeError):
    pass


@dataclass(frozen=True)
class BackgroundTask:
    bg_id: str
    command: str
    status: str
    created_at: float
    completed_at: float | None = None
    output: str | None = None
    exit_code: int | None = None
    error: str | None = None


@dataclass
class _ProcessHandle:
    process: subprocess.Popen
    job: _WindowsJob | None = None
    stop_lock: threading.Lock = field(default_factory=threading.Lock)
    stopped: bool = False


class _WindowsJob:
    """An owned Windows job contains the shell and its subsequently created children."""
    def __init__(self, process: subprocess.Popen):
        import ctypes
        from ctypes import wintypes
        self._ctypes = ctypes
        self._kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        self._kernel.CreateJobObjectW.restype = wintypes.HANDLE
        self._kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        self._kernel.AssignProcessToJobObject.restype = wintypes.BOOL
        self._kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        self._kernel.TerminateJobObject.restype = wintypes.BOOL
        self._kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self._kernel.CloseHandle.restype = wintypes.BOOL
        self.handle = self._kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        # Popen owns an open process handle on Windows; assignment immediately
        # after creation keeps later descendants in this job, even if the shell exits.
        if not self._kernel.AssignProcessToJobObject(self.handle, int(process._handle)):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error

    def terminate(self) -> None:
        if not self._kernel.TerminateJobObject(self.handle, 1):
            raise self._ctypes.WinError(self._ctypes.get_last_error())

    def close(self) -> None:
        if self.handle:
            self._kernel.CloseHandle(self.handle)
            self.handle = None


def format_notification(task: BackgroundTask) -> str:
    # XML 1.0 disallows control characters even inside escaped text.
    def xml(text: str) -> str:
        clean = "".join(c if c in "\t\n\r" or 0x20 <= ord(c) <= 0xD7FF
                        or 0xE000 <= ord(c) <= 0xFFFD or 0x10000 <= ord(c) <= 0x10FFFF
                        else "\ufffd" for c in text)
        return escape(clean)

    error = f"\nError: {xml(task.error)}" if task.error else ""
    return (f"<task_notification>\nBackground task {task.bg_id} {task.status}.\n\n"
            f"Command: {xml(task.command)}\n\nOutput:\n{xml(task.output or '(no output)')}\n\n"
            f"Exit code: {task.exit_code if task.exit_code is not None else 'unknown'}{error}\n"
            "</task_notification>")


class BackgroundManager:
    def __init__(self, cwd: Path, max_concurrent: int = 4, output_limit: int = 12_000):
        if isinstance(max_concurrent, bool) or not isinstance(max_concurrent, int) or max_concurrent < 1:
            raise ValueError("max_concurrent must be a positive integer")
        self.cwd = Path(cwd).resolve()
        self.max_concurrent = max_concurrent
        self.output_limit = output_limit
        self.tasks: dict[str, BackgroundTask] = {}
        # Terminal task objects themselves store results; no second result registry.
        self.ready: list[str] = []
        self.lock = threading.Lock()
        self.workers: dict[str, threading.Thread] = {}
        self._processes: dict[str, _ProcessHandle] = {}
        self._closing = threading.Event()
        self._shutdown_lock = threading.Lock()

    def start(self, command: str, *, timeout: float | None = None) -> str:
        if not isinstance(command, str) or not command:
            raise BackgroundError("command must be a non-empty string")
        if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                                    or not 0 < timeout < float('inf')):
            raise BackgroundError("timeout must be finite and positive")
        with self.lock:
            if self._closing.is_set():
                raise BackgroundError("background manager is shutting down; new tasks are disabled")
            if sum(t.status == "running" for t in self.tasks.values()) >= self.max_concurrent:
                raise BackgroundError(f"background concurrency limit ({self.max_concurrent}) reached; retry later")
            bg_id = f"bg_{uuid.uuid4().hex}"
            self.tasks[bg_id] = BackgroundTask(bg_id, command, "running", time.time())
            # Starting while locked lets shutdown observe a fully registered worker.
            # The worker takes this lock only after Thread.start() returns.
            try:
                worker = threading.Thread(target=self._run, args=(bg_id, timeout, os.environ.copy()),
                                          name=bg_id, daemon=True)
                self.workers[bg_id] = worker
                worker.start()
            except Exception:
                del self.tasks[bg_id]
                self.workers.pop(bg_id, None)
                raise
        return bg_id

    def begin_shutdown(self) -> None:
        """Close admission and wake workers, including those still starting Popen."""
        with self.lock:
            self._closing.set()

    def shutdown(self) -> list[str]:
        """Stop process trees first, then join workers. Return best-effort diagnostics."""
        self.begin_shutdown()
        with self._shutdown_lock:
            with self.lock:
                handles = list(self._processes.items())
                workers = list(self.workers.items())
            errors = []
            # Never hold the task lock during OS cleanup or thread joins.
            for bg_id, handle in handles:
                try:
                    self._stop_handle(handle)
                except Exception as exc:
                    errors.append(f"{bg_id}: process cleanup: {exc}")
            deadline = time.monotonic() + 10
            for bg_id, worker in workers:
                try:
                    worker.join(timeout=max(0, deadline - time.monotonic()))
                except RuntimeError:
                    # Ctrl+C can interrupt Thread.start before its started event.
                    # A delayed worker observes _closing and never launches a process.
                    pass
                if worker.is_alive():
                    errors.append(f"{bg_id}: worker cleanup did not finish within shutdown deadline")
                with self.lock:
                    task = self.tasks[bg_id]
                    if task.status == "running":
                        self.tasks[bg_id] = replace(task, status="failed", completed_at=time.time(),
                                                   error="BACKGROUND_SHUTDOWN: Runtime interrupted")
                        self.ready.append(bg_id)
            return errors

    def _stop_handle(self, handle: _ProcessHandle) -> None:
        # Shutdown and worker finalization can race; terminate each tree once.
        with handle.stop_lock:
            if not handle.stopped:
                if handle.job is not None:
                    try:
                        handle.job.terminate()
                    except OSError:
                        self._stop_process(handle.process)
                else:
                    self._stop_process(handle.process)
                handle.stopped = True

    @staticmethod
    def _stop_process(process: subprocess.Popen) -> None:
        if os.name == "nt":
            if process.poll() is None:
                tree_error = None
                try:
                    result = subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                                            capture_output=True, timeout=5,
                                            creationflags=subprocess.CREATE_NO_WINDOW)
                    if result.returncode:
                        tree_error = f"taskkill failed (exit_code={result.returncode}): {result.stderr!r}"
                except (OSError, subprocess.TimeoutExpired) as exc:
                    tree_error = str(exc)
                if process.poll() is None:
                    process.kill()
                if tree_error:
                    raise BackgroundError(f"Windows process-tree cleanup failed; shell kill attempted: {tree_error}")
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def _run(self, bg_id: str, timeout: float | None, env: dict[str, str]) -> None:
        with self.lock:
            task = self.tasks[bg_id]
            if task.status != "running":
                return
        output, exit_code, error = "", None, None
        handle = None
        try:
            # Disk-backed capture avoids PIPE deadlocks and unbounded output RAM.
            with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
                if self._closing.is_set():
                    raise BackgroundError("Runtime interrupted before command launch")
                options = ({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt"
                           else {"start_new_session": True})
                process = subprocess.Popen(task.command, cwd=self.cwd, shell=True, env=env,
                                           stdout=stdout, stderr=stderr, **options)
                handle = _ProcessHandle(process)
                if os.name == "nt":
                    try:
                        handle.job = _WindowsJob(process)
                    except OSError:
                        # Restricted hosts may prohibit job assignment. Retain
                        # taskkill /T as a best-effort tree cleanup fallback.
                        pass
                with self.lock:
                    self._processes[bg_id] = handle
                try:
                    deadline = time.monotonic() + timeout if timeout is not None else None
                    while True:
                        if self._closing.is_set():
                            error = "BACKGROUND_SHUTDOWN: Runtime interrupted"
                            break
                        remaining = deadline - time.monotonic() if deadline is not None else .1
                        if remaining <= 0:
                            error = f"SHELL_TIMEOUT: command exceeded {timeout:g}s"
                            break
                        try:
                            process.wait(timeout=min(.1, remaining))
                            break
                        except subprocess.TimeoutExpired:
                            continue
                finally:
                    # Stop the POSIX process group or Windows job/tree before
                    # reaping the shell and closing the output capture files.
                    try:
                        self._stop_handle(handle)
                    finally:
                        # Never wait for a cancelled command's natural completion.
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=1)
                        exit_code = process.returncode
                        chunks = []
                        remaining = self.output_limit + 1
                        for stream in (stdout, stderr):
                            stream.seek(0)
                            data = stream.read(remaining * 4)
                            text = data.decode(locale.getpreferredencoding(False), errors="replace")
                            text = text.replace("\r\n", "\n").replace("\r", "\n")
                            chunks.append(text[:remaining])
                            remaining = max(0, remaining - len(chunks[-1]))
                        output = "".join(chunks) or "(no output)"
                        if len(output) > self.output_limit:
                            output = output[:self.output_limit] + "\n[output truncated]"
        except Exception as exc:
            error = error or f"SHELL_EXECUTION_ERROR: {exc}"
        finally:
            if handle is not None and handle.job is not None:
                # Serialize with a shutdown snapshot still holding this handle.
                with handle.stop_lock:
                    handle.job.close()
        with self.lock:
            self._processes.pop(bg_id, None)
            if self.tasks[bg_id].status != "running":
                return
            if self._closing.is_set():
                if not error or not error.startswith("BACKGROUND_SHUTDOWN:"):
                    error = "BACKGROUND_SHUTDOWN: Runtime interrupted" + (f"; {error}" if error else "")
            if error is None and exit_code != 0:
                error = f"SHELL_NONZERO_EXIT: exit_code={exit_code}"
            finished = replace(task, status="failed" if error else "completed", completed_at=time.time(),
                               output=output or "(no output)", exit_code=exit_code, error=error)
            self.tasks[bg_id] = finished
            self.ready.append(bg_id)

    def get_status(self, bg_id: str) -> str | None:
        with self.lock:
            task = self.tasks.get(bg_id)
            return task.status if task else None

    def get_result(self, bg_id: str) -> BackgroundTask | None:
        with self.lock:
            task = self.tasks.get(bg_id)
            return task if task and task.status != "running" else None

    def list_tasks(self) -> list[BackgroundTask]:
        with self.lock:
            return list(self.tasks.values())

    def collect(self, *, acknowledge: bool = True) -> list[BackgroundTask]:
        """Default is atomic consumption; runtime peeks then acknowledges after checkpoint."""
        with self.lock:
            results = [self.tasks[bg_id] for bg_id in self.ready]
            if acknowledge:
                self.ready.clear()
            return results

    def acknowledge(self, bg_ids: list[str]) -> None:
        delivered = set(bg_ids)
        with self.lock:
            self.ready[:] = [bg_id for bg_id in self.ready if bg_id not in delivered]


CONTEXT: ContextVar[BackgroundManager | None] = ContextVar("background_manager", default=None)
