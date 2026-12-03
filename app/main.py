"""FastAPI application: multi-station dimming opportunity service.

Run locally (after installing requirements):

    uvicorn app.main:app --host 127.0.0.1 --port 8000

Or with Docker Compose:

    docker compose up --build
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, Path, Query, Request
from fastapi.responses import JSONResponse

from . import backfill, service
from .db import connect, init_db
from .schemas import (
    AnalysisOut,
    AnalysisRequest,
    AnalysisSpec,
    AnalysisWithSession,
    BackfillArchiveOut,
    BackfillJobSummaryOut,
    BackfillSubmissionBody,
    BackfillSubmissionOut,
    BatchAnalysisOut,
    BatchAnalysisRequest,
    CorrectionBody,
    CorrectionOut,
    ReportBody,
)

ID_PATTERN = r"^[^\s/]+$"


def create_app(db_path: str | None = None) -> FastAPI:
    resolved_db = db_path or os.environ.get("SKYWATCH_DB", "data/skywatch.db")

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        init_db(resolved_db)
        yield

    app = FastAPI(
        title="Multi-station Dimming Opportunity API",
        version="1.0.0",
        description=(
            "按场次/台站报送整数毫秒曝光时段（半开区间），合并同站相接/重叠曝光，"
            "基于事件扫描返回满足多站无缝覆盖的合格起点连续整数区间与总毫秒数。"
        ),
        lifespan=lifespan,
    )
    app.state.db_path = resolved_db

    def get_conn(request: Request):
        """Per-request SQLite connection; closed after the response is sent."""
        conn = connect(request.app.state.db_path)
        try:
            yield conn
        finally:
            conn.close()

    @app.exception_handler(service.NotFoundError)
    async def not_found_handler(_request: Request, exc: service.NotFoundError):
        return JSONResponse(
            status_code=404,
            content={"error": {"code": "NOT_FOUND", "message": str(exc)}},
        )

    @app.exception_handler(backfill.BackfillSeqError)
    async def backfill_seq_handler(_request: Request, exc: backfill.BackfillSeqError):
        return JSONResponse(
            status_code=422,
            content={"error": {"code": "SEQ_OUT_OF_RANGE", "message": str(exc)}},
        )

    @app.exception_handler(backfill.ArchivedVariantError)
    async def archived_variant_handler(
        _request: Request, exc: backfill.ArchivedVariantError
    ):
        return JSONResponse(
            status_code=409,
            content={"error": {"code": "ARCHIVE_CLOSED_VARIANT", "message": str(exc)}},
        )

    @app.get("/healthz", tags=["meta"])
    def healthz(request: Request) -> dict[str, Any]:
        conn = connect(request.app.state.db_path)
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
        return {"status": "ok"}

    @app.get("/", tags=["meta"])
    def root() -> dict[str, Any]:
        return {
            "service": "skywatch-multistation-dimming",
            "docs": "/docs",
            "api_prefix": "/api/v1",
            "endpoints": [
                "PUT  /api/v1/sessions/{session_id}/stations/{station_id}/exposures",
                "POST /api/v1/reports",
                "GET  /api/v1/sessions",
                "GET  /api/v1/sessions/{session_id}",
                "GET  /api/v1/sessions/{session_id}/stations/{station_id}/exposures",
                "GET  /api/v1/sessions/{session_id}/stations/{station_id}/coverage",
                "GET  /api/v1/sessions/{session_id}/versions",
                "GET  /api/v1/sessions/{session_id}/opportunities",
                "POST /api/v1/sessions/{session_id}/opportunities",
                "POST /api/v1/sessions/{session_id}/analyses/batch",
                "POST /api/v1/analyses",
                "PUT  /api/v1/sessions/{session_id}/stations/{station_id}/backfills/{report_version}",
                "GET  /api/v1/sessions/{session_id}/stations/{station_id}/backfills/{report_version}",
                "GET  /api/v1/sessions/{session_id}/backfills",
            ],
        }

    # ------------------------------------------------------------------
    # Reporting / correction
    # ------------------------------------------------------------------

    @app.put(
        "/api/v1/sessions/{session_id}/stations/{station_id}/exposures",
        response_model=CorrectionOut,
        tags=["exposures"],
        summary="整份报送/更正某场次某台站的全部曝光时段",
    )
    def put_station_exposures(
        session_id: str = Path(..., min_length=1, max_length=128, pattern=ID_PATTERN),
        station_id: str = Path(..., min_length=1, max_length=128, pattern=ID_PATTERN),
        body: CorrectionBody = ...,
        conn=Depends(get_conn),
    ) -> dict[str, Any]:
        version, merged = service.replace_station_exposures(
            conn, session_id, station_id, body.exposures
        )
        return {
            "session_id": session_id,
            "station_id": station_id,
            "data_version": version,
            "submitted_count": len(body.exposures),
            "coverage_segments": [
                {
                    "seg_index": idx,
                    "start_ms": start,
                    "end_ms": end,
                    "length_ms": end - start,
                }
                for idx, (start, end) in enumerate(merged)
            ],
        }

    @app.post(
        "/api/v1/reports",
        response_model=CorrectionOut,
        tags=["exposures"],
        summary="按场次、台站报送曝光时段（与 PUT 整份替换等价）",
    )
    def post_report(body: ReportBody, conn=Depends(get_conn)) -> dict[str, Any]:
        version, merged = service.replace_station_exposures(
            conn, body.session_id, body.station_id, body.exposures
        )
        return {
            "session_id": body.session_id,
            "station_id": body.station_id,
            "data_version": version,
            "submitted_count": len(body.exposures),
            "coverage_segments": [
                {
                    "seg_index": idx,
                    "start_ms": start,
                    "end_ms": end,
                    "length_ms": end - start,
                }
                for idx, (start, end) in enumerate(merged)
            ],
        }

    @app.get("/api/v1/sessions", tags=["sessions"], summary="列出场次")
    def get_sessions(conn=Depends(get_conn)) -> dict[str, Any]:
        return {"sessions": service.list_sessions(conn)}

    @app.get(
        "/api/v1/sessions/{session_id}",
        tags=["sessions"],
        summary="场次详情：台站、计数与版本台账",
    )
    def get_session(
        session_id: str = Path(..., min_length=1, max_length=128, pattern=ID_PATTERN),
        conn=Depends(get_conn),
    ) -> dict[str, Any]:
        detail = service.get_session_detail(conn, session_id)
        if detail is None:
            raise service.NotFoundError(f"session {session_id!r} does not exist")
        return detail

    @app.get(
        "/api/v1/sessions/{session_id}/stations/{station_id}/exposures",
        tags=["exposures"],
        summary="回读本站已提交的原始曝光明细（管理/核对用）",
    )
    def get_station_exposures(
        session_id: str = Path(..., min_length=1, max_length=128, pattern=ID_PATTERN),
        station_id: str = Path(..., min_length=1, max_length=128, pattern=ID_PATTERN),
        conn=Depends(get_conn),
    ) -> dict[str, Any]:
        return {
            "session_id": session_id,
            "station_id": station_id,
            "exposures": service.list_exposures(conn, session_id, station_id),
        }

    @app.get(
        "/api/v1/sessions/{session_id}/stations/{station_id}/coverage",
        tags=["exposures"],
        summary="查看本站合并后的连续覆盖时段",
    )
    def get_station_coverage(
        session_id: str = Path(..., min_length=1, max_length=128, pattern=ID_PATTERN),
        station_id: str = Path(..., min_length=1, max_length=128, pattern=ID_PATTERN),
        conn=Depends(get_conn),
    ) -> dict[str, Any]:
        return {
            "session_id": session_id,
            "station_id": station_id,
            "coverage": service.list_coverage(conn, session_id, station_id),
        }

    @app.get(
        "/api/v1/sessions/{session_id}/versions",
        tags=["sessions"],
        summary="场次的数据版本台账（每次整份更正产生一个版本）",
    )
    def get_versions(
        session_id: str = Path(..., min_length=1, max_length=128, pattern=ID_PATTERN),
        conn=Depends(get_conn),
    ) -> dict[str, Any]:
        versions = service.list_versions(conn, session_id)
        if not versions:
            raise service.NotFoundError(f"session {session_id!r} does not exist")
        return {"session_id": session_id, "versions": versions}

    # ------------------------------------------------------------------
    # Historical backfill (per-seq detail reconstruction)
    # ------------------------------------------------------------------

    @app.put(
        "/api/v1/sessions/{session_id}/stations/{station_id}/backfills/{report_version}",
        response_model=BackfillSubmissionOut,
        tags=["backfill"],
        summary="分批补交带原序号的历史曝光明细（同序号重送为更正，不重复计数）",
    )
    def put_backfill_batch(
        session_id: str = Path(..., min_length=1, max_length=128, pattern=ID_PATTERN),
        station_id: str = Path(..., min_length=1, max_length=128, pattern=ID_PATTERN),
        report_version: int = Path(..., ge=1, description="本站当时的报送版号"),
        body: BackfillSubmissionBody = ...,
        conn=Depends(get_conn),
    ) -> dict[str, Any]:
        # Path version and body version must name the same report.
        if body.report_version != report_version:
            from fastapi import HTTPException

            raise HTTPException(
                status_code=422,
                detail=(
                    f"report_version in body ({body.report_version}) does not "
                    f"match the path ({report_version})"
                ),
            )
        return backfill.submit_backfill_batch(
            conn, session_id, station_id, report_version, body.exposures
        )

    @app.get(
        "/api/v1/sessions/{session_id}/stations/{station_id}/backfills/{report_version}",
        response_model=BackfillArchiveOut,
        tags=["backfill"],
        summary="查档：归档后返回整份明细，收集中只报缺件/覆盖核对状态",
    )
    def get_backfill_archive(
        session_id: str = Path(..., min_length=1, max_length=128, pattern=ID_PATTERN),
        station_id: str = Path(..., min_length=1, max_length=128, pattern=ID_PATTERN),
        report_version: int = Path(..., ge=1),
        conn=Depends(get_conn),
    ) -> dict[str, Any]:
        return backfill.get_backfill_archive(
            conn, session_id, station_id, report_version
        )

    @app.get(
        "/api/v1/sessions/{session_id}/backfills",
        response_model=dict,
        tags=["backfill"],
        summary="列出某场次全部补档作业（只给汇总状态，不含明细）",
    )
    def list_backfills(
        session_id: str = Path(..., min_length=1, max_length=128, pattern=ID_PATTERN),
        conn=Depends(get_conn),
    ) -> dict[str, Any]:
        jobs = backfill.list_backfill_jobs(conn, session_id)
        return {"session_id": session_id, "jobs": jobs}

    # ------------------------------------------------------------------
    # Analysis
    # ------------------------------------------------------------------

    def _spec_from_query(
        start_from_ms: int,
        start_to_ms: int,
        duration_ms: int,
        min_stations: int,
    ) -> AnalysisSpec:
        try:
            return AnalysisSpec(
                start_from_ms=start_from_ms,
                start_to_ms=start_to_ms,
                duration_ms=duration_ms,
                min_stations=min_stations,
            )
        except Exception as exc:  # pydantic ValidationError
            from fastapi import HTTPException

            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get(
        "/api/v1/sessions/{session_id}/opportunities",
        response_model=AnalysisOut,
        tags=["analysis"],
        summary="查询合格起点连续区间（GET，参数走 query string）",
    )
    def get_opportunities(
        session_id: str = Path(..., min_length=1, max_length=128, pattern=ID_PATTERN),
        start_from_ms: int = Query(..., description="起点闭区间左端（含，整数毫秒）"),
        start_to_ms: int = Query(..., description="起点闭区间右端（含，整数毫秒）"),
        duration_ms: int = Query(..., gt=0, description="正的变暗时长（整数毫秒）"),
        min_stations: int = Query(..., ge=1, description="最少不同台站数"),
        version: int | None = Query(default=None, ge=1, description="固定到某个已提交版本"),
        conn=Depends(get_conn),
    ) -> dict[str, Any]:
        spec = _spec_from_query(
            start_from_ms, start_to_ms, duration_ms, min_stations
        )
        return service.run_analysis(conn, session_id, spec, version)

    @app.post(
        "/api/v1/sessions/{session_id}/opportunities",
        response_model=AnalysisOut,
        tags=["analysis"],
        summary="查询合格起点连续区间（POST，JSON body）",
    )
    def post_opportunities(
        session_id: str = Path(..., min_length=1, max_length=128, pattern=ID_PATTERN),
        body: AnalysisRequest = ...,
        conn=Depends(get_conn),
    ) -> dict[str, Any]:
        spec = AnalysisSpec(
            start_from_ms=body.start_from_ms,
            start_to_ms=body.start_to_ms,
            duration_ms=body.duration_ms,
            min_stations=body.min_stations,
        )
        return service.run_analysis(conn, session_id, spec, body.version)

    @app.post(
        "/api/v1/sessions/{session_id}/analyses/batch",
        response_model=BatchAnalysisOut,
        tags=["analysis"],
        summary="用同一份已提交数据批量复查多组时长/台站数",
    )
    def post_analysis_batch(
        session_id: str = Path(..., min_length=1, max_length=128, pattern=ID_PATTERN),
        body: BatchAnalysisRequest = ...,
        conn=Depends(get_conn),
    ) -> dict[str, Any]:
        return service.run_analysis_batch(conn, session_id, body.items, body.version)

    @app.post(
        "/api/v1/analyses",
        response_model=AnalysisOut,
        tags=["analysis"],
        summary="跨场次路径的分析别名（session_id 放在 body）",
    )
    def post_analysis_alias(
        body: AnalysisWithSession = ...,
        conn=Depends(get_conn),
    ) -> dict[str, Any]:
        spec = AnalysisSpec(
            start_from_ms=body.start_from_ms,
            start_to_ms=body.start_to_ms,
            duration_ms=body.duration_ms,
            min_stations=body.min_stations,
        )
        return service.run_analysis(conn, body.session_id, spec, body.version)

    return app


app = create_app()
