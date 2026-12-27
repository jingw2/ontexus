"""Separated wall-clock accounting for one benchmark case.

Three timings are recorded per case:

- ``request_seconds`` -- generation only: from the bridge call start until the
  final answer is returned. Never includes scoring or judging.
- ``end_to_end_seconds`` -- fresh-case service time: from the adapter entry
  after the reusable-check through the final usable answer. It includes
  adapter/schema preparation and orchestration, but stops before scoring and
  post-answer archival.
- ``scoring_seconds`` -- all external scoring/judging after generation.

``elapsed_seconds`` is kept as the historical combined name for compatibility.
"""
from __future__ import annotations

import contextlib
import time


class CaseTimer:
    def __init__(self) -> None:
        self.request_seconds = 0.0
        self.end_to_end_seconds: float | None = None
        self.scoring_seconds = 0.0
        self._end_to_end_started: float | None = None

    def start_end_to_end(self) -> None:
        """Start the fresh-case timer after a reusable-cache check."""
        if self._end_to_end_started is None:
            self._end_to_end_started = time.perf_counter()

    def stop_end_to_end(self) -> None:
        """Stop the fresh-case timer before scoring or post-answer archival."""
        if self._end_to_end_started is not None and self.end_to_end_seconds is None:
            self.end_to_end_seconds = time.perf_counter() - self._end_to_end_started

    @contextlib.contextmanager
    def generation(self):
        """Accumulate wall time spent inside the bridge (generation only)."""
        started = time.perf_counter()
        try:
            yield
        finally:
            self.request_seconds += time.perf_counter() - started

    @contextlib.contextmanager
    def scoring(self):
        """Accumulate wall time spent scoring/judging, kept out of request time."""
        started = time.perf_counter()
        try:
            yield
        finally:
            self.scoring_seconds += time.perf_counter() - started

    @property
    def elapsed_seconds(self) -> float:
        return self.request_seconds + self.scoring_seconds

    def as_dict(self) -> dict:
        return {
            "request_seconds": round(self.request_seconds, 4),
            "end_to_end_seconds": (round(self.end_to_end_seconds, 4)
                                    if self.end_to_end_seconds is not None else None),
            "scoring_seconds": round(self.scoring_seconds, 4),
            "elapsed_seconds": round(self.elapsed_seconds, 4),
        }
