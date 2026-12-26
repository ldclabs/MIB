"""One JSON request line in, one response line out, over a subprocess.

Shared by the stdio Agent, the stdio memory backend and the local model client.
"""
from __future__ import annotations

import collections
import json
import os
import select
import subprocess
import threading
import time
from typing import Any

# The peer may be an untrusted submission: it must not be able to exhaust
# evaluator memory with one unbounded line, and its stderr must be drained
# continuously or a full pipe buffer deadlocks both sides.
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_STDERR_TAIL_CHARS = 64 * 1024


class JsonlPipe:
    """Serial request/response exchange with one deadline over the whole exchange.

    The deadline covers writing the request and reading the complete response
    line. A peer that never reads its input, or that stops in the middle of a
    line, therefore cannot stall the evaluator. A timeout terminates the peer:
    its late answer would otherwise be read as the answer to the next request.
    """

    def __init__(self, proc: subprocess.Popen, *, label: str, timeout_seconds: float,
                 error: type[Exception] = RuntimeError) -> None:
        self.proc = proc
        self.label = label
        self.timeout_seconds = float(timeout_seconds)
        self.error = error
        self._pending = bytearray()
        self._stderr_tail: collections.deque[str] = collections.deque()
        self._stderr_len = 0
        self._stderr_lock = threading.Lock()
        os.set_blocking(proc.stdin.fileno(), False)
        if proc.stderr is not None:
            threading.Thread(target=self._drain_stderr, daemon=True).start()

    def _drain_stderr(self) -> None:
        stream = self.proc.stderr
        try:
            for chunk in iter(lambda: stream.read(4096), ""):
                with self._stderr_lock:
                    self._stderr_tail.append(chunk)
                    self._stderr_len += len(chunk)
                    while self._stderr_len > MAX_STDERR_TAIL_CHARS and self._stderr_tail:
                        self._stderr_len -= len(self._stderr_tail.popleft())
        except Exception:
            return

    def stderr_snapshot(self) -> str:
        with self._stderr_lock:
            return "".join(self._stderr_tail)[-2000:]

    def exchange(self, request: dict[str, Any]) -> bytes:
        if self.proc.poll() is not None:
            raise self.error(f"{self.label} exited with code {self.proc.returncode}: {self.stderr_snapshot()}")
        # Raw descriptors: the text wrappers would hide their own buffering from select.
        stdin, stdout = self.proc.stdin.fileno(), self.proc.stdout.fileno()
        unsent = memoryview((json.dumps(request, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8"))
        deadline = time.monotonic() + self.timeout_seconds
        scanned = 0
        while True:
            if not unsent:
                end = self._pending.find(b"\n", scanned)
                if end >= 0:
                    line = bytes(self._pending[:end + 1])
                    del self._pending[:end + 1]
                    return line
                scanned = len(self._pending)
            if len(self._pending) >= MAX_RESPONSE_BYTES:
                self.terminate()
                raise self.error(f"{self.label} response exceeded {MAX_RESPONSE_BYTES} bytes")
            remaining = deadline - time.monotonic()
            readable, writable = [], []
            if remaining > 0:
                readable, writable, _ = select.select([stdout], [stdin] if unsent else [], [], remaining)
            if not readable and not writable:
                self.terminate()
                raise TimeoutError(f"{self.label} timed out after {self.timeout_seconds}s")
            if writable:
                try:
                    unsent = unsent[os.write(stdin, unsent[:65536]):]
                except BlockingIOError:
                    pass
                except OSError as exc:
                    raise self.error(f"{self.label} closed input: {self.stderr_snapshot()}") from exc
            if readable:
                chunk = os.read(stdout, 65536)
                if not chunk:
                    raise self.error(f"{self.label} closed output: {self.stderr_snapshot()}")
                self._pending += chunk

    def terminate(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                try:
                    self.proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
