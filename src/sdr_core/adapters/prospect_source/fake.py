"""Fake source: finishes at once with the candidates it was given. For tests and dry runs."""

from collections.abc import Sequence
from dataclasses import replace

from sdr_core.core.model import RequestId

from .base import Candidate, SourceRequest, SourceState, SourceStatus


class FakeSource:
    def __init__(self, candidates: Sequence[Candidate] = ()) -> None:
        self.candidates = tuple(candidates)
        self.available = True
        self.runs: list[SourceRequest] = []  # one entry per search actually started
        self._states: dict[RequestId, SourceState] = {}

    def submit(self, request: SourceRequest) -> SourceState:
        if not self.available:
            return SourceState(SourceStatus.UNAVAILABLE)
        if request.id not in self._states:
            self.runs.append(request)
            self._states[request.id] = SourceState(SourceStatus.DONE, candidates=self.candidates)
        return self._states[request.id]

    def poll(self, request_id: RequestId) -> SourceState:
        return self._states[request_id] if self.available else SourceState(SourceStatus.UNAVAILABLE)

    def resume(self, request_id: RequestId) -> SourceState:
        state = self._states[request_id]
        if state.status is not SourceStatus.PAUSED:
            raise ValueError(f"cannot resume a {state.status.value} request")
        resumed = SourceState(SourceStatus.DONE, candidates=self.candidates)
        self._states[request_id] = replace(resumed, resumes=state.resumes + 1)
        return self._states[request_id]

    def hold(self, request_id: RequestId, status: SourceStatus, reason: str | None = None) -> None:
        """Put a known request in a state a real provider could report. A block is final."""
        if self._states[request_id].status is SourceStatus.BLOCKED:
            raise ValueError("a blocked request stays blocked")
        self._states[request_id] = SourceState(
            status, reason, resumes=self._states[request_id].resumes
        )
