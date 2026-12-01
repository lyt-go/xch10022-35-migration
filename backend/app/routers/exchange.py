"""绘图交换迁移 HTTP 接口。

与通用资源路由平级，路径前缀 /api/exchange，业务判断全部在
``ExchangeService`` 中完成，路由层只负责参数与错误转换。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter
from fastapi.responses import PlainTextResponse, Response
from pydantic import BaseModel, Field

from app.exchange.manifest import ManifestError
from app.exchange.service import ExchangeError, ExchangeService

router = APIRouter(prefix="/api/exchange", tags=["绘图交换迁移"])


def service() -> ExchangeService:
    return ExchangeService(os.environ.get("EXCHANGE_DB", "runtime/exchange.sqlite3"))


class ExchangeResult(BaseModel):
    ok: bool
    message: str
    data: dict[str, Any] | list[Any] | None = None


class ImportPayload(BaseModel):
    path: str = Field(..., description="服务器上清册 CSV 的绝对路径")


class ClaimPayload(BaseModel):
    archive_no: str
    manifest_version: str


class ProofPayload(BaseModel):
    archive_no: str
    manifest_version: str
    proof_text: str
    proof_source: str
    numeric_scale: float | None = None


class ResultPayload(BaseModel):
    archive_no: str
    manifest_version: str
    result_ref: str


class ArchivePayload(BaseModel):
    archive_no: str
    manifest_version: str


def _fail(message: str) -> ExchangeResult:
    return ExchangeResult(ok=False, message=message, data=None)


@router.post("/manifests/import", response_model=ExchangeResult)
def import_manifest(payload: ImportPayload) -> ExchangeResult:
    try:
        summary = service().import_manifest(Path(payload.path))
    except (ManifestError, ExchangeError, FileNotFoundError, OSError) as exc:
        return _fail(f"清册导入失败：{exc}")
    if summary.duplicate:
        message = "同一文件重复提交，已按幂等处理，未产生新版本或新引用"
    else:
        message = (
            f"清册导入完成：新增版本 {summary.inserted_versions} 个，"
            f"重逢版本 {summary.revisited_versions} 个"
        )
    return ExchangeResult(ok=True, message=message, data=summary.to_dict())


@router.get("/archives", response_model=ExchangeResult)
def list_archives(manifest_version: str | None = None) -> ExchangeResult:
    return ExchangeResult(
        ok=True,
        message="ok",
        data=service().list_archives(manifest_version),
    )


@router.get("/manifests", response_model=ExchangeResult)
def list_imports() -> ExchangeResult:
    return ExchangeResult(ok=True, message="ok", data=service().list_imports())


@router.post("/survey/claims", response_model=ExchangeResult)
def claim_for_survey(payload: ClaimPayload) -> ExchangeResult:
    try:
        claim = service().claim_for_survey(
            payload.archive_no, payload.manifest_version
        )
    except ExchangeError as exc:
        return _fail(str(exc))
    return ExchangeResult(ok=True, message=f"复核单 {claim['claim_no']} 已就位", data=claim)


@router.get("/survey/claims", response_model=ExchangeResult)
def list_claims(status: str | None = None) -> ExchangeResult:
    return ExchangeResult(ok=True, message="ok", data=service().list_claims(status))


@router.post("/scale-proofs", response_model=ExchangeResult)
def submit_scale_proof(payload: ProofPayload) -> ExchangeResult:
    try:
        archive = service().submit_scale_proof(
            payload.archive_no,
            payload.manifest_version,
            payload.proof_text,
            payload.proof_source,
            payload.numeric_scale,
        )
    except ExchangeError as exc:
        return _fail(str(exc))
    return ExchangeResult(ok=True, message="比例证明已登记，历史原比例保持不变", data=archive)


@router.get("/scale-proofs", response_model=ExchangeResult)
def list_scale_proofs() -> ExchangeResult:
    return ExchangeResult(ok=True, message="ok", data=service().list_proofs())


@router.post("/survey/results", response_model=ExchangeResult)
def accept_survey_result(payload: ResultPayload) -> ExchangeResult:
    try:
        claim = service().accept_survey_result(
            payload.archive_no, payload.manifest_version, payload.result_ref
        )
    except ExchangeError as exc:
        return _fail(str(exc))
    return ExchangeResult(ok=True, message="测绘成果引用已受理", data=claim)


@router.post("/survey/archive", response_model=ExchangeResult)
def archive_survey(payload: ArchivePayload) -> ExchangeResult:
    try:
        claim = service().archive_survey(
            payload.archive_no, payload.manifest_version
        )
    except ExchangeError as exc:
        return _fail(str(exc))
    return ExchangeResult(ok=True, message="归档核验通过，已归档", data=claim)


@router.get("/pending-items", response_model=ExchangeResult)
def pending_items() -> ExchangeResult:
    return ExchangeResult(ok=True, message="ok", data=service().pending_items())


@router.get("/accepted-results", response_model=ExchangeResult)
def accepted_results() -> ExchangeResult:
    return ExchangeResult(ok=True, message="ok", data=service().accepted_results())


@router.get("/scale-review", response_model=ExchangeResult)
def scale_review() -> ExchangeResult:
    return ExchangeResult(ok=True, message="ok", data=service().scale_review())


@router.get("/counts", response_model=ExchangeResult)
def counts() -> ExchangeResult:
    return ExchangeResult(ok=True, message="ok", data=service().counts())


@router.get("/export/legacy")
def export_legacy(manifest_version: str | None = None) -> Response:
    csv_text = service().export_legacy_csv(manifest_version)
    return PlainTextResponse(
        csv_text,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": (
                'attachment; filename="drawing_exchange_legacy.csv"'
            )
        },
    )
