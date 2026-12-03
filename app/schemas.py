"""Pydantic request/response schemas."""

from __future__ import annotations

from pydantic import BaseModel, Field, model_validator


class ExposureIn(BaseModel):
    """One reported valid exposure segment.

    Either ``duration_ms`` or ``end_ms`` is supplied; the interval is the
    half-open ``[start_ms, start_ms + duration_ms)`` / ``[start_ms, end_ms)``.
    All values are integer milliseconds.
    """

    start_ms: int = Field(..., description="Exposure start instant, integer ms (inclusive).")
    duration_ms: int | None = Field(
        default=None, gt=0, description="Positive exposure duration in integer ms."
    )
    end_ms: int | None = Field(
        default=None, description="Exposure end instant in integer ms (exclusive)."
    )

    @model_validator(mode="after")
    def _validate_interval(self) -> "ExposureIn":
        if (self.duration_ms is None) == (self.end_ms is None):
            raise ValueError("exactly one of 'duration_ms' or 'end_ms' must be provided")
        if self.end_ms is not None and self.end_ms <= self.start_ms:
            raise ValueError("'end_ms' must be strictly greater than 'start_ms'")
        return self

    @property
    def duration_resolved(self) -> int:
        if self.duration_ms is not None:
            return self.duration_ms
        assert self.end_ms is not None
        return self.end_ms - self.start_ms

    @property
    def end_resolved(self) -> int:
        return self.start_ms + self.duration_resolved


class CorrectionBody(BaseModel):
    """Full replacement set for one station of one session.

    An empty list is a valid correction that clears the station's exposures.
    """

    exposures: list[ExposureIn] = Field(default_factory=list)


class ReportBody(BaseModel):
    """Batch-style report carrying session and station ids in the body."""

    session_id: str = Field(..., min_length=1, max_length=128)
    station_id: str = Field(..., min_length=1, max_length=128)
    exposures: list[ExposureIn] = Field(default_factory=list)


class AnalysisSpec(BaseModel):
    """Analyst-specified query: closed start range, positive duration, min stations."""

    start_from_ms: int = Field(..., description="First candidate dimming start (inclusive, integer ms).")
    start_to_ms: int = Field(..., description="Last candidate dimming start (inclusive, integer ms).")
    duration_ms: int = Field(..., gt=0, description="Positive dimming duration in integer ms.")
    min_stations: int = Field(..., ge=1, description="Minimum number of distinct covering stations.")

    @model_validator(mode="after")
    def _validate_range(self) -> "AnalysisSpec":
        if self.start_from_ms > self.start_to_ms:
            raise ValueError("'start_from_ms' must be <= 'start_to_ms'")
        return self


class AnalysisRequest(AnalysisSpec):
    """Single analysis with an optional pinned data version."""

    version: int | None = Field(default=None, ge=1, description="Pin a committed data version.")


class AnalysisWithSession(AnalysisRequest):
    """Body for the path-less alias endpoint; session is carried in the body."""

    session_id: str = Field(..., min_length=1, max_length=128)


class BatchAnalysisRequest(BaseModel):
    """Re-check several (duration, min_stations) combos against one snapshot read."""

    version: int | None = Field(default=None, ge=1)
    items: list[AnalysisSpec] = Field(..., min_length=1, max_length=100)


class IntervalOut(BaseModel):
    """A maximal contiguous run of qualifying start milliseconds.

    ``start_ms``/``end_ms`` are the inclusive closed integer range of start
    values; ``length_ms`` is the number of integer start points in the run
    (equivalently the length of the half-open span
    ``[start_ms, exclusive_end_ms)`` in ms).
    """

    start_ms: int
    end_ms: int
    length_ms: int
    exclusive_end_ms: int


class AnalysisOut(BaseModel):
    session_id: str
    head_version: int
    served_version: int
    pinned: bool
    params: AnalysisSpec
    station_count: int
    coverage_segment_count: int
    candidate_start_count: int = Field(
        ..., description="Number of integer starts in the analyst closed range: end - start + 1."
    )
    intervals: list[IntervalOut]
    total_ms: int
    qualified_start_count: int


class BatchAnalysisOut(BaseModel):
    session_id: str
    head_version: int
    served_version: int
    pinned: bool
    results: list[AnalysisOut]


class CoverageSegmentOut(BaseModel):
    seg_index: int
    start_ms: int
    end_ms: int
    length_ms: int


class CorrectionOut(BaseModel):
    session_id: str
    station_id: str
    data_version: int
    submitted_count: int
    coverage_segments: list[CoverageSegmentOut]


class ExposureRecordOut(BaseModel):
    seq: int
    start_ms: int
    duration_ms: int
    end_ms: int


class VersionRecordOut(BaseModel):
    version: int
    station_id: str
    committed_at_ms: int
    exposure_count: int
    coverage_segment_count: int


class StationSummaryOut(BaseModel):
    station_id: str
    exposure_count: int
    coverage_segment_count: int


class SessionSummaryOut(BaseModel):
    session_id: str
    data_version: int
    created_at_ms: int
    updated_at_ms: int
    station_count: int
    exposure_count: int
    coverage_segment_count: int


class SessionDetailOut(SessionSummaryOut):
    stations: list[StationSummaryOut]
    versions: list[VersionRecordOut]
