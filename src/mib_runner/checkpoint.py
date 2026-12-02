"""Durable lock-verified checkpoint store and bounded concurrent unit executor.

Every MIB pack run, same-model calibration, and memory-backend benchmark executes
independent episode units. Persisting each completed unit immediately to an
fsync'd JSONL ledger bound to the experiment lock digest allows long real-model
runs to recover cleanly from mid-run interruptions without re-running finished
episodes or mixing incompatible locks.
"""
from __future__ import annotations

import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Sequence, TypeVar

T = TypeVar("T")
R = TypeVar("R")


class CheckpointError(RuntimeError):
    """Raised when a checkpoint lock mismatches or its ledger is corrupted."""


def _fsync_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


class CheckpointStore:
    """Thread-safe durable store for lock + completed unit JSONL records."""

    def __init__(
        self,
        prefix: str | Path,
        *,
        lock_digest: str,
        lock_metadata: dict[str, Any] | None = None,
        resume: bool = False,
    ) -> None:
        base = Path(prefix)
        self.lock_path = Path(f"{base}.lock.json")
        self.units_path = Path(f"{base}.units.jsonl")
        self.lock_digest = str(lock_digest)
        self._mu = threading.Lock()
        self.recovered_truncated_tail = False

        if resume and self.lock_path.exists():
            saved = json.loads(self.lock_path.read_text(encoding="utf-8"))
            if saved.get("lock_digest") != self.lock_digest:
                raise CheckpointError(
                    f"checkpoint lock digest mismatch: expected {self.lock_digest}, "
                    f"found {saved.get('lock_digest')} in {self.lock_path}"
                )
        elif not resume:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            _fsync_write_text(
                self.lock_path,
                json.dumps(
                    {"lock_digest": self.lock_digest, "metadata": lock_metadata or {}},
                    ensure_ascii=False,
                    indent=2,
                    sort_keys=True,
                )
                + "\n",
            )
            # Starting a fresh non-resume run clears any stale unit file at the same prefix.
            if self.units_path.exists():
                self.units_path.unlink()
        else:
            # resume=True when no checkpoint exists yet initializes a fresh lock cleanly.
            _fsync_write_text(
                self.lock_path,
                json.dumps(
                    {"lock_digest": self.lock_digest, "metadata": lock_metadata or {}},
                    ensure_ascii=False,
                    indent=2,
                    sort_keys=True,
                )
                + "\n",
            )

    def load_completed(self) -> dict[str, Any]:
        """Load completed units, gracefully discarding an incomplete crash tail."""
        with self._mu:
            if not self.units_path.exists():
                return {}
            raw_lines = self.units_path.read_text(encoding="utf-8").splitlines()
            completed: dict[str, Any] = {}
            valid_lines: list[str] = []
            for idx, line in enumerate(raw_lines):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict) or "unit_key" not in row or "payload" not in row:
                        raise ValueError("malformed unit record")
                except Exception as exc:
                    if idx == len(raw_lines) - 1:
                        # Tolerate an incomplete final line from a mid-write crash.
                        self.recovered_truncated_tail = True
                        break
                    raise CheckpointError(
                        f"corrupted checkpoint line {idx + 1} in {self.units_path}: {exc}"
                    ) from exc
                completed[str(row["unit_key"])] = row["payload"]
                valid_lines.append(line)
            if self.recovered_truncated_tail:
                _fsync_write_text(self.units_path, ("\n".join(valid_lines) + "\n") if valid_lines else "")
            return completed

    def record_unit(self, unit_key: str, payload: Any) -> None:
        """Append one completed unit atomically and fsync to disk."""
        line = json.dumps(
            {"unit_key": str(unit_key), "payload": payload},
            ensure_ascii=False,
            separators=(",", ":"),
        ) + "\n"
        with self._mu:
            self.units_path.parent.mkdir(parents=True, exist_ok=True)
            with self.units_path.open("a", encoding="utf-8") as fh:
                fh.write(line)
                fh.flush()
                os.fsync(fh.fileno())


def execute_units(
    units: Sequence[T],
    worker: Callable[[T], R],
    *,
    unit_key_fn: Callable[[T], str],
    max_concurrency: int = 1,
    checkpoint: CheckpointStore | None = None,
) -> list[R]:
    """Execute independent units with bounded concurrency and durable checkpoints.

    Always returns results in the exact deterministic order of ``units``.
    """
    workers = int(max_concurrency)
    if workers < 1:
        raise ValueError("max_concurrency must be >= 1")

    cached = checkpoint.load_completed() if checkpoint is not None else {}
    results: list[Any] = [None] * len(units)
    pending: list[tuple[int, str, T]] = []
    for idx, unit in enumerate(units):
        key = unit_key_fn(unit)
        if key in cached:
            results[idx] = cached[key]
        else:
            pending.append((idx, key, unit))

    if not pending:
        return results

    if workers == 1 or len(pending) == 1:
        for idx, key, unit in pending:
            res = worker(unit)
            if checkpoint is not None:
                checkpoint.record_unit(key, res)
            results[idx] = res
        return results

    with ThreadPoolExecutor(max_workers=min(workers, len(pending))) as pool:
        future_map = {pool.submit(worker, unit): (idx, key) for idx, key, unit in pending}
        for fut in as_completed(future_map):
            idx, key = future_map[fut]
            res = fut.result()
            if checkpoint is not None:
                checkpoint.record_unit(key, res)
            results[idx] = res
    return results
