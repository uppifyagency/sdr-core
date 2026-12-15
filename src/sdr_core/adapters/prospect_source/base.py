"""The contract of an external prospect source: a collector the CRM asks for candidates.

The source owns the search. The CRM owns every decision about a candidate. A source adapter
translates its provider into these types and nothing else.
"""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Protocol

from sdr_core.core.candidates import Candidate
from sdr_core.core.codec import encode
from sdr_core.core.model import RequestId, SegmentId

__all__ = [
    "Candidate",
    "ProspectSource",
    "ResumeApproval",
    "ResumeRefused",
    "SourceRequest",
    "SourceState",
    "SourceStatus",
    "resume",
]


@dataclass(frozen=True)
class SourceRequest:
    """One search. The id comes from the content: asking again for the same search, for
    example after a timeout, is the same request and never a second run."""

    day: date
    market: str
    region: str
    segment: SegmentId
    query: str
    language: str  # ISO 639-1
    attempt: int = 1  # the operator raises it to search again after a stopped request

    def __post_init__(self) -> None:
        for name in ("market", "region", "query"):
            if not getattr(self, name).strip():
                raise ValueError(f"{name} must not be blank")
        if not re.fullmatch(r"[a-z]{2}", self.language):
            raise ValueError(f"language must be two lowercase letters, got {self.language!r}")
        if isinstance(self.attempt, bool) or not 1 <= self.attempt <= 99:
            raise ValueError("attempt must be 1 to 99")

    @property
    def id(self) -> RequestId:
        canonical = json.dumps(encode(self), sort_keys=True, separators=(",", ":"))
        return RequestId("R-" + hashlib.sha256(canonical.encode()).hexdigest()[:16].upper())


class SourceStatus(StrEnum):
    RUNNING = "running"
    DONE = "done"
    PAUSED = "paused"  # stopped without a provider block: one approved resume is possible
    BLOCKED = "blocked"  # the provider stopped the search: never resumed
    UNAVAILABLE = "unavailable"  # the source did not answer: ask again with the same request


@dataclass(frozen=True)
class SourceState:
    status: SourceStatus
    reason: str | None = None  # why the provider blocked, in the source's words
    candidates: tuple[Candidate, ...] = ()
    resumes: int = 0  # how many times this request was resumed

    def __post_init__(self) -> None:
        if (self.status is SourceStatus.BLOCKED) != bool((self.reason or "").strip()):
            raise ValueError("a blocked source, and only a blocked source, states its reason")
        if self.candidates and self.status is not SourceStatus.DONE:
            raise ValueError("only a finished request carries candidates")
        keys = [candidate.key for candidate in self.candidates]
        if len(set(keys)) != len(keys):
            raise ValueError("a source key appears twice in the lot")
        if self.resumes < 0:
            raise ValueError("resumes must not be negative")


@dataclass(frozen=True)
class ResumeApproval:
    """The operator's explicit go-ahead for one paused request."""

    request_id: RequestId
    operator: str

    def __post_init__(self) -> None:
        if not self.operator.strip():
            raise ValueError("an approval names the operator who gave it")


class ResumeRefused(ValueError):
    pass


class ProspectSource(Protocol):
    def submit(self, request: SourceRequest) -> SourceState:
        """Start the search, or report the run this exact request already has."""

    def poll(self, request_id: RequestId) -> SourceState:
        """The current state. Once a request is blocked, report it blocked for good and
        count every resume in `resumes`: the guard below trusts both."""

    def resume(self, request_id: RequestId) -> SourceState:
        """Continue a paused run. Call it only through `resume` below."""


def resume(
    source: ProspectSource, request: SourceRequest, approval: ResumeApproval | None
) -> SourceState:
    """Resume a paused request once, with the operator's approval for that request. A
    provider block is final: search again only with a new attempt the operator decides."""
    state = source.poll(request.id)
    if state.status is SourceStatus.BLOCKED:
        raise ResumeRefused(f"the provider blocked this request ({state.reason}): never resumed")
    if state.status is not SourceStatus.PAUSED:
        raise ResumeRefused(f"nothing to resume: the request is {state.status.value}")
    if approval is None or approval.request_id != request.id:
        raise ResumeRefused("resuming needs the operator's approval for this request")
    if state.resumes:
        raise ResumeRefused("this request was already resumed once")
    return source.resume(request.id)
